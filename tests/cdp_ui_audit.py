"""Realny audyt UI przez CDP (Chrome DevTools Protocol).
Otwiera tymczasowe Chrome z wlasnym profilem w %TEMP% i portem CDP 9223
(nie dotyka glownego Chrome uzytkownika na 9222), laczy sie do app Nemo na
porcie 2681, zbiera bledy JS, console.error i bledy sieci >=400,
klikaja w kluczowe elementy feature packa.
Wynik do data/cdp_ui_audit.txt.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

CDP_PORT = 9223
APP_URL = "http://127.0.0.1:2681/"
TEMP_PROFILE = os.path.join(os.environ.get("TEMP", r"C:\Windows\Temp"), "nemo_cdp_profile")
CHROME = None
for _p in [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
]:
    _p = os.path.expandvars(_p)
    if os.path.exists(_p):
        CHROME = _p
        break

errors: list[str] = []
network_errors: list[str] = []


def log(msg: str) -> None:
    print(msg, flush=True)


class CDPSession:
    def __init__(self, ws):
        self.ws = ws
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self.events: list[dict] = []

    async def send(self, method: str, params: dict | None = None, timeout: float = 10.0):
        rid = self._next_id
        self._next_id += 1
        fut = asyncio.get_event_loop().create_future()
        self._pending[rid] = fut
        await self.ws.send(json.dumps({"id": rid, "method": method, "params": params or {}}))
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def dispatch(self, message: str):
        data = json.loads(message)
        if "id" in data and data["id"] in self._pending:
            self._pending[data["id"]].set_result(data)
        elif "method" in data:
            self.events.append(data)
            m = data["method"]
            if m == "Runtime.exceptionThrown":
                ex = data["params"].get("exceptionDetails", {})
                errors.append(f"JS EXCEPTION: {ex.get('text','?')} at {ex.get('url','?')}:{ex.get('lineNumber','?')}")
            elif m == "Console.messageAdded":
                msg = data["params"]["message"]
                level = msg.get("level", "")
                text = msg.get("text", "")
                if level == "error":
                    errors.append(f"CONSOLE ERROR: {text}")
            elif m == "Network.responseReceived":
                resp = data["params"]["response"]
                url = resp.get("url", "")
                status = resp.get("status", 0)
                if status >= 400 and ("/api/" in url or "/static/" in url):
                    network_errors.append(f"HTTP {status} {url}")
            elif m == "Network.webSocketError" or m == "Network.loadingFailed":
                network_errors.append(f"NET FAIL {m}: {data['params']}")


async def wait_for_cdp(port: int, timeout_s: float = 30.0):
    import urllib.request

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as r:
                return json.loads(r.read())
        except Exception:
            await asyncio.sleep(1)
    raise RuntimeError(f"CDP nie odpowiedzial na porcie {port} po {timeout_s}s")


async def main() -> int:
    if not CHROME:
        log("Nie znaleziono Chrome!")
        return 1
    os.makedirs(TEMP_PROFILE, exist_ok=True)

    chrome_proc = subprocess.Popen(
        [
            CHROME,
            f"--remote-debugging-port={CDP_PORT}",
            f"--user-data-dir={TEMP_PROFILE}",
            "--no-first-run",
            "--no-default-browser-check",
            APP_URL,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    log(f"Chrome tymczasowy uruchomiony (pid {chrome_proc.pid}, profil {TEMP_PROFILE})")

    try:
        version = await wait_for_cdp(CDP_PORT)
        # Pobierz liste targetow i wybierz target typu "page" (strona),
        # a nie sam browser endpoint.
        import urllib.request

        page_ws_url = None
        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{CDP_PORT}/json/list", timeout=3
                ) as r:
                    targets = json.loads(r.read())
                for t in targets:
                    if t.get("type") == "page":
                        page_ws_url = t.get("webSocketDebuggerUrl")
                        break
            except Exception:
                pass
            if page_ws_url:
                break
            await asyncio.sleep(1)
        if not page_ws_url:
            raise RuntimeError("Nie znaleziono targetu typu 'page' w CDP")
        ws_url = page_ws_url
        log(f"CDP page target: {ws_url}")

        async with websockets.connect(ws_url) as ws:
            session = CDPSession(ws)

            async def listener():
                async for raw in ws:
                    await session.dispatch(raw)

            listen_task = asyncio.create_task(listener())

            for m in ["Runtime.enable", "Console.enable", "Network.enable", "Page.enable"]:
                await session.send(m)
            await session.send("Runtime.runIfWaitingForDebugger")

            # poczekaj na zaladowanie strony
            loaded = asyncio.get_event_loop().create_future()

            # zdarzenie load
            async def wait_load():
                while True:
                    for ev in list(session.events):
                        if ev["method"] == "Page.loadEventFired":
                            if not loaded.done():
                                loaded.set_result(True)
                    await asyncio.sleep(0.2)

            load_task = asyncio.create_task(wait_load())

            done, pending = await asyncio.wait(
                {loaded, asyncio.create_task(asyncio.sleep(15))},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if loaded in done:
                log("Strona zaladowana (loadEventFired)")
            else:
                log("Brak loadEventFerson po 15s — kontynuuje comunque")
            load_task.cancel()

            # sprawdz presence kluczowych elementow feature packa
            selectors = [
                "#nemo-plan", "#nemo-ctx-bar", "#nemo-preset-select",
                "#nemo-skills-menu", "#input", "#chat", "#thinkingLevel",
            ]
            for sel in selectors:
                res = await session.send(
                    "Runtime.evaluate",
                    {"expression": f"!!document.querySelector('{sel}')", "returnByValue": True},
                )
                val = res.get("result", {}).get("value", False)
                status = "OK" if val else "BRAK"
                log(f"Element {sel}: {status}")
                if not val:
                    errors.append(f"UI element missing: {sel}")

            # kliknij w kilka interaktywnych elementow, zeby wywalac fetch i ewentualne bledy
            clicks = [
                ("#thinkingLevel", "zmien poziom myslenia"),
                ("#nemo-preset-select", "otworz preset dropdown"),
                ("#nemo-ctx-compress", "przycisk kompresji kontekstu"),
            ]
            for sel, desc in clicks:
                res = await session.send(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            f"(el=>{{el&&el.click();return true;}})("
                            f"document.querySelector('{sel}'))"
                        ),
                        "returnByValue": True,
                    },
                )
                ok = res.get("result", {}).get("value", False)
                log(f"Klik {desc} ({sel}): {'OK' if ok else 'element nieznaleziony'}")
                if not ok:
                    errors.append(f"UI click failed: {sel} ({desc})")
                await asyncio.sleep(1.5)  # daj czas na fetch i bledy

            listen_task.cancel()

            log("")
            log("=== WYNIK AUDYTU CDP ===")
            log(f"Bledy JS/console: {len(errors)}")
            for e in errors:
                log("  - " + e)
            log(f"Bledy sieci (>=400): {len(network_errors)}")
            for e in network_errors:
                log("  - " + e)
            total = len(errors) + len(network_errors)
            log(f"RAZEM: {total} {'PASS' if total == 0 else 'FAIL'}")

            out = (
                "CDP UI AUDIT\n"
                f"Chrome: {CHROME}\n"
                f"Profil: {TEMP_PROFILE}\n"
                f"App: {APP_URL}\n"
                f"Bledy JS/console: {len(errors)}\n"
                + "".join("  - " + e + "\n" for e in errors)
                + f"Bledy sieci (>=400): {len(network_errors)}\n"
                + "".join("  - " + e + "\n" for e in network_errors)
                + f"RAZEM: {total} {'PASS' if total == 0 else 'FAIL'}\n"
            )
            (ROOT / "data" / "cdp_ui_audit.txt").write_text(out, encoding="utf-8")
            return 1 if total else 0
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=10)
        except Exception:
            chrome_proc.kill()
        log("Chrome tymczasowe zamkniete")


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
