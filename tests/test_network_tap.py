from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from app.tools.network_tap import NetworkTapStore, sanitize_url, redact_json
from app.tools.browser_cdp import BrowserReadPage


def _capture(store, tab, request_id, url, mime="application/json", body=None, resource="Fetch"):
    store.queue_request(tab, request_id, "GET", url, resource)
    store.queue_response(tab, request_id, 200, mime, len(body or ""))
    store.mark_complete(tab, request_id, len(body or ""))
    if body is not None:
        store.record_body(tab, request_id, body)


def test_ring_buffer_is_bounded_and_cleans_closed_tabs():
    store = NetworkTapStore()
    for i in range(30):
        _capture(store, "tab-1", f"req-{i}", f"https://example.test/api/items?page={i}",
                 body=json.dumps({"items": [i], "total": i}))
    assert len(store._tabs["tab-1"]) == 25
    assert [row["id"] for row in store._tabs["tab-1"]][-1] == "n30"
    store.clear("tab-1")
    assert "tab-1" not in store._tabs and "tab-1" not in store._pending


def test_filters_static_assets_and_non_json_responses():
    store = NetworkTapStore()
    for i, (kind, mime) in enumerate([
        ("Image", "image/png"), ("Stylesheet", "text/css"), ("Script", "application/javascript"),
        ("Media", "video/mp4"), ("Fetch", "text/html"),
    ]):
        store.queue_request("tab", str(i), "GET", f"https://example.test/{i}", kind)
        store.queue_response("tab", str(i), 200, mime, 100)
        store.mark_complete("tab", str(i), 100)
        if kind == "Fetch":
            store.record_body("tab", str(i), "<html>not json</html>")
    assert store.pending_ids("tab") == []
    assert store._pending.get("tab", {}) == {}
    assert store.render("tab").startswith("[UNTRUSTED WEB CONTENT")


def test_two_stage_read_redacts_secrets_url_and_json_and_filters_scope():
    store = NetworkTapStore()
    body = json.dumps({
        "items": [{"id": 1}, {"id": 2}], "total": 2,
        "access_token": "do-not-show-this",
        "Authorization": "Bearer do-not-show-this-either",
        "plain": "sk-abcdefghijklmnop",
        "nested": {"cookie": "private-cookie", "name": "safe"},
        "jwt": "eyJabcdefghijklmno.signature",
    })
    _capture(store, "tab", "req-1",
             "https://example.test/api/items?token=private-token&safe=ok",
             body=body)
    listing = store.render("tab")
    assert "[n1] GET https://example.test/api/items?token=%5BREDACTED%5D&safe=ok" in listing
    assert "items[2], total" in listing
    assert "UNTRUSTED WEB CONTENT" in listing
    assert "private-token" not in listing
    detail = store.render("tab", "n1")
    assert "items" in detail and "total" in detail
    for secret in ("do-not-show-this", "private-cookie", "sk-abcdefghijklmnop", "eyJabcdefghijklmno"):
        assert secret not in detail
    assert "[REDACTED]" in detail
    assert store.render("tab", scope="/api/items").count("[n1]") == 1
    assert "Brak przechwyconych" in store.render("tab", scope="/api/missing")


def test_sensitive_keys_and_secret_value_patterns_are_redacted():
    clean = redact_json({
        "refresh_token": "refresh-secret", "apikey": "api-secret",
        "text": "ghp_abcdefghijklmnop", "pat": "github_pat_abcdefghijklmnop",
        "nv": "nvapi-abcdefghijklmnop", "password": "pwd",
    })
    assert all(value == "[REDACTED]" for value in clean.values())


def test_cdp_browser_read_page_network_mode_lists_and_fetches_details(monkeypatch):
    from app.tools import browser_cdp

    class Session:
        events = [
            {"method": "Network.requestWillBeSent", "params": {"requestId": "r1", "type": "Fetch",
             "request": {"method": "GET", "url": "https://example.test/api/demo.json?token=hidden"}}},
            {"method": "Network.responseReceived", "params": {"requestId": "r1", "type": "Fetch",
             "response": {"status": 200, "mimeType": "application/json", "encodedDataLength": 120}}},
            {"method": "Network.loadingFinished", "params": {"requestId": "r1", "encodedDataLength": 120}},
        ]
        async def call(self, method, params=None, timeout=10):
            if method == "Network.getResponseBody":
                return {"body": '{"items":[1,2],"api_key":"never-show","safe":"ok"}', "base64Encoded": False}
            return {}

    class Manager:
        def __init__(self):
            self.network_tap = NetworkTapStore()
        async def with_page(self, tab_index, callback):
            return await callback(Session(), {"id": "tab-demo", "url": "https://example.test/"})

    manager = Manager()
    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda _port=None: manager)
    tool = BrowserReadPage()
    listing = asyncio.run(tool.execute(mode="network"))
    assert "[n1] GET https://example.test/api/demo.json?token=%5BREDACTED%5D" in listing.output
    detail = asyncio.run(tool.execute(mode="network", network_id="n1"))
    assert '"items":[1,2]' in detail.output
    assert "never-show" not in detail.output
    assert "UNTRUSTED WEB CONTENT" in detail.output


def test_bidi_response_completed_metadata_and_security_contract():
    store = NetworkTapStore()
    store.ingest_bidi_events([{
        "method": "network.responseCompleted",
        "params": {
            "context": "ctx-1",
            "request": {"request": "bidi-1", "method": "POST",
                        "url": "https://example.test/api/data?access_token=hidden"},
            "response": {"status": 200, "mimeType": "application/json", "bodySize": 40},
        },
    }])
    result = store.render("ctx-1")
    assert "[n1] POST https://example.test/api/data?access_token=%5BREDACTED%5D" in result
    assert "UNTRUSTED WEB CONTENT" in result
    source = Path("app/tools/browser_bidi.py").read_text(encoding="utf-8")
    assert "network.responseCompleted" in source
    assert ("browsingContext." + "setViewport") not in source


def test_tool_schema_stays_single_existing_tool_and_exposes_network_mode(tmp_path):
    tool = BrowserReadPage()
    props = tool.parameters["properties"]
    assert props["mode"]["enum"] == ["default", "ax", "outline", "diff", "network"]
    assert "network_id" in props and "scope" in props
    from app.nemo_session import NemoSession
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.workspace = tmp_path / "workspace"
    session.workspace.mkdir()
    session.access_mode = "full"
    session.app_port = None
    names = [item.name for item in session._build_tools()]
    assert len(names) == 35 and len(names) == len(set(names))
    assert names.count("browser_read_page") == 1

def test_large_json_body_is_validly_capped_at_128_kb():
    store = NetworkTapStore()
    body = json.dumps({"items": [{"id": i} for i in range(5)], "huge": "x" * 150000,
                       "api_key": "do-not-show"})
    _capture(store, "tab", "large", "https://example.test/api/large", body=body)
    row = list(store._tabs["tab"])[0]
    assert len(row["body"].encode("utf-8")) <= 128 * 1024
    parsed = json.loads(row["body"])
    assert parsed["_nemo_truncated"] is True
    assert "do-not-show" not in row["body"]
    assert row["size_bytes"] >= 150000

def test_bidi_network_mode_uses_page_hook_and_redacts_body(tmp_path):
    from app.tools.browser_bidi import BiDiDispatcher

    dispatcher = BiDiDispatcher(tmp_path, tmp_path / "workspace", app_port=8766)
    async def fake_eval(_client, _cid, expression, timeout=5):
        if "window.__nemoNetworkTapInstalled" in expression:
            return True
        if "window.__nemoNetworkTap&&window.__nemoNetworkTap.entries" in expression:
            return [{
                "id": "page-1", "method": "GET",
                "url": "https://example.test/api/bidi?api_key=private",
                "status": 200, "mime": "application/json",
                "size_bytes": 100,
                "body": '{"items":[1,2],"access_token":"bidi-secret","safe":"ok"}',
            }]
        return True
    dispatcher._eval = fake_eval
    manager = SimpleNamespace(network_tap=NetworkTapStore())
    client = SimpleNamespace(events=[])
    output = asyncio.run(dispatcher._network_read(manager, client, {}, "ctx-bidi"))
    assert "[n1] GET https://example.test/api/bidi?api_key=%5BREDACTED%5D" in output
    assert "bidi-secret" not in output
    detail = asyncio.run(dispatcher._network_read(manager, client, {}, "ctx-bidi", network_id="n1"))
    assert '"access_token":"[REDACTED]"' in detail
    assert "UNTRUSTED WEB CONTENT" in detail
