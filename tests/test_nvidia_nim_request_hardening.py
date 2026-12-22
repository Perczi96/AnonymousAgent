import copy
from types import SimpleNamespace

from app.error_utils import provider_error
from app.nemo_session import nvidia_nim_compatible_tool_params


def _schema_issues(value, path=()):
    issues = []
    if isinstance(value, dict):
        if isinstance(value.get("type"), list):
            issues.append((path, "union-type"))
        if "oneOf" in value:
            issues.append((path, "oneOf"))
        for key, child in value.items():
            issues.extend(_schema_issues(child, path + (str(key),)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            issues.extend(_schema_issues(child, path + (str(index),)))
    return issues


def test_nvidia_tool_schema_adapter_removes_union_and_oneof_without_mutating_cache_copy():
    source = [
        {"type": "function", "function": {"name": "plan_update", "parameters": {"type": "object", "properties": {
            "step_id": {"type": ["string", "integer"]},
            "step_index": {"type": ["string", "integer"]},
            "done_steps": {"type": "array", "items": {"type": ["string", "integer"]}},
        }}}},
        {"type": "function", "function": {"name": "nuclei", "parameters": {"type": "object", "properties": {
            "headers": {"type": ["array", "object"]},
        }}}},
        {"type": "function", "function": {"name": "virtual_desktop", "parameters": {"type": "object", "properties": {
            "region": {"oneOf": [{"type": "array", "items": {"type": "integer"}}, {"type": "object", "properties": {"x": {"type": "integer"}}}]},
        }}}},
    ]
    before = copy.deepcopy(source)
    adapted = nvidia_nim_compatible_tool_params(source)
    assert source == before  # the KV-cache/base registry object is byte-stable
    assert [item["function"]["name"] for item in adapted] == ["plan_update", "nuclei", "virtual_desktop"]
    assert adapted[0]["function"]["parameters"]["properties"]["step_id"]["type"] == "string"
    assert adapted[0]["function"]["parameters"]["properties"]["step_index"]["type"] == "integer"
    assert adapted[1]["function"]["parameters"]["properties"]["headers"]["type"] == "object"
    assert adapted[2]["function"]["parameters"]["properties"]["region"]["type"] == "object"
    assert _schema_issues(adapted) == []


def test_provider_error_includes_real_http_400_body_and_masks_secrets():
    class BadRequest(Exception):
        status_code = 400
        body = {"status": 400, "title": "Bad Request", "detail": "Function id '948fe171-ce7a-4332-8bc0-5e14e90259f9': DEGRADED function cannot be invoked"}

    text = provider_error(BadRequest("Error code: 400"), "Główny model", "nvidia/nemotron-3-ultra-550b-a55b")
    assert "HTTP 400" in text
    assert "DEGRADED function cannot be invoked" in text
    assert "948fe171-ce7a-4332-8bc0-5e14e90259f9" in text

    class SecretBody(Exception):
        status_code = 400
        body = {"detail": "Rejected token nvapi-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"}

    safe = provider_error(SecretBody("Error code: 400"), "Główny model", "model-x")
    assert "Rejected token" in safe and "[SECRET MASKED]" in safe
    assert "nvapi-" not in safe

    class AuthorizationBody(Exception):
        status_code = 400
        body = {"detail": "Authorization: plain-secret-value"}

    auth_safe = provider_error(AuthorizationBody("Error code: 400"), "Główny model", "model-x")
    assert "plain-secret-value" not in auth_safe and "[SECRET MASKED]" in auth_safe
