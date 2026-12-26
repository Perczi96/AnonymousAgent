from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from nanomuse.schema import Message, Role

from app.learning import LearningStore
from app.nemo_session import MINIMAL_AGENT_SYSTEM_PROMPT, NemoSession


def _seed_rule_file(root: Path, enabled: bool = True) -> Path:
    path = root / "data" / "learned_rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 1,
        "proposals": [],
        "rules": [{
            "id": "test-rule-01",
            "type": "failure_pattern",
            "scope": "global",
            "rule": "Przy długich zadaniach shell ustawiaj timeout 300 sekund i nie ponawiaj z krótszym limitem.",
            "enabled": enabled,
            "created_at": 100,
            "updated_at": 100,
        }],
        "rejected_fingerprints": [],
        "meta": {"last_analyzed_at": None, "last_analyzed_session_ids": [], "total_cycles": 0},
    }), encoding="utf-8")
    return path


def _approved_proposal(store: LearningStore):
    added = store.add_proposals([{
        "type": "rule",
        "scope": "shell_execution",
        "current_behavior": "Zadanie bywa ponawiane z krótszym limitem.",
        "proposed_rule": "Przy długich zadaniach ustawiaj timeout 300 sekund.",
        "rationale": "Ogranicza powtarzanie timeoutów.",
        "evidence": [{"session_id": "s1", "description": "Testowa sytuacja bez danych prywatnych."}],
        "confidence": 0.9,
        "impact": "high",
    }], {"s1"})
    assert len(added) == 1
    return added[0]


def test_custom_prompt_toggle_normalizes_existing_history_without_losing_turns(tmp_path):
    session = object.__new__(NemoSession)
    user = Message.user("Historia pozostaje.")
    assistant = Message(role=Role.ASSISTANT, content="Odpowiedź zachowana.")
    session.messages = [Message.system("STARY CUSTOM PROMPT"), user, assistant]
    session.system_prompt_enabled = False
    session.custom_prompt = "Prywatna stara treść"
    session.access_mode = "workspace"
    session.lang = "pl"
    session.workspace = tmp_path / "workspace"
    session.root = tmp_path

    NemoSession._ensure_system_prompt(session)
    assert session.messages[0].content == MINIMAL_AGENT_SYSTEM_PROMPT
    assert session.messages[1] is user and session.messages[2] is assistant
    assert len(session.messages) == 3

    session.system_prompt_enabled = True
    session.custom_prompt = "CUSTOM PROMPT TESTOWY"
    NemoSession._ensure_system_prompt(session)
    NemoSession._refresh_learning_rules(session)
    assert "CUSTOM PROMPT TESTOWY" not in session.messages[0].content
    assert "CUSTOM PROMPT TESTOWY" in session.messages[1].content
    assert session.messages[2] is user and session.messages[3] is assistant
    assert len(session.messages) == 4

    NemoSession._ensure_system_prompt(session)
    assert len(session.messages) == 4
    assert sum(1 for m in session.messages if getattr(m, "role", None) == Role.SYSTEM) == 2


def test_learning_rule_refresh_approve_toggle_delete_is_immediate_at_index_one(tmp_path):
    store = LearningStore(tmp_path / "data" / "learned_rules.json")
    proposal = _approved_proposal(store)
    session = object.__new__(NemoSession)
    session.root = tmp_path
    base = Message.system("NIEZMIENNY BAZOWY PROMPT")
    user = Message.user("Pierwsza tura")
    session.messages = [base, user]

    assert NemoSession._refresh_learning_rules(session) == ""
    assert len(session.messages) == 2
    assert session.messages[1] is user

    approved = store.approve(proposal["id"])
    assert approved and approved["enabled"] is True
    context = NemoSession._refresh_learning_rules(session)
    assert context.startswith("=== OBOWIĄZKOWE, ZATWIERDZONE ZASADY OPERACYJNE NEMO ===")
    assert "są obowiązkowe" in context
    assert "zawsze, gdy zadanie dotyczy wskazanego zakresu" in context
    assert "timeoutach" in context
    assert "nie rozszerzają dostępu" in context
    assert session.messages[0] is base
    assert session.messages[1].role == Role.SYSTEM and context in session.messages[1].content
    assert "=== DOSTĘPNE SKILLE ===" not in session.messages[1].content
    assert session.messages[2] is user

    store.update_rule(approved["id"], {"enabled": False})
    assert NemoSession._refresh_learning_rules(session) == ""
    assert session.messages[0] is base
    assert len(session.messages) == 2
    assert session.messages[1] is user

    store.update_rule(approved["id"], {"enabled": True})
    NemoSession._refresh_learning_rules(session)
    assert len([m for m in session.messages if m.role == Role.SYSTEM and "OBOWIĄZKOWE, ZATWIERDZONE" in m.content]) == 1
    store.delete_rule(approved["id"])
    assert NemoSession._refresh_learning_rules(session) == ""
    assert session.messages[0] is base
    assert len(session.messages) == 2
    assert session.messages[1] is user


def test_learning_refresh_replaces_legacy_block_and_never_duplicates(tmp_path):
    _seed_rule_file(tmp_path)
    session = object.__new__(NemoSession)
    session.root = tmp_path
    base = Message.system("BASE")
    old = Message.system("=== ZATWIERDZONE ZASADY NEMO (stary blok) ===\n- stara treść")
    user = Message.user("Kontynuacja")
    session.messages = [base, user, old]
    context = NemoSession._refresh_learning_rules(session)
    assert session.messages[0] is base
    assert context in session.messages[1].content
    assert "=== DOSTĘPNE SKILLE ===" not in session.messages[1].content
    assert session.messages[2] is user
    assert len([m for m in session.messages if m.role == Role.SYSTEM and "ZATWIERDZONE ZASADY" in m.content]) == 1


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
def test_context_compression_preserves_rules_at_index_one(tmp_path, manual):
    from app.context_compress import compress_history, compress_history_manual

    _seed_rule_file(tmp_path)
    store = LearningStore(tmp_path / "data" / "learned_rules.json")
    base = Message.system("BASE PROMPT")
    rules = Message.system(store.active_context())
    messages = [base, rules]
    for i in range(8):
        messages.extend([Message.user(f"Pytanie {i} " + "x" * 800), Message.assistant(f"Odpowiedź {i} " + "y" * 800)])

    class NoNetworkLLM:
        async def ask(self, *_args, **_kwargs):
            raise AssertionError("Kompresja testowa nie może wywoływać żadnego LLM.")

    if manual:
        compacted, _archived = asyncio.run(compress_history_manual(NoNetworkLLM(), messages, keep_turns=2))
    else:
        compacted = asyncio.run(compress_history(NoNetworkLLM(), messages, keep_last=2))
    assert compacted[0] is base
    assert compacted[1] is rules
    assert "OBOWIĄZKOWE, ZATWIERDZONE" in compacted[1].content


@pytest.mark.parametrize("mode", ["readonly", "research", "staging_files"])
def test_all_subagent_profiles_receive_rules_after_own_system_prompt(tmp_path, monkeypatch, mode):
    import app.nemo_session as nemo_session
    _seed_rule_file(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = {}

    class FakeResponse:
        usage = {"total_tokens": 7}
        def to_message(self):
            return SimpleNamespace(content="Wynik testowy.", tool_calls=[])

    class FakeLLM:
        async def ask(self, messages, **kwargs):
            captured["messages"] = list(messages)
            captured["tool_names"] = [t["function"]["name"] for t in kwargs["tools"]]
            return FakeResponse()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 8, "subagent_model": ""}
    from app.subagents import StagingManager, SubagentSemaphore
    session.subagent_semaphore = SubagentSemaphore(2)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True

    result = asyncio.run(session._run_subagent("Test", "Wykonaj bezpieczne sprawdzenie.", mode))
    if mode == "research":
        assert result.startswith("Wynik testowy." + chr(10) + "[NEMO_RESEARCH_META:")
        assert '"mode":"research"' in result
        assert '"summary"' in result
        assert '"contradictions"' in result

    else:
        assert result == "Wynik testowy."
    msgs = captured["messages"]
    assert msgs[0].role == Role.SYSTEM and "izolowanym subagentem" in msgs[0].content
    assert msgs[1].role == Role.SYSTEM and "OBOWIĄZKOWE, ZATWIERDZONE" in msgs[1].content
    assert "nie rozszerzają dostępu" in msgs[1].content
    assert msgs[2].role == Role.USER
    if mode == "readonly":
        assert "shell" not in captured["tool_names"] and "python_execute" not in captured["tool_names"]
    if mode == "staging_files":
        assert "shell" not in captured["tool_names"] and "python_execute" not in captured["tool_names"]


def test_subagents_omit_empty_rules_block(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = {}

    class FakeResponse:
        usage = {"total_tokens": 1}
        def to_message(self):
            return SimpleNamespace(content="OK", tool_calls=[])

    class FakeLLM:
        async def ask(self, messages, **_kwargs):
            captured["messages"] = list(messages)
            return FakeResponse()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 8, "subagent_model": ""}
    from app.subagents import StagingManager, SubagentSemaphore
    session.subagent_semaphore = SubagentSemaphore(1)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True

    asyncio.run(session._run_subagent("Test", "Odczytaj.", "readonly"))
    assert len(captured["messages"]) == 2
    assert captured["messages"][0].role == Role.SYSTEM
    assert captured["messages"][1].role == Role.USER


def test_exactly_36_tools_and_kv_prefix_bytes_are_stable_with_dynamic_rules(tmp_path):
    _seed_rule_file(tmp_path)
    session = NemoSession(tmp_path, {}, "learning-enforcement-kv", "workspace", load_existing=False)
    tool_params = session._get_kv_tool_params()
    assert len(tool_params) == 36
    assert len({item["function"]["name"] for item in tool_params}) == 36
    NemoSession._refresh_learning_rules(session)
    before = session._get_kv_prefix_bytes()
    prefix_before = json.dumps(
        [session.messages[0].content, session.messages[1].content, tool_params],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    base_prompt = session.messages[0].content
    dynamic_block = session.messages[1]
    from app.skills import save_skill
    save_skill(tmp_path, "nieaktywny-nowy", "Instrukcja nieaktywowanego skilla.")
    NemoSession._refresh_learning_rules(session)
    prefix_after_inactive_skill = json.dumps(
        [session.messages[0].content, session.messages[1].content, tool_params],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    assert session.messages[1] is dynamic_block
    assert prefix_before == prefix_after_inactive_skill
    session.active_skills = [{"name": "audyt", "version": 1, "sha256": "0" * 64}]
    NemoSession._refresh_learning_rules(session)
    after = session._get_kv_prefix_bytes()
    prefix_after_activation = json.dumps(
        [session.messages[0].content, session.messages[1].content, tool_params],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    session.active_skills = []
    NemoSession._refresh_learning_rules(session)
    prefix_after_deactivation = json.dumps(
        [session.messages[0].content, session.messages[1].content, tool_params],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")
    assert session.messages[0].content == base_prompt
    assert session.messages[1] is dynamic_block
    assert session.messages[1].role == Role.SYSTEM
    assert before == after
    assert prefix_before == prefix_after_activation == prefix_after_deactivation
    assert len(tool_params) == 36
