import asyncio
import json
from pathlib import Path

from app.tools import nuclei_tool as nt


def test_scan_timeout_keeps_partial_findings_and_full_workspace_reports(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    tool = nt.NucleiTool(workspace=workspace, root=root)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: "/mock/nuclei")
    raw = json.dumps({
        "template-id": "exposed-panel",
        "info": {"name": "Exposed panel", "severity": "high"},
        "matched-at": "https://owned.example/panel",
        "matcher-name": "status-code",
        "extracted-results": ["200"],
        "custom-field": "preserved-in-full-jsonl",
    })
    calls = []
    async def fake_run(argv, timeout, limit=8 * 1024 * 1024):
        calls.append((argv, timeout))
        if "-version" in argv:
            return 0, "Nuclei Engine Version: v3.11.1", ""
        return 124, raw, "Timeout — zachowano wyniki częściowe."
    monkeypatch.setattr(nt, "run_argv", fake_run)
    result = asyncio.run(tool.execute(action="scan", target="https://owned.example", timeout=17))
    payload = json.loads(result.output)
    assert payload["total_findings"] == 1
    assert payload["findings"][0]["severity"] == "high"
    assert payload["findings"][0]["matcher"] == "status-code"
    assert payload["exit_code"] == 124
    assert calls[-1][1] == 17
    argv = calls[-1][0]
    assert "-jsonl" in argv and "-or" in argv and "-duc" in argv and "-ni" in argv
    report_json = workspace / payload["report_jsonl"]
    report_md = workspace / payload["report_markdown"]
    assert report_json.is_file() and report_md.is_file()
    assert "preserved-in-full-jsonl" in report_json.read_text(encoding="utf-8")
    assert "matcher: status-code" in report_md.read_text(encoding="utf-8")


def test_multi_target_temp_file_stays_inside_workspace(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "tmp").symlink_to(outside, target_is_directory=True)
    tool = nt.NucleiTool(workspace=workspace, root=root)
    monkeypatch.setattr(nt.NucleiTool, "binary", lambda self: "/mock/nuclei")
    async def fake_run(argv, timeout, limit=8 * 1024 * 1024):
        return 0, "Nuclei Engine Version: v3.11.1", ""
    monkeypatch.setattr(nt, "run_argv", fake_run)
    result = asyncio.run(tool.execute(action="scan", targets=["https://a.example", "https://b.example"]))
    assert not list(outside.iterdir())
    assert "Nuclei" in str(result)


def test_secret_redaction_for_nuclei_output():
    sample = "Authorization: Bearer abc123 Cookie: session=xyz nvapi-SECRET ghp_ABCDEF"
    clean = nt.sanitize_output(sample)
    for secret in ("abc123", "session=xyz", "nvapi-SECRET", "ghp_ABCDEF"):
        assert secret not in clean


def test_timeout_terminates_process_group_with_term_then_kill(monkeypatch):
    import signal

    class Stream:
        async def read(self, _size):
            return b""

    class Proc:
        pid = 32145
        returncode = None
        stdout = Stream()
        stderr = Stream()
        calls = 0
        async def wait(self):
            self.calls += 1
            if self.calls < 3:
                await asyncio.Event().wait()
            self.returncode = -signal.SIGKILL
            return self.returncode

    proc = Proc()
    signals = []
    async def fake_exec(*argv, **kwargs):
        assert kwargs["start_new_session"] is True
        assert "shell" not in kwargs
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(nt.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    code, _out, err = asyncio.run(nt.run_argv(["/mock/nuclei"], timeout=0.01))
    assert signals == [(proc.pid, signal.SIGTERM), (proc.pid, signal.SIGKILL)]
    assert "Timeout" in err


def test_cancellation_propagates_after_process_group_term(monkeypatch):
    import signal
    import pytest

    class Stream:
        async def read(self, _size):
            return b""

    class Proc:
        pid = 32146
        returncode = None
        stdout = Stream()
        stderr = Stream()
        stopped = None
        calls = 0
        async def wait(self):
            self.calls += 1
            if self.calls == 1:
                await asyncio.Event().wait()
            self.returncode = -signal.SIGTERM
            return self.returncode

    proc = Proc()
    signals = []
    async def fake_exec(*argv, **kwargs):
        return proc
    def fake_killpg(pid, sig):
        signals.append((pid, sig))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(nt.os, "killpg", fake_killpg)

    async def run():
        task = asyncio.create_task(nt.run_argv(["/mock/nuclei"], timeout=30))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(run())
    assert signals == [(proc.pid, signal.SIGTERM)]
