"""Targeted tests closing all PR #3 independent re-audit findings."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
from app.core.schema import Message, ToolCall, ToolResult

from app import context_compress, nemo_session, redaction, session_persist, site_filter, updater
from app.browser_recipes import BrowserEngineAdapter
from app.server import GZipSSEBypassMiddleware
from app.tools import background_process, browser_bidi, browser_cdp, bwrap_sandbox, nemo_tools


# ---------------------------------------------------------------------------
# 1. BWRAP --info-fd handshake, degraded fallback marker, partial profile
# ---------------------------------------------------------------------------


def _write_fake_bwrap(tmp_path: Path, code: str) -> Path:
    script = tmp_path / "fake_bwrap.py"
    script.write_text("#!" + sys.executable + "\n" + code, encoding="utf-8")
    os.chmod(script, 0o755)
    return script


class _FakeBwrapSandbox:
    blocks_network = True

    def __init__(self, binary: Path, *, net_false: bool = True, net_true: bool = True):
        self.binary = str(binary)
        self._net_false = net_false
        self._net_true = net_true

    @property
    def active(self) -> bool:
        return self._net_false

    @property
    def has_any_profile(self) -> bool:
        return self._net_false or self._net_true

    def can_wrap(self, *, network: bool = False) -> bool:
        return self._net_true if network else self._net_false

    def wrap(self, argv: list[str], *, network: bool = False, cwd: Path | None = None, info_fd: int | None = None) -> list[str]:
        if not self.can_wrap(network=network):
            return list(argv)
        cmd = [self.binary]
        if info_fd is not None:
            cmd.extend(["--info-fd", str(int(info_fd))])
        cmd.extend(["--", *argv])
        return cmd


@pytest.mark.skipif(os.name == "nt", reason="POSIX fd pipe handshake test")
def test_bwrap_fake_stderr_after_info_fd_handshake_does_not_retry(tmp_path):
    counter = tmp_path / "count.txt"
    fake = _write_fake_bwrap(
        tmp_path,
        f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
fd = int(args[args.index('--info-fd') + 1])
os.write(fd, json.dumps({{"child-pid": os.getpid()}}).encode())
os.close(fd)
p = Path({str(counter)!r})
n = int(p.read_text()) if p.exists() else 0
p.write_text(str(n + 1))
sys.stderr.write("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\\n")
sys.exit(1)
""",
    )
    sb = _FakeBwrapSandbox(fake)
    res = asyncio.run(
        nemo_session._run("echo should_not_escape", tmp_path, 10, shell=True, sandbox=sb, network=False, workspace_mode=True)
    )
    assert res.ok is False
    assert counter.read_text() == "1"
    assert bwrap_sandbox.DEGRADED_FALLBACK_MARKER not in (res.output or "")


@pytest.mark.skipif(os.name == "nt", reason="POSIX fd pipe handshake test")
def test_bwrap_real_init_failure_without_info_fd_retries_once_with_marker(tmp_path):
    counter = tmp_path / "count.txt"
    fake = _write_fake_bwrap(
        tmp_path,
        """
import sys
sys.stderr.write("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\\n")
sys.exit(1)
""",
    )
    sb = _FakeBwrapSandbox(fake)
    cmd = f"{sys.executable} -c \"from pathlib import Path; p=Path({str(counter)!r}); p.write_text(str((int(p.read_text()) if p.exists() else 0)+1)); print('RAN_UNBOXED')\""
    res = asyncio.run(
        nemo_session._run(cmd, tmp_path, 10, shell=True, sandbox=sb, network=False, workspace_mode=True)
    )
    assert res.ok is True
    assert counter.read_text() == "1"
    assert "RAN_UNBOXED" in res.output
    assert bwrap_sandbox.DEGRADED_FALLBACK_MARKER in res.output


def test_bwrap_can_wrap_false_adds_degraded_marker(tmp_path):
    sb = _FakeBwrapSandbox(tmp_path / "nonexistent", net_false=False, net_true=False)
    res = asyncio.run(
        nemo_session._run(f"{sys.executable} -c \"print('OK')\"", tmp_path, 10, shell=True, sandbox=sb, network=False, workspace_mode=True)
    )
    assert res.ok is True
    assert "OK" in res.output
    assert bwrap_sandbox.DEGRADED_FALLBACK_MARKER in res.output


def test_bwrap_partial_network_true_profile_attached_and_used(tmp_path, monkeypatch):
    monkeypatch.setattr(
        bwrap_sandbox,
        "get_bwrap_status",
        lambda **kw: {
            "supported_os": True,
            "available": False,
            "active": False,
            "network_isolation_available": False,
            "network_sandbox_available": True,
            "binary": "/usr/bin/bwrap",
            "version": "0.9.0",
            "reason": "RTM_NEWADDR",
        },
    )
    sb = bwrap_sandbox.BwrapWorkspaceSandbox(tmp_path)
    assert sb.active is False
    assert sb.has_any_profile is True
    assert sb.can_wrap(network=True) is True
    assert sb.can_wrap(network=False) is False

    wrapped_net = sb.wrap(["echo", "hi"], network=True, cwd=tmp_path, info_fd=7)
    assert "/usr/bin/bwrap" in wrapped_net[0]
    assert "--info-fd" in wrapped_net
    assert "--unshare-net" not in wrapped_net

    wrapped_nonet = sb.wrap(["echo", "hi"], network=False, cwd=tmp_path)
    assert wrapped_nonet == ["echo", "hi"]


# ---------------------------------------------------------------------------
# 2. Cookies / storage opt-in without leaking to disk/archive/index/SSE/logs
# ---------------------------------------------------------------------------


def test_redaction_covers_session_cookies_and_tokens():
    sample = (
        "sessionid=SYNTH_111; session_id=SYNTH_222; csrftoken=SYNTH_333; "
        "csrf_token=SYNTH_444; xsrf-token=SYNTH_555; connect.sid=SYNTH_666; "
        "phpsessid=SYNTH_777; jsessionid=SYNTH_888; auth_token=SYNTH_999; sid=SYNTH_000"
    )
    out = redaction.redact_text(sample)
    for i in range(10):
        assert f"SYNTH_{i}{i}{i}" not in out

    custom_cookie = redaction.redact_sensitive_session_output("my_app_cookie=ULTRA_SECRET_XYZ; theme=dark", for_ui=True)
    assert "ULTRA_SECRET_XYZ" not in custom_cookie
    assert redaction.SENSITIVE_SSE_NOTICE in custom_cookie


def test_sensitive_eval_secret_kept_in_ram_but_absent_from_persist_archive_index_and_sse(tmp_path):
    secret = "SYNTH_SESSIONID_DO_NOT_PERSIST_991122"
    raw_output = f"sessionid={secret}; other_cookie=OTHER_VAL_88"

    # 1. SSE event masks output while ToolResult in RAM stays intact
    res = ToolResult(output=raw_output)
    object.__setattr__(res, "_nemo_sensitive_session_data", True)
    events = []
    adapter = nemo_session.EventUI(emit=events.append)
    tc = SimpleNamespace(id="call_secret_1", name="browser_eval_js", arguments={"script": "document.cookie"})
    adapter.on_tool_result(tc, res)

    assert secret in res.output  # RAM value preserved for LLM in current turn!
    assert len(events) == 1
    sse_payload = events[0].data
    assert sse_payload["sensitive"] is True
    assert secret not in str(sse_payload["output"])
    assert redaction.SENSITIVE_SSE_NOTICE in str(sse_payload["output"])

    # 2. Persistence redacts messages & archived_messages on disk while RAM keeps full text
    msg = Message.tool(raw_output, "call_secret_1", "browser_eval_js")
    object.__setattr__(msg, "_nemo_sensitive_session_data", True)

    fake_sess = SimpleNamespace(
        session_id="sess_sec_test",
        title="Secret test",
        access_mode="workspace",
        lang="pl",
        thinking_level="off",
        llm_config={},
        created_at=time.time(),
        updated_at=time.time(),
        user_msg_count=1,
        messages=[Message.user("check cookie"), msg],
        archived_messages=[msg],
        _sensitive_tool_call_ids={"call_secret_1"},
    )
    session_persist.save_session(tmp_path, fake_sess, touch=True)

    # RAM still has the full secret for the current turn model call
    assert secret in msg.content

    # On-disk session JSON must NOT contain secret
    sess_file = session_persist.session_path(tmp_path, "sess_sec_test")
    disk_raw = sess_file.read_text(encoding="utf-8")
    assert secret not in disk_raw
    assert "OTHER_VAL_88" not in disk_raw
    assert '"sensitive":true' in disk_raw.replace(" ", "").lower()

    # Index file & search_sessions must NOT contain secret
    idx_file = tmp_path / "data" / "sessions_index.json"
    if idx_file.exists():
        assert secret not in idx_file.read_text(encoding="utf-8")
    assert session_persist.search_sessions(tmp_path, secret) == []

    # Compression archive helper must NOT retain secret
    archived = context_compress.messages_to_archive_manual(
        [Message.user("u1"), msg, Message.user("u2"), Message.user("u3")],
        keep_turns=2,
    )
    assert archived
    assert all(secret not in str(getattr(m, "content", "") or "") for m in archived)
    assert secret in msg.content  # original RAM msg untouched

    # App log (if created) must not contain secret
    app_log = tmp_path / "data" / "app.log"
    if app_log.exists():
        assert secret not in app_log.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 3. Tight site_filter across CDP, BiDi, recipes, new_tab_engine, schemes
# ---------------------------------------------------------------------------


def _write_site_filter(root: Path, mode: str, domains: list[str]) -> None:
    cfg = root / "data" / "app_settings.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"site_filter": {"mode": mode, "domains": domains}, "ui_language": "pl"}), encoding="utf-8")


def test_site_filter_strict_validation_and_schemes():
    with pytest.raises(ValueError):
        site_filter.normalize_site_filter({"mode": "blacklist", "domains": ["bad domain with spaces"]}, strict=True)
    with pytest.raises(ValueError):
        site_filter.normalize_site_filter({"mode": "blacklist", "domains": ["not_valid!"]}, strict=True)

    wl = {"mode": "whitelist", "domains": ["allowed.example"]}
    bl = {"mode": "blacklist", "domains": ["blocked.example"]}

    assert site_filter.check_url_allowed("about:blank", wl)[0] is True
    assert site_filter.check_url_allowed("about:blank", bl)[0] is True
    assert site_filter.check_url_allowed("https://sub.allowed.example/x", wl)[0] is True
    assert site_filter.check_url_allowed("https://blocked.example/x", bl)[0] is False

    for bad in ("file:///etc/passwd", "chrome://settings", "data:text/html,hi", "javascript:alert(1)", "view-source:https://allowed.example"):
        ok_wl, msg_wl = site_filter.check_url_allowed(bad, wl)
        ok_bl, msg_bl = site_filter.check_url_allowed(bad, bl)
        assert ok_wl is False and "site_filter_blocked" in msg_wl
        assert ok_bl is False and "site_filter_blocked" in msg_bl


def test_cdp_site_filter_redirect_click_goback_and_existing_blocked_tab(tmp_path, monkeypatch):
    _write_site_filter(tmp_path, "blacklist", ["blocked.example"])

    class FakeSess:
        def __init__(self, url="https://allowed.example"):
            self.url = url
        async def call(self, method, params=None, timeout=5):
            if method == "Page.navigate":
                # Simulate server-side redirect from allowed -> blocked
                self.url = "https://blocked.example/landed"
            return {"result": {"value": {"url": self.url, "title": "T"}}}

    class FakeMgr:
        def __init__(self, url="https://allowed.example"):
            self.sess = FakeSess(url)
            self._last_target_id = "t1"
            self._element_fingerprints = {}
        async def get_target(self, tab_index=None):
            return {"id": "t1", "url": self.sess.url, "title": "T"}
        async def _get_session(self, target):
            return target, self.sess
        async def new_tab(self, url):
            self.sess.url = "https://blocked.example/redirected"
            return {"id": "t1", "url": self.sess.url, "title": "T", "tab_index": 0}
        async def work_pages(self):
            return [{"id": "t1", "url": self.sess.url, "title": "T"}]
        async def with_page(self, tab_index, fn):
            return await fn(self.sess, {"id": "t1", "url": self.sess.url, "title": "T"})

    mgr = FakeMgr("https://allowed.example")
    monkeypatch.setattr(browser_cdp, "get_browser_cdp_manager", lambda port=None: mgr)
    monkeypatch.setattr(browser_cdp, "_ensure_runtime", lambda sess: asyncio.sleep(0))
    monkeypatch.setattr(browser_cdp, "_wait_dom_ready", lambda sess, timeout_s=15: asyncio.sleep(0))
    monkeypatch.setattr(browser_cdp, "_settle_page", lambda sess, ms=1000: asyncio.sleep(0))
    async def _meta(sess): return {"url": sess.url, "title": "T"}
    monkeypatch.setattr(browser_cdp, "_page_meta", _meta)
    async def _snap(sess): return {"url": sess.url, "title": "T", "text": ""}
    monkeypatch.setattr(browser_cdp, "_page_snapshot", _snap)
    async def _loaded(sess, url): return {"url": sess.url, "title": "T", "body_text": "x"}
    monkeypatch.setattr(browser_cdp, "_ensure_new_tab_loaded", _loaded)

    # Redirect on navigate
    res = asyncio.run(browser_cdp.BrowserNavigate(root=tmp_path).execute(url="https://allowed.example"))
    assert res.ok is False and "site_filter_blocked" in (res.error or "")

    # Existing blocked tab on read_page and eval_js
    mgr.sess.url = "https://blocked.example/already"
    r_read = asyncio.run(browser_cdp.BrowserReadPage(root=tmp_path).execute())
    assert r_read.ok is False and "site_filter_blocked" in (r_read.error or "")
    r_eval = asyncio.run(nemo_tools.BrowserEvalJSTool(root=tmp_path).execute(script="1+1"))
    assert r_eval.ok is False and "site_filter_blocked" in (r_eval.error or "")

    # Go back landing on blocked
    mgr.sess.url = "https://blocked.example/hist"
    r_back = asyncio.run(browser_cdp.BrowserGoBack(root=tmp_path).execute())
    assert r_back.ok is False and "site_filter_blocked" in (r_back.error or "")

    # Click navigating to blocked
    mgr.sess.url = "https://allowed.example"
    async def _resolve(*a, **kw): return "a.bad"
    async def _act(*a, **kw): return {"ok": True}
    async def _click(sess, sel, frame):
        sess.url = "https://blocked.example/clicked"
        return "clicked"
    monkeypatch.setattr(browser_cdp, "_resolve_target", _resolve)
    monkeypatch.setattr(browser_cdp, "_actionability", _act)
    monkeypatch.setattr(browser_cdp, "_click_element", _click)
    r_click = asyncio.run(browser_cdp.BrowserClick(root=tmp_path).execute(target="a.bad"))
    assert r_click.ok is False and "site_filter_blocked" in (r_click.error or "")


def test_bidi_and_new_tab_engine_and_recipes_enforce_site_filter(tmp_path, monkeypatch):
    _write_site_filter(tmp_path, "blacklist", ["blocked.example"])

    class FakeClient:
        events = []
        async def command(self, method, params=None, timeout=10):
            return {}
        async def call_function(self, cid, decl, args=None, timeout=10):
            return {"url": "https://blocked.example/after", "title": "Blocked"}

    class FakeBiDiMgr:
        snapshots = {}
        fingerprints = {}
        fingerprint_history = {}
        revisions = {}
        _last_url = {}
        contexts = [{"id": "c1", "url": "https://blocked.example/tab", "title": "B"}]
        async def connect(self): return FakeClient()
        async def target(self, idx=None): return {"id": "c1", "url": "https://blocked.example/tab", "title": "B"}
        async def ensure_active_context(self, cid, c): pass
        async def new_tab(self, url): return {"id": "c1", "url": "https://blocked.example/redir", "tab_index": 0}
        async def refresh_contexts(self): return self.contexts

    # browser_new_tab_engine blocks for both BiDi and CDP
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "bidi", "port": 9223, "kind": "firefox", "tor_path": ""})
    monkeypatch.setattr(browser_bidi, "get_manager", lambda port, app_port=None: FakeBiDiMgr())
    r_bidi_tab = asyncio.run(browser_bidi.browser_new_tab_engine(url="https://blocked.example", root=tmp_path))
    assert r_bidi_tab["ok"] is False and "site_filter_blocked" in r_bidi_tab["error"]

    # Existing blocked BiDi tab on read_page and eval_js
    r_bidi_read = asyncio.run(browser_bidi.BiDiDispatcher(tmp_path, tmp_path).execute("browser_read_page"))
    assert r_bidi_read.ok is False and "site_filter_blocked" in (r_bidi_read.error or "")
    r_bidi_eval = asyncio.run(browser_bidi.browser_eval_js_bidi("1+1", root=tmp_path))
    assert r_bidi_eval.ok is False and "site_filter_blocked" in (r_bidi_eval.error or "")

    # CDP mode in browser_new_tab_engine
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "cdp", "port": 9223, "kind": "firefox", "tor_path": ""})
    r_cdp_tab = asyncio.run(browser_bidi.browser_new_tab_engine(url="https://blocked.example", root=tmp_path))
    assert r_cdp_tab["ok"] is False and "site_filter_blocked" in r_cdp_tab["error"]

    # BrowserEngineAdapter (browser_recipes.py) blocks navigate and evaluate
    monkeypatch.setattr(browser_bidi, "_config", lambda: {"engine": "bidi", "port": 9223, "kind": "firefox", "tor_path": ""})
    adapter = BrowserEngineAdapter(root=tmp_path)
    with pytest.raises(RuntimeError, match="site_filter_blocked"):
        asyncio.run(adapter.navigate("https://blocked.example"))
    with pytest.raises(RuntimeError, match="site_filter_blocked"):
        asyncio.run(adapter.evaluate("function(){return 1;}"))


# ---------------------------------------------------------------------------
# 4. Minor audit fixes: updater case-sensitivity, ?v= exact param, bg log cap
# ---------------------------------------------------------------------------


def test_updater_tag_check_is_case_sensitive():
    ok_url = "https://github.com/Perczi96/AnonymousAgent/archive/refs/tags/v1.5.0.zip"
    bad_url = "https://github.com/Perczi96/AnonymousAgent/archive/refs/tags/V1.5.0.zip"
    assert updater._validate_github_zip_url(ok_url, "Perczi96/AnonymousAgent", "v1.5.0") == ok_url
    with pytest.raises(ValueError):
        updater._validate_github_zip_url(bad_url, "Perczi96/AnonymousAgent", "v1.5.0")


def test_gzip_static_cache_requires_exact_v_param():
    app = FastAPI()
    app.add_middleware(GZipSSEBypassMiddleware)

    @app.get("/static/test.js")
    async def static_js():
        return PlainTextResponse("console.log(1);")

    client = TestClient(app)
    r_exact = client.get("/static/test.js?v=1.5.0")
    assert "immutable" in (r_exact.headers.get("cache-control") or "")

    r_fake = client.get("/static/test.js?xv=1.5.0")
    assert "immutable" not in (r_fake.headers.get("cache-control") or "")


def test_background_process_prunes_oldest_finished_logs(tmp_path):
    logdir = tmp_path / "bg_logs"
    logdir.mkdir()
    for i in range(35):
        p = logdir / f"job_{i:02d}.log"
        p.write_text(f"log {i}", encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))
    removed = background_process._prune_finished_logs(logdir, keep=30)
    assert removed == 5
    remaining = sorted(p.name for p in logdir.glob("*.log"))
    assert len(remaining) == 30
    assert remaining[0] == "job_05.log"
    assert remaining[-1] == "job_34.log"
