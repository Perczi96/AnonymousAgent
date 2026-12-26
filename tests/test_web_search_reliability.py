from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path


def test_all_ddgs_engines_failing_uses_bing_and_seznam_http_fallback(monkeypatch):
    from app.tools.nemo_tools import NemoWebSearch
    calls = []
    class FakeDDGSException(Exception): pass
    class FakeDDGS:
        def __init__(self, timeout=None): self.timeout = timeout
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def text(self, query, **kwargs):
            calls.append(kwargs.get("backend"))
            raise FakeDDGSException("No results found.")
    ddgs_mod = types.ModuleType("ddgs"); ddgs_mod.DDGS = FakeDDGS
    engines_mod = types.ModuleType("ddgs.engines")
    engines_mod.ENGINES = {"text": {name: object() for name in ("yahoo", "duckduckgo", "brave", "startpage", "mojeek", "wikipedia")}}
    monkeypatch.setitem(sys.modules, "ddgs", ddgs_mod)
    monkeypatch.setitem(sys.modules, "ddgs.engines", engines_mod)
    monkeypatch.setattr(NemoWebSearch, "_settings_search_config", staticmethod(lambda: {
        "tavily_api_key": "", "brave_search_api_key": "", "searxng_url": "", "searxng_api_key": ""
    }))
    rss = '<?xml version="1.0"?><rss><channel><item><title>NBP - stopy procentowe</title><link>https://nbp.pl/stopy-procentowe/</link><description>Decyzje Rady Polityki Pieniężnej.</description></item></channel></rss>'
    html = '<html><body><div class="result"><h3><a href="https://example.test/remont">Cena remontu domu 2026</a></h3><div>example.test / uslugi</div><p>Opis usługi i orientacyjne ceny remontu domu w Polsce.</p></div></body></html>'
    http_calls = []
    class FakeResponse:
        status_code = 200
        def __init__(self, text): self.text = text
        def raise_for_status(self): return None
    class FakeAsyncClient:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def get(self, url, params=None, headers=None):
            if "bing.com/search" in url:
                http_calls.append("bing")
                return FakeResponse(rss)
            if "search.seznam.cz" in url:
                http_calls.append("seznam")
                return FakeResponse(html)
            raise AssertionError(f"Unexpected HTTP search endpoint: {url}")
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    result = asyncio.run(NemoWebSearch().execute(query="cena remontu domu", max_results=6))
    assert result.ok
    assert calls == ["yahoo", "duckduckgo", "brave"]
    assert http_calls == ["bing", "seznam"]  # Bing is tried first; Seznam only after irrelevant Bing results.
    assert "Backend: HTTP fallback (Seznam HTML)" in result.output
    assert "Cena remontu domu 2026" in result.output
    assert "https://example.test/remont" in result.output
    assert "Opis usługi" in result.output
    assert "SNIPPETS ONLY — NOT READ SOURCES" in result.output
    assert "NBP - stopy procentowe" not in result.output
    assert "wikipedia" not in result.output.lower()


def test_search_redirect_urls_are_unwrapped_and_tracking_clicks_are_dropped():
    from app.tools.nemo_tools import NemoWebSearch
    ddg = "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Farticle%3Futm_source%3Dddg&rut=deadbeef"
    assert NemoWebSearch._clean_url(ddg) == "https://example.com/article"
    assert NemoWebSearch._clean_url("https://www.bing.com/aclick?ld=tracking-only") == ""
    rows = NemoWebSearch._normalize_rows([
        {"title": "Example", "href": ddg, "body": "A useful snippet"},
        {"title": "Sponsored", "href": "https://www.bing.com/aclick?ld=tracking-only", "body": "ad"},
    ], 5)
    assert rows == [{"title": "Example", "url": "https://example.com/article", "snippet": "A useful snippet"}]


def test_search_backends_unavailable_is_non_retryable_and_guides_browser_fallback():
    from types import SimpleNamespace
    from app.self_healing import build_healing_feedback, classify_error, is_loop_detected, record_tool_error, should_allow_retry
    error = "search_backends_unavailable: web_search: all non-Wikipedia backends are temporarily unavailable"
    error_type, hint = classify_error(error)
    assert error_type == "search_backends_unavailable"
    assert "browser_open_tab" in hint and 'browser_read_page(mode="ax")' in hint
    session = SimpleNamespace(); args = {"query": "FastAPI lifespan"}
    info = record_tool_error(session, "web_search", args, error)
    assert info.retryable is False and info.attempt == 1
    assert is_loop_detected(session, "web_search", args)
    allowed, reason = should_allow_retry(session, "web_search", args)
    assert not allowed and "Nie ponawiaj web_search" in reason
    feedback = build_healing_feedback(info)
    assert "błąd trwały" in feedback and "browser_open_tab" in feedback
    assert 'browser_read_page(mode="ax")' in feedback
    assert "Spróbuj ponownie" not in feedback and "próba 1/3" not in feedback
    other_args = {"query": "FastAPI startup"}
    assert is_loop_detected(session, "web_search", other_args)
    assert not should_allow_retry(session, "web_search", other_args)[0]


def test_search_does_not_add_tools_or_contact_wikipedia_endpoint():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app" / "tools" / "nemo_tools.py").read_text(encoding="utf-8")
    assert "wt.wikipedia.org" not in source
    assert "backend='auto'" not in source and 'backend="auto"' not in source
    from app.tools.nemo_tools import NemoWebSearch
    assert NemoWebSearch().name == "web_search"
