"""Optional bubblewrap (bwrap) isolation for Linux workspace mode (stdlib only)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import tempfile
from pathlib import Path
from typing import Any

_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, Any] | None = None

DEGRADED_FALLBACK_MARKER = "[sandbox: degraded fallback — command ran WITHOUT bwrap isolation]"

_SYSTEM_RO_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin")
_NETWORK_RO_PATHS = ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl")

_BWRAP_INIT_FAILURE_TOKENS = (
    "rtm_newaddr",
    "loopback",
    "setting up uid map",
    "uid map",
    "creating new namespace",
    "can't mount",
    "failed to mount",
    "cannot mount",
    "pivot_root",
    "operation not permitted",
    "permission denied",
    "apparmor",
    "unshare",
    "setns",
    "no permissions to create new namespace",
)


def parse_bwrap_info_fd(raw: bytes | str | None) -> int | None:
    """Return child PID from bwrap --info-fd JSON payload, or None if handshake did not occur."""
    if not raw:
        return None
    try:
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
        text = text.strip()
        if not text:
            return None
        data = json.loads(text)
        if isinstance(data, dict):
            pid = data.get("child-pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                return pid
    except Exception:
        return None
    return None


def is_bwrap_init_failure(stderr: str, stdout: str = "", returncode: int | None = None) -> bool:
    """Return True only when bwrap itself failed during namespace/mount/net init before exec."""
    if returncode == 0:
        return False
    combined = f"{stderr or ''}\n{stdout or ''}"
    for line in combined.splitlines():
        low = line.strip().lower()
        if low.startswith("bwrap:") or "bwrap: " in low:
            if any(tok in low for tok in _BWRAP_INIT_FAILURE_TOKENS):
                return True
            # bwrap itself emits diagnostics prefixed with "bwrap:" only before execing target.
            if any(k in low for k in ("execvp", "can't find", "failed to", "unable to", "error")):
                return True
    return False


def reset_cache() -> None:
    """Clear cached bwrap capability probe (intended for tests)."""
    global _STATUS_CACHE
    with _CACHE_LOCK:
        _STATUS_CACHE = None


def _is_under_system_dir(path: str) -> bool:
    for prefix in _SYSTEM_RO_DIRS:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


def _collect_ro_extras(workspace: Path, venv_dir: Path | None = None) -> list[str]:
    ro_extras: list[str] = []
    ws_str = str(workspace)
    try:
        home_str = str(Path.home().resolve())
    except OSError:
        home_str = ""
    for candidate in (venv_dir, Path(sys.prefix), Path(getattr(sys, "base_prefix", sys.prefix))):
        if candidate is None:
            continue
        try:
            resolved = str(Path(candidate).resolve())
        except OSError:
            continue
        if not resolved or not os.path.exists(resolved) or _is_under_system_dir(resolved):
            continue
        # Never expose root, user home directly, or app data directory.
        if resolved == "/" or (home_str and resolved == home_str):
            continue
        if Path(resolved).name.lower() == "data":
            continue
        if resolved not in ro_extras and resolved != ws_str:
            ro_extras.append(resolved)
    return ro_extras


def _build_bwrap_argv(
    binary: str,
    workspace: Path,
    argv: list[str],
    *,
    network: bool = False,
    venv_dir: Path | None = None,
    info_fd: int | None = None,
) -> list[str]:
    ws = Path(workspace).resolve()
    cmd: list[str] = [
        binary,
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
    ]
    if info_fd is not None:
        cmd.extend(["--info-fd", str(int(info_fd))])
    if not network:
        cmd.append("--unshare-net")

    for sys_dir in _SYSTEM_RO_DIRS:
        if os.path.exists(sys_dir):
            cmd.extend(["--ro-bind", sys_dir, sys_dir])

    for extra in _collect_ro_extras(ws, venv_dir=venv_dir):
        cmd.extend(["--ro-bind", extra, extra])

    if network:
        for net_path in _NETWORK_RO_PATHS:
            if os.path.exists(net_path):
                cmd.extend(["--ro-bind", net_path, net_path])

    cmd.extend([
        "--tmpfs", "/tmp",
        "--dev", "/dev",
        "--proc", "/proc",
        "--bind", str(ws), str(ws),
        "--chdir", str(ws),
        "--setenv", "HOME", str(ws),
        "--",
        *list(argv),
    ])
    return cmd


def _run_smoke(binary: str, ws: Path, *, network: bool) -> tuple[bool, str]:
    true_bin = "/bin/true" if os.path.exists("/bin/true") else "/usr/bin/true"
    smoke_cmd = _build_bwrap_argv(binary, ws, [true_bin], network=network)
    try:
        smoke = subprocess.run(
            smoke_cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return False, f"{type(exc).__name__}"
    if smoke.returncode == 0:
        return True, ""
    err = (smoke.stderr or smoke.stdout or "").strip()
    return False, f"rc={smoke.returncode}: {err[:200]}"


def _format_failure_reason(label: str, err: str) -> str:
    err_l = (err or "").lower()
    if "rtm_newaddr" in err_l or "loopback" in err_l:
        return (
            f"bwrap nie może utworzyć izolacji sieciowej ({label}, błąd netns/RTM_NEWADDR): {err[:180]}"
        )
    if any(tok in err_l for tok in ("permission denied", "operation not permitted", "apparmor", "uid map", "setting up uid")):
        return (
            f"bwrap zainstalowany, ale system/AppArmor blokuje unprivileged user namespaces ({label}, fallback): {err[:180]}"
        )
    return f"Smoke-test bwrap nie powiódł się ({label}, fallback): {err[:180]}"


def _probe_bwrap() -> dict[str, Any]:
    if not sys.platform.startswith("linux"):
        return {
            "supported_os": False,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": False,
            "binary": None,
            "version": None,
            "reason": "Izolacja bubblewrap jest dostępna wyłącznie na Linuxie (tryb fallback).",
        }

    binary = shutil.which("bwrap")
    if not binary:
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": False,
            "binary": None,
            "version": None,
            "reason": "Nie znaleziono binarki bwrap w PATH (tryb fallback bez izolacji namespace).",
        }

    version: str | None = None
    try:
        ver_proc = subprocess.run(
            [binary, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        raw_ver = (ver_proc.stdout or ver_proc.stderr or "").strip()
        if raw_ver:
            version = raw_ver.splitlines()[0][:120]
    except Exception as exc:
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": False,
            "binary": binary,
            "version": None,
            "reason": f"Nie udało się odczytać wersji bwrap: {type(exc).__name__}.",
        }

    try:
        with tempfile.TemporaryDirectory(prefix="nemo_bwrap_probe_") as tmp_dir:
            ws = Path(tmp_dir).resolve()
            no_net_ok, no_net_err = _run_smoke(binary, ws, network=False)
            with_net_ok, with_net_err = _run_smoke(binary, ws, network=True)
    except Exception as exc:
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": False,
            "binary": binary,
            "version": version,
            "reason": f"Smoke-test bwrap nie powiódł się: {type(exc).__name__}.",
        }

    if not no_net_ok:
        # Honest reporting: never claim active=True when network=False commands cannot be sandboxed.
        if with_net_ok:
            reason = (
                _format_failure_reason("network=False", no_net_err)
                + " Tryb network=True pozostaje dostępny (izolacja plików bez --unshare-net)."
            )
        else:
            reason = _format_failure_reason("network=False & network=True", no_net_err or with_net_err)
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": with_net_ok,
            "binary": binary,
            "version": version,
            "reason": reason,
        }

    reason = "Izolacja workspace przez bubblewrap (bwrap) jest aktywna i sprawna."
    if not with_net_ok:
        reason = (
            "Izolacja workspace (network=False) przez bwrap jest aktywna, "
            f"ale profil network=True nie przeszedł smoke-testu: {with_net_err[:120]}"
        )
    return {
        "supported_os": True,
        "available": True,
        "active": True,
        "network_isolation_available": True,
        "network_sandbox_available": with_net_ok,
        "binary": binary,
        "version": version,
        "reason": reason,
    }


def get_bwrap_status(*, force_refresh: bool = False) -> dict[str, Any]:
    global _STATUS_CACHE
    with _CACHE_LOCK:
        if force_refresh or _STATUS_CACHE is None:
            _STATUS_CACHE = _probe_bwrap()
        return dict(_STATUS_CACHE)


def localize_bwrap_status(status: dict[str, Any], lang: str = "pl") -> dict[str, Any]:
    """Return a copy of bwrap status with user-facing reason localized to 'pl' or 'en'."""
    out = dict(status or {})
    if str(lang or "pl").strip().lower() != "en":
        return out
    reason = str(out.get("reason") or "")
    low = reason.lower()
    if not out.get("supported_os", True):
        out["reason"] = "Bubblewrap isolation is available only on Linux (fallback mode)."
    elif not out.get("binary"):
        out["reason"] = "bwrap binary not found in PATH (fallback mode without namespace isolation)."
    elif out.get("active"):
        if out.get("network_sandbox_available"):
            out["reason"] = "Bubblewrap (bwrap) workspace isolation is active and healthy."
        else:
            out["reason"] = "Bubblewrap (bwrap) workspace isolation (network=False) is active, but the network=True profile failed its smoke test."
    elif "rtm_newaddr" in low or "loopback" in low:
        suffix = " network=True mode remains available (filesystem isolation without --unshare-net)." if out.get("network_sandbox_available") else ""
        out["reason"] = f"bwrap cannot create network isolation (netns/RTM_NEWADDR error).{suffix}"
    elif "apparmor" in low or "user namespaces" in low:
        out["reason"] = "bwrap is installed, but the OS/AppArmor blocks unprivileged user namespaces (fallback mode)."
    elif reason:
        out["reason"] = "bwrap smoke test failed (fallback mode without namespace isolation)."
    return out


class BwrapWorkspaceSandbox:
    """Drop-in sandbox wrapper matching nanomuse's `.active` / `.wrap()` contract."""

    blocks_network: bool = True

    def __init__(self, workspace: Path, *, venv_dir: Path | None = None):
        self.workspace = Path(workspace).resolve()
        self.venv_dir = Path(venv_dir).resolve() if venv_dir else None

    @property
    def status(self) -> dict[str, Any]:
        return get_bwrap_status()

    @property
    def active(self) -> bool:
        return bool(get_bwrap_status().get("available"))

    @property
    def has_any_profile(self) -> bool:
        """True when at least one isolation profile (network=False or network=True) is usable."""
        return bool(self.can_wrap(network=False) or self.can_wrap(network=True))

    def can_wrap(self, *, network: bool = False) -> bool:
        status = get_bwrap_status()
        if not status.get("binary"):
            return False
        if network:
            return bool(status.get("network_sandbox_available"))
        return bool(status.get("network_isolation_available"))

    def wrap(
        self,
        argv: list[str],
        *,
        network: bool = False,
        cwd: Path | None = None,
        info_fd: int | None = None,
    ) -> list[str]:
        status = get_bwrap_status()
        binary = status.get("binary")
        if not binary or not self.can_wrap(network=network):
            return list(argv)
        ws = Path(cwd).resolve() if cwd else self.workspace
        return _build_bwrap_argv(
            str(binary),
            ws,
            list(argv),
            network=network,
            venv_dir=self.venv_dir,
            info_fd=info_fd,
        )
