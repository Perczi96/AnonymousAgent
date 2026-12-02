"""Secret-safe provider and task error formatting."""
from __future__ import annotations
import re

_SECRET_PATTERNS = (
    re.compile(r"(?i)nvapi-[A-Za-z0-9_-]{8,}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"(?i)Bearer\s+[^\s,;]+"),
    re.compile(r"(?i)(api[_-]?key|access[_-]?token|token|secret)\s*[:=]\s*[^\s,;]+"),
)

def sanitize_error(value: object, limit: int = 1000) -> str:
    text = str(value or "")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("[SECRET MASKED]", text)
    text = re.sub(r"https?://[^/@\s]+@", "https://[SECRET MASKED]@", text)
    return text[:max(0, limit)]

def provider_error(exc: BaseException, role: str, model: str, timeout_s: float = 45.0) -> str:
    status = getattr(exc, "status_code", None)
    response = getattr(exc, "response", None)
    if not status and response is not None:
        status = getattr(response, "status_code", None)
    name = type(exc).__name__
    raw = sanitize_error(exc, 500).strip()
    msg_l = raw.lower()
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
        if raw: detail += f" ({raw})"
    elif status:
        detail = f"HTTP {status} — {raw or name}"
    else:
        detail = f"{name}: {raw or 'brak szczegółów wyjątku'}"
    return sanitize_error(f"{role} [{model}]: {detail}", 900)
