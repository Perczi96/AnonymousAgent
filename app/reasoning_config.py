"""Inteligentne poziomy myślenia: reasoning_effort vs thinking_budget per model.

Lekki moduł (bez ciężkich zależności). Detekcja rodziny modelu po nazwie
i mapowanie poziomu (off/low/medium/high/max) na właściwe pole API:
  - OpenAI-reasoning (o1/o3/o4-mini, gpt-5, deepseek-reasoner...): reasoning_effort
  - Anthropic (claude-*): thinking = {"type": "budget", "budget_tokens": N}
  - Qwen / DeepSeek-V3 (enable_thinking): enable_thinking + thinking_budget
  - Google Gemini (gemini-*, provider google/gemini, OpenRouter google/gemini-*):
      gemini-2.5-*: thinkingConfig = {"includeThoughts": true, "thinkingBudget": N}
      gemini-3*:    thinkingConfig = {"includeThoughts": true, "thinkingLevel": "LOW"|"MEDIUM"|"HIGH"}
  - Inne/unknown: bez parametru (żeby uniknąć błędów 400)
"""
from __future__ import annotations

from typing import Any
import json
import re
from urllib.parse import urlsplit, urlunsplit

LEVELS = ("auto", "off", "low", "medium", "high", "max")

# poziom -> effort (OpenAI-style); auto/off -> None (nie wysyłamy parametru)
EFFORT_MAP = {
    "auto": None,
    "off": None,
    "low": "low",
    "medium": "medium",
    "high": "high",
    "max": "high",
}
EFFORT_MAP_MAX_XHIGH = {"max": "xhigh"}

# poziomy effort wspierane przez konkretne rodziny
EFFORT_LEVELS_BASIC = ["auto", "off", "low", "medium", "high"]
EFFORT_LEVELS_XHIGH = ["auto", "off", "low", "medium", "high", "max"]

# poziom -> budżet tokenów (Anthropic budget / Qwen thinking_budget)
BUDGET_MAP = {
    "auto": 4096,
    "off": 0,
    "low": 1024,
    "medium": 4096,
    "high": 16384,
    "max": 32768,
}

# limity Anthropic: budget musi być < max_tokens; zostawiamy margines
ANTHROPIC_MAX_BUDGET = 32000

_REASONING_PARAMETER_KEYS = frozenset({"reasoning_effort", "reasoning", "thinking", "thinking_budget", "enable_thinking", "chat_template_kwargs", "include_reasoning", "thinkingconfig"})
_REJECTED_PAYLOADS: set[tuple[str, str, str, str]] = set()
_REJECTED_LEVELS: dict[tuple[str, str], set[str]] = {}
_ENDPOINT_MODEL_OVERRIDES: dict[tuple[str, str], dict[str, Any]] = {
    ("https://integrate.api.nvidia.com/v1", "qwen/qwen4-35b-a3b"): {
        "state": "verified", "allowed_levels": ["auto", "off", "low", "high"],
        "default_level": "auto", "payload_style": "reasoning_effort",
        "reason_code": "subset", "evidence": "reasoning_tokens_off_0_high_47_low_3_stream_tool_http_200",
    },
}


def normalize_endpoint_url(value: Any) -> str:
    """Normalize an HTTP endpoint without conflating scheme, port, or API path."""
    try:
        parsed = urlsplit(str(value or "").strip())
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parsed.port
        if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            host = f"{host}:{port}"
        return urlunsplit((scheme, host, parsed.path.rstrip("/"), "", ""))
    except Exception:
        return str(value or "").strip().rstrip("/")


def register_endpoint_model_override(base_url: str, model: str, *, state: str, allowed_levels: list[str] | None = None, default_level: str = "auto", payload_style: str = "reasoning_effort") -> None:
    """Register a probe result for one exact normalized (endpoint, model) pair."""
    key = (normalize_endpoint_url(base_url), str(model or "").strip())
    if not key[0] or not key[1] or state not in {"verified", "accepted_unverified", "rejected"}:
        raise ValueError("invalid endpoint/model probe override")
    levels = [x for x in (allowed_levels or []) if isinstance(x, str) and x in LEVELS]
    if state == "rejected":
        levels = ["auto"]
    elif "auto" not in levels:
        levels.insert(0, "auto")
    if state != "rejected" and "off" not in levels:
        levels.insert(1 if levels and levels[0] == "auto" else 0, "off")
    _ENDPOINT_MODEL_OVERRIDES[key] = {"state": state, "allowed_levels": list(dict.fromkeys(levels)),
        "default_level": "auto" if state in {"accepted_unverified", "rejected"} else (default_level if default_level in levels else "auto"),
        "payload_style": payload_style, "reason_code": "reasoning_param_rejected" if state == "rejected" else ("subset" if len(levels) < 6 else "full")}


def _payload_value_key(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except Exception:
        return repr(value)


def mark_reasoning_payload_rejected(base_url: str, model: str, payload: dict[str, Any]) -> None:
    endpoint = normalize_endpoint_url(base_url)
    name = str(model or "").strip()
    for key, value in (payload or {}).items():
        if str(key).lower() in _REASONING_PARAMETER_KEYS:
            _REJECTED_PAYLOADS.add((endpoint, name, str(key).lower(), _payload_value_key(value)))


def is_reasoning_payload_rejected(base_url: str, model: str, key: str, value: Any) -> bool:
    return (normalize_endpoint_url(base_url), str(model or "").strip(), str(key).lower(), _payload_value_key(value)) in _REJECTED_PAYLOADS


def filter_rejected_reasoning_payload(base_url: str, model: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(payload or {})
    for key, value in list(result.items()):
        if str(key).lower() == "chat_template_kwargs" and isinstance(value, dict):
            nested = dict(value)
            for nested_key, nested_value in list(nested.items()):
                if is_reasoning_payload_rejected(base_url, model, nested_key, nested_value):
                    nested.pop(nested_key, None)
            if nested:
                result[key] = nested
            else:
                result.pop(key, None)
        elif is_reasoning_payload_rejected(base_url, model, key, value):
            result.pop(key, None)
    return result


def strip_reasoning_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a request-local copy with reasoning fields removed; never mutate input."""
    result = dict(payload or {})
    for key in list(result):
        if str(key).lower() == "chat_template_kwargs" and isinstance(result[key], dict):
            nested = {k: v for k, v in result[key].items() if str(k).lower() not in {"enable_thinking", "thinking_budget"}}
            if nested:
                result[key] = nested
            else:
                result.pop(key, None)
        elif str(key).lower() in _REASONING_PARAMETER_KEYS:
            result.pop(key, None)
    return result



def _level_from_reasoning_payload(payload: dict[str, Any]) -> str:
    for key, value in (payload or {}).items():
        name = str(key).lower()
        if name == "reasoning_effort":
            raw = str(value or "").strip().lower()
            return {"none": "off", "off": "off", "low": "low", "medium": "medium", "high": "high", "max": "max", "xhigh": "max"}.get(raw, "")
        if name == "chat_template_kwargs" and isinstance(value, dict):
            if value.get("enable_thinking") is False:
                return "off"
            budget = value.get("thinking_budget")
            if isinstance(budget, (int, float)):
                return min(BUDGET_MAP, key=lambda level: abs(BUDGET_MAP[level] - int(budget))) if budget else "off"
            if value.get("enable_thinking") is True:
                return "medium"
        if name == "thinking_budget" and isinstance(value, (int, float)):
            return min(BUDGET_MAP, key=lambda level: abs(BUDGET_MAP[level] - int(value))) if value else "off"
        if name == "enable_thinking" and isinstance(value, bool):
            return "medium" if value else "off"
    return ""


def mark_reasoning_rejection(base_url: str, model: str, payload: dict[str, Any], rejection_kind: str) -> None:
    """Remember a confirmed rejection in RAM for one exact endpoint/model pair.

    ``parameter`` means the endpoint does not accept the reasoning field at
    all, so capability collapses to Auto. ``value`` means only the sent level
    was refused; remove that level and keep the remaining choices.
    """
    endpoint = normalize_endpoint_url(base_url)
    name = str(model or "").strip()
    if not endpoint or not name:
        return
    mark_reasoning_payload_rejected(base_url, model, payload)
    if rejection_kind == "parameter":
        _REJECTED_LEVELS.pop((endpoint, name), None)
        register_endpoint_model_override(base_url, model, state="rejected")
        return
    if rejection_kind != "value":
        return
    level = _level_from_reasoning_payload(payload)
    if not level or level == "auto":
        return
    rejected = _REJECTED_LEVELS.setdefault((endpoint, name), set())
    rejected.add(level)
    remaining = [x for x in ("off", "low", "medium", "high") if x not in rejected]
    if not remaining:
        _REJECTED_LEVELS.pop((endpoint, name), None)
        register_endpoint_model_override(base_url, model, state="rejected")


def _apply_rejected_levels(caps: dict[str, Any], endpoint: str, model: str) -> dict[str, Any]:
    rejected = _REJECTED_LEVELS.get((endpoint, model)) or set()
    if not rejected or caps.get("supported") is False:
        return caps
    result = dict(caps)
    levels = [x for x in (result.get("allowed_levels") or []) if x not in rejected]
    if "auto" not in levels and result.get("capability_state") != "unsupported":
        levels.insert(0, "auto")
    if levels == ["auto"]:
        return _generic_capabilities("rejected", "reasoning_param_rejected")
    result["allowed_levels"] = levels
    if result.get("default_level") not in levels:
        result["default_level"] = "auto" if "auto" in levels else (levels[0] if levels else "off")
    result["reason_code"] = "subset" if len(levels) < 6 else result.get("reason_code", "full")
    return result


def classify_reasoning_parameter_error(exc: Exception, payload: dict[str, Any]) -> dict[str, Any]:
    """Classify a narrow HTTP 400/422 reasoning rejection as parameter/value.

    Returns ``{"kind": None}`` for unrelated errors. The field must have been
    sent in ``payload``; body ``error.message`` and nested ``error.param``
    values such as ``extra_body.reasoning_effort`` are recognised.
    """
    status = getattr(exc, "status_code", None)
    if status not in (400, 422):
        return {"kind": None}
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        response = getattr(exc, "response", None)
        try:
            body = response.json() if response is not None else None
        except Exception:
            body = None
    error = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        error = {}
    sent = {str(k).lower() for k in (payload or {})}
    # chat_template_kwargs carries the actual reasoning switches nested.
    if "chat_template_kwargs" in sent:
        sent.update({"enable_thinking", "thinking_budget"})
    raw_param = str(error.get("param") or error.get("parameter") or "").strip().lower()
    param = raw_param.rsplit(".", 1)[-1] if raw_param else ""
    code = str(error.get("code") or "").strip().lower()
    message = " ".join(str(x or "") for x in (exc, error.get("message"), body.get("message") if isinstance(body, dict) else "")).lower()
    field_pattern = r"(?:reasoning_effort|reasoning|thinking_budget|enable_thinking|chat_template_kwargs|thinkingconfig|include_reasoning)"
    mentioned = set(re.findall(field_pattern, message))
    if param:
        mentioned.add(param)
    relevant = mentioned & sent & _REASONING_PARAMETER_KEYS
    if not relevant:
        return {"kind": None}
    field = param if param in relevant else sorted(relevant)[0]
    value_patterns = (
        r"(?:unsupported|invalid|unrecognized|not supported|not allowed)\s+(?:value|enum)",
        r"value[^.]{0,100}(?:unsupported|invalid|not supported|not allowed|must be one of|allowed values?)",
        r"(?:must be one of|allowed values?|expected one of)[^.]{0,120}" + field_pattern,
        field_pattern + r"[^.]{0,100}(?:must be one of|allowed values?|expected one of)",
    )
    if code in {"unsupported_value", "invalid_value", "value_error", "enum_error"}:
        return {"kind": "value", "param": field}
    if any(re.search(pattern, message) for pattern in value_patterns):
        return {"kind": "value", "param": field}
    parameter_patterns = (
        r"(?:unsupported|unknown|unrecognized|invalid|unexpected|extra|not supported|not allowed)\s+(?:request\s+)?(?:parameter|field|argument|property)",
        r"(?:parameter|field|argument|property)\s+[`'\"]?" + field_pattern + r"[`'\"]?[^.]{0,80}(?:unsupported|unknown|unrecognized|invalid|unexpected|not supported|not allowed)",
        r"(?:unsupported|unknown|unrecognized|invalid|unexpected|extra)\s+[`'\"]?" + field_pattern + r"[`'\"]?\s+(?:parameter|field|argument|property)",
    )
    if code in {"unsupported_parameter", "unknown_parameter", "unrecognized_parameter", "unexpected_parameter", "extra_parameter"}:
        return {"kind": "parameter", "param": field}
    if any(re.search(pattern, message) for pattern in parameter_patterns):
        return {"kind": "parameter", "param": field}
    if param in relevant and code in {"invalid_parameter", "invalid_request_error", "validation_error"}:
        # A structured param without value wording is treated as the field
        # itself being refused; value-specific codes/messages handled above.
        return {"kind": "parameter", "param": field}
    return {"kind": None}


def is_reasoning_parameter_error(exc: Exception, payload: dict[str, Any]) -> bool:
    return classify_reasoning_parameter_error(exc, payload).get("kind") in {"parameter", "value"}

def _generic_capabilities(state: str = "unknown", reason_code: str = "generic_fallback", payload_style: str = "reasoning_effort") -> dict[str, Any]:
    if state == "rejected":
        return {"supported": True, "verified": False, "capability_state": "rejected", "allowed_levels": ["auto"],
                "default_level": "auto", "source": "fallback_generic", "reason_code": "reasoning_param_rejected"}
    return {"supported": True, "verified": False, "capability_state": state,
            "allowed_levels": ["auto", "off", "low", "medium", "high"], "default_level": "auto",
            "source": "fallback_generic", "reason_code": reason_code, "payload_style": payload_style}


def _known_non_reasoning_model(model: str) -> bool:
    value = str(model or "").lower()
    patterns = (
        r"(?:^|[/._-])gpt-4o(?:-mini)?(?=$|[/._-])",
        r"(?:^|[/._-])gpt-4\.1(?:-[a-z0-9.]+)?(?=$|[/._-])",
        r"(?:^|[/._-])gpt-4-turbo(?=$|[/._-])",
        r"(?:^|[/._-])gpt-3\.5(?:-[a-z0-9.]+)?(?=$|[/._-])",
        r"(?:^|[/._-])llama-3(?:[.-][a-z0-9]+)*-instruct(?=$|[/._-])",
    )
    return any(re.search(pattern, value) for pattern in patterns)

# Gemini thinkingConfig: gemini-2.5 używa thinkingBudget (tokeny), gemini-3 używa thinkingLevel
GEMINI_BUDGET_MAP = {"low": 2048, "medium": 8192, "high": 24576, "max": 32768}
GEMINI_LEVEL_MAP = {"low": "LOW", "medium": "MEDIUM", "high": "HIGH", "max": "HIGH"}


def sanitize_context_window(value: Any, default: int = 0) -> int:
    """Walidacja context_window: 0 = auto; inaczej sensowny zakres (min 4096, max 4M)."""
    try:
        v = int(value)
    except Exception:
        return default
    if v <= 0:
        return 0
    return max(4096, min(4_000_000, v))


def normalize_level(level: Any) -> str:
    s = str(level or "auto").strip().lower()
    aliases = {
        "none": "off", "disabled": "off", "false": "off", "0": "off", "wyłączony": "off", "wyłączone": "off",
        "domyślny": "auto", "default": "auto",
        "niskie": "low", "niski": "low",
        "srednie": "medium", "średnie": "medium", "środkowy": "medium",
        "wysokie": "high", "wysoki": "high",
        "maksymalne": "max", "maksymalny": "max", "maxymalne": "max",
    }
    return aliases.get(s, s if s in LEVELS else "auto")


def model_family(model: str, provider: str = "") -> str:
    """Zwraca 'openai_reasoning' | 'anthropic' | 'qwen' | 'deepseek' | 'gemini' | 'generic'."""
    m = (model or "").lower()
    p = (provider or "").lower()
    if "claude" in m or "anthropic" in p:
        return "anthropic"
    if "qwen" in m:
        return "qwen"
    if "deepseek" in m or "deepseek" in p:
        return "deepseek"
    if "nemotron-3.5-super-vl-120b-a12b" in m or "nemotron-3.5-super-vl" in m:
        return "nvidia_nemotron_35_super_vl"
    if "nemotron-3-ultra-550b" in m or ("nemotron-3-ultra" in m and p in ("nvidia", "openai", "openai_compatible")):
        return "nvidia_nemotron_ultra"
    # Google Gemini: nazwa modelu, provider google/gemini, lub OpenRouter google/gemini-*
    if "gemini" in m or p in ("google", "gemini", "google-gemini") or m.startswith("google/"):
        return "gemini"
    # OpenAI reasoning: o1/o3/o4, gpt-5, gpt-oss with reasoning
    if any(k in m for k in ("o1", "o3", "o4", "gpt-5", "gpt-oss", "reasoner", "r1", "qwq")):
        return "openai_reasoning"
    return "generic"


def model_supports_xhigh(model: str) -> bool:
    m = (model or "").lower()
    # modele znane z poziomu xhigh (np. gpt-5.x, o4-mini w nowszych API)
    return any(k in m for k in ("gpt-5", "o4", "o3-pro"))


def effective_thinking_level(level: Any, model: str, provider: str = "", base_url: str = "") -> str:
    return coerce_thinking_level(level, get_model_thinking_capabilities(model, provider, base_url))["effective_level"]


def resolve_thinking_with_metadata(level: Any, model: str, provider: str = "", max_tokens: int = 4096, model_metadata: dict | None = None, base_url: str = "") -> dict[str, Any]:
    requested = normalize_level(level)
    caps = get_model_thinking_capabilities(model, provider, base_url, model_metadata)
    effective = coerce_thinking_level(requested, caps)["effective_level"]
    return {"requested": requested, "effective": effective, "capabilities": caps,
            "coerced": effective != requested, "family": model_family(model, provider),
            "extra_body": resolve_thinking(effective, model, provider, max_tokens=max_tokens, model_metadata=model_metadata, base_url=base_url)}


def _metadata_payload_style(meta: dict[str, Any], raw_params: set[str]) -> str | None:
    """Return the allowlisted payload style declared by endpoint metadata.

    ``None`` means metadata declares reasoning support through a style this
    client cannot build safely; callers must not claim verified support while
    silently sending ``reasoning_effort`` instead.
    """
    declared: set[str] = set(raw_params)
    for key in ("reasoning_parameter", "thinking_parameter"):
        value = meta.get(key)
        if isinstance(value, str) and value.strip():
            declared.add(value.strip().lower().rsplit(".", 1)[-1])
    for key in ("reasoning", "thinking"):
        info = meta.get(key)
        if isinstance(info, dict):
            value = info.get("parameter")
            if isinstance(value, str) and value.strip():
                declared.add(value.strip().lower().rsplit(".", 1)[-1])
    declared &= _REASONING_PARAMETER_KEYS
    if not declared:
        return "reasoning_effort"
    for style in ("reasoning_effort", "chat_template_kwargs", "thinking_budget", "enable_thinking"):
        if style in declared:
            return style
    return None


def _get_model_thinking_capabilities_unfiltered(model: str, provider: str = "", base_url: str = "", model_metadata: dict | None = None) -> dict[str, Any]:
    """Resolve capability by precedence: exact probe, explicit endpoint metadata, profile, non-reasoning, generic."""
    m = str(model or "").strip()
    p = str(provider or "").strip()
    endpoint = normalize_endpoint_url(base_url)
    override = _ENDPOINT_MODEL_OVERRIDES.get((endpoint, m))
    if override:
        state = override.get("state")
        if state == "rejected":
            return _generic_capabilities("rejected", "reasoning_param_rejected")
        if state in {"verified", "accepted_unverified"}:
            levels = list(override.get("allowed_levels") or ["auto"])
            if state == "accepted_unverified":
                return {"supported": True, "verified": False, "capability_state": "accepted_unverified",
                        "allowed_levels": levels, "default_level": "auto", "source": "fallback_generic",
                        "reason_code": "generic_fallback", "payload_style": override.get("payload_style", "reasoning_effort")}
            return {"supported": True, "verified": True, "capability_state": "verified", "allowed_levels": levels,
                    "default_level": override.get("default_level", "auto"), "source": "probe_verified",
                    "payload_style": override.get("payload_style", "reasoning_effort"),
                    "reason_code": override.get("reason_code", "subset")}

    meta = model_metadata if isinstance(model_metadata, dict) else {}
    params = meta.get("supported_parameters")
    reasoning_info = meta.get("reasoning") if isinstance(meta.get("reasoning"), dict) else {}
    thinking_info = meta.get("thinking") if isinstance(meta.get("thinking"), dict) else {}
    explicit_levels = (meta.get("supported_reasoning_levels") or meta.get("reasoning_levels") or
                       meta.get("thinking_levels") or meta.get("allowed_levels") or
                       reasoning_info.get("levels") or reasoning_info.get("supported_levels") or
                       thinking_info.get("levels") or thinking_info.get("supported_levels"))
    support_flag = meta.get("supports_reasoning")
    if support_flag is None: support_flag = meta.get("reasoning_supported")
    if support_flag is None: support_flag = meta.get("supports_thinking")
    if support_flag is None and "supported" in reasoning_info: support_flag = reasoning_info.get("supported")
    if support_flag is None and "enabled" in thinking_info: support_flag = thinking_info.get("enabled")
    raw_params = {str(x).strip().lower() for x in params if isinstance(x, str)} if isinstance(params, list) else set()
    reasoning_params = {"reasoning", "reasoning_effort", "thinking", "thinking_budget", "enable_thinking", "chat_template_kwargs", "thinkingconfig", "include_reasoning"}
    explicit = isinstance(explicit_levels, list)
    family = model_family(m, p)
    profiles = {
        "nvidia_nemotron_35_super_vl": ["auto", "off", "low", "high"],
        "nvidia_nemotron_ultra": ["auto", "off", "medium", "high"],
        "anthropic": ["auto", "off", "low", "medium", "high", "max"],
        "qwen": ["auto", "off", "low", "medium", "high", "max"],
        "gemini": ["auto", "off", "low", "medium", "high", "max"],
        "deepseek": ["auto", "off", "low", "medium", "high"],
        "openai_reasoning": (EFFORT_LEVELS_XHIGH[:] if model_supports_xhigh(m) else EFFORT_LEVELS_BASIC[:]),
    }
    profile_levels = profiles.get(family)
    payload_style = _metadata_payload_style(meta, raw_params)
    if explicit:
        cleaned = list(dict.fromkeys(str(x).strip().lower() for x in explicit_levels if isinstance(x, str) and str(x).strip().lower() in LEVELS))
        if cleaned:
            if payload_style is None:
                return _generic_capabilities("unknown", "generic_fallback", payload_style="none")
            if support_flag is False or (profile_levels and set(x for x in cleaned if x not in ("auto", "off")) != set(x for x in profile_levels if x not in ("auto", "off"))):
                return _generic_capabilities("unknown", "generic_fallback", payload_style=payload_style)
            levels = list(cleaned)
            if "auto" not in levels: levels.insert(0, "auto")
            if "off" not in levels: levels.insert(1 if levels[0] == "auto" else 0, "off")
            info_default = (meta.get("default_reasoning_level") or meta.get("default_level") or
                            reasoning_info.get("default_level") or thinking_info.get("default_level") or "auto")
            default = str(info_default).strip().lower()
            if default not in levels: default = "auto"
            return {"supported": True, "verified": True, "capability_state": "verified", "allowed_levels": levels,
                    "default_level": default, "source": "endpoint_metadata", "payload_style": payload_style,
                    "reason_code": "full" if len(levels) >= 5 else "subset"}
        return _generic_capabilities("unknown", "generic_fallback", payload_style=payload_style or "none")

    if support_flag is False:
        if profile_levels:
            return _generic_capabilities("unknown", "generic_fallback")
        return {"supported": False, "verified": False, "capability_state": "unsupported", "allowed_levels": ["off"],
                "default_level": "off", "source": "known_non_reasoning", "reason_code": "unsupported"}
    if support_flag is True or (raw_params & reasoning_params):
        # Parameter presence alone is not proof of accepted levels; retain a safe Auto default.
        return _generic_capabilities("accepted_unverified", "generic_fallback", payload_style=payload_style or "none")

    # Qwen4 probe evidence is scoped to one exact endpoint/model pair; do not
    # inherit the broad legacy Qwen family profile for sibling IDs or endpoints.
    if m.startswith("qwen/qwen4-"):
        return _generic_capabilities("unknown", "generic_fallback")

    if family == "generic" and _known_non_reasoning_model(m):
        return {"supported": False, "verified": False, "capability_state": "unsupported", "allowed_levels": ["off"],
                "default_level": "off", "source": "known_non_reasoning", "reason_code": "unsupported"}
    if profile_levels:
        default = "medium" if "medium" in profile_levels else ("low" if family == "nvidia_nemotron_35_super_vl" else "auto")
        return {"supported": True, "verified": True, "capability_state": "verified", "allowed_levels": profile_levels,
                "default_level": default, "source": "known_model_profile",
                "reason_code": "subset" if len(profile_levels) < 6 else "full"}
    return _generic_capabilities("unknown", "generic_fallback")


def get_model_thinking_capabilities(model: str, provider: str = "", base_url: str = "", model_metadata: dict | None = None) -> dict[str, Any]:
    caps = _get_model_thinking_capabilities_unfiltered(model, provider, base_url, model_metadata)
    return _apply_rejected_levels(caps, normalize_endpoint_url(base_url), str(model or "").strip())


def coerce_thinking_level(requested_level: Any, capabilities: dict) -> dict[str, Any]:
    caps = capabilities if isinstance(capabilities, dict) else {}
    allowed = caps.get("allowed_levels") if isinstance(caps.get("allowed_levels"), list) else ["off"]
    allowed = list(dict.fromkeys(normalize_level(x) for x in allowed if normalize_level(x) in LEVELS)) or ["off"]
    default = normalize_level(caps.get("default_level") or "auto")
    if default not in allowed: default = "auto" if "auto" in allowed else allowed[0]
    raw = str(requested_level or "auto").strip().lower()
    if raw == "unsupported":
        effective = "off" if "off" in allowed else default
    elif raw == "rejected":
        effective = "auto" if "auto" in allowed else default
    else:
        requested = normalize_level(requested_level)
        if requested == "max" and "max" not in allowed:
            choices = [x for x in ("low", "medium", "high") if x in allowed]
            effective = choices[-1] if choices else ("auto" if "auto" in allowed else default)
        elif requested in allowed:
            effective = requested
        else:
            effective = "auto" if "auto" in allowed else default
    requested = normalize_level(requested_level)
    return {"requested_level": requested, "effective_level": effective, "coerced": effective != requested}

def resolve_thinking(level: Any, model: str, provider: str = "", max_tokens: int = 4096, model_metadata: dict | None = None, base_url: str = "") -> dict[str, Any]:
    """Return a request-local reasoning payload for this exact endpoint/model."""
    caps = get_model_thinking_capabilities(model, provider, base_url, model_metadata)
    lv = coerce_thinking_level(level, caps)["effective_level"]
    if lv == "auto" or caps.get("supported") is False or caps.get("capability_state") == "rejected":
        return {}
    endpoint = normalize_endpoint_url(base_url)
    override = _ENDPOINT_MODEL_OVERRIDES.get((endpoint, str(model or "").strip()))
    if override and override.get("payload_style") == "reasoning_effort":
        value = "none" if lv == "off" else lv
        return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": value})
    if caps.get("source") in {"fallback_generic", "endpoint_metadata", "probe_verified"}:
        style = str(caps.get("payload_style") or "reasoning_effort")
        if style == "none":
            return {}
        if style == "chat_template_kwargs":
            nested = {"enable_thinking": lv != "off"}
            if lv != "off":
                nested["thinking_budget"] = min(BUDGET_MAP.get(lv, 4096), 38912)
            return filter_rejected_reasoning_payload(base_url, model, {"chat_template_kwargs": nested})
        if style == "thinking_budget":
            return filter_rejected_reasoning_payload(base_url, model, {"thinking_budget": 0 if lv == "off" else min(BUDGET_MAP.get(lv, 4096), 38912)})
        if style == "enable_thinking":
            return filter_rejected_reasoning_payload(base_url, model, {"enable_thinking": lv != "off"})
        value = "none" if lv == "off" else lv
        return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": value})
    fam = model_family(model, provider)
    if lv == "off":
        return {"reasoning_effort": "none"} if fam in ("nvidia_nemotron_ultra", "nvidia_nemotron_35_super_vl") else {}
    if fam == "anthropic":
        budget = min(BUDGET_MAP.get(lv, 4096), ANTHROPIC_MAX_BUDGET)
        if budget >= max_tokens: budget = max(1024, int(max_tokens * 0.75))
        return filter_rejected_reasoning_payload(base_url, model, {"thinking": {"type": "budget", "budget_tokens": budget}})
    if fam == "gemini":
        # Google's OpenAI-compatible endpoint rejects native thinkingConfig
        # with HTTP 400; it accepts reasoning_effort instead.
        if "generativelanguage.googleapis.com" in endpoint and "/openai" in endpoint:
            effort = {"low": "low", "medium": "medium", "high": "high", "max": "high"}.get(lv)
            return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": effort}) if effort else {}
        m = (model or "").lower()
        if "gemini-3" in m:
            return filter_rejected_reasoning_payload(base_url, model, {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": GEMINI_LEVEL_MAP.get(lv, "HIGH")}})
        return filter_rejected_reasoning_payload(base_url, model, {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": GEMINI_BUDGET_MAP.get(lv, 8192)}})
    if fam == "qwen":
        return filter_rejected_reasoning_payload(base_url, model, {"enable_thinking": True, "thinking_budget": min(BUDGET_MAP.get(lv, 4096), 38912)})
    if fam == "nvidia_nemotron_35_super_vl":
        effort = {"low": "low", "high": "high"}.get(lv)
        return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": effort}) if effort else {}
    if fam == "nvidia_nemotron_ultra":
        effort = {"medium": "medium", "high": "high"}.get(lv)
        return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": effort}) if effort else {}
    if fam == "deepseek":
        if "r1" in (model or "").lower() or "reasoner" in (model or "").lower():
            effort = EFFORT_MAP.get(lv, "high")
            return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": effort}) if effort else {}
        return filter_rejected_reasoning_payload(base_url, model, {"enable_thinking": True, "thinking_budget": BUDGET_MAP.get(lv, 4096)})
    if fam == "openai_reasoning":
        effort = EFFORT_MAP.get(lv, "high")
        if lv == "max" and model_supports_xhigh(model): effort = "xhigh"
        return filter_rejected_reasoning_payload(base_url, model, {"reasoning_effort": effort}) if effort else {}
    return {}

def capabilities(provider: str, model: str, base_url: str = "") -> dict[str, Any]:
    """Legacy UI capability view derived from the canonical endpoint/model contract."""
    caps = get_model_thinking_capabilities(model, provider, base_url)
    return {"supports": bool(caps.get("supported")), "mode": "effort" if caps.get("supported") else None,
            "levels": list(caps.get("allowed_levels") or ["off"])}

# --- okna kontekstu (przybliżone, bez fetchowania API) ---
DEFAULT_CONTEXT_WINDOW = 32768
_CONTEXT_WINDOWS = [
    # (substring modelu, okno tokenów)
    ("gpt-4o", 128000), ("gpt-4-turbo", 128000), ("gpt-4.1", 1000000), ("gpt-5", 400000),
    ("o1", 200000), ("o3", 200000), ("o4", 200000),
    ("claude", 200000),
    ("gemini-3", 1000000), ("gemini-2", 1000000), ("gemini-1.5", 1000000),
    ("qwen", 131072), ("deepseek", 64000),
    ("llama-3.3", 131072), ("llama-3.1", 131072), ("mistral-large", 128000),
    ("nemotron", 1000000), ("qwen3", 131072),
]


def context_window_for_model(model: str, default: int = DEFAULT_CONTEXT_WINDOW) -> int:
    m = (model or "").lower()
    for sub, w in _CONTEXT_WINDOWS:
        if sub in m:
            return w
    return default


def level_label(level: str) -> str:
    return normalize_level(level)
