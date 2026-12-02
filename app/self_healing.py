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


@dataclass
class ToolErrorInfo:
    """Informacje o błędzie narzędzia do celów self-healing."""
    tool_name: str
    args: dict[str, Any]
    error_type: str
    error_message: str
    attempt: int = 1
    hint: str = ""


@dataclass
class SelfHealingState:
    """Stan self-healing w bieżącej turze rozmowy."""
    # Historia błędnych wywołań: klucz = hash(narzędzia + znormalizowanych argumentów)
    error_history: dict[str, ToolErrorInfo] = field(default_factory=dict)
    # Licznik prób naprawy dla konkretnego kroku (tool + args hash)
    retry_counts: dict[str, int] = field(default_factory=dict)
    error_sequence: list[str] = field(default_factory=list)
    MAX_RETRIES: int = 3


# ---------- Klasyfikacja błędów ----------

ERROR_PATTERNS = [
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
    (r"http.*[45]\d\d|status [45]\d\d|rate limit|429|500|502|503|504", 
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
    """Resetuje stan self-healing na początku nowej tury."""
    if hasattr(session, "_healing_state"):
        session._healing_state = SelfHealingState()


def record_tool_error(session: Any, tool_name: str, args: dict[str, Any], error_message: str) -> ToolErrorInfo:
    """Rejestruje błąd narzędzia i zwraca info z podpowiedzią."""
    state = get_healing_state(session)
    error_type, hint = classify_error(error_message)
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
    )
    state.error_history[key] = info
    state.error_sequence.append(key)
    if len(state.error_sequence) > 16:
        del state.error_sequence[:-16]
    return info


def is_loop_detected(session: Any, tool_name: str, args: dict[str, Any]) -> bool:
    """Sprawdza czy agent próbuje powtórzyć to samo błędne wywołanie."""
    state = get_healing_state(session)
    key = make_error_key(tool_name, args)
    if key in state.error_history:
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
    key = make_error_key(tool_name, args)
    count = state.retry_counts.get(key, 0)
    seq = state.error_sequence
    if len(seq) >= 3 and seq[-3] == seq[-1] and seq[-2] == key:
        return False, "Wykryto naprzemienną pętlę błędów A → B → A → B. Zmień strategię lub parametry zamiast powtarzać ten cykl."
    
    if count >= state.MAX_RETRIES:
        return False, f"Osiągnięto limit {state.MAX_RETRIES} prób dla tego wywołania. Zmień parametry, użyj innego narzędzia lub opisz problem użytkownikowi."
    return True, None


def format_retry_status(info: ToolErrorInfo) -> str:
    """Formatuje czytelny status prób dla UI."""
    return f"Próba {info.attempt}/{SelfHealingState().MAX_RETRIES} (błąd: {info.error_type}) – {info.hint}"


def build_healing_feedback(info: ToolErrorInfo, blocked: bool = False) -> str:
    """Buduje komunikat zwrotny dla agenta po błędzie narzędzia."""
    lines = [
        f"⚠️ Błąd narzędzia `{info.tool_name}` (próba {info.attempt}/{SelfHealingState().MAX_RETRIES}):",
        f"   Typ: {info.error_type}",
        f"   Treść: {info.error_message[:200]}",
        f"   💡 Podpowiedź: {info.hint}",
    ]
    if blocked:
        lines.append("   🛑 ZABLOKOWANO: Zbyt wiele powtórzeń – musisz zmienić podejście.")
    else:
        lines.append("   Spróbuj ponownie z poprawionymi parametrami.")
    return "\n".join(lines)