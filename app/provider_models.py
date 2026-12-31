import asyncio
import hashlib
import json
from urllib.parse import urlsplit, urlunsplit
from typing import Any

import httpx

_MODEL_METADATA_CACHE: dict[Any, dict[str, dict[str, Any]]] = {}


def _profile_fingerprint(api_key: str = "") -> str:
    key = str(api_key or "").strip()
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16] if key else "no-key"


def _metadata_cache_key(base_url: str, api_key: str = "") -> tuple[str, str]:
    return (_normalize_endpoint(base_url), _profile_fingerprint(api_key))


def _normalize_endpoint(base_url: str) -> str:
    try:
        p = urlsplit(str(base_url or "").strip()); scheme = p.scheme.lower(); host = (p.hostname or "").lower(); port = p.port
        if ":" in host and not host.startswith("["): host = f"[{host}]"
        if port and not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)): host += f":{port}"
        return urlunsplit((scheme, host, p.path.rstrip("/"), "", ""))
    except Exception:
        return str(base_url or "").strip().rstrip("/")

def normalize_model_id(base_url: str, model: str) -> str:
    value = str(model or "").strip()
    try:
        host = (urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except Exception:
        host = ""
    if host == "generativelanguage.googleapis.com" and value.startswith("models/"):
        return value[len("models/"):]
    return value


def _safe_model_capability_metadata(item: dict[str, Any]) -> dict[str, Any]:
    allowed = ("supported_parameters", "supported_reasoning_levels", "reasoning_levels", "thinking_levels", "allowed_levels", "default_reasoning_level", "default_level", "supports_reasoning", "reasoning_supported", "supports_thinking", "reasoning_parameter", "thinking_parameter", "modalities", "input_modalities", "output_modalities", "model_type", "type", "supports_tools")
    out = {k: item[k] for k in allowed if k in item}
    nested_allowed = ("supported", "enabled", "levels", "supported_levels", "default_level", "parameter")
    for key in ("reasoning", "thinking"):
        value = item.get(key)
        if isinstance(value, dict):
            safe = {k: value[k] for k in nested_allowed if k in value}
            if safe: out[key] = safe
    return out


async def fetch_provider_models(base_url: str, api_key: str = "") -> list[str]:
    base = (base_url or "").strip().rstrip("/")
    cache_key = _metadata_cache_key(base, api_key)
    if not base:
        return []
    url = base + "/models"
    headers = {"Accept": "application/json"}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        from app.core.http import create_async_http_client

        async with create_async_http_client(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        # A failed refresh must not keep serving stale capability metadata
        # for this exact endpoint/profile.
        _MODEL_METADATA_CACHE.pop(cache_key, None)
        return []
    models = []
    metadata: dict[str, dict[str, Any]] = {}
    if isinstance(data, dict):
        items = data.get("data") or data.get("models") or []
        if isinstance(items, list):
            for it in items:
                if isinstance(it, str):
                    models.append(normalize_model_id(base, it))
                elif isinstance(it, dict):
                    mid = it.get("id") or it.get("name") or it.get("model")
                    if isinstance(mid, str) and mid.strip():
                        model_id = normalize_model_id(base, mid)
                        models.append(model_id)
                        metadata[model_id] = _safe_model_capability_metadata(it)
    elif isinstance(data, list):
        for it in data:
            if isinstance(it, str):
                models.append(normalize_model_id(base, it))
            elif isinstance(it, dict):
                mid = it.get("id") or it.get("name") or it.get("model")
                if isinstance(mid, str) and mid.strip():
                    model_id = normalize_model_id(base, mid)
                    models.append(model_id)
                    metadata[model_id] = _safe_model_capability_metadata(it)
    _MODEL_METADATA_CACHE[cache_key] = metadata
    # de-dup preserve order
    seen = set()
    out = []
    for m in models:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out



def _cached_metadata_for(base_url: str, api_key: str = "") -> dict[str, dict[str, Any]]:
    endpoint = _normalize_endpoint(base_url)
    exact = _MODEL_METADATA_CACHE.get(_metadata_cache_key(base_url, api_key))
    if isinstance(exact, dict):
        return exact
    if str(api_key or "").strip():
        return {}
    # Callers without a profile key (for example the capability endpoint,
    # which receives only model/provider/base_url) may read allowlisted,
    # non-secret metadata already fetched for this endpoint. Legacy string
    # keys are accepted for tests and older in-process state.
    legacy = _MODEL_METADATA_CACHE.get(endpoint)
    if isinstance(legacy, dict):
        return legacy
    for key, value in _MODEL_METADATA_CACHE.items():
        if isinstance(key, tuple) and key and key[0] == endpoint and isinstance(value, dict):
            return value
    return {}


def get_cached_model_metadata(base_url: str, model: str, api_key: str = "") -> dict[str, Any]:
    """Return only allowlisted capability metadata cached from the last /models fetch."""
    value = _cached_metadata_for(base_url, api_key).get(str(model or "").strip())
    return dict(value) if isinstance(value, dict) else {}


def get_cached_models_metadata(base_url: str, api_key: str = "") -> dict[str, dict[str, Any]]:
    """Return allowlisted model metadata for chat-topbar modality filtering only."""
    values = _cached_metadata_for(base_url, api_key)
    return {str(model): dict(meta) for model, meta in values.items() if isinstance(meta, dict)}

