"""Keep Nemo's autonomous browser windows behind the UI on X11 without minimizing them.

The guard uses EWMH's _NET_WM_STATE_BELOW. It deliberately does not minimize,
resize, activate tabs, or alter page viewports, so CDP screencast/BiDi capture
keeps a normal non-zero browser viewport. Foreground activation is reserved for
an explicit user request and is handled by raise_profile_windows().
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Iterable


def active_x11_window() -> str | None:
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return None
    try:
        result = subprocess.run(["xprop", "-root", "_NET_ACTIVE_WINDOW"], capture_output=True,
                                text=True, timeout=1.0, check=False)
        match = re.search(r"window id #\s*(0x[0-9a-fA-F]+)", result.stdout or "")
        return match.group(1) if match else None
    except (OSError, subprocess.SubprocessError):
        return None


def _windows() -> list[tuple[str, int]]:
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return []
    try:
        result = subprocess.run(["wmctrl", "-lpG"], capture_output=True, text=True,
                                timeout=1.5, check=False)
        rows: list[tuple[str, int]] = []
        for line in (result.stdout or "").splitlines():
            parts = line.split(None, 8)
            if len(parts) < 3:
                continue
            try:
                rows.append((parts[0], int(parts[2])))
            except (ValueError, IndexError):
                continue
        return rows
    except (OSError, subprocess.SubprocessError):
        return []


def _has_profile(pid: int, marker: str) -> bool:
    if not marker:
        return False
    try:
        raw = open(f"/proc/{int(pid)}/cmdline", "rb").read(65536)
        return marker.encode() in raw
    except (OSError, ValueError):
        return False


def _matching_windows(profile_marker: str, process_pid: int | None = None) -> list[str]:
    found = []
    for wid, pid in _windows():
        if (process_pid is not None and pid == int(process_pid)) or _has_profile(pid, profile_marker):
            found.append(wid)
    return found


def window_is_minimized(wid: str) -> bool:
    """Detect EWMH hidden / ICCCM iconic state without focusing the window."""
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return False
    try:
        result = subprocess.run(["xprop", "-id", wid, "_NET_WM_STATE", "WM_STATE"],
                                capture_output=True, text=True, timeout=1.0, check=False)
        state = (result.stdout or "").lower()
        return "_net_wm_state_hidden" in state or "iconicstate" in state or re.search(r"window state:\s*iconic\b", state) is not None
    except (OSError, subprocess.SubprocessError):
        return False


def profile_windows_minimized(profile_marker: str) -> list[str]:
    """Return worker window IDs currently hidden/minimized by the X11 WM."""
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return []
    return [wid for wid in _matching_windows(profile_marker) if window_is_minimized(wid)]


def _map_window_without_activation(wid: str) -> bool:
    """Ask X11 to map an iconic client without issuing an activation request."""
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return False
    try:
        import ctypes
        import ctypes.util
        libname = ctypes.util.find_library("X11")
        if not libname:
            return False
        x11 = ctypes.CDLL(libname)
        x11.XOpenDisplay.restype = ctypes.c_void_p
        display = x11.XOpenDisplay(None)
        if not display:
            return False
        try:
            x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XMapWindow(display, int(wid, 16))
            x11.XFlush(display)
            return True
        finally:
            x11.XCloseDisplay(display)
    except Exception:
        return False


def restore_profile_windows_in_background(profile_marker: str) -> list[str]:
    """Unminimize matching X11 windows, put them below Nemo, and preserve focus.

    xdotool windowmap maps an iconic X11 window without requesting activation;
    EWMH BELOW is applied immediately afterwards. The previously active Nemo
    window is restored only if the WM unexpectedly changed focus.
    """
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return []
    restored: list[str] = []
    active = active_x11_window()
    for wid in profile_windows_minimized(profile_marker):
        try:
            # Mapping avoids wmctrl -ia, which would deliberately steal focus.
            # Mark BELOW before mapping so the WM never presents the worker above Nemo.
            subprocess.run(["wmctrl", "-ir", wid, "-b", "add,below"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            mapped = _map_window_without_activation(wid)
            if not mapped:
                subprocess.run(["wmctrl", "-ir", wid, "-b", "remove,hidden,shaded"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            subprocess.run(["wmctrl", "-ir", wid, "-b", "remove,hidden,shaded"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            subprocess.run(["wmctrl", "-ir", wid, "-b", "add,below"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            time.sleep(0.04)
            if not window_is_minimized(wid):
                restored.append(wid)
        except (OSError, subprocess.SubprocessError):
            continue
    # Never activate the worker. If mapping changed active focus, put Nemo back.
    current_active = active_x11_window()
    live_windows = [wid for wid, _ in _windows()]
    active_match = next((wid for wid in live_windows if active and int(wid, 16) == int(active, 16)), None)
    same_active = bool(active and current_active and int(active, 16) == int(current_active, 16))
    if active_match and not same_active:
        try:
            subprocess.run(["wmctrl", "-ia", active_match], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=1.0, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    return restored


def guard_profile_windows(profile_marker: str, previous_active: str | None = None,
                          process_pid: int | None = None, settle_s: float = 1.0) -> list[str]:
    """Place matching worker windows below other apps and restore prior focus.

    This is intentionally a no-op outside X11 or when wmctrl is unavailable.
    The bounded polling handles delayed first-window creation and detached Tor
    launchers whose child PID differs from the launcher PID.
    """
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return []
    deadline = time.monotonic() + max(0.0, min(3.0, float(settle_s)))
    matched: list[str] = []
    while True:
        matched = _matching_windows(profile_marker, process_pid)
        if matched or time.monotonic() >= deadline:
            break
        time.sleep(0.08)
    for wid in matched:
        try:
            subprocess.run(["wmctrl", "-ir", wid, "-b", "add,below"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=1.0, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    # Do not reactivate the worker if it was the previously active window.
    if previous_active and previous_active not in matched:
        live = {wid for wid, _ in _windows()}
        if previous_active in live:
            try:
                subprocess.run(["wmctrl", "-ia", previous_active], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=1.0, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
    return matched


def raise_profile_windows(profile_marker: str) -> list[str]:
    """Remove the background hint and raise the worker only for explicit user action."""
    if os.name != "posix" or not os.environ.get("DISPLAY"):
        return []
    matched = _matching_windows(profile_marker)
    for wid in matched:
        try:
            subprocess.run(["wmctrl", "-ir", wid, "-b", "remove,below"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=1.0, check=False)
            subprocess.run(["wmctrl", "-ia", wid], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=1.0, check=False)
        except (OSError, subprocess.SubprocessError):
            pass
    return matched
