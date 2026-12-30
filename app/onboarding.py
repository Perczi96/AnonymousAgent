"""First-run onboarding status, allowlisted completion, and hardened SSRF/anti-rebinding provider probe."""
from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any

from app.error_utils import format_provider_error_human, sanitize_error

CLOUD_PROVIDER_PRESETS: dict[str, str] = {
    "pollinations": "https://gen.pollinations.ai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "google": "https://generativelanguage.googleapis.com/v1beta/openai",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "nvidia": "https://integrate.api.nvidia.com/v1",
    "cerebras": "https://api.cerebras.ai/v1",
    "xai": "https://api.x.ai/v1",
    "together": "https://api.together.xyz/v1",
}
LOCAL_PROVIDER_PRESETS: dict[str, str] = {
    "ollama": "http://127.0.0.1:11434/v1",
    "lmstudio": "http://127.0.0.1:1234/v1",
}
ALL_KNOWN_PROVIDERS = frozenset({*CLOUD_PROVIDER_PRESETS, *LOCAL_PROVIDER_PRESETS, "openai_compatible", "custom"})
_PLACEHOLDER_KEYS = frozenset({"", "***", "****", "••••", "__NEMO_SECRET_STORED__", "[REDACTED]"})
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

TEST_MAX_RESPONSE_BYTES = 256 * 1024  # 256 KB streaming cap
TEST_TIMEOUT_SECONDS = 18.0
TEST_MAX_TOKENS = 256
RATE_LIMIT_MAX_CALLS = 8
RATE_LIMIT_WINDOW_SECONDS = 60.0


class OnboardingProbeError(Exception):
    def __init__(self, code: str, detail: str = "", status_code: int = 400, retry_after: int | None = None):
        super().__init__(detail or code)
        self.code = code
        self.detail = sanitize_error(detail or code, 400)
        self.status_code = status_code
        self.retry_after = retry_after


class ProviderTestRateLimiter:
    """Simple per-client sliding window rate limiter for provider probes."""

    def __init__(self, max_calls: int = RATE_LIMIT_MAX_CALLS, window_s: float = RATE_LIMIT_WINDOW_SECONDS):
        self.max_calls = max_calls
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = {}

    def check(self, client_key: str) -> tuple[bool, int]:
        now = time.monotonic()
        q = self._hits.setdefault(client_key or "local", deque())
        cutoff = now - self.window_s
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= self.max_calls:
            retry_after = max(1, int(round(self.window_s - (now - q[0]))))
            return False, retry_after
        q.append(now)
        if len(self._hits) > 512:
            for k in list(self._hits):
                dq = self._hits[k]
                while dq and dq[0] <= cutoff:
                    dq.popleft()
                if not dq:
                    self._hits.pop(k, None)
        return True, 0


def is_masked_or_empty_key(value: Any) -> bool:
    return str(value or "").strip() in _PLACEHOLDER_KEYS


def normalize_provider_id(provider: Any) -> str:
    p = str(provider or "").strip().lower()
    if p == "custom":
        return "openai_compatible"
    return p


def canonical_preset_url(provider: str) -> str | None:
    p = normalize_provider_id(provider)
    return CLOUD_PROVIDER_PRESETS.get(p) or LOCAL_PROVIDER_PRESETS.get(p)


def parse_and_validate_url(raw_url: str) -> tuple[str, str, int, str, str]:
    """Validate URL syntax and return (scheme, host, port, path, host_header)."""
    url = str(raw_url or "").strip()
    if not url or _CONTROL_RE.search(url) or any(ch.isspace() for ch in url):
        raise OnboardingProbeError("ssrf_blocked", "invalid_or_control_chars_in_url", 400)
    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise OnboardingProbeError("ssrf_blocked", f"unsupported_scheme:{scheme}", 400)
    if parsed.username is not None or parsed.password is not None:
        raise OnboardingProbeError("ssrf_blocked", "userinfo_not_allowed", 400)
    if parsed.fragment:
        raise OnboardingProbeError("ssrf_blocked", "fragment_not_allowed", 400)
    host = (parsed.hostname or "").strip().rstrip(".").lower()
    if not host:
        raise OnboardingProbeError("ssrf_blocked", "missing_host", 400)
    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise OnboardingProbeError("ssrf_blocked", f"invalid_port:{exc}", 400) from exc
    if not (1 <= port <= 65535):
        raise OnboardingProbeError("ssrf_blocked", "port_out_of_range", 400)
    path = (parsed.path or "").rstrip("/")
    default_port = 443 if scheme == "https" else 80
    display_host = f"[{host}]" if ":" in host else host
    host_header = display_host if port == default_port else f"{display_host}:{port}"
    return scheme, host, port, path, host_header


def normalize_origin(raw_url: str) -> tuple[str, str, int] | None:
    try:
        scheme, host, port, _path, _hh = parse_and_validate_url(raw_url)
        return (scheme, host, port)
    except OnboardingProbeError:
        return None


def _unwrap_ip(ip_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    addr = ipaddress.ip_address(ip_str)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def _check_ip_allowed(
    ip_str: str,
    *,
    is_local_provider: bool,
    allow_local_lan: bool,
) -> None:
    raw_addr = ipaddress.ip_address(ip_str)
    is_v4_mapped = isinstance(raw_addr, ipaddress.IPv6Address) and raw_addr.ipv4_mapped is not None
    addr = _unwrap_ip(ip_str)
    # Link-local, metadata, multicast, and unspecified addresses are ALWAYS blocked.
    if addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        raise OnboardingProbeError("ssrf_blocked", f"blocked_ip:{addr}", 400)
    if isinstance(addr, ipaddress.IPv4Address) and addr in _CGNAT_NET:
        raise OnboardingProbeError("ssrf_blocked", f"blocked_cgnat:{addr}", 400)
    if addr.is_reserved and not addr.is_loopback and not addr.is_private:
        raise OnboardingProbeError("ssrf_blocked", f"blocked_reserved:{addr}", 400)
    if is_v4_mapped and (addr.is_loopback or addr.is_private):
        raise OnboardingProbeError("ssrf_blocked", f"blocked_v4_mapped:{raw_addr}", 400)

    if is_local_provider:
        if addr.is_loopback:
            return
        if addr.is_private and allow_local_lan:
            return
        raise OnboardingProbeError("ssrf_blocked", f"local_policy_blocked:{addr}", 400)

    # Cloud presets and custom endpoints NEVER permit loopback or private addresses.
    if addr.is_loopback or addr.is_private:
        raise OnboardingProbeError("ssrf_blocked", f"private_ip_blocked:{addr}", 400)


def resolve_and_pin_ip(
    host: str,
    port: int,
    *,
    is_local_provider: bool,
    allow_local_lan: bool,
) -> str:
    """Resolve all A/AAAA records via AF_UNSPEC, validate EVERY address, and return the pinned IP."""
    try:
        infos = socket.getaddrinfo(host, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise OnboardingProbeError("dns_error", f"gaierror:{exc}", 400) from exc
    if not infos:
        raise OnboardingProbeError("dns_error", "empty_dns_result", 400)

    validated_ips: list[str] = []
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip_raw = sockaddr[0]
        _check_ip_allowed(ip_raw, is_local_provider=is_local_provider, allow_local_lan=allow_local_lan)
        if ip_raw not in validated_ips:
            validated_ips.append(ip_raw)
    if not validated_ips:
        raise OnboardingProbeError("dns_error", "no_validated_ip", 400)
    return validated_ips[0]


def _saved_profile_origin_and_key(settings_data: dict[str, Any], provider_id: str) -> tuple[tuple[str, str, int] | None, str]:
    llm = settings_data.get("llm") if isinstance(settings_data.get("llm"), dict) else {}
    profiles = settings_data.get("provider_profiles") if isinstance(settings_data.get("provider_profiles"), dict) else {}
    active_p = normalize_provider_id(llm.get("provider"))
    if provider_id in profiles and isinstance(profiles[provider_id], dict):
        prof = profiles[provider_id]
        raw_url = str(prof.get("base_url") or canonical_preset_url(provider_id) or "")
        key = str(prof.get("api_key") or "").strip()
        if key:
            return normalize_origin(raw_url), key
    if active_p == provider_id:
        raw_url = str(llm.get("base_url") or canonical_preset_url(provider_id) or "")
        key = str(llm.get("api_key") or "").strip()
        if key:
            return normalize_origin(raw_url), key
    return None, ""


def resolve_probe_target_and_key(
    settings_data: dict[str, Any],
    *,
    requested_provider: str,
    requested_base_url: str,
    requested_api_key: str,
    allow_local_lan: bool = False,
) -> tuple[str, str, str, bool, bool]:
    """Return (effective_provider, resolved_base_url, effective_api_key, is_local_provider, eff_allow_lan).

    Enforces canonical cloud preset URLs and strict origin binding for saved API keys.
    """
    req_p = normalize_provider_id(requested_provider or "openai_compatible")
    if req_p not in ALL_KNOWN_PROVIDERS:
        req_p = "openai_compatible"

    raw_url = str(requested_base_url or "").strip()
    is_local = req_p in LOCAL_PROVIDER_PRESETS
    eff_allow_lan = bool(allow_local_lan) if is_local else False

    if req_p in CLOUD_PROVIDER_PRESETS:
        canon = CLOUD_PROVIDER_PRESETS[req_p]
        if not raw_url:
            base_url = canon
            effective_provider = req_p
        else:
            c_s, c_h, c_p, c_path, _ = parse_and_validate_url(canon)
            r_s, r_h, r_p, r_path, _ = parse_and_validate_url(raw_url)
            if (r_s, r_h, r_p, r_path) == (c_s, c_h, c_p, c_path):
                base_url = canon
                effective_provider = req_p
            else:
                # Non-canonical URL for a cloud preset becomes custom without auto-using saved preset key.
                base_url = raw_url.rstrip("/")
                effective_provider = "openai_compatible"
                if is_masked_or_empty_key(requested_api_key):
                    raise OnboardingProbeError("key_origin_mismatch", "cloud_preset_url_changed", 400)
    elif is_local:
        base_url = (raw_url or LOCAL_PROVIDER_PRESETS[req_p]).rstrip("/")
        effective_provider = req_p
    else:
        if not raw_url:
            raise OnboardingProbeError("ssrf_blocked", "base_url_required", 400)
        base_url = raw_url.rstrip("/")
        effective_provider = "openai_compatible"

    target_origin = normalize_origin(base_url)
    if target_origin is None:
        raise OnboardingProbeError("ssrf_blocked", "invalid_base_url", 400)

    if not is_masked_or_empty_key(requested_api_key):
        # Ephemeral user-supplied key: used strictly in-memory for this probe.
        return effective_provider, base_url, str(requested_api_key).strip(), is_local, eff_allow_lan

    # Empty or masked key: only reuse a saved key if provider AND normalized origin match exactly.
    if is_local:
        # Never send a saved cloud key to a local/LAN provider.
        saved_origin, saved_key = _saved_profile_origin_and_key(settings_data, effective_provider)
        if saved_key and saved_origin == target_origin and not eff_allow_lan:
            return effective_provider, base_url, saved_key, is_local, eff_allow_lan
        if str(requested_api_key or "").strip() in ("***", "****", "••••", "__NEMO_SECRET_STORED__"):
            if saved_origin != target_origin or eff_allow_lan:
                raise OnboardingProbeError("key_origin_mismatch", "saved_key_origin_mismatch_local", 400)
        return effective_provider, base_url, "", is_local, eff_allow_lan

    # Cloud preset or custom non-local provider with empty/masked key.
    saved_origin, saved_key = _saved_profile_origin_and_key(settings_data, effective_provider)
    if not saved_key or saved_origin != target_origin:
        raise OnboardingProbeError("key_origin_mismatch", "saved_key_origin_mismatch", 400)
    return effective_provider, base_url, saved_key, is_local, eff_allow_lan


def _pinned_http_post_json(
    *,
    scheme: str,
    orig_host: str,
    port: int,
    host_header: str,
    pinned_ip: str,
    path: str,
    headers: dict[str, str],
    body_bytes: bytes,
    timeout_s: float = TEST_TIMEOUT_SECONDS,
    max_response_bytes: int = TEST_MAX_RESPONSE_BYTES,
) -> tuple[int, dict[str, str], bytes]:
    """Perform a single pinned-IP HTTP/HTTPS POST with strict Host header, TLS SNI, no redirects, and size cap."""
    raw_sock = socket.create_connection((pinned_ip, port), timeout=timeout_s)
    sock: socket.socket = raw_sock
    conn: http.client.HTTPConnection | None = None
    try:
        if scheme == "https":
            ssl_ctx = ssl.create_default_context()
            ssl_ctx.check_hostname = True
            ssl_ctx.verify_mode = ssl.CERT_REQUIRED
            sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=orig_host)
        conn = http.client.HTTPConnection(orig_host, port=port, timeout=timeout_s)
        conn.sock = sock
        req_headers = {
            **headers,
            "Host": host_header,
            "Content-Length": str(len(body_bytes)),
            "Connection": "close",
        }
        conn.putrequest("POST", path, skip_host=True, skip_accept_encoding=True)
        for k, v in req_headers.items():
            conn.putheader(k, v)
        conn.endheaders(body_bytes)
        resp = conn.getresponse()
        status = int(resp.status)
        resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        if 300 <= status <= 399:
            # Never follow redirects (even same-host scheme/port changes).
            raise OnboardingProbeError("ssrf_blocked", f"redirect_blocked:{status}", 400)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(16384)
            if not chunk:
                break
            total += len(chunk)
            if total > max_response_bytes:
                raise OnboardingProbeError("server_error", "response_exceeded_256kb_limit", 502)
            chunks.append(chunk)
        return status, resp_headers, b"".join(chunks)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        else:
            try:
                sock.close()
            except Exception:
                pass


async def run_provider_probe(
    settings_data: dict[str, Any],
    *,
    provider: str,
    base_url: str,
    model: str,
    api_key: str,
    allow_local_lan: bool = False,
    lang: str = "pl",
) -> dict[str, Any]:
    """Execute exactly 1 lightweight chat/completions probe with 3-state tool calling detection."""
    clean_model = str(model or "").strip()
    if not clean_model or len(clean_model) > 200 or _CONTROL_RE.search(clean_model):
        return {
            "ok": False,
            "connection_ok": False,
            "tool_calling_status": "error",
            "latency_ms": 0,
            "human_error": format_provider_error_human(
                "model_not_found: invalid model name", provider=provider, lang=lang
            ),
        }

    eff_provider, eff_base_url, eff_key, is_local, eff_allow_lan = resolve_probe_target_and_key(
        settings_data,
        requested_provider=provider,
        requested_base_url=base_url,
        requested_api_key=api_key,
        allow_local_lan=allow_local_lan,
    )
    scheme, orig_host, port, base_path, host_header = parse_and_validate_url(eff_base_url)
    pinned_ip = resolve_and_pin_ip(
        orig_host,
        port,
        is_local_provider=is_local,
        allow_local_lan=eff_allow_lan,
    )
    endpoint_path = (base_path + "/chat/completions") if not base_path.endswith("/chat/completions") else base_path
    if not endpoint_path.startswith("/"):
        endpoint_path = "/" + endpoint_path

    payload = {
        "model": clean_model,
        "messages": [{"role": "user", "content": "Call ping_check now."}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ping_check",
                    "description": "Connectivity probe.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        "temperature": 0,
        "max_tokens": TEST_MAX_TOKENS,
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if eff_key:
        headers["Authorization"] = f"Bearer {eff_key}"

    started = time.perf_counter()
    try:
        status, resp_headers, raw_body = await asyncio.to_thread(
            _pinned_http_post_json,
            scheme=scheme,
            orig_host=orig_host,
            port=port,
            host_header=host_header,
            pinned_ip=pinned_ip,
            path=endpoint_path,
            headers=headers,
            body_bytes=body_bytes,
            timeout_s=TEST_TIMEOUT_SECONDS,
            max_response_bytes=TEST_MAX_RESPONSE_BYTES,
        )
    except OnboardingProbeError:
        raise
    except (ssl.SSLError,) as exc:
        latency = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": False,
            "connection_ok": False,
            "tool_calling_status": "error",
            "latency_ms": latency,
            "human_error": format_provider_error_human(exc, provider=eff_provider, lang=lang),
        }
    except (TimeoutError, socket.timeout) as exc:
        latency = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": False,
            "connection_ok": False,
            "tool_calling_status": "error",
            "latency_ms": latency,
            "human_error": format_provider_error_human(exc, provider=eff_provider, lang=lang),
        }
    except OSError as exc:
        latency = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": False,
            "connection_ok": False,
            "tool_calling_status": "error",
            "latency_ms": latency,
            "human_error": format_provider_error_human(exc, provider=eff_provider, lang=lang),
        }

    latency = int(round((time.perf_counter() - started) * 1000))
    text_body = raw_body.decode("utf-8", errors="replace")

    if 200 <= status < 300:
        tool_status = "not_confirmed"
        try:
            parsed = json.loads(text_body)
            choices = parsed.get("choices") if isinstance(parsed, dict) else None
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message") if isinstance(choices[0], dict) else None
                tcs = msg.get("tool_calls") if isinstance(msg, dict) else None
                if isinstance(tcs, list) and len(tcs) > 0:
                    tool_status = "confirmed"
        except Exception:
            tool_status = "not_confirmed"
        return {
            "ok": True,
            "connection_ok": True,
            "tool_calling_status": tool_status,
            "latency_ms": latency,
            "human_error": None,
        }

    retry_after = resp_headers.get("retry-after")
    err_hint = f"HTTP {status}: {sanitize_error(text_body, 320)}"

    class _ProbeHttpErr(Exception):
        def __init__(self, code: int, msg: str):
            super().__init__(msg)
            self.status_code = code

    return {
        "ok": False,
        "connection_ok": False,
        "tool_calling_status": "error",
        "latency_ms": latency,
        "human_error": format_provider_error_human(
            _ProbeHttpErr(status, err_hint), provider=eff_provider, lang=lang, retry_after=retry_after
        ),
    }


def detect_needs_onboarding(root: Path, settings_data: dict[str, Any], settings_path: Path) -> bool:
    """Protect existing users during upgrades; return True only for genuinely fresh profiles."""
    if bool(settings_data.get("onboarding_completed")):
        return False
    status = str(settings_data.get("onboarding_status") or "pending").lower()
    if status in ("completed", "skipped"):
        return False

    data_dir = root / "data"
    # Existing user data files always suppress onboarding automatically.
    try:
        sess_dir = data_dir / "sessions"
        if sess_dir.is_dir() and any(sess_dir.glob("*.json")):
            return False
    except OSError:
        pass
    # Check SQLite memory store read-only: non-empty or corrupt DB suppresses onboarding;
    # an empty DB created by app startup does not.
    mem_db = data_dir / "memory.sqlite3"
    if mem_db.is_file() and not mem_db.is_symlink():
        import sqlite3
        conn = None
        try:
            uri = mem_db.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            row = conn.execute("SELECT COUNT(*) FROM memories").fetchone()
            if row and int(row[0]) > 0:
                return False
        except Exception:
            # Treat corrupt/incomplete/unreadable DB cautiously as existing user data.
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    for fname in ("sessions_index.json", "learned_rules.json", "memory.json", "automations.json"):
        fp = data_dir / fname
        if fp.is_file():
            try:
                parsed = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed:
                    if fname == "sessions_index.json" and not (parsed.get("sessions") or parsed.get("items")):
                        continue
                    if fname == "learned_rules.json" and not (parsed.get("rules") or parsed.get("proposals")):
                        continue
                    if fname == "automations.json" and not (parsed.get("automations") or parsed.get("items")):
                        continue
                    return False
                if isinstance(parsed, list) and parsed:
                    return False
            except Exception:
                return False

    # Inspect active settings for signs of an existing configuration.
    if settings_path.is_file():
        try:
            raw = json.loads(settings_path.read_text(encoding="utf-8"))
        except Exception:
            raw = None
        if isinstance(raw, dict):
            if "onboarding_completed" not in raw:
                llm = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
                profiles = raw.get("provider_profiles") if isinstance(raw.get("provider_profiles"), dict) else {}
                if str(llm.get("api_key") or "").strip():
                    return False
                if any(isinstance(p, dict) and str(p.get("api_key") or "").strip() for p in profiles.values()):
                    return False
                prov = normalize_provider_id(llm.get("provider"))
                if prov in LOCAL_PROVIDER_PRESETS or (prov and prov != "openai"):
                    return False
                if profiles:
                    return False
                if str(llm.get("model") or "").strip() or str(llm.get("base_url") or "").strip():
                    return False
                if str(raw.get("custom_system_prompt") or "").strip():
                    return False
                sf = raw.get("site_filter") if isinstance(raw.get("site_filter"), dict) else {}
                if str(sf.get("mode") or "off").lower() != "off" or bool(sf.get("domains")):
                    return False
                nw = raw.get("app_network") if isinstance(raw.get("app_network"), dict) else {}
                if bool(nw.get("lan_enabled")) or str(nw.get("pin_hash") or "").strip():
                    return False
                if isinstance(raw.get("mcp_servers"), list) and raw["mcp_servers"]:
                    return False
    return True


def apply_onboarding_completion(
    settings_data: dict[str, Any],
    body: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate and apply strictly allowlisted onboarding completion fields.

    Returns (updated_dict, error_code). Never mutates settings_data if validation fails.
    """
    if not isinstance(body, dict):
        return None, "invalid_body"
    action = str(body.get("action") or "").strip().lower()
    if action not in ("completed", "skipped"):
        return None, "invalid_action"

    updated = json.loads(json.dumps(settings_data))
    updated["onboarding_completed"] = True
    updated["onboarding_status"] = action

    if "ui_language" in body:
        lang = str(body.get("ui_language") or "").strip().lower()
        if lang not in ("pl", "en"):
            return None, "invalid_ui_language"
        updated["ui_language"] = lang

    if action == "skipped":
        return updated, None

    # Optional provider configuration on completed action.
    has_provider_patch = any(k in body for k in ("provider", "model", "base_url", "api_key"))
    if not has_provider_patch:
        return updated, None

    llm = updated.setdefault("llm", {}) if isinstance(updated.get("llm"), dict) else {}
    updated["llm"] = llm
    old_provider = normalize_provider_id(llm.get("provider"))
    old_url = str(llm.get("base_url") or canonical_preset_url(old_provider) or "")
    old_origin = normalize_origin(old_url) if old_url else None
    old_key = str(llm.get("api_key") or "").strip()

    req_provider = normalize_provider_id(body.get("provider") if "provider" in body else old_provider)
    if not req_provider or req_provider not in ALL_KNOWN_PROVIDERS:
        return None, "invalid_provider"

    raw_base = str(body.get("base_url") or "").strip() if "base_url" in body else ""
    is_local = req_provider in LOCAL_PROVIDER_PRESETS
    allow_local_lan = bool(body.get("allow_local_lan")) if is_local else False

    if req_provider in CLOUD_PROVIDER_PRESETS:
        canon = CLOUD_PROVIDER_PRESETS[req_provider]
        if not raw_base:
            eff_provider = req_provider
            eff_base = canon
        else:
            try:
                c_s, c_h, c_p, c_path, _ = parse_and_validate_url(canon)
                r_s, r_h, r_p, r_path, _ = parse_and_validate_url(raw_base)
            except OnboardingProbeError:
                return None, "ssrf_blocked"
            if (r_s, r_h, r_p, r_path) == (c_s, c_h, c_p, c_path):
                eff_provider = req_provider
                eff_base = canon
            else:
                eff_provider = "openai_compatible"
                eff_base = raw_base.rstrip("/")
    elif is_local:
        eff_provider = req_provider
        eff_base = (raw_base or LOCAL_PROVIDER_PRESETS[req_provider]).rstrip("/")
        try:
            _s, h, p, _path, _hh = parse_and_validate_url(eff_base)
            # Validate literal IP policy if host is an IP; skip blocking DNS lookup on offline config save.
            try:
                ipaddress.ip_address(h)
                _check_ip_allowed(h, is_local_provider=True, allow_local_lan=allow_local_lan)
            except ValueError:
                pass
        except OnboardingProbeError:
            return None, "ssrf_blocked"
    else:
        if not raw_base:
            return None, "invalid_base_url"
        try:
            parse_and_validate_url(raw_base)
        except OnboardingProbeError:
            return None, "ssrf_blocked"
        eff_provider = "openai_compatible"
        eff_base = raw_base.rstrip("/")

    new_origin = normalize_origin(eff_base)
    if new_origin is None:
        return None, "ssrf_blocked"

    model_val = str(body.get("model") if "model" in body else llm.get("model") or "").strip()
    if len(model_val) > 200 or _CONTROL_RE.search(model_val):
        return None, "invalid_model"

    raw_api_key = str(body.get("api_key") or "").strip() if "api_key" in body else ""
    origin_changed = (eff_provider != old_provider) or (new_origin != old_origin)

    if not is_masked_or_empty_key(raw_api_key):
        eff_key = raw_api_key
    elif eff_provider in LOCAL_PROVIDER_PRESETS:
        if raw_api_key in ("***", "****", "••••", "__NEMO_SECRET_STORED__") and origin_changed:
            return None, "key_origin_mismatch"
        eff_key = "" if origin_changed else old_key
    else:
        # Cloud or custom: NEVER carry an existing saved key across a changed provider/origin.
        if origin_changed:
            if old_key or raw_api_key in ("***", "****", "••••", "__NEMO_SECRET_STORED__"):
                return None, "key_origin_mismatch"
            eff_key = ""
        else:
            eff_key = old_key

    llm["provider"] = eff_provider
    llm["base_url"] = eff_base
    llm["model"] = model_val
    llm["api_key"] = eff_key

    profiles = updated.setdefault("provider_profiles", {})
    if not isinstance(profiles, dict):
        profiles = {}
        updated["provider_profiles"] = profiles
    prof = dict(profiles.get(eff_provider) or {}) if isinstance(profiles.get(eff_provider), dict) else {}
    prof.update({"template": eff_provider, "base_url": eff_base, "model": model_val, "api_key": eff_key})
    profiles[eff_provider] = prof
    return updated, None
