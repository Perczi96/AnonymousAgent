from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.server as server
import app.nemo_session as nemo_session


def test_quick_thinking_endpoint_persists_default_active_session_and_new_session(tmp_path, monkeypatch):
    settings_path = tmp_path / "data" / "app_settings.json"
    monkeypatch.setattr(server.settings_store, "path", settings_path)
    monkeypatch.setattr(server.settings_store, "data", {
        "default_thinking_level": "high", "provider_profiles": {}, "llm": {}, "app_network": {},
    })

    saved_sessions = {}
    sessions = {}

    class FakeSession:
        def __init__(self, sid):
            self.session_id = sid
            self.access_mode = "workspace"
            self.thinking_level = server.settings_store.data["default_thinking_level"]
            self.llm_config = {}
            self.title = "Nowa sesja"
            self.created_at = 1
            self.updated_at = 1
            self.messages = []
            self.plan = []
            self.plan_first = False
            self.pending_plan = None
            self.exact_mode = False
            self.branch_meta = None
            self.interrupted = False

        def update_settings(self, app_settings, thinking_level=None, touch=False, **_):
            if thinking_level is not None:
                self.thinking_level = thinking_level
            if touch:
                self.save(touch=True)

        def save(self, touch=True):
            saved_sessions[self.session_id] = {"thinking_level": self.thinking_level, "access_mode": self.access_mode}
            return True

    def fake_get_or_create(sid, access_mode=None):
        sid = sid or "created-session"
        if sid not in sessions:
            sessions[sid] = FakeSession(sid)
        return sid, sessions[sid]

    monkeypatch.setattr(server, "get_or_create_session", fake_get_or_create)
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda _root, sid: saved_sessions.get(sid) or {"thinking_level": sessions[sid].thinking_level} if sid in sessions else None)
    monkeypatch.setattr(server, "_serialize_history_messages", lambda _sess: [])

    client = TestClient(server.create_app())
    response = client.post("/api/thinking", json={"session_id": "active-empty-session", "thinking_level": "low"})
    assert response.status_code == 200 and response.json()["ok"]
    assert server.settings_store.data["default_thinking_level"] == "low"
    assert json_file_level(settings_path) == "low"
    assert sessions["active-empty-session"].thinking_level == "low"
    assert saved_sessions["active-empty-session"]["thinking_level"] == "low"

    assert client.get("/api/settings").json()["default_thinking_level"] == "low"
    assert client.get("/api/session/active-empty-session").json()["thinking_level"] == "low"

    new_session = client.post("/api/session/new", json={})
    assert new_session.status_code == 200
    new_sid = new_session.json()["session_id"]
    assert new_session.json()["thinking_level"] == "low"
    assert sessions[new_sid].thinking_level == "low"

    # Simulate a full app reload: re-read app_settings.json and start with no RAM sessions.
    server.settings_store.load()
    sessions.clear()
    reloaded = client.post("/api/session/new", json={})
    assert reloaded.status_code == 200 and reloaded.json()["thinking_level"] == "low"
    assert client.get("/api/settings").json()["default_thinking_level"] == "low"


def json_file_level(path: Path) -> str:
    import json
    return json.loads(path.read_text(encoding="utf-8"))["default_thinking_level"]


def test_quick_thinking_ui_uses_persistent_endpoint_and_surfaces_http_errors():
    root = Path(__file__).resolve().parents[1]
    ui = (root / "app/ui.html").read_text(encoding="utf-8")
    addons = (root / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    assert "fetch('/api/thinking'" in ui
    assert "if(!r.ok||!d.ok)throw new Error" in ui
    assert "settings.default_thinking_level=previousLevel" in ui
    assert "quick.value=previousLevel" in ui
    assert "toast('Nie udało się zapisać poziomu myślenia:" in ui
    assert "changeThinking(quick.value)" in ui
    assert "addEventListener('change', ()=>changeThinking())" in ui
    assert "typeof selectedLevel==='string'" in ui
    assert "quickThinking.value=d.thinking_level" in ui
    assert "$('#thinkingQuickLevel')" in addons


def test_tool_call_stream_chunks_refresh_idle_clock_and_emit_progress():
    from app.nemo_session import _ActivityStream, _stream_payload_has_tool_call_delta

    chunk = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(tool_calls=[
        SimpleNamespace(index=0, id=None, name=None, function=SimpleNamespace(name=None, arguments='{"content":'))
    ]))])
    assert _stream_payload_has_tool_call_delta(chunk)

    class FakeStream:
        def __init__(self, values): self.values = iter(values)
        def __aiter__(self): return self
        async def __anext__(self):
            try: return next(self.values)
            except StopIteration: raise StopAsyncIteration

    async def run():
        activity = asyncio.Event()
        last_activity = [0.0]
        progress = []
        stream = _ActivityStream(FakeStream([chunk]), activity, last_activity, asyncio.get_running_loop(), lambda: progress.append(True))
        received = [x async for x in stream]
        await asyncio.sleep(0)
        assert received == [chunk]
        assert activity.is_set()
        assert last_activity[0] > 0
        assert progress == [True]

    asyncio.run(run())


def test_length_truncation_raises_only_session_output_budget_and_keeps_reasoning_level(tmp_path, monkeypatch):
    session = object.__new__(nemo_session.NemoSession)
    session.llm_config = {"max_tokens": 5000, "model": "test-model"}
    session.app_settings = {"llm": {"max_tokens": 5000}, "default_thinking_level": "high"}
    session.data_dir = tmp_path
    session.thinking_level = "low"
    session._llm_settings = lambda: object()
    session._build_fallback_llm = lambda: None
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_k: SimpleNamespace())
    monkeypatch.setattr(nemo_session, "_enable_parallel_tool_calls", lambda _llm: None)

    raised = session._increase_output_budget_after_truncation()
    assert raised == 10000
    assert session.llm_config["max_tokens"] == 10000
    assert session.app_settings["llm"]["max_tokens"] == 5000
    assert session.thinking_level == "low"


def test_files_append_is_available_for_coherent_large_file_chunks(tmp_path):
    from nanomuse.tools import Files

    files = Files(workspace=tmp_path)
    first = asyncio.run(files.execute(action="write", path="index.html", content="<main>Start"))
    second = asyncio.run(files.execute(action="append", path="index.html", content=" and finish</main>"))
    read = asyncio.run(files.execute(action="read", path="index.html"))
    assert first.ok and second.ok and read.ok
    assert "<main>Start and finish</main>" in read.output


def test_turn_metadata_records_duration_max_tokens_and_thinking_level():
    root = Path(__file__).resolve().parents[1]
    source = (root / "app/nemo_session.py").read_text(encoding="utf-8")
    assert '"max_tokens": turn_max_tokens' in source
    assert '"thinking_level": turn_thinking_level' in source
    assert '"duration_seconds": round(time.perf_counter() - turn_started_at, 3)' in source
    assert "_increase_output_budget_after_truncation()" in source
    assert "_stream_payload_has_tool_call_delta" in source
    assert "never recreate or overwrite an uploaded logo/image" in source


def test_stream_wait_emits_lightweight_progress_without_resetting_idle_deadline():
    from app.nemo_session import await_stream_with_timeouts

    async def run():
        activity = asyncio.Event()
        last = [asyncio.get_running_loop().time()]
        statuses = []
        async def slow_response():
            await asyncio.sleep(0.25)
            return "done"
        task = asyncio.create_task(slow_response())
        result = await await_stream_with_timeouts(
            task, activity, last, total_timeout=1.0, idle_timeout=0.5,
            started=last[0], progress_interval=0.1, on_wait=lambda elapsed: statuses.append(elapsed),
        )
        assert result == "done"
        assert statuses and statuses[-1] >= 0.1

    asyncio.run(run())


def test_distinct_sequential_file_writes_and_append_chunks_do_not_form_a_false_loop():
    from app.self_healing import record_tool_error, is_loop_detected
    from types import SimpleNamespace

    session = SimpleNamespace()
    calls = [
        {"action": "write", "path": "style.css", "content": "body{color:#111}"},
        {"action": "write", "path": "index.html", "content": "<main>v1</main>"},
        {"action": "append", "path": "index.html", "content": "<section>v2</section>"},
        {"action": "append", "path": "index.html", "content": "<footer>v3</footer>"},
        {"action": "write", "path": "uslugi.html", "content": "<main>services</main>"},
    ]
    for args in calls:
        assert not is_loop_detected(session, "files", args)
        record_tool_error(session, "files", args, "different transient write result")
    assert len(set(__import__("json").dumps(x, sort_keys=True) for x in calls)) == len(calls)


def test_raw_sse_tool_call_fragments_refresh_idle_clock_before_sdk_assembles_call():
    from app.nemo_session import _ActivityByteStream
    import json

    payload = json.dumps({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "<section>"}}]}}]}).encode()
    cut = max(20, len(payload) // 2)
    chunks = [b"data: " + payload[:cut], payload[cut:] + b"\n\n"]

    class RawStream:
        def __init__(self): self.values = iter(chunks)
        def __aiter__(self): return self
        async def __anext__(self):
            try:
                value = next(self.values)
                await asyncio.sleep(0.02)
                return value
            except StopIteration:
                raise StopAsyncIteration

    async def run():
        activity = asyncio.Event()
        last = [0.0]
        callbacks = []
        wrapped = _ActivityByteStream(RawStream(), activity, last, asyncio.get_running_loop(), lambda: callbacks.append(asyncio.get_running_loop().time()))
        received = [x async for x in wrapped]
        await asyncio.sleep(0)
        assert received == chunks
        assert len(callbacks) == 2
        assert callbacks[1] > callbacks[0]
        assert activity.is_set() and last[0] > 0

    asyncio.run(run())


def test_raw_stream_wrapper_uses_nanomuse_httpx2_async_byte_stream_base():
    import httpx2
    from app.nemo_session import _ActivityByteStream
    async def empty_stream():
        if False:
            yield b""
    wrapped = _ActivityByteStream(empty_stream(), asyncio.Event(), [0.0], asyncio.new_event_loop())
    assert isinstance(wrapped, httpx2.AsyncByteStream)


def test_nemo_files_write_plus_six_appends_preserves_python_and_avoids_healing_loop(tmp_path):
    import ast
    from app.tools.nemo_tools import NemoFiles
    from app.self_healing import is_loop_detected
    files=NemoFiles(workspace=tmp_path)
    class Session: pass
    session=Session()
    first="".join(f"base_{i} = {i}\n" for i in range(70)).rstrip("\n")
    result=asyncio.run(files.execute(action="write",path="long_script.py",content=first))
    assert result.ok
    for part in range(6):
        chunk="\n".join(f"chunk_{part}_{i} = {i}" for i in range(60))
        result=asyncio.run(files.execute(action="append",path="long_script.py",content=chunk))
        assert result.ok
        assert "chars" in result.output and "lines" in result.output and "file total:" in result.output
        assert not is_loop_detected(session,"files",{"action":"append","path":"long_script.py","content":chunk})
    source=(tmp_path/"long_script.py").read_text(encoding="utf-8")
    assert len(source.splitlines()) > 400
    ast.parse(source)


def test_nemo_files_append_adds_missing_boundary_newline_without_losing_indentation(tmp_path):
    from app.tools.nemo_tools import NemoFiles
    files=NemoFiles(workspace=tmp_path)
    asyncio.run(files.execute(action="write",path="x.py",content="def f():"))
    result=asyncio.run(files.execute(action="append",path="x.py",content="    return 42"))
    assert result.ok
    assert (tmp_path/"x.py").read_text(encoding="utf-8") == "def f():\n    return 42"


def test_self_healing_stale_element_and_truncated_files_are_non_retryable_and_specific():
    from app.self_healing import classify_error, record_tool_error, build_healing_feedback, is_loop_detected, should_allow_retry
    class Session: pass
    session=Session()
    kind,hint=classify_error("browser_type (BiDi): stale_element_id: element_id=4 nie istnieje")
    assert kind == "stale_element" and "browser_read_page(mode=\"ax\")" in hint
    info=record_tool_error(session,"browser_type",{"element_id":4},"stale_element_id")
    assert info.retryable is False and "nie powtarzaj" in build_healing_feedback(info).lower()
    assert is_loop_detected(session,"browser_type",{"element_id":4})
    assert is_loop_detected(session,"browser_type",{"element_id":4,"text":"different query"})
    assert not is_loop_detected(session,"browser_type",{"element_id":5})
    assert should_allow_retry(session,"browser_type",{"element_id":4,"text":"different query"})[0] is False
    assert should_allow_retry(session,"browser_type",{"element_id":5})[0]
    kind,hint=classify_error("files `content` is required")
    assert kind == "truncated_tool_call" and "files(action='append')" in hint
    file_info=record_tool_error(session,"files",{"action":"write","path":"long.py"},"`content` is required")
    assert file_info.error_type=="truncated_tool_call" and file_info.retryable is False
    assert "100–150 linii" in build_healing_feedback(file_info)
    assert is_loop_detected(session,"files",{"action":"write","path":"long.py"})
    assert not is_loop_detected(session,"files",{"action":"append","path":"long.py","content":"next chunk"})
