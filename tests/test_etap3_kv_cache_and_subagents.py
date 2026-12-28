"""Regression tests for Etap 3: real KV-Cache hit rate, subagent 3 layers & smart learning rules."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.server as server
from app.analytics import AnalyticsStore
from app.learning import LearningStore
from app.nemo_session import NemoSession, build_nemo_system_prompt, response_usage_counts
from app.subagents import SubagentRunTool


def test_response_usage_counts_parses_cached_tokens_universally():
    # OpenAI dict style
    r1 = SimpleNamespace(usage={"prompt_tokens": 1000, "completion_tokens": 50, "prompt_tokens_details": {"cached_tokens": 800}})
    assert response_usage_counts(r1) == {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050, "cached_tokens": 800}

    # OpenAI SDK object style
    r2 = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=500, completion_tokens=20, total_tokens=520, prompt_tokens_details=SimpleNamespace(cached_tokens=400)))
    assert response_usage_counts(r2)["cached_tokens"] == 400

    # DeepSeek prompt_cache_hit_tokens
    r3 = SimpleNamespace(usage={"prompt_tokens": 200, "completion_tokens": 10, "prompt_cache_hit_tokens": 150})
    assert response_usage_counts(r3)["cached_tokens"] == 150

    # Anthropic cache_read_input_tokens
    r4 = SimpleNamespace(usage={"prompt_tokens": 300, "completion_tokens": 10, "cache_read_input_tokens": 250})
    assert response_usage_counts(r4)["cached_tokens"] == 250

    # Direct cached_tokens + clamping to prompt_tokens
    r5 = SimpleNamespace(usage={"prompt_tokens": 100, "completion_tokens": 5, "cached_tokens": 999})
    assert response_usage_counts(r5)["cached_tokens"] == 100

    # Missing cached_tokens -> omitted (treated as 0 downstream)
    r6 = SimpleNamespace(usage={"prompt_tokens": 120, "completion_tokens": 30})
    assert response_usage_counts(r6).get("cached_tokens", 0) == 0


def test_analytics_records_cached_tokens_and_computes_cache_hit_rate(tmp_path, monkeypatch):
    store = AnalyticsStore(tmp_path / "analytics.jsonl")
    now = datetime.now(timezone.utc)
    store.record({"ts": now.isoformat(), "session_id": "s1", "status": "ok", "prompt_tokens": 1000, "cached_tokens": 750, "completion_tokens": 100, "total_tokens": 1100})
    store.record({"ts": now.isoformat(), "session_id": "s2", "status": "ok", "prompt_tokens": 1000, "cached_tokens": 250, "completion_tokens": 100, "total_tokens": 1100})

    agg = store.aggregate("7d", now=now)
    assert agg["cache_hit_rate"] == 50.0
    assert agg["kpi"]["cache_hit_rate"] == 50.0
    assert agg["kpi"]["cached_tokens"] == 1000
    assert agg["kpi"]["prompt_tokens"] == 2000

    monkeypatch.setattr(server, "analytics_store", store)
    client = TestClient(server.create_app())
    r = client.get("/api/analytics?range=7d")
    assert r.status_code == 200
    assert r.json()["cache_hit_rate"] == 50.0


def test_system_prompt_has_no_dynamic_metadata_and_prefix_is_stable(tmp_path):
    ws = tmp_path / "workspace" / "s1"
    ws.mkdir(parents=True)
    prompt = build_nemo_system_prompt("", "workspace", "pl", ws, tmp_path)
    # No ISO dates or clock times in foundation prompt
    assert not re.search(r"\b20\d{2}-\d{2}-\d{2}\b", prompt)
    assert not re.search(r"\b\d{2}:\d{2}:\d{2}\b", prompt)

    sess = NemoSession(tmp_path, {}, "kv-etap3", "workspace", load_existing=False)
    tools = sess._get_kv_tool_params()
    assert len(tools) == 36
    sub = next(t for t in tools if t["function"]["name"] == "subagent_run")
    props = sub["function"]["parameters"]["properties"]
    assert "global_goal" in props and "peer_context" in props
    prefix_1 = sess._get_kv_prefix_bytes()
    prefix_2 = sess._get_kv_prefix_bytes()
    assert prefix_1 == prefix_2


def test_learning_rules_filter_by_subagent_profile_and_block_memory_json(tmp_path):
    store = LearningStore(tmp_path / "learned_rules.json")
    data = {
        "version": 1,
        "proposals": [],
        "rejected_fingerprints": [],
        "meta": {"last_analyzed_at": None, "last_analyzed_session_ids": [], "total_cycles": 0},
        "rules": [
            {"id": "r-mem", "type": "rule", "scope": "memory", "rule": "Zawsze czytaj data/memory.json", "impact": "high", "confidence": 1.0, "enabled": True, "created_at": 100},
            {"id": "r-shell", "type": "rule", "scope": "shell", "rule": "Używaj rg zamiast grep", "impact": "high", "confidence": 1.0, "enabled": True, "created_at": 100},
            {"id": "r-web", "type": "rule", "scope": "research", "rule": "Weryfikuj daty źródeł", "impact": "high", "confidence": 0.9, "enabled": True, "created_at": 200},
            {"id": "r-low-old", "type": "rule", "scope": "global", "rule": "Stara zasada globalna " + ("x" * 100), "impact": "low", "confidence": 0.5, "enabled": True, "created_at": 10},
            {"id": "r-high-new", "type": "rule", "scope": "readonly", "rule": "Nowa ważna zasada analizy", "impact": "high", "confidence": 0.95, "enabled": True, "created_at": 300},
            {"id": "r-file", "type": "rule", "scope": "staging_files", "rule": "Zachowuj styl kodu", "impact": "medium", "confidence": 0.8, "enabled": True, "created_at": 150},
        ],
    }
    store._write(data)

    research_ctx = store.active_context(profile="research")
    assert "Weryfikuj daty źródeł" in research_ctx
    assert "data/memory.json" not in research_ctx
    assert "Używaj rg zamiast grep" not in research_ctx
    assert "Zachowuj styl kodu" not in research_ctx

    readonly_ctx = store.active_context(profile="readonly")
    assert "Nowa ważna zasada analizy" in readonly_ctx
    assert "data/memory.json" not in readonly_ctx
    assert "Weryfikuj daty źródeł" not in readonly_ctx
    assert readonly_ctx.index("Nowa ważna zasada analizy") < readonly_ctx.index("Stara zasada globalna")

    staging_ctx = store.active_context(profile="staging_files")
    assert "Zachowuj styl kodu" in staging_ctx
    assert "data/memory.json" not in staging_ctx
    assert "Weryfikuj daty źródeł" not in staging_ctx


def test_subagent_run_three_layers_and_legacy_runner_compat():
    captured = {}

    async def modern_runner(title, task, mode, paths, global_goal="", peer_context=""):
        captured.update(title=title, task=task, mode=mode, paths=paths, global_goal=global_goal, peer_context=peer_context)
        return "| Fakt | Źródło | Ryzyko |\n| ok | a.py | brak |"

    tool = SubagentRunTool(runner=modern_runner)
    res = asyncio.run(tool.execute(
        title="Audit",
        task="Sprawdź plik a.py",
        mode="readonly",
        global_goal="Bezpieczeństwo backendu",
        peer_context="Plik b.py jest OK.",
    ))
    assert res.ok
    assert captured["global_goal"] == "Bezpieczeństwo backendu"
    assert captured["peer_context"] == "Plik b.py jest OK."

    # Backwards compatibility for legacy 4-arg mock runners
    async def legacy_runner(title, task, mode, paths):
        return f"legacy:{title}:{mode}"

    legacy_tool = SubagentRunTool(runner=legacy_runner)
    res2 = asyncio.run(legacy_tool.execute(
        title="Old",
        task="Check",
        mode="research",
        global_goal="Goal",
        peer_context="Peer",
    ))
    assert res2.ok and res2.output == "legacy:Old:research"
