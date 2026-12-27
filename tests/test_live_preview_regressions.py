import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.server as server
import app.tools.browser_cdp as cdp
import app.tools.browser_engine as engine
import app.tools.browser_window_guard as guard


def test_x11_minimized_detection_handles_hidden_and_icccm_iconic(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")
    outputs = [
        "_NET_WM_STATE(ATOM) = _NET_WM_STATE_HIDDEN, _NET_WM_STATE_BELOW\nWM_STATE(WM_STATE): window state: Iconic",
        "_NET_WM_STATE(ATOM) = _NET_WM_STATE_BELOW\nWM_STATE(WM_STATE): window state: Normal",
    ]
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **k: SimpleNamespace(stdout=outputs.pop(0), returncode=0))
    assert guard.window_is_minimized("0x123") is True
    assert guard.window_is_minimized("0x123") is False


def test_x11_background_restore_maps_worker_below_without_focus_steal(monkeypatch):
    monkeypatch.setenv("DISPLAY", ":99")
    calls = []
    states = iter([True, False])
    active = iter(["0xA", "0xA"])
    monkeypatch.setattr(guard, "_matching_windows", lambda marker: ["0xB"])
    monkeypatch.setattr(guard, "window_is_minimized", lambda wid: next(states))
    monkeypatch.setattr(guard, "active_x11_window", lambda: next(active))
    monkeypatch.setattr(guard, "_windows", lambda: [("0xA", 10), ("0xB", 20)])
    monkeypatch.setattr(guard, "_map_window_without_activation", lambda wid: calls.append(("map", wid)) or True)
    monkeypatch.setattr(guard.subprocess, "run", lambda args, **kw: calls.append(tuple(args)) or SimpleNamespace(stdout="", returncode=0))
    restored = guard.restore_profile_windows_in_background("/tmp/worker-profile")
    assert restored == ["0xB"]
    assert ("map", "0xB") in calls
    assert ("wmctrl", "-ir", "0xB", "-b", "add,below") in calls
    assert not any(c[:3] == ("wmctrl", "-ia", "0xB") for c in calls if isinstance(c, tuple))
    assert not any(c[:2] == ("wmctrl", "-ia") for c in calls if isinstance(c, tuple))


def test_cdp_window_restore_uses_browser_bounds_and_background_x11(monkeypatch):
    calls = []
    class Browser:
        async def call(self, method, params=None, timeout=1):
            calls.append((method, params or {}))
            if method == "Browser.getWindowForTarget": return {"windowId": 7}
            if method == "Browser.getWindowBounds": return {"bounds": {"windowState": "minimized"}}
            return {}
        async def close(self): pass
    class Manager(cdp.BrowserCDPManager):
        pass
    monkeypatch.setattr(cdp, "http_json", lambda *a, **k: {"webSocketDebuggerUrl": "ws://isolated"})
    monkeypatch.setattr(cdp, "CDPSession", lambda *a, **k: Browser())
    monkeypatch.setattr(cdp, "_CDP_WORKER_PROFILE", "/tmp/worker-profile")
    minimized_states = iter([["0xWORKER"], []])
    monkeypatch.setattr(cdp, "profile_windows_minimized", lambda profile: next(minimized_states))
    monkeypatch.setattr(cdp, "restore_profile_windows_in_background", lambda profile: ["0xWORKER"])
    manager = Manager()
    result = asyncio.run(manager.restore_window_background("target-1"))
    assert result["ok"] is True and result["minimized"] is True and result["restored"] is True
    assert [x[0] for x in calls] == ["Browser.getWindowForTarget", "Browser.getWindowBounds"]


def test_live_stream_emits_explicit_minimized_fallback_status(monkeypatch):
    class Queue:
        async def get(self):
            await asyncio.sleep(.2)
            return None
    class Manager:
        async def get_target(self, tab_index=None): return {"id": "t1", "url": "https://example.test"}
        async def restore_window_background(self, target_id):
            return {"ok": False, "minimized": True, "message": "window minimized"}
    async def attach(manager, target): return ({"session": None, "viewport": {"width": 800, "height": 600}, "target": target}, Queue())
    async def detach(*args): pass
    class WS:
        def __init__(self): self.sent=[]
        async def receive(self): await asyncio.sleep(.35); return {"type":"websocket.disconnect"}
        async def send_json(self, data): self.sent.append(data)
        async def send_bytes(self, data): pass
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda app_port=None: Manager())
    monkeypatch.setattr(engine, "_cdp_live_attach", attach)
    monkeypatch.setattr(engine, "_cdp_live_detach", detach)
    ws=WS()
    asyncio.run(engine._browser_live_stream_cdp(ws))
    assert any(x.get("code")=="window_minimized" and x.get("needs_restore") for x in ws.sent)


def test_restore_background_endpoint_requires_lan_pin_and_accepts_authenticated_request(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": "configured"}})
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "valid-cookie")
    monkeypatch.setattr(engine, "restore_browser_window_background", lambda app_port=None: asyncio.sleep(0, result={"ok": True, "restored": True}))
    app=server.create_app()
    remote=TestClient(app, base_url="http://127.0.0.1:8765", client=("192.168.1.80", 5050))
    denied=remote.post("/api/browser/remote/restore-background", json={})
    assert denied.status_code == 401
    remote.cookies.set("nemo_lan_auth", "valid-cookie")
    allowed=remote.post("/api/browser/remote/restore-background", json={})
    assert allowed.status_code == 200 and allowed.json()["ok"] is True


def test_preview_click_is_not_blocked_by_agent_activity_and_control_click_stays_remote():
    ui=Path("app/ui.html").read_text(encoding="utf-8")
    handler=ui.split("document.getElementById('browserPreviewImg').addEventListener('click'",1)[1].split("document.addEventListener('keydown'",1)[0]
    assert "if(remoteControlActive)" in handler
    assert "if(remoteAgentActive)" not in handler
    assert "overlay.classList.add('open')" in handler
    assert "sendBrowserRemoteAction('click'" in handler
    assert "setBrowserPreviewFrameBlob(event.data)" in ui
    assert "new WebSocket" in ui and ui.count("new WebSocket(") == 1
    assert "browserPreviewRestoreBtn" in ui


def test_preview_lightbox_and_restore_ui_are_responsive_and_no_backdrop_filter():
    ui=Path("app/ui.html").read_text(encoding="utf-8")
    css=Path("app/static/nemo_addons.css").read_text(encoding="utf-8")
    sw=Path("app/static/nemo-sw.js").read_text(encoding="utf-8")
    assert "Escape" in ui and "browser-preview-lightbox-close" in ui
    assert "browserPreviewRestoreBtn" in ui
    assert "object-fit:contain" in css
    assert "backdrop-filter" not in css and "backdrop-filter" not in ui
    assert "nemo-shell-v1.3.0-r27" in sw
    assert "live-preview-r27" in ui and "live-preview-r27" in sw
    assert "https://" not in ui or "cdn" not in ui.lower()


def test_cdp_live_stream_falls_back_to_same_session_screenshots_when_screencast_stalls(monkeypatch):
    import base64
    class Session:
        def __init__(self): self.calls=[]
        async def call(self, method, params=None, timeout=1):
            self.calls.append(method)
            if method == "Page.captureScreenshot":
                return {"data": base64.b64encode(b"jpeg-fallback-frame").decode()}
            return {}
    session=Session()
    class Queue:
        async def get(self): await asyncio.Event().wait()
    class Manager:
        async def get_target(self, tab_index=None): return {"id":"t-stall","url":"https://example.test"}
        async def restore_window_background(self, target_id): return {"ok":True,"minimized":False}
    async def attach(manager,target):
        return ({"session":session,"viewport":{"width":1024,"height":768,"url":target["url"],"title":"fixture"},"target":target,"error":""},Queue())
    async def detach(*args): pass
    class WS:
        def __init__(self): self.sent=[];self.frames=[]
        async def receive(self): await asyncio.sleep(1.35);return {"type":"websocket.disconnect","code":1000}
        async def send_json(self,data): self.sent.append(data)
        async def send_bytes(self,data): self.frames.append(bytes(data))
    monkeypatch.setattr(cdp,"get_browser_cdp_manager",lambda app_port=None:Manager())
    monkeypatch.setattr(engine,"_cdp_live_attach",attach)
    monkeypatch.setattr(engine,"_cdp_live_detach",detach)
    ws=WS();asyncio.run(engine._browser_live_stream_cdp(ws))
    assert "Page.captureScreenshot" in session.calls
    assert ws.frames and any(x.get("mode")=="cdp_screenshot_fallback" for x in ws.sent)
    assert all(x.get("viewport_width")==1024 and x.get("viewport_height")==768 for x in ws.sent if x.get("mode")=="cdp_screenshot_fallback")
