"""Workspace file operations (read / write / append / list / search).

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import asyncio
import fnmatch
import os
from pathlib import Path
from typing import Any

from app.core.schema import RiskLevel, ToolResult
from app.core.stdio import decode_output
from app.core.tools.base import BaseTool, CallAssessment, short_json

MAX_READ_CHARS = 60_000
_BYTES_PER_CHAR = 4
SEARCH_MAX_ENTRIES = 50_000
LIST_MAX = 500
SEARCH_MAX_MATCHES = 200


def whole_utf8(data: bytes) -> bytes:
    """Trim a trailing incomplete UTF-8 sequence created by a byte cap."""
    for back in range(1, 4):
        if back > len(data):
            return data
        byte = data[-back]
        if 0x80 <= byte <= 0xBF:
            continue
        if 0xC2 <= byte <= 0xF4:
            need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return data[:-back] if need > back else data
        return data
    return data


def read_capped_text(path: Path, limit: int) -> str:
    window = limit * _BYTES_PER_CHAR + 4
    with path.open("rb") as fh:
        data = fh.read(window)
    if len(data) == window:
        data = whole_utf8(data)
    return decode_output(data)


def unescape_flat(content: str) -> tuple[str, bool]:
    """Turn single-line text containing repeated literal ``\\n`` into real lines."""
    if "\n" in content or content.count("\\n") < 2:
        return content, False
    return content.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t"), True


def pdf_text(path: Path, max_pages: int = 60) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return "(this PDF is encrypted; the text cannot be read without its password)"
        pages = len(reader.pages)
    except Exception as exc:
        return f"(this PDF could not be read: {type(exc).__name__}: {str(exc)[:200]})"
    parts: list[str] = []
    for i, page in enumerate(reader.pages[:max_pages], start=1):
        try:
            content = (page.extract_text() or "").strip()
        except Exception as exc:
            content = f"(page could not be read: {exc})"
        parts.append(f"--- page {i} of {pages} ---\n{content}")
    if pages > max_pages:
        parts.append(f"... [{pages - max_pages} more pages not shown]")
    text = "\n\n".join(parts)
    if not any(p.split("---\n", 1)[-1].strip() for p in parts):
        return (
            f"(this PDF has {pages} page{'s' if pages != 1 else ''} but no text layer; it is "
            "probably scanned images; the text cannot be extracted here)"
        )
    return text


def shown_path(path: Path, workspace: Path) -> str:
    try:
        return os.path.relpath(path, workspace)
    except ValueError:
        return str(path)


class Files(BaseTool):
    name: str = "files"
    description: str = (
        "Work with files in the workspace. Actions: "
        "`read` (path; PDFs come back as text, page by page), `write` (path, content; overwrites), `append` (path, content), "
        "`list` (path, optional), `search` (pattern glob such as '**/*.md'). "
        "Paths are relative to the workspace unless they start with '/' or '~'."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["read", "write", "append", "list", "search"]},
            "path": {"type": "string", "description": "File or directory path."},
            "content": {"type": "string", "description": "Content for write/append."},
            "pattern": {"type": "string", "description": "Glob pattern for search."},
        },
        "required": ["action"],
    }
    risk: RiskLevel = RiskLevel.SAFE

    workspace: Path
    extra_roots: list[Path] = []

    def _resolve(self, path: str | None, must_exist: bool = False) -> Path:
        raw = (path or ".").strip()
        candidate = Path(os.path.expanduser(raw))
        if not candidate.is_absolute():
            candidate = self.workspace / candidate
        resolved = candidate.resolve()
        roots = [self.workspace.resolve(), *[r.resolve() for r in self.extra_roots]]
        if not any(resolved == r or r in resolved.parents for r in roots):
            raise PermissionError(
                f"path '{raw}' is outside the workspace ({self.workspace}). "
                "Ask the user to add it to agent.extra_roots if access is really needed."
            )
        if must_exist and not resolved.exists():
            raise FileNotFoundError(f"'{raw}' does not exist")
        return resolved

    def _inside_workspace(self, path: Path) -> bool:
        ws = self.workspace.resolve()
        return path == ws or ws in path.parents

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        action = args.get("action", "")
        path = args.get("path") or "."
        summary = (
            f"files.{action} {path}"
            if action != "search"
            else f"files.search {args.get('pattern', '')}"
        )
        try:
            resolved = self._resolve(path)
            inside = self._inside_workspace(resolved)
        except Exception:
            inside = False
        if action in ("write", "append"):
            risk = RiskLevel.MODERATE if inside else RiskLevel.SENSITIVE
            return CallAssessment(
                risk=risk, summary=summary + f" ({len(args.get('content') or '')} chars)"
            )
        return CallAssessment(
            risk=RiskLevel.SAFE if inside else RiskLevel.MODERATE,
            reads_private_data=not inside,
            summary=summary,
        )

    async def execute(
        self,
        action: str = "",
        path: str | None = None,
        content: str | None = None,
        pattern: str | None = None,
        **_: Any,
    ) -> ToolResult:
        try:
            if action == "read":
                target = self._resolve(path, must_exist=True)
                if target.is_dir():
                    return await self.execute(action="list", path=path)
                if target.suffix.lower() == ".pdf":
                    text = await asyncio.to_thread(pdf_text, target)
                    if len(text) > MAX_READ_CHARS:
                        text = text[:MAX_READ_CHARS] + f"\n... [truncated, {len(text)} chars total]"
                    return ToolResult(output=text or "(empty file)")
                text = read_capped_text(target, MAX_READ_CHARS + 1)
                if len(text) > MAX_READ_CHARS:
                    size = target.stat().st_size
                    text = text[:MAX_READ_CHARS] + f"\n... [truncated, {size} bytes total]"
                return ToolResult(output=text or "(empty file)")
            if action in ("write", "append"):
                if content is None:
                    return ToolResult.fail("`content` is required")
                content, fixed = unescape_flat(content)
                target = self._resolve(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open(
                    "a" if action == "append" else "w", encoding="utf-8", newline=""
                ) as fh:
                    fh.write(content)
                rel = shown_path(target, self.workspace)
                note = " (the content had escaped newlines; written as lines)" if fixed else ""
                return ToolResult(
                    output=f"{'Appended' if action == 'append' else 'Wrote'} {len(content)} chars "
                    f"to {rel}{note}"
                )
            if action == "list":
                target = self._resolve(path, must_exist=True)
                if target.is_file():
                    return ToolResult(output=f"{target.name} ({target.stat().st_size} bytes)")
                entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
                lines = [f"{'[dir] ' if p.is_dir() else ''}{p.name}" for p in entries[:LIST_MAX]]
                if len(entries) > LIST_MAX:
                    lines.append(
                        f"... [{len(entries)} entries in all; the first {LIST_MAX} are listed]"
                    )
                return ToolResult(output="\n".join(lines) or "(empty directory)")
            if action == "search":
                if not pattern:
                    return ToolResult.fail("`pattern` is required")
                root = self._resolve(path)
                ws = self.workspace.resolve()
                in_ws = root == ws or ws in root.parents
                glob = str(pattern)

                def _walk() -> tuple[list[str], str]:
                    matches: list[str] = []
                    scanned = 0
                    for p in root.rglob("*"):
                        scanned += 1
                        if p.is_file() and fnmatch.fnmatch(p.relative_to(root).as_posix(), glob):
                            matches.append(p.relative_to(ws).as_posix() if in_ws else str(p))
                        if len(matches) >= SEARCH_MAX_MATCHES:
                            return matches, (
                                f"\n(stopped at {SEARCH_MAX_MATCHES} matches; "
                                "narrow the pattern or the `path`)"
                            )
                        if scanned >= SEARCH_MAX_ENTRIES:
                            return matches, (
                                f"\n(stopped after {SEARCH_MAX_ENTRIES} entries; "
                                "search a narrower `path`)"
                            )
                    return matches, ""

                matches, note = await asyncio.to_thread(_walk)
                return ToolResult(output=("\n".join(matches) or "(no matches)") + note)
            return ToolResult.fail(f"unknown action '{action}'; use read/write/append/list/search")
        except (PermissionError, FileNotFoundError, IsADirectoryError, OSError) as exc:
            return ToolResult.fail(str(exc))

    def __repr__(self) -> str:
        return f"Files({short_json({'workspace': str(self.workspace)})})"


__all__ = [
    "Files",
    "LIST_MAX",
    "MAX_READ_CHARS",
    "SEARCH_MAX_ENTRIES",
    "SEARCH_MAX_MATCHES",
    "pdf_text",
    "read_capped_text",
    "shown_path",
    "unescape_flat",
    "whole_utf8",
]
