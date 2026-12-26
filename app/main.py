from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from contextlib import contextmanager
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_LINUX = sys.platform.startswith("linux")

try:
    import ctypes
    from ctypes import wintypes  # type: ignore[attr-defined]
except Exception:
    import ctypes  # type: ignore[assignment]
    import types as _types
    wintypes = _types.SimpleNamespace(  # type: ignore[assignment]
        DWORD=ctypes.c_ulong, HANDLE=ctypes.c_void_p, BOOL=ctypes.c_int,
        LPCWSTR=ctypes.c_wchar_p, LPWSTR=ctypes.c_wchar_p,
        LPARAM=ctypes.c_ssize_t, HWND=ctypes.c_void_p,
    )

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
LOG_FILE = ROOT / "data" / "app.log"
RUNTIME_FILE = ROOT / "data" / "runtime.json"
READY_URL_FILE = ROOT / "data" / "ready_url.txt"
# Lock: najpierw katalog profilu, fallback do per-user TEMP (zawsze zapisywalny,
# nawet gdy plik w LOCALAPPDATA ma ACL z procesu z elewacją).
import tempfile as _tempfile

def _pick_lock_file() -> Path:
    try:
        lad = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        d = Path(lad) / "AnonymousAgent"
        d.mkdir(parents=True, exist_ok=True)
        p = d / "app.lock"
        # test zapisu
        with open(p, "a+b"):
            pass
        return p
    except Exception:
        pass
    try:
        import getpass
        u = getpass.getuser()
    except Exception:
        u = str(os.getuid()) if hasattr(os, "getuid") else "user"
    return Path(_tempfile.gettempdir()) / f"anonymous_agent_{u}.lock"

try:
    LOCK_FILE = _pick_lock_file()
except Exception:
    LOCK_FILE = ROOT / "data" / "app.lock"


def rotate_log_if_needed(path: Path, max_bytes: int = 2 * 1024 * 1024, backups: int = 1) -> None:
    """Rotacja logu: przy przekroczeniu max_bytes przesuń path -> path.1 (stary .1 kasowany)."""
    try:
        if not path.exists():
            return
        if path.stat().st_size < max_bytes:
            return
        for i in range(backups, 0, -1):
            src = path.with_name(path.name + (f".{i}" if i > 1 else ".1"))
            dst = path.with_name(path.name + f".{i + 1}" if i < backups else path.name + ".1")
            if i == backups:
                try:
                    src.unlink()
                except Exception:
                    pass
            else:
                try:
                    if src.exists():
                        src.replace(dst)
                except Exception:
                    pass
        path.replace(path.with_name(path.name + ".1"))
    except Exception:
        pass


def log(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        rotate_log_if_needed(LOG_FILE, max_bytes=2 * 1024 * 1024, backups=1)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(msg.rstrip() + "\n")
    except Exception:
        pass
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:
        pass


@contextmanager
def _startup_lock(timeout: float = 40.0):
    """Serialize launcher startup so parallel shortcut clicks do not start duplicates."""
    global LOCK_FILE
    f = None
    last_err = None
    for path in (LOCK_FILE, Path(_tempfile.gettempdir()) / f"anonymous_agent_lock_{os.getpid()}.tmp"):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            f = open(path, "a+b")
            LOCK_FILE = path
            break
        except PermissionError as e:
            last_err = e
        except OSError as e:
            last_err = e
    if f is None:
        # Ostateczny fallback: lock w katalogu głównym bez uprawnień – ignoruj błąd,
        # health-check poniżej i tak wykryje działającą instancję.
        log(f"lock niedostępny ({last_err}); kontynuuję bez locka (health-check zabezpiecza)")
        yield
        return
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.time() + timeout
            locked = False
            while time.time() < deadline:
                try:
                    if f.tell() != 0:
                        f.seek(0)
                    if f.read(1) == b"":
                        f.seek(0)
                        f.write(b"0")
                        f.flush()
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    time.sleep(0.2)
            if not locked:
                raise TimeoutError("lock timeout")
        else:
            import fcntl  # type: ignore

            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt

                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
            else:
                import fcntl  # type: ignore

                try:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
        finally:
            try:
                f.close()
            except Exception:
                pass


def _find_free_port(host: str = "127.0.0.1", start_port: int | None = None) -> int:
    """Find a free TCP port; optionally scan upward from a preferred port."""
    if start_port is None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, 0))
            return int(s.getsockname()[1])
    start=max(1,min(65535,int(start_port)))
    for candidate in range(start,65536):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host,candidate))
            return candidate
        except OSError:
            continue
    raise OSError(f"Brak wolnego portu TCP od {start} wzwyż na {host}")

def resolve_ui_window_mode(argv=None, environ=None, settings=None) -> str:
    """Resolve app/tab mode: CLI > environment > persisted setting > app default."""
    argv = list(sys.argv[1:] if argv is None else argv)
    environ = os.environ if environ is None else environ
    settings = settings if isinstance(settings, dict) else {}
    if "--app-mode" in argv:
        return "app"
    if "--tab-mode" in argv:
        return "tab"
    for i, arg in enumerate(argv):
        if arg.startswith("--window-mode="):
            value = arg.split("=", 1)[1].strip().lower()
            if value in ("app", "tab"):
                return value
        if arg == "--window-mode" and i + 1 < len(argv):
            value = str(argv[i + 1]).strip().lower()
            if value in ("app", "tab"):
                return value
    env_mode = str(environ.get("NEMO_WINDOW_MODE", "")).strip().lower()
    if env_mode in ("app", "tab"):
        return env_mode
    stored = str(settings.get("ui_window_mode", "app")).strip().lower()
    return stored if stored in ("app", "tab") else "app"


def build_browser_launch_args(browser: str, url: str, user_data_dir: str,
                              window_mode: str = "app", cdp_port: int = 9222) -> list[str]:
    """Build portable Chromium-family flags for Linux and Windows."""
    mode = window_mode if window_mode in ("app", "tab") else "app"
    args = [
        browser,
        f"--remote-debugging-port={int(cdp_port)}",
        f"--user-data-dir={user_data_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if mode == "app":
        app_url = url + ("&" if "?" in url else "?") + "nemo_app=1"
        args.extend(["--window-size=1280,820", f"--app={app_url}"])
    else:
        args.append(url)
    return args


def _configured_window_mode() -> str:
    try:
        cfg = json.loads((ROOT / "data" / "app_settings.json").read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    return resolve_ui_window_mode(settings=cfg)


def _cdp_has_window_mode(url: str, window_mode: str) -> bool:
    """Avoid duplicate Nemo windows across shortcut clicks and exit-code-42 restarts."""
    try:
        req = urllib.request.Request("http://127.0.0.1:9222/json/list")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            targets = json.loads(resp.read().decode("utf-8", errors="replace"))
        expected = "nemo_app=1" if window_mode == "app" else "nemo_app=1"
        for target in targets or []:
            if not isinstance(target, dict) or target.get("type") != "page":
                continue
            target_url = str(target.get("url") or "")
            if window_mode == "app" and expected in target_url:
                return True
            if window_mode == "tab" and url.rstrip("/") == target_url.rstrip("/"):
                return True
        return False
    except Exception:
        return False


def _port_available(port: int, host: str) -> bool:
    # Do not set SO_REUSEADDR here: it can make a probe misleading when a
    # previous listener is still bound. This is only a probe, not a reservation.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, int(port)))
        return True
    except OSError:
        return False


def _listener_processes(port: int) -> list[tuple[int, str, str]]:
    """Return listener PID/cmdline/cwd without touching unrelated processes."""
    found: list[tuple[int, str, str]] = []
    if not IS_LINUX:
        return found
    try:
        out=subprocess.run(["ss","-ltnp"],capture_output=True,text=True,timeout=2,check=False).stdout
        for line in out.splitlines():
            if f":{int(port)}" not in line or "LISTEN" not in line:
                continue
            for match in __import__("re").finditer(r"pid=(\d+)",line):
                pid=int(match.group(1))
                try:
                    cmd=Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\\0",b" ").decode(errors="replace").strip()
                    cwd=str(Path(f"/proc/{pid}/cwd").resolve())
                    found.append((pid,cmd,cwd))
                except Exception:
                    found.append((pid,"<unreadable>",""))
    except Exception as exc:
        log(f"Nie mogę ustalić właściciela portu {port}: {exc}")
    return found


def _is_nemo_listener(item: tuple[int, str, str]) -> bool:
    pid,cmd,cwd=item
    return cwd==str(ROOT) and ("app.main" in cmd or "nemo_direct_server.py" in cmd)


def _cleanup_stale_nemo_listener(port: int) -> bool:
    """Terminate only an unresponsive Nemo process in this exact project folder."""
    cleaned=False
    for item in _listener_processes(port):
        pid,cmd,cwd=item
        if not _is_nemo_listener(item) or pid==os.getpid():
            continue
        lan_ip=_lan_ip()
        lan_url=f"https://{lan_ip}:{port}/"
        local_ok=False
        for local_port in range(port+1,min(port+32,65536)):
            if _is_healthy(f"http://127.0.0.1:{local_port}/",timeout=0.6):
                local_ok=True;break
        if local_ok and _is_healthy(lan_url,timeout=0.8,allow_auth_required=_lan_pin_enabled_from_settings()):
            log(f"Port {port} zajmuje działający Nemo (PID {pid}, local HTTP {local_port}); pozostawiam proces bez zmian.")
            continue
        log(f"Port {port} zajmuje nieodpowiadający stary Nemo (PID {pid}); kończę bezpiecznie. CMD={cmd[:180]}")
        try:
            os.kill(pid, __import__("signal").SIGTERM)
            deadline=time.time()+2.5
            while time.time()<deadline and Path(f"/proc/{pid}").exists():time.sleep(0.1)
            if Path(f"/proc/{pid}").exists():
                os.kill(pid,__import__("signal").SIGKILL)
            cleaned=True
        except Exception as exc:
            log(f"Nie udało się zakończyć starego Nemo PID {pid}: {exc}")
    return cleaned


def _startup_network_settings() -> tuple[int, str]:
    try:
        cfg=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8"))
        network=cfg.get("app_network") or {}
    except Exception:
        network={}
    try:
        desired=int(os.environ.get("ANONYMOUS_AGENT_PORT") or network.get("port") or 8765)
    except (TypeError, ValueError):
        desired=8765
        log("Nieprawidłowy ANONYMOUS_AGENT_PORT; używam domyślnego 8765.")
    # The LAN toggle is the single source of truth; no environment override can expose the app.
    host = "0.0.0.0" if network.get("lan_enabled", False) else "127.0.0.1"
    if desired<1 or desired>65535: desired=8765
    if _port_available(desired,host): return desired,host
    owners=_listener_processes(desired)
    if owners:
        for pid,cmd,cwd in owners:
            log(f"Port {desired} zajęty; właściciel PID={pid}, cwd={cwd or '?'} CMD={cmd[:180]}")
    else:
        log(f"Port {desired} zajęty, ale nie udało się ustalić właściciela (możliwy proces zombie/ACL).")
    _cleanup_stale_nemo_listener(desired)
    if _port_available(desired,host):
        log(f"Port {desired} zwolniony po czyszczeniu starej instancji Nemo; używam portu docelowego.")
        return desired,host
    fallback=_find_free_port(host)
    log(f"Port {desired} nadal zajęty przez inny proces; uruchamiam bezpieczny fallback {fallback}. LAN HTTPS będzie dostępny na tym porcie. Zmień port po zwolnieniu {desired}.")
    return fallback,host


def _wait_for_port(port: int, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.35):
                return True
        except OSError:
            time.sleep(0.25)
    return False


# --- Windows diagnostics and browser opening helpers ---

CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
SW_SHOWNORMAL = 1
TOKEN_QUERY = 0x0008
TOKEN_DUPLICATE = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
COINIT_APARTMENTTHREADED = 0x2


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


def collect_windows_diagnostics() -> dict:
    info: dict = {
        "cwd": os.getcwd(),
        "in_job": None,
        "is_admin": None,
        "avail_ram_mb": None,
        "avail_commit_mb": None,
        "mem_load_pct": None,
    }
    if os.name != "nt":
        info["os"] = "linux"
        # Linux: realne wartości z /proc/meminfo (MemAvailable/MemTotal/SwapFree)
        try:
            vals = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2:
                        vals[parts[0].rstrip(":")] = int(parts[1]) * 1024  # kB -> bajty
            total = vals.get("MemTotal", 0)
            avail = vals.get("MemAvailable", vals.get("MemFree", 0))
            swap_free = vals.get("SwapFree", 0)
            info["avail_ram_mb"] = avail // (1024 * 1024)
            info["total_ram_mb"] = total // (1024 * 1024)
            info["swap_free_mb"] = swap_free // (1024 * 1024)
            # Backward-compatible numeric field; startup logging labels Linux as swap.
            info["avail_commit_mb"] = swap_free // (1024 * 1024)
            info["mem_load_pct"] = int(round(100.0 * (total - avail) / total)) if total else None
            info["os"] = "linux"
        except Exception as exc:
            info["diag_error"] = repr(exc)
        return info
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        mem = MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            info["avail_ram_mb"] = mem.ullAvailPhys // (1024 * 1024)
            info["avail_commit_mb"] = mem.ullAvailPageFile // (1024 * 1024)
            info["mem_load_pct"] = mem.dwMemoryLoad
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        kernel32.IsProcessInJob.restype = wintypes.BOOL
        in_job = wintypes.BOOL(False)
        if kernel32.IsProcessInJob(kernel32.GetCurrentProcess(), None, ctypes.byref(in_job)):
            info["in_job"] = bool(in_job.value)
        shell32.IsUserAnAdmin.restype = wintypes.BOOL
        info["is_admin"] = bool(shell32.IsUserAnAdmin())
    except Exception as exc:
        info["diag_error"] = repr(exc)
    return info


def build_clean_user_env() -> dict[str, str]:
    if os.name != "nt":
        return dict(os.environ)
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        userenv = ctypes.WinDLL("userenv", use_last_error=True)

        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        userenv.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
        userenv.CreateEnvironmentBlock.restype = wintypes.BOOL
        userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
        userenv.DestroyEnvironmentBlock.restype = wintypes.BOOL

        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY | TOKEN_DUPLICATE, ctypes.byref(token)):
            raise OSError("OpenProcessToken failed")
        env_ptr = ctypes.c_void_p()
        try:
            if not userenv.CreateEnvironmentBlock(ctypes.byref(env_ptr), token, False):
                raise OSError("CreateEnvironmentBlock failed")
            env: dict[str, str] = {}
            addr = env_ptr.value
            while addr:
                entry = ctypes.wstring_at(addr)
                if not entry:
                    break
                addr += (len(entry) + 1) * ctypes.sizeof(ctypes.c_wchar)
                if "=" in entry and not entry.startswith("="):
                    k, v = entry.split("=", 1)
                    env[k] = v
            if env:
                return env
        finally:
            if env_ptr.value:
                userenv.DestroyEnvironmentBlock(env_ptr)
            kernel32.CloseHandle(token)
    except Exception as exc:
        log(f"browser open: clean env fallback: {exc!r}")

    cleaned = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("PYTHON", "VIRTUAL_ENV", "WEBVIEW2", "QT_"))
    }
    if "PATH" in cleaned:
        parts = [p for p in cleaned["PATH"].split(";") if ".venv" not in p.lower()]
        cleaned["PATH"] = ";".join(parts)
    return cleaned


def _get_process_exe_name(pid: int) -> str:
    if os.name != "nt" or not pid:
        return ""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value).lower()
            return ""
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return ""


def list_visible_chrome_windows() -> list[tuple[int, int, str]]:
    if os.name != "nt":
        return []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        results: list[tuple[int, int, str]] = []

        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                class_buf = ctypes.create_unicode_buffer(64)
                user32.GetClassNameW(hwnd, class_buf, 64)
                if class_buf.value != "Chrome_WidgetWin_1":
                    return True
                title_len = user32.GetWindowTextLengthW(hwnd)
                if title_len == 0:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if _get_process_exe_name(pid.value) == "chrome.exe":
                    title_buf = ctypes.create_unicode_buffer(title_len + 1)
                    user32.GetWindowTextW(hwnd, title_buf, title_len + 1)
                    results.append((int(hwnd), int(pid.value), title_buf.value))
            except Exception:
                pass
            return True

        user32.EnumWindows(EnumWindowsProc(callback), 0)
        return results
    except Exception:
        return []


def _wait_for_chrome_window(windows_before: set[int], timeout_s: float = 8.0, proc: subprocess.Popen | None = None) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None:
            try:
                rc = proc.poll()
                if rc is not None and rc != 0:
                    log(f"browser open: chrome.exe exited early rc={rc} (0x{(rc & 0xFFFFFFFF):08X})")
                    return False
            except Exception:
                pass
        try:
            current = list_visible_chrome_windows()
            current_hwnds = {hwnd for hwnd, _, _ in current}
            new_hwnds = current_hwnds - windows_before
            if new_hwnds:
                log(f"browser open: detected new visible Chrome window(s): {len(new_hwnds)}")
                return True
            # If Chrome was already open, opening a tab in existing window may not create a new HWND.
            if windows_before and current and (proc is None or (proc.poll() == 0)):
                if time.monotonic() > deadline - max(1.0, timeout_s - 2.5):
                    log(f"browser open: Chrome windows already present ({len(current)}), assuming tab opened")
                    return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _popen_gui_safe(cmd: list[str], cwd: str | None, env: dict[str, str] | None) -> subprocess.Popen:
    si = None
    try:
        si = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = SW_SHOWNORMAL
    except Exception:
        si = None
    for flags in (CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, 0):
        try:
            return subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                shell=False,
                close_fds=True,
                creationflags=flags,
                startupinfo=si,
            )
        except PermissionError:
            continue
        except Exception:
            if flags == 0:
                raise
    raise RuntimeError("Failed to start GUI process")


def _find_chrome_exe() -> str | None:
    try:
        candidates = []
        for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
        for p in candidates:
            if p and os.path.exists(p):
                return p
    except Exception:
        pass
    return None


def _shellexecute_in_sta_thread(url: str) -> int:
    result_box = [0]

    def worker():
        try:
            ole32 = ctypes.WinDLL("ole32", use_last_error=True)
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            shell32.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            hr = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
            try:
                ret = shell32.ShellExecuteW(None, "open", url, None, None, SW_SHOWNORMAL)
                result_box[0] = int(ret or 0)
            finally:
                if hr in (0, 1):
                    ole32.CoUninitialize()
        except Exception as e:
            log(f"browser open: ShellExecuteW STA worker failed: {e}")

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=5.0)
    return result_box[0]


def _count_chrome_processes() -> int | None:
    try:
        if os.name != "nt":
            return None
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq chrome.exe", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=flags,
        )
        out = (r.stdout or "") + "\n" + (r.stderr or "")
        count = 0
        for line in out.splitlines():
            if "chrome.exe" in line.lower():
                count += 1
        return count
    except Exception:
        return None


def _open_in_browser(url: str) -> bool:
    """Open URL in browser on Windows with diagnostics and cleaner process context."""
    try:
        if os.name != "nt":
            import webbrowser
            return bool(webbrowser.open(url, new=2))

        # Give system a brief moment after server startup on low-RAM machines.
        try:
            time.sleep(0.8)
        except Exception:
            pass

        log(f"browser open diag: {collect_windows_diagnostics()}")
        clean_env = build_clean_user_env()
        userprofile = clean_env.get("USERPROFILE") or os.environ.get("USERPROFILE") or "C:\\"
        windows_before = {hwnd for hwnd, _, _ in list_visible_chrome_windows()}
        log(f"browser open: visible Chrome windows before={len(windows_before)} chrome_processes={_count_chrome_processes()}")

        # 1) explorer.exe - delegates URL handling to the shell in a clean context.
        try:
            explorer = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "explorer.exe")
            _popen_gui_safe([explorer, url], cwd=userprofile, env=clean_env)
            log("browser open: explorer.exe launched")
            if _wait_for_chrome_window(windows_before, timeout_s=8.0):
                log("browser open: explorer.exe -> visible Chrome window confirmed")
                return True
            log("browser open: explorer.exe did not confirm visible Chrome window in time")
        except Exception as e:
            log(f"browser open: explorer.exe failed: {e}")

        # 2) Direct Chrome with clean env/cwd and logging for diagnostics.
        chrome_exe = _find_chrome_exe()
        if chrome_exe:
            chrome_log = str((ROOT / "data" / "chrome_debug.log").resolve())
            try:
                (ROOT / "data").mkdir(parents=True, exist_ok=True)
                cmd = [
                    chrome_exe,
                    "--new-window",
                    "--enable-logging",
                    "--v=1",
                    f"--log-file={chrome_log}",
                    url,
                ]
                proc = _popen_gui_safe(cmd, cwd=os.path.dirname(chrome_exe), env=clean_env)
                log(f"browser open: chrome.exe launched pid={getattr(proc, 'pid', None)} log={chrome_log}")
                if _wait_for_chrome_window(windows_before, timeout_s=9.0, proc=proc):
                    log("browser open: chrome.exe -> visible Chrome window confirmed")
                    return True
                log(f"browser open: chrome.exe no visible window confirmed (check {chrome_log})")
            except Exception as e:
                log(f"browser open: chrome.exe failed: {e}")

        # 3) ShellExecuteW in STA thread
        try:
            ret = _shellexecute_in_sta_thread(url)
            log(f"browser open: ShellExecuteW STA ret={ret}")
            if ret > 32 and _wait_for_chrome_window(windows_before, timeout_s=7.0):
                log("browser open: ShellExecuteW STA -> visible Chrome window confirmed")
                return True
        except Exception as e:
            log(f"browser open: ShellExecuteW STA failed: {e}")

        # 4) os.startfile fallback
        try:
            os.startfile(url)  # type: ignore[attr-defined]
            log("browser open: os.startfile ok")
            if _wait_for_chrome_window(windows_before, timeout_s=6.0):
                return True
        except Exception as e:
            log(f"browser open: os.startfile failed: {e}")

    except Exception as e:
        log(f"open_in_browser failed: {e}")

    log("browser open: no confirmed visible browser window")
    return False


# --- runtime and server helpers ---

def _read_runtime() -> dict | None:
    try:
        if RUNTIME_FILE.exists():
            data = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        return None
    return None


def _read_runtime_url() -> str | None:
    data = _read_runtime() or {}
    url = data.get("url")
    if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
        return url.rstrip("/") + "/"
    return None


def _lan_pin_enabled_from_settings() -> bool:
    try:
        data=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8"))
        return bool((data.get("app_network") or {}).get("pin_hash"))
    except Exception:
        return False


def _is_healthy(url: str, timeout: float = 2.0, allow_auth_required: bool = False) -> bool:
    try:
        req = urllib.request.Request(url.rstrip("/") + "/api/health", headers={"Accept": "application/json"})
        context = None
        if url.lower().startswith("https://"):
            import ssl
            context = ssl._create_unverified_context()
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except urllib.error.HTTPError as exc:
        if allow_auth_required and exc.code == 401:
            try:
                body = exc.read(2048)
                return b'"error":"lan_pin_required"' in body or b'"error": "lan_pin_required"' in body
            except Exception:
                return False
        return False
    except Exception:
        return False


def _runtime_lan_url() -> str | None:
    try:
        data=json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        return str(data.get("lan_url") or "") or None
    except Exception:
        return None


def _lan_enabled_from_settings() -> bool:
    try:
        data=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8"))
        return bool((data.get("app_network") or {}).get("lan_enabled",False))
    except Exception:
        return False


def _healthy_runtime_url(retries: int = 3, delay: float = 0.4) -> str | None:
    url = _read_runtime_url()
    lan_enabled=_lan_enabled_from_settings()
    lan_url=_runtime_lan_url()
    # Runtime marker may be lost/stale after a crash. Detect the configured
    # listener pair directly before spawning another instance.
    if not url and lan_enabled:
        try:
            cfg=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8"))
            port=int((cfg.get("app_network") or {}).get("port") or 8765)
        except Exception:port=8765
        candidate_lan=f"https://{_lan_ip()}:{port}/"
        # The local HTTP listener may have moved upward when port+1 was in
        # TIME_WAIT. Probe a short contiguous range; don't spawn a duplicate.
        for local_port in range(port+1,min(port+32,65536)):
            candidate_local=f"http://127.0.0.1:{local_port}/"
            if _is_healthy(candidate_local,timeout=0.6) and _is_healthy(candidate_lan,timeout=1.2,allow_auth_required=_lan_pin_enabled_from_settings()):
                _write_runtime(candidate_local,port,lan_url=candidate_lan)
                log(f"Brak runtime.json, ale wykryto kompletną, zdrową instancję Nemo (local + LAN HTTPS): {candidate_local}")
                return candidate_local
        return None
    if not url:
        return None
    for i in range(max(1, retries)):
        local_ok=_is_healthy(url)
        lan_ok=(not lan_enabled) or bool(lan_url and _is_healthy(lan_url,timeout=1.5,allow_auth_required=_lan_pin_enabled_from_settings()))
        if local_ok and lan_ok:
            return url
        if local_ok and lan_enabled and not lan_ok:
            log(f"Stary runtime odpowiada lokalnie, ale LAN HTTPS ({lan_url or 'brak URL'}) nie odpowiada; nie uznaję go za zdrowy.")
        if i < retries - 1:
            time.sleep(delay)
    # When stale runtime points to an old Nemo PID, terminate it only after
    # verifying its command line and project cwd; then clear its stale marker.
    try:
        data=json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        pid=int(data.get("pid") or 0)
        if pid and pid!=os.getpid():
            cmd=Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\\0",b" ").decode(errors="replace")
            cwd=str(Path(f"/proc/{pid}/cwd").resolve())
            item=(pid,cmd,cwd)
            if _is_nemo_listener(item):
                log(f"Runtime PID {pid} jest niezdrowy (LAN/local health failed); zamykam stary proces Nemo.")
                try:
                    os.kill(pid,__import__("signal").SIGTERM)
                    deadline=time.time()+2.5
                    while time.time()<deadline and Path(f"/proc/{pid}").exists():time.sleep(0.1)
                    if Path(f"/proc/{pid}").exists():os.kill(pid,__import__("signal").SIGKILL)
                except Exception as exc:log(f"Cleanup stale runtime PID {pid} failed: {exc}")
    except Exception as exc:
        log(f"Nie mogę zweryfikować starego runtime PID: {exc}")
    _clear_runtime()
    return None


def _robust_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content.encode("utf-8")
    last_err = None
    for attempt in range(4):
        try:
            # try direct os.open write
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            return
        except Exception as e:
            last_err = e
            try:
                if path.exists():
                    os.chmod(str(path), 0o666)
                    path.unlink()
            except Exception:
                pass
        try:
            tmp = path.with_name(path.name + ".tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            try:
                os.write(fd, data)
            finally:
                os.close(fd)
            os.replace(str(tmp), str(path))
            return
        except Exception as e:
            last_err = e
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        time.sleep(0.15 * (attempt + 1))
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return
    except Exception as e:
        last_err = e
    raise last_err  # type: ignore[misc]


def _write_runtime(url: str, port: int, lan_url: str | None = None) -> None:
    try:
        data = {"url": url, "port": port, "pid": os.getpid(), "ts": time.time()}
        if lan_url:
            data["lan_url"] = lan_url
        _robust_write(RUNTIME_FILE, json.dumps(data, ensure_ascii=False))
        if lan_url:
            _robust_write(ROOT / "data" / "lan_url.txt", lan_url.strip() + "\n")
    except Exception as e:
        log(f"write runtime failed: {e}")


def _clear_runtime() -> None:
    try:
        if RUNTIME_FILE.exists():
            RUNTIME_FILE.unlink()
    except Exception:
        pass


def _write_ready_url(url: str) -> None:
    try:
        _robust_write(READY_URL_FILE, url.strip() + "\n")
    except Exception as e:
        log(f"write ready_url failed: {e}")


def _clear_ready_url() -> None:
    try:
        if READY_URL_FILE.exists():
            READY_URL_FILE.unlink()
    except Exception:
        pass


def _ensure_tls_certificate() -> tuple[str, str]:
    cert_dir = ROOT / "data" / "certs"
    cert_dir.mkdir(parents=True, exist_ok=True)
    cert_path = cert_dir / "nemo-local.crt"
    key_path = cert_dir / "nemo-local.key"
    local_ip = _lan_ip()
    try:
        if cert_path.exists() and key_path.exists():
            from cryptography import x509
            cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            ips = [str(v) for v in san.get_values_for_type(x509.IPAddress)]
            if local_ip in ips and cert.not_valid_after_utc.timestamp() > time.time() + 86400:
                return str(cert_path), str(key_path)
    except Exception:
        pass
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from datetime import datetime, timedelta, timezone
    import ipaddress
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Anonymous Agent local")])
    sans = [x509.DNSName("localhost"), x509.DNSName(socket.gethostname())]
    for ip in {local_ip, "127.0.0.1"}:
        try: sans.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError: pass
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=5))
            .not_valid_after(datetime.now(timezone.utc)+timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(sans), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True).sign(key, hashes.SHA256()))
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    try: os.chmod(key_path, 0o600)
    except Exception: pass
    return str(cert_path), str(key_path)


def _local_http_port(primary_port: int) -> int:
    candidate = primary_port + 1 if primary_port < 65535 else 8766
    if _port_available(candidate, "127.0.0.1"):
        return candidate
    return _find_free_port("127.0.0.1", candidate)


SERVER_INSTANCE = None
SERVER_START_ERROR: str | None = None

def run_server(port: int) -> None:
    global SERVER_INSTANCE, SERVER_START_ERROR
    SERVER_START_ERROR = None
    local_server = None
    local_thread = None
    try:
        from app.server import create_app
        import logging
        import sys

        app = create_app()
        
        # Use a simple format string that doesn't require custom formatters
        # NullHandler discards all logs (works with pythonw.exe)
        log_config = {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "format": "%(levelname)s: %(message)s",
                },
            },
            "handlers": {
                "null": {
                    "class": "logging.NullHandler",
                },
                "stderr": {
                    "formatter": "default",
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stderr",
                },
            },
            "loggers": {
                "uvicorn": {"handlers": ["null"], "level": "WARNING", "propagate": False},
                "uvicorn.error": {"handlers": ["null"], "level": "WARNING", "propagate": False},
                "uvicorn.access": {"handlers": ["null"], "level": "WARNING", "propagate": False},
            },
        }
        
        # If we have stderr (python.exe), use it; otherwise use null handler
        if sys.stderr is not None:
            log_config["loggers"]["uvicorn"]["handlers"] = ["stderr"]
            log_config["loggers"]["uvicorn.error"]["handlers"] = ["stderr"]
            log_config["loggers"]["uvicorn.access"]["handlers"] = ["stderr"]
        
        try:
            net=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8")).get("app_network") or {}
        except Exception: net={}
        bind_host = "0.0.0.0" if net.get("lan_enabled", False) else "127.0.0.1"
        bind_host = bind_host.strip() or "127.0.0.1"
        lan_enabled = bool(net.get("lan_enabled", False))
        if lan_enabled:
            tls_cert, tls_key = _ensure_tls_certificate()
            config = uvicorn.Config(
                app, host="0.0.0.0", port=port,
                ssl_certfile=tls_cert, ssl_keyfile=tls_key,
                log_level="warning", access_log=False, log_config=log_config,
            )
            # Local desktop uses loopback HTTP (no self-signed browser warning).
            local_port = _local_http_port(port)
            local_config = uvicorn.Config(
                app, host="127.0.0.1", port=local_port,
                log_level="warning", access_log=False, log_config=log_config,
            )
            local_server = uvicorn.Server(local_config)
            local_thread = threading.Thread(target=local_server.run, daemon=True, name="nemo-local-http")
            local_thread.start()
        else:
            # LAN is off: only loopback HTTP is exposed.
            config = uvicorn.Config(
                app, host="127.0.0.1", port=port,
                log_level="warning", access_log=False, log_config=log_config,
            )
        server = uvicorn.Server(config)
        SERVER_INSTANCE = server
        try:
            from app.server import set_uvicorn_server
            set_uvicorn_server(server)
        except Exception:
            pass
        try:
            server.run()
        finally:
            if local_server is not None:
                local_server.should_exit = True
                if local_thread is not None:
                    local_thread.join(timeout=3.0)
        try:
            from app.server import RESTART_EXIT_CODE
            if RESTART_EXIT_CODE == 42:
                os._exit(42)
        except Exception:
            pass
    except Exception as exc:
        SERVER_START_ERROR = repr(exc)
        log("SERVER ERROR (startup/serve):\n" + traceback.format_exc())
        if local_server is not None:
            try:
                local_server.should_exit = True
                if local_thread is not None: local_thread.join(timeout=3.0)
            except Exception: pass


def _lan_ip() -> str:
    try:
        import socket as _s
        s = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _show_message_box(title: str, msg: str, icon: int = 0x40) -> None:
    if os.name != "nt":
        # Linux/macOS: bez ctypes.windll — tylko log (brak okienek systemowych)
        log(f"notify[{title}]: {msg}")
        return
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, msg, title, icon | 0x1000)
    except Exception as e:
        log(f"notify failed: {e}")


def _show_message_box_async(title: str, msg: str, icon: int = 0x40, delay: float = 0.0) -> None:
    def _run():
        try:
            if delay > 0:
                time.sleep(delay)
            _show_message_box(title, msg, icon)
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True).start()


def _cdp_responds(timeout: float = 1.5) -> bool:
    """Check the local CDP endpoint; it is plain HTTP on loopback."""
    try:
        req = urllib.request.Request("http://127.0.0.1:9222/json/version")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 300
    except Exception:
        return False


def _profile_browser_process_running(profile_dir: str | Path | None = None) -> bool:
    """Avoid launching a second Chromium instance while Nemo's profile is already locked."""
    profile = str((Path(profile_dir) if profile_dir else ROOT / "data" / "chrome-agent-profile").resolve())
    try:
        if IS_WINDOWS:
            escaped = profile.replace("'", "''")
            script = ("$p='" + escaped + "'; Get-CimInstance Win32_Process | "
                      "Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -and "
                      "$_.CommandLine.Contains($p) } | Select-Object -First 1 -ExpandProperty ProcessId")
            result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                                    capture_output=True, text=True, timeout=2)
            return bool((result.stdout or "").strip())
        result = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, timeout=2)
        for line in (result.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or not parts[1]:
                continue
            try:
                if int(parts[0]) == os.getpid():
                    continue
            except Exception:
                continue
            args = parts[1]
            if "--user-data-dir" in args and profile in args:
                return True
    except Exception:
        return False
    return False


def _find_chrome_exe() -> str | None:
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


def _find_chromium_exe_windows() -> str | None:
    bases = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")]
    for base in bases:
        if base:
            for rel in ("Chromium\\Application\\chrome.exe", "Chromium\\chrome.exe"):
                candidate=os.path.join(base, rel)
                if os.path.isfile(candidate): return candidate
    return None


def _find_edge_exe_windows() -> str | None:
    bases = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")]
    for base in bases:
        if base:
            candidate=os.path.join(base,"Microsoft","Edge","Application","msedge.exe")
            if os.path.isfile(candidate): return candidate
    return shutil.which("msedge")


def _open_chrome_cdp(target_url: str, window_mode: str = "app") -> bool:
    if _profile_browser_process_running():
        log("Browser start skipped: istnieje już proces używający profilu Nemo bez aktywnego CDP; zamknij istniejące okno i uruchom ponownie.")
        return False
    chrome = _find_browser_executable()
    user_data_dir = str(ROOT / "data" / "chrome-agent-profile")
    try:
        os.makedirs(user_data_dir, exist_ok=True)
    except Exception:
        pass
    if chrome:
        args = build_browser_launch_args(chrome, target_url, user_data_dir, window_mode, 9222)
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "", *args],
                shell=False,
                cwd=str(ROOT),
                env=os.environ.copy(),
            )
            log(f"browser open: chrome CDP via cmd/start ({chrome})")
            return True
        except Exception as e:
            log(f"browser open: chrome CDP via cmd/start failed: {e}")
        try:
            subprocess.Popen(args, cwd=str(ROOT), env=os.environ.copy(), close_fds=False)
            log(f"browser open: chrome CDP direct ({chrome})")
            return True
        except Exception as e:
            log(f"browser open: chrome CDP direct failed: {e}")
    try:
        os.startfile(target_url)  # type: ignore[attr-defined]
        log("browser open: os.startfile fallback")
        return True
    except Exception as e:
        log(f"browser open: os.startfile fallback failed: {e}")
    return False


# --- Linux / cross-platform browser helpers ---

def _find_browser_executable() -> str | None:
    """Use the selected browser executable, otherwise auto-discover a Chromium browser."""
    selected=os.environ.get("NEMO_BROWSER_PATH","").strip()
    if selected and os.path.isfile(selected): return selected
    try:
        cfg=json.loads((ROOT/"data"/"app_settings.json").read_text(encoding="utf-8"))
        preference=((cfg.get("browser") or {}).get("preferred_browser") or "auto").lower()
    except Exception:
        preference="auto"
    if IS_WINDOWS:
        if preference == "chromium":
            return _find_chromium_exe_windows() or _find_chrome_exe() or _find_edge_exe_windows()
        if preference in ("brave", "edge", "vivaldi"):
            bases = [os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")]
            rel = {"brave": ("BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                   "edge": ("Microsoft", "Edge", "Application", "msedge.exe"),
                   "vivaldi": ("Vivaldi", "Application", "vivaldi.exe")}[preference]
            for base in bases:
                if base:
                    candidate = os.path.join(base, *rel)
                    if os.path.isfile(candidate): return candidate
        return _find_chrome_exe() or _find_chromium_exe_windows() or _find_edge_exe_windows()
    if preference=="chrome":
        candidates=["google-chrome-stable","google-chrome","chromium","chromium-browser"]
    elif preference=="chromium":
        candidates=["chromium","chromium-browser","google-chrome-stable","google-chrome"]
    elif preference=="brave":
        candidates=["brave-browser","brave"]
    elif preference=="edge":
        candidates=["microsoft-edge-stable","microsoft-edge"]
    elif preference=="vivaldi":
        candidates=["vivaldi-stable","vivaldi"]
    else:
        candidates=["chromium","chromium-browser","google-chrome-stable","google-chrome","brave-browser","microsoft-edge-stable","vivaldi-stable"]
    for name in candidates:
        found=shutil.which(name)
        if found:return found
    for candidate in ["/usr/bin/chromium","/usr/bin/chromium-browser","/usr/bin/google-chrome-stable","/usr/bin/google-chrome","/snap/bin/chromium"]:
        if os.path.isfile(candidate) and os.access(candidate,os.X_OK):return candidate
    return None


def _open_browser_cdp_linux(url: str, window_mode: str = "app") -> bool:
    """Open the selected browser with CDP, unless the Nemo profile is already in use."""
    if _profile_browser_process_running():
        log("Linux browser start skipped: istnieje już proces używający profilu Nemo bez aktywnego CDP; zamknij istniejące okno i uruchom ponownie.")
        return False
    browser = _find_browser_executable()
    if not browser:
        log("Linux browser open: no chromium/chrome found")
        return False

    user_data_dir = str(ROOT / "data" / "chrome-agent-profile")
    try:
        os.makedirs(user_data_dir, exist_ok=True)
    except Exception:
        pass

    args = build_browser_launch_args(browser, url, user_data_dir, window_mode, 9222)
    try:
        subprocess.Popen(
            args,
            cwd=str(ROOT),
            env=os.environ.copy(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        log(f"Linux browser open: launched {browser} with CDP")
        return True
    except Exception as e:
        log(f"Linux browser open failed: {e}")
        return False


def _open_url_linux_fallback(url: str) -> bool:
    try:
        if shutil.which("xdg-open"):
            subprocess.Popen(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
    except Exception as e:
        log(f"xdg-open failed: {e}")
    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def main() -> None:
    os.chdir(ROOT)
    # Read only the non-secret UI/browser preferences needed for startup.
    try:
        cfg = json.loads((ROOT / "data" / "app_settings.json").read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    window_mode = resolve_ui_window_mode(settings=cfg)
    # The selected Chromium-family browser is only Nemo's lightweight --app UI.
    # The optional Tor/Firefox agent worker is started separately by /api/browser/reconnect.
    # The launcher picker intentionally never offers Tor Browser as the UI host.
    # The launcher's process environment survives exit-code-42 restarts, so the
    # selection is reused and the chooser never appears twice in that session.
    if not os.environ.get("NEMO_BROWSER_PATH") and not os.environ.get("NEMO_BROWSER_PICKER_DONE"):
        try:
            preferred = str(((cfg.get("browser") or {}).get("preferred_browser") or "auto")).lower()
            if preferred != "auto":
                selected = _find_browser_executable()
            else:
                from app.browser_picker import choose_browser
                selected=choose_browser()
            if selected is None:
                log("Browser selection cancelled; startup aborted without launching background processes.")
                return
            if selected:
                os.environ["NEMO_BROWSER_PATH"]=selected
            os.environ["NEMO_BROWSER_PICKER_DONE"]="1"
        except Exception as e:
            log(f"Browser chooser unavailable; auto-detection fallback: {e}")
            os.environ["NEMO_BROWSER_PICKER_DONE"]="1"
    t = None
    try:
        log("\n--- start ---")
        rotate_log_if_needed(ROOT / "data" / "app.log", max_bytes=2 * 1024 * 1024, backups=1)
        rotate_log_if_needed(ROOT / "data" / "audit.jsonl", max_bytes=5 * 1024 * 1024, backups=1)
        try:
            d = collect_windows_diagnostics()
            if d.get("os") == "linux":
                log(f"Diag startup: wolny_RAM={d.get('avail_ram_mb')}MB wolny_swap={d.get('swap_free_mb')}MB load={d.get('mem_load_pct')}%")
            else:
                log(f"Diag startup: wolny_RAM={d.get('avail_ram_mb')}MB wolny_commit={d.get('avail_commit_mb')}MB load={d.get('mem_load_pct')}% in_job={d.get('in_job')} admin={d.get('is_admin')}")
            if d.get("diag_error"):
                from app.error_utils import sanitize_error
                log("Diag startup diag_error: " + sanitize_error(d.get("diag_error"), 500))
        except Exception as e:
            log(f"Diag startup failed: {e}")
        launcher_opens_browser = os.environ.get("ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER") == "1"
        try_webview = os.environ.get("ANONYMOUS_AGENT_TRY_WEBVIEW") == "1"
        _clear_ready_url()

        with _startup_lock(timeout=45.0):
            healthy = _healthy_runtime_url(retries=3, delay=0.5)
            if healthy:
                log(f"Wykryto dzialajaca aplikacje: {healthy}")
                _write_ready_url(healthy)
                if IS_WINDOWS:
                    # Never open the default browser separately: use the selected
                    # CDP browser/profile, avoiding a second unrelated window.
                    if not _cdp_responds(timeout=1.0):
                        for _ in range(6):
                            if _cdp_responds(timeout=1.0):break
                            time.sleep(1)
                    if not _cdp_responds(timeout=1.0):
                        log("CDP nie odpowiada - uruchamiam wybrana przegladarke z izolowanym profilem.")
                        _open_chrome_cdp(healthy, window_mode)
                    elif not _cdp_has_window_mode(healthy, window_mode):
                        log(f"CDP działa, ale brak okna Nemo w trybie {window_mode}; otwieram brakujące okno.")
                        _open_chrome_cdp(healthy, window_mode)
                    else:
                        log(f"Okno Nemo w trybie {window_mode} już działa; nie otwieram duplikatu.")
                    try:
                        msg = (
                            "Anonymous Agent (Nemo) już działa.\n\n"
                            f"Adres: {healthy}\n\n"
                            "Jeśli karta jest już otwarta w przeglądarce, przełącz się na nią."
                        )
                        _show_message_box("Anonymous Agent", msg, 0x40)
                    except Exception as e:
                        log(f"notify failed: {e}")
                else:
                    # Linux: ensure browser with CDP is open, otherwise open it
                    if not _cdp_responds(timeout=1.0):
                        log("CDP nie odpowiada - otwieram Chromium/Chrome z CDP.")
                        _open_browser_cdp_linux(healthy, window_mode)
                    elif not _cdp_has_window_mode(healthy, window_mode):
                        log(f"CDP działa, ale brak okna Nemo w trybie {window_mode}; otwieram brakujące okno.")
                        _open_browser_cdp_linux(healthy, window_mode)
                    else:
                        log(f"Okno Nemo w trybie {window_mode} już działa; nie otwieram duplikatu.")
                    print(f"Anonymous Agent (Nemo) już działa: {healthy}")
                return

            if RUNTIME_FILE.exists():
                log("Wykryto nieaktywna instancje (stary runtime). Uruchamiam ponownie...")
                _clear_runtime()

            port, configured_host = _startup_network_settings()
            lan_enabled = configured_host == "0.0.0.0"
            local_port = _local_http_port(port) if lan_enabled else port
            url = f"http://127.0.0.1:{local_port}/"
            log(f"URL: {url}")
            t = threading.Thread(target=run_server, args=(port,), daemon=True)
            t.start()

            ready = False
            lan_url = f"https://{_lan_ip()}:{port}/" if lan_enabled else None
            deadline = time.time() + 35.0
            while time.time() < deadline and t.is_alive():
                local_ok=_is_healthy(url,timeout=1.5)
                lan_ok=(not lan_enabled) or bool(lan_url and _is_healthy(lan_url,timeout=1.5,allow_auth_required=bool(((cfg.get("app_network") or {}).get("pin_hash")))))
                server_started=bool(SERVER_INSTANCE and SERVER_INSTANCE.started)
                if local_ok and lan_ok and server_started:
                    ready=True
                    break
                if SERVER_START_ERROR:
                    log(f"Start serwera przerwany: {SERVER_START_ERROR}")
                    break
                time.sleep(0.5)
            log(f"Serwer gotowy: {ready} (local={_is_healthy(url,timeout=0.5)}, lan={_is_healthy(lan_url,timeout=0.5,allow_auth_required=bool(((cfg.get("app_network") or {}).get("pin_hash")))) if lan_url else 'n/a'}, uvicorn_started={bool(SERVER_INSTANCE and SERVER_INSTANCE.started)}, thread={t.is_alive()})")
            if not ready and t.is_alive() and not SERVER_START_ERROR:
                deadline = time.time() + 10.0
                while time.time() < deadline and t.is_alive():
                    local_ok=_is_healthy(url,timeout=1.5)
                    lan_ok=(not lan_enabled) or bool(lan_url and _is_healthy(lan_url,timeout=1.5,allow_auth_required=bool(((cfg.get("app_network") or {}).get("pin_hash")))))
                    if local_ok and lan_ok and SERVER_INSTANCE and SERVER_INSTANCE.started:
                        ready=True
                        break
                    if SERVER_START_ERROR:break
                    time.sleep(0.5)
            if not ready:
                log(f"Serwer nie spełnił pełnego readiness check (LAN HTTPS required={lan_enabled}). Error={SERVER_START_ERROR or 'brak'}")

            if ready:
                bind_host = configured_host
                lan_url = None
                if bind_host == "0.0.0.0":
                    lan = _lan_ip()
                    lan_url = f"https://{lan}:{port}/"
                    log(f"LAN: {lan_url} (dostepny z telefonu/innych urzadzen w sieci)")
                _write_runtime(url, port, lan_url=lan_url)
                _write_ready_url(url)
            else:
                log("Serwer nie odpowiedzial na czas. Sprawdz log i sprobuj ponownie.")

        # Outside lock.
        if not IS_WINDOWS:
            # Linux: simple flow - open browser with CDP, fallback to default browser
            if ready:
                if os.environ.get("NEMO_SKIP_BROWSER") == "1":
                    log("NEMO_SKIP_BROWSER=1 — pomijam automatyczne otwieranie Chromium (serwer i LAN pozostają aktywne).")
                else:
                    if not _cdp_responds(timeout=1.0):
                        opened = _open_browser_cdp_linux(url, window_mode)
                        log(f"Linux: otwieram przeglądarkę z CDP: {opened}")
                        for _ in range(12):
                            if _cdp_responds(timeout=1.0):
                                log("Linux: CDP odpowiada.")
                                break
                            time.sleep(1)
                    if not _cdp_responds(timeout=1.0):
                        log("Linux: CDP nie odpowiada. Nie otwieram drugiej przeglądarki; sprawdź wybraną aplikację.")
                print(f"Anonymous Agent (Nemo): {url}")
            else:
                log(f"Serwer nie uruchomil sie poprawnie. Log: {LOG_FILE}")
                print(f"Anonymous Agent nie uruchomił się poprawnie. Log: {LOG_FILE}")
        else:
            if try_webview and ready:
                try:
                    import webview  # type: ignore

                    log("Proba otwarcia osobnego okna (webview)...")
                    window = webview.create_window(
                        "Anonymous Agent - Nemo",
                        url,
                        width=1200,
                        height=800,
                        min_size=(900, 600),
                    )
                    webview.start(debug=False)
                    log("Okno zamkniete")
                    _clear_runtime()
                    return
                except Exception:
                    log("Osobne okno (webview) niedostepne. Otwieram w przeglądarce...")

            if ready:
                if launcher_opens_browser:
                    log("Launcher (.cmd) ma otworzyc przegladarke (ready_url zapisany).")
                    for _ in range(12):
                        if _cdp_responds(timeout=1.0):
                            log("CDP odpowiada na porcie 9222.")
                            break
                        time.sleep(1)
                    if not _cdp_responds(timeout=1.0):
                        log("CDP nie odpowiada - probuje awaryjnie otworzyc Chrome z CDP.")
                        _open_chrome_cdp(url, window_mode)
                        for _ in range(10):
                            if _cdp_responds(timeout=1.0):
                                log("CDP odpowiada po awaryjnym otwarciu.")
                                break
                            time.sleep(1)
                    if not _cdp_responds(timeout=1.0):
                        log("Nie uruchamiam drugiej, domyślnej przeglądarki; CDP nie jest gotowe.")
                        msg = (
                            "Anonymous Agent (Nemo) został uruchomiony, ale nie udało się automatycznie otworzyć Chrome z obsługą przeglądarki.\n\n"
                            f"Adres: {url}\n\n"
                            "Uruchom aplikację przez launcher „Start_Nemo_Windows.bat”. Jeśli trzeba, skopiuj ten adres i wklej w Chrome."
                        )
                        _show_message_box_async("Anonymous Agent", msg, 0x40, delay=1.0)
                    else:
                        log("Przegladarka/CDP gotowe.")
                else:
                    log(f"Otwieram interfejs w przeglądarce: {url}")
                    opened = _open_in_browser(url)
                    log(f"Przegladarka otwarta: {opened}")
                    if not opened:
                        msg = (
                            "Anonymous Agent (Nemo) został uruchomiony.\n\n"
                            f"Adres: {url}\n\n"
                            "Jeśli przeglądarka nie otworzyła się automatycznie, skopiuj ten adres i wklej w Chrome."
                        )
                        _show_message_box_async("Anonymous Agent", msg, 0x40, delay=1.5)
                        log(f"Jesli przegladarka sie nie otworzyla, skopiuj ten adres i wklej w Chrome: {url}")
            else:
                log(f"Serwer nie uruchomil sie poprawnie. Sprobuj uruchomic ponownie. Log: {LOG_FILE}")
                try:
                    msg = (
                        "Anonymous Agent nie uruchomił się poprawnie.\n\n"
                        f"Sprawdź plik logu:\n{LOG_FILE}"
                    )
                    _show_message_box("Anonymous Agent", msg, 0x10)
                except Exception:
                    pass
                if t is not None and t.is_alive():
                    log(f"Serwer moze jeszcze startowac. Sprobuj otworzyc: {url}")

        # Keep process alive while server thread runs (for both webview and browser modes)
        try:
            while t is not None and t.is_alive():
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        _clear_runtime()
        log("exit")
    except Exception:
        log("MAIN ERROR:\n" + traceback.format_exc())
        try:
            time.sleep(2)
        except Exception:
            pass


if __name__ == "__main__":
    main()
