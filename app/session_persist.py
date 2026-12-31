from __future__ import annotations

import json
import os
import time
import copy
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from app.core.schema import Message
from app.unicode_safety import sanitize_text, sanitize_text_tree


def sessions_dir(root: Path) -> Path:
    d = root / "data" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def session_path(root: Path, session_id: str) -> Path:
    from app.platform_utils import sanitize_windows_segment
    safe = "".join(c for c in session_id if c.isalnum() or c in ("-", "_")) or "session"
    safe = sanitize_windows_segment(safe, fallback="session")
    return sessions_dir(root) / f"{safe}.json"


_WORKSPACE_LEGACY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")
_WORKSPACE_TIMESTAMP_NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}(?:_\d+)?$")


def resolve_workspace_path(
    root: Path,
    session_id: str,
    workspace_dir_name: str | None = None,
    *,
    create: bool = False,
    allocate: bool = False,
    created_at: float | None = None,
) -> Path:
    """Resolve/allocate a session workspace beneath workspace/sessions, with traversal and symlink checks.

    Existing metadata without workspace_dir_name deliberately falls back to the historical session_id folder.
    New workspaces are atomically allocated using local YYYY-MM-DD_HH-MM-SS names with collision suffixes.
    """
    sid = str(session_id or "")
    if not _WORKSPACE_LEGACY_NAME_RE.fullmatch(sid):
        raise ValueError("Nieprawidłowy identyfikator sesji dla workspace.")
    root_resolved = Path(root).resolve()
    workspace_link = root_resolved / "workspace"
    if workspace_link.is_symlink():
        raise ValueError("Katalog workspace nie może być dowiązaniem symbolicznym.")
    workspace_root = workspace_link.resolve()
    if workspace_root != workspace_link or workspace_root.parent != root_resolved:
        raise ValueError("Katalog workspace wskazuje poza katalog aplikacji.")
    sessions_link = workspace_root / "sessions"
    if sessions_link.is_symlink():
        raise ValueError("Katalog workspace/sessions nie może być dowiązaniem symbolicznym.")
    base = sessions_link.resolve()
    if base != sessions_link or base.parent != workspace_root:
        raise ValueError("Katalog sesji wskazuje poza workspace.")
    base.mkdir(parents=True, exist_ok=True)

    if allocate:
        stamp = datetime.fromtimestamp(float(created_at or time.time())).astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        for suffix in range(1, 100000):
            name = stamp if suffix == 1 else f"{stamp}_{suffix}"
            candidate = base / name
            resolved = candidate.resolve(strict=False)
            if resolved.parent != base:
                raise ValueError("Nieprawidłowa ścieżka workspace.")
            try:
                candidate.mkdir(parents=False, exist_ok=False)
            except FileExistsError:
                continue
            if candidate.resolve().parent != base:
                try: candidate.rmdir()
                except OSError: pass
                raise ValueError("Workspace wskazuje poza katalogiem sesji.")
            return candidate
        raise FileExistsError("Nie udało się przydzielić unikalnego katalogu workspace.")

    name = sid if workspace_dir_name is None else str(workspace_dir_name)
    if not (_WORKSPACE_LEGACY_NAME_RE.fullmatch(name) or _WORKSPACE_TIMESTAMP_NAME_RE.fullmatch(name)):
        raise ValueError("Nieprawidłowa nazwa katalogu workspace.")
    raw_candidate = base / name
    if raw_candidate.is_symlink():
        raise ValueError("Katalog workspace nie może być dowiązaniem symbolicznym.")
    candidate = raw_candidate.resolve(strict=False)
    if candidate != raw_candidate or candidate.parent != base:
        raise ValueError("Workspace musi pozostać bezpośrednio w workspace/sessions.")
    if create:
        candidate.mkdir(parents=True, exist_ok=True)
        candidate = candidate.resolve()
        if candidate.parent != base or not candidate.is_dir():
            raise ValueError("Workspace wskazuje poza katalogiem sesji.")
    return candidate


_RAW_COOKIE_SESSION_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:cookie|set-cookie)[\"']?\s*[:=]\s*\S"
    r"|\b(?:sessionid|phpsessid|jsessionid|connect\.sid|csrftoken|xsrf[-_]?token)[\"']?\s*[:=]\s*\S"
    r"|\bsession[_-]?id\s*=\s*\S"
    r")"
)


def _has_raw_cookie_or_session_pattern(content: Any) -> bool:
    if not isinstance(content, str) or not content:
        return False
    return bool(_RAW_COOKIE_SESSION_RE.search(content))


def _redact_dict_message(m: dict[str, Any], sensitive_ids: set[str] | None = None) -> dict[str, Any]:
    meta_dict = m.get("meta") if isinstance(m.get("meta"), dict) else None
    tcid = str(m.get("tool_call_id") or "")
    content = m.get("content")
    is_sensitive = bool(
        m.get("sensitive")
        or (meta_dict and meta_dict.get("sensitive"))
        or (sensitive_ids and tcid and tcid in sensitive_ids)
        or _has_raw_cookie_or_session_pattern(content)
    )
    if not is_sensitive:
        return m
    from app.redaction import redact_sensitive_session_output
    out = dict(m)
    if out.get("content") is not None:
        out["content"] = redact_sensitive_session_output(out.get("content"), for_ui=False)
    out["sensitive"] = True
    meta_copy = dict(meta_dict) if meta_dict is not None else {}
    meta_copy["sensitive"] = True
    out["meta"] = meta_copy
    return out


def _dump_message(msg: Message, sensitive_ids: set[str] | None = None) -> dict[str, Any]:
    sanitize_text_tree(msg)
    try:
        dumped = sanitize_text_tree(msg.model_dump(mode="json"))
    except Exception:
        try:
            dumped = sanitize_text_tree(json.loads(msg.model_dump_json()))
        except Exception:
            dumped = sanitize_text_tree({"role": getattr(msg, "role", "assistant"), "content": getattr(msg, "content", None)})
    if isinstance(dumped, dict):
        tcid = str(getattr(msg, "tool_call_id", "") or dumped.get("tool_call_id") or "")
        is_sensitive = bool(
            getattr(msg, "_nemo_sensitive_session_data", False)
            or (isinstance(dumped.get("meta"), dict) and dumped["meta"].get("sensitive"))
            or (sensitive_ids and tcid and tcid in sensitive_ids)
            or _has_raw_cookie_or_session_pattern(dumped.get("content"))
        )
        if is_sensitive:
            from app.redaction import redact_sensitive_session_output
            if dumped.get("content") is not None:
                dumped["content"] = redact_sensitive_session_output(dumped.get("content"), for_ui=False)
            dumped["sensitive"] = True
            meta = dict(dumped.get("meta") or {}) if isinstance(dumped.get("meta"), dict) else {}
            meta["sensitive"] = True
            dumped["meta"] = meta
    return dumped


def _load_message(data: dict[str, Any]) -> Optional[Message]:
    data = sanitize_text_tree(data)
    try:
        return Message.model_validate(data)
    except Exception:
        try:
            # fallback minimal
            role = data.get("role")
            if hasattr(role, "value"):
                role = role.value
            return Message(role=role, content=data.get("content"))
        except Exception:
            return None


def _robust_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(sanitize_text_tree(data), ensure_ascii=False, separators=(",", ":"))
    last_err = None
    for attempt in range(4):
        try:
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(str(tmp), str(path))
            return
        except Exception as e:
            last_err = e
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
        try:
            path.write_text(content, encoding="utf-8")
            return
        except Exception as e:
            last_err = e
        time.sleep(0.1 * (attempt + 1))
    raise last_err  # type: ignore[misc]


def save_session(root: Path, sess: Any, touch: bool = True) -> None:
    try:
        path = session_path(root, sess.session_id)
        now = time.time()
        created = getattr(sess, "created_at", None) or now
        if touch:
            updated_at = now
        else:
            # NemoSession always carries updated_at after construction/load.
            # Re-reading and parsing the entire session JSON here used to happen
            # on every tool-result save, even when the in-memory timestamp was set.
            # Only legacy/custom session-like objects without it need a disk fallback.
            updated_at = getattr(sess, "updated_at", None)
            if updated_at is None and path.exists():
                try:
                    updated_at = (load_session_data(root, sess.session_id) or {}).get("updated_at")
                except Exception:
                    updated_at = None
            updated_at = updated_at or created
        try:
            setattr(sess, "updated_at", updated_at)
        except Exception:
            pass
        raw_sensitive_ids = getattr(sess, "_sensitive_tool_call_ids", None) or ()
        sensitive_ids = {str(x) for x in raw_sensitive_ids if x}
        messages = []
        for m in getattr(sess, "messages", []) or []:
            if isinstance(m, Message):
                messages.append(_dump_message(m, sensitive_ids=sensitive_ids))
            elif isinstance(m, dict):
                messages.append(_redact_dict_message(m, sensitive_ids=sensitive_ids))
        title = getattr(sess, "title", "") or ""
        if not title:
            # derive from first user message
            for m in getattr(sess, "messages", []) or []:
                role = getattr(m, "role", None)
                r = role.value if hasattr(role, "value") else role
                if r == "user":
                    txt = (getattr(m, "content", "") or "").strip().replace("\n", " ")
                    if txt:
                        title = txt[:60]
                    break
        llm_cfg = getattr(sess, "llm_config", None)
        if not isinstance(llm_cfg, dict):
            try:
                llm_cfg = copy.deepcopy((getattr(sess, "app_settings", {}) or {}).get("llm") or {})
            except Exception:
                llm_cfg = {}
        data = {
            "id": sess.session_id,
            "title": title,
            "access_mode": getattr(sess, "access_mode", "workspace"),
            "lang": getattr(sess, "lang", "pl"),
            "thinking_level": getattr(sess, "thinking_level", "off"),
            "llm": llm_cfg,
            "created_at": created,
            "updated_at": updated_at,
            "user_msg_count": getattr(sess, "user_msg_count", 0),
            "custom_prompt": getattr(sess, "custom_prompt", ""),
            "reinject_every": getattr(sess, "reinject_every", 5),
            "plan": getattr(sess, "plan", []) or [],
            "plan_history": copy.deepcopy(getattr(sess, "plan_history", []) or [])[-20:],
            "research_state": copy.deepcopy(getattr(sess, "research_state", {}) or {}),
            "plan_first": bool(getattr(sess, "plan_first", False)),
            "exact_mode": bool(getattr(sess, "exact_mode", False)),
            "pending_plan": getattr(sess, "pending_plan", None),
            "attachments": getattr(sess, "attachments", []) or [],
            "branch_meta": getattr(sess, "branch_meta", None),
            "active_skills": [copy.deepcopy(x) for x in (getattr(sess, "active_skills", []) or []) if isinstance(x, dict)],
            "workspace_dir_name": getattr(sess, "workspace_dir_name", None) or getattr(getattr(sess, "workspace", None), "name", None) or str(sess.session_id),
            "interrupted": bool(getattr(sess, "interrupted", False)),
            "last_usage": getattr(sess, "last_usage", {}) or {},
            "last_compression_summary": getattr(sess, "last_compression_summary", {}) or {},
            "subagent_cards": getattr(sess, "subagent_cards", []) or [],
            "last_prompt_estimate": int(getattr(sess,"last_prompt_estimate",0) or 0),
            "messages": messages,
            "archived_messages": [
                _dump_message(m, sensitive_ids=sensitive_ids)
                if isinstance(m, Message)
                else (_redact_dict_message(m, sensitive_ids=sensitive_ids) if isinstance(m, dict) else m)
                for m in (getattr(sess, "archived_messages", []) or [])
            ],
        }
        clean_data = sanitize_text_tree(data)
        _robust_write_json(path, clean_data)
        _update_index_entry(root, path, clean_data)
    except Exception as e:
        try:
            log_path = root / "data" / "app.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"save_session failed {getattr(sess,'session_id','?')}: {e}\n")
        except Exception:
            pass
        raise


def load_session_data(root: Path, session_id: str) -> Optional[dict[str, Any]]:
    path = session_path(root, session_id)
    if not path.exists():
        return None
    try:
        data = sanitize_text_tree(json.loads(path.read_text(encoding="utf-8")))
        if isinstance(data, dict):
            # Ignore obsolete preset metadata in memory only; never rewrite legacy files on load.
            data.pop("active_preset_id", None)
            data.pop("active_preset_instruction", None)
            data.pop("active_preset", None)
            data.pop("preset_id", None)
            from app.research_state import normalize_research_state
            data.setdefault("research_state", normalize_research_state(None))
            data.setdefault("plan_history", [])
        return data
    except Exception:
        return None


def load_session_messages(root: Path, session_id: str) -> list[Message]:
    data = load_session_data(root, session_id)
    if not data:
        return []
    out: list[Message] = []
    for item in data.get("messages") or []:
        if isinstance(item, dict):
            msg = _load_message(item)
            if msg is not None:
                out.append(msg)
    return out


def load_session_archived_messages(root: Path, session_id: str) -> list[Message]:
    data = load_session_data(root, session_id)
    if not data:
        return []
    out: list[Message] = []
    for item in data.get("archived_messages") or []:
        if isinstance(item, dict):
            msg = _load_message(item)
            if msg is not None:
                out.append(msg)
    return out


_INDEX_LOCK = __import__("threading").RLock()
_INDEX_CACHE: dict[str, tuple[tuple[int, int] | None, dict[str, dict[str, Any]]]] = {}


def _index_path(root: Path) -> Path:
    return sessions_dir(root).parent / "sessions_index.json"


def _stat_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _extract_meta(p: Path, data: dict[str, Any]) -> dict[str, Any]:
    msgs = data.get("messages") or []
    preview = data.get("title") or ""
    if not preview:
        for m in (msgs or []):
            if isinstance(m, dict):
                role = m.get("role")
                if hasattr(role, "value"):
                    role = role.value
                if role == "user":
                    txt = (m.get("content") or "").strip().replace("\n", " ")
                    if txt:
                        preview = txt[:60]
                        break
    return {
        "id": data.get("id") or p.stem,
        "title": preview or "Nowa sesja",
        "access_mode": data.get("access_mode", "workspace"),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "workspace_dir_name": data.get("workspace_dir_name") or str(data.get("id") or p.stem),
        "message_count": len(msgs),
    }


def _load_index(root: Path) -> dict[str, dict[str, Any]]:
    from app.storage_safety import safe_load_json

    idx_path = _index_path(root)
    cache_key = str(idx_path)
    sig = _stat_sig(idx_path)
    with _INDEX_LOCK:
        cached = _INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig and sig is not None:
            return dict(cached[1])
        entries: dict[str, dict[str, Any]] = {}
        if sig is not None:
            try:
                raw = safe_load_json(idx_path, dict, validator=lambda d: isinstance(d, dict))
                if isinstance(raw, dict):
                    entries = {
                        str(k): v
                        for k, v in raw.items()
                        if isinstance(v, dict) and isinstance(v.get("meta"), dict)
                    }
            except Exception:
                entries = {}
            sig = _stat_sig(idx_path)
        _INDEX_CACHE[cache_key] = (sig, dict(entries))
        return entries


def _write_index(root: Path, entries: dict[str, dict[str, Any]]) -> None:
    from app.storage_safety import atomic_write_json

    idx_path = _index_path(root)
    cache_key = str(idx_path)
    with _INDEX_LOCK:
        try:
            atomic_write_json(
                idx_path,
                entries,
                mode=0o600,
                keep_backup=True,
                fsync_dir=True,
                validator=lambda d: isinstance(d, dict),
                indent=None,
                separators=(",", ":"),
            )
            _INDEX_CACHE[cache_key] = (_stat_sig(idx_path), dict(entries))
        except Exception:
            pass


def _update_index_entry(root: Path, path: Path, data: dict[str, Any]) -> None:
    sig = _stat_sig(path)
    if sig is None:
        return
    with _INDEX_LOCK:
        entries = _load_index(root)
        entries[path.name] = {"mtime_ns": sig[0], "size": sig[1], "meta": _extract_meta(path, data)}
        _write_index(root, entries)


def _remove_index_entry(root: Path, path: Path) -> None:
    with _INDEX_LOCK:
        entries = _load_index(root)
        if path.name in entries:
            entries.pop(path.name, None)
            _write_index(root, entries)


def list_sessions(root: Path) -> list[dict[str, Any]]:
    sdir = sessions_dir(root)
    with _INDEX_LOCK:
        entries = _load_index(root)
        dirty = False
        seen_files: set[str] = set()
        items = []
        for p in sdir.glob("*.json"):
            seen_files.add(p.name)
            sig = _stat_sig(p)
            if sig is None:
                continue
            cached = entries.get(p.name)
            if cached and cached.get("mtime_ns") == sig[0] and cached.get("size") == sig[1] and isinstance(cached.get("meta"), dict):
                items.append(dict(cached["meta"]))
                continue
            try:
                data = sanitize_text_tree(json.loads(p.read_text(encoding="utf-8")))
                meta = _extract_meta(p, data)
                entries[p.name] = {"mtime_ns": sig[0], "size": sig[1], "meta": meta}
                dirty = True
                items.append(dict(meta))
            except Exception:
                continue
        stale = [name for name in list(entries.keys()) if name not in seen_files]
        if stale:
            for name in stale:
                entries.pop(name, None)
            dirty = True
        if dirty:
            _write_index(root, entries)
    items.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
    return items


def delete_session(root: Path, session_id: str) -> bool:
    path = session_path(root, session_id)
    try:
        if path.exists():
            path.unlink()
            _remove_index_entry(root, path)
            return True
    except Exception:
        pass
    return False


def search_sessions(root: Path, query: str, limit: int = 50) -> list[dict[str, Any]]:
    raw_query = sanitize_text(query or "").strip()
    normalized_query = unicodedata.normalize("NFKC", raw_query).casefold()
    terms = re.findall(r"\w+", normalized_query, flags=re.UNICODE)
    if not terms:
        return list_sessions(root)

    cap = max(1, min(int(limit or 50), 200))
    candidates: list[tuple[float, Path]] = []
    for p in sessions_dir(root).glob("*.json"):
        try:
            candidates.append((p.stat().st_mtime, p))
        except OSError:
            continue
    candidates.sort(key=lambda x: x[0], reverse=True)

    results = []
    for _mtime, p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                continue
        except Exception:
            continue

        raw_id = data.get("id") or p.stem
        sid = sanitize_text(raw_id) if isinstance(raw_id, str) else str(raw_id)
        raw_title = data.get("title") or ""
        title = sanitize_text(raw_title) if isinstance(raw_title, str) else ""
        normalized_title = unicodedata.normalize("NFKC", title).casefold()
        messages = data.get("messages") or []
        if not isinstance(messages, list):
            messages = []

        searchable_parts = [normalized_title]
        message_texts: list[tuple[str, str]] = []
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get("sensitive") or (isinstance(message.get("meta"), dict) and message["meta"].get("sensitive")):
                continue
            role = message.get("role")
            if hasattr(role, "value"):
                role = role.value
            if role not in ("user", "assistant"):
                continue
            raw_content = message.get("content")
            if not isinstance(raw_content, str) or not raw_content:
                continue
            content = sanitize_text(raw_content)
            normalized_content = unicodedata.normalize("NFKC", content).casefold()
            searchable_parts.append(normalized_content)
            message_texts.append((content, normalized_content))

        # All entered words must occur somewhere in the same session; they may
        # be distributed between its title and different user/assistant messages.
        searchable_text = "\n".join(searchable_parts)
        if not all(term in searchable_text for term in terms):
            continue

        snippet = title if all(term in normalized_title for term in terms) else ""
        if not snippet:
            for content, normalized_content in message_texts:
                matched_term = next((term for term in terms if term in normalized_content), None)
                if matched_term is None:
                    continue
                index = content.casefold().find(matched_term)
                if index < 0:
                    index = 0
                start = max(0, index - 30)
                end = min(len(content), index + len(matched_term) + 50)
                snippet = content[start:end].replace("\n", " ")
                if start > 0:
                    snippet = "…" + snippet
                if end < len(content):
                    snippet += "…"
                break

        results.append({
            "id": sid,
            "title": title or sid,
            "access_mode": data.get("access_mode", "workspace"),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
            "message_count": len(messages),
            "snippet": snippet,
        })
        if len(results) >= cap:
            break

    def _sort_timestamp(item: dict[str, Any]) -> float:
        try:
            return float(item.get("updated_at") or item.get("created_at") or 0)
        except (TypeError, ValueError):
            return 0.0

    results.sort(key=_sort_timestamp, reverse=True)
    return results[:cap]
