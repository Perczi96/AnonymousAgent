import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.subagents import (
    StagingConflict, StagingError, StagingManager, SubagentSemaphore,
    SubagentRunTool, resolve_workspace_path,
)


def test_staging_diff_conflict_apply_and_cleanup(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "one.txt").write_text("alpha\nbeta\n", encoding="utf-8")
    (workspace / "two.txt").write_text("old\n", encoding="utf-8")
    manager = StagingManager(workspace, tmp_path / "staging")
    sid, copy = manager.create()
    (copy / "one.txt").write_text("alpha\nchanged\n", encoding="utf-8")
    (copy / "two.txt").write_text("new\n", encoding="utf-8")
    (copy / "three.txt").write_text("created\n", encoding="utf-8")
    # A live workspace edit during execution must not contaminate the staged diff base.
    (workspace / "one.txt").write_text("concurrent live edit\n", encoding="utf-8")
    record = manager.finalize(sid)
    assert record["status"] == "pending"
    assert record["files_changed"] == 3
    assert record["lines_added"] >= 2
    assert record["lines_removed"] >= 2
    first_diff = manager.get_diff(sid)["files"][0]["diff"]
    assert "changed" in first_diff and "beta" in first_diff
    assert "concurrent live edit" not in first_diff
    (workspace / "one.txt").write_text("external edit\n", encoding="utf-8")
    with pytest.raises(StagingConflict) as exc:
        manager.apply(sid)
    assert "one.txt" in exc.value.paths
    assert copy.exists()
    manager.discard(sid)
    assert not copy.exists()
    assert (workspace / "two.txt").read_text(encoding="utf-8") == "old\n"
    assert not (workspace / "three.txt").exists()


def test_staging_apply_writes_only_after_approval(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_text("before\n", encoding="utf-8")
    manager = StagingManager(workspace, tmp_path / "staging")
    sid, copy = manager.create()
    (copy / "a.txt").write_text("after\n", encoding="utf-8")
    manager.finalize(sid)
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "before\n"
    result = manager.apply(sid)
    assert result["status"] == "applied"
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "after\n"
    assert not copy.exists()


def test_staging_path_traversal_and_exclusions(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with pytest.raises(StagingError):
        resolve_workspace_path(workspace, "../outside.txt")
    with pytest.raises(StagingError):
        resolve_workspace_path(workspace, "data/secrets.txt")


def test_subagent_semaphore_caps_concurrency():
    async def run():
        gate = SubagentSemaphore(2)
        active = 0
        peak = 0
        async def job():
            nonlocal active, peak
            async with gate.semaphore:
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.01)
                active -= 1
        await asyncio.gather(*(job() for _ in range(8)))
        return peak
    assert asyncio.run(run()) == 2


def test_subagent_disabled_returns_clear_message():
    async def run():
        tool = SubagentRunTool(runner=None, enabled=False)
        return await tool.execute(title="test", task="do work")
    result = asyncio.run(run())
    assert "wyłączone" in result.output.lower()


def test_staging_endpoints_require_lan_pin(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    from app.subagents import STAGING_REGISTRY
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "x.txt").write_text("before\n", encoding="utf-8")
    manager = StagingManager(workspace, tmp_path / "staging")
    sid, copy = manager.create()
    (copy / "x.txt").write_text("after\n", encoding="utf-8")
    manager.finalize(sid)
    salt = "44" * 16
    digest = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {
        "lan_enabled": True, "pin_hash_algo": "pbkdf2_sha256",
        "pin_iterations": 310000, "pin_salt": salt, "pin_hash": digest,
    }})
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    STAGING_REGISTRY[sid] = manager
    client = TestClient(server.create_app())
    assert client.get(f"/api/subagents/staging/{sid}/diff").status_code == 401
    assert client.post(f"/api/subagents/staging/{sid}/apply", json={}).status_code == 401
    assert client.post(f"/api/subagents/staging/{sid}/discard", json={}).status_code == 401
    manager.discard(sid)
    STAGING_REGISTRY.pop(sid, None)


def test_subagent_settings_patch_preserves_api_credentials(monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    secret_value = "test-key-not-a-real-credential"
    original = {"llm": {"api_key": secret_value}, "provider_profiles": {
        "local": {"model": "m", "api_key": secret_value}
    }}
    monkeypatch.setattr(server.settings_store, "data", original)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    response = TestClient(server.create_app()).post("/api/settings", json={
        "subagents_enabled": False, "subagent_max_concurrency": 3,
        "subagent_max_steps": 12, "subagent_default_mode": "readonly",
        "subagent_model": "",
    })
    assert response.status_code == 200
    assert server.settings_store.data["llm"]["api_key"] == secret_value
    assert server.settings_store.data["provider_profiles"]["local"]["api_key"] == secret_value
    assert server.settings_store.data["subagents_enabled"] is False
    assert server.settings_store.data["subagent_max_concurrency"] == 3


def test_context_endpoint_returns_last_compression_summary(monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    summary = {"text":"Ustalono ścieżkę i następny krok.","before_tokens":9000,"after_tokens":1800,"compressed_at":1234.0}
    fake = SimpleNamespace(llm_config={"model":"gpt-4o-mini"}, messages=[], tools=None,
                           last_usage={}, last_prompt_estimate=0,
                           last_compression_summary=summary)
    monkeypatch.setattr(server.session_persist, "load_session_data", lambda *_a, **_kw: {"id":"context-summary-test"})
    monkeypatch.setattr(server, "get_or_create_session", lambda *_a, **_kw: ("context-summary-test", fake))
    response = TestClient(server.create_app()).get("/api/session/context-summary-test/context")
    assert response.status_code == 200
    assert response.json()["last_compression_summary"] == summary


def test_isolated_runner_returns_only_summary_and_uses_no_shell(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("safe content", encoding="utf-8")

    class FakeResponse:
        usage = {"total_tokens": 24}
        def to_message(self):
            return SimpleNamespace(content="Zwięzły wynik izolowanego zadania.", tool_calls=[])

    class FakeLLM:
        async def ask(self, messages, **kwargs):
            assert kwargs.get("tool_choice") == "auto"
            names = [x["function"]["name"] for x in kwargs["tools"]]
            assert "subagent_run" not in names
            assert "shell" not in names and "python_execute" not in names
            assert set(names) == {"files", "document_read"}
            return FakeResponse()

    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(nemo_session.NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 8, "subagent_model": ""}
    session.subagent_semaphore = SubagentSemaphore(2)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True
    result = asyncio.run(session._run_subagent("Odczyt", "Przeczytaj plik.", "readonly"))
    assert result == "Zwięzły wynik izolowanego zadania."
    assert session.subagent_cards[0]["burned_tokens"] == 24



def test_staging_runner_never_touches_live_workspace_before_apply(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "target.txt").write_text("live-original", encoding="utf-8")

    class FakeResponse:
        usage = {"total_tokens": 40}
        def __init__(self, message):
            self.message = message
        def to_message(self):
            return self.message

    class FakeLLM:
        def __init__(self):
            self.calls = 0
        async def ask(self, messages, **kwargs):
            self.calls += 1
            names = [x["function"]["name"] for x in kwargs["tools"]]
            assert "shell" not in names and "python_execute" not in names
            assert "subagent_run" not in names
            assert set(names) == {"files", "file_edit"}
            if self.calls == 1:
                call = SimpleNamespace(name="files", arguments={
                    "action":"write", "path":"target.txt", "content":"staged-change"
                }, id="fake-call", function=None)
                return FakeResponse(SimpleNamespace(content="", tool_calls=[call]))
            return FakeResponse(SimpleNamespace(content="Plik zmieniony w kopii.", tool_calls=[]))

    fake_llm = FakeLLM()
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: fake_llm)
    session = object.__new__(nemo_session.NemoSession)
    session.workspace = workspace
    session.root = tmp_path
    session.data_dir = tmp_path
    session.lang = "pl"
    session.app_settings = {"subagent_max_steps": 8, "subagent_model": ""}
    session.subagent_semaphore = SubagentSemaphore(2)
    session.staging_manager = StagingManager(workspace, tmp_path / "staging")
    session.subagent_cards = []
    session._current_emit = None
    session._llm_settings = lambda: SimpleNamespace(model="mock-model")
    session.save = lambda **_kwargs: True
    result = asyncio.run(session._run_subagent("Edycja", "Zmień plik.", "staging_files"))
    assert "Plik zmieniony" in result
    assert (workspace / "target.txt").read_text(encoding="utf-8") == "live-original"
    stage = session.subagent_cards[0]["staging"]
    assert stage["status"] == "pending"
    sid = stage["staging_id"]
    assert session.staging_manager.get_diff(sid)["files_changed"] == 1
    session.staging_manager.discard(sid)


def test_research_profile_has_web_tools_but_no_browser_tools(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    seen = {}
    class FakeResponse:
        usage = {"total_tokens": 9}
        def to_message(self):
            return SimpleNamespace(content="Research complete.", tool_calls=[])
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            seen["names"] = [x["function"]["name"] for x in kwargs["tools"]]
            return FakeResponse()
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: FakeLLM())
    session = object.__new__(nemo_session.NemoSession)
    session.workspace=workspace;session.root=tmp_path;session.data_dir=tmp_path;session.lang="pl"
    session.app_settings={"subagent_max_steps":8,"subagent_model":""};session.subagent_semaphore=SubagentSemaphore(2)
    session.staging_manager=StagingManager(workspace,tmp_path/"staging");session.subagent_cards=[];session._current_emit=None
    session._llm_settings=lambda:SimpleNamespace(model="mock-model");session.save=lambda **_kwargs:True
    result=asyncio.run(session._run_subagent("Research","Znajdź źródła.","research"))
    assert result.startswith("Research complete." + chr(10) + "[NEMO_RESEARCH_META:")
    assert '"mode":"research"' in result
    assert '"summary"' in result
    assert '"contradictions"' in result

    assert set(seen["names"]) == {"files", "document_read", "web_search", "web_fetch"}



def test_staging_http_diff_409_conflict_apply_and_discard(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    import app.server as server
    from app.subagents import STAGING_REGISTRY
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "item.txt"
    target.write_text("before\n", encoding="utf-8")
    manager = StagingManager(workspace, tmp_path / "staging")
    sid, copy = manager.create()
    (copy / "item.txt").write_text("staged\n", encoding="utf-8")
    manager.finalize(sid)
    STAGING_REGISTRY[sid] = manager
    monkeypatch.setattr(server.settings_store, "data", {"app_network":{"lan_enabled":False}})
    client = TestClient(server.create_app())
    diff = client.get(f"/api/subagents/staging/{sid}/diff")
    assert diff.status_code == 200 and diff.json()["lines_added"] == 1
    target.write_text("external\n", encoding="utf-8")
    conflict = client.post(f"/api/subagents/staging/{sid}/apply", json={})
    assert conflict.status_code == 409 and conflict.json()["conflicts"] == ["item.txt"]
    discard = client.post(f"/api/subagents/staging/{sid}/discard", json={})
    assert discard.status_code == 200 and not Path(manager.records[sid]["directory"]).exists()
    assert target.read_text(encoding="utf-8") == "external\n"

    sid2, copy2 = manager.create()
    (copy2 / "item.txt").write_text("approved\n", encoding="utf-8")
    manager.finalize(sid2)
    STAGING_REGISTRY[sid2] = manager
    applied = client.post(f"/api/subagents/staging/{sid2}/apply", json={})
    assert applied.status_code == 200
    assert target.read_text(encoding="utf-8") == "approved\n"
    assert not Path(manager.records[sid2]["directory"]).exists()
    STAGING_REGISTRY.pop(sid, None)
    STAGING_REGISTRY.pop(sid2, None)


def test_subagent_cancellation_cleans_staging(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("safe", encoding="utf-8")
    class SlowLLM:
        async def ask(self, messages, **kwargs):
            await asyncio.sleep(10)
    monkeypatch.setattr(nemo_session, "create_llm", lambda *_a, **_kw: SlowLLM())
    session = object.__new__(nemo_session.NemoSession)
    session.workspace=workspace;session.root=tmp_path;session.data_dir=tmp_path;session.lang="pl"
    session.app_settings={"subagent_max_steps":8,"subagent_model":""};session.subagent_semaphore=SubagentSemaphore(2)
    session.staging_manager=StagingManager(workspace,tmp_path/"staging");session.subagent_cards=[];session._current_emit=None
    session._llm_settings=lambda:SimpleNamespace(model="mock-model");session.save=lambda **_kwargs:True
    async def run():
        task=asyncio.create_task(session._run_subagent("Anuluj","Wykonaj pracę","staging_files"))
        await asyncio.sleep(.05)
        sid=next(iter(session.staging_manager.records))
        stage=Path(session.staging_manager.records[sid]["directory"])
        baseline=Path(session.staging_manager.records[sid]["baseline_directory"])
        task.cancel()
        try: await task
        except asyncio.CancelledError: pass
        assert not stage.exists() and not baseline.exists()
        assert session.staging_manager.records[sid]["status"]=="discarded"
    asyncio.run(run())


def test_subagent_max_step_limit_is_enforced(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace=tmp_path/"workspace";workspace.mkdir()
    class FakeResponse:
        usage={"total_tokens":5}
        def __init__(self,call):self.call=call
        def to_message(self):return SimpleNamespace(content="",tool_calls=[self.call])
    class FakeLLM:
        def __init__(self):self.calls=0
        async def ask(self,messages,**kwargs):
            self.calls+=1
            call=SimpleNamespace(name="not_available",arguments={},id="tc"+str(self.calls),function=None)
            return FakeResponse(call)
    fake=FakeLLM()
    monkeypatch.setattr(nemo_session,"create_llm",lambda *_a,**_kw:fake)
    session=object.__new__(nemo_session.NemoSession)
    session.workspace=workspace;session.root=tmp_path;session.data_dir=tmp_path;session.lang="pl"
    session.app_settings={"subagent_max_steps":3,"subagent_model":""};session.subagent_semaphore=SubagentSemaphore(2)
    session.staging_manager=StagingManager(workspace,tmp_path/"staging");session.subagent_cards=[];session._current_emit=None
    session._llm_settings=lambda:SimpleNamespace(model="mock-model");session.save=lambda **_kwargs:True
    result=asyncio.run(session._run_subagent("Limit","Sprawdź ograniczenie","readonly"))
    assert fake.calls==3
    assert "limit kroków" in result.lower()
    assert session.subagent_cards[0]["steps"]==3
    assert session.subagent_cards[0]["returned_tokens"]>0



def test_disabling_subagents_does_not_change_tool_prefix(tmp_path):
    from app.nemo_session import NemoSession
    session = NemoSession(tmp_path, {}, "r12-kv-disabled", "workspace", load_existing=False)
    params = session._get_kv_tool_params()
    prefix = session._get_kv_prefix_bytes()
    names = [x["function"]["name"] for x in params]
    assert len(names) == 36 and names.count("subagent_run") == 1
    tool = session.tools.get("subagent_run")
    tool.enabled = False
    assert "subagent_run" in [x["function"]["name"] for x in session._get_kv_tool_params()]
    assert session._get_kv_prefix_bytes() == prefix



def test_subagent_model_can_use_another_configured_provider(tmp_path, monkeypatch):
    import app.nemo_session as nemo_session
    workspace=tmp_path/"workspace";workspace.mkdir()
    captured={}
    class FakeResponse:
        usage={"total_tokens":4}
        def to_message(self):return SimpleNamespace(content="provider selected",tool_calls=[])
    class FakeLLM:
        async def ask(self,messages,**kwargs):return FakeResponse()
    def fake_create(cfg, **_kwargs):
        captured.update({"provider":cfg.provider,"model":cfg.model,"base_url":cfg.base_url,
                         "api_key":cfg.api_key,"max_tokens":cfg.max_tokens,"timeout":cfg.timeout})
        return FakeLLM()
    monkeypatch.setattr(nemo_session,"create_llm",fake_create)
    session=object.__new__(nemo_session.NemoSession)
    session.workspace=workspace;session.root=tmp_path;session.data_dir=tmp_path;session.lang="pl"
    session.app_settings={"subagent_max_steps":8,"subagent_model":"openrouter::vendor/model-x",
      "provider_profiles":{"openrouter":{"template":"openrouter","model":"vendor/model-x",
        "base_url":"https://openrouter.example/v1","api_key":"test-only-secret","max_tokens":2048,"timeout":90}}}
    session.subagent_semaphore=SubagentSemaphore(2);session.staging_manager=StagingManager(workspace,tmp_path/"staging")
    session.subagent_cards=[];session._current_emit=None
    from nanomuse.config import LLMSettings
    session._llm_settings=lambda:LLMSettings(model="main-model",provider="openai",base_url="https://main.example/v1",
        api_key="main-test-key",max_tokens=4096,temperature=.2,timeout=180)
    session.save=lambda **_kwargs:True
    result=asyncio.run(session._run_subagent("Model","Zadanie","readonly"))
    assert result=="provider selected"
    assert captured["provider"]=="openrouter" and captured["model"]=="vendor/model-x"
    assert captured["base_url"]=="https://openrouter.example/v1"
    assert captured["api_key"]=="test-only-secret"
    assert captured["max_tokens"]==2048 and captured["timeout"]==90
