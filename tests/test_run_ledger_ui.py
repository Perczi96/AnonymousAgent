"""PR 3 tests: Run-ledger resume banner UI, PL/EN i18n, SW cache r57, XSS safety, and Headless Chrome."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from nanomuse.schema import Message

from app import server
from app.nemo_session import NemoSession
from app.run_ledger import RunLedgerStore
from app.settings_store import AppSettings
from app.version import APP_VERSION

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_resume_i18n_blocks() -> tuple[dict[str, str], dict[str, str]]:
    text = (REPO_ROOT / "app" / "static" / "nemo_i18n.js").read_text(encoding="utf-8")
    parts = text.split("/* Composer, queue, resume, context */")
    assert len(parts) == 3, "Expected exactly PL and EN /* Composer, queue, resume, context */ sections"
    pl_raw = parts[1].split("bg_processes:")[0]
    en_raw = parts[2].split("bg_processes:")[0]

    def parse(block: str) -> dict[str, str]:
        return dict(re.findall(r"^\s*(resume_[a-z0-9_]+)\s*:\s*'((?:\\'|[^'])*)'", block, flags=re.M))

    return parse(pl_raw), parse(en_raw)


def _extract_resume_js_block() -> str:
    html = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    start = html.index("const RESUME_AUTO_COLLAPSE_THRESHOLD=")
    end = html.index("let taskTimerStartedAt=0", start)
    return html[start:end]


def _stage_ui_links(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    ui_link = app_dir / "ui.html"
    if not ui_link.exists():
        ui_link.symlink_to(REPO_ROOT / "app" / "ui.html")
    static_link = app_dir / "static"
    if not static_link.exists():
        static_link.symlink_to(REPO_ROOT / "app" / "static")


def _find_chrome() -> str | None:
    return shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_settings_dict(lang: str = "pl", theme: str = "dark") -> dict[str, Any]:
    return {
        "onboarding_status": "completed",
        "ui_language": lang,
        "theme": theme,
        "llm": {
            "provider": "openai",
            "model": "test-model",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "sk-dummy-ui-test-key",
        },
        "max_tool_calls_per_task": 30,
    }


class _FakeLLMResp:
    def __init__(self, content: str):
        self.content = content
        self.tool_calls: list[Any] = []
        self.finish_reason = "stop"
        self.usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        self.model = "test-model"

    def to_message(self) -> Message:
        return Message.assistant(self.content)


class _FakeLLM:
    def __init__(self, content: str = "Resumed OK"):
        self.content = content
        self.calls: list[list[Any]] = []

    async def ask(self, messages, **kwargs):
        self.calls.append(list(messages))
        return _FakeLLMResp(self.content)


# ---------------------------------------------------------------------------
# Static contracts: markup, accessibility, XSS safety, i18n, SW cache r57, KV-Cache
# ---------------------------------------------------------------------------


def test_resume_ui_static_markup_accessibility_and_no_innerhtml():
    html = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    markup = re.sub(r"<style\b[^>]*>.*?</style>", "", markup, flags=re.S | re.I)

    ids = re.findall(r'\bid="([^"]+)"', markup)
    dups = {k: v for k, v in Counter(ids).items() if v > 1}
    assert not dups, f"Duplicate DOM IDs in app/ui.html: {dups}"

    for required_id in (
        "resumeBar",
        "resumeText",
        "resumeMeta",
        "resumeNotice",
        "resumeWarning",
        "resumeSummaryRow",
        "resumeCounts",
        "resumeStepsToggle",
        "resumeStepsList",
        "resumeBtn",
        "resumeRepeatBtn",
        "resumeDiscardBtn",
        "resumeHideBtn",
        "resumeRepeatModal",
        "resumeRepeatModalTitle",
        "resumeRepeatModalBody",
        "resumeRepeatCancelBtn",
        "resumeRepeatConfirmBtn",
        "resumeRepeatModalClose",
    ):
        assert f'id="{required_id}"' in markup, f"Missing #{required_id}"

    # Accessibility & safe DOM construction checks
    assert 'id="resumeBar" class="resume-bar" role="region"' in markup
    assert 'id="resumeWarning" class="resume-unknown-warning" role="alert" hidden' in markup
    assert 'id="resumeStepsToggle" class="resume-steps-toggle" type="button" aria-expanded="false" aria-controls="resumeStepsList"' in markup
    assert 'id="resumeRepeatModal" class="modal-overlay"' not in markup  # class comes first
    assert 'class="modal-overlay" id="resumeRepeatModal" role="dialog" aria-modal="true"' in markup

    js_block = _extract_resume_js_block()
    assert "innerHTML" not in js_block
    assert "outerHTML" not in js_block
    assert "document.write" not in js_block
    assert "console." not in js_block
    assert "eval(" not in js_block

    # Legacy compatibility hooks preserved
    assert "updateResumeBar(d.plan||[],!!d.interrupted)" in html
    assert "async function continueTask(" in html
    assert "resume_run_id" in html
    assert "resume_mode" in html


def test_resume_i18n_pl_en_complete_parity():
    pl_map, en_map = _extract_resume_i18n_blocks()
    assert set(pl_map) == set(en_map), (
        f"PL/EN mismatch: only_pl={sorted(set(pl_map)-set(en_map))}, only_en={sorted(set(en_map)-set(pl_map))}"
    )

    html = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    js_block = _extract_resume_js_block()
    used_keys = set(re.findall(r'data-i18n(?:-[a-z-]+)?="(resume_[a-z0-9_]+)"', html))
    used_keys |= set(re.findall(r"nt\('(resume_[a-z0-9_]+)'", js_block))
    missing_pl = used_keys - set(pl_map)
    missing_en = used_keys - set(en_map)
    assert not missing_pl, f"Missing PL resume_* keys: {sorted(missing_pl)}"
    assert not missing_en, f"Missing EN resume_* keys: {sorted(missing_en)}"
    for k in used_keys:
        assert pl_map[k].strip(), f"Empty PL translation for {k}"
        assert en_map[k].strip(), f"Empty EN translation for {k}"


def test_resume_ui_cache_r57_version_and_kv_cache_frozen(tmp_path):
    assert APP_VERSION == "1.5.2"
    assert (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.5.2"

    sw = (REPO_ROOT / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.5.2-r57';" in sw
    assert "nemo-shell-v1.5.2-r56" in sw
    assert "?v=20261230-v1.5.2-r56" not in sw
    assert sw.count("?v=20261230-v1.5.2-r57") == 8

    ui = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    assert "?v=20261230-v1.5.2-r56" not in ui
    assert ui.count("?v=20261230-v1.5.2-r57") == 8

    css = (REPO_ROOT / "app" / "static" / "nemo_addons.css").read_text(encoding="utf-8")
    resume_css = css[css.index("/* v1.6.0 PR 3: Run-ledger resume banner"):]
    assert "backdrop-filter" not in resume_css
    assert '[data-theme="light"] .resume-unknown-warning' in resume_css

    sess = NemoSession(tmp_path, _make_settings_dict(), "kv-pr3-check", "workspace", load_existing=False)
    tools = sess._get_kv_tool_params()
    assert len(tools) == 36
    assert sess._get_kv_prefix_bytes() == sess._get_kv_prefix_bytes()


# ---------------------------------------------------------------------------
# Headless Chrome (Playwright) end-to-end verification
# ---------------------------------------------------------------------------


def _start_live_server(tmp_path: Path, monkeypatch, lang: str = "pl", theme: str = "dark"):
    import uvicorn

    _stage_ui_links(tmp_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    server.SESSIONS.clear()
    server.ACTIVE_CHATS.clear()
    server.INTERRUPTED_SESSIONS.clear()

    settings = AppSettings(tmp_path / "data" / "app_settings.json")
    settings.data.update(_make_settings_dict(lang=lang, theme=theme))
    settings.save()
    monkeypatch.setattr(server, "settings_store", settings)

    port = _free_port()
    orig_snap = server._security_host_snapshot
    monkeypatch.setattr(
        server,
        "_security_host_snapshot",
        lambda: (orig_snap()[0] | {"127.0.0.1", "localhost"}, orig_snap()[1] | {port}),
    )
    config = uvicorn.Config(server.create_app(), host="127.0.0.1", port=port, log_level="warning", ws="none")
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return uv_server, thread, f"http://127.0.0.1:{port}"
        except OSError:
            time.sleep(0.05)
    uv_server.should_exit = True
    thread.join(timeout=2)
    raise RuntimeError("Live uvicorn server failed to start")


def _seed_crashed_session(
    tmp_path: Path,
    sid: str,
    run_id: str,
    *,
    with_unknown: bool = True,
    xss_tool: bool = False,
    step_count: int = 2,
    plan: list[dict[str, Any]] | None = None,
) -> tuple[NemoSession, RunLedgerStore]:
    sess = NemoSession(tmp_path, _make_settings_dict(), sid, "workspace", load_existing=False)
    sess.title = f"Sesja {sid}"
    sess.messages.append(Message.user(f"Task for {sid}"))
    sess.user_msg_count = 1
    sess.plan = plan or [
        {"id": "p1", "text": "Step 1", "status": "done"},
        {"id": "p2", "text": "Step 2", "status": "in_progress"},
    ]
    sess.interrupted = True
    sess.llm = _FakeLLM("Resumed cleanly!")
    sess.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    sess.save(touch=True)

    store = RunLedgerStore(tmp_path)
    now = time.time() - 30.0
    store.begin_run(run_id=run_id, session_id=sid, plan_snapshot=sess.plan, now=now)
    for idx in range(step_count):
        s_seq = store.record_step_intended(
            run_id=run_id,
            tool_name="web_search",
            args={"query": f"q-{idx}"},
            mutating=False,
            now=now + idx + 1,
        )
        store.record_step_result(
            run_id=run_id,
            seq=s_seq,
            status="completed",
            result_summary=f"ok-{idx}",
            now=now + idx + 1.5,
        )
    if with_unknown:
        tool_name = "<script>window.__xssHit=1</script>files" if xss_tool else "files"
        args = (
            {"action": "write", "path": "<img src=x onerror='window.__xssHit=2'>report.txt"}
            if xss_tool
            else {"action": "write", "path": "report.txt", "content": "abc"}
        )
        store.record_step_intended(
            run_id=run_id,
            tool_name=tool_name,
            args=args,
            mutating=True,
            now=now + step_count + 2,
        )
    store.recover_crashed_runs(now=now + step_count + 5)
    server.SESSIONS[sid] = sess
    server.INTERRUPTED_SESSIONS[sid] = True
    return sess, store


def test_resume_banner_headless_chrome_flows_xss_and_mobile(tmp_path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chrome = _find_chrome()
    if not chrome:
        pytest.skip("No Chromium/Chrome executable installed in this environment")

    # Seed sessions:
    # 1. With unknown + XSS payload (verify render, escaping, cancel repeat, confirm repeat or verify)
    s_unknown, store = _seed_crashed_session(
        tmp_path, "ui-unk", "run-unk-1", with_unknown=True, xss_tool=True, step_count=6
    )
    # 2. Without unknown steps (repeat button must be hidden)
    _seed_crashed_session(tmp_path, "ui-no-unk", "run-no-unk-1", with_unknown=False, step_count=2)
    # 3. Fallback without any run in ledger
    s_fb = NemoSession(tmp_path, _make_settings_dict(), "ui-fb", "workspace", load_existing=False)
    s_fb.title = "Fallback sesja"
    s_fb.messages.append(Message.user("Old pre-ledger task"))
    s_fb.user_msg_count = 1
    s_fb.interrupted = True
    s_fb.llm = _FakeLLM("Fallback continued!")
    s_fb.refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
    s_fb.save(touch=True)
    server.SESSIONS["ui-fb"] = s_fb
    server.INTERRUPTED_SESSIONS["ui-fb"] = True
    # 4. Session for discard + hide
    _seed_crashed_session(tmp_path, "ui-disc", "run-disc-1", with_unknown=True, step_count=1)
    # 5. Session for 409 run_already_resumed conflict
    _seed_crashed_session(tmp_path, "ui-409", "run-409-1", with_unknown=True, step_count=1)

    uv_server, thread, base_url = _start_live_server(tmp_path, monkeypatch, lang="pl", theme="light")
    # Re-register sessions in server globals because _start_live_server clears them
    for sid in ("ui-unk", "ui-no-unk", "ui-fb", "ui-disc", "ui-409"):
        server.SESSIONS[sid] = NemoSession(tmp_path, _make_settings_dict(), sid, "workspace", load_existing=True)
        server.SESSIONS[sid].llm = _FakeLLM(f"OK-{sid}")
        server.SESSIONS[sid].refresh_mcp_tools = lambda force=False: asyncio.sleep(0)  # type: ignore[assignment]
        server.INTERRUPTED_SESSIONS[sid] = True

    console_errors: list[str] = []
    chat_requests: list[dict[str, Any]] = []
    discard_requests: list[str] = []

    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1280, "height": 860})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            def _track_requests(route):
                url = route.request.url
                if route.request.method == "POST" and url.endswith("/api/chat"):
                    try:
                        chat_requests.append(json.loads(route.request.post_data or "{}"))
                    except Exception:
                        pass
                if route.request.method == "POST" and "/discard" in url:
                    discard_requests.append(url)
                route.continue_()

            page.route("**/*", _track_requests)
            page.goto(base_url, wait_until="domcontentloaded")
            page.wait_for_function("() => typeof openSession === 'function' && typeof window.nemoT === 'function'")

            # --- 1. Session WITH unknown steps + XSS payload + >4 steps auto-collapsed ---
            page.evaluate("openSession('ui-unk')")
            page.wait_for_selector("#resumeBar:not([hidden])")
            page.wait_for_function("() => document.getElementById('resumeBar').dataset.runId === 'run-unk-1'")

            assert page.locator("#resumeWarning").is_visible()
            assert page.locator("#resumeRepeatBtn").is_visible()
            assert page.locator("#resumeDiscardBtn").is_visible()
            assert page.locator("#resumeBtn").is_visible()
            assert page.locator("#resumeHideBtn").is_visible()
            assert "1/2" in page.locator("#resumeText").inner_text()
            assert "ukończone: 6" in page.locator("#resumeCounts").inner_text()
            assert "nieznane: 1" in page.locator("#resumeCounts").inner_text()

            # Step list starts collapsed when >4 steps; expand and verify XSS escaped as text
            assert page.locator("#resumeStepsToggle").get_attribute("aria-expanded") == "false"
            page.locator("#resumeStepsToggle").click()
            assert page.locator("#resumeStepsToggle").get_attribute("aria-expanded") == "true"
            assert page.locator("#resumeStepsList").is_visible()
            list_text = page.locator("#resumeStepsList").inner_text()
            assert "<script>window.__xssHit=1</script>files" in list_text
            assert "<img src=x" in list_text
            assert page.evaluate("() => window.__xssHit || 0") == 0

            # --- 2. Mobile 390x844 horizontal overflow check (light theme) ---
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(150)
            overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
            assert overflow <= 1, f"Horizontal overflow on mobile 390x844: {overflow}px"
            bar_overflow = page.evaluate(
                "() => { const b = document.getElementById('resumeBar'); return b ? (b.scrollWidth - b.clientWidth) : 0; }"
            )
            assert bar_overflow <= 1, f"Resume bar horizontal overflow on mobile: {bar_overflow}px"
            page.set_viewport_size({"width": 1280, "height": 860})

            # --- 3. Repeat modal: Cancel sends nothing; Confirm sends resume_mode='repeat' ---
            before_count = len(chat_requests)
            page.locator("#resumeRepeatBtn").click()
            page.wait_for_selector("#resumeRepeatModal:not([hidden])")
            page.locator("#resumeRepeatCancelBtn").click()
            page.wait_for_selector("#resumeRepeatModal", state="hidden")
            assert len(chat_requests) == before_count

            page.locator("#resumeRepeatBtn").click()
            page.wait_for_selector("#resumeRepeatModal:not([hidden])")
            page.locator("#resumeRepeatConfirmBtn").click()
            page.wait_for_function("() => document.getElementById('resumeBar').hidden === true")
            page.wait_for_timeout(400)
            assert len(chat_requests) == before_count + 1
            assert chat_requests[-1]["resume_run_id"] == "run-unk-1"
            assert chat_requests[-1]["resume_mode"] == "repeat"
            assert chat_requests[-1]["text"] == ""
            # After clean completion, banner must NOT come back
            assert page.locator("#resumeBar").is_hidden()

            # --- 4. Session WITHOUT unknown steps: repeat hidden, verify sends note text ---
            page.evaluate("openSession('ui-no-unk')")
            page.wait_for_function("() => document.getElementById('resumeBar').dataset.runId === 'run-no-unk-1'")
            assert page.locator("#resumeWarning").is_hidden()
            assert page.locator("#resumeRepeatBtn").is_hidden()
            assert page.locator("#resumeDiscardBtn").is_visible()

            page.locator("#input").fill("Sprawdź najpierw plik note.txt")
            page.locator("#resumeBtn").click()
            page.wait_for_timeout(500)
            last_req = chat_requests[-1]
            assert last_req["resume_run_id"] == "run-no-unk-1"
            assert last_req["resume_mode"] == "verify"
            assert last_req["text"] == "Sprawdź najpierw plik note.txt"
            assert page.locator("#input").input_value() == ""
            assert page.locator("#resumeBar").is_hidden()

            # --- 5. Hide does NOT call discard; Discard calls endpoint and hides banner ---
            page.evaluate("openSession('ui-disc')")
            page.wait_for_function("() => document.getElementById('resumeBar').dataset.runId === 'run-disc-1'")
            disc_before = len(discard_requests)
            page.locator("#resumeHideBtn").click()
            assert page.locator("#resumeBar").is_hidden()
            assert len(discard_requests) == disc_before

            # Re-open session -> banner returns; click Discard -> calls endpoint and hides
            page.evaluate("openSession('ui-disc')")
            page.wait_for_function("() => document.getElementById('resumeBar').dataset.runId === 'run-disc-1'")
            page.locator("#resumeDiscardBtn").click()
            page.wait_for_function("() => document.getElementById('resumeBar').hidden === true")
            page.wait_for_timeout(200)
            assert len(discard_requests) == disc_before + 1
            assert "/api/sessions/ui-disc/runs/run-disc-1/discard" in discard_requests[-1]
            assert store.get_run("run-disc-1")["status"] == "discarded"

            # --- 6. Fallback session without ledger run sends classic prompt ---
            page.evaluate("openSession('ui-fb')")
            page.wait_for_selector("#resumeBar:not([hidden])")
            page.wait_for_function("() => document.getElementById('resumeNotice').textContent.includes('Brak dziennika')")
            assert page.locator("#resumeRepeatBtn").is_hidden()
            assert page.locator("#resumeDiscardBtn").is_hidden()
            page.locator("#resumeBtn").click()
            page.wait_for_timeout(400)
            assert "resume_run_id" not in chat_requests[-1]
            assert "Kontynuuj poprzednie zadanie" in chat_requests[-1]["text"]

            # --- 7. 409 run_already_resumed shows message & refreshes banner without duplicate send ---
            page.evaluate("openSession('ui-409')")
            page.wait_for_function("() => document.getElementById('resumeBar').dataset.runId === 'run-409-1'")
            # Create a competing child run directly in SQLite before user clicks verify
            store.begin_run(run_id="run-409-child", session_id="ui-409", parent_run_id="run-409-1")
            store.finish_run("run-409-child", "interrupted")
            req_before_409 = len(chat_requests)
            page.locator("#resumeBtn").click()
            page.wait_for_function(
                "() => document.getElementById('resumeBar').dataset.runId === 'run-409-child'"
            )
            assert "już wznowione" in page.locator("#resumeNotice").inner_text()
            assert len(chat_requests) == req_before_409 + 1

            browser.close()
    finally:
        uv_server.should_exit = True
        thread.join(timeout=3)
        for sid in ("ui-unk", "ui-no-unk", "ui-fb", "ui-disc", "ui-409"):
            server.SESSIONS.pop(sid, None)
            server.INTERRUPTED_SESSIONS.pop(sid, None)

    unexpected_errors = [e for e in console_errors if "409 (Conflict)" not in e]
    assert not unexpected_errors, f"Unexpected browser console errors: {unexpected_errors}"
