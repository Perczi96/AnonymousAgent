from types import SimpleNamespace
import asyncio

from nanomuse.schema import Message

from app.context_compress import (
    compress_history, estimate_messages_tokens, has_compressible_content,
    should_semantic_compress, compression_block_reason,
)
from app.nemo_session import reset_prompt_usage_calibration


def _heavy_turn(index: int, chars: int = 24000):
    call_id = f"compactor-{index}"
    return [
        SimpleNamespace(role="user", content=f"Zadanie główne: etap {index}", tool_calls=[]),
        SimpleNamespace(role="assistant", content="", tool_calls=[SimpleNamespace(
            id=call_id, type="function", function=SimpleNamespace(name="browser_read_page", arguments='{"mode":"default"}')
        )]),
        SimpleNamespace(role="tool", content=(f"Wynik {index} " + "DANE " * (chars // 5)), tool_call_id=call_id, name="browser_read_page", tool_calls=[]),
        SimpleNamespace(role="assistant", content=f"Zweryfikowano etap {index}.", tool_calls=[]),
    ]


def test_six_heavy_turns_prune_old_tool_outputs_but_keep_last_three_turns_and_pairs():
    messages = [Message.system("BASE PROMPT"), Message.system("=== ZATWIERDZONE ZASADY NEMO ===\nNie zmieniaj reguł.")]
    for i in range(6):
        messages.extend(_heavy_turn(i))
    before = estimate_messages_tokens(messages)
    compacted = asyncio.run(compress_history(None, messages, keep_last=18))
    after = estimate_messages_tokens(compacted)
    assert after < before * 0.75
    assert any("## Cel główny zadania" in str(getattr(m, "content", "")) for m in compacted if getattr(m, "role", None) == "system")
    assert compacted[0].content == messages[0].content
    assert compacted[1].content == messages[1].content
    calls = {tc.id for m in compacted for tc in (getattr(m, "tool_calls", None) or [])}
    results = {getattr(m, "tool_call_id", None) for m in compacted if getattr(m, "role", None) == "tool"}
    assert calls == results
    # Only the newest complete user turn remains verbatim; older tool bodies shrink.
    original_tools = [m for m in messages if getattr(m, "role", None) == "tool"]
    compact_tools = [m for m in compacted if getattr(m, "role", None) == "tool"]
    assert len(compact_tools[-1].content) == len(original_tools[-1].content)
    assert all(len(m.content) <= 1600 for m in compact_tools[:-1])


def test_no_compressible_history_is_detected_before_false_compressing_status():
    messages = [Message.system("BASE")] 
    for i in range(6):
        messages.extend([Message.user(f"Pytanie {i}"), Message.assistant(f"Krótka odpowiedź {i}")])
    assert not has_compressible_content(messages, keep_turns=3, tool_limit=1600)


def test_semantic_trigger_only_at_boundary_and_at_soft_threshold():
    budget = 30000
    assert not should_semantic_compress(20000, budget, False)  # mid-step: never soft-compact
    assert not should_semantic_compress(19000, budget, True)   # below ~65%
    assert should_semantic_compress(20000, budget, True)       # completed plan step / final turn


def test_task_state_fallback_has_fixed_four_sections_and_preserves_original_goal():
    from app.context_compress import _mechanical_summary
    prior = "## Cel główny zadania\nDokończyć wdrożenie Nemo v1.3.0 bez modyfikacji backendu unrestricted."
    old = [SimpleNamespace(role="user", content="Nie zmieniaj VERSION i nie ruszaj danych."), SimpleNamespace(role="assistant", content="Zweryfikowano testy.")]
    result = _mechanical_summary(old, "pl", prior_state=prior)
    headings = ["## Cel główny zadania", "## Ustalenia i ograniczenia użytkownika", "## Zarejestrowane ślady (status wymaga weryfikacji)", "## Gdzie jesteśmy teraz / następny krok"]
    assert all(h in result for h in headings)
    assert "Dokończyć wdrożenie Nemo v1.3.0" in result
    assert result.index(headings[0]) < result.index(headings[1]) < result.index(headings[2]) < result.index(headings[3])


def test_prompt_usage_calibration_is_invalidated_after_compaction():
    fake = SimpleNamespace(last_usage={"prompt_tokens": 28400}, last_prompt_estimate=27000)
    reset_prompt_usage_calibration(fake)
    assert fake.last_usage == {}
    assert fake.last_prompt_estimate == 0


def test_manual_compress_endpoint_resets_usage_and_returns_delta_metadata(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    import app.server as server

    class FakeSession:
        def __init__(self):
            self.messages = [Message.system("BASE PROMPT")] + [m for i in range(4) for m in _heavy_turn(i, 6000)]
            self.archived_messages = []
            self.llm = None
            self.llm_config = {"model": "test-model", "context_window": 120000}
            self.lang = "pl"
            self.tools = None
            self.last_usage = {"prompt_tokens": 28400}
            self.last_prompt_estimate = 27000
            self.last_compression_summary = {}
        def save(self, touch=True):
            return True

    fake = FakeSession()
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda *_a, **_kw: {"session_id": "compactor-test"})
    monkeypatch.setattr(server, "get_or_create_session", lambda *_a, **_kw: ("compactor-test", fake))
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    response = TestClient(server.create_app()).post("/api/session/compactor-test/compress")
    assert response.status_code == 200 and response.json()["compressed"] is True
    assert fake.last_usage == {} and fake.last_prompt_estimate == 0
    assert fake.last_compression_summary["boundary_reason"] == "kompresja ręczna"
    assert fake.last_compression_summary["after_tokens"] < fake.last_compression_summary["before_tokens"]
    assert "## Cel główny zadania" in fake.last_compression_summary["text"]


def test_block_reason_distinguishes_protected_recent_tool_payload_from_fixed_base():
    recent = [Message.system("BASE")] + [m for i in range(3) for m in _heavy_turn(i)]
    reason = compression_block_reason(recent, 18000, 7000)
    assert "najnowszej turze chronionej" in reason
    assert "stała baza system + narzędzia: 7,000 tok." in reason


def test_plan_update_semantic_boundary_requires_this_call_to_mark_done():
    from app.nemo_session import plan_update_closes_step
    assert plan_update_closes_step({"step_id": "2", "status": "done"})
    assert plan_update_closes_step({"updates": [{"step_id": "2", "status": "completed"}]})
    assert plan_update_closes_step({"done_steps": ["2"]})
    assert not plan_update_closes_step({"step_id": "2", "status": "in_progress"})
    assert not plan_update_closes_step({"step_id": "2", "status": "pending"})


def test_ui_refreshes_context_immediately_after_automatic_compaction():
    from pathlib import Path
    ui = (Path(__file__).resolve().parents[1] / "app" / "ui.html").read_text(encoding="utf-8")
    assert "payload.state==='compression_done'" in ui
    assert "window.NemoAddons?.refreshContext?.()" in ui
