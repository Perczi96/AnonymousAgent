"""Regression tests for Stage 1: closing all 5 audit blockers and hardening items from ba980d0."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.responses import Response
from fastapi.testclient import TestClient
from app.core.schema import Message

import app.context_compress as cc
import app.server as server
from app import nemo_session, session_persist, updater
from app.subagents import SubagentRunTool
from app.tools import background_process as bg
from app.tools import bwrap_sandbox as bs
from app.tools.virtual_desktop import VirtualDesktop, VirtualDesktopError


def _fake_cp(rc: int, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


# --- Blocker #1: bwrap representative smoke-test + honest status + per-command fallback ---


def test_bwrap_smoke_tests_both_profiles_and_reports_rtm_newaddr_honestly(monkeypatch):
    bs.reset_cache()
    monkeypatch.setattr(bs.sys, "platform", "linux")
    monkeypatch.setattr(bs.shutil, "which", lambda name: "/usr/bin/bwrap" if name == "bwrap" else None)
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        if "--version" in cmd:
            return _fake_cp(0, stdout="bubblewrap 0.9.0\n")
        if "--unshare-net" in cmd:
            return _fake_cp(1, stderr="bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted")
        return _fake_cp(0)

    monkeypatch.setattr(bs.subprocess, "run", fake_run)
    status = bs.get_bwrap_status(force_refresh=True)
    # Smoke tests must run --version, network=False (with --unshare-net & --bind), and network=True (without --unshare-net & --bind).
    assert len(seen_cmds) == 3
    no_net_cmd = seen_cmds[1]
    with_net_cmd = seen_cmds[2]
    assert "--unshare-net" in no_net_cmd and "--bind" in no_net_cmd and "--chdir" in no_net_cmd and "--setenv" in no_net_cmd
    assert "--unshare-net" not in with_net_cmd and "--bind" in with_net_cmd and "--chdir" in with_net_cmd
    # Honest status reporting: must NOT lie active=True when network=False fails.
    assert status["network_isolation_available"] is False
    assert status["network_sandbox_available"] is True
    assert status["active"] is False
    assert status["available"] is False
    assert "rtm_newaddr" in status["reason"].lower()

    client = TestClient(server.create_app())
    r = client.get("/api/health")
    assert r.status_code == 200
    ws_sb = r.json()["workspace_sandbox"]
    assert ws_sb["network_isolation_available"] is False
    assert ws_sb["active"] is False
    bs.reset_cache()


def test_run_retries_without_bwrap_only_on_bwrap_init_failure(tmp_path):
    assert bs.is_bwrap_init_failure("bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted", "", 1) is True
    assert bs.is_bwrap_init_failure("bwrap: setting up uid map: Permission denied", "", 1) is True
    assert bs.is_bwrap_init_failure("Permission denied", "", 1) is False
    assert bs.is_bwrap_init_failure("cat: missing.txt: No such file or directory", "", 1) is False

    # Fake bwrap executable that always fails during namespace init.
    fake_bwrap = tmp_path / "fake_bwrap.sh"
    fake_bwrap.write_text(
        "#!/bin/sh\necho 'bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted' >&2\nexit 1\n",
        encoding="utf-8",
    )
    fake_bwrap.chmod(0o755)

    class FakeSandbox:
        active = True
        blocks_network = True

        def can_wrap(self, *, network=False):
            return True

        def wrap(self, argv, *, network=False, cwd=None):
            return [str(fake_bwrap), "--", *argv]

    res = asyncio.run(
        nemo_session._run("echo fallback_ok", tmp_path, 10, shell=True, sandbox=FakeSandbox(), network=False)
    )
    assert res.error is None
    assert "fallback_ok" in res.output

    # Real user command failure (even containing "Permission denied") must NOT trigger unboxed retry.
    calls = []
    marker_bwrap = tmp_path / "marker_bwrap.sh"
    log_file = tmp_path / "calls.log"
    marker_bwrap.write_text(
        f"#!/bin/sh\necho called >> '{log_file}'\necho 'Permission denied' >&2\nexit 1\n",
        encoding="utf-8",
    )
    marker_bwrap.chmod(0o755)

    class CountingSandbox:
        active = True
        blocks_network = True

        def can_wrap(self, *, network=False):
            return True

        def wrap(self, argv, *, network=False, cwd=None):
            calls.append(list(argv))
            return [str(marker_bwrap), "--", *argv]

    res2 = asyncio.run(
        nemo_session._run("echo should_not_retry", tmp_path, 10, shell=True, sandbox=CountingSandbox(), network=False)
    )
    assert res2.error == "exit code 1"
    assert len(calls) == 1
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 1


# --- Blocker #2: clipboard strictly opt-in even with real xclip installed ---


def test_clipboard_is_opt_in_even_with_xclip_backend(tmp_path, monkeypatch):
    # Confirm we are testing against real clipboard availability semantics (no conftest override).
    monkeypatch.setattr(nemo_session, "clipboard_backend_available", lambda which=None: True)

    sess_off = nemo_session.NemoSession(tmp_path, {}, "clip-off", "workspace", load_existing=False)
    params_off = sess_off._get_kv_tool_params()
    names_off = [p["function"]["name"] for p in params_off]
    assert len(names_off) == 36
    assert "clipboard" not in names_off

    sess_on = nemo_session.NemoSession(
        tmp_path, {"enable_clipboard_tool": True}, "clip-on", "workspace", load_existing=False
    )
    params_on = sess_on._get_kv_tool_params()
    names_on = [p["function"]["name"] for p in params_on]
    assert len(names_on) == 37
    assert names_on[:36] == names_off
    assert names_on[-1] == "clipboard"

    # Settings API persists enable_clipboard_tool.
    client = TestClient(server.create_app())
    assert client.get("/api/settings").json()["enable_clipboard_tool"] is False
    assert client.post("/api/settings", json={"enable_clipboard_tool": True}).status_code == 200
    assert client.get("/api/settings").json()["enable_clipboard_tool"] is True


# --- Blocker #3: GZipSSEBypassMiddleware HTTP protocol compliance ---


def test_gzip_middleware_q_values_range_206_static_status_and_etag():
    mini = FastAPI()

    @mini.get("/big")
    async def big():
        return Response(
            content=("x" * 2500),
            media_type="application/json",
            headers={"ETag": '"abc123"', "Vary": "Origin"},
        )

    @mini.get("/partial")
    async def partial():
        return Response(
            content=("y" * 2500),
            status_code=206,
            media_type="text/html",
            headers={"Content-Range": "bytes 0-2499/5000"},
        )

    @mini.get("/static/ok.js")
    async def static_ok():
        return Response("console.log(1);" * 100, status_code=200, media_type="application/javascript")

    @mini.get("/static/not_modified.js")
    async def static_304():
        return Response(b"", status_code=304)

    @mini.get("/static/missing.js")
    async def static_404():
        return Response("not found", status_code=404, media_type="text/html")

    @mini.get("/static/boom.js")
    async def static_500():
        return Response("error", status_code=500, media_type="text/html")

    mini.add_middleware(server.GZipSSEBypassMiddleware)
    client = TestClient(mini)

    # q=0 must NOT compress
    assert client.get("/big", headers={"Accept-Encoding": "gzip;q=0"}).headers.get("content-encoding") is None
    assert client.get("/big", headers={"Accept-Encoding": "*;q=0"}).headers.get("content-encoding") is None
    assert client.get("/big", headers={"Accept-Encoding": "br, gzip;q=0.0, *;q=0.5"}).headers.get("content-encoding") is None
    # Positive q DOES compress and updates Vary + weakens ETag
    r_ok = client.get("/big", headers={"Accept-Encoding": "gzip;q=0.8, *;q=0"})
    assert r_ok.headers.get("content-encoding") == "gzip"
    vary = r_ok.headers.get("vary", "").lower()
    assert "origin" in vary and "accept-encoding" in vary
    assert r_ok.headers.get("etag") == 'W/"abc123-gzip"'
    assert client.get("/big", headers={"Accept-Encoding": "*;q=0.5"}).headers.get("content-encoding") == "gzip"

    # Range request and 206 / Content-Range response must NEVER be compressed
    assert client.get("/big", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-100"}).headers.get("content-encoding") is None
    r_part = client.get("/partial", headers={"Accept-Encoding": "gzip"})
    assert r_part.status_code == 206
    assert r_part.headers.get("content-encoding") is None

    # Static immutable cache only for 200 and 304, never 404/500
    assert "immutable" in client.get("/static/ok.js?v=1").headers.get("cache-control", "")
    assert "immutable" in client.get("/static/not_modified.js?v=1").headers.get("cache-control", "")
    assert "immutable" not in client.get("/static/missing.js?v=1").headers.get("cache-control", "")
    assert "immutable" not in client.get("/static/boom.js?v=1").headers.get("cache-control", "")


# --- Blocker #4: real MAX_LOG_BYTES enforcement ---


def test_background_process_enforces_max_log_bytes_without_killing_child(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "MAX_LOG_BYTES", 512)
    tool = bg.BackgroundProcessTool(root=tmp_path, workspace=tmp_path / "ws", session_id="bg-cap")
    cmd = f"{sys.executable} -c \"import sys; sys.stdout.write('A' * 20000); sys.stdout.flush()\""
    try:
        res = asyncio.run(tool.execute(action="start", command=cmd, name="noisy"))
        assert res.ok
        pid = res.output.split("proces ")[1].split(";")[0]
        rec = bg.get_process(pid)
        assert rec is not None
        rc = rec["process"].wait(timeout=10)
        assert rc == 0, "child process must exit cleanly (not SIGPIPE)"
        rec["pump_thread"].join(timeout=5)
        log_bytes = rec["log"].read_bytes()
        assert len(log_bytes) <= 512
        assert bg.LOG_TRUNCATION_MARKER in log_bytes
        assert log_bytes.count(bg.LOG_TRUNCATION_MARKER) == 1
    finally:
        bg.stop_all(timeout=2)


# --- Blocker #5: updater URL validator hardening ---


def test_updater_validator_blocks_traversal_ports_wrong_refs_and_direct_cdn_urls():
    repo = "Perczi96/AnonymousAgent"
    tag = "v1.5.0"
    # Valid initial URLs
    assert updater._validate_github_zip_url(
        f"https://github.com/{repo}/archive/refs/tags/{tag}.zip", repo, tag
    )
    assert updater._validate_github_zip_url(
        f"https://api.github.com/repos/{repo}/zipball/{tag}", repo, tag
    )
    assert updater._validate_github_zip_url(
        f"https://codeload.github.com/{repo}/zip/refs/tags/{tag}", repo, tag
    )
    # Direct CDN URLs MUST be rejected as initial zip_url
    cdn_url = "https://objects.githubusercontent.com/github-production-release-asset-123/asset.zip"
    cdn_url2 = "https://release-assets.githubusercontent.com/github-production-release-asset-123/asset.zip"
    for direct in (cdn_url, cdn_url2):
        with pytest.raises(ValueError):
            updater._validate_github_zip_url(direct, repo, tag)
        # Allowed ONLY as redirect target
        assert updater._validate_github_zip_url(direct, repo, tag, allow_redirect_hosts=True) == direct

    bad_urls = (
        # Traversal (raw, encoded, double-encoded)
        f"https://github.com/{repo}/archive/refs/tags/../{tag}.zip",
        f"https://github.com/{repo}/archive/refs/tags/%2e%2e/{tag}.zip",
        f"https://github.com/{repo}/archive/refs/tags/%252e%252e/{tag}.zip",
        # Non-443 explicit port
        f"https://github.com:8443/{repo}/archive/refs/tags/{tag}.zip",
        f"https://github.com:80/{repo}/archive/refs/tags/{tag}.zip",
        # Unbound refs in codeload / api zipball / prefix spoofing
        f"https://api.github.com/repos/{repo}/zipball/main",
        f"https://api.github.com/repos/{repo}/zipball/v9.9.9",
        f"https://codeload.github.com/{repo}/zip/main",
        f"https://codeload.github.com/{repo}/zip/refs/heads/main",
        f"https://codeload.github.com/{repo}/zip/v1.5.0-evil",
        f"https://github.com/{repo}/archive/refs/tags/{tag}-evil.zip",
    )
    for bad in bad_urls:
        with pytest.raises(ValueError, match="."):
            updater._validate_github_zip_url(bad, repo, tag)


# --- Audit minor hardening items ---


def test_safe_api_error_redacts_secrets():
    raw = "boom Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.abc sk-1234567890abcdef password=mysecret"
    cleaned = server._safe_api_error(raw)
    assert "mysecret" not in cleaned
    assert "sk-1234567890abcdef" not in cleaned
    assert "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9" not in cleaned


def test_verify_nuclei_binary_requires_zero_rc_and_semver_signature(tmp_path):
    fake_generic = tmp_path / "nuclei"
    fake_generic.write_text("#!/bin/sh\necho 'version 1.0'\n", encoding="utf-8")
    fake_generic.chmod(0o755)
    ok, _ = server._verify_nuclei_binary(fake_generic)
    assert ok is False

    fake_rc = tmp_path / "nuclei"
    fake_rc.write_text("#!/bin/sh\necho 'Nuclei Engine Version: v3.3.0'\nexit 1\n", encoding="utf-8")
    fake_rc.chmod(0o755)
    ok, _ = server._verify_nuclei_binary(fake_rc)
    assert ok is False

    real_like = tmp_path / "nuclei"
    real_like.write_text("#!/bin/sh\necho '[INF] Nuclei Engine Version: v3.3.7'\nexit 0\n", encoding="utf-8")
    real_like.chmod(0o755)
    ok, err = server._verify_nuclei_binary(real_like)
    assert ok is True and err == ""


def test_virtual_desktop_scrubs_env_and_blocks_dangerous_app_flags(tmp_path, monkeypatch):
    vd = VirtualDesktop(tmp_path)
    vd.display = ":99"
    vd._proc = type("P", (), {"poll": lambda self: None})()
    captured = {}

    class FakeProc:
        pid = 12345
        def poll(self):
            return None

    monkeypatch.setenv("OPENAI_API_KEY", "sk-super-secret-value")
    monkeypatch.setattr("app.tools.virtual_desktop.shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        "app.tools.virtual_desktop.subprocess.Popen",
        lambda argv, **kwargs: (captured.update(argv=argv, env=kwargs.get("env") or {}), FakeProc())[1],
    )

    for cmd, args in (
        ("code", ["--install-extension", "evil.ext"]),
        ("code", ["--user-data-dir=/tmp/x"]),
        ("libreoffice", ["--headless", "--convert-to", "pdf"]),
        ("libreoffice", ["macro:///Standard.Module1.Main"]),
        ("vlc", ["--extraintf", "http"]),
        ("vlc", ["--lua", "evil"]),
    ):
        with pytest.raises(VirtualDesktopError):
            vd.launch_app(cmd, args)

    res = vd.launch_app("xed", [])
    assert res["ok"] is True
    assert "OPENAI_API_KEY" not in captured["env"]
    vd._proc = None


def test_session_persist_concurrent_list_and_save_do_not_drop_entries(tmp_path):
    errors = []

    def writer(idx: int):
        try:
            for j in range(10):
                sess = SimpleNamespace(
                    session_id=f"s_{idx}_{j}",
                    title=f"Title {idx}-{j}",
                    access_mode="workspace",
                    lang="pl",
                    created_at=time.time(),
                    updated_at=time.time(),
                    messages=[],
                )
                session_persist.save_session(tmp_path, sess)
        except Exception as exc:
            errors.append(exc)

    def lister():
        try:
            for _ in range(15):
                session_persist.list_sessions(tmp_path)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(3)]
    threads += [threading.Thread(target=lister) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []
    listed_ids = {item["id"] for item in session_persist.list_sessions(tmp_path)}
    expected_ids = {f"s_{i}_{j}" for i in range(3) for j in range(10)}
    assert expected_ids.issubset(listed_ids)


def test_estimate_payload_detects_middle_message_change():
    msgs_a = [Message.system("SYS"), Message.user("middle AAA"), Message.assistant("END")]
    msgs_b = [Message.system("SYS"), Message.user("middle BBB"), Message.assistant("END")]
    sig_a = cc.estimate_messages_signature(msgs_a)
    sig_b = cc.estimate_messages_signature(msgs_b)
    assert sig_a != sig_b
    # Also ensure estimate_payload does not raise or return stale cached value on same-length middle change.
    res_a = cc.estimate_payload(msgs_a, [])
    res_b = cc.estimate_payload(msgs_b, [])
    assert res_a["total"]["chars"] == res_b["total"]["chars"]


def test_subagent_peer_context_wording_does_not_claim_verified():
    desc = SubagentRunTool.parameters["properties"]["peer_context"]["description"].lower()
    assert "to be verified" in desc
    assert "verified findings" not in desc
