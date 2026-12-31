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


def effective_thinking_level(level: Any, model: str, provider: str = "") -> str:
    requested = normalize_level(level)
    family = model_family(model, provider)
    if family == "nvidia_nemotron_35_super_vl" and requested == "medium":
        return "low"
    if requested == "max" and family == "nvidia_nemotron_35_super_vl":
        return "high"
    return requested


def resolve_thinking_with_metadata(level: Any, model: str, provider: str = "", max_tokens: int = 4096, base_url: str = "") -> dict[str, Any]:
    requested = normalize_level(level)
    effective = effective_thinking_level(requested, model, provider)
    return {"requested": requested, "effective": effective,
            "family": model_family(model, provider),
            "extra_body": resolve_thinking(effective, model, provider, max_tokens=max_tokens, base_url=base_url)}


def resolve_thinking(level: Any, model: str, provider: str = "", max_tokens: int = 4096, base_url: str = "") -> dict[str, Any]:
    """Zwraca extra_body do wstrzyknięcia w request LLM dla danego poziomu+modelu.

    Dla poziomu 'auto' oraz modeli bez wsparcia reasoning zwraca {} (NIE wysyłamy
    żadnego parametru, żeby uniknąć błędów 400)."""
    lv = normalize_level(level)
    fam = model_family(model, provider)
    if lv == "auto":
        return {}
    if lv == "off":
        # NVIDIA Nemotron exposes an explicit "none" mode; it disables reasoning
        # rather than enabling hidden thinking. Other families receive no field.
        return {"reasoning_effort": "none"} if fam in ("nvidia_nemotron_ultra", "nvidia_nemotron_35_super_vl") else {}
    if fam == "anthropic":
        budget = min(BUDGET_MAP.get(lv, 4096), ANTHROPIC_MAX_BUDGET)
        if budget >= max_tokens:
            budget = max(1024, int(max_tokens * 0.75))
        return {"thinking": {"type": "budget", "budget_tokens": budget}}
    if fam == "gemini":
        # Google's OpenAI-compatible endpoint rejects native thinkingConfig
        # with HTTP 400; it accepts reasoning_effort instead.
        endpoint = str(base_url or "").lower()
        if "generativelanguage.googleapis.com" in endpoint and "/openai" in endpoint:
            effort = {"low": "low", "medium": "medium", "high": "high", "max": "high"}.get(lv)
            return {"reasoning_effort": effort} if effort else {}
        m = (model or "").lower()
        if "gemini-3" in m:
            # gemini-3: thinkingLevel zamiast budżetu (unika 400)
            return {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": GEMINI_LEVEL_MAP.get(lv, "HIGH")}}
        budget = GEMINI_BUDGET_MAP.get(lv, 8192)
        return {"thinkingConfig": {"includeThoughts": True, "thinkingBudget": budget}}
    if fam == "qwen":
        return {"enable_thinking": True, "thinking_budget": min(BUDGET_MAP.get(lv, 4096), 38912)}
    if fam == "nvidia_nemotron_35_super_vl":
        # NVIDIA hosted API: none/low/high; medium maps to low (closest supported mode).
        effort = {"off": "none", "low": "low", "medium": "low", "high": "high", "max": "high"}.get(lv)
        return {"reasoning_effort": effort} if effort else {}
    if fam == "nvidia_nemotron_ultra":
        if lv == "low":
            # NVIDIA hosted API for this family documents none/medium/high.
            return {"reasoning_effort": "medium"}
        if lv == "medium": return {"reasoning_effort": "medium"}
        if lv in ("high", "max"): return {"reasoning_effort": "high"}
        return {"reasoning_effort": "none"}
    if fam == "deepseek":
        if "r1" in (model or "").lower() or "reasoner" in (model or "").lower():
            return {"reasoning_effort": EFFORT_MAP.get(lv, "high")}
        return {"enable_thinking": True, "thinking_budget": BUDGET_MAP.get(lv, 4096)}
    if fam == "generic":
        # model nieznany/z bez reasoning — nie wysyłamy parametru, żeby nie było 400
        return {}
    # openai_reasoning -> reasoning_effort
    effort = EFFORT_MAP.get(lv, "high")
    if lv == "max" and model_supports_xhigh(model):
        effort = "xhigh"
    return {"reasoning_effort": effort}


def capabilities(provider: str, model: str) -> dict[str, Any]:
    """Możliwości modelu dla UI: czy wspiera poziomy myślenia i jakie."""
    fam = model_family(model, provider)
    if fam == "gemini":
        mode = "level" if "gemini-3" in (model or "").lower() else "budget"
        return {"supports": True, "mode": mode, "levels": ["auto", "off", "low", "medium", "high", "max"]}
    if fam == "anthropic":
        return {"supports": True, "mode": "budget", "levels": ["auto", "off", "low", "medium", "high", "max"]}
    if fam == "qwen":
        return {"supports": True, "mode": "budget", "levels": ["auto", "off", "low", "medium", "high", "max"]}
    if fam == "nvidia_nemotron_35_super_vl":
        return {"supports": True, "mode": "effort", "levels": ["auto", "off", "low", "medium", "high"]}
    if fam == "nvidia_nemotron_ultra":
        return {"supports": True, "mode": "effort", "levels": ["auto", "off", "low", "medium", "high", "max"]}
    if fam == "deepseek":
        r1 = "r1" in (model or "").lower() or "reasoner" in (model or "").lower()
        return {"supports": True, "mode": "effort", "levels": EFFORT_LEVELS_XHIGH if r1 else ["auto", "off", "low", "medium", "high"]}
    if fam == "openai_reasoning":
        return {"supports": True, "mode": "effort",
                "levels": EFFORT_LEVELS_XHIGH if model_supports_xhigh(model) else EFFORT_LEVELS_BASIC}
    return {"supports": False, "mode": None, "levels": ["auto", "off"]}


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
