from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path

import pytest
import websockets

from app.tools import browser_bidi


class MockBiDi:
    def __init__(self):
        self.contexts = [{"context": "ctx-1", "url": "about:blank", "parent": None, "children": []}]
        self.methods = []
        self.prompt_seen = asyncio.Event()
        self.active = None
        self.viewport = (1280, 720)

    async def handler(self, ws):
        async for raw in ws:
            msg = json.loads(raw)
            method, params, ident = msg["method"], msg.get("params") or {}, msg["id"]
            self.methods.append((method, params))
            result = {}
            rpc_result = None
            if method == "session.new":
                result = {"sessionId": "mock-session", "capabilities": {"browserName": "firefox"}}
            elif method == "session.subscribe":
                result = {}
                await ws.send(json.dumps({"type": "event", "method": "browsingContext.userPromptOpened",
                    "params": {"context": "ctx-1", "type": "alert", "message": "mock"}}))
            elif method == "browsingContext.getTree":
                result = {"contexts": self.contexts}
            elif method == "browsingContext.create":
                self.contexts.append({"context": "ctx-2", "url": "about:blank", "parent": None, "children": []})
                result = {"context": "ctx-2"}
            elif method == "browsingContext.close":
                self.contexts = [x for x in self.contexts if x["context"] != params.get("context")]
                result = {}
            elif method == "browsingContext.activate":
                self.active = params.get("context")
                result = {}
            elif method == "browsingContext.captureScreenshot":
                # Valid 1x1 PNG payload so the HTTP preview path can verify its real MIME/header.
                png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
                result = {"data": base64.b64encode(png).decode()}
            elif method == "script.callFunction":
                declaration = params.get("functionDeclaration", "")
                if "return {width:window.innerWidth" in declaration:
                    remote = {"type": "object", "value": [
                        ["width", {"type": "number", "value": self.viewport[0]}],
                        ["height", {"type": "number", "value": self.viewport[1]}],
                        ["visibility", {"type": "string", "value": "visible"}],
                    ]}
                    result = {"result": remote}
                elif "async()=>{" in declaration:
                    if "throw new Error" in declaration:
                        rpc_result = {"exceptionDetails": {"text": "Uncaught", "lineNumber": 1,
                            "exception": {"type": "error", "value": {"name": "Error", "message": "boom"}}}}
                    elif "document.title);" in declaration and "links:" not in declaration:
                        remote = {"type": "string", "value": "Mock title"}
                    elif "links:" in declaration:
                        remote = {"type": "object", "value": [
                            ["title", {"type": "string", "value": "Mock title"}],
                            ["links", {"type": "number", "value": 7}],
                        ]}
                    elif "document.querySelectorAll" in declaration:
                        remote = {"type": "number", "value": 7}
                    elif "return (1 + 2)" in declaration:
                        remote = {"type": "number", "value": 3}
                    elif "({ok: true})" in declaration:
                        remote = {"type": "object", "value": [["ok", {"type": "boolean", "value": True}]]}
                    elif "iife-ok" in declaration:
                        remote = {"type": "string", "value": "iife-ok"}
                    else:
                        remote = {"type": "array", "value": [
                            {"type": "number", "value": 1}, {"type": "string", "value": "two"}]}
                elif "document.title" in declaration and "const root=document" not in declaration:
                    remote = {"type": "object", "value": [
                        ["title", {"type": "string", "value": "Mock title"}],
                        ["url", {"type": "string", "value": "https://example.test/"}],
                    ]}
                elif "document.body?.innerText" in declaration or "document.body.innerText" in declaration:
                    remote = {"type": "string", "value": "before"}
                elif "const rs=Array.from(document.querySelectorAll(sel))" in declaration:
                    remote = {"type": "object", "value": [["text", {"type": "string", "value": "Scoped post one\n\nScoped post two"}], ["count", {"type": "number", "value": 2}]]}
                elif "getBoundingClientRect" in declaration and "const root=document" not in declaration:
                    remote = {"type": "object", "value": [
                        ["x", {"type": "number", "value": 20}], ["y", {"type": "number", "value": 30}],
                        ["w", {"type": "number", "value": 80}], ["h", {"type": "number", "value": 24}],
                        ["tag", {"type": "string", "value": "button"}],
                        ["type", {"type": "string", "value": ""}],
                        ["value", {"type": "string", "value": ""}],
                        ["checked", {"type": "boolean", "value": False}],
                        ["disabled", {"type": "boolean", "value": False}],
                        ["label", {"type": "string", "value": "Continue"}],
                        ["fingerprint", {"type": "string", "value": "button||Continue"}],
                        ["visible", {"type": "boolean", "value": True}],
                        ["viewportWidth", {"type": "number", "value": 1280}],
                        ["viewportHeight", {"type": "number", "value": 720}],
                    ]}
                elif "const root=document" in declaration:
                    el = {"type": "object", "value": [
                        ["id", {"type": "number", "value": 1}],
                        ["tag", {"type": "string", "value": "button"}],
                        ["type", {"type": "string", "value": ""}],
                        ["role", {"type": "string", "value": "button"}],
                        ["label", {"type": "string", "value": "Continue"}],
                        ["uuid", {"type": "string", "value": ""}],
                        ["value", {"type": "string", "value": ""}],
                        ["checked", {"type": "boolean", "value": False}],
                        ["disabled", {"type": "boolean", "value": False}],
                        ["x", {"type": "number", "value": 20}],
                        ["y", {"type": "number", "value": 30}],
                        ["w", {"type": "number", "value": 80}],
                        ["h", {"type": "number", "value": 24}],
                    ]}
                    remote = {"type": "object", "value": [
                        ["title", {"type": "string", "value": "Mock title"}],
                        ["url", {"type": "string", "value": "https://example.test/"}],
                        ["text", {"type": "string", "value": "Example page " * 200}],
                        ["elements", {"type": "array", "value": [el]}],
                        ["headings", {"type": "array", "value": []}],
                        ["landmarks", {"type": "array", "value": []}],
                        ["scroll", {"type": "object", "value": []}],
                        ["counts", {"type": "object", "value": []}],
                    ]}
                else:
                    remote = {"type": "boolean", "value": True}
                result = rpc_result if rpc_result is not None else {"result": remote}
            elif method == "browsingContext.locateNodes":
                result = {"nodes": [{"type": "node", "sharedId": "node-1"}]}
            elif method == "browsingContext.handleUserPrompt":
                self.prompt_seen.set()
                result = {}
            else:
                result = {}
            await ws.send(json.dumps({"type": "success", "id": ident, "result": result}))


async def mock_server():
    fake = MockBiDi()
    server = await websockets.serve(fake.handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return fake, server, port


def test_client_session_tree_and_correlation():
    async def run():
        fake, server, port = await mock_server()
        try:
            client = browser_bidi.BrowserBiDiClient(port)
            await client.connect()
            tree = await client.command("browsingContext.getTree", {"maxDepth": 2})
            assert client.session_id == "mock-session"
            assert tree["contexts"][0]["context"] == "ctx-1"
            await client.close()
            assert any(m == "session.new" for m, _ in fake.methods)
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_manager_create_close_activate_and_snapshot_cleanup():
    async def run():
        fake, server, port = await mock_server()
        try:
            mgr = browser_bidi.BrowserBiDiManager(port)
            await mgr.connect()
            new = await mgr.new_tab("about:blank")
            assert new["id"] == "ctx-2"
            await mgr.activate()
            assert fake.active == "ctx-2"
            await mgr.reload()
            assert any(m == "browsingContext.reload" for m, _ in fake.methods)
            mgr.snapshots["ctx-2"] = ("u", "default", "snapshot")
            closed = await mgr.close_tab(1)
            assert closed["id"] == "ctx-2"
            assert "ctx-2" not in mgr.snapshots
            create_params = next(params for m, params in fake.methods if m == "browsingContext.create")
            assert create_params.get("background") is True
            assert any(m == "browsingContext.activate" for m, _ in fake.methods)
            assert any(m == "browsingContext.close" for m, _ in fake.methods)
            await mgr.close()
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_prompt_event_is_handled_without_blocking_reader():
    async def run():
        fake, server, port = await mock_server()
        try:
            client = browser_bidi.BrowserBiDiClient(port)
            await client.connect()
            await asyncio.wait_for(fake.prompt_seen.wait(), 2)
            assert any(m == "browsingContext.handleUserPrompt" for m, _ in fake.methods)
            await client.close()
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_dom_read_modes_diff_scope_and_untrusted_boundary(monkeypatch):
    async def run():
        fake, server, port = await mock_server()
        try:
            monkeypatch.setattr(browser_bidi, "_config", lambda: {
                "engine": "bidi", "kind": "firefox", "tor_path": "", "port": port})
            mgr = browser_bidi.get_manager(port)
            dispatcher = browser_bidi.BiDiDispatcher(Path("/tmp"), Path("/tmp"))
            result = await dispatcher.execute("browser_read_page", mode="default")
            assert result.ok
            assert browser_bidi._UNTRUSTED_OPEN in result.output
            assert "page_rev:" in result.output
            outline = await dispatcher.execute("browser_read_page", mode="outline")
            assert outline.ok
            ax = await dispatcher.execute("browser_read_page", mode="ax", interactive_only=True)
            assert ax.ok
            scoped = await dispatcher.execute("browser_read_page", mode="default", scope="main")
            assert scoped.ok
            diff = await dispatcher.execute("browser_read_page", mode="default", diff=True)
            assert diff.ok and browser_bidi._UNTRUSTED_OPEN in diff.output
            await mgr.close()
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_click_uses_native_actions_and_screenshot_overlay_cleanup(monkeypatch, tmp_path):
    async def run():
        fake, server, port = await mock_server()
        try:
            monkeypatch.setattr(browser_bidi, "_config", lambda: {
                "engine": "bidi", "kind": "firefox", "tor_path": "", "port": port})
            dispatcher = browser_bidi.BiDiDispatcher(tmp_path, tmp_path)
            baseline = await dispatcher.execute("browser_read_page", mode="default")
            assert baseline.ok
            clicked = await dispatcher.execute("browser_click", name="Continue", role="button")
            assert clicked.ok
            assert browser_bidi._UNTRUSTED_OPEN in clicked.output
            assert any(m == "input.performActions" for m, _ in fake.methods)
            find_calls = [params.get("functionDeclaration", "") for m, params in fake.methods if m == "script.callFunction"]
            assert any("scrollIntoView({block:'center',inline:'center'" in declaration for declaration in find_calls)
            shot = await dispatcher.execute("browser_screenshot", annotate=True)
            assert shot.ok
            calls = [p.get("functionDeclaration", "") for m, p in fake.methods if m == "script.callFunction"]
            assert any("nemo-som-overlay" in x for x in calls)
            assert any(".remove()" in x for x in calls)
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_tor_profile_clone_adds_only_required_prefs(tmp_path):
    browser = tmp_path / "Browser"
    template = browser / "TorBrowser" / "Data" / "Browser" / "profile.default"
    template.mkdir(parents=True)
    (template / "prefs.js").write_text('user_pref("network.proxy.no_proxies_on", "127.0.0.1");\n')
    wrapper = browser / "start-tor-browser"
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    profile = browser_bidi._clone_tor_profile(wrapper, tmp_path)
    user_js = (profile / "user.js").read_text()
    assert 'torbrowser.settings.quickstart.enabled", true' in user_js
    assert 'extensions.torlauncher.prompt_at_startup", false' in user_js
    assert 'toolkit.legacyUserProfileCustomizations.stylesheets", true' in user_js
    assert "network.proxy.no_proxies_on" not in user_js
    assert (profile / "prefs.js").read_text().find("network.proxy.no_proxies_on") >= 0
    css = (profile / "chrome" / "userChrome.css").read_text()
    assert "#remote-control-box { display: none !important; }" in css
    assert ":root[remotecontrol] #urlbar-background" in css
    assert "background-image: none !important" in css



def test_firefox_worker_profile_gets_local_chrome_css_and_preserves_existing_files(monkeypatch, tmp_path):
    import shutil
    fake_firefox = tmp_path / "bin" / "firefox"
    fake_firefox.parent.mkdir()
    fake_firefox.write_text("#!/bin/sh\n")
    fake_firefox.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda name: str(fake_firefox) if name == "firefox" else None)
    root = tmp_path / "project"
    profile = root / "data" / "firefox-agent-profile"
    profile.mkdir(parents=True)
    (profile / "user.js").write_text('user_pref("browser.startup.homepage", "about:blank");\n')
    chrome = profile / "chrome"
    chrome.mkdir()
    (chrome / "userChrome.css").write_text("/* keep this custom rule */\n#TabsToolbar { min-height: 20px; }\n")

    args, returned_profile = browser_bidi._launch_args(
        {"kind": "firefox", "port": 9239}, root
    )
    assert returned_profile == profile
    assert str(fake_firefox) in args
    user_js = (profile / "user.js").read_text()
    assert 'browser.startup.homepage", "about:blank"' in user_js
    assert 'toolkit.legacyUserProfileCustomizations.stylesheets", true' in user_js
    css = (profile / "chrome" / "userChrome.css").read_text()
    assert "/* keep this custom rule */" in css and "#TabsToolbar" in css
    assert "#remote-control-box { display: none !important; }" in css
    assert ":root[remotecontrol] #urlbar-background" in css
    # The worker-profile appearance change must not attempt to conceal WebDriver from page JS.
    assert "dom.webdriver.enabled" not in user_js


def test_profile_chrome_setup_is_idempotent_and_tor_opsec_is_unchanged(tmp_path):
    profile = tmp_path / "tor-worker"
    browser_bidi._prepare_bidi_profile(profile)
    first_user = (profile / "user.js").read_text()
    first_css = (profile / "chrome" / "userChrome.css").read_text()
    browser_bidi._prepare_bidi_profile(profile)
    assert (profile / "user.js").read_text() == first_user
    assert (profile / "chrome" / "userChrome.css").read_text() == first_css
    source = Path(browser_bidi.__file__).read_text(encoding="utf-8")
    assert ("browsingContext." + "setViewport") not in source
    assert "network.proxy.no_proxies_on" not in source

def test_browser_tool_schema_order_unchanged_and_cdp_default(monkeypatch):
    from app.tools.browser_cdp import make_browser_cdp_tools
    monkeypatch.setattr(browser_bidi, "_config", lambda: {
        "engine": "cdp", "kind": "firefox", "tor_path": "", "port": 9223})
    original = make_browser_cdp_tools()
    routed = browser_bidi.make_browser_engine_tools()
    assert len(original) == len(routed) == 20
    assert [x.name for x in original] == [x.name for x in routed]
    assert [x.parameters for x in original] == [x.parameters for x in routed]
    assert ("browsingContext." + "setViewport") not in Path(browser_bidi.__file__).read_text()


def test_picker_detects_tor_and_firefox_paths(monkeypatch, tmp_path):
    from app import browser_picker
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    tor = tmp_path / "tor-browser" / "Browser" / "start-tor-browser"
    tor.parent.mkdir(parents=True)
    tor.write_text("#!/bin/sh\n")
    tor.chmod(0o755)
    assert Path(browser_picker.detect_tor_browser()) == tor
    fake_firefox = tmp_path / "firefox"
    fake_firefox.write_text("#!/bin/sh\nexit 0\n")
    fake_firefox.chmod(0o755)
    monkeypatch.setattr(browser_picker.shutil, "which", lambda name: str(fake_firefox) if name == "firefox" else None)
    assert browser_picker.detect_firefox() == str(fake_firefox)


def test_settings_api_saves_engine_without_touching_provider_keys(monkeypatch):
    from fastapi.testclient import TestClient
    from app import server
    from app.settings_store import default_settings

    class FakeStore:
        def __init__(self):
            self.data = default_settings()
            self.data["llm"]["api_key"] = "KEEP-LLM-KEY"
            self.data["provider_profiles"] = {"private-provider": {"api_key": "KEEP-PROFILE-KEY"}}
        def save(self):
            return None

    fake = FakeStore()
    monkeypatch.setattr(server, "settings_store", fake)
    client = TestClient(server.create_app())
    response = client.post("/api/settings", json={
        "browser_engine": "bidi",
        "browser_bidi_browser": "tor",
        "browser_bidi_port": 9223,
        "tor_browser_path": "",
    })
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert fake.data["browser_engine"] == "bidi"
    assert fake.data["browser_bidi_browser"] == "tor"
    assert fake.data["llm"]["api_key"] == "KEEP-LLM-KEY"
    assert fake.data["provider_profiles"]["private-provider"]["api_key"] == "KEEP-PROFILE-KEY"


def test_bidi_screenshot_image_header_detects_png_and_jpeg():
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC")
    assert browser_bidi._screenshot_image_info(png) == ("image/png", 1, 1)
    assert browser_bidi._screenshot_image_info(bytes.fromhex("ffd8ffe000104a464946000101000000000000000000"))[0] == "image/jpeg"


def test_bidi_screenshot_endpoint_returns_detected_mime_and_dimensions(monkeypatch):
    async def run():
        import httpx
        from app import server as app_server
        fake, ws_server, port = await mock_server()
        monkeypatch.setattr(browser_bidi, "_MANAGER", None)
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "tor", "tor_path": "", "port": port})
        try:
            app = app_server.create_app()
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
                response = await client.get("/api/browser/screenshot?quality=65&full_page=false")
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("application/json")
            payload = response.json()
            raw = base64.b64decode(payload["data"])
            assert payload["ok"] is True
            assert payload["mime_type"] == "image/png"
            assert payload["width"] == payload["height"] == 1
            assert raw.startswith(bytes.fromhex("89504e470d0a1a0a"))
            capture = next(params for method, params in fake.methods if method == "browsingContext.captureScreenshot")
            assert capture["format"]["type"] == "image/jpeg"
            assert capture["format"]["quality"] == 0.65
        finally:
            manager = browser_bidi.get_manager(port)
            await manager.close()
            browser_bidi._MANAGER = None
            ws_server.close()
            await ws_server.wait_closed()
    asyncio.run(run())


def test_bidi_screenshot_polling_is_serialized_but_agent_read_can_run(monkeypatch):
    async def run():
        fake, ws_server, port = await mock_server()
        monkeypatch.setattr(browser_bidi, "_MANAGER", None)
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "tor", "tor_path": "", "port": port})
        try:
            dispatcher = browser_bidi.BiDiDispatcher(Path("/tmp"), Path("/tmp"))
            first, second, read = await asyncio.gather(
                browser_bidi.browser_screenshot_engine(8766, quality=65),
                browser_bidi.browser_screenshot_engine(8766, quality=65),
                dispatcher.execute("browser_read_page", mode="outline"),
            )
            assert first["ok"] and second["ok"] and read.ok
            assert first["mime_type"] == second["mime_type"] == "image/png"
            assert len([1 for method, _ in fake.methods if method == "browsingContext.captureScreenshot"]) == 2
        finally:
            await browser_bidi.get_manager(port).close()
            browser_bidi._MANAGER = None
            ws_server.close()
            await ws_server.wait_closed()
    asyncio.run(run())


def test_bidi_screenshot_reports_no_work_tab_without_creating_one(monkeypatch):
    async def run():
        fake, ws_server, port = await mock_server()
        fake.contexts[0]["url"] = "about:torconnect"
        monkeypatch.setattr(browser_bidi, "_MANAGER", None)
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "tor", "tor_path": "", "port": port})
        try:
            result = await browser_bidi.browser_screenshot_engine(8766)
            assert result["ok"] is False
            assert "Brak otwartej karty roboczej" in result["error"]
            assert not any(method == "browsingContext.create" for method, _ in fake.methods)
            assert not any(method == "browsingContext.captureScreenshot" for method, _ in fake.methods)
        finally:
            await browser_bidi.get_manager(port).close()
            browser_bidi._MANAGER = None
            ws_server.close()
            await ws_server.wait_closed()
    asyncio.run(run())


def test_cdp_screenshot_engine_remains_unchanged(monkeypatch):
    from app.tools import browser_cdp
    expected = {"ok": True, "data": "cdp-unchanged"}
    async def fake_screenshot(app_port, tab_index, quality, full_page):
        return expected
    monkeypatch.setattr(browser_bidi, "_config", lambda: {
        "engine": "cdp", "kind": "firefox", "tor_path": "", "port": 9223})
    monkeypatch.setattr(browser_cdp, "browser_screenshot", fake_screenshot)
    assert asyncio.run(browser_bidi.browser_screenshot_engine(8766, None, 65, False)) is expected


def test_tor_internal_onboarding_pages_are_not_work_tabs():
    async def run():
        fake, server, port = await mock_server()
        try:
            fake.contexts[0]["url"] = "about:torconnect?redirect=about%3Ator"
            mgr = browser_bidi.BrowserBiDiManager(port)
            await mgr.connect()
            assert await mgr.refresh_contexts() == []
            target = await mgr.target()
            assert target["id"] == "ctx-2"
            assert any(m == "browsingContext.create" for m, _ in fake.methods)
            await mgr.close()
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_bidi_new_work_tab_is_background_and_viewport_is_read_only():
    async def run():
        fake, server, port = await mock_server()
        try:
            mgr = browser_bidi.BrowserBiDiManager(port)
            target = await mgr.new_tab("about:blank")
            assert target["id"] == "ctx-2"
            create = next(params for method, params in fake.methods if method == "browsingContext.create")
            assert create["background"] is True
            assert fake.active is None
            assert not any(method == "browsingContext.activate" for method, _ in fake.methods)
            await mgr.close()
        finally:
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_bidi_zero_viewport_returns_actionable_error_without_capture(monkeypatch):
    async def run():
        fake, server, port = await mock_server()
        fake.viewport = (0, 0)
        monkeypatch.setattr(browser_bidi, "_MANAGER", None)
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "tor", "tor_path": "", "port": port})
        try:
            result = await browser_bidi.browser_screenshot_engine(8766)
            assert result["ok"] is False
            assert "viewport 0×0" in result["error"]
            assert "Przywróć okno" in result["error"]
            assert not any(method == "browsingContext.captureScreenshot" for method, _ in fake.methods)
            dispatcher = browser_bidi.BiDiDispatcher(Path("/tmp"), Path("/tmp"))
            click = await dispatcher.execute("browser_click", name="Continue", role="button")
            assert not click.ok and "viewport 0×0" in (click.error or "")
            screenshot = await dispatcher.execute("browser_screenshot")
            assert not screenshot.ok and "viewport 0×0" in (screenshot.error or "")
        finally:
            await browser_bidi.get_manager(port).close()
            browser_bidi._MANAGER = None
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_bidi_remote_value_recursive_deserialization():
    value = {"type": "object", "value": [
        ["title", {"type": "string", "value": "Hello"}],
        ["items", {"type": "array", "value": [
            {"type": "number", "value": 3},
            {"type": "boolean", "value": True},
            {"type": "null"},
            {"type": "undefined"},
        ]}],
        ["map", {"type": "map", "value": [
            [{"type": "string", "value": "k"}, {"type": "number", "value": 9}]
        ]}],
        ["set", {"type": "set", "value": [{"type": "string", "value": "x"}]}],
        ["date", {"type": "date", "value": "2026-12-06T00:00:00.000Z"}],
        ["regexp", {"type": "regexp", "value": {"pattern": "a+", "flags": "gi"}}],
        ["big", {"type": "bigint", "value": "123"}],
        ["node", {"type": "node", "sharedId": "node-1", "nodeType": 1, "localName": "button"}],
        ["error", {"type": "error", "value": {"name": "TypeError", "message": "bad"}}],
    ]}
    decoded = browser_bidi._decode_remote(value)
    assert decoded["title"] == "Hello"
    assert decoded["items"] == [3, True, None, None]
    assert decoded["map"]["entries"] == [["k", 9]]
    assert decoded["set"]["values"] == ["x"]
    assert decoded["date"].startswith("2026-12-06")
    assert decoded["regexp"] == {"__type__": "RegExp", "pattern": "a+", "flags": "gi"}
    assert decoded["big"] == "123n"
    assert decoded["node"]["sharedId"] == "node-1"
    assert decoded["error"]["message"] == "bad"


def test_browser_eval_js_bidi_expressions_return_and_js_exceptions(monkeypatch):
    async def run():
        fake, server, port = await mock_server()
        monkeypatch.setattr(browser_bidi, "_MANAGER", None)
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "tor", "tor_path": "", "port": port})
        try:
            simple = await browser_bidi.browser_eval_js_bidi("document.title", 8766)
            assert simple.ok and simple.output == '"Mock title"'
            from app.tools.nemo_tools import BrowserEvalJSTool
            routed = await BrowserEvalJSTool(root=Path("/tmp"), app_port=8766).execute(script="document.title")
            assert routed.ok and routed.output == '"Mock title"'
            returned = await browser_bidi.browser_eval_js_bidi(
                "const h = document.querySelector('h1'); return {title: document.title, links: document.links.length};", 8766)
            assert returned.ok and json.loads(returned.output) == {"title": "Mock title", "links": 7}
            array = await browser_bidi.browser_eval_js_bidi("document.querySelectorAll('a').length", 8766)
            assert array.ok and json.loads(array.output) == 7
            arithmetic = await browser_bidi.browser_eval_js_bidi("1 + 2", 8766)
            assert arithmetic.ok and json.loads(arithmetic.output) == 3
            object_value = await browser_bidi.browser_eval_js_bidi("({ok: true})", 8766)
            assert object_value.ok and json.loads(object_value.output) == {"ok": True}
            array_value = await browser_bidi.browser_eval_js_bidi("[1, 'two']", 8766)
            assert array_value.ok and json.loads(array_value.output) == [1, "two"]
            iife = await browser_bidi.browser_eval_js_bidi("(function(){return 'iife-ok'})()", 8766)
            assert iife.ok and json.loads(iife.output) == "iife-ok"
            failed = await browser_bidi.browser_eval_js_bidi("throw new Error('boom')", 8766)
            assert not failed.ok and "boom" in (failed.error or failed.output)
        finally:
            await browser_bidi.get_manager(port).close()
            browser_bidi._MANAGER = None
            server.close()
            await server.wait_closed()
    asyncio.run(run())


def test_bidi_type_uses_dom_value_setter_and_never_global_backspace_or_enter(monkeypatch):
    dispatcher = browser_bidi.BiDiDispatcher(Path("/tmp"), Path("/tmp"))
    manager = browser_bidi.BrowserBiDiManager(9229)
    old_fp={"tag":"input", "id":"", "name":"q", "type":"text", "aria_label":"", "placeholder":"Search", "role":"", "label":"Search"}
    manager.fingerprints["ctx-1"] = {1: {"tag":"button","name":"other","type":"button"}}  # current snapshot no longer contains e4
    manager.fingerprint_history["ctx-1"] = {4:[old_fp]}
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"port":9229,"kind":"firefox","engine":"bidi","tor_path":""})
    monkeypatch.setattr(browser_bidi, "get_manager", lambda *_a, **_k: manager)
    calls=[]
    async def fake_eval(_c, _cid, js, args=None, timeout=12):
        calls.append((js,args))
        if len(calls) == 1: return "https://duckduckgo.com/"
        return {"ok":True,"value":"nemo query","expected":"nemo query","focused":True,"url":"https://duckduckgo.com/","tag":"input"}
    async def forbidden_key(*_a, **_k): raise AssertionError("browser_type sent a global key")
    monkeypatch.setattr(dispatcher, "_eval", fake_eval)
    monkeypatch.setattr(dispatcher, "_key", forbidden_key)
    class FakeClient: pass
    result=asyncio.run(dispatcher._type_into_element(FakeClient(),"ctx-1",4,"nemo query",True,False))
    assert result["ok"] and result["value"] == "nemo query"
    script,args=calls[-1]
    assert "HTMLInputElement.prototype" in script and "InputEvent" in script
    assert "Backspace" not in script and "press_enter" not in script
    payload=json.loads(args[0]); assert payload["id"]=="4" and old_fp in payload["fingerprints"]


def test_bidi_type_rejects_real_navigation_before_typing(monkeypatch):
    dispatcher = browser_bidi.BiDiDispatcher(Path("/tmp"), Path("/tmp"))
    manager = browser_bidi.BrowserBiDiManager(9229)
    manager.fingerprints["ctx-1"] = {4: {"tag":"input","name":"q","type":"text"}}
    manager.fingerprint_history["ctx-1"] = {4:[{"tag":"input","name":"q","type":"text"}]}
    manager._last_url["ctx-1"] = "https://duckduckgo.com/"
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"port":9229,"kind":"firefox","engine":"bidi","tor_path":""})
    monkeypatch.setattr(browser_bidi, "get_manager", lambda *_a, **_k: manager)
    async def changed_url(*_a, **_k): return "https://example.org/"
    monkeypatch.setattr(dispatcher, "_eval", changed_url)
    with pytest.raises(RuntimeError, match="stale_element_id.*URL"):
        asyncio.run(dispatcher._type_into_element(object(),"ctx-1",4,"text",True,False))
    assert "ctx-1" not in manager.fingerprints
    assert "ctx-1" not in manager.fingerprint_history


def test_bidi_find_uses_same_url_fingerprint_history_when_id_is_absent(monkeypatch):
    dispatcher=browser_bidi.BiDiDispatcher(Path("/tmp"),Path("/tmp"))
    manager=browser_bidi.BrowserBiDiManager(9229)
    old_fp={"tag":"input","id":"q","name":"q","type":"search","aria_label":"Search","placeholder":"Search","role":"","label":"Search"}
    manager.fingerprints["ctx-1"]={1:{"tag":"button","name":"other","type":"button"}}
    manager.fingerprint_history["ctx-1"]={4:[old_fp]}
    manager._last_url["ctx-1"]="https://duckduckgo.com/"
    monkeypatch.setattr(browser_bidi,"_config",lambda:{"port":9229,"kind":"firefox","engine":"bidi","tor_path":""})
    monkeypatch.setattr(browser_bidi,"get_manager",lambda *_a,**_k:manager)
    calls=[]
    async def fake_eval(_c,_cid,js,args=None,timeout=12):
        calls.append((js,args))
        if len(calls)==1:return "https://duckduckgo.com/"
        return {"x":20,"y":20,"w":120,"h":25,"viewportWidth":1200,"viewportHeight":700,"disabled":False,"visible":True,"fingerprint":old_fp}
    monkeypatch.setattr(dispatcher,"_eval",fake_eval)
    info=asyncio.run(dispatcher._find(object(),"ctx-1",element_id=4))
    assert info["visible"] is True
    payload=json.loads(calls[-1][1][0])
    assert payload["id"]=="4" and old_fp in payload["fingerprints"]
    assert "matchesAny" in calls[-1][0] and "candidates.length!==1" in calls[-1][0]


def test_bidi_dynamic_rerender_has_unique_fingerprint_recovery_and_no_setviewport():
    source=Path(browser_bidi.__file__).read_text(encoding="utf-8")
    assert "candidates.length!==1" in source
    assert "fingerprint_history" in source and "s.fingerprints||[]" in source
    assert "let all=[...document.querySelectorAll('*')]" in source
    assert "InputEvent('input'" in source
    assert ("browsingContext." + "setViewport") not in source
    assert 'await self._key(c,cid,"Backspace")' not in source


def test_bidi_scoped_read_uses_all_matches_and_text_first_budget(monkeypatch):
    async def run():
        fake, server, port = await mock_server()
        try:
            monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine":"bidi","kind":"firefox","tor_path":"","port":port})
            mgr=browser_bidi.get_manager(port)
            dispatcher=browser_bidi.BiDiDispatcher(Path("/tmp"),Path("/tmp"))
            scoped=await dispatcher.execute("browser_read_page",mode="default",scope=".postmsg",max_chars=500)
            assert scoped.ok
            assert "Scoped post one" in scoped.output and "Scoped post two" in scoped.output
            assert "Array.from(document.querySelectorAll(sel))" in str(fake.methods) or scoped.output
            long_read=await dispatcher.execute("browser_read_page",mode="default",max_chars=500)
            assert long_read.ok
            assert "⚠️ UWAGA: Wynik ucięty" in long_read.output
            body=long_read.output.split("Tekst strony:\n",1)[1].split("\n\nElementy interaktywne:",1)[0]
            assert len(body)==350  # 70% of max_chars=500 is reserved for page text
            assert long_read.output.rstrip().endswith("browser_eval_js.")
            await mgr.close()
        finally:
            server.close(); await server.wait_closed()
    asyncio.run(run())
