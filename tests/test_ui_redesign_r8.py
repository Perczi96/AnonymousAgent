from __future__ import annotations

import collections
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _html() -> str:
    return (ROOT / 'app' / 'ui.html').read_text(encoding='utf-8')


def test_redesign_has_unique_ids_no_orphan_labels_or_remote_assets():
    html = _html()
    ids = re.findall(r'\bid=["\']([^"\']+)', html)
    duplicates = [key for key, count in collections.Counter(ids).items() if count > 1]
    assert duplicates == []
    for target in re.findall(r'<label\b[^>]*\bfor=["\']([^"\']+)', html, re.I):
        assert re.search(r'\bid=["\']' + re.escape(target) + r'["\']', html)
    for match in re.finditer(r'<label\b([^>]*)>(.*?)</label>', html, re.I | re.S):
        attrs, body = match.groups()
        assert 'for=' in attrs or re.search(r'<(input|select|textarea|button)\b', body, re.I)
    assert not re.search(r'(?:src|href)=["\']https?://', html, re.I)
    for source in (html, (ROOT / 'app' / 'static' / 'nemo_addons.css').read_text()):
        assert not re.search(r'(?:-webkit-)?backdrop-filter', source, re.I)


def test_environment_popover_and_preview_keep_required_controls():
    html = _html()
    for token in ('id="environmentBtn"', 'id="environmentPopover"', 'id="serverStatus"',
                  'id="browserStatus"', 'id="browserConnectBtn"', 'id="browserNewTabBtn"',
                  'id="browserPreviewBtn"', 'id="takeoverBtn"', 'id="focusWorkTabPreviewBtn"',
                  'id="browserPreviewRefreshBtn"', 'id="shutdownSettingsBtn"'):
        assert token in html
    assert 'id="browserPreviewPinBtn"' not in html
    assert 'id="browserPreviewHideBtn"' not in html
    assert 'browserPreviewPinned' not in html


def test_composer_has_one_shared_send_stop_slot_and_grouped_timeline():
    html = _html()
    assert 'class="composer-action-slot"' in html
    assert 'id="exactMode"' in html and 'id="planFirstToggle"' in html
    assert html.index('id="sendBtn"') < html.index('id="stopBtn"')
    assert "details.className='run-timeline'" in html
    assert 'Wykonano ' in html and 'Użyte narzędzia (' in html
    assert 'live:false' in html
    assert "textContent='na żywo'" not in html



def test_r9_live_interaction_and_layout_fixes_are_present():
    html = _html()
    css = (ROOT / 'app' / 'static' / 'nemo_addons.css').read_text()
    js = (ROOT / 'app' / 'static' / 'nemo_addons.js').read_text()
    assert 'id="browserPreviewEmpty"' in html
    assert 'Brak połączenia z przeglądarką' in html
    assert 'function wireEnvironmentPopover()' in js and 'safe(wireEnvironmentPopover)' in js
    assert "e.key === 'Escape'" in js
    assert '.main>.topbar{position:relative!important;z-index:1400!important;overflow:visible!important;}' in css
    assert '.main.preview-open>.chat,.main.preview-open>.composer{width:100%!important' in css
    assert '.browser-preview-frame #browserPreviewImg:not([src]){display:none!important;}' in css
    assert 'clip-path:inset(50%)!important' in css
    assert '.composer-send-hint{position:static!important' in css


def test_cache_r9_is_consistent_and_keeps_version_unchanged():
    version = (ROOT / 'VERSION').read_text().strip()
    assert version == '1.3.0'
    html = _html()
    sw = (ROOT / 'app' / 'static' / 'nemo-sw.js').read_text()
    assert '20261208-v1.3.0' in html
    assert 'nemo-shell-v1-20261208-v1.3.0' in sw
    assert '?v=20261208-v1.3.0' in sw
    assert html.count('?v=20261208-v1.3.0"') >= 2
