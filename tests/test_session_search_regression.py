from __future__ import annotations

import json

from app import session_persist


def _write_session(root, session_id, *, title="", messages=None, updated_at=1):
    path = session_persist.session_path(root, session_id)
    path.write_text(json.dumps({
        "id": session_id,
        "title": title,
        "messages": messages or [],
        "created_at": 1,
        "updated_at": updated_at,
    }, ensure_ascii=True), encoding="utf-8")
    return path


def test_search_matches_multiple_words_across_title_and_messages(tmp_path):
    _write_session(tmp_path, "multiword", title="Historia Nemo", messages=[
        {"role": "user", "content": "Szukam dawnej rozmowy o projekcie."},
        {"role": "assistant", "content": "Wyszukiwanie sesji działa po treści."},
    ])

    results = session_persist.search_sessions(tmp_path, "NEMO wyszukiwanie")

    assert [item["id"] for item in results] == ["multiword"]
    assert results[0]["snippet"]


def test_search_is_case_insensitive_and_ignores_tool_messages(tmp_path):
    _write_session(tmp_path, "visible", title="Nemo", messages=[
        {"role": "tool", "content": "needle-hidden"},
        {"role": "user", "content": "Wyszukiwanie historii"},
    ])

    assert [item["id"] for item in session_persist.search_sessions(tmp_path, "nEmO HISTORII")] == ["visible"]
    assert session_persist.search_sessions(tmp_path, "needle-hidden") == []


def test_search_skips_malformed_files_and_repairs_surrogate_text(tmp_path):
    _write_session(tmp_path, "unicode", messages=[
        {"role": "user", "content": "Szukaj rakieta \ud83d\ude80"},
    ])
    (tmp_path / "data" / "sessions" / "broken.json").write_text("{broken", encoding="utf-8")

    results = session_persist.search_sessions(tmp_path, "RAKIETA")

    assert [item["id"] for item in results] == ["unicode"]
    results[0]["snippet"].encode("utf-8")
