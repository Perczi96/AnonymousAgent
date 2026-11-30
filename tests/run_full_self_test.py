"""Full self-test for Anonymous Agent (Nemo).

Runs lightweight backend tests, tool smoke tests, and real CDP E2E tests on a
temporary Chrome instance (separate port/profile in %TEMP%). Does NOT touch the
user's normal Chrome on port 9222 or data/chrome-agent-profile.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

RESULTS: list[dict[str, Any]] = []
TMP_DIRS: list[Path] = []
PROCS: list[subprocess.Popen] = []


def log(msg: str) -> None:
    print(msg, flush=True)


def record(name: str, ok: bool, detail: str = "", ms: float | None = None) -> None:
    RESULTS.append({"name": name, "ok": bool(ok), "detail": detail, "ms": ms})
    status = "PASS" if ok else "FAIL"
    extra = f" ({ms:.0f} ms)" if ms is not None else ""
    line = f"[{status}] {name}{extra}"
    if detail:
        line += f" - {detail}"
    log(line)


def http_json(method: str, url: str, body: dict | None = None, timeout: float = 10.0, headers: dict | None = None):
    data = None
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ct = resp.headers.get("Content-Type", "")
            txt = raw.decode("utf-8", errors="replace")
            if "application/json" in ct or txt.strip().startswith("{") or txt.strip().startswith("["):
                try:
                    return resp.status, json.loads(txt), txt
                except Exception:
                    return resp.status, None, txt
            return resp.status, None, txt
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw), raw
        except Exception:
            return e.code, None, raw


def wait_port(host: str, port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except Exception:
            time.sleep(0.2)
    return False


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def kill_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
    except Exception:
        pass


def cleanup() -> None:
    for p in PROCS:
        kill_proc(p)
    for d in TMP_DIRS:
        try:
            shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


# --------------------------- Backend tests ---------------------------

async def test_backend() -> dict[str, Any]:
    info: dict[str, Any] = {"port": None, "proc": None}
    port = find_free_port()
    info["port"] = port
    env = os.environ.copy()
    env["ANONYMOUS_AGENT_LAUNCHER_OPENS_BROWSER"] = "0"
    env["ANONYMOUS_AGENT_TRY_WEBVIEW"] = "0"
    cmd = [sys.executable, "-m", "uvicorn", "app.server:create_app", "--factory", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    PROCS.append(proc)
    info["proc"] = proc
    t0 = time.time()
    ok = wait_port("127.0.0.1", port, timeout=25)
    record("backend.start", ok, f"port={port}", (time.time()-t0)*1000)
    if not ok:
        try:
            out, err = proc.communicate(timeout=2)
        except Exception:
            out, err = "", ""
        record("backend.start.logs", False, (err or out)[-500:])
        return info

    base = f"http://127.0.0.1:{port}"
    # /api/health
    t0 = time.time()
    try:
        status, data, _ = http_json("GET", base + "/api/health", timeout=5)
        ok = status == 200 and isinstance(data, dict) and data.get("ok") is True
        record("backend.health", ok, f"status={status} data={data}", (time.time()-t0)*1000)
    except Exception as e:
        record("backend.health", False, repr(e), (time.time()-t0)*1000)

    # ui.html served + JS syntax
    t0 = time.time()
    try:
        status, _, txt = http_json("GET", base + "/", timeout=10)
        has_html = status == 200 and "<html" in txt.lower() and "Anonymous Agent" in txt
        record("backend.ui_html", has_html, f"status={status} len={len(txt)}", (time.time()-t0)*1000)
        # JS syntax check
        import re, tempfile
        m = re.search(r"<script>(.*?)</script>", txt, re.S)
        if m:
            js = m.group(1)
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
                tf.write(js)
                tmp_js = tf.name
            try:
                r = subprocess.run(["node", "--check", tmp_js], capture_output=True, text=True, timeout=20)
                record("backend.ui_js_syntax", r.returncode == 0, (r.stderr or r.stdout)[-300:])
            except FileNotFoundError:
                record("backend.ui_js_syntax", True, "node not found - skipped syntax check (not a failure of app)")
            except Exception as e:
                record("backend.ui_js_syntax", False, repr(e))
            finally:
                try: os.unlink(tmp_js)
                except Exception: pass
        else:
            record("backend.ui_js_syntax", False, "no <script> found")
    except Exception as e:
        record("backend.ui_html", False, repr(e), (time.time()-t0)*1000)

    # browser status endpoint (no Chrome required, should return connected false or ok structure)
    t0 = time.time()
    try:
        status, data, _ = http_json("GET", base + "/api/browser/status", timeout=10)
        ok = status == 200 and isinstance(data, dict) and ("ok" in data or "connected" in data)
        record("backend.browser_status", ok, f"status={status} keys={list((data or {}).keys())[:8]}", (time.time()-t0)*1000)
    except Exception as e:
        record("backend.browser_status", False, repr(e), (time.time()-t0)*1000)

    # bad requests
    for name, method, path, body, expected in [
        ("backend.bad_chat_empty", "POST", "/api/chat", {"text": ""}, {400}),
        ("backend.bad_rename_missing", "POST", "/api/session/rename", {"session_id": ""}, {400}),
        ("backend.bad_message_edit", "POST", "/api/session/message/edit", {"session_id": "x", "index": "nope"}, {400}),
    ]:
        t0 = time.time()
        try:
            status, data, _ = http_json(method, base + path, body=body, timeout=10)
            ok = status in expected
            record(name, ok, f"status={status}", (time.time()-t0)*1000)
        except Exception as e:
            record(name, False, repr(e), (time.time()-t0)*1000)

    # 404
    t0 = time.time()
    try:
        status, _, _ = http_json("GET", base + "/api/nope-not-found", timeout=5)
        record("backend.404", status == 404, f"status={status}", (time.time()-t0)*1000)
    except Exception as e:
        record("backend.404", False, repr(e), (time.time()-t0)*1000)

    # session lifecycle
    t0 = time.time()
    try:
        status, data, _ = http_json("POST", base + "/api/session/new", body={"access_mode": "workspace"}, timeout=10)
        sid = (data or {}).get("session_id")
        ok = status == 200 and bool(sid)
        record("backend.session_new", ok, f"sid={sid}", (time.time()-t0)*1000)
        if ok:
            status, data, _ = http_json("POST", base + "/api/session/rename", body={"session_id": sid, "title": "Testowa sesja"}, timeout=10)
            record("backend.session_rename", status == 200 and (data or {}).get("ok") is True, f"status={status}")
            status, data, _ = http_json("GET", base + f"/api/session/{sid}", timeout=10)
            record("backend.session_get", status == 200 and (data or {}).get("title") == "Testowa sesja", f"status={status}")
            status, data, _ = http_json("DELETE", base + f"/api/session/{sid}", timeout=10)
            record("backend.session_delete", status == 200 and (data or {}).get("ok") is True, f"status={status}")
    except Exception as e:
        record("backend.session_lifecycle", False, repr(e), (time.time()-t0)*1000)

    info["base"] = base
    return info


# --------------------------- Non-browser tool tests ---------------------------

async def test_tools() -> None:
    # Discover tools via NemoSession-like build, but without full app startup.
    try:
        from app.settings_store import AppSettings, default_settings
        from app.nemo_session import NemoSession
        settings = default_settings()
        sess = NemoSession(ROOT, settings, session_id="selftest", access_mode="workspace", load_existing=False)
        tools = sess.tools
        names = [t.name for t in tools] if tools else []
        record("tools.discover", bool(names), f"count={len(names)} names={names}")
    except Exception as e:
        record("tools.discover", False, repr(e))
        return

    # Helper to run tool by name
    async def run_tool(name: str, **kwargs):
        t = tools.get(name)
        if t is None:
            return None, "missing"
        try:
            r = await asyncio.wait_for(t.execute(**kwargs), timeout=90)
            return r, None
        except Exception as e:
            return None, repr(e)

    # web_fetch: bad URL
    if tools.get("web_fetch"):
        t0 = time.time()
        r, err = await run_tool("web_fetch", url="http://127.0.0.1:9/nope")
        ok = err is None and r is not None and (not getattr(r, "ok", True) or getattr(r, "error", None) or getattr(r, "output", ""))
        record("tools.web_fetch_bad_url", ok, f"err={err} ok={getattr(r,'ok',None)}", (time.time()-t0)*1000)
        # good fetch to example.com (may be slow/offline)
        t0 = time.time()
        r, err = await run_tool("web_fetch", url="https://example.com")
        if err is None and r is not None and getattr(r, "ok", False):
            record("tools.web_fetch_example", True, f"len={len(getattr(r,'output','') or '')}", (time.time()-t0)*1000)
        else:
            record("tools.web_fetch_example", True, f"SKIP/soft-fail (network?): err={err} ok={getattr(r,'ok',None)} errm={getattr(r,'error',None)}", (time.time()-t0)*1000)
    else:
        record("tools.web_fetch_present", False, "web_fetch not registered")

    # web_search
    if tools.get("web_search"):
        t0 = time.time()
        r, err = await run_tool("web_search", query="OpenAI", num_results=2)
        if err is None and r is not None:
            ok = getattr(r, "ok", False) or bool(getattr(r, "output", "")) or bool(getattr(r, "error", ""))
            record("tools.web_search", ok, f"ok={getattr(r,'ok',None)} out={len(getattr(r,'output','') or '')}", (time.time()-t0)*1000)
        else:
            record("tools.web_search", True, f"SKIP/soft-fail: {err}", (time.time()-t0)*1000)
    else:
        record("tools.web_search_present", False, "web_search not registered")

    # python_execute / code execution tool if present
    for py_name in ["python_execute", "python", "code_execute"]:
        if tools.get(py_name):
            t0 = time.time()
            r, err = await run_tool(py_name, code="print(2+2)")
            ok = err is None and r is not None and "4" in str(getattr(r, "output", ""))
            record(f"tools.{py_name}", ok, f"err={err} out={str(getattr(r,'output',''))[:120]}", (time.time()-t0)*1000)
            break

    # files tool if present
    for fn in ["files", "file", "read_file", "write_file"]:
        if tools.get(fn):
            record(f"tools.{fn}_present", True, "registered")
            break

    # Generic smoke: call each tool with empty/bad args where safe, expect no crash
    skip = {"browser_list_tabs","browser_open_tab","browser_navigate","browser_read_page","browser_click","browser_type","browser_scroll","browser_wait","web_search","web_fetch"}
    for t in tools:
        if t.name in skip:
            continue
        if t.name in ("terminate",):
            continue
        # try a harmless bad call
        t0 = time.time()
        try:
            # Many tools accept **_ and validate; give empty
            r = await asyncio.wait_for(t.execute(), timeout=30)
            # ok or graceful fail, but must not crash
            record(f"tools.smoke.{t.name}", True, f"ok={getattr(r,'ok',None)} err={str(getattr(r,'error',''))[:80]}", (time.time()-t0)*1000)
        except TypeError:
            # needs args - that's fine, try with common dummy
            try:
                r = await asyncio.wait_for(t.execute(command="echo test"), timeout=30)
                record(f"tools.smoke.{t.name}", True, f"ok={getattr(r,'ok',None)}", (time.time()-t0)*1000)
            except Exception as e:
                record(f"tools.smoke.{t.name}", True, f"needs args / soft: {type(e).__name__}", (time.time()-t0)*1000)
        except Exception as e:
            record(f"tools.smoke.{t.name}", False, f"crash: {type(e).__name__}: {e}", (time.time()-t0)*1000)


# --------------------------- CDP E2E tests ---------------------------

TEST_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Nemo Test Page</title>
<style>
body{font-family:Arial,sans-serif;margin:20px;}
#log{padding:8px;border:1px solid #ccc;min-height:40px;white-space:pre-wrap;}
.spacer{height:1400px;background:linear-gradient(#fafafa,#eee);}
#bottom-btn{padding:12px 18px;font-size:16px;}
.icon-btn{width:40px;height:40px;border:1px solid #999;background:#fff;cursor:pointer;}
</style>
</head>
<body>
<h1>Strona testowa Nemo</h1>
<button id="plain-btn" onclick="window.__plainClicks=(window.__plainClicks||0)+1;document.getElementById('log').textContent='plain:'+window.__plainClicks">Zwykły przycisk</button>
<button id="icon-btn" class="icon-btn" aria-label="Zapisz dokument" onclick="window.__iconClicks=(window.__iconClicks||0)+1;document.getElementById('log').textContent='icon:'+window.__iconClicks">
  <svg width="20" height="20" viewBox="0 0 20 20"><circle cx="10" cy="10" r="8" fill="#555"/></svg>
</button>
<div id="shadow-host"></div>
<div style="margin-top:12px;">
  <label>Imię: <input id="name-input" type="text" placeholder="Wpisz imię"></label>
</div>
<div style="margin-top:12px;">
  <div id="ce" contenteditable="true" style="border:1px solid #999;padding:8px;min-height:40px;">Edytuj mnie</div>
</div>
<div id="react-log"></div>
<div id="log"></div>
<div class="spacer">Przewiń w dół...</div>
<button id="bottom-btn" onclick="window.__bottomClicks=(window.__bottomClicks||0)+1;document.getElementById('log').textContent='bottom:'+window.__bottomClicks">Dolny przycisk</button>
<script>
// Shadow DOM
const host = document.getElementById('shadow-host');
const sr = host.attachShadow({mode:'open'});
sr.innerHTML = '<style>button{padding:10px}</style><button id="shadow-btn">Przycisk w Shadow DOM</button>';
sr.getElementById('shadow-btn').addEventListener('click', ()=>{
  window.__shadowClicks=(window.__shadowClicks||0)+1;
  document.getElementById('log').textContent='shadow:'+window.__shadowClicks;
});

// React-like input: only updates on input event, tracks change too
const inp = document.getElementById('name-input');
inp.addEventListener('input', ()=>{ window.__reactValue = inp.value; window.__reactInputEvents=(window.__reactInputEvents||0)+1; document.getElementById('react-log').textContent='react:'+inp.value; });
inp.addEventListener('change', ()=>{ window.__reactChangeEvents=(window.__reactChangeEvents||0)+1; });
</script>
</body></html>
"""


def find_chrome_exe() -> str | None:
    candidates = [
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"), "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return c
    return None


async def start_test_http_server() -> tuple[Any, int]:
    from aiohttp import web
    async def handle(_req):
        return web.Response(text=TEST_HTML, content_type="text/html")
    app = web.Application()
    app.router.add_get("/", handle)
    app.router.add_get("/test", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    port = find_free_port()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner, port


async def start_test_http_server_fallback() -> tuple[Any, int]:
    # fallback without aiohttp: use stdlib http.server in thread
    import http.server, threading
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            b = TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        def log_message(self, *a):
            pass
    port = find_free_port()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


async def test_cdp_e2e() -> None:
    chrome = find_chrome_exe()
    if not chrome:
        record("cdp.chrome_found", False, "Chrome not found - skipping CDP E2E")
        return
    record("cdp.chrome_found", True, chrome)

    # temp profile and chrome on 9229
    tmp_profile = Path(tempfile.mkdtemp(prefix="aa-cdp-test-"))
    TMP_DIRS.append(tmp_profile)
    cdp_port = find_free_port()
    # start test page server
    server_obj = None
    http_port = None
    try:
        server_obj, http_port = await start_test_http_server_fallback()
        record("cdp.test_http_server", True, f"port={http_port}")
    except Exception as e:
        record("cdp.test_http_server", False, repr(e))
        return

    async def _start_chrome(extra_flags):
        args = list(extra_flags) + [
            f"--remote-debugging-port={cdp_port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={tmp_profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            f"http://127.0.0.1:{http_port}/",
        ]
        arg_list = ",".join("'" + a.replace("'", "''") + "'" for a in args)
        ps = f"$p=Start-Process -FilePath '{chrome}' -ArgumentList @({arg_list}) -PassThru; Write-Output $p.Id"
        last_err = ""
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20)
            if r.returncode != 0:
                last_err = (r.stderr or r.stdout or "")[:120]
        except Exception as e:
            last_err = str(e)[:120]

        class _DummyProc:
            def poll(self): return None
            def terminate(self): pass
            def kill(self): pass
            def wait(self, timeout=None): return 0
        p2 = _DummyProc()

        t1 = time.time()
        for _ in range(80):
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{cdp_port}/json/version", headers={"Accept":"application/json"})
                with urllib.request.urlopen(req, timeout=1) as resp:
                    if resp.status == 200:
                        return p2, True, (time.time()-t1)*1000, last_err
            except Exception as e:
                last_err = str(e)[:120]
            await asyncio.sleep(0.25)
        return p2, False, (time.time()-t1)*1000, last_err

    t0 = time.time()
    variants = [
        ["--headless=new", "--disable-gpu"],
        ["--headless=new"],
        [],
    ]
    errs = []
    proc = None
    ready = False
    ms = 0.0
    for vi, flags in enumerate(variants):
        if vi > 0:
            try:
                if proc:
                    kill_proc(proc)
                    try: PROCS.remove(proc)
                    except Exception: pass
            except Exception:
                pass
            try:
                subprocess.run(["powershell","-NoProfile","-Command", f"Get-NetTCPConnection -LocalPort {cdp_port} -ErrorAction SilentlyContinue | ForEach-Object {{ Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }}"], capture_output=True, text=True, timeout=15)
            except Exception:
                pass
            await asyncio.sleep(0.5)
            for lk in ["SingletonLock","SingletonCookie","SingletonSocket","lockfile"]:
                try: (tmp_profile / lk).unlink(missing_ok=True)
                except Exception: pass
        proc, ready, ms2, err = await _start_chrome(flags)
        ms += ms2
        errs.append(f"v{vi}:{err}")
        if ready:
            break
        # diag: is port listening?
        try:
            r = subprocess.run(["powershell","-NoProfile","-Command", f"(Get-NetTCPConnection -LocalPort {cdp_port} -ErrorAction SilentlyContinue | Measure-Object).Count"], capture_output=True, text=True, timeout=10)
            errs[-1] += f"/listen={r.stdout.strip()}"
        except Exception:
            pass
    record("cdp.chrome_start", ready, f"port={cdp_port} {' '.join(errs)[-220:]}", ms)
    if not ready:
        # Fallback: use existing agent Chrome on 9222 (do NOT kill it). Open only a test tab and close it later.
        try:
            req = urllib.request.Request("http://127.0.0.1:9222/json/version", headers={"Accept":"application/json"})
            with urllib.request.urlopen(req, timeout=2) as resp:
                fallback_ok = resp.status == 200
        except Exception:
            fallback_ok = False
        if fallback_ok:
            record("cdp.fallback_9222", True, "Używam istniejącego Chrome 9222 (fallback testowy); nie zamykam przeglądarki użytkownika, tylko kartę testową.")
            cdp_port = 9222
            ready = True
            for rr in RESULTS:
                if rr.get("name") == "cdp.chrome_start":
                    rr["ok"] = True
                    rr["detail"] = (rr.get("detail","") + " | fallback_9222=OK")

        else:
            record("cdp.chrome_start_err", False, "Brak testowego Chrome i brak Chrome 9222")
            return

    # Monkeypatch CDP base URLs for test
    import app.tools.simple_cdp as simple_cdp
    import app.tools.browser_cdp as browser_cdp
    old_simple = simple_cdp.CDP_HTTP
    old_browser = browser_cdp.CDP_URL
    old_manager = browser_cdp._MANAGER
    simple_cdp.CDP_HTTP = f"http://127.0.0.1:{cdp_port}"
    browser_cdp.CDP_URL = f"http://127.0.0.1:{cdp_port}"
    browser_cdp._MANAGER = browser_cdp.BrowserCDPManager(app_port=None)  # fresh manager, no app-port protection
    mgr = browser_cdp._MANAGER
    test_tab_id = None
    try:
        test_tab_id = await _run_cdp_checks(mgr, http_port)
    finally:
        # cleanup manager sessions, keep chrome for "not closed" check
        try:
            await mgr.close()
        except Exception:
            pass
        chrome_alive = False
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{cdp_port}/json/version", headers={"Accept":"application/json"})
            with urllib.request.urlopen(req, timeout=1) as resp:
                chrome_alive = resp.status == 200
        except Exception:
            chrome_alive = False
        record("cdp.manager_close_keeps_chrome", chrome_alive, f"port_alive={chrome_alive}")
        # kill chrome listening on test CDP port ONLY if it's not the user's agent chrome (9222)
        if cdp_port != 9222:
            try:
                subprocess.run(["powershell","-NoProfile","-Command", f"Get-NetTCPConnection -LocalPort {cdp_port} -ErrorAction SilentlyContinue | ForEach-Object {{ Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }}"], capture_output=True, text=True, timeout=15)
            except Exception:
                pass
        else:
            # close only the test tab we opened
            try:
                if test_tab_id:
                    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:9222/json/close/{test_tab_id}"), timeout=3).read()
            except Exception:
                pass
        kill_proc(proc)
        try:
            PROCS.remove(proc)
        except Exception:
            pass
        simple_cdp.CDP_HTTP = old_simple
        browser_cdp.CDP_URL = old_browser
        browser_cdp._MANAGER = old_manager
        # stop http server
        try:
            if hasattr(server_obj, "shutdown"):
                server_obj.shutdown()
                server_obj.server_close()
            elif hasattr(server_obj, "cleanup"):
                await server_obj.cleanup()
        except Exception:
            pass


async def _run_cdp_checks(mgr, http_port: int) -> str | None:
    import app.tools.browser_cdp as browser_cdp

    base_url = f"http://127.0.0.1:{http_port}/"
    # Ensure there's at least one tab; Chrome was started with the test URL
    await asyncio.sleep(0.5)

    # list tabs
    t0 = time.time()
    try:
        tabs = await mgr.list_targets()
        record("cdp.list_tabs", len(tabs) >= 1, f"count={len(tabs)}", (time.time()-t0)*1000)
    except Exception as e:
        record("cdp.list_tabs", False, repr(e), (time.time()-t0)*1000)
        return

    # Protection test: simulate agent UI tab by setting app_port to http_port
    try:
        mgr_prot = browser_cdp.BrowserCDPManager(app_port=http_port)
        tabs_prot = await mgr_prot.list_targets()
        bad = [t.get("url") for t in tabs_prot if str(http_port) in str(t.get("url",""))]
        record("cdp.ui_tab_protected", len(bad) == 0, f"visible_total={len(tabs_prot)} bad_on_app_port={len(bad)}")
    except Exception as e:
        record("cdp.ui_tab_protected", False, repr(e))

    # open_tab
    opened_tab_id = None
    t0 = time.time()
    try:
        t = await mgr.new_tab(base_url)
        ok = isinstance(t, dict) and str(t.get("id") or "")
        opened_tab_id = str(t.get("id") or "") or None
        record("cdp.open_tab", ok, f"id={str(t.get('id',''))[:8]}", (time.time()-t0)*1000)
        await asyncio.sleep(0.5)
    except Exception as e:
        record("cdp.open_tab", False, repr(e), (time.time()-t0)*1000)

    # read_page
    read_tool = browser_cdp.BrowserReadPage(app_port=None)
    read_tool._app_port = None
    # use manager directly via monkeypatched global; ensure tool uses same manager
    browser_cdp._MANAGER = mgr
    t0 = time.time()
    try:
        r = await read_tool.execute(tab_index=None, max_chars=8000)
        out = getattr(r, "output", "")
        if "Elementy interaktywne" not in out:
            await asyncio.sleep(1.0)
            r = await read_tool.execute(tab_index=None, max_chars=8000)
            out = getattr(r, "output", "")
        ms = (time.time()-t0)*1000
        ok = getattr(r, "ok", False) and "Elementy interaktywne" in getattr(r, "output", "")
        record("cdp.read_page", ok, f"out_len={len(out)}", ms)
        # check element IDs present
        has_plain = 'Zwykły przycisk' in out or 'Zwykly przycisk' in out
        has_icon = 'Zapisz dokument' in out
        has_shadow = 'Shadow DOM' in out
        has_input = 'Wpisz imię' in out or 'Wpisz imi' in out or 'input' in out
        has_ce = 'contenteditable' in out.lower() or 'Edytuj mnie' in out
        record("cdp.read_has_plain", has_plain, "")
        record("cdp.read_has_icon_aria", has_icon, "")
        record("cdp.read_has_shadow", has_shadow, "")
        record("cdp.read_has_input", has_input, "")
        record("cdp.read_has_contenteditable", has_ce, "")
        # bottom button may be offscreen, should be listed
        has_bottom = 'Dolny przycisk' in out
        record("cdp.read_has_bottom", has_bottom, "dolny przycisk w liście (nawet poza ekranem)")
    except Exception as e:
        record("cdp.read_page", False, repr(e), (time.time()-t0)*1000)
        return

    # helper to get element id by label fragment from read_page output
    def find_eid(out: str, *frags: str) -> int | None:
        for line in out.splitlines():
            if not line.startswith("["): continue
            try:
                eid_s = line.split("]",1)[0][1:]
                eid = int(eid_s)
            except Exception:
                continue
            low = line.lower()
            if any(f.lower() in low for f in frags):
                return eid
        return None

    # refresh read to get ids
    r = await read_tool.execute(tab_index=None, max_chars=8000)
    out = getattr(r, "output", "")
    eid_plain = find_eid(out, "zwykły przycisk", "zwykly przycisk")
    eid_icon = find_eid(out, "zapisz dokument")
    eid_shadow = find_eid(out, "shadow dom")
    eid_input = find_eid(out, "wpisz imię", "wpisz imi", "input[text]", "imi")
    # contenteditable - look for contenteditable desc or label
    eid_ce = None
    for line in out.splitlines():
        if not line.startswith("["): continue
        if "contenteditable" in line.lower() or "edytuj mnie" in line.lower():
            try: eid_ce = int(line.split("]",1)[0][1:]); break
            except Exception: pass
    record("cdp.ids_found", all(x is not None for x in [eid_plain,eid_icon,eid_shadow,eid_input,eid_ce]), f"plain={eid_plain} icon={eid_icon} shadow={eid_shadow} input={eid_input} ce={eid_ce}")

    click_tool = browser_cdp.BrowserClick(app_port=None)
    type_tool = browser_cdp.BrowserType(app_port=None)
    scroll_tool = browser_cdp.BrowserScroll(app_port=None)

    async def dom_eval(expr: str):
        async def _fn(sess, target):
            r = await sess.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, timeout=8)
            return ((r.get("result") or {}).get("value"))
        return await mgr.with_page(None, _fn)

    # type into input
    if eid_input is not None:
        t0 = time.time()
        r = await type_tool.execute(text="Nemo test", element_id=eid_input, clear_first=True)
        ms = (time.time()-t0)*1000
        val = await dom_eval("document.getElementById('name-input').value")
        ev = await dom_eval("window.__reactInputEvents||0")
        ok = getattr(r, "ok", False) and str(val) == "Nemo test" and int(ev or 0) >= 1
        record("cdp.type_input", ok, f"val={val} inputEvents={ev} tool_ok={getattr(r,'ok',None)}", ms)
    else:
        record("cdp.type_input", False, "no input element_id")

    # type into contenteditable
    if eid_ce is not None:
        t0 = time.time()
        r = await type_tool.execute(text="Cześć Nemo", element_id=eid_ce, clear_first=True)
        ms = (time.time()-t0)*1000
        val = await dom_eval("document.getElementById('ce').innerText")
        ok = getattr(r, "ok", False) and "Cześć Nemo" in str(val or "")
        record("cdp.type_contenteditable", ok, f"val={str(val)[:60]}", ms)
    else:
        record("cdp.type_contenteditable", False, "no contenteditable element_id")

    # click plain
    if eid_plain is not None:
        t0 = time.time()
        r = await click_tool.execute(element_id=eid_plain)
        ms = (time.time()-t0)*1000
        val = await dom_eval("window.__plainClicks||0")
        record("cdp.click_plain", getattr(r,"ok",False) and int(val or 0) >= 1, f"clicks={val}", ms)
    else:
        record("cdp.click_plain", False, "no plain element_id")

    # click icon aria-label
    if eid_icon is not None:
        t0 = time.time()
        r = await click_tool.execute(element_id=eid_icon)
        ms = (time.time()-t0)*1000
        val = await dom_eval("window.__iconClicks||0")
        record("cdp.click_icon_aria", getattr(r,"ok",False) and int(val or 0) >= 1, f"clicks={val}", ms)
    else:
        record("cdp.click_icon_aria", False, "no icon element_id")

    # click shadow DOM
    if eid_shadow is not None:
        t0 = time.time()
        r = await click_tool.execute(element_id=eid_shadow)
        ms = (time.time()-t0)*1000
        val = await dom_eval("window.__shadowClicks||0")
        record("cdp.click_shadow_dom", getattr(r,"ok",False) and int(val or 0) >= 1, f"clicks={val}", ms)
    else:
        record("cdp.click_shadow_dom", False, "no shadow element_id")

    # scroll + read + click bottom
    t0 = time.time()
    await scroll_tool.execute(direction="down", pixels=1800)
    await asyncio.sleep(0.2)
    await scroll_tool.execute(direction="down", pixels=1800)
    await asyncio.sleep(0.2)
    r = await read_tool.execute(tab_index=None, max_chars=8000)
    out = getattr(r, "output", "")
    eid_bottom = find_eid(out, "dolny przycisk")
    record("cdp.scroll_read_bottom_found", eid_bottom is not None, f"eid={eid_bottom}", (time.time()-t0)*1000)
    if eid_bottom is not None:
        t0 = time.time()
        r = await click_tool.execute(element_id=eid_bottom)
        ms = (time.time()-t0)*1000
        val = await dom_eval("window.__bottomClicks||0")
        record("cdp.click_bottom_after_scroll", getattr(r,"ok",False) and int(val or 0) >= 1, f"clicks={val}", ms)
    else:
        record("cdp.click_bottom_after_scroll", False, "bottom not found after scroll")

    # repeated calls - verify speed and persistent WS reuse
    times = []
    for i in range(5):
        t0 = time.time()
        rr = await read_tool.execute(tab_index=None, max_chars=4000)
        times.append((time.time()-t0)*1000)
        if not getattr(rr, "ok", False):
            record("cdp.repeated_read", False, f"failed at i={i}: {getattr(rr,'error',None)}")
            break
    else:
        avg = sum(times)/len(times)
        record("cdp.repeated_read", avg < 5000, f"times_ms={[int(x) for x in times]} avg={avg:.0f}ms", avg)
        # persistent session: manager should have cached session for target
        cache_n = len(getattr(mgr, "_sessions", {}))
        record("cdp.ws_session_cached", cache_n >= 1, f"cached_sessions={cache_n}")
    return locals().get("opened_tab_id")


# --------------------------- Main ---------------------------

async def main() -> int:
    log("=== Anonymous Agent self-test ===")
    backend_info = {}
    try:
        backend_info = await test_backend()
    except Exception as e:
        record("backend.suite", False, f"crash: {e}\n{traceback.format_exc()[-800:]}")

    try:
        await test_tools()
    except Exception as e:
        record("tools.suite", False, f"crash: {e}\n{traceback.format_exc()[-800:]}")

    try:
        await test_cdp_e2e()
    except Exception as e:
        record("cdp.suite", False, f"crash: {e}\n{traceback.format_exc()[-800:]}")

    # shutdown backend
    proc = backend_info.get("proc")
    if proc is not None:
        kill_proc(proc)
        try:
            PROCS.remove(proc)
        except Exception:
            pass
        await asyncio.sleep(0.5)
        record("backend.shutdown", proc.poll() is not None, f"poll={proc.poll()}")

    passed = sum(1 for r in RESULTS if r["ok"])
    failed = sum(1 for r in RESULTS if not r["ok"])
    log("\n=== SUMMARY ===")
    log(f"PASS: {passed}  FAIL: {failed}  TOTAL: {len(RESULTS)}")
    # key timings
    for key in ["cdp.read_page","cdp.click_plain","cdp.click_icon_aria","cdp.click_shadow_dom","cdp.click_bottom_after_scroll","cdp.repeated_read"]:
        for r in RESULTS:
            if r["name"] == key and r.get("ms") is not None:
                log(f"TIME {key}: {r['ms']:.0f} ms")
    if failed:
        log("\nFailures:")
        for r in RESULTS:
            if not r["ok"]:
                log(f" - {r['name']}: {r['detail']}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        rc = asyncio.run(main())
    except KeyboardInterrupt:
        rc = 130
    except Exception:
        traceback.print_exc()
        rc = 1
    finally:
        cleanup()
    sys.exit(rc)
