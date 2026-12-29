"""Cross-platform Windows portability tests using mocked sys.platform == 'win32'."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.platform_utils as pu
import app.server as server
from app import nemo_session, session_persist
from app.tools import background_process as bg
from app.tools import browser_window_guard as bwg
from app.tools import bwrap_sandbox as bs
from app.tools import virtual_desktop as vd_mod


def test_windows_shell_argv_prefers_powershell_utf8_and_falls_back_to_cmd(monkeypatch):
    # PowerShell available -> UTF-8 prefix, never /bin/bash
    monkeypatch.setattr(pu.shutil, "which", lambda name: "C:\\Windows\\System32\\powershell.exe" if name == "powershell.exe" else None)
    argv_ps = pu.build_windows_shell_argv("Get-ChildItem")
    assert argv_ps[0].endswith("powershell.exe")
    assert "-Command" in argv_ps
    assert "UTF8Encoding" in argv_ps[-1]
    assert "/bin/bash" not in argv_ps

    # No PowerShell -> cmd.exe with chcp 65001
    monkeypatch.setattr(pu.shutil, "which", lambda name: None)
    monkeypatch.setenv("COMSPEC", "cmd.exe")
    argv_cmd = pu.build_windows_shell_argv("dir")
    assert argv_cmd[:4] == ["cmd.exe", "/d", "/s", "/c"]
    assert "chcp 65001" in argv_cmd[4]
    assert "dir" in argv_cmd[4]


def test_win32_run_uses_creationflags_and_taskkill_on_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pu.shutil, "which", lambda name: None)
    monkeypatch.setenv("COMSPEC", "cmd.exe")

    spawned = {}
    killed_cmds = []

    class FakeStream:
        def __init__(self):
            self._done = False
        async def read(self, n=-1):
            await asyncio.sleep(5)
            return b""

    class FakeProc:
        pid = 4242
        returncode = None
        stdout = FakeStream()
        stderr = FakeStream()
        async def wait(self):
            await asyncio.sleep(0.05)
            self.returncode = 1
            return 1
        def terminate(self):
            self.returncode = 1
        def kill(self):
            self.returncode = 1

    async def fake_exec(*argv, **kwargs):
        spawned["argv"] = list(argv)
        spawned["kwargs"] = dict(kwargs)
        return FakeProc()

    def fake_taskkill(cmd, **kwargs):
        killed_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(pu.subprocess, "run", fake_taskkill)
    monkeypatch.setattr(os, "killpg", lambda *a, **k: (_ for _ in ()).throw(AssertionError("os.killpg must not be called on win32")), raising=False)

    res = asyncio.run(nemo_session._run("echo witaj", tmp_path, 0.15, shell=True))
    assert not res.ok and "timed out" in (res.error or "").lower()
    assert spawned["argv"][0] == "cmd.exe"
    assert "/bin/bash" not in spawned["argv"]
    assert "start_new_session" not in spawned["kwargs"]
    assert spawned["kwargs"].get("creationflags") == pu.win32_creationflags()
    assert spawned["kwargs"]["env"]["PYTHONUTF8"] == "1"
    assert any(cmd == ["taskkill", "/T", "/F", "/PID", "4242"] for cmd in killed_cmds)


def test_background_process_win32_creationflags_and_taskkill(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(pu.shutil, "which", lambda name: None)
    monkeypatch.setenv("COMSPEC", "cmd.exe")

    spawned = {}
    killed_cmds = []

    class FakeStdout:
        def read(self, n=-1):
            return b""
        def close(self):
            pass

    class FakePopen:
        pid = 7777
        stdout = FakeStdout()
        returncode = None
        def __init__(self, argv, **kwargs):
            spawned["argv"] = list(argv)
            spawned["kwargs"] = dict(kwargs)
        def poll(self):
            return self.returncode
        def wait(self, timeout=None):
            self.returncode = 0
            return 0
        def terminate(self):
            self.returncode = 1
        def kill(self):
            self.returncode = 1

    monkeypatch.setattr(bg.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(pu.subprocess, "run", lambda cmd, **k: (killed_cmds.append(list(cmd)), subprocess.CompletedProcess(cmd, 0))[1])
    monkeypatch.setattr(os, "killpg", lambda *a, **k: (_ for _ in ()).throw(AssertionError("os.killpg must not be called on win32")), raising=False)

    tool = bg.BackgroundProcessTool(root=tmp_path, workspace=tmp_path / "ws", session_id="win-bg")
    res = asyncio.run(tool.execute(action="start", command="echo hi", name="winproc"))
    assert res.ok
    pid = res.output.split("proces ")[1].split(";")[0]
    assert spawned["argv"][0] == "cmd.exe"
    assert "start_new_session" not in spawned["kwargs"]
    assert spawned["kwargs"].get("creationflags") == pu.win32_creationflags()

    stop_res = asyncio.run(tool.execute(action="stop", id=pid))
    assert stop_res.ok
    assert any(cmd == ["taskkill", "/T", "/F", "/PID", "7777"] for cmd in killed_cmds)
    bg.stop_all(timeout=1)


def test_linux_only_modules_gracefully_fallback_on_win32(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(bs.sys, "platform", "win32")
    bs.reset_cache()

    # 1. bwrap_sandbox
    sb_status = bs.get_bwrap_status(force_refresh=True)
    assert sb_status["supported_os"] is False
    assert sb_status["available"] is False
    assert sb_status["active"] is False

    # 2. virtual_desktop
    vd = vd_mod.VirtualDesktop(tmp_path)
    vd_status = vd.status()
    assert vd_status["supported_os"] is False
    assert vd_status["available"] is False
    assert vd_status["running"] is False
    with pytest.raises(vd_mod.VirtualDesktopError):
        vd.start()

    killed_cmds = []
    monkeypatch.setattr(pu.subprocess, "run", lambda cmd, **k: (killed_cmds.append(list(cmd)), subprocess.CompletedProcess(cmd, 0))[1])
    monkeypatch.setattr(os, "killpg", lambda *a, **k: (_ for _ in ()).throw(AssertionError("os.killpg must not be called on win32")), raising=False)

    class FakeAppProc:
        pid = 5555
        def poll(self): return None
        def wait(self, timeout=None): return 0
        def terminate(self): pass
        def kill(self): pass

    vd._kill_group(FakeAppProc())
    assert ["taskkill", "/T", "/F", "/PID", "5555"] in killed_cmds

    # 3. browser_window_guard (simulate os.name == 'nt' in isolated context so pathlib stays POSIX on Linux)
    with monkeypatch.context() as mp:
        mp.setattr(bwg.os, "name", "nt")
        assert bwg.active_x11_window() is None
        assert bwg.window_is_minimized("0x1234") is False
        assert bwg.profile_windows_minimized("nemo") == []
        assert bwg.restore_profile_windows_in_background("nemo") == []
        assert bwg.guard_profile_windows("nemo") == []
        assert bwg.raise_profile_windows("nemo") == []

    # 4. /api/health returns 200 cleanly on mocked win32
    client = TestClient(server.create_app())
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["workspace_sandbox"]["supported_os"] is False
    bs.reset_cache()


def test_windows_path_and_filename_safety(tmp_path):
    assert pu.is_windows_drive_path("C:\\Users\\demo\\file.txt") is True
    assert pu.is_windows_drive_path("D:/work/a.py") is True
    assert pu.is_windows_drive_path("/home/user/a.py") is False

    assert pu.has_path_traversal_any_os("sub\\..\\secret.txt") is True
    assert pu.has_path_traversal_any_os("../secret.txt") is True
    assert pu.has_path_traversal_any_os("sub\\file.txt") is False

    assert pu.is_safe_windows_filename("report.txt") is True
    for bad in ("CON", "NUL.txt", "COM1", "LPT9.log", "bad<name>.txt", "trail.", "space "):
        assert pu.is_safe_windows_filename(bad) is False

    for reserved in ("CON", "NUL", "COM1"):
        p = session_persist.session_path(tmp_path, reserved)
        assert p.stem.upper() != reserved
        assert p.name.endswith(".json")


def test_start_nemo_windows_bat_static_checks():
    raw = Path("Start_Nemo_Windows.bat").read_bytes()
    assert b"\r\n" in raw, "Start_Nemo_Windows.bat must use CRLF line endings"
    assert (raw.count(b"\n") - raw.count(b"\r\n")) == 0, "Start_Nemo_Windows.bat must not contain bare LF"
    text = raw.decode("utf-8")
    assert "chcp 65001 >nul" in text, "Start_Nemo_Windows.bat must set UTF-8 code page"
    assert "EQU 42" in text, "Start_Nemo_Windows.bat must handle updater exit code 42"
    assert "goto run_nemo" in text
