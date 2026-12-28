"""Centralized secret redaction helpers for Nemo (stdlib only)."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_MASK = "[REDACTED]"

SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:authorization|proxy[_-]?authorization|cookie|set[_-]?cookie|"
    r"api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"csrf(?:[_-]?token)?|xsrf(?:[_-]?token)?|x[_-]?api[_-]?key|x[_-]?csrf[_-]?token|"
    r"x[_-]?xsrf[_-]?token|token|secret|client[_-]?secret|private[_-]?key|password|passwd|"
    r"pwd|passphrase|credential|credentials|signature|sig|session(?:[_-]?id)?|sessionid|"
    r"connect\.sid|phpsessid|jsessionid|sid|jwt|pin)(?:$|[^a-z0-9])"
)

SENSITIVE_ENV_KEY_RE = re.compile(
    r"(?i)(?:api[_-]?key|apikey|token|secret|password|passwd|auth|credential|cookie|"
    r"csrf|xsrf|private[_-]?key|signature|session[_-]?id|sessionid|database[_-]?url|dsn|pin_hash|pin_salt|"
    r"openai|anthropic|gemini|nvidia|tavily|brave|searxng|github_token|gh_token|aws_secret)"
)

_SENSITIVE_QUERY_KEYS = re.compile(
    r"(?i)^(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"token|auth|secret|client[_-]?secret|password|passwd|pwd|cookie|session|session[_-]?id|sessionid|"
    r"connect\.sid|phpsessid|jsessionid|sid|"
    r"csrf|xsrf|csrf[_-]?token|csrftoken|xsrf[_-]?token|xsrftoken|credential|credentials|signature|sig|key|x-amz-signature|x-amz-security-token)$"
)

_SECRET_TOKEN_PATTERNS = (
    # Known provider/service token formats
    re.compile(r"(?i)\b(?:nvapi-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{12,}|gho_[A-Za-z0-9]{12,}|ghu_[A-Za-z0-9]{12,}|ghs_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,}|sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"),
    # JWTs (three-segment and truncated eyJ prefixes)
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*)?"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{16,}"),
)

_HEADER_AND_KV_PATTERNS = (
    # HTTP Authorization headers (Bearer, Basic, Digest, etc.)
    re.compile(r"(?im)(\b(?:authorization|proxy-authorization)\s*[:=]\s*(?:bearer|basic|digest|token)\s+)[^\s,;\"'\r\n]+"),
    re.compile(r"(?im)(\b(?:authorization|proxy-authorization)\s*[:=]\s*)[^\r\n]+"),
    # Standalone Bearer / Basic schemes
    re.compile(r"(?i)(\b(?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=-]{6,}"),
    # Cookie / Set-Cookie headers
    re.compile(r"(?im)(\b(?:cookie|set-cookie)\s*[:=]\s*)[^\r\n]+"),
    # JSON quoted key/value pairs: "api_key": "..."
    re.compile(
        r'(?i)("(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|'
        r'token|secret|client[_-]?secret|private[_-]?key|password|passwd|cookie|set-cookie|'
        r'authorization|csrf|xsrf|csrf[_-]?token|csrftoken|xsrf[_-]?token|xsrftoken|'
        r'sessionid|connect\.sid|phpsessid|jsessionid|sid|'
        r'credential|credentials|signature|x-api-key|x-csrf-token|x-xsrf-token)"\s*:\s*")[^"]*(")'
    ),
    # Generic key=value / key: value pairs (covers document.cookie tokens & common session cookies)
    re.compile(
        r"(?i)(\b(?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
        r"token|secret|client[_-]?secret|private[_-]?key|password|passwd|"
        r"csrf(?:[_-]?token)?|xsrf(?:[_-]?token)?|x-csrf-token|x-xsrf-token|"
        r"session[_-]?id|sessionid|connect\.sid|phpsessid|jsessionid|sid|"
        r"credential(?:s)?|signature|x-api-key|pin)\s*[:=]\s*)"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&\r\n]+)"
    ),
    # URL query parameters
    re.compile(
        r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
        r"token|auth|secret|client[_-]?secret|password|passwd|cookie|session|session[_-]?id|sessionid|"
        r"connect\.sid|phpsessid|jsessionid|sid|"
        r"csrf|xsrf|csrf[_-]?token|csrftoken|xsrf[_-]?token|xsrftoken|credential|credentials|signature|sig|key)=)[^&#\s\"']+"
    ),
    # URL path segment tokens (e.g., /token/<val>, /api-key/<val>, /webhooks/<id>/<token>, /bot<id>:<token>)
    re.compile(r"(?i)(/(?:token|tokens|api[_-]?key|secret|auth|password|reset-password|invite|webhook|webhooks)/)([A-Za-z0-9._~-]{12,})(?=[/?#\s\"']|$)"),
    re.compile(r"(?i)(/webhooks/\d+/)([A-Za-z0-9._~-]{16,})(?=[/?#\s\"']|$)"),
    re.compile(r"(?i)(/bot\d+:)([A-Za-z0-9_-]{20,})(?=[/?#\s\"']|$)"),
)

_USERINFO_URL_RE = re.compile(r"(https?://)[^/@\s]+@")
_HIGH_ENTROPY_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_./:-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9_./:-])")


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts = Counter(value)
    length = len(value)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def _is_high_entropy_secret(token: str) -> bool:
    if len(token) < 32:
        return False
    # Avoid masking plain lowercase words, repeated chars, or pure decimal numbers.
    has_upper = any(c.isupper() for c in token)
    has_lower = any(c.islower() for c in token)
    has_digit = any(c.isdigit() for c in token)
    classes = int(has_upper) + int(has_lower) + int(has_digit)
    if classes < 3:
        return False
    return _shannon_entropy(token) >= 4.0


def is_secret_key(key: Any) -> bool:
    return bool(SENSITIVE_KEY_RE.search(str(key or "")))


def is_sensitive_env_key(key: Any) -> bool:
    return bool(SENSITIVE_ENV_KEY_RE.search(str(key or "")))


def scrub_env(env: dict[str, str] | None) -> dict[str, str]:
    """Return a copy of env with secret/credential variables removed."""
    cleaned: dict[str, str] = {}
    for k, v in (env or {}).items():
        if is_sensitive_env_key(k):
            continue
        cleaned[k] = v
    return cleaned


def contains_secret_value(value: Any) -> bool:
    text = str(value or "")
    if not text:
        return False
    for pattern in _SECRET_TOKEN_PATTERNS:
        if pattern.search(text):
            return True
    if _HIGH_ENTROPY_CANDIDATE_RE.search(text):
        for match in _HIGH_ENTROPY_CANDIDATE_RE.finditer(text):
            if _is_high_entropy_secret(match.group(0)):
                return True
    return False


def redact_url(url: str, mask: str = DEFAULT_MASK) -> str:
    try:
        p = urlsplit(str(url or ""))
        query = []
        for key, value in parse_qsl(p.query, keep_blank_values=True):
            should_mask = bool(_SENSITIVE_QUERY_KEYS.search(key)) or contains_secret_value(value)
            query.append((key, mask if should_mask else value))
        path = p.path or ""
        path = re.sub(
            r"(?i)(/(?:token|tokens|api[_-]?key|secret|auth|password|reset-password|invite|webhook|webhooks)/)([A-Za-z0-9._~-]{12,})",
            lambda m: m.group(1) + mask,
            path,
        )
        path = re.sub(
            r"(?i)(/webhooks/\d+/)([A-Za-z0-9._~-]{16,})",
            lambda m: m.group(1) + mask,
            path,
        )
        path = re.sub(
            r"(?i)(/bot\d+:)([A-Za-z0-9_-]{20,})",
            lambda m: m.group(1) + mask,
            path,
        )
        host = p.hostname or ""
        if p.port:
            host += f":{p.port}"
        if p.username or p.password:
            host = f"{mask}@" + host
        return urlunsplit((p.scheme, host, path, urlencode(query), ""))
    except Exception:
        return "[URL REDACTED]"


def redact_text(
    value: Any,
    limit: int | None = None,
    *,
    mask: str = DEFAULT_MASK,
    mask_high_entropy: bool = True,
) -> str:
    text = str(value or "")
    if not text:
        return ""
    for pattern in _SECRET_TOKEN_PATTERNS:
        text = pattern.sub(mask, text)
    for idx, pattern in enumerate(_HEADER_AND_KV_PATTERNS):
        if idx == 4:  # JSON quoted "key": "val"
            text = pattern.sub(lambda m: f"{m.group(1)}{mask}{m.group(2)}", text)
        elif idx >= 7:  # URL path segment patterns with (prefix)(secret)
            text = pattern.sub(lambda m: f"{m.group(1)}{mask}", text)
        else:
            text = pattern.sub(lambda m: f"{m.group(1)}{mask}", text)
    text = _USERINFO_URL_RE.sub(lambda m: f"{m.group(1)}{mask}@", text)
    if mask_high_entropy:
        def _maybe_mask(match: re.Match[str]) -> str:
            candidate = match.group(0)
            if mask in candidate:
                return candidate
            return mask if _is_high_entropy_secret(candidate) else candidate
        text = _HIGH_ENTROPY_CANDIDATE_RE.sub(_maybe_mask, text)
    if limit is not None:
        return text[:max(0, int(limit))]
    return text


def redact_tree(value: Any, *, mask: str = DEFAULT_MASK, sensitive_key_re: re.Pattern[str] | None = None) -> Any:
    key_re = sensitive_key_re or SENSITIVE_KEY_RE
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            name = str(k)
            out[name] = mask if key_re.search(name) else redact_tree(v, mask=mask, sensitive_key_re=key_re)
        return out
    if isinstance(value, list):
        return [redact_tree(item, mask=mask, sensitive_key_re=key_re) for item in value]
    if isinstance(value, str):
        return redact_text(value, mask=mask)
    return value


_COOKIE_KV_PAIR_RE = re.compile(r"([A-Za-z0-9._-]{1,64}\s*=\s*)([^\s;,\r\n\"']+)")
SENSITIVE_PERSIST_NOTICE = "[sensitive browser session/cookie data redacted from persistence]"
SENSITIVE_SSE_NOTICE = "[Wynik zawierał dane sesji/cookies — zamaskowano w podglądzie]"


def redact_sensitive_session_output(
    value: Any,
    *,
    for_ui: bool = False,
    mask: str = DEFAULT_MASK,
) -> str:
    """Redact browser cookies/storage outputs before persistence, archiving, logging, or SSE emission."""
    text = redact_text(value, mask=mask)
    if text:
        # Mask any remaining name=value pairs (e.g. arbitrary document.cookie entries).
        text = _COOKIE_KV_PAIR_RE.sub(lambda m: f"{m.group(1)}{mask}", text)
    notice = SENSITIVE_SSE_NOTICE if for_ui else SENSITIVE_PERSIST_NOTICE
    return f"{notice}\n{text}".strip() if text else notice

