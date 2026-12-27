"""Regression tests for Stage 2: opt-in storage read, site_filter, and wait visibility."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

import app.server as server
from app import self_healing, site_filter
from app.tools import browser_bidi, browser_cdp
from app.tools.nemo_tools import BrowserEvalJSTool, NemoWebFetch


def _write_settings(root: Path, payload: dict) -> None:
    d = root / "data"
    d.mkdir(parents=True, exist_ok=True)
    (d / "app_settings.json").write_text(json.dumps(payload), encoding="utf-8")


# --- Settings API contract ---


def test_settings_api_persists_storage_read_and_site_filter():
    client = TestClient(server.create_app())
    s0 = client.get("/api/settings").json()
    assert s0["allow_browser_session_storage_read"] is False
    assert s0["site_filter"] == {"mode": "off", "domains": []}

    r = client.post(
        "/api/settings",
        json={
            "allow_browser_session_storage_read": True,
            "site_filter": {
                "mode": "blacklist",
                "domains": ["HTTPS://Example.COM:8443/path", "# comment", "", "sub.blocked.org"],
            },
        },
    )
    assert r.status_code == 200
    s1 = client.get("/api/settings").json()
    assert s1["allow_browser_session_storage_read"] is True
    assert s1["site_filter"] == {"mode": "blacklist", "domains": ["example.com", "sub.blocked.org"]}

    r_bad = client.post("/api/settings", json={"site_filter": {"mode": "invalid_mode", "domains": []}})
    assert r_bad.status_code == 400


# --- Opt-in browser_eval_js cookies/storage read (CDP & BiDi) ---


def test_browser_eval_js_session_storage_opt_in_cdp_and_bidi(tmp_path, monkeypatch):
    # CDP fake manager returning a secret-looking cookie string
    raw_secret = "sid=abcdef123456; token=sk-secret-token-value"

    class FakeCDPMgr:
        async def get_target(self, tab_index=None):
            return {"url": "https://example.com"}

        async def _get_session(self, target):
            return (target, object())

    async def fake_cdp_eval(sess, script, frame_id=None, timeout=10):
        return raw_secret

    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda port=None: FakeCDPMgr())
    monkeypatch.setattr(browser_cdp, "_eval", fake_cdp_eval)
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "cdp", "port": 9223, "kind": "firefox"})

    tool = BrowserEvalJSTool(root=tmp_path)

    # Default (False): blocked!
    res_blocked = asyncio.run(tool.execute(script="return document.cookie"))
    assert not res_blocked.ok
    assert "browser_session_secret_blocked" in (res_blocked.error or "")

    # Opt-in (True): allowed and returned unredacted directly to model
    _write_settings(tmp_path, {"allow_browser_session_storage_read": True})
    res_ok = asyncio.run(tool.execute(script="return document.cookie"))
    assert res_ok.ok
    assert res_ok.output == raw_secret

    # BiDi path: default blocked, opt-in unredacted, exceptions still redacted
    class FakeBiDiClient:
        async def call_function(self, ctx, expr, timeout=15):
            return raw_secret

    class FakeBiDiMgr:
        async def connect(self):
            return FakeBiDiClient()

        async def target(self, idx):
            return {"id": "ctx1"}

    monkeypatch.setattr(browser_bidi, "get_manager", lambda port, app_port=None: FakeBiDiMgr())

    res_bidi_off = asyncio.run(browser_bidi.browser_eval_js_bidi("localStorage.getItem('k')", root=tmp_path, allow_session_storage_read=False))
    assert not res_bidi_off.ok and "browser_session_secret_blocked" in (res_bidi_off.error or "")

    res_bidi_on = asyncio.run(browser_bidi.browser_eval_js_bidi("localStorage.getItem('k')", root=tmp_path, allow_session_storage_read=True))
    assert res_bidi_on.ok and raw_secret in res_bidi_on.output

    # Exception messages MUST still be redacted even when opt-in is enabled.
    class FailingBiDiClient:
        async def call_function(self, ctx, expr, timeout=15):
            raise RuntimeError("boom Cookie: sid=leak123; password=topsecret")

    class FailingBiDiMgr:
        async def connect(self):
            return FailingBiDiClient()

        async def target(self, idx):
            return {"id": "ctx1"}

    monkeypatch.setattr(browser_bidi, "get_manager", lambda port, app_port=None: FailingBiDiMgr())
    res_err = asyncio.run(browser_bidi.browser_eval_js_bidi("document.cookie", root=tmp_path, allow_session_storage_read=True))
    assert not res_err.ok
    assert "topsecret" not in (res_err.error or "")
    assert "leak123" not in (res_err.error or "")


# --- site_filter unit & normalization ---


def test_site_filter_normalization_subdomains_modes_and_live_reload(tmp_path):
    assert site_filter.normalize_domain("# comment") is None
    assert site_filter.normalize_domain("   ") is None
    assert site_filter.normalize_domain("https://Sub.Example.COM:443/foo?a=1#b") == "sub.example.com"
    assert site_filter.normalize_domain("*.Example.org.") == "example.org"

    assert site_filter.domain_matches("example.com", "example.com") is True
    assert site_filter.domain_matches("a.b.example.com", "example.com") is True
    assert site_filter.domain_matches("notexample.com", "example.com") is False

    # Off mode: zero censorship
    assert site_filter.check_url_allowed("https://anything.example", {"mode": "off", "domains": ["anything.example"]}) == (True, "")

    # Blacklist mode
    bl = {"mode": "blacklist", "domains": ["blocked.example"]}
    assert site_filter.check_url_allowed("https://allowed.example", bl)[0] is True
    ok, msg = site_filter.check_url_allowed("https://sub.blocked.example/page", bl, lang="pl")
    assert ok is False and "site_filter_blocked" in msg
    assert site_filter.check_url_allowed("about:blank", bl)[0] is True

    # Whitelist mode (including empty list)
    wl = {"mode": "whitelist", "domains": ["safe.example"]}
    assert site_filter.check_url_allowed("https://docs.safe.example", wl)[0] is True
    ok2, msg2 = site_filter.check_url_allowed("https://other.example", wl, lang="en")
    assert ok2 is False and "site_filter_blocked" in msg2 and "whitelist" in msg2.lower()

    ok_empty, msg_empty = site_filter.check_url_allowed("https://any.example", {"mode": "whitelist", "domains": []}, lang="pl")
    assert ok_empty is False and "site_filter_blocked" in msg_empty

    # Live reload without restart
    _write_settings(tmp_path, {"site_filter": {"mode": "off", "domains": []}})
    assert site_filter.check_url_allowed("https://dyn.example", root=tmp_path)[0] is True
    _write_settings(tmp_path, {"site_filter": {"mode": "blacklist", "domains": ["dyn.example"]}})
    assert site_filter.check_url_allowed("https://dyn.example", root=tmp_path)[0] is False


# --- Enforcement in CDP, BiDi, and web_fetch (including redirects) ---


def test_site_filter_enforced_in_cdp_bidi_and_webfetch_redirects(tmp_path, monkeypatch):
    _write_settings(tmp_path, {"site_filter": {"mode": "blacklist", "domains": ["evil.example"]}})

    # CDP open_tab and navigate block BEFORE calling manager
    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda port=None: (_ for _ in ()).throw(AssertionError("must not call CDP")))
    r_open = asyncio.run(browser_cdp.BrowserOpenTab(root=tmp_path).execute(url="https://sub.evil.example/x"))
    r_nav = asyncio.run(browser_cdp.BrowserNavigate(root=tmp_path).execute(url="https://evil.example/y"))
    assert not r_open.ok and "site_filter_blocked" in (r_open.error or "")
    assert not r_nav.ok and "site_filter_blocked" in (r_nav.error or "")

    # BiDi open_tab and navigate block BEFORE connecting to browser
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "bidi", "port": 9223, "kind": "firefox"})
    dispatcher = browser_bidi.BiDiDispatcher(root=tmp_path)
    monkeypatch.setattr(browser_bidi, "get_manager", lambda port, app_port=None: (_ for _ in ()).throw(AssertionError("must not call BiDi")))
    r_b_open = asyncio.run(dispatcher.execute("browser_open_tab", url="https://evil.example/a"))
    assert not r_b_open.ok and "site_filter_blocked" in (r_b_open.error or "")

    class FakeBiDiClient:
        async def command(self, method, params, timeout=15):
            raise AssertionError(f"must not navigate blocked URL: {method} {params}")

    async def fake_state(tab_index=None):
        return (SimpleNamespace(snapshots={}, fingerprints={}, fingerprint_history={}, revisions={}, _last_url={}), FakeBiDiClient(), {"id": "c1"}, "c1")

    monkeypatch.setattr(browser_bidi, "get_manager", lambda port, app_port=None: object())
    monkeypatch.setattr(dispatcher, "_state", fake_state)
    r_b_nav = asyncio.run(dispatcher.execute("browser_navigate", url="https://sub.evil.example/b"))
    assert not r_b_nav.ok and "site_filter_blocked" in (r_b_nav.error or "")

    # web_fetch blocks initial URL and redirect hops
    import nanomuse.tools.web as web_mod
    monkeypatch.setattr(web_mod, "_is_private_host", lambda host: False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "good.example":
            return httpx.Response(302, headers={"Location": "https://sub.evil.example/secret"})
        raise AssertionError(f"must not fetch blocked redirect target {request.url}")

    fetch_tool = NemoWebFetch(root=tmp_path, transport=httpx.MockTransport(handler))
    r_init = asyncio.run(fetch_tool.execute(url="https://evil.example/direct"))
    assert not r_init.ok and "site_filter_blocked" in (r_init.error or "")

    r_redir = asyncio.run(fetch_tool.execute(url="https://good.example/start"))
    assert not r_redir.ok and "site_filter_blocked" in (r_redir.error or "")


def test_self_healing_marks_site_filter_blocked_non_retryable():
    sess = SimpleNamespace()
    blocked_args = {"url": "https://evil.example"}
    other_args = {"url": "https://allowed.example"}
    info = self_healing.record_tool_error(sess, "browser_navigate", blocked_args, "site_filter_blocked: blocked")
    assert info.error_type == "site_filter_blocked"
    assert info.retryable is False
    allowed, reason = self_healing.should_allow_retry(sess, "browser_navigate", blocked_args)
    assert allowed is False and "site_filter" in (reason or "").lower()
    # Different domain remains allowed!
    allowed_other, _ = self_healing.should_allow_retry(sess, "browser_navigate", other_args)
    assert allowed_other is True
    feedback = self_healing.build_healing_feedback(info)
    assert "FILTR STRON" in feedback


# --- browser_wait / browser_wait_for_text real visibility checks ---


def test_browser_wait_scripts_check_display_visibility_opacity_and_layout_box():
    cdp_wait_js = browser_cdp.BrowserWait()._build_wait_script("#target", "visible", None)
    for token in ("display !== 'none'", "visibility !== 'hidden'", "opacity", "offsetParent === null", "getClientRects().length === 0"):
        assert token in cdp_wait_js

    cdp_src = Path("app/tools/browser_cdp.py").read_text(encoding="utf-8")
    assert "createTreeWalker(root, NodeFilter.SHOW_TEXT)" in cdp_src
    bidi_src = Path("app/tools/browser_bidi.py").read_text(encoding="utf-8")
    assert "createTreeWalker(root,NodeFilter.SHOW_TEXT)" in bidi_src
    assert "parseFloat(st.opacity||'1')>0" in bidi_src
    assert "e.offsetParent===null&&e.getClientRects().length===0" in bidi_src
