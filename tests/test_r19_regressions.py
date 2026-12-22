from __future__ import annotations

import ast
import json
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tools import browser_cdp


def test_chromium_reconnect_launches_normal_work_window(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "app_settings.json").write_text(json.dumps({"ui_window_mode": "app"}), encoding="utf-8")
    captured = {}
    calls = {"urlopen": 0}

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    def fake_urlopen(_request, timeout=1.0):
        calls["urlopen"] += 1
        if calls["urlopen"] == 1:
            raise urllib.error.URLError("CDP not ready")
        return Response()

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return SimpleNamespace(pid=4321)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    monkeypatch.setattr("app.main._find_browser_executable", lambda: "/usr/bin/chromium")
    monkeypatch.setattr("app.main._profile_browser_process_running", lambda *_a, **_kw: False)

    result = browser_cdp.ensure_browser_cdp(tmp_path, wait_s=2.0)

    assert result["ok"] and result["launched"]
    assert result["window_mode"] == "work"
    argv = captured["argv"]
    assert isinstance(argv, list)
    assert argv[0] == "/usr/bin/chromium"
    assert "--remote-debugging-port=9222" in argv
    assert f"--user-data-dir={data / 'chrome-agent-profile'}" in argv
    assert argv[-1] == "about:blank"
    assert not any(arg.startswith("--app=") for arg in argv)
    assert not any("127.0.0.1:8766" in arg or "nemo_app=1" in arg for arg in argv)
    assert captured["kwargs"]["shell"] is False
    assert captured["kwargs"]["start_new_session"] is True


def test_chromium_reconnect_does_not_launch_duplicate_when_cdp_is_live(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "app_settings.json").write_text('{"ui_window_mode":"app"}', encoding="utf-8")

    class Response:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_kw: Response())
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: pytest.fail("duplicate Chromium launch"))
    result = browser_cdp.ensure_browser_cdp(tmp_path)
    assert result == {"ok": True, "already": True}


def test_browser_open_tab_uses_same_window_target(tmp_path):
    source = Path("app/tools/browser_cdp.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    method = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "new_tab"
    )
    code = ast.get_source_segment(source, method) or ""
    assert '"Target.createTarget"' in code
    assert '"newWindow": False' in code


def test_work_browser_close_does_not_signal_nemo_ui_shutdown():
    server = Path("app/server.py").read_text(encoding="utf-8")
    ui = Path("app/ui.html").read_text(encoding="utf-8")
    cdp = Path("app/tools/browser_cdp.py").read_text(encoding="utf-8")
    assert '/api/client-closing' in ui and 'sendBeacon' in ui
    assert 'beforeunload' in ui
    assert '"about:blank"' in cdp
    assert 'if closing and (now - closing) >= 4.0' in server
    # Worker starts on about:blank; only the UI document has the closing beacon.
    assert "nemo_app=1" not in cdp[cdp.index("async def ensure_browser_cdp"):cdp.index("class BrowserClickXY")]


def test_plan_panel_is_portaled_above_composer_and_bounded():
    js = Path("app/static/nemo_addons.js").read_text(encoding="utf-8")
    css = Path("app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "ensurePlanSlot()" in js
    assert "composer.parentNode.insertBefore(slot,composer)" in js
    assert "slot.insertBefore(pill,slot.firstChild)" in js
    assert ".nemo-plan-slot" in css
    assert "grid-row:4!important" in css
    assert ".main>.composer{grid-row:5!important" in css
    assert "max-height:155px!important" in css
    assert "max-height:120px!important;overflow-y:auto!important" in css
    assert "positionScrollButton()" in js

