from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

from app.skills import list_skills, save_skill

ROOT = Path(__file__).resolve().parents[1]


class MarkupAudit(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.labels = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "label" and values.get("for"):
            self.labels.append(values["for"])


def test_api_skills_records_expose_description_and_version(tmp_path):
    save_skill(tmp_path, "opisowy", "---\nversion: 3\ndescription: Krótki opis testowy\n---\n\nTreść skilla.")
    record = next(item for item in list_skills(tmp_path) if item["name"] == "opisowy")
    assert record["description"] == "Krótki opis testowy"
    assert record["version"] == 3
    assert {"name", "content", "sha256", "size", "updated_at"}.issubset(record)


def test_api_skills_route_keeps_crud_and_uses_enriched_skill_records():
    source = (ROOT / "app/server.py").read_text(encoding="utf-8")
    assert '@app.get("/api/skills")' in source
    assert "return {\"ok\": True, \"skills\": list_skills(ROOT)}" in source
    assert '@app.post("/api/skills")' in source
    assert '@app.delete("/api/skills/{name}")' in source


def test_skills_ui_and_cache_static_contracts():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    assert 'id="nemoActiveSkills"' in html and 'id="nemoSkillWarnings"' in html
    assert "active_skills_updated" in js
    assert "Wyłącza aktywne skille w tej sesji." in js
    assert "loadSessionSkills" in js and "DELETE" in js
    assert "textContent=message" in js
    assert "nemo-shell-v1.4.0-r36" in sw
    assert "20261223-v1.4.0-r36" in sw and "20261223-v1.4.0-r36" in html
    assert "nemo-shell-v1.4.0-r35" in sw and "20261223-v1.4.0-r35" in sw
    assert 'id="nemo-skill-description"' in html
    assert 'for="nemo-skill-description"' in html
    assert "Krótki opis (opcjonalnie)" in html
    assert "description: description" in js
    assert "explicit_description" in js and "skill.body" in js
    assert "typeof skill.content === 'string'" in js
    assert "HTTP ' + r.status + (detail ? ': ' + String(detail) : '')" in js
    assert "Nie zapisano skilla /" in js
    assert "Zapisz ustawienia” zapisuje wyłącznie ustawienia aplikacji" in html
    assert "20261225-v1.4.1-r41" in html and "20261225-v1.4.1-r41" in sw
    assert "const CACHE='nemo-shell-v1.4.1-r41'" in sw
    assert "20261225-v1.4.1-r40" in html and "20261225-v1.4.1-r40" in sw
    assert "nemo-skill-list-description" in js and "description.textContent" in js
    assert "backdrop-filter" not in html.lower() + css.lower()
    assert not re.search(r"https?://(?:cdn\\.|cdnjs\\.|unpkg\\.|jsdelivr\\.)", html + css + js + sw, re.I)
    audit = MarkupAudit()
    audit.feed(html)
    duplicates = [key for key, count in Counter(audit.ids).items() if count > 1]
    assert not duplicates, f"duplicate static IDs: {duplicates}"
    missing = [target for target in audit.labels if target not in set(audit.ids)]
    assert not missing, f"orphan labels: {missing}"


def test_skills_autocomplete_menu_is_fixed_and_anchored_above_input():
    js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "menu.style.position = 'fixed'" in js
    assert "window.innerHeight - rect.top + 8" in js
    assert "Math.min(280, Math.max(120, rect.top - 16))" in js
    assert "window.addEventListener('resize'" in js
    assert "window.addEventListener('scroll'" in js
    assert "position:fixed!important;z-index:1900!important" in css
    assert "menu.style.display='block';positionSkillsMenu(input)" in js
