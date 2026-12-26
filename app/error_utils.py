"""Secret-safe provider and task error formatting."""
from __future__ import annotations
import re

_SECRET_PATTERNS = (
    re.compile(r"(?i)nvapi-[A-Za-z0-9_-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)Bearer\s+[^\s,;]+"),
    re.compile(r"(?i)Authorization\s*[:=]\s*[^\r\n]+"),
    re.compile(r"(?i)(?:Cookie|Set-Cookie)\s*[:=]\s*[^\r\n]+"),
    re.compile(r"(?i)\bPIN\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|token|secret)\s*[:=]\s*[^\s,;]+"),
)

def sanitize_error(value: object, limit: int = 1000) -> str:
    text = str(value or "")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[SECRET MASKED]", text)
    text = re.sub(r"https?://[^/@\s]+@", "https://[SECRET MASKED]@", text)
    return text[:max(0, limit)]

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
