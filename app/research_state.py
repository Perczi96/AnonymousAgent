"""Small deterministic research accounting helpers; no external dependencies."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def empty_research_state() -> dict[str, Any]:
    return {
        "version": 1,
        "phase_search_calls": 0,
        "phase_main_search_calls": 0,
        "phase_subagent_search_calls": 0,
        "phase_sources": [],
        "phase_main_sources": 0,
        "phase_subagent_sources": 0,
        "phase_minimum_met": False,
        "contradictions": [],
    }


def normalize_research_state(value: Any) -> dict[str, Any]:
    state = empty_research_state()
    if not isinstance(value, dict):
        return state
    try:
        total_searches = max(0, int(value.get("phase_search_calls", value.get("search_calls", 0)) or 0))
    except (TypeError, ValueError):
        total_searches = 0
    try:
        sub_searches = max(0, int(value.get("phase_subagent_search_calls", 0) or 0))
        if "phase_main_search_calls" in value:
            main_searches = max(0, int(value.get("phase_main_search_calls", 0) or 0))
        else:
            main_searches = max(0, total_searches - sub_searches)
    except (TypeError, ValueError):
        main_searches, sub_searches = total_searches, 0
    total_searches = max(total_searches, main_searches + sub_searches)
    state["phase_search_calls"] = total_searches
    state["phase_main_search_calls"] = main_searches
    state["phase_subagent_search_calls"] = sub_searches
    raw_sources = value.get("phase_sources", value.get("sources_opened", []))
    seen = set()
    for item in raw_sources if isinstance(raw_sources, list) else []:
        if isinstance(item, str):
            item = {"url": item}
        if not isinstance(item, dict):
            continue
        url = normalize_source_url(str(item.get("url") or item.get("key") or ""))
        if not url or url in seen:
            continue
        seen.add(url)
        origin = "subagents" if str(item.get("origin") or item.get("kind") or "").lower() in {"subagent", "subagents"} else "main"
        state["phase_sources"].append({
            "url": url,
            "date": str(item.get("date") or "unknown")[:40],
            "status": str(item.get("status") or "read")[:30],
            "origin": origin,
        })
    state["phase_main_sources"] = sum(1 for x in state["phase_sources"] if x["origin"] == "main")
    state["phase_subagent_sources"] = sum(1 for x in state["phase_sources"] if x["origin"] == "subagents")
    state["phase_minimum_met"] = bool(value.get("phase_minimum_met", value.get("minimum_met", False)))
    contradictions = value.get("contradictions", [])
    if isinstance(contradictions, list):
        state["contradictions"] = [str(x)[:500] for x in contradictions[:20] if str(x).strip()]
    return state


def normalize_source_url(value: str) -> str:
    raw = str(value or "").strip()
    if raw.lower().startswith("document:"):
        return "document:" + raw.split(":", 1)[1].replace("\\", "/").strip().lower()
    if not raw or raw.lower() in {"unknown", "about:blank"} or raw.lower().startswith(("chrome-error:", "about:neterror", "about:certerror")):
        return ""
    try:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
            return ""
        query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid", "ref", "source"}]
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/") or "/", urlencode(query), ""))
    except Exception:
        return ""


_POLISH_MONTHS = {
    "stycznia": 1, "styczeń": 1, "sty": 1, "lutego": 2, "luty": 2, "lut": 2,
    "marca": 3, "marzec": 3, "mar": 3, "kwietnia": 4, "kwiecień": 4, "kwi": 4,
    "maja": 5, "maj": 5, "czerwca": 6, "czerwiec": 6, "cze": 6,
    "lipca": 7, "lipiec": 7, "lip": 7, "sierpnia": 8, "sierpień": 8, "sie": 8,
    "września": 9, "wrzesień": 9, "wrz": 9, "października": 10, "październik": 10, "paź": 10,
    "listopada": 11, "listopad": 11, "lis": 11, "grudnia": 12, "grudzień": 12, "gru": 12,
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sep": 9, "sept": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}


def extract_published_date(text: str) -> str:
    from datetime import date, timedelta
    latest_acceptable = date.today() + timedelta(days=1)
    value = str(text or "")[:12000]
    # Explicit publication/update labels in the upper part of the document win.
    labelled = re.search(
        r"(?is)(?:datePublished|article:published_time|published(?:_at)?|pubDate|"
        r"data publikacji|opublikowano|aktualizacja|zaktualizowano|data aktualizacji)"
        r"\s*[=:]?\s*['\"]?([^\n|<]{4,60})",
        value[:5000],
    )
    search_areas = ([labelled.group(1)] if labelled else []) + [value[:8000]]
    patterns = (
        (r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", "ymd"),
        (r"\b(\d{1,2})[-./](\d{1,2})[-./](20\d{2})\b", "dmy"),
        (r"(?i)\b(\d{1,2})\s+([a-ząćęłńóśźż]+)\s+(20\d{2})\b", "day_month"),
        (r"(?i)\b([a-z]+)\s+(\d{1,2}),?\s+(20\d{2})\b", "month_day"),
    )
    for area in search_areas:
        for pattern, kind in patterns:
            for match in re.finditer(pattern, area):
                try:
                    if kind == "ymd":
                        y, mo, d = map(int, match.groups())
                    elif kind == "dmy":
                        d, mo, y = map(int, match.groups())
                    elif kind == "day_month":
                        d, month, y = match.groups()
                        d, y = int(d), int(y)
                        mo = _POLISH_MONTHS.get(month.casefold(), 0)
                    else:
                        month, d, y = match.groups()
                        d, y = int(d), int(y)
                        mo = _POLISH_MONTHS.get(month.casefold(), 0)
                    if 1 <= mo <= 12:
                        candidate = date(y, mo, d)
                        # Dates of future events in article bodies are not publication dates.
                        if candidate <= latest_acceptable:
                            return candidate.isoformat()
                except (TypeError, ValueError):
                    continue
    return "unknown"


_CHROME_ERROR_MARKERS = (
    "this site can't be reached", "this site can’t be reached", "webpage is not available",
    "the webpage might be temporarily down", "net::err_", "err_name_not_resolved",
    "err_connection_refused", "err_connection_timed_out", "err_ssl_protocol_error",
    "dns_probe_finished", "connection was reset",
)


_ANTIBOT_MARKERS = (
    "pardon our interruption", "made us think you were a bot", "just a moment",
    "checking your browser", "attention required", "cf-browser-verification",
    "cf_chl_", "challenge-platform", "verify you are human", "unusual traffic",
    "request blocked", "your request has been blocked", "robot check", "robot verification",
    "bot detection", "security check", "verify you are not a robot", "access to this page has been denied",
)


def classify_content_read(url: str, raw: str) -> dict[str, Any]:
    text = str(raw or "")
    source_url = str(url or "").strip()
    first_line = ""
    if text.startswith("CONTENT READ:") or text.startswith("CONTENT BLOCKED / EMPTY:"):
        first_line, _, text = text.partition("\n")
        if not source_url:
            m = re.search(r"https?://\S+", first_line)
            source_url = m.group(0).rstrip("|") if m else ""
    lines = []
    for line in text.splitlines():
        if re.match(r"(?i)^\s*(?:URL|Content-Type|Content Type|HTTP status):", line):
            if line.lower().startswith("url:") and not source_url:
                source_url = line.split(":", 1)[1].strip()
            continue
        lines.append(line)
    body = "\n".join(lines).strip()
    low = body.casefold()
    # browser_read_page wraps the page text in CDP/BiDi metadata. Count only the
    # section explicitly labelled as page text; title, URL, page_rev, scroll,
    # popup diagnostics and interactive controls are not source content.
    page_text = None
    body_lines = body.splitlines()
    for index, line in enumerate(body_lines):
        match = re.match(r"(?i)^\s*tekst strony\s*:\s*(.*)$", line)
        if not match:
            continue
        captured = [match.group(1)] if match.group(1).strip() else []
        for following in body_lines[index + 1:]:
            if re.match(
                r"(?i)^\s*(?:elementy interaktywne\s*:|struktura strony\s*:|landmarki\s*:|"
                r"formularze\s*:|\[FORM / INPUTS\]|\[BUTTONS / ACTIONS\]|\[LINKS\]|"
                r"\[OTHER INTERACTIVE\]|⚠️\s*Wykryto)",
                following,
            ):
                break
            captured.append(following)
        page_text = "\n".join(captured).strip()
        break
    if page_text is not None:
        placeholders = {"(pusty)", "(brak tekstu)", "(pusty tekst)", "(empty)", "(no text)"}
        if page_text.casefold() in placeholders:
            page_text = ""
        chars = len(page_text)
    else:
        chars = len(body)
    url_low = source_url.casefold()
    if url_low.startswith(("chrome-error://", "about:neterror", "about:certerror", "about:blank")) or any(marker in low for marker in _CHROME_ERROR_MARKERS):
        reason = "error"
    elif any(marker in low for marker in _ANTIBOT_MARKERS) or ("access denied" in low and chars < 600) or ("cloudflare" in low and chars < 600 and "challenge" in low):
        reason = "antibot"
    elif chars < 120 or "dom snapshot niedostępny" in low:
        reason = "empty"
    else:
        reason = ""
    return {"url": source_url, "body": body, "chars": chars, "reason": reason, "date": extract_published_date(body)}


def content_read_output(url: str, raw: str) -> str:
    info = classify_content_read(url, raw)
    safe_url = info["url"] or "unknown"
    if info["reason"]:
        return f"CONTENT BLOCKED / EMPTY: {safe_url} | reason: {info['reason']} | chars: {info['chars']}\n{info['body']}"
    raw_text = str(raw or "")
    first_line = raw_text.splitlines()[0] if raw_text.startswith("CONTENT READ:") else ""
    truncated_match = re.search(r"(?i)truncated:\s*(tak|nie|yes|no)", first_line)
    truncated = "tak" if truncated_match and truncated_match.group(1).lower() in {"tak", "yes"} else "nie"
    if not first_line:
        truncated = "tak" if any(x in raw_text.lower() for x in ("truncated", "ucięto")) else "nie"
    body = info["body"] if first_line else raw_text
    from app.provenance import wrap_web_content
    body = wrap_web_content(body, origin=safe_url)
    return f"CONTENT READ: {safe_url} | date: {info['date']} | chars: {info['chars']} | truncated: {truncated}\n{body}"


def skill_research_requirements(active_skills: list[dict[str, Any]] | None) -> dict[str, int]:
    search_calls = sources_opened = 0
    for skill in active_skills or []:
        if not isinstance(skill, dict):
            continue
        try:
            search_calls = max(search_calls, max(0, int(skill.get("min_search_calls", 0) or 0)))
            sources_opened = max(sources_opened, max(0, int(skill.get("min_sources_opened", 0) or 0)))
        except (TypeError, ValueError):
            continue
    return {"min_search_calls": search_calls, "min_sources_opened": sources_opened}


def evaluate_research_gate(state: Any, active_skills: list[dict[str, Any]] | None, user_instruction: str = "") -> dict[str, Any]:
    normalized = normalize_research_state(state)
    required = skill_research_requirements(active_skills)
    searches = normalized["phase_search_calls"]
    sources = len(normalized["phase_sources"])
    instruction = str(user_instruction or "").casefold()
    if re.search(
        r"\b(?:bez researchu|nie szukaj|bez wyszukiwania|bez nowych wyszukiwań|"
        r"bez robienia nowych wyszukiwań|bez nowych odczytów|tylko na podstawie tych materiałów|"
        r"tylko z pamięci|without research|do not search|without new searches)\b",
        instruction,
    ):
        return {"required": False, "met": True, "overridden": True, "searches": searches, "sources": sources, **required}
    lower = re.search(r"\b(?:wystarczą|wystarczy|wystarcza)\s+(\d{1,2})\s+źródł", instruction)
    if lower:
        required["min_sources_opened"] = min(required["min_sources_opened"], max(0, int(lower.group(1))))
    active = required["min_search_calls"] > 0 or required["min_sources_opened"] > 0
    met = (searches >= required["min_search_calls"] and sources >= required["min_sources_opened"])
    if normalized["phase_minimum_met"] and not lower:
        met = True
    return {"required": active, "met": met, "overridden": bool(lower), "searches": searches, "sources": sources, **required}
