from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

from app.tools import browser_read_light as light
from app.tools import browser_cdp as cdp
from app.tools import browser_bidi as bidi


def test_ax_skips_only_user_agent_shadow_node_and_keeps_native_time_input(monkeypatch):
    class Session:
        url = "http://127.0.0.1:8766/test"
        title = "Local form"

        def __init__(self):
            self.attrs = {}
            self.calls = []
            self.nodes = [
                {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Local form"}},
                {"nodeId": "2", "parentId": "1", "role": {"value": "form"}, "name": {"value": "Form"}},
                {"nodeId": "3", "parentId": "2", "role": {"value": "inputtime"}, "name": {"value": "Appointment time"}, "backendDOMNodeId": 501},
                {"nodeId": "4", "parentId": "3", "role": {"value": "button"}, "name": {"value": "UA shadow clock button"}, "backendDOMNodeId": 502},
            ]

        async def call(self, method, params=None, timeout=10):
            params = params or {}
            self.calls.append((method, params))
            if method == "Runtime.evaluate":
                return {"result": {"value": True}}
            if method in {"DOM.enable", "Accessibility.enable"}:
                return {}
            if method == "Accessibility.getFullAXTree":
                return {"nodes": self.nodes}
            if method == "DOM.pushNodesByBackendIdsToFrontend":
                return {"nodeIds": [701 if x == 501 else 702 for x in params["backendNodeIds"]]}
            if method == "DOM.setAttributeValue":
                if params["nodeId"] == 702:
                    raise RuntimeError("{'code': -32000, 'message': 'Cannot edit elements from user-agent shadow trees'}")
                self.attrs[params["value"]] = params["nodeId"]
                return {}
            if method == "DOM.resolveNode":
                return {"object": {"objectId": "native-time-input"}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"tag": "input", "type": "time", "name": "appointment", "label": "Appointment time"}}}
            return {}

    class Manager:
        def __init__(self, sess):
            self.sess = sess
            self._last_target_id = "local"
            self._element_fingerprints = {}
            self._page_revisions = {}
            self._ax_element_map = {}
            self._ax_element_urls = {}
            self._read_snapshots = {}

        async def with_page(self, tab_index, callback):
            return await callback(self.sess, {"id": "local", "url": self.sess.url, "title": self.sess.title})

    async def no_runtime(_sess):
        return None

    async def meta(_sess):
        return {"title": "Local form", "url": "http://127.0.0.1:8766/test"}

    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = Session()
    result = asyncio.run(light.read_light(Manager(sess), 0, "ax", "", False, False, 8000))
    assert "inputtime \"Appointment time\"" in result["output"]
    assert "[id=e1]" in result["output"]
    assert sess.attrs == {"1": 701}
    assert result.get("error") is None


def test_cdp_annotation_deduplicates_element_ids_and_prefers_controls():
    source = Path("app/tools/browser_cdp.py").read_text(encoding="utf-8")
    match = re.search(r'overlay_js="""(.*?)"""', source, re.S)
    assert match, "CDP annotation overlay JS not found"
    js = match.group(1)
    assert "document.getElementById('nemo-som-overlay')?.remove()" in js
    assert "const byId=new Map()" in js
    assert "priority(e)<priority(prev)" in js
    assert "label:2" in js

    harness = r"""
const removed = {value:false};
const oldOverlay = {remove(){removed.value=true}};
const make = (tag, id, left) => ({
  tagName:tag.toUpperCase(), attrs:{'data-nemo-id':id},
  getAttribute(k){return this.attrs[k]||null},
  querySelector(){return this.tagName==='LABEL'?input:null},
  getBoundingClientRect(){return {left,top:40,width:100,height:22}},
  style:{}, children:[], appendChild(x){this.children.push(x)}
});
const label=make('label','7',10), input=make('input','7',12);
const document={
  getElementById(){return oldOverlay},
  createElement(){return {style:{},children:[],get childElementCount(){return this.children.length},appendChild(x){this.children.push(x)},set textContent(v){this.text=v}}},
  querySelectorAll(){return [label,input]},
  documentElement:{appendChild(x){document.overlay=x}}
};
const innerWidth=390, innerHeight=844;
function getComputedStyle(){return {display:'block',visibility:'visible'}}
const result=(()=>{ PLACEHOLDER_OVERLAY_JS })();
if (!removed.value) throw new Error('previous overlay not removed');
if (document.overlay.children.length!==1) throw new Error('expected exactly one badge');
if (document.overlay.children[0].text!=='[7]') throw new Error('wrong badge id');
if (!document.overlay.children[0].style.cssText.includes('left:12px')) throw new Error('input was not preferred');
"""
    harness = harness.replace("PLACEHOLDER_OVERLAY_JS", js.replace("FULL_PAGE", "false"))
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_bidi_annotation_uses_same_deduplication_policy_and_cleanup():
    source = Path("app/tools/browser_bidi.py").read_text(encoding="utf-8")
    assert "const byId=new Map()" in source
    assert "priority(e)<priority(prev)" in source
    assert "document.getElementById('nemo-som-overlay')?.remove()" in source
    assert "document.getElementById('nemo-som-overlay')?.remove();return true" in source
    assert "r.bottom<=0||r.top>=innerHeight||r.right<=0||r.left>=innerWidth" in source
    assert "if(!fullPage&&" in source
    assert "r.top-badgeH-2" in source
    match = re.search(r'await self\._eval\(c,cid,"(function\(fullPage\)\{.*?return \{count:ov\.childElementCount\}\})",\[bool\(kw\.get\(\'full_page\'\)\)\]\)', source, re.S)
    assert match, "BiDi annotation function with full_page argument not found"
    js = match.group(1)
    harness = r"""
const make=(tag,id,rect)=>({tagName:tag.toUpperCase(),attrs:{'data-nemo-id':id},getAttribute(k){return this.attrs[k]||null},querySelector(){return null},getBoundingClientRect(){return rect},style:{},children:[],appendChild(x){this.children.push(x)}});
const submit=make('button','1',{left:20,top:605,right:120,bottom:630,width:100,height:25});
const input=make('input','2',{left:20,top:100,right:220,bottom:126,width:200,height:26});
const document={getElementById(){return null},createElement(){return {style:{},children:[],appendChild(x){this.children.push(x)},set textContent(v){this.text=v}}},querySelectorAll(){return [submit,input]},documentElement:{appendChild(x){document.overlay=x}}};
const innerWidth=1366,innerHeight=578;function getComputedStyle(){return {display:'block',visibility:'visible'}}
(PLACEHOLDER_BIDI_JS)(false);
if(document.overlay.children.length!==1||document.overlay.children[0].text!=='[2]')throw new Error('BiDi did not omit off-viewport badge');
if(!document.overlay.children[0].style.cssText.includes('top:78px'))throw new Error('BiDi input badge covers value');
"""
    proc = subprocess.run(["node", "-e", harness.replace("PLACEHOLDER_BIDI_JS", js)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_unsupported_document_file_type_is_permanent_and_guides_to_files_read():
    from app import self_healing

    message = "Nieobsługiwany typ: .txt"
    kind, hint = self_healing.classify_error(message)
    assert kind == "unsupported_file_type"
    assert 'files(action="read")' in hint
    assert ".txt" in hint and ".md" in hint and ".log" in hint

    session = type("Session", (), {})()
    args = {"path": "notes.txt"}
    info = self_healing.record_tool_error(session, "document_read", args, message)
    assert info.error_type == "unsupported_file_type"
    assert info.retryable is False
    assert self_healing.should_allow_retry(session, "document_read", args) == (False, hint)
    assert self_healing.is_loop_detected(session, "document_read", args)
    other_file = {"path": "other.txt"}
    assert self_healing.should_allow_retry(session, "document_read", other_file) == (True, None)
    assert not self_healing.is_loop_detected(session, "document_read", other_file)


def test_annotation_skips_off_viewport_and_keeps_input_value_uncovered():
    source = Path("app/tools/browser_cdp.py").read_text(encoding="utf-8")
    match = re.search(r'overlay_js="""(.*?)"""', source, re.S)
    assert match, "CDP annotation overlay JS not found"
    js = match.group(1)
    assert "r.bottom<=0||r.top>=innerHeight||r.right<=0||r.left>=innerWidth" in js
    assert "r.top-badgeH-2" in js

    harness = r"""
const make=(tag,id,rect)=>({
  tagName:tag.toUpperCase(),attrs:{'data-nemo-id':id},
  getAttribute(k){return this.attrs[k]||null},
  querySelector(){return null},
  getBoundingClientRect(){return rect},
  style:{},children:[],appendChild(x){this.children.push(x)}
});
const submit=make('button','1',{left:20,top:605,right:120,bottom:630,width:100,height:25});
const input=make('input','2',{left:20,top:100,right:220,bottom:126,width:200,height:26});
const document={
  getElementById(){return null},
  createElement(){return {style:{},children:[],appendChild(x){this.children.push(x)},set textContent(v){this.text=v}}},
  querySelectorAll(){return [submit,input]},
  documentElement:{appendChild(x){document.overlay=x}}
};
const innerWidth=1366,innerHeight=578;
function getComputedStyle(){return {display:'block',visibility:'visible'}}
(()=>{ PLACEHOLDER_OVERLAY_JS })();
if(document.overlay.children.length!==1)throw new Error('off-viewport submit received a badge');
const badge=document.overlay.children[0];
if(badge.text!=='[2]')throw new Error('wrong visible element was annotated');
if(!badge.style.cssText.includes('top:78px'))throw new Error('input badge is not above input');
if(!badge.style.cssText.includes('left:20px'))throw new Error('input badge anchor is wrong');
"""
    harness = harness.replace("PLACEHOLDER_OVERLAY_JS", js.replace("FULL_PAGE", "false"))
    proc = subprocess.run(["node", "-e", harness], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr

    # Full-page mode deliberately keeps off-viewport elements annotatable.
    full_page_js = js.replace("FULL_PAGE", "true")
    full_page_harness = r"""
const make=(tag,id,rect)=>({tagName:tag.toUpperCase(),attrs:{'data-nemo-id':id},getAttribute(k){return this.attrs[k]||null},querySelector(){return null},getBoundingClientRect(){return rect},style:{},children:[],appendChild(x){this.children.push(x)}});
const submit=make('button','1',{left:20,top:605,right:120,bottom:630,width:100,height:25});
const document={getElementById(){return null},createElement(){return {style:{},children:[],appendChild(x){this.children.push(x)},set textContent(v){this.text=v}}},querySelectorAll(){return [submit]},documentElement:{appendChild(x){document.overlay=x}}};
const innerWidth=1366,innerHeight=578;function getComputedStyle(){return {display:'block',visibility:'visible'}}
(()=>{ PLACEHOLDER_OVERLAY_JS })();
if(document.overlay.children.length!==1)throw new Error('full-page mode unexpectedly filtered off-viewport badge');
"""
    proc = subprocess.run(["node", "-e", full_page_harness.replace("PLACEHOLDER_OVERLAY_JS", full_page_js)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_ax_native_inputtime_role_is_interactive_and_gets_id():
    assert "inputtime" in light.AX_INTERACTIVE
    assert {"date", "datetime", "datetime-local", "time", "month", "week", "color"}.issubset(light.AX_INTERACTIVE)
    nodes = [
        {"nodeId": "1", "role": {"value": "RootWebArea"}},
        {"nodeId": "2", "parentId": "1", "role": {"value": "inputtime"}, "name": {"value": "Preferred delivery time"}},
    ]
    rendered = light.render_ax(nodes, {"2": 1})
    assert 'inputtime "Preferred delivery time" [id=e1]' in rendered


def test_browser_open_tab_returns_current_tab_index_for_cdp_and_bidi(monkeypatch):
    async def no_op(*args, **kwargs):
        return None

    for expected_index in (0, 1):
        target = {"id": f"new-{expected_index}", "url": "http://127.0.0.1/local-form", "title": "Local form", "tab_index": expected_index}

        class FakeSession:
            async def call(self, method, params=None, timeout=10):
                if method == "Runtime.evaluate":
                    return {"result": {"value": {"url": target["url"], "ready": "complete"}}}
                return {}

        class FakeCDPManager:
            async def new_tab(self, url):
                return dict(target)
            async def _get_session(self, target_arg):
                return None, FakeSession()
            async def work_pages(self):
                return [{"id": f"old-{expected_index}"}, dict(target)] if expected_index else [dict(target)]

        monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda *_: FakeCDPManager())
        monkeypatch.setattr(cdp, "_ensure_runtime", no_op)
        monkeypatch.setattr(cdp, "_wait_dom_ready", no_op)
        async def fake_meta(_sess):
            return {"url": target["url"], "title": target["title"]}
        monkeypatch.setattr(cdp, "_page_meta", fake_meta)
        result = asyncio.run(cdp.BrowserOpenTab().execute(url=target["url"]))
        assert f"tab_index: {expected_index}" in result.output

        class FakeBiDiManager:
            async def new_tab(self, url):
                return dict(target)

        monkeypatch.setattr(bidi, "_config", lambda: {"port": 9234})
        monkeypatch.setattr(bidi, "get_manager", lambda *_: FakeBiDiManager())
        result = asyncio.run(bidi.BiDiDispatcher().execute("browser_open_tab", url=target["url"]))
        assert f"tab_index: {expected_index}" in result.output


def test_tab_indices_remain_stable_when_protocol_enumeration_reorders(monkeypatch):
    cdp_orders = [
        [
            {"id": "existing", "type": "page", "url": "about:blank"},
            {"id": "created", "type": "page", "url": "http://127.0.0.1/form"},
        ],
        [
            {"id": "created", "type": "page", "url": "http://127.0.0.1/form"},
            {"id": "existing", "type": "page", "url": "about:blank"},
        ],
    ]
    def cdp_list(*_args):
        return cdp_orders.pop(0)
    monkeypatch.setattr(cdp, "http_json", cdp_list)

    async def check_cdp():
        manager = cdp.BrowserCDPManager()
        first = await manager.work_pages()
        second = await manager.work_pages()
        assert [x["id"] for x in first] == ["existing", "created"]
        assert [x["id"] for x in second] == ["existing", "created"]
        assert next(i for i, x in enumerate(second) if x["id"] == "created") == 1

    asyncio.run(check_cdp())

    bidi_orders = [
        [{"context": "existing", "url": "about:blank"}, {"context": "created", "url": "http://127.0.0.1/form"}],
        [{"context": "created", "url": "http://127.0.0.1/form"}, {"context": "existing", "url": "about:blank"}],
    ]
    class FakeClient:
        async def command(self, *_args, **_kwargs):
            return {"contexts": bidi_orders.pop(0)}
        async def call_function(self, context, *_args, **_kwargs):
            return {"title": context, "url": "about:blank" if context == "existing" else "http://127.0.0.1/form"}

    async def check_bidi():
        manager = bidi.BrowserBiDiManager()
        manager.client = FakeClient()
        first = await manager.refresh_contexts()
        second = await manager.refresh_contexts()
        assert [x["id"] for x in first] == ["existing", "created"]
        assert [x["id"] for x in second] == ["existing", "created"]
        assert next(i for i, x in enumerate(second) if x["id"] == "created") == 1

    asyncio.run(check_bidi())



def test_new_tab_navigation_guard_does_not_accept_about_blank_as_loaded():
    class FakeSession:
        def __init__(self):
            self.url = "about:blank"
            self.calls = []
        async def call(self, method, params=None, timeout=10):
            params = params or {}
            self.calls.append((method, params))
            if method == "Runtime.evaluate":
                return {"result": {"value": {"url": self.url, "ready": "complete"}}}
            if method == "Page.navigate":
                self.url = params["url"]
                return {"frameId": "frame-1"}
            return {}

    session = FakeSession()
    async def no_wait(_sess, timeout_s=15):
        return None
    async def meta(_sess):
        return {"url": session.url, "title": "Local form"}

    original_wait = cdp._wait_dom_ready
    original_meta = cdp._page_meta
    try:
        cdp._wait_dom_ready = no_wait
        cdp._page_meta = meta
        result = asyncio.run(cdp._ensure_new_tab_loaded(session, "http://127.0.0.1/local-form"))
    finally:
        cdp._wait_dom_ready = original_wait
        cdp._page_meta = original_meta
    assert any(method == "Page.navigate" for method, _ in session.calls)
    assert result["url"] == "http://127.0.0.1/local-form"
