"""PR 3 tests: Memory SQLite FTS5 UI, memory-trace panel, PL/EN i18n, SW cache r56, and Headless Chrome."""

from __future__ import annotations

import json
import re
import shutil
import socket
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import server
from app.memory_store import MemoryStore
from app.settings_store import AppSettings
from app.tools.nemo_tools import MemoryTool

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_i18n_blocks() -> tuple[dict[str, str], dict[str, str]]:
    text = (REPO_ROOT / "app" / "static" / "nemo_i18n.js").read_text(encoding="utf-8")
    parts = text.split("/* Settings: Memory */")
    assert len(parts) == 3, "Expected exactly PL and EN /* Settings: Memory */ sections"
    pl_raw = parts[1].split("/* Settings: App */")[0]
    en_raw = parts[2].split("/* Settings: App */")[0]

    def parse(block: str) -> dict[str, str]:
        return dict(re.findall(r"^\s*(memory_[a-z0-9_]+)\s*:\s*'((?:\\'|[^'])*)'", block, flags=re.M))

    return parse(pl_raw), parse(en_raw)


def _extract_tab_memory_html() -> tuple[str, str]:
    html = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    markup = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    markup = re.sub(r"<style\b[^>]*>.*?</style>", "", markup, flags=re.S | re.I)
    m = re.search(r'<div id="tab-memory"[^>]*>(.*?)\n    </div>\n    <div id="tab-app"', markup, flags=re.S)
    assert m, "#tab-memory panel not found in app/ui.html"
    return markup, m.group(1)


def _extract_memory_js_block() -> str:
    html = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    start = html.index("function _setMemoryBanner(")
    end = html.index("document.getElementById('apiKeyToggle')", start)
    return html[start:end]


# ---------------------------------------------------------------------------
# Static contract: HTML, accessibility, PL/EN i18n, cache r56, KV-Cache
# ---------------------------------------------------------------------------


def test_memory_ui_static_markup_i18n_and_accessibility():
    full_markup, tab = _extract_tab_memory_html()
    ids = re.findall(r'\bid="([^"]+)"', full_markup)
    dups = {k: v for k, v in Counter(ids).items() if v > 1}
    assert not dups, f"Duplicate DOM IDs in app/ui.html: {dups}"

    for required_id in (
        "memoryHealthBanner",
        "memoryFeedbackBanner",
        "memoryText",
        "memoryCharCount",
        "memoryLongHint",
        "memoryTags",
        "memoryCategory",
        "memoryProject",
        "memoryConfidence",
        "memoryTtlHours",
        "memoryPinned",
        "memorySave",
        "memorySearch",
        "memoryProjectFilter",
        "memoryStatusFilter",
        "memoryRefresh",
        "memoryList",
        "memoryTraceSection",
        "memoryTraceDetails",
        "memoryTraceLimitHint",
        "memoryTraceRefreshBtn",
        "memoryTraceBody",
    ):
        assert f'id="{required_id}"' in tab, f"Missing #{required_id} in #tab-memory"

    # All <label> inside #tab-memory must point to an existing ID
    labels_for = re.findall(r'<label\b[^>]*\bfor="([^"]+)"', tab)
    all_labels = re.findall(r"<label\b", tab)
    assert len(labels_for) == len(all_labels) == 3
    for target in labels_for:
        assert target in ids

    # Live region / alert semantics and status options
    assert 'id="memoryHealthBanner" class="memory-status-banner" data-base-class="memory-status-banner" role="alert" hidden' in tab
    assert 'id="memoryFeedbackBanner" class="memory-feedback-banner" data-base-class="memory-feedback-banner" role="status" aria-live="polite" hidden' in tab
    for status_val in ("active", "all", "superseded", "expired"):
        assert f'<option value="{status_val}"' in tab
    assert "data/memory.sqlite3 (FTS5)" in tab
    assert "memory.json" not in tab

    # PL / EN key parity for every memory_* key used in markup or JS
    pl_map, en_map = _extract_i18n_blocks()
    assert set(pl_map) == set(en_map), (
        f"PL/EN mismatch: only_pl={sorted(set(pl_map)-set(en_map))}, only_en={sorted(set(en_map)-set(pl_map))}"
    )
    js_block = _extract_memory_js_block()
    used_keys = set(re.findall(r'data-i18n(?:-[a-z]+)?="(memory_[a-z0-9_]+)"', tab))
    used_keys |= set(re.findall(r"nt\('(memory_[a-z0-9_]+)'", js_block))
    assert not (used_keys - set(pl_map)), f"Missing PL keys: {sorted(used_keys - set(pl_map))}"
    assert not (used_keys - set(en_map)), f"Missing EN keys: {sorted(used_keys - set(en_map))}"
    # Confirm search results preserve backend BM25 order when q is non-empty
    assert "const items=q?(d.items||[]):((d.items||[]).slice().reverse());" in js_block


def test_memory_ui_no_storage_url_or_console_leakage_static():
    js_block = _extract_memory_js_block()
    assert "console." not in js_block
    assert "localStorage" not in js_block
    assert "sessionStorage" not in js_block
    assert "history.pushState" not in js_block
    assert "history.replaceState" not in js_block
    assert "location.hash" not in js_block
    assert "location.search" not in js_block


def test_memory_ui_cache_r56_version_and_kv_cache_frozen(tmp_path):
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert version == "1.5.2"

    sw = (REPO_ROOT / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.5.2-r57';" in sw
    assert "nemo-shell-v1.5.2-r56" in sw  # retained historical marker
    assert "nemo-shell-v1.5.2-r55" in sw  # retained historical marker
    assert "?v=20261230-v1.5.2-r56" not in sw
    assert sw.count("?v=20261230-v1.5.2-r57") == 8

    ui = (REPO_ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    assert "?v=20261230-v1.5.2-r56" not in ui
    assert ui.count("?v=20261230-v1.5.2-r57") == 8

    # CSS stays theme-variable driven with zero backdrop-filter
    css = (REPO_ROOT / "app" / "static" / "nemo_addons.css").read_text(encoding="utf-8")
    mem_css = css[css.index(".memory-status-banner"):css.index("Persistent, session-specific plan dismissal")]
    assert "backdrop-filter" not in mem_css

    # Frozen MemoryTool JSON Schema & base count
    tool = MemoryTool(root=tmp_path)
    assert tool.name == "memory"
    assert set(tool.parameters["properties"]) == {"action", "text", "tags", "id", "limit", "category", "project"}
    for new_field in ("confidence", "ttl_hours", "expires_at", "pinned", "source", "supersedes_id"):
        assert new_field not in tool.parameters["properties"]

    from app.nemo_session import NemoSession

    sess = NemoSession(tmp_path, {}, "kv-ui-check", "workspace", load_existing=False)
    base_tools = sess._get_kv_tool_params()
    assert len(base_tools) == 36
    assert [t["function"]["name"] for t in base_tools].index("memory") == 27


def _stage_ui_links(tmp_path: Path) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    ui_link = app_dir / "ui.html"
    if not ui_link.exists():
        ui_link.symlink_to(REPO_ROOT / "app" / "ui.html")
    static_link = app_dir / "static"
    if not static_link.exists():
        static_link.symlink_to(REPO_ROOT / "app" / "static")


def test_memory_ui_api_contract_and_error_shapes(tmp_path, monkeypatch):
    _stage_ui_links(tmp_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SESSIONS", {})
    settings = AppSettings(tmp_path / "data" / "app_settings.json")
    settings.data["onboarding_status"] = "completed"
    settings.save()
    monkeypatch.setattr(server, "settings_store", settings)

    app = server.create_app()
    client = TestClient(app)

    # Create active + superseded + expired + null confidence
    r_old = client.post(
        "/api/memory",
        json={"text": "Stara wersja konfiguracji alpha", "category": "project", "project": "alfa", "source": "user_explicit"},
    )
    assert r_old.status_code == 200
    old_id = r_old.json()["item"]["id"]

    r_new = client.post(
        "/api/memory",
        json={
            "text": "Nowa wersja konfiguracji alpha",
            "category": "project",
            "project": "alfa",
            "supersedes_id": old_id,
            "pinned": True,
            "confidence": 0.95,
        },
    )
    assert r_new.status_code == 200
    new_item = r_new.json()["item"]
    assert new_item["supersedes_id"] == old_id

    # Superseded PATCH returns 409 entry_superseded
    r_409 = client.patch(f"/api/memory/{old_id}", json={"text": "Próba zmiany"})
    assert r_409.status_code == 409
    assert r_409.json()["error"] == "entry_superseded"

    # Trace endpoint: unknown session -> 404; live session without trace -> []
    assert client.get("/api/sessions/nonexistent-sid/memory-trace").status_code == 404
    sess_empty = SimpleNamespace(last_memory_trace=[])
    server.SESSIONS["sid-empty"] = sess_empty
    r_tr_empty = client.get("/api/sessions/sid-empty/memory-trace")
    assert r_tr_empty.status_code == 200
    assert r_tr_empty.json()["items"] == []

    # Live session with trace item
    server.SESSIONS["sid-live"] = SimpleNamespace(
        last_memory_trace=[
            {
                "id": new_item["id"],
                "text": new_item["text"],
                "category": "project",
                "project": "alfa",
                "tags": [],
                "source": "user_explicit",
                "confidence": 0.95,
                "expires_at": None,
                "supersedes_id": old_id,
                "score": 8.42,
                "matched_terms": ["konfiguracji", "alpha"],
                "reason_code": "fts_exact",
            }
        ]
    )
    r_tr_live = client.get("/api/sessions/sid-live/memory-trace")
    assert r_tr_live.status_code == 200
    assert len(r_tr_live.json()["items"]) == 1
    assert r_tr_live.json()["items"][0]["reason_code"] == "fts_exact"

    # Ensure UI serves updated r57 html
    r_ui = client.get("/")
    assert r_ui.status_code == 200
    assert "memoryTraceSection" in r_ui.text
    assert "?v=20261230-v1.5.2-r57" in r_ui.text


# ---------------------------------------------------------------------------
# Headless Chrome (Playwright) end-to-end verification
# ---------------------------------------------------------------------------


def _find_chrome() -> str | None:
    return shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_memory_ui_headless_chrome_full_flow(tmp_path, monkeypatch):
    pw_mod = pytest.importorskip("playwright.sync_api")
    chrome = _find_chrome()
    if not chrome:
        pytest.skip("No Chromium/Chrome executable installed in this environment")

    import uvicorn

    _stage_ui_links(tmp_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "SESSIONS", {})
    settings = AppSettings(tmp_path / "data" / "app_settings.json")
    settings.data["onboarding_status"] = "completed"
    settings.data["ui_language"] = "pl"
    settings.data["theme"] = "light"
    settings.save()
    monkeypatch.setattr(server, "settings_store", settings)

    # Seed representative entries directly in SQLite (no legacy memory.json)
    store = MemoryStore(tmp_path)
    now = time.time()
    sentinel_legacy = "SENTINEL_LEGACY_NULL_CONF_9911"
    sentinel_active = "SENTINEL_ACTIVE_PINNED_4422 żółty laptop w projekcie alfa"
    sentinel_old = "SENTINEL_OLD_SUPERSEDED_3311"
    sentinel_expired = "SENTINEL_EXPIRED_TTL_7755"
    sentinel_trace = "SENTINEL_TRACE_ONLY_8844"

    old_rec = store.add_entry(
        text=sentinel_old,
        category="project",
        project="alfa",
        tags=["legacy"],
        source="migrated_legacy",
        confidence=None,
    )
    active_rec = store.add_entry(
        text=sentinel_active,
        category="project",
        project="alfa",
        tags=["laptop", "żółty"],
        source="user_explicit",
        confidence=0.9,
        pinned=True,
        supersedes_id=old_rec["id"],
        expires_at=now + 3600 * 12,
    )
    store.add_entry(
        text=sentinel_legacy,
        category="knowledge",
        project="beta",
        tags=["arch"],
        source="migrated_legacy",
        confidence=None,
    )
    store.add_entry(
        text=sentinel_expired,
        category="episodic",
        project="alfa",
        tags=["ttl"],
        source="tool_memory",
        confidence=0.8,
        expires_at=now - 300,
    )

    # Seed live sessions for memory-trace test
    server.SESSIONS["sid-ui-trace"] = SimpleNamespace(
        last_memory_trace=[
            {
                "id": active_rec["id"],
                "text": sentinel_trace,
                "category": "project",
                "project": "alfa",
                "tags": ["laptop"],
                "source": "user_explicit",
                "confidence": None,
                "expires_at": None,
                "supersedes_id": old_rec["id"],
                "score": 12.34,
                "matched_terms": ["laptop", "alfa"],
                "reason_code": "fts_exact",
            }
        ]
    )
    server.SESSIONS["sid-ui-empty"] = SimpleNamespace(last_memory_trace=[])

    port = _free_port()
    orig_snap = server._security_host_snapshot
    monkeypatch.setattr(
        server,
        "_security_host_snapshot",
        lambda: (orig_snap()[0] | {"127.0.0.1", "localhost"}, orig_snap()[1] | {port}),
    )
    app = server.create_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", ws="none")
    uv_server = uvicorn.Server(config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    # Wait until ready
    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.05)

    console_messages: list[str] = []
    console_errors: list[str] = []
    page_errors: list[str] = []

    try:
        with pw_mod.sync_playwright() as p:
            browser = p.chromium.launch(
                executable_path=chrome,
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            try:
                context = browser.new_context(viewport={"width": 1280, "height": 900})
                page = context.new_page()
                page.on("console", lambda m: (console_messages.append(m.text), console_errors.append(m.text) if m.type == "error" else None))
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on("dialog", lambda d: d.accept())

                page.goto(base_url, wait_until="domcontentloaded")
                page.wait_for_function("() => typeof openSettings === 'function' && typeof applyLang === 'function' && !!document.getElementById('memoryRefresh')", timeout=10000)
                # Force Polish deterministic baseline & open Memory tab
                page.evaluate("() => { settings.ui_language = 'pl'; applyLang(); openSettings('memory'); }")
                page.wait_for_selector("#memoryList .memory-item", timeout=5000)

                # 1. Default active list shows pinned + legacy null confidence ("—"), hides superseded & expired
                list_text = page.locator("#memoryList").inner_text()
                assert sentinel_active in list_text
                assert sentinel_legacy in list_text
                assert sentinel_old not in list_text
                assert sentinel_expired not in list_text
                assert "Pewność: —" in list_text
                assert "Pewność: 0.90" in list_text
                assert "Przypięty" in list_text
                assert "Zastępuje:" in list_text
                assert "migracja legacy" in list_text

                # 2. Status selector: superseded, expired, all
                page.select_option("#memoryStatusFilter", "superseded")
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.includes('SENTINEL_OLD_SUPERSEDED_3311')")
                sup_card = page.locator(f'.memory-item[data-memory-id="{old_rec["id"]}"]')
                assert sup_card.locator("button", has_text="Edytuj").is_disabled()
                assert "zastąpiony" in sup_card.inner_text().lower()

                page.select_option("#memoryStatusFilter", "expired")
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.includes('SENTINEL_EXPIRED_TTL_7755')")
                assert "Wygasły" in page.locator("#memoryList").inner_text()

                page.select_option("#memoryStatusFilter", "all")
                page.wait_for_function("() => document.querySelectorAll('#memoryList .memory-item').length >= 4")

                # Project + category + FTS5 search filters (diacritic-insensitive + inflection)
                page.select_option("#memoryStatusFilter", "active")
                page.fill("#memoryProjectFilter", "alfa")
                page.wait_for_function("() => document.querySelectorAll('#memoryList .memory-item').length === 1")
                page.fill("#memoryProjectFilter", "")
                page.click('.memory-filter-btn[data-filter="knowledge"]')
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.includes('SENTINEL_LEGACY_NULL_CONF_9911')")
                assert page.locator('.memory-filter-btn[data-filter="knowledge"]').get_attribute("aria-pressed") == "true"
                page.click('.memory-filter-btn[data-filter="all"]')
                page.fill("#memorySearch", "zolty laptopie")
                page.wait_for_function("() => document.querySelectorAll('#memoryList .memory-item').length === 1 && document.querySelector('#memoryList').innerText.includes('SENTINEL_ACTIVE_PINNED_4422')")
                page.fill("#memorySearch", "")
                page.wait_for_function("() => document.querySelectorAll('#memoryList .memory-item').length === 2")

                # 3. Create entry via UI (user_explicit + confidence + ttl + pinned)
                created_sentinel = "SENTINEL_CREATED_UI_5566"
                page.fill("#memoryText", created_sentinel)
                page.fill("#memoryTags", "ui, test")
                page.fill("#memoryProject", "gamma")
                page.fill("#memoryConfidence", "0.75")
                page.fill("#memoryTtlHours", "48")
                page.check("#memoryPinned")
                page.click("#memorySave")
                page.wait_for_function(f"() => document.querySelector('#memoryList').innerText.includes('{created_sentinel}')")
                created_card = page.locator("#memoryList .memory-item", has_text=created_sentinel)
                created_id = created_card.get_attribute("data-memory-id")
                assert created_id
                assert store.get_entry(created_id)["source"] == "user_explicit"
                assert store.get_entry(created_id)["pinned"] is True

                # Unpin via UI
                created_card.locator("button", has_text="Odepnij").click()
                page.wait_for_function(
                    f"() => {{ const el = document.querySelector('.memory-item[data-memory-id=\"{created_id}\"]'); return !!el && !el.classList.contains('is-pinned'); }}"
                )
                assert store.get_entry(created_id)["pinned"] is False

                # Edit via UI (update text, confidence, clear TTL)
                edited_sentinel = "SENTINEL_EDITED_UI_5567"
                page.locator(f'.memory-item[data-memory-id="{created_id}"] button', has_text="Edytuj").click()
                edit_card = page.locator(f'.memory-item[data-memory-id="{created_id}"]')
                edit_card.locator("textarea.memory-edit").fill(edited_sentinel)
                edit_card.locator("button", has_text="Wyczyść TTL").click()
                edit_card.locator('input[type="number"]').first.fill("0.85")
                edit_card.locator("button", has_text="Zapisz").click()
                page.wait_for_function(f"() => document.querySelector('#memoryList').innerText.includes('{edited_sentinel}')")
                updated = store.get_entry(created_id)
                assert updated["text"] == edited_sentinel
                assert updated["confidence"] == 0.85
                assert updated["expires_at"] is None

                # Simulated concurrent HTTP 409 on PATCH shows readable message
                def handle_409(route):
                    if route.request.method == "PATCH":
                        route.fulfill(status=409, content_type="application/json", body='{"ok":false,"error":"entry_superseded"}')
                    else:
                        route.continue_()

                page.route(f"**/api/memory/{created_id}", handle_409)
                page.locator(f'.memory-item[data-memory-id="{created_id}"] button', has_text="Przypnij").click()
                page.wait_for_function("() => document.querySelector('#memoryFeedbackBanner').innerText.includes('409')")
                page.unroute(f"**/api/memory/{created_id}", handle_409)

                # Delete via UI (dialog auto-accepted)
                page.locator(f'.memory-item[data-memory-id="{created_id}"] button', has_text="Usuń").click()
                page.wait_for_function(f"() => !document.querySelector('.memory-item[data-memory-id=\"{created_id}\"]')")
                assert store.get_entry(created_id) is None

                # 4. Memory-trace: no session -> empty state; active trace -> rendered; empty trace -> empty state
                page.evaluate("() => { sessionId = null; }")
                page.click("#memoryTraceRefreshBtn")
                page.wait_for_function("() => document.querySelector('#memoryTraceBody').innerText.includes('Brak aktywnej sesji')")

                page.evaluate("() => { sessionId = 'sid-ui-trace'; }")
                page.click("#memoryTraceRefreshBtn")
                page.wait_for_function("() => document.querySelector('#memoryTraceBody').innerText.includes('SENTINEL_TRACE_ONLY_8844')")
                trace_text = page.locator("#memoryTraceBody").inner_text()
                assert "12.34" in trace_text
                assert "dokładne dopasowanie" in trace_text
                assert "laptop, alfa" in trace_text
                assert "Pewność: —" in trace_text
                assert "5" in page.locator("#memoryTraceLimitHint").inner_text()
                assert "700" in page.locator("#memoryTraceLimitHint").inner_text()

                page.evaluate("() => { sessionId = 'sid-ui-empty'; }")
                page.click("#memoryTraceRefreshBtn")
                page.wait_for_function("() => document.querySelector('#memoryTraceBody').innerText.includes('Brak wybranych wspomnień')")

                # 5. Error states: HTTP 503 + quarantined /api/health in PL and EN
                def route_503(route):
                    route.fulfill(status=503, content_type="application/json", body='{"ok":false,"error":"memory_store_corrupt"}')

                def route_health_q(route):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "ok": True,
                                "storage_health": {
                                    "status": "storage_warning",
                                    "recovered_count": 0,
                                    "warning_count": 1,
                                    "memory_store": "quarantined",
                                    "memory_quarantine_count": 1,
                                    "memory_last_reason": "corrupt_db",
                                },
                            }
                        ),
                    )

                page.route("**/api/memory**", route_503)
                page.route("**/api/health", route_health_q)
                page.click("#memoryRefresh")
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.includes('HTTP 503')")
                assert "kwarantannę" in page.locator("#memoryHealthBanner").inner_text().lower()
                assert "corrupt_db" in page.locator("#memoryHealthBanner").inner_text()

                # Switch to EN and confirm English 503 + quarantine notice
                page.evaluate("() => { settings.ui_language = 'en'; applyLang(); }")
                page.click("#memoryRefresh")
                page.wait_for_function("() => document.querySelector('#memoryHealthBanner').innerText.toLowerCase().includes('quarantined')")
                assert "temporarily unavailable or corrupt" in page.locator("#memoryList").inner_text().lower()

                page.unroute("**/api/memory**", route_503)
                page.unroute("**/api/health", route_health_q)

                # Network error state
                def route_abort(route):
                    route.abort("failed")

                page.route("**/api/memory**", route_abort)
                page.click("#memoryRefresh")
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.toLowerCase().includes('could not load memory')")
                page.unroute("**/api/memory**", route_abort)

                # 6. Empty list state
                def route_empty(route):
                    route.fulfill(status=200, content_type="application/json", body='{"items":[]}')

                page.route("**/api/memory**", route_empty)
                page.click("#memoryRefresh")
                page.wait_for_function("() => document.querySelector('#memoryList').innerText.toLowerCase().includes('no saved memories')")
                page.unroute("**/api/memory**", route_empty)

                # Reload clean PL state for theme + mobile checks
                page.evaluate("() => { settings.ui_language = 'pl'; applyLang(); }")
                page.click("#memoryRefresh")
                page.wait_for_selector("#memoryList .memory-item", timeout=5000)

                # 7. Theme check: light vs dark distinct computed colors on memory trace surface & card
                page.evaluate("() => { settings.ui_theme = 'light'; applyTheme(); }")
                light_colors = page.evaluate(
                    "() => ({panel: getComputedStyle(document.querySelector('#memoryTraceSection')).backgroundColor, text: getComputedStyle(document.querySelector('#tab-memory')).color})"
                )
                page.evaluate("() => { settings.ui_theme = 'dark'; applyTheme(); }")
                dark_colors = page.evaluate(
                    "() => ({panel: getComputedStyle(document.querySelector('#memoryTraceSection')).backgroundColor, text: getComputedStyle(document.querySelector('#tab-memory')).color})"
                )
                assert light_colors["panel"] != dark_colors["panel"], f"Expected distinct light/dark panel colors, got {light_colors} vs {dark_colors}"
                assert light_colors["text"] != dark_colors["text"], f"Expected distinct light/dark text colors, got {light_colors} vs {dark_colors}"

                # 8. Mobile viewport (390x844): zero horizontal overflow & touch target >= 44px
                page.set_viewport_size({"width": 390, "height": 844})
                page.wait_for_timeout(100)
                overflow = page.evaluate(
                    "() => { const p = document.querySelector('#tab-memory'); return p.scrollWidth - p.clientWidth; }"
                )
                assert overflow <= 1, f"Horizontal overflow on mobile #tab-memory: {overflow}px"
                btn_heights = page.evaluate(
                    "() => Array.from(document.querySelectorAll('#tab-memory .memory-filter-btn, #memoryRefresh, #memoryTraceRefreshBtn')).map(el => el.getBoundingClientRect().height)"
                )
                assert all(h >= 44 for h in btn_heights), f"Touch target below 44px on mobile: {btn_heights}"

                # 9. Zero leakage to localStorage, sessionStorage, URL, console
                ls_dump = page.evaluate("() => JSON.stringify(localStorage)")
                ss_dump = page.evaluate("() => JSON.stringify(sessionStorage)")
                url_now = page.url
                console_dump = "\n".join(console_messages)
                for sentinel in (
                    sentinel_active,
                    sentinel_legacy,
                    sentinel_old,
                    sentinel_expired,
                    sentinel_trace,
                    created_sentinel,
                    edited_sentinel,
                ):
                    assert sentinel not in ls_dump, f"Sentinel leaked to localStorage: {sentinel}"
                    assert sentinel not in ss_dump, f"Sentinel leaked to sessionStorage: {sentinel}"
                    assert sentinel not in url_now, f"Sentinel leaked to URL: {sentinel}"
                    assert sentinel not in console_dump, f"Sentinel leaked to console: {sentinel}"

                # Filter out intentional synthetic abort/503 network errors from console_errors
                unexpected_console_errors = [
                    msg for msg in console_errors
                    if "503" not in msg and "409" not in msg and "ERR_FAILED" not in msg and "Failed to load resource" not in msg
                ]
                assert not unexpected_console_errors, f"Unexpected console errors: {unexpected_console_errors}"
                assert not page_errors, f"Uncaught page errors: {page_errors}"
            finally:
                browser.close()
    finally:
        uv_server.should_exit = True
        thread.join(timeout=5)
