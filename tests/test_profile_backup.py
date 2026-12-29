from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import server
from app.automations import AutomationStore
from app.learning import LearningStore
from app.profile_backup import (
    BACKUP_SCHEMA_VERSION,
    INTERNAL_PRE_RESTORE_FORMAT,
    PRE_RESTORE_KEEP_COUNT,
    BackupValidationError,
    _PREVIEW_LOCK,
    _PREVIEW_REGISTRY,
    _rotate_internal_pre_restore_backups,
    apply_profile_restore,
    export_profile_zip,
    preview_profile_restore,
)
from app.settings_store import AppSettings, default_settings
from app.storage_safety import atomic_write_json


def _sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _seed_profile(root: Path) -> dict[str, str]:
    data = root / "data"
    sdir = data / "sessions"
    sdir.mkdir(parents=True, exist_ok=True)
    secrets_map = {
        "llm_key": "nvapi-SUPERSECRETLLMKEY1234567890",
        "openai_key": "sk-SUPERSECRETOPENAIKEY1234567890",
        "mcp_token": "ghp_SUPERSECRETMCPTOKEN1234567890",
        "mcp_env_secret": "ENVSECRETVAL_XYZ_9876543210",
        "pin_hash": "a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90",
        "pin_salt": "f0e1d2c3b4a5968778695a4b3c2d1e0f",
        "unknown_nested": "UNKNOWN_NESTED_SECRET_ABC12345",
        "chat_token": "sk-PASTEDINCHATSECRET1234567890",
        "mem_token": "ghp_PASTEDINMEMORY1234567890",
        "rule_token": "nvapi-PASTEDINRULES1234567890",
        "auto_token": "ghp_PASTEDINAUTO1234567890",
    }
    cfg = default_settings()
    cfg["ui_language"] = "en"
    cfg["site_filter"] = {"mode": "blocklist", "domains": ["blocked.example"]}
    cfg["enable_clipboard_tool"] = True
    cfg["allow_browser_session_storage_read"] = True
    cfg["ask_before_risky"] = True
    cfg["llm"]["api_key"] = secrets_map["llm_key"]
    cfg["llm"]["model"] = "meta/llama-3"
    cfg["llm"]["base_url"] = "https://user:pass@integrate.api.nvidia.com/v1?api_key=" + secrets_map["llm_key"]
    cfg["provider_profiles"] = {
        "openai": {
            "template": "openai",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-test",
            "api_key": secrets_map["openai_key"],
            "unknown_nested_secret": secrets_map["unknown_nested"],
        }
    }
    cfg["mcp_servers"] = [
        {
            "name": "github",
            "transport": "http",
            "url": "https://mcp.example.com/sse?token=" + secrets_map["mcp_token"],
            "enabled": True,
            "headers": {"Authorization": "Bearer " + secrets_map["mcp_token"]},
            "env": {"CUSTOM_API_TOKEN": secrets_map["mcp_env_secret"]},
        }
    ]
    cfg["app_network"]["pin_hash"] = secrets_map["pin_hash"]
    cfg["app_network"]["pin_salt"] = secrets_map["pin_salt"]
    cfg["app_network"]["pin_hash_algo"] = "pbkdf2_sha256"
    cfg["app_network"]["pin_iterations"] = 100000
    atomic_write_json(data / "app_settings.json", cfg, mode=0o600, keep_backup=False)

    atomic_write_json(
        data / "learned_rules.json",
        {
            "version": 1,
            "proposals": [],
            "rules": [{"id": "r1", "type": "rule", "scope": "global", "rule": f"Use clean key {secrets_map['rule_token']}", "enabled": True}],
            "rejected_fingerprints": [],
            "meta": {"last_analyzed_session_ids": ["sess1"], "total_cycles": 1},
        },
        mode=0o600,
        keep_backup=False,
    )
    atomic_write_json(
        data / "memory.json",
        [{"id": "m1", "category": "user", "text": f"Note with {secrets_map['mem_token']}", "tags": ["t1"]}],
        mode=0o600,
        keep_backup=False,
    )
    atomic_write_json(
        data / "automations.json",
        {
            "automations": [
                {
                    "id": "a1",
                    "name": "Check site",
                    "kind": "agent_prompt",
                    "enabled": False,
                    "schedule": {"mode": "manual"},
                    "config": {"prompt": f"Test {secrets_map['auto_token']}"},
                    "last_session_id": "sess1",
                }
            ],
            "history": [],
        },
        mode=0o600,
        keep_backup=False,
    )
    sess = {
        "id": "sess1",
        "title": "Demo session",
        "llm": {"model": "gpt-test", "api_key": secrets_map["llm_key"]},
        "messages": [{"role": "user", "content": f"Hello {secrets_map['chat_token']}"}],
        "archived_messages": [],
    }
    atomic_write_json(sdir / "sess1.json", sess, mode=0o600, keep_backup=False)
    atomic_write_json(data / "sessions_index.json", {"sess1.json": {"mtime_ns": 1, "size": 100, "meta": {"id": "sess1", "title": "Demo session"}}}, mode=0o600, keep_backup=False)

    # Hard-excluded files & dirs
    (data / "private.key").write_text("PRIVATE KEY CONTENT", encoding="utf-8")
    (data / "certs").mkdir(exist_ok=True)
    (data / "certs" / "lan.pem").write_text("CERT CONTENT", encoding="utf-8")
    (data / "chrome-agent-profile").mkdir(exist_ok=True)
    (data / "chrome-agent-profile" / "Cookies").write_text("COOKIE DB", encoding="utf-8")
    (data / "firefox-agent-profile").mkdir(exist_ok=True)
    (data / "firefox-agent-profile" / "cookies.sqlite").write_text("FF COOKIE", encoding="utf-8")
    (data / "tor-agent-profile").mkdir(exist_ok=True)
    (data / "tor-agent-profile" / "prefs.js").write_text("TOR PREFS", encoding="utf-8")
    (data / "app.log").write_text("LOG DATA", encoding="utf-8")
    (data / "quarantine").mkdir(exist_ok=True)
    (data / "quarantine" / "bad.corrupt.json").write_text("{}", encoding="utf-8")
    (data / "backups").mkdir(exist_ok=True)
    (data / "backups" / "pre-restore-20260101-000000.internal.zip").write_bytes(b"INTERNAL")
    (data / "uploads").mkdir(exist_ok=True)
    (data / "uploads" / "u.txt").write_text("UPLOAD", encoding="utf-8")
    (root / ".env").write_text("ENV_SECRET=12345", encoding="utf-8")
    return secrets_map


def _make_custom_zip(files: dict[str, bytes], manifest: dict | None = None, *, modify_info=None, duplicate_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if manifest is None:
            manifest = {
                "schema_version": BACKUP_SCHEMA_VERSION,
                "app_version": "1.5.1",
                "created_at": "2026-12-29T00:00:00Z",
                "settings_secrets_stripped": True,
                "content_redacted": True,
                "includes_sessions": False,
                "may_contain_sensitive_user_content": True,
                "files": [{"path": k, "size": len(v), "sha256": _sha256(v)} for k, v in sorted(files.items()) if k != "manifest.json"],
            }
        if "manifest.json" not in files:
            zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
        for name, raw in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if modify_info:
                modify_info(info)
            zf.writestr(info, raw)
            if duplicate_name == name:
                zf.writestr(name, raw)
    return buf.getvalue()


def test_export_allowlist_redaction_and_hard_exclusions(tmp_path):
    secrets_map = _seed_profile(tmp_path)
    zip_bytes, filename, manifest = export_profile_zip(tmp_path, include_sessions=True)
    assert filename.startswith("nemo-profile-backup-") and filename.endswith(".zip")
    assert manifest["schema_version"] == 1
    assert manifest["settings_secrets_stripped"] is True
    assert manifest["content_redacted"] is True
    assert manifest["includes_sessions"] is True
    assert manifest["may_contain_sensitive_user_content"] is True
    assert manifest["files"] == sorted(manifest["files"], key=lambda x: x["path"])

    # No synthetic secret anywhere in raw ZIP bytes.
    for label, sec in secrets_map.items():
        assert sec.encode("utf-8") not in zip_bytes, f"Secret {label} leaked in raw ZIP bytes"

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "app_settings.json" in names
        assert "sessions/sess1.json" in names
        assert "sessions_index.json" in names
        for forbidden in ("private.key", "certs/lan.pem", "chrome-agent-profile/Cookies", "firefox-agent-profile/cookies.sqlite", "tor-agent-profile/prefs.js", "app.log", "quarantine/bad.corrupt.json", "backups/pre-restore-20260101-000000.internal.zip", "uploads/u.txt", ".env"):
            assert forbidden not in names

        # Check SHA-256 and secret absence in all uncompressed payloads.
        for item in manifest["files"]:
            raw = zf.read(item["path"])
            assert len(raw) == item["size"]
            assert _sha256(raw) == item["sha256"]
            text = raw.decode("utf-8")
            for label, sec in secrets_map.items():
                assert sec not in text, f"Secret {label} leaked in {item['path']}"

        # Verify allowlist kept non-secret v1.5 settings and stripped unknown nested fields.
        exported_cfg = json.loads(zf.read("app_settings.json").decode("utf-8"))
        assert exported_cfg["ui_language"] == "en"
        assert exported_cfg["site_filter"] == {"mode": "blocklist", "domains": ["blocked.example"]}
        assert exported_cfg["enable_clipboard_tool"] is True
        assert exported_cfg["allow_browser_session_storage_read"] is True
        assert exported_cfg["ask_before_risky"] is True
        assert "api_key" not in exported_cfg["llm"]
        assert "unknown_nested_secret" not in exported_cfg["provider_profiles"]["openai"]
        assert "api_key" not in exported_cfg["provider_profiles"]["openai"]
        assert "headers" not in exported_cfg["mcp_servers"][0]
        assert "env" not in exported_cfg["mcp_servers"][0]
        assert "pin_hash" not in exported_cfg["app_network"]
        assert "pin_salt" not in exported_cfg["app_network"]

        # Structural IDs preserved even after content redaction.
        exported_sess = json.loads(zf.read("sessions/sess1.json").decode("utf-8"))
        assert exported_sess["id"] == "sess1"
        assert "api_key" not in exported_sess["llm"]
        assert "[REDACTED]" in exported_sess["messages"][0]["content"]
        exported_auto = json.loads(zf.read("automations.json").decode("utf-8"))
        assert exported_auto["automations"][0]["last_session_id"] == "sess1"

    # include_sessions=False omits sessions
    zip_no_sess, _, m_no_sess = export_profile_zip(tmp_path, include_sessions=False)
    assert m_no_sess["includes_sessions"] is False
    with zipfile.ZipFile(io.BytesIO(zip_no_sess), "r") as zf:
        assert not any(n.startswith("sessions/") for n in zf.namelist())
        assert "sessions_index.json" not in zf.namelist()


def test_preview_rejects_malicious_and_corrupt_archives(tmp_path):
    # 1. Tampered SHA-256
    payload = b'{"ui_language":"pl"}'
    bad_sha_manifest = {
        "schema_version": 1,
        "files": [{"path": "app_settings.json", "size": len(payload), "sha256": "0" * 64}],
    }
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"app_settings.json": payload}, bad_sha_manifest), tmp_path)

    # 2. Path traversal
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"../evil.txt": b"x"}), tmp_path)

    # 3. Non-allowlisted file
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"evil.json": b"{}"}), tmp_path)

    # 4. Duplicate ZIP entry
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"app_settings.json": payload}, duplicate_name="app_settings.json"), tmp_path)

    # 5. Encrypted entry flag (patch ZIP central directory & local file header flag bits directly)
    enc_raw = bytearray(_make_custom_zip({"app_settings.json": payload}))
    # Local header signature PK\x03\x04 (offset 6 = gp flag bits), central dir PK\x01\x02 (offset 8 = gp flag bits)
    for sig, flag_off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        pos = 0
        while True:
            idx = enc_raw.find(sig, pos)
            if idx < 0:
                break
            enc_raw[idx + flag_off] |= 0x01
            pos = idx + 4
    with pytest.raises(BackupValidationError, match="Szyfrowane"):
        preview_profile_restore(bytes(enc_raw), tmp_path)

    # 6. Symlink entry
    def set_symlink(info: zipfile.ZipInfo):
        info.external_attr = (stat.S_IFLNK | 0o777) << 16

    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"app_settings.json": payload}, modify_info=set_symlink), tmp_path)

    # 7. Zip-bomb ratio guard (5 MB zeros compressed well below 50 KB -> ratio > 100)
    bomb = b"0" * (5 * 1024 * 1024)
    with pytest.raises(BackupValidationError, match="zip-bomb"):
        preview_profile_restore(_make_custom_zip({"memory.json": bomb}), tmp_path)

    # 8. Wrong schema_version
    bad_schema = {"schema_version": 99, "files": []}
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({}, bad_schema), tmp_path)

    # 9. Wrong root JSON type
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"app_settings.json": b"[1,2,3]"}), tmp_path)
    with pytest.raises(BackupValidationError):
        preview_profile_restore(_make_custom_zip({"memory.json": b'{"not":"list"}'}), tmp_path)


def test_preview_restore_binding_onetime_and_staging_cleanup(tmp_path):
    _seed_profile(tmp_path)
    zip_bytes, _, _ = export_profile_zip(tmp_path, include_sessions=True)
    # Modify local file to verify preview does NOT touch disk.
    settings_path = tmp_path / "data" / "app_settings.json"
    local_cfg = json.loads(settings_path.read_text(encoding="utf-8"))
    local_cfg["ui_language"] = "pl"
    atomic_write_json(settings_path, local_cfg, mode=0o600, keep_backup=False)

    preview = preview_profile_restore(zip_bytes, tmp_path)
    assert preview["ok"] is True
    assert preview["sha256_verified"] is True
    assert preview["local_secrets_preserved"] is True
    assert json.loads(settings_path.read_text(encoding="utf-8"))["ui_language"] == "pl"

    pid = preview["preview_id"]
    sha = preview["zip_sha256"]
    staged_file = tmp_path / "data" / "backups" / ".preview_staging" / f"{pid}.zip"
    assert staged_file.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(staged_file.stat().st_mode) == 0o600

    # confirm=False rejected
    with pytest.raises(BackupValidationError):
        apply_profile_restore(pid, tmp_path, confirm=False, expected_zip_sha256=sha)

    # Tampered staged file rejected and cleaned up.
    staged_file.write_bytes(b"TAMPERED")
    with pytest.raises(BackupValidationError):
        apply_profile_restore(pid, tmp_path, confirm=True, expected_zip_sha256=sha)
    assert not staged_file.exists()

    # Reusing consumed preview_id rejected.
    with pytest.raises(BackupValidationError):
        apply_profile_restore(pid, tmp_path, confirm=True, expected_zip_sha256=sha)

    # Expired preview_id rejected and cleaned up.
    preview2 = preview_profile_restore(zip_bytes, tmp_path)
    pid2 = preview2["preview_id"]
    staged2 = tmp_path / "data" / "backups" / ".preview_staging" / f"{pid2}.zip"
    with _PREVIEW_LOCK:
        _PREVIEW_REGISTRY[pid2]["expires_at"] = time.time() - 5
    with pytest.raises(BackupValidationError):
        apply_profile_restore(pid2, tmp_path, confirm=True)
    assert not staged2.exists()


def test_internal_pre_restore_backup_rotation_and_full_rollback(tmp_path):
    secrets_map = _seed_profile(tmp_path)
    # Export a profile with ui_language="en"
    zip_bytes, _, _ = export_profile_zip(tmp_path, include_sessions=True)

    # Change local state to ui_language="pl" keeping local secrets intact.
    settings_path = tmp_path / "data" / "app_settings.json"
    store = AppSettings(settings_path)
    store.data["ui_language"] = "pl"
    store.save()
    lstore = LearningStore(tmp_path / "data" / "learned_rules.json")
    astore = AutomationStore(tmp_path / "data" / "automations.json")

    # Add a new file in backup that doesn't exist locally (presets.json) to test deletion on rollback.
    new_cfg = json.dumps({"ui_language": "en", "ask_before_risky": False}).encode("utf-8")
    new_presets = json.dumps([{"id": "p1"}]).encode("utf-8")
    custom_zip = _make_custom_zip({"app_settings.json": new_cfg, "presets.json": new_presets})
    preview = preview_profile_restore(custom_zip, tmp_path)

    # Simulate failure on second file write (presets.json) -> rollback BOTH disk AND RAM!
    def fail_on_presets(arc_name, target, obj):
        if arc_name == "presets.json":
            raise OSError("simulated disk write failure")

    with pytest.raises(OSError, match="simulated disk write failure"):
        apply_profile_restore(
            preview["preview_id"],
            tmp_path,
            confirm=True,
            expected_zip_sha256=preview["zip_sha256"],
            settings_store=store,
            learning_store=lstore,
            automation_store=astore,
            write_file_hook=fail_on_presets,
        )

    # Disk AND RAM rolled back! Local secrets and LAN PIN intact!
    assert store.data["ui_language"] == "pl"
    assert store.data["llm"]["api_key"] == secrets_map["llm_key"]
    assert store.data["app_network"]["pin_hash"] == secrets_map["pin_hash"]
    disk_cfg = json.loads(settings_path.read_text(encoding="utf-8"))
    assert disk_cfg["ui_language"] == "pl"
    assert disk_cfg["llm"]["api_key"] == secrets_map["llm_key"]
    assert disk_cfg["app_network"]["pin_hash"] == secrets_map["pin_hash"]
    assert not (tmp_path / "data" / "presets.json").exists()

    # Check internal pre-restore snapshot preserves local secrets and is 0o600 on POSIX.
    snaps = list((tmp_path / "data" / "backups").glob("pre-restore-*.internal.zip"))
    assert len(snaps) >= 1
    newest = sorted(snaps)[-1]
    if os.name != "nt":
        assert stat.S_IMODE(newest.stat().st_mode) == 0o600
    with zipfile.ZipFile(newest, "r") as zf:
        meta = json.loads(zf.read("__internal_manifest__.json").decode("utf-8"))
        assert meta["internal_format"] == INTERNAL_PRE_RESTORE_FORMAT
        snap_cfg = json.loads(zf.read("app_settings.json").decode("utf-8"))
        assert snap_cfg["llm"]["api_key"] == secrets_map["llm_key"]
        assert snap_cfg["app_network"]["pin_hash"] == secrets_map["pin_hash"]

    # Rotation keeps only last PRE_RESTORE_KEEP_COUNT (5) files.
    bdir = tmp_path / "data" / "backups"
    for i in range(8):
        p = bdir / f"pre-restore-20261201-00000{i}.internal.zip"
        p.write_bytes(b"snap")
        os.utime(p, (1700000000 + i, 1700000000 + i))
    _rotate_internal_pre_restore_backups(bdir, keep=PRE_RESTORE_KEEP_COUNT)
    assert len(list(bdir.glob("pre-restore-*.internal.zip"))) == PRE_RESTORE_KEEP_COUNT

    # Successful restore merges settings while preserving local secrets & LAN PIN!
    preview_ok = preview_profile_restore(zip_bytes, tmp_path)
    result = apply_profile_restore(
        preview_ok["preview_id"],
        tmp_path,
        confirm=True,
        expected_zip_sha256=preview_ok["zip_sha256"],
        settings_store=store,
        learning_store=lstore,
        automation_store=astore,
    )
    assert result["ok"] is True
    assert result["local_secrets_preserved"] is True
    assert store.data["ui_language"] == "en"
    assert store.data["llm"]["api_key"] == secrets_map["llm_key"]
    assert store.data["provider_profiles"]["openai"]["api_key"] == secrets_map["openai_key"]
    assert store.data["mcp_servers"][0]["headers"]["Authorization"] == "Bearer " + secrets_map["mcp_token"]
    assert store.data["app_network"]["pin_hash"] == secrets_map["pin_hash"]


def test_backup_api_endpoints_lan_pin_and_scheduler_pause(tmp_path, monkeypatch):
    _seed_profile(tmp_path)
    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    # Set a LAN PIN in server settings store so remote requests are blocked with 401.
    import hashlib
    salt = "11" * 16
    pin_hash = hashlib.pbkdf2_hmac("sha256", b"1234", bytes.fromhex(salt), 100000).hex()
    server.settings_store.data["app_network"]["lan_enabled"] = True
    server.settings_store.data["app_network"]["port"] = 8765
    server.settings_store.data["app_network"]["pin_salt"] = salt
    server.settings_store.data["app_network"]["pin_hash"] = pin_hash
    server.settings_store.data["app_network"]["pin_hash_algo"] = "pbkdf2_sha256"
    server.settings_store.data["app_network"]["pin_iterations"] = 100000

    hdrs = {"Origin": "http://127.0.0.1:8765"}
    remote_client = TestClient(app, base_url="http://127.0.0.1:8765", client=("192.168.1.55", 50000))
    assert remote_client.post("/api/backup/export", json={"include_sessions": True}, headers=hdrs).status_code == 401
    assert remote_client.post("/api/backup/preview", files={"file": ("b.zip", b"abc", "application/zip")}, headers=hdrs).status_code == 401
    assert remote_client.post("/api/backup/restore", json={"preview_id": "x", "confirm": True}, headers=hdrs).status_code == 401

    # Local client succeeds + verify scheduler paused during restore and resumed in finally.
    local_client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))
    exp = local_client.post("/api/backup/export", json={"include_sessions": True})
    assert exp.status_code == 200
    assert exp.headers["content-type"].startswith("application/zip")
    assert "attachment;" in exp.headers.get("content-disposition", "")

    prev = local_client.post("/api/backup/preview", files={"file": ("backup.zip", exp.content, "application/zip")})
    assert prev.status_code == 200
    pdata = prev.json()
    assert pdata["ok"] is True

    scheduler = app.state.automation_scheduler
    events: list[str] = []
    orig_pause = scheduler.pause_and_drain
    orig_resume = scheduler.resume

    async def spy_pause(timeout=3.0):
        events.append("pause")
        return await orig_pause(timeout=timeout)

    def spy_resume():
        events.append("resume")
        return orig_resume()

    monkeypatch.setattr(scheduler, "pause_and_drain", spy_pause)
    monkeypatch.setattr(scheduler, "resume", spy_resume)

    res = local_client.post(
        "/api/backup/restore",
        json={"preview_id": pdata["preview_id"], "zip_sha256": pdata["zip_sha256"], "confirm": True},
    )
    assert res.status_code == 200
    assert res.json()["ok"] is True
    assert events == ["pause", "resume"]
    assert scheduler.paused is False


def test_backup_ui_i18n_parity_and_sw_r51():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app" / "ui.html").read_text(encoding="utf-8")
    css = (root / "app" / "static" / "nemo_addons.css").read_text(encoding="utf-8")
    js = (root / "app" / "static" / "nemo_addons.js").read_text(encoding="utf-8")
    i18n = (root / "app" / "static" / "nemo_i18n.js").read_text(encoding="utf-8")
    sw = (root / "app" / "static" / "nemo-sw.js").read_text(encoding="utf-8")

    for dom_id in ("nemoBackupSettings", "backupIncludeSessions", "backupExportBtn", "backupFileInput", "backupPreviewBtn", "backupRestoreBtn", "backupPreviewBox", "backupStatus", "backupLanNotice"):
        assert f'id="{dom_id}"' in html
    assert "const CACHE='nemo-shell-v1.5.1-r51';" in sw
    assert "backdrop-filter" not in (html + css + js).lower()

    # Verify 100% PL/EN parity for backup_* keys.
    pl_part, en_part = i18n.split("var EN = {", 1)
    pl_keys = set(re.findall(r"^\s*(backup_[a-z0-9_]+)\s*:", pl_part, re.M))
    en_keys = set(re.findall(r"^\s*(backup_[a-z0-9_]+)\s*:", en_part, re.M))
    assert len(pl_keys) >= 20
    assert pl_keys == en_keys
