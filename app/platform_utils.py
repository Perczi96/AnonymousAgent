"""Cross-platform helpers for Windows/Linux portability (stdlib only)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

_WIN_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_WIN_FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def is_windows() -> bool:
    """Return True on Windows (also respects mocked sys.platform == 'win32')."""
    return os.name == "nt" or sys.platform == "win32"


def win32_creationflags() -> int:
    """Return CREATE_NEW_PROCESS_GROUP flag on Windows (0 on POSIX)."""
    if not is_windows():
        return 0
    return int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200))


def build_windows_shell_argv(command: str, *, prefer_powershell: bool = True) -> list[str]:
    """Build a UTF-8 safe Windows shell argv without referencing /bin/bash."""
    cmd_text = str(command or "")
    if prefer_powershell:
        ps_bin = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh")
        if ps_bin:
            utf8_prefix = (
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            )
            return [ps_bin, "-NoProfile", "-NonInteractive", "-Command", utf8_prefix + cmd_text]
    comspec = os.environ.get("COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
    return [comspec, "/d", "/s", "/c", f"chcp 65001 >nul & {cmd_text}"]


def kill_process_tree_win32(pid: int, *, timeout: float = 5.0) -> bool:
    """Forcefully terminate a Windows process and all its descendants via taskkill."""
    try:
        target_pid = int(pid)
    except (TypeError, ValueError):
        return False
    if target_pid <= 0:
        return False
    try:
        proc = subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(target_pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=max(1.0, float(timeout)),
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def is_windows_drive_path(raw: str) -> bool:
    """Return True if raw string starts with a Windows drive prefix like C:\\ or D:/."""
    return bool(_WIN_DRIVE_RE.match(str(raw or "").strip()))


def is_safe_windows_filename(name: str) -> bool:
    """Validate a single filename component against Windows filesystem restrictions."""
    text = str(name or "")
    if not text or text in (".", ".."):
        return False
    if text[-1] in (" ", "."):
        return False
    if _WIN_FORBIDDEN_CHARS_RE.search(text):
        return False
    stem = text.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        return False
    return True


def sanitize_windows_segment(name: str, fallback: str = "item") -> str:
    """Sanitize a filename segment so it is valid on both POSIX and Windows."""
    cleaned = _WIN_FORBIDDEN_CHARS_RE.sub("_", str(name or "")).strip(" .")
    if not cleaned:
        return fallback
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def has_path_traversal_any_os(raw: str) -> bool:
    """Detect '..' traversal across both POSIX '/' and Windows '\\' separators."""
    normalized = str(raw or "").replace("\\", "/")
    return any(part == ".." for part in normalized.split("/"))
