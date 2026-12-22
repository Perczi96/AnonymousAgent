"""Opt-in LIVE smoke test. Run with NEMO_BROWSER_LIVE=1; uses only an isolated /tmp Chromium profile on CDP :9230."""
import asyncio
import os
import re
import shutil
import signal
import socket
import subprocess
import time
import tempfile
import urllib.request
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(os.environ.get("NEMO_BROWSER_LIVE") != "1", reason="set NEMO_BROWSER_LIVE=1 for isolated Chromium live test")


def _memory_available_mb():
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


def _port_open():
    try:
        with socket.create_connection(("127.0.0.1", 9230), timeout=.2):
            return True
    except OSError:
        return False


def test_ax_click_and_browser_eval_opsec_live(monkeypatch):
    if _memory_available_mb() < 1200:
        pytest.skip("less than 1200 MB available RAM")
    if _port_open():
        pytest.skip("CDP port 9230 is already in use")
    executable = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
    if not executable:
        pytest.skip("Chromium executable not found")

    temp_root = tempfile.TemporaryDirectory(prefix="nemo-browser-opsec-ax-live-")
    tmp_path = Path(temp_root.name)
    profile = tmp_path / "isolated-chromium-profile"
    html = tmp_path / "spa.html"
    html.write_text("""<!doctype html><html><head><meta charset='utf-8'><title>Nemo AX OPSEC LIVE</title></head><body>
<a id='nav' href='#nav-hit'>Stable navigation link</a>
<button id='target' aria-label='Run live action' onclick=\"document.getElementById('result').textContent='CLICK_OK'\">Click live action</button>
<input id='typed' aria-label='Type here' type='text'>
<div id='result'>NOT_CLICKED</div><div id='banner'>banner 0</div>
<script>let n=0;setInterval(()=>{document.getElementById('banner').textContent='banner '+(++n)},200);localStorage.setItem('token','LIVE_TEST_SECRET')</script>
</body></html>""", encoding="utf-8")
    proc = subprocess.Popen([
        executable, "--headless=new", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
        "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9230",
        f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check", html.as_uri(),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)

    async def run():
        import app.tools.simple_cdp as simple_cdp
        import app.tools.browser_cdp as browser_cdp
        from app.tools.browser_cdp import BrowserReadPage, BrowserClick, BrowserType
        from app.tools.nemo_tools import BrowserEvalJSTool

        monkeypatch.setattr(simple_cdp, "CDP_HTTP", "http://127.0.0.1:9230")
        browser_cdp._MANAGER = None
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:9230/json/version", timeout=.3) as response:
                    if response.status == 200:
                        break
            except Exception:
                await asyncio.sleep(.2)
        else:
            pytest.fail("isolated Chromium did not expose CDP :9230")

        read = await BrowserReadPage().execute(mode="ax")
        assert read.ok, read.error
        match = re.search(r'button\s+"Run live action"\s+\[id=(e\d+)\]', read.output)
        assert match, read.output[:1200]
        clicked = await BrowserClick().execute(element_id=match.group(1))
        assert clicked.ok, clicked.error
        input_match = re.search(r'textbox\s+"Type here"\s+\[id=(e\d+)\]', read.output)
        assert input_match, read.output[:1200]
        typed = await BrowserType().execute(text="typed-ok", element_id=input_match.group(1))
        assert typed.ok, typed.error
        eval_tool = BrowserEvalJSTool(root=tmp_path)
        title = await eval_tool.execute(script="document.title")
        assert title.ok and "Nemo AX OPSEC LIVE" in title.output
        result = await eval_tool.execute(script="document.getElementById('result').textContent")
        assert result.ok and "CLICK_OK" in result.output
        input_value = await eval_tool.execute(script="document.querySelector('#typed').value")
        assert input_value.ok and "typed-ok" in input_value.output
        for script in ("document.cookie", "localStorage.getItem('token')"):
            blocked = await eval_tool.execute(script=script)
            assert not blocked.ok and "browser_session_secret_blocked" in (blocked.error or "")
        manager = browser_cdp._MANAGER
        if manager:
            await manager.close()
        browser_cdp._MANAGER = None

    try:
        asyncio.run(run())
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        shutil.rmtree(profile, ignore_errors=True)
        html.unlink(missing_ok=True)
        temp_root.cleanup()
