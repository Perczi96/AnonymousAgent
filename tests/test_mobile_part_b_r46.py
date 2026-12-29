from __future__ import annotations

import re
import shutil
import subprocess
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _MarkupAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.labels: list[str] = []
        self.resources: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "label" and values.get("for"):
            self.labels.append(values["for"])
        resource = values.get("src") or values.get("href")
        if tag in {"script", "link"} and resource:
            self.resources.append(resource)


def test_r46_settings_modal_mobile_dvh_single_row_tabs_and_inputs():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    r46_css = css.split("/* r46: Mobile UI Part B", 1)[1]
    assert "@media (max-width:760px), (max-width:980px) and (max-height:520px) and (orientation:landscape)" in r46_css
    assert "height:100dvh!important" in r46_css
    assert "max-height:100dvh!important" in r46_css
    assert "env(safe-area-inset-top)" in r46_css
    assert "env(safe-area-inset-bottom)" in r46_css
    assert "env(safe-area-inset-left)" in r46_css
    assert "env(safe-area-inset-right)" in r46_css
    # Single scroll container: modal hidden, active panel scrolls vertically
    assert "#settingsModal .modal-tab-panel" in r46_css
    assert "overflow-y:auto!important;overflow-x:hidden!important" in r46_css
    # Single horizontally scrollable row of tabs with min 44px touch targets
    assert "flex-wrap:nowrap!important" in r46_css
    assert "overflow-x:auto!important" in r46_css
    assert "scrollbar-width:none!important" in r46_css
    assert "min-height:44px!important" in r46_css
    # Model AI numeric inputs: full width and 16px font-size (no iOS auto-zoom)
    assert "#tab-model .row" in r46_css
    assert "#tab-model #llmTimeout" in r46_css
    assert "#tab-model #contextWindow" in r46_css
    assert "font-size:16px!important" in r46_css


def test_r46_provider_stats_cards_and_lan_qr_limit():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    r46_css = css.split("/* r46: Mobile UI Part B", 1)[1]
    assert "#providerStatsContainer .provider-stats-table thead{display:none!important}" in r46_css
    assert "content:attr(data-label)" in r46_css
    assert 'data-label="Provider / Model"' in html
    assert 'data-label="Wywołania"' in html
    assert 'data-label="Średni czas (ms)"' in html
    assert "max-width:min(220px,70vw)!important" in r46_css
    assert "height:auto!important" in r46_css


def test_r46_pin_editable_lock_and_status_clearing():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    load_form = html.split("function loadForm(opts){", 1)[1].split("function updateAgentBrowserSettings()", 1)[0]
    assert "nw.pin_editable!==false" in load_form
    assert "lanPinEl.disabled=!pinEditable" in load_form
    assert "clearLanPinEl.disabled=!pinEditable" in load_form
    assert "lokalnie na komputerze" in load_form

    save_settings = html.split("async function saveSettings(){", 1)[1].split("async function loadSessions(){", 1)[0]
    assert "oldNetwork.pin_editable!==false" in save_settings
    assert "if(k.startsWith('pin'))delete payload.app_network[k]" in save_settings
    assert "JSON.stringify(payload)" in save_settings

    switch_tab = html.split("function switchTab(tab){", 1)[1].split("function syncSubagentSettingsUI()", 1)[0]
    assert "clearSettingsStatus()" in switch_tab
    assert "saveHint" in html.split("function clearSettingsStatus(){", 1)[1].split("function switchTab(tab){", 1)[0]


def test_r46_incremental_thoughts_no_replace_children_on_hot_path():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    append_fn = html.split("function appendThoughtDelta(text,startNew){", 1)[1].split("function finishThoughtStep(){", 1)[0]
    flush_fn = html.split("function flushThoughtFrame(){", 1)[1].split("function scheduleThoughtFrame(){", 1)[0]
    finish_fn = html.split("function finishThoughtStep(){", 1)[1].split("function renderThoughtsPanel(){", 1)[0]
    assert "replaceChildren" not in append_fn
    assert "renderThoughtsPanel()" not in append_fn
    assert "scheduleThoughtFrame()" in append_fn
    assert "replaceChildren" not in flush_fn
    assert "appendData(delta)" in flush_fn
    assert "replaceChildren" not in finish_fn
    assert "renderThoughtsPanel()" not in finish_fn
    assert "requestAnimationFrame(" in html.split("function scheduleThoughtFrame(){", 1)[1].split("function resetThoughtsForSession(", 1)[0]


def test_r46_parallel_startup_defer_and_hidden_tab_polling_pause():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    addons_js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    auto_js = (ROOT / "app/static/nemo_automations.js").read_text(encoding="utf-8")

    init_fn = html.split("async function init(){", 1)[1].split("init();\n});", 1)[0]
    assert "Promise.allSettled([" in init_fn
    assert "loadSessions().catch(()=>{})" in init_fn
    assert "loadForm({skipNetworkInfo:true})" in init_fn
    assert "stopStatusPolling()" in init_fn
    assert "startStatusPolling()" in init_fn
    assert "document.hidden" in init_fn

    open_fn = html.split("async function openSession(id){", 1)[1].split("async function newSession(){", 1)[0]
    assert "Promise.allSettled([" in open_fn
    assert "syncTakeoverState(id)" in open_fn
    assert "loadSessions().catch(()=>{})" in open_fn

    for script_name in (
        "nemo_i18n.js",
        "nemo_spatial_layout.js",
        "nemo_addons.js",
        "nemo_virtual_desktop.js",
        "nemo_learning.js",
        "nemo_automations.js",
        "nemo_command_palette.js",
    ):
        assert re.search(rf'<script[^>]+src="/static/{re.escape(script_name)}\?v=20261229-v1\.5\.1-r51"[^>]*\bdefer\b', html)

    assert "stopContextTimer()" in addons_js
    assert "visibilitychange" in addons_js
    assert "stopTimer()" in auto_js
    assert "if(document.hidden)stopTimer()" in auto_js


def test_r46_cache_version_historical_markers_and_hygiene():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    addons_js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    spatial_js = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    auto_js = (ROOT / "app/static/nemo_automations.js").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")

    assert "const CACHE='nemo-shell-v1.5.1-r51'" in sw
    assert "20261229-v1.5.1-r51" in html and "20261229-v1.5.1-r51" in sw
    assert "20261229-v1.5.0-r50" in html and "20261229-v1.5.0-r50" in sw
    assert "nemo_addons.css?v=20261229-v1.5.1-r51" in html
    assert not re.search(r'(?:href|src)="[^"]*\?v=20261226-v1\.4\.2-r45"', html)

    for marker in (
        "20261225-v1.4.1-r41",
        "20261225-v1.4.1-r42",
        "20261226-v1.4.2-r43",
        "20261226-v1.4.2-r44",
        "20261226-v1.4.2-r45",
        "20261226-v1.4.2-r46",
        "20261227-v1.4.2-r47",
    ):
        assert marker in html and marker in sw
    for marker in (
        "nemo-shell-v1.4.1-r41",
        "nemo-shell-v1.4.1-r42",
        "nemo-shell-v1.4.2-r43",
        "nemo-shell-v1.4.2-r44",
        "nemo-shell-v1.4.2-r45",
        "nemo-shell-v1.4.2-r46",
        "nemo-shell-v1.4.2-r47",
    ):
        assert marker in sw

    combined = html + css + addons_js + spatial_js + auto_js + sw
    assert "backdrop-filter" not in combined.lower()
    assert not re.search(r"https?://(?:cdn\.|cdnjs\.|unpkg\.|jsdelivr\.)", combined, re.I)

    audit = _MarkupAudit()
    audit.feed(html)
    duplicates = [key for key, count in Counter(audit.ids).items() if count > 1]
    assert not duplicates, f"duplicate IDs: {duplicates}"
    orphans = sorted(set(audit.labels) - set(audit.ids))
    assert not orphans, f"orphan labels: {orphans}"
    assert not [url for url in audit.resources if url.startswith(("http://", "https://"))]
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.5.1"


def test_r46_all_touched_js_and_inline_scripts_parse(tmp_path: Path):
    node = shutil.which("node")
    if not node:
        return
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.I | re.S)
    assert scripts
    for index, script in enumerate(scripts):
        target = tmp_path / f"inline-{index}.js"
        target.write_text(script, encoding="utf-8")
        subprocess.run([node, "--check", str(target)], check=True, capture_output=True, text=True)
    for rel in (
        "app/static/nemo-sw.js",
        "app/static/nemo_addons.js",
        "app/static/nemo_automations.js",
        "app/static/nemo_spatial_layout.js",
    ):
        subprocess.run([node, "--check", str(ROOT / rel)], check=True, capture_output=True, text=True)
