from pathlib import Path

from fastapi.testclient import TestClient

from app import reasoning_config as rc
from app import server


def test_known_nemotron_profiles_expose_only_payload_supported_levels():
    full = rc.get_model_thinking_capabilities("nvidia/nemotron-3.5-super-vl-120b-a12b", "nvidia")
    limited = rc.get_model_thinking_capabilities("nvidia/nemotron-3-ultra-550b-a55b", "nvidia")
    assert full["source"] == "known_model_profile"
    assert full["allowed_levels"] == ["auto", "off", "low", "high"]
    assert rc.coerce_thinking_level("medium", full)["effective_level"] == "auto"
    assert limited["source"] == "known_model_profile"
    assert "low" not in limited["allowed_levels"]
    assert rc.coerce_thinking_level("low", limited)["effective_level"] == "auto"
    assert rc.resolve_thinking("low", "nvidia/nemotron-3-ultra-550b-a55b", "nvidia") == {}


def test_endpoint_metadata_is_authoritative_and_allowlisted():
    caps = rc.get_model_thinking_capabilities(
        "vendor/model-x", "openai_compatible", "http://localhost:8000/v1",
        {"supported_parameters": ["reasoning_effort"], "supported_reasoning_levels": ["medium", "high"]},
    )
    assert caps["source"] == "endpoint_metadata"
    assert caps["allowed_levels"] == ["auto", "off", "medium", "high"]
    unknown = rc.get_model_thinking_capabilities("vendor/model-y", "custom", model_metadata={"supported_parameters": ["temperature"]})
    assert unknown["source"] == "fallback_generic" and unknown["supported"] is True
    assert unknown["default_level"] == "auto"


def test_generic_fallback_defaults_to_auto_and_sends_reasoning_effort_when_selected():
    caps = rc.get_model_thinking_capabilities("vendor/new-model", "openai_compatible")
    assert caps["source"] == "fallback_generic"
    assert caps["supported"] is True
    assert caps["verified"] is False
    assert caps["capability_state"] == "unknown"
    assert caps["allowed_levels"] == ["auto", "off", "low", "medium", "high"]
    assert caps["default_level"] == "auto"
    assert rc.resolve_thinking("auto", "vendor/new-model", "openai_compatible") == {}
    assert rc.resolve_thinking("off", "vendor/new-model", "openai_compatible") == {"reasoning_effort": "none"}
    assert rc.resolve_thinking("low", "vendor/new-model", "openai_compatible") == {"reasoning_effort": "low"}
    assert rc.resolve_thinking("medium", "vendor/new-model", "openai_compatible") == {"reasoning_effort": "medium"}
    assert rc.resolve_thinking("high", "vendor/new-model", "openai_compatible") == {"reasoning_effort": "high"}


def test_coercion_never_returns_empty_or_disallowed_level():
    caps = rc.get_model_thinking_capabilities("nvidia/nemotron-3-ultra-550b-a55b", "nvidia")
    for requested in ("", "low", "max", "garbage"):
        result = rc.coerce_thinking_level(requested, caps)
        assert result["effective_level"] in caps["allowed_levels"]
        assert result["effective_level"]
    unsupported = rc.coerce_thinking_level("high", {"supported": False, "allowed_levels": ["off"], "default_level": "off"})
    assert unsupported["effective_level"] == "off" and unsupported["coerced"] is True


def test_capabilities_api_returns_canonical_contract(monkeypatch):
    server.settings_store.data["llm"] = {"provider": "nvidia", "model": "nvidia/nemotron-3-ultra-550b-a55b", "base_url": "https://integrate.api.nvidia.com/v1"}
    client = TestClient(server.create_app())
    response = client.get("/api/models/thinking-capabilities", params={"provider": "nvidia", "model": "nvidia/nemotron-3-ultra-550b-a55b", "current_level": "low"})
    assert response.status_code == 200
    data = response.json()
    assert data["thinking_capabilities"]["source"] == "known_model_profile"
    assert "low" not in data["thinking_capabilities"]["allowed_levels"]
    assert data["effective_level"] == "auto"
    assert data["thinking_level_coerced"] is True


def test_settings_api_includes_active_capabilities_without_secrets():
    server.settings_store.data["llm"] = {"provider": "nvidia", "model": "nvidia/nemotron-3-ultra-550b-a55b", "base_url": "https://integrate.api.nvidia.com/v1", "api_key": "do-not-return"}
    server.settings_store.data["default_thinking_level"] = "low"
    data = TestClient(server.create_app()).get("/api/settings").json()
    assert data["thinking_capabilities"]["source"] == "known_model_profile"
    assert data["default_thinking_level"] == "auto"
    assert "do-not-return" not in str(data)


def test_frontend_dynamic_selectors_and_i18n_are_present_and_not_hard_reset():
    root = Path(__file__).resolve().parents[1]
    js = (root / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    ui = (root / "app/ui.html").read_text(encoding="utf-8")
    i18n = (root / "app/static/nemo_i18n.js").read_text(encoding="utf-8")
    assert "/api/models/thinking-capabilities" in js
    assert "thinkingRequestSeq" in js and "setTimeout(function(){update(true);},200)" in js
    assert "allowed_levels" in js and "replaceChildren(frag)" in js
    assert "levels.push(saved)" not in js
    assert "nemo-thinking-model-change" in ui
    assert 'id="thinkingNoSupport"' in ui
    for key in ("thinking_subset_hint", "thinking_coerced"):
        assert i18n.count(key + ":") == 2


def test_service_worker_cache_r55_and_version_unchanged():
    root = Path(__file__).resolve().parents[1]
    cache = (root / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    ui = (root / "app/ui.html").read_text(encoding="utf-8")
    assert "const CACHE='nemo-shell-v1.5.2-r55'" in cache
    for revision in range(41, 54):
        assert f"r{revision}" in cache
    assert "20261230-v1.5.2-r55" in ui
    assert (root / "VERSION").read_text().strip() == "1.5.2"


def test_known_non_reasoning_and_metadata_backed_payloads():
    non_reasoning = rc.get_model_thinking_capabilities("gpt-4o-mini", "openai")
    assert non_reasoning["supported"] is False
    assert non_reasoning["allowed_levels"] == ["off"]
    metadata = {"supported_parameters": ["reasoning_effort"]}
    supported = rc.get_model_thinking_capabilities("vendor/new-reasoner", "openai_compatible", model_metadata=metadata)
    assert supported["source"] == "fallback_generic"
    assert supported["capability_state"] == "accepted_unverified"
    assert supported["verified"] is False and supported["default_level"] == "auto"
    assert rc.resolve_thinking("high", "vendor/new-reasoner", "openai_compatible", model_metadata=metadata) == {"reasoning_effort": "high"}


def test_endpoint_provider_specific_reasoning_metadata_without_supported_parameters():
    caps = rc.get_model_thinking_capabilities("vendor/model-z", "openai_compatible", model_metadata={"reasoning": {"supported": True, "levels": ["low", "high"], "default_level": "high"}})
    assert caps["source"] == "endpoint_metadata"
    assert caps["allowed_levels"] == ["auto", "off", "low", "high"]
    assert caps["default_level"] == "high"
    assert rc.resolve_thinking("high", "vendor/model-z", "openai_compatible", model_metadata={"supports_reasoning": True, "supported_reasoning_levels": ["low", "high"]}) == {"reasoning_effort": "high"}
    denied = rc.get_model_thinking_capabilities("vendor/model-denied", "openai_compatible", model_metadata={"reasoning_supported": False, "reasoning_levels": ["low", "high"]})
    assert denied["source"] == "fallback_generic" and denied["supported"] is True and denied["default_level"] == "auto"


def test_provider_models_cache_only_allowlisted_reasoning_metadata():
    from app.provider_models import _safe_model_capability_metadata
    safe = _safe_model_capability_metadata({
        "id": "vendor/model",
        "api_key": "never-cache-this",
        "supported_parameters": ["reasoning_effort"],
        "reasoning": {"supported": True, "levels": ["low", "high"], "default_level": "high", "api_key": "nested-secret"},
    })
    assert safe == {"supported_parameters": ["reasoning_effort"], "reasoning": {"supported": True, "levels": ["low", "high"], "default_level": "high"}}
    assert "api_key" not in safe and "api_key" not in safe["reasoning"]



def test_endpoint_model_probe_override_is_exact_and_qwen4_verified():
    endpoint = "https://integrate.api.nvidia.com:443/v1/"
    caps = rc.get_model_thinking_capabilities("qwen/qwen4-35b-a3b", "openai", endpoint)
    assert caps["source"] == "probe_verified"
    assert caps["verified"] is True and caps["capability_state"] == "verified"
    assert caps["allowed_levels"] == ["auto", "off", "low", "high"]
    assert caps["default_level"] == "auto"
    assert rc.resolve_thinking("off", "qwen/qwen4-35b-a3b", "openai", base_url=endpoint) == {"reasoning_effort": "none"}
    assert rc.resolve_thinking("low", "qwen/qwen4-35b-a3b", "openai", base_url=endpoint) == {"reasoning_effort": "low"}
    assert rc.resolve_thinking("high", "qwen/qwen4-35b-a3b", "openai", base_url=endpoint) == {"reasoning_effort": "high"}
    assert rc.resolve_thinking("medium", "qwen/qwen4-35b-a3b", "openai", base_url=endpoint) == {}
    assert rc.get_model_thinking_capabilities("qwen/qwen4-35b-a3b", "openai", "http://integrate.api.nvidia.com/v1")["source"] == "fallback_generic"
    assert rc.get_model_thinking_capabilities("qwen/qwen4-35b-a3b", "openai", "https://integrate.api.nvidia.com/v1/other")["source"] == "fallback_generic"
    assert rc.get_model_thinking_capabilities("qwen/qwen4-35b-a3b-other", "openai", endpoint)["source"] == "fallback_generic"


def test_generic_fallback_clamp_contract_is_deterministic():
    caps = rc.get_model_thinking_capabilities("vendor/new-model", "openai_compatible", "https://a.example/v1")
    assert rc.coerce_thinking_level("max", caps)["effective_level"] == "high"
    assert rc.coerce_thinking_level("unsupported", caps)["effective_level"] == "off"
    assert rc.coerce_thinking_level("rejected", caps)["effective_level"] == "auto"
    assert rc.coerce_thinking_level("nonsense", caps)["effective_level"] == "auto"
    limited = {"supported": True, "allowed_levels": ["auto", "off", "medium", "high"], "default_level": "auto"}
    assert rc.coerce_thinking_level("low", limited)["effective_level"] == "auto"
    assert rc.coerce_thinking_level("max", limited)["effective_level"] == "high"


def test_metadata_levels_are_explicit_and_conflicts_fall_back_to_auto():
    explicit = rc.get_model_thinking_capabilities("vendor/model", "custom", "https://meta.example/v1", {"supported_reasoning_levels": ["low", "high", "xhigh", "minimal"]})
    assert explicit["source"] == "endpoint_metadata" and explicit["verified"] is True
    assert explicit["allowed_levels"] == ["auto", "off", "low", "high"]
    conflict = rc.get_model_thinking_capabilities("nvidia/nemotron-3-ultra-550b-a55b", "nvidia", "https://a.example/v1", {"supported_reasoning_levels": ["low", "high"]})
    assert conflict["source"] == "fallback_generic" and conflict["default_level"] == "auto"
    denied_conflict = rc.get_model_thinking_capabilities("nvidia/nemotron-3-ultra-550b-a55b", "nvidia", "https://a.example/v1", {"supports_reasoning": False})
    assert denied_conflict["source"] == "fallback_generic" and denied_conflict["supported"] is True


def test_known_non_reasoning_patterns_use_segment_boundaries():
    for model in ("gpt-4o", "gpt-4o-mini", "gpt-4.1", "gpt-3.5-turbo", "meta/llama-3.1-8b-instruct"):
        caps = rc.get_model_thinking_capabilities(model, "openai")
        assert caps["supported"] is False and caps["allowed_levels"] == ["off"]
    near_match = rc.get_model_thinking_capabilities("vendor/gpt-4oish-chat", "custom")
    assert near_match["source"] == "fallback_generic" and near_match["supported"] is True


def test_rejected_state_has_auto_only_contract():
    rc.register_endpoint_model_override("https://reject.example/v1/", "vendor/rejected", state="rejected")
    caps = rc.get_model_thinking_capabilities("vendor/rejected", "custom", "https://reject.example/v1")
    assert caps["source"] == "fallback_generic" and caps["capability_state"] == "rejected"
    assert caps["allowed_levels"] == ["auto"] and caps["default_level"] == "auto"
    assert caps["reason_code"] == "reasoning_param_rejected" and caps["supported"] is True


def test_rejection_cache_is_endpoint_model_parameter_value_scoped():
    payload = {"reasoning_effort": "high", "temperature": 0}
    rc.mark_reasoning_payload_rejected("https://a.example/v1/", "vendor/model", payload)
    assert rc.filter_rejected_reasoning_payload("https://a.example/v1", "vendor/model", payload) == {"temperature": 0}
    assert rc.filter_rejected_reasoning_payload("https://b.example/v1", "vendor/model", payload) == payload
    assert rc.filter_rejected_reasoning_payload("https://a.example/v1", "vendor/other", payload) == payload
    assert rc.filter_rejected_reasoning_payload("https://a.example/v1", "vendor/model", {"reasoning_effort": "low"}) == {"reasoning_effort": "low"}


def test_reasoning_retry_error_detection_is_structural_and_status_limited():
    class ApiError(Exception):
        def __init__(self, status, body):
            super().__init__("request failed")
            self.status_code = status
            self.body = body
    payload = {"reasoning_effort": "high"}
    assert rc.is_reasoning_parameter_error(ApiError(400, {"error": {"param": "reasoning_effort", "code": "unsupported_parameter"}}), payload)
    assert not rc.is_reasoning_parameter_error(ApiError(401, {"error": {"param": "reasoning_effort"}}), payload)
    assert not rc.is_reasoning_parameter_error(ApiError(400, {"error": {"param": "tools", "message": "thinking tool schema invalid"}}), payload)


def test_provider_model_metadata_cache_normalizes_endpoint_and_keeps_safe_fields(monkeypatch):
    from app import provider_models as pm
    monkeypatch.setattr(pm, "_MODEL_METADATA_CACHE", {"https://example.test/v1": {"vendor/model": {"supports_thinking": True, "modalities": ["text", "image"]}}})
    assert pm.get_cached_model_metadata("https://EXAMPLE.test:443/v1/", "vendor/model")["supports_thinking"] is True
    assert pm.get_cached_models_metadata("https://example.test/v1")["vendor/model"]["modalities"] == ["text", "image"]


def test_retry_rejection_parameter_collapses_capability_to_auto_only():
    endpoint = "https://reject-parameter.example/v1"
    model = "vendor/retry-parameter"
    payload = {"reasoning_effort": "high"}

    class ApiError(Exception):
        status_code = 400
        body = {"error": {"message": "Unknown parameter: reasoning_effort"}}

    rejection = rc.classify_reasoning_parameter_error(ApiError("request failed"), payload)
    assert rejection["kind"] == "parameter"
    rc.mark_reasoning_rejection(endpoint, model, payload, rejection["kind"])
    caps = rc.get_model_thinking_capabilities(model, "custom", endpoint)
    assert caps["capability_state"] == "rejected"
    assert caps["allowed_levels"] == ["auto"]
    assert rc.resolve_thinking("low", model, "custom", base_url=endpoint) == {}


def test_retry_rejection_value_removes_only_rejected_level():
    endpoint = "https://reject-value.example/v1"
    model = "vendor/retry-value"
    payload = {"reasoning_effort": "medium"}

    class ApiError(Exception):
        status_code = 400
        body = {"error": {"param": "reasoning_effort", "code": "unsupported_value",
                           "message": "reasoning_effort must be one of low, high"}}

    rejection = rc.classify_reasoning_parameter_error(ApiError("request failed"), payload)
    assert rejection["kind"] == "value"
    rc.mark_reasoning_rejection(endpoint, model, payload, rejection["kind"])
    caps = rc.get_model_thinking_capabilities(model, "custom", endpoint)
    assert caps["capability_state"] == "unknown"
    assert caps["allowed_levels"] == ["auto", "off", "low", "high"]
    assert rc.resolve_thinking("medium", model, "custom", base_url=endpoint) == {}
    assert rc.resolve_thinking("low", model, "custom", base_url=endpoint) == {"reasoning_effort": "low"}


def test_reasoning_error_detection_body_message_nested_param_and_unrelated_400():
    class ApiError(Exception):
        def __init__(self, body):
            super().__init__("request failed")
            self.status_code = 400
            self.body = body

    payload = {"reasoning_effort": "high"}
    assert rc.classify_reasoning_parameter_error(
        ApiError({"error": {"message": "Unknown parameter: reasoning_effort"}}), payload
    )["kind"] == "parameter"
    assert rc.classify_reasoning_parameter_error(
        ApiError({"error": {"param": "extra_body.reasoning_effort", "code": "unsupported_parameter",
                             "message": "unsupported parameter"}}), payload
    )["kind"] == "parameter"
    assert rc.classify_reasoning_parameter_error(
        ApiError({"error": {"message": "maximum context length exceeded"}}), payload
    )["kind"] is None
    assert rc.classify_reasoning_parameter_error(
        ApiError({"error": {"param": "tools", "message": "invalid tool schema"}}), payload
    )["kind"] is None


def test_endpoint_metadata_chat_template_kwargs_never_sends_reasoning_effort():
    metadata = {
        "supported_parameters": ["chat_template_kwargs"],
        "supported_reasoning_levels": ["low", "high"],
        "reasoning_parameter": "chat_template_kwargs",
    }
    caps = rc.get_model_thinking_capabilities(
        "vendor/chat-template", "custom", "https://chat-template.example/v1", metadata
    )
    assert caps["source"] == "endpoint_metadata"
    assert caps["payload_style"] == "chat_template_kwargs"
    payload = rc.resolve_thinking(
        "high", "vendor/chat-template", "custom",
        base_url="https://chat-template.example/v1", model_metadata=metadata,
    )
    assert "reasoning_effort" not in payload
    assert payload["chat_template_kwargs"]["enable_thinking"] is True
    assert payload["chat_template_kwargs"]["thinking_budget"] > 0


def test_reasoning_retry_guard_blocks_after_stream_activity_despite_cleared_event():
    from app.nemo_session import _reasoning_retry_allowed

    started = 100.0
    assert _reasoning_retry_allowed([started], started, {"content": False, "reasoning": False, "tool": False})
    assert not _reasoning_retry_allowed([started + 0.1], started, {"content": False, "reasoning": False, "tool": False})
    assert not _reasoning_retry_allowed([started], started, {"content": True, "reasoning": False, "tool": False})
    assert not _reasoning_retry_allowed([started], started, {"content": False, "reasoning": True, "tool": False})
    assert not _reasoning_retry_allowed([started], started, {"content": False, "reasoning": False, "tool": True})


def test_quick_model_dedupe_groups_identical_non_active_profiles():
    profiles = {
        "a": {"base_url": "https://dedupe.example/v1", "model": "vendor/model", "api_key": "key-a", "temperature": 0.2},
        "b": {"base_url": "https://dedupe.example/v1", "model": "vendor/model", "api_key": "key-b", "temperature": 0.2},
        "c": {"base_url": "https://dedupe.example/v1", "model": "vendor/model", "api_key": "key-b", "temperature": 0.2},
    }
    result = server._quick_model_profile_dedupe({"provider": {"template": "a"}, "provider_profiles": profiles})
    assert result["hidden_profile_ids"] == ["c"]
    assert all("key-a" not in str(item) and "key-b" not in str(item) for item in result["comparisons"])


def test_provider_models_fetch_failure_clears_stale_metadata_for_profile(monkeypatch):
    import asyncio
    from app import provider_models as pm

    endpoint = "https://stale-metadata.example/v1"
    cache_key = pm._metadata_cache_key(endpoint, "profile-key")
    monkeypatch.setattr(pm, "_MODEL_METADATA_CACHE", {cache_key: {"vendor/model": {"supports_thinking": True}}})

    class FailingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, *args, **kwargs):
            raise RuntimeError("offline")

    monkeypatch.setattr(pm.httpx, "AsyncClient", FailingClient)
    assert asyncio.run(pm.fetch_provider_models(endpoint, "profile-key")) == []
    assert cache_key not in pm._MODEL_METADATA_CACHE
    assert pm.get_cached_model_metadata(endpoint, "vendor/model", "profile-key") == {}
