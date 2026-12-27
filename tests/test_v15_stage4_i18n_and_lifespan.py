"""Regression tests for Stage 4: backend i18n (PL/EN) and FastAPI lifespan migration."""
from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi.testclient import TestClient

import app.server as server
from app import learning, nemo_session, site_filter
from app.tools import bwrap_sandbox as bs


def test_ui_language_validation_and_persistence():
    client = TestClient(server.create_app())
    assert client.get("/api/settings").json()["ui_language"] == "pl"

    r_en = client.post("/api/settings", json={"ui_language": "EN"})
    assert r_en.status_code == 200
    assert client.get("/api/settings").json()["ui_language"] == "en"

    r_pl = client.post("/api/settings", json={"ui_language": "pl"})
    assert r_pl.status_code == 200
    assert client.get("/api/settings").json()["ui_language"] == "pl"

    r_bad = client.post("/api/settings", json={"ui_language": "de"})
    assert r_bad.status_code == 400


def test_build_nemo_system_prompt_pl_and_en_deterministic_and_clean(tmp_path):
    ws = tmp_path / "ws"
    p_pl_1 = nemo_session.build_nemo_system_prompt("", "workspace", "pl", ws, tmp_path)
    p_pl_2 = nemo_session.build_nemo_system_prompt("", "workspace", "pl", ws, tmp_path)
    assert p_pl_1 == p_pl_2
    assert "Pliki zapisane w workspace" in p_pl_1

    p_en_1 = nemo_session.build_nemo_system_prompt("", "workspace", "en", ws, tmp_path)
    p_en_2 = nemo_session.build_nemo_system_prompt("", "workspace", "en", ws, tmp_path)
    assert p_en_1 == p_en_2
    assert "Pliki zapisane w workspace" not in p_en_1
    assert "Files saved in this session's workspace automatically get a download button in chat" in p_en_1


def test_learning_analysis_prompt_pl_vs_en():
    sys_pl, usr_pl = learning.build_learning_analysis_prompt("pl")
    assert "WYŁĄCZNIE po polsku" in sys_pl
    assert "Przeanalizuj dane sesji" in usr_pl

    sys_en, usr_en = learning.build_learning_analysis_prompt("en")
    assert "EXCLUSIVELY in English" in sys_en
    assert "Analyze the session data" in usr_en


def test_backend_status_and_error_messages_follow_ui_language(monkeypatch):
    # site_filter_blocked PL vs EN
    cfg = {"mode": "blacklist", "domains": ["blocked.example"]}
    ok_pl, msg_pl = site_filter.check_url_allowed("https://blocked.example", cfg, lang="pl")
    ok_en, msg_en = site_filter.check_url_allowed("https://blocked.example", cfg, lang="en")
    assert not ok_pl and "czarnej liście" in msg_pl
    assert not ok_en and "blacklist filter" in msg_en

    # /api/health workspace_sandbox.reason PL vs EN
    monkeypatch.setattr(
        bs,
        "get_bwrap_status",
        lambda: {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": True,
            "binary": "/usr/bin/bwrap",
            "version": "bubblewrap 0.9.0",
            "reason": "bwrap nie może utworzyć izolacji sieciowej (network=False, błąd netns/RTM_NEWADDR): rc=1",
        },
    )
    app = server.create_app()
    client = TestClient(app)

    server.settings_store.data["ui_language"] = "pl"
    r_pl = client.get("/api/health").json()["workspace_sandbox"]["reason"]
    assert "izolacji sieciowej" in r_pl

    server.settings_store.data["ui_language"] = "en"
    r_en = client.get("/api/health").json()["workspace_sandbox"]["reason"]
    assert "network isolation" in r_en.lower() and "rtm_newaddr" in r_en.lower()

    # lan_pin_required preserves error key and adds localized message
    server.settings_store.data["app_network"] = {
        "port": 8765,
        "lan_enabled": True,
        "pin_hash": hashlib.pbkdf2_hmac("sha256", b"1234", bytes.fromhex("00" * 16), server.LAN_PIN_PBKDF2_ITERATIONS).hex(),
        "pin_salt": "00" * 16,
        "pin_hash_algo": "pbkdf2_sha256",
        "pin_iterations": server.LAN_PIN_PBKDF2_ITERATIONS,
    }
    remote_client = TestClient(app)
    server.settings_store.data["ui_language"] = "en"
    r_pin_en = remote_client.get("/api/settings")
    assert r_pin_en.status_code == 401
    assert r_pin_en.json()["error"] == "lan_pin_required"
    assert "authentication is required" in r_pin_en.json()["message"].lower()

    server.settings_store.data["ui_language"] = "pl"
    r_pin_pl = remote_client.get("/api/settings")
    assert r_pin_pl.status_code == 401
    assert r_pin_pl.json()["error"] == "lan_pin_required"
    assert "uwierzytelnienie" in r_pin_pl.json()["message"].lower()


def test_server_uses_lifespan_instead_of_on_event_and_manages_scheduler(monkeypatch):
    src = Path("app/server.py").read_text(encoding="utf-8")
    assert "@app.on_event" not in src

    events = []
    monkeypatch.setenv("NEMO_SKIP_PROVIDER_WARMUP", "1")
    monkeypatch.delenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", raising=False)

    app = server.create_app()
    orig_sched = app.state.automation_scheduler

    async def fake_start():
        events.append("start")

    async def fake_stop():
        events.append("stop")

    monkeypatch.setattr(orig_sched, "start", fake_start)
    monkeypatch.setattr(orig_sched, "stop", fake_stop)

    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert events == ["start"]
    assert events == ["start", "stop"]

    # Respects NEMO_DISABLE_AUTOMATION_SCHEDULER=1
    events.clear()
    monkeypatch.setenv("NEMO_DISABLE_AUTOMATION_SCHEDULER", "1")
    app2 = server.create_app()
    monkeypatch.setattr(app2.state.automation_scheduler, "start", fake_start)
    monkeypatch.setattr(app2.state.automation_scheduler, "stop", fake_stop)
    with TestClient(app2) as client2:
        assert client2.get("/api/health").status_code == 200
        assert events == []
    assert events == ["stop"]
