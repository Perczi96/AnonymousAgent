# Anonymous Agent (Nemo) - app settings and persistence
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

APP_NAME = "Anonymous Agent"
AGENT_NAME = "Nemo"
DEFAULT_REINJECT_EVERY = 5

PROVIDER_STATS_FILE = "provider_stats.json"


def provider_stats_path(root: Path) -> Path:
    return root / "data" / PROVIDER_STATS_FILE


def load_provider_stats(root: Path) -> dict[str, Any]:
    path = provider_stats_path(root)
    if path.exists():
        try:
            stats=json.loads(path.read_text(encoding="utf-8"))
            from app.error_utils import sanitize_error
            changed=False
            if isinstance(stats,dict):
                for entry in stats.values():
                    if isinstance(entry,dict) and entry.get("last_error"):
                        safe=sanitize_error(entry.get("last_error"),500)
                        if safe!=entry.get("last_error"):entry["last_error"]=safe;changed=True
            if changed:save_provider_stats(root,stats)
            return stats if isinstance(stats,dict) else {}
        except Exception:
            pass
    return {}


def save_provider_stats(root: Path, stats: dict[str, Any]) -> None:
    path = provider_stats_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def record_provider_call(root: Path, provider: str, model: str, success: bool, latency_ms: int, error: str | None = None) -> None:
    """Zapisuje statystyki wywołania providera bez sekretów w last_error."""
    from app.error_utils import sanitize_error
    error = sanitize_error(error, 500) if error else None
    stats = load_provider_stats(root)
    key = f"{provider}:{model}"
    if key not in stats:
        stats[key] = {"calls": 0, "errors": 0, "total_latency_ms": 0, "avg_latency_ms": 0, "last_error": None, "last_used": None}
    entry = stats[key]
    entry["calls"] = entry.get("calls", 0) + 1
    if not success:
        entry["errors"] = entry.get("errors", 0) + 1
        entry["last_error"] = error
    entry["total_latency_ms"] = entry.get("total_latency_ms", 0) + latency_ms
    entry["avg_latency_ms"] = entry["total_latency_ms"] // entry["calls"]
    entry["last_used"] = time.time()
    save_provider_stats(root, stats)


def clear_provider_stats(root: Path) -> None:
    path = provider_stats_path(root)
    if path.exists():
        path.unlink()


def default_settings() -> dict[str, Any]:
    return {
        "ui_language": "pl",  # pl | en
        "ui_window_mode": "app",  # app = dedicated --app window | tab = normal browser tab
        "onboarding_completed": False,
        "onboarding_status": "pending",  # pending | completed | skipped
        "custom_system_prompt": "",
        "system_prompt_enabled": True,
        "reinject_every": DEFAULT_REINJECT_EVERY,
        "default_thinking_level": "off",
        "max_tool_calls_per_task": 30,
        "ask_before_risky": False,  # domyślnie wyłączone; w trybie pełnym użytkownik sam decyduje
        "default_access_mode": "workspace",  # workspace | full
        "exact_mode": False,  # ETAP 2: Tryb dokładny (Plan + Weryfikacja) - domyślnie WYŁĄCZONY
        "enable_clipboard_tool": False,  # explicit opt-in so base KV-cache prefix stays at 36 tools
        "vision_mode": "auto",
        "vision_models": [],
        "llm": {
            "provider": "openai",
            "base_url": "",
            "api_key": "",
            "model": "",
            "temperature": 0.7,
            "max_tokens": 4096,
            "timeout": 180,
            "context_window": 0,  # 0 = auto (domyślny dla modelu)
            "fallback_models": [],  # lista zapasowych: [{provider, base_url, model, api_key}]
            "compress_max_messages": 120,
            "compress_keep_last": 18,
            "compress_token_budget": 30000,
            "compress_auto_enabled": True,
            "fallback_chain": {  # ETAP 2: łańcuch fallbacków z profili providerów
                "enabled": True,
                "fallback_1": {"profile_id": "", "model": ""},
                "fallback_2": {"profile_id": "", "model": ""},
                "fallback_3": {"profile_id": "", "model": ""},
            },
        },
        "provider_profiles": {},
        "providers": [],
        "browser": {
            "show_window": False,
            "search_provider": "duckduckgo",
        },
        "allow_browser_session_storage_read": False,
        "site_filter": {"mode": "off", "domains": []},
        "browser_engine": "cdp",
        "browser_bidi_browser": "firefox",
        "browser_bidi_port": 9223,
        "tor_browser_path": "",
        "mcp_servers": [],
        "mcp_mode": "lazy",  # lazy = on-demand, always = full schema injection
        "app_network": {"port": 8765, "lan_enabled": False, "pin_hash": "", "pin_salt": "", "notify_browser": True, "notify_sound": False},
    }


class AppSettings:
    def __init__(self, path: Path):
        self.path = path
        self.data = default_settings()
        self.load()

    def load(self) -> None:
        from app.storage_safety import safe_load_json

        if self.path.exists():
            try:
                loaded = safe_load_json(
                    self.path,
                    lambda: None,
                    sensitive=True,
                    validator=lambda d: isinstance(d, dict),
                )
                if isinstance(loaded, dict):
                    merged = default_settings()
                    merged.update({k: v for k, v in loaded.items() if k not in ("providers", "llm", "browser", "app_network")})
                    if isinstance(loaded.get("llm"), dict):
                        merged["llm"].update(loaded["llm"])
                    if isinstance(loaded.get("browser"), dict):
                        merged["browser"].update(loaded["browser"])
                    if isinstance(loaded.get("app_network"), dict):
                        merged["app_network"].update(loaded["app_network"])
                    if isinstance(loaded.get("providers"), list):
                        merged["providers"] = loaded["providers"]
                    profiles = loaded.get("provider_profiles")
                    merged["provider_profiles"] = profiles if isinstance(profiles, dict) else {}
                    migration_needed = not isinstance(profiles, dict)
                    # Normalize the retired Pollinations endpoint while preserving its key/model.
                    for pid, profile in merged["provider_profiles"].items():
                        if isinstance(profile, dict) and pid == "pollinations" and profile.get("base_url") == "https://text.pollinations.ai/openai":
                            profile["base_url"] = "https://gen.pollinations.ai/v1"
                            migration_needed = True
                    active = merged.get("provider") if isinstance(merged.get("provider"), dict) else {}
                    active_id = str(active.get("template") or "openai_compatible")
                    if active_id == "pollinations" and active.get("base_url") == "https://text.pollinations.ai/openai":
                        active["base_url"] = "https://gen.pollinations.ai/v1"
                        if merged.get("llm", {}).get("base_url") == "https://text.pollinations.ai/openai":
                            merged["llm"]["base_url"] = "https://gen.pollinations.ai/v1"
                        migration_needed = True
                    # Migration: preserve the existing active provider/API key in its profile.
                    if active and active_id not in merged["provider_profiles"]:
                        llm = merged.get("llm") or {}
                        profile = dict(active)
                        for k in ("base_url", "api_key", "model", "temperature", "max_tokens", "timeout", "context_window"):
                            if (k not in profile or profile.get(k) in (None, "")) and llm.get(k) not in (None, ""):
                                profile[k] = llm[k]
                        profile["template"] = active_id
                        if active_id == "pollinations" and profile.get("base_url") == "https://text.pollinations.ai/openai":
                            profile["base_url"] = "https://gen.pollinations.ai/v1"
                        merged["provider_profiles"][active_id] = profile
                        migration_needed = True
                    if merged.get("ui_window_mode") not in ("app", "tab"):
                        merged["ui_window_mode"] = "app"
                        migration_needed = True
                    self.data = merged
                    if migration_needed:
                        self.save()
            except Exception:
                pass

    def save(self) -> None:
        from app.storage_safety import atomic_write_json

        atomic_write_json(
            self.path,
            self.data,
            mode=0o600,
            keep_backup=True,
            fsync_dir=True,
            validator=lambda d: isinstance(d, dict),
        )

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()

    def llm_settings(self) -> dict[str, Any]:
        return dict(self.data.get("llm") or {})

    def set_llm(self, patch: dict[str, Any]) -> None:
        llm = self.llm_settings()
        for k, v in patch.items():
            llm[k] = v
        self.data["llm"] = llm
        self.save()


def new_session_id() -> str:
    return uuid.uuid4().hex[:12]
