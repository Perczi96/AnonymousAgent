"""Per-turn tool routing to keep irrelevant tool schemas out of LLM prompts."""
from __future__ import annotations

import re
from typing import Any

CORE_TOOLS = {"terminate", "files", "shell", "python_execute"}


def _has(text: str, *patterns: str) -> bool:
    return any(re.search(pattern, text, re.I) for pattern in patterns)


def _negated(text: str, *terms: str) -> bool:
    for term in terms:
        if re.search(r"(?:nie\s+(?:używaj|korzystaj|otwieraj|wywołuj|uruchamiaj)|do\s+not\s+use|don't\s+use|without|bez)\b[^.!?\n]{0,60}\b" + term + r"\b", text, re.I):
            return True
    return False


def select_tool_params_for_turn(
    tool_params: list[dict[str, Any]],
    user_text: str,
    attachments: list[dict[str, Any]] | None = None,
    *,
    plan_active: bool = False,
    mcp_available: bool = False,
) -> list[dict[str, Any]]:
    """Return only relevant tool schemas; the full ToolCollection remains available for execution."""
    if not tool_params:
        return []
    text = str(user_text or "").lower()
    allowed = set(CORE_TOOLS)
    web_intent = _has(text, r"web_search", r"research", r"szukaj", r"wyszukaj", r"znajdź", r"znajdz", r"sprawdź", r"sprawdz", r"cennik", r"ceny", r"aktualn", r"najnowsz", r"źródła", r"zrodla", r"online", r"internet", r"search", r"look up", r"price", r"pricing", r"current", r"latest", r"compare", r"porównaj", r"porownaj")
    if web_intent:
        allowed.add("web_search")
    web_fetch_intent = _has(text, r"web_fetch", r"fetch page", r"open source", r"read source page", r"otwórz źródło", r"otworz zrodlo", r"przeczytaj stronę źródłową", r"przeczytaj strone zrodlowa", r"zweryfikuj źródło", r"zweryfikuj zrodlo")
    if web_fetch_intent and not _negated(text, r"web_fetch", r"fetch"):
        allowed.add("web_fetch")

    browser_intent = _has(text, r"browser", r"przeglądark", r"\btab\b", r"\bkart[ayę]\b", r"kliknij", r"zaloguj", r"formularz", r"wypełnij", r"wypelnij", r"navigate", r"click", r"open url", r"screenshot", r"inspect page")
    if browser_intent and not _negated(text, r"browser", r"przeglądark"):
        allowed.update(name for name in ("browser_eval_js", "browser_list_tabs", "browser_open_tab", "browser_navigate", "browser_read_page", "browser_click", "browser_click_xy", "browser_slide", "browser_upload_file", "browser_frames", "browser_console", "browser_type", "browser_fill_form", "browser_scroll", "browser_wait", "browser_screenshot", "browser_press_key", "browser_wait_for_text", "browser_go_back", "browser_select", "browser_close_tab"))

    plan_intent = _has(text, r"\bplan\b", r"plan first", r"najpierw plan", r"zaplanuj", r"planowanie", r"aktualizuj plan", r"status planu")
    if (plan_active or plan_intent) and not _negated(text, r"plan_update", r"plan"):
        allowed.add("plan_update")

    if _has(text, r"edytuj", r"popraw", r"napraw", r"zmień", r"zmien", r"aktualizuj", r"refactor", r"patch", r"edit existing", r"modify existing") and not _negated(text, r"edit", r"edytuj", r"zmieniaj"):
        allowed.add("file_edit")

    attachment_list = attachments or []
    has_document = any(
        str(a.get("kind") or "").lower() == "document"
        or str(a.get("mime") or "").lower().startswith(("application/pdf", "application/msword", "application/vnd.openxmlformats"))
        or str(a.get("name") or "").lower().endswith((".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods"))
        for a in attachment_list if isinstance(a, dict)
    )
    if has_document or _has(text, r"\bpdf\b", r"\bdocx?\b", r"\bxlsx?\b", r"\bpptx?\b", r"dokument"):
        allowed.add("document_read")

    if _has(text, r"pobran", r"ściągnij", r"sciagnij", r"download", r"save from url", r"download file") and not _negated(text, r"download", r"pobierz", r"ściągnij", r"sciagnij"):
        allowed.add("download_file")
    if _has(text, r"pamięć", r"pamiec", r"zapamiętaj", r"zapamietaj", r"przypomnij", r"zapomnij", r"\bmemory\b"):
        allowed.add("memory")
    if _has(text, r"schowk", r"clipboard", r"kopiuj do schowka", r"wklej ze schowka") and not _negated(text, r"clipboard", r"schowk"):
        allowed.add("clipboard")
    if _has(text, r"uruchom serwer", r"start server", r"background process", r"proces w tle", r"długotrwały proces", r"long.running process"):
        allowed.add("background_process")

    integration_intent = _has(text, r"\bmcp\b", r"connector", r"plugin", r"integracj", r"gmail", r"slack", r"notion", r"google drive", r"calendar", r"discord", r"trello", r"asana")
    if mcp_available and integration_intent:
        allowed.add("tools_manager")
    elif integration_intent:
        allowed.add("tools_manager")

    selected = []
    for item in tool_params:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "")
        if name in allowed:
            selected.append(item)
    # Fail open if a provider/tool adapter uses an unexpected schema shape.
    return selected if selected else tool_params
