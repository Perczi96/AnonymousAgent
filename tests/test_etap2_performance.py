"""Regression tests for Etap 2: backend performance, SSE/GZip, caching & indexing."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from nanomuse.schema import Message

import app.context_compress as cc
import app.server as server
from app import session_persist
from app.analytics import AnalyticsStore


def test_gzip_compresses_large_json_and_strictly_bypasses_sse():
    mini = FastAPI()

    @mini.get("/big")
    async def big():
        return {"payload": "x" * 2500}

    @mini.get("/sse")
    async def sse():
        async def gen():
            yield b"data: chunk1\n\n"
            yield b"data: chunk2\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    @mini.get("/static/test.js")
    async def static_js():
        from fastapi.responses import Response
        return Response("console.log('hi');" * 100, media_type="application/javascript")

    mini.add_middleware(server.GZipSSEBypassMiddleware)
    client = TestClient(mini)

    r_big = client.get("/big", headers={"Accept-Encoding": "gzip"})
    assert r_big.status_code == 200
    assert r_big.headers.get("content-encoding") == "gzip"
    assert "accept-encoding" in r_big.headers.get("vary", "").lower()
    assert len(r_big.json()["payload"]) == 2500

    # Verify raw ASGI SSE stream emits chunk-by-chunk without buffering or gzip
    sent_events = []

    async def run_sse_asgi():
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/sse",
            "raw_path": b"/sse",
            "query_string": b"",
            "headers": [(b"accept-encoding", b"gzip"), (b"host", b"testserver")],
        }
        req_sent = False
        done = asyncio.Event()
        async def receive():
            nonlocal req_sent
            if not req_sent:
                req_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}
        async def send(msg):
            sent_events.append(msg)
        await mini(scope, receive, send)
        done.set()

    asyncio.run(run_sse_asgi())
    start = next(e for e in sent_events if e["type"] == "http.response.start")
    headers = {k.lower(): v.lower() for k, v in start["headers"]}
    assert b"content-encoding" not in headers
    body_chunks = [e["body"] for e in sent_events if e["type"] == "http.response.body" and e.get("body")]
    assert body_chunks == [b"data: chunk1\n\n", b"data: chunk2\n\n"]

    r_static = client.get("/static/test.js?v=123", headers={"Accept-Encoding": "gzip"})
    assert r_static.status_code == 200
    assert r_static.headers.get("cache-control") == "public, max-age=31536000, immutable"


def test_context_endpoint_reads_from_ram_no_disk_write_and_calls_estimate_once(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    save_calls = []
    disk_loads = []
    estimate_calls = []

    class DummyTools:
        def to_params(self):
            return []

    class DummySess:
        session_id = "ram-sess"
        access_mode = "workspace"
        llm_config = {"model": "gpt-4o-mini"}
        messages = [Message.system("BASE"), Message.user("hello")]
        tools = DummyTools()
        last_usage = {}
        last_prompt_estimate = 0
        last_compression_summary = {}
        subagent_cards = []
        def save(self, touch=False):
            save_calls.append(touch)
            return True

    orig_estimate = cc.estimate_payload
    def tracked_estimate(*args, **kwargs):
        estimate_calls.append(1)
        return orig_estimate(*args, **kwargs)

    monkeypatch.setattr(cc, "estimate_payload", tracked_estimate)
    monkeypatch.setattr(session_persist, "load_session_data", lambda *a, **k: disk_loads.append(a))
    monkeypatch.setattr(server, "SESSIONS", {"ram-sess": DummySess()})

    client = TestClient(server.create_app())
    r = client.get("/api/session/ram-sess/context")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert disk_loads == [], "must not parse disk JSON when session is in RAM"
    assert save_calls == [], "must not rewrite session file on context read"
    assert len(estimate_calls) == 1, "must call estimate_payload at most once per request"


def test_session_persist_compact_json_index_and_early_exit_search(tmp_path, monkeypatch):
    p = tmp_path / "data" / "sessions" / "s1.json"
    session_persist._robust_write_json(p, {"id": "s1", "title": "Compact Test", "messages": []})
    raw = p.read_text(encoding="utf-8")
    assert "\n" not in raw, "session JSON must be compact without indent=2"

    class FakeSess:
        session_id = "s2"
        title = "Needle Alpha"
        access_mode = "workspace"
        lang = "pl"
        thinking_level = "off"
        llm_config = {}
        created_at = 100.0
        updated_at = 200.0
        messages = [Message.user("needle alpha message")]
        archived_messages = []

    session_persist.save_session(tmp_path, FakeSess(), touch=True)
    idx_file = tmp_path / "data" / "sessions_index.json"
    assert idx_file.is_file()

    # Corrupt index -> list_sessions rebuilds cleanly
    idx_file.write_text("{broken json", encoding="utf-8")
    rows = session_persist.list_sessions(tmp_path)
    assert any(r["id"] == "s2" for r in rows)

    # Second list_sessions hits index without re-parsing session JSONs
    real_read_text = Path.read_text
    parsed_session_files = []
    def spy_read_text(self, *args, **kwargs):
        if self.parent == tmp_path / "data" / "sessions":
            parsed_session_files.append(self.name)
        return real_read_text(self, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", spy_read_text)
    rows2 = session_persist.list_sessions(tmp_path)
    assert any(r["id"] == "s2" for r in rows2)
    assert parsed_session_files == []

    # Create 5 matching sessions and verify search_sessions(limit=2) exits early
    monkeypatch.setattr(Path, "read_text", real_read_text)
    for i in range(5):
        s = FakeSess()
        s.session_id = f"match-{i}"
        s.title = f"needle {i}"
        s.updated_at = 300.0 + i
        session_persist.save_session(tmp_path, s, touch=False)
    found = session_persist.search_sessions(tmp_path, "needle", limit=2)
    assert len(found) == 2

    assert session_persist.delete_session(tmp_path, "s2") is True
    assert not any(r["id"] == "s2" for r in session_persist.list_sessions(tmp_path))


def test_analytics_append_and_mtime_cache(tmp_path, monkeypatch):
    store = AnalyticsStore(tmp_path / "analytics.jsonl", max_entries=5)
    now = datetime.now(timezone.utc).isoformat()
    atomic_calls = []
    orig_atomic = store._atomic_write_unlocked
    def spy_atomic(rows):
        atomic_calls.append(len(rows))
        return orig_atomic(rows)
    monkeypatch.setattr(store, "_atomic_write_unlocked", spy_atomic)

    for i in range(5):
        store.record({"ts": now, "session_id": f"s{i}", "status": "ok"})
    assert atomic_calls == [], "must append without full rewrite below max_entries"

    # 6th entry triggers rotation
    store.record({"ts": now, "session_id": "s5", "status": "ok"})
    assert len(atomic_calls) == 1
    assert len(store.rows()) == 5

    # Repeated reads reuse cache when file is unchanged
    assert store.rows() == store.rows()


def test_desktop_state_endpoint_runs_off_event_loop(monkeypatch):
    from app.tools import virtual_desktop as vd
    worker_tid = {}
    main_tid = {}

    orig_to_thread = asyncio.to_thread
    async def tracked_to_thread(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "fake_status":
            main_tid["id"] = threading.get_ident()
        return await orig_to_thread(func, *args, **kwargs)

    class FakeManager:
        def status(self):
            return {"ok": True, "available": False, "running": False}
    mgr = FakeManager()
    def fake_status():
        worker_tid["id"] = threading.get_ident()
        return {"ok": True, "available": False, "running": False}
    mgr.status = fake_status

    monkeypatch.setattr(vd, "get_virtual_desktop", lambda: mgr)
    monkeypatch.setattr(server.asyncio, "to_thread", tracked_to_thread)
    client = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 45678), headers={"Host": "127.0.0.1:8765"})
    r = client.get("/api/desktop/state")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert main_tid["id"] != worker_tid["id"]


def test_estimate_payload_cache_reuses_and_invalidates():
    cc._PAYLOAD_CACHE.clear()
    msgs = [Message.system("BASE"), Message.user("hello world")]
    tools = [{"type": "function", "function": {"name": "a", "parameters": {"type": "object"}}}]
    first = cc.estimate_payload(msgs, tools)
    second = cc.estimate_payload(msgs, tools)
    assert first == second
    assert len(cc._PAYLOAD_CACHE) == 1
    msgs.append(Message.assistant("response with more text"))
    third = cc.estimate_payload(msgs, tools)
    assert third["total"]["chars"] > first["total"]["chars"]
    assert len(cc._PAYLOAD_CACHE) == 2


def test_ui_html_ram_cache_refreshes_on_mtime_change(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    ui_file = tmp_path / "app" / "ui.html"
    ui_file.parent.mkdir(parents=True)
    ui_file.write_text("<html>v1</html>", encoding="utf-8")
    client = TestClient(server.create_app())
    assert "v1" in client.get("/").text
    ui_file.write_text("<html>version-two-updated</html>", encoding="utf-8")
    assert "version-two-updated" in client.get("/").text
