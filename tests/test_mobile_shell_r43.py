from __future__ import annotations

import re
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class _Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids: list[str] = []
        self.labels: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "label" and values.get("for"):
            self.labels.append(values["for"])


def test_r45_mobile_breakpoints_and_ios_viewport_contract():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    js = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "@media (max-width:760px), (max-width:980px) and (max-height:520px) and (orientation:landscape)" in css
    assert "@media (max-width:430px)" in css
    assert "@media (max-width:980px) and (max-height:520px) and (orientation:landscape)" in css
    assert "max-width: 760px), (max-width: 980px) and (max-height: 520px) and (orientation: landscape)" in js
    assert "window.matchMedia(mobileShellQuery)" in js
    assert "font-size:16px!important" in css
    assert "user-scalable=no" not in html.lower()
    assert "visualViewport.addEventListener('resize'" in js
    assert "requestAnimationFrame(" in js
    assert "visualViewport.addEventListener('scroll'" not in js
    assert "visualViewport.scroll" not in js
    assert "scrollTo(" not in js
    assert "document.body.style.transform" not in js
    assert "rootStyle.removeProperty('--nemo-visual-height')" in js
    assert not re.search(r"body\s*\{[^}]*transform\s*:", css, re.I | re.S)


def test_r45_options_trigger_survives_topbar_replacement_and_is_mobile_only():
    js = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "options=r.mobileOptions" in js
    assert "composer.insertBefore(options,sheet)" in js
    assert "sheet.id='nemoOptionsPanel'" in js and 'id="nemoOptionsClose"' in js
    assert "Opcje • " in js
    assert ".mobile-options-btn{display:none" in css
    assert ".mobile-options-btn{display:inline-flex!important" in css
    assert "#mobileOptionsBtn{display:inline-flex!important" in css
    assert ".nemo-system-pill #quickModelSelect{font-size:16px!important}" in css
    assert "height:44px!important;min-height:44px!important;max-height:48px!important" in css
    assert "min-height:44px!important;height:44px!important" in css
    assert ".composer.nemo-options-open .nemo-options-panel{display:block}" in css
    assert "pointerdown" in js and "e.key==='Escape'" in js
    assert "composer-tools-row" in js
    assert "Kontekst" in (ROOT / "app/ui.html").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    for control in ("Plan", "Tryb dokładny", "Tylko folder roboczy", "thinkingQuickLevel"):
        assert control in html or control in js


def test_r45_sessions_drawer_and_existing_controls_are_not_cloned():
    js = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    assert 'id="nemoSessionTrigger"' in js and 'aria-controls="nemoSessionDropdown"' in js
    assert 'id="nemoSessionBackdrop"' in js and 'id="nemoSessionClose"' in js
    assert "nemo-sessions-open" in js
    assert "move(r.newSession,dd)" in js and "move(r.search,dd)" in js and "move(r.sessions,dd)" in js
    assert "sheet.appendChild(optionTools)" in js


def test_r45_active_cache_and_historical_asset_markers():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.4.2-r45'" in sw
    assert "20261226-v1.4.2-r45" in html and "20261226-v1.4.2-r45" in sw
    for marker in ("20261225-v1.4.1-r41", "20261225-v1.4.1-r42", "20261226-v1.4.2-r43", "20261226-v1.4.2-r44"):
        assert marker in html and marker in sw
    for marker in ("nemo-shell-v1.4.1-r41", "nemo-shell-v1.4.1-r42", "nemo-shell-v1.4.2-r43", "nemo-shell-v1.4.2-r44"):
        assert marker in sw


def test_r45_static_markup_has_no_duplicate_ids_or_orphan_labels():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    parser = _Ids()
    parser.feed(html)
    duplicates = [value for value, count in Counter(parser.ids).items() if count > 1]
    assert not duplicates, f"duplicate IDs: {duplicates}"
    missing = sorted(set(parser.labels) - set(parser.ids))
    assert not missing, f"orphan labels: {missing}"


def test_r45_no_backdrop_filter_or_cdn_dependencies():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    spatial = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    combined = html + css + js + spatial + sw
    assert "backdrop-filter" not in combined.lower()
    assert not re.search(r"https?://(?:cdn\.|cdnjs\.|unpkg\.|jsdelivr\.)", combined, re.I)
