from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from nanomuse.schema import Message

from app.branching import branch_messages
from app.nemo_session import MINIMAL_AGENT_SYSTEM_PROMPT, NemoSession
from app.skills import get_skill


class NoNetworkLLM:
    async def ask(self, *_args, **_kwargs):
        raise AssertionError("Test compression must not call an LLM.")


def _session(root: Path, messages):
    skill = get_skill(root, "audyt")
    session = object.__new__(NemoSession)
    session.root = root
    session.messages = list(messages)
    session.active_skills = [{"name": "audyt", "version": skill["version"], "sha256": skill["sha256"]}]
    session.skill_warnings = []
    session.system_prompt_enabled = False
    session.custom_prompt = ""
    session.access_mode = "workspace"
    session.lang = "pl"
    session.workspace = root / "workspace"
    return session


@pytest.mark.parametrize("manual", [False, True], ids=["automatic", "manual"])
def test_compression_reconciliation_removes_stale_markers_and_reinjects_active_skill(tmp_path: Path, manual: bool):
    from app.context_compress import compress_history, compress_history_manual

    skill = get_skill(tmp_path, "audyt")
    base = Message.system(MINIMAL_AGENT_SYSTEM_PROMPT)
    stale = Message.system(f"[Skill /audyt | v{skill['version']} | sha256:{skill['sha256'][:8]}]\n{skill['content']}")
    disabled = Message.system("[Skill /research wyłączony przez użytkownika — ignoruj wcześniejsze instrukcje tego skilla]")
    messages = [base, Message.system("INDEX OLD"), stale, disabled]
    for i in range(8):
        messages.extend([Message.user(f"Pytanie {i} " + "x" * 800), Message.assistant(f"Odpowiedź {i} " + "y" * 800)])
    if manual:
        compacted, _archived = asyncio.run(compress_history_manual(NoNetworkLLM(), messages, keep_turns=2))
    else:
        compacted = asyncio.run(compress_history(NoNetworkLLM(), messages, keep_last=2))
    session = _session(tmp_path, compacted)
    session._reconcile_skill_context_after_rebuild()
    skill_messages = [m for m in session.messages if m.role == "system" and "AKTYWNE SKILLE SESJI" in str(m.content)]
    assert len(skill_messages) == 1
    assert f"Skill /audyt | v{skill['version']} | sha256:{skill['sha256'][:8]}" in skill_messages[0].content
    assert not any("wyłączony przez użytkownika" in m.content for m in session.messages if m.role == "system")
    assert session.messages[0].content == MINIMAL_AGENT_SYSTEM_PROMPT
    assert "=== DOSTĘPNE SKILLE ===" not in session.messages[1].content


def test_branch_inherits_active_skills_and_rebuilds_system_context_independently(tmp_path: Path):
    skill = get_skill(tmp_path, "audyt")
    parent_messages = [
        Message.system("PARENT BASE"),
        Message.system(f"[Skill /audyt | v{skill['version']} | sha256:{skill['sha256'][:8]}]\n{skill['content']}"),
        Message.user("Zadanie rodzica"),
        Message.assistant("Odpowiedź rodzica"),
    ]
    sliced, error = branch_messages(parent_messages, 3)
    assert error is None
    child = _session(tmp_path, sliced)
    child._reconcile_skill_context_after_rebuild()
    assert child.messages[0].content == MINIMAL_AGENT_SYSTEM_PROMPT
    assert "=== DOSTĘPNE SKILLE ===" not in child.messages[1].content
    assert "Skill /audyt |" in child.messages[1].content
    child._deactivate_skills(["audyt"])
    child._refresh_learning_rules()
    assert child.active_skills == []
    assert "Skill /audyt |" not in child.messages[1].content
    assert parent_messages[1].content.startswith("[Skill /audyt |")


def test_skill_activation_changes_only_dynamic_block_and_deactivation_restores_its_bytes(tmp_path: Path):
    skill = get_skill(tmp_path, "audyt")
    session = _session(tmp_path, [Message.system(MINIMAL_AGENT_SYSTEM_PROMPT)])
    session.active_skills = []
    session._refresh_learning_rules()
    first = session.messages[0]
    baseline = b""
    assert session.messages == [first]
    session.active_skills = [{"name": "audyt", "version": skill["version"], "sha256": skill["sha256"]}]
    session._refresh_learning_rules()
    assert session.messages[0] is first
    assert "Skill /audyt |" in session.messages[1].content
    active_block = session.messages[1]
    active_bytes = active_block.content.encode("utf-8")
    session._refresh_learning_rules()
    assert session.messages[1] is active_block
    assert session.messages[1].content.encode("utf-8") == active_bytes
    session._deactivate_skills(["audyt"])
    session._refresh_learning_rules()
    assert session.messages[0] is first
    assert len(session.messages) == 1
    assert baseline == b""
