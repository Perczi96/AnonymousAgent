from __future__ import annotations

from pathlib import Path

from nanomuse.schema import Message, Role

from app.nemo_session import NemoSession
from app.skills import get_skill, list_skills, parse_skill_commands, save_skill


def test_parser_supports_multiple_skills_and_clean_task(tmp_path: Path):
    available = [item["name"] for item in list_skills(tmp_path)]
    parsed = parse_skill_commands("/audyt /research temat testowy", available)
    assert parsed["action"] == "activate"
    assert parsed["names"] == ["audyt", "research"]
    assert parsed["text"] == "temat testowy"


def test_parser_handles_skill_off_all_and_single(tmp_path: Path):
    available = [item["name"] for item in list_skills(tmp_path)]
    all_skills = parse_skill_commands("/skill off", available)
    assert all_skills["action"] == "deactivate" and all_skills["names"] == []
    one = parse_skill_commands("/skill off audyt wykonaj dalej", available)
    assert one["action"] == "deactivate"
    assert one["names"] == ["audyt"]
    assert one["text"] == "wykonaj dalej"
    slash_one = parse_skill_commands("/skill off /research", available)
    assert slash_one["names"] == ["research"]
    unknown = parse_skill_commands("/skill off /reseach", available)
    assert unknown["action"] == "unknown" and unknown["unknown"] == "/reseach"


def test_unknown_skill_is_rejected_with_suggestions_and_path_is_not_command(tmp_path: Path):
    available = [item["name"] for item in list_skills(tmp_path)]
    unknown = parse_skill_commands("/audty zrób audyt", available)
    assert unknown["action"] == "unknown"
    assert unknown["unknown"] == "/audty"
    assert "audyt" in unknown["suggestions"]
    path = parse_skill_commands("/home/user/test.txt", available)
    assert path["action"] == "none"
    assert path["text"] == "/home/user/test.txt"


def test_skill_records_have_stable_version_hash_and_description(tmp_path: Path):
    skill = save_skill(tmp_path, "sample", "---\nversion: 3\ndescription: Użyj do testowania.\n---\n# Sample\n\nTreść.")
    assert skill["version"] == 3
    assert len(skill["sha256"]) == 64
    assert skill["description"] == "Użyj do testowania."
    assert get_skill(tmp_path, "sample")["sha256"] == skill["sha256"]


def test_dynamic_context_block_is_byte_and_object_stable(tmp_path: Path):
    session = object.__new__(NemoSession)
    session.root = tmp_path
    base = Message.system("BASE")
    user = Message.user("Tura")
    session.messages = [base, user]
    session._refresh_learning_rules()
    block = session.messages[1]
    content = block.content
    session._refresh_learning_rules()
    assert session.messages[1] is block
    assert session.messages[1].content.encode("utf-8") == content.encode("utf-8")
    assert session.messages[0] is base


def test_deactivation_keeps_old_history_and_emits_strong_marker(tmp_path: Path):
    skill = get_skill(tmp_path, "audyt")
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.messages = [Message.system("BASE"), Message.system(
        f"[Skill /audyt | v{skill['version']} | sha256:{skill['sha256'][:8]}]\n{skill['content']}"
    ), Message.user("Poprzednie zadanie")]
    session.active_skills = [{"name": "audyt", "version": skill["version"], "sha256": skill["sha256"]}]
    original = session.messages[1]
    removed = session._deactivate_skills(["audyt"])
    assert removed == ["audyt"]
    session.messages.append(Message.system(
        "[Skill /audyt wyłączony przez użytkownika — ignoruj wcześniejsze instrukcje tego skilla]"
    ))
    assert session.messages[1] is original
    assert "ignoruj wcześniejsze instrukcje" in session.messages[-1].content
    assert session.active_skills == []


def test_session_skill_state_get_and_delete_endpoints(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server

    audyt = get_skill(tmp_path, "audyt")
    research = get_skill(tmp_path, "research")
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.messages = [Message.system("BASE")]
    session.active_skills = [
        {"name": "audyt", "version": audyt["version"], "sha256": audyt["sha256"]},
        {"name": "research", "version": research["version"], "sha256": research["sha256"]},
    ]
    session.skill_warnings = []
    session._current_emit = None
    session.save = lambda touch=True: True

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "get_or_create_session", lambda *_a, **_kw: ("session-api", session))
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda *_a, **_kw: {"id": "session-api"})
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    client = TestClient(server.create_app())

    response = client.get("/api/sessions/session-api/skills")
    assert response.status_code == 200
    assert {x["name"] for x in response.json()["active_skills"]} == {"audyt", "research"}

    response = client.delete("/api/sessions/session-api/skills/audyt")
    assert response.status_code == 200
    assert [x["name"] for x in response.json()["active_skills"]] == ["research"]
    assert "ignoruj wcześniejsze instrukcje" in session.messages[-1].content

    response = client.delete("/api/sessions/session-api/skills")
    assert response.status_code == 200
    assert session.active_skills == []
    assert "research" in session.messages[-1].content


def test_builtin_skill_descriptions_are_extracted_from_instruction_body(tmp_path: Path):
    records = {item["name"]: item for item in list_skills(tmp_path)}
    for name in ("audyt", "research", "streszczenie"):
        description = records[name]["description"]
        assert description and description != f"/{name}"
        assert not description.lower().startswith("skill:")
        assert len(description) <= 110
    assert records["audyt"]["description"].startswith("Przeprowadź audyt")
    assert records["research"]["description"].startswith("Rób dokładny research")
    assert records["streszczenie"]["description"].startswith("Streszczaj treści")
    for name in ("audyt", "research", "streszczenie"):
        full = get_skill(tmp_path, name)
        assert full and full["description"] == records[name]["description"]
        assert "explicit_description" in full and "body" in full


def test_automatic_description_skips_skill_heading_and_uses_first_instruction_line(tmp_path: Path):
    from app.skills import save_skill
    record = save_skill(
        tmp_path, "audytor",
        "# Skill: Audytor zaawansowany\n\n> Rola:\n> \n"
        "Przeprowadź analizę ryzyk, wskaż błędy i zaproponuj konkretne poprawki."
    )
    assert record["description"].startswith("Przeprowadź analizę ryzyk")
    assert record["description"] != "Skill: Audytor zaawansowany"
    assert record["description"] != ">"


def test_semantic_description_prefix_is_cleaned_before_extraction(tmp_path: Path):
    from app.skills import save_skill
    record = save_skill(tmp_path, "celowy", "> **Cel:** Weryfikuj źródła i porównuj sprzeczne informacje.")
    assert record["description"] == "Weryfikuj źródła i porównuj sprzeczne informacje."


def test_description_truncation_ends_at_word_boundary(tmp_path: Path):
    from app.skills import save_skill
    text = "Przeanalizuj dokładnie wszystkie istotne elementy projektu oraz przygotuj szczegółowy raport obejmujący ryzyka, testy, poprawki i rekomendacje."
    record = save_skill(tmp_path, "dlugi", text)
    desc = record["description"]
    assert desc.endswith("…")
    assert len(desc) <= 110
    assert not desc.endswith((" ", "dokładn…", "szczegółow…"))
    single_word = "x" * 140
    single = save_skill(tmp_path, "jeden-wyraz", single_word)["description"]
    assert single == single_word + "…"


def test_skill_save_and_get_api_roundtrip_description_and_version(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import hashlib
    import app.server as server

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    client = TestClient(server.create_app())

    created = client.post("/api/skills", json={
        "name": "roundtrip",
        "content": "---\nversion: 7\n---\n\n# Roundtrip\n\nWykonuj kontrolę jakości i raportuj niezgodności.",
        "description": "Krótki opis podany przez użytkownika.",
    })
    assert created.status_code == 200
    fetched = client.get("/api/skills/roundtrip")
    assert fetched.status_code == 200
    skill = fetched.json()["skill"]
    assert skill["explicit_description"] == "Krótki opis podany przez użytkownika."
    assert skill["description"] == skill["explicit_description"]
    assert skill["version"] == 7
    assert skill["body"].startswith("# Roundtrip")
    assert skill["content"].count("\n---") == 1

    cleared = client.post("/api/skills", json={
        "name": "roundtrip",
        "content": skill["body"],
        "description": "",
    })
    assert cleared.status_code == 200
    fetched_again = client.get("/api/skills/roundtrip")
    final_skill = fetched_again.json()["skill"]
    assert final_skill["explicit_description"] == ""
    assert final_skill["version"] == 7
    assert final_skill["description"].startswith("Wykonuj kontrolę jakości")
    assert final_skill["content"].count("\n---") == 1
    assert final_skill["sha256"] == hashlib.sha256(final_skill["content"].encode()).hexdigest()
    assert final_skill["body"] == skill["body"]



def test_existing_skill_update_roundtrip_preserves_full_yaml_frontmatter(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    from app.skills import save_skill

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    client = TestClient(server.create_app())
    original = """---
kind: research
requires_tools: true
min_search_calls: 4
min_sources_opened: 3
---
# /deep-research

Pierwsza wersja instrukcji.
"""
    save_skill(tmp_path, "deep-research", original)
    updated = """---
kind: research
requires_tools: true
min_search_calls: 6
min_sources_opened: 5
---
# /deep-research

ZAKTUALIZOWANA instrukcja — nowe zasady researchu.
"""
    response = client.post("/api/skills", json={
        "name": "deep-research", "content": updated, "description": ""
    })
    assert response.status_code == 200, response.text
    fetched = client.get("/api/skills/deep-research")
    assert fetched.status_code == 200
    skill = fetched.json()["skill"]
    assert "ZAKTUALIZOWANA instrukcja" in skill["content"]
    assert skill["kind"] == "research"
    assert skill["requires_tools"] is True
    assert skill["min_search_calls"] == 6
    assert skill["min_sources_opened"] == 5
    assert skill["body"].startswith("# /deep-research")
    assert skill["content"].startswith("---\nkind: research\n")


def test_existing_skill_update_without_frontmatter_keeps_metadata(tmp_path: Path):
    from app.skills import get_skill, save_skill

    save_skill(tmp_path, "research-edit", """---
kind: research
requires_tools: true
min_search_calls: 4
min_sources_opened: 3
---
Pierwsza treść.
""")
    save_skill(tmp_path, "research-edit", "# Zmieniona treść\n\nBez frontmattera.", description="")
    fetched = get_skill(tmp_path, "research-edit")
    assert fetched is not None
    assert "Zmieniona treść" in fetched["content"]
    assert fetched["kind"] == "research"
    assert fetched["requires_tools"] is True
    assert fetched["min_search_calls"] == 4
    assert fetched["min_sources_opened"] == 3


def test_new_skill_creation_still_works_with_frontmatter(tmp_path: Path):
    from app.skills import get_skill, save_skill

    created = save_skill(tmp_path, "nowy-skill", """---
kind: analysis
requires_tools: false
min_search_calls: 0
min_sources_opened: 0
---
# Nowy skill

Treść nowego skilla.
""")
    fetched = get_skill(tmp_path, "nowy-skill")
    assert fetched is not None
    assert created["name"] == "nowy-skill"
    assert fetched["kind"] == "analysis"
    assert fetched["requires_tools"] is False
    assert "Treść nowego skilla" in fetched["content"]


def test_invalid_yaml_frontmatter_returns_readable_api_error(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server

    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    client = TestClient(server.create_app())
    response = client.post("/api/skills", json={
        "name": "bledny-yaml",
        "content": "---\nkind: [research\nrequires_tools: true\n---\n\nTreść."
    })
    assert response.status_code == 400
    assert "Nieprawidłowy YAML frontmatter" in response.json()["error"]

def test_unactivated_skills_do_not_change_dynamic_context_or_tool_params(tmp_path: Path):
    from app.skills import save_skill
    session = object.__new__(NemoSession)
    session.root = tmp_path
    base = Message.system("BASE PROMPT")
    session.messages = [base, Message.user("Tura")]
    session.active_skills = []
    first = session._build_dynamic_context_block().encode("utf-8")
    params = {"tools": [{"name": "tool_a", "parameters": {"type": "object"}}]}
    save_skill(tmp_path, "nieaktywny", "Nowy skill, którego użytkownik nie aktywował.")
    second = session._build_dynamic_context_block().encode("utf-8")
    assert first == second
    assert "nieaktywny" not in second.decode("utf-8")
    assert "nieaktywny" not in base.content
    assert params == {"tools": [{"name": "tool_a", "parameters": {"type": "object"}}]}
