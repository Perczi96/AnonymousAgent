import json
from pathlib import Path
from app.learning import extract_sessions, parse_reflection_json


def test_reflection_json_parser_accepts_fences_and_surrounding_text():
    fenced = chr(96) * 3 + 'json\n{"proposals": []}\n' + chr(96) * 3
    assert parse_reflection_json(fenced) == {"proposals": []}
    assert parse_reflection_json('wynik: {"proposals": []} koniec') == {"proposals": []}


def test_learning_frontend_does_not_duplicate_failure_prefix():
    js = (Path(__file__).resolve().parents[1] / "app" / "static" / "nemo_learning.js").read_text(encoding="utf-8")
    assert "notice(err.message||'Analiza nie powiodła się.'" in js
    assert "notice('Analiza nie powiodła się: " not in js


def test_extract_sessions_handles_mixed_content_and_invalid_timestamps(tmp_path):
    sessions = tmp_path / "data" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "one.json").write_text(json.dumps({
        "id": "one", "created_at": "bad",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "Od teraz zawsze zapisuj raporty."}]},
            {"role": "assistant", "content": {"text": "Wykonano."}},
            {"role": "tool", "content": ["error: test"]},
        ],
    }), encoding="utf-8")
    (sessions / "two.json").write_text(json.dumps({
        "id": "two", "messages": [{"role": "user", "content": "Powtórzona prośba."}],
        "archived_messages": [{"role": "assistant", "content": ["wynik", {"text": "archiwalny"}]}],
    }), encoding="utf-8")
    (sessions / "broken.json").write_text("[]", encoding="utf-8")
    result = extract_sessions(tmp_path, 10)
    assert set(result["session_ids"]) == {"one", "two"}
    assert result["sessions"][0]["created_at"] > 0
    assert result["explicit_durable_instruction"] is True
