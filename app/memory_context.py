"""Auto-context loading for 4-category memory (ETAP 2).

Błyskawiczne lokalne dopasowanie wpisów pamięci przed wysłaniem do LLM.
ZERO dodatkowych wywołań LLM!
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any


# Polskie znaki -> ASCII dla lepszego matchingu
PL_TO_ASCII = str.maketrans({
    "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n",
    "ó": "o", "ś": "s", "ź": "z", "ż": "z",
    "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N",
    "Ó": "O", "Ś": "S", "Ź": "Z", "Ż": "Z",
})


def normalize_text(text: str) -> str:
    """Normalizuje tekst: lowercase, usuwa diakrytyki, standaryzuje spacje."""
    if not text:
        return ""
    t = text.translate(PL_TO_ASCII)
    t = t.lower()
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def tokenize(text: str) -> set[str]:
    """Prosta tokenizacja na słowa (min 3 znaki)."""
    t = normalize_text(text)
    words = re.findall(r"[a-z0-9]{3,}", t)
    return set(words)


def score_memory_entry(entry: dict[str, Any], query_tokens: set[str], current_project: str = "") -> float:
    """Oblicza wynik dopasowania wpisu pamięci do zapytania.
    
    Priorytet:
    1. category: user > project > episodic > knowledge
    2. tag match
    3. text token overlap
    4. świeżość (nowsze = wyższe)
    """
    score = 0.0
    
    # Category priority
    cat = entry.get("category", "knowledge")
    cat_priority = {"user": 100, "project": 80, "episodic": 60, "knowledge": 40}
    score += cat_priority.get(cat, 40)
    
    # Project match bonus
    if current_project and entry.get("project") == current_project:
        score += 30
    
    # Tag match
    entry_tags = {normalize_text(t) for t in entry.get("tags", [])}
    tag_overlap = len(query_tokens & entry_tags)
    score += tag_overlap * 15
    
    # Text token overlap
    entry_text = normalize_text(entry.get("text", ""))
    entry_tokens = tokenize(entry_text)
    text_overlap = len(query_tokens & entry_tokens)
    score += text_overlap * 2
    
    # Recency bonus (up to 10 points for very recent)
    import time
    age_hours = (time.time() - entry.get("created_at", 0)) / 3600
    if age_hours < 1:
        score += 10
    elif age_hours < 24:
        score += 5
    elif age_hours < 168:  # week
        score += 2
    
    return score


def select_relevant_memories(
    root: Path,
    query: str,
    current_project: str = "",
    max_entries: int = 5,
    max_total_chars: int = 8000,
) -> list[dict[str, Any]]:
    """Wybiera najbardziej trafne wpisy pamięci dla danego zapytania.
    
    Args:
        root: Katalog główny projektu
        query: Zapytanie użytkownika (ostatnia wiadomość)
        current_project: Nazwa aktualnego projektu (jeśli znana)
        max_entries: Maksymalna liczba wpisów (domyślnie 5)
        max_total_chars: Maksymalna łączna długość (domyślnie 8000 znaków)
    
    Returns:
        Lista wybranych wpisów pamięci (posortowana od najbardziej trafnej)
    """
    from app.tools.nemo_tools import _load_memory_with_migration
    
    memories = _load_memory_with_migration(root)
    if not memories:
        return []
    
    query_tokens = tokenize(query)
    if not query_tokens:
        return []
    
    # Oblicz score dla każdego wpisu
    scored = []
    for entry in memories:
        score = score_memory_entry(entry, query_tokens, current_project)
        if score > 0:
            scored.append((score, entry))
    
    # Sortuj malejąco po score
    scored.sort(key=lambda x: x[0], reverse=True)
    
    # Wybierz top N z limitem znaków
    selected = []
    total_chars = 0
    for score, entry in scored[:max_entries * 2]:  # bierz trochę więcej na start
        remaining=max_total_chars-total_chars
        if remaining<=0:
            break
        text=str(entry.get("text", ""))
        if len(text)>remaining:
            clipped=dict(entry)
            clipped["text"]=text[:max(0,remaining-24)].rstrip()+"\n[… wpis skrócony …]"
            selected.append(clipped)
            total_chars=max_total_chars
            break
        selected.append(entry)
        total_chars += len(text)
        if len(selected) >= max_entries:
            break
    
    return selected


def format_memory_context(memories: list[dict[str, Any]]) -> str:
    """Formatuje wybrane wpisy pamięci jako blok kontekstu (local_data) dla LLM."""
    if not memories:
        return ""
    
    from app.provenance import wrap_memory_context
    from app.tools.nemo_tools import CATEGORY_LABELS
    
    lines = ["=== KONTEKST PAMIĘCI (auto-wybrane) ==="]
    for i, entry in enumerate(memories, 1):
        cat = entry.get("category", "knowledge")
        label = CATEGORY_LABELS.get(cat, cat)
        project = f" [projekt: {entry['project']}]" if entry.get("project") else ""
        tags = f" #{' #'.join(entry.get('tags', []))}" if entry.get('tags') else ""
        text = entry.get("text", "").strip()
        lines.append(f"{i}. [{label}{project}{tags}] {text}")
    lines.append("=== KONIEC KONTEKSTU PAMIĘCI ===")
    return "\n" + wrap_memory_context("\n".join(lines), origin="memory.json") + "\n"