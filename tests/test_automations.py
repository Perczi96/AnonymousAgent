import asyncio
import json
import sys
import types
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.automations import AutomationRunner, AutomationStore, next_run, scrub_text


def run_async(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))
    return wrapped


def make(store, kind="web_monitor", **extra):
    config = {"url": "https://example.org"} if kind == "web_monitor" else (
        {"recipe_id": "daily"} if kind == "browser_recipe" else {"prompt": "Sprawdź raport"}
    )
    return store.save({"name": "Test", "kind": kind, "enabled": False,
                       "schedule": {"mode": "manual"}, "config": config, **extra})


def test_store_atomic_crud_and_roundtrip(tmp_path):
    path = tmp_path / "automations.json"
    store = AutomationStore(path)
    item = make(store)
    assert path.exists()
    assert json.loads(path.read_text())["automations"][0]["id"] == item["id"]
    item["name"] = "Updated"
    saved = store.save(item)
    assert store.get(saved["id"])["name"] == "Updated"
    assert store.delete(saved["id"])
    assert store.list() == []


def test_scrubber_redacts_common_credentials():
    raw = "nvapi-abcdefghijklmnop ghp_abcdefghijklmnop sk-abcdefghijklmnop Authorization: Bearer abcdefghijklmnop Cookie: session=secret"
    safe = scrub_text(raw)
    for secret in ("nvapi-", "ghp_", "sk-", "abcdefghijklmnop", "session=secret"):
        assert secret not in safe
    assert "[REDACTED]" in safe


def test_config_validation_and_limits(tmp_path):
    store = AutomationStore(tmp_path / "a.json")
    with pytest.raises(ValueError):
        store.save({"kind": "web_monitor", "config": {"url": "file:///etc/passwd"}})
    item = store.save({"kind": "web_monitor", "config": {"url": "https://example.org", "max_chars": 999999},
                       "schedule": {"mode": "interval", "interval_minutes": 1}})
    assert item["config"]["max_chars"] == 40000
    assert item["schedule"]["interval_minutes"] == 5


def test_schedule_interval_and_daily():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime(2026, 12, 14, 7, 30, tzinfo=ZoneInfo("Europe/Warsaw"))
    interval = next_run({"mode": "interval", "interval_minutes": 30}, now)
    assert interval.startswith("2026-12-14T08:00")
    daily = next_run({"mode": "daily", "time_of_day": "08:00", "days_of_week": []}, now)
    assert daily.startswith("2026-12-14T08:00")


@run_async
async def test_web_monitor_baseline_no_change_then_diff(tmp_path, monkeypatch):
    import nanomuse.tools.web as web
    payloads = ["<html><body><main>Alpha</main></body></html>",
                "<html><body><main>Alpha</main></body></html>",
                "<html><body><main>Beta</main></body></html>"]
    class FakeFetch:
        async def execute(self, url, max_chars):
            return SimpleNamespace(error=None, output=payloads.pop(0))
    monkeypatch.setattr(web, "WebFetch", FakeFetch)
    store = AutomationStore(tmp_path / "a.json")
    item = store.save({"kind":"web_monitor","name":"watch","enabled":False,
                       "schedule":{"mode":"manual"},"config":{"url":"https://example.org"}})
    runner = AutomationRunner(store, tmp_path)
    first = await runner.run(item["id"])
    second = await runner.run(item["id"])
    third = await runner.run(item["id"])
    assert first["changed"] is False and "stan bazowy" in first["summary"]
    assert second["changed"] is False and second["summary"] == "Brak zmian"
    assert third["changed"] is True and third["status"] == "changed"
    assert store.get(item["id"])["unread_alert"] is True
    assert "+" in store.get(item["id"])["monitor_state"]["last_diff"]


@run_async
async def test_web_monitor_selector_and_keyword_filter(tmp_path, monkeypatch):
    import nanomuse.tools.web as web
    from bs4 import BeautifulSoup
    bodies = ["<html><body><aside>one</aside><main><p>alpha</p></main></body></html>",
              "<html><body><aside>two</aside><main><p>alpha</p></main></body></html>",
              "<html><body><aside>two</aside><main><p>beta</p></main></body></html>"]
    async def fetch_public(url, timeout, headers):
        return SimpleNamespace(headers={"content-type":"text/html"}, text=bodies.pop(0))
    monkeypatch.setattr(web, "fetch_public", fetch_public)
    store = AutomationStore(tmp_path / "a.json")
    item = store.save({"kind":"web_monitor","enabled":False,"schedule":{"mode":"manual"},
                       "config":{"url":"https://example.org","css_selector":"main","keywords_include":["beta"]}})
    runner = AutomationRunner(store, tmp_path)
    await runner.run(item["id"])
    unchanged = await runner.run(item["id"])
    changed = await runner.run(item["id"])
    assert unchanged["changed"] is False
    assert changed["changed"] is True
    assert "beta" in store.get(item["id"])["monitor_state"]["last_snapshot"]


@run_async
async def test_browser_recipe_needs_human_and_success(tmp_path, monkeypatch):
    fake = types.ModuleType("app.browser_recipes")
    recipes = {"daily":{"steps":[{"type":"wait_for_human"}]}, "simple":{"steps":[{"type":"navigate"}]}}
    class Store:
        def __init__(self, root): pass
        def get(self, rid): return recipes[rid]
    class Runner:
        def __init__(self, store, workspace): pass
        async def run(self, recipe_id, params=None): return {"ok":True,"summary":"done"}
    fake.RecipeStore, fake.BrowserRecipeRunner = Store, Runner
    monkeypatch.setitem(sys.modules, "app.browser_recipes", fake)
    store = AutomationStore(tmp_path / "a.json")
    a = store.save({"kind":"browser_recipe","enabled":False,"schedule":{"mode":"manual"},"config":{"recipe_id":"daily"}})
    b = store.save({"kind":"browser_recipe","enabled":False,"schedule":{"mode":"manual"},"config":{"recipe_id":"simple"}})
    runner = AutomationRunner(store, tmp_path)
    assert (await runner.run(a["id"]))["status"] == "needs_human"
    assert (await runner.run(b["id"]))["status"] == "ok"


@run_async
async def test_browser_recipe_unavailable_is_friendly(tmp_path, monkeypatch):
    fake = types.ModuleType("app.browser_recipes")
    class Store:
        def __init__(self, root): pass
        def get(self, rid): return {"steps":[{"type":"navigate"}]}
    class Runner:
        def __init__(self, store, workspace): pass
        async def run(self, recipe_id, params=None): raise RuntimeError("Brak otwartej karty CDP")
    fake.RecipeStore, fake.BrowserRecipeRunner = Store, Runner
    monkeypatch.setitem(sys.modules, "app.browser_recipes", fake)
    store = AutomationStore(tmp_path / "a.json")
    a = store.save({"kind":"browser_recipe","enabled":False,"schedule":{"mode":"manual"},"config":{"recipe_id":"simple"}})
    result = await AutomationRunner(store,tmp_path).run(a["id"])
    assert result["status"] == "browser_unavailable"
    assert "Przeglądarka nie jest połączona" in result["summary"]


@run_async
async def test_agent_prompt_saves_session_and_session_id(tmp_path, monkeypatch):
    fake = types.ModuleType("app.nemo_session")
    class ChatEvent:
        def __init__(self, type, data=None): self.type,self.data=type,data or {}
    fake.ChatEvent = ChatEvent
    monkeypatch.setitem(sys.modules, "app.nemo_session", fake)
    class Session:
        messages=[]
        def save(self, touch=True): self.saved=True
        async def chat(self, prompt, emit, cancel_event=None):
            self.messages=[SimpleNamespace(content="Wynik bez sekretów")]
            emit(ChatEvent("message", {"content":"Wynik bez sekretów"}))
    class Server:
        CHAT_LOCKS={}
        def get_or_create_session(self, sid, mode): return ("session123", Session())
    store=AutomationStore(tmp_path/"a.json")
    a=store.save({"kind":"agent_prompt","enabled":False,"schedule":{"mode":"manual"},"config":{"prompt":"Raport"}})
    result=await AutomationRunner(store,tmp_path,Server()).run(a["id"])
    assert result["session_id"]=="session123"
    assert "Wynik" in result["summary"]


@run_async
async def test_double_run_is_rejected(tmp_path, monkeypatch):
    fake = types.ModuleType("app.nemo_session")
    class ChatEvent:
        def __init__(self, type, data=None): self.data=data or {}
    fake.ChatEvent=ChatEvent
    monkeypatch.setitem(sys.modules,"app.nemo_session",fake)
    gate=asyncio.Event()
    class Session:
        messages=[]
        def save(self,touch=True): pass
        async def chat(self,prompt,emit,cancel_event=None):
            await gate.wait()
    class Server:
        CHAT_LOCKS={}
        def get_or_create_session(self,sid,mode): return ("s",Session())
    store=AutomationStore(tmp_path/"a.json")
    a=store.save({"kind":"agent_prompt","enabled":False,"schedule":{"mode":"manual"},"config":{"prompt":"go"}})
    runner=AutomationRunner(store,tmp_path,Server())
    task=asyncio.create_task(runner.run(a["id"]))
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError,match="automation_already_running"):
        await runner.run(a["id"])
    gate.set()
    await task


def test_history_is_scrubbed_and_capped(tmp_path):
    store=AutomationStore(tmp_path/"a.json")
    a=make(store)
    for i in range(35):
        store.add_history({"run_id":str(i),"automation_id":a["id"],"summary":"sk-abcdefghijklmnop"})
    rows=store.history(a["id"])
    assert len(rows)==30
    assert "sk-" not in rows[-1]["summary"]


@run_async
async def test_scheduler_skips_misfires_and_marks_orphaned_runs_stopped(tmp_path):
    from app.automations import AutomationScheduler
    store = AutomationStore(tmp_path / "a.json")
    item = store.save({"kind":"web_monitor","enabled":True,"schedule":{"mode":"interval","interval_minutes":10},
                       "config":{"url":"https://example.org"}})
    data = json.loads((tmp_path / "a.json").read_text())
    data["automations"][0]["last_status"] = "running"
    data["automations"][0]["next_run_at"] = "2020-01-01T00:00:00+00:00"
    (tmp_path / "a.json").write_text(json.dumps(data))
    runner = AutomationRunner(store, tmp_path)
    scheduler = AutomationScheduler(store, runner)
    await scheduler.start()
    current = store.get(item["id"])
    assert current["last_status"] == "stopped"
    from datetime import datetime
    assert datetime.fromisoformat(current["next_run_at"]) > datetime.now().astimezone()
    await scheduler.stop()


@run_async
async def test_all_automation_routes_require_lan_pin(tmp_path, monkeypatch):
    import httpx
    import app.server as server
    old_data = server.settings_store.data
    monkeypatch.setattr(server.settings_store, "data", {"app_network":{"pin_hash":"configured"}})
    monkeypatch.setattr(server, "_pin_cookie_value", lambda: "expected-cookie")
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    app = server.create_app()
    transport = httpx.ASGITransport(app=app, client=("192.168.50.20", 44000))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
        calls = [
            ("GET","/api/automations",None),
            ("GET","/api/automations/nope",None),
            ("POST","/api/automations",{}),
            ("PUT","/api/automations/nope",{}),
            ("POST","/api/automations/nope/toggle",{}),
            ("POST","/api/automations/nope/run",{}),
            ("POST","/api/automations/nope/stop",{}),
            ("POST","/api/automations/nope/ack",{}),
            ("POST","/api/automations/ack-all",{}),
            ("DELETE","/api/automations/nope",None),
        ]
        for method, path, body in calls:
            response = await client.request(method, path, json=body)
            assert response.status_code == 401, (method, path, response.status_code)
    monkeypatch.setattr(server.settings_store, "data", old_data)
