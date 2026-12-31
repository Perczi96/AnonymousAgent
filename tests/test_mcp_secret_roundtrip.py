import json
from fastapi.testclient import TestClient
import app.server as server
from app import mcp_manager

MASK = "__NEMO_SECRET_STORED__"


def test_mcp_settings_mask_roundtrip_and_test_resolves_saved_secret(monkeypatch):
    real = "Bearer unit-test-secret-never-print"
    config = {"app_network": {}, "mcp_servers": [{"name": "GitHub", "transport": "streamable_http",
              "url": "https://example.invalid/mcp", "headers": {"Authorization": real}, "enabled": True}]}
    monkeypatch.setattr(server.settings_store, "data", config)
    monkeypatch.setattr(server.settings_store, "save", lambda: True)
    monkeypatch.setattr(server, "SESSIONS", {})
    client = TestClient(server.create_app())
    masked = client.get('/api/settings').json()['mcp_servers'][0]
    assert masked['headers']['Authorization'] == MASK
    saved = client.post('/api/settings', json={"mcp_servers": [masked]})
    assert saved.status_code == 200
    assert server.settings_store.data['mcp_servers'][0]['headers']['Authorization'] == real
    seen = {}
    async def fake_list(s):
        seen['auth'] = s['headers']['Authorization']
        return [{'name': f'tool{i}', 'description': ''} for i in range(46)]
    monkeypatch.setattr(mcp_manager, 'list_server_tools', fake_list)
    tested = client.post('/api/mcp/test', json={"server": masked})
    assert tested.status_code == 200 and tested.json()['ok']
    assert len(tested.json()['tools']) == 46
    assert seen['auth'] == real
    assert real not in tested.text


def test_mcp_test_does_not_send_placeholder_when_saved_secret_exists(monkeypatch):
    real = "Bearer another-unit-secret"
    stored = {"name":"GitHub","transport":"streamable_http","url":"https://example.invalid/mcp",
              "headers":{"Authorization":real}}
    monkeypatch.setattr(server.settings_store, 'data', {"mcp_servers":[stored]})
    seen={}
    async def fake_list(s): seen.update(s); return []
    monkeypatch.setattr(mcp_manager,'list_server_tools',fake_list)
    response=TestClient(server.create_app()).post('/api/mcp/test',json={"server":{**stored,"headers":{"Authorization":MASK}}})
    assert response.status_code==200
    assert seen['headers']['Authorization']==real


def test_nested_taskgroup_reports_leaf_reason_and_redacts_secret():
    secret = "Bearer nested-secret-token"
    try:
        try:
            raise RuntimeError("HTTP 401 Unauthorized " + secret)
        except RuntimeError as inner:
            raise ExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("nested", [inner])])
    except ExceptionGroup as group:
        message=mcp_manager._friendly_mcp_error(group,{"headers":{"Authorization":secret}})
    assert '401/403' in message
    assert secret not in message
    assert 'TaskGroup' not in message


def test_taskgroup_dns_leaf_is_unwrapped():
    try:
        raise ExceptionGroup('TaskGroup', [OSError('Temporary failure in name resolution')])
    except ExceptionGroup as group:
        message=mcp_manager._friendly_mcp_error(group,{})
    assert 'DNS/sieć' in message


def test_taskgroup_leaf_includes_actionable_mcp_error_not_taskgroup_wrapper():
    try:
        try: raise RuntimeError('Server returned an error response')
        except RuntimeError as inner: raise ExceptionGroup('unhandled errors in a TaskGroup', [inner])
    except ExceptionGroup as group:
        message=mcp_manager._friendly_mcp_error(group,{})
    assert 'MCP -32603' in message
    assert 'TaskGroup' not in message


def test_taskgroup_leaf_includes_actionable_mcp_error_not_taskgroup_wrapper():
    try:
        try: raise RuntimeError('Server returned an error response')
        except RuntimeError as inner: raise ExceptionGroup('unhandled errors in a TaskGroup', [inner])
    except ExceptionGroup as group:
        message=mcp_manager._friendly_mcp_error(group,{})
    assert 'MCP -32603' in message
    assert 'TaskGroup' not in message


def test_p2_2_missing_mcp_raises_polish_runtime_error(monkeypatch):
    import asyncio
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    async def go():
        async with mcp_manager._connect_server({"transport": "stdio", "command": "echo"}):
            pass

    try:
        asyncio.run(go())
        assert False, "Expected RuntimeError when mcp is missing"
    except RuntimeError as exc:
        msg = str(exc)
        assert "Brak zainstalowanego pakietu 'mcp'" in msg
        assert "pip install" in msg

