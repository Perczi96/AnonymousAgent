import json
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

import app.server as server
from app.learning import LearningStore


def _seed_sessions(root):
    folder = root / "data" / "sessions"
    folder.mkdir(parents=True)
    for sid, text in [("s1", "Sprawdź zakres zmian przed edycją."), ("s2", "Najpierw pokaż różnice, a potem edytuj.")]:
        (folder / (sid + ".json")).write_text(json.dumps({
            "id": sid, "created_at": time.time(),
            "messages": [{"role": "user", "content": text}, {"role": "assistant", "content": "Wykonano."}],
        }), encoding="utf-8")


def _client(tmp_path, monkeypatch, thinking="high"):
    _seed_sessions(tmp_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "learning_store", LearningStore(tmp_path / "data" / "learned_rules.json"))
    monkeypatch.setattr(server, "settings_store", SimpleNamespace(data={
        "llm": {"provider": "openai", "model": "deepseek-reasoner", "max_tokens": 2048, "timeout": 77},
        "default_thinking_level": thinking, "app_network": {},
    }))
    return TestClient(server.create_app())


def test_analyze_uses_reasoning_config_and_enough_output_tokens(tmp_path, monkeypatch):
    captured = {}
    class FakeResponse:
        content = '{"proposals": []}'
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            return FakeResponse()
    import nanomuse.llm.factory
    def create(cfg, **kwargs):
        captured["config"] = cfg
        return FakeLLM()
    monkeypatch.setattr(nanomuse.llm.factory, "create_llm", create)
    response = _client(tmp_path, monkeypatch).post("/api/learning/analyze", json={"limit": 10})
    assert response.status_code == 200
    cfg = captured["config"]
    assert cfg.max_tokens >= 8192
    assert cfg.timeout == 77
    assert cfg.pass_reasoning is True
    assert cfg.extra_body.get("reasoning_effort") == "high"


def test_analyze_reports_empty_reasoning_content_clearly(tmp_path, monkeypatch):
    class FakeResponse:
        content = ""
        reasoning_content = "hidden reasoning"
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            return FakeResponse()
    import nanomuse.llm.factory
    monkeypatch.setattr(nanomuse.llm.factory, "create_llm", lambda *a, **k: FakeLLM())
    response = _client(tmp_path, monkeypatch).post("/api/learning/analyze", json={"limit": 10})
    assert response.status_code == 502
    assert "pusty content" in response.json()["message"]
    assert "Analiza nie powiodła się: Analiza nie powiodła się" not in response.json()["message"]


def test_analyze_reports_timeout_in_polish(tmp_path, monkeypatch):
    import asyncio
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            raise asyncio.TimeoutError("provider deadline")
    import nanomuse.llm.factory
    monkeypatch.setattr(nanomuse.llm.factory, "create_llm", lambda *a, **k: FakeLLM())
    response = _client(tmp_path, monkeypatch).post("/api/learning/analyze", json={"limit": 10})
    assert response.status_code == 502
    assert "Przekroczono limit czasu odpowiedzi modelu" in response.json()["message"]
    assert response.json()["message"].count("Analiza nie powiodła się:") == 1


def test_analyze_reports_http_429_in_polish(tmp_path, monkeypatch):
    class ProviderError(RuntimeError):
        status_code = 429
    class FakeLLM:
        async def ask(self, messages, **kwargs):
            raise ProviderError("Too many requests")
    import nanomuse.llm.factory
    monkeypatch.setattr(nanomuse.llm.factory, "create_llm", lambda *a, **k: FakeLLM())
    response = _client(tmp_path, monkeypatch).post("/api/learning/analyze", json={"limit": 10})
    assert response.status_code == 502
    assert "HTTP 429" in response.json()["message"]
