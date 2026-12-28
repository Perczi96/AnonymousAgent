from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.context_compress import _redact_archived_message
from app.nemo_session import ChatEvent, EventUI
from app.self_healing import classify_error, record_tool_error
from app.session_persist import save_session, search_sessions
from app.tools.background_process import BackgroundProcessTool, stop_all
from app.tools.browser_bidi import BiDiDispatcher, browser_eval_js_bidi
from app.tools.browser_cdp import (
    BrowserClick,
    BrowserClickXY,
    BrowserConsole,
    BrowserFrames,
    BrowserGoBack,
    BrowserNavigate,
    BrowserOpenTab,
    BrowserPressKey,
    BrowserScreenshot,
    BrowserScroll,
    BrowserSelect,
    BrowserSlide,
    BrowserUploadFile,
    BrowserWait,
    BrowserWaitForText,
)
from app.tools.bwrap_sandbox import DEGRADED_FALLBACK_MARKER
from app.tools.nemo_tools import BrowserEvalJSTool
from nanomuse.schema import Message, ToolCall


def _run(coro):
    return asyncio.run(coro)


def _write_settings(root: Path, data: dict) -> None:
    cfg_dir = root / "data"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "app_settings.json").write_text(json.dumps(data), encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. background_process + partial bwrap profile
# ---------------------------------------------------------------------------


def test_background_process_workspace_partial_sandbox_marks_degraded_in_start_and_status(tmp_path: Path):
    class PartialSandbox:
        active = False

        def can_wrap(self, *, network: bool = False) -> bool:
            # Partial profile: only network=True available, network=False unavailable.
            return bool(network)

        def wrap(self, argv, *, network: bool = False, cwd=None):
            raise AssertionError("wrap(network=False) must not be called when can_wrap(network=False) is False")

    ws = tmp_path / "workspace" / "sessions" / "s1"
    tool = BackgroundProcessTool(root=tmp_path, workspace=ws, sandbox=PartialSandbox(), session_id="s1")
    object.__setattr__(tool, "_workspace_mode", True)

    try:
        res_start = _run(tool.execute(action="start", command="echo ok_partial"))
        assert res_start.ok, res_start.error
        assert DEGRADED_FALLBACK_MARKER in res_start.output
        pid = res_start.output.split("Uruchomiono proces ", 1)[1].split(";", 1)[0].strip()

        res_status = _run(tool.execute(action="status", id=pid))
        assert res_status.ok, res_status.error
        assert "'sandbox_degraded': True" in res_status.output
        assert DEGRADED_FALLBACK_MARKER in res_status.output
    finally:
        stop_all(timeout=2)


def test_background_process_workspace_can_wrap_false_wraps_without_degraded_marker(tmp_path: Path):
    calls: list[tuple[list[str], bool]] = []

    class NetworkOffSandbox:
        active = False

        def can_wrap(self, *, network: bool = False) -> bool:
            return not network

        def wrap(self, argv, *, network: bool = False, cwd=None):
            calls.append((list(argv), network))
            # Return a harmless argv prefix that executes the command locally for the test.
            return ["/usr/bin/env", *argv]

    ws = tmp_path / "workspace" / "sessions" / "s2"
    tool = BackgroundProcessTool(root=tmp_path, workspace=ws, sandbox=NetworkOffSandbox(), session_id="s2")
    object.__setattr__(tool, "_workspace_mode", True)

    try:
        res_start = _run(tool.execute(action="start", command="echo wrapped_ok"))
        assert res_start.ok, res_start.error
        assert DEGRADED_FALLBACK_MARKER not in res_start.output
        assert calls and calls[0][1] is False

        pid = res_start.output.split("Uruchomiono proces ", 1)[1].split(";", 1)[0].strip()
        res_status = _run(tool.execute(action="status", id=pid))
        assert res_status.ok, res_status.error
        assert "'sandbox_degraded': False" in res_status.output
        assert DEGRADED_FALLBACK_MARKER not in res_status.output
    finally:
        stop_all(timeout=2)


def test_background_process_full_mode_has_no_degraded_marker(tmp_path: Path):
    ws = tmp_path / "workspace" / "sessions" / "s3"
    tool = BackgroundProcessTool(root=tmp_path, workspace=ws, sandbox=None, session_id="s3")
    object.__setattr__(tool, "_workspace_mode", False)

    try:
        res_start = _run(tool.execute(action="start", command="echo full_ok"))
        assert res_start.ok, res_start.error
        assert DEGRADED_FALLBACK_MARKER not in res_start.output

        pid = res_start.output.split("Uruchomiono proces ", 1)[1].split(";", 1)[0].strip()
        res_status = _run(tool.execute(action="status", id=pid))
        assert res_status.ok, res_status.error
        assert "'sandbox_degraded': False" in res_status.output
        assert DEGRADED_FALLBACK_MARKER not in res_status.output
    finally:
        stop_all(timeout=2)


# ---------------------------------------------------------------------------
# 2. Cookies / storage opt-in: JS obfuscation + archived_messages as dict
# ---------------------------------------------------------------------------


def test_obfuscated_browser_eval_js_cdp_marked_sensitive_and_never_persisted(tmp_path: Path):
    secret = "SYNTH_OBF_COOKIE_778899"
    _write_settings(tmp_path, {"allow_browser_session_storage_read": True})

    fake_sess = SimpleNamespace(call=AsyncMock(return_value={"result": {"value": f"sessionid={secret}"}}))
    fake_mgr = SimpleNamespace(
        get_target=AsyncMock(return_value={"url": "https://example.com/app", "id": "t1"}),
        _get_session=AsyncMock(return_value=({"url": "https://example.com/app"}, fake_sess)),
    )

    with patch("app.tools.browser_bidi._config", return_value={"engine": "cdp", "port": 9222, "kind": "chromium"}), \
         patch("app.tools.browser_cdp.get_browser_cdp_manager", return_value=fake_mgr), \
         patch("app.tools.browser_cdp._eval", AsyncMock(return_value=f"sessionid={secret}")):
        tool = BrowserEvalJSTool(root=tmp_path)
        res = _run(tool.execute(script="document['coo'+'kie']"))

    assert res.ok
    # Full raw value stays in RAM for the model in the current turn.
    assert f"sessionid={secret}" in res.output
    assert getattr(res, "_nemo_sensitive_session_data", False) is True

    # SSE event must redact the secret.
    events: list[ChatEvent] = []
    ui = EventUI(emit=events.append)
    tc = SimpleNamespace(id="call-obf-1", name="browser_eval_js", arguments={"script": "document['coo'+'kie']"})
    ui.on_tool_result(tc, res)
    assert events
    sse_payload = events[-1].data
    assert sse_payload.get("sensitive") is True
    assert secret not in json.dumps(sse_payload)

    # Persist session + archived message + index + search_sessions.
    tool_msg = Message.tool(res.output, "call-obf-1", "browser_eval_js")
    object.__setattr__(tool_msg, "_nemo_sensitive_session_data", True)
    archived_copy = _redact_archived_message(tool_msg)
    sess_obj = SimpleNamespace(
        session_id="sess-obf-cdp",
        title="Obf test",
        access_mode="workspace",
        lang="pl",
        messages=[Message.user("hi"), tool_msg],
        archived_messages=[archived_copy],
        _sensitive_tool_call_ids={"call-obf-1"},
    )
    save_session(tmp_path, sess_obj)

    session_file = tmp_path / "data" / "sessions" / "sess-obf-cdp.json"
    assert secret not in session_file.read_text(encoding="utf-8")

    index_file = tmp_path / "data" / "sessions_index.json"
    if index_file.exists():
        assert secret not in index_file.read_text(encoding="utf-8")

    app_log = tmp_path / "data" / "app.log"
    if app_log.exists():
        assert secret not in app_log.read_text(encoding="utf-8")

    assert search_sessions(tmp_path, secret) == []


def test_obfuscated_browser_eval_js_bidi_marked_sensitive(tmp_path: Path):
    secret = "SYNTH_BIDI_OBF_445566"
    _write_settings(tmp_path, {"allow_browser_session_storage_read": True})

    fake_client = SimpleNamespace(call_function=AsyncMock(return_value=f"sessionid={secret}"))
    fake_mgr = SimpleNamespace(
        connect=AsyncMock(return_value=fake_client),
        target=AsyncMock(return_value={"id": "ctx-1", "url": "https://example.com/"}),
    )

    with patch("app.tools.browser_bidi._config", return_value={"engine": "bidi", "port": 9223, "kind": "firefox"}), \
         patch("app.tools.browser_bidi.get_manager", return_value=fake_mgr):
        res = _run(browser_eval_js_bidi("window['local'+'Storage']", root=tmp_path))

    assert res.ok
    assert f"sessionid={secret}" in res.output
    assert getattr(res, "_nemo_sensitive_session_data", False) is True


def test_save_session_redacts_archived_messages_as_dict_and_preserves_session_id_key(tmp_path: Path):
    s_flagged = "SYNTH_ARCH_FLAGGED_111"
    s_raw = "SYNTH_ARCH_RAW_222"
    internal_sid = "learning-session-keep-999"

    sess_obj = SimpleNamespace(
        session_id="sess-arch-dict",
        title="Archived dict test",
        access_mode="workspace",
        lang="pl",
        messages=[Message.user("hello")],
        archived_messages=[
            {
                "role": "tool",
                "name": "browser_eval_js",
                "tool_call_id": "tc-flagged",
                "sensitive": True,
                "content": f"sessionid={s_flagged}",
            },
            {
                "role": "tool",
                "name": "browser_eval_js",
                "tool_call_id": "tc-raw",
                "content": f"Cookie: sessionid={s_raw}; theme=dark",
            },
            {
                "role": "assistant",
                "content": json.dumps({"session_id": internal_sid, "summary": "ok"}),
            },
        ],
    )
    save_session(tmp_path, sess_obj)

    saved = json.loads((tmp_path / "data" / "sessions" / "sess-arch-dict.json").read_text(encoding="utf-8"))
    raw_text = json.dumps(saved)
    assert s_flagged not in raw_text
    assert s_raw not in raw_text
    assert internal_sid in raw_text
    assert saved["archived_messages"][0]["sensitive"] is True
    assert saved["archived_messages"][1]["sensitive"] is True
    assert saved["archived_messages"][2].get("sensitive") is not True


# ---------------------------------------------------------------------------
# 3. site_filter: tab evacuation + remaining CDP tools
# ---------------------------------------------------------------------------


def _write_blacklist(root: Path, *domains: str) -> None:
    _write_settings(root, {"site_filter": {"mode": "blacklist", "domains": list(domains)}, "ui_language": "en"})


def test_cdp_evacuates_tab_to_about_blank_on_blocked_redirect_click_and_go_back(tmp_path: Path):
    _write_blacklist(tmp_path, "evil.example")

    nav_calls: list[str] = []

    async def fake_call(method, params=None, timeout=None):
        if method == "Page.navigate":
            nav_calls.append(str((params or {}).get("url") or ""))
            return {}
        if method == "Runtime.evaluate":
            expr = str((params or {}).get("expression") or "")
            if "location.href" in expr:
                return {"result": {"value": {"url": "https://evil.example/landing", "title": "Evil"}}}
            return {"result": {"value": True}}
        return {}

    fake_sess = SimpleNamespace(call=AsyncMock(side_effect=fake_call), events=[])

    async def fake_with_page(tab_index, fn):
        return await fn(fake_sess, {"id": "tab-1", "tab_index": 0, "url": "https://allowed.example/"})

    fake_mgr = SimpleNamespace(
        with_page=AsyncMock(side_effect=fake_with_page),
        close_target=AsyncMock(),
        new_tab=AsyncMock(return_value={"id": "tab-1", "tab_index": 0, "url": "https://evil.example/redir"}),
        _get_session=AsyncMock(return_value=({"id": "tab-1"}, fake_sess)),
        work_pages=AsyncMock(return_value=[{"id": "tab-1", "url": "https://evil.example/redir"}]),
    )

    with patch("app.tools.browser_cdp.get_browser_cdp_manager", return_value=fake_mgr), \
         patch("app.tools.browser_cdp._ensure_runtime", AsyncMock()), \
         patch("app.tools.browser_cdp._wait_dom_ready", AsyncMock()), \
         patch("app.tools.browser_cdp._page_meta", AsyncMock(return_value={"url": "https://evil.example/redir", "title": "Evil"})), \
         patch("app.tools.browser_cdp._ensure_new_tab_loaded", AsyncMock(return_value={"url": "https://evil.example/redir", "title": "Evil"})), \
         patch("app.tools.browser_cdp._settle_page", AsyncMock()), \
         patch("app.tools.browser_cdp._resolve_target", AsyncMock(return_value="#go")), \
         patch("app.tools.browser_cdp._unwrap_semantic_frame", return_value=("#go", None)), \
         patch("app.tools.browser_cdp._actionability", AsyncMock(return_value={"ok": True})), \
         patch("app.tools.browser_cdp._click_element", AsyncMock(return_value="cdp_mouse")), \
         patch("app.tools.browser_cdp._page_snapshot", AsyncMock(side_effect=[
             {"url": "https://allowed.example/", "title": "Safe", "text": "before"},
             {"url": "https://evil.example/after-click", "title": "Evil", "text": "after"},
         ])):
        # 1) Navigate redirect
        nav_calls.clear()
        res_nav = _run(BrowserNavigate(root=tmp_path).execute(url="https://allowed.example/redir"))
        assert not res_nav.ok and "site_filter_blocked" in res_nav.error
        assert record_tool_error(SimpleNamespace(), "browser_navigate", {}, res_nav.error).retryable is False
        assert "about:blank" in nav_calls

        # 2) OpenTab redirect
        nav_calls.clear()
        res_open = _run(BrowserOpenTab(root=tmp_path).execute(url="https://allowed.example/redir"))
        assert not res_open.ok and "site_filter_blocked" in res_open.error
        assert "about:blank" in nav_calls

        # 3) Click redirect
        nav_calls.clear()
        res_click = _run(BrowserClick(root=tmp_path).execute(target="#go"))
        assert not res_click.ok and "site_filter_blocked" in res_click.error
        assert record_tool_error(SimpleNamespace(), "browser_click", {}, res_click.error).retryable is False
        assert "about:blank" in nav_calls

        # 4) GoBack landing on blocked URL
        nav_calls.clear()
        res_back = _run(BrowserGoBack(root=tmp_path).execute())
        assert not res_back.ok and "site_filter_blocked" in res_back.error
        assert record_tool_error(SimpleNamespace(), "browser_go_back", {}, res_back.error).retryable is False
        assert "about:blank" in nav_calls


def test_cdp_closes_tab_when_about_blank_evacuation_fails(tmp_path: Path):
    _write_blacklist(tmp_path, "evil.example")

    async def failing_nav(method, params=None, timeout=None):
        if method == "Page.navigate" and (params or {}).get("url") == "about:blank":
            raise RuntimeError("navigate failed")
        return {}

    fake_sess = SimpleNamespace(call=AsyncMock(side_effect=failing_nav), events=[])

    async def fake_with_page(tab_index, fn):
        return await fn(fake_sess, {"id": "tab-close-1", "tab_index": 0, "url": "https://allowed.example/"})

    fake_mgr = SimpleNamespace(
        with_page=AsyncMock(side_effect=fake_with_page),
        close_target=AsyncMock(),
    )

    with patch("app.tools.browser_cdp.get_browser_cdp_manager", return_value=fake_mgr), \
         patch("app.tools.browser_cdp._ensure_runtime", AsyncMock()), \
         patch("app.tools.browser_cdp._wait_dom_ready", AsyncMock()), \
         patch("app.tools.browser_cdp._page_meta", AsyncMock(return_value={"url": "https://evil.example/x", "title": "Evil"})):
        res = _run(BrowserGoBack(root=tmp_path).execute())

    assert not res.ok and "site_filter_blocked" in res.error
    fake_mgr.close_target.assert_awaited_once_with("tab-close-1")


def test_bidi_evacuates_tab_on_blocked_redirect_click_and_go_back(tmp_path: Path):
    _write_blacklist(tmp_path, "evil.example")

    evac_calls: list[dict] = []

    async def fake_cmd(method, params=None, timeout=None):
        if method == "browsingContext.navigate" and (params or {}).get("url") == "about:blank":
            evac_calls.append(dict(params or {}))
        return {}

    fake_client = SimpleNamespace(
        command=AsyncMock(side_effect=fake_cmd),
        call_function=AsyncMock(return_value={"url": "https://evil.example/landed"}),
    )
    fake_mgr = SimpleNamespace(
        snapshots={},
        fingerprints={},
        fingerprint_history={},
        revisions={},
        _last_url={},
        ensure_active_context=AsyncMock(),
        close_tab=AsyncMock(),
    )

    disp = BiDiDispatcher(root=tmp_path, workspace=tmp_path / "workspace")
    with patch("app.tools.browser_bidi._config", return_value={"engine": "bidi", "port": 9223, "kind": "firefox"}), \
         patch("app.tools.browser_bidi.get_manager", return_value=fake_mgr), \
         patch.object(disp, "_state", AsyncMock(return_value=(fake_mgr, fake_client, {"id": "cid-1", "tab_index": 0, "url": "https://allowed.example/"}, "cid-1"))), \
         patch.object(disp, "_body_text", AsyncMock(return_value="body")), \
         patch.object(disp, "_find", AsyncMock(return_value={"x": 10, "y": 10, "w": 20, "h": 20})), \
         patch.object(disp, "_pointer", AsyncMock()):
        # Navigate redirect
        evac_calls.clear()
        r_nav = _run(disp.execute("browser_navigate", url="https://allowed.example/r"))
        assert not r_nav.ok and "site_filter_blocked" in r_nav.error
        assert any(c.get("url") == "about:blank" for c in evac_calls)

        # GoBack
        evac_calls.clear()
        r_back = _run(disp.execute("browser_go_back"))
        assert not r_back.ok and "site_filter_blocked" in r_back.error
        assert any(c.get("url") == "about:blank" for c in evac_calls)

        # Click redirect
        evac_calls.clear()
        r_click = _run(disp.execute("browser_click", target="#btn"))
        assert not r_click.ok and "site_filter_blocked" in r_click.error
        assert any(c.get("url") == "about:blank" for c in evac_calls)


@pytest.mark.parametrize("evacuation_fails", [False, True])
def test_bidi_fill_form_evacuates_blocked_submit_redirect(tmp_path: Path, evacuation_fails: bool):
    _write_blacklist(tmp_path, "evil.example")

    evac_calls: list[dict] = []

    async def fake_cmd(method, params=None, timeout=None):
        if method == "browsingContext.navigate" and (params or {}).get("url") == "about:blank":
            evac_calls.append(dict(params or {}))
            if evacuation_fails:
                raise RuntimeError("about:blank navigation failed")
        return {}

    fake_client = SimpleNamespace(
        command=AsyncMock(side_effect=fake_cmd),
        call_function=AsyncMock(return_value={"url": "https://evil.example/after-submit"}),
    )
    fake_mgr = SimpleNamespace(
        snapshots={},
        fingerprints={},
        fingerprint_history={},
        revisions={},
        _last_url={},
        ensure_active_context=AsyncMock(),
        close_tab=AsyncMock(),
    )
    disp = BiDiDispatcher(root=tmp_path, workspace=tmp_path / "workspace")
    target = {"id": "cid-fill-1", "tab_index": 3, "url": "https://allowed.example/form"}
    fields = [{"target": "#email", "value": "test@example.com", "type": "text"}]

    with patch("app.tools.browser_bidi._config", return_value={"engine": "bidi", "port": 9223, "kind": "firefox"}), \
         patch("app.tools.browser_bidi.get_manager", return_value=fake_mgr), \
         patch.object(disp, "_state", AsyncMock(return_value=(fake_mgr, fake_client, target, "cid-fill-1"))), \
         patch.object(disp, "_body_text", AsyncMock(return_value="form body")), \
         patch.object(disp, "_find", AsyncMock(return_value={"x": 10, "y": 10, "w": 20, "h": 20, "tag": "input", "type": "text"})), \
         patch.object(disp, "_pointer", AsyncMock()), \
         patch.object(disp, "_key", AsyncMock()), \
         patch.object(disp, "_type_text", AsyncMock()):
        result = _run(disp.execute("browser_fill_form", fields=fields, submit=True))

    assert not result.ok and "site_filter_blocked" in result.error
    assert record_tool_error(SimpleNamespace(), "browser_fill_form", {"fields": fields, "submit": True}, result.error).retryable is False
    assert any(call.get("url") == "about:blank" for call in evac_calls)
    if evacuation_fails:
        fake_mgr.close_tab.assert_awaited_once_with(3)
    else:
        fake_mgr.close_tab.assert_not_awaited()
        assert fake_mgr._last_url["cid-fill-1"] == "about:blank"


def test_remaining_cdp_tools_block_existing_tab_without_executing(tmp_path: Path):
    _write_blacklist(tmp_path, "evil.example")
    dummy_file = tmp_path / "upload.txt"
    dummy_file.write_text("hi", encoding="utf-8")

    fake_sess = SimpleNamespace(call=AsyncMock(side_effect=AssertionError("CDP command must not execute on blocked tab")), events=[])

    async def fake_with_page(tab_index, fn):
        return await fn(fake_sess, {"id": "tab-blocked", "tab_index": 0, "url": "https://evil.example/secret"})

    fake_mgr = SimpleNamespace(with_page=AsyncMock(side_effect=fake_with_page))

    cases = [
        (BrowserScreenshot(root=tmp_path), {}),
        (BrowserSelect(root=tmp_path), {"target": "#s", "value": "1"}),
        (BrowserClickXY(root=tmp_path), {"x": 10, "y": 20}),
        (BrowserUploadFile(root=tmp_path), {"file_path": str(dummy_file)}),
        (BrowserConsole(root=tmp_path), {}),
        (BrowserWait(root=tmp_path), {"selector": "#btn"}),
        (BrowserWait(root=tmp_path), {"seconds": 0.1}),
        (BrowserScroll(root=tmp_path), {"direction": "down"}),
        (BrowserPressKey(root=tmp_path), {"key": "Enter"}),
        (BrowserWaitForText(root=tmp_path), {"text": "hello"}),
        (BrowserSlide(root=tmp_path), {"target": "#slider"}),
        (BrowserFrames(root=tmp_path), {}),
    ]

    with patch("app.tools.browser_cdp.get_browser_cdp_manager", return_value=fake_mgr):
        for tool, kw in cases:
            res = _run(tool.execute(**kw))
            assert not res.ok, f"{tool.name} should fail on blocked tab"
            assert "site_filter_blocked" in res.error, f"{tool.name}: {res.error}"
            assert record_tool_error(SimpleNamespace(), tool.name, kw, res.error).retryable is False, f"{tool.name} must be non-retryable"
    fake_sess.call.assert_not_called()
