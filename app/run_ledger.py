"""Persistent SQLite write-ahead run ledger for Anonymous Agent (Nemo) — v1.6.0 PR 1.

Pure Python stdlib (sqlite3). Zero external dependencies.
Uses rollback journal mode (journal_mode=DELETE, synchronous=FULL) so no -wal/-shm
files remain after connection close.

This module intentionally stores ONLY the durable run/step journal.
Resume execution belongs to PR 2; UI belongs to PR 3; backup/restore excludes runs.sqlite3.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from app.redaction import redact_text, redact_tree
from app.storage_safety import (
    _chmod_best_effort,
    _fsync_directory,
    _harden_permissions,
    _is_posix,
    record_run_ledger_health,
)

_LOGGER = logging.getLogger("nemo.run_ledger")

SCHEMA_VERSION = 1
DB_FILENAME = "runs.sqlite3"

VALID_RUN_KINDS: frozenset[str] = frozenset({"chat"})
VALID_RUN_STATUSES: frozenset[str] = frozenset({
    "running",
    "completed",
    "interrupted",
    "crashed",
    "discarded",
})
VALID_STEP_STATUSES: tuple[str, ...] = (
    "intended",
    "completed",
    "failed",
    "blocked",
    "rejected",
    "unknown",
    "skipped",
)
VALID_STEP_STATUS_SET: frozenset[str] = frozenset(VALID_STEP_STATUSES)
VALID_FINAL_STEP_STATUSES: frozenset[str] = VALID_STEP_STATUS_SET - {"intended"}
VALID_APPROVALS: frozenset[str | None] = frozenset({None, "allow", "deny"})
VALID_RESUME_MODES: frozenset[str] = frozenset({"verify", "repeat"})
VALID_RESUMABLE_STATUSES: frozenset[str] = frozenset({"crashed", "interrupted"})

MAX_ARGS_JSON_CHARS = 2000
MAX_RESULT_SUMMARY_CHARS = 1000
MAX_PLAN_SNAPSHOT_CHARS = 4000
MAX_RESUME_CONTEXT_CHARS = 3000
MAX_DIAG_STR_CHARS = 160
TRUNCATION_MARKER = "...[TRUNCATED]"
RESUME_CONTEXT_SYSTEM_PREFIX = "[RUN LEDGER RESUME"

DEFAULT_COMPLETED_MAX_AGE_DAYS = 30
DEFAULT_MAX_RUNS_PER_SESSION = 200
DEFAULT_MAX_UNKNOWN_PER_SESSION = 50

_REQUIRED_RUNS_COLUMNS: frozenset[str] = frozenset({
    "run_id", "session_id", "parent_run_id", "kind", "status",
    "started_at", "heartbeat_at", "finished_at", "last_checkpoint_seq",
    "plan_snapshot_json", "model", "provider", "app_version",
})
_REQUIRED_STEPS_COLUMNS: frozenset[str] = frozenset({
    "run_id", "seq", "tool_call_id", "tool_name", "mutating",
    "status", "args_redacted_json", "result_summary", "approval",
    "started_at", "finished_at",
})

# Explicit conservative mutation classification tables.
# Default for ANY tool outside READ_ONLY_TOOLS / ACTION_READ_ONLY_TOOLS is mutating=True (1).
READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "web_search",
    "web_fetch",
    "browser_read_page",
    "browser_list_tabs",
    "browser_screenshot",
    "browser_wait",
    "browser_wait_for_text",
    "browser_scroll",
    "document_read",
    "plan_update",
})

ALWAYS_MUTATING_TOOLS: frozenset[str] = frozenset({
    "shell",
    "python_execute",
    "file_edit",
    "download_file",
    "browser_click",
    "browser_type",
    "browser_fill_form",
    "browser_press_key",
    "browser_select",
    "browser_navigate",
    "browser_open_tab",
    "browser_close_tab",
    "browser_go_back",
    "browser_click_xy",
    "browser_slide",
    "browser_upload_file",
    "browser_eval_js",
    "browser_recipe",
    "clipboard",
    "nuclei",
    "virtual_desktop",
})

_ACTION_READ_ONLY: dict[str, frozenset[str]] = {
    "files": frozenset({"read", "list", "search"}),
    "memory": frozenset({"search", "list"}),
    "background_process": frozenset({"list", "logs", "log", "status"}),
    "tools_manager": frozenset({"list", "check"}),
}

_SUBAGENT_READ_ONLY_MODES: frozenset[str] = frozenset({"readonly", "research"})

_DB_LOCKS_LOCK = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
_INTEGRITY_CACHE_LOCK = threading.Lock()
_VERIFIED_DB_STATS: dict[str, tuple[int, int, int]] = {}
_WARNING_HASH_MAX_BYTES = 64 * 1024 * 1024

_CRASHED_UNKNOWN_MSG = "Przerwane przed potwierdzeniem wyniku (nieznany efekt uboczny)."
_CRASHED_READONLY_MSG = "Przerwane przed zakończeniem (krok tylko do odczytu)."


def _get_db_lock(db_path: Path | str) -> threading.RLock:
    """Return a per-database RLock so concurrent sessions never race on init/quarantine."""
    key = str(Path(db_path).resolve())
    with _DB_LOCKS_LOCK:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


def is_read_only_guard_active() -> bool:
    """Respect maintenance read-only shutdown mode (same guard as NemoSession.save)."""
    return os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") == "1"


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


def _file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_ino, st.st_size, st.st_mtime_ns)
    except OSError:
        return None


def invalidate_verified_cache(db_path: Path | str) -> None:
    resolved = str(Path(db_path).resolve())
    with _INTEGRITY_CACHE_LOCK:
        _VERIFIED_DB_STATS.pop(resolved, None)


class RunLedgerError(Exception):
    """Base controlled exception for RunLedgerStore failures."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


class RunLedgerValidationError(RunLedgerError):
    """Raised when run ledger input fails validation."""


class RunLedgerCorruptionError(RunLedgerError):
    """Raised when SQLite integrity check fails or schema is incomplete/unsupported."""


def classify_tool_mutating(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """Conservatively classify whether a tool call may mutate external state.

    Default is True (mutating) for every unknown tool, MCP tool, opt-in tool,
    or action-dependent tool with an unknown/missing action or mode.
    """
    name = str(tool_name or "").strip().lower()
    if not name:
        return True
    if name in READ_ONLY_TOOLS:
        return False
    if name in ALWAYS_MUTATING_TOOLS:
        return True
    if name in _ACTION_READ_ONLY:
        if not isinstance(args, dict):
            return True
        action = str(args.get("action") or "").strip().lower()
        return action not in _ACTION_READ_ONLY[name]
    if name == "subagent_run":
        if not isinstance(args, dict):
            return True
        mode = str(args.get("mode") or "").strip().lower()
        return mode not in _SUBAGENT_READ_ONLY_MODES
    # MCP tools (mcp__*, mcp_call, etc.), opt-in tools, and unknown tools default to mutating.
    return True


def _truncate_marked(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_MARKER):
        return TRUNCATION_MARKER[:limit]
    return text[: limit - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER


def _redact_recursive(value: Any) -> Any:
    if isinstance(value, dict):
        return redact_tree({str(k): _redact_recursive(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return [_redact_recursive(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value))


def serialize_redacted_json(value: Any, *, max_chars: int = MAX_ARGS_JSON_CHARS) -> str | None:
    """Redact and JSON-serialize a value with a hard character limit and truncation marker."""
    if value is None:
        return None
    try:
        redacted = _redact_recursive(value)
        raw = json.dumps(redacted, ensure_ascii=False, separators=(",", ":"), default=lambda x: redact_text(str(x)))
    except Exception:
        raw = json.dumps({"redacted": True, "reason": "serialization_failed"}, ensure_ascii=False)
    return _truncate_marked(raw, max_chars)


def summarize_redacted_text(value: Any, *, max_chars: int = MAX_RESULT_SUMMARY_CHARS) -> str | None:
    """Redact and truncate a tool result summary with a hard character limit."""
    if value is None:
        return None
    text = str(value)
    if not text:
        return ""
    cleaned = redact_text(text)
    return _truncate_marked(cleaned, max_chars)


def _clean_diag_str(value: Any, max_chars: int = MAX_DIAG_STR_CHARS) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    # Strip URLs or potential credentials from diagnostic labels.
    if "://" in s or "@" in s:
        s = redact_text(s)
    return s[:max_chars]


def _empty_step_counts() -> dict[str, int]:
    return {st: 0 for st in VALID_STEP_STATUSES}


def _run_row_to_dict(row: sqlite3.Row, *, include_plan: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {
        "run_id": str(row["run_id"]),
        "session_id": str(row["session_id"]),
        "parent_run_id": str(row["parent_run_id"]) if row["parent_run_id"] is not None else None,
        "kind": str(row["kind"]),
        "status": str(row["status"]),
        "started_at": float(row["started_at"]),
        "heartbeat_at": float(row["heartbeat_at"]),
        "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
        "last_checkpoint_seq": int(row["last_checkpoint_seq"]),
        "model": str(row["model"]) if row["model"] is not None else None,
        "provider": str(row["provider"]) if row["provider"] is not None else None,
        "app_version": str(row["app_version"]) if row["app_version"] is not None else None,
    }
    if include_plan:
        out["plan_snapshot_json"] = (
            str(row["plan_snapshot_json"]) if row["plan_snapshot_json"] is not None else None
        )
    return out


def _step_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "run_id": str(row["run_id"]),
        "seq": int(row["seq"]),
        "tool_call_id": str(row["tool_call_id"]) if row["tool_call_id"] is not None else None,
        "tool_name": str(row["tool_name"]),
        "mutating": bool(row["mutating"]),
        "status": str(row["status"]),
        "args_redacted_json": (
            str(row["args_redacted_json"]) if row["args_redacted_json"] is not None else None
        ),
        "result_summary": str(row["result_summary"]) if row["result_summary"] is not None else None,
        "approval": str(row["approval"]) if row["approval"] is not None else None,
        "started_at": float(row["started_at"]),
        "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
    }


def _safe_log_app(root: Path, message: str) -> None:
    try:
        log_path = root / "data" / "app.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"[{stamp}] run_ledger: {redact_text(message, limit=400)}\n")
    except Exception:
        pass


class RunLedgerStore:
    """Thread-safe, handle-free SQLite run ledger rooted at `<root>/data/runs.sqlite3`."""

    def __init__(self, root: Path | str, *, auto_quarantine: bool = True):
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.db_path = self.data_dir / DB_FILENAME
        self._auto_quarantine = bool(auto_quarantine)
        self._init_lock = _get_db_lock(self.db_path)
        self._initialized_sig: tuple[int, int, int] | None = None

    def _warning_dedup_key(self, *, raw_sha256: str | None = None) -> str | None:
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
                record_run_ledger_health(
                    "corrupt",
                    reason="corrupt_db",
                    warning=True,
                    dedup_key=self._warning_dedup_key(),
                )
                _LOGGER.warning("SQLite run ledger database error detected")
                raise RunLedgerCorruptionError("run_ledger_corrupt", str(exc)) from exc
            raise
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            if not readonly and self.db_path.exists():
                _harden_permissions(self.db_path, 0o600)

    def _run_integrity_check(self, conn: sqlite3.Connection) -> None:
        try:
            row = conn.execute("PRAGMA quick_check(1)").fetchone()
        except sqlite3.DatabaseError as exc:
            record_run_ledger_health(
                "corrupt",
                reason="corrupt_db",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            raise RunLedgerCorruptionError("run_ledger_corrupt", str(exc)) from exc
        result = str(row[0]).strip().lower() if row and row[0] is not None else "error"
        if result != "ok":
            record_run_ledger_health(
                "corrupt",
                reason="corrupt_db",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite run ledger quick_check failed")
            raise RunLedgerCorruptionError("run_ledger_corrupt", f"integrity check failed: {result}")

    def _create_schema_v1(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                parent_run_id TEXT,
                kind TEXT NOT NULL CHECK(kind IN ('chat')),
                status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'interrupted', 'crashed', 'discarded')),
                started_at REAL NOT NULL,
                heartbeat_at REAL NOT NULL,
                finished_at REAL,
                last_checkpoint_seq INTEGER NOT NULL DEFAULT 0,
                plan_snapshot_json TEXT,
                model TEXT,
                provider TEXT,
                app_version TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS run_steps (
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                seq INTEGER NOT NULL,
                tool_call_id TEXT,
                tool_name TEXT NOT NULL,
                mutating INTEGER NOT NULL CHECK(mutating IN (0, 1)),
                status TEXT NOT NULL CHECK(status IN ('intended', 'completed', 'failed', 'blocked', 'rejected', 'unknown', 'skipped')),
                args_redacted_json TEXT,
                result_summary TEXT,
                approval TEXT CHECK(approval IS NULL OR approval IN ('allow', 'deny')),
                started_at REAL NOT NULL,
                finished_at REAL,
                PRIMARY KEY (run_id, seq)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_session_started ON runs(session_id, started_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_steps_run_status ON run_steps(run_id, status)")
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _ensure_schema_v1_integrity(self, conn: sqlite3.Connection) -> None:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        missing_tables = {"runs", "run_steps"} - tables
        if missing_tables:
            record_run_ledger_health(
                "schema_incomplete",
                reason="schema_incomplete",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite run ledger user_version=1 is missing required tables")
            raise RunLedgerCorruptionError(
                "run_ledger_schema_incomplete",
                f"missing required tables for user_version=1: {sorted(missing_tables)}",
            )

        runs_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        steps_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(run_steps)").fetchall()}
        if not _REQUIRED_RUNS_COLUMNS.issubset(runs_cols) or not _REQUIRED_STEPS_COLUMNS.issubset(steps_cols):
            record_run_ledger_health(
                "schema_incomplete",
                reason="schema_incomplete",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            _LOGGER.warning("SQLite run ledger user_version=1 is missing required columns")
            raise RunLedgerCorruptionError(
                "run_ledger_schema_incomplete",
                "required columns missing in runs or run_steps",
            )

        # Ensure indexes exist idempotently.
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_session_started ON runs(session_id, started_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_run_steps_run_status ON run_steps(run_id, status)")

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
        else:
            record_run_ledger_health(
                "corrupt",
                reason="unsupported_schema_version",
                warning=True,
                dedup_key=self._warning_dedup_key(),
            )
            raise RunLedgerCorruptionError(
                "unsupported_schema_version",
                f"database user_version={version} is unsupported (expected {SCHEMA_VERSION})",
            )

    def _quarantine_copy_sqlite(self, raw_bytes: bytes, reason_code: str) -> tuple[Path, bool]:
        """Atomically quarantine corrupt DB bytes under data/quarantine/ (0o600, idempotent by SHA-256)."""
        qdir = self.data_dir / "quarantine"
        qdir.mkdir(parents=True, exist_ok=True)
        raw_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        safe_reason = re.sub(r"[^a-z0-9_]", "_", str(reason_code or "corrupt_db").lower())[:40] or "corrupt_db"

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

    def _create_fresh_empty_db_file(self) -> None:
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
            record_run_ledger_health(
                "corrupt",
                reason="quarantine_failed",
                quarantined=False,
                warning=True,
                dedup_key=dedup_key,
            )
            _LOGGER.warning("Failed to quarantine corrupted run ledger database; leaving original untouched")
            raise RunLedgerCorruptionError("quarantine_failed", "failed to quarantine corrupted run ledger database") from exc

        try:
            self._create_fresh_empty_db_file()
        except Exception as exc:
            record_run_ledger_health(
                "corrupt",
                reason="corrupt_db",
                quarantined=created_new,
                warning=True,
                dedup_key=dedup_key,
            )
            raise RunLedgerCorruptionError("run_ledger_corrupt", "quarantine succeeded but fresh DB creation failed") from exc

        invalidate_verified_cache(self.db_path)
        self._initialized_sig = _file_sig(self.db_path)
        record_run_ledger_health(
            "quarantined",
            reason=reason_code,
            quarantined=created_new,
            warning=True,
            dedup_key=dedup_key,
        )
        _safe_log_app(self.root, f"quarantined corrupt database (reason={reason_code}, created_new={created_new})")
        return {
            "quarantined": True,
            "created_new": created_new,
            "reason": reason_code,
            "quarantine_file": q_path.name,
        }

    def initialize(self, *, force_check: bool = False, auto_quarantine: bool | None = None) -> dict[str, Any]:
        """Initialize schema v1, check integrity, and optionally quarantine+reset corrupt DBs."""
        should_quarantine = self._auto_quarantine if auto_quarantine is None else bool(auto_quarantine)
        with self._init_lock:
            if is_read_only_guard_active():
                return {"state": "skipped_read_only"}
            resolved_key = str(self.db_path.resolve())
            current_sig = _file_sig(self.db_path)
            if not force_check and current_sig is not None and self._initialized_sig == current_sig:
                with _INTEGRITY_CACHE_LOCK:
                    if _VERIFIED_DB_STATS.get(resolved_key) == current_sig:
                        return {"state": "ok"}

            existed_before = self.db_path.exists()
            try:
                with self._connect(readonly=False) as conn:
                    if existed_before:
                        self._run_integrity_check(conn)
                    self._migrate_schema_by_user_version(conn)
                    if not existed_before:
                        _chmod_best_effort(self.db_path, 0o600)
                status: dict[str, Any] = {"state": "ok"}
            except RunLedgerCorruptionError as exc:
                if should_quarantine and existed_before and exc.code in {
                    "run_ledger_corrupt",
                    "run_ledger_schema_incomplete",
                    "unsupported_schema_version",
                }:
                    reason = (
                        "schema_incomplete"
                        if exc.code == "run_ledger_schema_incomplete"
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
                    }
                else:
                    raise

            new_sig = _file_sig(self.db_path)
            self._initialized_sig = new_sig
            if new_sig is not None:
                with _INTEGRITY_CACHE_LOCK:
                    _VERIFIED_DB_STATS[resolved_key] = new_sig
            return status

    def quarantine_and_reset(self, *, reason_code: str | None = None) -> dict[str, Any]:
        """Explicitly inspect DB and quarantine+reset if corrupt/incomplete/unsupported."""
        with self._init_lock:
            if not self.db_path.is_file():
                return {"quarantined": False, "created_new": False, "reason": None, "quarantine_file": None}
            detected_reason: str | None = None
            try:
                with self._connect(readonly=False) as conn:
                    self._run_integrity_check(conn)
                    self._migrate_schema_by_user_version(conn)
            except RunLedgerCorruptionError as exc:
                if exc.code == "run_ledger_schema_incomplete":
                    detected_reason = "schema_incomplete"
                elif exc.code == "unsupported_schema_version":
                    detected_reason = "unsupported_schema_version"
                else:
                    detected_reason = "corrupt_db"
            if detected_reason is None:
                return {"quarantined": False, "created_new": False, "reason": None, "quarantine_file": None}
            return self._quarantine_and_reset_unlocked(reason_code=reason_code or detected_reason)

    def _refresh_verified_sig(self) -> None:
        sig = _file_sig(self.db_path)
        self._initialized_sig = sig
        if sig is not None:
            with _INTEGRITY_CACHE_LOCK:
                _VERIFIED_DB_STATS[str(self.db_path.resolve())] = sig

    def begin_run(
        self,
        *,
        run_id: str,
        session_id: str,
        kind: str = "chat",
        parent_run_id: str | None = None,
        plan_snapshot: Any = None,
        model: str | None = None,
        provider: str | None = None,
        app_version: str | None = None,
        sensitive: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if is_read_only_guard_active():
            return None
        clean_run_id = str(run_id or "").strip()
        clean_session_id = str(session_id or "").strip()
        if not clean_run_id:
            raise RunLedgerValidationError("invalid_run_id", "run_id cannot be empty")
        if not clean_session_id:
            raise RunLedgerValidationError("invalid_session_id", "session_id cannot be empty")
        clean_kind = str(kind or "chat").strip().lower()
        if clean_kind not in VALID_RUN_KINDS:
            raise RunLedgerValidationError("invalid_kind", f"unsupported run kind: {kind!r}")
        ts = float(now) if now is not None else time.time()
        plan_json = (
            None
            if (sensitive or plan_snapshot is None)
            else serialize_redacted_json(plan_snapshot, max_chars=MAX_PLAN_SNAPSHOT_CHARS)
        )
        clean_model = _clean_diag_str(model)
        clean_provider = _clean_diag_str(provider)
        clean_version = _clean_diag_str(app_version, 64)
        clean_parent = str(parent_run_id).strip() if parent_run_id else None

        with self._init_lock:
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        "SELECT * FROM runs WHERE run_id = ?",
                        (clean_run_id,),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["session_id"]) != clean_session_id:
                            raise RunLedgerValidationError(
                                "run_session_mismatch",
                                f"run_id already belongs to a different session: {clean_run_id}",
                            )
                        if str(existing["status"]) != "running":
                            raise RunLedgerValidationError(
                                "run_already_finished",
                                f"run_id is already in status {existing['status']!r}",
                            )
                        conn.execute("COMMIT")
                        return _run_row_to_dict(existing)
                    if clean_parent is not None:
                        parent_row = conn.execute(
                            "SELECT run_id, session_id, status FROM runs WHERE run_id = ?",
                            (clean_parent,),
                        ).fetchone()
                        if parent_row is None:
                            raise RunLedgerValidationError(
                                "run_not_found",
                                f"parent run not found: {clean_parent}",
                            )
                        if str(parent_row["session_id"]) != clean_session_id:
                            raise RunLedgerValidationError(
                                "run_session_mismatch",
                                f"parent run belongs to a different session: {clean_parent}",
                            )
                        if str(parent_row["status"]) not in VALID_RESUMABLE_STATUSES:
                            raise RunLedgerValidationError(
                                "run_not_resumable",
                                f"parent run is in status {parent_row['status']!r}",
                            )
                        child_row = conn.execute(
                            """
                            SELECT run_id FROM runs
                            WHERE parent_run_id = ? AND status != 'discarded'
                            ORDER BY started_at DESC, rowid DESC
                            LIMIT 1
                            """,
                            (clean_parent,),
                        ).fetchone()
                        if child_row is not None:
                            raise RunLedgerValidationError(
                                "run_already_resumed",
                                f"parent run {clean_parent} was already resumed by {child_row['run_id']}",
                            )
                    conn.execute(
                        """
                        INSERT INTO runs (
                            run_id, session_id, parent_run_id, kind, status,
                            started_at, heartbeat_at, finished_at, last_checkpoint_seq,
                            plan_snapshot_json, model, provider, app_version
                        ) VALUES (?, ?, ?, ?, 'running', ?, ?, NULL, 0, ?, ?, ?, ?)
                        """,
                        (
                            clean_run_id,
                            clean_session_id,
                            clean_parent,
                            clean_kind,
                            ts,
                            ts,
                            plan_json,
                            clean_model,
                            clean_provider,
                            clean_version,
                        ),
                    )
                    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (clean_run_id,)).fetchone()
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            record_run_ledger_health("ok", warning=False)
            return _run_row_to_dict(row) if row is not None else None

    def heartbeat(self, run_id: str, *, now: float | None = None) -> bool:
        if is_read_only_guard_active():
            return False
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id:
            return False
        ts = float(now) if now is not None else time.time()
        with self._init_lock:
            if not self.db_path.is_file():
                return False
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE runs SET heartbeat_at = ? WHERE run_id = ? AND status = 'running'",
                        (ts, clean_run_id),
                    )
                    updated = cur.rowcount > 0
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return updated

    def update_plan_snapshot(
        self,
        run_id: str,
        plan_snapshot: Any,
        *,
        sensitive: bool = False,
        now: float | None = None,
    ) -> bool:
        if is_read_only_guard_active():
            return False
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id:
            return False
        ts = float(now) if now is not None else time.time()
        plan_json = (
            None
            if (sensitive or plan_snapshot is None)
            else serialize_redacted_json(plan_snapshot, max_chars=MAX_PLAN_SNAPSHOT_CHARS)
        )
        with self._init_lock:
            if not self.db_path.is_file():
                return False
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE runs SET plan_snapshot_json = ?, heartbeat_at = ? WHERE run_id = ? AND status = 'running'",
                        (plan_json, ts, clean_run_id),
                    )
                    updated = cur.rowcount > 0
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return updated

    def record_step_intended(
        self,
        *,
        run_id: str,
        tool_name: str,
        args: dict[str, Any] | None = None,
        tool_call_id: str | None = None,
        mutating: bool | None = None,
        sensitive: bool = False,
        now: float | None = None,
    ) -> int:
        """Write-ahead insert of a step with status='intended' before tool execution."""
        if is_read_only_guard_active():
            return 0
        clean_run_id = str(run_id or "").strip()
        clean_tool = str(tool_name or "").strip() or "tool"
        if not clean_run_id:
            raise RunLedgerValidationError("invalid_run_id", "run_id cannot be empty")
        is_mutating = classify_tool_mutating(clean_tool, args) if mutating is None else bool(mutating)
        args_json = None if sensitive else serialize_redacted_json(args, max_chars=MAX_ARGS_JSON_CHARS)
        clean_tcid = str(tool_call_id).strip()[:128] if tool_call_id else None
        ts = float(now) if now is not None else time.time()

        with self._init_lock:
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    run_row = conn.execute(
                        "SELECT status FROM runs WHERE run_id = ?",
                        (clean_run_id,),
                    ).fetchone()
                    if run_row is None:
                        raise RunLedgerValidationError(
                            "run_not_found",
                            f"run not found: {clean_run_id}",
                        )
                    if str(run_row["status"]) != "running":
                        raise RunLedgerValidationError(
                            "run_not_running",
                            f"cannot append step to run in status {run_row['status']!r}",
                        )
                    row = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) AS max_seq FROM run_steps WHERE run_id = ?",
                        (clean_run_id,),
                    ).fetchone()
                    seq = int(row["max_seq"]) + 1 if row is not None else 1
                    conn.execute(
                        """
                        INSERT INTO run_steps (
                            run_id, seq, tool_call_id, tool_name, mutating,
                            status, args_redacted_json, result_summary, approval,
                            started_at, finished_at
                        ) VALUES (?, ?, ?, ?, ?, 'intended', ?, NULL, NULL, ?, NULL)
                        """,
                        (
                            clean_run_id,
                            seq,
                            clean_tcid,
                            clean_tool[:128],
                            1 if is_mutating else 0,
                            args_json,
                            ts,
                        ),
                    )
                    conn.execute(
                        "UPDATE runs SET heartbeat_at = ? WHERE run_id = ?",
                        (ts, clean_run_id),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return seq

    def record_step_result(
        self,
        *,
        run_id: str,
        seq: int,
        status: str,
        result_summary: str | None = None,
        approval: str | None = None,
        sensitive: bool = False,
        now: float | None = None,
    ) -> bool:
        """Finalize an intended step and advance runs.last_checkpoint_seq atomically.

        Already finalized steps (including 'unknown') are immutable and return False.
        """
        if is_read_only_guard_active():
            return False
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id or int(seq) <= 0:
            return False
        clean_status = str(status or "").strip().lower()
        if clean_status not in VALID_FINAL_STEP_STATUSES:
            raise RunLedgerValidationError("invalid_step_status", f"unsupported final step status: {status!r}")
        clean_approval = None if approval is None else str(approval).strip().lower()
        if clean_approval not in VALID_APPROVALS:
            raise RunLedgerValidationError("invalid_approval", f"unsupported approval value: {approval!r}")
        ts = float(now) if now is not None else time.time()
        summary = None if sensitive else summarize_redacted_text(result_summary, max_chars=MAX_RESULT_SUMMARY_CHARS)

        with self._init_lock:
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if sensitive:
                        cur = conn.execute(
                            """
                            UPDATE run_steps
                            SET status = ?,
                                args_redacted_json = NULL,
                                result_summary = NULL,
                                approval = ?,
                                finished_at = ?
                            WHERE run_id = ? AND seq = ? AND status = 'intended'
                            """,
                            (clean_status, clean_approval, ts, clean_run_id, int(seq)),
                        )
                    else:
                        cur = conn.execute(
                            """
                            UPDATE run_steps
                            SET status = ?,
                                result_summary = ?,
                                approval = ?,
                                finished_at = ?
                            WHERE run_id = ? AND seq = ? AND status = 'intended'
                            """,
                            (clean_status, summary, clean_approval, ts, clean_run_id, int(seq)),
                        )
                    updated = cur.rowcount > 0
                    if updated:
                        conn.execute(
                            """
                            UPDATE runs
                            SET last_checkpoint_seq = CASE
                                    WHEN last_checkpoint_seq < ? THEN ?
                                    ELSE last_checkpoint_seq
                                END,
                                heartbeat_at = ?
                            WHERE run_id = ?
                            """,
                            (int(seq), int(seq), ts, clean_run_id),
                        )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return updated

    def finish_run(
        self,
        run_id: str,
        status: str,
        *,
        plan_snapshot: Any = ...,
        sensitive: bool = False,
        now: float | None = None,
    ) -> bool:
        """Finalize a running run as completed/interrupted/crashed/discarded.

        Passing plan_snapshot=None or an empty plan preserves any existing plan_snapshot_json.
        """
        if is_read_only_guard_active():
            return False
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id:
            return False
        clean_status = str(status or "").strip().lower()
        if clean_status not in (VALID_RUN_STATUSES - {"running"}):
            raise RunLedgerValidationError("invalid_run_status", f"unsupported final run status: {status!r}")
        ts = float(now) if now is not None else time.time()

        with self._init_lock:
            if not self.db_path.is_file():
                return False
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    has_nonempty_plan = (
                        plan_snapshot is not ...
                        and plan_snapshot is not None
                        and not sensitive
                        and bool(plan_snapshot)
                    )
                    if has_nonempty_plan:
                        plan_json = serialize_redacted_json(plan_snapshot, max_chars=MAX_PLAN_SNAPSHOT_CHARS)
                        cur = conn.execute(
                            """
                            UPDATE runs
                            SET status = ?, finished_at = ?, heartbeat_at = ?, plan_snapshot_json = ?
                            WHERE run_id = ? AND status = 'running'
                            """,
                            (clean_status, ts, ts, plan_json, clean_run_id),
                        )
                    else:
                        cur = conn.execute(
                            """
                            UPDATE runs
                            SET status = ?, finished_at = ?, heartbeat_at = ?
                            WHERE run_id = ? AND status = 'running'
                            """,
                            (clean_status, ts, ts, clean_run_id),
                        )
                    updated = cur.rowcount > 0
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return updated

    def recover_crashed_runs(
        self,
        active_run_ids: set[str] | list[str] | tuple[str, ...] | None = None,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Detect runs stuck in 'running' that do not belong to active chats in this process.

        - Mutating 'intended' steps -> 'unknown' (NEVER 'failed' and NEVER deleted).
        - Read-only 'intended' steps -> 'failed' (safe to retry in PR 2).
        - Runs -> 'crashed' with finished_at = detection time.
        Idempotent: subsequent calls leave already-recovered runs untouched.
        """
        if is_read_only_guard_active():
            return []
        active = {str(x).strip() for x in (active_run_ids or ()) if str(x).strip()}
        ts = float(now) if now is not None else time.time()
        recovered: list[dict[str, Any]] = []
        total_unknown = 0

        with self._init_lock:
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    rows = conn.execute(
                        "SELECT run_id, session_id FROM runs WHERE status = 'running' ORDER BY started_at ASC"
                    ).fetchall()
                    for row in rows:
                        rid = str(row["run_id"])
                        sid = str(row["session_id"])
                        if rid in active:
                            continue
                        cur_mut = conn.execute(
                            """
                            UPDATE run_steps
                            SET status = 'unknown', result_summary = ?, finished_at = ?
                            WHERE run_id = ? AND status = 'intended' AND mutating = 1
                            """,
                            (_CRASHED_UNKNOWN_MSG, ts, rid),
                        )
                        cur_ro = conn.execute(
                            """
                            UPDATE run_steps
                            SET status = 'failed', result_summary = ?, finished_at = ?
                            WHERE run_id = ? AND status = 'intended' AND mutating = 0
                            """,
                            (_CRASHED_READONLY_MSG, ts, rid),
                        )
                        conn.execute(
                            """
                            UPDATE runs
                            SET status = 'crashed', finished_at = ?
                            WHERE run_id = ? AND status = 'running'
                            """,
                            (ts, rid),
                        )
                        unknown_count = int(cur_mut.rowcount or 0)
                        failed_count = int(cur_ro.rowcount or 0)
                        total_unknown += unknown_count
                        recovered.append({
                            "run_id": rid,
                            "session_id": sid,
                            "unknown_steps": unknown_count,
                            "failed_steps": failed_count,
                            "finished_at": ts,
                        })
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()

        if recovered:
            record_run_ledger_health(
                "ok",
                reason="crash_recovered",
                warning=False,
                recovered_runs=len(recovered),
                recovered_unknown_steps=total_unknown,
            )
            msg = f"recovered crashed runs={len(recovered)} unknown_steps={total_unknown}"
            _LOGGER.warning("SQLite run ledger %s", msg)
            _safe_log_app(self.root, msg)
        return recovered

    def get_run(self, run_id: str, *, include_steps: bool = True) -> dict[str, Any] | None:
        clean_run_id = str(run_id or "").strip()
        if not clean_run_id or not self.db_path.is_file():
            return None
        with self._init_lock:
            if not is_read_only_guard_active():
                self.initialize()
            with self._connect(readonly=True) as conn:
                row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (clean_run_id,)).fetchone()
                if row is None:
                    return None
                data = _run_row_to_dict(row, include_plan=True)
                if include_steps:
                    step_rows = conn.execute(
                        "SELECT * FROM run_steps WHERE run_id = ? ORDER BY seq ASC",
                        (clean_run_id,),
                    ).fetchall()
                    data["steps"] = [_step_row_to_dict(sr) for sr in step_rows]
                return data

    def list_runs(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        clean_sid = str(session_id or "").strip()
        if not clean_sid or not self.db_path.is_file():
            return []
        safe_limit = max(1, min(200, int(limit or 50)))
        with self._init_lock:
            if not is_read_only_guard_active():
                self.initialize()
            with self._connect(readonly=True) as conn:
                rows = conn.execute(
                    """
                    SELECT run_id, session_id, parent_run_id, kind, status,
                           started_at, heartbeat_at, finished_at, last_checkpoint_seq,
                           model, provider, app_version
                    FROM runs
                    WHERE session_id = ?
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ?
                    """,
                    (clean_sid, safe_limit),
                ).fetchall()
                if not rows:
                    return []
                run_ids = [str(r["run_id"]) for r in rows]
                counts_by_run: dict[str, dict[str, int]] = {rid: _empty_step_counts() for rid in run_ids}
                placeholders = ",".join("?" for _ in run_ids)
                agg_rows = conn.execute(
                    f"""
                    SELECT run_id, status, COUNT(*) AS cnt
                    FROM run_steps
                    WHERE run_id IN ({placeholders})
                    GROUP BY run_id, status
                    """,
                    run_ids,
                ).fetchall()
                for ar in agg_rows:
                    rid = str(ar["run_id"])
                    st = str(ar["status"])
                    if rid in counts_by_run and st in counts_by_run[rid]:
                        counts_by_run[rid][st] = int(ar["cnt"])
                result: list[dict[str, Any]] = []
                for r in rows:
                    item = _run_row_to_dict(r, include_plan=False)
                    item["step_counts"] = counts_by_run[item["run_id"]]
                    result.append(item)
                return result

    def latest_interrupted_run(self, session_id: str) -> dict[str, Any] | None:
        clean_sid = str(session_id or "").strip()
        if not clean_sid or not self.db_path.is_file():
            return None
        with self._init_lock:
            if not is_read_only_guard_active():
                self.initialize()
            with self._connect(readonly=True) as conn:
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE session_id = ? AND status IN ('crashed', 'interrupted')
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (clean_sid,),
                ).fetchone()
                if row is None:
                    return None
                return _run_row_to_dict(row, include_plan=True)

    def find_active_child_run(self, parent_run_id: str) -> dict[str, Any] | None:
        """Return the newest non-discarded child run claiming parent_run_id, if any."""
        clean_parent = str(parent_run_id or "").strip()
        if not clean_parent or not self.db_path.is_file():
            return None
        with self._init_lock:
            if not is_read_only_guard_active():
                self.initialize()
            with self._connect(readonly=True) as conn:
                row = conn.execute(
                    """
                    SELECT * FROM runs
                    WHERE parent_run_id = ? AND status != 'discarded'
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT 1
                    """,
                    (clean_parent,),
                ).fetchone()
                if row is None:
                    return None
                return _run_row_to_dict(row, include_plan=False)

    def prune(
        self,
        *,
        completed_max_age_days: int = DEFAULT_COMPLETED_MAX_AGE_DAYS,
        max_runs_per_session: int = DEFAULT_MAX_RUNS_PER_SESSION,
        max_unknown_per_session: int = DEFAULT_MAX_UNKNOWN_PER_SESSION,
        now: float | None = None,
    ) -> dict[str, int]:
        """Apply retention rules atomically:
        - Delete 'completed' runs older than completed_max_age_days (default 30).
        - Protect 'crashed'/'interrupted' runs that contain 'unknown' steps from
          general pruning, keeping the newest max_unknown_per_session (default 50) per session.
        - Delete oldest non-protected, non-running runs exceeding max_runs_per_session (default 200).
        """
        if is_read_only_guard_active():
            return {
                "deleted_old_completed": 0,
                "deleted_excess_unknown": 0,
                "deleted_excess_runs": 0,
                "total_deleted": 0,
            }
        ts = float(now) if now is not None else time.time()
        cutoff = ts - max(0, int(completed_max_age_days)) * 86400.0
        keep_runs = max(0, int(max_runs_per_session))
        keep_unknown = max(0, int(max_unknown_per_session))

        deleted_old_completed = 0
        deleted_excess_unknown = 0
        deleted_excess_runs = 0

        with self._init_lock:
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        DELETE FROM runs
                        WHERE status = 'completed'
                          AND COALESCE(finished_at, started_at) < ?
                        """,
                        (cutoff,),
                    )
                    deleted_old_completed = int(cur.rowcount or 0)

                    session_rows = conn.execute("SELECT DISTINCT session_id FROM runs").fetchall()
                    for sr in session_rows:
                        sid = str(sr["session_id"])
                        all_rows = conn.execute(
                            """
                            SELECT r.run_id, r.status,
                                   CASE WHEN r.status IN ('crashed', 'interrupted')
                                             AND EXISTS (
                                                 SELECT 1 FROM run_steps s
                                                 WHERE s.run_id = r.run_id AND s.status = 'unknown'
                                             )
                                        THEN 1 ELSE 0 END AS is_protected_unknown
                            FROM runs r
                            WHERE r.session_id = ?
                            ORDER BY r.started_at DESC, r.rowid DESC
                            """,
                            (sid,),
                        ).fetchall()

                        protected_ids = [str(r["run_id"]) for r in all_rows if int(r["is_protected_unknown"]) == 1]
                        to_delete_unknown = protected_ids[keep_unknown:]
                        if to_delete_unknown:
                            placeholders = ",".join("?" for _ in to_delete_unknown)
                            cur_u = conn.execute(
                                f"DELETE FROM runs WHERE run_id IN ({placeholders})",
                                to_delete_unknown,
                            )
                            deleted_excess_unknown += int(cur_u.rowcount or 0)

                        # Keep newest keep_runs overall; never delete 'running' or surviving protected unknown runs.
                        kept_unknown_set = set(protected_ids[:keep_unknown])
                        survivors = [r for r in all_rows if str(r["run_id"]) not in set(to_delete_unknown)]
                        to_delete_excess = [
                            str(r["run_id"])
                            for idx, r in enumerate(survivors)
                            if idx >= keep_runs
                            and str(r["status"]) != "running"
                            and str(r["run_id"]) not in kept_unknown_set
                        ]
                        if to_delete_excess:
                            placeholders = ",".join("?" for _ in to_delete_excess)
                            cur_e = conn.execute(
                                f"DELETE FROM runs WHERE run_id IN ({placeholders})",
                                to_delete_excess,
                            )
                            deleted_excess_runs += int(cur_e.rowcount or 0)

                    # Defensive cleanup in case foreign keys were ever bypassed externally.
                    conn.execute("DELETE FROM run_steps WHERE run_id NOT IN (SELECT run_id FROM runs)")
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()

        return {
            "deleted_old_completed": deleted_old_completed,
            "deleted_excess_unknown": deleted_excess_unknown,
            "deleted_excess_runs": deleted_excess_runs,
            "total_deleted": deleted_old_completed + deleted_excess_unknown + deleted_excess_runs,
        }

    def discard_run(
        self,
        run_id: str,
        *,
        session_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Mark a crashed/interrupted run as discarded without deleting its history.

        Raises RunLedgerValidationError('run_not_found') if missing or belonging to another session.
        Raises RunLedgerValidationError('run_not_discardable') if status is not crashed/interrupted.
        """
        if is_read_only_guard_active():
            return None
        clean_run_id = str(run_id or "").strip()
        clean_sid = str(session_id).strip() if session_id is not None else None
        if not clean_run_id:
            raise RunLedgerValidationError("run_not_found", "run_id cannot be empty")
        ts = float(now) if now is not None else time.time()

        with self._init_lock:
            if not self.db_path.is_file():
                raise RunLedgerValidationError("run_not_found", f"run not found: {clean_run_id}")
            self.initialize()
            with self._connect(readonly=False) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT run_id, session_id, status FROM runs WHERE run_id = ?",
                        (clean_run_id,),
                    ).fetchone()
                    if row is None:
                        raise RunLedgerValidationError("run_not_found", f"run not found: {clean_run_id}")
                    owner_sid = str(row["session_id"])
                    if clean_sid is not None and owner_sid != clean_sid:
                        raise RunLedgerValidationError("run_not_found", f"run not found for session: {clean_run_id}")
                    cur_status = str(row["status"])
                    if cur_status not in VALID_RESUMABLE_STATUSES:
                        raise RunLedgerValidationError(
                            "run_not_discardable",
                            f"cannot discard run in status {cur_status!r}",
                        )
                    latest_row = conn.execute(
                        """
                        SELECT run_id FROM runs
                        WHERE session_id = ? AND status IN ('crashed', 'interrupted')
                        ORDER BY started_at DESC, rowid DESC
                        LIMIT 1
                        """,
                        (owner_sid,),
                    ).fetchone()
                    was_latest = latest_row is not None and str(latest_row["run_id"]) == clean_run_id
                    conn.execute(
                        """
                        UPDATE runs
                        SET status = 'discarded',
                            finished_at = COALESCE(finished_at, ?),
                            heartbeat_at = ?
                        WHERE run_id = ? AND status IN ('crashed', 'interrupted')
                        """,
                        (ts, ts, clean_run_id),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            self._refresh_verified_sig()
            return {
                "run_id": clean_run_id,
                "session_id": owner_sid,
                "status": "discarded",
                "was_latest_interrupted": was_latest,
            }

    def diagnostics(self) -> dict[str, Any]:
        """Return path-free diagnostic metadata for run ledger health checks."""
        if not is_read_only_guard_active():
            self.initialize()
        if not self.db_path.is_file():
            return {"exists": False, "schema_version": 0, "journal_mode": None, "counts": {}}
        with self._connect(readonly=True) as conn:
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
            total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
            total_steps = int(conn.execute("SELECT COUNT(*) FROM run_steps").fetchone()[0])
            by_status = {
                str(r["status"]): int(r["cnt"])
                for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM runs GROUP BY status").fetchall()
            }
        return {
            "exists": True,
            "schema_version": user_version,
            "journal_mode": journal_mode,
            "counts": {"runs": total_runs, "steps": total_steps, "by_status": by_status},
        }


def _msg_role(msg: Any) -> str:
    role = getattr(msg, "role", None) if not isinstance(msg, dict) else msg.get("role")
    return str(getattr(role, "value", role) or "").strip().lower()


def _msg_tool_call_id(msg: Any) -> str:
    if isinstance(msg, dict):
        return str(msg.get("tool_call_id") or "")
    return str(getattr(msg, "tool_call_id", "") or "")


def _msg_tool_calls(msg: Any) -> list[Any]:
    raw = msg.get("tool_calls") if isinstance(msg, dict) else getattr(msg, "tool_calls", None)
    return list(raw) if raw else []


def _tc_id_and_name(tc: Any) -> tuple[str, str]:
    if isinstance(tc, dict):
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        return str(tc.get("id") or ""), str(tc.get("name") or fn.get("name") or "tool")
    fn = getattr(tc, "function", None)
    return (
        str(getattr(tc, "id", "") or ""),
        str(getattr(tc, "name", "") or getattr(fn, "name", "") or "tool"),
    )


def repair_unpaired_tool_calls(
    messages: list[Any],
    resume_run: dict[str, Any] | None = None,
) -> tuple[list[Any], int]:
    """Ensure every assistant tool_call in messages has a paired tool result message.

    Idempotent: existing tool results are never duplicated or modified, and no
    user/assistant message is removed or rewritten. Synthetic results clearly state
    they are not real tool outputs and reflect ledger 'unknown' status when matched.
    """
    if not messages:
        return list(messages or []), 0
    from app.core.schema import Message

    steps = list((resume_run or {}).get("steps") or [])
    steps_by_tcid: dict[str, dict[str, Any]] = {}
    unmatched_steps: list[dict[str, Any]] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        tcid = str(step.get("tool_call_id") or "").strip()
        if tcid:
            steps_by_tcid[tcid] = step
        else:
            unmatched_steps.append(step)

    global_tool_ids: set[str] = {
        _msg_tool_call_id(m)
        for m in messages
        if _msg_role(m) == "tool" and _msg_tool_call_id(m)
    }

    last_assistant_tc_idx: int | None = None
    for idx, msg in enumerate(messages):
        if _msg_role(msg) == "assistant" and _msg_tool_calls(msg):
            last_assistant_tc_idx = idx

    repaired: list[Any] = []
    repaired_count = 0
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        repaired.append(msg)
        if _msg_role(msg) != "assistant":
            i += 1
            continue
        tcs = _msg_tool_calls(msg)
        if not tcs:
            i += 1
            continue

        # Collect contiguous following tool messages belonging to this assistant turn.
        j = i + 1
        following_tools: list[Any] = []
        while j < n and _msg_role(messages[j]) == "tool":
            following_tools.append(messages[j])
            repaired.append(messages[j])
            j += 1

        present_ids = {_msg_tool_call_id(tm) for tm in following_tools if _msg_tool_call_id(tm)}
        is_last_tc_turn = i == last_assistant_tc_idx

        # Positional fallback steps for the last assistant turn (excluding already matched IDs).
        positional_steps = [
            s for s in steps
            if isinstance(s, dict) and (not str(s.get("tool_call_id") or "").strip() or str(s.get("tool_call_id") or "").strip() not in present_ids)
        ] if is_last_tc_turn else unmatched_steps

        for tc_pos, tc in enumerate(tcs):
            tc_id, tc_name = _tc_id_and_name(tc)
            if tc_id and (tc_id in present_ids or tc_id in global_tool_ids):
                continue
            if not tc_id and len(following_tools) >= len(tcs):
                continue

            matched_step: dict[str, Any] | None = steps_by_tcid.get(tc_id) if tc_id else None
            if matched_step is None and is_last_tc_turn and tc_pos < len(positional_steps):
                matched_step = positional_steps[tc_pos]

            step_status = str((matched_step or {}).get("status") or "").lower()
            if step_status == "unknown":
                content = (
                    f"[NEMO RESUME — SYNTETYCZNY WYNIK] Wykonanie narzędzia '{tc_name}' zostało przerwane "
                    "przed potwierdzeniem rezultatu. Skutek uboczny jest NIEZNANY — mógł już nastąpić. "
                    "Zweryfikuj aktualny stan przed ewentualną powtórką. To nie jest prawdziwy wynik narzędzia."
                )
            else:
                content = (
                    f"[NEMO RESUME — SYNTETYCZNY WYNIK] Wykonanie narzędzia '{tc_name}' nie doszło do skutku "
                    "(przerwano przed zakończeniem). Zweryfikuj aktualny stan przed ewentualną powtórką. "
                    "To nie jest prawdziwy wynik narzędzia."
                )

            synthetic = Message.tool(content, tc_id, tc_name)
            try:
                if isinstance(getattr(synthetic, "meta", None), dict):
                    synthetic.meta["nemo_synthetic_resume"] = True
            except Exception:
                pass
            repaired.append(synthetic)
            repaired_count += 1
            if tc_id:
                present_ids.add(tc_id)
                global_tool_ids.add(tc_id)
        i = j

    return repaired, repaired_count


def _format_ts_utc(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception:
        return "unknown"


def _compact_one_line(value: Any, limit: int) -> str:
    cleaned = redact_text(str(value or "")).replace("\r", " ").replace("\n", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return _truncate_marked(cleaned, limit)


def build_resume_context(
    run: dict[str, Any],
    *,
    resume_mode: str = "verify",
    sensitive: bool = False,
    lang: str = "pl",
    max_chars: int = MAX_RESUME_CONTEXT_CHARS,
) -> str:
    """Build a bounded local_data provenance resume block from actual ledger step statuses.

    Never uses last_checkpoint_seq as a contiguity guarantee; always inspects per-step status.
    In sensitive mode, omits all arguments, result summaries, and plan snapshot (names/statuses only).
    Truncates oldest steps first with an explicit marker so total length <= max_chars.
    """
    from app.provenance import wrap_run_ledger_context

    mode = str(resume_mode or "verify").strip().lower()
    if mode not in VALID_RESUME_MODES:
        mode = "verify"
    is_pl = str(lang or "pl").lower().startswith("pl")
    run_id = str(run.get("run_id") or "unknown")
    origin = f"runs.sqlite3:{run_id[:36]}"
    status = str(run.get("status") or "interrupted")
    when = _format_ts_utc(run.get("finished_at") or run.get("heartbeat_at") or run.get("started_at"))
    steps = [s for s in (run.get("steps") or []) if isinstance(s, dict)]

    # Group strictly by actual step status (never inferred from last_checkpoint_seq).
    completed_steps = [s for s in steps if s.get("status") == "completed"]
    unknown_steps = [s for s in steps if s.get("status") == "unknown"]
    other_steps = [s for s in steps if s.get("status") in {"failed", "blocked", "rejected", "skipped", "intended"}]

    if is_pl:
        header = (
            f"Poprzednie zadanie zostało przerwane (run={run_id}, status={status}, czas={when}, "
            f"kroków={len(steps)}, tryb={mode})."
        )
        if run.get("parent_run_id"):
            header += f" (łańcuch resume, rodzic={run['parent_run_id']})"
        if mode == "repeat":
            mode_instr = (
                "TRYB POWTÓRKI (repeat): Użytkownik jawnie wybrał ponowne wykonanie kroków o statusie UNKNOWN. "
                "Możesz je powtórzyć, ale obowiązują normalne zasady HITL dla ryzykownych akcji. "
                "UWAGA: możliwe podwójne skutki uboczne — unikaj powtarzania kroków COMPLETED."
            )
        else:
            mode_instr = (
                "TRYB WERYFIKACJI (verify): Najpierw zweryfikuj aktualny stan świata narzędziami read-only "
                "(np. odczyt pliku, lista katalogu, odczyt strony), ustal czy skutek kroków UNKNOWN już nastąpił, "
                "i dopiero potem kontynuuj zadanie. ZAKAZ ślepego powtarzania kroków UNKNOWN i kroków COMPLETED."
            )
    else:
        header = (
            f"Previous task was interrupted (run={run_id}, status={status}, time={when}, "
            f"steps={len(steps)}, mode={mode})."
        )
        if run.get("parent_run_id"):
            header += f" (resume chain, parent={run['parent_run_id']})"
        if mode == "repeat":
            mode_instr = (
                "MODE REPEAT: User explicitly opted to repeat UNKNOWN steps. "
                "You may re-execute them, while normal HITL rules for risky actions remain active. "
                "WARNING: duplicate side effects are possible — do not repeat COMPLETED steps."
            )
        else:
            mode_instr = (
                "MODE VERIFY: First verify current world state with read-only tools "
                "(read file, list dir, read page) to determine whether UNKNOWN step side effects occurred, "
                "and only then continue. DO NOT blindly repeat UNKNOWN or COMPLETED steps."
            )

    def _fmt_unknown(s: dict[str, Any]) -> str:
        tname = _compact_one_line(s.get("tool_name") or "tool", 64)
        seq = s.get("seq", "?")
        if sensitive:
            return f"- #{seq} {tname} [UNKNOWN]"
        args_s = _compact_one_line(s.get("args_redacted_json"), 140) if s.get("args_redacted_json") else ""
        tail = f" args={args_s}" if args_s else ""
        return f"- #{seq} {tname} [UNKNOWN]{tail} — skutek uboczny mógł już nastąpić!" if is_pl else f"- #{seq} {tname} [UNKNOWN]{tail} — side effect may have occurred!"

    def _fmt_completed(s: dict[str, Any]) -> str:
        tname = _compact_one_line(s.get("tool_name") or "tool", 64)
        seq = s.get("seq", "?")
        if sensitive:
            return f"- #{seq} {tname} [completed]"
        res_s = _compact_one_line(s.get("result_summary"), 120) if s.get("result_summary") else ""
        tail = f" => {res_s}" if res_s else ""
        return f"- #{seq} {tname}{tail}"

    def _fmt_other(s: dict[str, Any]) -> str:
        tname = _compact_one_line(s.get("tool_name") or "tool", 64)
        seq = s.get("seq", "?")
        st = str(s.get("status") or "failed")
        return f"#{seq} {tname} ({st})"

    plan_line = ""
    if not sensitive and run.get("plan_snapshot_json"):
        raw_plan = str(run["plan_snapshot_json"])
        plan_items: list[str] = []
        try:
            parsed_plan = json.loads(raw_plan)
            if isinstance(parsed_plan, list):
                for p in parsed_plan[:12]:
                    if isinstance(p, dict):
                        pid = _compact_one_line(p.get("id") or "?", 16)
                        pst = _compact_one_line(p.get("status") or "pending", 20)
                        ptxt = _compact_one_line(p.get("text") or "", 80)
                        plan_items.append(f"  - [{pst}] {pid}: {ptxt}")
        except Exception:
            plan_items.append("  - " + _compact_one_line(raw_plan, 260))
        if plan_items:
            plan_title = "Plan (snapshot):" if is_pl else "Plan (snapshot):"
            plan_line = plan_title + "\n" + "\n".join(plan_items)

    wrapper_overhead = len(wrap_run_ledger_context("", origin=origin))
    body_budget = max(200, int(max_chars) - wrapper_overhead)

    unk_title = (
        "KROKI UNKNOWN (uwaga — możliwy wykonany skutek uboczny):"
        if is_pl else
        "UNKNOWN STEPS (warning — side effect may have occurred):"
    )
    done_title = (
        "KROKI UKOŃCZONE (NIE powtarzaj ich skutków ubocznych):"
        if is_pl else
        "COMPLETED STEPS (DO NOT repeat their side effects):"
    )
    other_title = "Inne kroki (nieukończone/odrzucone/pominięte):" if is_pl else "Other steps (failed/blocked/rejected/skipped):"

    def _assemble(
        unk_slice: list[str],
        done_slice: list[str],
        other_slice: list[str],
        omitted_count: int,
        include_plan: bool,
    ) -> str:
        parts = [header, mode_instr]
        if sensitive:
            parts.append(
                "(Sesja wrażliwa — zapisano wyłącznie nazwy narzędzi i statusy, bez argumentów i wyników.)"
                if is_pl else
                "(Sensitive session — tool names and statuses only, no arguments or results.)"
            )
        if omitted_count > 0:
            parts.append(
                f"...[TRUNCATED: pominięto {omitted_count} najstarszych kroków]"
                if is_pl else
                f"...[TRUNCATED: omitted {omitted_count} oldest steps]"
            )
        if unk_slice:
            parts.append(unk_title + "\n" + "\n".join(unk_slice))
        if done_slice:
            parts.append(done_title + "\n" + "\n".join(done_slice))
        if other_slice:
            parts.append(other_title + " " + ", ".join(other_slice))
        if include_plan and plan_line:
            parts.append(plan_line)
        return "\n".join(parts)

    unk_lines = [_fmt_unknown(s) for s in unknown_steps]
    done_lines = [_fmt_completed(s) for s in completed_steps]
    other_lines = [_fmt_other(s) for s in other_steps]

    omitted = 0
    include_plan = bool(plan_line)
    body = _assemble(unk_lines, done_lines, other_lines, omitted, include_plan)

    # Trim oldest non-unknown steps first, then plan, then oldest unknown steps if still oversized.
    while len(body) > body_budget and done_lines:
        done_lines.pop(0)
        omitted += 1
        body = _assemble(unk_lines, done_lines, other_lines, omitted, include_plan)
    while len(body) > body_budget and other_lines:
        other_lines.pop(0)
        omitted += 1
        body = _assemble(unk_lines, done_lines, other_lines, omitted, include_plan)
    if len(body) > body_budget and include_plan:
        include_plan = False
        body = _assemble(unk_lines, done_lines, other_lines, omitted, include_plan)
    while len(body) > body_budget and unk_lines:
        unk_lines.pop(0)
        omitted += 1
        body = _assemble(unk_lines, done_lines, other_lines, omitted, include_plan)
    if len(body) > body_budget:
        body = _truncate_marked(body, body_budget)

    return wrap_run_ledger_context(body, origin=origin)

