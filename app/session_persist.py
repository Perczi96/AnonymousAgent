from __future__ import annotations

import json
import os
import time
import copy
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from nanomuse.schema import Message


def sessions_dir(root: Path) -> Path:
    d = root / "data" / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def session_path(root: Path, session_id: str) -> Path:
    safe = "".join(c for c in session_id if c.isalnum() or c in ("-", "_")) or "session"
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


def _dump_message(msg: Message) -> dict[str, Any]:
    try:
        return msg.model_dump(mode="json")
    except Exception:
        try:
            return json.loads(msg.model_dump_json())
        except Exception:
            return {"role": getattr(msg, "role", "assistant"), "content": getattr(msg, "content", None)}


def _load_message(data: dict[str, Any]) -> Optional[Message]:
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
    content = json.dumps(data, ensure_ascii=False, indent=2)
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
        existing_updated = None
        if not touch and path.exists():
            try:
                existing_updated = (load_session_data(root, sess.session_id) or {}).get("updated_at")
            except Exception:
                existing_updated = None
        if touch:
            updated_at = now
        else:
            updated_at = getattr(sess, "updated_at", None) or existing_updated or created
        try:
            setattr(sess, "updated_at", updated_at)
        except Exception:
            pass
        messages = []
        for m in getattr(sess, "messages", []) or []:
            if isinstance(m, Message):
                messages.append(_dump_message(m))
            elif isinstance(m, dict):
                messages.append(m)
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
            "plan_first": bool(getattr(sess, "plan_first", False)),
            "exact_mode": bool(getattr(sess, "exact_mode", False)),
            "pending_plan": getattr(sess, "pending_plan", None),
            "attachments": getattr(sess, "attachments", []) or [],
            "branch_meta": getattr(sess, "branch_meta", None),
            "workspace_dir_name": getattr(sess, "workspace_dir_name", None) or getattr(getattr(sess, "workspace", None), "name", None) or str(sess.session_id),
            "interrupted": bool(getattr(sess, "interrupted", False)),
            "last_usage": getattr(sess, "last_usage", {}) or {},
            "last_compression_summary": getattr(sess, "last_compression_summary", {}) or {},
            "subagent_cards": getattr(sess, "subagent_cards", []) or [],
            "last_prompt_estimate": int(getattr(sess,"last_prompt_estimate",0) or 0),
            "messages": messages,
            "archived_messages": [(_dump_message(m) if isinstance(m, Message) else m) for m in (getattr(sess, "archived_messages", []) or [])],
        }
        _robust_write_json(path, data)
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
        return json.loads(path.read_text(encoding="utf-8"))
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


def list_sessions(root: Path) -> list[dict[str, Any]]:
    items = []
    for p in sessions_dir(root).glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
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
            items.append({
                "id": data.get("id") or p.stem,
                "title": preview or "Nowa sesja",
                "access_mode": data.get("access_mode", "workspace"),
                "created_at": data.get("created_at"),
                "updated_at": data.get("updated_at"),
                "workspace_dir_name": data.get("workspace_dir_name") or str(data.get("id") or p.stem),
                "message_count": len(msgs),
            })
        except Exception:
            continue
    items.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
    return items


def delete_session(root: Path, session_id: str) -> bool:
    path = session_path(root, session_id)
    try:
        if path.exists():
            path.unlink()
            return True
    except Exception:
        pass
    return False


def search_sessions(root: Path, query: str, limit: int = 50) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    if not q:
        return list_sessions(root)
    results = []
    for p in sessions_dir(root).glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = data.get("id") or p.stem
        title = data.get("title") or ""
        msgs = data.get("messages") or []
        hay_parts = [title]
        snippet = ""
        matched = False
        # check title
        if q in title.lower():
            matched = True
            snippet = title
        # check messages
        for m in msgs:
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if hasattr(role, "value"):
                role = role.value
            if role not in ("user", "assistant"):
                continue
            content = m.get("content") or ""
            if not isinstance(content, str):
                continue
            low = content.lower()
            if q in low:
                matched = True
                if not snippet:
                    idx = low.find(q)
                    start = max(0, idx - 30)
                    end = min(len(content), idx + len(q) + 50)
                    snippet = content[start:end].replace("\n", " ")
                    if start > 0:
                        snippet = "…" + snippet
                    if end < len(content):
                        snippet = snippet + "…"
                # keep scanning? no need
        if matched:
            results.append({
                "id": sid,
                "title": title or sid,
                "access_mode": data.get("access_mode", "workspace"),
                "created_at": data.get("created_at"),
                "updated_at": data.get("updated_at"),
                "message_count": len(msgs),
                "snippet": snippet,
            })
    results.sort(key=lambda x: float(x.get("updated_at") or x.get("created_at") or 0), reverse=True)
    return results[: max(1, min(limit, 200))]
