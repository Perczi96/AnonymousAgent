from __future__ import annotations

import asyncio
import io
import json
import socket
import sys
import types
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from nanomuse.schema import Message, ToolResult
from nanomuse.tools import Files


def _png_bytes():
    buf = io.BytesIO()
    Image.new("RGBA", (7, 5), (220, 40, 20, 128)).save(buf, format="PNG")
    return buf.getvalue()


def test_png_upload_keeps_original_workspace_file_and_separate_vision_preview(tmp_path):
    from app.attachments import prepare_upload, ensure_attachment_workspace_copy
    raw = _png_bytes()
    attachment = prepare_upload(tmp_path, "session-a", "IMG_1461.PNG", raw, "image/png")
    workspace = tmp_path / "workspace" / "sessions" / "session-a"
    original = workspace / "uploads" / "IMG_1461.PNG"
    assert attachment["mime"] == "image/png"
    assert attachment["workspace_rel_path"] == "uploads/IMG_1461.PNG"
    assert Path(attachment["path"]) == original
    assert original.read_bytes() == raw
    assert Path(attachment["preview_path"]).is_file()
    assert Path(attachment["preview_path"]).suffix == ".jpg"
    assert attachment["vision_path"] == attachment["preview_path"]

    files = Files(workspace=workspace)
    resolved = files._resolve(attachment["workspace_rel_path"], must_exist=True)
    assert resolved.read_bytes() == raw
    write_result = asyncio.run(files.execute(action="write", path="style.css", content="body { color: teal; }"))
    assert write_result.ok and (workspace / "style.css").read_text(encoding="utf-8") == "body { color: teal; }"
    read_result = asyncio.run(files.execute(action="read", path="style.css"))
    assert read_result.ok and "color: teal" in read_result.output
    copied = workspace / "logo-copy.PNG"
    copied.write_bytes(resolved.read_bytes())
    assert copied.read_bytes() == raw

    outside = tmp_path / "private.txt"
    outside.write_text("private", encoding="utf-8")
    blocked = asyncio.run(files.execute(action="read", path="../private.txt"))
    assert not blocked.ok
    assert "outside" in (blocked.error or blocked.output or "").lower() or "workspace" in (blocked.error or blocked.output or "").lower()

    duplicate = prepare_upload(tmp_path, "session-a", "IMG_1461.PNG", raw, "image/png")
    assert duplicate["name"] == "IMG_1461 (2).PNG"
    assert Path(duplicate["path"]).read_bytes() == raw


def test_legacy_upload_is_copied_into_new_session_workspace_without_losing_preview(tmp_path):
    from app.attachments import ensure_attachment_workspace_copy
    old_preview = tmp_path / "data" / "uploads" / "parent" / "old.jpg"
    old_preview.parent.mkdir(parents=True)
    old_preview.write_bytes(b"legacy-image")
    workspace = tmp_path / "workspace" / "sessions" / "child"
    workspace.mkdir(parents=True)
    attachment = {"name": "old-logo.png", "kind": "image", "path": str(old_preview), "owner_session_id": "child"}
    rel = ensure_attachment_workspace_copy(tmp_path, "child", workspace, attachment)
    assert rel == "uploads/old-logo.png"
    assert (workspace / rel).read_bytes() == b"legacy-image"
    assert attachment["path"] == str((workspace / rel).resolve())
    assert attachment["preview_path"] == str(old_preview.resolve())


def test_web_search_normalizes_polish_region_and_uses_a_supported_ddgs_backend(monkeypatch):
    from app.tools.nemo_tools import NemoWebSearch
    calls = []
    class FakeDDGS:
        def __init__(self, timeout=None): self.timeout = timeout
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def text(self, query, **kwargs):
            calls.append({"query": query, **kwargs})
            assert kwargs["backend"] == "yahoo"
            return [{"title": "Cennik sprzątania w Polsce", "href": "https://example.test/cennik", "body": "Ceny usług sprzątania w Polsce."}]
    ddgs_mod = types.ModuleType("ddgs"); ddgs_mod.DDGS = FakeDDGS
    engines_mod = types.ModuleType("ddgs.engines")
    engines_mod.ENGINES = {"text": {"duckduckgo": object(), "brave": object(), "mojeek": object(), "startpage": object(), "yahoo": object(), "wikipedia": object()}}
    monkeypatch.setitem(sys.modules, "ddgs", ddgs_mod)
    monkeypatch.setitem(sys.modules, "ddgs.engines", engines_mod)
    result = asyncio.run(NemoWebSearch().execute(query="ceny sprzątania w Polsce", region="wt-wt", max_results=3))
    assert result.ok
    assert [c["backend"] for c in calls] == ["yahoo"]
    assert all(c["region"] == "pl-pl" for c in calls)
    assert all("wikipedia" not in c["backend"].lower() and c["backend"] != "auto" for c in calls)
    assert "Backend: DDGS / yahoo" in result.output
    assert NemoWebSearch._region_for_query("best laptop", "wt-wt") == "us-en"
    assert NemoWebSearch._region_for_query("cennik WUKO", "pl") == "pl-pl"


def test_clipboard_is_not_advertised_without_a_complete_backend_and_dependency_is_non_retryable(monkeypatch):
    from app.nemo_session import clipboard_backend_available
    from app.self_healing import record_tool_error, is_loop_detected, should_allow_retry, build_healing_feedback

    assert not clipboard_backend_available(lambda _name: None)
    assert clipboard_backend_available(lambda name: "/usr/bin/xclip" if name == "xclip" else None)
    assert clipboard_backend_available(lambda name: "/usr/bin/wl" if name in ("wl-copy", "wl-paste") else None)
    assert not clipboard_backend_available(lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None)

    session = SimpleNamespace()
    args = {"action": "read"}
    info = record_tool_error(session, "clipboard", args, "Brak wl-copy/xclip/xsel.")
    assert info.error_type == "missing_dependency"
    assert is_loop_detected(session, "clipboard", args)
    allowed, reason = should_allow_retry(session, "clipboard", args)
    assert not allowed and "Nie ponawiaj" in reason
    feedback = build_healing_feedback(info)
    assert "BŁĄD TRWAŁY" in feedback and "Nie ponawiaj" in feedback
    different_args = {"action": "write", "text": "still unavailable"}
    assert is_loop_detected(session, "clipboard", different_args)
    allowed, reason = should_allow_retry(session, "clipboard", different_args)
    assert not allowed and "Nie ponawiaj" in reason


def test_clean_final_closes_active_plan_and_schema_stays_stable():
    from app.nemo_session import auto_complete_plan_on_clean_final, NemoSession, build_nemo_system_prompt
    from app.plan import PlanUpdateTool

    plan = [{"id": "1", "text": "Utwórz pliki", "status": "pending"}]
    assert auto_complete_plan_on_clean_final(plan, "Gotowe.") is False
    assert plan[0]["status"] == "pending"

    session = object.__new__(NemoSession)
    session.system_prompt_enabled = True
    session.custom_prompt = ""
    session.access_mode = "workspace"
    session.lang = "pl"
    session.workspace = tmp_path = Path("/tmp/nemo-kv-cache-test")
    session.root = Path("/tmp/nemo-kv-cache-root")
    prompt = build_nemo_system_prompt("", "workspace", "pl", tmp_path, session.root) + (
        "\n\nHIERARCHIA INSTRUKCJI (od najwyższego priorytetu): "
        "1. Zasady systemowe i ochrona danych > 2. Bieżąca instrukcja użytkownika > "
        "3. Aktywny Skill > 4. Zatwierdzone zasady (Wnioski i zasady)."
    )
    session.messages = [Message.system(prompt)]
    first = session.messages[0]
    session._ensure_system_prompt()
    assert session.messages[0] is first
    assert session.messages[0].content.encode("utf-8") == prompt.encode("utf-8")

    current = [{"id": "1", "text": "A", "status": "pending"}, {"id": "2", "text": "B", "status": "pending"}]
    tool = PlanUpdateTool(on_update=lambda _title, steps: current.__setitem__(slice(None), steps), get_plan=lambda: current)
    before = json.dumps(tool.parameters, sort_keys=True, ensure_ascii=False)
    result = asyncio.run(tool.execute(updates=[{"step_index": 1, "status": "completed"}], done_steps=[2]))
    assert result.ok and [x["status"] for x in current] == ["done", "done"]
    assert json.dumps(tool.parameters, sort_keys=True, ensure_ascii=False) == before


def test_openai_parallel_flag_and_two_searches_execute_concurrently():
    from app.nemo_session import _enable_parallel_tool_calls, execute_parallel_web_searches

    class Completions:
        async def create(self, **kwargs):
            return kwargs
    completions = Completions()
    llm = SimpleNamespace(client=SimpleNamespace(chat=SimpleNamespace(completions=completions)))
    _enable_parallel_tool_calls(llm)
    sent = asyncio.run(completions.create(tools=[{"type": "function"}]))
    assert sent["parallel_tool_calls"] is True

    calls = [
        SimpleNamespace(name="web_search", arguments={"query": "a"}),
        SimpleNamespace(name="web_search", arguments={"query": "b"}),
        SimpleNamespace(name="web_fetch", arguments={"url": "https://example.test/a"}),
        SimpleNamespace(name="web_fetch", arguments={"url": "https://example.test/b"}),
    ]
    state = {"active": 0, "max": 0}
    class Tools:
        def get(self, name):
            return name if name in {"web_search", "web_fetch"} else None
    class Sentinel:
        async def guard(self, call, tool):
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            await asyncio.sleep(0.06)
            state["active"] -= 1
            return ToolResult(output=call.arguments.get("query") or call.arguments.get("url"))
    results = asyncio.run(execute_parallel_web_searches(calls, Tools(), Sentinel()))
    assert state["max"] == 4
    assert [results[id(call)].output for call in calls] == ["a", "b", "https://example.test/a", "https://example.test/b"]


def test_raw_keepalive_bytes_do_not_reset_idle_timer():
    from app.nemo_session import _ActivityByteStream, await_stream_with_timeouts, IdleStreamTimeout

    async def run():
        activity = asyncio.Event()
        last = [asyncio.get_running_loop().time()]
        loop = asyncio.get_running_loop()
        class Raw:
            async def __aiter__(self):
                for _ in range(4):
                    await asyncio.sleep(0.07)
                    yield b": keep-alive\n\n"
            async def aclose(self):
                return None
        wrapped = _ActivityByteStream(Raw(), activity, last, loop)
        async def consume():
            count = 0
            async for _ in wrapped:
                count += 1
            return count
        task = asyncio.create_task(consume())
        try:
            await await_stream_with_timeouts(task, activity, last, total_timeout=1.0, idle_timeout=0.1, first_chunk_timeout=0.1)
        except IdleStreamTimeout:
            return True
        raise AssertionError("SSE keep-alive comments must not reset the idle deadline")
    assert asyncio.run(run())


def test_branch_copies_original_upload_into_child_workspace(tmp_path):
    from app.attachments import copy_branch_attachments
    parent = tmp_path / "workspace" / "sessions" / "parent"
    child = tmp_path / "workspace" / "sessions" / "child"
    original = parent / "uploads" / "brand.PNG"
    original.parent.mkdir(parents=True)
    child.mkdir(parents=True)
    original.write_bytes(_png_bytes())
    attachments = [{"name": "brand.PNG", "kind": "image", "path": str(original), "workspace_path": str(original), "workspace_rel_path": "uploads/brand.PNG", "owner_session_id": "child"}]
    copy_branch_attachments(tmp_path, "child", parent, child, attachments)
    copied = child / "uploads" / "brand.PNG"
    assert copied.is_file() and copied.read_bytes() == original.read_bytes()
    assert attachments[0]["path"] == str(copied.resolve())
    assert attachments[0]["workspace_rel_path"] == "uploads/brand.PNG"


def test_per_turn_tool_routing_keeps_only_relevant_schemas():
    from app.tool_routing import select_tool_params_for_turn
    names = ["terminate", "files", "shell", "python_execute", "tools_manager", "file_edit", "memory", "download_file", "document_read", "browser_navigate", "browser_click", "web_search", "web_fetch", "clipboard", "background_process", "plan_update"]
    params = [{"type": "function", "function": {"name": name, "description": "x", "parameters": {"type": "object", "properties": {}}}} for name in names]
    website = select_tool_params_for_turn(params, "Zrób research cen w Polsce i utwórz stronę HTML z CSS.")
    website_names = [x["function"]["name"] for x in website]
    assert set(website_names) == {"terminate", "files", "shell", "python_execute", "web_search"}
    fetch = select_tool_params_for_turn(params, "Research and open source pages to verify the facts.")
    assert "web_fetch" in [x["function"]["name"] for x in fetch]
    coding = select_tool_params_for_turn(params, "Napraw błąd w Pythonie.")
    assert set(x["function"]["name"] for x in coding) == {"terminate", "files", "shell", "python_execute", "file_edit"}
    browser = select_tool_params_for_turn(params, "Otwórz przeglądarkę, zaloguj się i wypełnij formularz.")
    assert "browser_navigate" in [x["function"]["name"] for x in browser]
    planned = select_tool_params_for_turn(params, "Zaplanuj zadanie i aktualizuj plan.")
    assert "plan_update" in [x["function"]["name"] for x in planned]
    document = select_tool_params_for_turn(params, "Przeczytaj załącznik.", [{"name": "brief.pdf", "mime": "application/pdf", "kind": "document"}])
    assert "document_read" in [x["function"]["name"] for x in document]
    clipboard = select_tool_params_for_turn(params, "Skopiuj wynik do schowka.")
    assert "clipboard" in [x["function"]["name"] for x in clipboard]
    negated = select_tool_params_for_turn(params, "Zrób research i dwa web_search. Nie używaj web_fetch, browser, clipboard ani plan_update.")
    negated_names = [x["function"]["name"] for x in negated]
    assert "web_search" in negated_names
    assert not ({"web_fetch", "browser_navigate", "clipboard", "plan_update"} & set(negated_names))


def test_nemotron_35_reasoning_effort_is_sent_to_nvidia_api():
    from app.reasoning_config import model_family, resolve_thinking, capabilities
    model = "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert model_family(model, "nvidia") == "nvidia_nemotron_35_super_vl"
    assert resolve_thinking("high", model, "nvidia", 5000) == {"reasoning_effort": "high"}
    assert resolve_thinking("low", model, "nvidia", 5000) == {"reasoning_effort": "low"}
    assert resolve_thinking("off", model, "nvidia", 5000) == {"reasoning_effort": "none"}
    assert capabilities("nvidia", model)["supports"] is True


def test_new_session_thinking_setting_loads_session_before_update(monkeypatch):
    from types import SimpleNamespace
    from app import server
    class FakeSession:
        thinking_level = "high"
        access_mode = "workspace"
        def update_settings(self, settings, thinking_level=None, access_mode=None, touch=False):
            if thinking_level is not None: self.thinking_level = thinking_level
            if access_mode is not None: self.access_mode = access_mode
    fake = FakeSession()
    calls = []
    monkeypatch.setattr(server, "settings_store", SimpleNamespace(data={}))
    monkeypatch.setattr(server, "get_or_create_session", lambda sid, access_mode=None: (calls.append((sid, access_mode)) or sid, fake))
    assert server.set_session_thinking_level("temporary-session", "low") == "low"
    assert calls[-1] == ("temporary-session", None)
    assert fake.thinking_level == "low"


def test_global_settings_refresh_preserves_session_thinking_level(monkeypatch):
    from app.nemo_session import NemoSession
    sess = object.__new__(NemoSession)
    sess.thinking_level = "low"
    sess.access_mode = "workspace"
    sess.lang = "pl"
    sess.user_msg_count = 0
    sess.title = "Nowa sesja"
    sess.custom_prompt = ""
    sess.system_prompt_enabled = False
    sess.reinject_every = 5
    sess.exact_mode = False
    sess._ensure_system_prompt = lambda: None
    sess.save = lambda touch=False: True
    sess.update_settings({"default_thinking_level": "high", "ui_language": "pl", "system_prompt_enabled": False}, touch=False)
    assert sess.thinking_level == "low"


def test_disabled_custom_prompt_keeps_minimal_agent_instructions_for_new_sessions():
    from types import SimpleNamespace
    from pathlib import Path
    from nanomuse.schema import Role
    from app.nemo_session import NemoSession, MINIMAL_AGENT_SYSTEM_PROMPT
    fresh = object.__new__(NemoSession)
    fresh.system_prompt_enabled = False
    fresh.custom_prompt = "CUSTOM_PROMPT_MUST_NOT_APPEAR"
    fresh.messages = []
    fresh._ensure_system_prompt()
    assert len(fresh.messages) == 1 and fresh.messages[0].role == Role.SYSTEM
    assert "action=write" in fresh.messages[0].content
    assert "use the files tool only" in fresh.messages[0].content
    assert "Never mark a plan step done" in fresh.messages[0].content
    assert "CUSTOM_PROMPT_MUST_NOT_APPEAR" not in fresh.messages[0].content
    stable = fresh.messages[0].content
    fresh._ensure_system_prompt()
    assert fresh.messages[0].content == stable == MINIMAL_AGENT_SYSTEM_PROMPT
    legacy = object.__new__(NemoSession)
    legacy.system_prompt_enabled = False
    existing = SimpleNamespace(role=Role.USER, content="existing history")
    legacy.messages = [existing]
    legacy._ensure_system_prompt()
    assert legacy.messages[0].role == Role.SYSTEM
    assert legacy.messages[0].content == MINIMAL_AGENT_SYSTEM_PROMPT
    assert legacy.messages[1] is existing



def test_idle_stream_ignores_keepalive_and_counts_fragmented_tool_call_arguments():
    import time
    from app.nemo_session import _ActivityByteStream

    async def run():
        loop = asyncio.get_running_loop()
        activity = asyncio.Event()
        original = time.monotonic() - 10
        last = [original]
        keepalive = b": keep-alive\n\n"
        role_only = b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
        large_args = b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"' + (b'x' * 70000) + b'"}}]}}]}\n\n'
        split = len(large_args) // 2

        async def chunks():
            for item in (keepalive, role_only, large_args[:split], large_args[split:], b'data: [DONE]\n\n'):
                yield item

        wrapped = _ActivityByteStream(chunks(), activity, last, loop)
        seen = []
        async for _ in wrapped:
            seen.append(last[0])
        assert seen[0] == original
        assert seen[1] == original
        assert seen[2] > original  # first partial tool_call argument fragment refreshes activity
        assert seen[3] >= seen[2]
        assert seen[4] == seen[3]

    asyncio.run(run())


def test_parsed_stream_ignores_empty_chunks_but_counts_reasoning_and_tool_call_deltas():
    import time
    from types import SimpleNamespace
    from app.nemo_session import _ActivityStream

    async def run():
        loop = asyncio.get_running_loop()
        activity = asyncio.Event()
        original = time.monotonic() - 10
        last = [original]
        empty = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=None))])
        reasoning = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content="thinking"))])
        tool_call = SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None, reasoning_content=None, tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments='{"action":"write"}'))]))])

        async def chunks():
            for item in (empty, reasoning, tool_call):
                yield item

        wrapped = _ActivityStream(chunks(), activity, last, loop)
        seen = []
        async for _ in wrapped:
            seen.append(last[0])
        assert seen[0] == original
        assert seen[1] > original
        assert seen[2] >= seen[1]

    asyncio.run(run())


def test_kv_tool_schema_prefix_is_byte_stable_across_different_turn_intents():
    from app.nemo_session import NemoSession
    from app.tool_routing import select_tool_params_for_turn

    schemas = [
        {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": {}}}}
        for name, description in (("files", "Workspace files"), ("web_search", "Search the web"), ("plan_update", "Update the active plan"), ("browser_click", "Click browser controls"))
    ]

    class FakeTools:
        def to_params(self):
            return list(reversed(schemas))

    session = object.__new__(NemoSession)
    session.tools = FakeTools()
    session.messages = [Message.system("stable base system prompt")]
    first = session._get_kv_tool_params()
    first_bytes = json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    prefix_bytes = session._get_kv_prefix_bytes()
    assert [x["function"]["name"] for x in first] == ["browser_click", "files", "plan_update", "web_search"]
    for user_text, plan_active in (("cześć", False), ("wyszukaj ceny", False), ("najpierw plan", True), ("kliknij przycisk", False)):
        # Per-turn intent no longer selects a different API schema list.
        select_tool_params_for_turn(schemas, user_text, plan_active=plan_active)
        current = session._get_kv_tool_params()
        assert current is first
        assert json.dumps(current, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8") == first_bytes
        assert session._get_kv_prefix_bytes() == prefix_bytes

    schemas.append({"type": "function", "function": {"name": "mcp__test__ping", "description": "MCP ping", "parameters": {"type": "object", "properties": {}}}})
    refreshed = session._get_kv_tool_params()
    assert refreshed is not first
    assert "mcp__test__ping" in [x["function"]["name"] for x in refreshed]
    assert session._get_kv_prefix_bytes() != prefix_bytes



def test_web_search_simplifies_verbose_polish_query_before_giving_up(monkeypatch):
    from app.tools.nemo_tools import NemoWebSearch
    calls = []

    class FakeDDGS:
        def __init__(self, timeout=None): pass
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def text(self, query, **kwargs):
            calls.append((query, kwargs.get("region"), kwargs.get("backend")))
            if query == "WUKO cennik Polska" and kwargs.get("backend") == "yahoo":
                return [{"title": "Cennik WUKO", "href": "https://example.test/wuko", "body": "Ceny orientacyjne."}]
            raise socket.gaierror("simulated DNS/no-results")

    ddgs_mod = types.ModuleType("ddgs")
    ddgs_mod.DDGS = FakeDDGS
    engines_mod = types.ModuleType("ddgs.engines")
    engines_mod.ENGINES = {"text": {"duckduckgo": object(), "brave": object(), "mojeek": object(), "startpage": object(), "yahoo": object(), "wikipedia": object()}}
    monkeypatch.setitem(sys.modules, "ddgs", ddgs_mod)
    monkeypatch.setitem(sys.modules, "ddgs.engines", engines_mod)
    query = "czyszczenie kanalizacji WUKO cena za metr bieżący Polska 2024 2025"
    result = asyncio.run(NemoWebSearch().execute(query=query, region="pl", max_results=5))
    assert result.ok
    assert any(q == "WUKO cennik Polska" and region == "pl-pl" and backend == "yahoo" for q, region, backend in calls)
    assert "[Query fallback: WUKO cennik Polska]" in result.output
    assert "wikipedia.org" not in result.output.lower()



def test_first_chunk_grace_is_longer_than_between_chunk_idle_timeout():
    from app.nemo_session import await_stream_with_timeouts, IdleStreamTimeout

    async def run_first_chunk():
        activity = asyncio.Event()
        started = asyncio.get_running_loop().time()
        last = [started]
        async def task_body():
            await asyncio.sleep(0.12)
            return "first response"
        task = asyncio.create_task(task_body())
        result = await await_stream_with_timeouts(task, activity, last, total_timeout=0.5, idle_timeout=0.05, started=started, first_chunk_timeout=0.2)
        assert result == "first response"

    async def run_between_chunks():
        activity = asyncio.Event()
        started = asyncio.get_running_loop().time()
        last = [started]
        async def task_body():
            await asyncio.sleep(0.02)
            last[0] = asyncio.get_running_loop().time()
            activity.set()
            await asyncio.sleep(0.12)
            return "late"
        task = asyncio.create_task(task_body())
        try:
            await await_stream_with_timeouts(task, activity, last, total_timeout=0.5, idle_timeout=0.05, started=started, first_chunk_timeout=0.2)
        except IdleStreamTimeout as exc:
            assert exc.idle_seconds == 0.05
            return
        raise AssertionError("inter-event idle timeout must remain short after first meaningful activity")

    asyncio.run(run_first_chunk())
    asyncio.run(run_between_chunks())



def test_web_search_all_backends_fail_without_retry_instruction(monkeypatch):
    from app.tools.nemo_tools import NemoWebSearch
    class BrokenDDGS:
        def __init__(self, timeout=None): pass
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def text(self, query, **kwargs): raise socket.gaierror("DNS unavailable")
    ddgs_mod=types.ModuleType("ddgs");ddgs_mod.DDGS=BrokenDDGS
    engines_mod=types.ModuleType("ddgs.engines")
    engines_mod.ENGINES={"text":{"duckduckgo":object(),"brave":object(),"mojeek":object(),"startpage":object(),"yahoo":object()}}
    monkeypatch.setitem(sys.modules,"ddgs",ddgs_mod);monkeypatch.setitem(sys.modules,"ddgs.engines",engines_mod)
    import httpx
    class BrokenHTTP:
        def __init__(self, *args, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): return False
        async def get(self, *args, **kwargs): raise httpx.ConnectError("network unavailable")
    monkeypatch.setattr(httpx, "AsyncClient", BrokenHTTP)
    monkeypatch.setattr(NemoWebSearch, "_settings_search_config", staticmethod(lambda: {
        "tavily_api_key": "", "brave_search_api_key": "", "searxng_url": "", "searxng_api_key": ""
    }))
    result=asyncio.run(NemoWebSearch().execute(query="cennik WUKO Polska",region="pl-pl",max_results=3))
    assert not result.ok
    message=str(getattr(result,"error",None) or getattr(result,"output",None) or "")
    assert "search_backends_unavailable" in message
    assert "Nie ponawiaj web_search" in message
    assert "web_fetch" in message
    assert "browser_open_tab" in message and "browser_read_page" in message


def test_prompt_adapter_unwraps_transport_for_raw_sse_and_parallel_tool_flag():
    from app.nemo_session import _enable_parallel_tool_calls, _instrument_raw_stream, _ActivityStream

    async def run():
        class Completions:
            async def create(self, **kwargs):
                if not kwargs.get("stream"):
                    return kwargs
                class Stream:
                    def __init__(self): self.sent=False
                    def __aiter__(self): return self
                    async def __anext__(self):
                        if self.sent: raise StopAsyncIteration
                        self.sent=True
                        delta=SimpleNamespace(content=None,reasoning_content=None,tool_calls=[SimpleNamespace(function=SimpleNamespace(arguments='{"x":1}'))])
                        return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])
                return Stream()
        api=Completions()
        inner=SimpleNamespace(client=SimpleNamespace(chat=SimpleNamespace(completions=api),_client=object()))
        adapter=SimpleNamespace(inner=inner)
        _enable_parallel_tool_calls(adapter)
        sent=await api.create(tools=[{"type":"function"}])
        assert sent["parallel_tool_calls"] is True
        event=asyncio.Event(); last=[asyncio.get_running_loop().time()]
        completions, original_create, http_client, original_send = _instrument_raw_stream(adapter,event,last,asyncio.get_running_loop())
        assert completions is api and http_client is None and original_send is None
        stream=await api.create(stream=True)
        assert isinstance(stream,_ActivityStream)
        async for _ in stream: pass
        await asyncio.sleep(0)
        assert last[0] > 0 and event.is_set()
        api.create=original_create
    asyncio.run(run())


def test_raw_sse_chunk_is_forwarded_before_event_delimiter_or_eof():
    from app.nemo_session import _ActivityByteStream

    async def run():
        first_sent=asyncio.Event(); release=asyncio.Event()
        class Raw:
            def __aiter__(self): return self
            def __init__(self): self.i=0
            async def __anext__(self):
                if self.i==0:
                    self.i+=1; first_sent.set()
                    return b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"{\"x\":"}}]}}]}'
                if self.i==1:
                    await release.wait(); self.i+=1
                    return b'\n\n'
                raise StopAsyncIteration
            async def aclose(self): pass
        loop=asyncio.get_running_loop(); activity=asyncio.Event(); last=[loop.time()]
        wrapped=_ActivityByteStream(Raw(),activity,last,loop)
        iterator=wrapped.__aiter__()
        first=await asyncio.wait_for(iterator.__anext__(),timeout=0.1)
        assert first.startswith(b'data:')
        assert not release.is_set()
        release.set()
        second=await asyncio.wait_for(iterator.__anext__(),timeout=0.1)
        assert second==b'\n\n'
    asyncio.run(run())


def test_thinking_off_uses_provider_disable_flag_and_suppresses_reasoning_history():
    from app.nemo_session import NemoSession
    session=object.__new__(NemoSession)
    session.thinking_level="off"
    session.llm_config={"provider":"openai","model":"nvidia/nemotron-3.5-super-vl-120b-a12b","base_url":"https://example.test/v1","api_key":"placeholder","max_tokens":64,"timeout":30}
    session.app_settings={"llm":session.llm_config}
    settings=session._llm_settings()
    assert settings.extra_body == {"reasoning_effort": "none"}
    assert settings.pass_reasoning is False
    assert settings.max_retries == 0


def test_stream_wait_does_not_sleep_idle_window_after_task_finishes_just_after_activity():
    import time
    from app.nemo_session import await_stream_with_timeouts

    async def run():
        activity=asyncio.Event(); loop=asyncio.get_running_loop(); last=[loop.time()]
        async def body():
            await asyncio.sleep(0.01)
            last[0]=loop.time()
            activity.set()
            await asyncio.sleep(0.02)
            return "finished"
        task=asyncio.create_task(body())
        await asyncio.sleep(0.015)  # activity is already set, task is not yet complete
        started=time.perf_counter()
        result=await await_stream_with_timeouts(task,activity,last,total_timeout=0.6,idle_timeout=0.3,started=loop.time()-0.015)
        elapsed=time.perf_counter()-started
        assert result=="finished"
        assert elapsed < 0.15, f"lost activity wake-up caused {elapsed:.3f}s delay"
    asyncio.run(run())


def test_auto_continue_guard_completes_promised_file_write_without_fake_user_bubble(tmp_path):
    from app.nemo_session import should_auto_continue_after_tool_work, auto_continue_instruction
    from nanomuse.schema import Message, Role

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    files = Files(workspace=workspace)
    messages = [Message.user("Sprawdź ceny WUKO i utwórz stronę z logo.")]
    # Turn 1: independent web research tools have already run successfully.
    tool_results = {"web_search": "Średnia cena WUKO: 458 zł.", "web_fetch": "WUKO usuwa osady wodą pod wysokim ciśnieniem."}
    assert all(tool_results.values())
    tools_used_in_run = True

    # Turn 2: fast model only promises the next action and returns no tool call.
    promise = "Mam dane, teraz stworzę stronę internetową."
    assert should_auto_continue_after_tool_work(promise, tools_used_in_run, 0)
    messages.append(Message.assistant(promise))
    messages.append(Message.system(auto_continue_instruction("pl")))
    assert sum(1 for m in messages if m.role == Role.USER) == 1
    assert messages[-1].role == Role.SYSTEM
    assert "files" in messages[-1].content.lower()

    # Turn 3: model follows the internal nudge; the real Files tool writes the artifact.
    html = '<!doctype html><html lang="pl"><img src="uploads/logo.png" alt="Logo"><h1>WUKO</h1></html>'
    result = asyncio.run(files.execute(action="write", path="index.html", content=html))
    assert result.ok
    messages.append(Message.tool(result.for_model(), "write-1", "files"))
    readback = asyncio.run(files.execute(action="read", path="index.html"))
    assert readback.ok and "uploads/logo.png" in readback.output
    messages.append(Message.assistant("Strona została utworzona i zweryfikowana."))

    assert (workspace / "index.html").is_file()
    assert sum(1 for m in messages if m.role == Role.USER) == 1
    assert messages[-1].role == Role.ASSISTANT
    assert should_auto_continue_after_tool_work("Strona została utworzona i zweryfikowana.", True, 1) is False


def test_auto_continue_guard_has_hard_two_push_limit_and_no_infinite_loop():
    from app.nemo_session import should_auto_continue_after_tool_work
    promise = "Teraz zapiszę plik index.html."
    assert should_auto_continue_after_tool_work(promise, True, 0)
    assert should_auto_continue_after_tool_work(promise, True, 1)
    assert not should_auto_continue_after_tool_work(promise, True, 2)
    assert not should_auto_continue_after_tool_work(promise, True, 0, budget_remaining=False)


def test_auto_continue_guard_does_not_trigger_for_normal_chat_or_user_questions():
    from app.nemo_session import should_auto_continue_after_tool_work
    assert not should_auto_continue_after_tool_work("Cześć! W czym mogę pomóc?", False, 0)
    assert not should_auto_continue_after_tool_work("Mam dane. Czy chcesz wersję jasną czy ciemną?", True, 0)
    assert not should_auto_continue_after_tool_work("Podaj proszę adres firmy, żebym mógł dokończyć.", True, 0)
    assert not should_auto_continue_after_tool_work("Gotowe — pliki zostały zapisane.", True, 0)
    assert not should_auto_continue_after_tool_work("Nie stworzę pliku bez Twojej zgody.", True, 0)


def test_response_metadata_preserves_finish_reason_and_dict_shaped_usage():
    from app.nemo_session import response_usage_counts
    response = SimpleNamespace(usage={"prompt_tokens": 1234, "completion_tokens": 87, "total_tokens": 1321}, finish_reason="stop")
    assert response.finish_reason == "stop"
    assert response_usage_counts(response) == {"prompt_tokens": 1234, "completion_tokens": 87, "total_tokens": 1321}
    empty = SimpleNamespace(usage={}, finish_reason="length")
    assert response_usage_counts(empty) == {}


def test_nemo_system_prompt_has_short_no_promise_without_action_rule():
    from app.nemo_session import build_nemo_system_prompt
    prompt = build_nemo_system_prompt("", "workspace", "pl", Path("/tmp/ws"), Path("/tmp/root"))
    assert "Nigdy nie kończ odpowiedzi samą zapowiedzią kolejnego kroku" in prompt
    assert "wywołaj je od razu w tej samej turze" in prompt
    from app.nemo_session import MINIMAL_AGENT_SYSTEM_PROMPT
    assert "Never end with a promise of the next step" in MINIMAL_AGENT_SYSTEM_PROMPT
