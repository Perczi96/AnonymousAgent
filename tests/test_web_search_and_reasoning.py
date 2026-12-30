from __future__ import annotations

import json

from app.tools.nemo_tools import NemoWebSearch
from app.reasoning_config import resolve_thinking_with_metadata
from app.context_compress import compact_tool_params


def test_region_detection_polish_without_diacritics_and_english_technical():
    assert NemoWebSearch._region_for_query("jaka jest cena remontu domu") == "pl-pl"
    assert NemoWebSearch._region_for_query("How to debug Python API timeout on Linux") == "us-en"


def test_wikipedia_allowed_but_obsolete_ddgs_host_rejected():
    assert NemoWebSearch._clean_url("https://en.wikipedia.org/wiki/Nemo") == "https://en.wikipedia.org/wiki/Nemo"
    assert NemoWebSearch._clean_url("https://wt.wikipedia.org/wiki/Nemo") == ""


def test_normalize_rows_preserves_publication_date():
    rows = NemoWebSearch._normalize_rows([{"title": "A", "href": "https://example.com/a", "body": "B", "published": "2026-12-01"}], 5)
    assert rows[0]["date"] == "2026-12-01"


def test_relevance_filter_drops_offtopic_results_and_keeps_relevant():
    rows = [{"title": "Python API timeout guide", "snippet": "Debug HTTP timeout in Python"}, {"title": "Przepis na sernik", "snippet": "Ciasto z twarogiem"}]
    kept = NemoWebSearch._filter_relevant("Python API timeout", rows)
    assert len(kept) == 1 and "Python" in kept[0]["title"]


def test_search_result_header_and_short_tool_description():
    formatted = NemoWebSearch._format_rows([{"title": "Title", "url": "https://example.com", "snippet": "Snippet", "date": "2026-12-01"}])
    assert formatted.startswith("SNIPPETS ONLY — NOT READ SOURCES") and "Published: 2026-12-01" in formatted
    assert len(NemoWebSearch().description) < 200


def test_reasoning_config_nemotron_metadata_is_explicit():
    resolved = resolve_thinking_with_metadata("medium", "nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia")
    assert resolved["requested"] == "medium" and resolved["effective"] == "auto"
    resolved_high = resolve_thinking_with_metadata("high", "nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia")
    assert resolved_high["requested"] == resolved_high["effective"] == "high"



def test_compacted_tool_descriptions_keep_critical_rules():
    tools = [
        {"type": "function", "function": {"name": "web_search", "description": NemoWebSearch().description, "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "plan_update", "description": "Update or create a checklist when useful in Plan mode, required by an active skill, or helpful for a complex task. Verify deliverables before marking done.", "parameters": {"type": "object"}}},
    ]
    compact = compact_tool_params(tools)
    assert "Query count is determined by the task or active skill" in compact[0]["function"]["description"]
    assert "active skill" in compact[1]["function"]["description"]


def test_session_keeps_36_base_tools_and_frozen_kv_prefix(tmp_path):
    from app.nemo_session import NemoSession
    session = NemoSession(tmp_path, {}, "research-kv-stability", "workspace", load_existing=False)
    params = session._get_kv_tool_params()
    assert len(params) == 36
    assert len([x for x in params if x["function"]["name"] not in {"nuclei", "virtual_desktop"}]) == 36
    assert session._get_kv_prefix_bytes() == session._get_kv_prefix_bytes()
    for name in ("files", "memory", "web_search", "plan_update", "browser_open_tab", "web_fetch"):
        desc = next(x["function"]["description"] for x in params if x["function"]["name"] == name)
        assert len(desc) < 200


def test_http_search_uses_polish_bing_params_and_seznam_only_after_bing(monkeypatch):
    import asyncio
    import httpx
    calls = []
    class Response:
        def __init__(self, text): self.text = text
        def raise_for_status(self): pass
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, url, params=None):
            calls.append((url, dict(params or {})))
            return Response("<rss><channel><item><title>Cena remontu domu 2026</title><link>https://example.com/remont</link><description>Ceny remontu domu</description><pubDate>Tue, 01 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>")
    monkeypatch.setattr(httpx, "AsyncClient", Client)
    rows, providers, failures = asyncio.run(NemoWebSearch()._http_search("jaka cena remontu domu", 5))
    assert providers == ["Bing RSS"] and len(rows) == 1
    assert calls[0][1]["cc"] == "PL" and calls[0][1]["setlang"] == "pl"
    assert len(calls) == 1  # Seznam is not queried when Bing has relevant results.
    assert rows[0]["date"] == "Tue, 01 Dec 2026 10:00:00 GMT"


def test_bidi_proxy_places_content_read_header_outside_untrusted_block(monkeypatch):
    import asyncio
    from nanomuse.schema import ToolResult, RiskLevel
    from app.tools.browser_bidi import BrowserEngineProxy
    class Delegate:
        name = "browser_read_page"
        description = "read"
        parameters = {"type": "object", "properties": {}}
        risk = RiskLevel.SAFE
        async def execute(self, **kwargs):
            body = "To jest właściwa treść strony zawierająca wystarczająco dużo informacji, aby uznać ją za rzeczywisty odczyt, a nie pusty snapshot. " * 3
            return ToolResult(output="Tytuł: Example\nURL: https://example.com/page\n[UNTRUSTED WEB CONTENT]\n" + body + "\n[/UNTRUSTED WEB CONTENT]")
    monkeypatch.setattr("app.tools.browser_bidi._config", lambda: {"engine": "cdp"})
    result = asyncio.run(BrowserEngineProxy(Delegate()).execute())
    assert result.ok
    assert result.output.startswith("CONTENT READ: https://example.com/page")
    assert result.output.index("CONTENT READ:") < result.output.index("[UNTRUSTED WEB CONTENT]")


def test_cdp_and_bidi_open_tab_warn_on_browser_error_pages(monkeypatch):
    import asyncio
    import app.tools.browser_cdp as cdp
    import app.tools.browser_bidi as bidi
    class Session:
        async def call(self, *args, **kwargs): return {}
    class CDPManager:
        async def new_tab(self, url): return {"id": "bad-tab", "url": url, "tab_index": 0}
        async def _get_session(self, target): return None, Session()
        async def work_pages(self): return [{"id": "bad-tab"}]
    monkeypatch.setattr(cdp, "get_browser_cdp_manager", lambda *_: CDPManager())
    async def failed_page(_sess, _url):
        return {"url": "chrome-error://chromewebdata/", "title": "", "body_text": ""}
    monkeypatch.setattr(cdp, "_ensure_new_tab_loaded", failed_page)
    cdp_result = asyncio.run(cdp.BrowserOpenTab().execute(url="https://broken.example"))
    assert cdp_result.ok and "OSTRZEŻENIE" in cdp_result.output and "chrome-error" in cdp_result.output

    class BiDiManager:
        async def new_tab(self, url): return {"id": "bad-bidi", "url": "chrome-error://chromewebdata/", "title": "", "tab_index": 0}
    monkeypatch.setattr(bidi, "_config", lambda: {"port": 9234})
    monkeypatch.setattr(bidi, "get_manager", lambda *_: BiDiManager())
    bidi_result = asyncio.run(bidi.BiDiDispatcher().execute("browser_open_tab", url="https://broken.example"))
    assert bidi_result.ok and "OSTRZEŻENIE" in bidi_result.output and "chrome-error" in bidi_result.output
