from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]

def test_ux_polish_keeps_dark_neon_theme_and_avoids_blur_or_cdn():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "#14F1D9" in css and "#0D1B33" in css and "#23385C" in css
    assert not re.search(r"-webkit-backdrop-filter|(?<!-)backdrop-filter\s*:", css + html, re.I)
    assert not re.search(r"(?:src|href)=[\"']https?://", html, re.I)

def test_ux_polish_has_compact_trace_and_single_live_status():
    js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "nemoTraceAccordion" in js and "nemoTraceCount" in js
    assert "activityText=$('agentActivity')" in js and "has-warning" in js
    assert "nemo-telemetry-readout{display:none!important}" in css
    assert "status.classList.toggle('is-busy',busy)" in html
    assert "nemoBrowserStrip[hidden]" in css

def test_ux_polish_uses_responsive_chat_width_and_accessible_motion():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "max-width:1020px!important" in css
    assert "@media(prefers-reduced-motion:reduce)" in css
    assert "#nemoChatJumpBottom" in css
    assert "@keyframes nemo-progress-breathe" in css

def test_ux_polish_cache_bumped_consistently_without_version_change():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    assert version == "1.4.0"
    assert "nemo_addons.css?v=20261214-browser-recipes-r22" in html and "nemo_addons.js?v=20261214-browser-recipes-r22" in html
    assert "nemo-shell-v1.3.0-r22" in sw
    assert "nemo_addons.css?v=20261214-browser-recipes-r22" in sw and "nemo_addons.js?v=20261214-browser-recipes-r22" in sw


def test_r20_composer_trace_toggles_and_session_labels_are_regression_guarded():
    js=(ROOT/"app/static/nemo_addons.js").read_text(encoding="utf-8")
    css=(ROOT/"app/static/nemo_addons.css").read_text(encoding="utf-8")
    html=(ROOT/"app/ui.html").read_text(encoding="utf-8")
    assert "traceCollapsedByUser" in js and "nemo-trace-collapsed:" in js
    assert "if(!window.__nemoBusy&&count>0)trace.open=false" not in js
    assert 'rows="1"' in html and "sessionStartLabel" in html
    assert "height:42px!important" in css and "border-radius:15px!important" in css
    assert ".exact-mode-toggle:not(.is-active)" in css and ".plan-first-toggle:not(.is-active)" in css
    assert "max-width:345px!important" in css and "flex:0 0 215px!important" in css
    assert "window.NemoUx?.syncToggles?.();" in html
