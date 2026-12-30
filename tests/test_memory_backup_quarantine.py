"""Comprehensive tests for PR 2: SQLite memory backup/restore, quarantine, storage health & onboarding."""
from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import stat
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.server as server
from app.memory_context import select_relevant_memories_with_trace
from app.memory_store import (
    DB_FILENAME,
    MemoryCorruptionError,
    MemoryStore,
    validate_and_normalize_restore_records,
)
from app.nemo_session import NemoSession
from app.onboarding import detect_needs_onboarding
from app.profile_backup import (
    BACKUP_SCHEMA_VERSION,
    INTERNAL_PRE_RESTORE_FORMAT,
    PRE_RESTORE_KEEP_COUNT,
    BackupExportSecurityError,
    BackupValidationError,
    _rotate_internal_pre_restore_backups,
    apply_profile_restore,
    export_profile_zip,
    preview_profile_restore,
)
from app.settings_store import AppSettings
from app.storage_safety import (
    atomic_write_json,
    get_memory_storage_health,
    get_storage_health,
    reset_storage_health,
)
from app.tools.nemo_tools import MemoryTool


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_backup_zip(files: dict[str, bytes], *, schema_version: int = BACKUP_SCHEMA_VERSION) -> bytes:
    manifest = {
        "schema_version": schema_version,
        "app_version": "1.5.2",
        "created_at": "2026-12-30T12:00:00Z",
        "settings_secrets_stripped": True,
        "content_redacted": True,
        "includes_sessions": False,
        "may_contain_sensitive_user_content": True,
        "files": [
            {"path": k, "size": len(v), "sha256": _sha256(v)}
            for k, v in sorted(files.items())
            if k != "manifest.json"
        ],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
        for name, raw in sorted(files.items()):
            zf.writestr(name, raw)
    return buf.getvalue()


def _assert_no_sqlite_artifacts(data_dir: Path) -> None:
    assert not (data_dir / f"{DB_FILENAME}-wal").exists()
    assert not (data_dir / f"{DB_FILENAME}-shm").exists()
    temps = list(data_dir.glob("*.tmp")) + list(data_dir.glob(".*.tmp"))
    assert temps == []


# ---------------------------------------------------------------------------
# 1 & 2. Export from SQLite (never stale memory.json), redaction, no raw DB
# ---------------------------------------------------------------------------


def test_export_uses_fresh_sqlite_not_stale_legacy_and_redacts_secrets(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = data_dir / "memory.json"
    stale_legacy = [{"id": "stale_1", "text": "STALE_LEGACY_ONLY_DO_NOT_EXPORT", "category": "knowledge"}]
    legacy_path.write_text(json.dumps(stale_legacy, ensure_ascii=False), encoding="utf-8")

    store = MemoryStore(tmp_path)
    store.initialize()
    # Delete stale migrated entry and add new SQLite-only entries including a synthetic secret.
    store.delete_entry("stale_1")
    secret = "sk-TESTBACKUPSECRET9876543210ABCDEF"
    old_e = store.add_entry(
        entry_id="old_e",
        text="Poprzedni port usługi to 7000",
        category="project",
        project="nemo",
        tags=["port"],
    )
    new_e = store.add_entry(
        entry_id="new_e",
        text=f"Nowy port 7001 z tokenem {secret}",
        category="project",
        project="nemo",
        tags=["port"],
        supersedes_id=old_e["id"],
        pinned=True,
        confidence=0.9,
        source_session_id="sess-xyz",
    )

    # Historical memory.json on disk is STILL stale.
    assert "STALE_LEGACY_ONLY_DO_NOT_EXPORT" in legacy_path.read_text(encoding="utf-8")

    zip_bytes, _name, manifest = export_profile_zip(tmp_path, include_sessions=False)
    assert secret.encode("utf-8") not in zip_bytes

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "memory.json" in names
        assert "memory.sqlite3" not in names  # never export raw sqlite DB

        raw_mem = zf.read("memory.json")
        # Manifest checksum covers generated memory.json
        entry = next(f for f in manifest["files"] if f["path"] == "memory.json")
        assert entry["size"] == len(raw_mem)
        assert entry["sha256"] == _sha256(raw_mem)

        exported = json.loads(raw_mem.decode("utf-8"))
        assert len(exported) == 2
        by_id = {x["id"]: x for x in exported}
        assert "stale_1" not in by_id
        assert by_id["old_e"]["status"] == "superseded"
        assert by_id["old_e"]["superseded_by_id"] == new_e["id"]
        assert by_id["new_e"]["supersedes_id"] == old_e["id"]
        assert by_id["new_e"]["pinned"] is True
        assert by_id["new_e"]["confidence"] == 0.9
        assert by_id["new_e"]["source_session_id"] == "sess-xyz"
        assert secret not in by_id["new_e"]["text"]
        assert "[REDACTED]" in by_id["new_e"]["text"]

    _assert_no_sqlite_artifacts(data_dir)


def test_export_migrates_legacy_when_sqlite_missing_and_aborts_on_corrupt_db(tmp_path):
    # Case A: legacy memory.json exists, no memory.sqlite3 yet
    leg_root = tmp_path / "legacy_only"
    (leg_root / "data").mkdir(parents=True, exist_ok=True)
    (leg_root / "data" / "memory.json").write_text(
        json.dumps([{"id": "l1", "text": "Legacy żółty wpis", "tags": ["użytkownik"]}], ensure_ascii=False),
        encoding="utf-8",
    )
    zip_bytes, _, _ = export_profile_zip(leg_root, include_sessions=False)
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        items = json.loads(zf.read("memory.json").decode("utf-8"))
        assert len(items) == 1 and items[0]["id"] == "l1" and items[0]["category"] == "user"
    assert (leg_root / "data" / DB_FILENAME).is_file()
    _assert_no_sqlite_artifacts(leg_root / "data")

    # Case B: corrupt SQLite DB + valid stale memory.json -> export MUST abort, never fall back
    bad_root = tmp_path / "corrupt_db"
    (bad_root / "data").mkdir(parents=True, exist_ok=True)
    (bad_root / "data" / "memory.json").write_text(json.dumps([{"id": "stale", "text": "STALE"}]), encoding="utf-8")
    (bad_root / "data" / DB_FILENAME).write_bytes(b"corrupt sqlite bytes!!!")
    with pytest.raises(BackupExportSecurityError):
        export_profile_zip(bad_root, include_sessions=False)
    _assert_no_sqlite_artifacts(bad_root / "data")


# ---------------------------------------------------------------------------
# 3 & 4 & 5. Restore to clean profile, legacy archive, optional memory.json
# ---------------------------------------------------------------------------


def test_restore_to_clean_profile_preserves_metadata_supersedes_ttl_and_fts(tmp_path):
    now = time.time()
    records = [
        {
            "id": "v1",
            "text": "Stary model językowy alpha",
            "category": "knowledge",
            "project": "ai",
            "tags": ["llm"],
            "created_at": now - 100,
            "source": "user_explicit",
            "confidence": 1.0,
            "status": "superseded",
            "superseded_by_id": "v2",
            "pinned": False,
        },
        {
            "id": "v2",
            "text": "Nowy żółty model językowy beta",
            "category": "project",
            "project": "ai",
            "tags": ["llm", "kolor"],
            "created_at": now - 10,
            "source": "tool_memory",
            "source_session_id": "s-42",
            "confidence": 0.85,
            "expires_at": now + 7200,
            "supersedes_id": "v1",
            "pinned": True,
        },
        {
            "id": "no_src",
            "text": "Wpis bez źródła w archiwum",
            "category": "user",
            "created_at": now,
            "source": "unknown_legacy_src",
        },
        # Invalid cycle & dangling target -> normalized safely with report
        {
            "id": "cyc_a",
            "text": "Cykl A",
            "category": "knowledge",
            "supersedes_id": "missing_id",
            "created_at": now,
        },
        {
            "id": "cyc_b",
            "text": "Cykl B",
            "category": "knowledge",
            "supersedes_id": "cyc_c",
            "created_at": now,
        },
        {
            "id": "cyc_c",
            "text": "Cykl C",
            "category": "knowledge",
            "supersedes_id": "cyc_b",
            "created_at": now,
        },
    ]
    zip_bytes = _make_backup_zip({"memory.json": json.dumps(records, ensure_ascii=False).encode("utf-8")})

    # Pre-existing historical memory.json on disk must NOT be overwritten or re-imported.
    target_root = tmp_path / "clean_target"
    (target_root / "data").mkdir(parents=True, exist_ok=True)
    hist_path = target_root / "data" / "memory.json"
    hist_bytes = json.dumps([{"id": "hist", "text": "HISTORICAL_DO_NOT_REIMPORT"}]).encode("utf-8")
    hist_path.write_bytes(hist_bytes)

    preview = preview_profile_restore(zip_bytes, target_root)
    assert preview["counts"]["backup"]["memories"] == 6
    assert preview["memory_restore_report"]["normalized_relations_count"] >= 2

    res = apply_profile_restore(
        preview["preview_id"],
        target_root,
        confirm=True,
        expected_zip_sha256=preview["zip_sha256"],
    )
    assert res["ok"] is True
    assert hist_path.read_bytes() == hist_bytes  # historical file untouched

    store = MemoryStore(target_root)
    all_rows = {r["id"]: r for r in store.export_all()}
    assert "hist" not in all_rows  # migration marker blocked re-import
    assert all_rows["v1"]["status"] == "superseded" and all_rows["v1"]["superseded_by_id"] == "v2"
    assert all_rows["v2"]["supersedes_id"] == "v1" and all_rows["v2"]["pinned"] is True
    assert all_rows["v2"]["confidence"] == 0.85 and all_rows["v2"]["source"] == "tool_memory"
    assert all_rows["v2"]["source_session_id"] == "s-42"
    assert all_rows["no_src"]["source"] == "imported_backup" and all_rows["no_src"]["confidence"] is None
    assert all_rows["cyc_a"]["supersedes_id"] is None

    # FTS5 immediately finds restored Polish text (without diacritics) and excludes superseded v1 from context
    sel, _ = select_relevant_memories_with_trace(target_root, "zolty model")
    assert [m["id"] for m in sel] == ["v2"]

    _assert_no_sqlite_artifacts(target_root / "data")


def test_restore_legacy_archive_without_metadata_and_archive_without_memory_json(tmp_path):
    # 1. Legacy archive without any new metadata fields
    legacy_zip = _make_backup_zip(
        {"memory.json": json.dumps([{"text": "Stara notatka", "tags": ["użytkownik"]}]).encode("utf-8")}
    )
    p1 = preview_profile_restore(legacy_zip, tmp_path)
    apply_profile_restore(p1["preview_id"], tmp_path, confirm=True)
    rows = MemoryStore(tmp_path).export_all()
    assert len(rows) == 1
    assert rows[0]["category"] == "user"
    assert rows[0]["source"] == "imported_backup"
    assert rows[0]["confidence"] is None
    assert rows[0]["status"] == "active"

    # 2. Archive without memory.json must NOT wipe existing SQLite memories
    no_mem_zip = _make_backup_zip({"app_settings.json": json.dumps({"ui_language": "en"}).encode("utf-8")})
    p2 = preview_profile_restore(no_mem_zip, tmp_path)
    assert p2["counts"]["local"]["memories"] == 1
    apply_profile_restore(p2["preview_id"], tmp_path, confirm=True)
    assert len(MemoryStore(tmp_path).export_all()) == 1
    _assert_no_sqlite_artifacts(tmp_path / "data")


# ---------------------------------------------------------------------------
# 6 & 7. Rollback restores previous SQLite DB & pre-restore snapshot rotation
# ---------------------------------------------------------------------------


def test_rollback_restores_previous_sqlite_and_snapshot_rotation_works(tmp_path):
    store = MemoryStore(tmp_path)
    orig = store.add_entry(entry_id="orig_1", text="Original SQLite entry", category="user")
    cfg_path = tmp_path / "data" / "app_settings.json"
    app_settings = AppSettings(cfg_path)
    app_settings.data["ui_language"] = "pl"
    app_settings.save()

    zip_bytes = _make_backup_zip(
        {
            "memory.json": json.dumps([{"id": "new_1", "text": "Incoming backup entry"}]).encode("utf-8"),
            "presets.json": json.dumps([{"id": "p1"}]).encode("utf-8"),
        }
    )
    preview = preview_profile_restore(zip_bytes, tmp_path)
    assert preview["counts"]["local"]["memories"] == 1

    # Fail AFTER memory.json rebuilt memory.sqlite3 (when writing presets.json) -> rollback must restore orig_1!
    def fail_on_presets(arc_name, target, obj):
        if arc_name == "presets.json":
            raise OSError("simulated failure after sqlite rebuild")

    with pytest.raises(OSError, match="simulated failure"):
        apply_profile_restore(
            preview["preview_id"],
            tmp_path,
            confirm=True,
            expected_zip_sha256=preview["zip_sha256"],
            settings_store=app_settings,
            write_file_hook=fail_on_presets,
        )

    rows_after = MemoryStore(tmp_path).export_all()
    assert [r["id"] for r in rows_after] == [orig["id"]]
    assert [r["id"] for r in MemoryStore(tmp_path).search_entries("Original")] == [orig["id"]]
    assert not (tmp_path / "data" / "presets.json").exists()

    # Check internal pre-restore snapshot contains memory.sqlite3 and is 0o600 on POSIX
    bdir = tmp_path / "data" / "backups"
    snaps = sorted(bdir.glob("pre-restore-*.internal.zip"))
    assert len(snaps) == 1
    if os.name != "nt":
        assert stat.S_IMODE(snaps[0].stat().st_mode) == 0o600
    with zipfile.ZipFile(snaps[0], "r") as zf:
        meta = json.loads(zf.read("__internal_manifest__.json").decode("utf-8"))
        assert meta["internal_format"] == INTERNAL_PRE_RESTORE_FORMAT
        assert "memory.sqlite3" in meta["files"]
        assert "memory.sqlite3" in zf.namelist()

    # Rotation keeps only PRE_RESTORE_KEEP_COUNT (5)
    for i in range(7):
        p = bdir / f"pre-restore-20261202-00000{i}.internal.zip"
        p.write_bytes(b"snap")
        os.utime(p, (1700000000 + i, 1700000000 + i))
    _rotate_internal_pre_restore_backups(bdir, keep=PRE_RESTORE_KEEP_COUNT)
    assert len(list(bdir.glob("pre-restore-*.internal.zip"))) == PRE_RESTORE_KEEP_COUNT
    _assert_no_sqlite_artifacts(tmp_path / "data")


# ---------------------------------------------------------------------------
# 8, 9, 10. Quarantine: corrupt DB, no legacy resurrection, failure safety, idempotency
# ---------------------------------------------------------------------------


def test_quarantine_corrupt_db_no_legacy_resurrection_and_storage_health(tmp_path, monkeypatch):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    # Old historical memory.json MUST NOT be resurrected after quarantine!
    (data_dir / "memory.json").write_text(
        json.dumps([{"id": "ghost", "text": "GHOST_MUST_NOT_RESURRECT"}]), encoding="utf-8"
    )
    db_path = data_dir / DB_FILENAME
    corrupt_bytes = b"this is not a valid sqlite database file!!!"
    db_path.write_bytes(corrupt_bytes)

    # Normal GET /api/memory automatically quarantines corrupt DB and recovers on fresh empty DB.
    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    client = TestClient(app)
    r_mem = client.get("/api/memory")
    assert r_mem.status_code == 200
    assert r_mem.json() == {"items": []}

    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    sh = r_health.json()["storage_health"]
    assert sh["status"] == "storage_warning"
    assert sh["memory_store"] == "quarantined"
    assert sh["memory_quarantine_count"] == 1
    assert sh["memory_last_reason"] == "corrupt_db"
    assert sh["warning_count"] == 1
    assert str(tmp_path) not in json.dumps(sh)

    qfiles = list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))
    assert len(qfiles) == 1
    assert qfiles[0].read_bytes() == corrupt_bytes
    if os.name != "nt":
        assert stat.S_IMODE(qfiles[0].stat().st_mode) == 0o600

    # Fresh DB is empty, writes work, and old memory.json ghost entry is NOT resurrected.
    store = MemoryStore(tmp_path)
    assert store.export_all() == []
    saved = store.add_entry(text="Nowy wpis po kwarantannie")
    assert [r["id"] for r in store.list_entries()] == [saved["id"]]
    # Subsequent healthy operations do NOT inflate warning_count.
    assert get_storage_health()["warning_count"] == 1

    # Idempotency 1: calling quarantine_and_reset on now-healthy DB is a no-op
    q_noop = store.quarantine_and_reset()
    assert q_noop["quarantined"] is False
    assert len(list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))) == 1

    # Idempotency 2: even if the exact same corrupt bytes reappear, no duplicate copy or extra warning
    db_path.write_bytes(corrupt_bytes)
    q_again = MemoryStore(tmp_path).quarantine_and_reset()
    assert q_again["quarantined"] is True
    assert q_again["created_new"] is False
    assert len(list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))) == 1
    assert get_memory_storage_health()["quarantine_count"] == 1
    assert get_storage_health()["warning_count"] == 1
    _assert_no_sqlite_artifacts(data_dir)


def test_failed_quarantine_preserves_original_corrupt_db_and_returns_503(tmp_path, monkeypatch):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / DB_FILENAME
    corrupt_bytes = b"corrupt original must stay untouched"
    db_path.write_bytes(corrupt_bytes)

    def fail_copy(self, _raw, _reason):
        raise OSError("disk full during quarantine")

    monkeypatch.setattr(MemoryStore, "_quarantine_copy_sqlite", fail_copy)

    # 1. Normal MemoryStore read fails cleanly with quarantine_failed leaving original intact
    with pytest.raises(MemoryCorruptionError) as exc_info:
        MemoryStore(tmp_path).list_entries()
    assert exc_info.value.code == "quarantine_failed"
    assert db_path.read_bytes() == corrupt_bytes
    assert get_storage_health()["memory_last_reason"] == "quarantine_failed"
    assert get_storage_health()["memory_store"] == "corrupt"
    assert get_storage_health()["warning_count"] == 1

    # 2. HTTP endpoint returns controlled 503 and does NOT inflate warning_count for same corrupt DB
    monkeypatch.setattr(server, "ROOT", tmp_path)
    client = TestClient(server.create_app())
    r = client.get("/api/memory")
    assert r.status_code == 503
    assert r.json()["error"] == "memory_store_corrupt"
    assert str(tmp_path) not in r.text
    assert db_path.read_bytes() == corrupt_bytes
    assert get_storage_health()["warning_count"] == 1
    _assert_no_sqlite_artifacts(data_dir)


def test_auto_quarantine_on_memory_store_read_tool_and_context_without_resurrection(tmp_path):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "memory.json").write_text(
        json.dumps([{"id": "ghost", "text": "GHOST_MUST_NOT_COME_BACK"}]), encoding="utf-8"
    )
    db_path = data_dir / DB_FILENAME
    corrupt_bytes = b"corrupt header for normal store read test"
    db_path.write_bytes(corrupt_bytes)

    # Direct MemoryStore.list_entries() without manual quarantine_and_reset()
    rows = MemoryStore(tmp_path).list_entries()
    assert rows == []
    assert len(list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))) == 1
    sh = get_storage_health()
    assert sh["memory_store"] == "quarantined"
    assert sh["memory_quarantine_count"] == 1
    assert sh["warning_count"] == 1

    # Subsequent corrupt DB also auto-recovers via context selection & MemoryTool
    import asyncio
    corrupt_bytes_2 = b"second distinct corrupt database payload"
    db_path.write_bytes(corrupt_bytes_2)
    sel, trace = select_relevant_memories_with_trace(tmp_path, "ghost")
    assert sel == [] and trace == []
    assert get_storage_health()["memory_quarantine_count"] == 2
    assert get_storage_health()["warning_count"] == 2

    corrupt_bytes_3 = b"third distinct corrupt database payload"
    db_path.write_bytes(corrupt_bytes_3)
    res_list = asyncio.run(MemoryTool(root=tmp_path).execute(action="list"))
    assert res_list.ok and json.loads(res_list.output) == []
    assert get_storage_health()["memory_quarantine_count"] == 3
    _assert_no_sqlite_artifacts(data_dir)


def test_export_and_preview_do_not_quarantine_or_reset_corrupt_db(tmp_path):
    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / DB_FILENAME
    corrupt_bytes = b"corrupt bytes export/preview must not reset"
    db_path.write_bytes(corrupt_bytes)

    # 1. Export aborts with BackupExportSecurityError, no quarantine, original intact
    with pytest.raises(BackupExportSecurityError):
        export_profile_zip(tmp_path, include_sessions=False)
    assert db_path.read_bytes() == corrupt_bytes
    assert not (data_dir / "quarantine").exists()

    # 2. Preview restore does NOT quarantine or reset the corrupt DB
    zip_bytes = _make_backup_zip({"memory.json": json.dumps([{"id": "m1", "text": "Fresh"}]).encode("utf-8")})
    preview = preview_profile_restore(zip_bytes, tmp_path)
    assert preview["ok"] is True
    assert preview["counts"]["local"]["memories"] == 0
    assert db_path.read_bytes() == corrupt_bytes
    assert not (data_dir / "quarantine").exists()

    # 3. Repeated non-destructive calls do NOT inflate warning_count for the same corrupt DB
    assert get_storage_health()["warning_count"] == 1
    for _ in range(3):
        with pytest.raises(MemoryCorruptionError):
            MemoryStore(tmp_path).initialize(auto_quarantine=False)
    assert get_storage_health()["warning_count"] == 1
    _assert_no_sqlite_artifacts(data_dir)


def test_concurrent_first_operations_produce_single_quarantine_copy(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    reset_storage_health()
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / DB_FILENAME
    corrupt_bytes = b"concurrent corrupt sqlite database payload"
    db_path.write_bytes(corrupt_bytes)

    def worker(_idx: int):
        return MemoryStore(tmp_path).list_entries()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert all(r == [] for r in results)
    qfiles = list((data_dir / "quarantine").glob(f"{DB_FILENAME}.*.corrupt.sqlite3"))
    assert len(qfiles) == 1
    assert qfiles[0].read_bytes() == corrupt_bytes
    sh = get_storage_health()
    assert sh["memory_store"] == "quarantined"
    assert sh["memory_quarantine_count"] == 1
    assert sh["warning_count"] == 1
    _assert_no_sqlite_artifacts(data_dir)


# ---------------------------------------------------------------------------
# 11. Onboarding: empty SQLite doesn't block, non-empty & corrupt block
# ---------------------------------------------------------------------------


def test_onboarding_sqlite_empty_nonempty_and_corrupt(tmp_path):
    # Fresh empty profile with initialized empty SQLite DB -> onboarding still needed
    r_empty = tmp_path / "empty_db"
    MemoryStore(r_empty).initialize()
    assert detect_needs_onboarding(r_empty, {}, r_empty / "data" / "app_settings.json") is True

    # Non-empty SQLite DB -> onboarding suppressed
    r_full = tmp_path / "full_db"
    MemoryStore(r_full).add_entry(text="User data present")
    assert detect_needs_onboarding(r_full, {}, r_full / "data" / "app_settings.json") is False

    # Corrupt SQLite DB -> treated cautiously as existing data (does not force onboarding)
    r_bad = tmp_path / "bad_db"
    (r_bad / "data").mkdir(parents=True, exist_ok=True)
    (r_bad / "data" / DB_FILENAME).write_bytes(b"corrupt sqlite bytes")
    assert detect_needs_onboarding(r_bad, {}, r_bad / "data" / "app_settings.json") is False


# ---------------------------------------------------------------------------
# 13 & 14. restore_in_progress gate and frozen KV-Cache / memory schema
# ---------------------------------------------------------------------------


def test_restore_in_progress_blocks_backup_and_memory_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    client = TestClient(app)
    app.state.restore_in_progress = True
    try:
        assert client.post("/api/memory", json={"text": "blocked"}).status_code == 409
        assert client.post("/api/backup/restore", json={"preview_id": "x", "confirm": True}).status_code == 409
    finally:
        app.state.restore_in_progress = False


def test_kv_cache_and_memory_schema_remain_frozen(tmp_path):
    expected_raw_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["save", "search", "list", "delete"]},
            "text": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "id": {"type": "string"},
            "limit": {"type": "integer", "default": 20},
            "category": {"type": "string", "enum": ["user", "project", "episodic", "knowledge"]},
            "project": {"type": "string"},
        },
        "required": ["action"],
    }
    assert MemoryTool.parameters == expected_raw_schema
    sess = NemoSession(tmp_path, {}, "kv-pr2", "workspace", load_existing=False)
    tools = sess._get_kv_tool_params()
    assert len(tools) == 36
    assert sess._get_kv_prefix_bytes() == sess._get_kv_prefix_bytes()
