import asyncio
import asyncio
import json
import time
from types import SimpleNamespace

from nanomuse.schema import Message
from app.context_compress import (
    normalize_system_messages,
    message_payload,
    prune_tool_outputs_by_turn,
    should_recompress_after,
    compress_history,
)


def _turn(i, size=50000):
    call_id = f"speed-call-{i}"
    call = SimpleNamespace(
        id=call_id,
        type="function",
        function=SimpleNamespace(name="shell", arguments='{"cmd":"inspect"}'),
    )
    return [
        Message.user(f"Turn {i}"),
        SimpleNamespace(role="assistant", content="", tool_calls=[call]),
        SimpleNamespace(role="tool", content=(f"result-{i}:" + "x" * size), tool_call_id=call_id, name="shell", tool_calls=[]),
        Message.assistant(f"Finished {i}"),
    ]


def test_system_normalization_keeps_kv_prefix_and_one_dynamic_copy():
    base = Message.system("BASE PROMPT — exact bytes")
    rules = Message.system("=== OBOWIĄZKOWE ZASADY === exact bytes")
    messages = [
        base,
        rules,
        Message.system("[Skill /hacker]\n" + "skill" * 3000),
        Message.system("Przypomnienie stałej instrukcji i zasad Nemo:\n" + "prompt" * 1000),
        Message.system("Przypomnienie stałej instrukcji i zasad Nemo:\n" + "prompt" * 1000),
        Message.system("## Cel główny zadania\n" + "stan" * 2000),
        Message.system("## Cel główny zadania\nAktualny stan zadania."),
        Message.system("[MCP manifest] one"),
        Message.system("[MCP manifest] duplicate"),
        Message.system("[NEMO INTERNAL AUTO-CONTINUE] stale one"),
        Message.system("[NEMO INTERNAL AUTO-CONTINUE] stale two"),
        Message.system("[NEMO INTERNAL OUTPUT-TRUNCATION RECOVERY] stale one"),
        Message.system("[NEMO INTERNAL OUTPUT-TRUNCATION RECOVERY] stale two"),
    ]
    prefix_before = json.dumps([message_payload(m) for m in messages[:2]], ensure_ascii=False, separators=(",", ":"))
    compacted = normalize_system_messages(messages)
    prefix_after = json.dumps([message_payload(m) for m in compacted[:2]], ensure_ascii=False, separators=(",", ":"))
    assert prefix_after == prefix_before
    systems = [str(m.content) for m in compacted if getattr(m, "role", None) == "system"]
    anti = [x for x in systems if x.startswith("Przypomnienie stałej instrukcji")]
    assert len(anti) == 1 and len(anti[0]) < 300
    assert sum("## Cel główny zadania" in x for x in systems) == 1
    assert sum(x.startswith("[Skill /") for x in systems) == 1
    assert sum("[MCP manifest]" in x for x in systems) == 1
    assert sum("[NEMO INTERNAL AUTO-CONTINUE]" in x for x in systems) == 1
    assert sum("[NEMO INTERNAL OUTPUT-TRUNCATION RECOVERY]" in x for x in systems) == 1
    state = next(x for x in systems if "## Cel główny zadania" in x)
    assert len(state) <= 5000


def test_tool_pruning_preserves_latest_turn_and_keeps_call_result_pair():
    messages = []
    for i in range(4):
        messages.extend(_turn(i))
    compacted = prune_tool_outputs_by_turn(messages, keep_turns=3, max_chars=1400)
    tools = [m for m in compacted if getattr(m, "role", None) == "tool"]
    assert all(1200 <= len(m.content) <= 1500 for m in tools[:-1])
    assert len(tools[-1].content) == 50000 + len("result-3:")
    calls = {tc.id for m in compacted for tc in (getattr(m, "tool_calls", None) or [])}
    results = {m.tool_call_id for m in compacted if getattr(m, "role", None) == "tool"}
    assert calls == results


def test_auto_compression_requires_growth_after_post_compression_level():
    assert not should_recompress_after(46000, 46000, 30000, 368000)
    assert not should_recompress_after(53500, 46000, 30000, 368000)
    assert should_recompress_after(54000, 46000, 30000, 368000)
    assert should_recompress_after(370000, 46000, 30000, 368000)
    assert should_recompress_after(31000, 0, 30000, 368000)


def test_summarizer_timeout_falls_back_to_mechanical_summary(monkeypatch):
    import app.context_compress as cc

    class SlowSummarizer:
        def __init__(self):
            self.cancelled = False
        async def ask(self, *_args, **_kwargs):
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            raise AssertionError("summarizer should have timed out")

    summarizer = SlowSummarizer()
    monkeypatch.setattr(cc, "SUMMARIZER_TIMEOUT_SECONDS", 0.01)
    messages = [Message.system("BASE"), Message.system("RULES")]
    for i in range(8):
        messages.extend(_turn(i, size=6000))
    started = time.perf_counter()
    compacted = asyncio.run(compress_history(summarizer, messages, keep_last=18))
    elapsed = time.perf_counter() - started
    state = "\n".join(str(m.content) for m in compacted if getattr(m, "role", None) == "system")
    assert summarizer.cancelled is True
    assert elapsed < 0.5
    assert all(h in state for h in (
        "## Cel główny zadania",
        "## Ustalenia i ograniczenia użytkownika",
        "## Zarejestrowane ślady (status wymaga weryfikacji)",
        "## Gdzie jesteśmy teraz / następny krok",
    ))


def test_compression_summary_is_capped_and_system_prefix_stays_first_two():
    from app.context_compress import _mechanical_summary
    prior = "## Cel główny zadania\nDokończyć zadanie.\n\n## Ustalenia i ograniczenia użytkownika\nNie zmieniać ustawień."
    old = [Message.user("Cel" + "X" * 5000), Message.assistant("Zrobiono" + "Y" * 5000)]
    summary = _mechanical_summary(old, "pl", limit_chars=5000, prior_state=prior)
    assert len(summary) <= 5000
    assert summary.startswith("## Cel główny zadania")


def test_manual_summarizer_timeout_falls_back_to_mechanical_summary(monkeypatch):
    import app.context_compress as cc

    class SlowSummarizer:
        def __init__(self):
            self.cancelled = False
        async def ask(self, *_args, **_kwargs):
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
            raise AssertionError("manual summarizer should have timed out")

    summarizer = SlowSummarizer()
    monkeypatch.setattr(cc, "SUMMARIZER_TIMEOUT_SECONDS", 0.01)
    messages = [Message.system("BASE"), Message.system("RULES")]
    for i in range(8):
        messages.extend(_turn(i, size=6000))
    compacted, archived = asyncio.run(cc.compress_history_manual(summarizer, messages, lang="pl", keep_turns=2))
    state = "\n".join(str(m.content) for m in compacted if getattr(m, "role", None) == "system")
    assert summarizer.cancelled is True
    assert archived
    assert all(h in state for h in (
        "## Cel główny zadania",
        "## Ustalenia i ograniczenia użytkownika",
        "## Zarejestrowane ślady (status wymaga weryfikacji)",
        "## Gdzie jesteśmy teraz / następny krok",
    ))
    assert len(state) <= 10000


def test_mechanical_summary_keeps_all_four_headings_under_small_cap():
    from app.context_compress import _mechanical_summary
    messages = [Message.user("Cel zadania"), Message.assistant("Wykonano analizę"), Message.user("Następny krok")]
    summary = _mechanical_summary(messages, "pl", limit_chars=1800)
    assert len(summary) <= 1800
    assert all(header in summary for header in (
        "## Cel główny zadania",
        "## Ustalenia i ograniczenia użytkownika",
        "## Zarejestrowane ślady (status wymaga weryfikacji)",
        "## Gdzie jesteśmy teraz / następny krok",
    ))


def test_maintenance_shutdown_can_keep_loaded_sessions_read_only(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import app.server as server
    import app.tools.browser_cdp as browser_cdp
    import app.tools.browser_engine as browser_engine
    import app.tools.virtual_desktop as virtual_desktop
    import app.tools.background_process as background_process

    class ApprovalStub:
        async def deny_all(self, _reason):
            return None

    class SessionStub:
        def __init__(self):
            self.approvals = ApprovalStub()
            self.saved = 0
        def save(self, touch=True):
            self.saved += 1
            return True

    session = SessionStub()
    async def noop_async():
        return None
    class DesktopStub:
        def stop(self):
            return None

    monkeypatch.setattr(server, "SESSIONS", {"read-only-session": session})
    monkeypatch.setattr(server, "ACTIVE_CHATS", {})
    monkeypatch.setenv("NEMO_SKIP_SESSION_SHUTDOWN_SAVE", "1")
    monkeypatch.setenv("NEMO_SKIP_SETTINGS_SHUTDOWN_SAVE", "1")
    monkeypatch.setattr(server.settings_store, "save", lambda: None)
    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda: SimpleNamespace(close=noop_async))
    monkeypatch.setattr(browser_engine, "shutdown_browser_bidi", noop_async)
    monkeypatch.setattr(virtual_desktop, "get_virtual_desktop", lambda: DesktopStub())
    monkeypatch.setattr(background_process, "stop_all", lambda: None)

    asyncio.run(server._graceful_cleanup())
    assert session.saved == 0
    assert __import__("os").environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") is None


def test_session_save_is_blocked_during_read_only_shutdown(monkeypatch):
    import app.nemo_session as ns
    monkeypatch.setenv("NEMO_SHUTTING_DOWN_READ_ONLY", "1")
    monkeypatch.setattr(ns.session_persist, "save_session", lambda *a, **k: (_ for _ in ()).throw(AssertionError("session persistence must be skipped")))
    session = object.__new__(ns.NemoSession)
    assert session.save(touch=True) is True


def test_manual_compression_archives_older_raw_html_user_payload_and_keeps_latest_turn():
    from app.context_compress import compress_history_manual, has_compressible_content, _role
    raw = "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n<html><head><title>Example Radio</title></head><body>" + ("<div>page data</div>" * 1200) + "</body></html>"
    latest_raw = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n<html>" + ("LATEST" * 2200) + "</html>"
    messages = [
        Message.system("BASE"), Message.system("RULES"),
        Message.user("Pierwsza starsza prośba"), Message.assistant("Zrobiono analizę"),
        Message.user(raw), Message.assistant("Strona została przeanalizowana"),
        Message.user(latest_raw), Message.assistant("Czekam na kolejny krok"),
    ]
    assert has_compressible_content(messages, keep_turns=2)
    compacted, archived = asyncio.run(compress_history_manual(None, messages, lang="pl", keep_turns=2))
    older_active = next(m for m in compacted if _role(m) == "user" and "Example Radio" in str(getattr(m, "content", "")))
    assert len(older_active.content) < 5000
    assert any(_role(m) == "user" and getattr(m, "content", None) == raw for m in archived)
    assert any(_role(m) == "user" and getattr(m, "content", None) == latest_raw for m in compacted)


def test_touch_false_save_does_not_reload_existing_multi_megabyte_session(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import app.session_persist as sp
    session = SimpleNamespace(
        session_id="speed-save", messages=[], archived_messages=[], created_at=100.0,
        updated_at=123.0, title="speed", access_mode="workspace", lang="pl",
        thinking_level="off", llm_config={}, custom_prompt="", reinject_every=5,
        plan=[], plan_first=False, exact_mode=False, pending_plan=None, attachments=[],
        branch_meta=None, interrupted=False, last_usage={}, last_compression_summary={},
        subagent_cards=[], last_prompt_estimate=0,
    )
    monkeypatch.setattr(sp, "load_session_data", lambda *a, **k: (_ for _ in ()).throw(AssertionError("unnecessary full-session read")))
    sp.save_session(tmp_path, session, touch=False)
    saved_path = tmp_path / "data" / "sessions" / "speed-save.json"
    assert saved_path.exists()
    assert json.loads(saved_path.read_text(encoding="utf-8"))["updated_at"] == 123.0
