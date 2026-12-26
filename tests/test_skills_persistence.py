from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

from nanomuse.schema import Message

from app.nemo_session import NemoSession
from app.session_persist import load_session_data, save_session
from app.skills import get_skill, save_skill


def test_active_skills_round_trip_in_session_metadata(tmp_path: Path):
    skill = get_skill(tmp_path, "audyt")
    session = SimpleNamespace(
        session_id="skills-roundtrip",
        created_at=100.0,
        updated_at=100.0,
        title="Test",
        messages=[Message.system("BASE")],
        archived_messages=[],
        active_skills=[{"name": "audyt", "version": skill["version"], "sha256": skill["sha256"]}],
        attachments=[],
        plan=[],
        app_settings={},
        workspace=tmp_path / "workspace",
    )
    save_session(tmp_path, session)
    loaded = load_session_data(tmp_path, "skills-roundtrip")
    assert loaded["active_skills"] == session.active_skills


def test_legacy_session_without_active_skills_uses_empty_fallback(tmp_path: Path):
    session = SimpleNamespace(
        session_id="legacy-session",
        created_at=100.0,
        updated_at=100.0,
        title="Legacy",
        messages=[Message.system("BASE")],
        archived_messages=[],
        attachments=[],
        plan=[],
        app_settings={},
        workspace=tmp_path / "workspace",
    )
    save_session(tmp_path, session)
    loaded = load_session_data(tmp_path, "legacy-session")
    assert loaded["active_skills"] == []

    restored = object.__new__(NemoSession)
    restored.root = tmp_path
    restored.active_skills = loaded.get("active_skills", []) if isinstance(loaded.get("active_skills", []), list) else []
    assert restored.active_skills == []


def test_changed_skill_hash_is_disabled_not_silently_replaced(tmp_path: Path):
    original = save_skill(tmp_path, "custom", "# Custom\n\nOriginal instructions.")
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.active_skills = [{"name": "custom", "version": 1, "sha256": original["sha256"]}]
    save_skill(tmp_path, "custom", "# Custom\n\nChanged instructions.")
    warnings = session._validate_active_skills()
    assert session.active_skills == []
    assert warnings and "zmianie" in warnings[0]
    assert hashlib.sha256(b"# Custom\n\nChanged instructions.").hexdigest() != original["sha256"]


def test_deleted_skill_is_disabled_with_warning(tmp_path: Path):
    skill = save_skill(tmp_path, "temporary", "# Temporary\n\nInstructions.")
    path = tmp_path / "data" / "skills" / "temporary.md"
    path.unlink()
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.active_skills = [{"name": "temporary", "version": 1, "sha256": skill["sha256"]}]
    warnings = session._validate_active_skills()
    assert session.active_skills == []
    assert warnings and "nie istnieje" in warnings[0]
