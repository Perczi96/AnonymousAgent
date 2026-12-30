"""Regression and parity checks for v1.5 frontend controls and PL/EN i18n (r47)."""

from collections import Counter
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parent.parent
UI_HTML = ROOT / "app" / "ui.html"
STATIC_DIR = ROOT / "app" / "static"
I18N_JS = STATIC_DIR / "nemo_i18n.js"
SW_JS = STATIC_DIR / "nemo-sw.js"
ADDONS_JS = STATIC_DIR / "nemo_addons.js"
ADDONS_CSS = STATIC_DIR / "nemo_addons.css"
VERSION_FILE = ROOT / "VERSION"


def _load_i18n_dicts() -> dict:
    script = """
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
const ctx = {
  window: {},
  localStorage: { getItem: () => null, setItem: () => {} },
  document: {
    documentElement: { lang: 'pl', setAttribute: () => {} },
    querySelectorAll: () => [],
    dispatchEvent: () => {},
  },
  CustomEvent: function (name, detail) { this.name = name; this.detail = detail; },
};
vm.runInNewContext(code, ctx);
const out = {
  pl: ctx.window.NEMO_I18N.pl,
  en: ctx.window.NEMO_I18N.en,
  hasT: typeof ctx.window.nemoT === 'function',
  hasApply: typeof ctx.window.nemoApplyLanguage === 'function',
  hasGetLang: typeof ctx.window.nemoGetLang === 'function',
  hasLocale: typeof ctx.window.nemoFmtLocale === 'function',
};
process.stdout.write(JSON.stringify(out));
"""
    proc = subprocess.run(
        ["node", "-e", script, str(I18N_JS)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


class _MarkupAudit(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.ids: list[str] = []
        self.label_fors: list[str] = []
        self._in_label = False
        self._label_has_for = False
        self._label_has_control = False
        self.orphan_labels = 0
        self.i18n_attrs: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = dict(attrs)
        if amap.get("id"):
            self.ids.append(amap["id"])
        for attr in (
            "data-i18n",
            "data-i18n-html",
            "data-i18n-placeholder",
            "data-i18n-title",
            "data-i18n-aria-label",
            "data-i18n-data-label",
        ):
            val = amap.get(attr)
            if val:
                self.i18n_attrs.append((attr, val))
        if tag == "label":
            self._in_label = True
            self._label_has_for = bool(amap.get("for"))
            self._label_has_control = False
            if amap.get("for"):
                self.label_fors.append(amap["for"])
        elif self._in_label and tag in ("input", "select", "textarea", "button"):
            self._label_has_control = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "label" and self._in_label:
            if not self._label_has_for and not self._label_has_control:
                self.orphan_labels += 1
            self._in_label = False


def test_i18n_dictionary_parity_and_completeness():
    data = _load_i18n_dicts()
    pl = data["pl"]
    en = data["en"]
    assert data["hasT"] and data["hasApply"] and data["hasGetLang"] and data["hasLocale"]
    assert len(pl) >= 800, f"Expected full PL dictionary, got {len(pl)} keys"
    pl_keys = set(pl.keys())
    en_keys = set(en.keys())
    assert pl_keys == en_keys, f"PL/EN mismatch: only_pl={sorted(pl_keys - en_keys)}, only_en={sorted(en_keys - pl_keys)}"
    empty_pl = [k for k, v in pl.items() if not isinstance(v, str) or not v.strip()]
    empty_en = [k for k, v in en.items() if not isinstance(v, str) or not v.strip()]
    assert not empty_pl, f"Empty PL values: {empty_pl}"
    assert not empty_en, f"Empty EN values: {empty_en}"


def test_all_data_i18n_and_nt_keys_exist_in_dictionary():
    data = _load_i18n_dicts()
    known = set(data["pl"].keys())
    html = UI_HTML.read_text(encoding="utf-8")
    audit = _MarkupAudit()
    audit.feed(html)
    missing_attrs = [(a, k) for a, k in audit.i18n_attrs if k not in known]
    assert not missing_attrs, f"Missing data-i18n keys in ui.html: {missing_attrs}"

    files_to_scan = [
        UI_HTML,
        STATIC_DIR / "nemo_spatial_layout.js",
        STATIC_DIR / "nemo_addons.js",
        STATIC_DIR / "nemo_automations.js",
        STATIC_DIR / "nemo_learning.js",
        STATIC_DIR / "nemo_command_palette.js",
        STATIC_DIR / "nemo_virtual_desktop.js",
    ]
    missing_js_keys: list[tuple[str, str]] = []
    attr_re = re.compile(r'data-i18n(?:-[a-z-]+)?="([a-z0-9_]+)"')
    # Only flag literal nt('key') calls (skip concatenated prefixes like 'auto_status_'+st)
    nt_re = re.compile(r"""\b(?:nt|nemoT)\(\s*(['"])([a-z][a-z0-9_]*)\1\s*[,)]""")
    for path in files_to_scan:
        text = path.read_text(encoding="utf-8")
        for key in attr_re.findall(text):
            if key not in known:
                missing_js_keys.append((path.name, f"attr:{key}"))
        for _, key in nt_re.findall(text):
            if key not in known:
                missing_js_keys.append((path.name, f"nt:{key}"))
    assert not missing_js_keys, f"Unknown i18n keys referenced: {missing_js_keys}"


def test_v15_settings_controls_and_analytics_cache_kpi():
    html = UI_HTML.read_text(encoding="utf-8")
    addons_js = ADDONS_JS.read_text(encoding="utf-8")
    addons_css = ADDONS_CSS.read_text(encoding="utf-8")

    # Cache Hit Rate KPI
    assert 'id="analyticsCacheHitRate"' in html
    assert 'id="analyticsCacheTokens"' in html
    assert "Cache Hit Rate (%)" in html
    assert "resetuje cache prefiksu" in html
    assert "cache_hit_rate" in addons_js and "cached_tokens" in addons_js

    # Opt-in cookies/storage & clipboard toggles (no Chrome DevTools preset!)
    assert "allow_browser_session_storage_read" in html
    assert 'id="allowBrowserSessionStorageRead"' in html
    assert "browser_eval_js" in html and "localStorage" in html and "sessionStorage" in html
    assert "enable_clipboard_tool" in html
    assert 'id="nemoClipboardSettings"' in html
    assert "36" in html

    # Site filter tab (off / blacklist / whitelist)
    assert 'data-tab="site-filter"' in html
    assert 'id="tab-site-filter"' in html
    assert 'id="siteFilterMode"' in html
    assert 'id="siteFilterDomains"' in html
    assert 'value="off"' in html and 'value="blacklist"' in html and 'value="whitelist"' in html
    assert "site_filter" in html and "web_fetch" in html
    assert "filter(Boolean)" in html
    assert "nw.pin_editable!==false" in html and "if(k.startsWith('pin'))delete payload.app_network[k]" in html

    # Global reduced motion rule
    assert "@media (prefers-reduced-motion: reduce)" in addons_css

    # No duplicate endpoints introduced for v1.5 settings
    assert "/api/settings" in html and "/api/analytics" in addons_js
    assert "/api/site-filter" not in html and "/api/clipboard" not in html


def test_workspace_file_refs_supports_subdirectories_and_blocks_traversal():
    html = UI_HTML.read_text(encoding="utf-8")
    match_re = re.search(r"(function workspacePathRegex\(\)\{.*?\n\})", html, re.S)
    match_fn = re.search(r"(function workspaceFileRefs\(text\)\{.*?\n\})", html, re.S)
    assert match_re and match_fn, "workspacePathRegex()/workspaceFileRefs() not found in app/ui.html"
    script = f"""
const sessionId = 'abc';
const workspaceDirName = 'abc';
{match_re.group(1)}
{match_fn.group(1)}
const arr = s => Array.from(workspaceFileRefs(s));
const cases = {{
  subdir: arr('Raport zapisano w nuclei_reports/raport.md oraz raporty/wynik.csv'),
  nested: arr('Zobacz workspace/sessions/abc/out/deep_file.json'),
  traversal: arr('Niebezpieczne ../secret.txt i a/../../b.txt'),
  windowsAndScheme: arr('C:\\\\Windows\\\\win.ini oraz file:///etc/passwd oraz https://example.com/a.md'),
  leadingSlash: arr('Ścieżka /etc/hosts.txt'),
}};
process.stdout.write(JSON.stringify(cases));
"""
    proc = subprocess.run(["node", "-e", script], check=True, capture_output=True, text=True)
    res = json.loads(proc.stdout)
    assert "nuclei_reports/raport.md" in res["subdir"]
    assert "raporty/wynik.csv" in res["subdir"]
    assert any("deep_file.json" in x for x in res["nested"])
    assert not any(".." in x for x in res["traversal"])
    assert not any("secret.txt" in x for x in res["traversal"])
    assert not any("win.ini" in x or "passwd" in x or "example.com" in x for x in res["windowsAndScheme"])
    assert not any("hosts.txt" in x for x in res["leadingSlash"])


def test_pwa_cache_r47_and_hard_ui_invariants():
    html = UI_HTML.read_text(encoding="utf-8")
    sw = SW_JS.read_text(encoding="utf-8")
    css = ADDONS_CSS.read_text(encoding="utf-8")
    js_all = "\n".join(p.read_text(encoding="utf-8") for p in STATIC_DIR.glob("*.js"))

    assert VERSION_FILE.read_text(encoding="utf-8").strip() == "1.5.2"
    assert "const CACHE='nemo-shell-v1.5.2-r56';" in sw
    assert "nemo-shell-v1.5.2-r53" in sw  # retained previous-active cache marker
    assert "const CACHE='nemo-shell-v1.5.0-r50';" in sw  # retained historical marker
    assert "const CACHE='nemo-shell-v1.4.2-r47';" in sw  # retained historical marker
    assert "const CACHE='nemo-shell-v1.4.2-r46';" in sw  # retained historical marker
    assert "/static/nemo_i18n.js?v=20261230-v1.5.2-r56" in sw
    assert re.search(r'<script\s+src="/static/nemo_i18n\.js\?v=20261230-v1\.5\.2-r56"\s+defer></script>', html)
    assert "20261230-v1.5.2-r53" in html
    assert "20261229-v1.5.0-r50" in html  # retained historical marker
    assert "20261227-v1.4.2-r47" in html  # retained historical marker
    assert "20261226-v1.4.2-r46" in html  # retained historical marker

    assert "backdrop-filter" not in (html + css + js_all).lower()
    assert not re.search(r"https?://(?:cdn\.|cdnjs\.|unpkg\.|jsdelivr\.|fonts\.googleapis\.)", html + css + js_all, re.I)

    audit = _MarkupAudit()
    audit.feed(html)
    dups = [k for k, c in Counter(audit.ids).items() if c > 1]
    assert not dups, f"Duplicate IDs: {dups}"
    missing_fors = [target for target in audit.label_fors if target not in set(audit.ids)]
    assert not missing_fors, f"Orphan label[for]: {missing_fors}"
    assert audit.orphan_labels == 0, f"Orphan <label> count: {audit.orphan_labels}"
