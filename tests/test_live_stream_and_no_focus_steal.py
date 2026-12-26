import asyncio
import base64
import hashlib
import inspect
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.server as server
import app.tools.browser_bidi as bidi
import app.tools.browser_cdp as cdp
import app.tools.browser_engine as engine


class FakeSocket:
    def __init__(self, disconnect_after=0.5, send_delay=0.0):
        self.sent_json = []
        self.sent_bytes = []
        self.disconnect = asyncio.Event()
        self.send_delay = send_delay
        self.closed = False
        self.disconnect_after = disconnect_after

    async def receive(self):
        await asyncio.sleep(self.disconnect_after)
        self.closed = True
        return {"type": "websocket.disconnect", "code": 1000}

    async def send_json(self, data):
        self.sent_json.append(data)

    async def send_bytes(self, data):
        if self.send_delay:
            await asyncio.sleep(self.send_delay)
        self.sent_bytes.append(bytes(data))


class FakeCDPSession:
    def __init__(self, frame_count=24):
        self.calls = []
        self.subscribers = {}
        self.frame_count = frame_count
        self.producer = None

    def subscribe_events(self, method, maxsize=2):
        queue = asyncio.Queue(maxsize=maxsize)
        self.subscribers[method] = queue
        return queue

    def unsubscribe_events(self, method, queue):
        if self.subscribers.get(method) is queue:
            self.subscribers.pop(method, None)

    async def call(self, method, params=None, timeout=5):
        params = params or {}
        self.calls.append((method, dict(params)))
        if method == "Runtime.evaluate":
            return {"result": {"value": {
                "width": 800, "height": 600,
                "url": "https://live.example/test", "title": "Live fixture",
            }}}
        if method == "Page.startScreencast":
            async def produce():
                queue = self.subscribers["Page.screencastFrame"]
                for i in range(self.frame_count):
                    frame = {
                        "method": "Page.screencastFrame",
                        "params": {
                            "sessionId": i + 1,
                            "data": base64.b64encode(f"jpeg-frame-{i}".encode()).decode(),
                        },
                    }
                    if queue.full():
                        try:
                            queue.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    queue.put_nowait(frame)
                    await asyncio.sleep(.008)
            self.producer = asyncio.create_task(produce())
        return {}


class FakeCDPManager:
    def __init__(self, session):
        self.session = session
        self.target = {"id": "target-1", "url": "https://live.example/test", "title": "Live fixture"}

    async def get_target(self, tab_index=None):
        return dict(self.target)

    async def _get_session(self, target):
        return target["id"], self.session


class FakeBiDiClient:
    def __init__(self):
        self.capture_count = 0
        self.calls = []

    async def call_function(self, context, declaration, args=None, timeout=5, sandbox=None):
        return {"width": 900, "height": 700, "visibility": "hidden",
                "url": "https://bidi.example/", "title": "BiDi fixture"}

    async def command(self, method, params=None, timeout=5):
        params = params or {}
        self.calls.append((method, params))
        if method == "browsingContext.captureScreenshot":
            self.capture_count += 1
            frame = b"jpeg-identical"
            if self.capture_count >= 3:
                frame = b"jpeg-changed"
            return {"data": base64.b64encode(frame).decode()}
        return {}


class FakeBiDiManager:
    def __init__(self):
        self.client = FakeBiDiClient()
        self.context_id = "ctx-1"
        self._screenshot_lock = asyncio.Lock()

    async def connect(self):
        return self.client

    async def refresh_contexts(self):
        return [{"id": "ctx-1", "url": "https://bidi.example/", "title": "BiDi fixture"}]

    async def ensure_active_context(self, cid, client=None, wait_s=3):
        return {"width": 900, "height": 700, "visibility": "hidden"}


def test_zero_focus_calls_are_confined_to_explicit_focus_paths():
    cdp_source = inspect.getsource(cdp.BrowserCDPManager)
    bidi_source = inspect.getsource(bidi.BrowserBiDiManager)
    ensure_source = inspect.getsource(bidi.BrowserBiDiManager.ensure_active_context)
    activate_source = inspect.getsource(bidi.BrowserBiDiManager.activate)
    assert cdp_source.count('"Target.activateTarget"') == 1
    assert '"Page.bringToFront"' not in cdp_source
    assert '"Browser.setWindowBounds"' not in cdp_source
    assert bidi_source.count('"browsingContext.activate"') == 1
    assert '"browsingContext.activate"' not in ensure_source
    assert '"browsingContext.activate"' in activate_source
    assert '"background": True' in cdp_source
    assert '"background": True' in bidi_source


def test_bidi_viewport_probe_does_not_activate_context(monkeypatch):
    manager = bidi.BrowserBiDiManager(port=9223)
    client = FakeBiDiClient()
    async def connect():
        return client
    monkeypatch.setattr(manager, "connect", connect)
    dims = asyncio.run(manager.ensure_active_context("ctx-1", client))
    assert dims["width"] == 900
    assert not any(method == "browsingContext.activate" for method, _ in client.calls)
    assert not any(method == "browsingContext.setViewport" for method, _ in client.calls)


def test_cdp_live_stream_starts_acknowledges_backpressure_and_stops(monkeypatch):
    session = FakeCDPSession(frame_count=30)
    manager = FakeCDPManager(session)
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda app_port=None: manager)
    monkeypatch.setattr(engine, "_config", lambda: {"engine": "cdp"})
    ws = FakeSocket(disconnect_after=.42, send_delay=.045)
    asyncio.run(engine.browser_live_stream(ws))
    methods = [method for method, _ in session.calls]
    start = next(params for method, params in session.calls if method == "Page.startScreencast")
    assert start == {"format": "jpeg", "quality": 65, "maxWidth": 1280, "maxHeight": 800, "everyNthFrame": 1}
    assert "Page.screencastFrameAck" in methods
    assert methods[-1] == "Page.stopScreencast"
    assert ws.sent_bytes
    frame_ids = [x["frame"] for x in ws.sent_json if x.get("type") == "frame"]
    assert len(frame_ids) < 30  # slow consumer: stale frames are discarded
    assert any(b != a + 1 for a, b in zip(frame_ids, frame_ids[1:])) or len(frame_ids) < 5
    assert all(x.get("mode") == "cdp_screencast" for x in ws.sent_json if x.get("type") == "frame")
    assert not any(method in {"Target.activateTarget", "Page.bringToFront"} for method in methods)


def test_bidi_fast_stream_deduplicates_and_never_resizes_viewport(monkeypatch):
    manager = FakeBiDiManager()
    monkeypatch.setattr(engine, "_config", lambda: {"engine": "bidi", "port": 9223})
    monkeypatch.setattr(engine, "get_manager", lambda *args: manager)
    ws = FakeSocket(disconnect_after=.72)
    asyncio.run(engine.browser_live_stream(ws))
    methods = [method for method, _ in manager.client.calls]
    assert methods.count("browsingContext.captureScreenshot") >= 3
    assert len(ws.sent_bytes) == 2  # identical middle frames are not resent
    frames = [x for x in ws.sent_json if x.get("type") == "frame"]
    assert all(x["mode"] == "bidi_fast_stream" for x in frames)
    assert all(x["viewport_width"] == 900 and x["viewport_height"] == 700 for x in frames)
    assert "browsingContext.setViewport" not in methods
    assert "browsingContext.activate" not in methods


def test_websocket_live_stream_rejects_lan_without_pin(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("192.168.1.80", 5050))
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/api/browser/live-stream", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}):
            pass
    assert exc.value.code == 4403


def test_websocket_live_stream_accepts_loopback_and_calls_stream(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    calls = []
    async def fake_stream(websocket, app_port=None):
        calls.append("started")
        await websocket.send_json({"type": "status", "ok": True, "engine": "cdp"})
    monkeypatch.setattr(engine, "browser_live_stream", fake_stream)
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5050), headers={"Host": "127.0.0.1:8765"})
    with client.websocket_connect("/api/browser/live-stream", headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}) as websocket:
        message = websocket.receive_json()
        assert message["engine"] == "cdp"
    assert calls == ["started"]


def test_explicit_focus_endpoint_remains_available(monkeypatch):
    calls = []
    async def focus(app_port=None):
        calls.append("explicit")
        return {"ok": True, "url": "https://example.test"}
    monkeypatch.setattr(engine, "browser_focus_active_tab_engine", focus)
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5050), headers={"Host": "127.0.0.1:8765"})
    response = client.post("/api/browser/focus-active-tab")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert calls == ["explicit"]


def test_llm_tool_count_remains_36_and_kv_prefix_stable(tmp_path):
    from app.nemo_session import NemoSession
    session = NemoSession(tmp_path, {}, "live-stream-kv", "workspace", load_existing=False)
    before_tools = session._get_kv_tool_params()
    before_prefix = session._get_kv_prefix_bytes()
    assert len(before_tools) == 36
    assert len({item["function"]["name"] for item in before_tools}) == 36
    assert session._get_kv_tool_params() == before_tools
    assert session._get_kv_prefix_bytes() == before_prefix


def test_sse_status_does_not_switch_preview_or_main_view():
    from pathlib import Path
    ui = Path("app/ui.html").read_text(encoding="utf-8")
    assert "payload.state==='paused_for_user'); if(payload.state==='paused_for_user')setPreviewOpen(true)" not in ui
    assert "if(d.paused){setPreviewOpen(true)" not in ui
    assert "n.onclick=()=>{window.focus();" not in ui
    # The only analytics-to-chat view change is an explicit user-generated open-session event.
    assert "nemo-analytics-open-session" in ui
    assert "setMainView('chat');openSession(sid)" in ui



def test_cdp_screencast_is_shared_and_stops_only_after_last_client(monkeypatch):
    session = FakeCDPSession(frame_count=60)
    manager = FakeCDPManager(session)
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda app_port=None: manager)
    monkeypatch.setattr(engine, "_config", lambda: {"engine": "cdp"})
    first = FakeSocket(disconnect_after=.22)
    second = FakeSocket(disconnect_after=.52)

    async def run_two():
        task1 = asyncio.create_task(engine.browser_live_stream(first))
        await asyncio.sleep(.025)
        task2 = asyncio.create_task(engine.browser_live_stream(second))
        await asyncio.gather(task1, task2)

    asyncio.run(run_two())
    methods = [method for method, _ in session.calls]
    assert methods.count("Page.startScreencast") == 1
    assert methods.count("Page.stopScreencast") == 1
    assert "Page.screencastFrameAck" in methods
    assert first.sent_bytes and second.sent_bytes


def test_cdp_target_selection_skips_stale_about_blank_tab(monkeypatch):
    manager = cdp.BrowserCDPManager(app_port=8777)
    manager._last_target_id = "initial-blank"
    async def targets():
        return [
            {"id": "new-work", "url": "data:text/html,work"},
            {"id": "nemo-ui", "url": "http://127.0.0.1:8777/"},
            {"id": "initial-blank", "url": "about:blank"},
        ]
    monkeypatch.setattr(manager, "list_targets", targets)
    selected = asyncio.run(manager.get_target())
    assert selected["id"] == "new-work"
    assert manager._last_target_id == "new-work"
