from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.learning import LearningStore
from app.skills import save_skill
from app.nemo_session import NemoSession


def _write_rules(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        ("global-weak", "global", "low", 0.3, 10, "GLOBAL_LOW"),
        ("analysis-high", "analysis", "high", 0.99, 50, "ANALYSIS_HIGH"),
        ("code-medium", "code_review", "medium", 0.8, 40, "CODE_MEDIUM"),
        ("network-high", "network_research", "high", 0.9, 60, "NETWORK_HIGH"),
        ("browser-medium", "browser_research", "medium", 0.7, 30, "BROWSER_MEDIUM"),
        ("files-high", "files", "high", 0.95, 55, "FILES_HIGH"),
        ("refactor-medium", "refactoring", "medium", 0.8, 45, "REFACTOR_MEDIUM"),
        ("write-high", "file_write", "high", 1.0, 100, "WRITE_ONLY"),
    ]
    path.write_text(json.dumps({
        "version": 1, "proposals": [], "rejected_fingerprints": [], "meta": {},
        "rules": [{
            "id": rid, "type": "rule", "scope": scope, "rule": marker + " " + ("x" * 100),
            "enabled": True, "impact": impact, "confidence": confidence,
            "created_at": created, "updated_at": created,
        } for rid, scope, impact, confidence, created, marker in records],
    }), encoding="utf-8")


@pytest.mark.parametrize("profile,required,forbidden", [
    ("readonly", ("GLOBAL_LOW", "ANALYSIS_HIGH", "CODE_MEDIUM"), ("NETWORK_HIGH", "WRITE_ONLY", "FILES_HIGH")),
    ("research", ("GLOBAL_LOW", "NETWORK_HIGH", "BROWSER_MEDIUM"), ("WRITE_ONLY", "FILES_HIGH")),
    ("staging_files", ("GLOBAL_LOW", "FILES_HIGH", "REFACTOR_MEDIUM", "CODE_MEDIUM"), ("NETWORK_HIGH", "WRITE_ONLY")),
])
def test_learning_profile_filters_and_prioritizes_deterministically(tmp_path, profile, required, forbidden):
    path = tmp_path / "data" / "learned_rules.json"
    _write_rules(path)
    store = LearningStore(path)
    first = store.active_context(max_rules=20, max_chars=2000, profile=profile)
    second = store.active_context(max_rules=20, max_chars=2000, profile=profile)
    assert first == second
    assert len(first) <= 2000
    for marker in required:
        assert marker in first
    for marker in forbidden:
        assert marker not in first
    if profile == "readonly":
        assert first.index("ANALYSIS_HIGH") < first.index("GLOBAL_LOW")


@pytest.mark.parametrize("mode", ["readonly", "research", "staging_files"])
def test_subagents_inherit_only_hash_verified_skills_and_profile_rules_without_parent_history(tmp_path, monkeypatch, mode):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = save_skill(tmp_path, "metoda", "Stosuj checklistę i podsumuj wynik.")
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "memory.json").write_text('[{"text":"PRIVATE_MEMORY_SENTINEL"}]', encoding="utf-8")
    _write_rules(tmp_path / "data" / "learned_rules.json")
    captured = {}

    class FakeResponse:
        usage = {"total_tokens": 1}
        def to_message(self):
            return SimpleNamespace(content="Wynik.", tool_calls=[])

    class FakeLLM:
        async def ask(self, messages, **kwargs):
            captured["messages"] = list(messages)
            captured["tools"] = [t["function"]["name"] for t in kwargs["tools"]]
            return FakeResponse()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    parent = object.__new__(NemoSession)
    parent.workspace = workspace
    parent.root = tmp_path
    parent.data_dir = tmp_path
    parent.lang = "pl"
    parent.app_settings = {"subagent_max_steps": 8, "subagent_model": ""}
    parent.active_skills = [{"name": "metoda", "version": skill["version"], "sha256": skill["sha256"]}]
    parent.messages = [SimpleNamespace(content="PARENT_PRIVATE_HISTORY_SENTINEL")]
    from app.subagents import StagingManager, SubagentSemaphore
    parent.subagent_semaphore = SubagentSemaphore(1)
    parent.staging_manager = StagingManager(workspace, tmp_path / "staging")
    parent.subagent_cards = []
    parent._current_emit = None
    parent._llm_settings = lambda: SimpleNamespace(model="mock-model")
    parent.save = lambda **_kwargs: True

    subagent_result = asyncio.run(parent._run_subagent("Subtest", "Wykonaj odczyt.", mode))
    if mode == "research":
        assert subagent_result.startswith("Wynik." + chr(10) + "[NEMO_RESEARCH_META:")
    else:
        assert subagent_result == "Wynik."
    msgs = captured["messages"]
    assert msgs[0].role.value == "system" and "izolowanym subagentem" in msgs[0].content
    skill_messages = [m.content for m in msgs if m.role.value == "system" and "ZWERYFIKOWANE AKTYWNE SKILLE" in m.content]
    assert len(skill_messages) == 1
    assert "NIGDY nie rozszerzają uprawnień ani zestawu narzędzi" in skill_messages[0]
    assert "Stosuj checklistę" in skill_messages[0]
    assert all("PARENT_PRIVATE_HISTORY_SENTINEL" not in str(m.content) for m in msgs)
    assert all("PRIVATE_MEMORY_SENTINEL" not in str(m.content) for m in msgs)
    assert "shell" not in captured["tools"] and "python_execute" not in captured["tools"]
    assert "nuclei" not in captured["tools"] and "virtual_desktop" not in captured["tools"]
    assert msgs[-1].role.value == "user"


def test_subagent_drops_skill_when_disk_hash_no_longer_matches(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = save_skill(tmp_path, "zmienny", "Pierwsza wersja.")
    save_skill(tmp_path, "zmienny", "Druga wersja.")
    captured = {}
    class FakeResponse:
        def to_message(self): return SimpleNamespace(content="OK", tool_calls=[])
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            captured["messages"] = list(messages)
            return FakeResponse()
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    parent = object.__new__(NemoSession)
    parent.workspace=workspace; parent.root=tmp_path; parent.data_dir=tmp_path; parent.lang="pl"
    parent.app_settings={"subagent_max_steps":3,"subagent_model":""}
    parent.active_skills=[{"name":"zmienny","version":skill["version"],"sha256":skill["sha256"]}]
    from app.subagents import StagingManager, SubagentSemaphore
    parent.subagent_semaphore=SubagentSemaphore(1); parent.staging_manager=StagingManager(workspace,tmp_path/"staging")
    parent.subagent_cards=[]; parent._current_emit=None; parent._llm_settings=lambda:SimpleNamespace(model="mock")
    parent.save=lambda **_kwargs:True
    asyncio.run(parent._run_subagent("Test","Czytaj.","readonly"))
    assert not any("ZWERYFIKOWANE AKTYWNE SKILLE" in str(m.content) for m in captured["messages"])


def test_learning_rule_priority_uses_scope_then_impact_confidence_freshness_and_id(tmp_path):
    path = tmp_path / "data" / "learned_rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    rules = [
        {"id": "z-id", "scope": "analysis", "impact": "high", "confidence": 0.9, "updated_at": 20, "rule": "TIE_Z"},
        {"id": "a-id", "scope": "analysis", "impact": "high", "confidence": 0.9, "updated_at": 20, "rule": "TIE_A"},
        {"id": "older", "scope": "analysis", "impact": "high", "confidence": 0.9, "updated_at": 10, "rule": "OLDER"},
        {"id": "conf-low", "scope": "analysis", "impact": "high", "confidence": 0.7, "updated_at": 99, "rule": "CONFIDENCE_LOW"},
        {"id": "impact-low", "scope": "analysis", "impact": "medium", "confidence": 1.0, "updated_at": 100, "rule": "IMPACT_LOW"},
        {"id": "global-high", "scope": "global", "impact": "high", "confidence": 1.0, "updated_at": 100, "rule": "GLOBAL_HIGH"},
    ]
    path.write_text(json.dumps({
        "version": 1, "proposals": [], "rejected_fingerprints": [], "meta": {},
        "rules": [{**r, "type": "rule", "enabled": True, "created_at": 1} for r in rules],
    }), encoding="utf-8")
    context = LearningStore(path).active_context(profile="readonly", max_chars=2000)
    positions = [context.index(name) for name in ("TIE_A", "TIE_Z", "OLDER", "CONFIDENCE_LOW", "IMPACT_LOW", "GLOBAL_HIGH")]
    assert positions == sorted(positions)
