import hashlib
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.server as server


LOCAL_URL = "http://127.0.0.1:8766"


def _fresh_settings(monkeypatch, network=None):
    data = {"app_network": dict(network or {"lan_enabled": True, "port": 8765, "pin_hash": ""})}
    monkeypatch.setattr(server.settings_store, "data", data)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    monkeypatch.setattr(server, "_cached_local_ips", lambda: ["192.168.1.50"])
    return data


def _local_client(app=None):
    return TestClient(app or server.create_app(), base_url=LOCAL_URL, client=("127.0.0.1", 50001), headers={"Host": "127.0.0.1:8766"})


def _remote_client(app=None, ip="192.168.1.20", port=8766):
    url = f"http://127.0.0.1:{port}"
    return TestClient(app or server.create_app(), base_url=url, client=(ip, 50002), headers={"Host": f"127.0.0.1:{port}"})


def test_http_host_and_csrf_guards_cover_reads_and_text_plain_mutations(monkeypatch):
    data = _fresh_settings(monkeypatch)
    client = _local_client()
    before = dict(data["app_network"])

    for path in ("/api/settings", "/api/chat"):
        denied = client.post(path, content="{}",
                             headers={"Content-Type": "text/plain", "Origin": "https://evil.example"})
        assert denied.status_code == 403
    assert data["app_network"] == before

    assert client.post("/api/settings", content="{}",
                       headers={"Content-Type": "text/plain", "Origin": "null"}).status_code == 403
    assert client.post("/api/settings", content="{}",
                       headers={"Content-Type": "text/plain", "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.post("/api/settings", content="{}",
                       headers={"Content-Type": "text/plain", "Referer": "https://evil.example/form"}).status_code == 403

    assert client.get("/api/settings", headers={"Host": "attacker.example"}).status_code == 403
    assert client.get("/api/sessions", headers={"Host": "attacker.example"}).status_code == 403
    assert client.post("/api/settings", json={}, headers={"Host": "attacker.example"}).status_code == 403


def test_http_same_origin_and_originless_loopback_requests_remain_allowed(monkeypatch):
    data = _fresh_settings(monkeypatch)
    client = _local_client()
    same = client.post("/api/settings", json={"ui_theme": "dark"},
                       headers={"Origin": LOCAL_URL})
    assert same.status_code == 200
    assert data.get("ui_theme") == "dark"
    no_headers = client.post("/api/settings", json={"ui_theme": "light"})
    assert no_headers.status_code == 200
    assert data.get("ui_theme") == "light"


def test_lan_same_origin_post_works_with_pin_even_when_lan_enabled_false(monkeypatch):
    salt = "11" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    data = _fresh_settings(monkeypatch, {
        "lan_enabled": False, "port": 8765, "pin_hash_algo": "pbkdf2_sha256",
        "pin_iterations": 310000, "pin_salt": salt, "pin_hash": digest,
    })
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "valid-cookie")
    url = "http://192.168.1.50:8765"
    client = TestClient(server.create_app(), base_url=url, client=("192.168.1.20", 50003))
    client.cookies.set("nemo_lan_auth", "valid-cookie")
    response = client.post("/api/settings", json={"ui_theme": "dark"}, headers={"Origin": url})
    assert response.status_code == 200
    assert data.get("ui_theme") == "dark"


@pytest.mark.parametrize("lan_enabled", [True, False])
def test_remote_without_pin_is_denied_for_every_api_and_root(monkeypatch, lan_enabled):
    _fresh_settings(monkeypatch, {"lan_enabled": lan_enabled, "port": 8765, "pin_hash": ""})
    client = _remote_client(port=8766 if lan_enabled else 8765)
    for method, path in (("GET", "/api/settings"), ("GET", "/api/sessions"),
                         ("GET", "/api/memory"), ("GET", "/api/skills"),
                         ("POST", "/api/chat"), ("POST", "/api/shutdown")):
        response = client.request(method, path, json={} if method != "GET" else None,
                                  headers={"X-Forwarded-For": "127.0.0.1",
                                           "X-Forwarded-Host": "127.0.0.1"})
        assert response.status_code == 403
        assert "PIN-u lokalnie" in response.json()["error"]
    page = client.get("/")
    assert page.status_code == 403
    assert "127.0.0.1" in page.text and "ustawienia PIN-u lokalnie" in page.text


def test_remote_pin_mutation_is_forbidden_after_auth_but_regular_settings_work(monkeypatch):
    salt = "22" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    data = _fresh_settings(monkeypatch, {
        "lan_enabled": True, "port": 8765, "pin_hash_algo": "pbkdf2_sha256",
        "pin_iterations": 310000, "pin_salt": salt, "pin_hash": digest,
    })
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "valid-cookie")
    client = _remote_client()
    client.cookies.set("nemo_lan_auth", "valid-cookie")
    original_hash = data["app_network"]["pin_hash"]
    denied = client.post("/api/settings", json={"app_network": {"pin": "9999"}})
    assert denied.status_code == 403
    assert data["app_network"]["pin_hash"] == original_hash
    allowed = client.post("/api/settings", json={"ui_theme": "dark"})
    assert allowed.status_code == 200
    assert data["ui_theme"] == "dark"


def test_forwarded_headers_do_not_make_remote_client_loopback(monkeypatch):
    _fresh_settings(monkeypatch, {"lan_enabled": True, "pin_hash": ""})
    client = _remote_client()
    response = client.get("/api/settings", headers={
        "X-Forwarded-For": "127.0.0.1", "X-Forwarded-Host": "127.0.0.1",
    })
    assert response.status_code == 403
    assert "PIN-u lokalnie" in response.json()["error"]


def test_websocket_browser_and_desktop_accept_valid_loopback_origin(monkeypatch):
    _fresh_settings(monkeypatch)
    async def browser_stream(ws, app_port=None):
        await ws.send_json({"type": "status", "ok": True})
    monkeypatch.setattr("app.tools.browser_engine.browser_live_stream", browser_stream)
    client = _local_client()
    with client.websocket_connect("/api/browser/live-stream", headers={"Host": "127.0.0.1:8766", "Origin": LOCAL_URL}) as ws:
        assert ws.receive_json()["ok"] is True

    import app.tools.virtual_desktop as vd
    class Proc:
        def __init__(self): self.polls = 0
        def poll(self):
            self.polls += 1
            return None if self.polls == 1 else 0
    class Desktop:
        def __init__(self): self._proc = Proc()
        def capture_frame(self, quality):
            return {"sha256": "frame-1", "bytes": b"frame"}
    monkeypatch.setattr(vd, "get_virtual_desktop", lambda: Desktop())
    with client.websocket_connect("/api/desktop/live-stream", headers={"Host": "127.0.0.1:8766", "Origin": LOCAL_URL}) as ws:
        assert ws.receive_bytes() == b"frame"


@pytest.mark.parametrize("headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "null"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Host": "attacker.example"},
])
@pytest.mark.parametrize("path", ["/api/browser/live-stream", "/api/desktop/live-stream"])
def test_websocket_rejects_cross_site_and_invalid_host_before_accept(monkeypatch, headers, path):
    _fresh_settings(monkeypatch)
    client = _local_client()
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(path, headers={"Host": "127.0.0.1:8766", "Origin": LOCAL_URL, **headers}):
            pass
    assert exc.value.code == 4403


def test_remote_websocket_without_pin_is_rejected_before_accept(monkeypatch):
    _fresh_settings(monkeypatch, {"lan_enabled": False, "pin_hash": ""})
    client = _remote_client(port=8765)
    local_origin = "http://127.0.0.1:8765"
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/browser/live-stream", headers={"Host": "127.0.0.1:8765", "Origin": local_origin}):
            pass
    assert exc.value.code == 4403
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/desktop/live-stream", headers={"Host": "127.0.0.1:8765", "Origin": local_origin}):
            pass
    assert exc.value.code == 4403


def test_remote_health_with_configured_pin_still_requires_authentication(monkeypatch):
    _fresh_settings(monkeypatch, {"lan_enabled": True, "pin_hash": "configured"})
    assert _remote_client().get("/api/health").status_code == 401


def test_multipart_upload_reaches_endpoint_with_same_origin(monkeypatch):
    _fresh_settings(monkeypatch)
    client = _local_client()
    response = client.post("/api/attachments/upload", data={"session_id": "csrf-upload-guard"},
                           headers={"Origin": LOCAL_URL})
    assert response.status_code == 400
    assert response.json()["error"] == "no_files"


def test_host_normalization_accepts_localhost_trailing_dot_and_bracketed_ipv6(monkeypatch):
    _fresh_settings(monkeypatch)
    for host in ("localhost.:8766", "[::1]:8766", "127.0.0.1:8766"):
        response = _local_client().get("/api/health", headers={"Host": host})
        assert response.status_code == 200
    assert _local_client().get("/api/health", headers={"Host": "localhost:9999"}).status_code == 403


def test_empty_origin_is_not_treated_as_missing(monkeypatch):
    _fresh_settings(monkeypatch)
    response = _local_client().post("/api/settings", content="{}", headers={
        "Content-Type": "text/plain", "Origin": "",
    })
    assert response.status_code == 403


def test_remote_websocket_with_valid_pin_cookie_and_same_origin_is_allowed(monkeypatch):
    salt = "33" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    _fresh_settings(monkeypatch, {
        "lan_enabled": True, "port": 8765, "pin_hash_algo": "pbkdf2_sha256",
        "pin_iterations": 310000, "pin_salt": salt, "pin_hash": digest,
    })
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "valid-cookie")
    async def browser_stream(ws, app_port=None):
        await ws.send_json({"type": "status", "authenticated": True})
    monkeypatch.setattr("app.tools.browser_engine.browser_live_stream", browser_stream)
    url = "http://192.168.1.50:8765"
    client = TestClient(server.create_app(), base_url=url, client=("192.168.1.20", 50004),
                        headers={"Host": "192.168.1.50:8765"})
    client.cookies.set("nemo_lan_auth", "valid-cookie")
    with client.websocket_connect("/api/browser/live-stream", headers={
        "Host": "192.168.1.50:8765", "Origin": url, "Sec-Fetch-Site": "same-origin",
    }) as ws:
        assert ws.receive_json()["authenticated"] is True


def test_launcher_readiness_accepts_only_expected_lan_pin_401(monkeypatch):
    import io
    import urllib.error
    from app import main as launcher
    def expected_401(*args, **kwargs):
        raise urllib.error.HTTPError("https://lan.test/api/health", 401, "PIN required", {},
                                     io.BytesIO(b'{"ok":false,"error":"lan_pin_required"}'))
    monkeypatch.setattr(launcher.urllib.request, "urlopen", expected_401)
    assert launcher._is_healthy("https://lan.test/", allow_auth_required=True) is True
    assert launcher._is_healthy("https://lan.test/", allow_auth_required=False) is False
    def unrelated_401(*args, **kwargs):
        raise urllib.error.HTTPError("https://lan.test/api/health", 401, "Other", {},
                                     io.BytesIO(b'{"error":"other"}'))
    monkeypatch.setattr(launcher.urllib.request, "urlopen", unrelated_401)
    assert launcher._is_healthy("https://lan.test/", allow_auth_required=True) is False
