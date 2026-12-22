from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
from pathlib import Path
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


class _Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.resources = []
        self.labels = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.append(attrs["id"])
        if tag == "label":
            self.labels.append(attrs.get("for"))
        resource = attrs.get("src") or attrs.get("href")
        if tag in {"script", "link"} and resource:
            self.resources.append(resource)


def test_r14_markup_has_unique_ids_no_cdn_and_required_thoughts_tab():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    sw = (ROOT / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    parser = _Markup()
    parser.feed(html)
    duplicates = [key for key, count in Counter(parser.ids).items() if count > 1]
    assert duplicates == []
    assert all(not x or x in parser.ids for x in parser.labels)
    assert not [url for url in parser.resources if url.startswith(("http://", "https://"))]
    assert "backdrop-filter" not in (html + css).lower()
    assert "data-preview-tab=\"thoughts\"" in html
    assert 'id="nemo-preview-thoughts-pane"' in html
    assert 'id="nemo-preview-thoughts-copy"' in html
    assert "Brak zapisanych myśli dla bieżącego zadania" in html
    assert "20261212-r14" in html and "20261212-r14" in sw
    assert "nemo-shell-v1.3.0-r14" in sw
    assert (ROOT / "VERSION").read_text().strip() == "1.4.0"


def test_context_popover_is_portalled_and_closes_accessibly():
    js = (ROOT / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    css = (ROOT / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert "doc.body.appendChild(state.ctxDetails)" in js
    assert "addEventListener('pointerdown'" in js
    assert "e.key==='Escape'" in js
    assert "stopImmediatePropagation" in js
    assert "contextPopover&&!contextPopover.hidden" in (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "Kompresuj teraz" in js
    assert "position:fixed!important" in css
    assert "z-index:10002!important" in css
    assert ".main.preview-open>.composer" in css
    assert ".main.preview-open .composer-tools-row .nemo-ctx-bar" in css


def test_thoughts_view_uses_only_reasoning_and_resets_per_session():
    html = (ROOT / "app/ui.html").read_text(encoding="utf-8")
    assert "loadThoughtsFromHistory(msgs)" in html
    assert "appendThoughtDelta(ttxt,!currentThinkFold)" in html
    assert "resetThoughtsForSession(id)" in html
    assert "thoughtsAutoScroll=true" in html
    assert "finishThoughtStep()" in html
    render = html.split("function renderThoughtsPanel(){", 1)[1].split("function copyThoughts()", 1)[0]
    assert "item.text" in render
    assert "appendTool(" not in render and "tool_calls" not in render
    assert "Myśli na żywo..." in render
    assert "navigator.clipboard?.writeText" in html


def test_inline_javascript_parses_with_node_when_available(tmp_path):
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
    subprocess.run([node, "--check", str(ROOT / "app/static/nemo_addons.js")], check=True, capture_output=True, text=True)
    subprocess.run([node, "--check", str(ROOT / "app/static/nemo-sw.js")], check=True, capture_output=True, text=True)
