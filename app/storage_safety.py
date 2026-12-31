"""Atomic persistence, .bak protection, quarantine, and self-recovery helpers (stdlib only)."""
from __future__ import annotations

import json
import logging
import os
import secrets
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")

_LOGGER = logging.getLogger("nemo.storage_safety")
_HEALTH_LOCK = threading.Lock()
_RECOVERED_COUNT = 0
_WARNING_COUNT = 0
_MEMORY_STORE_STATE = "ok"
_MEMORY_QUARANTINE_COUNT = 0
_MEMORY_LAST_REASON: str | None = None
_MEMORY_SEEN_WARNING_KEYS: set[str] = set()
_RUN_LEDGER_STATE = "ok"
_RUN_LEDGER_QUARANTINE_COUNT = 0
_RUN_LEDGER_LAST_REASON: str | None = None
_RUN_LEDGER_RECOVERED_RUNS = 0
_RUN_LEDGER_RECOVERED_UNKNOWN_STEPS = 0
_RUN_LEDGER_WRITE_ERROR_COUNT = 0
_RUN_LEDGER_SEEN_WARNING_KEYS: set[str] = set()

_VALID_MEMORY_STORE_STATES = frozenset({"ok", "corrupt", "quarantined", "schema_incomplete"})
_SAFE_MEMORY_REASONS = frozenset({
    "corrupt_db",
    "schema_incomplete",
    "unsupported_schema_version",
    "quarantine_failed",
    "legacy_skipped_nonempty_db",
    "legacy_parse_error",
    "legacy_invalid_format",
})
_VALID_RUN_LEDGER_STATES = frozenset({"ok", "degraded", "corrupt", "quarantined", "schema_incomplete"})
_SAFE_RUN_LEDGER_REASONS = frozenset({
    "corrupt_db",
    "schema_incomplete",
    "unsupported_schema_version",
    "quarantine_failed",
    "write_failed",
    "startup_failed",
    "crash_recovered",
})

ValidatorFn = Callable[[Any], bool]


def _is_posix() -> bool:
    return os.name != "nt"


def _record_recovered() -> None:
    global _RECOVERED_COUNT
    with _HEALTH_LOCK:
        _RECOVERED_COUNT += 1


def _record_warning() -> None:
    global _WARNING_COUNT
    with _HEALTH_LOCK:
        _WARNING_COUNT += 1


def record_memory_store_health(
    state: str,
    *,
    reason: str | None = None,
    quarantined: bool = False,
    warning: bool = True,
    dedup_key: str | None = None,
) -> None:
    """Record safe, path-free health state for the SQLite memory store."""
    global _MEMORY_STORE_STATE, _MEMORY_QUARANTINE_COUNT, _MEMORY_LAST_REASON, _WARNING_COUNT
    safe_state = state if state in _VALID_MEMORY_STORE_STATES else "corrupt"
    safe_reason = reason if (reason is not None and reason in _SAFE_MEMORY_REASONS) else (
        None if safe_state == "ok" else "corrupt_db"
    )
    with _HEALTH_LOCK:
        _MEMORY_STORE_STATE = safe_state
        if quarantined:
            _MEMORY_QUARANTINE_COUNT += 1
        if safe_reason is not None:
            _MEMORY_LAST_REASON = safe_reason
        if warning and safe_state != "ok":
            if dedup_key is not None:
                if dedup_key in _MEMORY_SEEN_WARNING_KEYS:
                    return
                _MEMORY_SEEN_WARNING_KEYS.add(dedup_key)
            _WARNING_COUNT += 1


def get_memory_storage_health() -> dict[str, Any]:
    """Return path-free SQLite memory store health summary."""
    with _HEALTH_LOCK:
        return {
            "memory_store": _MEMORY_STORE_STATE,
            "quarantine_count": int(_MEMORY_QUARANTINE_COUNT),
            "last_reason": _MEMORY_LAST_REASON,
        }


def record_run_ledger_health(
    state: str,
    *,
    reason: str | None = None,
    quarantined: bool = False,
    warning: bool = True,
    write_error: bool = False,
    recovered_runs: int = 0,
    recovered_unknown_steps: int = 0,
    dedup_key: str | None = None,
) -> None:
    """Record safe, path-free health state for the SQLite run ledger."""
    global _RUN_LEDGER_STATE, _RUN_LEDGER_QUARANTINE_COUNT, _RUN_LEDGER_LAST_REASON
    global _RUN_LEDGER_RECOVERED_RUNS, _RUN_LEDGER_RECOVERED_UNKNOWN_STEPS
    global _RUN_LEDGER_WRITE_ERROR_COUNT, _WARNING_COUNT
    safe_state = state if state in _VALID_RUN_LEDGER_STATES else "degraded"
    safe_reason = reason if (reason is not None and reason in _SAFE_RUN_LEDGER_REASONS) else (
        None if safe_state == "ok" else "write_failed"
    )
    with _HEALTH_LOCK:
        if safe_state == "ok":
            if _RUN_LEDGER_STATE == "degraded":
                _RUN_LEDGER_STATE = "ok"
        else:
            _RUN_LEDGER_STATE = safe_state
        if quarantined:
            _RUN_LEDGER_QUARANTINE_COUNT += 1
        if write_error:
            _RUN_LEDGER_WRITE_ERROR_COUNT += 1
        if recovered_runs > 0:
            _RUN_LEDGER_RECOVERED_RUNS += int(recovered_runs)
        if recovered_unknown_steps > 0:
            _RUN_LEDGER_RECOVERED_UNKNOWN_STEPS += int(recovered_unknown_steps)
        if safe_reason is not None:
            _RUN_LEDGER_LAST_REASON = safe_reason
        if warning and (safe_state != "ok" or write_error):
            if dedup_key is not None:
                if dedup_key in _RUN_LEDGER_SEEN_WARNING_KEYS:
                    return
                _RUN_LEDGER_SEEN_WARNING_KEYS.add(dedup_key)
            _WARNING_COUNT += 1


def get_run_ledger_storage_health() -> dict[str, Any]:
    """Return path-free SQLite run ledger health summary."""
    with _HEALTH_LOCK:
        return {
            "run_ledger": _RUN_LEDGER_STATE,
            "quarantine_count": int(_RUN_LEDGER_QUARANTINE_COUNT),
            "last_reason": _RUN_LEDGER_LAST_REASON,
            "recovered_runs": int(_RUN_LEDGER_RECOVERED_RUNS),
            "recovered_unknown_steps": int(_RUN_LEDGER_RECOVERED_UNKNOWN_STEPS),
            "write_error_count": int(_RUN_LEDGER_WRITE_ERROR_COUNT),
        }


def reset_storage_health() -> None:
    """Reset aggregated in-memory storage health counters (intended for tests)."""
    global _RECOVERED_COUNT, _WARNING_COUNT, _MEMORY_STORE_STATE, _MEMORY_QUARANTINE_COUNT, _MEMORY_LAST_REASON
    global _RUN_LEDGER_STATE, _RUN_LEDGER_QUARANTINE_COUNT, _RUN_LEDGER_LAST_REASON
    global _RUN_LEDGER_RECOVERED_RUNS, _RUN_LEDGER_RECOVERED_UNKNOWN_STEPS, _RUN_LEDGER_WRITE_ERROR_COUNT
    with _HEALTH_LOCK:
        _RECOVERED_COUNT = 0
        _WARNING_COUNT = 0
        _MEMORY_STORE_STATE = "ok"
        _MEMORY_QUARANTINE_COUNT = 0
        _MEMORY_LAST_REASON = None
        _MEMORY_SEEN_WARNING_KEYS.clear()
        _RUN_LEDGER_STATE = "ok"
        _RUN_LEDGER_QUARANTINE_COUNT = 0
        _RUN_LEDGER_LAST_REASON = None
        _RUN_LEDGER_RECOVERED_RUNS = 0
        _RUN_LEDGER_RECOVERED_UNKNOWN_STEPS = 0
        _RUN_LEDGER_WRITE_ERROR_COUNT = 0
        _RUN_LEDGER_SEEN_WARNING_KEYS.clear()


def get_storage_health() -> dict[str, Any]:
    """Return an aggregated, path-free storage health summary safe for /api/health."""
    with _HEALTH_LOCK:
        recovered = int(_RECOVERED_COUNT)
        warnings = int(_WARNING_COUNT)
        mem_state = _MEMORY_STORE_STATE
        mem_q_count = int(_MEMORY_QUARANTINE_COUNT)
        mem_reason = _MEMORY_LAST_REASON
        rl_state = _RUN_LEDGER_STATE
        rl_q_count = int(_RUN_LEDGER_QUARANTINE_COUNT)
        rl_reason = _RUN_LEDGER_LAST_REASON
        rl_rec_runs = int(_RUN_LEDGER_RECOVERED_RUNS)
        rl_rec_unknown = int(_RUN_LEDGER_RECOVERED_UNKNOWN_STEPS)
        rl_write_errors = int(_RUN_LEDGER_WRITE_ERROR_COUNT)
    if warnings > 0 or mem_state != "ok" or rl_state != "ok":
        status = "storage_warning"
    elif recovered > 0 or rl_rec_runs > 0:
        status = "storage_recovered"
    else:
        status = "storage_ok"
    summary: dict[str, Any] = {
        "status": status,
        "recovered_count": recovered,
        "warning_count": warnings,
    }
    if mem_state != "ok" or mem_q_count > 0 or mem_reason is not None:
        summary["memory_store"] = mem_state
        summary["memory_quarantine_count"] = mem_q_count
        summary["memory_last_reason"] = mem_reason
    if (
        rl_state != "ok"
        or rl_q_count > 0
        or rl_reason is not None
        or rl_rec_runs > 0
        or rl_rec_unknown > 0
        or rl_write_errors > 0
    ):
        summary["run_ledger"] = rl_state
        summary["run_ledger_quarantine_count"] = rl_q_count
        summary["run_ledger_last_reason"] = rl_reason
        summary["run_ledger_recovered_runs"] = rl_rec_runs
        summary["run_ledger_recovered_unknown_steps"] = rl_rec_unknown
        summary["run_ledger_write_error_count"] = rl_write_errors
    return summary


def backup_path_for(path: Path | str) -> Path:
    p = Path(path)
    return p.with_name(f"{p.name}.bak")


def _fsync_directory(dir_path: Path) -> None:
    if not _is_posix():
        return
    flags = getattr(os, "O_RDONLY", 0) | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(dir_path), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _harden_permissions(path: Path, mode: int = 0o600) -> None:
    if not _is_posix():
        return
    try:
        st = os.stat(path)
        if stat.S_ISREG(st.st_mode) and ((st.st_mode & 0o777) & ~mode) != 0:
            os.chmod(path, mode)
    except OSError:
        pass


def _chmod_best_effort(path: Path, mode: int) -> None:
    if not _is_posix():
        return
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _create_temp_path(target: Path) -> Path:
    token = secrets.token_hex(6)
    return target.with_name(f".{target.name}.{os.getpid()}.{token}.tmp")


def _write_bytes_atomic_no_backup(
    target: Path,
    payload: bytes,
    *,
    mode: int | None = 0o600,
    fsync_dir: bool = True,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = _create_temp_path(target)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY  # type: ignore[attr-defined]
    create_mode = mode if (mode is not None and _is_posix()) else 0o666
    fd: int | None = None
    try:
        fd = os.open(str(tmp_path), flags, create_mode)
        if mode is not None and _is_posix():
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, mode)
            except OSError:
                pass
        with os.fdopen(fd, "wb") as handle:
            fd = None
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None and _is_posix():
            _chmod_best_effort(tmp_path, mode)
        os.replace(str(tmp_path), str(target))
        if fsync_dir:
            _fsync_directory(target.parent)
    except Exception:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _validate_parsed(parsed: Any, validator: ValidatorFn | None) -> bool:
    if validator is None:
        return True
    try:
        return bool(validator(parsed))
    except Exception:
        return False


def _read_and_validate_json_file(path: Path, validator: ValidatorFn | None) -> tuple[bool, Any, bytes]:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False, None, raw
    if not _validate_parsed(parsed, validator):
        return False, None, raw
    return True, parsed, raw


def atomic_write_bytes(
    path: Path | str,
    data: bytes,
    *,
    mode: int | None = 0o600,
    keep_backup: bool = True,
    fsync_dir: bool = True,
    validator: ValidatorFn | None = None,
) -> None:
    """Atomically write raw bytes to disk with optional validated .bak refresh."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if keep_backup and target.exists():
        try:
            existing = target.read_bytes()
            if _validate_parsed(existing, validator):
                _write_bytes_atomic_no_backup(
                    backup_path_for(target),
                    existing,
                    mode=mode,
                    fsync_dir=fsync_dir,
                )
        except OSError:
            pass
    _write_bytes_atomic_no_backup(target, data, mode=mode, fsync_dir=fsync_dir)


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = 0o600,
    keep_backup: bool = True,
    fsync_dir: bool = True,
    validator: ValidatorFn | None = None,
) -> None:
    """Atomically write text to disk with optional validated .bak refresh."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if keep_backup and target.exists():
        try:
            raw = target.read_bytes()
            existing_text = raw.decode(encoding)
            if _validate_parsed(existing_text, validator):
                _write_bytes_atomic_no_backup(
                    backup_path_for(target),
                    raw,
                    mode=mode,
                    fsync_dir=fsync_dir,
                )
        except (OSError, UnicodeDecodeError):
            pass
    _write_bytes_atomic_no_backup(target, text.encode(encoding), mode=mode, fsync_dir=fsync_dir)


def atomic_write_json(
    path: Path | str,
    data: Any,
    *,
    mode: int | None = 0o600,
    keep_backup: bool = True,
    fsync_dir: bool = True,
    validator: ValidatorFn | None = None,
    ensure_ascii: bool = False,
    indent: int | None = 2,
    separators: tuple[str, str] | None = None,
    trailing_newline: bool = False,
) -> None:
    """Atomically write JSON to disk, preserving .bak only when the existing file is valid."""
    if validator is not None and not _validate_parsed(data, validator):
        raise ValueError("Data failed validator before atomic_write_json")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent, separators=separators)
    if trailing_newline:
        text += "\n"
    payload = text.encode("utf-8")

    # Refresh .bak ONLY from an existing target file that parses as valid JSON and passes validator.
    if keep_backup and target.exists():
        try:
            ok, _parsed, existing_raw = _read_and_validate_json_file(target, validator)
            if ok:
                bak = backup_path_for(target)
                _write_bytes_atomic_no_backup(bak, existing_raw, mode=mode, fsync_dir=fsync_dir)
            else:
                _LOGGER.warning("Skipping .bak refresh because existing file failed validation")
        except OSError:
            pass

    _write_bytes_atomic_no_backup(target, payload, mode=mode, fsync_dir=fsync_dir)


def _quarantine_copy(source: Path, raw_bytes: bytes, quarantine_dir: Path | None) -> Path:
    qdir = Path(quarantine_dir) if quarantine_dir is not None else (source.parent / "quarantine")
    qdir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY  # type: ignore[attr-defined]
    create_mode = 0o600 if _is_posix() else 0o666

    for attempt in range(1000):
        suffix = "" if attempt == 0 else f"_{attempt}"
        candidate = qdir / f"{source.name}.{stamp}{suffix}.corrupt.json"
        fd: int | None = None
        try:
            fd = os.open(str(candidate), flags, create_mode)
            if _is_posix():
                try:
                    if hasattr(os, "fchmod"):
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
            return candidate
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


def safe_load_json(
    path: Path | str,
    default_factory: Callable[[], T],
    *,
    quarantine_dir: Path | str | None = None,
    sensitive: bool = False,
    validator: ValidatorFn | None = None,
) -> T:
    """Load JSON safely with quarantine-first corruption handling and .bak auto-recovery."""
    target = Path(path)
    if not target.exists():
        return default_factory()

    try:
        ok, parsed, raw_bytes = _read_and_validate_json_file(target, validator)
    except OSError:
        _record_warning()
        _LOGGER.warning("Failed to read JSON storage file")
        return default_factory()

    if ok:
        if sensitive:
            _harden_permissions(target, 0o600)
        return parsed  # type: ignore[return-value]

    # Step 1: ALWAYS quarantine a copy of the corrupted original BEFORE any replacement.
    try:
        _quarantine_copy(target, raw_bytes, Path(quarantine_dir) if quarantine_dir is not None else None)
    except OSError:
        _record_warning()
        _LOGGER.warning("Failed to quarantine corrupted JSON file; leaving original untouched")
        return default_factory()

    # Step 2: ONLY AFTER quarantine succeeded, attempt validated recovery from .bak.
    bak = backup_path_for(target)
    if bak.exists():
        try:
            bak_ok, bak_parsed, _bak_raw = _read_and_validate_json_file(bak, validator)
        except OSError:
            bak_ok, bak_parsed = False, None
        if bak_ok:
            try:
                atomic_write_json(
                    target,
                    bak_parsed,
                    mode=0o600,
                    keep_backup=False,
                    fsync_dir=True,
                    validator=validator,
                )
                if sensitive:
                    _harden_permissions(bak, 0o600)
                _record_recovered()
                _LOGGER.warning("Recovered corrupted JSON storage file from validated .bak")
                return bak_parsed  # type: ignore[return-value]
            except OSError:
                _record_warning()
                _LOGGER.warning("Recovered data from .bak in memory, but failed to persist")
                return bak_parsed  # type: ignore[return-value]

    # Step 3: No valid .bak — leave the corrupted original in place (already quarantined), warn, fallback.
    _record_warning()
    _LOGGER.warning("Corrupted JSON storage file quarantined; no valid .bak available")
    return default_factory()
