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
    orig_pause = scheduler.pause
    orig_resume = scheduler.resume

    def spy_pause():
        events.append("pause")
        return orig_pause()

    def spy_resume():
        events.append("resume")
        return orig_resume()

    monkeypatch.setattr(scheduler, "pause", spy_pause)
    monkeypatch.setattr(scheduler, "resume", spy_resume)

    res = local_client.post(
        "/api/backup/restore",
        json={"preview_id": pdata["preview_id"], "zip_sha256": pdata["zip_sha256"], "confirm": True},
    )
    assert res.status_code == 200
    assert res.json()["ok"] is True
    assert events == ["pause", "resume"]
    assert scheduler.paused is False


def test_export_mcp_args_contextual_redaction_and_secret_check(tmp_path, monkeypatch):
    from app.profile_backup import BackupExportSecurityError, _collect_secret_values

    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    cfg = default_settings()
    cfg["mcp_servers"] = [
        {
            "name": "cli-mcp",
            "transport": "stdio",
            "command": "npx",
            "args": [
                "-y",
                "@modelcontextprotocol/server-demo",
                "--port",
                "8080",
                "--auth",
                "plain",
                "--token",
                "plain_tok_val",
                "--header",
                "X-Custom: plain_hdr_val",
                "-H",
                "X-Api-Key: plain_h_val",
                "-e",
                "FOO=plain_env_val",
                "--token=ghp_1234567890abcdef",
                "Authorization: Bearer bearer_plain_val",
                "--api-key",
                "plain_apikey_val",
                "--apikey",
                "plain_apikey2_val",
                "--password",
                "plain_pw_val",
                "--secret",
                "plain_sec_val",
                "--client-secret",
                "plain_csec_val",
                "CUSTOM_TOKEN=plain_kv_val",
            ],
            "enabled": True,
        }
    ]
    atomic_write_json(data / "app_settings.json", cfg, mode=0o600, keep_backup=False)

    # _collect_secret_values must capture all secret values from mcp_servers[].args
    collected = _collect_secret_values(cfg)
    expected_secrets = (
        "plain",
        "plain_tok_val",
        "plain_hdr_val",
        "plain_h_val",
        "plain_env_val",
        "ghp_1234567890abcdef",
        "bearer_plain_val",
        "plain_apikey_val",
        "plain_apikey2_val",
        "plain_pw_val",
        "plain_sec_val",
        "plain_csec_val",
        "plain_kv_val",
    )
    for secret in expected_secrets:
        assert secret in collected, f"Missing collected secret: {secret}"

    # Export ZIP must redact all secret values while keeping safe args
    zip_bytes, _name, _manifest = export_profile_zip(tmp_path, include_sessions=False)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        raw_settings_json = zf.read("app_settings.json").decode("utf-8")
        exported = json.loads(raw_settings_json)

    args_out = exported["mcp_servers"][0]["args"]
    assert "-y" in args_out
    assert "@modelcontextprotocol/server-demo" in args_out
    assert "--port" in args_out and "8080" in args_out
    assert ["--auth", "[REDACTED]"] == args_out[args_out.index("--auth") : args_out.index("--auth") + 2]
    assert ["--token", "[REDACTED]"] == args_out[args_out.index("--token") : args_out.index("--token") + 2]
    assert ["--header", "X-Custom: [REDACTED]"] == args_out[args_out.index("--header") : args_out.index("--header") + 2]
    assert ["-H", "X-Api-Key: [REDACTED]"] == args_out[args_out.index("-H") : args_out.index("-H") + 2]
    assert ["-e", "FOO=[REDACTED]"] == args_out[args_out.index("-e") : args_out.index("-e") + 2]
    assert "--token=[REDACTED]" in args_out
    assert "Authorization: [REDACTED]" in args_out
    assert ["--api-key", "[REDACTED]"] == args_out[args_out.index("--api-key") : args_out.index("--api-key") + 2]
    assert ["--apikey", "[REDACTED]"] == args_out[args_out.index("--apikey") : args_out.index("--apikey") + 2]
    assert ["--password", "[REDACTED]"] == args_out[args_out.index("--password") : args_out.index("--password") + 2]
    assert ["--secret", "[REDACTED]"] == args_out[args_out.index("--secret") : args_out.index("--secret") + 2]
    assert ["--client-secret", "[REDACTED]"] == args_out[args_out.index("--client-secret") : args_out.index("--client-secret") + 2]
    assert "CUSTOM_TOKEN=[REDACTED]" in args_out

    for secret in expected_secrets:
        assert not re.search(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", raw_settings_json), f"Leaked in JSON: {secret}"
        assert not re.search(rb"(?<!\w)" + re.escape(secret.encode("utf-8")) + rb"(?!\w)", zip_bytes), f"Leaked in ZIP: {secret}"

    # Final sanity-check must abort export if _redact_mcp_args fails to mask a secret
    monkeypatch.setattr("app.profile_backup._redact_mcp_args", lambda raw_args: list(raw_args))
    with pytest.raises(BackupExportSecurityError):
        export_profile_zip(tmp_path, include_sessions=False)


def test_restore_returns_409_for_active_chat_and_automation_without_consuming_preview_id(tmp_path, monkeypatch):
    from app.session_persist import load_session_data

    _seed_profile(tmp_path)
    sfile = tmp_path / "data" / "sessions" / "sess1.json"
    restored_sess = json.loads(sfile.read_text(encoding="utf-8"))
    restored_sess["title"] = "Restored Session Title"
    restored_sess["messages"] = [{"role": "user", "content": "restored-marker-content"}]
    atomic_write_json(sfile, restored_sess, mode=0o600, keep_backup=False)

    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

    # Export clean backup with restored-marker-content, then create preview.
    exp = client.post("/api/backup/export", json={"include_sessions": True})
    assert exp.status_code == 200
    prev = client.post("/api/backup/preview", files={"file": ("backup.zip", exp.content, "application/zip")})
    assert prev.status_code == 200
    pdata = prev.json()
    pid = pdata["preview_id"]
    sha = pdata["zip_sha256"]
    staged_file = tmp_path / "data" / "backups" / ".preview_staging" / f"{pid}.zip"
    assert staged_file.is_file()

    # Overwrite disk and seed stale RAM session object.
    stale_sess = dict(restored_sess, title="Stale Title", messages=[{"role": "user", "content": "stale-ram-content"}])
    atomic_write_json(sfile, stale_sess, mode=0o600, keep_backup=False)

    class _StaleSession:
        def __init__(self):
            self.session_id = "sess1"
            self.saved = False

        def save(self, touch=True):
            self.saved = True
            atomic_write_json(sfile, stale_sess, mode=0o600, keep_backup=False)

    class _RunningTask:
        def done(self):
            return False

    stale_obj = _StaleSession()
    scheduler = app.state.automation_scheduler
    events: list[str] = []
    orig_pause = scheduler.pause
    orig_resume = scheduler.resume
    monkeypatch.setattr(scheduler, "pause", lambda: (events.append("pause"), orig_pause())[1])
    monkeypatch.setattr(scheduler, "resume", lambda: (events.append("resume"), orig_resume())[1])

    with server.SESSION_LOCK:
        server.SESSIONS["sess1"] = stale_obj
        server.ACTIVE_CHATS["sess1"] = {"task": _RunningTask()}
    try:
        # 1. Active chat -> 409, preview_id NOT consumed, scheduler paused then resumed.
        r1 = client.post("/api/backup/restore", json={"preview_id": pid, "zip_sha256": sha, "confirm": True})
        assert r1.status_code == 409
        assert events == ["pause", "resume"]
        assert scheduler.paused is False
        assert staged_file.is_file()
        assert pid in _PREVIEW_REGISTRY

        # 2. Clear active chat, add active automation -> 409, preview_id NOT consumed, scheduler paused then resumed.
        with server.SESSION_LOCK:
            server.ACTIVE_CHATS.pop("sess1", None)
        app.state.automation_runner.active["auto1"] = (_RunningTask(), object())
        events.clear()
        r2 = client.post("/api/backup/restore", json={"preview_id": pid, "zip_sha256": sha, "confirm": True})
        assert r2.status_code == 409
        assert events == ["pause", "resume"]
        assert scheduler.paused is False
        assert staged_file.is_file()
        assert pid in _PREVIEW_REGISTRY

        # 3. Clear active automation -> SAME preview_id now succeeds (200), clears stale RAM session, restores disk!
        app.state.automation_runner.active.pop("auto1", None)
        events.clear()
        r3 = client.post("/api/backup/restore", json={"preview_id": pid, "zip_sha256": sha, "confirm": True})
        assert r3.status_code == 200
        assert r3.json()["ok"] is True
        assert events == ["pause", "resume"]
        assert scheduler.paused is False
        assert not staged_file.exists()
        assert "sess1" not in server.SESSIONS
        assert stale_obj.saved is False

        loaded = load_session_data(tmp_path, "sess1")
        assert loaded is not None
        assert loaded["title"] == "Restored Session Title"
        assert loaded["messages"][0]["content"] == "restored-marker-content"
    finally:
        with server.SESSION_LOCK:
            server.ACTIVE_CHATS.pop("sess1", None)
            server.SESSIONS.pop("sess1", None)
        app.state.automation_runner.active.pop("auto1", None)


def test_restore_in_progress_gate_blocks_chat_automation_and_second_restore(tmp_path, monkeypatch):
    import threading
    from app.session_persist import load_session_data

    _seed_profile(tmp_path)
    sfile = tmp_path / "data" / "sessions" / "sess1.json"
    clean_sess = json.loads(sfile.read_text(encoding="utf-8"))
    clean_sess["title"] = "Restored Race Title"
    clean_sess["messages"] = [{"role": "user", "content": "restored-race-marker"}]
    atomic_write_json(sfile, clean_sess, mode=0o600, keep_backup=False)

    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    client = TestClient(app, base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000))

    # Export backup and create TWO independent previews.
    exp = client.post("/api/backup/export", json={"include_sessions": True})
    assert exp.status_code == 200
    prev1 = client.post("/api/backup/preview", files={"file": ("b1.zip", exp.content, "application/zip")}).json()
    prev2 = client.post("/api/backup/preview", files={"file": ("b2.zip", exp.content, "application/zip")}).json()
    pid1, sha1 = prev1["preview_id"], prev1["zip_sha256"]
    pid2, sha2 = prev2["preview_id"], prev2["zip_sha256"]
    staged2 = tmp_path / "data" / "backups" / ".preview_staging" / f"{pid2}.zip"
    assert staged2.is_file()

    # Overwrite session on disk to prove restore overwrites it cleanly without race overwrite.
    mutated_sess = dict(clean_sess, title="Before Restore", messages=[{"role": "user", "content": "before-restore-marker"}])
    atomic_write_json(sfile, mutated_sess, mode=0o600, keep_backup=False)

    # Gate events to pause restore #1 mid-flight deterministically.
    import app.profile_backup as pb
    entered_restore = threading.Event()
    release_restore = threading.Event()
    orig_apply = pb.apply_profile_restore

    def slow_apply(*args, **kwargs):
        entered_restore.set()
        assert release_restore.wait(timeout=5.0), "restore release timed out"
        return orig_apply(*args, **kwargs)

    monkeypatch.setattr(pb, "apply_profile_restore", slow_apply)

    restore_results: list[tuple[int, dict]] = []

    def run_restore_1():
        r = client.post("/api/backup/restore", json={"preview_id": pid1, "zip_sha256": sha1, "confirm": True})
        restore_results.append((r.status_code, r.json()))

    t1 = threading.Thread(target=run_restore_1)
    t1.start()
    try:
        assert entered_restore.wait(timeout=5.0), "restore #1 did not enter apply_profile_restore"
        scheduler = app.state.automation_scheduler
        assert app.state.restore_in_progress is True
        assert scheduler.paused is True

        # 1. Start chat during restore -> 409
        r_chat = client.post("/api/chat", json={"session_id": "sess1", "text": "overwrite attempt"})
        assert r_chat.status_code == 409
        assert r_chat.json()["error"] == "restore_in_progress"
        assert app.state.restore_in_progress is True
        assert scheduler.paused is True

        # 2. Manual automation start during restore -> 409
        r_auto = client.post("/api/automations/a1/run")
        assert r_auto.status_code == 409
        assert r_auto.json()["error"] == "restore_in_progress"
        assert app.state.restore_in_progress is True
        assert scheduler.paused is True

        # 3. Second parallel restore -> 409, preview_id #2 NOT consumed, scheduler STILL paused!
        r_rest2 = client.post("/api/backup/restore", json={"preview_id": pid2, "zip_sha256": sha2, "confirm": True})
        assert r_rest2.status_code == 409
        assert r_rest2.json()["error"] == "restore_in_progress"
        assert pid2 in _PREVIEW_REGISTRY
        assert staged2.is_file()
        assert app.state.restore_in_progress is True
        assert scheduler.paused is True
    finally:
        release_restore.set()
        t1.join(timeout=5.0)

    assert len(restore_results) == 1
    assert restore_results[0][0] == 200
    assert restore_results[0][1]["ok"] is True
    assert app.state.restore_in_progress is False
    assert app.state.automation_scheduler.paused is False

    # 5. Restored session was NOT overwritten by any blocked request during restore.
    loaded = load_session_data(tmp_path, "sess1")
    assert loaded is not None
    assert loaded["title"] == "Restored Race Title"
    assert loaded["messages"][0]["content"] == "restored-race-marker"

    # 4. After restore completes: chat start and manual automation run work again (not 409 restore_in_progress).
    async def _fake_runner_run(aid, trigger="manual"):
        return {"status": "ok", "changed": False, "summary": "done", "session_id": None}

    monkeypatch.setattr(app.state.automation_runner, "run", _fake_runner_run)
    r_auto_after = client.post("/api/automations/a1/run")
    assert r_auto_after.status_code in (200, 202)

    # Chat endpoint accepts request past the restore gate (stub empty text -> 400 proves gate is open).
    r_chat_after = client.post("/api/chat", json={"session_id": "sess1", "text": ""})
    assert r_chat_after.status_code == 400

    # Also verify gate and scheduler release after an error (400 bad preview_id).
    r_bad = client.post("/api/backup/restore", json={"preview_id": "nonexistent-id", "confirm": True})
    assert r_bad.status_code == 400
    assert app.state.restore_in_progress is False
    assert app.state.automation_scheduler.paused is False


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
