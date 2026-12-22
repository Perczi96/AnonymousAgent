"""Thin, opt-in browser backend router. CDP remains the untouched default."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.tools.browser_bidi import (
    BrowserEngineProxy,
    browser_focus_active_tab_engine,
    browser_new_tab_engine,
    browser_reconnect_engine,
    browser_screenshot_engine as _browser_screenshot_engine,
    browser_remote_state_engine,
    browser_remote_action_engine,
    browser_status_engine,
    make_browser_engine_tools,
    shutdown_browser_bidi,
    _config, get_manager,
)

__all__ = [
    "BrowserEngineProxy", "make_browser_engine_tools",
    "browser_focus_active_tab_engine", "browser_new_tab_engine",
    "browser_reconnect_engine", "browser_screenshot_engine",
    "browser_status_engine", "shutdown_browser_bidi",
    "browser_remote_state_engine", "browser_remote_action_engine", "browser_live_stream",
]

# A single wake signal lets BiDi preview react immediately after agent/UI actions.
import asyncio as _asyncio
import base64 as _base64
import hashlib as _hashlib
import time as _time

_LIVE_WAKE_EVENT = None


def signal_browser_live_stream() -> None:
    """Wake an active BiDi stream after a browser action; no work when idle."""
    global _LIVE_WAKE_EVENT
    if _LIVE_WAKE_EVENT is not None:
        try:
            _LIVE_WAKE_EVENT.set()
        except Exception:
            pass


async def browser_live_stream(websocket, app_port: int | None = None) -> None:
    """Stream browser frames to one authorized UI WebSocket without focusing a tab."""
    cfg = _config()
    if cfg.get("engine") == "bidi":
        await _browser_live_stream_bidi(websocket, app_port)
    else:
        await _browser_live_stream_cdp(websocket, app_port)


async def restore_browser_window_background(app_port: int | None = None) -> dict[str, Any]:
    """Restore a minimized worker window behind Nemo; never activate its tab."""
    from app.tools import browser_bidi
    cfg = browser_bidi._config()
    if cfg.get("engine") == "bidi":
        profile = str(browser_bidi._PROCESS_PROFILE or "")
        # If BiDi was not launched/owned by this process, do not infer a hidden
        # state from unrelated windows; preserve the normal screenshot path.
        if not profile or not Path(profile).exists():
            return {"ok": True, "minimized": False, "restored": False, "message": "Brak zarządzanego okna BiDi do przywrócenia."}
        try:
            from app.tools.browser_window_guard import profile_windows_minimized, restore_profile_windows_in_background
            before = profile_windows_minimized(profile)
            if not before:
                return {"ok": True, "minimized": False, "restored": False, "message": "Okno przeglądarki jest dostępne."}
            restored = restore_profile_windows_in_background(profile)
            remaining = profile_windows_minimized(profile)
            return {"ok": not remaining, "minimized": bool(remaining), "restored": bool(restored),
                    "message": "Okno przeglądarki przywrócono w tle pod Nemo." if not remaining else
                    "Przeglądarka robocza jest zminimalizowana. Nie udało się przywrócić jej w tle."}
        except Exception as exc:
            return {"ok": False, "minimized": False, "message": f"Nie udało się przywrócić okna ({type(exc).__name__})."}
    from app.tools.browser_cdp import get_browser_cdp_manager
    try:
        manager = get_browser_cdp_manager(app_port)
        target = await manager.get_target(None)
        return await manager.restore_window_background(str(target.get("id") or ""))
    except Exception as exc:
        return {"ok": False, "minimized": False, "message": f"Nie udało się przywrócić okna ({type(exc).__name__})."}


async def browser_screenshot_engine(app_port: int | None = None, tab_index: int | None = None,
                                   quality: int = 55, full_page: bool = False) -> dict[str, Any]:
    """Preview screenshot with a best-effort background restore before capture."""
    state = await restore_browser_window_background(app_port)
    if not state.get("ok"):
        return {"ok": False, "error": state.get("message") or "Przywróć okno przeglądarki roboczej."}
    return await _browser_screenshot_engine(app_port, tab_index, quality, full_page)


_CDP_LIVE_HUBS = {}
_CDP_LIVE_HUB_LOCK = None


def _cdp_live_hub_lock():
    global _CDP_LIVE_HUB_LOCK
    if _CDP_LIVE_HUB_LOCK is None:
        _CDP_LIVE_HUB_LOCK = _asyncio.Lock()
    return _CDP_LIVE_HUB_LOCK


async def _cdp_live_pump(hub):
    session = hub["session"]
    event_queue = hub["event_queue"]
    frame_no = 0
    last_meta_at = 0.0
    viewport = hub["viewport"]
    try:
        while True:
            event = await event_queue.get()
            params = event.get("params") if isinstance(event, dict) else {}
            params = params if isinstance(params, dict) else {}
            session_id = params.get("sessionId")
            # Ack immediately; image conversion and client network sends happen afterwards.
            if session_id is not None:
                try:
                    await session.call("Page.screencastFrameAck", {"sessionId": session_id}, timeout=1.5)
                except Exception:
                    pass
            encoded = str(params.get("data") or "")
            if not encoded:
                continue
            try:
                raw = _base64.b64decode(encoded, validate=True)
            except Exception:
                continue
            if not raw:
                continue
            frame_no += 1
            now = _time.monotonic()
            if now - last_meta_at >= 1.0:
                try:
                    dims = await session.call("Runtime.evaluate", {
                        "expression": "({width:Math.max(1,innerWidth||document.documentElement.clientWidth||1),height:Math.max(1,innerHeight||document.documentElement.clientHeight||1),url:location.href,title:document.title})",
                        "returnByValue": True,
                    }, timeout=2.0)
                    value = (dims.get("result") or {}).get("value") or {}
                    if value:
                        viewport.update(value)
                except Exception:
                    pass
                last_meta_at = now
            meta = {
                "type": "frame", "engine": "cdp", "mode": "cdp_screencast",
                "viewport_width": int(viewport.get("width") or 0),
                "viewport_height": int(viewport.get("height") or 0),
                "url": str(viewport.get("url") or hub["target"].get("url") or ""),
                "title": str(viewport.get("title") or hub["target"].get("title") or ""),
                "frame": frame_no,
            }
            # Each client owns a one-frame queue: slow clients see the newest frame only.
            for queue in tuple(hub["subscribers"]):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except _asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait((raw, meta))
                except _asyncio.QueueFull:
                    pass
    except _asyncio.CancelledError:
        raise
    except Exception as exc:
        hub["error"] = f"Strumień CDP przerwany ({type(exc).__name__})."
        for queue in tuple(hub["subscribers"]):
            if queue.full():
                try:
                    queue.get_nowait()
                except _asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(None)
            except _asyncio.QueueFull:
                pass


async def _cdp_live_attach(manager, target):
    target_id = str(target.get("id") or "")
    if not target_id:
        raise RuntimeError("Brak identyfikatora aktywnej karty.")
    lock = _cdp_live_hub_lock()
    async with lock:
        hub = _CDP_LIVE_HUBS.get(target_id)
        if hub is not None and getattr(hub["session"], "_connected", True):
            queue = _asyncio.Queue(maxsize=1)
            hub["subscribers"].add(queue)
            return hub, queue
        if hub is not None:
            _CDP_LIVE_HUBS.pop(target_id, None)
        _session_target_id, session = await manager._get_session(target)
        event_queue = session.subscribe_events("Page.screencastFrame", maxsize=8)
        try:
            try:
                await session.call("Page.enable", {}, timeout=3.0)
            except Exception:
                pass
            dims = await session.call("Runtime.evaluate", {
                "expression": "({width:Math.max(1,innerWidth||document.documentElement.clientWidth||1),height:Math.max(1,innerHeight||document.documentElement.clientHeight||1),url:location.href,title:document.title})",
                "returnByValue": True,
            }, timeout=3.0)
            viewport = (dims.get("result") or {}).get("value") or {}
            await session.call("Page.startScreencast", {
                "format": "jpeg", "quality": 65, "maxWidth": 1280,
                "maxHeight": 800, "everyNthFrame": 1,
            }, timeout=4.0)
        except Exception:
            session.unsubscribe_events("Page.screencastFrame", event_queue)
            raise
        queue = _asyncio.Queue(maxsize=1)
        hub = {
            "target_id": target_id, "target": dict(target), "session": session,
            "event_queue": event_queue, "viewport": dict(viewport),
            "subscribers": {queue}, "error": "",
        }
        hub["task"] = _asyncio.create_task(_cdp_live_pump(hub), name=f"nemo-cdp-live-{target_id[:8]}")
        _CDP_LIVE_HUBS[target_id] = hub
        return hub, queue


async def _cdp_live_detach(target_id, hub, queue):
    if not target_id or hub is None or queue is None:
        return
    lock = _cdp_live_hub_lock()
    async with lock:
        current = _CDP_LIVE_HUBS.get(target_id)
        if current is not hub:
            return
        hub["subscribers"].discard(queue)
        if hub["subscribers"]:
            return
        _CDP_LIVE_HUBS.pop(target_id, None)
        task = hub.get("task")
        if task:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
        try:
            await hub["session"].call("Page.stopScreencast", {}, timeout=2.0)
        except Exception:
            pass
        try:
            hub["session"].unsubscribe_events("Page.screencastFrame", hub["event_queue"])
        except Exception:
            pass


async def _browser_live_stream_cdp(websocket, app_port: int | None = None) -> None:
    from app.tools.browser_cdp import get_browser_cdp_manager
    manager = get_browser_cdp_manager(app_port)
    watcher_task = _asyncio.create_task(_wait_live_disconnect(websocket), name="nemo-live-cdp-disconnect")
    current_id = ""
    current_hub = None
    current_queue = None
    last_no_tab_status = 0.0
    last_cdp_frame_at = 0.0
    last_fallback_capture_at = 0.0
    last_fallback_digest = ""
    fallback_frame_no = 0
    try:
        while not watcher_task.done():
            target = await manager.get_target(None)
            target_id = str(target.get("id") or "")
            if not target_id:
                if current_hub:
                    await _cdp_live_detach(current_id, current_hub, current_queue)
                    current_id, current_hub, current_queue = "", None, None
                if _time.monotonic() - last_no_tab_status > 1.0:
                    await websocket.send_json({"type": "status", "ok": False, "message": "Brak aktywnej karty roboczej."})
                    last_no_tab_status = _time.monotonic()
                await _asyncio.sleep(.25)
                continue
            if target_id != current_id:
                if current_hub:
                    await _cdp_live_detach(current_id, current_hub, current_queue)
                restore_window = getattr(manager, "restore_window_background", None)
                window_state = await restore_window(target_id) if restore_window else {"ok": True, "minimized": False}
                if window_state.get("minimized"):
                    await websocket.send_json({"type": "status", "ok": bool(window_state.get("ok")),
                                               "code": "window_restored" if window_state.get("ok") else "window_minimized",
                                               "was_minimized": True, "needs_restore": not bool(window_state.get("ok")),
                                               "message": window_state.get("message") or
                                               "Przeglądarka robocza jest zminimalizowana — kliknij, aby przywrócić ją w tle pod Nemo."})
                current_hub, current_queue = await _cdp_live_attach(manager, target)
                current_id = target_id
                last_cdp_frame_at = _time.monotonic()
                last_fallback_capture_at = 0.0
                last_fallback_digest = ""
                fallback_frame_no = 0
                viewport = current_hub["viewport"]
                await websocket.send_json({
                    "type": "status", "ok": True, "engine": "cdp",
                    "mode": "cdp_screencast", "url": str(viewport.get("url") or target.get("url") or ""),
                    "viewport_width": int(viewport.get("width") or 0),
                    "viewport_height": int(viewport.get("height") or 0),
                })
            try:
                item = await _asyncio.wait_for(current_queue.get(), timeout=.25)
            except _asyncio.TimeoutError:
                now = _time.monotonic()
                # Chromium marks an X11 window behind Nemo as document.hidden and
                # may stop Page.startScreencast after its first frame. Keep the
                # same WebSocket alive and capture the tab surface over the same
                # CDP page session until screencast frames resume.
                if now - last_cdp_frame_at >= .65 and now - last_fallback_capture_at >= .45:
                    last_fallback_capture_at = now
                    try:
                        shot = await current_hub["session"].call("Page.captureScreenshot", {
                            "format": "jpeg", "quality": 65, "fromSurface": True,
                            "captureBeyondViewport": False,
                        }, timeout=3.0)
                        encoded = str((shot or {}).get("data") or "")
                        raw = _base64.b64decode(encoded, validate=True) if encoded else b""
                        if raw:
                            digest = _hashlib.sha256(raw).hexdigest()
                            if digest != last_fallback_digest:
                                last_fallback_digest = digest
                                fallback_frame_no += 1
                                viewport = current_hub.get("viewport") or {}
                                meta = {"type": "frame", "engine": "cdp", "mode": "cdp_screenshot_fallback",
                                        "viewport_width": int(viewport.get("width") or 0),
                                        "viewport_height": int(viewport.get("height") or 0),
                                        "url": str(viewport.get("url") or target.get("url") or ""),
                                        "title": str(viewport.get("title") or target.get("title") or ""),
                                        "frame": fallback_frame_no}
                                await _asyncio.wait_for(websocket.send_json(meta), timeout=3.0)
                                await _asyncio.wait_for(websocket.send_bytes(raw), timeout=3.0)
                    except Exception:
                        # UI has a 2.2s watchdog after a minimized-window restore
                        # status and exposes an explicit background-restore action.
                        pass
                continue
            if item is None:
                if current_hub.get("error"):
                    await websocket.send_json({"type": "error", "message": current_hub["error"]})
                break
            raw, meta = item
            last_cdp_frame_at = _time.monotonic()
            await _asyncio.wait_for(websocket.send_json(meta), timeout=3.0)
            await _asyncio.wait_for(websocket.send_bytes(raw), timeout=3.0)
    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "message": f"Strumień CDP przerwany ({type(exc).__name__})."})
        except Exception:
            pass
    finally:
        await _cdp_live_detach(current_id, current_hub, current_queue)
        watcher_task.cancel()
        try:
            await watcher_task
        except BaseException:
            pass


async def _browser_live_stream_bidi(websocket, app_port: int | None = None) -> None:
    global _LIVE_WAKE_EVENT
    import base64
    cfg = _config()
    manager = get_manager(cfg["port"], app_port)
    if _LIVE_WAKE_EVENT is None:
        _LIVE_WAKE_EVENT = _asyncio.Event()
    wake = _LIVE_WAKE_EVENT
    watcher_task = _asyncio.create_task(_wait_live_disconnect(websocket), name="nemo-live-bidi-disconnect")
    last_digest = ""
    idle_frames = 0
    frame_count = 0
    last_context = ""
    try:
        client = await manager.connect()
        while not watcher_task.done():
            wake.clear()
            tabs = await manager.refresh_contexts()
            if not tabs:
                await websocket.send_json({"type": "status", "ok": False, "engine": "bidi", "mode": "bidi_fast_stream", "message": "Brak aktywnej karty roboczej."})
                await _wait_live_tick(wake, .5)
                continue
            target = next((t for t in tabs if t["id"] == manager.context_id), tabs[-1])
            cid = str(target.get("id") or "")
            if not cid:
                await _wait_live_tick(wake, .3)
                continue
            if cid != last_context:
                last_context = cid
                last_digest = ""
                idle_frames = 0
                from app.tools import browser_bidi
                profile = str(browser_bidi._PROCESS_PROFILE or "")
                if profile:
                    from app.tools.browser_window_guard import profile_windows_minimized, restore_profile_windows_in_background
                    minimized_before = profile_windows_minimized(profile)
                    if minimized_before:
                        restored = restore_profile_windows_in_background(profile)
                        still_minimized = bool(profile_windows_minimized(profile))
                        await websocket.send_json({"type": "status", "ok": not still_minimized,
                                                   "code": "window_minimized" if still_minimized else "window_restored",
                                                   "was_minimized": True, "needs_restore": still_minimized,
                                                   "message": "Przeglądarka robocza jest zminimalizowana — kliknij, aby przywrócić ją w tle pod Nemo." if still_minimized else
                                                   "Okno przeglądarki przywrócono w tle pod Nemo."})
            acquired = False
            try:
                await _asyncio.wait_for(manager._screenshot_lock.acquire(), timeout=.04)
                acquired = True
                dims = await manager.ensure_active_context(cid, client)
                result = await client.command("browsingContext.captureScreenshot", {
                    "context": cid, "origin": "viewport",
                    "format": {"type": "image/jpeg", "quality": .65},
                }, timeout=5.0)
            except _asyncio.TimeoutError:
                await _wait_live_tick(wake, .04)
                continue
            finally:
                if acquired:
                    manager._screenshot_lock.release()
            encoded = str(result.get("data") or "")
            try:
                raw = base64.b64decode(encoded, validate=True) if encoded else b""
            except Exception:
                raw = b""
            if raw:
                digest = _hashlib.sha256(raw).hexdigest()
                if digest != last_digest:
                    last_digest = digest
                    idle_frames = 0
                    frame_count += 1
                    try:
                        meta = await client.call_function(cid, "function(){return {url:location.href,title:document.title}}", timeout=2.0)
                    except Exception:
                        meta = {}
                    await websocket.send_json({
                        "type": "frame", "engine": "bidi", "mode": "bidi_fast_stream",
                        "viewport_width": int(dims.get("width") or 0),
                        "viewport_height": int(dims.get("height") or 0),
                        "url": str((meta or {}).get("url") or target.get("url") or ""),
                        "title": str((meta or {}).get("title") or target.get("title") or ""),
                        "frame": frame_count,
                    })
                    await websocket.send_bytes(raw)
                else:
                    idle_frames = min(20, idle_frames + 1)
            interval = .15 if idle_frames == 0 else min(.6, .15 + idle_frames * .025)
            await _wait_live_tick(wake, interval)
    except Exception as exc:
        try:
            await websocket.send_json({"type": "error", "message": f"Strumień BiDi przerwany ({type(exc).__name__})."})
        except Exception:
            pass
    finally:
        watcher_task.cancel()
        try:
            await watcher_task
        except BaseException:
            pass


async def _wait_live_disconnect(websocket) -> None:
    while True:
        message = await websocket.receive()
        if message.get("type") == "websocket.disconnect":
            return


async def _wait_live_tick(wake, timeout: float) -> None:
    try:
        await _asyncio.wait_for(wake.wait(), timeout=max(.01, timeout))
    except _asyncio.TimeoutError:
        pass
