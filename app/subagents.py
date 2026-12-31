"""Isolated subagent staging primitives for Nemo r12.

This module deliberately contains no shell execution. File-writing subagents operate
only on temporary workspace copies; changes reach the real workspace after an
explicit, conflict-checked apply.
"""
from __future__ import annotations

import asyncio
import difflib
import hashlib
import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, ClassVar

from app.core.schema import RiskLevel, ToolResult
from app.core.tools.base import BaseTool

EXCLUDED = {".venv", ".venv_linux", ".git", "node_modules", "__pycache__", ".pytest_cache", "data"}
MAX_BYTES = 50 * 1024 * 1024
MAX_FILES = 500
MAX_DIFF_FILE_LINES = 400
MAX_DIFF_TOTAL_LINES = 1500
STAGING_REGISTRY: dict[str, "StagingManager"] = {}


class StagingError(Exception):
    pass


class StagingConflict(StagingError):
    def __init__(self, paths: list[str]):
        self.paths = paths
        super().__init__("Konflikt plików: " + ", ".join(paths))


def _sha(path: Path) -> str | None:
    if not path.exists():
        return None
    if not path.is_file() or path.is_symlink():
        raise StagingError(f"Nieobsługiwany typ pliku: {path.name}")
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel(raw: str) -> Path:
    candidate = Path(str(raw or ""))
    if candidate.is_absolute() or not candidate.parts or any(p in ("..", "") for p in candidate.parts):
        raise StagingError("Niedozwolona ścieżka względna.")
    if any(p in EXCLUDED for p in candidate.parts):
        raise StagingError("Ścieżka wskazuje wykluczony katalog.")
    return candidate


def _resolve_staging_path(root: Path, relative: str, *, allow_missing: bool = True) -> Path:
    base = Path(root).resolve()
    rel = _safe_rel(relative)
    current = base
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise StagingError("Dowiązania symboliczne są niedozwolone w kopii roboczej.")
    resolved = current.resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise StagingError("Ścieżka wychodzi poza katalog kopii roboczej.") from exc
    if not allow_missing and not resolved.exists():
        raise StagingError("Plik nie istnieje w kopii roboczej.")
    return resolved


def resolve_workspace_path(workspace: Path, relative: str, *, allow_missing: bool = True) -> Path:
    root = Path(workspace).resolve()
    rel = _safe_rel(relative)
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise StagingError("Ścieżka wychodzi poza workspace.") from exc
    # Reject symlink components, including dangling links.
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise StagingError("Dowiązania symboliczne są niedozwolone w kopii roboczej.")
    if not allow_missing and not target.exists():
        raise StagingError("Plik nie istnieje.")
    return target


class StagingManager:
    def __init__(self, workspace: Path, base_dir: Path | None = None):
        self.workspace = Path(workspace).resolve()
        self.base_dir = Path(base_dir or (Path(tempfile.gettempdir()) / "nemo_staging")).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.records: dict[str, dict[str, Any]] = {}

    def cleanup_expired(self, max_age_seconds: int = 4 * 3600) -> int:
        now = time.time()
        removed = 0
        if not self.base_dir.exists():
            return 0
        for item in self.base_dir.iterdir():
            try:
                if item.is_dir() and now - item.stat().st_mtime > max_age_seconds:
                    shutil.rmtree(item, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
        for sid, record in list(self.records.items()):
            if now - record.get("created_at", now) > max_age_seconds:
                shutil.rmtree(record.get("directory", ""), ignore_errors=True)
                shutil.rmtree(record.get("baseline_directory", ""), ignore_errors=True)
                self.records.pop(sid, None)
                STAGING_REGISTRY.pop(sid, None)
        return removed

    def create(self, paths: list[str] | None = None) -> tuple[str, Path]:
        sid = uuid.uuid4().hex
        target = self.base_dir / sid
        baseline = self.base_dir / (".baseline-" + sid)
        target.mkdir(parents=True, exist_ok=False)
        baseline.mkdir(parents=True, exist_ok=False)
        selected = [_safe_rel(p) for p in paths] if paths else None
        files: list[Path] = []
        total = 0
        try:
            if selected is not None:
                for rel in selected:
                    src = resolve_workspace_path(self.workspace, rel.as_posix(), allow_missing=False)
                    if src.is_file():
                        size = src.stat().st_size
                        total += size
                        files.append(src)
            else:
                for src in self.workspace.rglob("*"):
                    rel = src.relative_to(self.workspace)
                    if any(part in EXCLUDED for part in rel.parts):
                        continue
                    if src.is_symlink() or not src.is_file():
                        continue
                    size = src.stat().st_size
                    total += size
                    files.append(src)
                    if len(files) > MAX_FILES or total > MAX_BYTES:
                        raise StagingError("Workspace przekracza limit kopii (50 MB / 500 plików). Podaj paths z wybranymi plikami.")
            if len(files) > MAX_FILES or total > MAX_BYTES:
                raise StagingError("Wybrane pliki przekraczają limit kopii (50 MB / 500 plików).")
            base: dict[str, str] = {}
            for src in files:
                rel = src.relative_to(self.workspace)
                dst = target / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                base_dst = baseline / rel
                base_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, base_dst)
                digest = _sha(src)
                if digest is not None:
                    base[rel.as_posix()] = digest
            STAGING_REGISTRY[sid] = self
            self.records[sid] = {
                "staging_id": sid, "workspace": str(self.workspace), "directory": str(target),
                "baseline_directory": str(baseline),
                "base_hashes": base, "base_paths": sorted(base), "status": "running",
                "created_at": time.time(), "diff": [], "files_changed": 0,
                "lines_added": 0, "lines_removed": 0,
            }
            return sid, target
        except Exception:
            shutil.rmtree(target, ignore_errors=True)
            shutil.rmtree(baseline, ignore_errors=True)
            raise

    def _calculate_diff(self, record: dict[str, Any]) -> dict[str, Any]:
        root = Path(record["directory"])
        base_paths = set(record["base_paths"])
        current_paths: set[str] = set()
        for p in root.rglob("*"):
            rel = p.relative_to(root).as_posix()
            checked = _resolve_staging_path(root, rel)
            if p.is_symlink():
                raise StagingError("Kopia robocza zawiera dowiązanie symboliczne.")
            if checked.is_file():
                _safe_rel(rel)
                current_paths.add(rel)
        changed = sorted(base_paths ^ current_paths)
        changed += sorted(p for p in base_paths & current_paths
                          if _sha(root / p) != record["base_hashes"].get(p))
        changed = sorted(set(changed))
        diffs = []
        added_total = removed_total = emitted = 0
        for rel in changed:
            before_path = _resolve_staging_path(Path(record["baseline_directory"]), rel) if rel in base_paths else None
            after_path = _resolve_staging_path(root, rel) if rel in current_paths else None
            before = before_path.read_text(encoding="utf-8", errors="replace").splitlines() if before_path is not None and before_path.exists() else []
            after = after_path.read_text(encoding="utf-8", errors="replace").splitlines() if after_path is not None and after_path.exists() else []
            delta = list(difflib.unified_diff(before, after, fromfile="a/" + rel, tofile="b/" + rel, lineterm=""))
            plus = sum(1 for line in delta if line.startswith("+") and not line.startswith("+++"))
            minus = sum(1 for line in delta if line.startswith("-") and not line.startswith("---"))
            added_total += plus
            removed_total += minus
            allowance = max(0, MAX_DIFF_TOTAL_LINES - emitted)
            snippet = delta[:min(MAX_DIFF_FILE_LINES, allowance)]
            emitted += len(snippet)
            diffs.append({"path": rel, "status": "added" if rel not in base_paths else ("deleted" if rel not in current_paths else "modified"),
                          "lines_added": plus, "lines_removed": minus, "diff": "\n".join(snippet),
                          "truncated": len(snippet) < len(delta)})
        return {"staging_id": record["staging_id"], "status": "pending" if changed else "unchanged",
                "files_changed": len(changed), "lines_added": added_total,
                "lines_removed": removed_total, "files": diffs}

    def finalize(self, staging_id: str) -> dict[str, Any] | None:
        record = self._get(staging_id)
        result = self._calculate_diff(record)
        record.update(result)
        if not result["files_changed"]:
            shutil.rmtree(record["directory"], ignore_errors=True)
            shutil.rmtree(record.get("baseline_directory", ""), ignore_errors=True)
            record["status"] = "unchanged"
            return None
        record["status"] = "pending"
        return self.public_record(record)

    def get_diff(self, staging_id: str) -> dict[str, Any]:
        record = self._get(staging_id)
        if record["status"] not in ("pending", "applied", "discarded"):
            result = self._calculate_diff(record)
            record.update(result)
        return self.public_record(record)

    def public_record(self, record: dict[str, Any]) -> dict[str, Any]:
        return {k: record.get(k) for k in ("staging_id", "status", "files_changed", "lines_added", "lines_removed", "files")}

    def apply(self, staging_id: str) -> dict[str, Any]:
        record = self._get(staging_id)
        if record["status"] != "pending":
            raise StagingError("Kopia robocza nie oczekuje na zatwierdzenie.")
        conflicts = []
        base = record["base_hashes"]
        for item in record["files"]:
            rel = _safe_rel(item["path"]).as_posix()
            live = resolve_workspace_path(self.workspace, rel)
            if _sha(live) != base.get(rel):
                conflicts.append(rel)
        if conflicts:
            raise StagingConflict(conflicts)
        root = Path(record["directory"])
        # Validate all destinations before writing anything.
        operations = []
        for item in record["files"]:
            rel = _safe_rel(item["path"]).as_posix()
            dst = resolve_workspace_path(self.workspace, rel)
            src = _resolve_staging_path(root, rel, allow_missing=False) if item["status"] != "deleted" else None
            if item["status"] != "deleted":
                if src is None or not src.is_file() or src.is_symlink():
                    raise StagingError(f"Brak bezpiecznego pliku staging: {rel}")
                operations.append((src, dst))
            else:
                operations.append((None, dst))
        for src, dst in operations:
            if src is None:
                if dst.exists():
                    dst.unlink()
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            temp = dst.with_name(dst.name + ".nemo_apply_" + uuid.uuid4().hex)
            shutil.copy2(src, temp)
            os.replace(temp, dst)
        record["status"] = "applied"
        shutil.rmtree(record["directory"], ignore_errors=True)
        shutil.rmtree(record.get("baseline_directory", ""), ignore_errors=True)
        return self.public_record(record)

    def discard(self, staging_id: str) -> dict[str, Any]:
        record = self._get(staging_id)
        if record["status"] not in ("pending", "running"):
            raise StagingError("Kopia robocza została już zamknięta.")
        shutil.rmtree(record["directory"], ignore_errors=True)
        shutil.rmtree(record.get("baseline_directory", ""), ignore_errors=True)
        record["status"] = "discarded"
        return self.public_record(record)

    def _get(self, staging_id: str) -> dict[str, Any]:
        if not re_full_id(staging_id):
            raise StagingError("Nieprawidłowy staging_id.")
        record = self.records.get(staging_id)
        if not record:
            raise KeyError("Nie znaleziono kopii roboczej.")
        return record


def re_full_id(value: str) -> bool:
    return len(str(value or "")) == 32 and all(c in "0123456789abcdef" for c in str(value))


class SubagentSemaphore:
    """Shared concurrency gate, clamped to 1..4."""
    def __init__(self, max_concurrency: int = 2):
        self.limit = max(1, min(4, int(max_concurrency)))
        self.semaphore = asyncio.Semaphore(self.limit)

    async def run(self, awaitable):
        async with self.semaphore:
            return await awaitable


def token_estimate(text: str) -> int:
    return max(0, (len(str(text or "")) + 3) // 4)


class SubagentRunTool(BaseTool):
    """Compact tool adapter; the owning NemoSession supplies the isolated runner."""
    name: str = "subagent_run"
    description: str = "Delegate one isolated subtask. Modes: readonly, research, staging_files. Returns only a concise result."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "task": {"type": "string"},
            "mode": {"type": "string", "enum": ["readonly", "research", "staging_files"]},
            "paths": {"type": "array", "items": {"type": "string"}},
            "global_goal": {"type": "string", "description": "Optional 1-2 sentence overarching goal."},
            "peer_context": {"type": "string", "description": "Optional brief context/findings from another subagent (to be verified)."},
        },
        "required": ["title", "task"],
    }
    risk: RiskLevel = RiskLevel.SAFE
    runner: Any
    enabled: bool = True
    default_mode: str = "research"


    async def execute(self, title="", task="", mode=None, paths=None, global_goal="", peer_context="", **_):
        if not self.enabled:
            return ToolResult(output="Subagenci są wyłączone. Wykonaj to zadanie bezpośrednio w głównym wątku.")
        if not str(task).strip():
            return ToolResult.fail("Podaj konkretne zadanie dla subagenta.")
        allowed_modes = ("readonly", "research", "staging_files")
        if mode is not None and mode not in allowed_modes:
            return ToolResult.fail("Nieznany mode. Dozwolone: readonly, research, staging_files.")
        selected = mode if mode is not None else self.default_mode
        if selected not in allowed_modes:
            return ToolResult.fail("Nieprawidłowy domyślny mode subagenta. Dozwolone: readonly, research, staging_files.")
        safe_title = str(title or "Podzadanie")[:100]
        safe_task = str(task)[:12000]
        safe_paths = paths or []
        safe_goal = str(global_goal or "").strip()[:600]
        safe_peer = str(peer_context or "").strip()[:2000]
        try:
            try:
                result = await self.runner(
                    safe_title, safe_task, selected, safe_paths,
                    global_goal=safe_goal, peer_context=safe_peer,
                )
            except TypeError as type_err:
                if "global_goal" in str(type_err) or "peer_context" in str(type_err) or "unexpected keyword" in str(type_err):
                    result = await self.runner(safe_title, safe_task, selected, safe_paths)
                else:
                    raise
            return ToolResult(output=str(result)[:12000])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return ToolResult.fail(f"Subagent error: {type(exc).__name__}: {exc}")
