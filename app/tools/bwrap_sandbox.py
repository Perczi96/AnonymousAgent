"""Optional bubblewrap (bwrap) isolation for Linux workspace mode (stdlib only)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, Any] | None = None

_SYSTEM_RO_DIRS = ("/usr", "/lib", "/lib64", "/bin", "/sbin")
_NETWORK_RO_PATHS = ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl")


def reset_cache() -> None:
    """Clear cached bwrap capability probe (intended for tests)."""
    global _STATUS_CACHE
    with _CACHE_LOCK:
        _STATUS_CACHE = None


def _probe_bwrap() -> dict[str, Any]:
    if not sys.platform.startswith("linux"):
        return {
            "supported_os": False,
            "available": False,
            "active": False,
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
            "binary": binary,
            "version": None,
            "reason": f"Nie udało się odczytać wersji bwrap: {type(exc).__name__}.",
        }

    # Quick smoke test detecting Ubuntu 24.04 AppArmor / disabled unprivileged userns.
    smoke_cmd = [
        binary,
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
    ]
    for d in _SYSTEM_RO_DIRS:
        if os.path.exists(d):
            smoke_cmd.extend(["--ro-bind", d, d])
    true_bin = "/bin/true" if os.path.exists("/bin/true") else "/usr/bin/true"
    smoke_cmd.extend(["--", true_bin])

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
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "binary": binary,
            "version": version,
            "reason": f"Smoke-test bwrap nie powiódł się: {type(exc).__name__}.",
        }

    if smoke.returncode != 0:
        err = (smoke.stderr or smoke.stdout or "").strip()
        err_l = err.lower()
        if any(tok in err_l for tok in ("permission denied", "operation not permitted", "apparmor", "uid map", "setting up uid")):
            reason = (
                "bwrap zainstalowany, ale system/AppArmor blokuje unprivileged user namespaces "
                f"(fallback): {err[:180]}"
            )
        else:
            reason = f"Smoke-test bwrap zakończył się kodem {smoke.returncode} (fallback): {err[:180]}"
        return {
            "supported_os": True,
            "available": False,
            "active": False,
            "binary": binary,
            "version": version,
            "reason": reason,
        }

    return {
        "supported_os": True,
        "available": True,
        "active": True,
        "binary": binary,
        "version": version,
        "reason": "Izolacja workspace przez bubblewrap (bwrap) jest aktywna i sprawna.",
    }


def get_bwrap_status(*, force_refresh: bool = False) -> dict[str, Any]:
    global _STATUS_CACHE
    with _CACHE_LOCK:
        if force_refresh or _STATUS_CACHE is None:
            _STATUS_CACHE = _probe_bwrap()
        return dict(_STATUS_CACHE)


def _is_under_system_dir(path: str) -> bool:
    for prefix in _SYSTEM_RO_DIRS:
        if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
            return True
    return False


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

    def wrap(self, argv: list[str], *, network: bool = False, cwd: Path | None = None) -> list[str]:
        status = get_bwrap_status()
        if not status.get("available") or not status.get("binary"):
            return list(argv)

        ws = Path(cwd).resolve() if cwd else self.workspace
        binary = str(status["binary"])
        cmd: list[str] = [
            binary,
            "--die-with-parent",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
        ]
        if not network:
            cmd.append("--unshare-net")

        for sys_dir in _SYSTEM_RO_DIRS:
            if os.path.exists(sys_dir):
                cmd.extend(["--ro-bind", sys_dir, sys_dir])

        # Expose active virtual environment read-only so python_execute/pip work without exposing $HOME or data/.
        ro_extras: list[str] = []
        for candidate in (self.venv_dir, Path(sys.prefix), Path(getattr(sys, "base_prefix", sys.prefix))):
            if candidate is None:
                continue
            try:
                resolved = str(Path(candidate).resolve())
            except OSError:
                continue
            if not resolved or not os.path.exists(resolved) or _is_under_system_dir(resolved):
                continue
            # Never expose root, user home directly, or app data directory.
            if resolved == "/" or resolved == str(Path.home().resolve()):
                continue
            if Path(resolved).name.lower() == "data":
                continue
            if resolved not in ro_extras and resolved != str(ws):
                ro_extras.append(resolved)
        for extra in ro_extras:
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
