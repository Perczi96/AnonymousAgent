import asyncio
import json
from types import SimpleNamespace

import pytest

from app.self_healing import (
    classify_error, record_macro_activity, record_tool_error,
    reset_healing_state, reset_stale_element_errors, should_allow_retry,
)
from app.tools.network_tap import browser_eval_session_access_blocked, redact_eval_output
from app.tools.browser_cdp import (
    _parse_browser_element_id as cdp_parse_id,
    _prepare_browser_element_id, _same_element_purpose,
)
from app.tools.browser_bidi import BiDiDispatcher, _parse_browser_element_id as bidi_parse_id


@pytest.mark.parametrize("value", [4, "4", "e4", "E4"])
def test_cdp_and_bidi_accept_numeric_and_ax_element_ids(value):
    assert cdp_parse_id(value) == bidi_parse_id(value) == 4


@pytest.mark.parametrize("value", [None, "e", "e-4", "4x", "0", "e9999999"])
def test_cdp_and_bidi_reject_malformed_element_ids_cleanly(value):
    with pytest.raises(RuntimeError, match="invalid_element_id"):
        cdp_parse_id(value)
    with pytest.raises(RuntimeError, match="invalid_element_id"):
        bidi_parse_id(value)


def test_cdp_ax_e4_rehydrates_backend_node_and_checks_tab_url(monkeypatch):
    import app.tools.browser_cdp as cdp

    async def run():
        async def page_meta(_sess):
            return {"url": "https://example.test/app"}
        monkeypatch.setattr(cdp, "_page_meta", page_meta)

        class FakeSession:
            def __init__(self): self.calls = []
            async def call(self, method, params=None, timeout=None):
                self.calls.append((method, params))
                if method == "DOM.pushNodesByBackendIdsToFrontend":
                    assert params["backendNodeIds"] == [987]
                    return {"nodeIds": [44]}
                if method == "DOM.setAttributeValue":
                    assert params == {"nodeId": 44, "name": "data-nemo-id", "value": "4"}
                    return {}
                raise AssertionError(method)

        mgr = SimpleNamespace(
            _last_target_id="tab-1",
            _ax_element_map={"tab-1": {4: {"backend_node_id": 987, "fingerprint": {"tag": "a", "href": "https://example.test/next"}}}},
            _ax_element_urls={"tab-1": "https://example.test/app"},
        )
        sess = FakeSession()
        assert await _prepare_browser_element_id(sess, mgr, {"id": "tab-1"}, "e4") == 4
        assert [x[0] for x in sess.calls] == ["DOM.pushNodesByBackendIdsToFrontend", "DOM.setAttributeValue"]

        async def other_url(_sess): return {"url": "https://example.test/other"}
        monkeypatch.setattr(cdp, "_page_meta", other_url)
        with pytest.raises(RuntimeError, match="URL karty zmienił się"):
            await _prepare_browser_element_id(sess, mgr, {"id": "tab-1"}, "e4")
        with pytest.raises(RuntimeError, match="nie należy do aktualnego snapshotu AX"):
            await _prepare_browser_element_id(sess, mgr, {"id": "tab-1"}, "e5")

    asyncio.run(run())


def test_bidi_find_and_type_accept_ax_e4(monkeypatch):
    import app.tools.browser_bidi as bidi

    async def run():
        fingerprint = {"tag": "input", "id": "search", "name": "q", "type": "text",
                       "href": "", "aria_label": "Search", "placeholder": "", "role": "", "label": "Search"}
        mgr = SimpleNamespace(fingerprints={"ctx": {4: fingerprint}},
                              fingerprint_history={"ctx": {4: [fingerprint]}},
                              _last_url={"ctx": "https://example.test/app"}, snapshots={}, revisions={})
        monkeypatch.setattr(bidi, "get_manager", lambda *_a, **_k: mgr)
        dispatcher = BiDiDispatcher(app_port=1)
        calls = []
        async def fake_eval(_c, _cid, js, args=None, timeout=12):
            calls.append((js, args))
            if js == "function(){return location.href}":
                return "https://example.test/app"
            if args:
                assert json.loads(args[0])["id"] == "4"
            return {"ok": True, "value": "abc", "expected": "abc", "focused": True,
                    "url": "https://example.test/app", "tag": "input", "visible": True, "disabled": False,
                    "x": 10, "y": 10, "w": 120, "h": 24}
        monkeypatch.setattr(dispatcher, "_eval", fake_eval)
        found = await dispatcher._find(object(), "ctx", element_id="e4")
        assert found["tag"] == "input"
        typed = await dispatcher._type_into_element(object(), "ctx", "e4", "abc")
        assert typed["ok"] is True
        assert any("location.href" in js for js, _ in calls)
    asyncio.run(run())


@pytest.mark.parametrize("script", [
    "document.cookie", "document['cookie']", "window.localStorage.getItem('token')",
    "localStorage.getItem('token')", "sessionStorage['refresh_token']",
    "globalThis.cookieStore.getAll()", "window['sessionStorage'].getItem('x')",
])
def test_browser_eval_blocks_session_store_access(script):
    assert browser_eval_session_access_blocked(script)


@pytest.mark.parametrize("script", [
    "document.title", "document.querySelector('a').href", "document.body.innerText",
    "document.querySelector('button').click()", "document.querySelector('dialog')?.remove()",
])
def test_browser_eval_allows_normal_dom_work(script):
    assert not browser_eval_session_access_blocked(script)


def test_browser_eval_output_redacts_secret_fields_and_token_strings():
    payload = {"title": "MaxAI", "href": "https://example.test/ai-tools",
               "access_token": "secret-access-value", "refresh_token": "secret-refresh-value",
               "nested": {"authorization": "Bearer abc.def.ghi", "cookie": "sid=secret"}}
    safe = redact_eval_output(payload)
    assert safe["title"] == "MaxAI" and safe["href"] == "https://example.test/ai-tools"
    assert safe["access_token"] == safe["refresh_token"] == "[REDACTED]"
    assert safe["nested"]["authorization"] == safe["nested"]["cookie"] == "[REDACTED]"
    raw = redact_eval_output("Bearer abc.def.ghi nvapi-123456789012 ghp_123456789012 github_pat_123456789012 sk-123456789012")
    for secret in ("abc.def.ghi", "nvapi-", "ghp_", "github_pat_", "sk-"):
        assert secret not in raw
    assert "[REDACTED]" in raw
    cookie_header = redact_eval_output("Cookie: sid=private; refresh_token=private-too")
    assert "private" not in cookie_header and "[REDACTED]" in cookie_header
    raw_json = redact_eval_output('{"id_token":"top-secret","title":"ok"}')
    assert "top-secret" not in raw_json and '"title": "ok"' in raw_json


def test_classify_http_and_session_secret_errors_as_permanent():
    not_found = classify_error("web_fetch: HTTP 404 Not Found")
    assert not_found[0] == "http_not_found"
    assert "nie powtarzaj" in not_found[1].lower() and "zmień model" not in not_found[1].lower()
    assert classify_error("HTTP 410 Gone")[0] == "http_not_found"
    assert classify_error("HTTP 401 Unauthorized")[0] == "http_auth_required"
    assert classify_error("HTTP 403 Forbidden")[0] == "http_auth_required"
    assert classify_error("HTTP 429 Too Many Requests")[0] == "http_error"
    assert classify_error("HTTP 503 Service Unavailable")[0] == "http_error"
    assert classify_error("browser_session_secret_blocked: blocked")[0] == "browser_session_secret_blocked"


@pytest.mark.parametrize("message,expected", [
    ("HTTP 404 Not Found", "http_not_found"), ("HTTP 410 Gone", "http_not_found"),
    ("HTTP 401 Unauthorized", "http_auth_required"), ("HTTP 403 Forbidden", "http_auth_required"),
    ("browser_session_secret_blocked", "browser_session_secret_blocked"),
])
def test_permanent_errors_cannot_be_retried(message, expected):
    session = SimpleNamespace()
    info = record_tool_error(session, "web_fetch", {"url": "https://example.test/missing"}, message)
    assert info.error_type == expected and info.retryable is False
    assert should_allow_retry(session, "web_fetch", {"url": "https://example.test/missing"})[0] is False


def test_macro_loop_warns_and_stops_repeated_same_url_navigation():
    session = SimpleNamespace()
    reset_healing_state(session)
    args = {"url": "https://example.test/ai-tools?campaign=1"}
    notices = [record_macro_activity(session, "browser_navigate", args, True) for _ in range(6)]
    assert notices[3] and notices[3].startswith("⚠️")
    assert notices[5] and notices[5].startswith("🛑 STRAŻNIK MAKRO-PĘTLI")


def test_macro_loop_accumulates_404_and_stale_errors_across_snapshot_resets():
    session = SimpleNamespace()
    reset_healing_state(session)
    url = "https://example.test/ai-tools"
    record_macro_activity(session, "browser_read_page", {"url": url}, True)
    notices = []
    for _ in range(4):
        notices.append(record_macro_activity(session, "web_fetch", {"url": url}, False, "HTTP 404"))
        reset_stale_element_errors(session)
    assert notices[-1] and notices[-1].startswith("⚠️")
    for _ in range(2):
        stopped = record_macro_activity(session, "web_fetch", {"url": url}, False, "HTTP 404")
    assert stopped and stopped.startswith("🛑 STRAŻNIK MAKRO-PĘTLI")
    reset_healing_state(session)
    record_macro_activity(session, "browser_read_page", {"url": url}, True)
    stale = [record_macro_activity(session, "browser_click", {"element_id": f"e{i}"}, False, "stale_element_id: changed") for i in range(4)]
    assert stale[-1] and stale[-1].startswith("⚠️")


def test_spa_stable_identity_ignores_sibling_mutations_but_blocks_target_change():
    expected = {"tag": "a", "uuid": "", "href": "https://example.test/ai-tools", "role": "", "type": "", "aria_label": "", "name": ""}
    assert _same_element_purpose(expected, dict(expected))
    assert not _same_element_purpose(expected, dict(expected, href="https://example.test/404"))
    assert not _same_element_purpose(expected, dict(expected, tag="button"))
    button = dict(expected, tag="button", href="", uuid="action", label="Continue")
    assert _same_element_purpose(button, dict(button, label="Continue"))
    assert not _same_element_purpose(button, dict(button, label="Delete account"))


def test_browser_eval_tool_blocks_before_connecting_to_the_browser(tmp_path, monkeypatch):
    import app.tools.browser_cdp as cdp
    from app.tools.nemo_tools import BrowserEvalJSTool

    def forbidden(*_a, **_k):
        raise AssertionError("Browser backend must not be touched for a blocked script")
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", forbidden)
    tool = BrowserEvalJSTool(root=tmp_path)
    result = asyncio.run(tool.execute(script="document.cookie"))
    assert result.error and "browser_session_secret_blocked" in result.error
    assert "Przejmij kontrolę" in result.error


def test_browser_eval_tool_preserves_dom_reads_and_redacts_return_value(tmp_path, monkeypatch):
    import app.tools.browser_bidi as bidi
    import app.tools.browser_cdp as cdp
    from app.tools.nemo_tools import BrowserEvalJSTool

    class FakeManager:
        async def get_target(self, _tab):
            return {"id": "tab", "url": "https://example.test/app"}
        async def _get_session(self, _target):
            return "tab", object()

    monkeypatch.setattr(bidi, "_config", lambda: {"engine": "cdp", "port": 9222, "kind": "firefox", "tor_path": ""})
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda *_a, **_k: FakeManager())
    monkeypatch.setattr(cdp, "_is_protected_url", lambda *_a, **_k: False)
    async def fake_eval(_sess, _script, frame_id=None, timeout=8):
        return {"title": "MaxAI", "href": "https://example.test/ai-tools", "access_token": "secret-token"}
    monkeypatch.setattr(cdp, "_eval", fake_eval)
    tool = BrowserEvalJSTool(root=tmp_path)
    result = asyncio.run(tool.execute(script="document.title"))
    data = json.loads(result.output)
    assert data["title"] == "MaxAI" and data["href"] == "https://example.test/ai-tools"
    assert data["access_token"] == "[REDACTED]"


def test_cdp_upload_file_resolves_ax_e4_without_changing_tool_schema(tmp_path, monkeypatch):
    import app.tools.browser_cdp as cdp
    from app.tools.browser_cdp import BrowserUploadFile

    async def run():
        async def page_meta(_sess): return {"url": "https://example.test/upload"}
        monkeypatch.setattr(cdp, "_page_meta", page_meta)
        class FakeSession:
            def __init__(self): self.calls=[]
            async def call(self, method, params=None, timeout=None):
                self.calls.append((method,params))
                if method == "DOM.getDocument": return {"root":{"nodeId":1}}
                if method == "DOM.pushNodesByBackendIdsToFrontend": return {"nodeIds":[44]}
                if method == "DOM.querySelector":
                    assert params["selector"] == '[data-nemo-id="4"]'
                    return {"nodeId":77}
                return {}
        sess=FakeSession()
        class FakeManager:
            _last_target_id="tab"
            _ax_element_map={"tab":{"4": {"backend_node_id":987,"fingerprint":{}}}}
            _ax_element_urls={"tab":"https://example.test/upload"}
            async def with_page(self, _tab, fn): return await fn(sess,{"id":"tab","url":"https://example.test/upload"})
        mgr=FakeManager()
        # Map keys are integer IDs in production.
        mgr._ax_element_map={"tab":{4:{"backend_node_id":987,"fingerprint":{}}}}
        monkeypatch.setattr(cdp,"get_browser_cdp_manager",lambda *_a,**_k:mgr)
        file=tmp_path/"upload.txt";file.write_text("test",encoding="utf-8")
        result=await BrowserUploadFile().execute(file_path=str(file),target="e4")
        assert result.ok, result.error
        assert any(method=="DOM.setFileInputFiles" for method,_ in sess.calls)
    asyncio.run(run())


def test_bidi_upload_file_resolves_ax_e4(monkeypatch, tmp_path):
    import app.tools.browser_bidi as bidi

    async def run():
        class FakeClient:
            def __init__(self): self.calls=[]
            async def command(self, method, params=None, timeout=None):
                self.calls.append((method,params))
                if method == "browsingContext.locateNodes":
                    assert params["locator"]["value"] == '[data-nemo-id="4"]'
                    return {"nodes":[{"sharedId":"remote-file-input"}]}
                if method == "input.setFiles": return {}
                raise AssertionError(method)
        client=FakeClient()
        dispatcher=bidi.BiDiDispatcher(app_port=1)
        monkeypatch.setattr(bidi,"_config",lambda:{"port":9223,"engine":"bidi","kind":"tor","tor_path":""})
        async def fake_state(_tab): return SimpleNamespace(ensure_active_context=None),client,{"url":"https://example.test/upload"},"ctx"
        monkeypatch.setattr(dispatcher,"_state",fake_state)
        async def fake_find(_c,_cid,element_id=None,**_kw):
            assert element_id==4
            return {"tag":"input","type":"file","visible":True}
        monkeypatch.setattr(dispatcher,"_find",fake_find)
        file=tmp_path/"upload.txt";file.write_text("test",encoding="utf-8")
        result=await dispatcher.execute("browser_upload_file",file_path=str(file),target="e4")
        assert result.ok,result.error
        assert [x[0] for x in client.calls]==["browsingContext.locateNodes","input.setFiles"]
    asyncio.run(run())


def test_bidi_browser_eval_blocks_session_reads_and_redacts_dom_output(monkeypatch):
    import app.tools.browser_bidi as bidi

    async def run():
        class FakeClient:
            async def call_function(self, _target, _function, timeout=15):
                return {"title": "MaxAI", "href": "https://example.test/ai-tools", "id_token": "secret-id-token"}
        class FakeManager:
            async def connect(self): return FakeClient()
            async def target(self, _tab): return {"id": "tab", "url": "https://example.test/app"}
        monkeypatch.setattr(bidi, "_config", lambda: {"engine": "bidi", "port": 9223, "kind": "tor", "tor_path": ""})
        monkeypatch.setattr(bidi, "get_manager", lambda *_a, **_k: FakeManager())
        safe = await bidi.browser_eval_js_bidi("document.title", app_port=1)
        data = json.loads(safe.output)
        assert data["title"] == "MaxAI" and data["href"] == "https://example.test/ai-tools"
        assert data["id_token"] == "[REDACTED]"
        blocked = await bidi.browser_eval_js_bidi("localStorage.getItem('token')", app_port=1)
        assert not blocked.ok and "browser_session_secret_blocked" in blocked.error
    asyncio.run(run())
