from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pathlib import Path
import re
import json
import subprocess

from app.tools import browser_read_light as light
from app.tools.browser_cdp import BrowserCDPManager, BrowserClick


def ax_fixture(menu_name="Open menu", include_error=False):
    return [
        {"nodeId":"1","role":{"value":"RootWebArea"},"name":{"value":"Demo"},"parentId":None},
        {"nodeId":"2","parentId":"1","role":{"value":"generic"},"name":{"value":""}},
        {"nodeId":"3","parentId":"2","role":{"value":"heading"},"name":{"value":"Checkout"}},
        {"nodeId":"4","parentId":"2","role":{"value":"button"},"name":{"value":menu_name},"backendDOMNodeId":41,
         "properties":[{"name":"expanded","value":{"value":True}}]},
        {"nodeId":"5","parentId":"2","role":{"value":"textbox"},"name":{"value":"Email"},"backendDOMNodeId":42,
         "properties":[{"name":"required","value":{"value":True}},{"name":"value","value":{"value":"a@example.test"}}]},
        {"nodeId":"6","parentId":"4","role":{"value":"staticText"},"name":{"value":menu_name}},
        {"nodeId":"7","parentId":"4","role":{"value":"InlineTextBox"},"name":{"value":""}},
        {"nodeId":"8","parentId":"2","role":{"value":"generic"},"name":{"value":""}},
        {"nodeId":"9","parentId":"2","role":{"value":"checkbox"},"name":{"value":"Terms"},"backendDOMNodeId":43,
         "properties":[{"name":"checked","value":{"value":True}}]},
        {"nodeId":"10","parentId":"2","role":{"value":"button"},"name":{"value":"Hidden"},"ignored":True},
    ]


class FakeSession:
    def __init__(self, mode="ax", url="https://example.test/checkout", title="Checkout"):
        self.mode, self.url, self.title = mode, url, title
        self.nodes = ax_fixture()
        self.attrs = {}
        self.calls = []
    async def call(self, method, params=None, timeout=10):
        params = params or {}
        self.calls.append((method, params))
        if method == "Runtime.evaluate":
            exp = params.get("expression", "")
            if "document.readyState" in exp:
                return {"result":{"value":{"ready":"complete","body":True,"children":2}}}
            if "bodyText" in exp and "headings" in exp:
                return {"result":{"value":{"title":self.title,"url":self.url,"headings":[{"level":"h1","text":"Web form"}],"headingMore":0,"landmarks":[{"tag":"form","id":"myform","label":""}],"counts":{"forms":1,"buttons":1,"links":1,"inputs":14,"dialogs":0},"bodyText":"Web form Text input Default checkbox Submit"}}}
            if "const roots=scopeSel" in exp or "const root = scopeSel" in exp:
                return {"result":{"value":{"title":self.title,"url":self.url,"text":"Fallback body","items":[],"counts":{}}}}
            if "document.title" in exp:
                return {"result":{"value":self.title}}
            if "location.href" in exp:
                return {"result":{"value":self.url}}
            return {"result":{"value":True}}
        if method == "DOM.getDocument":
            return {"root":{"nodeId":1}}
        if method == "DOM.querySelectorAll":
            return {"nodeIds":[2,3] if params.get("selector") in {"#main", ".postmsg"} else []}
        if method == "DOM.describeNode":
            return {"node":{"backendNodeId":20 if params.get("nodeId")==2 else 21,"nodeName":"MAIN","attributes":["id","main"]}}
        if method == "Accessibility.getFullAXTree":
            if self.mode == "fallback":
                raise RuntimeError("Accessibility domain unavailable")
            return {"nodes":self.nodes}
        if method == "DOM.pushNodesByBackendIdsToFrontend":
            return {"nodeIds":[101 + i for i,_ in enumerate(params.get("backendNodeIds",[]))]}
        if method == "DOM.resolveNode":
            return {"object":{"objectId":"obj"}}
        if method == "Runtime.callFunctionOn":
            return {"result":{"value":{"tag":"button","uuid":"menu","label":"Open menu"}}}
        if method == "Runtime.callFunctionOn" and self.mode == "outline":
            return {"result":{"value":{"title":self.title,"url":self.url,"headings":[{"level":"h1","text":"Checkout"}],"landmarks":[{"tag":"main","id":"main","label":"Primary"}],"counts":{"forms":1,"buttons":1,"links":1,"inputs":14,"dialogs":0},"bodyText":"Web form Text input Default checkbox Submit"}}}
        if method == "DOM.setAttributeValue":
            self.attrs[params["value"]] = params["nodeId"]
            return {}
        if method in {"Runtime.enable","DOM.enable","Accessibility.enable"}:
            return {}
        return {}


class FakeManager:
    def __init__(self, sess):
        self.sess = sess
        self._last_target_id = "tab-1"
        self._read_snapshots = {}
        self._element_fingerprints = {}
        self._page_revisions = {}
    async def with_page(self, tab_index, fn):
        return await fn(self.sess, {"id":"tab-1","url":self.sess.url,"title":self.sess.title})


def test_ax_tree_denoises_noise_and_keeps_semantics_and_states():
    ids = {"4":1,"5":2,"9":3}
    out = light.render_ax(ax_fixture(), ids)
    assert 'heading "Checkout"' in out
    assert 'button "Open menu"' in out and "[id=e1]" in out
    assert "expanded" in out
    assert 'textbox "Email" value="a@example.test"' in out and "required" in out
    assert 'checkbox "Terms"' in out and "checked" in out
    assert "InlineTextBox" not in out
    assert 'button "Hidden"' not in out
    assert out.count('staticText') == 0


def test_interactive_only_keeps_interactive_nodes_and_context():
    out = light.render_ax(ax_fixture(), {"4":1,"5":2,"9":3}, interactive_only=True)
    assert 'heading "Checkout"' in out
    assert 'button "Open menu"' in out
    assert 'textbox "Email"' in out
    assert 'checkbox "Terms"' in out


def test_diff_lines_only_contain_added_removed_or_changed_nodes():
    delta = light.line_diff('- button "Old"\n  textbox "Email"', '- button "New"\n  textbox "Email"\n+ alert "Invalid"')
    assert '- - button "Old"' in delta
    assert '+ - button "New"' in delta
    assert '+ + alert "Invalid"' in delta


def test_ax_read_registers_dom_ids_fingerprints_and_page_rev(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "ax", "", False, False, 8000))
    assert "button" in result["output"] if "output" in result else True
    fingerprint = json.loads(mgr._element_fingerprints["tab-1"][1])
    assert fingerprint["tag"] == "button" and fingerprint["uuid"] == "menu"
    assert fingerprint["label"] == "Open menu"
    assert mgr._page_revisions["tab-1"]
    assert sess.attrs == {"1":101,"2":102,"3":103}
    assert "[UNTRUSTED WEB CONTENT" in result["output"]


def test_ax_id_is_resolvable_by_browser_click(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    mgr = FakeManager(sess)
    asyncio.run(light.read_light(mgr, None, "ax", "", False, False, 8000))
    clicked = []
    async def page_snapshot(_): return {"url":sess.url,"title":sess.title}
    async def actionability(*args): return {"ok":True}
    async def click(_sess, selector, frame=None):
        clicked.append(selector)
        return "cdp"
    async def settle(*args): return None
    async def delta(*args): return "delta: none"
    monkeypatch.setattr("app.tools.browser_cdp.get_browser_cdp_manager", lambda *_: mgr)
    monkeypatch.setattr("app.tools.browser_cdp._page_snapshot", page_snapshot)
    async def resolve(_sess, _target, element_id, *args, **kwargs):
        assert element_id == 1
        return "__nemo_id__:1"
    monkeypatch.setattr("app.tools.browser_cdp._resolve_target", resolve)
    async def runtime_none(*args, **kwargs):
        return {"result":{"value":{"tag":"button","uuid":"menu","href":"","role":"","type":"","aria_label":"","name":"","label":"Open menu"}}}
    sess.call = runtime_none
    monkeypatch.setattr("app.tools.browser_cdp._actionability", actionability)
    monkeypatch.setattr("app.tools.browser_cdp._click_element", click)
    monkeypatch.setattr("app.tools.browser_cdp._settle_page", settle)
    monkeypatch.setattr("app.tools.browser_cdp._delta", delta)
    result = asyncio.run(BrowserClick().execute(element_id=1))
    assert result.ok
    assert clicked == ["__nemo_id__:1"]


def test_outline_is_compact_and_contains_structure_counts(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="outline")
    # Runtime.callFunctionOn is the outline extractor result.
    async def call(method, params=None, timeout=10):
        if method == "Runtime.evaluate" and "const roots=scopeSel" in (params or {}).get("expression",""):
            return {"result":{"value":{"title":"Checkout","url":sess.url,"headings":[{"level":"h1","text":"Checkout"}],"landmarks":[{"tag":"main","id":"main","label":"Primary"}],"counts":{"forms":1,"buttons":2,"links":3,"inputs":1,"dialogs":0}}}}
        return await original(method, params, timeout)
    original = sess.call
    sess.call = call
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "outline", "", False, False, 8000))
    out = result["output"]
    assert "Tytuł: Checkout" in out and "page_rev:" in out and "h1: Checkout" in out
    assert "main#main aria-label=Primary" in out
    assert "buttons=2" in out and len(out) < 700


def test_scope_missing_selector_returns_short_error(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "ax", "#missing", False, False, 8000))
    assert result["error"] == "Scope not found: #missing"


def test_ax_failure_falls_back_to_dom_and_marks_untrusted(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="fallback")
    async def call(method, params=None, timeout=10):
        if method == "Runtime.evaluate" and "const roots=scopeSel" in (params or {}).get("expression",""):
            return {"result":{"value":{"text":"Fallback body","items":[],"counts":{},"title":"Checkout","url":sess.url}}}
        return await original(method, params, timeout)
    original = sess.call
    sess.call = call
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "ax", "", False, False, 8000))
    assert "AX fallback to DOM" in result["output"]
    assert "Fallback body" in result["output"]
    assert "[UNTRUSTED WEB CONTENT" in result["output"]


def test_diff_baseline_no_change_change_and_url_reset(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":sess.url}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    mgr = FakeManager(sess)
    first = asyncio.run(light.read_light(mgr, None, "ax", "", True, False, 8000))
    assert "[baseline snapshot saved]" in first["output"]
    second = asyncio.run(light.read_light(mgr, None, "ax", "", True, False, 8000))
    assert "No visible changes" in second["output"]
    sess.nodes = ax_fixture(menu_name="Menu expanded")
    third = asyncio.run(light.read_light(mgr, None, "ax", "", True, False, 8000))
    assert "+ " in third["output"] and "Menu expanded" in third["output"]
    sess.url = "https://example.test/other"
    fourth = asyncio.run(light.read_light(mgr, None, "ax", "", True, False, 8000))
    assert "[baseline snapshot saved]" in fourth["output"]


def test_target_crash_gets_exactly_one_recovery_retry(monkeypatch):
    mgr = BrowserCDPManager()
    target = {"id":"tab-1","url":"https://example.test"}
    sess = object()
    async def get_target(_): return target
    async def get_session(_): return "tab-1", sess
    async def drop(_): return None
    async def ensure(): return True
    monkeypatch.setattr(mgr, "get_target", get_target)
    monkeypatch.setattr(mgr, "_get_session", get_session)
    monkeypatch.setattr(mgr, "_drop_session", drop)
    monkeypatch.setattr(mgr, "ensure_browser_cdp", ensure)
    calls = []
    async def callback(_sess, _target):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Target crashed")
        return "recovered"
    assert asyncio.run(mgr.with_page(None, callback)) == "recovered"
    assert len(calls) == 2


def test_browser_read_page_schema_additions_are_compact_and_legacy_default():
    from app.tools.browser_cdp import BrowserReadPage
    tool = BrowserReadPage()
    assert tool.parameters["properties"]["mode"]["enum"] == ["default","ax","outline","diff","network"]
    assert set(tool.parameters["properties"]) == {"tab_index","max_chars","mode","network_id","scope","diff","interactive_only"}
    assert tool.parameters["required"] == []
    assert "mode=network" in tool.description


def test_ax_scope_filters_to_requested_accessibility_subtree(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    sess.nodes[1]["backendDOMNodeId"] = 20
    sess.nodes.append({"nodeId":"11","parentId":"1","role":{"value":"navigation"},"name":{"value":"Outside navigation"}})
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "ax", "#main", False, False, 8000))
    assert "Checkout" in result["output"]
    assert "Outside navigation" not in result["output"]


def test_default_scope_returns_only_selected_container(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Checkout","url":"https://example.test/checkout"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession()
    original = sess.call
    async def scoped_call(method, params=None, timeout=10):
        if method == "Runtime.evaluate" and "const roots=scopeSel" in (params or {}).get("expression",""):
            return {"result":{"value":{"title":"Checkout","url":sess.url,"text":"Post one\n\nPost two","items":[],"counts":{}}}}
        return await original(method, params, timeout)
    sess.call = scoped_call
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, None, "default", "#main", False, False, 8000))
    assert "Post one" in result["output"] and "Post two" in result["output"]


def test_target_crash_recovery_never_retries_more_than_once(monkeypatch):
    mgr = BrowserCDPManager()
    target = {"id":"tab-1","url":"https://example.test"}
    async def get_target(_): return target
    async def get_session(_): return "tab-1", object()
    async def drop(_): return None
    async def ensure(): return True
    monkeypatch.setattr(mgr, "get_target", get_target)
    monkeypatch.setattr(mgr, "_get_session", get_session)
    monkeypatch.setattr(mgr, "_drop_session", drop)
    monkeypatch.setattr(mgr, "ensure_browser_cdp", ensure)
    calls = []
    async def callback(_sess, _target):
        calls.append(1)
        raise RuntimeError("Target closed")
    with pytest.raises(RuntimeError, match="Target closed"):
        asyncio.run(mgr.with_page(None, callback))
    assert len(calls) == 2


def test_schema_growth_stays_below_ninety_estimated_tokens():
    import json
    from app.context_compress import estimate_tokens
    from app.tools.browser_cdp import BrowserReadPage
    props = BrowserReadPage().parameters["properties"]
    old = {"type":"object","properties":{k:props[k] for k in ("tab_index","max_chars")},"required":[]}
    new = {"type":"object","properties":props,"required":[]}
    delta = estimate_tokens(json.dumps(new,ensure_ascii=False,separators=(",",":"))) - estimate_tokens(json.dumps(old,ensure_ascii=False,separators=(",",":")))
    assert 0 < delta <= 90


def test_full_nemo_tool_registry_stays_at_36_without_duplicates(tmp_path):
    from app.nemo_session import NemoSession
    from app.tools.browser_cdp import make_browser_cdp_tools
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = object.__new__(NemoSession)
    session.root = tmp_path
    session.workspace = workspace
    session.access_mode = "full"
    session.app_port = None
    tools = session._build_tools()
    names = [tool.name for tool in tools]
    assert len(names) == 36
    assert len(names) == len(set(names))
    assert names.count("browser_read_page") == 1
    assert len(make_browser_cdp_tools()) == 20


def test_outline_web_form_dom_structure_and_control_counts(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Web form","url":"https://www.selenium.dev/selenium/web/web-form.html"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="outline", url="https://www.selenium.dev/selenium/web/web-form.html", title="Web form")
    mgr = FakeManager(sess)
    result = asyncio.run(light.read_light(mgr, 0, "outline", "", False, False, 8000))
    out = result["output"]
    assert "h1: Web form" in out
    assert "form#myform" in out
    assert "forms=1" in out and "buttons=1" in out and "links=1" in out and "inputs=14" in out
    assert "page_rev:" in out
    assert "\nURL:" in out


def test_outline_waits_for_document_complete_and_body(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Web form","url":"https://www.selenium.dev/selenium/web/web-form.html"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="outline")
    original = sess.call
    states = iter([
        {"ready":"loading","body":False,"children":0},
        {"ready":"interactive","body":True,"children":0},
        {"ready":"complete","body":True,"children":2},
    ])
    attempts=[]
    async def delayed(method, params=None, timeout=10):
        if method == "Runtime.evaluate" and "document.readyState" in (params or {}).get("expression",""):
            attempts.append(1)
            return {"result":{"value":next(states)}}
        return await original(method, params, timeout)
    sess.call = delayed
    result = asyncio.run(light.read_light(FakeManager(sess), 0, "outline", "", False, False, 8000))
    assert "forms=1" in result["output"]
    assert len(attempts)==3


def test_outline_primary_exception_uses_dom_fallback(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Web form","url":"https://www.selenium.dev/selenium/web/web-form.html"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="outline")
    original = sess.call
    async def failing_primary(method, params=None, timeout=10):
        exp=(params or {}).get("expression","")
        if method=="Runtime.evaluate" and "bodyText" in exp and "const within=" in exp:
            return {"exceptionDetails":{"text":"simulated outline JS error"}}
        if method=="Runtime.evaluate" and "headingMore" in exp:
            return {"result":{"value":{"title":"Web form","url":sess.url,"headings":[{"level":"h1","text":"Web form"}],"headingMore":0,"landmarks":[{"tag":"form","id":"myform","label":""}],"counts":{"forms":1,"buttons":1,"links":1,"inputs":14,"dialogs":0},"bodyText":"Web form Text input"}}}
        return await original(method, params, timeout)
    sess.call=failing_primary
    result=asyncio.run(light.read_light(FakeManager(sess),0,"outline","",False,False,8000))
    assert "Outline DOM fallback used" in result["output"]
    assert "inputs=14" in result["output"]


def test_outline_checks_cdp_exception_details_instead_of_returning_empty_object():
    source=Path("app/tools/browser_read_light.py").read_text(encoding="utf-8")
    assert 'exception = rr.get("exceptionDetails") or {}' in source
    assert "Outline DOM fallback used" in source
    assert "within=sel=>" in source
    assert "within('h1,h2,h3,h4,h5,h6')" in source


def test_download_filename_reference_helper_supports_basename_and_timestamp_path():
    ui=Path("app/ui.html").read_text(encoding="utf-8")
    matcher=re.search(r"function workspacePathRegex\(\)\s*\{.*?\n\}",ui,re.S)
    helper=re.search(r"function workspaceFileRefs\(text\)\s*\{.*?\n\}",ui,re.S)
    assert matcher and helper
    js=(
        "let workspaceDirName='2026-12-05_04-59-20';let sessionId='sessionhash';\n"
        + matcher.group(0) + "\n"
        + helper.group(0) + "\n"
        + "console.log(JSON.stringify([...workspaceFileRefs('Plik `test_nemo_v12.md` zapisany.')]));\n"
        + "console.log(JSON.stringify([...workspaceFileRefs('Zapisano /tmp/nemo-test/workspace/sessions/2026-12-05_04-59-20/test_nemo_v12.md.')]));"
    )
    result=subprocess.run(["node","-e",js],check=True,capture_output=True,text=True)
    lines=result.stdout.strip().splitlines()
    assert json.loads(lines[0])==["test_nemo_v12.md"]
    assert json.loads(lines[1])==["test_nemo_v12.md"]
    assert "workspaceFileRefs(raw)" in ui
    assert ui.count("workspaceFileRefs(")>=3


def test_read_budget_reserves_seventy_percent_for_page_text_and_reports_truncation():
    text, ui, notice = light.budget_read_sections("T" * 1200, "U" * 900, 1000)
    assert len(text) == 700
    assert len(ui) == 300
    assert "⚠️ UWAGA: Wynik ucięty" in notice
    assert "pokazano 1000 z 2100 znaków" in notice


def test_default_scope_collects_every_matching_post_in_dom_order(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Forum","url":"https://example.test/forum"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess = FakeSession(mode="fallback", url="https://example.test/forum", title="Forum")
    original = sess.call
    async def scoped_call(method, params=None, timeout=10):
        exp=(params or {}).get("expression","")
        if method == "Runtime.evaluate" and "const roots=scopeSel" in exp:
            assert "Array.from(document.querySelectorAll(scopeSel))" in exp
            return {"result":{"value":{"title":"Forum","url":sess.url,"text":"Pierwszy post\n\nDrugi post\n\nTrzeci post","items":[]}}}
        return await original(method, params, timeout)
    sess.call=scoped_call
    mgr=FakeManager(sess)
    result=asyncio.run(light.read_light(mgr,None,"default",".postmsg",False,False,8000))
    out=result["output"]
    assert out.index("Pierwszy post") < out.index("Drugi post") < out.index("Trzeci post")


def test_scoped_text_truncation_notice_is_at_end(monkeypatch):
    async def no_runtime(_): pass
    async def meta(_): return {"title":"Forum","url":"https://example.test/forum"}
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime", no_runtime)
    monkeypatch.setattr("app.tools.browser_cdp._page_meta", meta)
    sess=FakeSession(mode="fallback",url="https://example.test/forum",title="Forum")
    original=sess.call
    async def scoped_call(method,params=None,timeout=10):
        if method=="Runtime.evaluate" and "const roots=scopeSel" in (params or {}).get("expression",""):
            return {"result":{"value":{"title":"Forum","url":sess.url,"text":"X"*2000,"items":[]}}}
        return await original(method,params,timeout)
    sess.call=scoped_call
    result=asyncio.run(light.read_light(FakeManager(sess),None,"default",".postmsg",False,False,500))
    assert "⚠️ UWAGA: Wynik ucięty" in result["output"]
    assert result["output"].rstrip().endswith("browser_eval_js.")


def test_cdp_browser_read_page_default_reserves_text_and_appends_truncation_notice(monkeypatch):
    from app.tools.browser_cdp import BrowserReadPage
    class Session:
        async def call(self, method, params=None, timeout=10):
            params=params or {}
            if method == "Runtime.evaluate" and "const fullText=" in params.get("expression",""):
                return {"result":{"value":{"title":"Forum","url":"https://example.test/forum",
                    "scroll":{"percent":0,"scrollY":0,"scrollHeight":3000},
                    "text":"T"*2000,"text_length":2000,"elements":[{"id":1,"tag":"button","desc":"button","label":"Reply","in_view":True,"x":10,"y":20}],"popups":[]}}}
            if method == "Runtime.evaluate": return {"result":{"value":{}}}
            if method == "Page.getFrameTree": return {"frameTree":{"frame":{"id":"root"},"childFrames":[]}}
            return {}
    sess=Session()
    class Manager:
        _last_target_id="cdp-tab"
        _element_fingerprints={}
        _page_revisions={}
        _read_snapshots={}
        async def with_page(self,tab_index,fn):
            return await fn(sess,{"id":"cdp-tab","url":"https://example.test/forum"})
    mgr=Manager()
    monkeypatch.setattr("app.tools.browser_cdp.get_browser_cdp_manager",lambda *_:mgr)
    async def no_runtime(_): pass
    monkeypatch.setattr("app.tools.browser_cdp._ensure_runtime",no_runtime)
    result=asyncio.run(BrowserReadPage().execute(max_chars=500))
    assert result.ok
    assert "T"*350 in result.output
    assert "Reply" in result.output
    assert "⚠️ UWAGA: Wynik ucięty" in result.output
    assert result.output.rstrip().endswith("browser_eval_js.")
