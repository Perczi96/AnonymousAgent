from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.redaction import redact_text as _redact_text

_ALLOWED_STATUS = {"ok", "error", "stopped", "timeout", "budget_exceeded"}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


def _safe_text(value: Any, limit: int = 120) -> str:
    text = _redact_text(value, mask="[redacted]")
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return " ".join(text.split())[:limit]


def _integer(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


class AnalyticsStore:
    """Bounded, atomic JSONL store for safe run metadata only."""

    def __init__(self, path: str | Path, max_entries: int = 2000):
        self.path = Path(path)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._cache_key: tuple[int, int] | None = None
        self._cache_rows: list[dict[str, Any]] | None = None
        self._line_count: int | None = None

    def _stat_key(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def _read_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            self._cache_key = None
            self._cache_rows = []
            self._line_count = 0
            return []
        key = self._stat_key()
        if key is not None and key == self._cache_key and self._cache_rows is not None:
            return list(self._cache_rows)
        rows: list[dict[str, Any]] = []
        raw_lines = 0
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    raw_lines += 1
                    try:
                        item = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if isinstance(item, dict) and _timestamp(item.get("ts")):
                        rows.append(item)
        except OSError:
            return []
        trimmed = rows[-self.max_entries :]
        self._cache_key = key
        self._cache_rows = list(trimmed)
        self._line_count = raw_lines
        return list(trimmed)

    def _atomic_write_unlocked(self, rows: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        trimmed = rows[-self.max_entries :]
        fd, tmp_name = tempfile.mkstemp(prefix=".analytics-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                for row in trimmed:
                    handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        self._cache_key = self._stat_key()
        self._cache_rows = list(trimmed)
        self._line_count = len(trimmed)

    @staticmethod
    def normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
        status = str(entry.get("status") or "error")
        if status not in _ALLOWED_STATUS:
            status = "error"
        raw_tools = entry.get("tools") if isinstance(entry.get("tools"), dict) else {}
        tools: dict[str, dict[str, int]] = {}
        for raw_name, counts in raw_tools.items():
            name = _SAFE_NAME_RE.sub("_", _safe_text(raw_name, 80))[:80].strip("_")
            if not name or not isinstance(counts, dict):
                continue
            calls = _integer(counts.get("calls"))
            ok = min(calls, _integer(counts.get("ok")))
            errors = min(calls, _integer(counts.get("errors")))
            tools[name] = {"calls": calls, "ok": ok, "errors": max(errors, calls - ok)}
        ts = _timestamp(entry.get("ts")) or datetime.now(timezone.utc)
        return {
            "ts": ts.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "session_id": _safe_text(entry.get("session_id"), 100),
            "title": _safe_text(entry.get("title"), 80),
            "model": _safe_text(entry.get("model"), 120),
            "provider": _safe_text(entry.get("provider"), 60),
            "status": status,
            "error_category": _safe_text(entry.get("error_category"), 50),
            "duration_ms": _integer(entry.get("duration_ms")),
            "steps": _integer(entry.get("steps")),
            "prompt_tokens": _integer(entry.get("prompt_tokens")),
            "cached_tokens": min(_integer(entry.get("prompt_tokens")), _integer(entry.get("cached_tokens"))),
            "completion_tokens": _integer(entry.get("completion_tokens")),
            "total_tokens": _integer(entry.get("total_tokens")),
            "tokens_estimated": bool(entry.get("tokens_estimated", False)),
            "tools": tools,
        }

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        safe = self.normalize_entry(entry)
        line = json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            key = self._stat_key()
            if self._line_count is None or key != self._cache_key:
                rows = self._read_unlocked()
            else:
                rows = list(self._cache_rows or [])
            if (self._line_count or 0) < self.max_entries:
                existed = self.path.exists()
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
                    handle.flush()
                if not existed:
                    try:
                        os.chmod(self.path, 0o600)
                    except OSError:
                        pass
                rows.append(safe)
                self._cache_rows = rows[-self.max_entries :]
                self._cache_key = self._stat_key()
                self._line_count = (self._line_count or 0) + 1
            else:
                rows.append(safe)
                self._atomic_write_unlocked(rows)
        return safe

    def reset(self) -> None:
        with self._lock:
            self._atomic_write_unlocked([])

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._read_unlocked()]

    @staticmethod
    def _local_zone():
        try:
            return ZoneInfo("Europe/Warsaw")
        except Exception:
            return datetime.now().astimezone().tzinfo or timezone.utc

    @staticmethod
    def _metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
        tasks = len(rows)
        ok_tasks = sum(1 for row in rows if row.get("status") == "ok")
        durations = [_integer(row.get("duration_ms")) for row in rows]
        tools = Counter()
        tool_ok = Counter()
        tool_errors = Counter()
        for row in rows:
            used = row.get("tools") if isinstance(row.get("tools"), dict) else {}
            for name, counts in used.items():
                if not isinstance(counts, dict):
                    continue
                tools[name] += _integer(counts.get("calls"))
                tool_ok[name] += _integer(counts.get("ok"))
                tool_errors[name] += _integer(counts.get("errors"))
        calls = sum(tools.values())
        total_prompt = sum(_integer(row.get("prompt_tokens")) for row in rows)
        total_cached = sum(min(_integer(row.get("prompt_tokens")), _integer(row.get("cached_tokens"))) for row in rows)
        cache_hit_rate = round(total_cached * 100.0 / total_prompt, 1) if total_prompt > 0 else None
        return {
            "tasks_total": tasks,
            "tasks_ok": ok_tasks,
            "tool_calls_total": calls,
            "tool_calls_ok": sum(tool_ok.values()),
            "tool_success_pct": round(sum(tool_ok.values()) * 100 / calls, 1) if calls else None,
            "avg_duration_ms": round(sum(durations) / len(durations)) if durations else None,
            "prompt_tokens": total_prompt,
            "cached_tokens": total_cached,
            "cache_hit_rate": cache_hit_rate,
            "total_tokens": sum(_integer(row.get("total_tokens")) for row in rows),
            "avg_tokens_per_run": round(sum(_integer(row.get("total_tokens")) for row in rows) / tasks) if tasks else 0,
            "_tools": (tools, tool_ok, tool_errors),
        }

    def aggregate(self, range_name: str = "7d", now: datetime | None = None) -> dict[str, Any]:
        if range_name not in {"24h", "7d", "30d"}:
            range_name = "7d"
        zone = self._local_zone()
        current = (now or datetime.now(timezone.utc))
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(zone)

        if range_name == "24h":
            end = current
            start = end - timedelta(hours=24)
            previous_start = start - timedelta(hours=24)
            previous_end = start
            bucket_count = 8
            bucket_span = timedelta(hours=3)
            bucket_starts = [start + bucket_span * i for i in range(bucket_count)]
            labels = [point.strftime("%H:%M") for point in bucket_starts]
        elif range_name == "7d":
            end = current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            start = end - timedelta(days=7)
            previous_start = start - timedelta(days=7)
            previous_end = start
            bucket_count = 7
            bucket_span = timedelta(days=1)
            bucket_starts = [start + bucket_span * i for i in range(bucket_count)]
            weekdays = ("Pon", "Wt", "Śr", "Czw", "Pt", "Sob", "Ndz")
            labels = [weekdays[point.weekday()] for point in bucket_starts]
        else:
            end = current.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
            start = end - timedelta(days=30)
            previous_start = start - timedelta(days=30)
            previous_end = start
            bucket_count = 10
            bucket_span = timedelta(days=3)
            bucket_starts = [start + bucket_span * i for i in range(bucket_count)]
            labels = [f"{point:%d.%m}–{(point + bucket_span - timedelta(seconds=1)):%d.%m}" for point in bucket_starts]

        start_utc = start.astimezone(timezone.utc)
        end_utc = end.astimezone(timezone.utc)
        previous_start_utc = previous_start.astimezone(timezone.utc)
        previous_end_utc = previous_end.astimezone(timezone.utc)
        all_rows = self.rows()
        parsed = [(row, _timestamp(row.get("ts"))) for row in all_rows]
        current_rows = [row for row, stamp in parsed if stamp and start_utc <= stamp < end_utc]
        previous_rows = [row for row, stamp in parsed if stamp and previous_start_utc <= stamp < previous_end_utc]

        current_metrics = self._metrics(current_rows)
        previous_metrics = self._metrics(previous_rows)
        previous_task_count = previous_metrics["tasks_total"]
        delta_pct = None
        if previous_rows:
            delta_pct = round((current_metrics["tasks_total"] - previous_task_count) * 100 / previous_task_count, 1) if previous_task_count else (100.0 if current_metrics["tasks_total"] else 0.0)
        duration_delta = None
        if previous_metrics["avg_duration_ms"] is not None and current_metrics["avg_duration_ms"] is not None:
            duration_delta = current_metrics["avg_duration_ms"] - previous_metrics["avg_duration_ms"]

        bucket_values = [0] * bucket_count
        for row in current_rows:
            stamp = _timestamp(row.get("ts"))
            if not stamp:
                continue
            local_stamp = stamp.astimezone(zone)
            index = int((local_stamp - start).total_seconds() // bucket_span.total_seconds())
            if 0 <= index < bucket_count:
                bucket_values[index] += 1
        buckets = [{"label": labels[i], "value": bucket_values[i]} for i in range(bucket_count)]

        tools, tool_ok, tool_errors = current_metrics.pop("_tools")
        top_tools = []
        for name, calls in tools.most_common(8):
            good = tool_ok[name]
            top_tools.append({
                "name": name, "calls": calls, "ok": good, "errors": tool_errors[name],
                "success_pct": round(good * 100 / calls, 1) if calls else 0.0,
            })
        recent = sorted(current_rows, key=lambda row: _timestamp(row.get("ts")) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)[:20]
        for row in recent:
            row.pop("tools", None)
        current_metrics["tasks_delta_pct"] = delta_pct
        current_metrics["avg_duration_delta_ms"] = duration_delta
        current_metrics.pop("_tools", None)
        return {
            "range": range_name,
            "has_data": bool(current_rows),
            "cache_hit_rate": current_metrics["cache_hit_rate"],
            "kpi": current_metrics,
            "activity_buckets": buckets,
            "peak": max(bucket_values, default=0),
            "top_tools": top_tools,
            "recent_runs": recent,
        }


def classify_error(text: Any = "", exception_name: str = "") -> tuple[str, str]:
    sample = (str(exception_name) + " " + str(text or "")).lower()
    if "timeout" in sample or "timed out" in sample:
        return "timeout", "Timeout"
    if "bidi" in sample:
        return "error", "Błąd BiDi"
    if "cdp" in sample or "devtools" in sample:
        return "error", "Błąd CDP"
    if "api" in sample or "provider" in sample or "http" in sample:
        return "error", "Błąd API"
    return "error", "Błąd agenta"
