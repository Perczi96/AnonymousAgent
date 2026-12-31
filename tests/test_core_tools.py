from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.core.tools import Files, PythonExecute, Shell, Terminate, WebFetch, WebSearch
from app.core.tools.base import BaseTool, CallAssessment, ToolCollection, int_arg, number_arg, safe_execute
from app.core.tools.shell import MAX_OUTPUT_BYTES, code_reach, scrubbed_env
from app.core.tools.web import _is_private_host, fetch_public


def _run(coro):
    return asyncio.run(coro)


def test_arg_helpers_and_tool_collection():
    assert number_arg("42", 10, 1, 100) == 42.0
    assert number_arg("bad", 10, 1, 100) == 10.0
    assert number_arg(float("nan"), 10, 1, 100) == 10.0
    assert number_arg(999, 10, 1, 100) == 100.0
    assert int_arg("7.9", 5, 1, 10) == 7

    t = Terminate()
    col = ToolCollection(t)
    assert "terminate" in col
    assert len(col) == 1
    assert col.get("terminate") is t
    r = _run(col.execute("terminate", {"status": "success", "summary": "done"}))
    assert r.ok and r.stop is True and r.output == "done"
    assert not _run(col.execute("missing")).ok


def test_files_workspace_bounds_and_actions(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")

    files = Files(workspace=ws)
    assert _run(files.execute(action="write", path="a/b.txt", content="hello\\nworld\\n!")).ok
    read_res = _run(files.execute(action="read", path="a/b.txt"))
    assert read_res.ok and "hello\nworld\n!" in read_res.output
    assert _run(files.execute(action="append", path="a/b.txt", content="\nmore")).ok
    assert "a/b.txt" in _run(files.execute(action="search", pattern="**/*.txt")).output
    assert "a" in _run(files.execute(action="list")).output

    traversal = _run(files.execute(action="read", path="../secret.txt"))
    assert not traversal.ok and "outside the workspace" in (traversal.error or "")


def test_shell_and_python_execute_and_scrubbed_env(tmp_path):
    env = scrubbed_env({"PATH": "/usr/bin", "OPENAI_API_KEY": "secret", "NEMO_TOKEN": "tok", "SAFE_VAR": "1"})
    assert "OPENAI_API_KEY" not in env
    assert "NEMO_TOKEN" not in env
    assert env["SAFE_VAR"] == "1"
    assert env["NEMO_SANDBOX"] == "1"
    assert MAX_OUTPUT_BYTES == 2 * 1024 * 1024
    assert "network" in code_reach("import httpx\n")

    sh = Shell(workspace=tmp_path)
    r = _run(sh.execute(command="echo ok_shell"))
    assert r.ok and "ok_shell" in r.output

    py = PythonExecute(workspace=tmp_path)
    r_py = _run(py.execute(code="print(6 * 7)"))
    assert r_py.ok and "42" in r_py.output


def test_web_fetch_ssrf_and_redirect_guard(monkeypatch):
    assert _is_private_host("localhost") is True
    assert _is_private_host("127.0.0.1") is True
    assert _is_private_host("169.254.169.254") is True
    assert _is_private_host("10.0.0.1") is True
    assert _is_private_host("foo.internal") is True

    real_private = _is_private_host
    monkeypatch.setattr(
        "app.core.tools.web._is_private_host",
        lambda h: False if h == "public.example" else real_private(h),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "public.example":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        raise AssertionError(f"SSRF hop must be blocked: {request.url}")

    with pytest.raises(PermissionError):
        _run(fetch_public("https://public.example/start", timeout=5.0, transport=httpx.MockTransport(handler)))

    r_fail = _run(WebFetch().execute(url="http://127.0.0.1:8080/secret"))
    assert not r_fail.ok and "private/internal" in (r_fail.error or "")


def test_safe_execute_handles_raw_json_and_exceptions():
    t = Terminate()
    bad = _run(safe_execute(t, {"__raw__": "{broken"}))
    assert not bad.ok and "not valid JSON" in (bad.error or "")
    assert isinstance(t.assess({}), CallAssessment)


def test_p2_3_ssrf_gaierror_fail_closed_and_url_credentials_blocked(monkeypatch):
    import socket

    def fail_dns(_host, _port):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr("app.core.tools.web.socket.getaddrinfo", fail_dns)
    assert _is_private_host("unresolvable.invalid") is True

    wf = WebFetch()
    r = _run(wf.execute(url="https://alice:topsecret@example.com/private"))
    assert not r.ok and "credentials" in (r.error or "").lower()
    assert "topsecret" not in wf.assess({"url": "https://alice:topsecret@example.com/private"}).summary

    with pytest.raises(PermissionError, match="credentials"):
        _run(fetch_public("https://alice:topsecret@example.com/", timeout=5.0))


def test_p2_4_scrubbed_env_filters_url_credentials_pwd_and_dsn():
    env = scrubbed_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/home/demo",
            "PWD": "/tmp/work",
            "PUBLIC_URL": "https://example.com/api",
            "HTTP_PROXY_SAFE": "http://proxy.local:8080",
            "DATABASE_URL": "postgres://app:synth_db_pw@db.internal:5432/app",
            "REDIS_URL": "redis://:synth_redis_pw@redis.internal:6379/0",
            "MONGODB_URI": "mongodb+srv://u:synth_mongo_pw@cluster.example/db",
            "HTTPS_PROXY": "http://px_user:synth_px_pw@proxy.internal:8080",
            "MYSQL_PWD": "synth_mysql_pw",
            "SENTRY_DSN": "https://synth_dsn@o1.ingest.sentry.io/1",
            "MY_API_KEY": "synth_api_key",
        }
    )
    assert env["PATH"] == "/usr/bin"
    assert env["HOME"] == "/home/demo"
    assert env["PWD"] == "/tmp/work"
    assert env["PUBLIC_URL"] == "https://example.com/api"
    assert env["HTTP_PROXY_SAFE"] == "http://proxy.local:8080"
    for dropped in ("DATABASE_URL", "REDIS_URL", "MONGODB_URI", "HTTPS_PROXY", "MYSQL_PWD", "SENTRY_DSN", "MY_API_KEY"):
        assert dropped not in env, f"{dropped} should have been stripped"


