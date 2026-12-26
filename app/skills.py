"""Skille: pliki Markdown w data/skills/ oraz jawne komendy /nazwa."""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import yaml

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
_COMMAND_RE = re.compile(r"^/[a-zA-Z0-9_-]+$")
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)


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


def _split_frontmatter(content: str) -> tuple[dict[str, str], str]:
    match = _FRONTMATTER_RE.match(content or "")
    if not match:
        return {}, content or ""
    metadata: dict[str, str] = {}
    for raw in match.group(1).splitlines():
        key, sep, value = raw.partition(":")
        if sep:
            metadata[key.strip().lower()] = value.strip().strip(chr(34) + chr(39) + chr(92))
    return metadata, (content or "")[match.end():]


def _clean_description_line(raw_line: str) -> str:
    line = raw_line.strip()
    line = re.sub(r"^>\s*", "", line)
    line = re.sub(r"^(?:[-*+]\s+)", "", line)
    line = re.sub(r"^#{1,6}\s*", "", line)
    line = re.sub(r"\*\*(.*?)\*\*", r"\1", line)
    line = line.replace("**", "").replace("*", "").replace(chr(96), "")
    return re.sub(r"\s+", " ", line).strip(" \t-—:|")


def _automatic_description(body: str, skill_name: str = "") -> str:
    lines = (body or "").splitlines()
    for raw in lines:
        cleaned = _clean_description_line(raw)
        match = re.match(r"^(?:Cel|Opis|Kiedy użyć)\s*:\s*(.*)$", cleaned, re.I)
        if match:
            value = _clean_description_line(match.group(1))
            if value:
                return value
    for raw in lines:
        line = raw.strip()
        if not line or re.fullmatch(r"[>#*+\-\s_~]+", line):
            continue
        if re.fullmatch(r"(?:---+|\*\*\*+)", line) or re.match(r"^#{1,6}\s+", line):
            continue
        cleaned = _clean_description_line(line)
        if not cleaned or re.fullmatch(r"/[a-zA-Z0-9_-]+", cleaned):
            continue
        if re.match(r"^(?:Skill\s*:|Umiejętność\s*:)", cleaned, re.I):
            continue
        if re.fullmatch(r"(?:Rola|Cel|Opis|Skill)", cleaned, re.I):
            continue
        if skill_name and cleaned.lower() in {skill_name.lower(), f"/{skill_name.lower()}"}:
            continue
        return cleaned
    return skill_name or ""


def _truncate_description(value: str, limit: int = 110) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) <= limit:
        return value
    prefix = value[:limit - 1]
    if " " not in prefix:
        # A single overlong token has no internal word boundary: keep it whole.
        return value.split(" ", 1)[0] + "…"
    cut = prefix.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return cut + "…"


def _metadata_and_description(content: str, skill_name: str = "") -> tuple[int, str]:
    metadata, body = _split_frontmatter(content)
    version = 1
    try:
        parsed = int(metadata.get("version", "1"))
        if parsed > 0:
            version = parsed
    except (TypeError, ValueError):
        pass
    explicit = metadata.get("description") or metadata.get("opis") or ""
    description = explicit.strip() or _automatic_description(body, skill_name)
    return version, _truncate_description(description)

def _typed_skill_metadata(content: str) -> dict[str, Any]:
    raw, _body = _split_frontmatter(content)
    result: dict[str, Any] = {}
    kind = str(raw.get("kind") or "").strip().lower()
    if kind and re.fullmatch(r"[a-z0-9_-]{1,40}", kind):
        result["kind"] = kind
    requires = str(raw.get("requires_tools") or "").strip().lower()
    if requires in {"true", "yes", "1"}:
        result["requires_tools"] = True
    elif requires in {"false", "no", "0"}:
        result["requires_tools"] = False
    for key in ("min_search_calls", "min_sources_opened"):
        value = raw.get(key)
        if value is not None and str(value).strip():
            try:
                number = int(str(value).strip())
                if number >= 0:
                    result[key] = min(number, 1000)
            except (TypeError, ValueError):
                pass
    return result


def validate_skill_input(name: str, content: str, description: str | None = None) -> None:
    raw_name = str(name or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", raw_name):
        raise ValueError("Nieprawidłowa nazwa skilla: użyj 1–64 znaków a-z, 0-9, _ lub -.")
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Treść skilla jest wymagana.")
    if len(content.encode("utf-8")) > 100_000:
        raise ValueError("Treść skilla przekracza limit 100 KB.")
    if description is not None and len(re.sub(r"\s+", " ", str(description)).strip()) > 240:
        raise ValueError("Opis skilla może mieć maksymalnie 240 znaków.")
    metadata, _body = _split_frontmatter(content)
    if content.startswith("---\n"):
        match = _FRONTMATTER_RE.match(content)
        if not match:
            raise ValueError("Nieprawidłowy YAML frontmatter: brakuje zamykającego separatora ---.")
        try:
            parsed_frontmatter = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            location = f" (linia {mark.line + 1})" if mark is not None else ""
            problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
            raise ValueError(f"Nieprawidłowy YAML frontmatter{location}: {problem}") from exc
        if parsed_frontmatter is None:
            parsed_frontmatter = {}
        if not isinstance(parsed_frontmatter, dict):
            raise ValueError("Nieprawidłowy YAML frontmatter: nagłówek musi być mapą pól key: value.")
    for key in ("min_search_calls", "min_sources_opened"):
        if key in metadata:
            try:
                value = int(metadata[key])
            except (TypeError, ValueError):
                raise ValueError(f"Pole {key} musi być liczbą całkowitą nieujemną.")
            if value < 0 or value > 1000:
                raise ValueError(f"Pole {key} musi mieścić się w zakresie 0–1000.")
    if "requires_tools" in metadata and str(metadata["requires_tools"]).lower() not in {"true", "false", "yes", "no", "1", "0"}:
        raise ValueError("Pole requires_tools musi mieć wartość true albo false.")
    if "kind" in metadata and not re.fullmatch(r"[a-z0-9_-]{1,40}", str(metadata["kind"]).strip().lower()):
        raise ValueError("Pole kind może zawierać 1–40 znaków a-z, 0-9, _ lub -.")


def _skill_record(name: str, content: str, size: int | None = None) -> dict[str, Any]:
    version, description = _metadata_and_description(content, name)
    return {
        "name": name,
        "version": version,
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "description": description,
        **_typed_skill_metadata(content),
        "content": content,
        "size": len(content) if size is None else size,
    }


def list_skills(root: Path) -> list[dict[str, Any]]:
    ensure_default_skills(root)
    out = []
    for p in sorted(skills_dir(root).glob("*.md"), key=lambda item: item.stem.lower()):
        try:
            content = p.read_bytes().decode("utf-8")
        except Exception:
            continue
        record = _skill_record(p.stem, content)
        record["updated_at"] = p.stat().st_mtime
        out.append(record)
    return out


def get_skill(root: Path, name: str) -> dict[str, Any] | None:
    ensure_default_skills(root)
    p = skills_dir(root) / f"{_safe_name(name)}.md"
    if not p.exists() or not p.is_file():
        return None
    content = p.read_bytes().decode("utf-8")
    record = _skill_record(p.stem, content)
    metadata, body = _split_frontmatter(content)
    record["explicit_description"] = (metadata.get("description") or metadata.get("opis") or "").strip()
    record["body"] = body
    return record


def save_skill(root: Path, name: str, content: str, description: str | None = None) -> dict[str, Any]:
    validate_skill_input(name, content, description)
    ensure_default_skills(root)
    n = _safe_name(name)
    p = skills_dir(root) / f"{n}.md"
    incoming = content or ""
    incoming_meta, body = _split_frontmatter(incoming)
    existing_meta: dict[str, str] = {}
    if p.exists():
        existing_meta, _existing_body = _split_frontmatter(p.read_text(encoding="utf-8"))
    metadata = dict(existing_meta)
    metadata.update(incoming_meta)
    if description is None:
        explicit_description = (incoming_meta.get("description") or incoming_meta.get("opis") or metadata.get("description") or metadata.get("opis") or "").strip()
    else:
        explicit_description = re.sub(r"\s+", " ", str(description or "")).strip()
    metadata.pop("description", None)
    metadata.pop("opis", None)
    if explicit_description:
        metadata["description"] = explicit_description
    frontmatter_lines = []
    for key in ("version", "description"):
        value = metadata.get(key)
        if value:
            frontmatter_lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")
    for key in sorted(set(metadata) - {"version", "description", "opis"}):
        value = metadata[key]
        if value:
            frontmatter_lines.append(f"{key}: {value}")
    stored = ("---\n" + "\n".join(frontmatter_lines) + "\n---\n\n" if frontmatter_lines else "") + body.lstrip("\n")
    p.write_text(stored, encoding="utf-8", newline="")
    return _skill_record(n, stored)


def delete_skill(root: Path, name: str) -> bool:
    p = skills_dir(root) / f"{_safe_name(name)}.md"
    if not p.exists():
        return False
    p.unlink()
    return True


def parse_skill_commands(text: str, available_names: list[str] | set[str]) -> dict[str, Any]:
    """Parse leading skill commands without treating filesystem paths as commands."""
    original = (text or "").strip()
    tokens = original.split()
    names = {str(name).lower() for name in available_names}
    result = {"action": "none", "names": [], "text": original, "unknown": None,
              "suggestions": [], "available": sorted(names)}
    if not tokens or not tokens[0].startswith("/"):
        return result

    # A slash followed by another slash is a path, not a skill command.
    if not _COMMAND_RE.fullmatch(tokens[0]):
        return result

    if len(tokens) >= 2 and tokens[0].lower() == "/skill" and tokens[1].lower() == "off":
        result["action"] = "deactivate"
        i = 2
        targets = []
        while i < len(tokens):
            token = tokens[i]
            candidate = token[1:] if token.startswith("/") else token
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", candidate):
                break
            if candidate.lower() in names:
                targets.append(candidate.lower())
                i += 1
                continue
            # A bare word after /skill off is task text, not an unknown slash command.
            if token.startswith("/"):
                result["action"] = "unknown"
                result["unknown"] = token
                result["suggestions"] = difflib.get_close_matches(candidate.lower(), sorted(names), n=3, cutoff=0.45)
                result["names"] = []
                result["text"] = " ".join(tokens[i + 1:]).strip()
                return result
            break
        result["names"] = list(dict.fromkeys(targets))
        result["text"] = " ".join(tokens[i:]).strip()
        return result

    if tokens[0].lower() == "/skill":
        return result

    selected = []
    i = 0
    while i < len(tokens) and _COMMAND_RE.fullmatch(tokens[i]):
        candidate = tokens[i][1:].lower()
        if candidate not in names:
            result["action"] = "unknown"
            result["unknown"] = tokens[i]
            result["suggestions"] = difflib.get_close_matches(candidate, sorted(names), n=3, cutoff=0.45)
            result["text"] = " ".join(tokens[i + 1:]).strip()
            return result
        selected.append(candidate)
        i += 1
    if selected:
        result["action"] = "activate"
        result["names"] = list(dict.fromkeys(selected))
        result["text"] = " ".join(tokens[i:]).strip()
    return result


def parse_skill_command(text: str) -> tuple[str | None, str]:
    """Backward-compatible single-skill parser retained for older callers."""
    t = (text or "").strip()
    if not t.startswith("/") or not _COMMAND_RE.fullmatch(t.split(None, 1)[0]):
        return None, t
    parts = t.split(None, 1)
    cmd = parts[0][1:].lower()
    rest = parts[1] if len(parts) > 1 else ""
    return cmd, rest
