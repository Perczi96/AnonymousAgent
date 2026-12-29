from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import server
from app.automations import AutomationStore
from app.learning import LearningStore
from app.session_persist import _load_index, _write_index
from app.settings_store import AppSettings
from app.storage_safety import (
    atomic_write_json,
    backup_path_for,
    get_storage_health,
    reset_storage_health,
    safe_load_json,
)


def test_atomic_write_json_creates_bak_and_0600_permissions(tmp_path):
    target = tmp_path / "data" / "app_settings.json"
    atomic_write_json(target, {"v": 1}, mode=0o600, keep_backup=True, validator=lambda d: isinstance(d, dict))
    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 1}
    assert not backup_path_for(target).exists()

    atomic_write_json(target, {"v": 2}, mode=0o600, keep_backup=True, validator=lambda d: isinstance(d, dict))
    bak = backup_path_for(target)
    assert bak.exists()
    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 2}
    assert json.loads(bak.read_text(encoding="utf-8")) == {"v": 1}

    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600


def test_atomic_write_failure_preserves_original_and_cleans_tmp(tmp_path, monkeypatch):
    target = tmp_path / "data" / "settings.json"
    atomic_write_json(target, {"stable": True}, mode=0o600, keep_backup=True, validator=lambda d: isinstance(d, dict))

    def boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("app.storage_safety.os.replace", boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        atomic_write_json(target, {"stable": False}, mode=0o600, keep_backup=False, validator=lambda d: isinstance(d, dict))

    assert json.loads(target.read_text(encoding="utf-8")) == {"stable": True}
    tmp_files = list(target.parent.glob("*.tmp"))
    assert tmp_files == []


def test_corrupt_main_file_never_overwrites_good_bak(tmp_path):
    target = tmp_path / "data" / "app_settings.json"
    atomic_write_json(target, {"good": 1}, validator=lambda d: isinstance(d, dict))
    atomic_write_json(target, {"good": 2}, validator=lambda d: isinstance(d, dict))
    bak = backup_path_for(target)
    assert json.loads(bak.read_text(encoding="utf-8")) == {"good": 1}

    # Corrupt the main file directly on disk.
    target.write_text("{corrupt truncated", encoding="utf-8")
    atomic_write_json(target, {"new": 3}, validator=lambda d: isinstance(d, dict))

    # .bak must still hold the last VALID version, never the corrupt bytes!
    assert json.loads(bak.read_text(encoding="utf-8")) == {"good": 1}
    assert json.loads(target.read_text(encoding="utf-8")) == {"new": 3}


def test_corrupt_settings_quarantines_before_bak_recovery_and_reports_health(tmp_path):
    reset_storage_health()
    data_dir = tmp_path / "data"
    target = data_dir / "app_settings.json"
    atomic_write_json(target, {"ui_language": "en", "ask_before_risky": True}, validator=lambda d: isinstance(d, dict))
    atomic_write_json(target, {"ui_language": "pl", "ask_before_risky": False}, validator=lambda d: isinstance(d, dict))

    corrupt_payload = '{"ui_language": "pl", truncated'
    target.write_text(corrupt_payload, encoding="utf-8")

    # Verify quarantine runs BEFORE os.replace / recovery write touches the main file.
    events: list[str] = []
    import app.storage_safety as ss

    orig_quarantine = ss._quarantine_copy
    orig_write = ss._write_bytes_atomic_no_backup

    def spy_quarantine(source, raw_bytes, qdir):
        events.append("quarantine")
        return orig_quarantine(source, raw_bytes, qdir)

    def spy_write(t, payload, **kwargs):
        if Path(t) == target:
            events.append("recover_write")
        return orig_write(t, payload, **kwargs)

    ss._quarantine_copy = spy_quarantine  # type: ignore[assignment]
    ss._write_bytes_atomic_no_backup = spy_write  # type: ignore[assignment]
    try:
        store = AppSettings(target)
    finally:
        ss._quarantine_copy = orig_quarantine  # type: ignore[assignment]
        ss._write_bytes_atomic_no_backup = orig_write  # type: ignore[assignment]

    assert events[:2] == ["quarantine", "recover_write"]
    assert store.get("ui_language") == "en"
    assert store.get("ask_before_risky") is True
    assert json.loads(target.read_text(encoding="utf-8"))["ui_language"] == "en"

    qfiles = list((data_dir / "quarantine").glob("app_settings.json.*.corrupt.json"))
    assert len(qfiles) == 1
    assert qfiles[0].read_text(encoding="utf-8") == corrupt_payload
    if os.name != "nt":
        assert stat.S_IMODE(qfiles[0].stat().st_mode) == 0o600
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    health = get_storage_health()
    assert health == {"status": "storage_recovered", "recovered_count": 1, "warning_count": 0}

    app = server.create_app()
    client = TestClient(app)
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["storage_health"] == {"status": "storage_recovered", "recovered_count": 1, "warning_count": 0}
    raw_health = json.dumps(body["storage_health"])
    assert "app_settings" not in raw_health
    assert str(tmp_path) not in raw_health
    assert "quarantine" not in raw_health


def test_corrupt_file_without_bak_quarantines_and_warns_without_path_leak(tmp_path):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    target = data_dir / "secret_notes.json"
    raw = "not-valid-json{{{"
    target.write_text(raw, encoding="utf-8")

    result = safe_load_json(target, lambda: {"fallback": True}, validator=lambda d: isinstance(d, dict))
    assert result == {"fallback": True}
    # Original corrupt file left untouched when no .bak exists.
    assert target.read_text(encoding="utf-8") == raw

    qfiles = list((data_dir / "quarantine").glob("secret_notes.json.*.corrupt.json"))
    assert len(qfiles) == 1
    assert qfiles[0].read_text(encoding="utf-8") == raw

    health = get_storage_health()
    assert health == {"status": "storage_warning", "recovered_count": 0, "warning_count": 1}

    app = server.create_app()
    resp = TestClient(app).get("/api/health")
    assert resp.status_code == 200
    sh = resp.json()["storage_health"]
    assert sh == {"status": "storage_warning", "recovered_count": 0, "warning_count": 1}
    assert "secret_notes" not in json.dumps(sh)
    assert str(tmp_path) not in json.dumps(sh)


def test_wrong_root_type_treated_as_corruption(tmp_path):
    reset_storage_health()
    data_dir = tmp_path / "data"
    target = data_dir / "app_settings.json"
    atomic_write_json(target, {"ui_language": "pl"}, validator=lambda d: isinstance(d, dict))
    atomic_write_json(target, {"ui_language": "en"}, validator=lambda d: isinstance(d, dict))
    # Write a JSON array instead of dict.
    target.write_text("[1, 2, 3]", encoding="utf-8")

    loaded = safe_load_json(target, dict, validator=lambda d: isinstance(d, dict))
    assert loaded == {"ui_language": "pl"}
    assert get_storage_health()["status"] == "storage_recovered"
    assert len(list((data_dir / "quarantine").glob("app_settings.json.*.corrupt.json"))) == 1


def test_sensitive_load_hardens_broad_permissions(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission test")
    target = tmp_path / "app_settings.json"
    target.write_text(json.dumps({"ui_language": "pl"}), encoding="utf-8")
    os.chmod(target, 0o644)
    loaded = safe_load_json(target, dict, sensitive=True, validator=lambda d: isinstance(d, dict))
    assert loaded == {"ui_language": "pl"}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_failed_quarantine_leaves_original_intact(tmp_path, monkeypatch):
    reset_storage_health()
    data_dir = tmp_path / "data"
    target = data_dir / "app_settings.json"
    atomic_write_json(target, {"ok": 1}, validator=lambda d: isinstance(d, dict))
    atomic_write_json(target, {"ok": 2}, validator=lambda d: isinstance(d, dict))
    target.write_text("{broken", encoding="utf-8")

    def fail_quarantine(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("app.storage_safety._quarantine_copy", fail_quarantine)
    loaded = safe_load_json(target, lambda: {"default": True}, validator=lambda d: isinstance(d, dict))
    assert loaded == {"default": True}
    # Must NOT have overwritten the original corrupt file if quarantine failed.
    assert target.read_text(encoding="utf-8") == "{broken"
    assert get_storage_health()["status"] == "storage_warning"


def test_windows_mock_compatibility(tmp_path, monkeypatch):
    chmod_calls: list[tuple] = []
    monkeypatch.setattr("app.storage_safety._is_posix", lambda: False)
    monkeypatch.setattr("app.storage_safety.os.chmod", lambda *args, **kwargs: chmod_calls.append(args))
    target = tmp_path / "data" / "win_test.json"
    atomic_write_json(target, {"a": 1}, mode=0o600, keep_backup=True, fsync_dir=True, validator=lambda d: isinstance(d, dict))
    atomic_write_json(target, {"a": 2}, mode=0o600, keep_backup=True, fsync_dir=True, validator=lambda d: isinstance(d, dict))
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 2}
    target.write_text("bad json", encoding="utf-8")
    loaded = safe_load_json(target, dict, sensitive=True, validator=lambda d: isinstance(d, dict))
    assert loaded == {"a": 1}
    assert chmod_calls == []


def test_wired_stores_create_backups_and_recover(tmp_path):
    # LearningStore
    lp = tmp_path / "data" / "learned_rules.json"
    ls = LearningStore(lp)
    ls._write({"version": 1, "proposals": [], "rules": [{"id": "r1"}], "rejected_fingerprints": [], "meta": {}})
    ls._write({"version": 1, "proposals": [], "rules": [{"id": "r2"}], "rejected_fingerprints": [], "meta": {}})
    assert backup_path_for(lp).exists()
    lp.write_text("broken", encoding="utf-8")
    assert ls._read()["rules"] == [{"id": "r1"}]

    # AutomationStore
    ap = tmp_path / "data" / "automations.json"
    aus = AutomationStore(ap)
    aus._write({"automations": [{"id": "a1"}], "history": []})
    aus._write({"automations": [{"id": "a2"}], "history": []})
    assert backup_path_for(ap).exists()
    ap.write_text("[]", encoding="utf-8")
    assert aus._read()["automations"] == [{"id": "a1"}]

    # sessions_index.json (RLock + storage_safety)
    _write_index(tmp_path, {"s1.json": {"mtime_ns": 1, "size": 10, "meta": {"id": "s1"}}})
    _write_index(tmp_path, {"s2.json": {"mtime_ns": 2, "size": 20, "meta": {"id": "s2"}}})
    idx_path = tmp_path / "data" / "sessions_index.json"
    assert backup_path_for(idx_path).exists()
    idx_path.write_text("{truncated", encoding="utf-8")
    assert "s1.json" in _load_index(tmp_path)
