from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.nemo_session as nemo_session


def _shell(tmp_path):
    return nemo_session.NemoShell.model_construct(workspace=tmp_path, sandbox=None, bridge=None)


def _python(tmp_path):
    return nemo_session.NemoPythonExecute.model_construct(workspace=tmp_path, sandbox=None, bridge=None)


def _assert_pid_gone(pid: int) -> None:
    def _is_gone() -> bool:
        stat = Path(f"/proc/{pid}/stat")
        try:
            return stat.read_text().split()[2] == "Z"
        except (FileNotFoundError, ProcessLookupError, OSError):
            return True

    deadline = time.time() + 3
    while time.time() < deadline:
        if _is_gone():
            return
        time.sleep(0.05)
    assert _is_gone()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_shell_stdin_is_devnull_and_bash_is_explicit(tmp_path, monkeypatch):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    result = asyncio.run(_shell(tmp_path).execute(
        command="if [[ 1 -eq 1 ]]; then read -r value || echo STDIN_CLOSED; fi",
        timeout=5,
    ))
    assert result.ok
    assert "STDIN_CLOSED" in result.output


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_python_execute_stdin_is_devnull(tmp_path, monkeypatch):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    result = asyncio.run(_python(tmp_path).execute(
        code="import sys\nprint('STDIN_CLOSED' if sys.stdin.read() == '' else 'STDIN_OPEN')",
        timeout=5,
    ))
    assert result.ok
    assert "STDIN_CLOSED" in result.output
    assert "STDIN_OPEN" not in result.output


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_python_execute_timeout_kills_descendant_process_group(tmp_path, monkeypatch):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    pid_file = tmp_path / "python-child.pid"
    code = (
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    result = asyncio.run(_python(tmp_path).execute(code=code, timeout=1))
    assert not result.ok
    assert "timed out after 1s" in (result.error or result.output)
    child_pid = int(pid_file.read_text())
    _assert_pid_gone(child_pid)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_shell_timeout_kills_descendant_that_ignores_term(tmp_path, monkeypatch):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    pid_file = tmp_path / "shell-child.pid"
    command = (
        f"python3 -c \"import signal,time,os; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"open({str(pid_file)!r},'w').write(str(os.getpid())); time.sleep(30)\" & wait"
    )
    result = asyncio.run(_shell(tmp_path).execute(command=command, timeout=1))
    assert not result.ok
    assert "timed out after 1s" in (result.error or result.output)
    child_pid = int(pid_file.read_text())
    _assert_pid_gone(child_pid)


def test_shell_and_python_output_are_capped_independently(tmp_path, monkeypatch):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    shell_result = asyncio.run(_shell(tmp_path).execute(
        command="python3 -c \"import sys; sys.stdout.write('O'*6000000); sys.stderr.write('E'*6000000)\"",
        timeout=10,
    ))
    python_result = asyncio.run(_python(tmp_path).execute(
        code="import sys\nsys.stdout.write('P'*6000000)\nsys.stderr.write('Q'*6000000)",
        timeout=10,
    ))
    for result, out_marker, err_marker in (
        (shell_result, "O", "E"),
        (python_result, "P", "Q"),
    ):
        assert result.ok
        assert f"[stdout cut: 6000000 bytes in all" in result.output
        assert f"[stderr cut: 6000000 bytes in all" in result.output
        assert len(result.output) < 4_300_000
        assert out_marker * 1000 in result.output
        assert err_marker * 1000 in result.output


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_file_tools_reject_workspace_symlink_to_external_file(tmp_path):
    from app.tools.nemo_tools import NemoFiles, FileEditTool, DocumentReadTool

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("outside-secret", encoding="utf-8")
    (workspace / "escape.txt").symlink_to(outside)

    files = NemoFiles(workspace=workspace, extra_roots=[])
    editor = FileEditTool(workspace=workspace, root=tmp_path, full_access=False)
    reader = DocumentReadTool(workspace=workspace, root=tmp_path, full_access=False)

    read = asyncio.run(files.execute(action="read", path="escape.txt"))
    write = asyncio.run(files.execute(action="write", path="escape.txt", content="changed"))
    append = asyncio.run(files.execute(action="append", path="escape.txt", content="changed"))
    edit = asyncio.run(editor.execute(path="escape.txt", old_text="outside", new_text="changed"))
    document = asyncio.run(reader.execute(path="escape.txt"))

    assert all(not x.ok for x in (read, write, append, edit, document))
    assert outside.read_text(encoding="utf-8") == "outside-secret"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_tools_manager_rejects_external_symlink_as_local_source(tmp_path):
    from app.tools.tools_manager import ToolsManager

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private.py"
    outside.write_text("print('private')", encoding="utf-8")
    link = workspace / "linked.py"
    link.symlink_to(outside)
    manager = ToolsManager(root=tmp_path, workspace=workspace, full_access=False)

    result = asyncio.run(manager.execute(
        action="install", name="linked-private", source=str(link), kind="script"
    ))
    assert not result.ok
    assert not (tmp_path / "narzedzia" / "scripts" / "linked-private").exists()


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_staging_copy_and_diff_gate_reject_external_symlinks(tmp_path):
    from app.subagents import StagingError, StagingManager
    from app.tools.nemo_tools import NemoFiles

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("do-not-touch", encoding="utf-8")
    (workspace / "escape.txt").symlink_to(outside)
    manager = StagingManager(workspace, tmp_path / "staging")

    with pytest.raises(StagingError):
        manager.create(paths=["escape.txt"])
    sid, staged = manager.create()
    assert not (staged / "escape.txt").exists()
    (staged / "escape.txt").symlink_to(outside)
    read = asyncio.run(NemoFiles(workspace=staged, extra_roots=[]).execute(
        action="read", path="escape.txt"
    ))
    write = asyncio.run(NemoFiles(workspace=staged, extra_roots=[]).execute(
        action="write", path="escape.txt", content="changed"
    ))
    assert not read.ok and not write.ok
    with pytest.raises(StagingError):
        manager.finalize(sid)
    assert outside.read_text(encoding="utf-8") == "do-not-touch"
    manager.discard(sid)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_staging_apply_rejects_parent_symlink_escape(tmp_path):
    from app.subagents import StagingError, StagingManager

    workspace = tmp_path / "workspace"
    (workspace / "nested").mkdir(parents=True)
    (workspace / "nested" / "item.txt").write_text("live", encoding="utf-8")
    manager = StagingManager(workspace, tmp_path / "staging")
    sid, staged = manager.create(paths=["nested/item.txt"])
    (staged / "nested" / "item.txt").write_text("approved?", encoding="utf-8")
    manager.finalize(sid)

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "item.txt").write_text("outside-original", encoding="utf-8")
    (staged / "nested" / "item.txt").unlink()
    (staged / "nested").rmdir()
    (staged / "nested").symlink_to(outside, target_is_directory=True)

    with pytest.raises(StagingError):
        manager.apply(sid)
    assert (workspace / "nested" / "item.txt").read_text(encoding="utf-8") == "live"
    assert (outside / "item.txt").read_text(encoding="utf-8") == "outside-original"


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("readonly", {"files", "document_read"}),
        ("research", {"files", "document_read", "web_search", "web_fetch"}),
        ("staging_files", {"files", "file_edit"}),
    ],
)
def test_subagent_profiles_have_exact_allowlists(tmp_path, monkeypatch, mode, expected):
    import app.nemo_session as session_module
    from app.subagents import StagingManager, SubagentSemaphore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observed = {}

    class Response:
        usage = {"total_tokens": 1}
        def to_message(self):
            return SimpleNamespace(content="ok", tool_calls=[])

    class FakeLLM:
        async def ask(self, messages, **kwargs):
            observed["names"] = {x["function"]["name"] for x in kwargs["tools"]}
            observed["schemas"] = {x["function"]["name"]: x["function"]["parameters"] for x in kwargs["tools"]}
            observed["descriptions"] = {x["function"]["name"]: x["function"].get("description", "") for x in kwargs["tools"]}
            return Response()

    monkeypatch.setattr(session_module, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(session_module.NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 4, "subagent_model": ""}
    session.subagent_semaphore = SubagentSemaphore(1)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True

    subagent_result = asyncio.run(session._run_subagent("allowlist", "test", mode))
    if mode == "research":
        assert subagent_result.startswith("ok\n[NEMO_RESEARCH_META:")
        assert '"mode":"research"' in subagent_result
    else:
        assert subagent_result == "ok"
    assert observed["names"] == expected
    assert "subagent_run" not in observed["names"]
    assert "shell" not in observed["names"]
    assert "python_execute" not in observed["names"]
    assert "background_process" not in observed["names"]
    if mode in ("readonly", "research"):
        action = observed["schemas"]["files"]["properties"]["action"]
        assert set(action["enum"]) == {"read", "list", "search"}
    if mode == "research":
        assert not any(name.startswith("browser_") for name in observed["names"])


def test_background_process_uses_devnull_stdin(tmp_path, monkeypatch):
    import app.tools.background_process as bg

    monkeypatch.setattr(bg, "_venv_env", lambda: {})
    tool = bg.BackgroundProcessTool(root=tmp_path, workspace=tmp_path / "workspace", sandbox=None)
    result = asyncio.run(tool.execute(
        action="start", name="stdin-check",
        command="if read -r value; then echo BG_STDIN_OPEN; else echo BG_STDIN_CLOSED; fi",
    ))
    assert result.ok
    process_id = result.output.split()[2].rstrip(";")
    logs = None
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        logs = asyncio.run(tool.execute(action="logs", id=process_id))
        if "BG_STDIN_CLOSED" in logs.output:
            break
        time.sleep(0.1)
    assert logs and logs.ok and "BG_STDIN_CLOSED" in logs.output
    with bg._LOCK:
        bg._PROCS.pop(process_id, None)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
@pytest.mark.parametrize("kind", ["shell", "python"])
def test_stop_cancels_running_tool_and_kills_its_child_group(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(nemo_session, "_venv_env", lambda: {})
    pid_file = tmp_path / f"{kind}-cancel-child.pid"
    if kind == "shell":
        tool = _shell(tmp_path)
        command = f"sleep 30 & echo $! > {pid_file}; wait"
        coro = tool.execute(command=command, timeout=30)
    else:
        tool = _python(tmp_path)
        code = (
            "import pathlib, subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))\n"
            "time.sleep(30)\n"
        )
        coro = tool.execute(code=code, timeout=30)

    async def cancel():
        task = asyncio.create_task(coro)
        deadline = time.time() + 4
        while time.time() < deadline and not pid_file.exists():
            await asyncio.sleep(0.05)
        assert pid_file.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(cancel())
    _assert_pid_gone(int(pid_file.read_text()))


@pytest.mark.parametrize("mode", ["readonly", "research"])
def test_readonly_subagents_reject_write_and_append_at_runtime(tmp_path, monkeypatch, mode):
    import app.nemo_session as session_module
    from app.subagents import StagingManager, SubagentSemaphore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    observed = []

    class Response:
        usage = {"total_tokens": 1}
        def __init__(self, calls=None):
            self.calls = calls or []
        def to_message(self):
            return SimpleNamespace(content="", tool_calls=self.calls)

    class FakeLLM:
        def __init__(self):
            self.step = 0
        async def ask(self, messages, **kwargs):
            if self.step == 0:
                call = SimpleNamespace(
                    name="files",
                    arguments={"action": "write", "path": "blocked.txt", "content": "x"},
                    id="write-call",
                    function=None,
                )
                self.step += 1
                return Response([call])
            if self.step == 1:
                observed.append(str(getattr(messages[-1], "content", "")))
                call = SimpleNamespace(
                    name="files",
                    arguments={"action": "append", "path": "blocked.txt", "content": "y"},
                    id="append-call",
                    function=None,
                )
                self.step += 1
                return Response([call])
            observed.append(str(getattr(messages[-1], "content", "")))
            return Response()

    monkeypatch.setattr(session_module, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(session_module.NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 4, "subagent_model": ""}
    session.subagent_semaphore = SubagentSemaphore(1)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True

    asyncio.run(session._run_subagent("read-only", "try write", mode))
    assert len(observed) == 2
    assert all("wyłącznie czytać, listować i wyszukiwać" in item for item in observed)
    assert not (workspace / "blocked.txt").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-group assertion")
def test_background_stop_kills_child_after_group_leader_exits(tmp_path, monkeypatch):
    import app.tools.background_process as bg

    monkeypatch.setattr(bg, "_venv_env", lambda: {})
    tool = bg.BackgroundProcessTool(root=tmp_path, workspace=tmp_path / "workspace", sandbox=None)
    child_file = tmp_path / "background-child.pid"
    result = asyncio.run(tool.execute(
        action="start",
        name="leader-exits",
        command=f"sleep 30 & echo $! > {child_file}; exit 0",
    ))
    assert result.ok
    process_id = result.output.split()[2].rstrip(";")
    deadline = time.time() + 3
    while time.time() < deadline:
        with bg._LOCK:
            rec = bg._PROCS.get(process_id)
            if rec and rec["process"].poll() is not None and child_file.exists():
                break
        time.sleep(0.05)
    assert child_file.exists()
    with bg._LOCK:
        assert bg._PROCS[process_id]["process"].poll() is not None
    stopped = asyncio.run(tool.execute(action="stop", id=process_id))
    assert stopped.ok
    _assert_pid_gone(int(child_file.read_text()))
    with bg._LOCK:
        bg._PROCS.pop(process_id, None)
