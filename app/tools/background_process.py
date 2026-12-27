from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, ClassVar

from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool

from app.nemo_session import _venv_env
from app.redaction import scrub_env

_LOCK = threading.RLock()
_PROCS: dict[str, dict[str, Any]] = {}

MAX_PROCS_GLOBAL = 20
MAX_PROCS_PER_SESSION = 6
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_TAIL_READ_BYTES = 256 * 1024
MAX_FINISHED_LOGS = 30
LOG_TRUNCATION_MARKER = b"\n[log truncated: MAX_LOG_BYTES reached]\n"


def _prune_finished_logs(logdir: Path, keep: int = MAX_FINISHED_LOGS) -> int:
    """Remove oldest finished background log files above keep limit."""
    active_paths: set[str] = set()
    with _LOCK:
        for rec in _PROCS.values():
            p = rec.get("process")
            if p is not None and p.poll() is None:
                try:
                    active_paths.add(str(Path(rec["log"]).resolve()))
                except Exception:
                    pass
    try:
        candidates: list[tuple[float, Path]] = []
        for entry in Path(logdir).glob("*.log"):
            try:
                resolved = str(entry.resolve())
                if resolved in active_paths:
                    continue
                candidates.append((entry.stat().st_mtime, entry))
            except OSError:
                continue
        if len(candidates) <= keep:
            return 0
        candidates.sort(key=lambda pair: pair[0])
        removed = 0
        for _mtime, path in candidates[:-keep] if keep > 0 else candidates:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return removed
    except OSError:
        return 0


def _pump_process_output(stream: Any, log_path: Path, max_bytes: int = MAX_LOG_BYTES) -> None:
    """Copy child stdout/stderr into log_path up to max_bytes, then keep draining without blocking child."""
    cap = max(0, int(max_bytes))
    marker = LOG_TRUNCATION_MARKER if cap >= len(LOG_TRUNCATION_MARKER) else b""
    content_cap = cap - len(marker) if marker else cap
    written = 0
    truncated = False
    try:
        with log_path.open("ab") as fh:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                if truncated:
                    continue
                remaining = content_cap - written
                if remaining > 0:
                    if len(chunk) <= remaining:
                        fh.write(chunk)
                        written += len(chunk)
                    else:
                        fh.write(chunk[:remaining])
                        written += remaining
                        if marker:
                            fh.write(marker)
                        truncated = True
                    fh.flush()
                else:
                    if marker:
                        fh.write(marker)
                        fh.flush()
                    truncated = True
    except Exception:
        # Keep draining so child does not block on pipe backpressure even if disk write fails.
        try:
            while stream.read(8192):
                pass
        except Exception:
            pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _session_id_from_workspace(workspace: Path | None) -> str:
    if workspace is None:
        return ""
    return str(Path(workspace).name or "")


def _read_log_tail(log_path: Path, lines: int, max_bytes: int = MAX_TAIL_READ_BYTES) -> str:
    n = max(1, min(int(lines), 500))
    if not log_path.is_file():
        return ""
    with log_path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        start = max(0, size - max_bytes)
        fh.seek(start)
        data = fh.read(max_bytes)
    text = data.decode("utf-8", errors="replace")
    rows = text.splitlines()
    if start > 0 and rows:
        rows = rows[1:]
    return "\n".join(rows[-n:])


def _status(rec):
    p = rec["process"]
    rc = p.poll()
    if rc is not None:
        rec["state"] = "exited"
        rec["returncode"] = rc
    log_path = rec["log"]
    try:
        log_size = log_path.stat().st_size if log_path.exists() else 0
    except OSError:
        log_size = 0
    return {
        "id": rec["id"],
        "session_id": rec.get("session_id", ""),
        "name": rec["name"],
        "command": rec["command"][:400],
        "state": rec["state"],
        "returncode": rec.get("returncode"),
        "started_at": rec["started_at"],
        "log": str(log_path),
        "log_size": log_size,
        "sandbox_degraded": bool(rec.get("sandbox_degraded", False)),
    }


def _active_count_locked(session_id: str | None = None) -> int:
    count = 0
    for rec in _PROCS.values():
        p = rec["process"]
        if p.poll() is not None:
            rec["state"] = "exited"
            rec["returncode"] = p.returncode
            continue
        if rec.get("state") == "running":
            if session_id is None or rec.get("session_id") == session_id:
                count += 1
    return count


def list_processes(session_id: str | None = None) -> list[dict[str, Any]]:
    with _LOCK:
        rows = []
        for rec in _PROCS.values():
            if session_id and rec.get("session_id") != session_id:
                continue
            rows.append(_status(rec))
        return rows


def get_process(process_id: str, session_id: str | None = None) -> dict[str, Any] | None:
    with _LOCK:
        rec = _PROCS.get(process_id)
        if not rec:
            return None
        if session_id and rec.get("session_id") != session_id:
            return None
        return rec


def stop_all(timeout=3):
    from app.platform_utils import is_windows, kill_process_tree_win32
    with _LOCK:
        rows = list(_PROCS.values())
    on_win = is_windows()
    for r in rows:
        p = r["process"]
        try:
            if not on_win:
                os.killpg(p.pid, signal.SIGTERM)
            elif p.poll() is None:
                if not kill_process_tree_win32(p.pid):
                    p.terminate()
        except Exception:
            pass
    deadline = time.time() + timeout
    if not on_win and rows:
        time.sleep(min(0.75, max(0.0, timeout)))
    for r in rows:
        p = r["process"]
        try:
            p.wait(timeout=max(0, deadline - time.time()))
        except Exception:
            pass
        try:
            if not on_win:
                os.killpg(p.pid, signal.SIGKILL)
            elif p.poll() is None:
                if not kill_process_tree_win32(p.pid):
                    p.kill()
        except Exception:
            pass
    with _LOCK:
        _PROCS.clear()


class BackgroundProcessTool(BaseTool):
    name: str = "background_process"
    description: str = "Zarządza procesami w tle (serwery, dłuższe zadania): start/status/logs/stop/list. Start w workspace, zapis logów w data/background_logs; procesy są zamykane przy shutdown."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["start", "status", "logs", "stop", "list"]},
            "command": {"type": "string"},
            "name": {"type": "string"},
            "id": {"type": "string"},
            "log_lines": {"type": "integer", "default": 100},
        },
        "required": ["action"],
    }
    risk: RiskLevel = RiskLevel.MODERATE
    egress: bool = True
    root: Path
    workspace: Path
    sandbox: Any = None
    session_id: str = ""

    def _effective_session_id(self) -> str:
        return self.session_id or _session_id_from_workspace(self.workspace)

    async def execute(self, action="list", command="", name="", id="", log_lines=100, **_):
        try:
            sid = self._effective_session_id()
            if action == "list":
                rows = list_processes(session_id=sid if sid else None)
                return ToolResult(output="\n".join(str(r) for r in rows) or "Brak procesów.")
            if action == "start":
                if not command.strip():
                    return ToolResult.fail("start wymaga command.")
                with _LOCK:
                    if _active_count_locked() >= MAX_PROCS_GLOBAL:
                        return ToolResult.fail(f"Osiągnięto globalny limit {MAX_PROCS_GLOBAL} procesów w tle.")
                    if sid and _active_count_locked(sid) >= MAX_PROCS_PER_SESSION:
                        return ToolResult.fail(f"Osiągnięto limit {MAX_PROCS_PER_SESSION} procesów w tle dla tej sesji.")
                self.workspace.mkdir(parents=True, exist_ok=True)
                logdir = self.root / "data" / "background_logs"
                logdir.mkdir(parents=True, exist_ok=True)
                _prune_finished_logs(logdir, MAX_FINISHED_LOGS)
                pid = uuid.uuid4().hex[:12]
                logfile = logdir / (pid + ".log")
                logfile.touch(exist_ok=True)
                env = scrub_env(os.environ.copy())
                env.update(scrub_env(_venv_env()))
                env.setdefault("PYTHONUTF8", "1")
                env.setdefault("PYTHONIOENCODING", "utf-8")
                from app.platform_utils import build_windows_shell_argv, is_windows, win32_creationflags
                from app.tools.bwrap_sandbox import DEGRADED_FALLBACK_MARKER
                on_win = is_windows()
                unboxed_argv = build_windows_shell_argv(command) if on_win else [os.environ.get("SHELL") or "/bin/sh", "-lc", command]
                argv = unboxed_argv
                is_workspace_mode = bool(getattr(self, "_workspace_mode", False))
                requested_network = False
                sandbox_boxed = False
                if self.sandbox is not None and not on_win:
                    if hasattr(self.sandbox, "can_wrap"):
                        can_box = bool(self.sandbox.can_wrap(network=requested_network))
                    else:
                        can_box = bool(getattr(self.sandbox, "active", False))
                    if can_box:
                        try:
                            wrapped = self.sandbox.wrap(unboxed_argv, network=requested_network, cwd=self.workspace)
                            if wrapped and wrapped != unboxed_argv:
                                argv = wrapped
                                sandbox_boxed = True
                            elif wrapped:
                                argv = wrapped
                        except Exception:
                            argv = unboxed_argv
                            sandbox_boxed = False
                sandbox_degraded = bool(is_workspace_mode and not sandbox_boxed)
                kwargs = {
                    "cwd": str(self.workspace),
                    "env": env,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "stdin": subprocess.DEVNULL,
                    "shell": False,
                    "close_fds": True,
                }
                if on_win:
                    flags = win32_creationflags()
                    if flags:
                        kwargs["creationflags"] = flags
                else:
                    kwargs["start_new_session"] = True
                try:
                    p = subprocess.Popen(argv, **kwargs)
                except OSError:
                    if not sandbox_boxed:
                        raise
                    argv = unboxed_argv
                    sandbox_boxed = False
                    sandbox_degraded = bool(is_workspace_mode)
                    p = subprocess.Popen(argv, **kwargs)
                pump = threading.Thread(
                    target=_pump_process_output,
                    args=(p.stdout, logfile, MAX_LOG_BYTES),
                    name=f"nemo-bg-log-{pid}",
                    daemon=True,
                )
                pump.start()
                rec = {
                    "id": pid,
                    "session_id": sid,
                    "name": name or command[:80],
                    "command": command,
                    "process": p,
                    "pump_thread": pump,
                    "state": "running",
                    "started_at": time.time(),
                    "log": logfile,
                    "max_log_bytes": MAX_LOG_BYTES,
                    "sandbox_degraded": sandbox_degraded,
                }
                with _LOCK:
                    _PROCS[pid] = rec
                start_out = f"Uruchomiono proces {pid}; log: {logfile}"
                if sandbox_degraded:
                    start_out = f"{start_out}\n{DEGRADED_FALLBACK_MARKER}"
                return ToolResult(output=start_out)
            with _LOCK:
                rec = _PROCS.get(id)
                if not rec or (sid and rec.get("session_id") != sid):
                    return ToolResult.fail("Nieznany id procesu.")
                if action == "status":
                    st = _status(rec)
                    status_out = str(st)
                    if st.get("sandbox_degraded"):
                        from app.tools.bwrap_sandbox import DEGRADED_FALLBACK_MARKER
                        status_out = f"{status_out}\n{DEGRADED_FALLBACK_MARKER}"
                    return ToolResult(output=status_out)
                if action == "logs":
                    return ToolResult(output=_read_log_tail(rec["log"], log_lines))
                if action == "stop":
                    from app.platform_utils import is_windows, kill_process_tree_win32
                    on_win = is_windows()
                    p = rec["process"]
                    leader_already_exited = p.poll() is not None
                    try:
                        if not on_win:
                            os.killpg(p.pid, signal.SIGTERM)
                        elif not leader_already_exited:
                            if not kill_process_tree_win32(p.pid):
                                p.terminate()
                    except Exception:
                        pass
                    try:
                        p.wait(timeout=4)
                    except Exception:
                        pass
                    if not on_win:
                        time.sleep(0.75)
                    # Kill any child that ignored SIGTERM even if the group leader exited.
                    try:
                        if not on_win:
                            os.killpg(p.pid, signal.SIGKILL)
                        elif p.poll() is None:
                            if not kill_process_tree_win32(p.pid):
                                p.kill()
                    except Exception:
                        pass
                    rec["state"] = "stopped"
                    note = " (proces główny już zakończony; sprawdzono grupę potomną)" if leader_already_exited else ""
                    return ToolResult(output=f"Zatrzymano {id}.{note}")
            return ToolResult.fail("Nieznana akcja.")
        except Exception as e:
            return ToolResult.fail(f"background_process: {type(e).__name__}: {e}")
