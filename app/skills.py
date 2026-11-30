"""Skille: lekkie pliki .md w data/skills/, komendy /nazwa w czacie.

CRUD + 3 szablony startowe (research/audyt/streszczenie) gdy folder pusty.
Wstrzykiwanie treści skilla tylko dla bieżącej tury (nie do stałej instrukcji).
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

DEFAULT_SKILLS = {
    "research.md": """# /research

Rób dokładny research: najpierw znajdź 2-3 wiarygodne źródła (oficjalne strony, dokumentacja, publikacje), potem podsumuj wnioski z cytatami i linkami. Weryfikuj sprzeczne informacje. Odpowiadaj po polsku, strukturalnie (nagłówki, punkty).
""",
    "audyt.md": """# /audyt

Przeprowadź audyt: wypisz co działa, co jest ryzykowne/niejasne, zaproponuj konkretne poprawki z kolejnością ważności. Bądź bezpośredni i techniczny. Podawaj ścieżki plików i numery linii gdzie to możliwe.
""",
    "streszczenie.md": """# /streszczenie

Streszczaj treści zwięźle: teza w 1-2 zdaniach, kluczowe punkty (maks. 7), wnioski i rekomendowane następne kroki. Bez lania wody.
""",
}

_NAME_RE = re.compile(r"[^a-z0-9_-]+")


def skills_dir(root: Path) -> Path:
    return root / "data" / "skills"


def ensure_default_skills(root: Path) -> None:
    d = skills_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    for name, content in DEFAULT_SKILLS.items():
        p = d / name
        if not p.exists():
            p.write_text(content, encoding="utf-8")


def _safe_name(name: str) -> str:
    n = _NAME_RE.sub("-", (name or "").strip().lower()).strip("-")
    return n or "skill"


def list_skills(root: Path) -> list[dict[str, Any]]:
    ensure_default_skills(root)
    out = []
    for p in sorted(skills_dir(root).glob("*.md")):
        try:
            text = p.read_text(encoding="utf-8")
        except Exception:
            continue
        first = next((l.strip() for l in text.splitlines() if l.strip()), "")
        desc = first.lstrip("#").strip()
        body = "\n".join(text.splitlines()[1:]).strip() if "\n" in text else text
        out.append({"name": p.stem, "description": desc[:120],
                    "content": text, "size": len(text),
                    "updated_at": p.stat().st_mtime})
    return out


def get_skill(root: Path, name: str) -> dict[str, Any] | None:
    ensure_default_skills(root)
    p = skills_dir(root) / f"{_safe_name(name)}.md"
    if not p.exists() or not p.is_file():
        return None
    text = p.read_text(encoding="utf-8")
    return {"name": p.stem, "content": text}


def save_skill(root: Path, name: str, content: str) -> dict[str, Any]:
    ensure_default_skills(root)
    n = _safe_name(name)
    p = skills_dir(root) / f"{n}.md"
    p.write_text(content, encoding="utf-8")
    return {"name": n, "content": content}


def delete_skill(root: Path, name: str) -> bool:
    p = skills_dir(root) / f"{_safe_name(name)}.md"
    if not p.exists():
        return False
    p.unlink()
    return True


def parse_skill_command(text: str) -> tuple[str | None, str]:
    """Jeśli wiadomość zaczyna się od /nazwa ... -> (nazwa, reszta)."""
    t = (text or "").strip()
    if not t.startswith("/"):
        return None, t
    parts = t.split(None, 1)
    cmd = parts[0][1:].lower()
    if not cmd or " " in cmd:
        return None, t
    rest = parts[1] if len(parts) > 1 else ""
    return cmd, rest
