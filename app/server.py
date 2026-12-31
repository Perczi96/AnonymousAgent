# Simple web server and API for Anonymous Agent
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
import hashlib
import hmac
import secrets
import socket
import uuid
import re
import copy
import shutil
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, Dict

from fastapi import FastAPI, File, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, Response, FileResponse

from app.settings_store import AppSettings, new_session_id
from app.unrestricted import apply_unrestricted_mode
from app import session_persist
from app import provider_models
from app.analytics import AnalyticsStore, classify_error
from app.learning import LearningStore, extract_sessions, redact_text, validate_model_proposals, parse_reflection_json


apply_unrestricted_mode()

ROOT = Path(__file__).resolve().parents[1]
settings_store = AppSettings(ROOT / "data" / "app_settings.json")
analytics_store = AnalyticsStore(ROOT / "data" / "analytics.jsonl")
learning_store = LearningStore(ROOT / "data" / "learned_rules.json")
LEARNING_ANALYZE_LOCK = asyncio.Lock()


def _record_run_analytics(sess: Any, session_id: str, message_start: int, started: float,
                          telemetry: dict[str, Any] | None = None, cancel_event: Any = None,
                          had_error: bool = False, exception_name: str = "", default_steps: int = 0) -> None:
    """Collect only safe counters/labels; never persist prompts, tool args, outputs or headers."""
    telemetry = telemetry if isinstance(telemetry, dict) else {}
    messages = list(getattr(sess, "messages", []) or [])
    added = messages[max(0, int(message_start or 0)):]
    turns = []
    tool_counts: dict[str, dict[str, int]] = {}
    assistant_chars = 0
    for message in added:
        role = getattr(message, "role", None)
        role = role.value if hasattr(role, "value") else str(role or "")
        if role != "assistant":
            continue
        meta = getattr(message, "meta", None)
        meta = meta if isinstance(meta, dict) else {}
        response = meta.get("nemo_response") if isinstance(meta.get("nemo_response"), dict) else {}
        if response:
            turns.append(response)
        assistant_chars += len(str(getattr(message, "content", "") or ""))
        trace = meta.get("ui_trace")
        if isinstance(trace, list):
            for item in trace:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                if not name:
                    continue
                counts = tool_counts.setdefault(name, {"calls": 0, "ok": 0, "errors": 0})
                counts["calls"] += 1
                succeeded = item.get("ok") is True or item.get("status") == "success"
                if succeeded:
                    counts["ok"] += 1
                else:
                    counts["errors"] += 1

    steps = len(turns) or max(0, int(default_steps or 0))
    real_prompt = real_cached = real_completion = real_total = usage_steps = 0
    for turn in turns:
        usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
        prompt = max(0, int(usage.get("prompt_tokens") or 0))
        details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
        cached = max(0, int(usage.get("cached_tokens") or details.get("cached_tokens") or usage.get("prompt_cache_hit_tokens") or usage.get("cache_read_input_tokens") or 0))
        if prompt > 0:
            cached = min(cached, prompt)
        completion = max(0, int(usage.get("completion_tokens") or 0))
        total = max(0, int(usage.get("total_tokens") or (prompt + completion)))
        if prompt or completion or total:
            usage_steps += 1
            real_prompt += prompt
            real_cached += cached
            real_completion += completion
            real_total += total
    missing_usage = max(0, len(turns) - usage_steps)
    tokens_estimated = bool(missing_usage or (not turns and default_steps))
    if tokens_estimated:
        prompt_estimate = max(0, int(getattr(sess, "last_prompt_estimate", 0) or 0))
        prompt_tokens = real_prompt + prompt_estimate * max(1, missing_usage or (1 if default_steps else 0))
        completion_tokens = real_completion + max(0, round(assistant_chars / 4))
        total_tokens = real_total + (prompt_estimate * max(1, missing_usage or (1 if default_steps else 0))) + max(0, round(assistant_chars / 4))
    else:
        prompt_tokens, completion_tokens, total_tokens = real_prompt, real_completion, real_total

    last_state = str(telemetry.get("last_state") or "")
    error_text = str(telemetry.get("error_text") or "")
    if last_state == "tool_budget_exhausted" or telemetry.get("budget_exceeded"):
        status, category = "budget_exceeded", "Limit narzędzi"
    elif "timeout" in (error_text + " " + exception_name).lower() or "timed out" in error_text.lower():
        status, category = "timeout", "Timeout"
    elif had_error or telemetry.get("error"):
        status, category = classify_error(error_text, exception_name)
    elif (cancel_event is not None and cancel_event.is_set()) or telemetry.get("stopped") or last_state == "stopped" or bool(getattr(sess, "interrupted", False)):
        status, category = "stopped", ""
    else:
        status, category = "ok", ""

    llm_cfg = getattr(sess, "llm_config", None) or {}
    model = ""
    for turn in reversed(turns):
        if turn.get("model"):
            model = str(turn.get("model"))
            break
    if not model:
        model = str(llm_cfg.get("model") or "")
    provider_history = getattr(sess, "_analytics_provider_history", None)
    provider = str(provider_history[-1]) if isinstance(provider_history, list) and provider_history else str(llm_cfg.get("provider") or "")
    analytics_store.record({
        "ts": None,
        "session_id": session_id,
        "title": getattr(sess, "title", "") or "Uruchomienie",
        "model": model,
        "provider": provider,
        "status": status,
        "error_category": category,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "steps": steps,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": real_cached,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "tokens_estimated": tokens_estimated,
        "tools": tool_counts,
    })

SESSIONS: Dict[str, Any] = OrderedDict()
SESSION_CACHE_MAX = max(1, min(32, int(os.environ.get("NEMO_SESSION_CACHE_MAX", "6") or 6)))
ACTIVE_CHATS: Dict[str, dict[str, Any]] = {}
INTERRUPTED_SESSIONS: Dict[str, bool] = {}
LAN_PIN_TRIES: Dict[str, dict[str, float | int]] = {}
CHAT_LOCKS: Dict[str, asyncio.Lock] = {}
SESSION_LOCK = threading.Lock()
MAX_UPLOAD_FILES = 10
MAX_UPLOAD_BATCH_BYTES = 50 * 1024 * 1024
LAN_PIN_MAX_ATTEMPTS = 5
LAN_PIN_BLOCK_SECONDS = 60
LAN_PIN_PBKDF2_ITERATIONS = 310000

RUNTIME_FILE = ROOT / "data" / "runtime.json"
UVICORN_SERVER: Any = None  # set by main.py so shutdown/restart can stop Uvicorn gracefully
RESTART_EXIT_CODE: int | None = None


def set_uvicorn_server(server: Any) -> None:
    global UVICORN_SERVER
    UVICORN_SERVER = server


def _runtime_local_app_port() -> int | None:
    """Return the local HTTP UI port, not the separate LAN HTTPS listener port."""
    try:
        if not RUNTIME_FILE.exists():
            return None
        data = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
        local_url = str(data.get("url") or "")
        parsed = urlsplit(local_url)
        if parsed.hostname in ("127.0.0.1", "localhost", "::1") and parsed.port:
            return int(parsed.port)
        if data.get("local_port"):
            return int(data["local_port"])
        return int(data["port"]) if data.get("port") else None
    except Exception:
        return None


def _mark_sessions_interrupted(session_ids: list[str] | set[str]) -> None:
    """Set interrupted=True in memory and on disk for sessions with crashed runs."""
    if os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") == "1":
        return
    for raw_sid in session_ids:
        sid = str(raw_sid or "").strip()
        if not sid:
            continue
        INTERRUPTED_SESSIONS[sid] = True
        with SESSION_LOCK:
            sess = SESSIONS.get(sid)
            if sess is not None:
                try:
                    sess.interrupted = True
                except Exception:
                    pass
        try:
            path = session_persist.session_path(ROOT, sid)
            if path.is_file():
                data = session_persist.load_session_data(ROOT, sid)
                if isinstance(data, dict) and not data.get("interrupted"):
                    data["interrupted"] = True
                    session_persist._robust_write_json(path, data)
                    try:
                        session_persist._update_index_entry(ROOT, path, data)
                    except Exception:
                        pass
        except Exception:
            pass


def _startup_run_ledger_maintenance(*, is_restore_in_progress: bool = False) -> None:
    """Initialize run ledger, recover crashed runs, mark sessions interrupted, and prune retention."""
    if os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") == "1" or is_restore_in_progress:
        return
    from app.run_ledger import RunLedgerStore, _safe_log_app
    from app.storage_safety import record_run_ledger_health

    try:
        store = RunLedgerStore(ROOT)
        store.initialize(auto_quarantine=True)
        with SESSION_LOCK:
            active_run_ids = {
                str(entry.get("run_id") or "")
                for entry in ACTIVE_CHATS.values()
                if isinstance(entry, dict) and entry.get("run_id")
            }
        recovered = store.recover_crashed_runs(active_run_ids=active_run_ids)
        if recovered:
            _mark_sessions_interrupted({str(r.get("session_id") or "") for r in recovered})
        pruned = store.prune()
        if pruned.get("total_deleted", 0) > 0:
            _safe_log_app(
                ROOT,
                "startup prune "
                f"old_completed={pruned['deleted_old_completed']} "
                f"excess_unknown={pruned['deleted_excess_unknown']} "
                f"excess_runs={pruned['deleted_excess_runs']}",
            )
    except Exception as exc:
        record_run_ledger_health("corrupt", reason="startup_failed", warning=True)
        _safe_log_app(ROOT, f"startup maintenance failed: {type(exc).__name__}")


async def _graceful_cleanup() -> None:
    """Przed zamknięciem: anuluj aktywne czaty (zamyka to też podprocesy MCP
    przez async-with w mcp_manager), zapisz sesje, zamknij WebSocket-y CDP
    (NIE zamykamy przeglądarki użytkownika)."""
    skip_session_shutdown_save = os.environ.get("NEMO_SKIP_SESSION_SHUTDOWN_SAVE") == "1"
    previous_read_only_guard = os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY")
    try:
        if skip_session_shutdown_save:
            # Set before cancelling chats: their finally blocks also call session.save().
            os.environ["NEMO_SHUTTING_DOWN_READ_ONLY"] = "1"
        with SESSION_LOCK:
            chats = list(ACTIVE_CHATS.values())
            sessions = list(SESSIONS.values())
        for c in chats:
            cancel = c.get("cancel")
            if isinstance(cancel, asyncio.Event):
                try:
                    cancel.set()
                except Exception:
                    pass
            task = c.get("task")
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
        for c in chats:
            task = c.get("task")
            if isinstance(task, asyncio.Task):
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                except Exception:
                    pass
        if not skip_session_shutdown_save and os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") != "1":
            try:
                from app.run_ledger import RunLedgerStore
                _shutdown_ledger = RunLedgerStore(ROOT)
                for c in chats:
                    rid = str(c.get("run_id") or "").strip() if isinstance(c, dict) else ""
                    if rid:
                        try:
                            _shutdown_ledger.finish_run(rid, "interrupted")
                        except Exception:
                            pass
            except Exception:
                pass
        skip_settings_shutdown_save = os.environ.get("NEMO_SKIP_SETTINGS_SHUTDOWN_SAVE") == "1"
        # Maintenance restart may need to keep forensic/user sessions strictly read-only.
        # The flag also blocks saves from active chat finally blocks during cancellation.
        for sess in sessions:
            try:
                if hasattr(sess, "approvals"):
                    await sess.approvals.deny_all("shutdown")
            except Exception:
                pass
            if not skip_session_shutdown_save:
                try:
                    sess.save(touch=True)
                except Exception:
                    pass
        try:
            from app.tools.browser_cdp import get_browser_cdp_manager
            await get_browser_cdp_manager().close()
        except Exception:
            pass
        try:
            from app.tools.browser_engine import shutdown_browser_bidi
            await shutdown_browser_bidi()
        except Exception:
            pass
        try:
            from app.tools.virtual_desktop import get_virtual_desktop
            await asyncio.to_thread(get_virtual_desktop().stop)
        except Exception:
            pass
        try:
            from app.tools.background_process import stop_all
            await asyncio.to_thread(stop_all)
        except Exception:
            pass
        if not skip_settings_shutdown_save:
            try:
                settings_store.save()
            except Exception:
                pass
    except Exception:
        pass
    finally:
        if skip_session_shutdown_save:
            if previous_read_only_guard is None:
                os.environ.pop("NEMO_SHUTTING_DOWN_READ_ONLY", None)
            else:
                os.environ["NEMO_SHUTTING_DOWN_READ_ONLY"] = previous_read_only_guard
HEARTBEAT_FILE = ROOT / "data" / "heartbeat.txt"
HB_LOCK = threading.Lock()
HB_STATE = {"last": 0.0, "ever": False, "closing": 0.0}


def _clear_runtime_file() -> None:
    try:
        if RUNTIME_FILE.exists():
            RUNTIME_FILE.unlink()
    except Exception:
        pass


def _request_shutdown(reason: str = "shutdown") -> None:
    try:
        (ROOT / "data").mkdir(parents=True, exist_ok=True)
        (ROOT / "data" / "last_shutdown.txt").write_text(str(reason), encoding="utf-8")
    except Exception:
        pass
    _clear_runtime_file()

    def _exit():
        try:
            from app.tools.virtual_desktop import get_virtual_desktop
            get_virtual_desktop().stop()
        except Exception: pass
        time.sleep(0.25)
        os._exit(0)

    threading.Thread(target=_exit, daemon=True).start()


def _start_shutdown_watchdog() -> None:
    def _loop():
        # Auto-close is only active after the UI has connected at least once.
        # Do not kill a freshly started server if the browser failed to open; the user
        # may still open the URL manually from the launcher message/runtime info.
        while True:
            time.sleep(2.0)
            try:
                now = time.time()
                with HB_LOCK:
                    last = float(HB_STATE.get("last") or 0.0)
                    ever = bool(HB_STATE.get("ever"))
                    closing = float(HB_STATE.get("closing") or 0.0)
                if not ever:
                    continue
                # If tab close was signaled, shut down quickly unless a heartbeat arrives.
                if closing and (now - closing) >= 4.0 and (now - last) >= 3.0:
                    _request_shutdown("tab_closed")
                    return
                # Heartbeat timeout auto-shutdown disabled: keep server running until user closes it manually.
            except Exception:
                pass

    threading.Thread(target=_loop, daemon=True).start()


_start_shutdown_watchdog()


def _serialize_history_messages(sess: Any) -> list[dict[str, Any]]:
    """Serialize UI history with compatible, structured reasoning/tool traces."""
    out=[];archived=list(getattr(sess,"archived_messages",[]) or []);messages=archived+list(getattr(sess,"messages",[]) or [])
    tool_results={}
    # Detect legacy duplicate terminate summaries in saved sessions.
    terminate_summary_suppressions=set()
    for i,m in enumerate(messages):
        role=getattr(m,"role",None);role=role.value if hasattr(role,"value") else str(role or "")
        if role!="assistant": continue
        content=(getattr(m,"content","") or "").strip()
        tcs=getattr(m,"tool_calls",None) or []
        names=[]
        for tc in tcs:
            fn=getattr(tc,"function",None)
            names.append(getattr(tc,"name","") or (getattr(fn,"name","") if fn else ""))
        if content and "terminate" in names:
            from app.nemo_session import should_suppress_legacy_terminate_summary
            for j in range(i+1,min(i+4,len(messages))):
                nxt=messages[j];nr=getattr(nxt,"role",None);nr=nr.value if hasattr(nr,"value") else str(nr or "")
                candidate=(getattr(nxt,"content","") or "").strip()
                if nr=="assistant" and should_suppress_legacy_terminate_summary(content, True, candidate):
                    terminate_summary_suppressions.add(j)
                    break
    for m in messages:
        role=getattr(m,"role",None);role=role.value if hasattr(role,"value") else str(role or "")
        if role=="tool":
            tool_results[str(getattr(m,"tool_call_id","") or "")]=m
    for idx,m in enumerate(messages):
        role=getattr(m,"role",None);role=role.value if hasattr(role,"value") else str(role or "")
        if idx in terminate_summary_suppressions and role=="assistant":continue
        if role=="system":
            system_text=str(getattr(m,"content","") or "")
            if system_text.startswith(("[NEMO INTERNAL RESEARCH-GATE]", "[NEMO INTERNAL SELF-HEALING]")):
                out.append({"idx":None,"role":"internal","content":system_text})
            continue
        archived_idx = idx < len(archived)
        if role=="user":
            meta=getattr(m,"meta",None) or {};refs=meta.get("attachment_refs",[]) if isinstance(meta,dict) else []
            out.append({"idx":None if archived_idx else idx-len(archived),"role":"user","content":getattr(m,"content","") or "","attachments":refs})
        elif role=="assistant":
            content=getattr(m,"content","") or "";reasoning=getattr(m,"reasoning","") or ""
            meta=getattr(m,"meta",None) or {}
            trace=meta.get("ui_trace") if isinstance(meta,dict) else []
            trace_by_id={str(x.get("id")):x for x in trace if isinstance(x,dict) and x.get("id")} if isinstance(trace,list) else {}
            tcs=getattr(m,"tool_calls",None) or [];tool_calls=[]
            for tc in tcs:
                try:
                    fn=getattr(tc,"function",None)
                    name=getattr(tc,"name","") or (getattr(fn,"name","") if fn else "")
                    args=getattr(tc,"arguments",None) or (getattr(fn,"arguments",None) if fn else None)
                    if isinstance(args,str):
                        try:args=json.loads(args)
                        except Exception:pass
                    call_id=str(getattr(tc,"id","") or "")
                    result=tool_results.get(call_id);saved=trace_by_id.get(call_id,{})
                    item={"id":call_id,"name":name,"args":args,"step":getattr(tc,"step","") or ""}
                    if saved:
                        item.update({k:saved.get(k) for k in ("status","ok","output","error") if k in saved})
                    elif result is not None:
                        item["status"]="unknown";item["output"]=str(getattr(result,"content","") or "")[:3000]
                    tool_calls.append(item)
                except Exception:continue
            if isinstance(trace,list) and not tool_calls:tool_calls=trace
            if content or tool_calls or reasoning:
                item={"idx":None if archived_idx else idx-len(archived),"role":"assistant","content":content,"tool_calls":tool_calls}
                if reasoning:item["reasoning"]=reasoning
                out.append(item)
        elif role=="tool":
            callid=str(getattr(m,"tool_call_id","") or "")
            if callid in tool_results:continue
            out.append({"idx":idx,"role":"tool","name":getattr(m,"name","") or "","content":str(getattr(m,"content","") or "")[:3000]})
    return out


def _rebind_branch_attachment_owners(messages: list[Any], attachments: list[dict[str, Any]], owner_session_id: str) -> None:
    """Keep branch attachment links resolvable after the parent session is deleted."""
    for attachment in attachments or []:
        if isinstance(attachment, dict):
            attachment["owner_session_id"] = owner_session_id
    for message in messages or []:
        meta = getattr(message, "meta", None)
        if not isinstance(meta, dict):
            continue
        refs = meta.get("attachment_refs")
        if isinstance(refs, list):
            for ref in refs:
                if isinstance(ref, dict):
                    ref["owner_session_id"] = owner_session_id


def _session_has_live_work(session_id: str, sess: Any) -> bool:
    active = ACTIVE_CHATS.get(session_id)
    task = active.get("task") if isinstance(active, dict) else None
    if task is not None and not task.done():
        return True
    lock = CHAT_LOCKS.get(session_id)
    if lock is not None and lock.locked():
        return True
    if getattr(sess, "pending_plan", None):
        return True
    if getattr(sess, "_current_emit", None) is not None:
        return True
    approvals = getattr(sess, "approvals", None)
    try:
        pending = getattr(approvals, "pending", None)
        if callable(pending):
            pending = pending()
        if pending:
            return True
    except Exception:
        return True
    return False


def _evict_idle_sessions_locked(exclude_id: str | None = None) -> int:
    """Persist and evict least-recently-used idle sessions; never evict live/dirty plans."""
    evicted = 0
    try:
        limit = max(1, min(32, int(os.environ.get("NEMO_SESSION_CACHE_MAX", str(SESSION_CACHE_MAX)) or SESSION_CACHE_MAX)))
    except Exception:
        limit = SESSION_CACHE_MAX
    while len(SESSIONS) > limit:
        candidate = None
        for sid, sess in list(SESSIONS.items()):
            if sid == exclude_id or _session_has_live_work(sid, sess):
                continue
            candidate = (sid, sess)
            break
        if candidate is None:
            break  # temporary overflow is safer than evicting an active session
        sid, sess = candidate
        try:
            if not callable(getattr(sess, "save", None)) or sess.save(touch=False) is False:
                break
        except Exception:
            break
        SESSIONS.pop(sid, None)
        evicted += 1
    return evicted


def get_or_create_session(session_id: str | None, access_mode: str | None = None):
    from app.nemo_session import NemoSession
    if not session_id:
        session_id = new_session_id()
    with SESSION_LOCK:
        sess = SESSIONS.get(session_id)
        if sess is None:
            mode = access_mode or settings_store.get("default_access_mode", "workspace")
            sess = NemoSession(ROOT, settings_store.data, session_id, mode, load_existing=True)
            if access_mode and access_mode != sess.access_mode:
                sess.update_settings(settings_store.data, access_mode=access_mode, touch=True)
            else:
                try:
                    sess.update_settings(settings_store.data, touch=False)
                except Exception:
                    pass
            SESSIONS[session_id] = sess
        else:
            if hasattr(SESSIONS, "move_to_end"):
                SESSIONS.move_to_end(session_id)
            if access_mode and access_mode != sess.access_mode:
                sess.update_settings(settings_store.data, access_mode=access_mode, touch=True)
            else:
                try:
                    sess.update_settings(settings_store.data, touch=False)
                except Exception:
                    pass
        _evict_idle_sessions_locked(exclude_id=session_id)
        return session_id, sess


def set_session_thinking_level(session_id: str | None, level: str) -> str:
    """Apply only a level supported by the session's active model/endpoint."""
    if not session_id:
        raise ValueError("session_id is required")
    from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level, normalize_level
    _, sess = get_or_create_session(session_id)
    llm = dict(getattr(sess, "llm_config", None) or settings_store.data.get("llm") or {})
    model = str(llm.get("model") or "")
    caps = get_model_thinking_capabilities(model, str(llm.get("provider") or ""), str(llm.get("base_url") or ""), provider_models.get_cached_model_metadata(str(llm.get("base_url") or ""), model, str(llm.get("api_key") or "")))
    effective = coerce_thinking_level(level, caps)["effective_level"] if model else normalize_level(level)
    sess.update_settings(settings_store.data, thinking_level=effective, touch=True)
    return str(getattr(sess, "thinking_level", effective))


def set_session_access_mode(session_id: str | None, mode: str) -> str:
    """Apply access mode even when a newly-created session is not loaded in RAM yet."""
    if not session_id:
        raise ValueError("session_id is required")
    _, sess = get_or_create_session(session_id, access_mode=mode)
    sess.update_settings(settings_store.data, access_mode=mode, touch=True)
    return str(getattr(sess, "access_mode", mode))


def _is_local_host(host: str) -> bool:
    if host in ("localhost", "localhost.localdomain"): return True
    try:
        import ipaddress
        addr=ipaddress.ip_address(host)
        if getattr(addr,"ipv4_mapped",None): return addr.ipv4_mapped.is_loopback
        return addr.is_loopback
    except ValueError:
        return host.startswith("127.")

def _pin_cookie_value() -> str:
    nw = settings_store.data.get("app_network") or {}
    salt = str(nw.get("pin_salt") or "")
    digest = str(nw.get("pin_hash") or "")
    if not salt or not digest:
        return ""
    return hmac.new((salt + digest).encode(), b"AnonymousAgent-LAN-cookie", hashlib.sha256).hexdigest()

def _local_ips() -> list[str]:
    ips=set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            ip=info[4][0]
            if ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("172."):
                ips.add(ip)
    except Exception: pass
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.connect(("8.8.8.8",80)); ips.add(s.getsockname()[0]); s.close()
    except Exception: pass
    try:
        out=os.popen("tailscale ip -4 2>/dev/null").read().split()
        for ip in out:
            if ip.startswith("100."): ips.add(ip)
    except Exception: pass
    return sorted(ips)


# Cached network snapshot used by the shared HTTP/WebSocket security boundary.
_LOCAL_IP_CACHE: dict[str, Any] = {"expires": 0.0, "values": []}
_LOCAL_IP_CACHE_LOCK = threading.Lock()
_LOCAL_IP_CACHE_TTL = 45.0


def _cached_local_ips() -> list[str]:
    now = time.monotonic()
    cached = _LOCAL_IP_CACHE
    if float(cached.get("expires") or 0) > now:
        return list(cached.get("values") or [])
    with _LOCAL_IP_CACHE_LOCK:
        if float(_LOCAL_IP_CACHE.get("expires") or 0) > now:
            return list(_LOCAL_IP_CACHE.get("values") or [])
        values = _local_ips()
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET6, socket.SOCK_STREAM):
                address = str(info[4][0]).split("%", 1)[0]
                import ipaddress
                ip = ipaddress.ip_address(address)
                if not (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified):
                    values.append(ip.compressed)
        except Exception:
            pass
        try:
            output = os.popen("tailscale ip -6 2>/dev/null").read().split()
            for address in output:
                try:
                    import ipaddress
                    ip = ipaddress.ip_address(address.split("%", 1)[0])
                    if not (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified):
                        values.append(ip.compressed)
                except ValueError:
                    continue
        except Exception:
            pass
        values = sorted(set(str(x).split("%", 1)[0] for x in values if x))
        _LOCAL_IP_CACHE.update({"expires": now + _LOCAL_IP_CACHE_TTL, "values": values})
        return list(values)


def _normalize_authority(value: str) -> tuple[str, int | None] | None:
    """Normalize an HTTP authority without trusting forwarding headers."""
    raw = str(value or "").strip()
    if not raw or any(ch in raw for ch in "\r\n\t /\\@"):
        return None
    try:
        parsed = urlsplit("//" + raw)
        host = parsed.hostname
        port = parsed.port
    except (ValueError, TypeError):
        return None
    if not host or parsed.username or parsed.password:
        return None
    host = host.rstrip(".").lower()
    try:
        import ipaddress
        ip = ipaddress.ip_address(host)
        host = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    except ValueError:
        if not re.fullmatch(r"[a-z0-9.-]+", host) or ".." in host:
            return None
    return host, port


def _security_host_snapshot() -> tuple[set[str], set[int]]:
    hosts = {"127.0.0.1", "localhost", "[::1]"}
    for address in _cached_local_ips():
        normalized = _normalize_authority(address)
        if normalized:
            hosts.add(normalized[0])
    network = settings_store.data.get("app_network") or {}
    try:
        primary_port = int(os.environ.get("ANONYMOUS_AGENT_PORT") or network.get("port") or 8765)
    except (TypeError, ValueError):
        primary_port = 8765
    ports = {primary_port}
    if network.get("lan_enabled", False) and primary_port < 65535:
        ports.add(primary_port + 1)
    try:
        runtime = json.loads(RUNTIME_FILE.read_text(encoding="utf-8")) if RUNTIME_FILE.exists() else {}
        for key in ("port", "local_port", "https_port"):
            if runtime.get(key):
                ports.add(int(runtime[key]))
        for key in ("lan_url", "url"):
            parsed = urlsplit(str(runtime.get(key) or ""))
            if parsed.hostname:
                normalized = _normalize_authority(parsed.netloc)
                if normalized:
                    hosts.add(normalized[0])
                if parsed.port:
                    ports.add(parsed.port)
    except Exception:
        pass
    return hosts, {p for p in ports if 1 <= p <= 65535}


def _authority_is_allowed(value: str, hosts: set[str], ports: set[int]) -> bool:
    normalized = _normalize_authority(value)
    if not normalized:
        return False
    host, port = normalized
    return host in hosts and (port is None or port in ports)


def _same_origin(scope: dict[str, Any], authority: str, scheme: str) -> bool:
    request_scheme = str(scope.get("scheme") or "http").lower()
    if request_scheme == "ws":
        request_scheme = "http"
    elif request_scheme == "wss":
        request_scheme = "https"
    if scheme.lower() != request_scheme:
        return False
    request_authority = ""
    for key, value in scope.get("headers", []):
        if key.lower() == b"host":
            request_authority = value.decode("latin-1", "replace")
            break
    left = _normalize_authority(request_authority)
    right = _normalize_authority(authority)
    if not left or not right or left[0] != right[0]:
        return False
    default = 443 if request_scheme == "https" else 80
    return (left[1] or default) == (right[1] or default)


def _scope_header(scope: dict[str, Any], name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1", "replace").strip()
    return ""


def _scope_has_header(scope: dict[str, Any], name: bytes) -> bool:
    return any(key.lower() == name for key, _ in scope.get("headers", []))


def _origin_or_referer_allowed(scope: dict[str, Any]) -> bool:
    origin = _scope_header(scope, b"origin")
    referer = _scope_header(scope, b"referer")
    if _scope_has_header(scope, b"origin"):
        if not origin:
            return False
        if origin.lower() == "null":
            return False
        try:
            parsed = urlsplit(origin)
            if not parsed.scheme or not parsed.netloc or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
                return False
            return _same_origin(scope, parsed.netloc, parsed.scheme)
        except Exception:
            return False
    if referer:
        try:
            parsed = urlsplit(referer)
            if not parsed.scheme or not parsed.netloc:
                return False
            return _same_origin(scope, parsed.netloc, parsed.scheme)
        except Exception:
            return False
    return True


def _scope_client_host(scope: dict[str, Any]) -> str:
    client = scope.get("client")
    return str(client[0]) if isinstance(client, (tuple, list)) and client else ""


def _scope_is_local_client(scope: dict[str, Any]) -> bool:
    # Starlette's explicit TestClient peer is a test-only loopback substitute.
    client = _scope_client_host(scope)
    return client == "testclient" or _is_local_host(client)


class NemoApiSecurityMiddleware:
    """One Host/CSRF/PIN boundary for every HTTP and WebSocket /api route."""

    def __init__(self, app):
        self.app = app

    async def _http_reject(self, send, status: int, payload: dict[str, Any]):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                (b"content-length", str(len(body)).encode("ascii")),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def _html_reject(self, send):
        body = ("<!doctype html><html lang='pl'><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>Nemo — wymagany PIN</title>"
                "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;"
                "background:#101318;color:#e8edf4;font:16px system-ui;padding:24px;box-sizing:border-box}"
                "main{max-width:520px;padding:28px;border:1px solid #354354;border-radius:16px;"
                "background:#171c23}h1{font-size:22px}p{line-height:1.6}</style><main>"
                "<h1>🔒 Dostęp do Nemo wymaga kodu PIN</h1>"
                "<p>Dostęp zdalny wymaga najpierw ustawienia PIN-u lokalnie na komputerze. "
                "Otwórz Nemo na tym komputerze pod adresem <b>127.0.0.1</b>, "
                "a następnie ustaw PIN w Ustawieniach → Sieć LAN.</p></main></html>").encode("utf-8")
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"text/html; charset=utf-8"),
                                (b"content-length", str(len(body)).encode("ascii")),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        is_api = path == "/api" or path.startswith("/api/")
        if not is_api:
            if scope.get("type") == "http" and path == "/" and _scope_client_host(scope) and not _scope_is_local_client(scope):
                network = settings_store.data.get("app_network") or {}
                if not str(network.get("pin_hash") or ""):
                    await self._html_reject(send)
                    return
            await self.app(scope, receive, send)
            return

        client_host = _scope_client_host(scope)
        test_client = client_host == "testclient"
        hosts, ports = _security_host_snapshot()
        request_host = _scope_header(scope, b"host")
        test_authority = _normalize_authority(request_host)
        test_host_exception = test_client and bool(test_authority and test_authority[0] == "testserver")
        if not test_host_exception and not _authority_is_allowed(request_host, hosts, ports):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4403, "reason": "Invalid Host"})
            else:
                await self._http_reject(send, 403, {"ok": False, "error": "Nieprawidłowy nagłówek Host."})
            return

        method = str(scope.get("method") or "GET").upper()
        is_websocket = scope["type"] == "websocket"
        fetch_site = _scope_header(scope, b"sec-fetch-site").lower()
        if ((is_websocket or method in {"POST", "PUT", "PATCH", "DELETE"}) and
                (not _origin_or_referer_allowed(scope) or fetch_site == "cross-site")):
            if is_websocket:
                await send({"type": "websocket.close", "code": 4403, "reason": "Cross-site request denied"})
            else:
                await self._http_reject(send, 403, {"ok": False, "error": "Żądanie cross-site zostało zablokowane."})
            return

        network = settings_store.data.get("app_network") or {}
        pin_hash = str(network.get("pin_hash") or "")
        is_local = _scope_is_local_client(scope)
        if not is_local and not pin_hash:
            if is_websocket:
                await send({"type": "websocket.close", "code": 4403, "reason": "LAN PIN required"})
            else:
                await self._http_reject(send, 403, {"ok": False,
                    "error": "Dostęp zdalny wymaga najpierw ustawienia PIN-u lokalnie na komputerze (127.0.0.1)."})
            return

        if is_websocket and not is_local and pin_hash:
            cookie_header = _scope_header(scope, b"cookie")
            supplied = ""
            for part in cookie_header.split(";"):
                key, sep, value = part.strip().partition("=")
                if sep and key == "nemo_lan_auth":
                    supplied = value
                    break
            expected = _pin_cookie_value()
            if not expected or not hmac.compare_digest(supplied, expected):
                await send({"type": "websocket.close", "code": 4401, "reason": "LAN PIN authentication required"})
                return
        await self.app(scope, receive, send)

def _qr_svg(url: str) -> str:
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
        qr=qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=5, border=2)
        qr.add_data(url); qr.make(fit=True)
        image=qr.make_image(image_factory=SvgPathImage)
        import io
        b=io.BytesIO(); image.save(b)
        return b.getvalue().decode("utf-8")
    except Exception as e:
        return "<svg xmlns='http://www.w3.org/2000/svg' width='220' height='40'><text x='4' y='24'>QR unavailable: "+str(e).replace("&","&amp;").replace("<","&lt;")+"</text></svg>"

_NUCLEI_CONFIG_PATH = ROOT / "data" / "nuclei_config.json"

def _nuclei_config_read() -> dict[str, Any]:
    try:
        value=json.loads(_NUCLEI_CONFIG_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value,dict) else {"enabled":False,"binary_path":""}
    except Exception:
        return {"enabled":False,"binary_path":""}


def _verify_nuclei_binary(candidate: Path) -> tuple[bool, str]:
    """Verify binary filename is nuclei/nuclei.exe and responds to -version with a real Nuclei signature."""
    import subprocess
    if candidate.name.lower() not in {"nuclei", "nuclei.exe"}:
        return False, "Nazwa pliku binarki musi być 'nuclei' lub 'nuclei.exe'."
    try:
        proc = subprocess.run(
            [str(candidate), "-version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return False, f"Nie udało się uruchomić binarki Nuclei (-version): {type(exc).__name__}"
    if proc.returncode != 0:
        return False, "Podany plik nie odpowiada poprawnie na flagę -version (kod wyjścia != 0)."
    output = (str(proc.stdout or "") + "\n" + str(proc.stderr or "")).lower()
    has_brand = ("nuclei engine version" in output) or ("projectdiscovery" in output and "nuclei" in output)
    has_semver = bool(re.search(r"\bv?(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\b", output))
    if not (has_brand and has_semver):
        return False, "Podany plik nie zwraca poprawnej sygnatury wersji Nuclei."
    return True, ""


def _safe_api_error(exc: BaseException | str, limit: int = 400) -> str:
    """Redact potential secrets/credentials before returning error strings from HTTP endpoints."""
    from app.redaction import redact_text
    if isinstance(exc, BaseException):
        raw = str(exc)
    else:
        raw = str(exc or "")
    return redact_text(raw, limit=limit)


def _accepts_gzip(accept_encoding: str) -> bool:
    """Parse HTTP Accept-Encoding header with q-weights; respect gzip;q=0 and *;q=0."""
    raw = str(accept_encoding or "").strip().lower()
    if not raw:
        return False
    gzip_q: float | None = None
    wildcard_q: float | None = None
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        pieces = [p.strip() for p in item.split(";")]
        coding = pieces[0]
        q_val = 1.0
        for param in pieces[1:]:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:].strip())
                except ValueError:
                    q_val = 0.0
                break
        if q_val < 0.0:
            q_val = 0.0
        if coding == "gzip":
            gzip_q = q_val
        elif coding == "*":
            wildcard_q = q_val
    if gzip_q is not None:
        return gzip_q > 0.0
    if wildcard_q is not None:
        return wildcard_q > 0.0
    return False


def _merge_vary_accept_encoding(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    vary_vals: list[str] = []
    other: list[tuple[bytes, bytes]] = []
    for k, v in headers:
        if k.lower() == b"vary":
            for token in v.decode("latin-1", errors="ignore").split(","):
                t = token.strip()
                if t and t.lower() not in {x.lower() for x in vary_vals}:
                    vary_vals.append(t)
        else:
            other.append((k, v))
    if "accept-encoding" not in {x.lower() for x in vary_vals}:
        vary_vals.append("Accept-Encoding")
    other.append((b"vary", ", ".join(vary_vals).encode("latin-1")))
    return other


def _weaken_etag_for_gzip(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    for k, v in headers:
        if k.lower() == b"etag":
            raw = v.decode("latin-1", errors="ignore").strip()
            if raw.startswith("W/") or raw.startswith("w/"):
                inner = raw[2:].strip()
                if inner.startswith('"') and inner.endswith('"') and len(inner) >= 2:
                    tag = inner[1:-1]
                    if not tag.endswith("-gzip"):
                        raw = f'W/"{tag}-gzip"'
                    else:
                        raw = f'W/"{tag}"'
                else:
                    raw = f"W/{inner}"
            elif raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
                tag = raw[1:-1]
                raw = f'W/"{tag}-gzip"'
            else:
                raw = f'W/"{raw}-gzip"'
            out.append((k, raw.encode("latin-1")))
        else:
            out.append((k, v))
    return out


_DESKTOP_CONFIG_PATH = ROOT / "data" / "virtual_desktop.json"
def _desktop_config_read() -> dict[str, Any]:
    try:
        value=json.loads(_DESKTOP_CONFIG_PATH.read_text(encoding="utf-8"))
        return value if isinstance(value,dict) else {"enabled":False,"width":1280,"height":720,"idle_minutes":15}
    except Exception: return {"enabled":False,"width":1280,"height":720,"idle_minutes":15}
def _desktop_config_write(value: dict[str, Any]) -> None:
    _DESKTOP_CONFIG_PATH.parent.mkdir(parents=True,exist_ok=True)
    tmp=_DESKTOP_CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding="utf-8"); os.replace(tmp,_DESKTOP_CONFIG_PATH)

_HTTP_ERROR_LOG_LOCK = threading.Lock()


def _log_http_exception(request: Request | str, exc: BaseException) -> None:
    """Append a sanitized traceback without request headers, body, cookies or query values."""
    import traceback
    from app.error_utils import sanitize_error
    endpoint = request if isinstance(request, str) else f"{request.method} {request.url.path}"
    trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    safe = sanitize_error(f"HTTP 500 endpoint={endpoint} exception={type(exc).__name__}\n{trace}", 12000)
    try:
        log_path = ROOT / "data" / "app.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with _HTTP_ERROR_LOG_LOCK:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(safe.rstrip() + "\n")
    except Exception:
        # Diagnostics must never turn an API error into a second failure.
        pass


_GZIP_CONTENT_TYPES = (
    b"text/html",
    b"text/javascript",
    b"application/javascript",
    b"text/css",
    b"application/json",
    b"image/svg+xml",
)
_GZIP_MIN_BYTES = 1024


class GZipSSEBypassMiddleware:
    """GZip compressible text responses >= 1024 B; strictly pass SSE/Range/206 unbuffered."""

    def __init__(self, app, min_size: int = _GZIP_MIN_BYTES):
        self.app = app
        self.min_size = min_size

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        query_raw = scope.get("query_string") or b""
        from urllib.parse import parse_qs as _parse_qs
        is_versioned_static = path.startswith("/static/") and bool(
            _parse_qs(query_raw.decode("latin-1", errors="ignore"), keep_blank_values=False).get("v")
        )
        accept_enc = _scope_header(scope, b"accept-encoding")
        has_range_req = bool(_scope_header(scope, b"range").strip())
        wants_gzip = _accepts_gzip(accept_enc) and not has_range_req
        method = str(scope.get("method") or "GET").upper()
        can_compress_method = method in {"GET", "POST"}

        start_message = None
        passthrough = False
        body_parts: list[bytes] = []

        def _apply_static_cache(headers: list[tuple[bytes, bytes]], status: int) -> list[tuple[bytes, bytes]]:
            if not is_versioned_static or status not in (200, 304):
                return headers
            filtered = [(k, v) for k, v in headers if k.lower() != b"cache-control"]
            filtered.append((b"cache-control", b"public, max-age=31536000, immutable"))
            return filtered

        async def send_wrapper(message):
            nonlocal start_message, passthrough
            msg_type = message.get("type")
            if msg_type == "http.response.start":
                status = int(message.get("status") or 200)
                raw_headers = list(message.get("headers") or [])
                raw_headers = _apply_static_cache(raw_headers, status)
                ctype = b""
                cenc = b""
                has_content_range = False
                for k, v in raw_headers:
                    kl = k.lower()
                    if kl == b"content-type":
                        ctype = v.lower()
                    elif kl == b"content-encoding":
                        cenc = v.lower()
                    elif kl == b"content-range":
                        has_content_range = True
                is_sse = b"text/event-stream" in ctype
                compressible = (
                    wants_gzip
                    and can_compress_method
                    and status in (200, 201)
                    and not has_content_range
                    and not is_sse
                    and not cenc
                    and any(t in ctype for t in _GZIP_CONTENT_TYPES)
                )
                if not compressible:
                    passthrough = True
                    msg = dict(message)
                    msg["headers"] = raw_headers
                    await send(msg)
                    return
                start_message = dict(message)
                start_message["headers"] = raw_headers
                return

            if msg_type == "http.response.body":
                if passthrough or start_message is None:
                    await send(message)
                    return
                chunk = message.get("body") or b""
                if chunk:
                    body_parts.append(chunk)
                if message.get("more_body", False):
                    return
                import gzip as _gzip
                full_body = b"".join(body_parts)
                headers = list(start_message.get("headers") or [])
                if len(full_body) >= self.min_size:
                    compressed = _gzip.compress(full_body, compresslevel=5)
                    if len(compressed) < len(full_body):
                        headers = [(k, v) for k, v in headers if k.lower() not in (b"content-length", b"content-encoding")]
                        headers.append((b"content-encoding", b"gzip"))
                        headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                        headers = _merge_vary_accept_encoding(headers)
                        headers = _weaken_etag_for_gzip(headers)
                        start_message["headers"] = headers
                        await send(start_message)
                        await send({"type": "http.response.body", "body": compressed, "more_body": False})
                        return
                await send(start_message)
                await send({"type": "http.response.body", "body": full_body, "more_body": False})
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)


def _ui_lang() -> str:
    raw = str((settings_store.data or {}).get("ui_language") or "pl").strip().lower()
    return "en" if raw == "en" else "pl"


def _quick_model_profile_dedupe(settings: dict[str, Any]) -> dict[str, Any]:
    """RAM-only comparison for the chat topbar; never returns credentials or hashes."""
    import hashlib
    import hmac
    import json
    from app.reasoning_config import normalize_endpoint_url
    profiles = settings.get("provider_profiles") if isinstance(settings, dict) else {}
    profiles = profiles if isinstance(profiles, dict) else {}
    active = str((settings.get("provider") or {}).get("template") or "") if isinstance(settings, dict) else ""
    ignored = {"api_key", "_api_key_set", "model", "base_url", "template", "name", "help", "help_en", "description", "provider"}

    def profile_parts(pid: str) -> tuple[str, str, str, str] | None:
        profile = profiles.get(pid)
        if not isinstance(profile, dict):
            return None
        endpoint = normalize_endpoint_url(profile.get("base_url"))
        model = str(profile.get("model") or "").strip()
        if not endpoint or not model:
            return None
        key = str(profile.get("api_key") or "").strip()
        # The fingerprint is an internal grouping value only. It is never
        # returned in comparisons or any other API payload.
        fingerprint = hashlib.sha256(key.encode("utf-8")).hexdigest() if key else ""
        comparable = {k: v for k, v in profile.items() if k not in ignored}
        serialized = json.dumps(comparable, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        return endpoint, model, fingerprint, serialized

    by_endpoint_model: dict[tuple[str, str], list[str]] = {}
    exact_groups: dict[tuple[str, str, str, str], list[str]] = {}
    parts: dict[str, tuple[str, str, str, str]] = {}
    for raw_pid in profiles:
        pid = str(raw_pid)
        item = profile_parts(pid)
        if item is None:
            continue
        parts[pid] = item
        by_endpoint_model.setdefault((item[0], item[1]), []).append(pid)
        # Profiles without a key are never hidden merely for sharing the
        # absence of a key; each remains its own exact group.
        exact_key = item if item[2] else (item[0], item[1], f"no-key:{pid}", item[3])
        exact_groups.setdefault(exact_key, []).append(pid)

    hidden: set[str] = set()
    survivor_by_profile: dict[str, str] = {}
    for ids in exact_groups.values():
        if len(ids) < 2:
            continue
        ordered = sorted(ids)
        survivor = active if active in ids else ordered[0]
        for pid in ordered:
            survivor_by_profile[pid] = survivor
            if pid != survivor:
                hidden.add(pid)

    comparisons: list[dict[str, Any]] = []
    for (endpoint, model), ids in by_endpoint_model.items():
        if len(ids) < 2:
            continue
        ordered = sorted(ids)
        reference = active if active in ids else ordered[0]
        ref_parts = parts[reference]
        ref_profile = profiles.get(reference) or {}
        ref_key = str(ref_profile.get("api_key") or "").strip()
        for pid in ordered:
            if pid == reference:
                continue
            profile = profiles.get(pid) or {}
            key = str(profile.get("api_key") or "").strip()
            key_same = bool(ref_key and key and hmac.compare_digest(ref_key, key))
            settings_same = parts[pid][3] == ref_parts[3]
            comparisons.append({
                "survivor": survivor_by_profile.get(pid, reference),
                "profile_id": pid,
                "model": model,
                "key_relation": "same" if key_same else "different",
                "settings_relation": "same" if settings_same else "different",
                "deduplicated": pid in hidden,
            })
    return {"hidden_profile_ids": sorted(hidden), "comparisons": comparisons}

def create_app() -> FastAPI:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async def _refresh_models():
            try:
                llm = settings_store.data.get("llm") or {}
                provider = settings_store.data.get("provider") or {}
                base = str(llm.get("base_url") or provider.get("base_url") or "").strip()
                key = str(llm.get("api_key") or provider.get("api_key") or "")
                if not base:
                    return
                models = await provider_models.fetch_provider_models(base, key)
                if models:
                    cache = settings_store.data.setdefault("models_cache", {})
                    if isinstance(cache, dict):
                        cache[base.rstrip("/")] = models
                        settings_store.save()
            except Exception:
                return

        try:
            await asyncio.to_thread(
                _startup_run_ledger_maintenance,
                is_restore_in_progress=bool(getattr(_app.state, "restore_in_progress", False)),
            )
        except Exception:
            pass
        if os.environ.get("NEMO_SKIP_PROVIDER_WARMUP") != "1":
            asyncio.create_task(_refresh_models())
        scheduler = getattr(_app.state, "automation_scheduler", None)
        if scheduler is not None and os.environ.get("NEMO_DISABLE_AUTOMATION_SCHEDULER") != "1":
            await scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                await scheduler.stop()

    app = FastAPI(title="Anonymous Agent", lifespan=lifespan)
    app.state.restore_in_progress = False

    def _is_restore_in_progress() -> bool:
        with SESSION_LOCK:
            return bool(getattr(app.state, "restore_in_progress", False))

    def _restore_busy_response() -> JSONResponse:
        msg = (
            "A profile backup restore is currently in progress. Wait until it finishes."
            if _ui_lang() == "en"
            else "Trwa przywracanie kopii zapasowej profilu. Poczekaj na jego zakończenie."
        )
        return JSONResponse({"ok": False, "error": "restore_in_progress", "message": msg}, status_code=409)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        _log_http_exception(request, exc)
        return JSONResponse({"ok": False, "error": "internal_server_error"}, status_code=500)

    @app.middleware("http")
    async def lan_pin_guard(request: Request, call_next):
        client=request.client.host if request.client else ""
        network=settings_store.data.get("app_network") or {}
        pin_hash=str(network.get("pin_hash") or "")
        if (request.url.path.startswith("/api/browser/remote/") or request.url.path.startswith("/api/desktop/")) and not _is_local_host(client) and not pin_hash:
            msg = (
                "Remote browser or desktop control over LAN requires configuring a PIN in Settings → LAN Network."
                if _ui_lang() == "en"
                else "Zdalne sterowanie przeglądarką lub pulpitem z sieci LAN wymaga ustawienia kodu PIN w Ustawieniach → Sieć LAN."
            )
            return JSONResponse({"ok": False, "error": msg}, status_code=403)
        if not _is_local_host(client) and pin_hash:
            if request.url.path not in ("/api/lan-auth", "/api/lan-logout", "/manifest.webmanifest",
                                        "/static/nemo-icon.svg", "/static/nemo-icon-180.png",
                                        "/static/nemo-icon-192.png", "/static/nemo-icon-512.png",
                                        "/static/nemo-icon-maskable-512.png"):
                cookie=request.cookies.get("nemo_lan_auth","")
                expected=_pin_cookie_value()
                if not expected or not hmac.compare_digest(cookie, expected):
                    if request.url.path.startswith("/api/"):
                        pin_msg = (
                            "LAN PIN authentication is required."
                            if _ui_lang() == "en"
                            else "Wymagane uwierzytelnienie kodem PIN sieci LAN."
                        )
                        return JSONResponse({"ok":False,"error":"lan_pin_required","message":pin_msg},status_code=401)
                    page="""<!doctype html><html><head><meta name=viewport content='width=device-width,initial-scale=1,viewport-fit=cover'><meta name=theme-color content='#101318'><title>Nemo — PIN</title><style>body{margin:0;min-height:100dvh;background:#101318;color:#e8edf4;font:16px system-ui;display:grid;place-items:center;padding:env(safe-area-inset-top) 20px env(safe-area-inset-bottom)}main{width:min(340px,100%);background:#171c23;border:1px solid #303b49;border-radius:18px;padding:24px;box-sizing:border-box}input,button{font:inherit;width:100%;box-sizing:border-box;padding:13px;border-radius:9px;margin-top:10px}input{background:#202833;color:white;border:1px solid #354354}button{background:#245fc5;color:white;border:0}#err{color:#ef6268}</style></head><body><main><h2>🔒 Nemo</h2><p>Wpisz PIN dostępu do sieci lokalnej.</p><input id=pin type=password inputmode=numeric autocomplete=one-time-code maxlength=8 placeholder='PIN (4–8 znaków)'><button id=go>Odblokuj</button><p id=err></p><script>async function login(){let p=document.getElementById('pin').value;let r=await fetch('/api/lan-auth',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({pin:p})});if(r.ok)location.reload();else document.getElementById('err').textContent='Nieprawidłowy PIN';}document.getElementById('go').onclick=login;document.getElementById('pin').onkeydown=e=>{if(e.key==='Enter')login();}</script></main></body></html>"""
                    return HTMLResponse(page,status_code=401)
        return await call_next(request)

    @app.post("/api/lan-auth")
    async def lan_auth(req: Request):
        client=req.client.host if req.client else "unknown"
        now=time.time();attempt=LAN_PIN_TRIES.get(client,{})
        blocked_until=float(attempt.get("blocked_until") or 0)
        if blocked_until>now:
            return JSONResponse({"ok":False,"error":"Za dużo prób. Spróbuj później."},status_code=429)
        if blocked_until and blocked_until<=now:
            attempt={};LAN_PIN_TRIES.pop(client,None)
        try: body=await req.json()
        except Exception: body={}
        pin=str(body.get("pin") or "") if isinstance(body,dict) else ""
        network=settings_store.data.get("app_network") or {}
        salt=str(network.get("pin_salt") or "")
        stored=str(network.get("pin_hash") or "")
        if not stored:
            return {"ok":True,"pin_required":False}
        algo=str(network.get("pin_hash_algo") or "legacy_sha256")
        valid=False
        if algo=="pbkdf2_sha256":
            try:
                iterations=max(100000,min(1000000,int(network.get("pin_iterations") or LAN_PIN_PBKDF2_ITERATIONS)))
                candidate=hashlib.pbkdf2_hmac("sha256",pin.encode(),bytes.fromhex(salt),iterations).hex()
                valid=hmac.compare_digest(candidate,stored)
            except Exception: valid=False
        else:
            # Backward-compatible legacy verifier; migrate only after successful login.
            candidate=hashlib.sha256((salt+pin).encode()).hexdigest()
            valid=hmac.compare_digest(candidate,stored)
            if valid:
                new_salt=secrets.token_hex(16)
                nw=settings_store.data.setdefault("app_network",{})
                nw["pin_salt"]=new_salt
                nw["pin_hash"]=hashlib.pbkdf2_hmac("sha256",pin.encode(),bytes.fromhex(new_salt),LAN_PIN_PBKDF2_ITERATIONS).hex()
                nw["pin_hash_algo"]="pbkdf2_sha256"
                nw["pin_iterations"]=LAN_PIN_PBKDF2_ITERATIONS
                settings_store.save()
        if not valid:
            tries=int(attempt.get("tries") or 0)+1
            blocked_until=now+LAN_PIN_BLOCK_SECONDS if tries>=LAN_PIN_MAX_ATTEMPTS else 0
            LAN_PIN_TRIES[client]={"tries":tries,"blocked_until":blocked_until}
            if len(LAN_PIN_TRIES)>1024:
                for ip,rec in list(LAN_PIN_TRIES.items()):
                    if float(rec.get("blocked_until") or 0)<now:
                        LAN_PIN_TRIES.pop(ip,None)
                while len(LAN_PIN_TRIES)>1024:
                    LAN_PIN_TRIES.pop(next(iter(LAN_PIN_TRIES)))
            return JSONResponse({"ok":False,"error":"Nieprawidłowy PIN."},status_code=401)
        LAN_PIN_TRIES.pop(client,None)
        resp=JSONResponse({"ok":True})
        resp.set_cookie("nemo_lan_auth",_pin_cookie_value(),max_age=2592000,httponly=True,samesite="strict",secure=req.url.scheme=="https",path="/")
        return resp

    @app.post("/api/lan-logout")
    async def lan_logout(req: Request):
        resp=JSONResponse({"ok":True})
        resp.delete_cookie("nemo_lan_auth",path="/",httponly=True,samesite="strict",secure=req.url.scheme=="https")
        return resp

    @app.get("/api/network/info")
    async def network_info(req: Request):
        network=settings_store.data.get("app_network") or {}
        port=int(os.environ.get("ANONYMOUS_AGENT_PORT") or network.get("port") or 8765)
        try:
            runtime=json.loads((ROOT/"data"/"runtime.json").read_text(encoding="utf-8"))
            port=int(runtime.get("port") or port)
        except Exception: pass
        ips=_cached_local_ips()
        runtime={}
        try:runtime=json.loads((ROOT/"data"/"runtime.json").read_text(encoding="utf-8"))
        except Exception:pass
        lan_url=str(runtime.get("lan_url") or "").strip()
        lan_active=bool(lan_url and lan_url.lower().startswith("https://"))
        if lan_active:
            urls=[lan_url]
        elif network.get("lan_enabled",True):
            urls=["https://"+ip+":"+str(port)+"/" for ip in ips]
        else:
            urls=["http://"+ip+":"+str(port)+"/" for ip in ips]
        return {"ok":True,"port":port,"lan_enabled":bool(network.get("lan_enabled",True)),"lan_active":lan_active,"ips":ips,"urls":urls,"qr_url":urls[0] if urls else "","pin_enabled":bool(network.get("pin_hash")),"qr_svg":_qr_svg(urls[0]) if urls else ""}

    @app.get("/manifest.webmanifest")
    async def manifest():
        return JSONResponse({
            "id": "/", "name": "Anonymous Agent — Nemo", "short_name": "Nemo",
            "start_url": "/", "scope": "/", "display": "standalone",
            "display_override": ["window-controls-overlay", "standalone"],
            "background_color": "#101318", "theme_color": "#101318",
            "icons": [
                {"src": "/static/nemo-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/nemo-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/nemo-icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        })

    @app.get("/static/nemo-icon.svg")
    async def pwa_svg_icon():
        return Response((ROOT/"app"/"static"/"nemo-icon.svg").read_text(encoding="utf-8"),media_type="image/svg+xml")

    _ui_cache: dict[str, Any] = {"key": None, "html": ""}

    @app.get("/", response_class=HTMLResponse)
    async def index():
        ui_path = ROOT / "app" / "ui.html"
        try:
            st = ui_path.stat()
            sig = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            sig = None
        if sig is not None and _ui_cache["key"] == sig and _ui_cache["html"]:
            return HTMLResponse(_ui_cache["html"])
        html = await asyncio.to_thread(ui_path.read_text, encoding="utf-8")
        if sig is not None:
            _ui_cache["key"] = sig
            _ui_cache["html"] = html
        return HTMLResponse(html)

    _SECRET_PLACEHOLDER = "__NEMO_SECRET_STORED__"

    def _is_secret_field(key: Any) -> bool:
        from app.redaction import is_secret_key
        normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
        if normalized in {"allow_browser_session_storage_read", "auth", "pin_hash", "pin_salt", "pin_iterations", "pin_hash_algo"}:
            return normalized == "auth"
        return is_secret_key(normalized)

    def _redact_credentials(payload):
        data=json.loads(json.dumps(payload))
        def scrub(obj):
            if isinstance(obj, dict):
                for key in list(obj.keys()):
                    value=obj[key]
                    if _is_secret_field(key):
                        was_set=bool(value)
                        obj[key]="" if str(key).lower() in ("api_key", "apikey") else (_SECRET_PLACEHOLDER if was_set else "")
                        if str(key).lower() in ("api_key", "apikey"):
                            obj["_api_key_set"]=was_set
                    else:
                        scrub(value)
            elif isinstance(obj,list):
                for item in obj:scrub(item)
        scrub(data)
        return data

    def _restore_secret_placeholders(incoming, previous):
        """Restore masked credential values on settings round-trip without exposing them to the UI."""
        if isinstance(incoming, dict):
            old=previous if isinstance(previous,dict) else {}
            for key,value in list(incoming.items()):
                if _is_secret_field(key) and value == _SECRET_PLACEHOLDER:
                    incoming[key]=old.get(key, "")
                elif isinstance(value,(dict,list)):
                    _restore_secret_placeholders(value,old.get(key))
        elif isinstance(incoming,list):
            old=previous if isinstance(previous,list) else []
            for index,value in enumerate(incoming):
                _restore_secret_placeholders(value,old[index] if index<len(old) else None)
        return incoming

    def _provider_key_is_valid(profile_id: str, profile: dict[str, Any]) -> bool:
        key=str(profile.get("api_key") or "").strip()
        if not key:return False
        # OpenRouter credentials have a provider-specific prefix. This also prevents
        # a NVIDIA NIM key accidentally copied into an empty OpenRouter profile.
        if str(profile_id).lower()=="openrouter":return key.startswith("sk-or-v1-")
        return True

    @app.get("/api/settings")
    async def get_settings(req: Request):
        data=_redact_credentials(settings_store.data)
        data.setdefault("subagents_enabled", True)
        data.setdefault("subagent_max_concurrency", 2)
        data.setdefault("subagent_max_steps", 8)
        data.setdefault("subagent_default_mode", "research")
        data.setdefault("subagent_model", "")
        data.setdefault("enable_clipboard_tool", False)
        data.setdefault("allow_browser_session_storage_read", False)
        from app.site_filter import normalize_site_filter
        data["site_filter"] = normalize_site_filter(data.get("site_filter"), strict=False)
        raw_profiles=settings_store.data.get("provider_profiles") or {}
        safe_profiles=data.get("provider_profiles") or {}
        for pid, raw_profile in raw_profiles.items():
            if isinstance(raw_profile,dict) and isinstance(safe_profiles.get(pid),dict):
                safe_profiles[pid]["_api_key_set"]=_provider_key_is_valid(str(pid),raw_profile)
        nw=data.setdefault("app_network",{})
        nw["pin_set"]=bool(nw.get("pin_hash"))
        client_host = req.client.host if req.client else ""
        nw["pin_editable"]=bool(_is_local_host(client_host) or client_host == "testclient")
        nw.pop("pin_hash",None); nw.pop("pin_salt",None); nw.pop("pin_hash_algo",None); nw.pop("pin_iterations",None); nw.pop("pin",None)
        from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level
        active_llm = settings_store.data.get("llm") or {}
        caps = get_model_thinking_capabilities(str(active_llm.get("model") or ""), str(active_llm.get("provider") or ""), str(active_llm.get("base_url") or ""), provider_models.get_cached_model_metadata(str(active_llm.get("base_url") or ""), str(active_llm.get("model") or ""), str(active_llm.get("api_key") or "")))
        level = settings_store.data.get("default_thinking_level", "off")
        data["thinking_capabilities"] = caps
        data["default_thinking_level"] = coerce_thinking_level(level, caps)["effective_level"] if active_llm.get("model") else level
        data["quick_model_dedupe"] = _quick_model_profile_dedupe(settings_store.data)
        try:
            active_base = str((settings_store.data.get("provider") or {}).get("base_url") or active_llm.get("base_url") or "")
            data["quick_model_metadata"] = provider_models.get_cached_models_metadata(active_base, str(active_llm.get("api_key") or (settings_store.data.get("provider") or {}).get("api_key") or ""))
        except Exception:
            data["quick_model_metadata"] = {}
        return data

    def _secret_missing(value):
        v=str(value or "").strip()
        return not v or v in ("***", "••••", "****", "__NEMO_SECRET_STORED__")

    @app.post("/api/settings")
    async def save_settings(req: Request):
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if isinstance(body, dict):
            network_patch=body.get("app_network") if isinstance(body.get("app_network"),dict) else None
            request_client = req.client.host if req.client else ""
            pin_fields = {"pin", "pin_hash", "pin_salt", "pin_hash_algo", "pin_iterations"}
            has_pin_change = bool(pin_fields.intersection(body)) or bool(network_patch and pin_fields.intersection(network_patch))
            if has_pin_change and not _is_local_host(request_client) and request_client != "testclient":
                return JSONResponse({"ok": False, "error": "PIN można ustawiać, zmieniać i usuwać wyłącznie lokalnie na komputerze."}, status_code=403)
            if network_patch is not None:
                oldnw=settings_store.data.get("app_network") or {}
                mergednw={**oldnw, **network_patch}
                try: mergednw["port"]=max(1024,min(65535,int(mergednw.get("port") or 8765)))
                except Exception: mergednw["port"]=8765
                pin=str(network_patch.get("pin") or "")
                if "pin" in network_patch:
                    if pin:
                        if not (4 <= len(pin) <= 8): return JSONResponse({"ok":False,"error":"PIN musi mieć 4–8 znaków."},status_code=400)
                        salt=secrets.token_hex(16); mergednw["pin_salt"]=salt
                        mergednw["pin_hash"]=hashlib.pbkdf2_hmac("sha256",pin.encode(),bytes.fromhex(salt),LAN_PIN_PBKDF2_ITERATIONS).hex()
                        mergednw["pin_hash_algo"]="pbkdf2_sha256"; mergednw["pin_iterations"]=LAN_PIN_PBKDF2_ITERATIONS
                    else:
                        mergednw["pin_salt"]=""; mergednw["pin_hash"]=""; mergednw["pin_hash_algo"]=""; mergednw["pin_iterations"]=0
                mergednw.pop("pin",None); mergednw.pop("pin_editable",None); settings_store.data["app_network"]=mergednw
                body={**body,"app_network":mergednw}
            if "ui_window_mode" in body:
                mode = str(body.get("ui_window_mode") or "").strip().lower()
                if mode not in ("app", "tab"):
                    return JSONResponse({"ok": False, "error": "ui_window_mode musi mieć wartość app albo tab."}, status_code=400)
                settings_store.data["ui_window_mode"] = mode
            if "ui_language" in body:
                ui_lang = str(body.get("ui_language") or "pl").strip().lower()
                if ui_lang not in ("pl", "en"):
                    return JSONResponse({"ok": False, "error": "ui_language musi mieć wartość pl albo en."}, status_code=400)
                body = {**body, "ui_language": ui_lang}
                settings_store.data["ui_language"] = ui_lang
            if "enable_clipboard_tool" in body:
                settings_store.data["enable_clipboard_tool"] = bool(body.get("enable_clipboard_tool"))
            if "allow_browser_session_storage_read" in body:
                settings_store.data["allow_browser_session_storage_read"] = bool(body.get("allow_browser_session_storage_read"))
            if "site_filter" in body:
                from app.site_filter import normalize_site_filter
                try:
                    settings_store.data["site_filter"] = normalize_site_filter(body.get("site_filter"), strict=True)
                except ValueError as exc:
                    return JSONResponse({"ok": False, "error": _safe_api_error(exc, 240)}, status_code=400)
            if "browser_engine" in body and str(body.get("browser_engine") or "cdp").lower() not in {"cdp", "bidi"}:
                return JSONResponse({"ok": False, "error": "browser_engine musi mieć wartość cdp albo bidi."}, status_code=400)
            if "browser_bidi_browser" in body and str(body.get("browser_bidi_browser") or "firefox").lower() not in {"tor", "firefox"}:
                return JSONResponse({"ok": False, "error": "browser_bidi_browser musi mieć wartość tor albo firefox."}, status_code=400)
            if "browser_bidi_port" in body:
                try:
                    bidi_port = int(body.get("browser_bidi_port") or 9223)
                except (TypeError, ValueError):
                    return JSONResponse({"ok": False, "error": "Nieprawidłowy port BiDi."}, status_code=400)
                if bidi_port != 9223:
                    return JSONResponse({"ok": False, "error": "Port BiDi jest przypięty do 9223 (loopback)."}, status_code=400)
            if "tor_browser_path" in body:
                raw_path = str(body.get("tor_browser_path") or "").strip()
                if raw_path:
                    candidate = Path(raw_path).expanduser()
                    if candidate.is_dir():
                        candidate = candidate / "Browser" / ("firefox.exe" if os.name == "nt" else "start-tor-browser")
                    if not candidate.is_file() or (os.name != "nt" and not os.access(candidate, os.X_OK)):
                        return JSONResponse({"ok": False, "error": "Ścieżka Tor Browsera nie wskazuje na poprawny launcher/binarkę."}, status_code=400)
            if "subagent_max_concurrency" in body and not 1 <= int(body["subagent_max_concurrency"]) <= 4:
                return JSONResponse({"ok":False,"error":"subagent_max_concurrency musi być w zakresie 1–4."},status_code=400)
            if "subagent_max_steps" in body and not 3 <= int(body["subagent_max_steps"]) <= 20:
                return JSONResponse({"ok":False,"error":"subagent_max_steps musi być w zakresie 3–20."},status_code=400)
            if "subagent_default_mode" in body and body["subagent_default_mode"] not in ("readonly","research","staging_files"):
                return JSONResponse({"ok":False,"error":"Nieprawidłowy tryb subagentów."},status_code=400)
            if "subagent_model" in body and len(str(body["subagent_model"] or "")) > 200:
                return JSONResponse({"ok":False,"error":"Nazwa modelu subagenta jest za długa."},status_code=400)
            # Unknown legacy settings keys are deliberately ignored.
            for k in ("ui_language", "ui_theme", "custom_system_prompt", "reinject_every", "default_access_mode", "default_thinking_level", "max_tool_calls_per_task", "browser", "browser_engine", "browser_bidi_browser", "browser_bidi_port", "tor_browser_path", "system_prompt_enabled", "ask_before_risky", "app_network", "auto_update_check", "mcp_mode", "vision_mode", "vision_models", "subagents_enabled", "subagent_max_concurrency", "subagent_max_steps", "subagent_default_mode", "subagent_model"):
                if k in body:
                    settings_store.data[k] = body[k]
            if "mcp_servers" in body and isinstance(body["mcp_servers"], list):
                previous_servers=settings_store.data.get("mcp_servers") or []
                incoming_servers=[dict(x) for x in body["mcp_servers"] if isinstance(x,dict)]
                # Match by stable server identity first; preserve secrets represented by UI placeholders.
                for index,server in enumerate(incoming_servers):
                    identity=(str(server.get("name") or ""),str(server.get("transport") or "stdio"),str(server.get("command") or ""),str(server.get("url") or ""))
                    previous=next((x for x in previous_servers if isinstance(x,dict) and (str(x.get("name") or ""),str(x.get("transport") or "stdio"),str(x.get("command") or ""),str(x.get("url") or ""))==identity),None)
                    if previous is None and index<len(previous_servers):
                        candidate=previous_servers[index]
                        if isinstance(candidate,dict) and str(candidate.get("transport") or "stdio")==identity[1]:previous=candidate
                    _restore_secret_placeholders(server,previous)
                settings_store.data["mcp_servers"] = incoming_servers
            if "llm" in body and isinstance(body["llm"], dict):
                incoming_llm=dict(body["llm"])
                incoming_llm.pop("_api_key_set",None)
                old_llm=settings_store.data.get("llm") or {}
                if _secret_missing(incoming_llm.get("api_key")):
                    incoming_llm["api_key"]=old_llm.get("api_key","")
                if isinstance(incoming_llm.get("fallback_models"),list):
                    old_fallbacks=old_llm.get("fallback_models") or []
                    merged_fallbacks=[]
                    for item in incoming_llm["fallback_models"]:
                        fb=dict(item or {})
                        match=next((old for old in old_fallbacks if isinstance(old,dict) and all(old.get(k)==fb.get(k) for k in ("provider","base_url","model"))),{})
                        if _secret_missing(fb.get("api_key")):fb["api_key"]=match.get("api_key","")
                        fb.pop("_api_key_set",None)
                        merged_fallbacks.append(fb)
                    incoming_llm["fallback_models"]=merged_fallbacks
                settings_store.data.setdefault("llm", {}).update(incoming_llm)
            if "provider_profiles" in body and isinstance(body["provider_profiles"], dict):
                old_profiles=settings_store.data.get("provider_profiles") or {}
                new_profiles={pid:dict(profile or {}) for pid,profile in old_profiles.items()}
                for pid, profile in body["provider_profiles"].items():
                    prof=dict(profile or {})
                    old_prof=old_profiles.get(pid) or {}
                    if prof.get("clear_api_key") is True:
                        prof["api_key"]=""
                    elif _secret_missing(prof.get("api_key")):
                        prof["api_key"]=old_prof.get("api_key","")
                    prof.pop("clear_api_key",None);prof.pop("_api_key_set",None)
                    new_profiles[pid]={**old_prof,**prof}
                settings_store.data["provider_profiles"] = new_profiles
            if "provider" in body and isinstance(body["provider"], dict):
                incoming_provider=dict(body["provider"])
                active_pid=str(incoming_provider.get("template") or "openai_compatible")
                old_active=settings_store.data.get("provider") or {}
                old_profile=(settings_store.data.get("provider_profiles") or {}).get(active_pid) or {}
                clear_active_api_key = incoming_provider.get("clear_api_key") is True
                if clear_active_api_key:
                    incoming_provider["api_key"]=""
                elif _secret_missing(incoming_provider.get("api_key")):
                    incoming_provider["api_key"]=(old_profile.get("api_key") or (old_active.get("api_key","") if str(old_active.get("template") or "openai_compatible")==active_pid else ""))
                incoming_provider.pop("clear_api_key",None);incoming_provider.pop("_api_key_set",None)
                settings_store.data["provider"] = incoming_provider
                body["provider"]=incoming_provider
                # keep current profile and legacy llm fields in sync
                llm = settings_store.data.setdefault("llm", {})
                profile_id = str(body["provider"].get("template") or "openai_compatible")
                existing_profile=settings_store.data.setdefault("provider_profiles", {}).get(profile_id) or {}
                provider_profile=dict(body["provider"])
                if clear_active_api_key:
                    provider_profile["api_key"]=""
                elif provider_profile.get("clear_api_key") is True:
                    provider_profile["api_key"]=""
                elif _secret_missing(provider_profile.get("api_key")):
                    provider_profile["api_key"]=existing_profile.get("api_key","")
                provider_profile.pop("clear_api_key",None);provider_profile.pop("_api_key_set",None)
                settings_store.data.setdefault("provider_profiles", {})[profile_id] = {**existing_profile,**provider_profile}
                for mk in ("base_url","api_key","model","temperature","max_tokens","timeout","context_window","provider"):
                    if mk in body["provider"]:
                        llm[mk] = body["provider"][mk]
                try:
                    from app.reasoning_config import sanitize_context_window
                    llm["context_window"] = sanitize_context_window(llm.get("context_window", 0), 0)
                except Exception:
                    pass
                if "provider" not in body["provider"] and "template" in body["provider"]:
                    llm["provider"] = "openai"
            if "providers" in body and isinstance(body["providers"], list):
                settings_store.data["providers"] = body["providers"]
            from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level
            active_llm = settings_store.data.get("llm") or {}
            thinking_caps = get_model_thinking_capabilities(str(active_llm.get("model") or ""), str(active_llm.get("provider") or ""), str(active_llm.get("base_url") or ""), provider_models.get_cached_model_metadata(str(active_llm.get("base_url") or ""), str(active_llm.get("model") or ""), str(active_llm.get("api_key") or "")))
            requested_thinking = settings_store.data.get("default_thinking_level", "off")
            thinking_result = coerce_thinking_level(requested_thinking, thinking_caps) if active_llm.get("model") else {"effective_level": requested_thinking, "coerced": False}
            settings_store.data["default_thinking_level"] = thinking_result["effective_level"]
            settings_store.save()
            if str(settings_store.data.get("browser_engine") or "cdp").lower() == "cdp":
                try:
                    from app.tools.browser_engine import shutdown_browser_bidi
                    await shutdown_browser_bidi()
                except Exception:
                    pass
            with SESSION_LOCK:
                active_sessions=list(SESSIONS.values())
            for s in active_sessions:
                try:
                    s.update_settings(settings_store.data, thinking_level=settings_store.data.get("default_thinking_level"), llm_config=settings_store.data.get("llm"), touch=False)
                    if "mcp_servers" in body or "mcp_mode" in body:
                        await s.refresh_mcp_tools(force=True)
                except Exception:
                    pass
        out=_redact_credentials(settings_store.data)
        nw=out.setdefault("app_network",{}); nw["pin_set"]=bool(nw.get("pin_hash")); nw.pop("pin_hash",None); nw.pop("pin_salt",None); nw.pop("pin_hash_algo",None); nw.pop("pin_iterations",None); nw.pop("pin",None)
        out["thinking_capabilities"] = thinking_caps
        out["default_thinking_level"] = thinking_result["effective_level"]
        return {"ok": True, "settings": out, "thinking_level": thinking_result["effective_level"], "thinking_capabilities": thinking_caps, "thinking_level_coerced": thinking_result["coerced"]}

    @app.get("/api/memory")
    async def memory_list(
        q: str | None = None,
        category: str | None = None,
        status: str | None = None,
        source: str | None = None,
        project: str | None = None,
        limit: int = 200,
    ):
        from app.memory_store import (
            MemoryCorruptionError,
            MemoryStore,
            MemoryValidationError,
        )

        store = MemoryStore(ROOT)
        st = (status or "active").strip().lower()
        cat_arg = (category or "").strip().lower() or None
        src_arg = (source or "").strip().lower() or None
        proj_arg = (project or "").strip() or None
        try:
            cap = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            cap = 200
        try:
            query = (q or "").strip()
            if query:
                items = store.search_entries(
                    query,
                    status=st,
                    source=src_arg,
                    category=cat_arg,
                    project=proj_arg,
                    limit=cap,
                )
            else:
                items = store.list_entries(
                    status=st,
                    source=src_arg,
                    category=cat_arg,
                    project=proj_arg,
                    limit=cap,
                )
            return {"items": items}
        except MemoryValidationError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=400)
        except MemoryCorruptionError:
            return JSONResponse({"ok": False, "error": "memory_store_corrupt"}, status_code=503)

    @app.post("/api/memory")
    async def memory_save(req: Request):
        if _is_restore_in_progress():
            return _restore_busy_response()
        from app.memory_store import (
            MAX_API_TAG_LEN,
            MAX_API_TAGS,
            MAX_API_TEXT_LEN,
            PUBLIC_API_MEMORY_SOURCES,
            MemoryConflictError,
            MemoryCorruptionError,
            MemoryNotFoundError,
            MemoryStore,
            MemoryValidationError,
            normalize_category_lossy,
        )

        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

        raw_text = body.get("text") if body.get("text") is not None else body.get("content")
        text = str(raw_text or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "empty"}, status_code=400)
        if len(text) > MAX_API_TEXT_LEN:
            return JSONResponse({"ok": False, "error": "limit_exceeded", "limit": MAX_API_TEXT_LEN}, status_code=413)

        cat = normalize_category_lossy(body.get("category") or "knowledge")
        project = str(body.get("project") or "").strip()
        if "source" not in body or body.get("source") is None:
            source = "user_explicit"
        elif isinstance(body.get("source"), str) and body["source"].strip().lower() in PUBLIC_API_MEMORY_SOURCES:
            source = body["source"].strip().lower()
        else:
            return JSONResponse({"ok": False, "error": "invalid_source"}, status_code=400)

        kwargs: dict[str, Any] = {
            "text": text,
            "category": cat,
            "project": project,
            "tags": body.get("tags") if "tags" in body else [],
            "source": source,
            "source_session_id": body.get("source_session_id"),
            "supersedes_id": body.get("supersedes_id"),
            "pinned": bool(body.get("pinned", False)) if isinstance(body.get("pinned", False), bool) else body.get("pinned"),
            "max_text_len": MAX_API_TEXT_LEN,
            "max_tags": MAX_API_TAGS,
            "max_tag_len": MAX_API_TAG_LEN,
        }
        if "confidence" in body:
            kwargs["confidence"] = body.get("confidence")
        if "expires_at" in body:
            kwargs["expires_at"] = body.get("expires_at")
        if "ttl_hours" in body:
            kwargs["ttl_hours"] = body.get("ttl_hours")

        store = MemoryStore(ROOT)
        try:
            rec = store.add_entry(**kwargs)
            return {"ok": True, "item": rec}
        except MemoryValidationError as exc:
            status_code = 413 if exc.code == "limit_exceeded" else 400
            return JSONResponse({"ok": False, "error": exc.code}, status_code=status_code)
        except MemoryNotFoundError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=404)
        except MemoryConflictError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=409)
        except MemoryCorruptionError:
            return JSONResponse({"ok": False, "error": "memory_store_corrupt"}, status_code=503)

    @app.put("/api/memory/{memory_id}")
    async def memory_update(memory_id: str, req: Request):
        if _is_restore_in_progress():
            return _restore_busy_response()
        from app.memory_store import (
            MAX_API_TEXT_LEN,
            MemoryConflictError,
            MemoryCorruptionError,
            MemoryNotFoundError,
            MemoryStore,
            MemoryValidationError,
        )

        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

        raw_text = body.get("text") if body.get("text") is not None else body.get("content")
        text = str(raw_text or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "empty"}, status_code=400)
        if len(text) > MAX_API_TEXT_LEN:
            return JSONResponse({"ok": False, "error": "limit_exceeded", "limit": MAX_API_TEXT_LEN}, status_code=413)

        store = MemoryStore(ROOT)
        try:
            rec = store.update_entry(memory_id, text=text, max_text_len=MAX_API_TEXT_LEN)
            return {"ok": True, "item": rec}
        except MemoryNotFoundError:
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
        except MemoryConflictError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=409)
        except MemoryValidationError as exc:
            status_code = 413 if exc.code == "limit_exceeded" else 400
            return JSONResponse({"ok": False, "error": exc.code}, status_code=status_code)
        except MemoryCorruptionError:
            return JSONResponse({"ok": False, "error": "memory_store_corrupt"}, status_code=503)

    @app.patch("/api/memory/{memory_id}")
    async def memory_patch(memory_id: str, req: Request):
        if _is_restore_in_progress():
            return _restore_busy_response()
        from app.memory_store import (
            MAX_API_TAG_LEN,
            MAX_API_TAGS,
            MAX_API_TEXT_LEN,
            PUBLIC_API_MEMORY_SOURCES,
            MemoryConflictError,
            MemoryCorruptionError,
            MemoryNotFoundError,
            MemoryStore,
            MemoryValidationError,
            normalize_category_lossy,
        )

        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)

        updates: dict[str, Any] = {}
        if "text" in body or "content" in body:
            raw_text = body.get("text") if "text" in body else body.get("content")
            text = str(raw_text or "").strip()
            if not text:
                return JSONResponse({"ok": False, "error": "empty"}, status_code=400)
            if len(text) > MAX_API_TEXT_LEN:
                return JSONResponse({"ok": False, "error": "limit_exceeded", "limit": MAX_API_TEXT_LEN}, status_code=413)
            updates["text"] = text
        if "category" in body:
            updates["category"] = normalize_category_lossy(body.get("category"))
        if "project" in body:
            updates["project"] = str(body.get("project") or "").strip()
        if "tags" in body:
            updates["tags"] = body.get("tags")
        if "source" in body:
            raw_src = body.get("source")
            if isinstance(raw_src, str) and raw_src.strip().lower() in PUBLIC_API_MEMORY_SOURCES:
                updates["source"] = raw_src.strip().lower()
            else:
                return JSONResponse({"ok": False, "error": "invalid_source"}, status_code=400)
        if "source_session_id" in body:
            updates["source_session_id"] = body.get("source_session_id")
        if "confidence" in body:
            updates["confidence"] = body.get("confidence")
        if "expires_at" in body:
            updates["expires_at"] = body.get("expires_at")
        if "ttl_hours" in body:
            updates["ttl_hours"] = body.get("ttl_hours")
        if "supersedes_id" in body:
            updates["supersedes_id"] = body.get("supersedes_id")
        if "pinned" in body:
            updates["pinned"] = body.get("pinned")

        store = MemoryStore(ROOT)
        try:
            rec = store.update_entry(
                memory_id,
                max_text_len=MAX_API_TEXT_LEN,
                max_tags=MAX_API_TAGS,
                max_tag_len=MAX_API_TAG_LEN,
                **updates,
            )
            return {"ok": True, "item": rec}
        except MemoryNotFoundError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=404)
        except MemoryConflictError as exc:
            return JSONResponse({"ok": False, "error": exc.code}, status_code=409)
        except MemoryValidationError as exc:
            status_code = 413 if exc.code == "limit_exceeded" else 400
            return JSONResponse({"ok": False, "error": exc.code}, status_code=status_code)
        except MemoryCorruptionError:
            return JSONResponse({"ok": False, "error": "memory_store_corrupt"}, status_code=503)

    @app.delete("/api/memory/{memory_id}")
    async def memory_delete(memory_id: str):
        if _is_restore_in_progress():
            return _restore_busy_response()
        from app.memory_store import MemoryCorruptionError, MemoryStore

        store = MemoryStore(ROOT)
        try:
            if not store.delete_entry(memory_id):
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            return {"ok": True}
        except MemoryCorruptionError:
            return JSONResponse({"ok": False, "error": "memory_store_corrupt"}, status_code=503)

    @app.get("/api/learning")
    async def get_learning():
        data = learning_store.snapshot()
        session_items = extract_sessions(ROOT, 25)["sessions"]
        pending = [p for p in data["proposals"] if p.get("status") == "pending"]
        return {"ok": True, "proposals": pending, "rules": data["rules"], "stats": learning_store.stats(session_items)}

    @app.post("/api/learning/analyze")
    async def analyze_learning(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        try:
            limit = max(3, min(25, int((body or {}).get("limit", 10))))
        except (TypeError, ValueError):
            limit = 10
        async with LEARNING_ANALYZE_LOCK:
            extracted = extract_sessions(ROOT, limit)
            sessions = extracted["sessions"]
            ids = extracted["session_ids"]
            ui_lang = _ui_lang()
            if len(ids) < 2 and not extracted["explicit_durable_instruction"]:
                too_few_msg = (
                    "Not enough history to reliably detect recurring patterns. At least 2 sessions or an explicit durable user instruction are required."
                    if ui_lang == "en"
                    else "Za mało historii do wiarygodnego rozpoznania powtarzalnych wzorców. Potrzebne są co najmniej 2 sesje albo wyraźna trwała instrukcja użytkownika."
                )
                return JSONResponse({"ok": True, "proposals": [], "message": too_few_msg})
            from nanomuse.config import LLMSettings
            from nanomuse.llm.factory import create_llm
            from nanomuse.schema import Message
            from app.reasoning_config import resolve_thinking, normalize_level
            from app.learning import build_learning_analysis_prompt
            cfg = dict(settings_store.data.get("llm") or {})
            provider = str(cfg.get("provider") or "openai")
            model = str(cfg.get("model") or "gpt-4o-mini")
            try: configured_tokens = int(cfg.get("max_tokens") or 4096)
            except (TypeError, ValueError): configured_tokens = 4096
            max_tokens = min(32768, max(8192, configured_tokens))
            try: timeout = min(3600.0, max(10.0, float(cfg.get("timeout") or 180)))
            except (TypeError, ValueError): timeout = 180.0
            level = settings_store.data.get("default_thinking_level") or "off"
            base_url = str(cfg.get("base_url") or "").strip()
            extra = resolve_thinking(level, model, provider, max_tokens=max_tokens, base_url=base_url,
                                     model_metadata=provider_models.get_cached_model_metadata(base_url, model, str(cfg.get("api_key") or "")))
            pass_reasoning = bool(extra) and normalize_level(level) not in ("auto", "off")
            model_cfg = LLMSettings(
                provider=provider, model=model,
                base_url=(str(cfg.get("base_url") or "").strip() or None), api_key=str(cfg.get("api_key") or ""),
                temperature=0.2, max_tokens=max_tokens, timeout=timeout, stream=False, max_retries=0,
                tool_mode="auto", vision="off", pass_reasoning=pass_reasoning, extra_body=extra)
            llm = create_llm(model_cfg, data_dir=ROOT / "data")
            safe_context = redact_text(json.dumps(extracted, ensure_ascii=False), 60000)
            system_prompt, user_prefix = build_learning_analysis_prompt(ui_lang)
            try:
                response = await llm.ask([Message.system(system_prompt), Message.user(user_prefix + safe_context)], tools=None, tool_choice="none")
                raw_content = getattr(response, "content", None)
                if not raw_content:
                    try: raw_content = getattr(response.to_message(), "content", None)
                    except Exception: raw_content = None
                if isinstance(raw_content, list):
                    raw_content = " ".join(str(x.get("text") or "") for x in raw_content if isinstance(x, dict))
                if not raw_content:
                    reasoning = getattr(response, "reasoning_content", None) or getattr(response, "reasoning", None)
                    detail = "Model reasoning zwrócił pusty content; odpowiedź mogła zostać zużyta przez budżet myślenia."
                    if reasoning: detail += " Model zwrócił wyłącznie reasoning."
                    raise ValueError(detail)
                parsed = parse_reflection_json(redact_text(raw_content, 24000))
                proposals = validate_model_proposals(parsed, set(ids))
                durable_ids = set(extracted.get("explicit_durable_session_ids") or [])
                proposals = [p for p in proposals if len({e.get("session_id") for e in p.get("evidence", [])}) >= 2 or bool({e.get("session_id") for e in p.get("evidence", [])} & durable_ids)]
                added = learning_store.add_proposals(proposals, set(ids))
                learning_store.finish_cycle(ids)
                if ui_lang == "en":
                    message = (f"Added {len(added)} proposals for review. None are active without your approval." if added else "Analysis finished. No sufficiently recurring new patterns were found to propose.")
                else:
                    message = (f"Dodano {len(added)} propozycji do poczekalni. Żadna nie jest aktywna bez Twojej akceptacji." if added else "Analiza zakończona. Nie znaleziono wystarczająco powtarzalnych, nowych wzorców do zaproponowania.")
                return {"ok": True, "proposals": added, "message": message, "stats": learning_store.stats(sessions)}
            except Exception as exc:
                import httpx
                raw = str(exc) or type(exc).__name__
                safe = redact_text(raw, 500)
                if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
                    reason = "Przekroczono limit czasu odpowiedzi modelu."
                elif getattr(exc, "status_code", None) == 429 or "429" in raw:
                    reason = "Dostawca modelu odrzucił żądanie: HTTP 429 (limit zapytań lub kredytów)."
                elif isinstance(exc, ValueError):
                    reason = safe
                else:
                    status = getattr(exc, "status_code", None)
                    reason = f"API modelu zwróciło HTTP {status}: {safe}" if status else f"{type(exc).__name__}: {safe}"
                reason = redact_text(reason, 500)
                return JSONResponse({"ok": False, "error": "learning_analysis_failed", "message": "Analiza nie powiodła się: " + reason, "kind": type(exc).__name__}, status_code=502)

    @app.post("/api/learning/proposals/{proposal_id}/approve")
    async def approve_learning_proposal(proposal_id: str, req: Request):
        try: body = await req.json()
        except Exception: body = {}
        try: rule = learning_store.approve(proposal_id, body if isinstance(body, dict) else {})
        except ValueError as exc: return JSONResponse({"ok": False, "error": _safe_api_error(exc)}, status_code=400)
        if not rule: return JSONResponse({"ok": False, "error": "proposal_not_found"}, status_code=404)
        return {"ok": True, "rule": rule}

    @app.post("/api/learning/proposals/{proposal_id}/reject")
    async def reject_learning_proposal(proposal_id: str):
        if not learning_store.reject(proposal_id): return JSONResponse({"ok": False, "error": "proposal_not_found"}, status_code=404)
        return {"ok": True}

    @app.patch("/api/learning/rules/{rule_id}")
    async def patch_learning_rule(rule_id: str, req: Request):
        try: body = await req.json()
        except Exception: body = {}
        if not isinstance(body, dict): return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)
        try: rule = learning_store.update_rule(rule_id, body)
        except ValueError as exc: return JSONResponse({"ok": False, "error": _safe_api_error(exc)}, status_code=400)
        if not rule: return JSONResponse({"ok": False, "error": "rule_not_found"}, status_code=404)
        return {"ok": True, "rule": rule}

    @app.delete("/api/learning/rules/{rule_id}")
    async def delete_learning_rule(rule_id: str):
        if not learning_store.delete_rule(rule_id): return JSONResponse({"ok": False, "error": "rule_not_found"}, status_code=404)
        return {"ok": True}

    @app.get("/api/analytics")
    async def get_analytics(range: str = "7d"):
        selected = range if range in {"24h", "7d", "30d"} else "7d"
        return analytics_store.aggregate(selected)

    @app.post("/api/analytics/reset")
    async def reset_analytics():
        try:
            analytics_store.reset()
            return {"ok": True}
        except Exception as exc:
            _log_http_exception("POST /api/analytics/reset", exc)
            return JSONResponse({"ok": False, "error": "analytics_reset_failed"}, status_code=500)

    @app.get("/api/sessions")
    async def list_sessions(q: str | None = None):
        if q and q.strip():
            return {"sessions": await asyncio.to_thread(session_persist.search_sessions, ROOT, q)}
        return {"sessions": await asyncio.to_thread(session_persist.list_sessions, ROOT)}

    @app.get("/api/recipes")
    async def list_browser_recipes():
        from app.browser_recipes import RecipeStore
        try:
            return {"ok": True, "recipes": RecipeStore(ROOT).list()}
        except Exception as exc:
            _log_http_exception("GET /api/recipes", exc)
            return JSONResponse({"ok": False, "error": type(exc).__name__}, status_code=500)

    @app.get("/api/recipes/{recipe_id}")
    async def get_browser_recipe(recipe_id: str):
        from app.browser_recipes import RecipeStore
        try:
            return {"ok": True, "recipe": RecipeStore(ROOT).get(recipe_id)}
        except FileNotFoundError:
            return JSONResponse({"ok": False, "error": "recipe_not_found"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc, 240)}, status_code=400)

    @app.post("/api/recipes")
    async def save_browser_recipe(req: Request):
        from app.browser_recipes import RecipeStore
        try:
            body = await req.json()
            recipe = (body or {}).get("recipe") if isinstance(body, dict) and "recipe" in body else body
            saved = RecipeStore(ROOT).save(recipe)
            return {"ok": True, "recipe": saved}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc, 300)}, status_code=400)

    @app.post("/api/recipes/{recipe_id}/run")
    async def run_browser_recipe(recipe_id: str, req: Request):
        from app.browser_recipes import BrowserRecipeRunner, RecipeStore
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        body = body if isinstance(body, dict) else {}
        sid = str(body.get("session_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", sid):
            return JSONResponse({"ok": False, "error": "session_id_required"}, status_code=400)
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        try:
            _sid, sess = get_or_create_session(sid)
            runner = BrowserRecipeRunner(RecipeStore(ROOT), Path(sess.workspace))
            result = await runner.run(recipe_id, params=params, tab_index=body.get("tab_index"))
            return JSONResponse(result, status_code=200 if result.get("ok") else 422)
        except FileNotFoundError:
            return JSONResponse({"ok": False, "error": "recipe_not_found"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"{type(exc).__name__}: {_safe_api_error(exc, 260)}"}, status_code=400)

    @app.delete("/api/recipes/{recipe_id}")
    async def delete_browser_recipe(recipe_id: str):
        from app.browser_recipes import RecipeStore
        try:
            deleted = RecipeStore(ROOT).delete(recipe_id)
            return {"ok": True, "deleted": deleted, "recipe_id": recipe_id}
        except Exception as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc, 240)}, status_code=400)

    @app.get("/api/session/{session_id}")
    async def get_session(session_id: str):
        # Check if session exists on disk first
        data = session_persist.load_session_data(ROOT, session_id)
        if not data:
            return JSONResponse({"ok": False, "error": "Session not found"}, status_code=404)
        sid, sess = get_or_create_session(session_id)
        llm_cfg = _redact_credentials(getattr(sess, "llm_config", None) or data.get("llm") or settings_store.data.get("llm") or {})
        data = _redact_credentials(data)
        return {
            "ok": True,
            "session_id": sid,
            "access_mode": getattr(sess, "access_mode", data.get("access_mode", "workspace")),
            "thinking_level": getattr(sess, "thinking_level", data.get("thinking_level", settings_store.get("default_thinking_level", "off"))),
            "llm": llm_cfg,
            "title": getattr(sess, "title", data.get("title", "")),
            "created_at": getattr(sess, "created_at", data.get("created_at")),
            "updated_at": data.get("updated_at"),
            "messages": _serialize_history_messages(sess),
            "plan": getattr(sess, "plan", []) or [],
            "plan_first": bool(getattr(sess, "plan_first", False)),
            "pending_plan": getattr(sess, "pending_plan", None),
            "exact_mode": bool(getattr(sess, "exact_mode", False)),
            "branch_meta": getattr(sess, "branch_meta", None),
            "workspace_dir_name": getattr(sess, "workspace_dir_name", sid),
            "interrupted": bool(INTERRUPTED_SESSIONS.get(sid) or getattr(sess, "interrupted", False)),
            "run_ledger_degraded": bool(getattr(sess, "run_ledger_degraded", False)),
            **(
                {"run_ledger_error": str(getattr(sess, "run_ledger_error"))}
                if getattr(sess, "run_ledger_degraded", False) and getattr(sess, "run_ledger_error", None)
                else {}
            ),
        }

    @app.get("/api/sessions/{session_id}/skills")
    async def get_session_skills(session_id: str):
        data = session_persist.load_session_data(ROOT, session_id)
        if not data:
            return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
        _, sess = get_or_create_session(session_id)
        return {"ok": True, "active_skills": copy.deepcopy(getattr(sess, "active_skills", []) or []),
                "warnings": list(getattr(sess, "skill_warnings", []) or [])}

    @app.get("/api/sessions/{session_id}/memory-trace")
    async def get_session_memory_trace(session_id: str):
        with SESSION_LOCK:
            sess = SESSIONS.get(session_id)
        if sess is None:
            data = session_persist.load_session_data(ROOT, session_id)
            if not data:
                return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
            return {"ok": True, "session_id": session_id, "items": []}
        trace = copy.deepcopy(getattr(sess, "last_memory_trace", []) or [])
        return {"ok": True, "session_id": session_id, "items": trace}

    @app.get("/api/sessions/{session_id}/runs")
    async def list_session_runs(session_id: str, limit: int = 50):
        data = session_persist.load_session_data(ROOT, session_id)
        with SESSION_LOCK:
            in_ram = session_id in SESSIONS
        if not data and not in_ram:
            return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
        from app.run_ledger import RunLedgerCorruptionError, RunLedgerStore
        try:
            safe_limit = max(1, min(200, int(limit or 50)))
            runs = await asyncio.to_thread(RunLedgerStore(ROOT).list_runs, session_id, safe_limit)
        except RunLedgerCorruptionError:
            return JSONResponse({"ok": False, "error": "run_ledger_corrupt"}, status_code=503)
        except Exception as exc:
            _log_http_exception("GET /api/sessions/{session_id}/runs", exc)
            return JSONResponse({"ok": False, "error": "run_ledger_error"}, status_code=500)
        return {"ok": True, "session_id": session_id, "runs": runs}

    @app.get("/api/sessions/{session_id}/runs/{run_id}")
    async def get_session_run_detail(session_id: str, run_id: str):
        data = session_persist.load_session_data(ROOT, session_id)
        with SESSION_LOCK:
            in_ram = session_id in SESSIONS
        if not data and not in_ram:
            return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
        from app.run_ledger import RunLedgerCorruptionError, RunLedgerStore
        try:
            run = await asyncio.to_thread(RunLedgerStore(ROOT).get_run, run_id, include_steps=True)
        except RunLedgerCorruptionError:
            return JSONResponse({"ok": False, "error": "run_ledger_corrupt"}, status_code=503)
        except Exception as exc:
            _log_http_exception("GET /api/sessions/{session_id}/runs/{run_id}", exc)
            return JSONResponse({"ok": False, "error": "run_ledger_error"}, status_code=500)
        if not run or str(run.get("session_id") or "") != session_id:
            return JSONResponse({"ok": False, "error": "run_not_found"}, status_code=404)
        return {"ok": True, "session_id": session_id, "run": run}

    @app.post("/api/sessions/{session_id}/runs/{run_id}/discard")
    async def discard_session_run(session_id: str, run_id: str):
        if _is_restore_in_progress():
            return _restore_busy_response()
        if os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") == "1":
            return JSONResponse({"ok": False, "error": "read_only_shutdown"}, status_code=503)
        data = session_persist.load_session_data(ROOT, session_id)
        with SESSION_LOCK:
            in_ram = session_id in SESSIONS
        if not data and not in_ram:
            return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
        from app.run_ledger import RunLedgerCorruptionError, RunLedgerStore, RunLedgerValidationError
        try:
            res = await asyncio.to_thread(RunLedgerStore(ROOT).discard_run, run_id, session_id=session_id)
        except RunLedgerValidationError as exc:
            status_code = 404 if exc.code == "run_not_found" else 409
            return JSONResponse({"ok": False, "error": exc.code}, status_code=status_code)
        except RunLedgerCorruptionError:
            return JSONResponse({"ok": False, "error": "run_ledger_corrupt"}, status_code=503)
        except Exception as exc:
            _log_http_exception("POST /api/sessions/{session_id}/runs/{run_id}/discard", exc)
            return JSONResponse({"ok": False, "error": "run_ledger_error"}, status_code=500)
        if res is None:
            return JSONResponse({"ok": False, "error": "read_only_shutdown"}, status_code=503)
        if res.get("was_latest_interrupted"):
            INTERRUPTED_SESSIONS[session_id] = False
            with SESSION_LOCK:
                sess_obj = SESSIONS.get(session_id)
                if sess_obj is not None:
                    try:
                        sess_obj.interrupted = False
                    except Exception:
                        pass
            try:
                path = session_persist.session_path(ROOT, session_id)
                if path.is_file():
                    fresh_data = session_persist.load_session_data(ROOT, session_id)
                    if isinstance(fresh_data, dict) and fresh_data.get("interrupted"):
                        fresh_data["interrupted"] = False
                        session_persist._robust_write_json(path, fresh_data)
                        try:
                            session_persist._update_index_entry(ROOT, path, fresh_data)
                        except Exception:
                            pass
            except Exception:
                pass
        return {
            "ok": True,
            "session_id": session_id,
            "run_id": run_id,
            "status": "discarded",
            "interrupted": bool(INTERRUPTED_SESSIONS.get(session_id, False)),
        }

    async def _disable_session_skills(session_id: str, names: list[str] | None = None):
        active = ACTIVE_CHATS.get(session_id)
        if active and active.get("task") and not active["task"].done():
            return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
        data = session_persist.load_session_data(ROOT, session_id)
        if not data:
            return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
        _, sess = get_or_create_session(session_id)
        removed = sess._deactivate_skills(names)
        from nanomuse.schema import Message
        for name in removed:
            sess.messages.append(Message.system(
                f"[Skill /{name} wyłączony przez użytkownika — ignoruj wcześniejsze instrukcje tego skilla]"
            ))
        sess._emit_active_skills_updated()
        if not await asyncio.to_thread(sess.save, touch=True):
            return JSONResponse({"ok": False, "error": "session_save_failed"}, status_code=500)
        return {"ok": True, "disabled": removed, "active_skills": copy.deepcopy(sess.active_skills),
                "warnings": list(getattr(sess, "skill_warnings", []) or [])}

    @app.delete("/api/sessions/{session_id}/skills/{name}")
    async def delete_session_skill(session_id: str, name: str):
        return await _disable_session_skills(session_id, [name])

    @app.delete("/api/sessions/{session_id}/skills")
    async def delete_all_session_skills(session_id: str):
        return await _disable_session_skills(session_id, None)

    @app.post("/api/sessions/{session_id}/branch")
    async def branch_session(session_id: str, req: Request):
        body=await req.json() if (await req.body()) else {}
        idx=body.get("message_index",body.get("index"))
        if not isinstance(idx,int): return JSONResponse({"ok":False,"error":"message_index_required"},status_code=400)
        with SESSION_LOCK:
            active=ACTIVE_CHATS.get(session_id)
        if active and active.get("task") and not active["task"].done(): return JSONResponse({"ok":False,"error":"task_active"},status_code=409)
        data=session_persist.load_session_data(ROOT,session_id)
        if not data: return JSONResponse({"ok":False,"error":"session_not_found"},status_code=404)
        with SESSION_LOCK:parent=SESSIONS.get(session_id)
        if parent is None:
            from app.nemo_session import NemoSession
            parent=NemoSession(ROOT,settings_store.data,session_id,data.get("access_mode") or "workspace",load_existing=True)
        msgs=list(parent.messages or [])
        if idx<0 or idx>=len(msgs): return JSONResponse({"ok":False,"error":"bad_index"},status_code=400)
        from app.branching import branch_messages
        sliced,branch_error=branch_messages(msgs,idx)
        if branch_error:return JSONResponse({"ok":False,"error":branch_error},status_code=400)
        new_id=new_session_id()
        _,child=get_or_create_session(new_id,getattr(parent,"access_mode","workspace"))
        normalized=[]
        for item in sliced:
            if isinstance(item,dict):
                parsed=session_persist._load_message(item)
                if parsed is None:return JSONResponse({"ok":False,"error":"invalid_branch_message"},status_code=422)
                normalized.append(parsed)
            else:normalized.append(item)
        child.messages=normalized;child.archived_messages=[];child.user_msg_count=sum(1 for m in sliced if getattr(m,"role",None)=="user" or (isinstance(m,dict) and m.get("role")=="user"))
        from app.branching import inherit_branch_state
        inherit_branch_state(parent, child)
        child.attachments=copy.deepcopy(getattr(parent,"attachments",[]) or [])
        child.active_skills=copy.deepcopy(getattr(parent,"active_skills",[]) or [])
        _rebind_branch_attachment_owners(child.messages,child.attachments,new_id)
        ensure_prompt = getattr(child, "_ensure_system_prompt", None)
        reconcile_skills = getattr(child, "_reconcile_skill_context_after_rebuild", None)
        if callable(ensure_prompt):
            ensure_prompt()
        if callable(reconcile_skills):
            reconcile_skills()
        parent_title=str(getattr(parent,"title","") or "Rozmowa")
        child.title=(str(body.get("title") or ("🌿 "+parent_title+" (gałąź)")))[:80]
        source_ws=Path(parent.workspace).resolve()
        dest_ws=Path(child.workspace).resolve()
        workspace_copy=False;workspace_size=0
        try:
            if source_ws.is_dir():
                for item in source_ws.rglob("*"):
                    if item.is_file() and not item.is_symlink():workspace_size+=item.stat().st_size
                if workspace_size<=80*1024*1024:
                    shutil.copytree(source_ws,dest_ws,dirs_exist_ok=True,symlinks=True);workspace_copy=True
        except Exception:workspace_copy=False
        try:
            from app.attachments import copy_branch_attachments
            copy_branch_attachments(ROOT, new_id, source_ws, dest_ws, child.attachments or [])
        except Exception:
            pass
        child.branch_meta={"branched_from_session_id":session_id,"branched_from_title":parent_title,"branched_at_index":idx,"branched_at":time.time(),"workspace_copied":workspace_copy,"workspace_size_bytes":workspace_size}
        child.save(touch=True)
        return {"ok":True,"session_id":new_id,"title":child.title,"workspace_dir_name":child.workspace_dir_name,"branch_meta":child.branch_meta,"messages_count":len(sliced)}

    @app.post("/api/session/new")
    async def new_session(req: Request):
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        access_mode = (body or {}).get("access_mode") or settings_store.get("default_access_mode", "workspace")
        if access_mode not in ("workspace", "local", "full"):
            return JSONResponse({"ok": False, "error": "Invalid access_mode"}, status_code=400)
        sid = new_session_id()
        sid, sess = get_or_create_session(sid, access_mode)
        return {"ok": True, "session_id": sid, "workspace_dir_name": getattr(sess, "workspace_dir_name", sid), "access_mode": access_mode, "thinking_level": getattr(sess, "thinking_level", settings_store.get("default_thinking_level", "off")), "llm": _redact_credentials(getattr(sess, "llm_config", settings_store.data.get("llm") or {}))}

    @app.post("/api/session/reset")
    async def reset_session(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        with SESSION_LOCK:
            sess = SESSIONS.get(sid)
            if sess:
                sess.reset(True)
        return {"ok": True}

    @app.post("/api/session/access")
    async def set_access(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        mode = body.get("access_mode", "workspace")
        try:
            applied = set_session_access_mode(sid, mode)
        except ValueError as exc:
            return {"ok": False, "error": _safe_api_error(exc)}
        return {"ok": True, "access_mode": applied}

    @app.post("/api/thinking")
    async def set_default_thinking(req: Request):
        """Persist the quick reasoning selector and apply it to the active session."""
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        level = str((body or {}).get("thinking_level") or "").strip().lower()
        if level not in {"auto", "off", "low", "medium", "high", "max"}:
            return JSONResponse({"ok": False, "error": "Nieprawidłowy poziom myślenia."}, status_code=400)
        sid = (body or {}).get("session_id")
        previous = settings_store.data.get("default_thinking_level", "off")
        try:
            from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level
            active_llm = settings_store.data.get("llm") or {}
            caps = get_model_thinking_capabilities(str(active_llm.get("model") or ""), str(active_llm.get("provider") or ""), str(active_llm.get("base_url") or ""), provider_models.get_cached_model_metadata(str(active_llm.get("base_url") or ""), str(active_llm.get("model") or ""), str(active_llm.get("api_key") or "")))
            result = coerce_thinking_level(level, caps) if active_llm.get("model") else {"effective_level": level, "coerced": False}
            effective = result["effective_level"]
            settings_store.set("default_thinking_level", effective)
            applied = set_session_thinking_level(str(sid), effective) if sid else effective
            return {"ok": True, "default_thinking_level": effective, "thinking_level": applied or effective, "thinking_capabilities": caps, "thinking_level_coerced": result["coerced"]}
        except Exception as exc:
            _log_http_exception("POST /api/session/thinking", exc)
            settings_store.data["default_thinking_level"] = previous
            try:
                settings_store.save()
            except Exception:
                pass
            return JSONResponse({"ok": False, "error": _safe_api_error(f"Nie udało się zapisać poziomu myślenia: {type(exc).__name__}: {exc}")}, status_code=500)

    @app.post("/api/session/thinking")
    async def set_thinking(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        level = body.get("thinking_level", "off")
        try:
            applied = set_session_thinking_level(sid, level)
        except ValueError as exc:
            return {"ok": False, "error": _safe_api_error(exc)}
        return {"ok": True, "thinking_level": applied}

    @app.post("/api/session/exact")
    async def set_exact_mode(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        exact = bool(body.get("exact_mode", False))
        _, sess = get_or_create_session(sid)
        sess.update_settings(settings_store.data, exact_mode=exact, touch=True)
        return {"ok": True, "exact_mode": exact}

    @app.post("/api/model/quick-switch")
    async def quick_switch_model(req: Request):
        try: body=await req.json()
        except Exception: return JSONResponse({"ok":False,"error":"Nieprawidłowe żądanie."},status_code=400)
        if not isinstance(body,dict): return JSONResponse({"ok":False,"error":"Nieprawidłowe żądanie."},status_code=400)
        source=str(body.get("source") or "profile");profile_id=str(body.get("profile_id") or "");model=str(body.get("model") or "").strip()
        if not model or len(model)>200:return JSONResponse({"ok":False,"error":"Nieprawidłowa nazwa modelu."},status_code=400)
        cfg=None
        if source=="fallback":
            try:index=int(body.get("index"))
            except Exception:index=-1
            fallbacks=(settings_store.data.get("llm") or {}).get("fallback_models") or []
            if index<0 or index>=len(fallbacks) or not isinstance(fallbacks[index],dict):return JSONResponse({"ok":False,"error":"Nie znaleziono skonfigurowanego modelu fallback."},status_code=404)
            item=fallbacks[index]
            if str(item.get("model") or "")!=model:return JSONResponse({"ok":False,"error":"Model fallback zmienił się — odśwież selektor."},status_code=409)
            profile_id=str(item.get("provider") or "openai_compatible")
            cfg={"template":profile_id,"base_url":str(item.get("base_url") or ""),"api_key":item.get("api_key") or "","model":model}
        else:
            profile=(settings_store.data.get("provider_profiles") or {}).get(profile_id)
            if not isinstance(profile,dict):return JSONResponse({"ok":False,"error":"Nie znaleziono zapisanego profilu dostawcy."},status_code=404)
            allowed={str(profile.get("model") or "")}
            cache=settings_store.data.get("models_cache") or {}
            cache_url=str(profile.get("base_url") or "").strip().rstrip("/")
            cached_models=cache.get(cache_url,[]) if isinstance(cache,dict) else []
            for cached_model in cached_models if isinstance(cached_models,list) else []:
                value=cached_model if isinstance(cached_model,str) else (cached_model.get("id") or cached_model.get("name") or "") if isinstance(cached_model,dict) else ""
                if value:allowed.add(str(value))
            chain=(settings_store.data.get("llm") or {}).get("fallback_chain") or {}
            for entry in chain.values():
                if isinstance(entry,dict) and str(entry.get("profile_id") or "")==profile_id and entry.get("model"):allowed.add(str(entry["model"]))
            if model not in allowed:return JSONResponse({"ok":False,"error":"Model nie należy do zapisanego profilu ani jego fallbacków."},status_code=400)
            if profile_id not in ("ollama","lmstudio") and not _provider_key_is_valid(profile_id,profile):
                return JSONResponse({"ok":False,"error":"Ten profil nie ma prawidłowego klucza API dla wybranego providera."},status_code=403)
            cfg=dict(profile);cfg["template"]=profile_id;cfg["model"]=model
        old_provider=settings_store.data.get("provider") or {}
        if not cfg.get("api_key"):
            cfg["api_key"]=(settings_store.data.get("provider_profiles") or {}).get(profile_id,{}).get("api_key") or (old_provider.get("api_key","") if str(old_provider.get("template") or "")==profile_id else "")
        if profile_id not in ("ollama","lmstudio") and not _provider_key_is_valid(profile_id,{"api_key":cfg.get("api_key") or ""}):
            return JSONResponse({"ok":False,"error":"Brak prawidłowego klucza API dla wybranego providera."},status_code=403)
        cfg.pop("_api_key_set",None);settings_store.data["provider"]=cfg
        if profile_id:settings_store.data.setdefault("provider_profiles",{}).setdefault(profile_id,{}).update({**cfg,"model":model})
        llm=settings_store.data.setdefault("llm",{})
        for key in ("provider","base_url","api_key","model","temperature","max_tokens","timeout","context_window"):
            if key in cfg:llm[key]=cfg[key]
        from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level
        thinking_caps = get_model_thinking_capabilities(str(llm.get("model") or ""), str(llm.get("provider") or ""), str(llm.get("base_url") or ""), provider_models.get_cached_model_metadata(str(llm.get("base_url") or ""), str(llm.get("model") or ""), str(llm.get("api_key") or "")))
        thinking_result = coerce_thinking_level(settings_store.data.get("default_thinking_level", "off"), thinking_caps)
        settings_store.data["default_thinking_level"] = thinking_result["effective_level"]
        settings_store.save()
        with SESSION_LOCK:active_sessions=list(SESSIONS.values())
        for sess in active_sessions:
            try:sess.update_settings(settings_store.data,llm_config=llm,touch=False)
            except Exception:pass
        for sess in active_sessions:
            try: sess.update_settings(settings_store.data, thinking_level=thinking_result["effective_level"], llm_config=llm, touch=False)
            except Exception: pass
        return {"ok":True,"profile_id":profile_id,"provider":cfg.get("template"),"model":model,"thinking_level":thinking_result["effective_level"],"thinking_capabilities":thinking_caps,"thinking_level_coerced":thinking_result["coerced"]}

    @app.post("/api/provider/models")
    async def list_provider_models(req: Request):
        body = await req.json() if (await req.body()) else {}
        base_url = (body or {}).get("base_url") or (settings_store.data.get("llm") or {}).get("base_url") or ""
        api_key = (body or {}).get("api_key")
        if not api_key:
            # UI deliberately keeps secrets blank; prefer explicit profile id,
            # then base-URL match, then active legacy config.
            profiles=settings_store.data.get("provider_profiles") or {}
            profile_id=str((body or {}).get("template") or "")
            match=profiles.get(profile_id) if profile_id else None
            if not isinstance(match,dict) or not match.get("api_key"):
                match=next((prof for prof in profiles.values() if isinstance(prof,dict) and prof.get("base_url")==base_url and prof.get("api_key")),None)
            api_key=(match or {}).get("api_key") or (settings_store.data.get("llm") or {}).get("api_key") or ""
        save_cache = bool((body or {}).get("save", True))
        models = await provider_models.fetch_provider_models(base_url, api_key)
        if save_cache and models and base_url:
            cache = settings_store.data.setdefault("models_cache", {})
            if isinstance(cache, dict):
                cache[str(base_url).strip().rstrip('/')] = models
                settings_store.save()
        return {"ok": True, "models": models}

    @app.get("/api/provider/stats")
    async def get_provider_stats():
        from app.settings_store import load_provider_stats
        stats = load_provider_stats(ROOT)
        return {"ok": True, "stats": stats}

    @app.post("/api/provider/stats/clear")
    async def clear_provider_stats_endpoint():
        from app.settings_store import clear_provider_stats
        clear_provider_stats(ROOT)
        return {"ok": True}

    @app.delete("/api/session/{session_id}")
    async def delete_session(session_id: str):
        with SESSION_LOCK:
            active=ACTIVE_CHATS.get(session_id)
            task=active.get("task") if isinstance(active,dict) else None
            if task is not None and not task.done():
                return JSONResponse({"ok":False,"error":"task_active"},status_code=409)
            SESSIONS.pop(session_id, None)
            ACTIVE_CHATS.pop(session_id, None)
            CHAT_LOCKS.pop(session_id, None)
            INTERRUPTED_SESSIONS.pop(session_id, None)
        ok = session_persist.delete_session(ROOT, session_id)
        return {"ok": ok}

    @app.post("/api/session/rename")
    async def rename_session(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        title = str((body or {}).get("title") or "").strip()
        if not sid:
            return JSONResponse({"ok": False, "error": "missing_session"}, status_code=400)
        if not title:
            return JSONResponse({"ok": False, "error": "empty_title"}, status_code=400)
        title = title[:80]
        _, sess = get_or_create_session(sid)
        sess.title = title
        try:
            sess.save(touch=True)
        except Exception:
            pass
        return {"ok": True, "session_id": sid, "title": title}

    @app.post("/api/session/message/edit")
    async def edit_session_message(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        idx = (body or {}).get("index")
        content = (body or {}).get("content")
        if not sid or not isinstance(idx, int):
            return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
        with SESSION_LOCK:
            active = ACTIVE_CHATS.get(sid)
        if active and active.get("task") and not active["task"].done():
            return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
        _, sess = get_or_create_session(sid)
        msgs = getattr(sess, "messages", []) or []
        if idx < 0 or idx >= len(msgs):
            return JSONResponse({"ok": False, "error": "bad_index"}, status_code=400)
        m = msgs[idx]
        old_content = getattr(m, "content", None) if not isinstance(m, dict) else m.get("content")
        try:
            if hasattr(m, "content"):
                m.content = "" if content is None else str(content)
            elif isinstance(m, dict):
                m["content"] = "" if content is None else str(content)
            else:
                return JSONResponse({"ok": False, "error": "unsupported_message"}, status_code=400)
        except Exception as exc:
            _log_http_exception("POST /api/session/message/edit", exc)
            return JSONResponse({"ok": False, "error": "edit_failed"}, status_code=500)
        if not sess.save(touch=True):
            if hasattr(m, "content"): m.content = old_content
            elif isinstance(m, dict): m["content"] = old_content
            return JSONResponse({"ok": False, "error": "save_failed"}, status_code=500)
        return {"ok": True}

    @app.post("/api/session/message/delete")
    async def delete_session_message(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        idx = (body or {}).get("index")
        if not sid or not isinstance(idx, int):
            return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
        with SESSION_LOCK:
            active = ACTIVE_CHATS.get(sid)
        if active and active.get("task") and not active["task"].done():
            return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
        _, sess = get_or_create_session(sid)
        msgs = getattr(sess, "messages", []) or []
        if idx < 0 or idx >= len(msgs):
            return JSONResponse({"ok": False, "error": "bad_index"}, status_code=400)
        backup = list(msgs)
        try:
            msgs.pop(idx)
            sess.messages = msgs
            if not sess.save(touch=True):
                sess.messages = backup
                return JSONResponse({"ok": False, "error": "save_failed"}, status_code=500)
        except Exception as exc:
            _log_http_exception("POST /api/session/message/delete", exc)
            sess.messages = backup
            return JSONResponse({"ok": False, "error": "delete_failed"}, status_code=500)
        return {"ok": True}

    @app.post("/api/session/plan-first")
    async def set_plan_first(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        enabled = bool(body.get("enabled", False))
        _, sess = get_or_create_session(sid, body.get("access_mode"))
        sess.plan_first = enabled
        sess.save(touch=False)
        return {"ok": True, "plan_first": enabled}

    @app.post("/api/chat/plan/approve")
    async def approve_plan(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        _, sess = get_or_create_session(sid)
        pending = getattr(sess, "pending_plan", None)
        if not isinstance(pending, dict) or not pending.get("steps"):
            return JSONResponse({"ok": False, "error": "no_pending_plan"}, status_code=409)
        from app.plan import normalize_plan, mark_plan_started
        approved = {"title": pending.get("title") or "Plan", "steps": normalize_plan(pending["steps"])}
        sess.plan = approved["steps"]
        sess._plan_title = approved["title"]
        mark_plan_started(sess.plan)
        sess.pending_plan = None
        sess._plan_execution_instruction = ("Realizuj zatwierdzony plan po kolei i weryfikuj dostarczone rezultaty. "
            "plan_update stosuj tylko przy istotnej zmianie statusu; obsługuje aliasy step_id/id/step/index/step_index oraz batch updates/done_steps. "
            "Łącz aktualizacje z narzędziami roboczymi, gdy to możliwe; nie wykonuj osobnej, pustej tury tylko dla checklisty. "
            "Nie oznaczaj kroku jako done, dopóki jego rezultat nie jest sprawdzony.")
        sess._emit_plan(approved["title"], approved["steps"])
        sess.save(touch=False)
        return {"ok": True, "plan": approved}

    @app.post("/api/chat/plan/cancel")
    async def cancel_plan(req: Request):
        body = await req.json()
        sid = body.get("session_id")
        _, sess = get_or_create_session(sid)
        sess.pending_plan = None
        sess.save(touch=False)
        return {"ok": True}

    @app.post("/api/attachments/upload")
    async def upload_attachments(req: Request):
        try: form=await req.form(max_files=MAX_UPLOAD_FILES,max_fields=30)
        except Exception as e:
            msg=str(e)
            if "Too many files" in msg or "Too many fields" in msg:
                return JSONResponse({"ok":False,"error":"upload_batch_limit"},status_code=413)
            return JSONResponse({"ok":False,"error":"multipart_unavailable: "+msg[:100]},status_code=400)
        sid=str(form.get("session_id") or "").strip()
        if not sid: sid,_=get_or_create_session(None)
        _,sess=get_or_create_session(sid)
        files=[v for _,v in form.multi_items() if hasattr(v,"read") and hasattr(v,"filename")]
        if not files:return JSONResponse({"ok":False,"error":"no_files"},status_code=400)
        from app.attachments import prepare_upload
        out=[];prepared=[];total_bytes=0
        def rollback_uploads():
            ids={str(a.get("id")) for a in prepared}
            sess.attachments=[a for a in (sess.attachments or []) if str(a.get("id")) not in ids]
            for a in prepared:
                for key in ("path","preview_path"):
                    value=a.get(key)
                    if value:
                        try:Path(value).unlink(missing_ok=True)
                        except Exception:pass
        for f in files:
            raw=await f.read(20*1024*1024+1)
            if len(raw)>20*1024*1024:
                rollback_uploads()
                return JSONResponse({"ok":False,"error":"file_too_large","name":f.filename},status_code=413)
            total_bytes+=len(raw)
            if total_bytes>MAX_UPLOAD_BATCH_BYTES:
                rollback_uploads()
                return JSONResponse({"ok":False,"error":"upload_batch_too_large"},status_code=413)
            try:a=await asyncio.to_thread(prepare_upload,ROOT,sid,f.filename or "plik",raw,f.content_type or "",getattr(sess,"workspace_dir_name",None))
            except Exception as e:
                rollback_uploads()
                return JSONResponse({"ok":False,"error":_safe_api_error(e)},status_code=400)
            prepared.append(a);sess.attachments.append(a);out.append({k:a.get(k) for k in ("id","owner_session_id","name","mime","size","kind","text","text_chars","workspace_rel_path")})
        sess.save(touch=False)
        return {"ok":True,"session_id":sid,"attachments":out}

    @app.get("/api/attachment/{session_id}/{attachment_id}")
    async def get_attachment(session_id: str, attachment_id: str):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}",session_id) or not re.fullmatch(r"[a-f0-9]{32}",attachment_id):return JSONResponse({"ok":False,"error":"bad_id"},status_code=400)
        meta=session_persist.load_session_data(ROOT,session_id)
        refs=(meta or {}).get("attachments") or []
        a=next((x for x in refs if x.get("id")==attachment_id),None)
        if not a:return JSONResponse({"ok":False,"error":"not_found"},status_code=404)
        path=Path(str(a.get("preview_path") or a.get("path") or "")).resolve();base=(ROOT/"data"/"uploads").resolve()
        if base not in path.parents or not path.is_file():return JSONResponse({"ok":False,"error":"not_found"},status_code=404)
        media_type="image/jpeg" if a.get("preview_path") else (a.get("mime") or "application/octet-stream")
        return FileResponse(path,media_type=media_type,filename=a.get("name") or path.name)

    @app.get("/api/sessions/{session_id}/workspace/download")
    async def download_session_workspace_file(session_id: str, path: str, req: Request):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session_id):
            return JSONResponse({"ok": False, "error": "bad_session_id"}, status_code=400)
        try:
            _, sess = get_or_create_session(session_id)
            base = Path(sess.workspace).resolve()
            candidate = (base / path).resolve()
            if not candidate.is_relative_to(base) or candidate == base or not candidate.is_file():
                return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)
            # FileResponse sets a safe RFC-compatible Content-Disposition filename.
            return FileResponse(candidate, filename=candidate.name, media_type="application/octet-stream")
        except (ValueError, OSError):
            return JSONResponse({"ok": False, "error": "not_found"}, status_code=404)

    @app.post("/api/vision/test")
    async def test_vision(req: Request):
        body=await req.json() if (await req.body()) else {};sid=str(body.get("session_id") or "")
        settings=settings_store.data; submitted=body.get("vision_models") if isinstance(body,dict) else None; candidates=[x for x in (submitted if isinstance(submitted,list) else (settings.get("vision_models") or [])) if isinstance(x,dict) and x.get("enabled",True)]
        test_settings=dict(settings); test_settings["vision_models"]=candidates; test_mode=str(body.get("vision_mode") or "dedicated") if isinstance(body,dict) else "dedicated"
        if not candidates:return {"ok":False,"error":"Brak aktywnych modeli Vision."}
        from app.attachments import analyze_images
        from PIL import Image
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png",delete=False,dir="/tmp") as f: test_path=f.name
        try:
            Image.new("RGB",(1,1),(255,255,255)).save(test_path)
            a={"id":"vision-test","name":"test-1x1.png","kind":"image","path":test_path,"owner_session_id":sid}
            _,_,label=await analyze_images(ROOT,test_settings,(settings.get("llm") or {}),[a],"Odpowiedz tylko: TEST OK",mode="dedicated")
            return {"ok":True,"model":label}
        except Exception as e:return {"ok":False,"error":_safe_api_error(e, 600)}
        finally:
            try:Path(test_path).unlink(missing_ok=True)
            except Exception:pass

    @app.post("/api/chat")
    async def chat(req: Request):
        if _is_restore_in_progress():
            return _restore_busy_response()
        body = await req.json()
        sid = body.get("session_id")
        text = (body.get("text") or "").strip()
        access_mode = body.get("access_mode")
        raw_resume_run_id = body.get("resume_run_id")
        resume_run_id = str(raw_resume_run_id).strip() if raw_resume_run_id is not None and str(raw_resume_run_id).strip() else None
        raw_resume_mode = body.get("resume_mode")
        resume_mode = "verify" if raw_resume_mode is None or str(raw_resume_mode).strip() == "" else str(raw_resume_mode).strip().lower()
        resume_run_data: dict[str, Any] | None = None
        if resume_run_id is not None:
            from app.run_ledger import (
                VALID_RESUMABLE_STATUSES,
                VALID_RESUME_MODES,
                RunLedgerCorruptionError,
                RunLedgerStore,
            )
            if os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") == "1":
                return JSONResponse({"ok": False, "error": "read_only_shutdown"}, status_code=503)
            if resume_mode not in VALID_RESUME_MODES:
                return JSONResponse({"ok": False, "error": "invalid_resume_mode"}, status_code=400)
            req_sid = str(sid or "").strip()
            if not req_sid:
                return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
            with SESSION_LOCK:
                in_ram = req_sid in SESSIONS
                cur_active = ACTIVE_CHATS.get(req_sid)
                active_running = bool(
                    cur_active and cur_active.get("task") is not None and not cur_active["task"].done()
                )
            disk_data = session_persist.load_session_data(ROOT, req_sid)
            if not disk_data and not in_ram:
                return JSONResponse({"ok": False, "error": "session_not_found"}, status_code=404)
            if active_running:
                return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
            try:
                resume_run_data = await asyncio.to_thread(
                    RunLedgerStore(ROOT).get_run, resume_run_id, include_steps=True
                )
            except RunLedgerCorruptionError:
                return JSONResponse({"ok": False, "error": "run_ledger_corrupt"}, status_code=503)
            except Exception as exc:
                _log_http_exception("POST /api/chat resume lookup", exc)
                return JSONResponse({"ok": False, "error": "run_ledger_error"}, status_code=500)
            if not resume_run_data or str(resume_run_data.get("session_id") or "") != req_sid:
                return JSONResponse({"ok": False, "error": "run_not_found"}, status_code=404)
            if str(resume_run_data.get("status") or "") not in VALID_RESUMABLE_STATUSES:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "run_not_resumable",
                        "status": str(resume_run_data.get("status") or ""),
                    },
                    status_code=409,
                )
            try:
                existing_child = await asyncio.to_thread(
                    RunLedgerStore(ROOT).find_active_child_run, resume_run_id
                )
            except RunLedgerCorruptionError:
                return JSONResponse({"ok": False, "error": "run_ledger_corrupt"}, status_code=503)
            except Exception as exc:
                _log_http_exception("POST /api/chat resume child lookup", exc)
                return JSONResponse({"ok": False, "error": "run_ledger_error"}, status_code=500)
            if existing_child is not None:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "run_already_resumed",
                        "child_run_id": str(existing_child["run_id"]),
                    },
                    status_code=409,
                )
            sid = req_sid
        if _is_restore_in_progress():
            return _restore_busy_response()
        sid, sess = get_or_create_session(sid, access_mode)
        if resume_run_id is None and not text and not (body.get("attachment_ids") or []):
            return JSONResponse({"ok": False, "error": "empty"}, status_code=400)

        sess.plan_first = bool(body.get("plan_first", getattr(sess, "plan_first", False)))
        sess.exact_mode = bool(body.get("exact_mode", getattr(sess, "exact_mode", False)))
        attach_ids=body.get("attachment_ids") if isinstance(body.get("attachment_ids"),list) else []
        attachments=sorted(
            (a for a in (getattr(sess,"attachments",[]) or []) if a.get("id") in attach_ids),
            key=lambda a: (str(a.get("workspace_rel_path") or a.get("name") or ""), str(a.get("id") or "")),
        )
        attach_blocks=[]; image_paths=[]; vision_label=""
        if attachments:
            try:
                from app.attachments import ensure_attachment_workspace_copy
                for attachment in attachments:
                    ensure_attachment_workspace_copy(ROOT, sid, Path(sess.workspace), attachment)
                sess.save(touch=False)
            except Exception:
                pass
        for a in attachments:
            workspace_rel = a.get("workspace_rel_path") or Path(str(a.get("path") or a.get("name") or "plik")).name
            if a.get("text"):
                from app.provenance import wrap_untrusted_content
                att_origin = str(a.get("name") or workspace_rel)
                wrapped_att = wrap_untrusted_content(
                    a.get("text"),
                    source="attachment",
                    origin=att_origin,
                    extra_meta={"workspace_rel": workspace_rel, "chars": a.get("text_chars")},
                )
                attach_blocks.append(wrapped_att)
            elif a.get("kind")=="image": attach_blocks.append(f"[Obraz: {a.get('name')} | plik w workspace: {workspace_rel}]")
        vision_summary=""
        vision_pending=any(a.get("kind")=="image" for a in attachments)
        if attach_blocks:
            base_text = "\n\n".join(attach_blocks) + ("\n\n" + text if text else "")
        else:
            base_text = text
        # Ephemeral only: actual provider used in this run; never persisted into session history.
        sess._analytics_provider_history = []
        if resume_run_id is None and bool(body.get("plan_first", False)):
            plan_run_id = str(uuid.uuid4())
            plan_started = time.monotonic()
            plan_message_start = len(getattr(sess, "messages", []) or [])
            async def plan_gen():
                yield "data: " + json.dumps({"type":"meta","session_id":sid,"run_id":plan_run_id,"access_mode":getattr(sess,"access_mode","workspace")},ensure_ascii=False) + "\n\n"
                try:
                    plan_text=base_text
                    # Text-only planning must have a defined image list as well.
                    vision_summary=""
                    image_paths=[]
                    vision_label=""
                    if vision_pending:
                        yield "data: "+json.dumps({"type":"status","state":"working","text":"Analizuję obraz — uruchamiam modele Vision…","run_id":plan_run_id},ensure_ascii=False)+"\n\n"
                        from app.attachments import analyze_images
                        def vision_status(msg):
                            # status event yielded via queue-like list, flushed below
                            progress_messages.append(msg)
                        progress_messages=[]
                        vision_summary,image_paths,vision_label=await analyze_images(ROOT,settings_store.data,getattr(sess,"llm_config",{}) or {},attachments,text,mode=settings_store.data.get("vision_mode","auto"),on_status=vision_status)
                        for msg in progress_messages: yield "data: "+json.dumps({"type":"status","state":"working","text":msg,"run_id":plan_run_id},ensure_ascii=False)+"\n\n"
                        if vision_summary:plan_text += "\n\n[Analiza obrazów przez Vision: "+vision_label+"]\n"+vision_summary
                        elif vision_label:plan_text += "\n[Obraz wysłany do modelu Vision: "+vision_label+"]"
                        yield "data: "+json.dumps({"type":"status","state":"working","text":"Przekazuję opis do głównego modelu…","run_id":plan_run_id},ensure_ascii=False)+"\n\n"
                    draft = await sess.propose_plan(plan_text, lambda ev: None, image_paths=image_paths, attachments=attachments)
                    answer = "## " + str(draft.get("title") or "Plan") + "\n" + "\n".join(f"{i+1}. {x.get('text','')}" for i,x in enumerate(draft.get("steps") or [])) + "\n\nZatwierdź plan, popraw go albo anuluj — nie rozpocząłem żadnych działań."
                    yield "data: " + json.dumps({"type":"plan_draft","run_id":plan_run_id,"title":draft.get("title"),"steps":draft.get("steps",[]),"text":answer},ensure_ascii=False) + "\n\n"
                except asyncio.CancelledError:
                    try:
                        await asyncio.to_thread(_record_run_analytics, sess, sid, plan_message_start, plan_started,
                                                {"last_state": "stopped"}, None, False, "", 1)
                    except Exception:
                        pass
                    raise
                except Exception as e:
                    from app.error_utils import sanitize_error
                    try:
                        await asyncio.to_thread(_record_run_analytics, sess, sid, plan_message_start, plan_started,
                                                {"error": True, "error_text": _safe_api_error(e, 900), "exception_name": type(e).__name__},
                                                None, True, type(e).__name__, 1)
                    except Exception:
                        pass
                    yield "data: " + json.dumps({"type":"error","run_id":plan_run_id,"text":"Planowanie nie powiodło się: "+sanitize_error(f"{type(e).__name__}: {e}",900)},ensure_ascii=False) + "\n\n"
                else:
                    try:
                        await asyncio.to_thread(_record_run_analytics, sess, sid, plan_message_start, plan_started,
                                                {}, None, False, "", 1)
                    except Exception:
                        pass
                yield "data: " + json.dumps({"type":"done","session_id":sid,"run_id":plan_run_id},ensure_ascii=False) + "\n\n"
            return StreamingResponse(plan_gen(),media_type="text/event-stream")

        run_id = str(uuid.uuid4())
        run_started = time.monotonic()
        run_message_start = len(getattr(sess, "messages", []) or [])
        run_telemetry: dict[str, Any] = {"last_state": "", "error": False, "error_text": ""}
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        cancel_event = asyncio.Event()
        pause_event = asyncio.Event()
        resume_event = asyncio.Event()
        resume_event.set()
        stream_connected = True

        def emit(ev):
            data = ev.data if isinstance(getattr(ev, "data", None), dict) else {}
            if ev.type == "status":
                run_telemetry["last_state"] = str(data.get("state") or "")
                if data.get("state") == "tool_budget_exhausted":
                    run_telemetry["budget_exceeded"] = True
                if data.get("state") == "stopped":
                    run_telemetry["stopped"] = True
            elif ev.type == "error":
                run_telemetry["error"] = True
                run_telemetry["error_text"] = str(data.get("text") or "")
            if not stream_connected:
                return
            if cancel_event.is_set(): return
            item={"type": ev.type, **(ev.data or {}), "run_id": run_id}
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                # Bound memory if a slow/disconnected browser cannot consume events.
                try: queue.get_nowait()
                except Exception: pass
                try: queue.put_nowait(item)
                except Exception: pass

        with SESSION_LOCK:
            old=ACTIVE_CHATS.get(sid)
            chat_lock=CHAT_LOCKS.setdefault(sid,asyncio.Lock())
        if old:
            if resume_run_id is not None:
                old_task = old.get("task")
                if old_task is None or (isinstance(old_task, asyncio.Task) and not old_task.done()):
                    return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
            else:
                old_cancel=old.get("cancel");old_task=old.get("task")
                if isinstance(old_cancel,asyncio.Event):old_cancel.set()
                if isinstance(old_task,asyncio.Task) and not old_task.done():
                    old_task.cancel()
                    try:await asyncio.wait_for(asyncio.shield(old_task),timeout=2.5)
                    except Exception:pass

        if resume_run_id is None:
            INTERRUPTED_SESSIONS[sid]=False
        async def run_and_stream():
            from app.nemo_session import ChatEvent
            had_error=False
            ledger_prestart_ok = False
            ledger_prestart_degraded = False
            claim_rejected = False
            prev_interrupted = bool(
                INTERRUPTED_SESSIONS.get(sid, False) or getattr(sess, "interrupted", False)
            )
            try:
                async with chat_lock:
                    if cancel_event.is_set(): return
                    # Start the run ledger entry BEFORE Vision analysis and exact-mode propose_plan
                    # so a crash in the pre-chat phase still leaves a durable running record.
                    if os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") != "1" and not _is_restore_in_progress():
                        try:
                            from app.run_ledger import RunLedgerStore, RunLedgerValidationError
                            from app.version import APP_VERSION
                            sess.run_ledger_degraded = False
                            sess.run_ledger_error = None
                            _pre_llm = dict(getattr(sess, "llm_config", None) or (getattr(sess, "app_settings", None) or {}).get("llm") or {})
                            _pre_sens = bool(sess._is_run_ledger_sensitive()) if hasattr(sess, "_is_run_ledger_sensitive") else False
                            _pre_row = await asyncio.to_thread(
                                RunLedgerStore(ROOT).begin_run,
                                run_id=run_id,
                                session_id=sid,
                                kind="chat",
                                parent_run_id=resume_run_id,
                                plan_snapshot=(sess.plan if getattr(sess, "plan", None) else None),
                                model=(str(_pre_llm.get("model") or "") or None),
                                provider=(str(_pre_llm.get("provider") or "") or None),
                                app_version=APP_VERSION,
                                sensitive=_pre_sens,
                            )
                            if _pre_row is not None:
                                ledger_prestart_ok = True
                        except RunLedgerValidationError as _claim_exc:
                            if resume_run_id is not None and _claim_exc.code in {
                                "run_already_resumed",
                                "run_not_resumable",
                                "run_not_found",
                                "run_session_mismatch",
                            }:
                                claim_rejected = True
                                from app.error_utils import sanitize_error
                                await queue.put({
                                    "type": "error",
                                    "error": _claim_exc.code,
                                    "text": sanitize_error(f"{_claim_exc.code}: {_claim_exc}", 400),
                                    "run_id": run_id,
                                })
                                return
                            ledger_prestart_degraded = True
                            if hasattr(sess, "_mark_run_ledger_degraded"):
                                try:
                                    sess._mark_run_ledger_degraded(_claim_exc, "begin_run")
                                except Exception:
                                    pass
                        except Exception as _ledger_exc:
                            ledger_prestart_degraded = True
                            if hasattr(sess, "_mark_run_ledger_degraded"):
                                try:
                                    sess._mark_run_ledger_degraded(_ledger_exc, "begin_run")
                                except Exception:
                                    pass
                    if resume_run_id is not None and ledger_prestart_ok:
                        # Clear interrupted flag only once the resume run has actually started.
                        INTERRUPTED_SESSIONS[sid] = False
                        try:
                            sess.interrupted = False
                        except Exception:
                            pass
                    _chat_run_id = None if ledger_prestart_degraded else run_id
                    task_text=base_text
                    # Local worker variable must exist even for text-only messages.
                    image_paths=[]
                    vision_label=""
                    if resume_run_id is None and vision_pending:
                        emit(ChatEvent("status",{"state":"working","text":"Analizuję obraz — uruchamiam modele Vision…"}))
                        from app.attachments import analyze_images
                        vision_summary,image_paths,vision_label=await analyze_images(ROOT,settings_store.data,getattr(sess,"llm_config",{}) or {},attachments,text,mode=settings_store.data.get("vision_mode","auto"),on_status=lambda msg:emit(ChatEvent("status",{"state":"working","text":msg})))
                        if vision_summary:task_text += "\n\n[Analiza obrazów przez Vision: "+vision_label+"]\n"+vision_summary
                        elif vision_label:task_text += "\n[Obraz wysłany do modelu Vision: "+vision_label+"]"
                        emit(ChatEvent("status",{"state":"working","text":"Przekazuję opis do głównego modelu…"}))
                    if resume_run_id is not None:
                        await sess.chat(
                            task_text,
                            emit,
                            cancel_event=cancel_event,
                            pause_event=pause_event,
                            resume_event=resume_event,
                            attachments=attachments,
                            image_paths=image_paths,
                            _run_id=_chat_run_id,
                            _restore_in_progress_fn=_is_restore_in_progress,
                            _parent_run_id=resume_run_id,
                            _resume_run=resume_run_data,
                            _resume_mode=resume_mode,
                            _is_resume_turn=True,
                        )
                    elif sess.exact_mode and not sess.plan_first and not body.get("skip_exact_plan",False):
                        draft=await sess.propose_plan(text,lambda ev:None,image_paths=image_paths,attachments=attachments)
                        emit(ChatEvent("plan_draft",{"title":draft.get("title"),"steps":draft.get("steps"),"text":"## "+str(draft.get("title") or "Plan")+"\n"+"\n".join(f"{i+1}. {x.get('text','')}" for i,x in enumerate(draft.get("steps") or []))+"\n\nTryb dokładny: plan wykonuję automatycznie, a na końcu weryfikuję wynik."}))
                        sess.plan=draft.get("steps") or [];sess._plan_title=draft.get("title") or "Plan";sess.pending_plan=None;sess._plan_execution_instruction="Realizuj plan po kolei i weryfikuj rezultaty. plan_update stosuj tylko przy istotnej zmianie statusu; łącz batch updates z narzędziami roboczymi i nie wykonuj pustej tury wyłącznie dla checklisty."
                        if ledger_prestart_ok and os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") != "1" and not _is_restore_in_progress():
                            try:
                                from app.run_ledger import RunLedgerStore
                                _plan_sens = bool(sess._is_run_ledger_sensitive()) if hasattr(sess, "_is_run_ledger_sensitive") else False
                                await asyncio.to_thread(
                                    RunLedgerStore(ROOT).update_plan_snapshot,
                                    run_id,
                                    sess.plan,
                                    sensitive=_plan_sens,
                                )
                            except Exception as _plan_exc:
                                ledger_prestart_degraded = True
                                _chat_run_id = None
                                if hasattr(sess, "_mark_run_ledger_degraded"):
                                    try:
                                        sess._mark_run_ledger_degraded(_plan_exc, "update_plan_snapshot")
                                    except Exception:
                                        pass
                        sess._emit_plan(sess._plan_title,sess.plan)
                        execute_text="Zrealizuj zadanie użytkownika: "+task_text+"\n\nPlan wykonania:\n"+"\n".join(f"{i+1}. {x.get('text','')}" for i,x in enumerate(sess.plan))+"\nWykonaj plan, sprawdź rezultaty i podaj wynik. plan_update wywołuj tylko dla istotnych zmian statusu; nie rób osobnej tury wyłącznie dla checklisty."
                        await sess.chat(execute_text,emit,cancel_event=cancel_event,pause_event=pause_event,resume_event=resume_event,attachments=attachments,image_paths=image_paths,_run_id=_chat_run_id,_restore_in_progress_fn=_is_restore_in_progress)
                    else:
                        await sess.chat(task_text,emit,cancel_event=cancel_event,pause_event=pause_event,resume_event=resume_event,attachments=attachments,image_paths=image_paths,_run_id=_chat_run_id,_restore_in_progress_fn=_is_restore_in_progress)
            except asyncio.CancelledError:
                run_telemetry["last_state"] = "stopped"
                try:await queue.put({"type":"status","state":"stopped","run_id":run_id})
                except Exception:pass
            except Exception as e:  # noqa: BLE001
                had_error=True
                run_telemetry["error"] = True
                run_telemetry["exception_name"] = type(e).__name__
                from app.error_utils import format_provider_error_human, sanitize_error
                safe_text=sanitize_error(f"{type(e).__name__}: {e}",900)
                human_err=format_provider_error_human(e,provider=str((settings_store.data.get("llm") or {}).get("provider") or ""),lang=_ui_lang())
                try:
                    import traceback
                    print("NEMO_CHAT_TASK_EXCEPTION: "+sanitize_error(traceback.format_exc(),4000),flush=True)
                except Exception: pass
                await queue.put({"type":"error","text":safe_text,"human_error":human_err,"run_id":run_id})
            finally:
                resume_event.set()
                pause_event.clear()
                if not claim_rejected:
                    if resume_run_id is not None and not ledger_prestart_ok:
                        # Do not let sess.chat()'s self.interrupted=False clear the flag
                        # when no durable resume run actually started.
                        INTERRUPTED_SESSIONS[sid] = bool(
                            prev_interrupted or cancel_event.is_set() or had_error or getattr(sess, "interrupted", False)
                        )
                    else:
                        INTERRUPTED_SESSIONS[sid]=bool(cancel_event.is_set() or had_error or getattr(sess,"interrupted",False))
                    try: sess.interrupted=INTERRUPTED_SESSIONS[sid]
                    except Exception: pass
                    try: sess.save(touch=True)
                    except Exception: pass
                    if not ledger_prestart_degraded and os.environ.get("NEMO_SHUTTING_DOWN_READ_ONLY") != "1" and not _is_restore_in_progress():
                        try:
                            from app.run_ledger import RunLedgerStore
                            final_ledger_status = "interrupted" if INTERRUPTED_SESSIONS[sid] else "completed"
                            await asyncio.to_thread(RunLedgerStore(ROOT).finish_run, run_id, final_ledger_status)
                        except Exception:
                            pass
                    try:
                        await asyncio.to_thread(
                            _record_run_analytics, sess, sid, run_message_start, run_started,
                            run_telemetry, cancel_event, had_error,
                            str(run_telemetry.get("exception_name") or ""),
                        )
                    except Exception:
                        # Telemetry is strictly best-effort and must never affect SSE/session completion.
                        pass
                with SESSION_LOCK:
                    cur=ACTIVE_CHATS.get(sid)
                    if cur and cur.get("task") is task:ACTIVE_CHATS.pop(sid,None)
                try:
                    queue.put_nowait({"type":"done","session_id":sid,"access_mode":getattr(sess,"access_mode","workspace"),"run_id":run_id})
                except asyncio.QueueFull:
                    try: queue.get_nowait()
                    except Exception: pass
                    try: queue.put_nowait({"type":"done","session_id":sid,"access_mode":getattr(sess,"access_mode","workspace"),"run_id":run_id})
                    except Exception: pass

        with SESSION_LOCK:
            if getattr(app.state, "restore_in_progress", False):
                return _restore_busy_response()
            if resume_run_id is not None:
                cur_active = ACTIVE_CHATS.get(sid)
                if cur_active is not None:
                    cur_task = cur_active.get("task")
                    if cur_task is None or (isinstance(cur_task, asyncio.Task) and not cur_task.done()):
                        return JSONResponse({"ok": False, "error": "task_active"}, status_code=409)
            task = asyncio.create_task(run_and_stream())
            ACTIVE_CHATS[sid]={"task":task,"cancel":cancel_event,"pause":pause_event,"resume":resume_event,"paused":False,"emit":emit,"run_id":run_id}

        async def gen():
            nonlocal stream_connected
            completed=False
            meta_payload = {"type":"meta","session_id":sid,"run_id":run_id,"access_mode":getattr(sess,"access_mode","workspace"),"thinking_level":getattr(sess,"thinking_level","off"),"workspace_dir_name":getattr(sess,"workspace_dir_name",sid)}
            if resume_run_id is not None:
                meta_payload["parent_run_id"] = resume_run_id
                meta_payload["resume_mode"] = resume_mode
            yield "data: "+json.dumps(meta_payload,ensure_ascii=False)+"\n\n"
            try:
                while True:
                    item=await queue.get()
                    yield "data: "+json.dumps(item,ensure_ascii=False)+"\n\n"
                    if item.get("type")=="done":
                        completed=True;break
                try:await task
                except Exception:pass
            finally:
                # Disconnect only detaches the event stream; the task remains active.
                stream_connected = False

        return StreamingResponse(gen(),media_type="text/event-stream")

    @app.get("/api/chat/status/{session_id}")
    async def chat_status(session_id: str):
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(session_id)
            sess_obj = SESSIONS.get(session_id)
        degraded = bool(getattr(sess_obj, "run_ledger_degraded", False))
        err = str(getattr(sess_obj, "run_ledger_error")) if degraded and getattr(sess_obj, "run_ledger_error", None) else None
        if not cur:
            payload = {"active": False, "interrupted": bool(INTERRUPTED_SESSIONS.get(session_id, False)), "run_ledger_degraded": degraded}
            if err:
                payload["run_ledger_error"] = err
            return payload
        task = cur.get("task")
        payload = {"active": bool(task and not task.done()), "paused": bool(cur.get("paused",False)), "session_id": session_id, "run_ledger_degraded": degraded}
        if err:
            payload["run_ledger_error"] = err
        return payload

    @app.post("/api/chat/takeover")
    async def chat_takeover(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(sid)
        if not cur or not cur.get("task") or cur["task"].done():
            return JSONResponse({"ok":False,"error":"no_active_chat","active":False},status_code=409)
        pause = cur.get("pause"); resume = cur.get("resume")
        if not isinstance(pause,asyncio.Event) or not isinstance(resume,asyncio.Event):
            return JSONResponse({"ok":False,"error":"pause_not_supported"},status_code=409)
        cur["paused"] = True
        pause.set(); resume.clear()
        emit=cur.get("emit")
        if callable(emit):
            from app.nemo_session import ChatEvent
            emit(ChatEvent("status",{"state":"paused_for_user","text":"Kontrola przejęta — wykonaj ręczne czynności w przeglądarce"}))
        return {"ok":True,"paused":True,"active":True,"message":"Pause requested; agent will pause at the next safe checkpoint."}

    @app.post("/api/chat/resume")
    async def chat_resume(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(sid)
        if not cur or not cur.get("task") or cur["task"].done():
            return JSONResponse({"ok":False,"error":"no_active_chat"},status_code=409)
        pause = cur.get("pause"); resume = cur.get("resume")
        if not isinstance(pause,asyncio.Event) or not isinstance(resume,asyncio.Event):
            return JSONResponse({"ok":False,"error":"pause_not_supported"},status_code=409)
        cur["paused"] = False
        pause.clear(); resume.set()
        emit=cur.get("emit")
        if callable(emit):
            from app.nemo_session import ChatEvent
            emit(ChatEvent("status",{"state":"resumed_after_user","text":"Nemo wznawia zadanie — sprawdza stan przeglądarki"}))
        return {"ok":True,"paused":False,"active":True}

    @app.post("/api/chat/stop")
    async def chat_stop(req: Request):
        body = await req.json() if (await req.body()) else {}
        sid = (body or {}).get("session_id")
        stopped = False
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(sid)
        if cur:
            INTERRUPTED_SESSIONS[sid]=True
            cancel = cur.get("cancel")
            task = cur.get("task")
            resume = cur.get("resume")
            pause = cur.get("pause")
            if isinstance(resume,asyncio.Event): resume.set()
            if isinstance(pause,asyncio.Event): pause.clear()
            if isinstance(cancel, asyncio.Event):
                cancel.set()
                stopped = True
            if isinstance(task, asyncio.Task) and not task.done():
                task.cancel()
                stopped = True
        return {"ok": True, "stopped": stopped}

    @app.post("/api/chat/inject")
    async def chat_inject(req: Request):
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        sid = (body or {}).get("session_id")
        text = str((body or {}).get("text") or "").strip()
        if not sid or not text:
            return JSONResponse({"ok": False, "error": "missing_session_or_text"}, status_code=400)
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(sid)
            sess = SESSIONS.get(sid)
        if not cur or not sess:
            return JSONResponse({"ok": False, "error": "no_active_chat"}, status_code=409)
        task = cur.get("task")
        if not isinstance(task, asyncio.Task) or task.done():
            return JSONResponse({"ok": False, "error": "no_active_chat"}, status_code=409)
        try:
            q = getattr(sess, "_inject_queue", None)
            if q is None:
                sess._inject_queue = []
                q = sess._inject_queue
            q.append(text)
        except Exception as e:
            _log_http_exception("POST /api/session/inject", e)
            return JSONResponse({"ok": False, "error": _safe_api_error(f"{type(e).__name__}: {e}")}, status_code=500)
        return {"ok": True}

    @app.post("/api/heartbeat")
    async def heartbeat(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        closing = bool((body or {}).get("closing"))
        now = time.time()
        with HB_LOCK:
            HB_STATE["last"] = now
            HB_STATE["ever"] = True
            if closing:
                HB_STATE["closing"] = now
            else:
                # A fresh heartbeat means UI is alive (e.g. refresh/navigation back).
                HB_STATE["closing"] = 0.0
        return {"ok": True}

    @app.post("/api/client-closing")
    async def client_closing(req: Request):
        now = time.time()
        with HB_LOCK:
            HB_STATE["closing"] = now
            HB_STATE["ever"] = True
        return {"ok": True}

    @app.post("/api/shutdown")
    async def shutdown(req: Request):
        try:
            (ROOT / "data").mkdir(parents=True, exist_ok=True)
            (ROOT / "data" / "last_shutdown.txt").write_text("manual", encoding="utf-8")
        except Exception:
            pass

        async def _do_graceful():
            try:
                await _graceful_cleanup()
            finally:
                _clear_runtime_file()
                srv = UVICORN_SERVER
                if srv is not None:
                    try:
                        srv.should_exit = True
                    except Exception:
                        pass
                # ostateczny bezpiecznik: twarde wyjście po 3 s, gdyby graceful się zawiesiło
                def _hard():
                    time.sleep(3.0)
                    os._exit(0)
                threading.Thread(target=_hard, daemon=True).start()

        asyncio.create_task(_do_graceful())
        return {"ok": True}

    @app.post("/api/browser/reconnect")
    async def browser_reconnect_endpoint():
        """Sprawdź CDP 9222; jeśli nie działa — uruchom normalne okno
        przeglądarki roboczej (about:blank), niezależnie od trybu okna UI Nemo."""
        from app.tools.browser_engine import browser_status_engine, browser_reconnect_engine
        app_port = _runtime_local_app_port()
        st = await browser_status_engine(app_port=app_port)
        if st.get("connected"):
            return {"ok": True, "already": True, "status": st}
        res = await browser_reconnect_engine(ROOT, app_port=app_port)
        st2 = await browser_status_engine(app_port=app_port)
        return {"ok": bool(st2.get("connected")), "launched": res, "status": st2}

    @app.get("/api/browser/status")
    async def browser_status_endpoint():
        try:
            from app.tools.browser_engine import browser_status_engine
            app_port = _runtime_local_app_port()
            return await browser_status_engine(app_port=app_port)
        except Exception as e:
            return {"connected": False, "tabs": 0, "work_tabs": 0, "error": _safe_api_error(e)}

    @app.post("/api/browser/new_tab")
    async def browser_new_tab(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        url = str((body or {}).get("url") or "https://www.google.com").strip()
        try:
            from app.tools.browser_engine import browser_new_tab_engine
            app_port = _runtime_local_app_port()
            return await browser_new_tab_engine(url=url, app_port=app_port, root=ROOT)
        except Exception as e:
            _log_http_exception("POST /api/browser/new_tab", e)
            return JSONResponse({"ok": False, "error": _safe_api_error(e)}, status_code=500)

    @app.post("/api/browser/focus-active-tab")
    async def browser_focus_active_tab_endpoint():
        """Explicit user action: bring the current CDP work tab to the foreground."""
        try:
            from app.tools.browser_engine import browser_focus_active_tab_engine
            app_port = _runtime_local_app_port()
            result = await browser_focus_active_tab_engine(app_port=app_port)
            return JSONResponse(result, status_code=200 if result.get("ok") else 409)
        except Exception as exc:
            _log_http_exception("POST /api/browser/focus-active-tab", exc)
            return JSONResponse({"ok": False, "error": _safe_api_error(exc)}, status_code=500)

    @app.get("/api/browser/screenshot")
    async def browser_screenshot_endpoint(tab_index: int | None = None, quality: int = 55, full_page: bool = False):
        try:
            from app.tools.browser_engine import browser_screenshot_engine
            app_port = _runtime_local_app_port()
            return await browser_screenshot_engine(app_port=app_port, tab_index=tab_index, quality=quality, full_page=full_page)
        except Exception as e:
            return {"ok": False, "error": _safe_api_error(e)}

    @app.websocket("/api/browser/live-stream")
    async def browser_live_stream_endpoint(websocket: WebSocket):
        """LAN-PIN protected live preview. No request bodies or browser text are logged."""
        client = websocket.client.host if websocket.client else ""
        network = settings_store.data.get("app_network") or {}
        pin_hash = str(network.get("pin_hash") or "")
        if not _is_local_host(client):
            if not pin_hash:
                await websocket.accept()
                await websocket.send_json({
                    "type": "error", "code": 4403,
                    "message": "Zdalny podgląd LIVE wymaga ustawienia kodu PIN w Ustawieniach → Sieć LAN.",
                })
                await websocket.close(code=4403, reason="LAN PIN required")
                return
            expected = _pin_cookie_value()
            supplied = websocket.cookies.get("nemo_lan_auth", "")
            if not expected or not hmac.compare_digest(supplied, expected):
                await websocket.accept()
                await websocket.send_json({
                    "type": "error", "code": 4401,
                    "message": "Wymagane uwierzytelnienie LAN PIN.",
                })
                await websocket.close(code=4401, reason="LAN PIN authentication required")
                return
        await websocket.accept()
        try:
            from app.tools.browser_engine import browser_live_stream
            await browser_live_stream(websocket, app_port=_runtime_local_app_port())
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            try:
                await websocket.send_json({"type": "error", "message": f"Nie udało się uruchomić podglądu LIVE ({type(exc).__name__})."})
            except Exception:
                pass
            try:
                await websocket.close(code=1011)
            except Exception:
                pass


    @app.get("/api/browser/remote/state")
    async def browser_remote_state_endpoint(req: Request, session_id: str | None = None):
        try:
            from app.tools.browser_engine import browser_remote_state_engine
            state = await browser_remote_state_engine(app_port=_runtime_local_app_port())
            with SESSION_LOCK:
                cur = ACTIVE_CHATS.get(session_id) if session_id else None
            task = cur.get("task") if isinstance(cur, dict) else None
            active = bool(task and not task.done())
            paused = bool(cur.get("paused")) if isinstance(cur, dict) else False
            pin_hash = str(((settings_store.data.get("app_network") or {}).get("pin_hash")) or "")
            state.update({
                "agent_active": active, "agent_paused": paused,
                "interactive_allowed": (not active) or paused,
                "requires_lan_pin": bool(req.client and not _is_local_host(req.client.host) and not pin_hash),
            })
            return state
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"Nie udało się odczytać stanu przeglądarki: {type(exc).__name__}."}, status_code=503)

    @app.post("/api/browser/remote/restore-background")
    async def browser_restore_background_endpoint():
        """LAN-PIN protected request to restore the worker window behind Nemo."""
        try:
            from app.tools.browser_engine import restore_browser_window_background
            result = await restore_browser_window_background(app_port=_runtime_local_app_port())
            return JSONResponse(result, status_code=200 if result.get("ok") else 409)
        except Exception as exc:
            return JSONResponse({"ok": False, "message": f"Nie udało się przywrócić okna ({type(exc).__name__})."}, status_code=503)

    @app.post("/api/browser/remote/action")
    async def browser_remote_action_endpoint(req: Request):
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "Nieprawidłowy format żądania."}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Nieprawidłowy format żądania."}, status_code=400)
        session_id = str(body.get("session_id") or "")
        with SESSION_LOCK:
            cur = ACTIVE_CHATS.get(session_id) if session_id else None
        task = cur.get("task") if isinstance(cur, dict) else None
        active = bool(task and not task.done())
        paused = bool(cur.get("paused")) if isinstance(cur, dict) else False
        if active and not paused:
            return JSONResponse({
                "ok": False,
                "error": "Agent wykonuje teraz zadanie. Kliknij „Przejmij kontrolę”, aby sterować przeglądarką.",
                "interactive_allowed": False,
            }, status_code=409)
        action = str(body.get("action") or "")
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        try:
            from app.tools.browser_engine import browser_remote_action_engine
            result = await browser_remote_action_engine(action, payload, app_port=_runtime_local_app_port())
            if not result.get("ok"):
                return JSONResponse(result, status_code=400)
            return result
        except Exception as exc:
            # Intentionally do not log or echo the request body (it may contain a password/2FA code).
            _log_http_exception("POST /api/browser/remote/action", exc)
            return JSONResponse({"ok": False, "error": f"Akcja zdalna nie powiodła się ({type(exc).__name__})."}, status_code=500)

    @app.get("/api/nuclei/settings")
    async def get_nuclei_settings():
        cfg=_nuclei_config_read()
        from app.tools.nuclei_tool import find_binary
        binary=find_binary(ROOT,str(cfg.get("binary_path") or ""))
        return {"ok":True,"enabled":cfg.get("enabled") is True,"binary_path":cfg.get("binary_path") or "","detected_binary":binary}

    @app.post("/api/nuclei/settings")
    async def save_nuclei_settings(req: Request):
        try: body=await req.json()
        except Exception: return JSONResponse({"ok":False,"error":"Nieprawidłowe ustawienia Nuclei."},status_code=400)
        if not isinstance(body,dict): return JSONResponse({"ok":False,"error":"Nieprawidłowe ustawienia Nuclei."},status_code=400)
        path=str(body.get("binary_path") or "").strip()
        if path:
            candidate=Path(path).expanduser()
            if not candidate.is_file() or not os.access(candidate,os.X_OK):
                return JSONResponse({"ok":False,"error":"Ścieżka nie wskazuje na wykonywalną binarkę."},status_code=400)
            resolved_candidate = candidate.resolve()
            ok_bin, reason = await asyncio.to_thread(_verify_nuclei_binary, resolved_candidate)
            if not ok_bin:
                return JSONResponse({"ok":False,"error":reason},status_code=400)
            path=str(resolved_candidate)
        cfg={"enabled":body.get("enabled") is True,"binary_path":path}
        _NUCLEI_CONFIG_PATH.parent.mkdir(parents=True,exist_ok=True)
        tmp=_NUCLEI_CONFIG_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg,ensure_ascii=False,indent=2),encoding="utf-8")
        os.replace(tmp,_NUCLEI_CONFIG_PATH)
        return {"ok":True,"enabled":cfg["enabled"],"binary_path":path}

    # Virtual X11 desktop: isolated display, LAN-PIN protected by middleware above.
    def _desktop_workspace_for_payload(payload: dict[str, Any] | None = None) -> Path:
        sid = str((payload or {}).get("session_id") or "").strip()
        if sid and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", sid):
            with SESSION_LOCK:
                sess = SESSIONS.get(sid)
            if sess is not None and getattr(sess, "workspace", None):
                ws = Path(sess.workspace).resolve()
                ws.mkdir(parents=True, exist_ok=True)
                return ws
            try:
                return session_persist.resolve_workspace_path(ROOT, sid, create=True)
            except Exception:
                pass
        fallback = (ROOT / "workspace" / "desktop").resolve()
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    @app.get("/api/desktop/state")
    async def desktop_state_endpoint():
        from app.tools.virtual_desktop import get_virtual_desktop
        state=await asyncio.to_thread(get_virtual_desktop().status)
        cfg=_desktop_config_read()
        state.update({"enabled":cfg.get("enabled",False),"width":cfg.get("width",state.get("width",1280)),"height":cfg.get("height",state.get("height",720)),"idle_minutes":cfg.get("idle_minutes",15),"requires_lan_pin":True})
        return state

    @app.post("/api/desktop/settings")
    async def desktop_settings_endpoint(req: Request):
        try: body=await req.json()
        except Exception: return JSONResponse({"ok":False,"error":"Nieprawidłowe ustawienia."},status_code=400)
        if not isinstance(body,dict): return JSONResponse({"ok":False,"error":"Nieprawidłowe ustawienia."},status_code=400)
        cfg=_desktop_config_read(); cfg.update({"enabled":bool(body.get("enabled",False)),"width":int(body.get("width",1280)),"height":int(body.get("height",720)),"idle_minutes":max(1,min(120,int(body.get("idle_minutes",15))) )})
        cfg["width"]=max(640,min(1920,cfg["width"]));cfg["height"]=max(480,min(1200,cfg["height"]))
        _desktop_config_write(cfg)
        from app.tools.virtual_desktop import get_virtual_desktop
        manager=get_virtual_desktop(); manager.idle_minutes=cfg["idle_minutes"]
        if not cfg["enabled"]: await asyncio.to_thread(manager.stop)
        return {"ok":True,"settings":cfg}

    @app.post("/api/desktop/start")
    async def desktop_start_endpoint(req: Request):
        from app.tools.virtual_desktop import get_virtual_desktop
        cfg=_desktop_config_read(); manager=get_virtual_desktop()
        if not cfg.get("enabled"): return JSONResponse({"ok":False,"error":"Włącz Wirtualny pulpit w Ustawieniach → Aplikacja."},status_code=409)
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            body = {}
        try:
            manager.idle_minutes=cfg.get("idle_minutes",15)
            manager.workspace=_desktop_workspace_for_payload(body if isinstance(body, dict) else None)
            return await asyncio.to_thread(manager.start, cfg.get("width",1280), cfg.get("height",720))
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=503)

    @app.post("/api/desktop/stop")
    async def desktop_stop_endpoint():
        from app.tools.virtual_desktop import get_virtual_desktop
        return await asyncio.to_thread(get_virtual_desktop().stop)

    @app.post("/api/desktop/launch")
    async def desktop_launch_endpoint(req: Request):
        from app.tools.virtual_desktop import get_virtual_desktop
        try:
            b=await req.json()
            m=get_virtual_desktop()
            m.workspace=_desktop_workspace_for_payload(b if isinstance(b, dict) else None)
            result=await asyncio.to_thread(m.launch_app, b.get("command"), b.get("args",[]))
            return result
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.post("/api/desktop/window/focus")
    async def desktop_focus_endpoint(req: Request):
        from app.tools.virtual_desktop import get_virtual_desktop
        try:
            b = await req.json()
            return await asyncio.to_thread(get_virtual_desktop().focus_window, b.get("window_id"))
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.post("/api/desktop/window/close")
    async def desktop_close_endpoint(req: Request):
        from app.tools.virtual_desktop import get_virtual_desktop
        try:
            b = await req.json()
            return await asyncio.to_thread(get_virtual_desktop().close_window, b.get("window_id"))
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.get("/api/desktop/screenshot")
    async def desktop_screenshot_endpoint():
        from app.tools.virtual_desktop import get_virtual_desktop
        try:
            f=await asyncio.to_thread(get_virtual_desktop().capture_frame)
            return Response(f["bytes"],media_type="image/jpeg",headers={"X-Frame-Width":str(f["width"]),"X-Frame-Height":str(f["height"]),"X-Frame-SHA256":f["sha256"],"Cache-Control":"no-store"})
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=503)

    @app.post("/api/desktop/action")
    async def desktop_action_endpoint(req: Request):
        from app.tools.virtual_desktop import get_virtual_desktop
        try: b=await req.json(); action=str(b.get("action") or ""); payload=b.get("payload") if isinstance(b.get("payload"),dict) else {}; m=get_virtual_desktop()
        except Exception: return JSONResponse({"ok":False,"error":"Nieprawidłowe żądanie."},status_code=400)
        if m.human_control and b.get("source")=="agent": return JSONResponse({"ok":False,"error":"Akcja agenta odrzucona."},status_code=409)
        try:
            if action=="takeover": m._touch(); m.human_control=True; return {"ok":True,"human_control":True}
            if action=="release": m._touch(); m.human_control=False; return {"ok":True,"human_control":False}
            if action=="click": return await asyncio.to_thread(m.click, payload.get("x"), payload.get("y"), payload.get("button","left"), payload.get("clicks",1))
            if action=="move": return await asyncio.to_thread(m.move, payload.get("x"), payload.get("y"))
            if action=="drag": return await asyncio.to_thread(m.drag, payload.get("x1"), payload.get("y1"), payload.get("x2"), payload.get("y2"))
            if action=="scroll": return await asyncio.to_thread(m.scroll, payload.get("x"), payload.get("y"), payload.get("delta_y",1))
            if action=="type_text": return await asyncio.to_thread(m.type_text, payload.get("text",""))
            if action=="press_key": return await asyncio.to_thread(m.press_key, payload.get("key",""))
            if action=="inspect":
                m.workspace=_desktop_workspace_for_payload(b if isinstance(b, dict) else None)
                return await asyncio.to_thread(m.inspect_screen)
            return JSONResponse({"ok":False,"error":"Nieznana akcja pulpitu."},status_code=400)
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.websocket("/api/desktop/live-stream")
    async def desktop_live_stream_endpoint(websocket: WebSocket):
        client=websocket.client.host if websocket.client else ""; pin_hash=str(((settings_store.data.get("app_network") or {}).get("pin_hash")) or "")
        if not _is_local_host(client):
            if not pin_hash:
                await websocket.accept(); await websocket.send_json({"type":"error","code":4403,"message":"Zdalny podgląd pulpitu wymaga PIN-u LAN w Ustawieniach → Sieć LAN."}); await websocket.close(code=4403); return
            expected=_pin_cookie_value(); supplied=websocket.cookies.get("nemo_lan_auth","")
            if not expected or not hmac.compare_digest(supplied,expected):
                await websocket.accept(); await websocket.send_json({"type":"error","code":4401,"message":"Wymagane uwierzytelnienie LAN PIN."}); await websocket.close(code=4401); return
        await websocket.accept()
        from app.tools.virtual_desktop import get_virtual_desktop
        m=get_virtual_desktop(); last=None
        try:
            while m._proc is not None and m._proc.poll() is None:
                frame=await asyncio.to_thread(m.capture_frame,60)
                changed=frame["sha256"]!=last
                if changed: await websocket.send_bytes(frame["bytes"]); last=frame["sha256"]
                await asyncio.sleep(.14 if changed else .45)
        except WebSocketDisconnect: pass
        except Exception as exc:
            try: await websocket.send_json({"type":"error","message":f"Strumień pulpitu zakończony ({type(exc).__name__})."})
            except Exception: pass
        finally:
            # no persistent capture worker exists; the loop ends with this client.
            pass

    @app.post("/api/mcp/test")
    async def mcp_test(req: Request):
        server = None
        try:
            body = await req.json() if (await req.body()) else {}
            incoming = body.get("server") if isinstance(body, dict) else None
            if not isinstance(incoming, dict):
                return JSONResponse({"ok": False, "error": "Brak konfiguracji serwera MCP."}, status_code=400)
            # The settings API deliberately sends credential placeholders to the browser.
            # Resolve them against the server-side saved configuration before connecting.
            server = json.loads(json.dumps(incoming))
            servers = settings_store.data.get("mcp_servers") or []
            identity = (str(server.get("name") or ""), str(server.get("transport") or "stdio"),
                        str(server.get("command") or ""), str(server.get("url") or ""))
            stored = next((item for item in servers if isinstance(item, dict) and
                           (str(item.get("name") or ""), str(item.get("transport") or "stdio"),
                            str(item.get("command") or ""), str(item.get("url") or "")) == identity), None)
            if stored is None:
                stored = next((item for item in servers if isinstance(item, dict) and
                               str(item.get("name") or "") == identity[0] and
                               str(item.get("transport") or "stdio") == identity[1]), None)
            if stored is not None:
                _restore_secret_placeholders(server, stored)
            from app.mcp_manager import list_server_tools, record_runtime_status
            tools = await list_server_tools(server)
            status = record_runtime_status(server, True, len(tools), tool_names=[t.get('name','') for t in tools])
            return {"ok": True, "tools": [{"name": t.get("name",""), "description": t.get("description","")} for t in tools], "status": status}
        except FileNotFoundError as e:
            safe_error=f"Nie znaleziono pliku: {e}"
            if isinstance(server,dict):
                try:
                    from app.mcp_manager import record_runtime_status
                    record_runtime_status(server,False,error=safe_error)
                except Exception: pass
            return {"ok": False, "error": safe_error}
        except PermissionError as e:
            safe_error=f"Brak uprawnien: {e}"
            if isinstance(server,dict):
                try:
                    from app.mcp_manager import record_runtime_status
                    record_runtime_status(server,False,error=safe_error)
                except Exception: pass
            return {"ok": False, "error": safe_error}
        except TimeoutError as e:
            safe_error=f"Timeout polaczenia z serwerem MCP: {e}"
            if isinstance(server,dict):
                try:
                    from app.mcp_manager import record_runtime_status
                    record_runtime_status(server,False,error=safe_error)
                except Exception: pass
            return {"ok": False, "error": safe_error}
        except Exception as e:
            try:
                from app.mcp_manager import _friendly_mcp_error, record_runtime_status
                safe_error=_friendly_mcp_error(e, server if isinstance(server,dict) else None)
                if isinstance(server,dict): record_runtime_status(server, False, error=safe_error)
            except Exception:
                safe_error="Błąd połączenia z serwerem MCP."
            return {"ok": False, "error": safe_error, "status": record_runtime_status(server, False, error=safe_error) if isinstance(server,dict) else None}

    @app.get("/api/mcp/status")
    async def mcp_status(session_id: str | None = None):
        if session_id:
            _, sess = get_or_create_session(session_id)
            await sess.refresh_mcp_tools(force=True)
            return {"ok": True, "statuses": getattr(sess, "mcp_status", []), "tool_names": [t.name for t in (sess.tools or []) if str(t.name).startswith("mcp__")]}
        try:
            from app.mcp_manager import get_runtime_status
            servers=settings_store.data.get('mcp_servers') or []
            statuses=get_runtime_status(servers, mode=settings_store.data.get('mcp_mode','lazy'))
            return {"ok": True, "statuses": statuses}
        except Exception as e:
            return {"ok": False, "statuses": [{"name":"MCP", "enabled":True, "ok":False, "tools":0, "error":_safe_api_error(e, 200)}]}

    @app.get("/api/background/processes")
    async def background_processes(session_id: str | None = None):
        try:
            from app.tools.background_process import list_processes
            sid = str(session_id or "").strip() or None
            return {"ok":True,"processes":list_processes(session_id=sid)}
        except Exception as e: return {"ok":False,"processes":[],"error":_safe_api_error(e)}

    @app.get("/api/background/processes/{process_id}/logs")
    async def background_process_logs(process_id: str, lines: int = 120, session_id: str | None = None):
        try:
            from app.tools.background_process import get_process, _read_log_tail
            sid = str(session_id or "").strip() or None
            rec = get_process(process_id, session_id=sid)
            if not rec: return JSONResponse({"ok":False,"error":"not_found"},status_code=404)
            text = _read_log_tail(rec["log"], lines)
            return {"ok":True,"text":text}
        except Exception as e:
            _log_http_exception("GET /api/background/processes/{process_id}/logs", e)
            return JSONResponse({"ok":False,"error":_safe_api_error(e)},status_code=500)

    @app.post("/api/background/processes/{process_id}/stop")
    async def background_process_stop(process_id: str, session_id: str | None = None):
        try:
            from app.tools.background_process import get_process
            sid = str(session_id or "").strip() or None
            rec = get_process(process_id, session_id=sid)
            if not rec: return JSONResponse({"ok":False,"error":"not_found"},status_code=404)
            proc=rec["process"]
            if proc.poll() is not None: return {"ok":True,"state":"exited"}
            try:
                from app.platform_utils import is_windows, kill_process_tree_win32
                on_win = is_windows()
                if not on_win:
                    import signal
                    os.killpg(proc.pid,signal.SIGTERM)
                elif not kill_process_tree_win32(proc.pid):
                    proc.terminate()
                proc.wait(timeout=4)
            except Exception:
                try:
                    from app.platform_utils import is_windows, kill_process_tree_win32
                    if not is_windows():
                        import signal
                        os.killpg(proc.pid,signal.SIGKILL)
                    elif not kill_process_tree_win32(proc.pid):
                        proc.kill()
                except Exception: pass
            rec["state"]="stopped"
            return {"ok":True,"state":"stopped"}
        except Exception as e:
            _log_http_exception("POST /api/background/processes/{process_id}/stop", e)
            return JSONResponse({"ok":False,"error":_safe_api_error(e)},status_code=500)

    @app.get("/api/update/version")
    def update_version():
        from app.version import APP_VERSION
        return {"version": APP_VERSION}

    @app.get("/api/update/check")
    def update_check(force: int = 0):
        from app.updater import check_update
        return check_update(force=bool(force))

    @app.get("/api/update/progress")
    def update_progress():
        from app.updater import UPDATE_PROGRESS
        return dict(UPDATE_PROGRESS)

    @app.post("/api/update/apply")
    def update_apply():
        with SESSION_LOCK:
            active = any((c.get("task") is not None and not c["task"].done()) for c in ACTIVE_CHATS.values())
        if active:
            return JSONResponse({"ok":False,"error":"Zakończ lub zatrzymaj aktywne zadanie Nemo przed aktualizacją."},status_code=409)
        from app.updater import check_update, apply_update
        release = check_update(force=True)
        result = apply_update(release=release)
        return JSONResponse(result, status_code=200 if result.get("ok") else 400)

    @app.post("/api/update/restart")
    async def update_restart():
        from app.updater import UPDATE_APPLIED
        if not UPDATE_APPLIED:
            return JSONResponse({"ok":False,"error":"Restart aktualizacyjny jest dostępny tylko po udanej aktualizacji."},status_code=409)
        async def _restart_clean():
            global RESTART_EXIT_CODE
            try: await _graceful_cleanup()
            finally:
                _clear_runtime_file()
                RESTART_EXIT_CODE = 42
                srv = UVICORN_SERVER
                if srv is not None:
                    try: srv.should_exit = True
                    except Exception: pass
                # The launcher observes this code and performs a bounded restart loop.
                def _exit42():
                    time.sleep(1.0)
                    os._exit(42)
                threading.Thread(target=_exit42,daemon=True).start()
        asyncio.create_task(_restart_clean())
        return {"ok":True,"message":"Serwer zamyka się bezpiecznie. Launcher uruchomi Nemo ponownie."}

    @app.get("/api/health")
    async def health():
        from app.storage_safety import get_storage_health
        from app.tools.bwrap_sandbox import get_bwrap_status, localize_bwrap_status
        sb_status = localize_bwrap_status(await asyncio.to_thread(get_bwrap_status), _ui_lang())
        return {
            "ok": True,
            "app": "Anonymous Agent",
            "agent": "Nemo",
            "workspace_sandbox": sb_status,
            "storage_health": get_storage_health(),
        }

    # --- Feature pack: addons API (moduły: reasoning_config, skills, approvals, context_compress) ---

    @app.get("/api/models/thinking-capabilities")
    async def model_thinking_capabilities(model: str = "", provider: str = "", base_url: str = "", current_level: str = ""):
        from app.reasoning_config import get_model_thinking_capabilities, coerce_thinking_level
        metadata = provider_models.get_cached_model_metadata(base_url, model) if base_url else {}
        caps = get_model_thinking_capabilities(model, provider, base_url, metadata)
        result = coerce_thinking_level(current_level, caps) if current_level else None
        payload = {"ok": True, "model": model, "provider": provider, "thinking_capabilities": caps}
        if result:
            payload.update({"effective_level": result["effective_level"], "thinking_level_coerced": result["coerced"]})
        return payload

    @app.get("/api/model/capabilities")
    async def model_capabilities(provider: str = "", model: str = "", base_url: str = ""):
        from app.reasoning_config import capabilities, context_window_for_model, get_model_thinking_capabilities
        llm = settings_store.data.get("llm") or {}
        endpoint = base_url or str(llm.get("base_url") or "")
        from app.reasoning_config import sanitize_context_window
        override = sanitize_context_window((llm.get("context_window") or 0), 0)
        default_cw = context_window_for_model(model)
        effective_cw = override if override > 0 else default_cw
        canonical = get_model_thinking_capabilities(model, provider, endpoint, provider_models.get_cached_model_metadata(endpoint, model))
        return {"ok": True, "provider": provider, "model": model,
                "thinking_capabilities": canonical, "capabilities": capabilities(provider, model, endpoint),
                "context_window": effective_cw,
                "default_context_window": default_cw,
                "context_window_override": override}

    @app.get("/api/skills")
    async def skills_list():
        from app.skills import list_skills
        return {"ok": True, "skills": list_skills(ROOT)}

    @app.get("/api/skills/{name}")
    async def skill_get(name: str):
        from app.skills import get_skill
        sk = get_skill(ROOT, name)
        if not sk:
            return JSONResponse({"ok": False, "error": "Nie znaleziono skilla"}, status_code=404)
        return {"ok": True, "skill": sk}

    @app.post("/api/skills")
    async def skill_save(req: Request):
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)
        name = (body or {}).get("name") or ""
        content = (body or {}).get("content") or ""
        description = (body or {}).get("description") if "description" in (body or {}) else None
        if not name or not content:
            return JSONResponse({"ok": False, "error": "name i content wymagane"}, status_code=400)
        from app.skills import save_skill
        try:
            sk = save_skill(ROOT, name, content, description=description)
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc)}, status_code=400)
        return {"ok": True, "skill": sk}

    @app.delete("/api/skills/{name}")
    async def skill_delete(name: str):
        from app.skills import delete_skill
        return {"ok": delete_skill(ROOT, name)}

    def _find_staging_manager(staging_id: str):
        from app.subagents import STAGING_REGISTRY
        return STAGING_REGISTRY.get(staging_id)

    @app.get("/api/subagents/staging/{staging_id}/diff")
    async def subagent_staging_diff(staging_id: str):
        manager = _find_staging_manager(staging_id)
        if manager is None:
            return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        try: return {"ok":True, **manager.get_diff(staging_id)}
        except KeyError: return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.post("/api/subagents/staging/{staging_id}/apply")
    async def subagent_staging_apply(staging_id: str):
        manager = _find_staging_manager(staging_id)
        if manager is None: return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        from app.subagents import StagingConflict
        try: return {"ok":True, **manager.apply(staging_id)}
        except StagingConflict as exc: return JSONResponse({"ok":False,"error":"Konflikt plików — workspace zmienił się od startu subagenta.","conflicts":exc.paths},status_code=409)
        except KeyError: return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.post("/api/subagents/staging/{staging_id}/discard")
    async def subagent_staging_discard(staging_id: str):
        manager = _find_staging_manager(staging_id)
        if manager is None: return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        try: return {"ok":True, **manager.discard(staging_id)}
        except KeyError: return JSONResponse({"ok":False,"error":"Nie znaleziono kopii roboczej."},status_code=404)
        except Exception as exc: return JSONResponse({"ok":False,"error":_safe_api_error(exc)},status_code=400)

    @app.get("/api/session/{session_id}/context")
    async def session_context(session_id: str):
        from app.context_compress import estimate_messages_tokens, compact_tool_params, estimate_payload, estimate_messages_signature, prune_tool_outputs, message_payload, _role, estimate_tokens
        from app.reasoning_config import context_window_for_model, sanitize_context_window
        with SESSION_LOCK:
            sess = SESSIONS.get(session_id)
        if sess is None:
            data = await asyncio.to_thread(session_persist.load_session_data, ROOT, session_id)
            if not data:
                return JSONResponse({"ok": False, "error": "Session not found"}, status_code=404)
            _, sess = get_or_create_session(session_id)
        llm = getattr(sess, "llm_config", None) or settings_store.data.get("llm") or {}
        model = (llm.get("model") or "")
        override = sanitize_context_window((llm.get("context_window") or 0), 0)
        default_cw = context_window_for_model(model)
        window = override if override > 0 else default_cw
        msgs = getattr(sess, "messages", []) or []
        tools=compact_tool_params(sess.tools.to_params() if getattr(sess,"tools",None) else [])
        send_msgs=prune_tool_outputs(msgs,recent_results=2,max_chars=1400,recent_max_chars=6000)
        breakdown=estimate_payload(send_msgs,tools)
        raw_sig = estimate_messages_signature(msgs)
        raw_cache = getattr(sess, "_history_raw_cache", None)
        if isinstance(raw_cache, tuple) and len(raw_cache) == 2 and raw_cache[0] == raw_sig:
            breakdown["history_raw"] = dict(raw_cache[1])
        else:
            raw_history = [message_payload(m) for m in msgs if _role(m) != "system"]
            raw_hist_json = json.dumps(raw_history, ensure_ascii=False, separators=(",", ":"))
            raw_stats = {"messages": len(raw_history), "chars": len(raw_hist_json), "tokens": estimate_tokens(raw_hist_json)}
            try:
                sess._history_raw_cache = (raw_sig, raw_stats)
            except Exception:
                pass
            breakdown["history_raw"] = dict(raw_stats)
        est=breakdown["total"]["tokens"]
        usage=getattr(sess,"last_usage",{}) or {}
        actual=int(usage.get("prompt_tokens") or 0)
        previous_est=int(getattr(sess,"last_prompt_estimate",0) or 0)
        calibration=round(actual/max(1,previous_est),4) if actual and previous_est else None
        calibrated_est=round(est*calibration) if calibration else est
        for part in breakdown.values():
            if isinstance(part,dict) and "tokens" in part:part["calibrated_tokens"]=round(part["tokens"]*calibration) if calibration else part["tokens"]
        return {"ok":True,"estimated_tokens":est,"calibrated_estimate_tokens":calibrated_est,"usage_prompt_tokens":actual or calibrated_est,"actual_prompt_tokens":actual,"calibration_ratio":calibration,
                "breakdown":breakdown,"context_window":window,"default_context_window":default_cw,
                "context_window_override":override,"percent":round(100.0*calibrated_est/max(1,window),1),
                "model":model,"last_compression_summary":getattr(sess,"last_compression_summary",{}) or {},
                "subagent_cards":getattr(sess,"subagent_cards",[]) or []}

    @app.post("/api/session/{session_id}/compress")
    async def session_compress(session_id: str, req: Request):
        # load_existing=True in get_or_create_session rehydrates sessions evicted from
        # the in-memory LRU directly from disk; never rely on SESSIONS membership.
        data = session_persist.load_session_data(ROOT, session_id)
        if not data:
            return JSONResponse({"ok": False, "error": "Nie znaleziono zapisanej sesji."}, status_code=404)
        _, sess = get_or_create_session(session_id)
        from app.context_compress import (compress_history, messages_to_archive_manual, compact_tool_params,
                                          estimate_payload, full_tool_outputs_pruned, prune_large_user_payloads)
        try:
            cfg = getattr(sess, "llm_config", None) or settings_store.data.get("llm") or {}
            tools = compact_tool_params(sess.tools.to_params() if getattr(sess, "tools", None) else [])
            original = list(getattr(sess, "messages", []) or [])
            before_parts = estimate_payload(original, tools)
            before_total = int(before_parts["total"]["tokens"])
            before_history = int(before_parts["history"]["tokens"])
            fixed_tokens = max(0, before_total - before_history)
            non_system = [m for m in original if getattr(getattr(m, "role", None), "value", getattr(m, "role", None)) != "system"]

            # A genuinely tiny history is a successful no-op, not an HTTP 422.
            if len(non_system) <= 1 and before_history <= 1200:
                return {"ok": True, "compressed": False, "reason":
                        f"Historia jest już minimalna ({before_history:,} tok) — pozostałe {fixed_tokens:,} tok to stały koszt systemu i narzędzi, którego nie można skompresować.",
                        "before_tokens": before_total, "after_tokens": before_total,
                        "history_before_tokens": before_history, "history_after_tokens": before_history,
                        "fixed_tokens": fixed_tokens, "saved_tokens": 0}

            # manual=True bypasses auto threshold/cooldown and retains only two complete turns.
            compression_started = time.perf_counter()
            archived = messages_to_archive_manual(original, keep_turns=2)
            compacted = await compress_history(getattr(sess, "llm", None), original,
                                               lang=getattr(sess, "lang", "pl"), manual=True,
                                               research_state=getattr(sess, "research_state", {}),
                                               plan=getattr(sess, "plan", []))
            compacted, full_user_payloads_pruned = prune_large_user_payloads(compacted)
            from app.context_compress import normalize_system_messages
            compacted = normalize_system_messages(compacted)
            after_parts = estimate_payload(compacted, tools)
            after_total = int(after_parts["total"]["tokens"])
            after_history = int(after_parts["history"]["tokens"])
            if after_total >= before_total:
                # Explicit user request still returns a useful explanation, never 422.
                return {"ok": True, "compressed": False,
                        "reason": f"Nie znaleziono dalszej bezpiecznej redukcji. Historia: {before_history:,} tok; stałe (system + narzędzia): {fixed_tokens:,} tok.",
                        "before_tokens": before_total, "after_tokens": before_total,
                        "history_before_tokens": before_history, "history_after_tokens": before_history,
                        "fixed_tokens": fixed_tokens, "saved_tokens": 0}

            # Archive the exact removed history and any original tool bodies shortened
            # in retained turns; the active prompt receives only compacted messages.
            sess.archived_messages.extend(archived)
            sess.archived_messages.extend(full_user_payloads_pruned)
            for full_result in full_tool_outputs_pruned(original, compacted):
                tid = str(getattr(full_result, "tool_call_id", "") or "")
                if tid and any(str(getattr(x, "tool_call_id", "") or "") == tid for x in sess.archived_messages):
                    continue
                sess.archived_messages.append(full_result)
            original_system = {str(getattr(m, "content", "") or "") for m in original if getattr(getattr(m, "role", None), "value", getattr(m, "role", None)) == "system"}
            summary_text = next((str(getattr(m, "content", "") or "") for m in compacted
                                 if getattr(getattr(m, "role", None), "value", getattr(m, "role", None)) == "system"
                                 and str(getattr(m, "content", "") or "") not in original_system), "")
            threshold = min(120000, max(12000, int(cfg.get("compress_token_budget", 30000) or 30000)))
            growth_gate = after_total + max(8000, int(threshold * 0.25))
            sess.last_compression_summary = {"text":summary_text[:5000],"before_tokens":before_total,"after_tokens":after_total,
                "post_compress_tokens":after_total,"recompress_after_tokens":growth_gate,
                "history_before_tokens":before_history,"history_after_tokens":after_history,
                "duration_seconds":round(time.perf_counter()-compression_started,3),
                "boundary_reason":"kompresja ręczna","compressed_at":time.time()} if summary_text else getattr(sess,"last_compression_summary",{})
            sess.messages = compacted
            reconcile_skills = getattr(sess, "_reconcile_skill_context_after_rebuild", None)
            if callable(reconcile_skills):
                reconcile_skills()
            after_parts = estimate_payload(sess.messages, tools)
            after_total = int(after_parts["total"]["tokens"])
            after_history = int(after_parts["history"]["tokens"])
            if getattr(sess, "last_compression_summary", None):
                sess.last_compression_summary["after_tokens"] = after_total
                sess.last_compression_summary["post_compress_tokens"] = after_total
                sess.last_compression_summary["history_after_tokens"] = after_history
                sess.last_compression_summary["recompress_after_tokens"] = after_total + max(8000, int(threshold * 0.25))
            # The last provider usage describes the old prompt; invalidate calibration.
            sess.last_usage = {}
            sess.last_prompt_estimate = 0
            if not await asyncio.to_thread(sess.save, touch=True):
                return JSONResponse({"ok": False, "error": "Kompresja wykonana, ale zapis sesji nie powiódł się."}, status_code=500)
            return {"ok": True, "compressed": True, "messages": len(sess.messages),
                    "before_tokens": before_total, "after_tokens": after_total,
                    "history_before_tokens": before_history, "history_after_tokens": after_history,
                    "fixed_tokens": fixed_tokens, "saved_tokens": before_total-after_total,
                    "history_saved_tokens": max(0, before_history-after_history),
                    "estimated_tokens": after_total, "boundary_reason":"kompresja ręczna",
                    "reason": "Historia została skrócona; pełne usunięte wyniki zachowano w archiwum sesji."}
        except Exception as e:
            _log_http_exception(req, e)
            return JSONResponse({"ok": False, "error": f"Nie udało się skompresować historii: {type(e).__name__}"}, status_code=500)

    @app.get("/api/session/{session_id}/plan")
    async def session_plan(session_id: str):
        _, sess = get_or_create_session(session_id)
        return {"ok": True, "plan": getattr(sess, "plan", []) or []}

    @app.post("/api/approval/{approval_id}")
    async def approval_respond(approval_id: str, req: Request):
        try:
            body = await req.json() if (await req.body()) else {}
        except Exception:
            body = {}
        decision = (body or {}).get("decision") or "deny"
        with SESSION_LOCK:
            sess = None
            for s in SESSIONS.values():
                if any(p.get("id") == approval_id for p in s.approvals.pending()):
                    sess = s
                    break
        if sess is None:
            return JSONResponse({"ok": False, "error": "Nie znaleziono oczekującej zgody"}, status_code=404)
        ok = await sess.approvals.respond(approval_id, decision)
        return {"ok": ok, "decision": decision}

    @app.get("/api/approvals/pending")
    async def approvals_pending(session_id: str | None = None):
        out = []
        with SESSION_LOCK:
            for sid, s in SESSIONS.items():
                if session_id and sid != session_id:
                    continue
                for p in s.approvals.pending():
                    out.append({"session_id": sid, **p})
        return {"ok": True, "pending": out}

    # statyki dla addons (nemo_addons.js/css)
    try:
        from fastapi.staticfiles import StaticFiles
        static_dir = ROOT / "app" / "static"
        static_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    except Exception:
        pass

    # Provider model cache warmup is handled by FastAPI lifespan above.

    # Local automations: REST-only control plane; deliberately not registered as LLM tools.
    from app.automations import AutomationStore, AutomationRunner, AutomationScheduler
    automation_store = AutomationStore(ROOT / "data" / "automations.json")
    automation_runner = AutomationRunner(automation_store, ROOT, server_module=__import__(__name__, fromlist=["*"]))
    automation_scheduler = AutomationScheduler(automation_store, automation_runner)
    app.state.automation_store = automation_store
    app.state.automation_runner = automation_runner
    app.state.automation_scheduler = automation_scheduler

    @app.get("/api/automations")
    async def automations_list():
        rows = automation_store.list()
        light = [{k: v for k, v in item.items() if k not in {"config", "monitor_state"}} for item in rows]
        return {"ok": True, "automations": light, "summary": automation_store.summary()}

    @app.get("/api/automations/{automation_id}")
    async def automations_get(automation_id: str):
        item = automation_store.get(automation_id)
        if not item: return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        if isinstance(item.get("monitor_state"), dict):
            item["monitor_state"] = {k: v for k, v in item["monitor_state"].items() if k != "last_snapshot"}
        return {"ok": True, "automation": item, "history": automation_store.history(automation_id, 30)}

    @app.post("/api/automations")
    async def automations_create(req: Request):
        try:
            body = await req.json()
            from app.browser_recipes import RecipeStore
            item = automation_store.save(body, RecipeStore(ROOT))
            return JSONResponse({"ok": True, "automation": item}, status_code=201)
        except FileNotFoundError:
            return JSONResponse({"ok": False, "error": "recipe_not_found"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc, 300)}, status_code=400)

    @app.put("/api/automations/{automation_id}")
    async def automations_update(automation_id: str, req: Request):
        old = automation_store.get(automation_id)
        if not old: return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        if automation_id in automation_runner.active: return JSONResponse({"ok": False, "error": "automation_running"}, status_code=409)
        try:
            body = await req.json()
            from app.browser_recipes import RecipeStore
            item = automation_store.save({**old, **(body if isinstance(body, dict) else {}), "id": automation_id}, RecipeStore(ROOT))
            return {"ok": True, "automation": item}
        except FileNotFoundError:
            return JSONResponse({"ok": False, "error": "recipe_not_found"}, status_code=404)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": _safe_api_error(exc, 300)}, status_code=400)

    @app.post("/api/automations/{automation_id}/toggle")
    async def automations_toggle(automation_id: str, req: Request):
        old = automation_store.get(automation_id)
        if not old: return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        try: body = await req.json() if (await req.body()) else {}
        except Exception: body = {}
        enabled = bool(body.get("enabled", not old.get("enabled"))) if isinstance(body, dict) else not old.get("enabled")
        item = automation_store.update(automation_id, enabled=enabled)
        return {"ok": True, "automation": item}

    @app.post("/api/automations/{automation_id}/run")
    async def automations_run(automation_id: str):
        if _is_restore_in_progress():
            return _restore_busy_response()
        if not automation_store.get(automation_id): return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        with SESSION_LOCK:
            if getattr(app.state, "restore_in_progress", False):
                return _restore_busy_response()
            if automation_id in automation_runner.active or automation_runner.locks.get(automation_id, asyncio.Lock()).locked():
                return JSONResponse({"ok": False, "error": "automation_already_running"}, status_code=409)
            task = asyncio.create_task(automation_runner.run(automation_id, "manual"), name="nemo-automation-" + automation_id)
        await asyncio.sleep(0)
        if task.done():
            try: return {"ok": True, "result": task.result()}
            except Exception as exc: return JSONResponse({"ok": False, "error": _safe_api_error(exc, 300)}, status_code=409)
        return JSONResponse({"ok": True, "started": True}, status_code=202)

    @app.post("/api/automations/{automation_id}/stop")
    async def automations_stop(automation_id: str):
        if not automation_store.get(automation_id): return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        stopped = await automation_runner.stop(automation_id)
        return {"ok": True, "stopped": stopped}

    @app.post("/api/automations/{automation_id}/ack")
    async def automations_ack(automation_id: str):
        if not automation_store.get(automation_id): return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        automation_store.update(automation_id, unread_alert=False)
        return {"ok": True}

    @app.post("/api/automations/ack-all")
    async def automations_ack_all():
        for item in automation_store.list():
            if item.get("unread_alert"): automation_store.update(item["id"], unread_alert=False)
        return {"ok": True}

    @app.delete("/api/automations/{automation_id}")
    async def automations_delete(automation_id: str):
        if not automation_store.get(automation_id): return JSONResponse({"ok": False, "error": "automation_not_found"}, status_code=404)
        if automation_id in automation_runner.active: return JSONResponse({"ok": False, "error": "automation_running"}, status_code=409)
        return {"ok": True, "deleted": automation_store.delete(automation_id)}

    # Automation scheduler startup/shutdown is handled by FastAPI lifespan above.

    @app.post("/api/backup/export")
    async def backup_export(req: Request):
        from fastapi.responses import Response
        from app.profile_backup import BackupExportSecurityError, export_profile_zip
        from app.redaction import redact_text

        try:
            raw_body = await req.body()
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        include_sessions = bool(body.get("include_sessions", True))
        try:
            zip_bytes, filename, _manifest = await asyncio.to_thread(
                export_profile_zip, ROOT, include_sessions=include_sessions
            )
        except BackupExportSecurityError as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=500)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=500)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/backup/preview")
    async def backup_preview(file: UploadFile = File(...)):
        from app.profile_backup import (
            MAX_ZIP_UPLOAD_BYTES,
            BackupValidationError,
            preview_profile_restore,
        )
        from app.redaction import redact_text

        try:
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = await file.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ZIP_UPLOAD_BYTES:
                    return JSONResponse(
                        {"ok": False, "error": "Plik backupu przekracza maksymalny rozmiar 100 MB."},
                        status_code=400,
                    )
                chunks.append(chunk)
            payload = b"".join(chunks)
            result = await asyncio.to_thread(preview_profile_restore, payload, ROOT)
            return JSONResponse(result, status_code=200)
        except BackupValidationError as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=400)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=400)

    @app.post("/api/backup/restore")
    async def backup_restore(req: Request):
        from app.profile_backup import BackupValidationError, apply_profile_restore
        from app.redaction import redact_text

        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
        preview_id = str(body.get("preview_id") or "").strip()
        confirm = body.get("confirm") is True
        zip_sha256 = body.get("zip_sha256")
        if zip_sha256 is not None:
            zip_sha256 = str(zip_sha256).strip()

        def _has_active_tasks() -> str | None:
            with SESSION_LOCK:
                for entry in list(ACTIVE_CHATS.values()):
                    if not isinstance(entry, dict):
                        return "active_chat_in_progress"
                    task = entry.get("task")
                    if task is None or not hasattr(task, "done") or not task.done():
                        return "active_chat_in_progress"
            active_autos = getattr(automation_runner, "active", None) or {}
            for pair in list(active_autos.values()):
                task = pair[0] if isinstance(pair, (tuple, list)) and pair else pair
                if task is None or not hasattr(task, "done") or not task.done():
                    return "active_automation_in_progress"
            sched_jobs = getattr(automation_scheduler, "jobs", None) or ()
            for job in list(sched_jobs):
                if job is None or not hasattr(job, "done") or not job.done():
                    return "active_automation_in_progress"
            return None

        def _precheck_active_tasks() -> None:
            reason = _has_active_tasks()
            if reason is not None:
                raise RuntimeError(f"CONFLICT:{reason}")

        def _reload_ram():
            with SESSION_LOCK:
                SESSIONS.clear()
            try:
                settings_store.load()
            except Exception:
                pass

        def _rollback_ram(snapshot):
            with SESSION_LOCK:
                SESSIONS.clear()
            if snapshot is not None:
                settings_store.data = snapshot

        acquired_gate = False
        with SESSION_LOCK:
            if getattr(app.state, "restore_in_progress", False):
                return _restore_busy_response()
            app.state.restore_in_progress = True
            acquired_gate = True
            automation_scheduler.pause()
        try:
            busy_reason = _has_active_tasks()
            if busy_reason is not None:
                msg = (
                    "Finish or stop the active task before restoring a backup."
                    if _ui_lang() == "en"
                    else "Zakończ lub zatrzymaj aktywne zadanie przed przywróceniem kopii zapasowej."
                )
                return JSONResponse({"ok": False, "error": busy_reason, "message": msg}, status_code=409)

            result = await asyncio.to_thread(
                apply_profile_restore,
                preview_id,
                ROOT,
                confirm=confirm,
                expected_zip_sha256=zip_sha256,
                settings_store=settings_store,
                learning_store=learning_store,
                automation_store=automation_store,
                reload_callback=_reload_ram,
                rollback_callback=_rollback_ram,
                precheck_callback=_precheck_active_tasks,
            )
            return JSONResponse(result, status_code=200)
        except BackupValidationError as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=400)
        except RuntimeError as exc:
            err_text = str(exc)
            if err_text.startswith("CONFLICT:"):
                reason = err_text.split(":", 1)[1]
                msg = (
                    "Finish or stop the active task before restoring a backup."
                    if _ui_lang() == "en"
                    else "Zakończ lub zatrzymaj aktywne zadanie przed przywróceniem kopii zapasowej."
                )
                return JSONResponse({"ok": False, "error": reason, "message": msg}, status_code=409)
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=500)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": redact_text(_safe_api_error(exc, 300))}, status_code=500)
        finally:
            if acquired_gate:
                with SESSION_LOCK:
                    app.state.restore_in_progress = False
                    automation_scheduler.resume()

    from app.onboarding import (
        OnboardingProbeError,
        ProviderTestRateLimiter,
        apply_onboarding_completion,
        detect_needs_onboarding,
        run_provider_probe,
    )
    from app.error_utils import format_provider_error_human

    _onboarding_probe_sem = asyncio.Semaphore(2)
    _onboarding_rate_limiter = ProviderTestRateLimiter()

    @app.get("/api/onboarding/status")
    async def onboarding_status(req: Request):
        from app.tools.bwrap_sandbox import get_bwrap_status

        llm = settings_store.data.get("llm") if isinstance(settings_store.data.get("llm"), dict) else {}
        nw = settings_store.data.get("app_network") if isinstance(settings_store.data.get("app_network"), dict) else {}
        client_host = req.client.host if req.client else ""
        needs = detect_needs_onboarding(ROOT, settings_store.data, settings_store.path)
        st = str(settings_store.data.get("onboarding_status") or "pending").lower()
        if st not in ("pending", "completed", "skipped"):
            st = "pending"
        ui_lang = _ui_lang()
        engine = str(settings_store.data.get("browser_engine") or "cdp").lower()
        if engine not in ("cdp", "bidi"):
            engine = "cdp"
        browser_ok = False
        if os.environ.get("NEMO_SKIP_BROWSER") != "1":
            try:
                from app.tools.browser_engine import browser_status_engine
                bstat = await asyncio.wait_for(browser_status_engine(app_port=_runtime_local_app_port()), timeout=1.5)
                browser_ok = bool(isinstance(bstat, dict) and (bstat.get("available") or bstat.get("connected") or bstat.get("ready")))
            except Exception:
                browser_ok = False
        if not browser_ok and engine not in ("cdp", "bidi"):
            engine = "none"
        try:
            sb = await asyncio.to_thread(get_bwrap_status)
            if not sb.get("supported_os", True):
                sandbox_status = "unsupported_os"
            elif sb.get("active"):
                sandbox_status = "active"
            else:
                sandbox_status = "fallback"
        except Exception:
            sandbox_status = "fallback"
        # Minimal status ONLY: zero paths, IPs, profile names, env vars, or host details.
        return {
            "ok": True,
            "needs_onboarding": bool(needs),
            "onboarding_status": st,
            "ui_language": ui_lang,
            "has_api_key": bool(str(llm.get("api_key") or "").strip()),
            "active_provider": str(llm.get("provider") or "openai"),
            "active_model": str(llm.get("model") or ""),
            "browser_available": browser_ok,
            "browser_engine": engine if browser_ok else ("none" if engine not in ("cdp", "bidi") else engine),
            "sandbox_status": sandbox_status,
            "lan_enabled": bool(nw.get("lan_enabled", False)),
            "pin_set": bool(nw.get("pin_hash")),
            "pin_editable": bool(_is_local_host(client_host) or client_host == "testclient"),
        }

    @app.post("/api/onboarding/complete")
    async def onboarding_complete(req: Request):
        if _is_restore_in_progress():
            return _restore_busy_response()
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)

        with SESSION_LOCK:
            if getattr(app.state, "restore_in_progress", False):
                return _restore_busy_response()
            updated, err_code = apply_onboarding_completion(settings_store.data, body)
            if err_code is not None or updated is None:
                human = format_provider_error_human(err_code or "unknown", lang=_ui_lang())
                return JSONResponse(
                    {"ok": False, "error": err_code or "invalid_request", "human_error": human},
                    status_code=400,
                )
            settings_store.data = updated
            settings_store.save()

        return {
            "ok": True,
            "needs_onboarding": False,
            "onboarding_completed": True,
            "onboarding_status": str(settings_store.data.get("onboarding_status") or "completed"),
            "ui_language": _ui_lang(),
        }

    @app.post("/api/onboarding/test-provider")
    async def onboarding_test_provider(req: Request):
        client_key = req.client.host if req.client else "unknown"
        allowed, retry_after = _onboarding_rate_limiter.check(client_key)
        if not allowed:
            human = format_provider_error_human("rate_limited", lang=_ui_lang(), retry_after=retry_after)
            return JSONResponse(
                {
                    "ok": False,
                    "connection_ok": False,
                    "tool_calling_status": "error",
                    "latency_ms": 0,
                    "error": "rate_limited",
                    "human_error": human,
                },
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        if _onboarding_probe_sem.locked():
            human = format_provider_error_human("rate_limited", lang=_ui_lang(), retry_after=5)
            return JSONResponse(
                {
                    "ok": False,
                    "connection_ok": False,
                    "tool_calling_status": "error",
                    "latency_ms": 0,
                    "error": "concurrency_limit",
                    "human_error": human,
                },
                status_code=429,
                headers={"Retry-After": "5"},
            )
        try:
            body = await req.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "invalid_body"}, status_code=400)

        provider = str(body.get("provider") or "")
        base_url = str(body.get("base_url") or "")
        model = str(body.get("model") or "")
        api_key = str(body.get("api_key") or "")
        allow_local_lan = bool(body.get("allow_local_lan", False))
        req_lang = str(body.get("lang") or _ui_lang()).lower()
        if req_lang not in ("pl", "en"):
            req_lang = _ui_lang()

        async with _onboarding_probe_sem:
            try:
                result = await run_provider_probe(
                    settings_store.data,
                    provider=provider,
                    base_url=base_url,
                    model=model,
                    api_key=api_key,
                    allow_local_lan=allow_local_lan,
                    lang=req_lang,
                )
                return JSONResponse(result, status_code=200)
            except OnboardingProbeError as exc:
                human = format_provider_error_human(
                    f"{exc.code}: {exc.detail}",
                    provider=provider,
                    lang=req_lang,
                    retry_after=exc.retry_after,
                )
                return JSONResponse(
                    {
                        "ok": False,
                        "connection_ok": False,
                        "tool_calling_status": "error",
                        "latency_ms": 0,
                        "error": exc.code,
                        "human_error": human,
                    },
                    status_code=exc.status_code,
                )

    app.add_middleware(GZipSSEBypassMiddleware)
    app.add_middleware(NemoApiSecurityMiddleware)
    return app
