"""Local SQLite FTS5 memory store for Anonymous Agent (Nemo) — v1.6.0 PR 1.

Pure Python stdlib (sqlite3). Zero external dependencies.
Uses rollback journal mode (journal_mode=DELETE, synchronous=FULL) so no -wal/-shm
files remain after connection close.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import secrets
from typing import Any, Callable, Iterator

from app.storage_safety import (
    _chmod_best_effort,
    _fsync_directory,
    _harden_permissions,
    _is_posix,
    _record_warning,
    record_memory_store_health,
)

_LOGGER = logging.getLogger("nemo.memory_store")

SCHEMA_VERSION = 1
DB_FILENAME = "memory.sqlite3"
LEGACY_FILENAME = "memory.json"

VALID_MEMORY_CATEGORIES: tuple[str, ...] = ("user", "project", "episodic", "knowledge")
VALID_MEMORY_SOURCES: tuple[str, ...] = (
    "user_explicit",
    "tool_memory",
    "migrated_legacy",
    "imported_backup",
)
PUBLIC_API_MEMORY_SOURCES: tuple[str, ...] = ("user_explicit", "tool_memory")
VALID_MEMORY_STATUSES: tuple[str, ...] = ("active", "superseded")
VALID_API_STATUS_FILTERS: tuple[str, ...] = ("active", "superseded", "expired", "all")

_REQUIRED_MEMORIES_COLUMNS: frozenset[str] = frozenset({
    "id", "text", "category", "project", "tags_json", "created_at", "updated_at",
    "source", "source_session_id", "confidence", "expires_at",
    "supersedes_id", "superseded_by_id", "status", "pinned",
    "text_norm", "tags_norm", "project_norm",
})
_REQUIRED_META_COLUMNS: frozenset[str] = frozenset({"key", "value"})
_REQUIRED_FTS_TRIGGERS: frozenset[str] = frozenset({"memories_ai", "memories_ad", "memories_au"})

DEFAULT_CONFIDENCE_BY_SOURCE: dict[str, float | None] = {
    "user_explicit": 1.0,
    "tool_memory": 0.8,
    "migrated_legacy": None,
    "imported_backup": None,
}

MAX_TOOL_TEXT_LEN = 1000
MAX_API_TEXT_LEN = 100_000
MAX_PROJECT_LEN = 120
MAX_SESSION_ID_LEN = 128
MAX_TOOL_TAGS = 20
MAX_TOOL_TAG_LEN = 40
MAX_API_TAGS = 30
MAX_API_TAG_LEN = 60

# Polskie znaki -> ASCII dla lepszego matchingu (zachowanie zgodne z app/memory_context.py)
PL_TO_ASCII = str.maketrans({
    "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n",
    "ó": "o", "ś": "s", "ź": "z", "ż": "z",
    "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N",
    "Ó": "O", "Ś": "S", "Ź": "Z", "Ż": "Z",
})

_WS_RE = re.compile(r"\s+")
_INTEGRITY_CACHE_LOCK = threading.Lock()
_VERIFIED_DB_STATS: dict[tuple[str, bool], tuple[int, int, int]] = {}
_DB_LOCKS_LOCK = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
_FTS5_AVAILABLE_CACHE: bool | None = None
_FTS5_PROBE_LOCK = threading.Lock()
_WARNING_HASH_MAX_BYTES = 64 * 1024 * 1024


def _get_db_lock(db_path: Path | str) -> threading.RLock:
    """Return a per-database RLock so concurrent MemoryStore instances never race on init/quarantine."""
    key = str(Path(db_path).resolve())
    with _DB_LOCKS_LOCK:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


class MemoryStoreError(Exception):
    """Base controlled exception for MemoryStore failures."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


class MemoryValidationError(MemoryStoreError):
    """Raised when memory input fails schema or bounds validation."""


class MemoryNotFoundError(MemoryStoreError):
    """Raised when a target memory ID does not exist."""


class MemoryConflictError(MemoryStoreError):
    """Raised when a supersedes operation violates graph invariants."""


class MemoryCorruptionError(MemoryStoreError):
    """Raised when SQLite integrity check fails or database is unreadable."""


def normalize_text(text: str) -> str:
    """Normalizuje tekst: lowercase, usuwa polskie diakrytyki (w tym ł -> l), standaryzuje spacje."""
    if not text:
        return ""
    # NFC before PL_TO_ASCII ensures decomposed Polish characters map cleanly too.
    t = unicodedata.normalize("NFC", str(text))
    t = t.translate(PL_TO_ASCII)
    t = t.lower()
    t = _WS_RE.sub(" ", t)
    return t.strip()


def detect_fts5_available() -> bool:
    """Detect whether the runtime SQLite build supports FTS5 with unicode61 remove_diacritics 2."""
    global _FTS5_AVAILABLE_CACHE
    with _FTS5_PROBE_LOCK:
        if _FTS5_AVAILABLE_CACHE is not None:
            return _FTS5_AVAILABLE_CACHE
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE __nemo_fts5_probe "
                "USING fts5(x, tokenize='unicode61 remove_diacritics 2')"
            )
            conn.execute("DROP TABLE __nemo_fts5_probe")
            _FTS5_AVAILABLE_CACHE = True
        except sqlite3.OperationalError:
            _FTS5_AVAILABLE_CACHE = False
        finally:
            conn.close()
        return _FTS5_AVAILABLE_CACHE


def normalize_category_lossy(category: Any) -> str:
    """Boundary helper matching legacy behavior: unknown/empty category -> 'knowledge'."""
    if not isinstance(category, str):
        return "knowledge"
    cat = category.strip().lower()
    return cat if cat in VALID_MEMORY_CATEGORIES else "knowledge"


def _legacy_infer_category(entry: dict[str, Any]) -> str:
    """Infer category for legacy entries missing the field."""
    raw_cat = entry.get("category")
    if isinstance(raw_cat, str) and raw_cat.strip():
        return normalize_category_lossy(raw_cat)
    raw_tags = entry.get("tags")
    if isinstance(raw_tags, list):
        tags_lower = [str(t).strip().lower() for t in raw_tags]
        if "użytkownik" in tags_lower or "user" in tags_lower:
            return "user"
    return "knowledge"


def normalize_tags(
    tags: Any,
    *,
    max_tags: int = MAX_API_TAGS,
    max_tag_len: int = MAX_API_TAG_LEN,
) -> list[str]:
    """Normalize, truncate, deduplicate, and bound tag lists."""
    if tags is None:
        return []
    if not isinstance(tags, (list, tuple, set)):
        raise MemoryValidationError("invalid_tags", "tags must be a list of strings")
    result: list[str] = []
    seen_norm: set[str] = set()
    for raw in tags:
        s = str(raw).strip()
        if not s:
            continue
        s = s[:max_tag_len].strip()
        if not s:
            continue
        key = normalize_text(s)
        if not key or key in seen_norm:
            continue
        seen_norm.add(key)
        result.append(s)
        if len(result) >= max_tags:
            break
    return result


def _validate_confidence(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryValidationError("invalid_confidence", "confidence must be a float between 0.0 and 1.0 or null")
    f = float(value)
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        raise MemoryValidationError("invalid_confidence", "confidence must be in range 0.0..1.0")
    return f


def _validate_expires_at(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryValidationError("invalid_expires_at", "expires_at must be a finite epoch number or null")
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        raise MemoryValidationError("invalid_expires_at", "expires_at must be a non-negative finite epoch number")
    return f


def _validate_ttl_hours(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryValidationError("invalid_ttl_hours", "ttl_hours must be a positive number")
    f = float(value)
    if not math.isfinite(f) or f <= 0.0:
        raise MemoryValidationError("invalid_ttl_hours", "ttl_hours must be greater than 0")
    return f


def _validate_epoch_optional(value: Any, default: float | None = None) -> float | None:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    f = float(value)
    if not math.isfinite(f) or f < 0.0:
        return default
    return f


def _validate_text(text: Any, *, max_len: int = MAX_API_TEXT_LEN) -> str:
    if text is None:
        raise MemoryValidationError("empty", "text cannot be empty")
    s = str(text).strip()
    if not s:
        raise MemoryValidationError("empty", "text cannot be empty")
    if len(s) > max_len:
        raise MemoryValidationError("limit_exceeded", f"text exceeds limit of {max_len}")
    return s


def _validate_category(category: str) -> str:
    if not isinstance(category, str):
        raise MemoryValidationError("invalid_category", "category must be a string")
    cat = category.strip().lower()
    if cat not in VALID_MEMORY_CATEGORIES:
        raise MemoryValidationError("invalid_category", f"unsupported category: {category!r}")
    return cat


def _validate_source(source: str) -> str:
    if not isinstance(source, str):
        raise MemoryValidationError("invalid_source", "source must be a string")
    src = source.strip().lower()
    if src not in VALID_MEMORY_SOURCES:
        raise MemoryValidationError("invalid_source", f"unsupported source: {source!r}")
    return src


def _validate_status(status: str) -> str:
    if not isinstance(status, str):
        raise MemoryValidationError("invalid_status", "status must be a string")
    st = status.strip().lower()
    if st not in VALID_MEMORY_STATUSES:
        raise MemoryValidationError("invalid_status", f"unsupported status: {status!r}")
    return st


def _validate_optional_str(value: Any, *, max_len: int, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MemoryValidationError(f"invalid_{field}", f"{field} must be a string or null")
    s = value.strip()
    return s[:max_len] if s else None


def _tags_to_norm(tags: list[str]) -> str:
    return " ".join(part for part in (normalize_text(t) for t in tags) if part)


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_tags = row["tags_json"]
    try:
        parsed_tags = json.loads(raw_tags) if raw_tags else []
        if not isinstance(parsed_tags, list):
            parsed_tags = []
    except (ValueError, TypeError):
        parsed_tags = []
    return {
        "id": str(row["id"]),
        "text": str(row["text"]),
        "category": str(row["category"]),
        "project": str(row["project"] or ""),
        "tags": [str(t) for t in parsed_tags],
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]) if row["updated_at"] is not None else None,
        "source": str(row["source"]),
        "source_session_id": str(row["source_session_id"]) if row["source_session_id"] is not None else None,
        "confidence": float(row["confidence"]) if row["confidence"] is not None else None,
        "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
        "supersedes_id": str(row["supersedes_id"]) if row["supersedes_id"] is not None else None,
        "superseded_by_id": str(row["superseded_by_id"]) if row["superseded_by_id"] is not None else None,
        "status": str(row["status"]),
        "pinned": bool(row["pinned"]),
    }


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class MemoryStore:
    """Thread-safe, handle-free SQLite FTS5 store rooted at `<root>/data/memory.sqlite3`."""

    def __init__(
        self,
        root: Path | str,
        *,
        force_disable_fts5: bool = False,
        auto_quarantine: bool = True,
    ):
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.db_path = self.data_dir / DB_FILENAME
        self.legacy_path = self.data_dir / LEGACY_FILENAME
        self._force_disable_fts5 = bool(force_disable_fts5)
        self._auto_quarantine = bool(auto_quarantine)
        self.fts5_enabled: bool = (not self._force_disable_fts5) and detect_fts5_available()
        self.migration_status: dict[str, Any] = {"state": "not_initialized"}
        self._init_lock = _get_db_lock(self.db_path)
        self._initialized_sig: tuple[int, int, int] | None = None

    def _warning_dedup_key(self, *, raw_sha256: str | None = None) -> str | None:
        """Compute an internal-only dedup key for the current DB file state (never exposed in API)."""
        try:
            resolved = str(self.db_path.resolve())
            if raw_sha256 is not None:
                return f"{resolved}|sha256:{raw_sha256}"
            st = os.stat(self.db_path)
            if st.st_size <= _WARNING_HASH_MAX_BYTES:
                digest = hashlib.sha256(self.db_path.read_bytes()).hexdigest()
                return f"{resolved}|sha256:{digest}"
            return f"{resolved}|stat:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            return None

    @contextmanager
    def _connect(self, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
        if not readonly:
            self.data_dir.mkdir(parents=True, exist_ok=True)
        conn: sqlite3.Connection | None = None
        try:
            if readonly:
                uri = self.db_path.resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
            else:
                conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            # Enforce exact PRAGMAs on every connection; never use WAL.
            if not readonly:
                conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        except sqlite3.DatabaseError as exc:
            if self._looks_corrupt_error(exc):
                record_memory_store_health(
                    "corrupt",
                    reason="corrupt_db",
                    warning=True,
                    dedup_key=self._warning_dedup_key(),
                )
                _LOGGER.warning("SQLite memory store database error detected")
                raise MemoryCorruptionError("memory_store_corrupt", str(exc)) from exc
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if not readonly and self.db_path.exists():
                _harden_permissions(self.db_path, 0o600)

    @staticmethod
    def _looks_corrupt_error(exc: BaseException) -> bool:
        msg = str(exc).lower()
        return any(
            marker in msg
            for marker in (
                "not a database",
                "malformed",
                "corrupt",
                "file is encrypted",
                "database disk image",
                "damaged",
            )
        )

    def _run_integrity_check(self, conn: sqlite3.Connection) -> None:
        try:
            row = conn.execute("PRAGMA quick_check(1)").fetchone()
        except sqlite3.DatabaseError as exc:
            record_memory_store_health(
                "corrupt",
                reason="corrupt_db",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            raise MemoryCorruptionError("memory_store_corrupt", str(exc)) from exc
        result = str(row[0]).strip().lower() if row and row[0] is not None else "error"
        if result != "ok":
            record_memory_store_health(
                "corrupt",
                reason="corrupt_db",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite memory store quick_check failed")
            raise MemoryCorruptionError("memory_store_corrupt", f"integrity check failed: {result}")

    def _has_fts5_table(self, conn: sqlite3.Connection) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories_fts'"
        ).fetchone()
        return row is not None

    def _create_schema_v1(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                text TEXT NOT NULL,
                category TEXT NOT NULL CHECK(category IN ('user', 'project', 'episodic', 'knowledge')),
                project TEXT NOT NULL DEFAULT '',
                tags_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                updated_at REAL,
                source TEXT NOT NULL CHECK(source IN ('user_explicit', 'tool_memory', 'migrated_legacy', 'imported_backup')),
                source_session_id TEXT,
                confidence REAL CHECK(confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
                expires_at REAL,
                supersedes_id TEXT,
                superseded_by_id TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'superseded')),
                pinned INTEGER NOT NULL DEFAULT 0 CHECK(pinned IN (0, 1)),
                text_norm TEXT NOT NULL DEFAULT '',
                tags_norm TEXT NOT NULL DEFAULT '',
                project_norm TEXT NOT NULL DEFAULT '',
                FOREIGN KEY (supersedes_id) REFERENCES memories(id) ON DELETE SET NULL,
                FOREIGN KEY (superseded_by_id) REFERENCES memories(id) ON DELETE SET NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_status_expires ON memories(status, expires_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_category ON memories(category)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_project_norm ON memories(project_norm)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_source ON memories(source)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_pinned ON memories(pinned) WHERE pinned = 1")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        if self.fts5_enabled:
            self._create_fts5_objects(conn)
        conn.execute(
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('fts5_enabled', ?)",
            ("1" if self.fts5_enabled else "0",),
        )
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _create_fts5_objects(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                id UNINDEXED,
                text_norm,
                tags_norm,
                project_norm,
                tokenize='unicode61 remove_diacritics 2'
            )
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                INSERT INTO memories_fts(id, text_norm, tags_norm, project_norm)
                VALUES (new.id, new.text_norm, new.tags_norm, new.project_norm);
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                DELETE FROM memories_fts WHERE id = old.id;
            END
            """
        )
        conn.execute(
            """
            CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF id, text_norm, tags_norm, project_norm ON memories BEGIN
                DELETE FROM memories_fts WHERE id = old.id;
                INSERT INTO memories_fts(id, text_norm, tags_norm, project_norm)
                VALUES (new.id, new.text_norm, new.tags_norm, new.project_norm);
            END
            """
        )

    def _ensure_schema_v1_integrity(self, conn: sqlite3.Connection) -> None:
        """Verify required tables/columns for user_version=1 and upgrade fallback DBs to FTS5."""
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing_tables = {"memories", "memory_meta"} - tables
        if missing_tables:
            record_memory_store_health(
                "schema_incomplete",
                reason="schema_incomplete",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite memory store user_version=1 is missing required tables")
            raise MemoryCorruptionError(
                "memory_schema_incomplete",
                f"missing required tables for user_version=1: {sorted(missing_tables)}",
            )

        mem_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        meta_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(memory_meta)").fetchall()}
        if not _REQUIRED_MEMORIES_COLUMNS.issubset(mem_cols) or not _REQUIRED_META_COLUMNS.issubset(meta_cols):
            record_memory_store_health(
                "schema_incomplete",
                reason="schema_incomplete",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite memory store user_version=1 is missing required columns")
            raise MemoryCorruptionError(
                "memory_schema_incomplete",
                "required columns missing in memories or memory_meta",
            )

        has_fts = self._has_fts5_table(conn)
        existing_triggers = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='memories'"
            ).fetchall()
        }
        missing_triggers = _REQUIRED_FTS_TRIGGERS - existing_triggers

        if self.fts5_enabled and (not has_fts or missing_triggers):
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._create_fts5_objects(conn)
                conn.execute("DELETE FROM memories_fts")
                conn.execute(
                    """
                    INSERT INTO memories_fts(id, text_norm, tags_norm, project_norm)
                    SELECT id, text_norm, tags_norm, project_norm FROM memories
                    """
                )
                conn.execute(
                    "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('fts5_enabled', '1')"
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return

        actual_fts_flag = "1" if (self.fts5_enabled and has_fts) else "0"
        cur_flag_row = conn.execute(
            "SELECT value FROM memory_meta WHERE key = 'fts5_enabled'"
        ).fetchone()
        if cur_flag_row is None or str(cur_flag_row["value"]) != actual_fts_flag:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('fts5_enabled', ?)",
                    (actual_fts_flag,),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def _migrate_schema_by_user_version(self, conn: sqlite3.Connection) -> None:
        version_row = conn.execute("PRAGMA user_version").fetchone()
        version = int(version_row[0]) if version_row else 0
        if version == 0:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._create_schema_v1(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        elif version == SCHEMA_VERSION:
            self._ensure_schema_v1_integrity(conn)
        elif version > SCHEMA_VERSION:
            record_memory_store_health(
                "corrupt",
                reason="unsupported_schema_version",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            raise MemoryStoreError(
                "unsupported_schema_version",
                f"database user_version={version} is newer than supported {SCHEMA_VERSION}",
            )
        else:
            record_memory_store_health(
                "corrupt",
                reason="unsupported_schema_version",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            raise MemoryStoreError(
                "unsupported_schema_version",
                f"unsupported database user_version={version}",
            )

    def _set_meta(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES (?, ?)",
            (key, str(value)),
        )

    def _get_meta(self, conn: sqlite3.Connection, key: str) -> str | None:
        row = conn.execute("SELECT value FROM memory_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def _maybe_migrate_legacy(self, conn: sqlite3.Connection) -> dict[str, Any]:
        if self._get_meta(conn, "legacy_migration_completed") == "1":
            return {
                "state": "already_migrated",
                "migrated_at": self._get_meta(conn, "legacy_migration_at"),
                "imported": int(self._get_meta(conn, "legacy_imported_count") or "0"),
                "skipped": int(self._get_meta(conn, "legacy_skipped_count") or "0"),
                "source_sha256": self._get_meta(conn, "legacy_source_sha256") or "",
            }

        existing_count = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        if existing_count > 0:
            _record_warning()
            _LOGGER.warning(
                "Skipping legacy memory.json import because SQLite table already has rows without migration marker"
            )
            return {
                "state": "skipped_nonempty_db",
                "existing_count": existing_count,
                "imported": 0,
                "skipped": 0,
                "source_sha256": "",
            }

        if not self.legacy_path.is_file():
            now_s = str(time.time())
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._set_meta(conn, "legacy_migration_completed", "1")
                self._set_meta(conn, "legacy_migration_at", now_s)
                self._set_meta(conn, "legacy_imported_count", "0")
                self._set_meta(conn, "legacy_skipped_count", "0")
                self._set_meta(conn, "legacy_source_sha256", "")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            return {
                "state": "no_legacy_file",
                "migrated_at": now_s,
                "imported": 0,
                "skipped": 0,
                "source_sha256": "",
            }

        # Read-only access to legacy memory.json: NEVER modify or delete it.
        try:
            raw_bytes = self.legacy_path.read_bytes()
            source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            _record_warning()
            _LOGGER.warning("Legacy memory.json could not be parsed; leaving migration marker unset")
            return {
                "state": "legacy_parse_error",
                "imported": 0,
                "skipped": 0,
                "source_sha256": "",
            }

        if not isinstance(parsed, list):
            _record_warning()
            _LOGGER.warning("Legacy memory.json root is not a list; leaving migration marker unset")
            return {
                "state": "legacy_invalid_format",
                "imported": 0,
                "skipped": 0,
                "source_sha256": source_sha256,
            }

        now = time.time()
        used_ids: set[str] = set()
        rows_to_insert: list[tuple[Any, ...]] = []
        skipped = 0

        for idx, item in enumerate(parsed):
            if not isinstance(item, dict):
                skipped += 1
                continue
            raw_text = item.get("text")
            if not isinstance(raw_text, str):
                skipped += 1
                continue
            text = raw_text.strip()
            if not text or len(text) > MAX_API_TEXT_LEN:
                skipped += 1
                continue

            raw_id = item.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                base_id = raw_id.strip()[:128]
            else:
                digest_input = f"{idx}|{text}|{item.get('created_at', '')}".encode("utf-8", errors="replace")
                base_id = hashlib.sha256(digest_input).hexdigest()[:12]

            entry_id = base_id
            suffix = 1
            while entry_id in used_ids:
                entry_id = f"{base_id}_{suffix}"
                suffix += 1
            used_ids.add(entry_id)

            cat = _legacy_infer_category(item)
            raw_proj = item.get("project")
            project = raw_proj.strip()[:MAX_PROJECT_LEN] if isinstance(raw_proj, str) else ""
            try:
                tags = normalize_tags(item.get("tags"), max_tags=MAX_API_TAGS, max_tag_len=MAX_API_TAG_LEN)
            except MemoryValidationError:
                tags = []

            created_at = _validate_epoch_optional(item.get("created_at"), default=now)
            assert created_at is not None
            updated_at = _validate_epoch_optional(item.get("updated_at"), default=None)

            raw_source = item.get("source")
            if isinstance(raw_source, str) and raw_source.strip().lower() in VALID_MEMORY_SOURCES:
                source = raw_source.strip().lower()
            else:
                source = "migrated_legacy"

            source_session_id = (
                item["source_session_id"].strip()[:MAX_SESSION_ID_LEN]
                if isinstance(item.get("source_session_id"), str) and item["source_session_id"].strip()
                else None
            )

            try:
                confidence = _validate_confidence(item.get("confidence"))
            except MemoryValidationError:
                confidence = None

            try:
                expires_at = _validate_expires_at(item.get("expires_at"))
            except MemoryValidationError:
                expires_at = None

            raw_status = item.get("status")
            if isinstance(raw_status, str) and raw_status.strip().lower() in VALID_MEMORY_STATUSES:
                status = raw_status.strip().lower()
            else:
                status = "active"

            pinned = 1 if item.get("pinned") is True else 0

            text_norm = normalize_text(text)
            tags_norm = _tags_to_norm(tags)
            project_norm = normalize_text(project)

            rows_to_insert.append(
                (
                    entry_id,
                    text,
                    cat,
                    project,
                    json.dumps(tags, ensure_ascii=False),
                    created_at,
                    updated_at,
                    source,
                    source_session_id,
                    confidence,
                    expires_at,
                    None,  # supersedes_id (not migrated blindly)
                    None,  # superseded_by_id
                    status,
                    pinned,
                    text_norm,
                    tags_norm,
                    project_norm,
                )
            )

        imported = len(rows_to_insert)
        now_s = str(now)
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                """
                INSERT INTO memories (
                    id, text, category, project, tags_json, created_at, updated_at,
                    source, source_session_id, confidence, expires_at,
                    supersedes_id, superseded_by_id, status, pinned,
                    text_norm, tags_norm, project_norm
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            self._set_meta(conn, "legacy_migration_completed", "1")
            self._set_meta(conn, "legacy_migration_at", now_s)
            self._set_meta(conn, "legacy_imported_count", str(imported))
            self._set_meta(conn, "legacy_skipped_count", str(skipped))
            self._set_meta(conn, "legacy_source_sha256", source_sha256)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        return {
            "state": "migrated",
            "migrated_at": now_s,
            "imported": imported,
            "skipped": skipped,
            "source_sha256": source_sha256,
        }

    def initialize(self, *, force_check: bool = False, auto_quarantine: bool = False) -> dict[str, Any]:
        """Initialize schema, run lightweight integrity check, and perform one-time legacy migration."""
        with self._init_lock:
            resolved_key = (str(self.db_path.resolve()), bool(self.fts5_enabled))
            current_sig = _file_sig(self.db_path)
            if (
                not force_check
                and current_sig is not None
                and self._initialized_sig == current_sig
                and self.migration_status.get("state") in {"already_migrated", "migrated", "no_legacy_file", "quarantined_reset"}
            ):
                with _INTEGRITY_CACHE_LOCK:
                    if _VERIFIED_DB_STATS.get(resolved_key) == current_sig:
                        return dict(self.migration_status)

            existed_before = self.db_path.exists()
            try:
                with self._connect(readonly=False) as conn:
                    if existed_before:
                        self._run_integrity_check(conn)
                    self._migrate_schema_by_user_version(conn)
                    if not existed_before:
                        _chmod_best_effort(self.db_path, 0o600)
                    status = self._maybe_migrate_legacy(conn)
            except MemoryStoreError as exc:
                if (
                    auto_quarantine
                    and existed_before
                    and exc.code in {"memory_store_corrupt", "memory_schema_incomplete", "unsupported_schema_version"}
                ):
                    reason = (
                        "schema_incomplete"
                        if exc.code == "memory_schema_incomplete"
                        else (
                            "unsupported_schema_version"
                            if exc.code == "unsupported_schema_version"
                            else "corrupt_db"
                        )
                    )
                    q_res = self._quarantine_and_reset_unlocked(reason_code=reason)
                    status = {
                        "state": "quarantined_reset",
                        "reason": q_res["reason"],
                        "created_new_quarantine": q_res["created_new"],
                        "imported": 0,
                        "skipped": 0,
                    }
                else:
                    raise

            self.migration_status = status
            new_sig = _file_sig(self.db_path)
            self._initialized_sig = new_sig
            if new_sig is not None:
                with _INTEGRITY_CACHE_LOCK:
                    _VERIFIED_DB_STATS[resolved_key] = new_sig
            return dict(status)

    def diagnostics(self) -> dict[str, Any]:
        """Return path-free diagnostic metadata for store health and migration."""
        self.initialize(auto_quarantine=self._auto_quarantine)
        with self._connect(readonly=True) as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            active = int(conn.execute("SELECT COUNT(*) FROM memories WHERE status = 'active'").fetchone()[0])
            superseded = int(conn.execute("SELECT COUNT(*) FROM memories WHERE status = 'superseded'").fetchone()[0])
            has_fts = self._has_fts5_table(conn)
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            meta = {
                str(r["key"]): str(r["value"])
                for r in conn.execute("SELECT key, value FROM memory_meta").fetchall()
            }
        return {
            "schema_version": user_version,
            "journal_mode": journal_mode,
            "fts5_active": bool(self.fts5_enabled and has_fts),
            "counts": {"total": total, "active": active, "superseded": superseded},
            "migration": dict(self.migration_status),
            "meta": meta,
        }

    def _refresh_verified_sig(self) -> None:
        sig = _file_sig(self.db_path)
        self._initialized_sig = sig
        if sig is not None:
            with _INTEGRITY_CACHE_LOCK:
                _VERIFIED_DB_STATS[(str(self.db_path.resolve()), bool(self.fts5_enabled))] = sig

    def _check_supersedes_target(
        self,
        conn: sqlite3.Connection,
        *,
        new_id: str,
        target_id: str,
    ) -> None:
        if target_id == new_id:
            raise MemoryConflictError("cannot_supersede_self", "memory entry cannot supersede itself")
        row = conn.execute(
            "SELECT id, status, superseded_by_id, supersedes_id FROM memories WHERE id = ?",
            (target_id,),
        ).fetchone()
        if row is None:
            raise MemoryNotFoundError("supersedes_target_not_found", f"supersedes target not found: {target_id}")
        if str(row["status"]) != "active" or row["superseded_by_id"] is not None:
            raise MemoryConflictError("supersedes_target_not_active", "target entry is already superseded")

        # Walk backward chain to ensure no cycle involving new_id or loop.
        visited: set[str] = {new_id, target_id}
        curr = row["supersedes_id"]
        while curr is not None:
            curr_s = str(curr)
            if curr_s in visited:
                raise MemoryConflictError("supersedes_cycle", "supersedes chain would create a cycle")
            visited.add(curr_s)
            prev_row = conn.execute("SELECT supersedes_id FROM memories WHERE id = ?", (curr_s,)).fetchone()
            curr = prev_row["supersedes_id"] if prev_row is not None else None

    def add_entry(
        self,
        *,
        text: str,
        category: str = "knowledge",
        project: str = "",
        tags: list[str] | None = None,
        source: str = "user_explicit",
        source_session_id: str | None = None,
        confidence: float | None = ...,  # type: ignore[assignment]
        expires_at: float | None = None,
        ttl_hours: float | None = None,
        supersedes_id: str | None = None,
        pinned: bool = False,
        entry_id: str | None = None,
        max_text_len: int = MAX_API_TEXT_LEN,
        max_tags: int = MAX_API_TAGS,
        max_tag_len: int = MAX_API_TAG_LEN,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Insert a validated memory entry (optionally superseding an active entry atomically)."""
        self.initialize(auto_quarantine=self._auto_quarantine)
        ts = float(now) if now is not None else time.time()
        clean_text = _validate_text(text, max_len=max_text_len)
        clean_cat = _validate_category(category)
        clean_source = _validate_source(source)
        clean_project = (project or "").strip()[:MAX_PROJECT_LEN] if isinstance(project, str) else ""
        clean_tags = normalize_tags(tags, max_tags=max_tags, max_tag_len=max_tag_len)
        clean_session_id = _validate_optional_str(
            source_session_id, max_len=MAX_SESSION_ID_LEN, field="source_session_id"
        )
        if confidence is ...:
            clean_confidence = DEFAULT_CONFIDENCE_BY_SOURCE[clean_source]
        else:
            clean_confidence = _validate_confidence(confidence)

        if ttl_hours is not None and expires_at is not None:
            raise MemoryValidationError("ambiguous_expiry", "specify either ttl_hours or expires_at, not both")
        if ttl_hours is not None:
            clean_ttl = _validate_ttl_hours(ttl_hours)
            assert clean_ttl is not None
            clean_expires_at: float | None = ts + clean_ttl * 3600.0
        else:
            clean_expires_at = _validate_expires_at(expires_at)

        clean_supersedes = _validate_optional_str(supersedes_id, max_len=128, field="supersedes_id")
        if not isinstance(pinned, bool):
            raise MemoryValidationError("invalid_pinned", "pinned must be a boolean")

        new_id = (entry_id.strip()[:128] if isinstance(entry_id, str) and entry_id.strip() else uuid.uuid4().hex[:12])
        text_norm = normalize_text(clean_text)
        tags_norm = _tags_to_norm(clean_tags)
        project_norm = normalize_text(clean_project)

        with self._connect(readonly=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if clean_supersedes is not None:
                    self._check_supersedes_target(conn, new_id=new_id, target_id=clean_supersedes)
                conn.execute(
                    """
                    INSERT INTO memories (
                        id, text, category, project, tags_json, created_at, updated_at,
                        source, source_session_id, confidence, expires_at,
                        supersedes_id, superseded_by_id, status, pinned,
                        text_norm, tags_norm, project_norm
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'active', ?, ?, ?, ?)
                    """,
                    (
                        new_id,
                        clean_text,
                        clean_cat,
                        clean_project,
                        json.dumps(clean_tags, ensure_ascii=False),
                        ts,
                        None,
                        clean_source,
                        clean_session_id,
                        clean_confidence,
                        clean_expires_at,
                        clean_supersedes,
                        1 if pinned else 0,
                        text_norm,
                        tags_norm,
                        project_norm,
                    ),
                )
                if clean_supersedes is not None:
                    conn.execute(
                        "UPDATE memories SET status = 'superseded', superseded_by_id = ?, updated_at = ? WHERE id = ?",
                        (new_id, ts, clean_supersedes),
                    )
                row = conn.execute("SELECT * FROM memories WHERE id = ?", (new_id,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        self._refresh_verified_sig()
        assert row is not None
        return _row_to_dict(row)

    def get_entry(self, memory_id: str) -> dict[str, Any] | None:
        self.initialize(auto_quarantine=self._auto_quarantine)
        if not isinstance(memory_id, str) or not memory_id.strip():
            return None
        with self._connect(readonly=True) as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id.strip(),)).fetchone()
        return _row_to_dict(row) if row is not None else None

    def update_entry(
        self,
        memory_id: str,
        *,
        text: Any = ...,
        category: Any = ...,
        project: Any = ...,
        tags: Any = ...,
        source: Any = ...,
        source_session_id: Any = ...,
        confidence: Any = ...,
        expires_at: Any = ...,
        ttl_hours: Any = ...,
        supersedes_id: Any = ...,
        pinned: Any = ...,
        max_text_len: int = MAX_API_TEXT_LEN,
        max_tags: int = MAX_API_TAGS,
        max_tag_len: int = MAX_API_TAG_LEN,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Update text and/or metadata on an existing entry atomically."""
        self.initialize(auto_quarantine=self._auto_quarantine)
        mid = str(memory_id or "").strip()
        if not mid:
            raise MemoryNotFoundError("not_found", "memory_id is empty")
        ts = float(now) if now is not None else time.time()

        if ttl_hours is not ... and ttl_hours is not None and expires_at is not ... and expires_at is not None:
            raise MemoryValidationError("ambiguous_expiry", "specify either ttl_hours or expires_at, not both")

        with self._connect(readonly=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                if existing is None:
                    raise MemoryNotFoundError("not_found", f"memory not found: {mid}")

                cur = _row_to_dict(existing)
                if cur["status"] != "active":
                    raise MemoryConflictError(
                        "entry_superseded",
                        "cannot edit a superseded memory entry; revert or delete the superseding entry first",
                    )
                new_text = cur["text"] if text is ... else _validate_text(text, max_len=max_text_len)
                new_cat = cur["category"] if category is ... else _validate_category(category)
                new_project = (
                    cur["project"]
                    if project is ...
                    else ((project or "").strip()[:MAX_PROJECT_LEN] if isinstance(project, str) else "")
                )
                new_tags = (
                    cur["tags"]
                    if tags is ...
                    else normalize_tags(tags, max_tags=max_tags, max_tag_len=max_tag_len)
                )
                new_source = cur["source"] if source is ... else _validate_source(source)
                new_session_id = (
                    cur["source_session_id"]
                    if source_session_id is ...
                    else _validate_optional_str(source_session_id, max_len=MAX_SESSION_ID_LEN, field="source_session_id")
                )
                new_confidence = cur["confidence"] if confidence is ... else _validate_confidence(confidence)

                new_expires_at = cur["expires_at"]
                if ttl_hours is not ... and ttl_hours is not None:
                    clean_ttl = _validate_ttl_hours(ttl_hours)
                    assert clean_ttl is not None
                    new_expires_at = ts + clean_ttl * 3600.0
                elif expires_at is not ...:
                    new_expires_at = _validate_expires_at(expires_at)

                if pinned is ...:
                    new_pinned = cur["pinned"]
                elif isinstance(pinned, bool):
                    new_pinned = pinned
                else:
                    raise MemoryValidationError("invalid_pinned", "pinned must be a boolean")

                new_supersedes = cur["supersedes_id"]
                if supersedes_id is not ...:
                    candidate_sup = _validate_optional_str(supersedes_id, max_len=128, field="supersedes_id")
                    if candidate_sup != cur["supersedes_id"]:
                        if candidate_sup is not None:
                            self._check_supersedes_target(conn, new_id=mid, target_id=candidate_sup)
                            # Release previous target if this entry was already superseding a different one.
                            if cur["supersedes_id"] is not None:
                                conn.execute(
                                    "UPDATE memories SET status = 'active', superseded_by_id = NULL, updated_at = ? "
                                    "WHERE id = ? AND superseded_by_id = ?",
                                    (ts, cur["supersedes_id"], mid),
                                )
                            conn.execute(
                                "UPDATE memories SET status = 'superseded', superseded_by_id = ?, updated_at = ? WHERE id = ?",
                                (mid, ts, candidate_sup),
                            )
                        else:
                            if cur["supersedes_id"] is not None:
                                conn.execute(
                                    "UPDATE memories SET status = 'active', superseded_by_id = NULL, updated_at = ? "
                                    "WHERE id = ? AND superseded_by_id = ?",
                                    (ts, cur["supersedes_id"], mid),
                                )
                        new_supersedes = candidate_sup

                text_norm = normalize_text(new_text)
                tags_norm = _tags_to_norm(new_tags)
                project_norm = normalize_text(new_project)

                conn.execute(
                    """
                    UPDATE memories SET
                        text = ?, category = ?, project = ?, tags_json = ?,
                        updated_at = ?, source = ?, source_session_id = ?,
                        confidence = ?, expires_at = ?, supersedes_id = ?,
                        pinned = ?, text_norm = ?, tags_norm = ?, project_norm = ?
                    WHERE id = ?
                    """,
                    (
                        new_text,
                        new_cat,
                        new_project,
                        json.dumps(new_tags, ensure_ascii=False),
                        ts,
                        new_source,
                        new_session_id,
                        new_confidence,
                        new_expires_at,
                        new_supersedes,
                        1 if new_pinned else 0,
                        text_norm,
                        tags_norm,
                        project_norm,
                        mid,
                    ),
                )
                updated_row = conn.execute("SELECT * FROM memories WHERE id = ?", (mid,)).fetchone()
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

        self._refresh_verified_sig()
        assert updated_row is not None
        return _row_to_dict(updated_row)

    def delete_entry(self, memory_id: str, *, now: float | None = None) -> bool:
        """Hard physical delete from memories (and memories_fts atomically via trigger).

        Supersedes graph integrity:
        - Deleting a leaf superseder reactivates its predecessor (status='active', superseded_by_id=NULL)
          if that predecessor still exists and is not superseded by another entry.
        - Deleting a middle node in a chain A -> B -> C atomically relinks A -> C so history
          stays consistent without resurrecting a stale entry alongside C.
        """
        self.initialize(auto_quarantine=self._auto_quarantine)
        mid = str(memory_id or "").strip()
        if not mid:
            return False
        ts = float(now) if now is not None else time.time()
        with self._connect(readonly=False) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                target = conn.execute(
                    "SELECT id, supersedes_id, superseded_by_id FROM memories WHERE id = ?",
                    (mid,),
                ).fetchone()
                if target is None:
                    conn.execute("COMMIT")
                    return False

                prev_id = str(target["supersedes_id"]) if target["supersedes_id"] is not None else None
                next_id = str(target["superseded_by_id"]) if target["superseded_by_id"] is not None else None

                cur = conn.execute("DELETE FROM memories WHERE id = ?", (mid,))
                deleted = cur.rowcount > 0

                if deleted and prev_id is not None:
                    prev_exists = conn.execute("SELECT 1 FROM memories WHERE id = ?", (prev_id,)).fetchone() is not None
                    next_exists = (
                        next_id is not None
                        and conn.execute("SELECT 1 FROM memories WHERE id = ?", (next_id,)).fetchone() is not None
                    )
                    if prev_exists and next_exists and next_id is not None:
                        # Relink A -> C cleanly across deleted middle node B.
                        conn.execute(
                            "UPDATE memories SET supersedes_id = ?, updated_at = ? WHERE id = ?",
                            (prev_id, ts, next_id),
                        )
                        conn.execute(
                            "UPDATE memories SET status = 'superseded', superseded_by_id = ?, updated_at = ? WHERE id = ?",
                            (next_id, ts, prev_id),
                        )
                    elif prev_exists:
                        # Reactivate predecessor A when leaf superseder B is deleted.
                        conn.execute(
                            "UPDATE memories SET status = 'active', superseded_by_id = NULL, updated_at = ? "
                            "WHERE id = ? AND status = 'superseded' AND superseded_by_id IS NULL",
                            (ts, prev_id),
                        )

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if deleted:
            self._refresh_verified_sig()
        return deleted

    def list_entries(
        self,
        *,
        status: str = "active",
        source: str | None = None,
        category: str | None = None,
        project: str | None = None,
        limit: int = 200,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """List memories deterministically filtered by status/source/category/project."""
        self.initialize(auto_quarantine=self._auto_quarantine)
        ts = float(now) if now is not None else time.time()
        st = (status or "active").strip().lower()
        if st not in VALID_API_STATUS_FILTERS:
            raise MemoryValidationError("invalid_status", f"unsupported status filter: {status!r}")

        where: list[str] = []
        params: list[Any] = []

        if st == "active":
            where.append("status = 'active'")
            where.append("(expires_at IS NULL OR expires_at > ?)")
            params.append(ts)
        elif st == "expired":
            where.append("status = 'active'")
            where.append("expires_at IS NOT NULL AND expires_at <= ?")
            params.append(ts)
        elif st == "superseded":
            where.append("status = 'superseded'")
        # st == "all" -> no status filter

        if source:
            src = source.strip().lower()
            if src not in VALID_MEMORY_SOURCES:
                raise MemoryValidationError("invalid_source", f"unsupported source: {source!r}")
            where.append("source = ?")
            params.append(src)

        if category:
            cat = category.strip().lower()
            if cat in VALID_MEMORY_CATEGORIES:
                where.append("category = ?")
                params.append(cat)
            else:
                return []

        if project:
            where.append("project_norm = ?")
            params.append(normalize_text(project))

        sql = "SELECT * FROM memories"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY COALESCE(updated_at, created_at) ASC, id ASC"

        cap = max(1, min(int(limit), 500))
        with self._connect(readonly=True) as conn:
            rows = conn.execute(sql, params).fetchall()
        items = [_row_to_dict(r) for r in rows]
        return items[-cap:]

    def search_entries(
        self,
        query: str,
        *,
        status: str = "active",
        source: str | None = None,
        category: str | None = None,
        project: str | None = None,
        limit: int = 200,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Search entries using FTS5 (with LIKE fallback on normalized columns) and safe query quoting."""
        self.initialize(auto_quarantine=self._auto_quarantine)
        ts = float(now) if now is not None else time.time()
        q_norm = normalize_text(query or "")
        if not q_norm:
            return self.list_entries(
                status=status,
                source=source,
                category=category,
                project=project,
                limit=limit,
                now=ts,
            )

        st = (status or "active").strip().lower()
        if st not in VALID_API_STATUS_FILTERS:
            raise MemoryValidationError("invalid_status", f"unsupported status filter: {status!r}")

        where: list[str] = []
        filter_params: list[Any] = []
        if st == "active":
            where.append("m.status = 'active'")
            where.append("(m.expires_at IS NULL OR m.expires_at > ?)")
            filter_params.append(ts)
        elif st == "expired":
            where.append("m.status = 'active'")
            where.append("m.expires_at IS NOT NULL AND m.expires_at <= ?")
            filter_params.append(ts)
        elif st == "superseded":
            where.append("m.status = 'superseded'")

        if source:
            src = source.strip().lower()
            if src not in VALID_MEMORY_SOURCES:
                raise MemoryValidationError("invalid_source", f"unsupported source: {source!r}")
            where.append("m.source = ?")
            filter_params.append(src)

        if category:
            cat = category.strip().lower()
            if cat in VALID_MEMORY_CATEGORIES:
                where.append("m.category = ?")
                filter_params.append(cat)
            else:
                return []

        if project:
            where.append("m.project_norm = ?")
            filter_params.append(normalize_text(project))

        cap = max(1, min(int(limit), 500))
        tokens = re.findall(r"[a-z0-9]+", q_norm)

        with self._connect(readonly=True) as conn:
            use_fts = self.fts5_enabled and self._has_fts5_table(conn)
            fts_rows: list[sqlite3.Row] = []
            if use_fts and tokens:
                match_expr = build_safe_fts_query(tokens)
                if match_expr:
                    sql = (
                        "SELECT m.*, bm25(memories_fts) AS _bm25 "
                        "FROM memories_fts "
                        "JOIN memories m ON m.id = memories_fts.id "
                        "WHERE memories_fts MATCH ?"
                    )
                    params: list[Any] = [match_expr]
                    if where:
                        sql += " AND " + " AND ".join(where)
                    sql += " ORDER BY _bm25 ASC, COALESCE(m.updated_at, m.created_at) DESC, m.id ASC LIMIT ?"
                    params.extend(filter_params)
                    params.append(cap)
                    fts_rows = conn.execute(sql, params).fetchall()

            if fts_rows:
                return [_row_to_dict(r) for r in fts_rows]

            # Fallback LIKE on normalized columns (covers no-FTS5 runtimes and short/punctuation substrings).
            like_clauses = []
            like_params: list[Any] = []
            esc_full = f"%{_escape_like(q_norm)}%"
            like_clauses.append(
                "(m.text_norm LIKE ? ESCAPE '\\' OR m.tags_norm LIKE ? ESCAPE '\\' OR m.project_norm LIKE ? ESCAPE '\\')"
            )
            like_params.extend([esc_full, esc_full, esc_full])

            all_where = list(like_clauses) + where
            sql = "SELECT m.* FROM memories m WHERE " + " AND ".join(all_where)
            sql += " ORDER BY COALESCE(m.updated_at, m.created_at) DESC, m.id ASC LIMIT ?"
            params = like_params + filter_params + [cap]
            rows = conn.execute(sql, params).fetchall()
            if rows:
                return [_row_to_dict(r) for r in rows]

            # Token-level OR fallback when full normalized phrase wasn't contiguous (e.g. non-FTS5 runtime).
            if not use_fts and len(tokens) > 1:
                tok_clauses = []
                tok_params: list[Any] = []
                for tok in dict.fromkeys(tokens[:16]):
                    pat = f"%{_escape_like(tok)}%"
                    tok_clauses.append(
                        "(m.text_norm LIKE ? ESCAPE '\\' OR m.tags_norm LIKE ? ESCAPE '\\' OR m.project_norm LIKE ? ESCAPE '\\')"
                    )
                    tok_params.extend([pat, pat, pat])
                sql = "SELECT m.* FROM memories m WHERE (" + " OR ".join(tok_clauses) + ")"
                if where:
                    sql += " AND " + " AND ".join(where)
                sql += " ORDER BY COALESCE(m.updated_at, m.created_at) DESC, m.id ASC LIMIT ?"
                rows = conn.execute(sql, tok_params + filter_params + [cap]).fetchall()
                return [_row_to_dict(r) for r in rows]

            return []

    def query_context_candidates(
        self,
        fts_query: str,
        like_terms: list[str],
        *,
        current_project_norm: str = "",
        now: float | None = None,
        limit: int = 80,
    ) -> tuple[list[tuple[dict[str, Any], float | None]], list[dict[str, Any]], bool]:
        """Fetch active, unexpired candidates for context ranking plus eligible pinned rows.

        Returns:
            (matched_candidates_with_bm25, eligible_pinned_entries, used_fts5)
        """
        self.initialize(auto_quarantine=self._auto_quarantine)
        ts = float(now) if now is not None else time.time()
        cap = max(1, min(int(limit), 200))

        matched: list[tuple[dict[str, Any], float | None]] = []
        used_fts = False

        with self._connect(readonly=True) as conn:
            can_fts = self.fts5_enabled and self._has_fts5_table(conn)
            if can_fts and fts_query:
                used_fts = True
                sql = (
                    "SELECT m.*, bm25(memories_fts) AS _bm25 "
                    "FROM memories_fts "
                    "JOIN memories m ON m.id = memories_fts.id "
                    "WHERE memories_fts MATCH ? "
                    "AND m.status = 'active' "
                    "AND (m.expires_at IS NULL OR m.expires_at > ?) "
                    "ORDER BY _bm25 ASC, COALESCE(m.updated_at, m.created_at) DESC, m.id ASC "
                    "LIMIT ?"
                )
                rows = conn.execute(sql, (fts_query, ts, cap)).fetchall()
                matched = [(_row_to_dict(r), float(r["_bm25"]) if r["_bm25"] is not None else None) for r in rows]
            elif like_terms:
                clauses: list[str] = []
                params: list[Any] = []
                for term in like_terms[:48]:
                    pat = f"%{_escape_like(term)}%"
                    clauses.append(
                        "(m.text_norm LIKE ? ESCAPE '\\' OR m.tags_norm LIKE ? ESCAPE '\\' OR m.project_norm LIKE ? ESCAPE '\\')"
                    )
                    params.extend([pat, pat, pat])
                sql = (
                    "SELECT m.* FROM memories m "
                    "WHERE (" + " OR ".join(clauses) + ") "
                    "AND m.status = 'active' "
                    "AND (m.expires_at IS NULL OR m.expires_at > ?) "
                    "ORDER BY COALESCE(m.updated_at, m.created_at) DESC, m.id ASC "
                    "LIMIT ?"
                )
                params.extend([ts, cap])
                rows = conn.execute(sql, params).fetchall()
                matched = [(_row_to_dict(r), None) for r in rows]

            # Eligible pinned entries (active, unexpired, empty project or matching current project).
            if current_project_norm:
                pinned_rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE status = 'active'
                      AND (expires_at IS NULL OR expires_at > ?)
                      AND pinned = 1
                      AND (project_norm = '' OR project_norm = ?)
                    ORDER BY COALESCE(updated_at, created_at) DESC, id ASC
                    LIMIT 10
                    """,
                    (ts, current_project_norm),
                ).fetchall()
            else:
                pinned_rows = conn.execute(
                    """
                    SELECT * FROM memories
                    WHERE status = 'active'
                      AND (expires_at IS NULL OR expires_at > ?)
                      AND pinned = 1
                      AND project_norm = ''
                    ORDER BY COALESCE(updated_at, created_at) DESC, id ASC
                    LIMIT 10
                    """,
                    (ts,),
                ).fetchall()
            pinned_entries = [_row_to_dict(r) for r in pinned_rows]

        return matched, pinned_entries, used_fts

    def select_for_context(
        self,
        query: str,
        *,
        current_project: str = "",
        max_entries: int = 5,
        max_total_chars: int = 700,
        now: float | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Convenience wrapper delegating ranking and trace generation to memory_context."""
        from app.memory_context import select_relevant_memories_with_trace

        return select_relevant_memories_with_trace(
            self.root,
            query,
            current_project=current_project,
            max_entries=max_entries,
            max_total_chars=max_total_chars,
            store=self,
            now=now,
        )

    def export_all(self) -> list[dict[str, Any]]:
        """Export all records (legacy fields + new metadata) for PR 2 backup/restore."""
        self.initialize(auto_quarantine=False)
        with self._connect(readonly=True) as conn:
            rows = conn.execute(
                "SELECT * FROM memories ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [_row_to_dict(r) for r in rows]

    def create_snapshot_file(self, dest_path: Path | str) -> None:
        """Create a transactionally consistent local backup copy using SQLite online backup API."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not self.db_path.is_file():
            raise MemoryNotFoundError("db_not_found", "memory database does not exist")
        src: sqlite3.Connection | None = None
        dst: sqlite3.Connection | None = None
        try:
            uri = self.db_path.resolve().as_uri() + "?mode=ro"
            src = sqlite3.connect(uri, uri=True, timeout=5.0)
            dst = sqlite3.connect(str(dest), timeout=5.0)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.execute("PRAGMA synchronous=FULL")
            src.backup(dst)
            dst.commit()
        except sqlite3.DatabaseError as exc:
            raise MemoryCorruptionError("memory_store_corrupt", str(exc)) from exc
        finally:
            if dst is not None:
                try:
                    dst.close()
                except Exception:
                    pass
            if src is not None:
                try:
                    src.close()
                except Exception:
                    pass
        _harden_permissions(dest, 0o600)

    def _quarantine_copy_sqlite(self, raw_bytes: bytes, reason_code: str) -> tuple[Path, bool]:
        """Atomically quarantine corrupt DB bytes under data/quarantine/ (0o600, idempotent by SHA-256)."""
        qdir = self.data_dir / "quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        safe_reason = re.sub(r"[^a-z0-9_]", "_", str(reason_code or "corrupt_db").lower())[:40] or "corrupt_db"

        # Idempotency: reuse an existing quarantine copy with identical bytes (even across restarts).
        for existing in sorted(qdir.glob(f"{DB_FILENAME}.*.corrupt.sqlite3")):
            if existing.is_symlink() or not existing.is_file():
                continue
            try:
                if hashlib.sha256(existing.read_bytes()).hexdigest() == raw_sha256:
                    _harden_permissions(existing, 0o600)
                    return existing, False
            except OSError:
                continue

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY  # type: ignore[attr-defined]
        create_mode = 0o600 if _is_posix() else 0o666

        for attempt in range(1000):
            suffix = "" if attempt == 0 else f"_{attempt}"
            candidate = qdir / f"{DB_FILENAME}.{stamp}{suffix}.{safe_reason}.corrupt.sqlite3"
            fd: int | None = None
            try:
                fd = os.open(str(candidate), flags, create_mode)
                if _is_posix() and hasattr(os, "fchmod"):
                    try:
                        os.fchmod(fd, 0o600)
                    except OSError:
                        pass
                with os.fdopen(fd, "wb") as handle:
                    fd = None
                    handle.write(raw_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                if _is_posix():
                    _chmod_best_effort(candidate, 0o600)
                _fsync_directory(qdir)
                return candidate, True
            except FileExistsError:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                continue
            except Exception:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
        raise FileExistsError("Could not allocate unique quarantine filename")

    def _create_fresh_empty_db_file(self, reason_code: str) -> None:
        """Build a fresh empty schema-v1 SQLite DB with migration marked completed so legacy JSON is never resurrected."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.data_dir / f".{DB_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.fresh.tmp"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(tmp_path), timeout=5.0, isolation_level=None)
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._create_schema_v1(conn)
                now_s = str(time.time())
                self._set_meta(conn, "legacy_migration_completed", "1")
                self._set_meta(conn, "legacy_migration_at", now_s)
                self._set_meta(conn, "legacy_imported_count", "0")
                self._set_meta(conn, "legacy_skipped_count", "0")
                self._set_meta(conn, "legacy_source_sha256", "")
                self._set_meta(conn, "quarantined_recovery", "1")
                self._set_meta(conn, "quarantined_reason", str(reason_code))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            conn.close()
            conn = None
            _chmod_best_effort(tmp_path, 0o600)
            os.replace(str(tmp_path), str(self.db_path))
            _fsync_directory(self.data_dir)
            cleanup_sqlite_companions(self.db_path)
            _harden_permissions(self.db_path, 0o600)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            cleanup_sqlite_companions(tmp_path)

    def _quarantine_and_reset_unlocked(self, *, reason_code: str = "corrupt_db") -> dict[str, Any]:
        if not self.db_path.is_file():
            return {"quarantined": False, "created_new": False, "reason": None, "quarantine_file": None}
        dedup_key: str | None = None
        try:
            raw_bytes = self.db_path.read_bytes()
            dedup_key = self._warning_dedup_key(raw_sha256=hashlib.sha256(raw_bytes).hexdigest())
            q_path, created_new = self._quarantine_copy_sqlite(raw_bytes, reason_code)
        except OSError as exc:
            if dedup_key is None:
                dedup_key = self._warning_dedup_key()
            record_memory_store_health(
                "corrupt",
                reason="quarantine_failed",
                quarantined=False,
                warning=True,
                dedup_key=dedup_key,
            )
            _LOGGER.warning("Failed to quarantine corrupted memory database; leaving original untouched")
            raise MemoryCorruptionError("quarantine_failed", "failed to quarantine corrupted memory database") from exc

        # ONLY after quarantine succeeded: replace with a fresh empty DB (never resurrect memory.json).
        try:
            self._create_fresh_empty_db_file(reason_code)
        except Exception as exc:
            record_memory_store_health(
                "corrupt",
                reason="corrupt_db",
                quarantined=created_new,
                warning=True,
                dedup_key=dedup_key,
            )
            raise MemoryCorruptionError("memory_store_corrupt", "quarantine succeeded but fresh DB creation failed") from exc

        invalidate_verified_cache(self.db_path)
        self._initialized_sig = _file_sig(self.db_path)
        self.migration_status = {
            "state": "quarantined_reset",
            "reason": reason_code,
            "created_new_quarantine": created_new,
            "imported": 0,
            "skipped": 0,
        }
        record_memory_store_health(
            "quarantined",
            reason=reason_code,
            quarantined=created_new,
            warning=True,
            dedup_key=dedup_key,
        )
        return {
            "quarantined": True,
            "created_new": created_new,
            "reason": reason_code,
            "quarantine_file": q_path.name,
        }

    def quarantine_and_reset(self, *, reason_code: str | None = None) -> dict[str, Any]:
        """Inspect DB and, if corrupt/incomplete/unsupported, quarantine it (0o600, idempotent) and reset fresh."""
        with self._init_lock:
            if not self.db_path.is_file():
                return {"quarantined": False, "created_new": False, "reason": None, "quarantine_file": None}
            detected_reason: str | None = None
            try:
                with self._connect(readonly=False) as conn:
                    self._run_integrity_check(conn)
                    self._migrate_schema_by_user_version(conn)
            except MemoryStoreError as exc:
                if exc.code == "memory_schema_incomplete":
                    detected_reason = "schema_incomplete"
                elif exc.code == "unsupported_schema_version":
                    detected_reason = "unsupported_schema_version"
                else:
                    detected_reason = "corrupt_db"
            if detected_reason is None:
                return {"quarantined": False, "created_new": False, "reason": None, "quarantine_file": None}
            return self._quarantine_and_reset_unlocked(reason_code=reason_code or detected_reason)

    def rebuild_from_records(
        self,
        records: list[Any],
        *,
        pre_replace_hook: Callable[[Path], None] | None = None,
    ) -> dict[str, Any]:
        """Atomically rebuild data/memory.sqlite3 in a temp file from validated backup records."""
        normalized, report = validate_and_normalize_restore_records(records)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.data_dir / f".{DB_FILENAME}.{os.getpid()}.{secrets.token_hex(6)}.restore.tmp"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(tmp_path), timeout=5.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA foreign_keys=ON")

            conn.execute("BEGIN IMMEDIATE")
            try:
                self._create_schema_v1(conn)
                # Pass 1: insert rows without FK links so record order never causes FK errors.
                conn.executemany(
                    """
                    INSERT INTO memories (
                        id, text, category, project, tags_json, created_at, updated_at,
                        source, source_session_id, confidence, expires_at,
                        supersedes_id, superseded_by_id, status, pinned,
                        text_norm, tags_norm, project_norm
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 'active', ?, ?, ?, ?)
                    """,
                    [
                        (
                            rec["id"],
                            rec["text"],
                            rec["category"],
                            rec["project"],
                            json.dumps(rec["tags"], ensure_ascii=False),
                            rec["created_at"],
                            rec["updated_at"],
                            rec["source"],
                            rec["source_session_id"],
                            rec["confidence"],
                            rec["expires_at"],
                            1 if rec["pinned"] else 0,
                            normalize_text(rec["text"]),
                            _tags_to_norm(rec["tags"]),
                            normalize_text(rec["project"]),
                        )
                        for rec in normalized
                    ],
                )
                # Pass 2: apply validated bidirectional supersedes links & status.
                rel_updates = [
                    (rec["supersedes_id"], rec["superseded_by_id"], rec["status"], rec["id"])
                    for rec in normalized
                    if rec["supersedes_id"] is not None or rec["superseded_by_id"] is not None or rec["status"] != "active"
                ]
                if rel_updates:
                    conn.executemany(
                        "UPDATE memories SET supersedes_id = ?, superseded_by_id = ?, status = ? WHERE id = ?",
                        rel_updates,
                    )

                now_s = str(time.time())
                self._set_meta(conn, "legacy_migration_completed", "1")
                self._set_meta(conn, "legacy_migration_at", now_s)
                self._set_meta(conn, "legacy_imported_count", str(len(normalized)))
                self._set_meta(conn, "legacy_skipped_count", str(report["skipped_count"]))
                self._set_meta(conn, "legacy_source_sha256", "")
                self._set_meta(conn, "restored_from_backup", "1")
                self._set_meta(conn, "fts5_enabled", "1" if self.fts5_enabled else "0")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            # Verify temp DB BEFORE atomic replacement.
            chk = conn.execute("PRAGMA integrity_check(1)").fetchone()
            if not chk or str(chk[0]).strip().lower() != "ok":
                raise MemoryCorruptionError("memory_store_corrupt", "rebuilt database failed integrity_check")
            uv = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if uv != SCHEMA_VERSION:
                raise MemoryCorruptionError("memory_schema_incomplete", f"unexpected user_version={uv}")
            cnt = int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
            if cnt != len(normalized):
                raise MemoryCorruptionError("memory_store_corrupt", "rebuilt memory row count mismatch")
            if self.fts5_enabled:
                fts_cnt = int(conn.execute("SELECT COUNT(*) FROM memories_fts").fetchone()[0])
                if fts_cnt != len(normalized):
                    raise MemoryCorruptionError("memory_store_corrupt", "rebuilt FTS5 row count mismatch")
            fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_issues:
                raise MemoryCorruptionError("memory_store_corrupt", "rebuilt database failed foreign_key_check")

            conn.close()
            conn = None

            _chmod_best_effort(tmp_path, 0o600)
            if pre_replace_hook is not None:
                pre_replace_hook(tmp_path)
            os.replace(str(tmp_path), str(self.db_path))
            _fsync_directory(self.data_dir)
            cleanup_sqlite_companions(self.db_path)
            _harden_permissions(self.db_path, 0o600)

            invalidate_verified_cache(self.db_path)
            self._refresh_verified_sig()
            self.migration_status = {
                "state": "already_migrated",
                "imported": len(normalized),
                "skipped": report["skipped_count"],
                "source_sha256": "",
            }
            return report
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
            cleanup_sqlite_companions(tmp_path)


def cleanup_sqlite_companions(db_path: Path | str) -> None:
    """Remove stray -wal, -shm, and -journal companion files if present."""
    base = Path(db_path)
    for suffix in ("-wal", "-shm", "-journal"):
        companion = base.with_name(base.name + suffix)
        try:
            if companion.exists():
                companion.unlink()
        except OSError:
            pass


def invalidate_verified_cache(db_path: Path | str) -> None:
    """Invalidate cached integrity verification stats for a replaced or restored DB."""
    resolved = str(Path(db_path).resolve())
    with _INTEGRITY_CACHE_LOCK:
        for key in [k for k in _VERIFIED_DB_STATS if k[0] == resolved]:
            _VERIFIED_DB_STATS.pop(key, None)


def validate_and_normalize_restore_records(records: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Validate and normalize backup memory records, ensuring a consistent supersedes graph."""
    if not isinstance(records, list):
        raise MemoryValidationError("invalid_memory_backup", "memory.json must be a list")

    now = time.time()
    normalized: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    skipped = 0
    normalized_relations = 0
    issues: list[str] = []
    seen_issues: set[str] = set()

    def _add_issue(code: str) -> None:
        if code not in seen_issues:
            seen_issues.add(code)
            issues.append(code)

    for idx, item in enumerate(records):
        if not isinstance(item, dict):
            skipped += 1
            _add_issue("skipped_non_object_entry")
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            skipped += 1
            _add_issue("skipped_invalid_text")
            continue
        text = raw_text.strip()
        if not text or len(text) > MAX_API_TEXT_LEN:
            skipped += 1
            _add_issue("skipped_empty_or_oversized_text")
            continue

        raw_id = item.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            base_id = raw_id.strip()[:128]
        else:
            digest_input = f"{idx}|{text}|{item.get('created_at', '')}".encode("utf-8", errors="replace")
            base_id = hashlib.sha256(digest_input).hexdigest()[:12]

        entry_id = base_id
        suffix = 1
        while entry_id in by_id:
            entry_id = f"{base_id}_{suffix}"
            suffix += 1
        if entry_id != base_id:
            _add_issue("deduplicated_id_collision")

        cat = _legacy_infer_category(item)
        raw_proj = item.get("project")
        project = raw_proj.strip()[:MAX_PROJECT_LEN] if isinstance(raw_proj, str) else ""
        try:
            tags = normalize_tags(item.get("tags"), max_tags=MAX_API_TAGS, max_tag_len=MAX_API_TAG_LEN)
        except MemoryValidationError:
            tags = []

        created_at = _validate_epoch_optional(item.get("created_at"), default=now)
        assert created_at is not None
        updated_at = _validate_epoch_optional(item.get("updated_at"), default=None)

        raw_source = item.get("source")
        if isinstance(raw_source, str) and raw_source.strip().lower() in VALID_MEMORY_SOURCES:
            source = raw_source.strip().lower()
        else:
            source = "imported_backup"

        source_session_id = (
            item["source_session_id"].strip()[:MAX_SESSION_ID_LEN]
            if isinstance(item.get("source_session_id"), str) and item["source_session_id"].strip()
            else None
        )

        try:
            confidence = _validate_confidence(item.get("confidence"))
        except MemoryValidationError:
            confidence = None

        try:
            expires_at = _validate_expires_at(item.get("expires_at"))
        except MemoryValidationError:
            expires_at = None

        pinned = item.get("pinned") is True
        raw_sup = item.get("supersedes_id")
        raw_sup_by = item.get("superseded_by_id")
        raw_status = item.get("status")

        rec: dict[str, Any] = {
            "id": entry_id,
            "text": text,
            "category": cat,
            "project": project,
            "tags": tags,
            "created_at": created_at,
            "updated_at": updated_at,
            "source": source,
            "source_session_id": source_session_id,
            "confidence": confidence,
            "expires_at": expires_at,
            "supersedes_id": None,
            "superseded_by_id": None,
            "status": "active",
            "pinned": pinned,
            "_raw_supersedes_id": raw_sup.strip()[:128] if isinstance(raw_sup, str) and raw_sup.strip() else None,
            "_raw_superseded_by_id": raw_sup_by.strip()[:128] if isinstance(raw_sup_by, str) and raw_sup_by.strip() else None,
            "_raw_status": raw_status.strip().lower() if isinstance(raw_status, str) else "active",
        }
        normalized.append(rec)
        by_id[entry_id] = rec

    # Rebuild bidirectional supersedes graph without self-links, dangling targets, fan-in/out conflicts, or cycles.
    def _would_create_cycle(new_id: str, old_id: str) -> bool:
        visited: set[str] = {new_id}
        curr: str | None = old_id
        while curr is not None:
            if curr in visited:
                return True
            visited.add(curr)
            node = by_id.get(curr)
            curr = node["supersedes_id"] if node is not None else None
        return False

    def _link_supersedes(new_rec: dict[str, Any], old_id: str) -> bool:
        new_id = new_rec["id"]
        if old_id == new_id or old_id not in by_id:
            return False
        old_rec = by_id[old_id]
        if new_rec["supersedes_id"] is not None:
            return False
        if old_rec["superseded_by_id"] is not None and old_rec["superseded_by_id"] != new_id:
            return False
        if _would_create_cycle(new_id, old_id):
            return False
        new_rec["supersedes_id"] = old_id
        old_rec["superseded_by_id"] = new_id
        old_rec["status"] = "superseded"
        return True

    # Pass 1: honor explicit supersedes_id links.
    for rec in normalized:
        cand = rec["_raw_supersedes_id"]
        if cand is not None:
            if not _link_supersedes(rec, cand):
                normalized_relations += 1
                _add_issue("normalized_invalid_supersedes_link")

    # Pass 2: honor orphaned superseded_by_id links when consistent.
    for rec in normalized:
        cand_by = rec["_raw_superseded_by_id"]
        if cand_by is not None and rec["superseded_by_id"] is None:
            newer = by_id.get(cand_by)
            if newer is not None and _link_supersedes(newer, rec["id"]):
                continue
            normalized_relations += 1
            _add_issue("normalized_invalid_superseded_by_link")

    # Pass 3: ensure status matches actual graph links.
    for rec in normalized:
        if rec["superseded_by_id"] is not None:
            rec["status"] = "superseded"
        elif rec["_raw_status"] == "superseded":
            rec["status"] = "active"
            normalized_relations += 1
            _add_issue("normalized_dangling_superseded_status")
        rec.pop("_raw_supersedes_id", None)
        rec.pop("_raw_superseded_by_id", None)
        rec.pop("_raw_status", None)

    report = {
        "total_input": len(records),
        "restored_count": len(normalized),
        "skipped_count": skipped,
        "normalized_relations_count": normalized_relations,
        "issues": issues,
    }
    return normalized, report


def _safe_fts_token_variants(token: str) -> list[str]:
    """Generate safely quoted exact and bidirectional prefix FTS5 expressions for a single token."""
    clean = re.sub(r"[^a-z0-9]", "", token.lower())
    if len(clean) < 3:
        return []
    variants: list[str] = [f'"{clean}"']
    # Exact prefix match handles forward inflection: e.g. projekt -> projektu, laptop -> laptopie
    if len(clean) >= 6:
        # Shorten by 1 and 2 chars, never shorter than 5 chars:
        # e.g. projektu (8) -> projekt (7), projek (6); laptopie (8) -> laptopi (7), laptop (6)
        p1 = clean[:-1]
        p2 = clean[:-2]
        if len(p1) >= 5:
            variants.append(f'"{p1}"*')
        if len(p2) >= 5 and p2 != p1:
            variants.append(f'"{p2}"*')
        variants.append(f'"{clean}"*')
    elif len(clean) == 5:
        # Forward prefix at full 5 chars + cautious 4-char prefix (weighted lower during scoring)
        variants.append(f'"{clean}"*')
        variants.append(f'"{clean[:4]}"*')
    else:
        variants.append(f'"{clean}"*')
    return list(dict.fromkeys(variants))


def build_safe_fts_query(tokens: list[str]) -> str:
    """Build a strictly quoted, injection-proof FTS5 OR query from normalized alphanumeric tokens."""
    clauses: list[str] = []
    seen: set[str] = set()
    for tok in tokens[:24]:
        for var in _safe_fts_token_variants(tok):
            if var not in seen:
                seen.add(var)
                clauses.append(var)
    return " OR ".join(clauses)
