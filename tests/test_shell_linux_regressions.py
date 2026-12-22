from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import app.nemo_session as nemo_session


def _tool(tmp_path):
    return nemo_session.NemoShell.model_construct(workspace=tmp_path, sandbox=None, bridge=None)


def test_venv_pythonpath_does_not_add_package_subdirectories(monkeypatch, tmp_path):
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    root = tmp_path / "narzedzia" / "packages" / "python"
    (root / "engineio").mkdir(parents=True)
    (root / "pyee").mkdir(parents=True)
    (root / "engineio" / "json.py").write_text("# package-local shim", encoding="utf-8")
    (root / "pyee" / "asyncio.py").write_text("# package-local shim", encoding="utf-8")
    monkeypatch.setattr(nemo_session, "__file__", str(app_dir / "nemo_session.py"))
    env = nemo_session._venv_env()
    paths = env["PYTHONPATH"].split(os.pathsep)
    assert str(root) in paths
    assert str(root / "engineio") not in paths
    assert str(root / "pyee") not in paths
    assert env["PIP_TARGET"] == str(root)


def test_linux_shell_uses_bash_syntax_and_closed_stdin(monkeypatch, tmp_path):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    tool = _tool(tmp_path)

    async def run():
        bash = await tool.execute(command="if [[ 1 -eq 1 ]]; then echo BASH_OK; fi", timeout=5)
        stdin = await tool.execute(command="if read -r value; then echo STDIN_OPEN; else echo STDIN_CLOSED; fi", timeout=5)
        return bash, stdin

    bash, stdin = asyncio.run(run())
    assert bash.ok and "BASH_OK" in bash.output
    assert stdin.ok and "STDIN_CLOSED" in stdin.output
    assert "STDIN_OPEN" not in stdin.output


def test_linux_shell_timeout_kills_child_process_group(monkeypatch, tmp_path):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    tool = _tool(tmp_path)
    pid_file = tmp_path / "child.pid"

    async def run():
        return await tool.execute(command=f"sleep 30 & echo $! > {pid_file}; wait", timeout=1)

    result = asyncio.run(run())
    assert not result.ok
    assert "timed out after 1s" in (result.error or result.output)
    assert pid_file.exists()
    child_pid = int(pid_file.read_text().strip())
    deadline = time.time() + 2
    while time.time() < deadline:
        stat = Path(f"/proc/{child_pid}/stat")
        if not stat.exists() or stat.read_text().split()[2] == "Z":
            break
        time.sleep(0.05)
    stat = Path(f"/proc/{child_pid}/stat")
    assert not stat.exists() or stat.read_text().split()[2] == "Z"


def test_long_install_default_timeout_is_not_clamped_to_60(monkeypatch, tmp_path):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    monkeypatch.setattr(nemo_session, "bridge_env", lambda *_args: ({}, None))
    captured = {}

    async def fake_run(command, cwd, timeout, **kwargs):
        captured.update(command=command, cwd=cwd, timeout=timeout, kwargs=kwargs)
        return type("Result", (), {"ok": True, "output": "ok", "error": None})()

    monkeypatch.setattr(nemo_session, "_run", fake_run)
    result = asyncio.run(_tool(tmp_path).execute(command="pip install example-package", timeout=60))
    assert result.ok
    assert captured["timeout"] == 600
    assert captured["command"].startswith("pip install example-package")
    assert "/dev/null" not in captured["command"]
    assert captured["kwargs"]["shell"] is True
