"""Lightweight, user-controlled domain whitelist/blacklist filter (stdlib only).

Disabled by default (`mode="off"`, empty domain list): imposes zero built-in censorship.
Reloads dynamically from `data/app_settings.json` so changes take effect without restart.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

VALID_MODES = frozenset({"off", "blacklist", "whitelist"})
DEFAULT_SITE_FILTER: dict[str, Any] = {"mode": "off", "domains": []}

_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def normalize_domain(raw: Any) -> str | None:
    """Normalize a user-supplied domain entry (strips scheme, path, port, case, wildcard)."""
    text = str(raw or "").strip()
    if not text or text.startswith("#"):
        return None
    # Allow inline comments after whitespace.
    text = text.split("#", 1)[0].strip()
    if not text:
        return None
    if "://" in text:
        parsed = urlsplit(text)
        host = parsed.hostname or ""
    else:
        parsed = urlsplit("https://" + text)
        host = parsed.hostname or ""
    host = host.strip().lower().rstrip(".")
    if host.startswith("*."):
        host = host[2:]
    elif host.startswith("."):
        host = host[1:]
    if not host or len(host) > 253:
        return None
    if any(ch.isspace() for ch in host):
        return None
    # Support IPv6 literals without brackets
    if ":" in host:
        return host
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except Exception:
        return None
    labels = ascii_host.split(".")
    if not labels or not all(_HOST_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return None
    return ascii_host


def normalize_site_filter(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """Validate and normalize site_filter config dict."""
    if raw is None:
        return {"mode": "off", "domains": []}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("site_filter musi być obiektem JSON: {\"mode\": \"off|blacklist|whitelist\", \"domains\": [...]}.")
        return {"mode": "off", "domains": []}
    mode = str(raw.get("mode") if raw.get("mode") is not None else "off").strip().lower()
    if mode not in VALID_MODES:
        if strict:
            raise ValueError("site_filter.mode musi mieć wartość 'off', 'blacklist' lub 'whitelist'.")
        mode = "off"
    raw_domains = raw.get("domains")
    if isinstance(raw_domains, str):
        items = re.split(r"[\r\n,;]+", raw_domains)
    elif isinstance(raw_domains, (list, tuple, set)):
        items = list(raw_domains)
    elif raw_domains is None:
        items = []
    else:
        if strict:
            raise ValueError("site_filter.domains musi być listą domen lub tekstem rozdzielonym nowymi liniami.")
        items = []

    domains: list[str] = []
    seen: set[str] = set()
    for entry in items:
        norm = normalize_domain(entry)
        if norm and norm not in seen:
            seen.add(norm)
            domains.append(norm)
    return {"mode": mode, "domains": domains}


def _read_app_settings_file(root: Path | None) -> dict[str, Any]:
    if root is None:
        return {}
    path = Path(root) / "data" / "app_settings.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def load_site_filter(root: Path | None = None) -> dict[str, Any]:
    """Load and normalize site_filter from data/app_settings.json (live reload)."""
    data = _read_app_settings_file(root)
    return normalize_site_filter(data.get("site_filter"), strict=False)


def _load_ui_language(root: Path | None = None, lang: str | None = None) -> str:
    if lang:
        low = str(lang).strip().lower()
        if low in ("pl", "en"):
            return low
    data = _read_app_settings_file(root)
    low = str(data.get("ui_language") or "pl").strip().lower()
    return "en" if low == "en" else "pl"


def extract_host(url: str) -> str:
    """Extract normalized lowercase hostname from http/https/bare URL. Empty for non-web schemes."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if "://" in low:
        scheme = low.split("://", 1)[0]
        if scheme not in ("http", "https"):
            return ""
        candidate = raw
    elif low.startswith(("about:", "chrome:", "chrome-error:", "data:", "javascript:", "blob:", "file:", "view-source:")):
        return ""
    else:
        candidate = "https://" + raw
    try:
        parsed = urlsplit(candidate)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return ""
        if ":" in host:
            return host
        return host.encode("idna").decode("ascii").lower()
    except Exception:
        return ""


def domain_matches(host: str, rule_domain: str) -> bool:
    """Return True if host equals rule_domain or is any subdomain of rule_domain."""
    h = str(host or "").strip().lower().rstrip(".")
    d = str(rule_domain or "").strip().lower().rstrip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d)


def format_blocked_message(host: str, mode: str, *, lang: str = "pl", empty_whitelist: bool = False) -> str:
    """Return a classified site_filter_blocked error message in PL or EN."""
    if lang == "en":
        if empty_whitelist:
            return (
                f"site_filter_blocked: Navigation to '{host}' was blocked because the site filter "
                "is in whitelist mode and the allowed domain list is empty."
            )
        if mode == "blacklist":
            return f"site_filter_blocked: Domain '{host}' is blocked by the user's blacklist filter."
        return f"site_filter_blocked: Domain '{host}' is not on the user's allowed whitelist."
    if empty_whitelist:
        return (
            f"site_filter_blocked: Dostęp do domeny '{host}' został zablokowany — "
            "filtr stron jest w trybie białej listy (whitelist), ale lista domen jest pusta."
        )
    if mode == "blacklist":
        return f"site_filter_blocked: Domena '{host}' jest zablokowana na czarnej liście użytkownika (blacklist)."
    return f"site_filter_blocked: Domena '{host}' nie znajduje się na białej liście użytkownika (whitelist)."


def check_url_allowed(
    url: str,
    config: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    lang: str | None = None,
) -> tuple[bool, str]:
    """Return (allowed, error_message). Always allowed when mode == 'off'."""
    cfg = normalize_site_filter(config, strict=False) if config is not None else load_site_filter(root)
    mode = cfg["mode"]
    if mode == "off":
        return True, ""
    host = extract_host(url)
    if not host:
        return True, ""
    domains = cfg["domains"]
    ui_lang = _load_ui_language(root, lang)
    matched = any(domain_matches(host, d) for d in domains)
    if mode == "blacklist":
        if matched:
            return False, format_blocked_message(host, mode, lang=ui_lang)
        return True, ""
    # whitelist
    if not domains:
        return False, format_blocked_message(host, mode, lang=ui_lang, empty_whitelist=True)
    if not matched:
        return False, format_blocked_message(host, mode, lang=ui_lang)
    return True, ""
