from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "app/ui.html"
CSS = ROOT / "app/static/nemo_addons.css"
SW = ROOT / "app/static/nemo-sw.js"
PALETTE = ROOT / "app/static/nemo_command_palette.js"
VERSION = "20261222-v1.4.0-r33"


def test_command_palette_is_wired_into_the_real_ui():
    html = UI.read_text(encoding="utf-8")
    js = PALETTE.read_text(encoding="utf-8")
    assert f"nemo_command_palette.js?v={VERSION}" in html
    assert "addSettingsTab('Model AI', 'model')" in js
    assert "Ctrl+K" in js and "metaKey" in js and "stopImmediatePropagation" in js
    for command in ("Nowa sesja", "Przełącz widok: Automatyzacje", "Wnioski i zasady",
                    "Skompresuj kontekst teraz", "Przepisy przeglądarkowe",
                    "Model: ", "Sesja: "):
        assert command in js
    assert "overlay.id = 'nemoCommandPalette'" in js


def test_no_backdrop_filters_or_remote_frontend_assets():
    html = UI.read_text(encoding="utf-8")
    css = CSS.read_text(encoding="utf-8")
    assert not re.search(r"backdrop-filter|-webkit-backdrop-filter", html + css, re.I)
    assert not re.search(r"@import\s+url\(|url\(\s*['\"]?https?://", css, re.I)
    for tag in re.findall(r"<(?:script|link|img)[^>]+>", html, re.I):
        for attr in re.findall(r"(?:src|href)=['\"]([^'\"]+)['\"]", tag, re.I):
            assert not attr.startswith(("http://", "https://", "//")), attr
    assert "fonts.googleapis.com" not in html and "fonts.gstatic.com" not in html


def test_service_worker_cache_and_asset_query_are_in_sync():
    html = UI.read_text(encoding="utf-8")
    sw = SW.read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.4.0-r33'" in sw
    assert f"?v={VERSION}" in sw and f"?v={VERSION}" in html
    assert f"/static/nemo_command_palette.js?v={VERSION}" in sw
    assert sw.count("nemo_command_palette.js") == 1


def test_palette_and_modal_use_lightweight_spatial_hud_surfaces():
    css = CSS.read_text(encoding="utf-8")
    assert ".nemo-command-dialog" in css and "contain:layout style" in css
    assert "rgba(5,9,16,.72)" in css
    assert "#0D1B33" in css and "#080B10" in css and "#132647" in css
    assert "#23385C" in css and "#14F1D9" in css
    for legacy in ("#11131B", "#191B23", "#1D1F27", "#282A32", "#434655", "#2563EB"):
        assert legacy.lower() not in css.lower()
