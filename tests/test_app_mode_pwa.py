from __future__ import annotations

import asyncio
import copy
import json
import struct
from pathlib import Path

from fastapi.testclient import TestClient

from app import main as main_module
from app import server
from app.settings_store import AppSettings, default_settings
from app.tools import browser_cdp


def test_window_mode_precedence_and_launch_arguments():
    settings = {"ui_window_mode": "tab"}
    assert main_module.resolve_ui_window_mode([], {}, settings) == "tab"
    assert main_module.resolve_ui_window_mode([], {"NEMO_WINDOW_MODE": "app"}, settings) == "app"
    assert main_module.resolve_ui_window_mode(["--tab-mode"], {"NEMO_WINDOW_MODE": "app"}, settings) == "tab"
    assert main_module.resolve_ui_window_mode(["--window-mode", "app"], {}, settings) == "app"

    linux_args = main_module.build_browser_launch_args(
        "/usr/bin/chromium", "http://127.0.0.1:8766/", "/tmp/nemo-profile-linux", "app", 9231
    )
    assert "--app=http://127.0.0.1:8766/?nemo_app=1" in linux_args
    assert "--window-size=1280,820" in linux_args
    assert "--remote-debugging-port=9231" in linux_args
    assert "--user-data-dir=/tmp/nemo-profile-linux" in linux_args

    windows_args = main_module.build_browser_launch_args(
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        "http://127.0.0.1:8766/", r"C:\Nemo\profile", "app", 9231
    )
    assert any(arg.startswith("--app=") for arg in windows_args)
    assert "--user-data-dir=C:\\Nemo\\profile" in windows_args
    assert "--remote-debugging-port=9231" in windows_args

    tab_args = main_module.build_browser_launch_args(
        "/usr/bin/chromium", "http://127.0.0.1:8766/", "/tmp/nemo-profile", "tab", 9222
    )
    assert not any(arg.startswith("--app=") for arg in tab_args)
    assert tab_args[-1] == "http://127.0.0.1:8766/"
    assert "--remote-debugging-port=9222" in tab_args


def test_default_and_persisted_window_mode(tmp_path):
    assert default_settings()["ui_window_mode"] == "app"
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"ui_window_mode": "tab"}), encoding="utf-8")
    assert AppSettings(path).get("ui_window_mode") == "tab"
    path.write_text(json.dumps({"ui_window_mode": "invalid"}), encoding="utf-8")
    assert AppSettings(path).get("ui_window_mode") == "app"


def test_settings_api_saves_window_mode_without_touching_provider_keys(monkeypatch):
    store = server.settings_store
    state = copy.deepcopy(store.data)
    state["provider"] = {"template": "openai_compatible", "api_key": "test-key-must-stay"}
    state["provider_profiles"] = {
        "openai_compatible": {"template": "openai_compatible", "api_key": "profile-key-must-stay"}
    }
    monkeypatch.setattr(store, "data", state)
    monkeypatch.setattr(store, "save", lambda: None)
    client = TestClient(server.create_app())

    response = client.post("/api/settings", json={"ui_window_mode": "tab"})
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert store.data["ui_window_mode"] == "tab"
    assert store.data["provider"]["api_key"] == "test-key-must-stay"
    assert store.data["provider_profiles"]["openai_compatible"]["api_key"] == "profile-key-must-stay"

    invalid = client.post("/api/settings", json={"ui_window_mode": "window"})
    assert invalid.status_code == 400
    assert store.data["ui_window_mode"] == "tab"


def test_manifest_and_real_png_icon_assets():
    client = TestClient(server.create_app())
    response = client.get("/manifest.webmanifest")
    assert response.status_code == 200
    manifest = response.json()
    assert manifest["id"] == "/"
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"
    assert manifest["display"] == "standalone"
    assert manifest["display_override"] == ["window-controls-overlay", "standalone"]
    assert manifest["name"] == "Anonymous Agent — Nemo"
    assert manifest["short_name"] == "Nemo"

    for icon in manifest["icons"]:
        image = client.get(icon["src"])
        assert image.status_code == 200
        assert image.content.startswith(b"\x89PNG\r\n\x1a\n")
        width, height = struct.unpack(">II", image.content[16:24])
        expected = 192 if "192x192" in icon["sizes"] else 512
        assert (width, height) == (expected, expected)
    apple = client.get("/static/nemo-icon-180.png")
    assert apple.status_code == 200
    assert apple.content.startswith(b"\x89PNG\r\n\x1a\n")
    assert struct.unpack(">II", apple.content[16:24]) == (180, 180)


def test_focus_active_tab_endpoint_requires_lan_pin(monkeypatch, tmp_path):
    store = server.settings_store
    state = copy.deepcopy(store.data)
    # Exercise the unchanged CDP endpoint independently of persisted user settings.
    state["browser_engine"] = "cdp"
    state["app_network"] = {**(state.get("app_network") or {}), "pin_hash": "configured"}
    monkeypatch.setattr(store, "data", state)
    runtime_file = tmp_path / "runtime.json"
    runtime_file.write_text(json.dumps({"url": "http://127.0.0.1:8766/", "port": 8765}), encoding="utf-8")
    monkeypatch.setattr(server, "RUNTIME_FILE", runtime_file)
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "valid-cookie")
    seen_ports = []

    async def fake_focus(app_port=None):
        seen_ports.append(app_port)
        return {"ok": True, "title": "Work Form", "url": "https://example.com/login"}

    monkeypatch.setattr(browser_cdp, "browser_focus_active_tab", fake_focus)
    client = TestClient(server.create_app(), base_url="https://testserver")
    denied = client.post("/api/browser/focus-active-tab", json={})
    assert denied.status_code == 401
    assert denied.json()["error"] == "lan_pin_required"

    allowed = client.post(
        "/api/browser/focus-active-tab", json={}, cookies={"nemo_lan_auth": "valid-cookie"}
    )
    assert allowed.status_code == 200
    assert allowed.json()["ok"] is True
    assert allowed.json()["title"] == "Work Form"
    assert seen_ports == [8766]


def test_cdp_focus_activates_only_the_selected_target(monkeypatch):
    manager = browser_cdp.BrowserCDPManager(app_port=8766)
    target = {"id": "target-work-1", "type": "page", "url": "https://example.com/login", "title": "Work Form"}

    async def fake_targets():
        return [target]

    calls = []

    class FakeSession:
        def __init__(self, url, timeout=5.0):
            calls.append(("connect", url))

        async def call(self, method, params, timeout=5.0):
            calls.append((method, params))
            return {}

        async def close(self):
            calls.append(("close", None))

    monkeypatch.setattr(manager, "list_targets", fake_targets)
    monkeypatch.setattr(browser_cdp, "http_json", lambda path, timeout=2.0: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/test"})
    monkeypatch.setattr(browser_cdp, "CDPSession", FakeSession)

    result = asyncio.run(manager.activate_last_target())
    assert result["id"] == "target-work-1"
    assert ("Target.activateTarget", {"targetId": "target-work-1"}) in calls
    assert calls[-1] == ("close", None)


def test_ui_and_service_worker_keep_app_mode_and_api_network_only():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app" / "ui.html").read_text(encoding="utf-8")
    sw = (root / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert 'id="uiWindowMode"' in html
    assert "Uruchamiaj Nemo jako:" in html and "Okno aplikacji — bez paska adresu i kart" in html
    assert "beforeinstallprompt" in html
    assert "focus-active-tab" in html
    assert "nemo_app=1" in (root / "app" / "main.py").read_text(encoding="utf-8")
    assert "nemo-shell-v1.4.1-r33" in sw
    assert "if(u.pathname.startsWith('/api/')){e.respondWith(fetch(e.request));return;}" in sw
    assert "nemo-icon-192.png" in sw and "nemo-icon-maskable-512.png" in sw


def test_existing_launchers_forward_optional_window_mode_flags():
    root = Path(__file__).resolve().parents[1]
    for name in ("start_nemo_linux.sh",):
        source = (root / name).read_text(encoding="utf-8")
        assert 'app.main "$@"' in source


def test_manifest_and_pwa_icons_remain_public_when_lan_pin_is_enabled(monkeypatch):
    store = server.settings_store
    state = copy.deepcopy(store.data)
    state["app_network"] = {**(state.get("app_network") or {}), "pin_hash": "configured"}
    monkeypatch.setattr(store, "data", state)
    client = TestClient(server.create_app(), base_url="https://testserver")
    assert client.get("/manifest.webmanifest").status_code == 200
    for path in ("/static/nemo-icon-180.png", "/static/nemo-icon-192.png", "/static/nemo-icon-512.png", "/static/nemo-icon-maskable-512.png"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.content[1:4] == b"PNG"


def test_runtime_app_port_uses_local_http_url_not_lan_https_port(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    runtime = data_dir / "runtime.json"
    runtime.write_text(
        json.dumps({"url": "http://127.0.0.1:8766/", "port": 8765, "lan_url": "https://203.0.113.10:8765/"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(server, "RUNTIME_FILE", runtime)
    assert server._runtime_local_app_port() == 8766
    from app.nemo_session import _read_runtime_app_port
    assert _read_runtime_app_port(tmp_path) == 8766


def test_cdp_manager_updates_protected_local_ui_port(monkeypatch):
    manager = browser_cdp.BrowserCDPManager(app_port=8765)
    monkeypatch.setattr(browser_cdp, "_MANAGER", manager)
    assert browser_cdp.get_browser_cdp_manager(8766) is manager
    assert manager.app_port == 8766


def test_cdp_reconnect_always_launches_normal_work_window(monkeypatch, tmp_path):
    import subprocess
    import urllib.error
    from app.main import _find_browser_executable

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "app_settings.json").write_text(json.dumps({"ui_window_mode": "app"}), encoding="utf-8")
    monkeypatch.setattr(main_module, "_find_browser_executable", lambda: "/usr/bin/chromium")
    monkeypatch.delenv("NEMO_WINDOW_MODE", raising=False)
    calls = {"urlopen": 0, "popen": None, "kwargs": None}

    class FakeResponse:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=1.0):
        calls["urlopen"] += 1
        if calls["urlopen"] == 1:
            raise urllib.error.URLError("not running yet")
        return FakeResponse()

    def fake_popen(args, **kwargs):
        calls["popen"] = list(args)
        calls["kwargs"] = dict(kwargs)
        return object()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    result = browser_cdp.ensure_browser_cdp(tmp_path, wait_s=2.0)
    assert result["ok"] is True
    assert result["window_mode"] == "work"
    assert "--remote-debugging-port=9222" in calls["popen"]
    assert f"--user-data-dir={data_dir / 'chrome-agent-profile'}" in calls["popen"]
    assert calls["popen"][-1] == "about:blank"
    assert not any(arg.startswith("--app=") for arg in calls["popen"])
    assert not any("127.0.0.1:8766" in arg or "nemo_app=1" in arg for arg in calls["popen"])
    assert calls["kwargs"]["shell"] is False


def test_cdp_health_probe_uses_loopback_http_without_unbound_url(monkeypatch):
    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
    monkeypatch.setattr(main_module.urllib.request, "urlopen", lambda request, timeout=1.5: Response())
    assert main_module._cdp_responds()


def test_existing_profile_process_blocks_duplicate_browser_launch(monkeypatch, tmp_path):
    class Result:
        stdout = f"1234 /usr/bin/chromium --user-data-dir={tmp_path}"
    monkeypatch.setattr(main_module, "IS_WINDOWS", False)
    monkeypatch.setattr(main_module.subprocess, "run", lambda *args, **kwargs: Result())
    assert main_module._profile_browser_process_running(str(tmp_path))
    monkeypatch.setattr(main_module, "_profile_browser_process_running", lambda *args: True)
    monkeypatch.setattr(main_module, "_find_browser_executable", lambda: "/usr/bin/chromium")
    monkeypatch.setattr(main_module.subprocess, "Popen", lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("duplicate launch")))
    assert main_module._open_browser_cdp_linux("http://127.0.0.1:8766/", "app") is False


def test_existing_app_window_marker_prevents_duplicate_launch(monkeypatch):
    class Response:
        status = 200
        def read(self):
            return json.dumps([{"type": "page", "url": "http://127.0.0.1:8766/?nemo_app=1"}]).encode()
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
    monkeypatch.setattr(main_module.urllib.request, "urlopen", lambda request, timeout=1.5: Response())
    assert main_module._cdp_has_window_mode("http://127.0.0.1:8766/", "app")
