"""Backend tests for human provider errors, DNS rebinding/SSRF guard, origin-bound keys, and onboarding API."""
from __future__ import annotations

import asyncio
import hashlib
import http.client
import io
import json
import socket
import ssl
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import onboarding, server
from app.error_utils import format_provider_error_human
from app.settings_store import AppSettings, default_settings


def _make_client(tmp_path: Path, monkeypatch, settings_data: dict | None = None, *, client_host: str = "127.0.0.1"):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    cfg_path = data / "app_settings.json"
    if settings_data is not None:
        cfg_path.write_text(json.dumps(settings_data), encoding="utf-8")
    store = AppSettings(cfg_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "settings_store", store)
    monkeypatch.setenv("NEMO_SKIP_BROWSER", "1")
    app = server.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=(client_host, 51000))
    return app, client, store


def test_human_provider_error_classifier_pl_en_and_redaction():
    secret = "nvapi-SUPERSECRETKEY1234567890"
    cases = [
        (401, "auth_invalid"),
        (402, "billing_empty"),
        (404, "model_not_found"),
        (429, "rate_limited"),
        (503, "server_error"),
        (ConnectionRefusedError(f"Connection refused with {secret}"), "connection_refused"),
        (socket.gaierror("Name or service not known"), "dns_error"),
        (TimeoutError("timed out"), "timeout"),
        (ssl.SSLError("certificate verify failed"), "tls_error"),
        ("ssrf_blocked: blocked_ip:169.254.169.254", "ssrf_blocked"),
        ("key_origin_mismatch: cloud_preset_url_changed", "key_origin_mismatch"),
    ]
    for exc_or_status, expected_code in cases:
        pl = format_provider_error_human(exc_or_status, provider="ollama", lang="pl", retry_after=12)
        en = format_provider_error_human(exc_or_status, provider="ollama", lang="en", retry_after=12)
        assert pl["code"] == expected_code
        assert en["code"] == expected_code
        assert pl["title"] and pl["message"] and en["title"] and en["message"]
        assert secret not in pl["technical_detail"] and secret not in en["technical_detail"]
        if expected_code == "rate_limited":
            assert "12" in pl["message"] and "12" in en["message"]

    class _ToolErr(Exception):
        status_code = 400

    te = format_provider_error_human(_ToolErr(f"tools is not supported Authorization: Bearer {secret}"), lang="en")
    assert te["code"] == "tool_calling_unsupported"
    assert secret not in te["technical_detail"]


def test_saved_key_strictly_bound_to_origin_zero_http_requests(tmp_path, monkeypatch):
    saved_key = "nvapi-STOREDCLOUDKEY9876543210"
    cfg = default_settings()
    cfg["llm"]["provider"] = "nvidia"
    cfg["llm"]["base_url"] = "https://integrate.api.nvidia.com/v1"
    cfg["llm"]["api_key"] = saved_key
    cfg["provider_profiles"] = {
        "nvidia": {
            "template": "nvidia",
            "base_url": "https://integrate.api.nvidia.com/v1",
            "api_key": saved_key,
            "model": "meta/llama-3.1-8b-instruct",
        }
    }
    _app, client, store = _make_client(tmp_path, monkeypatch, cfg)

    http_calls = []
    monkeypatch.setattr(onboarding, "_pinned_http_post_json", lambda **kw: (http_calls.append(kw), (200, {}, b"{}"))[1])

    # 1. Changed host / scheme / port on cloud preset with empty or masked key -> 400 key_origin_mismatch & 0 HTTP calls.
    bad_requests = [
        {"provider": "nvidia", "base_url": "https://evil.example/v1", "model": "m", "api_key": ""},
        {"provider": "nvidia", "base_url": "https://evil.example/v1", "model": "m", "api_key": "__NEMO_SECRET_STORED__"},
        {"provider": "nvidia", "base_url": "http://integrate.api.nvidia.com/v1", "model": "m", "api_key": ""},
        {"provider": "nvidia", "base_url": "https://integrate.api.nvidia.com:8443/v1", "model": "m", "api_key": ""},
        {"provider": "openai_compatible", "base_url": "https://api.example.com/v1", "model": "m", "api_key": ""},
        {"provider": "ollama", "base_url": "http://192.168.1.25:11434/v1", "model": "m", "api_key": "__NEMO_SECRET_STORED__", "allow_local_lan": True},
    ]
    for payload in bad_requests:
        r = client.post("/api/onboarding/test-provider", json=payload)
        assert r.status_code == 400, f"expected 400 for {payload}, got {r.status_code} {r.text}"
        assert r.json()["error"] == "key_origin_mismatch"
    assert http_calls == []

    # 2. Same protection on POST /api/onboarding/complete.
    r_comp_bad = client.post(
        "/api/onboarding/complete",
        json={"action": "completed", "provider": "nvidia", "base_url": "https://attacker.example/v1", "model": "m", "api_key": ""},
    )
    assert r_comp_bad.status_code == 400
    assert r_comp_bad.json()["error"] == "key_origin_mismatch"
    assert store.data["llm"]["base_url"] == "https://integrate.api.nvidia.com/v1"
    assert store.data["llm"]["api_key"] == saved_key


def test_dns_rebinding_pins_validated_public_ip_with_host_and_sni(monkeypatch):
    resolve_count = {"n": 0}

    def fake_getaddrinfo(host, port, family=0, type=0):
        resolve_count["n"] += 1
        # 1st lookup returns public IP; any subsequent lookup flips to private loopback!
        ip = "93.184.216.34" if resolve_count["n"] == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    connect_targets: list[tuple[str, int]] = []
    sni_hosts: list[str] = []
    sent_headers: dict[str, str] = {}

    class _FakeResp:
        status = 200
        def getheaders(self):
            return [("Content-Type", "application/json")]
        def read(self, n=-1):
            if getattr(self, "_done", False):
                return b""
            self._done = True
            return json.dumps({"choices": [{"message": {"tool_calls": [{"id": "1", "function": {"name": "ping_check", "arguments": "{}"}}]}}]}).encode("utf-8")

    class _FakeConn:
        def __init__(self, host, port=None, timeout=None):
            self.sock = None
        def putrequest(self, method, path, skip_host=False, skip_accept_encoding=False):
            pass
        def putheader(self, k, v):
            sent_headers[k.lower()] = v
        def endheaders(self, body=None):
            pass
        def getresponse(self):
            return _FakeResp()
        def close(self):
            pass

    class _FakeSSLContext:
        check_hostname = False
        verify_mode = None
        def wrap_socket(self, sock, server_hostname=None):
            assert self.check_hostname is True
            assert self.verify_mode == ssl.CERT_REQUIRED
            sni_hosts.append(server_hostname)
            return sock

    monkeypatch.setattr(onboarding.socket, "getaddrinfo", fake_getaddrinfo)
    monkeypatch.setattr(onboarding.socket, "create_connection", lambda addr, timeout=None: (connect_targets.append(addr), object())[1])
    monkeypatch.setattr(onboarding.ssl, "create_default_context", lambda: _FakeSSLContext())
    monkeypatch.setattr(onboarding.http.client, "HTTPConnection", _FakeConn)

    res = asyncio.run(
        onboarding.run_provider_probe(
            default_settings(),
            provider="openai_compatible",
            base_url="https://rebinding.example/v1",
            model="test-model",
            api_key="sk-EPHEMERAL1234567890",
            lang="en",
        )
    )
    assert res["ok"] is True
    assert res["connection_ok"] is True
    assert res["tool_calling_status"] == "confirmed"
    assert resolve_count["n"] == 1
    assert connect_targets == [("93.184.216.34", 443)]
    assert sni_hosts == ["rebinding.example"]
    assert sent_headers["host"] == "rebinding.example"
    assert sent_headers["authorization"] == "Bearer sk-EPHEMERAL1234567890"


def test_ssrf_url_dns_and_redirect_policies(monkeypatch):
    bad_urls = [
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "https://user:pass@example.com/v1",
        "https://example.com/v1\r\nX-Inject: 1",
        "https://example.com/v1#frag",
        "http://169.254.169.254/latest/meta-data",
        "http://[fe80::1]/v1",
        "http://0.0.0.0:11434/v1",
        "http://100.64.0.1/v1",
        "http://[::ffff:127.0.0.1]:11434/v1",
    ]
    for url in bad_urls:
        with pytest.raises(onboarding.OnboardingProbeError) as exc:
            s, h, p, _path, _hh = onboarding.parse_and_validate_url(url)
            onboarding.resolve_and_pin_ip(h, p, is_local_provider=True, allow_local_lan=True)
        assert exc.value.code == "ssrf_blocked"

    # Cloud preset with allow_local_url=True MUST still reject loopback / RFC1918.
    with pytest.raises(onboarding.OnboardingProbeError):
        onboarding.resolve_and_pin_ip("127.0.0.1", 8080, is_local_provider=False, allow_local_lan=True)
    with pytest.raises(onboarding.OnboardingProbeError):
        onboarding.resolve_and_pin_ip("192.168.1.10", 8080, is_local_provider=False, allow_local_lan=True)

    # Local provider: loopback OK; RFC1918 rejected unless explicit allow_local_lan=True.
    assert onboarding.resolve_and_pin_ip("127.0.0.1", 11434, is_local_provider=True, allow_local_lan=False) == "127.0.0.1"
    with pytest.raises(onboarding.OnboardingProbeError):
        onboarding.resolve_and_pin_ip("192.168.1.10", 11434, is_local_provider=True, allow_local_lan=False)
    assert onboarding.resolve_and_pin_ip("192.168.1.10", 11434, is_local_provider=True, allow_local_lan=True) == "192.168.1.10"

    # Mixed DNS A/AAAA where ANY record is private -> rejected.
    monkeypatch.setattr(
        onboarding.socket,
        "getaddrinfo",
        lambda h, p, family=0, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", p)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", p)),
        ],
    )
    with pytest.raises(onboarding.OnboardingProbeError):
        onboarding.resolve_and_pin_ip("dual.example", 443, is_local_provider=False, allow_local_lan=False)

    # 3xx redirect (even same host with different port/scheme) -> rejected immediately.
    class _RedirectResp:
        status = 302
        def getheaders(self):
            return [("Location", "https://example.com:8443/v1/chat/completions")]

    class _RedirConn:
        def __init__(self, host, port=None, timeout=None): self.sock = None
        def putrequest(self, *a, **kw): pass
        def putheader(self, *a, **kw): pass
        def endheaders(self, body=None): pass
        def getresponse(self): return _RedirectResp()
        def close(self): pass

    monkeypatch.setattr(onboarding.socket, "create_connection", lambda addr, timeout=None: object())
    monkeypatch.setattr(onboarding.http.client, "HTTPConnection", _RedirConn)
    with pytest.raises(onboarding.OnboardingProbeError) as exc:
        onboarding._pinned_http_post_json(
            scheme="http", orig_host="example.com", port=80, host_header="example.com",
            pinned_ip="93.184.216.34", path="/v1/chat/completions", headers={}, body_bytes=b"{}",
        )
    assert exc.value.code == "ssrf_blocked"


def test_probe_single_request_3_states_size_cap_ephemeral_key_and_rate_limit(tmp_path, monkeypatch):
    _app, client, store = _make_client(tmp_path, monkeypatch, None)
    monkeypatch.setattr(onboarding, "resolve_and_pin_ip", lambda *a, **kw: "93.184.216.34")
    calls = []
    mode = {"state": "confirmed"}

    def fake_post(**kw):
        calls.append(kw)
        if mode["state"] == "confirmed":
            body = json.dumps({"choices": [{"message": {"tool_calls": [{"id": "c1", "function": {"name": "ping_check", "arguments": "{}"}}]}}]}).encode()
            return 200, {}, body
        if mode["state"] == "not_confirmed":
            return 200, {}, json.dumps({"choices": [{"message": {"content": "hello"}}]}).encode()
        if mode["state"] == "oversize":
            raise onboarding.OnboardingProbeError("server_error", "response_exceeded_256kb_limit", 502)
        return 401, {}, b'{"error":{"message":"invalid api key"}}'

    monkeypatch.setattr(onboarding, "_pinned_http_post_json", fake_post)
    ephemeral_key = "sk-EPHEMERALTESTKEY999999999"

    r1 = client.post("/api/onboarding/test-provider", json={"provider": "openai", "model": "gpt-4o-mini", "api_key": ephemeral_key})
    assert r1.status_code == 200 and r1.json()["connection_ok"] is True and r1.json()["tool_calling_status"] == "confirmed"
    assert len(calls) == 1
    assert ephemeral_key not in json.dumps(store.data)
    assert not (tmp_path / "data" / "app_settings.json").exists()

    mode["state"] = "not_confirmed"
    r2 = client.post("/api/onboarding/test-provider", json={"provider": "openai", "model": "gpt-4o-mini", "api_key": ephemeral_key})
    assert r2.status_code == 200 and r2.json()["connection_ok"] is True and r2.json()["tool_calling_status"] == "not_confirmed"

    mode["state"] = "error"
    r3 = client.post("/api/onboarding/test-provider", json={"provider": "openai", "model": "gpt-4o-mini", "api_key": ephemeral_key})
    assert r3.status_code == 200 and r3.json()["connection_ok"] is False and r3.json()["tool_calling_status"] == "error"
    assert r3.json()["human_error"]["code"] == "auth_invalid"

    # Rate limit triggers 429 + Retry-After after 8 requests in 60 s.
    got_429 = None
    for _ in range(10):
        resp = client.post("/api/onboarding/test-provider", json={"provider": "openai", "model": "gpt-4o-mini", "api_key": ephemeral_key})
        if resp.status_code == 429:
            got_429 = resp
            break
    assert got_429 is not None and "retry-after" in {k.lower() for k in got_429.headers}


def test_onboarding_existing_user_protection_minimal_status_complete_and_lan_pin(tmp_path, monkeypatch):
    # 1. Fresh profile -> needs_onboarding == True, minimal fields only (no paths/IPs).
    app, client, store = _make_client(tmp_path, monkeypatch, None)
    st = client.get("/api/onboarding/status")
    assert st.status_code == 200
    body = st.json()
    assert body["needs_onboarding"] is True
    assert body["onboarding_status"] == "pending"
    assert set(body.keys()) == {
        "ok", "needs_onboarding", "onboarding_status", "ui_language", "has_api_key",
        "active_provider", "active_model", "browser_available", "browser_engine",
        "sandbox_status", "lan_enabled", "pin_set", "pin_editable",
    }
    assert str(tmp_path) not in json.dumps(body)

    # 2. restore_in_progress -> 409 on complete.
    app.state.restore_in_progress = True
    try:
        r409 = client.post("/api/onboarding/complete", json={"action": "skipped"})
        assert r409.status_code == 409
    finally:
        app.state.restore_in_progress = False

    # 3. Complete with skipped + unknown field ignored.
    r_skip = client.post("/api/onboarding/complete", json={"action": "skipped", "ui_language": "en", "evil_injected": True})
    assert r_skip.status_code == 200 and r_skip.json()["onboarding_status"] == "skipped"
    assert "evil_injected" not in store.data
    assert client.get("/api/onboarding/status").json()["needs_onboarding"] is False

    # 4. Existing user without onboarding_completed (local Ollama + saved session) -> needs_onboarding == False.
    old_dir = tmp_path / "existing"
    old_data = old_dir / "data"
    (old_data / "sessions").mkdir(parents=True, exist_ok=True)
    (old_data / "sessions" / "s1.json").write_text("{}", encoding="utf-8")
    old_cfg = default_settings()
    old_cfg.pop("onboarding_completed", None)
    old_cfg.pop("onboarding_status", None)
    old_cfg["llm"]["provider"] = "ollama"
    _app2, client2, _store2 = _make_client(old_dir, monkeypatch, old_cfg)
    assert client2.get("/api/onboarding/status").json()["needs_onboarding"] is False

    # 5. LAN PIN protection -> 401 for unauthenticated LAN client.
    lan_dir = tmp_path / "lan"
    pin_salt = "bb" * 16
    pin_hash = hashlib.pbkdf2_hmac("sha256", b"1357", bytes.fromhex(pin_salt), 100000).hex()
    lan_cfg = default_settings()
    lan_cfg["app_network"].update({"lan_enabled": True, "pin_salt": pin_salt, "pin_hash": pin_hash, "pin_hash_algo": "pbkdf2_sha256", "pin_iterations": 100000})
    _app3, lan_client, _store3 = _make_client(lan_dir, monkeypatch, lan_cfg, client_host="192.168.1.99")
    assert lan_client.get("/api/onboarding/status").status_code == 401
    assert lan_client.post("/api/onboarding/complete", json={"action": "skipped"}).status_code == 401
    assert lan_client.post("/api/onboarding/test-provider", json={"provider": "openai", "model": "x"}).status_code == 401


def test_onboarding_ui_accessibility_i18n_and_key_safety():
    import re

    root = Path(__file__).resolve().parent.parent
    html = (root / "app/ui.html").read_text(encoding="utf-8")
    css = (root / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    js = (root / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    i18n = (root / "app/static/nemo_i18n.js").read_text(encoding="utf-8")
    sw = (root / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    pal = (root / "app/static/nemo_command_palette.js").read_text(encoding="utf-8")

    # Active SW cache bumped to r56.
    assert "const CACHE='nemo-shell-v1.5.2-r56';" in sw
    assert "nemo-shell-v1.5.2-r53" in sw  # retained previous-active cache marker
    assert "20261230-v1.5.2-r56" in html and "20261230-v1.5.2-r56" in sw

    # Accessible modal structure + restart button + command palette entry.
    assert 'id="nemoOnboardingModal"' in html
    assert 'role="dialog" aria-modal="true" aria-labelledby="onbDialogTitle"' in html
    assert 'id="nemoOnboardingRestartBtn"' in html
    assert "cmd_open_onboarding" in pal

    # Zero duplicate HTML IDs across app/ui.html.
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids)), f"Duplicate IDs: {[x for x in set(ids) if ids.count(x) > 1]}"

    # Zero backdrop-filter in onboarding CSS; 16px mobile inputs + light theme rules present.
    onb_css = css.split("/* Onboarding wizard modal", 1)[1]
    assert "backdrop-filter" not in onb_css.lower()
    assert "font-size:16px!important" in onb_css
    assert '[data-theme="light"] .nemo-onb-modal' in onb_css

    # Strict API key hygiene in onboarding JS block: never touches localStorage/sessionStorage/console; clears input on close.
    onb_js = js.split("function initOnboardingWizard()", 1)[1]
    assert "localStorage" not in onb_js
    assert "sessionStorage" not in onb_js
    assert "console." not in onb_js
    assert "apiKeyInput.value=''" in onb_js
    assert "e.key==='Escape'" in onb_js and "e.key==='Tab'" in onb_js
    assert "prevFocus.focus" in onb_js

    # 100% PL/EN parity for all onboarding & command palette keys we added.
    pl_part, en_part = i18n.split("var EN = {", 1)
    pl_keys = set(re.findall(r"\b(onb_[a-z0-9_]+|cmd_open_onboarding):", pl_part))
    en_keys = set(re.findall(r"\b(onb_[a-z0-9_]+|cmd_open_onboarding):", en_part))
    assert pl_keys and pl_keys == en_keys, f"PL/EN mismatch: only_pl={pl_keys - en_keys}, only_en={en_keys - pl_keys}"



def test_r53_onboarding_hidden_controls_and_backup_dirty_state_exclusion():
    root = Path(__file__).resolve().parents[1]
    css = (root / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    html = (root / "app/ui.html").read_text(encoding="utf-8")
    assert "#nemoOnboardingModal [hidden]{display:none!important}" in css
    assert ".nemo-onb-check[hidden]{display:none!important}" in css
    assert "e.target.closest('#nemoBackupSettings')" in html


def test_r53_github_rate_limit_is_human_localized_and_i18n_keys_match():
    import re
    root = Path(__file__).resolve().parents[1]
    i18n = (root / "app/static/nemo_i18n.js").read_text(encoding="utf-8")
    html = (root / "app/ui.html").read_text(encoding="utf-8")
    def keys(block):
        return set(re.findall(r"^\s*([A-Za-z0-9_]+):\s*", block, re.M))
    pl = i18n.split("var PL = {", 1)[1].split("\n  };", 1)[0]
    en = i18n.split("var EN = {", 1)[1].split("\n  };", 1)[0]
    assert keys(pl) == keys(en), f"PL-only={sorted(keys(pl)-keys(en))}; EN-only={sorted(keys(en)-keys(pl))}"
    assert "update_rate_limit" in keys(pl) and "update_rate_limit" in keys(en)
    assert "rate.?limit" in html and "update_rate_limit" in html
    assert "const label=(next==='en'?'Interface language':'Język interfejsu')" in html
