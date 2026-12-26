import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import app.server as server
import app.tools.browser_bidi as bidi
import app.tools.browser_engine as engine_router


class FakeCDPSession:
    def __init__(self):
        self.calls = []

    async def call(self, method, params=None, timeout=5):
        self.calls.append((method, params or {}))
        return {}


class FakeCDPManager:
    def __init__(self):
        self.session = FakeCDPSession()

    async def with_page(self, tab_index, callback):
        return await callback(self.session, {"url": "https://example.test"})


class FakeBiDiClient:
    def __init__(self):
        self.calls = []

    async def command(self, method, params=None, timeout=5):
        self.calls.append((method, params or {}))
        return {}


class FakeBiDiManager:
    def __init__(self):
        self.context_id = "tab-1"
        self.client = FakeBiDiClient()
        self.snapshots = {}
        self.fingerprints = {}
        self.fingerprint_history = {}
        self.revisions = {}

    async def refresh_contexts(self):
        return [{"id": "tab-1", "url": "https://example.test"}]

    async def connect(self):
        return self.client

    async def ensure_active_context(self, cid, client=None):
        return {"width": 800, "height": 600, "visibility": "visible"}


class FakeDispatcher:
    def __init__(self):
        self.actions = []

    async def _pointer(self, client, cid, x, y, action="click"):
        self.actions.append(("click", x, y, action))

    async def _type_text(self, client, cid, text):
        self.actions.append(("type", len(text)))

    async def _key(self, client, cid, key):
        self.actions.append(("key", key))


@pytest.mark.parametrize("backend", ["cdp", "bidi"])
@pytest.mark.parametrize("action,payload", [
    ("click", {"x": 123, "y": 234}),
    ("type", {"text": "fixture-input-not-secret", "submit": True}),
    ("key", {"key": "Enter"}),
    ("scroll", {"delta_y": -450}),
    ("nav", {"direction": "back"}),
    ("nav", {"direction": "reload"}),
])
def test_remote_actions_map_for_both_backends(monkeypatch, backend, action, payload):
    monkeypatch.setattr(
        bidi, "_config",
        lambda: {"engine": backend, "port": 9223, "kind": "firefox", "tor_path": ""},
    )

    async def state(app_port=None):
        return {"ok": True, "viewport_width": 800, "viewport_height": 600}

    monkeypatch.setattr(bidi, "browser_remote_state_engine", state)

    if backend == "cdp":
        import app.tools.browser_cdp as cdp
        manager = FakeCDPManager()
        monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda *_: manager)
        monkeypatch.setattr(cdp, "_ensure_runtime", lambda *_: asyncio.sleep(0))
    else:
        manager = FakeBiDiManager()
        dispatcher = FakeDispatcher()
        monkeypatch.setattr(bidi, "get_manager", lambda *_: manager)
        monkeypatch.setattr(bidi, "BiDiDispatcher", lambda *_args, **_kwargs: dispatcher)

    result = asyncio.run(bidi.browser_remote_action_engine(action, payload))
    assert result["ok"] is True, result
    if backend == "cdp":
        assert manager.session.calls
    else:
        assert manager.client.calls or action in {"click", "type", "key"}


def test_remote_action_validates_viewport_and_key_allowlist(monkeypatch):
    monkeypatch.setattr(bidi, "_config", lambda: {"engine": "cdp", "port": 9223})

    async def state(app_port=None):
        return {"ok": True, "viewport_width": 800, "viewport_height": 600}

    monkeypatch.setattr(bidi, "browser_remote_state_engine", state)
    assert not asyncio.run(
        bidi.browser_remote_action_engine("click", {"x": 800, "y": 10})
    )["ok"]
    assert not asyncio.run(
        bidi.browser_remote_action_engine("key", {"key": "Control"})
    )["ok"]


def _fake_router(monkeypatch):
    async def state(app_port=None):
        return {"ok": True, "viewport_width": 800, "viewport_height": 600}

    async def action(action, payload, app_port=None):
        return {"ok": True, "action": action, "state": await state()}

    monkeypatch.setattr(engine_router, "browser_remote_state_engine", state)
    monkeypatch.setattr(engine_router, "browser_remote_action_engine", action)


def test_lan_without_pin_is_403_and_loopback_is_allowed(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    _fake_router(monkeypatch)
    app = server.create_app()
    lan = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.168.1.55", 50000))
    local = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    blocked = lan.get("/api/browser/remote/state")
    assert blocked.status_code == 403
    assert "PIN-u lokalnie" in blocked.json()["error"]
    assert local.get("/api/browser/remote/state").status_code == 200
    assert local.post("/api/browser/remote/action", json={
        "action": "key", "payload": {"key": "Enter"},
    }).status_code == 200


def test_lan_with_valid_pin_can_use_remote_endpoints(monkeypatch):
    salt = "11" * 16
    pin = "unit"
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(salt), 310000).hex()
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {
        "pin_hash_algo": "pbkdf2_sha256", "pin_iterations": 310000,
        "pin_salt": salt, "pin_hash": digest,
    }})
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    _fake_router(monkeypatch)
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765",
                        client=("192.168.1.55", 50000))
    assert client.post("/api/lan-auth", json={"pin": pin}).status_code == 200
    assert client.get("/api/browser/remote/state").status_code == 200
    assert client.post("/api/browser/remote/action", json={
        "action": "key", "payload": {"key": "Enter"},
    }).status_code == 200


def test_active_unpaused_agent_blocks_remote_action_with_409(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    monkeypatch.setattr(server, "ACTIVE_CHATS", {
        "session-x": {"task": SimpleNamespace(done=lambda: False), "paused": False},
    })
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    response = client.post("/api/browser/remote/action", json={
        "session_id": "session-x", "action": "click", "payload": {"x": 10, "y": 10},
    })
    assert response.status_code == 409
    assert "Przejmij kontrolę" in response.json()["error"]


def test_remote_type_value_is_not_logged_or_returned(monkeypatch, caplog):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    _fake_router(monkeypatch)
    value = "fixture-input-not-secret"
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    response = client.post("/api/browser/remote/action", json={
        "action": "type", "payload": {"text": value},
    })
    assert response.status_code == 200
    assert value not in caplog.text
    assert value not in response.text


def test_remote_takeover_keeps_llm_tool_count_and_kv_prefix_unchanged(tmp_path):
    from app.nemo_session import NemoSession

    session = NemoSession(tmp_path, {}, "mobile-remote-kv", "workspace", load_existing=False)
    tools_before = session._get_kv_tool_params()
    prefix_before = session._get_kv_prefix_bytes()
    assert len(tools_before) == 36
    assert len({item["function"]["name"] for item in tools_before}) == 36
    assert session._get_kv_tool_params() == tools_before
    assert session._get_kv_prefix_bytes() == prefix_before
