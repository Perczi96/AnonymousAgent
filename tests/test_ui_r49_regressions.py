from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def test_r49_overlays_are_portalled_and_clickable_from_entire_trigger():
    layout = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    addons = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    assert "document.body.appendChild(el('nemoSessionBackdrop'))" in layout
    assert "document.body.appendChild(dd)" in layout
    assert "trigger?.addEventListener('click'" in layout
    assert "win.nemoCloseEnvironment=close" in addons
    assert "btn.addEventListener('click'" in addons
    assert "doc.addEventListener('pointerdown'" in addons
    assert "function place()" in addons

def test_r49_environment_keeps_both_health_indicators_and_portals_popover():
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    addons = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert '.nemo-spatial-shell .environment-btn .server-dot{display:none!important}' not in css
    assert '.nemo-spatial-shell .environment-btn .server-dot,.nemo-spatial-shell .environment-btn .browser-dot{display:inline-block!important' in css
    assert 'class="status-dot server-dot"' in html and 'class="status-dot browser-dot"' in html
    assert "doc.body.appendChild(pop)" in addons
    assert "position='fixed'" in addons

def test_r49_thinking_level_has_visible_localized_selected_text_and_sync():
    layout = (ROOT / "app/static/nemo_spatial_layout.js").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "Array.from(q.options).forEach" in layout
    assert "nemo-thinking-level-sync" in layout and "nemo-thinking-level-sync" in html
    assert "#thinkingQuickLevel{min-width:78px!important" in css

def test_r49_cache_and_assets_are_current_while_history_is_retained():
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.5.2-r55';" in sw
    assert "nemo-shell-v1.5.2-r53" in sw  # retained previous-active cache marker
    assert "20261230-v1.5.2-r55" in sw and "20261230-v1.5.2-r55" in html
    assert "20261229-v1.5.0-r50" in sw and "20261229-v1.5.0-r50" in html
    assert "20261229-v1.5.0-r48" in sw and "20261229-v1.5.0-r48" in html
    assert "20261227-v1.4.2-r47" in sw and "20261227-v1.4.2-r47" in html


def test_r49_attachment_plus_opens_accessible_menu_with_file_and_image_actions():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    i18n = (ROOT / "app/static/nemo_i18n.js").read_text(encoding="utf-8")
    assert "nemoAttachmentMenu" in html
    assert "nemoAttachFiles" in html and "nemoAttachImage" in html
    assert ".nemo-attachment-menu[hidden]{display:none!important}" in css
    assert "attach_files: 'Files and documents'" in i18n
    assert "attach_image: 'Images'" in i18n
