"""Profile backup, preview, and restore with strict allowlist sanitization (stdlib only)."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import secrets
import stat
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.redaction import (
    DEFAULT_MASK,
    is_secret_key,
    redact_text,
    redact_url,
)
from app.storage_safety import atomic_write_bytes, atomic_write_json, safe_load_json
from app.version import APP_VERSION

def _get_version() -> str:
    return APP_VERSION

BACKUP_SCHEMA_VERSION = 1
INTERNAL_PRE_RESTORE_FORMAT = "nemo-pre-restore-v1"
MAX_ZIP_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MB
MAX_EXTRACTED_BYTES = 250 * 1024 * 1024  # 250 MB
MAX_ZIP_ENTRIES = 2000
MAX_COMPRESSION_RATIO = 100.0
PREVIEW_TTL_SECONDS = 900  # 15 minutes
PRE_RESTORE_KEEP_COUNT = 5

_SAFE_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_STATIC_ALLOWED_FILES = frozenset(
    {
        "app_settings.json",
        "learned_rules.json",
        "memory.json",
        "presets.json",
        "automations.json",
        "sessions_index.json",
    }
)
_OPTIONAL_ROOT_TYPES: dict[str, tuple[type, ...]] = {
    "app_settings.json": (dict,),
    "learned_rules.json": (dict,),
    "memory.json": (list,),
    "presets.json": (list, dict),
    "automations.json": (dict,),
    "sessions_index.json": (dict,),
}

# Explicit non-secret allowlist for exporting data/app_settings.json.
SETTINGS_TOP_SCALAR_ALLOWLIST = frozenset(
    {
        "ui_language",
        "ui_theme",
        "ui_window_mode",
        "onboarding_completed",
        "onboarding_status",
        "custom_system_prompt",
        "system_prompt_enabled",
        "reinject_every",
        "default_thinking_level",
        "max_tool_calls_per_task",
        "ask_before_risky",
        "default_access_mode",
        "exact_mode",
        "enable_clipboard_tool",
        "allow_browser_session_storage_read",
        "auto_update_check",
        "vision_mode",
        "browser_engine",
        "browser_bidi_browser",
        "browser_bidi_port",
        "tor_browser_path",
        "mcp_mode",
        "subagents_enabled",
        "subagent_max_concurrency",
        "subagent_max_steps",
        "subagent_default_mode",
        "subagent_model",
    }
)
APP_NETWORK_ALLOWLIST = frozenset({"port", "lan_enabled", "notify_browser", "notify_sound"})
BROWSER_ALLOWLIST = frozenset({"show_window", "search_provider"})
SITE_FILTER_ALLOWLIST = frozenset({"mode", "domains"})
LLM_SCALAR_ALLOWLIST = frozenset(
    {
        "provider",
        "base_url",
        "model",
        "temperature",
        "max_tokens",
        "timeout",
        "context_window",
        "compress_max_messages",
        "compress_keep_last",
        "compress_token_budget",
        "compress_auto_enabled",
    }
)
FALLBACK_MODEL_ALLOWLIST = frozenset({"provider", "base_url", "model"})
FALLBACK_CHAIN_SLOT_ALLOWLIST = frozenset({"profile_id", "model"})
PROVIDER_PROFILE_ALLOWLIST = frozenset(
    {
        "template",
        "provider",
        "name",
        "label",
        "base_url",
        "model",
        "temperature",
        "max_tokens",
        "timeout",
        "context_window",
        "reasoning_effort",
        "thinking_level",
    }
)
MCP_SERVER_ALLOWLIST = frozenset(
    {
        "name",
        "transport",
        "command",
        "args",
        "url",
        "enabled",
        "timeout",
        "description",
        "tool_prefix",
        "cwd",
    }
)
PIN_SECRET_KEYS = frozenset({"pin", "pin_hash", "pin_salt", "pin_hash_algo", "pin_iterations"})
_PLACEHOLDER_VALUES = frozenset({"__NEMO_SECRET_STORED__", "***", "****", "••••", DEFAULT_MASK})

# Structural identifier keys preserved during content redaction so session/rule links stay intact.
_PRESERVED_STRUCTURAL_KEYS = frozenset(
    {
        "id",
        "session_id",
        "last_session_id",
        "parent_session_id",
        "source_session_id",
        "supersedes_id",
        "superseded_by_id",
        "source",
        "last_analyzed_session_ids",
        "approved_from_proposal_id",
        "approved_rule_id",
        "automation_id",
        "run_id",
        "recipe_id",
        "workspace_dir_name",
        "tool_call_id",
        "fingerprint",
        "provider",
        "model",
        "name",
        "type",
        "role",
        "scope",
        "category",
        "status",
        "kind",
    }
)

_SECRET_CONTENT_KEY_RE = re.compile(
    r"(?i)^(?:authorization|proxy[_-]?authorization|cookie|set[_-]?cookie|"
    r"api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|"
    r"csrf(?:[_-]?token)?|xsrf(?:[_-]?token)?|x[_-]?api[_-]?key|x[_-]?csrf[_-]?token|"
    r"x[_-]?xsrf[_-]?token|token|secret|client[_-]?secret|private[_-]?key|password|passwd|"
    r"pwd|passphrase|credential|credentials|jwt|pin|pin[_-]?hash|pin[_-]?salt)$"
)

_EXTRA_TOKEN_PATTERNS = (
    re.compile(r"(?i)\b(?:tvly-[A-Za-z0-9_-]{12,}|BSA[A-Za-z0-9_-]{16,}|hf_[A-Za-z0-9]{16,}|gsk_[A-Za-z0-9]{16,}|pplx-[A-Za-z0-9]{16,}|r8_[A-Za-z0-9]{16,})\b"),
    re.compile(r"(?i)(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)"),
)

_RESTORE_LOCK = threading.RLock()
_PREVIEW_LOCK = threading.Lock()
_PREVIEW_REGISTRY: dict[str, dict[str, Any]] = {}


class BackupValidationError(ValueError):
    """Raised when an uploaded backup archive fails security or integrity validation (HTTP 400)."""


class BackupExportSecurityError(RuntimeError):
    """Raised if sanitized export fails the final secret-leak sanity check."""


def _is_posix() -> bool:
    return os.name != "nt"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backups_dir(root: Path) -> Path:
    d = Path(root) / "data" / "backups"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _preview_staging_dir(root: Path) -> Path:
    d = _backups_dir(root) / ".preview_staging"
    d.mkdir(parents=True, exist_ok=True)
    if _is_posix():
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
    return d


def _scrub_url_value(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" in text:
        return redact_url(text)
    return redact_text(text)


def _scrub_str(value: Any) -> str:
    text = str(value or "")
    for pat in _EXTRA_TOKEN_PATTERNS:
        text = pat.sub(DEFAULT_MASK, text)
    return redact_text(text, mask=DEFAULT_MASK)


def _redact_content_tree(value: Any) -> Any:
    """Redact tokens/secrets inside user content while keeping JSON structure and structural IDs intact."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            key_norm = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
            if key_norm in _PRESERVED_STRUCTURAL_KEYS or key in _PRESERVED_STRUCTURAL_KEYS:
                if isinstance(v, list):
                    out[key] = [
                        x if isinstance(x, (str, int, float, bool)) or x is None else _redact_content_tree(x)
                        for x in v
                    ]
                else:
                    out[key] = v
                continue
            if _SECRET_CONTENT_KEY_RE.search(key) or key_norm in PIN_SECRET_KEYS:
                out[key] = "" if key_norm in ("api_key", "apikey") else DEFAULT_MASK
                continue
            out[key] = _redact_content_tree(v)
        return out
    if isinstance(value, list):
        return [_redact_content_tree(item) for item in value]
    if isinstance(value, str):
        return _scrub_str(value)
    return value


def _sanitize_profile_dict(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in PROVIDER_PROFILE_ALLOWLIST:
        if key not in raw:
            continue
        val = raw[key]
        if key == "base_url":
            out[key] = _scrub_url_value(val)
        elif isinstance(val, str):
            out[key] = _scrub_str(val)
        elif isinstance(val, (int, float, bool)) or val is None:
            out[key] = val
    return out


def sanitize_settings_for_export(raw_settings: dict[str, Any]) -> dict[str, Any]:
    """Build a strictly allowlisted, secret-free copy of app_settings.json for export."""
    if not isinstance(raw_settings, dict):
        return {}
    out: dict[str, Any] = {}
    for key in SETTINGS_TOP_SCALAR_ALLOWLIST:
        if key not in raw_settings:
            continue
        val = raw_settings[key]
        if key in ("custom_system_prompt", "tor_browser_path", "subagent_model"):
            out[key] = _scrub_str(val) if isinstance(val, str) else ""
        elif isinstance(val, (str, int, float, bool)) or val is None:
            out[key] = val

    if isinstance(raw_settings.get("vision_models"), list):
        out["vision_models"] = [
            _scrub_str(item) for item in raw_settings["vision_models"] if isinstance(item, str)
        ]

    if isinstance(raw_settings.get("site_filter"), dict):
        sf_raw = raw_settings["site_filter"]
        sf: dict[str, Any] = {}
        if "mode" in sf_raw and isinstance(sf_raw["mode"], str):
            sf["mode"] = sf_raw["mode"]
        if "domains" in sf_raw and isinstance(sf_raw["domains"], list):
            sf["domains"] = [str(d).strip() for d in sf_raw["domains"] if isinstance(d, str) and str(d).strip()]
        out["site_filter"] = sf

    if isinstance(raw_settings.get("browser"), dict):
        br_raw = raw_settings["browser"]
        br: dict[str, Any] = {}
        for key in BROWSER_ALLOWLIST:
            if key in br_raw and isinstance(br_raw[key], (str, bool, int, float)):
                br[key] = br_raw[key]
        out["browser"] = br

    if isinstance(raw_settings.get("app_network"), dict):
        nw_raw = raw_settings["app_network"]
        nw: dict[str, Any] = {}
        for key in APP_NETWORK_ALLOWLIST:
            if key in nw_raw and isinstance(nw_raw[key], (str, bool, int, float)):
                nw[key] = nw_raw[key]
        out["app_network"] = nw

    if isinstance(raw_settings.get("llm"), dict):
        llm_raw = raw_settings["llm"]
        llm: dict[str, Any] = {}
        for key in LLM_SCALAR_ALLOWLIST:
            if key not in llm_raw:
                continue
            val = llm_raw[key]
            if key == "base_url":
                llm[key] = _scrub_url_value(val)
            elif isinstance(val, str):
                llm[key] = _scrub_str(val)
            elif isinstance(val, (int, float, bool)) or val is None:
                llm[key] = val
        if isinstance(llm_raw.get("fallback_models"), list):
            fbs = []
            for item in llm_raw["fallback_models"]:
                if not isinstance(item, dict):
                    continue
                fb: dict[str, Any] = {}
                for fk in FALLBACK_MODEL_ALLOWLIST:
                    if fk in item:
                        fb[fk] = _scrub_url_value(item[fk]) if fk == "base_url" else _scrub_str(item[fk])
                fbs.append(fb)
            llm["fallback_models"] = fbs
        if isinstance(llm_raw.get("fallback_chain"), dict):
            fc_raw = llm_raw["fallback_chain"]
            fc: dict[str, Any] = {}
            if "enabled" in fc_raw:
                fc["enabled"] = bool(fc_raw["enabled"])
            for slot in ("fallback_1", "fallback_2", "fallback_3"):
                sraw = fc_raw.get(slot)
                if isinstance(sraw, dict):
                    fc[slot] = {
                        sk: _scrub_str(sraw[sk]) if isinstance(sraw[sk], str) else ""
                        for sk in FALLBACK_CHAIN_SLOT_ALLOWLIST
                        if sk in sraw
                    }
            llm["fallback_chain"] = fc
        out["llm"] = llm

    if isinstance(raw_settings.get("provider"), dict):
        out["provider"] = _sanitize_profile_dict(raw_settings["provider"])

    if isinstance(raw_settings.get("provider_profiles"), dict):
        out["provider_profiles"] = {
            str(pid): _sanitize_profile_dict(profile)
            for pid, profile in raw_settings["provider_profiles"].items()
            if isinstance(profile, dict)
        }

    if isinstance(raw_settings.get("providers"), list):
        out["providers"] = [
            _sanitize_profile_dict(item)
            for item in raw_settings["providers"]
            if isinstance(item, dict)
        ]

    if isinstance(raw_settings.get("mcp_servers"), list):
        servers = []
        for srv in raw_settings["mcp_servers"]:
            if not isinstance(srv, dict):
                continue
            clean_srv: dict[str, Any] = {}
            for key in MCP_SERVER_ALLOWLIST:
                if key not in srv:
                    continue
                val = srv[key]
                if key == "url":
                    clean_srv[key] = _scrub_url_value(val)
                elif key == "args" and isinstance(val, list):
                    clean_srv[key] = _redact_mcp_args(val)
                elif isinstance(val, str):
                    clean_srv[key] = _scrub_str(val)
                elif isinstance(val, (int, float, bool)) or val is None:
                    clean_srv[key] = val
            servers.append(clean_srv)
        out["mcp_servers"] = servers

    return out


_MCP_SECRET_VALUE_FLAGS = frozenset(
    {
        "--token",
        "--auth",
        "--authorization",
        "--api-key",
        "--apikey",
        "--access-token",
        "--refresh-token",
        "--auth-token",
        "--id-token",
        "--password",
        "--passwd",
        "--pwd",
        "--passphrase",
        "--secret",
        "--client-secret",
        "--private-key",
        "--credential",
        "--credentials",
        "--bearer",
        "--cookie",
        "--set-cookie",
        "--csrf",
        "--csrf-token",
        "--xsrf",
        "--xsrf-token",
        "--x-api-key",
        "--pin",
    }
)
_MCP_HEADER_FLAGS = frozenset({"--header", "-H", "--proxy-header", "--auth-header"})
_MCP_ENV_FLAGS = frozenset({"--env", "-e"})
_MCP_SENSITIVE_KV_KEY_RE = re.compile(
    r"(?i)(?:token|auth|key|secret|password|passwd|pwd|passphrase|credential|cookie|csrf|xsrf|jwt|pin)"
)
_MCP_HEADER_ARG_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]+:\s+)(.+)$")
_MCP_ENV_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*=)([\s\S]+)$")
_MCP_SCHEME_VALUE_RE = re.compile(r"(?i)^(?:bearer|basic|digest|token)\s+(\S+)$")
_TRIVIAL_SECRET_WORDS = frozenset(
    {"true", "false", "bearer", "basic", "digest", "none", "null", "pbkdf2_sha256", "legacy_sha256"}
)


def _normalize_mcp_flag(flag: str) -> str:
    if flag.startswith("--"):
        return flag.lower().replace("_", "-")
    return flag


def _redact_mcp_header_value(raw: str) -> str:
    m = _MCP_HEADER_ARG_RE.match(raw)
    if m:
        return f"{m.group(1)}{DEFAULT_MASK}"
    return DEFAULT_MASK


def _redact_mcp_args(args: list[Any]) -> list[str]:
    """Redact MCP server CLI args contextually as a sequence."""
    cleaned: list[str] = []
    i = 0
    total = len(args)
    while i < total:
        raw_item = args[i]
        if not isinstance(raw_item, str):
            i += 1
            continue
        item = raw_item

        # Inline --flag=value / -H=... / -e=KEY=value
        if item.startswith("-") and "=" in item:
            flag_part, _sep, rest = item.partition("=")
            norm_flag = _normalize_mcp_flag(flag_part)
            if norm_flag in _MCP_SECRET_VALUE_FLAGS:
                cleaned.append(f"{flag_part}={DEFAULT_MASK}")
                i += 1
                continue
            if norm_flag in _MCP_HEADER_FLAGS:
                cleaned.append(f"{flag_part}={_redact_mcp_header_value(rest)}")
                i += 1
                continue
            if norm_flag in _MCP_ENV_FLAGS:
                em = _MCP_ENV_KV_RE.match(rest)
                cleaned.append(f"{flag_part}={em.group(1)}{DEFAULT_MASK}" if em else f"{flag_part}={DEFAULT_MASK}")
                i += 1
                continue

        # Flag followed by next element in sequence
        norm_item = _normalize_mcp_flag(item)
        if norm_item in _MCP_SECRET_VALUE_FLAGS:
            cleaned.append(item)
            if i + 1 < total and isinstance(args[i + 1], str):
                cleaned.append(DEFAULT_MASK)
                i += 2
            else:
                i += 1
            continue
        if norm_item in _MCP_HEADER_FLAGS:
            cleaned.append(item)
            if i + 1 < total and isinstance(args[i + 1], str):
                cleaned.append(_redact_mcp_header_value(args[i + 1]))
                i += 2
            else:
                i += 1
            continue
        if norm_item in _MCP_ENV_FLAGS:
            cleaned.append(item)
            if i + 1 < total and isinstance(args[i + 1], str):
                nxt = args[i + 1]
                em = _MCP_ENV_KV_RE.match(nxt)
                cleaned.append(f"{em.group(1)}{DEFAULT_MASK}" if em else _scrub_str(nxt))
                i += 2
            else:
                i += 1
            continue

        # Standalone KEY=value with sensitive key name
        em = _MCP_ENV_KV_RE.match(item)
        if em and "://" not in em.group(1) and _MCP_SENSITIVE_KV_KEY_RE.search(em.group(1)[:-1]):
            cleaned.append(f"{em.group(1)}{DEFAULT_MASK}")
            i += 1
            continue

        # Standalone HTTP header in "Name: value" format
        hm = _MCP_HEADER_ARG_RE.match(item)
        if hm:
            cleaned.append(f"{hm.group(1)}{DEFAULT_MASK}")
            i += 1
            continue

        cleaned.append(_scrub_url_value(item) if "://" in item else _scrub_str(item))
        i += 1
    return cleaned


def _add_secret_atom(found: set[str], value: str, *, min_len: int = 4) -> None:
    stripped = value.strip()
    if len(stripped) < min_len or stripped in _PLACEHOLDER_VALUES:
        return
    if stripped.lower() in _TRIVIAL_SECRET_WORDS:
        return
    found.add(stripped)
    sm = _MCP_SCHEME_VALUE_RE.match(stripped)
    if sm:
        tok = sm.group(1).strip()
        if len(tok) >= min_len and tok not in _PLACEHOLDER_VALUES and tok.lower() not in _TRIVIAL_SECRET_WORDS:
            found.add(tok)


def _collect_mcp_arg_secrets(args: list[Any]) -> set[str]:
    """Collect secret values from mcp_servers[].args using the same contextual parsing as _redact_mcp_args."""
    found: set[str] = set()
    i = 0
    total = len(args)
    while i < total:
        raw_item = args[i]
        if not isinstance(raw_item, str):
            i += 1
            continue
        item = raw_item

        if item.startswith("-") and "=" in item:
            flag_part, _sep, rest = item.partition("=")
            norm_flag = _normalize_mcp_flag(flag_part)
            if norm_flag in _MCP_SECRET_VALUE_FLAGS:
                _add_secret_atom(found, rest, min_len=4)
                i += 1
                continue
            if norm_flag in _MCP_HEADER_FLAGS:
                hm = _MCP_HEADER_ARG_RE.match(rest)
                _add_secret_atom(found, rest, min_len=4)
                if hm:
                    _add_secret_atom(found, hm.group(2), min_len=4)
                i += 1
                continue
            if norm_flag in _MCP_ENV_FLAGS:
                em = _MCP_ENV_KV_RE.match(rest)
                _add_secret_atom(found, rest, min_len=4)
                if em:
                    _add_secret_atom(found, em.group(2), min_len=4)
                i += 1
                continue

        norm_item = _normalize_mcp_flag(item)
        if norm_item in _MCP_SECRET_VALUE_FLAGS:
            if i + 1 < total and isinstance(args[i + 1], str):
                _add_secret_atom(found, args[i + 1], min_len=4)
                i += 2
            else:
                i += 1
            continue
        if norm_item in _MCP_HEADER_FLAGS:
            if i + 1 < total and isinstance(args[i + 1], str):
                nxt = args[i + 1]
                hm = _MCP_HEADER_ARG_RE.match(nxt)
                _add_secret_atom(found, nxt, min_len=4)
                if hm:
                    _add_secret_atom(found, hm.group(2), min_len=4)
                i += 2
            else:
                i += 1
            continue
        if norm_item in _MCP_ENV_FLAGS:
            if i + 1 < total and isinstance(args[i + 1], str):
                nxt = args[i + 1]
                em = _MCP_ENV_KV_RE.match(nxt)
                if em:
                    _add_secret_atom(found, nxt, min_len=4)
                    _add_secret_atom(found, em.group(2), min_len=4)
                i += 2
            else:
                i += 1
            continue

        em = _MCP_ENV_KV_RE.match(item)
        if em and "://" not in em.group(1) and _MCP_SENSITIVE_KV_KEY_RE.search(em.group(1)[:-1]):
            _add_secret_atom(found, item, min_len=4)
            _add_secret_atom(found, em.group(2), min_len=4)
            i += 1
            continue

        hm = _MCP_HEADER_ARG_RE.match(item)
        if hm:
            _add_secret_atom(found, item, min_len=4)
            _add_secret_atom(found, hm.group(2), min_len=4)
            i += 1
            continue

        if "://" in item:
            from urllib.parse import parse_qsl, urlsplit
            try:
                parsed = urlsplit(item)
                if parsed.password:
                    _add_secret_atom(found, parsed.password, min_len=4)
                for qk, qv in parse_qsl(parsed.query, keep_blank_values=False):
                    if _MCP_SENSITIVE_KV_KEY_RE.search(qk):
                        _add_secret_atom(found, qv, min_len=4)
            except Exception:
                pass
        i += 1
    return found


def _secret_present_in_text(secret: str, text: str) -> bool:
    if len(secret) >= 6:
        return secret in text
    return bool(re.search(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", text))


def _secret_present_in_bytes(secret: str, raw: bytes) -> bool:
    encoded = secret.encode("utf-8", errors="ignore")
    if not encoded:
        return False
    if len(secret) >= 6:
        return encoded in raw
    return bool(re.search(rb"(?<!\w)" + re.escape(encoded) + rb"(?!\w)", raw))


def _collect_secret_values(value: Any, *, force_secret: bool = False) -> set[str]:
    """Collect real non-empty secret strings from current settings for final leak detection."""
    found: set[str] = set()
    if isinstance(value, dict):
        for k, v in value.items():
            key = str(k)
            key_norm = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
            if key_norm == "mcp_servers" and isinstance(v, list):
                for srv in v:
                    if isinstance(srv, dict):
                        if isinstance(srv.get("args"), list):
                            found.update(_collect_mcp_arg_secrets(srv["args"]))
                        found.update(_collect_secret_values(srv, force_secret=force_secret))
                continue
            # Treat anything inside MCP headers/env or matching secret key patterns as sensitive.
            child_force = force_secret or (
                key_norm in ("headers", "env")
                or key_norm in PIN_SECRET_KEYS
                or (key_norm != "allow_browser_session_storage_read" and (is_secret_key(key_norm) or _SECRET_CONTENT_KEY_RE.search(key)))
            )
            found.update(_collect_secret_values(v, force_secret=child_force))
    elif isinstance(value, list):
        for item in value:
            found.update(_collect_secret_values(item, force_secret=force_secret))
    elif isinstance(value, str) and force_secret:
        _add_secret_atom(found, value, min_len=6)
    return found


def _assert_no_secrets_leaked(payloads: dict[str, bytes], secret_values: set[str]) -> None:
    if not secret_values:
        return
    for arc_name, raw in payloads.items():
        text = raw.decode("utf-8", errors="ignore")
        for secret in secret_values:
            if _secret_present_in_text(secret, text):
                raise BackupExportSecurityError(
                    f"Export aborted: detected a secret value in {arc_name} after sanitization."
                )


def _is_safe_archive_path(name: str) -> bool:
    if not name or "\x00" in name:
        return False
    if "\\" in name or name.startswith("/") or name.endswith("/"):
        return False
    if re.match(r"^[A-Za-z]:", name):
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    if name == "manifest.json" or name in _STATIC_ALLOWED_FILES:
        return True
    if len(parts) == 2 and parts[0] == "sessions" and parts[1].endswith(".json"):
        stem = parts[1][:-5]
        return bool(_SAFE_SESSION_NAME_RE.fullmatch(stem))
    return False


def _expected_root_types(name: str) -> tuple[type, ...] | None:
    if name in _OPTIONAL_ROOT_TYPES:
        return _OPTIONAL_ROOT_TYPES[name]
    if name.startswith("sessions/") and name.endswith(".json"):
        return (dict,)
    return None


def _safe_session_files(root: Path) -> list[Path]:
    sdir = Path(root) / "data" / "sessions"
    if not sdir.is_dir() or sdir.is_symlink():
        return []
    files: list[Path] = []
    for p in sorted(sdir.glob("*.json"), key=lambda x: x.name):
        if p.is_symlink() or not p.is_file():
            continue
        if _SAFE_SESSION_NAME_RE.fullmatch(p.stem):
            files.append(p)
    return files


def export_profile_zip(root: Path | str, *, include_sessions: bool = True) -> tuple[bytes, str, dict[str, Any]]:
    """Build a sanitized, allowlisted profile backup ZIP with honest manifest.json."""
    root_path = Path(root)
    data_dir = root_path / "data"
    payloads: dict[str, bytes] = {}
    secret_values: set[str] = set()

    # 1. app_settings.json — strict non-secret allowlist + leak detection.
    settings_path = data_dir / "app_settings.json"
    if settings_path.is_file() and not settings_path.is_symlink():
        raw_settings = safe_load_json(settings_path, dict, sensitive=True, validator=lambda d: isinstance(d, dict))
        if isinstance(raw_settings, dict):
            secret_values.update(_collect_secret_values(raw_settings))
            sanitized = sanitize_settings_for_export(raw_settings)
            payloads["app_settings.json"] = json.dumps(sanitized, ensure_ascii=False, indent=2).encode("utf-8")

    # 2. Other profile JSON files (redacted content).
    for filename, allowed_types in (
        ("learned_rules.json", (dict,)),
        ("presets.json", (list, dict)),
        ("automations.json", (dict,)),
    ):
        fpath = data_dir / filename
        if fpath.is_file() and not fpath.is_symlink():
            parsed = safe_load_json(fpath, lambda: None, validator=lambda d, t=allowed_types: isinstance(d, t))
            if parsed is not None and isinstance(parsed, allowed_types):
                redacted = _redact_content_tree(parsed)
                payloads[filename] = json.dumps(redacted, ensure_ascii=False, indent=2).encode("utf-8")

    # 2b. Memory source of truth is SQLite (data/memory.sqlite3); serialize into memory.json in ZIP.
    from app.memory_store import DB_FILENAME as MEMORY_DB_FILENAME, MemoryStore, MemoryStoreError

    mem_db_path = data_dir / MEMORY_DB_FILENAME
    mem_legacy_path = data_dir / "memory.json"
    if mem_db_path.is_file() and not mem_db_path.is_symlink():
        try:
            mem_records = MemoryStore(root_path).export_all()
        except MemoryStoreError as exc:
            raise BackupExportSecurityError(
                f"Export aborted: memory database is unavailable or corrupt ({exc.code})."
            ) from exc
        redacted_mem = _redact_content_tree(mem_records)
        payloads["memory.json"] = json.dumps(redacted_mem, ensure_ascii=False, indent=2).encode("utf-8")
    elif mem_legacy_path.is_file() and not mem_legacy_path.is_symlink():
        mem_store = MemoryStore(root_path)
        try:
            mem_records = mem_store.export_all()
        except MemoryStoreError as exc:
            raise BackupExportSecurityError(
                f"Export aborted: failed to migrate legacy memory.json ({exc.code})."
            ) from exc
        mig_state = str((mem_store.migration_status or {}).get("state") or "")
        if mig_state in {"legacy_parse_error", "legacy_invalid_format"}:
            raise BackupExportSecurityError(
                f"Export aborted: legacy memory.json is invalid ({mig_state})."
            )
        redacted_mem = _redact_content_tree(mem_records)
        payloads["memory.json"] = json.dumps(redacted_mem, ensure_ascii=False, indent=2).encode("utf-8")

    # 3. Optional sessions_index.json + sessions/*.json (redacted content).
    if include_sessions:
        idx_path = data_dir / "sessions_index.json"
        if idx_path.is_file() and not idx_path.is_symlink():
            idx = safe_load_json(idx_path, dict, validator=lambda d: isinstance(d, dict))
            if isinstance(idx, dict):
                redacted_idx = _redact_content_tree(idx)
                payloads["sessions_index.json"] = json.dumps(redacted_idx, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        for sfile in _safe_session_files(root_path):
            try:
                raw_sess = json.loads(sfile.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw_sess, dict):
                continue
            redacted_sess = _redact_content_tree(raw_sess)
            # Explicitly drop any embedded LLM API key / credentials in saved session configs.
            if isinstance(redacted_sess.get("llm"), dict):
                redacted_sess["llm"].pop("api_key", None)
                if isinstance(redacted_sess["llm"].get("fallback_models"), list):
                    for fb in redacted_sess["llm"]["fallback_models"]:
                        if isinstance(fb, dict):
                            fb.pop("api_key", None)
            payloads[f"sessions/{sfile.name}"] = json.dumps(redacted_sess, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    # Final leak sanity-check against all real secret values in current app_settings.json.
    _assert_no_secrets_leaked(payloads, secret_values)

    files_manifest = [
        {
            "path": arc_name,
            "size": len(payloads[arc_name]),
            "sha256": _sha256_bytes(payloads[arc_name]),
        }
        for arc_name in sorted(payloads.keys())
    ]
    manifest = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "app_version": _get_version(),
        "created_at": _utc_now_iso(),
        "settings_secrets_stripped": True,
        "content_redacted": True,
        "includes_sessions": bool(include_sessions),
        "may_contain_sensitive_user_content": True,
        "files": files_manifest,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("manifest.json", manifest_bytes)
        for arc_name in sorted(payloads.keys()):
            zf.writestr(arc_name, payloads[arc_name])
    zip_bytes = buf.getvalue()

    # Defense-in-depth check on the raw ZIP bytes too.
    for secret in secret_values:
        if _secret_present_in_bytes(secret, zip_bytes):
            raise BackupExportSecurityError("Export aborted: detected a secret value in raw ZIP bytes.")

    download_name = f"nemo-profile-backup-{_utc_stamp()}.zip"
    return zip_bytes, download_name, manifest


def _is_symlink_or_special(info: zipfile.ZipInfo) -> bool:
    # Unix file type bits are stored in upper 16 bits of external_attr when created on Unix (or crafted).
    unix_mode = info.external_attr >> 16
    if unix_mode != 0:
        file_type = stat.S_IFMT(unix_mode)
        if file_type != 0 and file_type != stat.S_IFREG:
            return True
    return False


def _validate_and_read_zip_bytes(zip_bytes: bytes) -> tuple[dict[str, Any], dict[str, bytes]]:
    if not zip_bytes:
        raise BackupValidationError("Archiwum ZIP jest puste.")
    if len(zip_bytes) > MAX_ZIP_UPLOAD_BYTES:
        raise BackupValidationError("Plik backupu przekracza maksymalny rozmiar 100 MB.")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), mode="r")
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError) as exc:
        raise BackupValidationError("Nieprawidłowy lub uszkodzony plik ZIP.") from exc

    with zf:
        infos = zf.infolist()
        if not infos:
            raise BackupValidationError("Archiwum ZIP jest puste.")
        if len(infos) > MAX_ZIP_ENTRIES:
            raise BackupValidationError("Archiwum ZIP zawiera zbyt wiele plików.")

        seen_names: set[str] = set()
        total_extracted = 0
        raw_entries: dict[str, bytes] = {}

        for info in infos:
            if info.flag_bits & 0x1:
                raise BackupValidationError("Szyfrowane wpisy w archiwum ZIP są zabronione.")
            if _is_symlink_or_special(info):
                raise BackupValidationError("Dowiązania symboliczne i pliki specjalne w ZIP są zabronione.")
            if info.is_dir():
                raise BackupValidationError("Katalogi bez jawnego wpisu pliku nie są obsługiwane.")
            name = info.filename
            if name in seen_names:
                raise BackupValidationError("Archiwum ZIP zawiera zduplikowane wpisy.")
            seen_names.add(name)
            if not _is_safe_archive_path(name):
                raise BackupValidationError(f"Niedozwolona ścieżka w archiwum ZIP: {name}")

            # Zip-bomb guard on header metadata.
            if info.file_size < 0 or info.compress_size < 0:
                raise BackupValidationError("Nieprawidłowy rozmiar wpisu w ZIP.")
            if info.file_size > 65536 and info.compress_size == 0:
                raise BackupValidationError("Wykryto podejrzany współczynnik kompresji (zip-bomb).")
            if info.file_size > 65536 and (info.file_size / max(1, info.compress_size)) > MAX_COMPRESSION_RATIO:
                raise BackupValidationError("Wykryto nadmiarowy współczynnik kompresji (zip-bomb).")
            total_extracted += info.file_size
            if total_extracted > MAX_EXTRACTED_BYTES:
                raise BackupValidationError("Rozpakowany rozmiar archiwum przekracza limit 250 MB.")

            # Stream read with hard byte ceiling so forged headers can't bypass limits.
            chunks: list[bytes] = []
            read_total = 0
            remaining_global = MAX_EXTRACTED_BYTES - (total_extracted - info.file_size)
            with zf.open(info, "r") as member:
                while True:
                    chunk = member.read(65536)
                    if not chunk:
                        break
                    read_total += len(chunk)
                    if read_total > remaining_global:
                        raise BackupValidationError("Rozpakowany rozmiar archiwum przekracza limit 250 MB.")
                    if read_total > 65536 and info.compress_size >= 0 and (read_total / max(1, info.compress_size)) > MAX_COMPRESSION_RATIO:
                        raise BackupValidationError("Wykryto nadmiarowy współczynnik kompresji (zip-bomb).")
                    chunks.append(chunk)
            raw_entries[name] = b"".join(chunks)

    if "manifest.json" not in raw_entries:
        raise BackupValidationError("Brak wymaganego pliku manifest.json w archiwum.")

    try:
        manifest = json.loads(raw_entries["manifest.json"].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise BackupValidationError("Plik manifest.json jest uszkodzony.") from exc

    if not isinstance(manifest, dict):
        raise BackupValidationError("Plik manifest.json musi być obiektem JSON.")
    if manifest.get("schema_version") != BACKUP_SCHEMA_VERSION:
        raise BackupValidationError("Nieobsługiwana wersja schematu manifest.json.")
    files_list = manifest.get("files")
    if not isinstance(files_list, list):
        raise BackupValidationError("Pole files w manifest.json musi być listą.")

    archive_files = set(raw_entries.keys()) - {"manifest.json"}
    manifest_paths: set[str] = set()
    for entry in files_list:
        if not isinstance(entry, dict):
            raise BackupValidationError("Nieprawidłowy wpis w manifest.json.")
        fpath = entry.get("path")
        fsize = entry.get("size")
        fsha = entry.get("sha256")
        if not isinstance(fpath, str) or not _is_safe_archive_path(fpath) or fpath == "manifest.json":
            raise BackupValidationError("Nieprawidłowa ścieżka pliku w manifest.json.")
        if fpath in manifest_paths:
            raise BackupValidationError("Zduplikowana ścieżka w manifest.json.")
        if type(fsize) is not int or fsize < 0:
            raise BackupValidationError("Nieprawidłowy rozmiar pliku w manifest.json.")
        if not isinstance(fsha, str) or not re.fullmatch(r"[0-9a-f]{64}", fsha.lower()):
            raise BackupValidationError("Nieprawidłowa suma SHA-256 w manifest.json.")
        if fpath not in raw_entries:
            raise BackupValidationError(f"Brak pliku zadeklarowanego w manifest.json: {fpath}")
        actual = raw_entries[fpath]
        if len(actual) != fsize:
            raise BackupValidationError(f"Niezgodny rozmiar pliku: {fpath}")
        if _sha256_bytes(actual).lower() != fsha.lower():
            raise BackupValidationError(f"Niezgodna suma kontrolna SHA-256 dla pliku: {fpath}")
        manifest_paths.add(fpath)

    extra = archive_files - manifest_paths
    if extra:
        raise BackupValidationError(f"Archiwum zawiera pliki nieujęte w manifest.json: {', '.join(sorted(extra))}")

    # Validate JSON syntax and expected root types for every payload file.
    payloads: dict[str, bytes] = {}
    for fpath in sorted(manifest_paths):
        raw = raw_entries[fpath]
        expected_types = _expected_root_types(fpath)
        if expected_types is None:
            raise BackupValidationError(f"Nieobsługiwany typ pliku w archiwum: {fpath}")
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise BackupValidationError(f"Uszkodzony plik JSON w archiwum: {fpath}") from exc
        if not isinstance(parsed, expected_types):
            raise BackupValidationError(f"Nieprawidłowy typ danych root w pliku: {fpath}")
        payloads[fpath] = raw

    return manifest, payloads


def _cleanup_expired_previews(root: Path | None = None) -> None:
    now = time.time()
    expired_ids: list[str] = []
    with _PREVIEW_LOCK:
        for pid, meta in list(_PREVIEW_REGISTRY.items()):
            if float(meta.get("expires_at") or 0) <= now:
                expired_ids.append(pid)
                _PREVIEW_REGISTRY.pop(pid, None)
                staged = meta.get("path")
                if staged:
                    try:
                        p = Path(staged)
                        if p.exists():
                            p.unlink()
                    except OSError:
                        pass
    if root is not None:
        sdir = _preview_staging_dir(root)
        for p in sdir.glob("*.zip"):
            try:
                if now - p.stat().st_mtime > PREVIEW_TTL_SECONDS:
                    p.unlink()
            except OSError:
                pass


def _count_items(payloads: dict[str, bytes]) -> dict[str, int]:
    sessions = sum(1 for k in payloads if k.startswith("sessions/") and k.endswith(".json"))
    rules = 0
    if "learned_rules.json" in payloads:
        try:
            lr = json.loads(payloads["learned_rules.json"].decode("utf-8"))
            if isinstance(lr, dict) and isinstance(lr.get("rules"), list):
                rules = len(lr["rules"])
        except Exception:
            pass
    memories = 0
    if "memory.json" in payloads:
        try:
            mem = json.loads(payloads["memory.json"].decode("utf-8"))
            if isinstance(mem, list):
                memories = len(mem)
        except Exception:
            pass
    presets = 0
    if "presets.json" in payloads:
        try:
            pr = json.loads(payloads["presets.json"].decode("utf-8"))
            if isinstance(pr, list):
                presets = len(pr)
            elif isinstance(pr, dict):
                presets = len(pr)
        except Exception:
            pass
    automations = 0
    if "automations.json" in payloads:
        try:
            au = json.loads(payloads["automations.json"].decode("utf-8"))
            if isinstance(au, dict) and isinstance(au.get("automations"), list):
                automations = len(au["automations"])
        except Exception:
            pass
    return {
        "sessions": sessions,
        "rules": rules,
        "memories": memories,
        "presets": presets,
        "automations": automations,
    }


def _count_local_items(root: Path) -> dict[str, int]:
    data_dir = root / "data"
    sessions = len(_safe_session_files(root))
    rules = 0
    lp = data_dir / "learned_rules.json"
    if lp.is_file():
        lr = safe_load_json(lp, dict, validator=lambda d: isinstance(d, dict))
        if isinstance(lr, dict) and isinstance(lr.get("rules"), list):
            rules = len(lr["rules"])
    memories = 0
    mem_db = data_dir / "memory.sqlite3"
    if mem_db.is_file() and not mem_db.is_symlink():
        try:
            from app.memory_store import MemoryStore, MemoryStoreError
            try:
                memories = len(MemoryStore(root).export_all())
            except MemoryStoreError:
                memories = 0
        except Exception:
            memories = 0
    else:
        mp = data_dir / "memory.json"
        if mp.is_file() and not mp.is_symlink():
            try:
                mem = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(mem, list):
                    memories = len([x for x in mem if isinstance(x, dict) and str(x.get("text") or "").strip()])
            except Exception:
                memories = 0
    presets = 0
    pp = data_dir / "presets.json"
    if pp.is_file():
        pr = safe_load_json(pp, list, validator=lambda d: isinstance(d, (list, dict)))
        if isinstance(pr, (list, dict)):
            presets = len(pr)
    automations = 0
    ap = data_dir / "automations.json"
    if ap.is_file():
        au = safe_load_json(ap, dict, validator=lambda d: isinstance(d, dict))
        if isinstance(au, dict) and isinstance(au.get("automations"), list):
            automations = len(au["automations"])
    return {
        "sessions": sessions,
        "rules": rules,
        "memories": memories,
        "presets": presets,
        "automations": automations,
    }


def preview_profile_restore(zip_bytes_or_file: bytes | Path | str, root: Path | str) -> dict[str, Any]:
    """Validate an uploaded profile backup ZIP, stage it under a one-time preview_id, and return diff stats."""
    root_path = Path(root)
    _cleanup_expired_previews(root_path)

    if isinstance(zip_bytes_or_file, (bytes, bytearray)):
        zip_bytes = bytes(zip_bytes_or_file)
    else:
        p = Path(zip_bytes_or_file)
        if not p.is_file():
            raise BackupValidationError("Nie znaleziono pliku backupu.")
        if p.stat().st_size > MAX_ZIP_UPLOAD_BYTES:
            raise BackupValidationError("Plik backupu przekracza maksymalny rozmiar 100 MB.")
        zip_bytes = p.read_bytes()

    manifest, payloads = _validate_and_read_zip_bytes(zip_bytes)
    zip_sha256 = _sha256_bytes(zip_bytes)
    preview_id = secrets.token_urlsafe(24)

    memory_restore_report: dict[str, Any] | None = None
    if "memory.json" in payloads:
        from app.memory_store import MemoryValidationError, validate_and_normalize_restore_records
        try:
            mem_raw = json.loads(payloads["memory.json"].decode("utf-8"))
            _, memory_restore_report = validate_and_normalize_restore_records(mem_raw)
        except (UnicodeDecodeError, json.JSONDecodeError, MemoryValidationError) as exc:
            raise BackupValidationError("Nieprawidłowy plik memory.json w archiwum backupu.") from exc

    staging_dir = _preview_staging_dir(root_path)
    staged_path = staging_dir / f"{preview_id}.zip"
    atomic_write_bytes(staged_path, zip_bytes, mode=0o600, keep_backup=False, fsync_dir=True)

    now = time.time()
    with _PREVIEW_LOCK:
        _PREVIEW_REGISTRY[preview_id] = {
            "path": str(staged_path),
            "root": str(root_path.resolve()),
            "zip_sha256": zip_sha256,
            "created_at": now,
            "expires_at": now + PREVIEW_TTL_SECONDS,
        }

    data_dir = root_path / "data"
    to_add: list[str] = []
    to_overwrite: list[str] = []
    for arc_name in sorted(payloads.keys()):
        if arc_name == "memory.json":
            if (data_dir / "memory.sqlite3").exists() or (data_dir / "memory.json").exists():
                to_overwrite.append(arc_name)
            else:
                to_add.append(arc_name)
            continue
        target = data_dir / arc_name
        if target.exists():
            to_overwrite.append(arc_name)
        else:
            to_add.append(arc_name)

    resp: dict[str, Any] = {
        "ok": True,
        "preview_id": preview_id,
        "zip_sha256": zip_sha256,
        "expires_in_seconds": PREVIEW_TTL_SECONDS,
        "sha256_verified": True,
        "manifest": {
            "schema_version": manifest.get("schema_version"),
            "app_version": manifest.get("app_version"),
            "created_at": manifest.get("created_at"),
            "includes_sessions": bool(manifest.get("includes_sessions")),
            "settings_secrets_stripped": bool(manifest.get("settings_secrets_stripped")),
            "content_redacted": bool(manifest.get("content_redacted")),
            "may_contain_sensitive_user_content": bool(manifest.get("may_contain_sensitive_user_content", True)),
            "file_count": len(payloads),
        },
        "conflicts": {
            "add": to_add,
            "overwrite": to_overwrite,
        },
        "counts": {
            "backup": _count_items(payloads),
            "local": _count_local_items(root_path),
        },
        "local_secrets_preserved": True,
        "notice": "Lokalne klucze API, tokeny MCP i kod LAN PIN zostaną zachowane podczas przywracania.",
    }
    if memory_restore_report is not None:
        resp["memory_restore_report"] = memory_restore_report
    return resp


def _create_internal_pre_restore_backup(root: Path) -> Path:
    """Create a private 0o600 internal pre-restore snapshot preserving ALL local secrets, PIN & SQLite memory."""
    bdir = _backups_dir(root)
    stamp = _utc_stamp()
    candidate: Path | None = None
    for idx in range(1000):
        suffix = "" if idx == 0 else f"_{idx}"
        p = bdir / f"pre-restore-{stamp}{suffix}.internal.zip"
        if not p.exists():
            candidate = p
            break
    if candidate is None:
        raise RuntimeError("Could not allocate unique internal pre-restore backup filename.")

    data_dir = root / "data"
    raw_files: dict[str, bytes] = {}
    for fname in sorted(_STATIC_ALLOWED_FILES):
        p = data_dir / fname
        if p.is_file() and not p.is_symlink():
            raw_files[fname] = p.read_bytes()

    # Transactionally consistent snapshot of data/memory.sqlite3 via SQLite online backup API.
    mem_db = data_dir / "memory.sqlite3"
    if mem_db.is_file() and not mem_db.is_symlink():
        from app.memory_store import MemoryStore, MemoryStoreError, cleanup_sqlite_companions
        tmp_snap = bdir / f".mem-snap-{os.getpid()}-{secrets.token_hex(6)}.sqlite3.tmp"
        try:
            MemoryStore(root).create_snapshot_file(tmp_snap)
            raw_files["memory.sqlite3"] = tmp_snap.read_bytes()
        except MemoryStoreError:
            # Fallback to raw bytes only if existing DB is unreadable/corrupt so rollback restores exact prior state.
            raw_files["memory.sqlite3"] = mem_db.read_bytes()
        finally:
            try:
                if tmp_snap.exists():
                    tmp_snap.unlink()
            except OSError:
                pass
            cleanup_sqlite_companions(tmp_snap)

    for sfile in _safe_session_files(root):
        raw_files[f"sessions/{sfile.name}"] = sfile.read_bytes()

    meta = {
        "internal_format": INTERNAL_PRE_RESTORE_FORMAT,
        "created_at": _utc_now_iso(),
        "app_version": _get_version(),
        "files": sorted(raw_files.keys()),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr("__internal_manifest__.json", json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"))
        for arc_name, raw in sorted(raw_files.items()):
            zf.writestr(arc_name, raw)

    atomic_write_bytes(candidate, buf.getvalue(), mode=0o600, keep_backup=False, fsync_dir=True)
    _rotate_internal_pre_restore_backups(bdir)
    return candidate


def _rotate_internal_pre_restore_backups(backups_dir: Path, keep: int = PRE_RESTORE_KEEP_COUNT) -> None:
    backups = sorted(
        backups_dir.glob("pre-restore-*.internal.zip"),
        key=lambda p: (p.stat().st_mtime_ns if p.exists() else 0, p.name),
        reverse=True,
    )
    for stale in backups[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass


def _restore_from_internal_snapshot(root: Path, snapshot_path: Path, written_paths: set[str]) -> None:
    """Restore disk strictly to the pre-restore internal snapshot, removing newly created files."""
    from app.memory_store import cleanup_sqlite_companions, invalidate_verified_cache

    data_dir = root / "data"
    with zipfile.ZipFile(snapshot_path, mode="r") as zf:
        meta = json.loads(zf.read("__internal_manifest__.json").decode("utf-8"))
        original_files = set(meta.get("files") or [])
        for rel in sorted(original_files):
            if rel == "memory.sqlite3":
                raw = zf.read(rel)
                target_db = data_dir / "memory.sqlite3"
                atomic_write_bytes(target_db, raw, mode=0o600, keep_backup=False, fsync_dir=True)
                cleanup_sqlite_companions(target_db)
                invalidate_verified_cache(target_db)
                continue
            if not _is_safe_archive_path(rel) or rel == "manifest.json":
                continue
            raw = zf.read(rel)
            atomic_write_bytes(data_dir / rel, raw, mode=0o600, keep_backup=False, fsync_dir=True)
        for rel in sorted(written_paths - original_files):
            if rel == "memory.sqlite3":
                target_db = data_dir / "memory.sqlite3"
                try:
                    if target_db.exists():
                        target_db.unlink()
                except OSError:
                    pass
                cleanup_sqlite_companions(target_db)
                invalidate_verified_cache(target_db)
                continue
            if not _is_safe_archive_path(rel) or rel == "manifest.json":
                continue
            target = data_dir / rel
            try:
                if target.exists():
                    target.unlink()
            except OSError:
                pass


def _merge_settings_preserving_local_secrets(
    incoming_settings: dict[str, Any],
    local_settings: dict[str, Any],
) -> dict[str, Any]:
    """Merge backup settings onto defaults while strictly preserving local API keys, MCP secrets, and LAN PIN."""
    from app.settings_store import default_settings

    merged = default_settings()
    safe_incoming = sanitize_settings_for_export(incoming_settings)
    local_copy = copy.deepcopy(local_settings) if isinstance(local_settings, dict) else {}

    for k, v in safe_incoming.items():
        if k not in ("llm", "browser", "app_network", "provider", "provider_profiles", "providers", "mcp_servers", "site_filter"):
            merged[k] = copy.deepcopy(v)

    if isinstance(safe_incoming.get("site_filter"), dict):
        merged["site_filter"] = copy.deepcopy(safe_incoming["site_filter"])
    if isinstance(safe_incoming.get("browser"), dict):
        merged["browser"].update(safe_incoming["browser"])

    # app_network: preserve local LAN PIN hash/salt/algo/iterations unconditionally.
    merged_nw = dict(merged.get("app_network") or {})
    if isinstance(local_copy.get("app_network"), dict):
        merged_nw.update(local_copy["app_network"])
    if isinstance(safe_incoming.get("app_network"), dict):
        for k in APP_NETWORK_ALLOWLIST:
            if k in safe_incoming["app_network"]:
                merged_nw[k] = safe_incoming["app_network"][k]
    merged["app_network"] = merged_nw

    # llm: apply non-secret fields, preserve local api_key & fallback_models api_keys.
    local_llm = local_copy.get("llm") if isinstance(local_copy.get("llm"), dict) else {}
    merged_llm = dict(merged.get("llm") or {})
    merged_llm.update(copy.deepcopy(local_llm))
    if isinstance(safe_incoming.get("llm"), dict):
        inc_llm = safe_incoming["llm"]
        for k in LLM_SCALAR_ALLOWLIST:
            if k in inc_llm:
                merged_llm[k] = inc_llm[k]
        if isinstance(inc_llm.get("fallback_chain"), dict):
            merged_llm["fallback_chain"] = copy.deepcopy(inc_llm["fallback_chain"])
        if isinstance(inc_llm.get("fallback_models"), list):
            old_fbs = local_llm.get("fallback_models") if isinstance(local_llm.get("fallback_models"), list) else []
            new_fbs = []
            for item in inc_llm["fallback_models"]:
                if not isinstance(item, dict):
                    continue
                fb = dict(item)
                match = next(
                    (
                        old
                        for old in old_fbs
                        if isinstance(old, dict)
                        and all(old.get(x) == fb.get(x) for x in ("provider", "base_url", "model"))
                    ),
                    {},
                )
                if match.get("api_key"):
                    fb["api_key"] = match["api_key"]
                new_fbs.append(fb)
            merged_llm["fallback_models"] = new_fbs
    if local_llm.get("api_key"):
        merged_llm["api_key"] = local_llm["api_key"]
    merged["llm"] = merged_llm

    # provider_profiles: preserve local api_keys and local-only profiles.
    local_profiles = local_copy.get("provider_profiles") if isinstance(local_copy.get("provider_profiles"), dict) else {}
    merged_profiles = copy.deepcopy(local_profiles)
    if isinstance(safe_incoming.get("provider_profiles"), dict):
        for pid, inc_prof in safe_incoming["provider_profiles"].items():
            old_prof = dict(merged_profiles.get(pid) or {}) if isinstance(merged_profiles.get(pid), dict) else {}
            old_prof.update(copy.deepcopy(inc_prof))
            if isinstance(local_profiles.get(pid), dict) and local_profiles[pid].get("api_key"):
                old_prof["api_key"] = local_profiles[pid]["api_key"]
            merged_profiles[pid] = old_prof
    merged["provider_profiles"] = merged_profiles

    # active provider: preserve local api_key for same template.
    local_provider = local_copy.get("provider") if isinstance(local_copy.get("provider"), dict) else {}
    if isinstance(safe_incoming.get("provider"), dict):
        merged_prov = copy.deepcopy(safe_incoming["provider"])
        active_pid = str(merged_prov.get("template") or "openai_compatible")
        local_prof_key = (local_profiles.get(active_pid) or {}).get("api_key") if isinstance(local_profiles.get(active_pid), dict) else ""
        if local_prof_key:
            merged_prov["api_key"] = local_prof_key
        elif str(local_provider.get("template") or "openai_compatible") == active_pid and local_provider.get("api_key"):
            merged_prov["api_key"] = local_provider["api_key"]
        merged["provider"] = merged_prov
    elif local_provider:
        merged["provider"] = copy.deepcopy(local_provider)

    if isinstance(safe_incoming.get("providers"), list):
        merged["providers"] = copy.deepcopy(safe_incoming["providers"])
    elif isinstance(local_copy.get("providers"), list):
        merged["providers"] = copy.deepcopy(local_copy["providers"])

    # mcp_servers: preserve local headers/env/secret fields by server identity (ignoring scrubbed URL query/userinfo).
    def _mcp_identity(srv: dict[str, Any]) -> tuple[str, str, str, str]:
        from urllib.parse import urlsplit, urlunsplit
        raw_url = str(srv.get("url") or "").strip()
        base_url = raw_url
        if "://" in raw_url:
            try:
                p = urlsplit(raw_url)
                host = p.hostname or ""
                if p.port:
                    host += f":{p.port}"
                base_url = urlunsplit((p.scheme, host, p.path, "", ""))
            except Exception:
                base_url = raw_url
        return (
            str(srv.get("name") or ""),
            str(srv.get("transport") or "stdio"),
            str(srv.get("command") or ""),
            base_url,
        )

    local_mcps = local_copy.get("mcp_servers") if isinstance(local_copy.get("mcp_servers"), list) else []
    if isinstance(safe_incoming.get("mcp_servers"), list):
        new_mcps = []
        for inc_srv in safe_incoming["mcp_servers"]:
            if not isinstance(inc_srv, dict):
                continue
            ident = _mcp_identity(inc_srv)
            match = next(
                (old for old in local_mcps if isinstance(old, dict) and _mcp_identity(old) == ident),
                None,
            )
            merged_srv = copy.deepcopy(inc_srv)
            if isinstance(match, dict):
                for sk, sv in match.items():
                    if sk in ("env", "headers") or is_secret_key(sk):
                        merged_srv[sk] = copy.deepcopy(sv)
            new_mcps.append(merged_srv)
        merged["mcp_servers"] = new_mcps
    elif local_mcps:
        merged["mcp_servers"] = copy.deepcopy(local_mcps)

    return merged


def apply_profile_restore(
    preview_id: str,
    root: Path | str,
    *,
    confirm: bool = False,
    expected_zip_sha256: str | None = None,
    settings_store: Any = None,
    learning_store: Any = None,
    automation_store: Any = None,
    reload_callback: Callable[[], None] | None = None,
    rollback_callback: Callable[[dict[str, Any] | None], None] | None = None,
    write_file_hook: Callable[[str, Path, Any], None] | None = None,
    precheck_callback: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Apply a previously previewed profile backup atomically with pre-restore backup and full rollback."""
    if confirm is not True:
        raise BackupValidationError("Przywracanie wymaga jawnego potwierdzenia (confirm=true).")
    pid = str(preview_id or "").strip()
    if not pid:
        raise BackupValidationError("Brak identyfikatora preview_id.")

    root_path = Path(root)
    now = time.time()
    if precheck_callback is not None:
        precheck_callback()
    with _PREVIEW_LOCK:
        entry = _PREVIEW_REGISTRY.pop(pid, None)
    if not entry:
        raise BackupValidationError("Nieznany lub już wykorzystany preview_id. Wykonaj podgląd ponownie.")

    staged_path = Path(entry["path"])
    try:
        if Path(entry.get("root") or "").resolve() != root_path.resolve():
            raise BackupValidationError("preview_id nie pasuje do bieżącej instancji Nemo.")
        if float(entry.get("expires_at") or 0) <= now:
            raise BackupValidationError("preview_id wygasł. Wykonaj podgląd ponownie.")
        if not staged_path.is_file():
            raise BackupValidationError("Plik podglądu jest niedostępny. Wykonaj podgląd ponownie.")

        zip_bytes = staged_path.read_bytes()
        actual_zip_sha256 = _sha256_bytes(zip_bytes)
        if actual_zip_sha256 != entry.get("zip_sha256"):
            raise BackupValidationError("Plik w stagingu został zmieniony po podglądzie.")
        if expected_zip_sha256 and actual_zip_sha256.lower() != str(expected_zip_sha256).strip().lower():
            raise BackupValidationError("Przekazana suma zip_sha256 nie zgadza się z podglądem.")

        manifest, payloads = _validate_and_read_zip_bytes(zip_bytes)

        from app import session_persist

        with _RESTORE_LOCK, session_persist._INDEX_LOCK:
            l_lock = getattr(learning_store, "_lock", None)
            a_lock = getattr(automation_store, "lock", None)
            if l_lock is not None:
                l_lock.acquire()
            if a_lock is not None:
                a_lock.acquire()
            try:
                # Snapshot RAM state before touching disk so rollback restores both disk AND memory.
                ram_settings_snapshot = copy.deepcopy(settings_store.data) if settings_store is not None else None
                data_dir = root_path / "data"

                # Step 1: Create internal pre-restore snapshot preserving ALL local secrets and LAN PIN.
                pre_restore_path = _create_internal_pre_restore_backup(root_path)

                # Step 2: Prepare merged payloads (preserving local secrets for app_settings.json).
                local_settings_path = data_dir / "app_settings.json"
                if settings_store is not None and isinstance(settings_store.data, dict):
                    local_settings = copy.deepcopy(settings_store.data)
                elif local_settings_path.is_file():
                    local_settings = safe_load_json(local_settings_path, dict, sensitive=True, validator=lambda d: isinstance(d, dict))
                else:
                    local_settings = {}

                parsed_payloads: dict[str, Any] = {}
                for arc_name in sorted(payloads.keys()):
                    parsed = json.loads(payloads[arc_name].decode("utf-8"))
                    if arc_name == "app_settings.json":
                        parsed = _merge_settings_preserving_local_secrets(parsed, local_settings)
                    parsed_payloads[arc_name] = parsed

                # Step 3: Write all files atomically; rollback disk + RAM on any error.
                written_paths: set[str] = set()
                memory_restore_report: dict[str, Any] | None = None
                try:
                    for arc_name in sorted(parsed_payloads.keys()):
                        obj = parsed_payloads[arc_name]
                        if arc_name == "memory.json":
                            from app.memory_store import MemoryStore

                            target_db = data_dir / "memory.sqlite3"
                            written_paths.add("memory.sqlite3")
                            if write_file_hook is not None:
                                write_file_hook(arc_name, target_db, obj)
                            memory_restore_report = MemoryStore(root_path).rebuild_from_records(obj)
                            continue
                        target = data_dir / arc_name
                        written_paths.add(arc_name)
                        if write_file_hook is not None:
                            write_file_hook(arc_name, target, obj)
                        expected_types = _expected_root_types(arc_name) or (dict, list)
                        atomic_write_json(
                            target,
                            obj,
                            mode=0o600,
                            keep_backup=True,
                            fsync_dir=True,
                            validator=lambda d, t=expected_types: isinstance(d, t),
                            indent=None if (arc_name == "sessions_index.json" or arc_name.startswith("sessions/")) else 2,
                            separators=(",", ":") if (arc_name == "sessions_index.json" or arc_name.startswith("sessions/")) else None,
                        )

                    # Invalidate session index cache and reload RAM state.
                    session_persist._INDEX_CACHE.clear()
                    if settings_store is not None and "app_settings.json" in parsed_payloads:
                        settings_store.data = copy.deepcopy(parsed_payloads["app_settings.json"])
                    if reload_callback is not None:
                        reload_callback()
                except Exception:
                    _restore_from_internal_snapshot(root_path, pre_restore_path, written_paths)
                    session_persist._INDEX_CACHE.clear()
                    if settings_store is not None and ram_settings_snapshot is not None:
                        settings_store.data = copy.deepcopy(ram_settings_snapshot)
                    if rollback_callback is not None:
                        rollback_callback(ram_settings_snapshot)
                    raise
            finally:
                if a_lock is not None:
                    a_lock.release()
                if l_lock is not None:
                    l_lock.release()

        result: dict[str, Any] = {
            "ok": True,
            "restored_files": len(payloads),
            "counts": _count_items(payloads),
            "pre_restore_backup": pre_restore_path.name,
            "local_secrets_preserved": True,
            "manifest_created_at": manifest.get("created_at"),
        }
        if memory_restore_report is not None:
            result["memory_restore_report"] = memory_restore_report
        return result
    finally:
        try:
            if staged_path.exists():
                staged_path.unlink()
        except OSError:
            pass
