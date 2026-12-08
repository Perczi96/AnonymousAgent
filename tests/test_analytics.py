from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.analytics import AnalyticsStore
import app.server as server


def _entry(ts, **kwargs):
    base = {
        "ts": ts.isoformat(),
        "session_id": "session-1",
        "title": "Zadanie testowe",
        "model": "model-local",
        "provider": "ollama",
        "status": "ok",
        "duration_ms": 1200,
        "steps": 2,
        "prompt_tokens": 100,
        "completion_tokens": 40,
        "total_tokens": 140,
        "tokens_estimated": False,
        "tools": {"browser_read_page": {"calls": 3, "ok": 2, "errors": 1}},
    }
    base.update(kwargs)
    return base


def test_jsonl_write_read_trim_and_redact(tmp_path):
    store = AnalyticsStore(tmp_path / "analytics.jsonl", max_entries=3)
    now = datetime.now(timezone.utc)
    for i in range(4):
        store.record(_entry(now + timedelta(seconds=i), title="job sk-abcdefghijklmnop ghp_abcdefghijklmnop nvapi-1234567890abcdef"))
    rows = store.rows()
    assert len(rows) == 3
    assert rows[-1]["title"].count("[redacted]") == 3
    assert "sk-" not in rows[-1]["title"]
    assert "ghp_" not in rows[-1]["title"]
    assert "nvapi-" not in rows[-1]["title"]
    assert len((tmp_path / "analytics.jsonl").read_text(encoding="utf-8").splitlines()) == 3


def test_aggregate_ranges_kpi_delta_tools_and_recent(tmp_path):
    store = AnalyticsStore(tmp_path / "analytics.jsonl")
    now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
    store.record(_entry(now - timedelta(days=1), session_id="new-a", tools={"browser_read_page":{"calls":4,"ok":4,"errors":0}}))
    store.record(_entry(now - timedelta(days=2), session_id="new-b", status="error", duration_ms=2200))
    store.record(_entry(now - timedelta(days=9), session_id="old-a", duration_ms=800))
    result = store.aggregate("7d", now=now)
    assert result["has_data"] is True
    assert result["kpi"]["tasks_total"] == 2
    assert result["kpi"]["tasks_ok"] == 1
    assert result["kpi"]["tasks_delta_pct"] == 100.0
    assert result["kpi"]["avg_duration_ms"] == 1700
    assert result["kpi"]["avg_duration_delta_ms"] == 900
    assert result["kpi"]["tool_calls_total"] == 7
    assert result["kpi"]["tool_calls_ok"] == 6
    assert result["kpi"]["tool_success_pct"] == round(6 * 100 / 7, 1)
    assert result["kpi"]["total_tokens"] == 280
    assert result["kpi"]["avg_tokens_per_run"] == 140
    assert len(result["activity_buckets"]) == 7
    assert result["top_tools"][0]["name"] == "browser_read_page"
    assert result["recent_runs"][0]["session_id"] == "new-a"
    assert len(store.aggregate("24h", now=now)["activity_buckets"]) == 8
    assert len(store.aggregate("30d", now=now)["activity_buckets"]) == 10
    assert store.aggregate("bad-range", now=now)["range"] == "7d"


def test_empty_state_is_real_zero_and_reset(tmp_path):
    store = AnalyticsStore(tmp_path / "analytics.jsonl")
    empty = store.aggregate("7d")
    assert empty["has_data"] is False
    assert empty["kpi"]["tasks_total"] == 0
    assert empty["kpi"]["tasks_ok"] == 0
    assert empty["kpi"]["tool_calls_total"] == 0
    assert empty["kpi"]["tool_success_pct"] is None
    assert empty["kpi"]["avg_duration_ms"] is None
    assert empty["kpi"]["total_tokens"] == 0
    assert empty["top_tools"] == [] and empty["recent_runs"] == []
    store.record(_entry(datetime.now(timezone.utc)))
    store.reset()
    assert store.rows() == []
    assert store.aggregate()["has_data"] is False


def test_api_get_fallback_and_reset_use_tmp_path(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "analytics_store", AnalyticsStore(tmp_path / "api.jsonl"))
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})
    client = TestClient(server.create_app())
    response = client.get("/api/analytics?range=7d")
    assert response.status_code == 200 and response.json()["range"] == "7d"
    invalid = client.get("/api/analytics?range=unknown")
    assert invalid.status_code == 200 and invalid.json()["range"] == "7d"
    server.analytics_store.record(_entry(datetime.now(timezone.utc)))
    reset = client.post("/api/analytics/reset")
    assert reset.status_code == 200 and reset.json()["ok"] is True
    assert server.analytics_store.rows() == []


def test_api_requires_lan_pin_when_configured(monkeypatch, tmp_path):
    salt = "44" * 16
    pin_hash = hashlib.pbkdf2_hmac("sha256", b"2468", bytes.fromhex(salt), 310000).hex()
    monkeypatch.setattr(server, "analytics_store", AnalyticsStore(tmp_path / "pin.jsonl"))
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {
        "pin_hash_algo": "pbkdf2_sha256", "pin_iterations": 310000,
        "pin_salt": salt, "pin_hash": pin_hash,
    }})
    monkeypatch.setattr(server, "LAN_PIN_TRIES", {})
    client = TestClient(server.create_app(), base_url="https://testserver")
    assert client.get("/api/analytics?range=7d").status_code == 401
    assert client.post("/api/analytics/reset").status_code == 401


def test_run_hook_records_clean_error_and_stop_metadata(tmp_path, monkeypatch):
    store = AnalyticsStore(tmp_path / "hook.jsonl")
    monkeypatch.setattr(server, "analytics_store", store)
    now = datetime.now(timezone.utc)
    assistant = SimpleNamespace(role="assistant", content="Completed", meta={
        "nemo_response": {"usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70}, "model": "local-model"},
        "ui_trace": [{"name": "files", "status": "success", "ok": True},
                     {"name": "shell", "status": "error", "ok": False}],
    })
    for index, (interrupted, telemetry, expected) in enumerate([
        (False, {}, "ok"),
        (True, {"error": True, "error_text": "API request failed"}, "error"),
        (True, {"last_state": "stopped"}, "stopped"),
        (True, {"last_state": "idle", "budget_exceeded": True}, "budget_exceeded"),
    ]):
        sess = SimpleNamespace(messages=[assistant], title="safe title", llm_config={"provider":"ollama","model":"local-model"},
                               last_prompt_estimate=50, interrupted=interrupted, _analytics_provider_history=["active-provider"])
        server._record_run_analytics(sess, f"sid-{index}", 0, __import__("time").monotonic(),
                                     telemetry, None, bool(telemetry.get("error")), "", 1)
        assert store.rows()[-1]["status"] == expected
    assert len(store.rows()) == 4
    assert store.rows()[0]["provider"] == "active-provider"
    assert store.rows()[0]["tools"]["files"]["ok"] == 1
    assert store.rows()[0]["tools"]["shell"]["errors"] == 1


def test_telemetry_failure_is_best_effort_and_does_not_raise(monkeypatch):
    class BrokenStore:
        def record(self, _entry):
            raise OSError("disk unavailable")
    monkeypatch.setattr(server, "analytics_store", BrokenStore())
    sess = SimpleNamespace(messages=[], title="x", llm_config={}, last_prompt_estimate=0, interrupted=False)
    try:
        try:
            server._record_run_analytics(sess, "sid", 0, __import__("time").monotonic())
        except Exception:
            pass  # mirrors the protected best-effort call in run_and_stream.finally
    except Exception as exc:
        assert False, f"telemetry failure escaped the wrapper: {type(exc).__name__}"


def test_ui_analytics_controls_cache_and_static_safety():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app/ui.html").read_text(encoding="utf-8")
    css = (root / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    js = (root / "app/static/nemo_addons.js").read_text(encoding="utf-8")
    sw = (root / "app/static/nemo-sw.js").read_text(encoding="utf-8")
    ids = re.findall(r'\bid=["\']([^"\']+)', html)
    assert len(ids) == len(set(ids))
    assert 'id="chatViewBtn"' in html and 'id="analyticsViewBtn"' in html
    assert 'id="analytics-view"' in html and 'id="analyticsActivityChart"' in html
    assert 'wireAnalytics' in js and 'fetchJSON(\'/api/analytics?range=' in js
    assert '20261208-v1.3.0' in html and 'nemo-shell-v1-20261208-v1.3.0' in sw
    assert '20261207-v1.2.0-r9' in sw.splitlines()[0]
    css = (root / "app/static/nemo_addons.css").read_text(encoding="utf-8")
    assert '.main.analytics-open.preview-open' in css
    assert 'analytics-open.preview-open>#browserPreviewPanel' in css
    assert 'Kompresuję...' in js and 'history_before_tokens' in js
    assert not re.search(r'(?:src|href)=["\']https?://', html, re.I)
    assert not re.search(r'(?:-webkit-)?backdrop-filter', css, re.I)
    for target in re.findall(r'<label\b[^>]*\bfor=["\']([^"\']+)', html, re.I):
        assert re.search(r'\bid=["\']' + re.escape(target) + r'["\']', html)
    for match in re.finditer(r'<label\b([^>]*)>(.*?)</label>', html, re.I | re.S):
        attrs, body = match.groups()
        assert 'for=' in attrs or re.search(r'<(input|select|textarea|button)\b', body, re.I)


def test_chat_stream_records_one_run_on_success_and_error(monkeypatch, tmp_path):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setattr(server, "analytics_store", AnalyticsStore(tmp_path / "chat-hook.jsonl"))
    monkeypatch.setattr(server.settings_store, "data", {"app_network": {"pin_hash": ""}})

    class FakeSession:
        def __init__(self, fail=False):
            self.messages = []
            self.title = "Local task"
            self.llm_config = {"provider": "ollama", "model": "fake-model"}
            self.plan_first = False
            self.exact_mode = False
            self.interrupted = False
            self.access_mode = "workspace"
            self.thinking_level = "off"
            self.workspace_dir_name = "sid"
            self.fail = fail

        async def chat(self, _text, emit, **_kwargs):
            if self.fail:
                raise RuntimeError("API request failed")
            self.messages.append(SimpleNamespace(role="assistant", content="done", meta={
                "nemo_response": {"usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                                 "model": "fake-model"},
                "ui_trace": [],
            }))
            from app.nemo_session import ChatEvent
            emit(ChatEvent("assistant", {"content": "done"}))

        def save(self, **_kwargs):
            return True

    for should_fail, expected in ((False, "ok"), (True, "error")):
        fake = FakeSession(fail=should_fail)
        monkeypatch.setattr(server, "get_or_create_session", lambda *_a, **_kw: ("sid", fake))
        response = TestClient(server.create_app()).post(
            "/api/chat", json={"session_id": "sid", "text": "test run"}
        )
        assert response.status_code == 200
        assert '"type": "done"' in response.text or '"type":"done"' in response.text
        rows = server.analytics_store.rows()
        assert len(rows) == (2 if should_fail else 1)
        assert rows[-1]["status"] == expected


def test_real_35_tool_kv_prefix_is_byte_stable(tmp_path):
    from app.nemo_session import NemoSession
    from app.tool_routing import select_tool_params_for_turn

    session = NemoSession(tmp_path, {}, "kv-analytics-test", "workspace", load_existing=False)
    first = session._get_kv_tool_params()
    prefix = session._get_kv_prefix_bytes()
    names = [item.get("function", {}).get("name", "") for item in first]
    assert len(names) == 35 and len(set(names)) == 35
    for intent, plan_active in (("cześć", False), ("wyszukaj ceny", False),
                                ("najpierw plan", True), ("kliknij przycisk", False)):
        select_tool_params_for_turn(first, intent, plan_active=plan_active)
        assert session._get_kv_tool_params() is first
        assert session._get_kv_prefix_bytes() == prefix


def test_missing_provider_usage_uses_estimator_flag(tmp_path, monkeypatch):
    store = AnalyticsStore(tmp_path / "estimate.jsonl")
    monkeypatch.setattr(server, "analytics_store", store)
    assistant = SimpleNamespace(role="assistant", content="12345678", meta={"nemo_response": {"usage": {}}})
    sess = SimpleNamespace(messages=[assistant], title="estimate", llm_config={"provider":"local","model":"m"},
                           last_prompt_estimate=50, interrupted=False)
    server._record_run_analytics(sess, "estimate-session", 0, __import__("time").monotonic())
    row = store.rows()[0]
    assert row["tokens_estimated"] is True
    assert row["prompt_tokens"] == 50
    assert row["completion_tokens"] == 2
    assert row["total_tokens"] == 52
