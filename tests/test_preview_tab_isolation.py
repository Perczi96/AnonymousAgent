from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_virtual_desktop_pane_is_hidden_outside_desktop_tab():
    html = (ROOT / "app" / "ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app" / "static" / "nemo_addons.css").read_text(encoding="utf-8")
    js = (ROOT / "app" / "static" / "nemo_virtual_desktop.js").read_text(encoding="utf-8")
    assert 'id="nemo-preview-desktop-pane" hidden' in html
    assert "#nemo-preview-desktop-pane[hidden]{display:none!important" in css
    assert "[data-preview-tab=desktop]" in js
    assert "b.dataset.previewTab!=='desktop')closeStream()" in js
    assert "await post('/api/desktop/stop')" not in js[js.index("document.querySelectorAll('[data-preview-tab]')"):]


def test_thoughts_and_subagents_fill_preview_height():
    css = (ROOT / "app" / "static" / "nemo_addons.css").read_text(encoding="utf-8")
    assert "#nemo-preview-subagents-pane,#nemo-preview-thoughts-pane{height:100%;min-height:0;max-height:100%;overflow:auto}" in css
    assert ".browser-preview-panel>#nemo-preview-subagents-pane:not([hidden]){display:flex;flex:1 1 auto" in css
    js = (ROOT / "app" / "static" / "nemo_spatial_layout.js").read_text(encoding="utf-8")
    assert "pageSubagents();" in js and "previewSubagents();" in js
