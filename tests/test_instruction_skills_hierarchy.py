from __future__ import annotations

import json
from pathlib import Path

from app.nemo_session import NemoSession
from app.skills import save_skill


def _session(root: Path, sid: str = "instruction-hierarchy", settings=None):
    config = settings or {"llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": ""}}
    return NemoSession(root, config, sid, "workspace", load_existing=False)


def test_instruction_skill_and_rules_hierarchy_without_presets(tmp_path):
    settings = {
        "llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": ""},
        "custom_system_prompt": "Instrukcja globalna testowa",
        "system_prompt_enabled": True,
        "reinject_every": 4,
    }
    session = _session(tmp_path, settings=settings)
    skill = save_skill(tmp_path, "metodyka", "# Metodyka\\n\\nStosuj metodę krok po kroku.")
    session.active_skills = [{"name": skill["name"], "version": skill["version"], "sha256": skill["sha256"]}]
    session._refresh_learning_rules()
    assert "Instrukcja globalna testowa" in session.messages[1].content
    assert "Stosuj metodę krok po kroku." in session.messages[1].content
    assert "INSTRUKCJA AKTYWNEGO PRESETU" not in session.messages[1].content
    assert "2. Bieżąca instrukcja użytkownika > 3. Aktywny Skill > 4. Zatwierdzone zasady" in session.messages[0].content
    assert session.active_skills[0]["name"] == "metodyka"


def test_system_prompt_enable_text_and_interval_work_for_new_and_resumed_sessions(tmp_path):
    settings = {
        "llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": ""},
        "custom_system_prompt": "PROMPT-ONE",
        "system_prompt_enabled": True,
        "reinject_every": 3,
    }
    session = _session(tmp_path, "prompt-resume", settings)
    assert session.custom_prompt == "PROMPT-ONE"
    assert session.system_prompt_enabled is True
    assert session.reinject_every == 3
    assert "PROMPT-ONE" in session.messages[1].content
    session.user_msg_count = 1
    assert session._should_reinject() is False
    session.user_msg_count = 3
    assert session._should_reinject() is True

    disabled = {**settings, "system_prompt_enabled": False, "custom_system_prompt": "PROMPT-TWO", "reinject_every": 7}
    session.update_settings(disabled, touch=True)
    assert session.system_prompt_enabled is False
    assert session.custom_prompt == "PROMPT-TWO"
    assert session.reinject_every == 7
    assert "PROMPT-TWO" not in "\n".join(m.content for m in session.messages)
    assert session._should_reinject() is False

    enabled = {**disabled, "system_prompt_enabled": True}
    session.update_settings(enabled, touch=True)
    assert "PROMPT-TWO" in "\n".join(m.content for m in session.messages)
    session.user_msg_count = 7
    assert session._should_reinject() is True

    resumed = NemoSession(tmp_path, enabled, session.session_id, "workspace", load_existing=True)
    assert resumed.system_prompt_enabled is True
    assert resumed.custom_prompt == "PROMPT-TWO"
    assert resumed.reinject_every == 7
    assert "PROMPT-TWO" in resumed.messages[1].content
    resumed.user_msg_count = 6
    assert resumed._should_reinject() is False
    resumed.user_msg_count = 7
    assert resumed._should_reinject() is True


def test_legacy_preset_fields_and_saved_instruction_are_ignored_without_rewriting_file(tmp_path):
    settings = {
        "llm": {"provider": "openai", "model": "gpt-4o-mini", "api_key": ""},
        "custom_system_prompt": "GLOBAL-ONLY",
        "system_prompt_enabled": True,
        "reinject_every": 5,
        "active_preset_id": "OLD PRESET",
        "active_preset_instruction": "LEGACY SECRET INSTRUCTION MUST NOT LOAD",
    }
    session = _session(tmp_path, "legacy-preset", settings)
    session.save(touch=False)
    path = tmp_path / "data" / "sessions" / "legacy-preset.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["active_preset_id"] = "OLD SESSION PRESET"
    payload["active_preset_instruction"] = "LEGACY SESSION INSTRUCTION MUST NOT LOAD"
    messages = payload.get("messages", [])
    for message in messages:
        if isinstance(message, dict) and message.get("role") != "system":
            content = message.get("content", "")
            if isinstance(content, str):
                message["content"] = content + "\\n\\n=== INSTRUKCJA AKTYWNEGO PRESETU: old ===\\nLEGACY SESSION INSTRUCTION MUST NOT LOAD"
                break
    payload["messages"] = messages
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    before = path.read_bytes()
    from app.session_persist import load_session_data
    legacy_data = load_session_data(tmp_path, session.session_id)
    assert "active_preset_id" not in legacy_data
    assert "active_preset_instruction" not in legacy_data
    assert "preset_id" not in legacy_data

    old_settings = {**settings, "active_preset_id": "OLD PRESET", "active_preset_instruction": "LEGACY SETTINGS INSTRUCTION MUST NOT LOAD"}
    restored = NemoSession(tmp_path, old_settings, session.session_id, "workspace", load_existing=True)
    assert not hasattr(restored, "active_preset_id")
    assert not hasattr(restored, "active_preset_instruction")
    assert "LEGACY SETTINGS INSTRUCTION MUST NOT LOAD" not in restored.messages[1].content
    assert "LEGACY SESSION INSTRUCTION MUST NOT LOAD" not in restored.messages[1].content
    assert "GLOBAL-ONLY" in restored.messages[1].content
    assert path.read_bytes() == before


def test_base_prompt_is_foundation_and_kv_prefix_keeps_36_base_tools(tmp_path):
    session = _session(tmp_path, "stable-prefix")
    assert session.messages[0].content.startswith(("You are Nemo", "Jesteś Nemo"))
    assert "HIERARCHIA INSTRUKCJI" in session.messages[0].content
    assert "Preset" not in session.messages[0].content
    params = session._get_kv_tool_params()
    assert len(params) == 36
    assert len({item["function"]["name"] for item in params}) == 36
    prefix = session._get_kv_prefix_bytes()
    for _ in range(3):
        session._refresh_learning_rules()
        assert session._get_kv_prefix_bytes() == prefix


def test_only_two_opt_in_tools_extend_the_36_tool_kv_base(tmp_path):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "nuclei_config.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    (data / "virtual_desktop.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    session = _session(tmp_path, "opt-in-tools")
    params = session._get_kv_tool_params()
    names = {item["function"]["name"] for item in params}
    assert len(params) == 38
    assert {"nuclei", "virtual_desktop"}.issubset(names)
