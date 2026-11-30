"""Presety 1-klik: profile ustawień zapisywane w data/presets.json.

CRUD + 3 startowe presety (tworzone tylko gdy plik nie istnieje —
NIE nadpisują bieżących ustawień użytkownika).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

PRESET_FIELDS = ("provider", "model", "reasoning_level", "temperature", "max_tokens",
                 "timeout", "system_instruction", "instruction_repeat_every",
                 "access_level", "ask_before_risky", "fallback_models")

DEFAULT_PRESETS = [
    {
        "name": "Szybki czat",
        "provider": "openai", "model": "", "reasoning_level": "auto",
        "temperature": 0.7, "max_tokens": 4096, "timeout": 120,
        "system_instruction": "", "instruction_repeat_every": 5,
        "access_level": "workspace", "ask_before_risky": True, "fallback_models": [],
    },
    {
        "name": "Research / Przeglądarka",
        "provider": "openai", "model": "", "reasoning_level": "medium",
        "temperature": 0.3, "max_tokens": 8192, "timeout": 300,
        "system_instruction": "Rób dokładny research: cytuj źródła, weryfikuj fakty, używaj przeglądarki.",
        "instruction_repeat_every": 5, "access_level": "workspace",
        "ask_before_risky": True, "fallback_models": [],
    },
    {
        "name": "Koder",
        "provider": "openai", "model": "", "reasoning_level": "high",
        "temperature": 0.2, "max_tokens": 8192, "timeout": 600,
        "system_instruction": "Pisz czysty, bezpieczny kod. Zawsze pokazuj pełne pliki, testuj zmiany, nie usuwaj danych użytkownika.",
        "instruction_repeat_every": 5, "access_level": "workspace",
        "ask_before_risky": True, "fallback_models": [],
    },
]


def presets_path(root: Path) -> Path:
    return root / "data" / "presets.json"


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load_presets(root: Path, current_llm: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    path = presets_path(root)
    if not path.exists():
        # startowe presety dopasowane do obecnej konfiguracji (model z bieżących ustawień)
        base_model = ((current_llm or {}).get("model") or "")
        base_provider = ((current_llm or {}).get("provider") or "openai")
        presets = []
        for p in DEFAULT_PRESETS:
            q = dict(p)
            if not q.get("model"):
                q["model"] = base_model
            if not q.get("provider"):
                q["provider"] = base_provider
            q["created_at"] = time.time()
            presets.append(q)
        _write(path, presets)
        return presets
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_presets(root: Path, presets: list[dict[str, Any]]) -> None:
    _write(presets_path(root), presets)


def upsert_preset(root: Path, preset: dict[str, Any]) -> dict[str, Any]:
    presets = load_presets(root)
    name = (preset.get("name") or "").strip()
    if not name:
        raise ValueError("preset name required")
    clean = {k: preset.get(k) for k in PRESET_FIELDS}
    clean["name"] = name
    clean["updated_at"] = time.time()
    for i, p in enumerate(presets):
        if p.get("name") == name:
            clean.setdefault("created_at", p.get("created_at", time.time()))
            presets[i] = clean
            save_presets(root, presets)
            return clean
    clean["created_at"] = time.time()
    presets.append(clean)
    save_presets(root, presets)
    return clean


def delete_preset(root: Path, name: str) -> bool:
    presets = load_presets(root)
    new = [p for p in presets if p.get("name") != name]
    if len(new) == len(presets):
        return False
    save_presets(root, new)
    return True


def preset_to_settings(preset: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Mapuje preset na strukturę settings_store.data (nie rusza innych kluczy)."""
    out = dict(current)
    llm = dict(out.get("llm") or {})
    if preset.get("provider"):
        llm["provider"] = preset["provider"]
    if preset.get("model"):
        llm["model"] = preset["model"]
    if preset.get("temperature") is not None:
        llm["temperature"] = preset["temperature"]
    if preset.get("max_tokens") is not None:
        llm["max_tokens"] = preset["max_tokens"]
    if preset.get("timeout") is not None:
        llm["timeout"] = preset["timeout"]
    if "fallback_models" in preset:
        llm["fallback_models"] = preset["fallback_models"]
    out["llm"] = llm
    if preset.get("reasoning_level"):
        out["default_thinking_level"] = preset["reasoning_level"]
    if preset.get("system_instruction") is not None:
        out["custom_system_prompt"] = preset["system_instruction"]
    if preset.get("instruction_repeat_every") is not None:
        out["reinject_every"] = preset["instruction_repeat_every"]
    if preset.get("access_level"):
        out["default_access_mode"] = preset["access_level"]
    if preset.get("ask_before_risky") is not None:
        out["ask_before_risky"] = bool(preset["ask_before_risky"])
    return out
