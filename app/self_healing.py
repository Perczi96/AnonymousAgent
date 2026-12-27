"""Self-Healing narzędzi i detektor pętli (ETAP 2).

Lekki moduł do klasyfikacji błędów narzędzi, generowania podpowiedzi naprawczych
i wykrywania zapętleń (max 3 próby na ten sam krok).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit


@dataclass
class ToolErrorInfo:
    """Informacje o błędzie narzędzia do celów self-healing."""
    tool_name: str
    args: dict[str, Any]
    error_type: str
    error_message: str
    attempt: int = 1
    hint: str = ""
    retryable: bool = True


@dataclass
class SelfHealingState:
    """Stan self-healing w bieżącej turze rozmowy."""
    # Historia błędnych wywołań: klucz = hash(narzędzia + znormalizowanych argumentów)
    error_history: dict[str, ToolErrorInfo] = field(default_factory=dict)
    # Licznik prób naprawy dla konkretnego kroku (tool + args hash)
    retry_counts: dict[str, int] = field(default_factory=dict)
    error_sequence: list[str] = field(default_factory=list)
    # Macro-loop guard counters live for one user turn, independent of retry resets.
    current_page_key: str = ""
    current_page_label: str = ""
    navigation_counts: dict[str, int] = field(default_factory=dict)
    recurring_error_counts: dict[str, int] = field(default_factory=dict)
    macro_warnings: set[str] = field(default_factory=set)
    macro_stopped: set[str] = field(default_factory=set)
    # web_fetch authorization failures are session-scoped, URL/domain-scoped.
    web_fetch_blocked_urls: set[str] = field(default_factory=set)
    web_fetch_auth_urls_by_host: dict[str, set[str]] = field(default_factory=dict)
    web_fetch_blocked_hosts: set[str] = field(default_factory=set)
    MAX_RETRIES: int = 3


# ---------- Klasyfikacja błędów ----------

ERROR_PATTERNS = [
    (r"nieobsługiwany typ\s*:\s*[^\s,;]+",
     "unsupported_file_type",
     "Typ pliku nie jest obsługiwany przez document_read. Dla zwykłych plików tekstowych (.txt, .md, .log) i plików kodu użyj files(action=\"read\"). Nie ponawiaj document_read dla tego samego pliku."),
    (r"browser_session_secret_blocked",
     "browser_session_secret_blocked",
     "Odczyt magazynów sesji jest trwale zablokowany. Nie próbuj obchodzić zabezpieczenia ani pobierać cookies/tokenów; poproś użytkownika o «Przejmij kontrolę»."),
    (r"site_filter_blocked",
     "site_filter_blocked",
     "Domena jest zablokowana przez filtr stron użytkownika (site_filter). Nie ponawiaj próby dla tej domeny; wybierz inne dozwolone źródło lub poproś użytkownika o zmianę listy w Ustawieniach."),
    (r"(?:http(?:\s+error)?\s*|status(?:_code)?\s*)[:=]?\s*(?:404|410)\b|\b(?:404|410)\s+(?:not found|gone)\b",
     "http_not_found",
     "Zasób nie istnieje (HTTP 404/410). Nie powtarzaj tego samego adresu ani nie zmieniaj modelu — sprawdź inny URL lub zapytaj użytkownika."),
    (r"(?:http(?:\s+error)?\s*|status(?:_code)?\s*)[:=]?\s*(?:401|403)\b|\b(?:401|403)\s+(?:unauthorized|forbidden)\b",
     "http_auth_required",
     "Brak dostępu lub wymagane logowanie (HTTP 401/403). Nie próbuj wyciągać ciasteczek/tokenów — poproś użytkownika o zalogowanie przez «Przejmij kontrolę» albo podanie danych."),
    (r"not_select(?::[a-z0-9_-]+)?",
     "wrong_element_type",
     "Element nie jest listą <select> — użyj browser_fill_form, browser_type lub browser_click."),
    (r"nie ma karty roboczej o numerze\s+\d+",
     "invalid_tab_index",
     "Wywołaj browser_list_tabs, aby pobrać aktualne numery otwartych kart."),
    (r"stale_element_id|stale element id|stale element|element_id=.*(?:nie istnieje|zniknął)|element.*zmienił się od ostatniego browser_read_page",
     "stale_element",
     "Nie powtarzaj starego ID. browser_read_page(mode=\"ax\") zwraca identyfikatory eN — przekaż dokładnie ten identyfikator do browser_click/browser_type; można też użyć jednoznacznego label/name/selector."),
    (r"(?:files.*)?content.*(?:is required|required|missing)|(?:bad arguments|invalid arguments).*(?:files|content)|tool.?call.*(?:truncated|incomplete)",
     "truncated_tool_call",
     "Zapis całego pliku w jednym wywołaniu został ucięty/odrzucony z powodu rozmiaru — natychmiast podziel plik na mniejsze części (~100–150 linii): zapisz początek przez files(action='write') i kolejne części przez files(action='append')."),
    (r"search_backends_unavailable|all non-wikipedia backends are temporarily unavailable|web_search:.*(?:backends?.*unavailable|sources?.*unavailable|temporarily unavailable)",
     "search_backends_unavailable",
     "Nie ponawiaj web_search. Otwórz wyniki przez browser_open_tab, odczytaj je browser_read_page(mode=\"ax\"); jeśli znasz URL źródła, użyj web_fetch."),
    (r"brak (?:wl-copy|xclip|xsel|wl-paste)|command not found|executable not found|no such file or directory.*(?:xclip|xsel|wl-copy|wl-paste)|not installed",
     "missing_dependency",
     "Wymagana zależność systemowa nie jest dostępna. Nie ponawiaj tego narzędzia; użyj innej metody."),
    # (regex wzorca w komunikacie błędu, typ błędu, podpowiedź)
    (r"file not found|no such file|nie znaleziono pliku|path does not exist",
     "file_not_found",
     "Sprawdź ścieżkę pliku – użyj files(action=\"list\") aby zobaczyć dostępne pliki."),
    (r"permission denied|access denied|brak uprawnień|read-only",
     "permission_denied",
     "Brak uprawnień do pliku/katalogu – sprawdź tryb dostępu (workspace/full) lub wybierz inną ścieżkę."),
    (r"invalid argument|bad request|nieprawidłowy argument|zły format|validation failed",
     "invalid_arguments",
     "Nieprawidłowe argumenty wywołania – sprawdź schemat parametrów narzędzia i popraw wartości."),
    (r"selector.*not found|element.*not found|no such element|element nie znaleziony|nie znaleziono elementu",
     "selector_or_element_missing",
     "Element nie znaleziony na stronie – użyj browser_read_page / browser_frames aby znaleźć poprawny selektor/element_id, albo spróbuj browser_click_xy."),
    (r"timeout|timed out|przekroczono czas|czas minął",
     "timeout",
     "Przekroczono limit czasu – spróbuj zwiększyć timeout, użyj browser_wait(selector=...) lub podziel operację na mniejsze kroki."),
    (r"command.*exit.*[1-9]|non-zero exit|exit code [1-9]|proces.*zakończony.*błąd",
     "command_exit_nonzero",
     "Komenda zwróciła kod błędu – sprawdź stdout/stderr w wyniku, popraw skrypt lub parametry."),
    (r"module not found|no module named|import error|nie znaleziono modułu|import.*failed",
     "module_not_found",
     "Brakuje modułu Pythona – sprawdź tools_manager lub zainstaluj zależność (pip install)."),
    (r"cdp.*disconnect|websocket.*closed|connection.*lost|connection.*reset|target.*closed|browser.*crashed",
     "cdp_disconnected",
     "Połączenie CDP zerwane – spróbuj reconnect (BrowserCDPManager.ensure_browser_cdp) lub otwórz nową kartę."),
    (r"http.*(?:429|5\d\d)|status (?:429|5\d\d)|rate limit|429|500|502|503|504",
     "http_error",
     "Błąd HTTP – spróbuj ponownie (rate limit/5xx) lub zmień provider/model (fallback)."),
    (r"json.*decode|invalid json|parse error|nieprawidłowy json",
     "json_parse_error",
     "Błąd parsowania JSON – sprawdź format danych wejściowych/wyjściowych."),
]

DEFAULT_HINT = "Wystąpił błąd – spróbuj zmienić parametry, użyć innego narzędzia lub opisać problem użytkownikowi."


def classify_error(error_message: str) -> tuple[str, str]:
    """Klasyfikuje błąd deterministycznie na podstawie komunikatu.

    Returns:
        (error_type, hint)
    """
    msg = error_message.lower()
    for pattern, error_type, hint in ERROR_PATTERNS:
        if re.search(pattern, msg, re.IGNORECASE):
            return error_type, hint
    return "unknown_error", DEFAULT_HINT


def _macro_page(url: str) -> tuple[str, str]:
    raw = str(url or "").strip()
    if not raw:
        return "", ""
    try:
        parsed = urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
        safe_label = (host + path)[:180] or "unknown-page"
        # Hash the normalized page origin/path only; never retain query values or credentials.
        normalized = f"{parsed.scheme.lower()}://{host}{path}"
    except Exception:
        safe_label = "unknown-page"
        normalized = raw
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()[:20], safe_label


def record_macro_activity(session: Any, tool_name: str, args: dict[str, Any],
                          succeeded: bool, error_message: str = "") -> str | None:
    """Track repeated same-page navigation/errors for the current user turn.

    Returns a warning at 4 repeats and a stop instruction at 6. Only the URL hash
    is retained, never its query string or credentials.
    """
    state = get_healing_state(session)
    args = args if isinstance(args, dict) else {}
    raw_url = str(args.get("url") or args.get("uri") or "").strip()
    if tool_name == "browser_read_page" and succeeded:
        match = re.search(r"(?im)^URL:\s*(https?://[^\s]+)", str(getattr(session, "_macro_last_tool_output", "") or ""))
        if match:
            raw_url = match.group(1)
    if raw_url:
        page_key, page_label = _macro_page(raw_url)
        if page_key:
            state.current_page_key, state.current_page_label = page_key, page_label
    if tool_name == "browser_navigate" and raw_url:
        key, label = _macro_page(raw_url)
        count = state.navigation_counts.get(key, 0) + 1
        state.navigation_counts[key] = count
        token = "nav:" + key
        if count >= 6:
            state.macro_stopped.add(token)
            return (f"🛑 STRAŻNIK MAKRO-PĘTLI: {count} powrotów do {label}. Zatrzymuję dalsze wywołania. "
                    "Przestań nawigować pod ten sam adres i poproś użytkownika o wskazanie właściwego widoku lub kliknięcie «Przejmij kontrolę».")
        if count >= 4 and token not in state.macro_warnings:
            state.macro_warnings.add(token)
            return (f"⚠️ STRAŻNIK BRAKU POSTĘPU: {count} nawigacje do tego samego URL ({label}). "
                    "Nie wracaj ponownie pod ten adres; sprawdź inny widok albo poproś użytkownika o wskazanie właściwego miejsca / «Przejmij kontrolę».")
    if not succeeded:
        error_type, _ = classify_error(error_message)
        if error_type in {"stale_element", "http_not_found", "http_auth_required"}:
            page_key = state.current_page_key
            if raw_url:
                page_key, page_label = _macro_page(raw_url)
                state.current_page_key, state.current_page_label = page_key, page_label
            if page_key:
                token = error_type + ":" + page_key
                count = state.recurring_error_counts.get(token, 0) + 1
                state.recurring_error_counts[token] = count
                label = state.current_page_label or "bieżącej stronie"
                if count >= 6:
                    state.macro_stopped.add(token)
                    return (f"🛑 STRAŻNIK MAKRO-PĘTLI: {count} powtarzające się błędy {error_type} na {label}. "
                            "Zatrzymuję dalsze wywołania. Przestań ponawiać ten krok i poproś użytkownika o wskazanie właściwego widoku / «Przejmij kontrolę».")
                if count >= 4 and token not in state.macro_warnings:
                    state.macro_warnings.add(token)
                    return (f"⚠️ STRAŻNIK BRAKU POSTĘPU: {count} błędy {error_type} na {label}. "
                            "Nie ponawiaj tego samego kroku; zmień widok lub poproś użytkownika o pomoc.")
    return None


def normalize_args_for_hash(args: dict[str, Any]) -> str:
    """Normalizuje argumenty do porównywania (usuwa pola zmienne jak timestampy)."""
    # Usuń pola, które mogą się zmieniać przy identycznym logicznym wywołaniu
    filtered = {k: v for k, v in args.items() if k not in ("_timestamp", "_request_id", "timeout")}
    return json.dumps(filtered, sort_keys=True, ensure_ascii=False)


def make_error_key(tool_name: str, args: dict[str, Any]) -> str:
    """Tworzy klucz do śledzenia błędów (tool + znormalizowane args)."""
    normalized = normalize_args_for_hash(args)
    return hashlib.sha256(f"{tool_name}:{normalized}".encode()).hexdigest()[:16]


# ---------- Self-Healing State Management ----------

def get_healing_state(session: Any) -> SelfHealingState:
    """Pobiera lub tworzy stan self-healing dla sesji."""
    if not hasattr(session, "_healing_state"):
        session._healing_state = SelfHealingState()
    return session._healing_state


def reset_healing_state(session: Any) -> None:
    """Reset turn-local loop counters but preserve per-session web_fetch 401/403 blocks."""
    previous = getattr(session, "_healing_state", None)
    fresh = SelfHealingState()
    if isinstance(previous, SelfHealingState):
        fresh.web_fetch_blocked_urls = set(previous.web_fetch_blocked_urls)
        fresh.web_fetch_auth_urls_by_host = {host: set(urls) for host, urls in previous.web_fetch_auth_urls_by_host.items()}
        fresh.web_fetch_blocked_hosts = set(previous.web_fetch_blocked_hosts)
    session._healing_state = fresh


def reset_stale_element_errors(session: Any) -> None:
    """Clear stale-ID blocks only after a successful fresh browser snapshot/navigation."""
    state = get_healing_state(session)
    stale_keys = {key for key, info in state.error_history.items() if info.error_type == "stale_element"}
    if not stale_keys:
        return
    for key in stale_keys:
        state.error_history.pop(key, None)
        state.retry_counts.pop(key, None)
    state.error_sequence[:] = [key for key in state.error_sequence if key not in stale_keys]


def normalize_web_fetch_url(value: str) -> str:
    """Normalize a public HTTP URL for exact per-session web_fetch blocking."""
    try:
        parsed = urlsplit(str(value or "").strip())
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        if scheme not in {"http", "https"} or not host:
            return ""
        port = parsed.port
        if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            host = f"{host}:{port}"
        path = parsed.path or "/"
        return urlunsplit((scheme, host, path, parsed.query, ""))
    except Exception:
        return ""


def record_web_fetch_auth_failure(session: Any, url: str, status: int) -> None:
    if int(status or 0) not in {401, 403}:
        return
    normalized = normalize_web_fetch_url(url)
    if not normalized:
        return
    state = get_healing_state(session)
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").lower()
    if not host:
        return
    url_key = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
    state.web_fetch_blocked_urls.add(url_key)
    urls = state.web_fetch_auth_urls_by_host.setdefault(host, set())
    urls.add(url_key)
    if len(urls) >= 3:
        state.web_fetch_blocked_hosts.add(host)


def web_fetch_block_reason(session: Any, url: str) -> str | None:
    normalized = normalize_web_fetch_url(url)
    if not normalized:
        return None
    state = get_healing_state(session)
    host = (urlsplit(normalized).hostname or "").lower()
    if host in state.web_fetch_blocked_hosts:
        return (f"Domena {host} odrzuciła web_fetch (401/403) na co najmniej 3 różnych URL-ach. "
                "Nie ponawiaj web_fetch dla tej domeny; użyj browser_open_tab + browser_read_page albo innego źródła.")
    url_key = hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()
    if url_key in state.web_fetch_blocked_urls:
        return ("Ten dokładny URL zwrócił HTTP 401/403. Nie ponawiaj tego adresu; "
                "użyj browser_open_tab + browser_read_page albo innego źródła.")
    return None


def record_tool_error(session: Any, tool_name: str, args: dict[str, Any], error_message: str) -> ToolErrorInfo:
    """Rejestruje błąd narzędzia i zwraca info z podpowiedzią."""
    state = get_healing_state(session)
    error_type, hint = classify_error(error_message)
    if tool_name == "web_fetch" and error_type == "http_auth_required":
        status_match = re.search(r"\b(401|403)\b", str(error_message or ""))
        if status_match:
            status = int(status_match.group(1))
            record_web_fetch_auth_failure(session, str((args or {}).get("url") or ""), status)
            if status == 403:
                hint = ("Serwer odrzucił web_fetch (HTTP 403 / WAF). Użyj przeglądarki "
                        "browser_open_tab + browser_read_page albo innego źródła; o «Przejmij kontrolę» "
                        "proś tylko, jeśli strona faktycznie wymaga logowania użytkownika.")
    key = make_error_key(tool_name, args)

    # Zwiększ licznik prób
    state.retry_counts[key] = state.retry_counts.get(key, 0) + 1
    attempt = state.retry_counts[key]

    info = ToolErrorInfo(
        tool_name=tool_name,
        args=args,
        error_type=error_type,
        error_message=error_message,
        attempt=attempt,
        hint=hint,
        retryable=error_type not in ("missing_dependency", "search_backends_unavailable", "stale_element", "truncated_tool_call", "wrong_element_type", "invalid_tab_index", "browser_session_secret_blocked", "site_filter_blocked", "http_not_found", "http_auth_required", "unsupported_file_type"),
    )
    state.error_history[key] = info
    state.error_sequence.append(key)
    if len(state.error_sequence) > 16:
        del state.error_sequence[:-16]
    return info


def is_loop_detected(session: Any, tool_name: str, args: dict[str, Any]) -> bool:
    """Sprawdza czy agent próbuje powtórzyć to samo błędne wywołanie."""
    state = get_healing_state(session)
    if tool_name == "web_fetch" and web_fetch_block_reason(session, str((args or {}).get("url") or "")):
        return True
    key = make_error_key(tool_name, args)
    stale_id = args.get("element_id") if tool_name.startswith("browser_") else None
    if key in state.error_history or (stale_id is not None and any(
        info.error_type == "stale_element" and info.args.get("element_id") == stale_id
        for info in state.error_history.values()
    )) or any(
        info.tool_name == tool_name and info.error_type in ("missing_dependency", "search_backends_unavailable", "browser_session_secret_blocked", "http_not_found", "http_auth_required")
        and not (tool_name == "web_fetch" and info.error_type in {"http_not_found", "http_auth_required"})
        for info in state.error_history.values()
    ):
        return True
    seq = state.error_sequence
    # Detect failed alternating cycles A → B → A → B across model turns.
    if len(seq) >= 3 and seq[-3] == seq[-1] and seq[-2] == key:
        a = state.error_history.get(seq[-1])
        b = state.error_history.get(key)
        return bool(a and b)
    return False


def get_retry_count(session: Any, tool_name: str, args: dict[str, Any]) -> int:
    """Zwraca liczbę prób dla danego wywołania."""
    state = get_healing_state(session)
    key = make_error_key(tool_name, args)
    return state.retry_counts.get(key, 0)


def should_allow_retry(session: Any, tool_name: str, args: dict[str, Any]) -> tuple[bool, str | None]:
    """Sprawdza czy pozwolić na ponowną próbę (max 3).

    Returns:
        (allow, reason_if_blocked)
    """
    state = get_healing_state(session)
    if tool_name == "web_fetch":
        block_reason = web_fetch_block_reason(session, str((args or {}).get("url") or ""))
        if block_reason:
            return False, block_reason
    key = make_error_key(tool_name, args)
    count = state.retry_counts.get(key, 0)
    previous = state.error_history.get(key)
    if previous and not previous.retryable:
        return False, previous.hint
    stale_id = args.get("element_id") if tool_name.startswith("browser_") else None
    stale_previous = next((info for info in state.error_history.values()
                           if stale_id is not None and info.error_type == "stale_element"
                           and info.args.get("element_id") == stale_id), None)
    if stale_previous:
        return False, stale_previous.hint
    permanent = next((info for info in state.error_history.values()
                      if info.tool_name == tool_name and info.error_type in ("missing_dependency", "search_backends_unavailable", "browser_session_secret_blocked", "http_not_found", "http_auth_required")
                      and not (tool_name == "web_fetch" and info.error_type in {"http_not_found", "http_auth_required"})), None)
    if permanent:
        return False, permanent.hint
    if (previous and previous.error_type == "missing_dependency") or any(info.tool_name == tool_name and info.error_type == "missing_dependency" for info in state.error_history.values()):
        return False, "Brak wymaganej zależności środowiskowej. Nie ponawiaj; wybierz inne narzędzie lub metodę."
    seq = state.error_sequence
    if len(seq) >= 3 and seq[-3] == seq[-1] and seq[-2] == key:
        return False, "Wykryto naprzemienną pętlę błędów A → B → A → B. Zmień strategię lub parametry zamiast powtarzać ten cykl."

    if count >= state.MAX_RETRIES:
        return False, f"Osiągnięto limit {state.MAX_RETRIES} prób dla tego wywołania. Zmień parametry, użyj innego narzędzia lub opisz problem użytkownikowi."
    return True, None


def format_retry_status(info: ToolErrorInfo) -> str:
    """Formatuje czytelny status prób dla UI."""
    if not info.retryable:
        return f"Błąd trwały (bez ponawiania): {info.hint}"
    return f"Próba {info.attempt}/{SelfHealingState().MAX_RETRIES} (błąd: {info.error_type}) – {info.hint}"


def build_healing_feedback(info: ToolErrorInfo, blocked: bool = False) -> str:
    """Buduje komunikat zwrotny dla agenta po błędzie narzędzia."""
    attempt_label = f"próba {info.attempt}/{SelfHealingState().MAX_RETRIES}" if info.retryable else "błąd trwały — bez ponawiania"
    lines = [
        f"⚠️ Błąd narzędzia `{info.tool_name}` ({attempt_label}):",
        f"   Typ: {info.error_type}",
        f"   Treść: {info.error_message[:200]}",
        f"   💡 Podpowiedź: {info.hint}",
    ]
    if info.error_type == "browser_session_secret_blocked":
        lines.append("   🛑 BLOKADA OPSEC: nie próbuj odczytywać ani wyciągać cookies, localStorage lub tokenów inną metodą. Poproś użytkownika o «Przejmij kontrolę».")
    elif info.error_type == "site_filter_blocked":
        lines.append("   🛑 FILTR STRON (site_filter): ta domena jest zablokowana przez ustawienia użytkownika. Nie ponawiaj próby dla tego adresu — użyj innego dozwolonego źródła.")
    elif info.error_type == "http_not_found":
        lines.append("   🛑 BŁĄD TRWAŁY DLA TEGO URL: nie ponawiaj tego adresu ani nie zmieniaj modelu. Znajdź inny URL lub zapytaj użytkownika.")
    elif info.error_type == "http_auth_required" and info.tool_name == "web_fetch" and re.search(r"\b403\b", info.error_message):
        lines.append("   🛑 Serwer odrzucił web_fetch (HTTP 403 / WAF). Użyj browser_open_tab + browser_read_page albo innego źródła; o «Przejmij kontrolę» proś tylko, jeśli strona faktycznie wymaga logowania użytkownika.")
    elif info.error_type == "http_auth_required":
        lines.append("   🛑 BŁĄD TRWAŁY DLA TEGO ZASOBU: nie pobieraj cookies/tokenów. Poproś użytkownika o zalogowanie przez «Przejmij kontrolę».")
    elif info.error_type == "missing_dependency":
        lines.append("   🛑 BŁĄD TRWAŁY: zależność nie istnieje w tym środowisku. Nie ponawiaj tego wywołania; użyj innej metody.")
    elif info.error_type == "search_backends_unavailable":
        lines.append("   🛑 BŁĄD TRWAŁY DLA TEGO KROKU: nie ponawiaj web_search ani nie zmieniaj jego parametrów. Przejdź do browser_open_tab + browser_read_page(mode=\"ax\") albo web_fetch dla znanego URL.")
    elif info.error_type == "stale_element":
        lines.append("   🛑 NIE PONAWIAJ TEGO ID: odczytaj świeży browser_read_page(mode=\"ax\") i użyj nowego element_id albo lokalizatora label/name/selector lub browser_fill_form.")
    elif info.error_type == "wrong_element_type":
        lines.append("   🛑 Nie ponawiaj browser_select na tym elemencie. Użyj browser_fill_form, browser_type lub browser_click.")
    elif info.error_type == "invalid_tab_index":
        lines.append("   🛑 Nie ponawiaj z tym numerem karty. Wywołaj browser_list_tabs i wybierz aktualny indeks.")
    elif info.error_type == "truncated_tool_call":
        lines.append("   🛑 NIE PONAWIAJ NIEPEŁNEGO WRITE: podziel plik na write + append po około 100–150 linii.")
    elif blocked:
        lines.append("   🛑 ZABLOKOWANO: Zbyt wiele powtórzeń – musisz zmienić podejście.")
    elif info.retryable:
        lines.append("   Spróbuj ponownie z poprawionymi parametrami.")
    return "\n".join(lines)