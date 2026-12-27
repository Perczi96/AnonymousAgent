"""Unit tests for Etap 4: optional bubblewrap (bwrap) workspace sandbox."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient

import app.server as server
from app.nemo_session import NemoSession
from app.tools import bwrap_sandbox as bs


def _fake_completed(rc: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_bwrap_fallback_on_non_linux(monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "win32")
    status = bs.get_bwrap_status(force_refresh=True)
    assert status["supported_os"] is False
    assert status["available"] is False
    assert status["active"] is False
    bs.reset_cache()


def test_bwrap_fallback_when_binary_missing(monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(bs.shutil, "which", lambda name: None)
    status = bs.get_bwrap_status(force_refresh=True)
    assert status["supported_os"] is True
    assert status["available"] is False
    assert "bwrap" in status["reason"].lower()
    bs.reset_cache()


def test_bwrap_fallback_when_apparmor_blocks_userns(monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(bs.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return _fake_completed(0, stdout="bubblewrap 0.9.0\n")
        return _fake_completed(1, stderr="bwrap: setting up uid map: Permission denied")

    monkeypatch.setattr(bs.subprocess, "run", fake_run)
    status = bs.get_bwrap_status(force_refresh=True)
    assert status["available"] is False
    assert status["version"] == "bubblewrap 0.9.0"
    assert "apparmor" in status["reason"].lower() or "user namespaces" in status["reason"].lower()
    bs.reset_cache()


def test_bwrap_active_caches_probe_and_builds_safe_argv(tmp_path, monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(bs.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "--version" in cmd:
            return _fake_completed(0, stdout="bubblewrap 0.9.0\n")
        return _fake_completed(0)

    monkeypatch.setattr(bs.subprocess, "run", fake_run)
    s1 = bs.get_bwrap_status(force_refresh=True)
    s2 = bs.get_bwrap_status()
    assert s1["available"] is True and s1["active"] is True
    assert s1 == s2
    assert len(calls) == 3  # version + network=False smoke + network=True smoke, all cached once

    ws = tmp_path / "workspace" / "sessions" / "sess1"
    ws.mkdir(parents=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    real_home = str(Path.home().resolve())
    venv_dir = tmp_path / ".venv"
    venv_dir.mkdir()

    sb = bs.BwrapWorkspaceSandbox(workspace=ws, venv_dir=venv_dir)
    argv = sb.wrap(["/bin/bash", "-c", "echo ok"], network=False, cwd=ws)
    assert argv[0] == "/usr/bin/bwrap"
    for flag in (
        "--die-with-parent",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--unshare-net",
        "--tmpfs", "/tmp",
        "--dev", "/dev",
        "--proc", "/proc",
    ):
        assert flag in argv
    # Workspace bound rw, venv bound ro
    assert ["--bind", str(ws.resolve()), str(ws.resolve())] == argv[argv.index("--bind"):argv.index("--bind") + 3]
    assert str(venv_dir.resolve()) in argv
    # Real $HOME and data/ must NOT be bound
    assert real_home not in argv
    assert str(data_dir.resolve()) not in argv
    assert argv[-4:] == ["--", "/bin/bash", "-c", "echo ok"]
    bs.reset_cache()


def test_bwrap_only_applies_to_workspace_mode_not_full(tmp_path, monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(bs.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    monkeypatch.setattr(
        bs.subprocess,
        "run",
        lambda cmd, **k: _fake_completed(0, stdout="bubblewrap 0.9.0\n" if "--version" in cmd else ""),
    )

    ws_sess = NemoSession(tmp_path, {}, "bwrap-ws", "workspace", load_existing=False)
    full_sess = NemoSession(tmp_path, {}, "bwrap-full", "full", load_existing=False)

    assert isinstance(ws_sess.tools.get("shell").sandbox, bs.BwrapWorkspaceSandbox)
    assert isinstance(ws_sess.tools.get("python_execute").sandbox, bs.BwrapWorkspaceSandbox)
    assert not isinstance(full_sess.tools.get("shell").sandbox, bs.BwrapWorkspaceSandbox)
    assert not isinstance(full_sess.tools.get("python_execute").sandbox, bs.BwrapWorkspaceSandbox)
    # Tool count remains exactly 36
    assert len(ws_sess._get_kv_tool_params()) == 36
    bs.reset_cache()


def test_health_endpoint_reports_workspace_sandbox_status(monkeypatch):
    monkeypatch.setattr(
        bs,
        "get_bwrap_status",
        lambda: {"supported_os": True, "available": False, "active": False, "binary": None, "version": None, "reason": "missing"},
    )
    client = TestClient(server.create_app())
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert "workspace_sandbox" in body
    assert body["workspace_sandbox"]["available"] is False
