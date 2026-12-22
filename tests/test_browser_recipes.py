import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.browser_recipes import (
    BrowserEngineAdapter, BrowserRecipeRunner, RecipeStore, sanitize_recipe,
)


def recipe_template(**overrides):
    value = {
        "id": "forum-posts", "name": "Forum posts", "description": "Collect post bodies",
        "domain_pattern": "forum.example", "engine_hint": "any",
        "params": [
            {"name": "max_pages", "label": "Liczba stron", "type": "number", "default": 3},
            {"name": "output_file", "label": "Plik wynikowy", "default": "posts.md"},
        ],
        "pacing": {"delay_min_ms": 100, "delay_max_ms": 200},
        "steps": [
            {"type": "paginate_extract", "scope": ".postmsg", "next_selector": "a.next", "max_pages": "{{max_pages}}", "deduplicate": True},
            {"type": "save_output", "output_file": "{{output_file}}", "format": "md"},
        ],
    }
    value.update(overrides)
    return value


class FakeForumEngine:
    def __init__(self, engine="cdp", pages=None):
        self.engine = engine
        self.pages = pages or [
            {"posts": ["Post A", "Post B"], "next": True},
            {"posts": ["Post B", "Post C"], "next": True},
            {"posts": ["Post D"], "next": False},
        ]
        self.index = 0

    async def current_url(self):
        return f"https://forum.example/thread?page={self.index + 1}"

    async def navigate(self, url):
        self.index = 0

    async def evaluate(self, declaration, args=None, timeout=10):
        args = args or {}
        page = self.pages[self.index]
        if "document.querySelectorAll(a.scope)" in declaration:
            return list(page["posts"])
        if "let e=null;try{e=document.querySelector(a.selector)}" in declaration:
            selector = args.get("selector", "")
            if selector == "a.next" and page["next"] and self.index + 1 < len(self.pages):
                self.index += 1
                return True
            return False
        if "document.querySelector(a.selector)" in declaration:
            selector = args.get("selector", "")
            return selector == ".postmsg" or (selector == "a.next" and bool(page["next"]))
        if "document.body?.innerText||''" in declaration:
            return "|".join(page["posts"])
        if "document.body?.innerText||'').includes" in declaration:
            return False
        return True


@pytest.mark.parametrize("engine_name", ["cdp", "bidi"])
def test_forum_pagination_dedup_pacing_page_limit_and_workspace_output(tmp_path, engine_name):
    store = RecipeStore(tmp_path)
    store.save(recipe_template())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    delays = []

    async def fake_sleep(seconds):
        delays.append(seconds)

    runner = BrowserRecipeRunner(
        store, workspace, engine=FakeForumEngine(engine_name), sleep=fake_sleep,
        random_uniform=lambda low, high: (low + high) / 2,
    )
    result = asyncio.run(runner.run("forum-posts", params={"max_pages": 3}))
    assert result["ok"] is True, result
    assert result["items_extracted"] == 4
    assert result["engine"] == engine_name
    assert result["output_files"] == ["posts.md"]
    output = (workspace / "posts.md").read_text(encoding="utf-8")
    assert all(post in output for post in ("Post A", "Post B", "Post C", "Post D"))
    assert output.count("Post B") == 1
    # Two configured human delays (150 ms) plus two 200 ms page-change polls.
    assert delays.count(0.15) == 4  # two inter-page delays + two inter-step delays
    assert all(0.1 <= delay <= 0.2 for delay in delays)


def test_pagination_respects_hard_max_pages_twenty_and_user_limit(tmp_path):
    store = RecipeStore(tmp_path)
    recipe = recipe_template()
    recipe["steps"][0]["max_pages"] = 2
    store.save(recipe)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    engine = FakeForumEngine(pages=[
        {"posts": ["A"], "next": True}, {"posts": ["B"], "next": True},
        {"posts": ["C"], "next": False},
    ])
    runner = BrowserRecipeRunner(store, workspace, engine=engine, sleep=lambda _s: asyncio.sleep(0), random_uniform=lambda a, b: 0)
    result = asyncio.run(runner.run("forum-posts"))
    assert result["ok"] is True, result
    assert result["items_extracted"] == 2
    assert "C" not in (workspace / "posts.md").read_text()


def test_rotten_selector_returns_precise_step_failure_without_crash(tmp_path):
    store = RecipeStore(tmp_path)
    store.save({
        "id": "rotten", "name": "Rotten selector", "domain_pattern": "forum.example",
        "steps": [{"type": "wait_for_selector", "selector": ".postmsg", "timeout_ms": 100}],
        "pacing": {"delay_min_ms": 0, "delay_max_ms": 0},
    })
    class Rotten(FakeForumEngine):
        async def evaluate(self, declaration, args=None, timeout=10):
            if "document.querySelector(a.selector)" in declaration:
                return False
            return await super().evaluate(declaration, args, timeout)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner = BrowserRecipeRunner(store, workspace, engine=Rotten(), sleep=lambda _s: asyncio.sleep(0), random_uniform=lambda a, b: 0)
    result = asyncio.run(runner.run("rotten"))
    assert result["ok"] is False
    assert result["failed_step_index"] == 0
    assert result["selector"] == ".postmsg"
    assert result["current_url"].startswith("https://forum.example/")
    assert "Sprawdź wyłącznie wskazany selektor" in result["suggestion"]


def test_recipe_storage_scrubs_url_tokens_and_rejects_credentials(tmp_path):
    store = RecipeStore(tmp_path)
    recipe = recipe_template()
    recipe["params"].append({"name": "start_url", "default": "https://forum.example/thread?token=SECRET123&page=2"})
    saved = store.save(recipe)
    path = tmp_path / "data" / "browser_recipes" / "forum-posts.json"
    raw = path.read_text(encoding="utf-8")
    assert "SECRET123" not in raw
    assert "token=" not in raw
    assert "page=2" in raw
    assert store.get("forum-posts")["id"] == saved["id"]

    bad_password = recipe_template(id="bad-password")
    bad_password["steps"] = [{"type": "type", "selector": "input[type=password]", "text": "{{login_password}}"}]
    with pytest.raises(ValueError, match="pola hasła"):
        store.save(bad_password)
    bad_headers = recipe_template(id="bad-headers")
    bad_headers["steps"] = [{"type": "navigate", "url": "https://forum.example", "headers": {"Authorization": "Bearer SECRET"}}]
    with pytest.raises(ValueError, match="nagłówki"):
        store.save(bad_headers)
    bad_literal = recipe_template(id="bad-literal")
    bad_literal["params"].append({"name": "search_text", "default": ""})
    bad_literal["steps"] = [{"type": "type", "selector": "input[name=q]", "text": "plain text that must not be persisted"}]
    with pytest.raises(ValueError, match="pojedynczego parametru"):
        store.save(bad_literal)
    parameterized = recipe_template(id="parameterized-type")
    parameterized["params"].append({"name": "search_text", "default": "MySecretLikeText"})
    parameterized["steps"] = [{"type": "type", "selector": "input[name=q]", "text": "{{search_text}}"}]
    stored_parameterized = store.save(parameterized)
    stored_text = (tmp_path / "data" / "browser_recipes" / "parameterized-type.json").read_text(encoding="utf-8")
    assert "MySecretLikeText" not in stored_text
    assert next(p for p in stored_parameterized["params"] if p["name"] == "search_text")["default"] == ""
    bad_param = recipe_template(id="bad-param")
    bad_param["params"].append({"name": "password", "default": ""})
    with pytest.raises(ValueError, match="Niedozwolony parametr"):
        store.save(bad_param)


def test_url_userinfo_and_secret_query_are_never_persisted(tmp_path):
    bad = recipe_template(id="url-secret")
    bad["steps"] = [{"type": "navigate", "url": "https://user:pass@forum.example/topic?auth=abc&view=1"}]
    with pytest.raises(ValueError, match="Dane logowania"):
        sanitize_recipe(bad)


def test_workspace_path_traversal_is_rejected(tmp_path):
    store = RecipeStore(tmp_path)
    recipe = recipe_template(id="escape-workspace")
    recipe["steps"] = [{"type": "save_output", "output_file": "../outside.md", "format": "md"}]
    store.save(recipe)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner = BrowserRecipeRunner(store, workspace, engine=FakeForumEngine())
    result = asyncio.run(runner.run("escape-workspace"))
    assert result["ok"] is False
    assert "workspace" in result["error"].lower()
    assert not (tmp_path / "outside.md").exists()


def test_bidi_and_cdp_adapter_use_only_existing_browser_engine(monkeypatch, tmp_path):
    from app.tools import browser_bidi, browser_cdp

    class FakeBidiClient:
        def __init__(self): self.calls = []
        async def call_function(self, context, declaration, args=None, timeout=10):
            self.calls.append((context, declaration, args))
            return "bidi-evaluated"
        async def command(self, method, params, timeout=10):
            self.calls.append((method, params))
            return {"url": params.get("url", "")}
    class FakeBidiManager:
        def __init__(self): self.client = FakeBidiClient(); self.contexts = [{"id": "bidi-context", "url": "https://forum.example/topic"}]
        async def connect(self): return self.client
        async def target(self, tab_index=None): return {"id": "bidi-context", "url": "https://forum.example/topic"}
        async def refresh_contexts(self): return []
    bidi_manager = FakeBidiManager()
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "bidi", "port": 9223, "kind": "tor"})
    monkeypatch.setattr(browser_bidi, "get_manager", lambda *a, **k: bidi_manager)
    bidi = BrowserEngineAdapter(tmp_path)
    assert asyncio.run(bidi.current_url()) == "https://forum.example/topic"
    assert asyncio.run(bidi.evaluate("function(a){return a.ok}", {"ok": True})) == "bidi-evaluated"
    asyncio.run(bidi.navigate("https://forum.example/page2"))
    assert any(call[0] == "browsingContext.navigate" for call in bidi_manager.client.calls)
    assert not any("setViewport" in str(call) for call in bidi_manager.client.calls)

    class FakeCDPSession:
        async def call(self, method, params, timeout=10):
            if method == "Runtime.evaluate":
                return {"result": {"value": "cdp-evaluated"}}
            if method == "Page.navigate": return {"frameId": "frame"}
            return {"result": {"value": "complete"}}
    class FakeCDPManager:
        async def list_targets(self): return [{"id": "cdp-target", "url": "https://forum.example/topic"}]
        async def get_target(self, tab_index=None): return {"id": "cdp-target", "url": "https://forum.example/topic"}
        async def with_page(self, tab_index, callback): return await callback(FakeCDPSession(), {"id": "cdp-target", "url": "https://forum.example/topic"})
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "cdp", "port": 9222, "kind": "chromium"})
    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda *a, **k: FakeCDPManager())
    monkeypatch.setattr(browser_cdp, "_wait_dom_ready", lambda *_a, **_k: asyncio.sleep(0))
    cdp = BrowserEngineAdapter(tmp_path)
    assert asyncio.run(cdp.current_url()) == "https://forum.example/topic"
    assert asyncio.run(cdp.evaluate("function(a){return a.ok}", {"ok": True})) == "cdp-evaluated"
    asyncio.run(cdp.navigate("https://forum.example/page2"))


def test_recipe_rest_endpoints_and_lan_pin(monkeypatch, tmp_path):
    import app.server as server
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": "test-hash", "pin_salt": "test-salt"}})
    client = TestClient(server.create_app())
    assert client.get("/api/recipes").status_code == 401

    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": "", "pin_salt": ""}})
    client = TestClient(server.create_app())
    saved = client.post("/api/recipes", json={"recipe": recipe_template()})
    assert saved.status_code == 200 and saved.json()["ok"] is True
    assert client.get("/api/recipes").json()["recipes"][0]["id"] == "forum-posts"
    detail = client.get("/api/recipes/forum-posts")
    assert detail.status_code == 200 and detail.json()["recipe"]["steps"][0]["scope"] == ".postmsg"
    deleted = client.delete("/api/recipes/forum-posts")
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    assert client.get("/api/recipes/forum-posts").status_code == 404


def test_recipe_run_endpoint_executes_without_llm_and_uses_session_workspace(monkeypatch, tmp_path):
    import app.server as server
    import app.browser_recipes as recipes_module
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": "", "pin_salt": ""}})
    RecipeStore(tmp_path).save(recipe_template())
    workspace = tmp_path / "sessions" / "recipe-session" / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setattr(server, "get_or_create_session", lambda sid: (sid, SimpleNamespace(workspace=workspace)))
    captured = {}
    class FakeRunner:
        def __init__(self, store, workspace_path):
            captured["workspace"] = Path(workspace_path)
        async def run(self, recipe_id, params=None, tab_index=None):
            captured.update({"recipe_id": recipe_id, "params": params, "tab_index": tab_index})
            return {"ok": True, "status": "success", "items_extracted": 3, "output_files": ["posts.md"]}
    monkeypatch.setattr(recipes_module, "BrowserRecipeRunner", FakeRunner)
    client = TestClient(server.create_app())
    response = client.post("/api/recipes/forum-posts/run", json={"session_id": "recipe-session", "params": {"max_pages": 2}, "tab_index": 1})
    assert response.status_code == 200 and response.json()["items_extracted"] == 3
    assert captured == {"workspace": workspace, "recipe_id": "forum-posts", "params": {"max_pages": 2}, "tab_index": 1}


def test_pagination_max_pages_is_hard_capped_at_twenty():
    value = recipe_template(id="cap-pages")
    value["steps"][0]["max_pages"] = 999
    clean = sanitize_recipe(value)
    assert clean["steps"][0]["max_pages"] == 20


def test_recipe_never_persists_top_level_cookie_or_auth_material(tmp_path):
    value = recipe_template(id="secret-top-level")
    value["cookies"] = [{"name": "session", "value": "SHOULD_NOT_PERSIST"}]
    value["headers"] = {"Authorization": "Bearer SHOULD_NOT_PERSIST"}
    store = RecipeStore(tmp_path)
    store.save(value)
    saved = (tmp_path / "data" / "browser_recipes" / "secret-top-level.json").read_text(encoding="utf-8")
    assert "SHOULD_NOT_PERSIST" not in saved
    assert "cookies" not in saved and "headers" not in saved


def test_wait_for_human_uses_existing_takeover_pause_and_resume_events(tmp_path):
    from app.browser_recipes import BrowserRecipeTool
    from app.nemo_session import ChatEvent
    tool = BrowserRecipeTool(tmp_path, tmp_path / "workspace")
    pause = asyncio.Event(); resume = asyncio.Event(); resume.set(); events = []
    def emit(event): events.append(event)
    tool.set_runtime_context(pause_event=pause, resume_event=resume, emit=emit)
    async def exercise():
        task = asyncio.create_task(tool._human_pause())
        await asyncio.sleep(0)
        assert pause.is_set() and not resume.is_set()
        assert any(isinstance(event, ChatEvent) and event.data.get("state") == "paused_for_user" for event in events)
        pause.clear(); resume.set()
        await task
    asyncio.run(exercise())
    assert any(event.data.get("state") == "resumed_after_user" for event in events)


def test_scrubber_redacts_token_fragments_in_descriptions_and_param_defaults(tmp_path):
    value = recipe_template(id="text-scrub", description="Link: https://forum.example/t?token=VERYSECRET123 and auth=ALSOSECRET")
    value["params"].append({"name": "filter_text", "default": "topic=public token=VERYSECRET456"})
    saved = RecipeStore(tmp_path).save(value)
    payload = (tmp_path / "data" / "browser_recipes" / "text-scrub.json").read_text(encoding="utf-8")
    assert "VERYSECRET123" not in payload and "ALSOSECRET" not in payload and "VERYSECRET456" not in payload
    assert "[REDACTED]" in payload


def test_recipe_metadata_fields_are_scrubbed_or_replaced_before_disk_write(tmp_path):
    value = recipe_template(id="token=METASECRET123", name="Forum token=METASECRET456")
    value["created_at"] = "token=METASECRET789"
    value["last_run_status"] = "Authorization: Bearer METASECRET000"
    value["params"][0]["label"] = "Pages token=METASECRET111"
    store = RecipeStore(tmp_path)
    saved = store.save(value)
    path = tmp_path / "data" / "browser_recipes" / "token-redacted.json"
    payload = path.read_text(encoding="utf-8")
    for secret in ("METASECRET123", "METASECRET456", "METASECRET789", "METASECRET000", "METASECRET111"):
        assert secret not in payload
    assert saved["last_run_status"] == "never"
    assert saved["created_at"].startswith("20")


def test_navigate_accepts_start_url_placeholder_and_runner_interpolates_it(tmp_path):
    value = recipe_template(id="navigate-param")
    value["params"] = [{"name": "start_url", "default": "https://forum.example/topic"}, {"name": "max_pages", "default": 1}, {"name": "output_file", "default": "posts.md"}]
    value["steps"] = [
        {"type": "navigate", "url": "{{start_url}}"},
        {"type": "extract_scope", "scope": ".postmsg"},
        {"type": "save_output", "output_file": "{{output_file}}", "format": "md"},
    ]
    store = RecipeStore(tmp_path);store.save(value)
    workspace = tmp_path / "workspace";workspace.mkdir()
    engine = FakeForumEngine()
    runner = BrowserRecipeRunner(store, workspace, engine=engine, sleep=lambda _s: asyncio.sleep(0), random_uniform=lambda a,b: 0)
    result = asyncio.run(runner.run("navigate-param"))
    assert result["ok"] is True
    assert (workspace / "posts.md").exists()
