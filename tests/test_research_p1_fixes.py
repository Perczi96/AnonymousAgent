from __future__ import annotations

import asyncio
from types import SimpleNamespace

from nanomuse.schema import Message


def test_terminate_research_audit_uses_current_phase_delta_and_keeps_reasoning():
    from app.nemo_session import (
        apply_research_audit, new_task_tool_budget, set_task_research_baseline,
        should_apply_research_audit, should_skip_zero_followup_audit,
        task_research_audit_detail,
    )
    from app.research_state import empty_research_state

    phase = empty_research_state()
    budget = new_task_tool_budget()
    budget['phase_state'] = phase
    set_task_research_baseline(budget, phase)
    phase['phase_search_calls'] = 4
    phase['phase_main_search_calls'] = 4
    phase['phase_sources'] = [
        {'url': f'https://source-{i}.test/a', 'date': '2026-12-25', 'status': 'read', 'origin': 'main'}
        for i in range(3)
    ]
    phase['phase_main_sources'] = 3
    phase['phase_minimum_met'] = True
    detail = task_research_audit_detail(budget)
    assert detail['search_calls'] == 4
    assert detail['sources_opened'] == 3
    skill = [{'name': 'deep-research', 'kind': 'research', 'min_search_calls': 4, 'min_sources_opened': 3}]
    assert should_apply_research_audit(skill, phase, {'required': True}, budget)
    assert not should_skip_zero_followup_audit(budget, {'required': True, 'met': True})

    final_reasoning = 'Reasoning preserved across terminate finalization.'
    final_text = apply_research_audit('Research result.', budget, allow_append=True)
    final_message = Message.assistant(final_text, reasoning=final_reasoning)
    assert final_text.count('Research audit (backend):') == 1
    assert '\n\nResearch audit (backend): SEARCH_CALLS=4 | SOURCES_OPENED=3' in final_text
    assert final_message.reasoning == final_reasoning

    # A subsequent clean follow-up gets a new baseline and therefore a true 0/0.
    followup = new_task_tool_budget()
    followup['phase_state'] = phase
    set_task_research_baseline(followup, phase)
    assert task_research_audit_detail(followup)['search_calls'] == 0
    assert task_research_audit_detail(followup)['sources_opened'] == 0
    assert should_skip_zero_followup_audit(followup, {'required': True, 'met': True})
    assert not should_apply_research_audit(skill, phase, {'required': True, 'met': True}, followup)


def test_ordinary_chat_web_search_does_not_enable_research_audit():
    from app.nemo_session import (
        new_task_tool_budget, record_task_tool_result, should_apply_research_audit,
    )
    from app.research_state import empty_research_state

    budget = new_task_tool_budget()
    record_task_tool_result(budget, 'web_search', True, 'Search snippets from a public query.')
    assert not should_apply_research_audit([], empty_research_state(), {'required': False}, budget)


def test_web_fetch_403_blocks_exact_url_not_other_domains_or_sessions_and_domain_after_three_urls():
    from app.self_healing import record_tool_error, web_fetch_block_reason, is_loop_detected, should_allow_retry

    first = SimpleNamespace()
    second = SimpleNamespace()
    a1 = 'https://Example-A.test:443/private/page?ref=one#section'
    a1_normalized = 'https://example-a.test/private/page?ref=one'
    record_tool_error(first, 'web_fetch', {'url': a1}, 'HTTP 403 Forbidden')
    assert web_fetch_block_reason(first, a1_normalized)
    assert is_loop_detected(first, 'web_fetch', {'url': a1_normalized})
    assert web_fetch_block_reason(first, 'https://example-a.test/private/page?ref=one#other')
    assert web_fetch_block_reason(first, 'https://example-b.test/public') is None
    assert not is_loop_detected(first, 'web_fetch', {'url': 'https://example-b.test/public'})
    assert should_allow_retry(first, 'web_fetch', {'url': 'https://example-b.test/public'})[0]
    assert web_fetch_block_reason(second, a1_normalized) is None

    record_tool_error(first, 'web_fetch', {'url': 'https://example-a.test/other?x=2'}, 'HTTP 401 Unauthorized')
    assert web_fetch_block_reason(first, 'https://example-a.test/third') is None
    record_tool_error(first, 'web_fetch', {'url': 'https://example-a.test/third'}, 'HTTP 403 Forbidden')
    assert web_fetch_block_reason(first, 'https://example-a.test/any-new-path')
    assert web_fetch_block_reason(first, 'https://example-b.test/public') is None


def test_web_fetch_403_hint_recommends_browser_or_another_source_not_login():
    from app.self_healing import build_healing_feedback, record_tool_error

    session = SimpleNamespace()
    info = record_tool_error(session, 'web_fetch', {'url': 'https://public.test/article'}, 'HTTP 403 Forbidden')
    feedback = build_healing_feedback(info)
    assert 'WAF' in feedback or 'antybot' in feedback.lower()
    assert 'browser_open_tab' in feedback and 'browser_read_page' in feedback
    assert 'Przejmij kontrolę' in feedback
    assert 'wymagane logowanie' not in info.hint.lower()


def test_internal_system_messages_survive_history_serialization_branch_and_compression():
    from app.branching import branch_messages
    from app.context_compress import compress_history_manual
    from app.server import _serialize_history_messages

    gate = Message.system('[NEMO INTERNAL RESEARCH-GATE]\n[Kontrola researchu] Read missing source.')
    healing = Message.system('[NEMO INTERNAL SELF-HEALING]\nHTTP 403 WAF; use browser.')
    messages = [Message.system('BASE PROMPT'), Message.system('DYNAMIC PROMPT'), gate, healing,
                Message.user('Research request'), Message.assistant('Working answer')]
    from app.session_persist import _dump_message, _load_message
    restored_gate = _load_message(_dump_message(gate))
    restored_healing = _load_message(_dump_message(healing))
    assert restored_gate.content.startswith('[NEMO INTERNAL RESEARCH-GATE]')
    assert restored_healing.content.startswith('[NEMO INTERNAL SELF-HEALING]')
    serialized = _serialize_history_messages(SimpleNamespace(messages=messages, archived_messages=[]))
    internal = [item for item in serialized if item.get('role') == 'internal']
    assert len(internal) == 2
    assert all('Ty' not in item.get('content', '') for item in internal)

    branch, error = branch_messages(messages, len(messages) - 1)
    assert error is None
    assert any(getattr(m, 'content', '').startswith('[NEMO INTERNAL RESEARCH-GATE]') for m in branch)
    assert any(getattr(m, 'content', '').startswith('[NEMO INTERNAL SELF-HEALING]') for m in branch)

    compressed, archived = asyncio.run(compress_history_manual(None, messages + [Message.user('follow-up')], keep_turns=1))
    assert any(getattr(m, 'content', '').startswith('[NEMO INTERNAL RESEARCH-GATE]') for m in compressed)
    assert any(getattr(m, 'content', '').startswith('[NEMO INTERNAL SELF-HEALING]') for m in compressed)


def test_ui_renders_internal_notes_only_in_trace_and_recognizes_legacy_formats():
    from pathlib import Path

    ui = Path('app/ui.html').read_text(encoding='utf-8')
    assert 'function isInternalSystemUserMessage(raw)' in ui
    fn = ui.split('function isInternalSystemUserMessage(raw)', 1)[1].split('\nfunction appendMessage', 1)[0]
    assert 'RESEARCH-GATE' in fn
    assert 'SELF-HEALING' in fn
    assert 'Kontrola researchu' in fn
    assert "m.role==='internal'" in ui
    assert 'appendInternalTraceNote' in ui and 'list.prepend(li)' in ui
    assert 'isInternalSelfHealingMessage' in ui and 'if(internalHealing)' in ui
    assert 'savedOutput&&isInternalSelfHealingMessage(savedOutput)' in ui


def test_files_read_header_explicitly_names_character_units(tmp_path):
    from app.tools.nemo_tools import NemoFiles

    path = tmp_path / 'sample.txt'
    path.write_text('one two\nthree four\nfive six', encoding='utf-8')
    result = asyncio.run(NemoFiles(workspace=tmp_path).execute(action='read', path='sample.txt', offset=4, limit=9))
    assert result.ok
    assert 'chars 5–13 of 27 (offset/limit/tail w znakach), lines 1–2 of 3' in result.output


def test_web_fetch_domain_blocks_survive_new_turn_reset_but_not_other_sessions():
    from app.self_healing import record_tool_error, reset_healing_state, web_fetch_block_reason
    session = SimpleNamespace()
    record_tool_error(session, 'web_fetch', {'url': 'https://persist.test/a'}, 'HTTP 403 Forbidden')
    reset_healing_state(session)
    assert web_fetch_block_reason(session, 'https://persist.test/a')
    assert web_fetch_block_reason(SimpleNamespace(), 'https://persist.test/a') is None


def test_research_audit_requires_active_research_skill_even_with_populated_phase_and_gate():
    from app.nemo_session import new_task_tool_budget, record_task_tool_result, should_apply_research_audit
    from app.research_state import empty_research_state

    phase = empty_research_state()
    phase.update({
        "phase_search_calls": 1,
        "phase_sources": [{"url": "https://ordinary.test/read"}],
        "phase_minimum_met": True,
    })
    budget = new_task_tool_budget()
    budget["phase_state"] = phase
    budget["phase_baseline"] = {"search_calls": 0, "source_keys": set()}
    record_task_tool_result(budget, "web_search", True, "Search snippets")
    assert not should_apply_research_audit([], phase, {"required": True, "met": True}, budget)


def test_full_chat_ordinary_session_with_search_and_read_has_no_audit_in_sse_or_saved_history(tmp_path, monkeypatch):
    import asyncio
    import app.nemo_session as nemo_session
    from app.research_state import empty_research_state
    from nanomuse.schema import Message, Role

    class Response:
        usage = {"total_tokens": 2}
        finish_reason = "stop"
        def to_message(self):
            return Message(role=Role.ASSISTANT, content="Zwykła odpowiedź po wyszukaniu i odczycie.", tool_calls=None)
    class Fake:
        async def ask(self, messages, **kwargs):
            if callable(kwargs.get("on_delta")):
                kwargs["on_delta"]("Zwykła odpowiedź po wyszukaniu i odczycie.")
            return Response()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_args, **_kwargs: Fake())
    session = nemo_session.NemoSession(tmp_path, {}, "ordinary-search-read-no-audit", "workspace", load_existing=False)
    phase = empty_research_state()
    phase.update({"phase_search_calls": 1, "phase_sources": [{"url": "https://ordinary.test/read"}], "phase_minimum_met": True})
    session.research_state = phase
    budget = nemo_session.new_task_tool_budget()
    budget["phase_state"] = phase
    budget["phase_baseline"] = {"search_calls": 0, "source_keys": set()}
    nemo_session.record_task_tool_result(budget, "web_search", True, "Search snippets")
    body = "A sufficiently long article body with meaningful source content. " * 5
    nemo_session.record_task_tool_result(budget, "browser_read_page", True,
        "CONTENT READ: https://ordinary.test/read | date: unknown | chars: 300 | truncated: no\n" + body,
        {"url": "https://ordinary.test/read"})
    events = []
    result = asyncio.run(session.chat("Sprawdź jedną rzecz", lambda event: events.append(event), _task_budget=budget))
    assistant_events = [event for event in events if event.type == "assistant"]
    assert "Research audit (backend):" not in result
    assert assistant_events
    assert all("Research audit (backend):" not in event.data.get("content", "") for event in assistant_events)
    assert assistant_events[-1].data.get("content") == result
    session.save(touch=True)
    restored = nemo_session.NemoSession(tmp_path, {}, "ordinary-search-read-no-audit", "workspace", load_existing=True)
    saved_assistant = [m for m in restored.messages if getattr(getattr(m, "role", None), "value", None) == "assistant"][-1]
    assert "Research audit (backend):" not in saved_assistant.content


def test_full_research_turn_gate_correction_then_terminate_appends_single_audit_and_roundtrips(tmp_path, monkeypatch):
    import asyncio
    import app.nemo_session as nemo_session
    from app.skills import _skill_record
    from nanomuse.schema import Function, Message, Role, ToolCall

    skill_dir = tmp_path / "data" / "skills"
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_text = "---\nkind: research\nrequires_tools: true\nmin_search_calls: 4\nmin_sources_opened: 3\n---\nResearch fixture."
    (skill_dir / "deep-research.md").write_text(skill_text, encoding="utf-8")
    skill = _skill_record("deep-research", skill_text)
    captured = {}
    original_budget = nemo_session.new_task_tool_budget
    def make_budget(*args, **kwargs):
        captured["budget"] = original_budget(*args, **kwargs)
        return captured["budget"]
    monkeypatch.setattr(nemo_session, "new_task_tool_budget", make_budget)

    def add_research_work(budget, search_count, source_count, prefix):
        for i in range(search_count):
            nemo_session.record_task_tool_result(budget, "web_search", True, f"SNIPPETS ONLY — NOT READ SOURCES\n{prefix} search {i}")
        body = "Treść źródła z istotnymi informacjami, odczytana poprawnie. " * 5
        for i in range(source_count):
            url = f"https://{prefix}.test/source-{i}"
            nemo_session.record_task_tool_result(budget, "web_fetch", True,
                f"CONTENT READ: {url} | date: 2026-12-25 | chars: 300 | truncated: no\n{body}", {"url": url})

    class Fake:
        calls = 0
        async def ask(self, messages, **kwargs):
            self.calls += 1
            budget = captured["budget"]
            if self.calls == 1:
                add_research_work(budget, 2, 2, "first")
                return type("Response", (), {"usage": {"total_tokens": 5}, "finish_reason": "stop",
                    "to_message": lambda _self: Message(role=Role.ASSISTANT, content="Wstępny szkic.", tool_calls=None)})()
            add_research_work(budget, 2, 3, "correction")
            call = ToolCall(function=Function(name="terminate", arguments='{"status":"success","summary":"Raport gotowy."}'))
            if callable(kwargs.get("on_reasoning_delta")):
                kwargs["on_reasoning_delta"]("Rozumowanie zachowane po korekcie i terminate.")
            return type("Response", (), {"usage": {"total_tokens": 8}, "finish_reason": "tool_calls",
                "to_message": lambda _self: Message(role=Role.ASSISTANT, content="Raport końcowy.", tool_calls=[call], reasoning="Rozumowanie zachowane po korekcie i terminate.")})()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_args, **_kwargs: Fake())
    session = nemo_session.NemoSession(tmp_path, {}, "research-gate-terminate-turn", "workspace", load_existing=False)
    session.active_skills = [{key: skill[key] for key in ("name", "version", "sha256", "kind", "requires_tools", "min_search_calls", "min_sources_opened") if key in skill}]
    events = []
    result = asyncio.run(session.chat("Zrób pełny research", lambda event: events.append(event)))
    assistant_events = [event for event in events if event.type == "assistant"]
    footer = "Research audit (backend): SEARCH_CALLS=4 | SOURCES_OPENED=5"
    assert footer in result and result.count("Research audit (backend):") == 1
    assert result.endswith("\n\n" + footer)
    assert len(assistant_events) == 1 and assistant_events[0].data["content"] == result
    assert assistant_events[0].data["reasoning"] == "Rozumowanie zachowane po korekcie i terminate."
    assert session.research_state["phase_search_calls"] == 4
    assert len(session.research_state["phase_sources"]) == 5
    session.save(touch=True)
    restored = nemo_session.NemoSession(tmp_path, {}, "research-gate-terminate-turn", "workspace", load_existing=True)
    final = [m for m in restored.messages if getattr(getattr(m, "role", None), "value", None) == "assistant"][-1]
    assert final.content.count("Research audit (backend):") == 1
    assert footer in final.content
    assert final.reasoning == "Rozumowanie zachowane po korekcie i terminate."


def test_full_chat_clean_followup_zero_zero_has_no_audit_and_preserves_reasoning(tmp_path, monkeypatch):
    import asyncio
    import app.nemo_session as nemo_session
    from app.skills import _skill_record
    from nanomuse.schema import Message, Role

    skill_dir = tmp_path / "data" / "skills"; skill_dir.mkdir(parents=True, exist_ok=True)
    skill_text = "---\nkind: research\nrequires_tools: true\nmin_search_calls: 4\nmin_sources_opened: 3\n---\nResearch fixture."
    (skill_dir / "deep-research.md").write_text(skill_text, encoding="utf-8")
    skill = _skill_record("deep-research", skill_text)
    class Fake:
        async def ask(self, messages, **kwargs):
            if callable(kwargs.get("on_reasoning_delta")):
                kwargs["on_reasoning_delta"]("Reasoning zachowany w follow-up 0/0.")
            return type("Response", (), {"usage": {"total_tokens": 3}, "finish_reason": "stop",
                "to_message": lambda _self: Message(role=Role.ASSISTANT, content="Krótki follow-up.", tool_calls=None, reasoning="Reasoning zachowany w follow-up 0/0.")})()
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_args, **_kwargs: Fake())
    session = nemo_session.NemoSession(tmp_path, {}, "research-clean-followup", "workspace", load_existing=False)
    session.active_skills = [{key: skill[key] for key in ("name", "version", "sha256", "kind", "requires_tools", "min_search_calls", "min_sources_opened") if key in skill}]
    session.research_state.update({"phase_search_calls": 4, "phase_main_search_calls": 4,
        "phase_sources": [{"url": f"https://prior.test/{i}", "date": "2026-12-25", "status": "read", "origin": "main"} for i in range(5)],
        "phase_main_sources": 5, "phase_minimum_met": True})
    events=[]
    result=asyncio.run(session.chat("Skróć poprzedni wynik bez nowych źródeł", lambda event: events.append(event)))
    final_event=[event for event in events if event.type=="assistant"][-1]
    final=[m for m in session.messages if getattr(getattr(m,"role",None),"value",None)=="assistant"][-1]
    assert "Research audit (backend):" not in result
    assert "Research audit (backend):" not in final_event.data.get("content", "")
    assert final_event.data.get("reasoning")=="Reasoning zachowany w follow-up 0/0."
    assert final.reasoning=="Reasoning zachowany w follow-up 0/0."


def test_full_chat_research_final_without_terminate_appends_single_audit(tmp_path, monkeypatch):
    import asyncio
    import app.nemo_session as nemo_session
    from app.skills import _skill_record
    from nanomuse.schema import Message, Role

    skill_dir = tmp_path / "data" / "skills"; skill_dir.mkdir(parents=True, exist_ok=True)
    skill_text = "---\nkind: research\nrequires_tools: true\nmin_search_calls: 4\nmin_sources_opened: 3\n---\nResearch fixture."
    (skill_dir / "deep-research.md").write_text(skill_text, encoding="utf-8")
    skill = _skill_record("deep-research", skill_text)
    captured={}; original=nemo_session.new_task_tool_budget
    def make_budget(*args, **kwargs):
        captured["budget"]=original(*args, **kwargs); return captured["budget"]
    nemo_session_new_budget=make_budget
    import app.nemo_session as module
    monkeypatch.setattr(module, "new_task_tool_budget", nemo_session_new_budget)
    class Fake:
        async def ask(self, messages, **kwargs):
            budget=captured["budget"]
            for i in range(4):
                module.record_task_tool_result(budget,"web_search",True,f"SNIPPETS ONLY — NOT READ SOURCES\nquery {i}")
            body="Odczytana treść źródłowa z konkretnymi informacjami. "*5
            for i in range(5):
                url=f"https://final-research.test/{i}"
                module.record_task_tool_result(budget,"web_fetch",True,
                    f"CONTENT READ: {url} | date: 2026-12-25 | chars: 300 | truncated: no\n{body}",{"url":url})
            if callable(kwargs.get("on_reasoning_delta")):
                kwargs["on_reasoning_delta"]("Reasoning zwykłej odpowiedzi researchowej.")
            return type("Response", (), {"usage": {"total_tokens": 5}, "finish_reason": "stop",
                "to_message": lambda _self: Message(role=Role.ASSISTANT, content="Wynik researchu bez terminate.", tool_calls=None, reasoning="Reasoning zwykłej odpowiedzi researchowej.")})()
    monkeypatch.setattr(module, "create_llm", lambda *_args, **_kwargs: Fake())
    session=module.NemoSession(tmp_path,{},"research-final-without-terminate","workspace",load_existing=False)
    session.active_skills=[{key:skill[key] for key in ("name","version","sha256","kind","requires_tools","min_search_calls","min_sources_opened") if key in skill}]
    events=[]; result=asyncio.run(session.chat("Zrób pełny research",lambda event:events.append(event)))
    assistant_events=[event for event in events if event.type=="assistant"]
    footer="Research audit (backend): SEARCH_CALLS=4 | SOURCES_OPENED=5"
    assert result.count("Research audit (backend):")==1 and result.endswith("\n\n"+footer)
    assert len(assistant_events)==1 and assistant_events[0].data.get("content")==result
    assert assistant_events[0].data.get("reasoning")=="Reasoning zwykłej odpowiedzi researchowej."
