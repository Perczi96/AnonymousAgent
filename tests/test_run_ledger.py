"""Comprehensive tests for v1.6.0 PR 1: persistent SQLite write-ahead run ledger core."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from nanomuse.schema import Function, Message, ToolCall, ToolResult
from nanomuse.tools.base import BaseTool, ToolCollection

import app.server as server
from app.nemo_session import ChatEvent, NemoSession
from app.run_ledger import (
    DB_FILENAME,
    MAX_ARGS_JSON_CHARS,
    MAX_PLAN_SNAPSHOT_CHARS,
    MAX_RESULT_SUMMARY_CHARS,
    SCHEMA_VERSION,
    TRUNCATION_MARKER,
    RunLedgerCorruptionError,
    RunLedgerStore,
    RunLedgerValidationError,
    classify_tool_mutating,
)
from app.storage_safety import (
    get_run_ledger_storage_health,
    get_storage_health,
    record_run_ledger_health,
    reset_storage_health,
)
from app.version import APP_VERSION


def _make_settings() -> dict[str, Any]:
    return {
        "ui_language": "pl",
        "llm": {
            "provider": "openai",
            "model": "test-model",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "sk-test-dummy-key-do-not-leak-1234567890",
        },
        "max_tool_calls_per_task": 30,
    }


def _make_tool_call(tc_id: str, name: str, args: dict[str, Any]) -> ToolCall:
    return ToolCall(
        id=tc_id,
        name=name,
        arguments=args,
        function=Function(name=name, arguments=json.dumps(args, ensure_ascii=False)),
    )


class _FakeResp:
    def __init__(self, content: str = "", tool_calls: list[ToolCall] | None = None, finish_reason: str = "stop"):
        self.content = content
        self.tool_calls = tool_calls or []
        self.finish_reason = finish_reason
        self.usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
        self.model = "test-model"

    def to_message(self) -> Message:
        msg = Message.assistant(self.content or None)
        if self.tool_calls:
            msg.tool_calls = self.tool_calls
        return msg


class _ScriptedLLM:
    def __init__(self, steps: list[Any]):
        self._steps = list(steps)
        self.calls: list[Any] = []

    async def ask(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        item = self._steps.pop(0)
        if callable(item):
            return await item(messages, kwargs)
        return item


class _DummyTool(BaseTool):
    name: str = "dummy"
    description: str = "dummy tool"
    parameters: dict[str, Any] = {"type": "object", "properties": {}}

    def __init__(self, tool_name: str, fn):
        super().__init__(name=tool_name, description=f"test tool {tool_name}")
        self._fn = fn

    async def execute(self, **kwargs):
        return await self._fn(**kwargs)


class _AllowSentinel:
    async def guard(self, tc, tool):
        args = tc.arguments if isinstance(tc.arguments, dict) else {}
        return await tool.execute(**args)


class _BlockSentinel:
    async def guard(self, tc, tool):
        return ToolResult.fail(f"Sentinel blocked '{tc.name}' for policy test")


# ---------------------------------------------------------------------------
# 1. Full lifecycle + heartbeat + last_checkpoint_seq
# ---------------------------------------------------------------------------

def test_full_lifecycle_all_step_statuses_and_checkpoints(tmp_path):
    store = RunLedgerStore(tmp_path)
    t0 = 1_700_000_000.0
    run = store.begin_run(
        run_id="run-lifecycle",
        session_id="sess-1",
        model="gpt-test",
        provider="openai",
        app_version="1.5.2",
        plan_snapshot=[{"id": "1", "text": "Step 1", "status": "in_progress"}],
        now=t0,
    )
    assert run is not None
    assert run["status"] == "running"
    assert run["parent_run_id"] is None
    assert run["kind"] == "chat"
    assert run["last_checkpoint_seq"] == 0
    assert run["heartbeat_at"] == t0

    assert store.heartbeat("run-lifecycle", now=t0 + 1.0) is True

    outcomes = [
        ("web_search", {"query": "a"}, "completed", "ok", None),
        ("shell", {"command": "false"}, "failed", "exit 1", None),
        ("shell", {"command": "rm -rf /"}, "blocked", "sentinel blocked", None),
        ("files", {"action": "write", "path": "x.txt"}, "rejected", "denied", "deny"),
        ("web_fetch", {"url": "https://example.com"}, "skipped", "takeover", None),
        ("shell", {"command": "echo hi"}, "completed", "hi", "allow"),
    ]
    seqs = []
    for i, (tool, args, final_status, summary, approval) in enumerate(outcomes, 1):
        seq = store.record_step_intended(
            run_id="run-lifecycle",
            tool_name=tool,
            args=args,
            tool_call_id=f"tc-{i}",
            now=t0 + i * 2,
        )
        assert seq == i
        seqs.append(seq)
        ok = store.record_step_result(
            run_id="run-lifecycle",
            seq=seq,
            status=final_status,
            result_summary=summary,
            approval=approval,
            now=t0 + i * 2 + 0.5,
        )
        assert ok is True

    assert store.finish_run("run-lifecycle", "completed", now=t0 + 20.0) is True
    # Subsequent finish_run on already-completed run is a no-op
    assert store.finish_run("run-lifecycle", "interrupted", now=t0 + 30.0) is False

    loaded = store.get_run("run-lifecycle")
    assert loaded is not None
    assert loaded["status"] == "completed"
    assert loaded["last_checkpoint_seq"] == 6
    assert loaded["heartbeat_at"] == t0 + 20.0
    assert loaded["finished_at"] == t0 + 20.0
    assert [s["status"] for s in loaded["steps"]] == [
        "completed", "failed", "blocked", "rejected", "skipped", "completed"
    ]
    assert loaded["steps"][3]["approval"] == "deny"
    assert loaded["steps"][5]["approval"] == "allow"

    listed = store.list_runs("sess-1")
    assert len(listed) == 1
    assert "args_redacted_json" not in listed[0]
    assert listed[0]["step_counts"]["completed"] == 2
    assert listed[0]["step_counts"]["failed"] == 1
    assert listed[0]["step_counts"]["blocked"] == 1
    assert listed[0]["step_counts"]["rejected"] == 1
    assert listed[0]["step_counts"]["skipped"] == 1
    assert listed[0]["step_counts"]["intended"] == 0


# ---------------------------------------------------------------------------
# 2. Write-ahead: sequential + parallel web_search + parallel subagent_run
# ---------------------------------------------------------------------------

def test_write_ahead_visible_during_tool_execution_sequential_and_parallel(tmp_path):
    sess = NemoSession(tmp_path, _make_settings(), "wa-sess", "workspace", load_existing=False)
    store = RunLedgerStore(tmp_path)
    observed: dict[str, list[str]] = {"seq": [], "pweb": [], "psub": []}

    async def shell_fn(**kwargs):
        r = store.get_run("run-wa-seq")
        observed["seq"] = [(s["tool_name"], s["status"], s["mutating"]) for s in r["steps"]]
        return ToolResult(output="ran ok")

    async def web_fn(**kwargs):
        r = store.get_run("run-wa-pweb")
        observed["pweb"].append(str(sum(1 for s in r["steps"] if s["status"] == "intended")))
        return ToolResult(output="search hit")

    async def sub_fn(**kwargs):
        r = store.get_run("run-wa-psub")
        observed["psub"].append(str(sum(1 for s in r["steps"] if s["status"] == "intended")))
        return ToolResult(output="subagent ok")

    sess.sentinel = _AllowSentinel()

    async def _noop_refresh(force: bool = False):
        return None

    sess.refresh_mcp_tools = _noop_refresh  # type: ignore[assignment]

    # Sequential write-ahead + immediate user message persistence check
    saved_before_llm = {}

    async def check_user_saved(messages, kw):
        on_disk = json.loads((tmp_path / "data" / "sessions" / "wa-sess.json").read_text(encoding="utf-8"))
        saved_before_llm["user_present"] = any(
            m.get("role") == "user" and "Check write ahead" in str(m.get("content") or "")
            for m in on_disk.get("messages", [])
        )
        return _FakeResp(tool_calls=[_make_tool_call("c1", "shell", {"command": "echo hi"})])

    sess.tools = ToolCollection(_DummyTool("shell", shell_fn))
    sess.llm = _ScriptedLLM([check_user_saved, _FakeResp(content="Done seq.")])
    asyncio.run(sess.chat("Check write ahead", lambda ev: None, _run_id="run-wa-seq"))
    assert saved_before_llm["user_present"] is True
    assert observed["seq"] == [("shell", "intended", True)]
    assert store.get_run("run-wa-seq")["steps"][0]["status"] == "completed"

    # Parallel web_search write-ahead
    sess.tools = ToolCollection(_DummyTool("web_search", web_fn))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[
            _make_tool_call("w1", "web_search", {"query": "q1"}),
            _make_tool_call("w2", "web_search", {"query": "q2"}),
        ]),
        _FakeResp(content="Done pweb."),
    ])
    asyncio.run(sess.chat("Parallel web", lambda ev: None, _run_id="run-wa-pweb"))
    assert observed["pweb"] and all(int(c) == 2 for c in observed["pweb"])
    pw_steps = store.get_run("run-wa-pweb")["steps"]
    assert len(pw_steps) == 2 and all(s["status"] == "completed" and s["mutating"] is False for s in pw_steps)

    # Parallel subagent_run write-ahead (one research=0, one staging_files=1)
    sess.tools = ToolCollection(_DummyTool("subagent_run", sub_fn))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[
            _make_tool_call("s1", "subagent_run", {"title": "R", "task": "t1", "mode": "research"}),
            _make_tool_call("s2", "subagent_run", {"title": "W", "task": "t2", "mode": "staging_files"}),
        ]),
        _FakeResp(content="Done psub."),
    ])
    asyncio.run(sess.chat("Parallel sub", lambda ev: None, _run_id="run-wa-psub"))
    assert observed["psub"] and all(int(c) == 2 for c in observed["psub"])
    ps_steps = store.get_run("run-wa-psub")["steps"]
    assert len(ps_steps) == 2
    assert ps_steps[0]["mutating"] is False and ps_steps[0]["status"] == "completed"
    assert ps_steps[1]["mutating"] is True and ps_steps[1]["status"] == "completed"


# ---------------------------------------------------------------------------
# 3. Crash recovery + idempotency + session interrupted flag on startup
# ---------------------------------------------------------------------------

def test_crash_recovery_semantics_idempotency_and_session_interrupted(tmp_path, monkeypatch):
    reset_storage_health()
    store = RunLedgerStore(tmp_path)
    store.begin_run(run_id="crash-1", session_id="crash-sess", now=100.0)
    seq_mut = store.record_step_intended(
        run_id="crash-1", tool_name="shell", args={"command": "echo write"}, mutating=True, now=101.0
    )
    seq_ro = store.record_step_intended(
        run_id="crash-1", tool_name="web_search", args={"query": "read"}, mutating=False, now=102.0
    )
    # Also create an active run that must NOT be marked crashed
    store.begin_run(run_id="active-1", session_id="active-sess", now=103.0)

    # Simulate fresh process/store
    fresh = RunLedgerStore(tmp_path)
    recovered = fresh.recover_crashed_runs(active_run_ids={"active-1"}, now=200.0)
    assert len(recovered) == 1
    assert recovered[0]["run_id"] == "crash-1"
    assert recovered[0]["unknown_steps"] == 1
    assert recovered[0]["failed_steps"] == 1

    crashed_run = fresh.get_run("crash-1")
    assert crashed_run["status"] == "crashed"
    assert crashed_run["finished_at"] == 200.0
    by_seq = {s["seq"]: s for s in crashed_run["steps"]}
    assert by_seq[seq_mut]["status"] == "unknown"  # NEVER failed, NEVER deleted
    assert by_seq[seq_ro]["status"] == "failed"
    assert fresh.get_run("active-1")["status"] == "running"

    # Idempotency: second recovery finds nothing new
    recovered_again = fresh.recover_crashed_runs(active_run_ids={"active-1"}, now=300.0)
    assert recovered_again == []
    assert fresh.get_run("crash-1")["finished_at"] == 200.0
    assert fresh.latest_interrupted_run("crash-sess")["run_id"] == "crash-1"

    rl_health = get_run_ledger_storage_health()
    assert rl_health["recovered_runs"] == 1
    assert rl_health["recovered_unknown_steps"] == 1

    # Verify lifespan startup recovery marks persisted session interrupted=True
    sess = NemoSession(tmp_path, _make_settings(), "lifespan-sess", "workspace", load_existing=False)
    sess.interrupted = False
    sess.save(touch=True)
    fresh.begin_run(run_id="crash-ls", session_id="lifespan-sess", now=400.0)
    fresh.record_step_intended(run_id="crash-ls", tool_name="shell", args={"command": "ls"}, now=401.0)

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()
    server.INTERRUPTED_SESSIONS.clear()
    with TestClient(server.create_app()):
        pass
    assert server.INTERRUPTED_SESSIONS.get("lifespan-sess") is True
    reloaded = NemoSession(tmp_path, _make_settings(), "lifespan-sess", "workspace", load_existing=True)
    assert reloaded.interrupted is True


# ---------------------------------------------------------------------------
# 4. Graceful shutdown / Stop closes run as interrupted, not crashed
# ---------------------------------------------------------------------------

def test_stop_and_graceful_shutdown_mark_run_interrupted(tmp_path, monkeypatch):
    # Case A: explicit cancel_event (Stop)
    sess = NemoSession(tmp_path, _make_settings(), "stop-sess", "workspace", load_existing=False)
    cancel = asyncio.Event()

    async def slow_llm(messages, kw):
        cancel.set()
        return _FakeResp(content="should not finish cleanly")

    sess.llm = _ScriptedLLM([slow_llm])
    asyncio.run(sess.chat("stop me", lambda ev: None, cancel_event=cancel, _run_id="run-stop"))
    run = RunLedgerStore(tmp_path).get_run("run-stop")
    assert run is not None and run["status"] == "interrupted"

    # Case B: _graceful_cleanup safety net closes running active chat as interrupted
    store = RunLedgerStore(tmp_path)
    store.begin_run(run_id="run-shutdown", session_id="stop-sess")
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.delenv("NEMO_SKIP_SESSION_SHUTDOWN_SAVE", raising=False)
    monkeypatch.delenv("NEMO_SHUTTING_DOWN_READ_ONLY", raising=False)
    server.ACTIVE_CHATS["stop-sess"] = {"run_id": "run-shutdown", "cancel": asyncio.Event(), "task": None}
    try:
        asyncio.run(server._graceful_cleanup())
    finally:
        server.ACTIVE_CHATS.pop("stop-sess", None)
    assert store.get_run("run-shutdown")["status"] == "interrupted"


# ---------------------------------------------------------------------------
# 5. Research-gate / verifier recursion shares a single run
# ---------------------------------------------------------------------------

def test_recursive_research_gate_and_verifier_do_not_create_second_run(tmp_path, monkeypatch):
    import app.verification as verification

    sess = NemoSession(tmp_path, _make_settings(), "rec-sess", "workspace", load_existing=False)
    sess.exact_mode = True
    sess.sentinel = _AllowSentinel()
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess.tools = ToolCollection(_DummyTool("web_search", lambda **kw: asyncio.sleep(0, result=ToolResult(output="ok"))))

    gate_calls = {"n": 0}

    def fake_gate(*args, **kwargs):
        gate_calls["n"] += 1
        if gate_calls["n"] == 1:
            return {"required": True, "met": False, "overridden": False, "searches": 0, "min_search_calls": 1, "sources": 0, "min_sources_opened": 0}
        return {"required": False, "met": True, "overridden": False, "searches": 1, "min_search_calls": 1, "sources": 0, "min_sources_opened": 0}

    async def fake_verifier(*args, **kwargs):
        if kwargs.get("plan") is not None or args:
            if not getattr(fake_verifier, "done", False):
                fake_verifier.done = True
                return {"verified": False, "issues": ["add check"], "retry": True, "retry_instruction": "verify again"}
        return {"verified": True, "issues": [], "retry": False, "retry_instruction": ""}

    monkeypatch.setattr(verification, "evaluate_research_gate", fake_gate)
    monkeypatch.setattr("app.nemo_session.run_verifier", fake_verifier)

    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("t1", "web_search", {"query": "first"})]),
        _FakeResp(content="draft 1"),
        _FakeResp(content="draft 2 after gate"),
        _FakeResp(content="final after verifier"),
    ])
    asyncio.run(sess.chat("research task", lambda ev: None, _run_id="run-single-rec"))
    runs = RunLedgerStore(tmp_path).list_runs("rec-sess")
    assert len(runs) == 1
    assert runs[0]["run_id"] == "run-single-rec"
    assert runs[0]["status"] == "completed"


# ---------------------------------------------------------------------------
# 6. Automations do not create runs; subagent is single step of parent
# ---------------------------------------------------------------------------

def test_automation_creates_no_run_and_subagent_is_single_parent_step(tmp_path):
    sess = NemoSession(tmp_path, _make_settings(), "auto-sess", "workspace", load_existing=False)
    sess.llm = _ScriptedLLM([_FakeResp(content="automation answer")])
    # Calling chat without _run_id (exact path used by app/automations.py)
    asyncio.run(sess.chat("scheduled task", lambda ev: None))
    assert not (tmp_path / "data" / DB_FILENAME).exists()

    # Subagent is recorded as a single step of the parent run
    sess.sentinel = _AllowSentinel()
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess.tools = ToolCollection(_DummyTool("subagent_run", lambda **kw: asyncio.sleep(0, result=ToolResult(output="sub ok"))))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("sa1", "subagent_run", {"title": "S", "task": "t", "mode": "research"})]),
        _FakeResp(content="parent done"),
    ])
    asyncio.run(sess.chat("run sub", lambda ev: None, _run_id="run-parent-sub"))
    runs = RunLedgerStore(tmp_path).list_runs("auto-sess")
    assert len(runs) == 1
    detail = RunLedgerStore(tmp_path).get_run("run-parent-sub")
    assert len(detail["steps"]) == 1
    assert detail["steps"][0]["tool_name"] == "subagent_run"
    assert detail["steps"][0]["mutating"] is False


# ---------------------------------------------------------------------------
# 7. Table-driven mutation classification
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("tool_name", "args", "expected"),
    [
        # Read-only allowlist
        ("web_search", {"query": "x"}, False),
        ("web_fetch", {"url": "https://example.com"}, False),
        ("browser_read_page", {"mode": "ax"}, False),
        ("browser_list_tabs", {}, False),
        ("browser_screenshot", {}, False),
        ("browser_wait", {"seconds": 1}, False),
        ("browser_wait_for_text", {"text": "ok"}, False),
        ("browser_scroll", {"direction": "down"}, False),
        ("document_read", {"path": "a.pdf"}, False),
        ("plan_update", {"action": "update"}, False),
        # Action-dependent
        ("files", {"action": "read", "path": "a"}, False),
        ("files", {"action": "list", "path": "."}, False),
        ("files", {"action": "search", "query": "foo"}, False),
        ("files", {"action": "write", "path": "a"}, True),
        ("files", {"action": "append", "path": "a"}, True),
        ("files", {"action": "edit", "path": "a"}, True),
        ("files", {"action": "delete", "path": "a"}, True),
        ("files", {"action": "unknown_action"}, True),
        ("files", {}, True),
        ("memory", {"action": "search", "query": "x"}, False),
        ("memory", {"action": "list"}, False),
        ("memory", {"action": "save", "text": "x"}, True),
        ("memory", {"action": "delete", "id": "1"}, True),
        ("memory", {}, True),
        ("background_process", {"action": "list"}, False),
        ("background_process", {"action": "logs"}, False),
        ("background_process", {"action": "log"}, False),
        ("background_process", {"action": "status"}, False),
        ("background_process", {"action": "start", "command": "ls"}, True),
        ("background_process", {"action": "stop", "id": "1"}, True),
        ("background_process", {}, True),
        ("tools_manager", {"action": "list"}, False),
        ("tools_manager", {"action": "check"}, False),
        ("tools_manager", {"action": "install"}, True),
        ("tools_manager", {"action": "remove"}, True),
        ("tools_manager", {}, True),
        ("subagent_run", {"mode": "readonly"}, False),
        ("subagent_run", {"mode": "research"}, False),
        ("subagent_run", {"mode": "staging_files"}, True),
        ("subagent_run", {}, True),
        # Always mutating
        ("shell", {"command": "ls"}, True),
        ("python_execute", {"code": "print(1)"}, True),
        ("file_edit", {"path": "a"}, True),
        ("download_file", {"url": "https://example.com/a"}, True),
        ("browser_click", {"id": 1}, True),
        ("browser_type", {"text": "abc"}, True),
        ("browser_fill_form", {}, True),
        ("browser_press_key", {"key": "Enter"}, True),
        ("browser_select", {}, True),
        ("browser_navigate", {"url": "https://example.com"}, True),
        ("browser_open_tab", {"url": "https://example.com"}, True),
        ("browser_close_tab", {}, True),
        ("browser_go_back", {}, True),
        # Opt-in & MCP & unknown default to mutating
        ("nuclei", {"target": "example.com"}, True),
        ("virtual_desktop", {"action": "click"}, True),
        ("clipboard", {"action": "read"}, True),
        ("browser_eval_js", {"script": "1+1"}, True),
        ("browser_recipe", {"action": "list"}, True),
        ("mcp__github__list_issues", {}, True),
        ("mcp_list_tools", {}, True),
        ("totally_unknown_tool", {}, True),
        ("", {}, True),
    ],
)
def test_mutation_classification_table(tool_name, args, expected):
    assert classify_tool_mutating(tool_name, args) is expected


# ---------------------------------------------------------------------------
# 8. Redaction + sensitive session metadata-only + hard size caps
# ---------------------------------------------------------------------------

def test_redaction_raw_bytes_sensitive_session_and_size_caps(tmp_path):
    store = RunLedgerStore(tmp_path)
    arg_secret = "sk-SUPERSECRETTOKEN1234567890abcdef"
    res_secret = "ghp_ABCDEF1234567890SECRETVALUE"
    store.begin_run(
        run_id="run-redact",
        session_id="sess-redact",
        plan_snapshot=[{"id": "1", "text": "x" * 6000, "status": "done"}],
    )
    seq = store.record_step_intended(
        run_id="run-redact",
        tool_name="shell",
        args={"command": f"curl -H 'Authorization: Bearer {arg_secret}' https://example.com", "api_key": arg_secret, "big": "A" * 5000},
    )
    store.record_step_result(
        run_id="run-redact",
        seq=seq,
        status="completed",
        result_summary=f"token={res_secret} " + ("B" * 3000),
    )
    store.finish_run("run-redact", "completed")

    # Sensitive session step via NemoSession
    sess = NemoSession(tmp_path, _make_settings(), "sens-sess", "workspace", load_existing=False)
    sess.sentinel = _AllowSentinel()
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]

    async def cookie_tool(**kwargs):
        res = ToolResult(output="sessionid=SUPER_COOKIE_VALUE_XYZ123")
        object.__setattr__(res, "_nemo_sensitive_session_data", True)
        return res

    sess.tools = ToolCollection(_DummyTool("browser_eval_js", cookie_tool))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("ev1", "browser_eval_js", {"script": "document.cookie"})]),
        _FakeResp(content="done"),
    ])
    asyncio.run(sess.chat("eval cookie", lambda ev: None, _run_id="run-sens"))

    # Inspect raw DB bytes (no connections open)
    raw = (tmp_path / "data" / DB_FILENAME).read_bytes()
    assert arg_secret.encode() not in raw
    assert res_secret.encode() not in raw
    assert b"SUPER_COOKIE_VALUE_XYZ123" not in raw

    # Hard caps + truncation markers
    run_r = store.get_run("run-redact")
    assert len(run_r["plan_snapshot_json"]) <= MAX_PLAN_SNAPSHOT_CHARS
    assert run_r["plan_snapshot_json"].endswith(TRUNCATION_MARKER)
    step_r = run_r["steps"][0]
    assert len(step_r["args_redacted_json"]) <= MAX_ARGS_JSON_CHARS
    assert step_r["args_redacted_json"].endswith(TRUNCATION_MARKER)
    assert len(step_r["result_summary"]) <= MAX_RESULT_SUMMARY_CHARS
    assert step_r["result_summary"].endswith(TRUNCATION_MARKER)

    # Sensitive session saved metadata only
    sens_step = store.get_run("run-sens")["steps"][0]
    assert sens_step["args_redacted_json"] is None
    assert sens_step["result_summary"] is None
    assert sens_step["tool_name"] == "browser_eval_js"
    assert sens_step["status"] == "completed"


# ---------------------------------------------------------------------------
# 9. Corrupt DB: quarantine + fresh DB + health + startup survives
# ---------------------------------------------------------------------------

def test_corrupt_db_quarantined_and_health_reported(tmp_path, monkeypatch):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    db_path = data_dir / DB_FILENAME
    db_path.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE" * 10)

    store = RunLedgerStore(tmp_path, auto_quarantine=True)
    status = store.initialize()
    assert status["state"] == "quarantined_reset"

    q_files = list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))
    assert len(q_files) == 1
    if os.name != "nt":
        assert (stat.S_IMODE(q_files[0].stat().st_mode) & 0o077) == 0

    diag = store.diagnostics()
    assert diag["schema_version"] == SCHEMA_VERSION
    assert diag["journal_mode"].lower() == "delete"

    sh = get_storage_health()
    assert sh["status"] == "storage_warning"
    assert sh["run_ledger"] == "quarantined"
    assert sh["run_ledger_quarantine_count"] == 1

    # App startup does not crash on corrupt DB
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    with TestClient(server.create_app()) as client:
        assert client.get("/api/health").status_code == 200


# ---------------------------------------------------------------------------
# 10. No -wal / -shm files, user_version=1, POSIX 0o600
# ---------------------------------------------------------------------------

def test_no_wal_shm_user_version_and_permissions(tmp_path):
    store = RunLedgerStore(tmp_path)
    store.begin_run(run_id="r-wal", session_id="s-wal")
    store.finish_run("r-wal", "completed")
    db_path = tmp_path / "data" / DB_FILENAME
    assert db_path.is_file()
    assert not db_path.with_name(db_path.name + "-wal").exists()
    assert not db_path.with_name(db_path.name + "-shm").exists()
    if os.name != "nt":
        assert (stat.S_IMODE(db_path.stat().st_mode) & 0o077) == 0
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "delete"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 11. Retention: old completed deleted, unknown protected up to 50
# ---------------------------------------------------------------------------

def test_retention_prunes_old_completed_and_bounds_unknown(tmp_path):
    store = RunLedgerStore(tmp_path)
    now = 1_800_000_000.0
    # 1 old completed (>30 days)
    store.begin_run(run_id="old-done", session_id="ret-s", now=now - 40 * 86400)
    store.finish_run("old-done", "completed", now=now - 40 * 86400 + 5)
    # 1 recent completed
    store.begin_run(run_id="new-done", session_id="ret-s", now=now - 1 * 86400)
    store.finish_run("new-done", "completed", now=now - 1 * 86400 + 5)
    # 55 crashed runs with unknown steps
    for i in range(55):
        rid = f"unk-{i:02d}"
        store.begin_run(run_id=rid, session_id="ret-s", now=now - 100 * 86400 + i)
        seq = store.record_step_intended(run_id=rid, tool_name="shell", args={"command": "x"}, mutating=True, now=now - 100 * 86400 + i)
        store.record_step_result(run_id=rid, seq=seq, status="unknown", now=now - 100 * 86400 + i)
        store.finish_run(rid, "crashed", now=now - 100 * 86400 + i)

    pruned = store.prune(completed_max_age_days=30, max_runs_per_session=200, max_unknown_per_session=50, now=now)
    assert pruned["deleted_old_completed"] == 1
    assert pruned["deleted_excess_unknown"] == 5
    assert store.get_run("old-done") is None
    assert store.get_run("new-done") is not None
    assert store.get_run("unk-00") is None  # oldest 5 dropped
    assert store.get_run("unk-04") is None
    assert store.get_run("unk-05") is not None  # newest 50 kept
    assert store.get_run("unk-54") is not None


# ---------------------------------------------------------------------------
# 12. Read-only API: list, detail, 404, cross-session 404, no secrets
# ---------------------------------------------------------------------------

def test_runs_read_only_api(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()

    sess_a = NemoSession(tmp_path, _make_settings(), "api-a", "workspace", load_existing=False)
    sess_a.save(touch=True)
    sess_b = NemoSession(tmp_path, _make_settings(), "api-b", "workspace", load_existing=False)
    sess_b.save(touch=True)

    store = RunLedgerStore(tmp_path)
    secret = "nvapi-SECRETAPIKEY1234567890"
    store.begin_run(run_id="api-run-1", session_id="api-a")
    seq = store.record_step_intended(run_id="api-run-1", tool_name="shell", args={"api_key": secret, "cmd": "ls"})
    store.record_step_result(run_id="api-run-1", seq=seq, status="completed", result_summary=f"ok {secret}")
    store.finish_run("api-run-1", "completed")

    with TestClient(server.create_app()) as client:
        # 404 for unknown session
        assert client.get("/api/sessions/nonexistent/runs").status_code == 404
        assert client.get("/api/sessions/nonexistent/runs/api-run-1").status_code == 404
        # 404 for unknown run & cross-session run
        assert client.get("/api/sessions/api-a/runs/missing").status_code == 404
        assert client.get("/api/sessions/api-b/runs/api-run-1").status_code == 404
        # List returns metadata + step_counts only (no args/results)
        r_list = client.get("/api/sessions/api-a/runs")
        assert r_list.status_code == 200
        body = r_list.json()
        assert body["ok"] is True and len(body["runs"]) == 1
        assert "args_redacted_json" not in body["runs"][0]
        assert "result_summary" not in body["runs"][0]
        assert body["runs"][0]["step_counts"]["completed"] == 1
        assert secret not in r_list.text
        # Detail returns redacted steps
        r_det = client.get("/api/sessions/api-a/runs/api-run-1")
        assert r_det.status_code == 200
        det = r_det.json()["run"]
        assert det["run_id"] == "api-run-1"
        assert det["steps"][0]["tool_name"] == "shell"
        assert secret not in r_det.text
        # No write methods allowed
        assert client.post("/api/sessions/api-a/runs", json={}).status_code == 405
        assert client.delete("/api/sessions/api-a/runs/api-run-1").status_code == 405


# ---------------------------------------------------------------------------
# 13. Ledger write error degrades gracefully without breaking chat
# ---------------------------------------------------------------------------

def test_ledger_write_failure_does_not_break_chat_and_surfaces_degradation(tmp_path, monkeypatch):
    reset_storage_health()
    sess = NemoSession(tmp_path, _make_settings(), "deg-sess", "workspace", load_existing=False)
    sess.save(touch=True)

    def boom(self, **kwargs):
        raise OSError("disk read-only")

    monkeypatch.setattr(RunLedgerStore, "begin_run", boom)
    sess.llm = _ScriptedLLM([_FakeResp(content="still works!")])
    answer = asyncio.run(sess.chat("hello", lambda ev: None, _run_id="run-deg"))
    assert "still works!" in answer
    assert sess.run_ledger_degraded is True
    assert sess.run_ledger_error == "OSError"
    sh = get_storage_health()
    assert sh["status"] == "storage_warning"
    assert sh["run_ledger"] == "degraded"
    assert sh["run_ledger_write_error_count"] >= 1

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS["deg-sess"] = sess
    try:
        with TestClient(server.create_app()) as client:
            st = client.get("/api/chat/status/deg-sess").json()
            assert st["run_ledger_degraded"] is True
            assert st["run_ledger_error"] == "OSError"
            s_info = client.get("/api/session/deg-sess").json()
            assert s_info["run_ledger_degraded"] is True
    finally:
        server.SESSIONS.pop("deg-sess", None)


# ---------------------------------------------------------------------------
# 14. NEMO_SHUTTING_DOWN_READ_ONLY=1 blocks all writes and DB creation
# ---------------------------------------------------------------------------

def test_read_only_shutdown_guard_blocks_all_ledger_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("NEMO_SHUTTING_DOWN_READ_ONLY", "1")
    store = RunLedgerStore(tmp_path)
    assert store.begin_run(run_id="ro-1", session_id="ro-sess") is None
    assert store.heartbeat("ro-1") is False
    assert store.record_step_intended(run_id="ro-1", tool_name="shell", args={"command": "x"}) == 0
    assert store.record_step_result(run_id="ro-1", seq=1, status="completed") is False
    assert store.finish_run("ro-1", "interrupted") is False
    assert store.recover_crashed_runs() == []
    assert store.prune()["total_deleted"] == 0
    assert not (tmp_path / "data" / DB_FILENAME).exists()


# ---------------------------------------------------------------------------
# 15. Blocked (loop / sentinel / budget) & rejected (HITL) steps recorded
# ---------------------------------------------------------------------------

def test_blocked_and_rejected_steps_are_recorded_in_ledger(tmp_path):
    sess = NemoSession(tmp_path, _make_settings(), "blk-sess", "workspace", load_existing=False)
    sess.sentinel = _BlockSentinel()
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess.tools = ToolCollection(_DummyTool("shell", lambda **kw: asyncio.sleep(0, result=ToolResult(output="nope"))))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("b1", "shell", {"command": "echo x"})]),
        _FakeResp(content="done"),
    ])
    asyncio.run(sess.chat("try blocked", lambda ev: None, _run_id="run-blocked"))
    steps = RunLedgerStore(tmp_path).get_run("run-blocked")["steps"]
    assert len(steps) == 1 and steps[0]["status"] == "blocked"

    # HITL rejected step
    sess2 = NemoSession(
        tmp_path,
        {**_make_settings(), "ask_before_risky": True},
        "hitl-sess",
        "workspace",
        load_existing=False,
    )
    sess2.sentinel = _AllowSentinel()
    sess2.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess2.tools = ToolCollection(_DummyTool("shell", lambda **kw: asyncio.sleep(0, result=ToolResult(output="should not run"))))

    async def fake_wait(aid):
        return {"decision": "deny"}

    sess2.approvals.wait = fake_wait  # type: ignore[assignment]
    sess2.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("h1", "shell", {"command": "rm -rf /tmp/test_dummy"})]),
        _FakeResp(content="ok rejected"),
    ])
    asyncio.run(sess2.chat("try risky", lambda ev: None, _run_id="run-rejected"))
    steps2 = RunLedgerStore(tmp_path).get_run("run-rejected")["steps"]
    assert len(steps2) == 1
    assert steps2[0]["status"] == "rejected"
    assert steps2[0]["approval"] == "deny"


# ---------------------------------------------------------------------------
# 16. KV-Cache, VERSION, SW cache prefix invariants
# ---------------------------------------------------------------------------

def test_kv_cache_and_version_invariants_unchanged(tmp_path):
    assert APP_VERSION == "1.5.2"
    repo_root = Path(__file__).resolve().parents[1]
    assert (repo_root / "VERSION").read_text(encoding="utf-8").strip() == "1.5.2"
    sw_text = (repo_root / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert "nemo-shell-v1.5.2-r56" in sw_text
    assert "const CACHE='nemo-shell-v1.5.2-r57';" in sw_text

    sess = NemoSession(tmp_path, _make_settings(), "kv-rl-check", "workspace", load_existing=False)
    tools = sess._get_kv_tool_params()
    assert len(tools) == 36
    assert sess._get_kv_prefix_bytes() == sess._get_kv_prefix_bytes()


# ---------------------------------------------------------------------------
# 17. PR #14 audit regressions (P1-1, P1-2, P2-1, P2-2)
# ---------------------------------------------------------------------------

def _parse_sse_events(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in body.splitlines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def test_p1_1_finalized_steps_are_immutable_including_unknown(tmp_path):
    store = RunLedgerStore(tmp_path)
    t0 = 1_700_010_000.0
    store.begin_run(run_id="run-imm", session_id="s-imm", now=t0)

    # Create step 1 (finalized as unknown), step 2 (intended -> stays intended), step 3 (completed)
    s1 = store.record_step_intended(run_id="run-imm", tool_name="shell", args={"command": "echo 1"}, now=t0 + 1)
    assert store.record_step_result(run_id="run-imm", seq=s1, status="unknown", result_summary="unknown outcome", now=t0 + 2) is True

    s2 = store.record_step_intended(run_id="run-imm", tool_name="web_search", args={"query": "keep"}, now=t0 + 3)
    s3 = store.record_step_intended(run_id="run-imm", tool_name="web_fetch", args={"url": "https://example.com"}, now=t0 + 4)
    assert store.record_step_result(run_id="run-imm", seq=s3, status="completed", result_summary="ok", now=t0 + 5) is True

    # Attempt to overwrite unknown -> completed (must fail and leave everything untouched)
    assert store.record_step_result(run_id="run-imm", seq=s1, status="completed", result_summary="fake overwrite", approval="allow", now=t0 + 50) is False
    # Attempt to overwrite unknown with sensitive=True (must also fail without scrubbing args)
    assert store.record_step_result(run_id="run-imm", seq=s1, status="failed", sensitive=True, now=t0 + 55) is False
    # Attempt to overwrite completed -> failed
    assert store.record_step_result(run_id="run-imm", seq=s3, status="failed", result_summary="late fail", now=t0 + 60) is False

    run = store.get_run("run-imm")
    assert run["heartbeat_at"] == t0 + 5
    assert run["last_checkpoint_seq"] == 3
    by_seq = {s["seq"]: s for s in run["steps"]}
    assert by_seq[s1]["status"] == "unknown"
    assert by_seq[s1]["result_summary"] == "unknown outcome"
    assert by_seq[s1]["approval"] is None
    assert by_seq[s1]["args_redacted_json"] is not None
    assert by_seq[s1]["finished_at"] == t0 + 2
    assert by_seq[s2]["status"] == "intended"
    assert by_seq[s3]["status"] == "completed"
    assert by_seq[s3]["result_summary"] == "ok"


def test_p1_1_record_step_intended_rejects_missing_or_finished_run(tmp_path):
    store = RunLedgerStore(tmp_path)
    store.begin_run(run_id="run-open", session_id="s-append", now=100.0)
    store.finish_run("run-open", "completed", now=105.0)

    with pytest.raises(RunLedgerValidationError) as exc_missing:
        store.record_step_intended(run_id="does-not-exist", tool_name="shell", args={"command": "ls"})
    assert exc_missing.value.code == "run_not_found"

    with pytest.raises(RunLedgerValidationError) as exc_done:
        store.record_step_intended(run_id="run-open", tool_name="shell", args={"command": "ls"})
    assert exc_done.value.code == "run_not_running"

    assert store.get_run("run-open")["steps"] == []

    # Also rejected on crashed / interrupted runs
    store.begin_run(run_id="run-int", session_id="s-append", now=110.0)
    store.finish_run("run-int", "interrupted", now=111.0)
    with pytest.raises(RunLedgerValidationError) as exc_int:
        store.record_step_intended(run_id="run-int", tool_name="web_search", args={"query": "late"})
    assert exc_int.value.code == "run_not_running"
    assert store.get_run("run-int")["steps"] == []


def test_p1_2_begin_run_idempotency_and_conflicts(tmp_path):
    store = RunLedgerStore(tmp_path)
    t0 = 1_700_020_000.0
    first = store.begin_run(
        run_id="run-idem",
        session_id="sess-idem",
        plan_snapshot=[{"id": "1", "text": "initial", "status": "pending"}],
        model="m1",
        provider="p1",
        now=t0,
    )
    seq = store.record_step_intended(run_id="run-idem", tool_name="web_search", args={"query": "q"}, now=t0 + 2)
    store.record_step_result(run_id="run-idem", seq=seq, status="completed", result_summary="ok", now=t0 + 3)

    # Repeating begin_run for same running run/session returns existing row without resetting state
    second = store.begin_run(
        run_id="run-idem",
        session_id="sess-idem",
        plan_snapshot=[{"id": "1", "text": "different", "status": "done"}],
        now=t0 - 100,
    )
    assert second == first or (
        second["run_id"] == "run-idem"
        and second["started_at"] == t0
        and second["heartbeat_at"] == t0 + 3
        and second["last_checkpoint_seq"] == 1
        and "initial" in second["plan_snapshot_json"]
    )
    assert second["started_at"] == t0
    assert second["heartbeat_at"] == t0 + 3
    assert second["last_checkpoint_seq"] == 1
    assert len(store.get_run("run-idem")["steps"]) == 1

    # Different session_id with same run_id -> controlled validation error
    with pytest.raises(RunLedgerValidationError) as exc_mismatch:
        store.begin_run(run_id="run-idem", session_id="other-sess", now=t0 + 10)
    assert exc_mismatch.value.code == "run_session_mismatch"

    # Already finished run_id -> controlled validation error
    store.finish_run("run-idem", "completed", now=t0 + 20)
    with pytest.raises(RunLedgerValidationError) as exc_finished:
        store.begin_run(run_id="run-idem", session_id="sess-idem", now=t0 + 30)
    assert exc_finished.value.code == "run_already_finished"


def test_p1_2_exact_mode_creates_run_before_propose_plan_and_shares_single_run(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()
    server.ACTIVE_CHATS.clear()
    server.INTERRUPTED_SESSIONS.clear()

    sess = NemoSession(tmp_path, _make_settings(), "exact-pre-sess", "workspace", load_existing=False)
    sess.exact_mode = True
    sess.plan_first = False
    sess.sentinel = _AllowSentinel()
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess.tools = ToolCollection(_DummyTool("web_search", lambda **kw: asyncio.sleep(0, result=ToolResult(output="search hit"))))
    sess.llm = _ScriptedLLM([
        _FakeResp(tool_calls=[_make_tool_call("ex1", "web_search", {"query": "exact"})]),
        _FakeResp(content="exact mode done"),
    ])
    sess.save(touch=True)

    seen_during_plan: dict[str, Any] = {}

    async def fake_propose_plan(user_text, emit, image_paths=None, attachments=None):
        runs_now = RunLedgerStore(tmp_path).list_runs("exact-pre-sess")
        seen_during_plan["count"] = len(runs_now)
        seen_during_plan["run_id"] = runs_now[0]["run_id"] if runs_now else None
        seen_during_plan["status"] = runs_now[0]["status"] if runs_now else None
        return {
            "title": "Exact plan",
            "steps": [{"id": "step-1", "text": "Run search", "status": "pending"}],
        }

    sess.propose_plan = fake_propose_plan  # type: ignore[assignment]
    server.SESSIONS["exact-pre-sess"] = sess
    try:
        with TestClient(server.create_app()) as client:
            resp = client.post("/api/chat", json={"session_id": "exact-pre-sess", "text": "do exact task"})
            assert resp.status_code == 200
            events = _parse_sse_events(resp.text)
            meta = next(e for e in events if e.get("type") == "meta")
            sse_run_id = meta["run_id"]
    finally:
        server.SESSIONS.pop("exact-pre-sess", None)

    assert seen_during_plan["count"] == 1
    assert seen_during_plan["run_id"] == sse_run_id
    assert seen_during_plan["status"] == "running"

    all_runs = RunLedgerStore(tmp_path).list_runs("exact-pre-sess")
    assert len(all_runs) == 1
    detail = RunLedgerStore(tmp_path).get_run(sse_run_id)
    assert detail["status"] == "completed"
    assert "Run search" in (detail["plan_snapshot_json"] or "")
    assert len(detail["steps"]) == 1
    assert detail["steps"][0]["tool_name"] == "web_search"
    assert detail["steps"][0]["status"] == "completed"


def test_p1_2_early_return_unknown_skill_closes_prestarted_run(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()
    server.ACTIVE_CHATS.clear()
    server.INTERRUPTED_SESSIONS.clear()

    sess = NemoSession(tmp_path, _make_settings(), "skill-early-sess", "workspace", load_existing=False)
    sess.save(touch=True)
    server.SESSIONS["skill-early-sess"] = sess
    try:
        with TestClient(server.create_app()) as client:
            resp = client.post("/api/chat", json={"session_id": "skill-early-sess", "text": "/no_such_skill_xyz hello"})
            assert resp.status_code == 200
            events = _parse_sse_events(resp.text)
            sse_run_id = next(e for e in events if e.get("type") == "meta")["run_id"]
    finally:
        server.SESSIONS.pop("skill-early-sess", None)

    run = RunLedgerStore(tmp_path).get_run(sse_run_id)
    assert run is not None
    assert run["status"] != "running"
    assert run["status"] == "completed"
    assert run["finished_at"] is not None


def test_p1_2_prestart_ledger_failure_preserves_degraded_flag_and_chat_succeeds(tmp_path, monkeypatch):
    reset_storage_health()
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()
    server.ACTIVE_CHATS.clear()
    server.INTERRUPTED_SESSIONS.clear()

    sess = NemoSession(tmp_path, _make_settings(), "predeg-sess", "workspace", load_existing=False)
    sess.llm = _ScriptedLLM([_FakeResp(content="pre-degraded ok")])
    sess.save(touch=True)

    def boom(self, **kwargs):
        raise OSError("read-only fs")

    monkeypatch.setattr(RunLedgerStore, "begin_run", boom)
    server.SESSIONS["predeg-sess"] = sess
    try:
        with TestClient(server.create_app()) as client:
            resp = client.post("/api/chat", json={"session_id": "predeg-sess", "text": "hello"})
            assert resp.status_code == 200
            assert "pre-degraded ok" in resp.text
            st = client.get("/api/chat/status/predeg-sess").json()
            assert st["run_ledger_degraded"] is True
            assert st["run_ledger_error"] == "OSError"
    finally:
        server.SESSIONS.pop("predeg-sess", None)


def test_p2_health_ok_clears_degraded_preserving_counters_and_not_quarantine(tmp_path):
    reset_storage_health()
    record_run_ledger_health("degraded", reason="write_failed", warning=True, write_error=True)
    record_run_ledger_health("ok", reason="crash_recovered", warning=False, recovered_runs=2, recovered_unknown_steps=1)

    rl = get_run_ledger_storage_health()
    assert rl["run_ledger"] == "ok"
    assert rl["write_error_count"] == 1
    assert rl["recovered_runs"] == 2
    assert rl["recovered_unknown_steps"] == 1

    # Subsequent successful begin_run also clears degraded automatically
    reset_storage_health()
    record_run_ledger_health("degraded", reason="write_failed", warning=True, write_error=True)
    store = RunLedgerStore(tmp_path)
    store.begin_run(run_id="recover-health-1", session_id="s-h")
    rl2 = get_run_ledger_storage_health()
    assert rl2["run_ledger"] == "ok"
    assert rl2["write_error_count"] == 1

    # Quarantine state must NOT be masked by 'ok'
    reset_storage_health()
    record_run_ledger_health("quarantined", reason="corrupt_db", quarantined=True, warning=True)
    record_run_ledger_health("ok", warning=False)
    rl3 = get_run_ledger_storage_health()
    assert rl3["run_ledger"] == "quarantined"
    assert rl3["quarantine_count"] == 1


def test_p2_finish_run_empty_plan_preserves_existing_snapshot(tmp_path):
    store = RunLedgerStore(tmp_path)
    initial_plan = [{"id": "1", "text": "Keep me", "status": "pending"}]
    store.begin_run(run_id="run-keep-plan", session_id="s-plan", plan_snapshot=initial_plan)

    assert store.finish_run("run-keep-plan", "completed", plan_snapshot=[]) is True
    saved = store.get_run("run-keep-plan")
    assert saved["plan_snapshot_json"] is not None
    assert "Keep me" in saved["plan_snapshot_json"]

    store.begin_run(run_id="run-keep-plan-none", session_id="s-plan", plan_snapshot=initial_plan)
    assert store.finish_run("run-keep-plan-none", "interrupted", plan_snapshot=None) is True
    saved2 = store.get_run("run-keep-plan-none")
    assert saved2["plan_snapshot_json"] is not None
    assert "Keep me" in saved2["plan_snapshot_json"]

    # End-to-end via NemoSession when self.plan is cleared before chat exit
    sess = NemoSession(tmp_path, _make_settings(), "s-plan-sess", "workspace", load_existing=False)
    sess.plan = initial_plan

    async def clear_plan_llm(messages, kw):
        sess.plan = []
        return _FakeResp(content="done without clearing ledger plan")

    sess.llm = _ScriptedLLM([clear_plan_llm])
    asyncio.run(sess.chat("check plan preserve", lambda ev: None, _run_id="run-keep-plan-sess"))
    saved3 = store.get_run("run-keep-plan-sess")
    assert saved3["status"] == "completed"
    assert saved3["plan_snapshot_json"] is not None
    assert "Keep me" in saved3["plan_snapshot_json"]

