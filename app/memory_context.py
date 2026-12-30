"""Auto-context loading and deterministic ranking for local SQLite FTS5 memory.

Błyskawiczne lokalne dopasowanie wpisów pamięci przed wysłaniem do LLM.
ZERO dodatkowych wywołań LLM!
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from app.memory_store import (
    MemoryStore,
    PL_TO_ASCII,
    build_safe_fts_query,
    normalize_text,
)

# Mała, jawna lista polskich i angielskich stopwords (tokeny len >= 3).
STOPWORDS: frozenset[str] = frozenset({
    # PL
    "ale", "bez", "byl", "byla", "bylo", "byli", "beda", "bedzie", "bardzo",
    "chce", "czy", "dla", "gdy", "gdzie", "jak", "jaka", "jaki", "jakie",
    "jest", "juz", "jeszcze", "kiedy", "kto", "lub", "maja", "mam", "mamy",
    "masz", "moge", "mozesz", "mozna", "moj", "moja", "moje", "nad", "nasz",
    "nasza", "nasze", "nie", "oraz", "pod", "pokaz", "powiedz", "potrzebuje",
    "prosze", "przed", "przez", "przy", "tak", "tam", "tego", "tej", "ten",
    "tez", "tutaj", "twoj", "twoja", "twoje", "tylko", "tym", "wiec", "zeby",
    # EN
    "about", "all", "and", "are", "been", "but", "can", "could", "did", "for",
    "from", "get", "had", "has", "have", "her", "him", "his", "how", "into",
    "its", "let", "may", "need", "new", "not", "now", "old", "our", "out",
    "please", "put", "say", "see", "she", "should", "show", "tell", "that",
    "the", "this", "too", "use", "want", "was", "way", "what", "when", "where",
    "which", "who", "will", "with", "would", "you", "your",
})

_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")

_CATEGORY_BONUS: dict[str, float] = {
    "user": 2.0,
    "project": 1.5,
    "episodic": 1.0,
    "knowledge": 0.5,
}

MAX_PINNED_IN_CONTEXT = 2


def tokenize(text: str, *, drop_stopwords: bool = True) -> set[str]:
    """Tokenizacja na słowa alfanumeryczne o długości >= 3 (opcjonalnie bez stopwords)."""
    t = normalize_text(text)
    words = _TOKEN_RE.findall(t)
    if drop_stopwords:
        return {w for w in words if w not in STOPWORDS}
    return set(words)


def tokenize_ordered(text: str, *, drop_stopwords: bool = True) -> list[str]:
    """Tokenizacja z zachowaniem kolejności wystąpienia i deduplikacją."""
    t = normalize_text(text)
    out: list[str] = []
    seen: set[str] = set()
    for w in _TOKEN_RE.findall(t):
        if drop_stopwords and w in STOPWORDS:
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _like_variants_for_tokens(tokens: list[str]) -> list[str]:
    """Generate bidirectional normalized prefix stems for LIKE fallback."""
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens[:24]:
        candidates = [tok]
        if len(tok) >= 6:
            p1, p2 = tok[:-1], tok[:-2]
            if len(p1) >= 5:
                candidates.append(p1)
            if len(p2) >= 5:
                candidates.append(p2)
        elif len(tok) == 5:
            candidates.append(tok[:4])
        for c in candidates:
            if c not in seen:
                seen.add(c)
                out.append(c)
    return out


def _token_match_strength(q_tok: str, entry_tokens: set[str]) -> tuple[str, str | None]:
    """Classify match between one query token and a token set (exact / prefix_strong / prefix_weak).

    Returns (kind, matched_entry_token).
    """
    if q_tok in entry_tokens:
        return ("exact", q_tok)

    # Careful bidirectional prefixes for Polish inflection.
    strong_prefixes: list[str] = []
    if len(q_tok) >= 6:
        for cut in (1, 2):
            p = q_tok[:-cut]
            if len(p) >= 5:
                strong_prefixes.append(p)
    elif len(q_tok) == 5:
        strong_prefixes.append(q_tok)

    # Check forward prefix (entry inflected longer than query, e.g. projekt -> projektu, model -> modelu)
    # and backward prefix (query inflected longer than entry, e.g. projektu -> projekt, laptopie -> laptop).
    best_strong: str | None = None
    best_weak: str | None = None
    for e_tok in sorted(entry_tokens):
        # Query starts with entry token (len >= 5): e.g. projektu starts with projekt (7), modelu starts with model (5)
        if len(e_tok) >= 5 and q_tok.startswith(e_tok):
            return ("prefix_strong", e_tok)
        # Entry starts with query token (len >= 5): e.g. projektu starts with projekt (7), laptopie starts with laptop (6), modelu starts with model (5)
        if len(q_tok) >= 5 and e_tok.startswith(q_tok):
            return ("prefix_strong", e_tok)
        # Shared strong prefix (len >= 5): e.g. projektem <-> projektu (share 'projekt', len 7)
        for p in strong_prefixes:
            if len(p) >= 5 and (e_tok.startswith(p) or (len(e_tok) >= 5 and p.startswith(e_tok))):
                if best_strong is None:
                    best_strong = e_tok
        # Weak 4-char prefix ONLY for 5-char query tokens (clearly lower weight).
        if best_weak is None and len(q_tok) == 5 and len(e_tok) >= 4:
            p4 = q_tok[:4]
            if e_tok.startswith(p4):
                best_weak = e_tok

    if best_strong is not None:
        return ("prefix_strong", best_strong)
    if best_weak is not None:
        return ("prefix_weak", best_weak)
    return ("none", None)


def _evaluate_entry(
    entry: dict[str, Any],
    query_tokens: list[str],
    current_project_norm: str,
    *,
    raw_bm25: float | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Compute composite score, matched_terms, and reason_code for one candidate entry.

    Category, recency, and confidence NEVER qualify an entry without a lexical/tag/project match.
    """
    text_tokens = tokenize(entry.get("text", ""), drop_stopwords=False)
    tag_tokens: set[str] = set()
    for tag in entry.get("tags") or []:
        tag_tokens.update(tokenize(str(tag), drop_stopwords=False))
    project_tokens = tokenize(entry.get("project", ""), drop_stopwords=False)

    lexical_score = 0.0
    matched_terms: list[str] = []
    seen_terms: set[str] = set()
    has_text_exact = False
    has_text_prefix = False
    has_tag_match = False
    has_project_token_match = False

    weights = {
        ("text", "exact"): 10.0,
        ("text", "prefix_strong"): 6.5,
        ("text", "prefix_weak"): 2.0,
        ("tag", "exact"): 14.0,
        ("tag", "prefix_strong"): 9.0,
        ("tag", "prefix_weak"): 3.0,
        ("project", "exact"): 12.0,
        ("project", "prefix_strong"): 8.0,
        ("project", "prefix_weak"): 2.5,
    }

    for q_tok in query_tokens:
        candidates: list[tuple[float, str, str, str]] = []
        tk, tm = _token_match_strength(q_tok, text_tokens)
        if tk != "none" and tm is not None:
            candidates.append((weights[("text", tk)], "text", tk, tm))
        gk, gm = _token_match_strength(q_tok, tag_tokens)
        if gk != "none" and gm is not None:
            candidates.append((weights[("tag", gk)], "tag", gk, gm))
        pk, pm = _token_match_strength(q_tok, project_tokens)
        if pk != "none" and pm is not None:
            candidates.append((weights[("project", pk)], "project", pk, pm))

        if not candidates:
            continue

        # Take the strongest signal for this query token (no artificial multi-field explosion).
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_w, field, kind, matched_tok = candidates[0]
        lexical_score += best_w
        if q_tok not in seen_terms:
            seen_terms.add(q_tok)
            matched_terms.append(q_tok)
        if field == "text" and kind == "exact":
            has_text_exact = True
        elif field == "text":
            has_text_prefix = True
        elif field == "tag":
            has_tag_match = True
        elif field == "project":
            has_project_token_match = True

        # Also record secondary field flags for accurate reason_code reporting.
        for _, f2, k2, _ in candidates[1:]:
            if f2 == "text" and k2 == "exact":
                has_text_exact = True
            elif f2 == "text":
                has_text_prefix = True
            elif f2 == "tag":
                has_tag_match = True
            elif f2 == "project":
                has_project_token_match = True

    if lexical_score <= 0.0:
        return None

    # Reason code reflects strongest primary match signal.
    if has_text_exact:
        reason_code = "fts_exact"
    elif has_tag_match:
        reason_code = "tag_match"
    elif has_project_token_match:
        reason_code = "project_match"
    elif has_text_prefix:
        reason_code = "fts_prefix"
    else:
        reason_code = "fts_exact"

    # BM25 bonus (SQLite bm25() returns negative values; smaller = better).
    bm25_bonus = 0.0
    if raw_bm25 is not None:
        r = max(0.0, -float(raw_bm25))
        bm25_bonus = 6.0 * (r / (1.0 + r))

    entry_proj_norm = normalize_text(entry.get("project", ""))
    current_project_bonus = 4.0 if (current_project_norm and entry_proj_norm == current_project_norm) else 0.0
    cat_bonus = _CATEGORY_BONUS.get(str(entry.get("category") or "knowledge"), 0.5)

    conf = entry.get("confidence")
    conf_bonus = (float(conf) * 2.0) if conf is not None else 1.0

    sort_ts = float(entry["updated_at"]) if entry.get("updated_at") is not None else float(entry.get("created_at") or 0.0)
    ref_now = float(now) if now is not None else time.time()
    age_hours = max(0.0, (ref_now - sort_ts) / 3600.0)
    if age_hours < 24:
        recency_bonus = 1.5
    elif age_hours < 168:
        recency_bonus = 1.0
    elif age_hours < 720:
        recency_bonus = 0.5
    else:
        recency_bonus = 0.0

    pinned_bonus = 3.0 if entry.get("pinned") else 0.0
    score = round(
        lexical_score + bm25_bonus + current_project_bonus + cat_bonus + conf_bonus + recency_bonus + pinned_bonus,
        4,
    )

    return {
        "entry": entry,
        "score": score,
        "matched_terms": matched_terms,
        "reason_code": reason_code,
        "_sort_ts": sort_ts,
        "_is_pinned": bool(entry.get("pinned")),
    }


def _evaluate_pinned(entry: dict[str, Any], now: float) -> dict[str, Any]:
    sort_ts = float(entry["updated_at"]) if entry.get("updated_at") is not None else float(entry.get("created_at") or 0.0)
    cat_bonus = _CATEGORY_BONUS.get(str(entry.get("category") or "knowledge"), 0.5)
    conf = entry.get("confidence")
    conf_bonus = (float(conf) * 2.0) if conf is not None else 1.0
    age_hours = max(0.0, (now - sort_ts) / 3600.0)
    recency_bonus = 1.5 if age_hours < 24 else (1.0 if age_hours < 168 else (0.5 if age_hours < 720 else 0.0))
    score = round(1.0 + cat_bonus + conf_bonus + recency_bonus, 4)
    return {
        "entry": entry,
        "score": score,
        "matched_terms": [],
        "reason_code": "pinned",
        "_sort_ts": sort_ts,
        "_is_pinned": True,
    }


def _build_trace_item(entry: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(entry.get("id") or ""),
        "text": str(entry.get("text") or ""),
        "category": str(entry.get("category") or "knowledge"),
        "project": str(entry.get("project") or ""),
        "tags": list(entry.get("tags") or []),
        "source": str(entry.get("source") or "migrated_legacy"),
        "confidence": entry.get("confidence"),
        "expires_at": entry.get("expires_at"),
        "supersedes_id": entry.get("supersedes_id"),
        "score": float(candidate["score"]),
        "matched_terms": list(candidate["matched_terms"]),
        "reason_code": str(candidate["reason_code"]),
    }


def score_memory_entry(
    entry: dict[str, Any],
    query_tokens: set[str] | list[str],
    current_project: str = "",
) -> float:
    """Compatibility helper returning 0.0 when there is no lexical/tag/project match."""
    ordered = list(query_tokens) if isinstance(query_tokens, list) else sorted(query_tokens)
    if not ordered:
        return 0.0
    ev = _evaluate_entry(entry, ordered, normalize_text(current_project))
    return float(ev["score"]) if ev is not None else 0.0


def select_relevant_memories_with_trace(
    root: Path,
    query: str,
    current_project: str = "",
    max_entries: int = 5,
    max_total_chars: int = 700,
    *,
    store: MemoryStore | None = None,
    now: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select active, unexpired relevant memories from SQLite FTS5 plus structured trace.

    No recent_fallback. Category/freshness/confidence alone never qualify an entry.
    Pinned entries may enter without a lexical match only when active, unexpired,
    empty project or matching current_project, capped at 2 pinned entries.
    """
    ts = float(now) if now is not None else time.time()
    mem_store = store if store is not None else MemoryStore(root)
    query_tokens = tokenize_ordered(query or "", drop_stopwords=True)
    current_project_norm = normalize_text(current_project or "")

    fts_query = build_safe_fts_query(query_tokens) if query_tokens else ""
    like_terms = _like_variants_for_tokens(query_tokens) if query_tokens else []

    matched_raw, pinned_raw, _used_fts = mem_store.query_context_candidates(
        fts_query,
        like_terms,
        current_project_norm=current_project_norm,
        now=ts,
        limit=80,
    )

    matched_scored: list[dict[str, Any]] = []
    seen_matched_ids: set[str] = set()
    if query_tokens:
        for entry, raw_bm25 in matched_raw:
            ev = _evaluate_entry(entry, query_tokens, current_project_norm, raw_bm25=raw_bm25, now=ts)
            if ev is not None:
                eid = str(entry.get("id") or "")
                seen_matched_ids.add(eid)
                matched_scored.append(ev)

    pinned_unmatched: list[dict[str, Any]] = []
    for entry in pinned_raw:
        eid = str(entry.get("id") or "")
        if eid in seen_matched_ids:
            continue
        pinned_unmatched.append(_evaluate_pinned(entry, ts))

    tie_key = lambda item: (-float(item["score"]), -float(item["_sort_ts"]), str(item["entry"].get("id") or ""))
    matched_scored.sort(key=tie_key)
    pinned_unmatched.sort(key=tie_key)

    # Combine deterministically: lexically matched entries first, then eligible unmatched pinned entries.
    ordered_candidates = matched_scored + pinned_unmatched

    selected: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    total_chars = 0
    pinned_count = 0
    cap_entries = max(0, int(max_entries))
    cap_chars = max(0, int(max_total_chars))

    for cand in ordered_candidates:
        if len(selected) >= cap_entries:
            break
        remaining = cap_chars - total_chars
        if remaining <= 0:
            break
        is_pinned = bool(cand["_is_pinned"])
        if cand["reason_code"] == "pinned" and pinned_count >= MAX_PINNED_IN_CONTEXT:
            continue
        entry = cand["entry"]
        text = str(entry.get("text") or "")
        if len(text) > remaining:
            if remaining <= 24:
                break
            clipped = dict(entry)
            clipped["text"] = text[: max(0, remaining - 24)].rstrip() + "\n[… wpis skrócony …]"
            selected.append(clipped)
            trace.append(_build_trace_item(clipped, cand))
            if is_pinned:
                pinned_count += 1
            total_chars = cap_chars
            break
        selected.append(entry)
        trace.append(_build_trace_item(entry, cand))
        if is_pinned:
            pinned_count += 1
        total_chars += len(text)

    return selected, trace


def select_relevant_memories(
    root: Path,
    query: str,
    current_project: str = "",
    max_entries: int = 5,
    max_total_chars: int = 700,
) -> list[dict[str, Any]]:
    """Wybiera najbardziej trafne aktywne i niewygasłe wpisy pamięci dla danego zapytania."""
    selected, _trace = select_relevant_memories_with_trace(
        root,
        query,
        current_project=current_project,
        max_entries=max_entries,
        max_total_chars=max_total_chars,
    )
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
        tags = f" #{' #'.join(entry.get('tags', []))}" if entry.get("tags") else ""
        text = str(entry.get("text", "")).strip()
        lines.append(f"{i}. [{label}{project}{tags}] {text}")
    lines.append("=== KONIEC KONTEKSTU PAMIĘCI ===")
    return "\n" + wrap_memory_context("\n".join(lines), origin="memory.sqlite3") + "\n"


__all__ = [
    "PL_TO_ASCII",
    "STOPWORDS",
    "normalize_text",
    "tokenize",
    "tokenize_ordered",
    "score_memory_entry",
    "select_relevant_memories",
    "select_relevant_memories_with_trace",
    "format_memory_context",
]