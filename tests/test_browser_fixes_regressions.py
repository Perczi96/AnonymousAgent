from __future__ import annotations

import asyncio
import inspect
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import self_healing
from app.tools import browser_bidi, browser_cdp, browser_window_guard


def test_stale_element_id_is_blocked_until_fresh_browser_read_or_navigation():
    session = SimpleNamespace()
    args = {"element_id": 1}
    info = self_healing.record_tool_error(
        session, "browser_type", args,
        "stale_element_id: element_id=1 nie istnieje w aktualnym DOM",
    )
    assert info.error_type == "stale_element"
    assert self_healing.is_loop_detected(session, "browser_type", args)
    assert self_healing.should_allow_retry(session, "browser_type", args)[0] is False

    # The successful browser_read_page / navigate / open_tab / go_back path calls this.
    self_healing.reset_stale_element_errors(session)
    assert not self_healing.is_loop_detected(session, "browser_type", args)
    assert self_healing.should_allow_retry(session, "browser_type", args) == (True, None)
    assert not any(x.error_type == "stale_element" for x in self_healing.get_healing_state(session).error_history.values())


def test_stale_element_is_not_unlocked_by_unrelated_errors():
    session = SimpleNamespace()
    args = {"element_id": 1}
    self_healing.record_tool_error(session, "browser_click", args, "stale_element_id: element_id=1")
    self_healing.record_tool_error(session, "browser_screenshot", {}, "TimeoutError")
    assert self_healing.is_loop_detected(session, "browser_type", args)
    assert self_healing.should_allow_retry(session, "browser_type", args)[0] is False


def test_known_browser_errors_have_specific_non_retryable_categories():
    kind, hint = self_healing.classify_error("Ten element nie jest listą rozwijaną (not_select:input).")
    assert kind == "wrong_element_type"
    assert "browser_fill_form" in hint and "browser_type" in hint and "browser_click" in hint
    info = self_healing.record_tool_error(SimpleNamespace(), "browser_select", {"element_id": 5}, "not_select:input")
    assert not info.retryable

    kind, hint = self_healing.classify_error("Nie ma karty roboczej o numerze 1. Najpierw użyj browser_list_tabs.")
    assert kind == "invalid_tab_index"
    assert "browser_list_tabs" in hint
    info = self_healing.record_tool_error(SimpleNamespace(), "browser_screenshot", {"tab_index": 1}, "Nie ma karty roboczej o numerze 1.")
    assert not info.retryable


def test_empty_timeout_exception_never_formats_as_empty_screenshot_error(tmp_path, monkeypatch):
    assert browser_cdp._exception_message(asyncio.TimeoutError()) == "TimeoutError"
    assert browser_bidi._exception_message(asyncio.TimeoutError()) == "TimeoutError"

    class Session:
        async def call(self, method, params=None, timeout=1):
            if method == "Page.captureScreenshot":
                raise asyncio.TimeoutError()
            if method == "Runtime.evaluate":
                return {"result": {"value": "complete"}}
            return {}

    class Manager:
        async def with_page(self, tab_index, callback):
            return await callback(Session(), {"id": "test-target", "url": "https://example.test"})

    async def run(tmp_path, monkeypatch):
        monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda _port=None: Manager())
        tool = browser_cdp.BrowserScreenshot(app_port=8766, root=tmp_path, workspace=tmp_path)
        result = await tool.execute(full_page=False)
        assert not result.ok
        assert "TimeoutError" in result.error
        assert not result.error.endswith(": ")

    def sync_run(tmp_path, monkeypatch):
        asyncio.run(run(tmp_path, monkeypatch))

    sync_run(tmp_path, monkeypatch)


def test_cdp_semantic_type_resolver_supports_nested_labels_names_and_attributes():
    js = browser_cdp.SEMANTIC_FIND_JS
    assert "e.getAttribute('name')" in js
    assert "e.labels" in js
    assert "e.closest('label')" in js
    assert "getAttribute('placeholder')" in js
    assert "getAttribute('aria-label')" in js
    assert "[\\s:*＊]+$" in js


def test_bidi_type_resolver_supports_nested_labels_and_non_id_locators():
    source = inspect.getsource(browser_bidi.BiDiDispatcher._type_into_element)
    assert "locator=None" in source
    assert "q.label||q.name||q.target" in source
    assert "getAttribute('name')" in source
    assert "e.labels" in source
    assert "getAttribute('placeholder')" in source
    assert "getAttribute('aria-label')" in source


def test_x11_focus_guard_keeps_worker_below_and_restores_previous_window(monkeypatch):
    calls = []
    monkeypatch.setattr(browser_window_guard, "_windows", lambda: [("0xA", 111), ("0xB", 222)])
    monkeypatch.setattr(browser_window_guard, "_has_profile", lambda pid, marker: pid == 111)
    monkeypatch.setattr(browser_window_guard.os, "name", "posix")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(browser_window_guard.subprocess, "run", lambda args, **kw: calls.append(args) or SimpleNamespace(stdout="", returncode=0))

    matched = browser_window_guard.guard_profile_windows("/tmp/worker-profile", previous_active="0xB")
    assert matched == ["0xA"]
    assert ["wmctrl", "-ir", "0xA", "-b", "add,below"] in calls
    assert ["wmctrl", "-ia", "0xB"] in calls


def test_explicit_foreground_action_removes_below_and_activates_worker(monkeypatch):
    calls = []
    monkeypatch.setattr(browser_window_guard, "_windows", lambda: [("0xA", 111)])
    monkeypatch.setattr(browser_window_guard, "_has_profile", lambda pid, marker: True)
    monkeypatch.setattr(browser_window_guard.os, "name", "posix")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(browser_window_guard.subprocess, "run", lambda args, **kw: calls.append(args) or SimpleNamespace(stdout="", returncode=0))
    assert browser_window_guard.raise_profile_windows("/tmp/worker-profile") == ["0xA"]
    assert ["wmctrl", "-ir", "0xA", "-b", "remove,below"] in calls
    assert ["wmctrl", "-ia", "0xA"] in calls


def test_bidi_tor_backend_never_changes_viewport_and_only_explicit_activate_raises():
    source = Path(browser_bidi.__file__).read_text(encoding="utf-8")
    assert "browsingContext.setViewport" not in source
    activate_body = inspect.getsource(browser_bidi.BrowserBiDiManager.activate)
    assert "raise_profile_windows" in activate_body
    assert "browsingContext.activate" in activate_body
    assert "raise_profile_windows" not in inspect.getsource(browser_bidi.BiDiDispatcher.execute)


def test_cdp_only_explicit_focus_path_raises_worker_window():
    source = Path(browser_cdp.__file__).read_text(encoding="utf-8")
    body = inspect.getsource(browser_cdp.BrowserCDPManager.activate_last_target)
    assert "raise_profile_windows" in body
    assert "Target.activateTarget" in body
    # Normal input and screenshot paths must not call Target.activateTarget.
    assert source.count('"Target.activateTarget"') == 1


def test_bidi_screenshot_endpoint_formats_empty_timeout(monkeypatch):
    class Manager:
        _screenshot_lock = asyncio.Lock()

        async def connect(self):
            raise asyncio.TimeoutError()

    async def run():
        monkeypatch.setattr(browser_bidi, "_config", lambda: {
            "engine": "bidi", "kind": "firefox", "tor_path": "", "port": 9231,
        })
        monkeypatch.setattr(browser_bidi, "get_manager", lambda *_args, **_kwargs: Manager())
        result = await browser_bidi.browser_screenshot_engine(app_port=8766)
        assert result["ok"] is False
        assert result["error"].startswith("Błąd zrzutu ekranu (BiDi): TimeoutError")
        assert not result["error"].endswith(": ")

    asyncio.run(run())


def test_nemo_session_resets_stale_blocks_only_after_successful_fresh_browser_actions():
    source = Path("app/nemo_session.py").read_text(encoding="utf-8")
    assert "if result.ok and (" in source
    assert '"browser_navigate", "browser_open_tab", "browser_go_back"' in source
    assert 'name == "browser_read_page"' in source
    assert "reset_stale_element_errors(self)" in source
    assert 'str(args.get("mode") or "default").lower() != "network"' in source
