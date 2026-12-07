from fastapi.testclient import TestClient
import app.server as server


def test_settings_api_redacts_mcp_authorization_and_env_tokens(monkeypatch):
    monkeypatch.setattr(server.settings_store, "data", {
        "app_network": {"lan_enabled": True},
        "mcp_servers": [{"name": "test", "transport": "sse", "url": "https://example.invalid/mcp",
                         "headers": {"Authorization": "Bearer fake-secret-value"},
                         "env": {"SERVICE_TOKEN": "fake-env-secret"}}],
    })
    response = TestClient(server.create_app()).get("/api/settings")
    assert response.status_code == 200
    body = response.json()
    assert "fake-secret-value" not in response.text
    assert "fake-env-secret" not in response.text
    assert body["mcp_servers"][0]["headers"]["Authorization"] == "__NEMO_SECRET_STORED__"
    assert body["mcp_servers"][0]["env"]["SERVICE_TOKEN"] == "__NEMO_SECRET_STORED__"


def test_settings_roundtrip_restores_masked_mcp_secrets(monkeypatch):
    original = {"app_network": {}, "mcp_servers": [{"name": "test", "transport": "sse",
                "url": "https://example.invalid/mcp", "headers": {"Authorization": "Bearer original-secret"},
                "env": {"SERVICE_TOKEN": "original-env"}}]}
    monkeypatch.setattr(server.settings_store, "data", original)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    monkeypatch.setattr(server, "SESSIONS", {})
    incoming = {"app_network": {}, "mcp_servers": [{"name": "test", "transport": "sse",
                "url": "https://example.invalid/mcp", "headers": {"Authorization": "__NEMO_SECRET_STORED__"},
                "env": {"SERVICE_TOKEN": "__NEMO_SECRET_STORED__"}}]}
    response = TestClient(server.create_app()).post("/api/settings", json=incoming)
    assert response.status_code == 200 and response.json()["ok"]
    stored = server.settings_store.data["mcp_servers"][0]
    assert stored["headers"]["Authorization"] == "Bearer original-secret"
    assert stored["env"]["SERVICE_TOKEN"] == "original-env"
    assert "original-secret" not in response.text


def test_new_session_response_never_returns_raw_llm_api_key(monkeypatch):
    class DummySession:
        access_mode = "workspace"
        thinking_level = "off"
        llm_config = {"provider": "custom", "api_key": "session-secret-value"}
    monkeypatch.setattr(server, "get_or_create_session", lambda sid, access=None: (sid or "test-id", DummySession()))
    monkeypatch.setattr(server, "new_session_id", lambda: "test-id")
    response = TestClient(server.create_app()).post("/api/session/new", json={})
    assert response.status_code == 200
    assert "session-secret-value" not in response.text
    assert response.json()["llm"]["api_key"] == ""
    assert response.json()["llm"]["_api_key_set"] is True


def test_delete_session_refuses_active_run_and_preserves_session(monkeypatch):
    class ActiveTask:
        def done(self): return False
    marker = object()
    monkeypatch.setattr(server, "SESSIONS", {"active-id": marker})
    monkeypatch.setattr(server, "ACTIVE_CHATS", {"active-id": {"task": ActiveTask()}})
    monkeypatch.setattr(server, "CHAT_LOCKS", {"active-id": object()})
    monkeypatch.setattr(server, "INTERRUPTED_SESSIONS", {"active-id": True})
    monkeypatch.setattr(server.session_persist, "delete_session", lambda *a: (_ for _ in ()).throw(AssertionError("must not delete active session")))
    response = TestClient(server.create_app()).delete("/api/session/active-id")
    assert response.status_code == 409
    assert server.SESSIONS["active-id"] is marker


def test_delete_idle_session_clears_ephemeral_session_state(monkeypatch):
    marker = object()
    monkeypatch.setattr(server, "SESSIONS", {"idle-id": marker})
    monkeypatch.setattr(server, "ACTIVE_CHATS", {})
    monkeypatch.setattr(server, "CHAT_LOCKS", {"idle-id": object()})
    monkeypatch.setattr(server, "INTERRUPTED_SESSIONS", {"idle-id": True})
    monkeypatch.setattr(server.session_persist, "delete_session", lambda *a: True)
    response = TestClient(server.create_app()).delete("/api/session/idle-id")
    assert response.status_code == 200 and response.json()["ok"]
    assert "idle-id" not in server.SESSIONS
    assert "idle-id" not in server.CHAT_LOCKS
    assert "idle-id" not in server.INTERRUPTED_SESSIONS


def test_upload_endpoint_rejects_excessive_file_count(monkeypatch):
    response = TestClient(server.create_app()).post(
        "/api/attachments/upload",
        data={"session_id": "upload-test"},
        files=[("files", (f"f{i}.txt", b"x", "text/plain")) for i in range(server.MAX_UPLOAD_FILES + 1)],
    )
    assert response.status_code == 413
    assert response.json()["error"] == "upload_batch_limit"


def test_upload_endpoint_enforces_aggregate_limit_and_rolls_back(monkeypatch):
    class DummySession:
        attachments = []
        def save(self, touch=False): return True
    dummy = DummySession()
    monkeypatch.setattr(server, "MAX_UPLOAD_BATCH_BYTES", 5)
    monkeypatch.setattr(server, "get_or_create_session", lambda sid, access=None: (sid or "upload-test", dummy))
    def fake_prepare(root, sid, name, data, mime, workspace_dir_name=None):
        return {"id": name, "path": "/tmp/nemo-audit-no-file", "preview_path": None, "name": name}
    import app.attachments
    monkeypatch.setattr(app.attachments, "prepare_upload", fake_prepare)
    response = TestClient(server.create_app()).post(
        "/api/attachments/upload", data={"session_id": "upload-test"},
        files=[("files", ("a.txt", b"1234", "text/plain")), ("files", ("b.txt", b"6789", "text/plain"))],
    )
    assert response.status_code == 413
    assert response.json()["error"] == "upload_batch_too_large"
    assert dummy.attachments == []


def test_upload_processing_runs_off_event_loop_thread(monkeypatch):
    import asyncio
    import threading
    class DummySession:
        attachments = []
        def save(self, touch=False): return True
    dummy = DummySession()
    monkeypatch.setattr(server, "get_or_create_session", lambda sid, access=None: (sid or "upload-test", dummy))
    loop_thread = {"id": None}
    worker_thread = {"id": None}
    original_to_thread = asyncio.to_thread
    async def tracked_to_thread(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "fake_prepare":
            loop_thread["id"] = threading.get_ident()
        return await original_to_thread(func, *args, **kwargs)
    monkeypatch.setattr(server.asyncio, "to_thread", tracked_to_thread)
    def fake_prepare(root, sid, name, data, mime, workspace_dir_name=None):
        worker_thread["id"] = threading.get_ident()
        return {"id": "worker-file", "path": "/tmp/nemo-worker-test-no-file", "name": name, "owner_session_id": sid}
    import app.attachments
    monkeypatch.setattr(app.attachments, "prepare_upload", fake_prepare)
    response = TestClient(server.create_app()).post(
        "/api/attachments/upload", data={"session_id": "upload-test"},
        files=[("files", ("a.txt", b"ok", "text/plain"))],
    )
    assert response.status_code == 200 and response.json()["ok"]
    assert loop_thread["id"] is not None and worker_thread["id"] is not None
    assert loop_thread["id"] != worker_thread["id"]
