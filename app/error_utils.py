"""Secret-safe provider and task error formatting."""
from __future__ import annotations
import re

from app.redaction import redact_text


def sanitize_error(value: object, limit: int = 1000) -> str:
    return redact_text(value, limit=limit, mask="[SECRET MASKED]")

def _provider_body_excerpt(exc: BaseException, limit: int = 320) -> str:
    """Extract a short upstream diagnostic from an SDK exception without exposing secrets."""
    body = getattr(exc, "body", None)
    raw = ""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            raw = str(error.get("detail") or error.get("message") or "")
        elif isinstance(error, str):
            raw = error
        raw = raw or str(body.get("detail") or body.get("message") or "")
        if not raw:
            import json
            raw = json.dumps(body, ensure_ascii=False, default=str)
    elif isinstance(body, str):
        raw = body
    response = getattr(exc, "response", None)
    if not raw and response is not None:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                error = payload.get("error")
                raw = (str(error.get("detail") or error.get("message") or "") if isinstance(error, dict) else str(error or ""))
                raw = raw or str(payload.get("detail") or payload.get("message") or "")
                if not raw:
                    import json
                    raw = json.dumps(payload, ensure_ascii=False, default=str)
        except Exception:
            try:
                raw = str(response.text or "")
            except Exception:
                pass
    if not raw:
        raw = str(exc or "")
    raw = sanitize_error(raw, limit).strip()
    # SDK fallback text such as "Error code: 400" is not an upstream explanation.
    if raw.lower() in {"error code: 400", "bad request", "http 400"}:
        return ""
    return raw


def provider_error(exc: BaseException, role: str, model: str, timeout_s: float = 45.0) -> str:
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if not status and response is not None:
        status = getattr(response, "status_code", None)
    name = type(exc).__name__
    raw = sanitize_error(exc, 500).strip()
    body_excerpt = _provider_body_excerpt(exc)
    msg_l = (body_excerpt or raw).lower()
    if name == "IdleStreamTimeout" or hasattr(exc, "idle_seconds"):
        idle = int(getattr(exc, "idle_seconds", 60))
        elapsed = int(round(getattr(exc, "elapsed_seconds", getattr(exc, "nemo_elapsed_s", 0))))
        detail = f"timeout ciszy po {idle} s (brak nowych danych ze streamu; łącznie {elapsed} s)"
    elif name == "TotalLLMTimeout" or hasattr(exc, "total_seconds"):
        total = int(getattr(exc, "total_seconds", timeout_s))
        elapsed = int(round(getattr(exc, "elapsed_seconds", getattr(exc, "nemo_elapsed_s", total))))
        detail = f"przekroczony łączny Timeout LLM ({total} s; łącznie {elapsed} s)"
    elif isinstance(exc, TimeoutError) or "timeout" in name.lower() or "timed out" in msg_l:
        elapsed = int(round(getattr(exc, "nemo_elapsed_s", 0)))
        detail = f"timeout połączenia / serwera po {elapsed} s"
    elif status == 401 or "401" in msg_l or "unauthorized" in msg_l or "invalid api key" in msg_l:
        detail = "HTTP 401 — nieprawidłowy klucz API lub brak autoryzacji"
    elif status == 403 or "403" in msg_l or "forbidden" in msg_l:
        detail = "HTTP 403 — brak uprawnień do modelu/endpointu"
    elif status == 404 or "404" in msg_l:
        detail = "HTTP 404 — nie znaleziono modelu lub endpointu"
    elif status == 429 or "429" in msg_l or "rate limit" in msg_l:
        detail = "HTTP 429 — limit zapytań lub kredytów providera"
    elif status == 400 or "400" in msg_l or "bad request" in msg_l:
        detail = "HTTP 400 — nieprawidłowe żądanie/model/parametry"
        diagnostic = body_excerpt or raw
        if diagnostic and diagnostic.lower() not in {"error code: 400", "bad request"}:
            detail += f" — odpowiedź API: {diagnostic}"
    elif status:
        detail = f"HTTP {status} — {raw or name}"
    else:
        detail = f"{name}: {raw or 'brak szczegółów wyjątku'}"
    return sanitize_error(f"{role} [{model}]: {detail}", 900)


_HUMAN_ERROR_TEXT: dict[str, dict[str, tuple[str, str]]] = {
    "auth_invalid": {
        "pl": ("Nieprawidłowy klucz API", "Sprawdź klucz API w Ustawieniach → Model AI i upewnij się, że nie wygasł."),
        "en": ("Invalid API key", "Check your API key in Settings → AI Model and make sure it has not expired."),
    },
    "billing_empty": {
        "pl": ("Brak środków lub aktywnego planu", "Konto u dostawcy odrzuciło żądanie z powodu limitu kredytów lub płatności. Sprawdź panel dostawcy."),
        "en": ("Insufficient credits or billing issue", "The provider rejected the request due to credits or billing limits. Check your provider dashboard."),
    },
    "model_not_found": {
        "pl": ("Nie znaleziono modelu lub endpointu", "Sprawdź nazwę modelu oraz adres Base URL w Ustawieniach → Model AI."),
        "en": ("Model or endpoint not found", "Verify the model name and Base URL in Settings → AI Model."),
    },
    "rate_limited": {
        "pl": ("Przekroczony limit zapytań", "Zbyt wiele zapytań w krótkim czasie. Spróbuj ponownie za chwilę."),
        "en": ("Rate limit exceeded", "Too many requests in a short period. Please wait a moment and try again."),
    },
    "connection_refused": {
        "pl": ("Serwer odrzucił połączenie", "Lokalny serwer (np. Ollama / LM Studio) lub endpoint nie odpowiada. Sprawdź, czy jest uruchomiony."),
        "en": ("Connection refused", "The local server (e.g. Ollama / LM Studio) or endpoint is not reachable. Check that it is running."),
    },
    "dns_error": {
        "pl": ("Nie udało się znaleźć hosta (DNS)", "Sprawdź pisownię adresu Base URL oraz połączenie z internetem."),
        "en": ("Could not resolve host (DNS)", "Check the Base URL spelling and your internet connection."),
    },
    "timeout": {
        "pl": ("Przekroczony czas oczekiwania", "Serwer modelu nie odpowiedział na czas. Spróbuj ponownie lub wybierz szybszy model."),
        "en": ("Request timed out", "The model server did not respond in time. Try again or pick a faster model."),
    },
    "tls_error": {
        "pl": ("Błąd certyfikatu TLS / SSL", "Nie udało się zweryfikować bezpiecznego połączenia z serwerem. Sprawdź adres HTTPS i certyfikat."),
        "en": ("TLS / SSL certificate error", "Could not verify a secure connection to the server. Check the HTTPS URL and certificate."),
    },
    "tool_calling_unsupported": {
        "pl": ("Model nie obsługuje narzędzi (tool calling)", "Ten model lub endpoint nie akceptuje wywołań narzędzi. Wybierz model ze wsparciem function/tool calling."),
        "en": ("Tool calling not supported", "This model or endpoint rejected tool declarations. Pick a model that supports function/tool calling."),
    },
    "ssrf_blocked": {
        "pl": ("Zablokowany adres endpointu", "Ze względów bezpieczeństwa ten adres URL lub przekierowanie zostało odrzucone."),
        "en": ("Blocked endpoint address", "For security reasons, this URL or redirect was rejected."),
    },
    "key_origin_mismatch": {
        "pl": ("Klucz API nie pasuje do nowego adresu", "Zapisany klucz API jest przypisany do innego dostawcy lub adresu URL. Wpisz klucz ponownie."),
        "en": ("API key origin mismatch", "The saved API key belongs to a different provider or URL. Please re-enter your API key."),
    },
    "server_error": {
        "pl": ("Błąd serwera dostawcy", "Dostawca modelu zwrócił tymczasowy błąd (5xx). Spróbuj ponownie za chwilę."),
        "en": ("Provider server error", "The model provider returned a temporary server error (5xx). Please try again shortly."),
    },
    "unknown": {
        "pl": ("Nieoczekiwany błąd modelu", "Nie udało się ukończyć żądania. Sprawdź konfigurację modelu i szczegóły techniczne."),
        "en": ("Unexpected model error", "The request could not be completed. Check your model configuration and technical details."),
    },
}


def format_provider_error_human(
    exc_or_status: object,
    *,
    provider: str = "",
    lang: str = "pl",
    retry_after: int | float | str | None = None,
) -> dict[str, str]:
    """Classify provider failures into concise human-readable PL/EN objects with redacted technical detail."""
    use_lang = "en" if str(lang or "pl").strip().lower() == "en" else "pl"
    status: int | None = None
    raw_text = ""
    exc_name = ""

    if isinstance(exc_or_status, int) and not isinstance(exc_or_status, bool):
        status = exc_or_status
        raw_text = f"HTTP {status}"
    elif isinstance(exc_or_status, BaseException):
        exc_name = type(exc_or_status).__name__
        st_attr = getattr(exc_or_status, "status_code", None)
        resp = getattr(exc_or_status, "response", None)
        if not st_attr and resp is not None:
            st_attr = getattr(resp, "status_code", None)
        if isinstance(st_attr, int):
            status = st_attr
        if retry_after is None and resp is not None:
            headers = getattr(resp, "headers", None)
            if headers:
                try:
                    retry_after = headers.get("retry-after") or headers.get("Retry-After")
                except Exception:
                    pass
        excerpt = _provider_body_excerpt(exc_or_status, 400)
        raw_text = excerpt or f"{exc_name}: {exc_or_status}"
    else:
        raw_text = str(exc_or_status or "")

    safe_detail = sanitize_error(raw_text, 600).strip()
    low = f"{exc_name} {safe_detail}".lower()

    retry_s: int | None = None
    if retry_after is not None:
        try:
            val = int(float(str(retry_after).strip()))
            if val > 0:
                retry_s = min(val, 3600)
        except (TypeError, ValueError):
            retry_s = None

    code = "unknown"
    if "key_origin_mismatch" in low:
        code = "key_origin_mismatch"
    elif "ssrf_blocked" in low or "redirect_blocked" in low:
        code = "ssrf_blocked"
    elif (
        "tool_calling_unsupported" in low
        or (
            status in (400, 422)
            and any(k in low for k in ("tool", "function call", "tools is not supported", "does not support tools"))
        )
    ):
        code = "tool_calling_unsupported"
    elif status == 401 or status == 403 or "unauthorized" in low or "invalid api key" in low or "authentication" in low or "forbidden" in low:
        code = "auth_invalid"
    elif status == 402 or "insufficient_quota" in low or "billing" in low or "payment required" in low or "credit" in low:
        code = "billing_empty"
    elif status == 404 or "model_not_found" in low or "not found" in low:
        code = "model_not_found"
    elif status == 429 or "rate limit" in low or "too many requests" in low:
        code = "rate_limited"
    elif status is not None and 500 <= status <= 599:
        code = "server_error"
    elif "ssl" in low or "tls" in low or "certificate" in low:
        code = "tls_error"
    elif isinstance(exc_or_status, TimeoutError) or "timeout" in low or "timed out" in low:
        code = "timeout"
    elif "getaddrinfo" in low or "name or service not known" in low or "nodename nor servname" in low or "dns" in low:
        code = "dns_error"
    elif isinstance(exc_or_status, ConnectionRefusedError) or "connection refused" in low or "connecterror" in low or "failed to establish a new connection" in low or "actively refused" in low:
        code = "connection_refused"
    elif "401" in low:
        code = "auth_invalid"
    elif "402" in low:
        code = "billing_empty"
    elif "404" in low:
        code = "model_not_found"
    elif "429" in low:
        code = "rate_limited"

    title, message = _HUMAN_ERROR_TEXT[code][use_lang]
    if code == "rate_limited" and retry_s is not None:
        if use_lang == "en":
            message = f"Too many requests. Please try again in about {retry_s} s."
        else:
            message = f"Limit zapytań — spróbuj ponownie za ok. {retry_s} s."
    elif code == "connection_refused" and provider and str(provider).lower() in ("ollama", "lmstudio"):
        if use_lang == "en":
            message = f"Local server ({provider}) is not responding — check if it is running."
        else:
            message = f"Lokalny serwer ({provider}) nie odpowiada — sprawdź, czy jest uruchomiony."

    out: dict[str, str] = {
        "code": code,
        "title": title,
        "message": message,
        "technical_detail": safe_detail,
    }
    return out

