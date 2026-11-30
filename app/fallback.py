"""Fallback modelu: gdy główny model zwróci błąd, spróbuj modele zapasowe z łańcucha.

Konfiguracja w ustawieniach LLM:
- llm.fallback_models = [{provider, base_url, model, api_key}, ...] (legacy)
- llm.fallback_chain = {enabled: true, fallback_1: {profile_id, model}, fallback_2: {...}, fallback_3: {...}}
  - profile_id odnosi się do provider_profiles (każdy profil ma własny base_url, api_key, domyślny model)
  - model = "" oznacza użyj domyślnego modelu z profilu
Lekki moduł, bez nowych zależności.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional


def fallback_model_from_config(llm_config: dict[str, Any] | None) -> str | None:
    llm = llm_config or {}
    m = (llm.get("fallback_model") or "").strip()
    return m or None


def fallback_models_from_config(llm_config: dict[str, Any] | None, provider_profiles: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Lista modeli zapasowych w kolejności:
    1. llm.fallback_chain (nowy format: wybrane profile providerów)
    2. llm.fallback_models (legacy lista)
    3. llm.fallback_model (legacy pojedynczy)
    
    provider_profiles: dict {profile_id: {template, base_url, api_key, model, ...}}
    """
    llm = llm_config or {}
    profiles = provider_profiles or {}
    out: list[dict[str, Any]] = []
    
    # 1. Nowy format: fallback_chain z profili
    chain = llm.get("fallback_chain")
    if isinstance(chain, dict) and chain.get("enabled", True):
        for key in ("fallback_1", "fallback_2", "fallback_3"):
            fb = chain.get(key)
            if isinstance(fb, dict):
                profile_id = (fb.get("profile_id") or "").strip()
                model_override = (fb.get("model") or "").strip()
                if profile_id and profile_id in profiles:
                    profile = profiles[profile_id]
                    out.append({
                        "provider": (profile.get("template") or profile.get("provider") or "openai").strip(),
                        "base_url": (profile.get("base_url") or "").strip(),
                        "model": model_override or (profile.get("model") or "").strip(),
                        "api_key": (profile.get("api_key") or "").strip(),
                        "timeout": profile.get("timeout"),
                        "context_window": profile.get("context_window"),
                        "temperature": profile.get("temperature"),
                        "max_tokens": profile.get("max_tokens"),
                        "_source": f"chain:{key}:{profile_id}",
                    })
    
    # 2. Legacy: fallback_models
    raw = llm.get("fallback_models")
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and (item.get("model") or "").strip():
                out.append({
                    "provider": (item.get("provider") or llm.get("provider") or "openai").strip(),
                    "base_url": (item.get("base_url") or llm.get("base_url") or "").strip(),
                    "model": (item.get("model") or "").strip(),
                    "api_key": (item.get("api_key") or llm.get("api_key") or "").strip(),
                    "_source": "legacy:fallback_models",
                })
    
    # 3. Legacy: fallback_model (pojedynczy)
    legacy = fallback_model_from_config(llm)
    if legacy and not any(f["model"] == legacy for f in out):
        out.append({"provider": (llm.get("provider") or "openai").strip(),
                    "base_url": (llm.get("base_url") or "").strip(),
                    "model": legacy,
                    "api_key": (llm.get("api_key") or "").strip(),
                    "_source": "legacy:fallback_model"})
    
    return out


def is_retryable_error(exc: BaseException) -> bool:
    """Classify transient errors for bounded retries; permanent errors go to fallback or fail fast."""
    msg = str(exc).lower()
    # Permanent credential/model/request/quota errors should not enter retry loops.
    if any(code in msg for code in ("401", "unauthorized", "invalid api key", "authentication", "404", "not found", "400", "bad request", "invalid parameter", "unsupported parameter", "insufficient", "quota", "credit", "billing")):
        return False
    name = type(exc).__name__.lower()
    if name in ("timeouterror", "asynctimeouterror", "connectionerror", "ratelimiterror"):
        return True
    retry_markers = ("timeout", "timed out", "rate limit", "429", "500", "502", "503", "504",
                     "overloaded", "unavailable", "connection", "reset by peer", "eof",
                     "empty response", "no response", "invalid response")
    return any(k in msg for k in retry_markers)


async def ask_with_fallback_chain(
    ask: Callable[..., Awaitable[Any]],
    fallback_asks: list[Callable[..., Awaitable[Any]]],
    fallback_names: list[str],
    *args: Any,
    on_fallback: Optional[Callable[[str, str], None]] = None,
    **kwargs: Any,
) -> Any:
    """Wywołaj ask(*args, **kwargs); przy błędzie retrywalnym przejdź przez cały łańcuch fallbacków.
    
    Args:
        ask: funkcja głównego modelu
        fallback_asks: lista funkcji pytających modele zapasowe (w kolejności)
        fallback_names: nazwy modeli zapasowych (dla logowania/UI)
        on_fallback: callback(error_msg, fallback_name) wywoływany przy przełączeniu
    """
    try:
        return await ask(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        if not fallback_asks:
            raise
        
        last_exc = exc
        for fb_ask, fb_name in zip(fallback_asks, fallback_names):
            try:
                if on_fallback:
                    try:
                        on_fallback(str(last_exc), fb_name)
                    except Exception:
                        pass
                return await fb_ask(*args, **kwargs)
            except Exception as fb_exc:  # noqa: BLE001
                last_exc = fb_exc
                # Each configured fallback is tried once, including permanent
                # credential/model/request errors, then the last error is returned.
        # żaden nie zadziałał - rzuć ostatni błąd
        raise last_exc


async def ask_with_fallback(
    ask: Callable[..., Awaitable[Any]],
    fallback_ask: Callable[..., Awaitable[Any]] | None,
    *args: Any,
    on_fallback: Optional[Callable[[str], None]] = None,
    **kwargs: Any,
) -> Any:
    """Legacy wrapper dla kompatybilności wstecznej - tylko 1 fallback."""
    if fallback_ask is None:
        try:
            return await ask(*args, **kwargs)
        except Exception:
            raise
    return await ask_with_fallback_chain(ask, [fallback_ask], ["fallback"], *args, 
                                          on_fallback=lambda e, n: on_fallback(e) if on_fallback else None,
                                          **kwargs)
