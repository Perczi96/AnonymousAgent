"""Regression tests for Etap 1: security hardening, redaction, and pin_editable."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.server as server
from app import redaction, updater
from app.attachments import safe_read_zip_member
from app.tools import background_process as bg
from app.tools import nemo_tools as nt
from app.tools import nuclei_tool as nuc
from app.tools.virtual_desktop import ALLOWED_GUI_APPS, VirtualDesktop, VirtualDesktopError


def test_updater_builds_release_url_locally_and_validates_github_zip_url(monkeypatch):
    monkeypatch.setenv("NEMO_UPDATE_REPO", "Perczi96/AnonymousAgent")
    assert updater._build_release_url("Perczi96/AnonymousAgent", "v1.5.0") == (
        "https://github.com/Perczi96/AnonymousAgent/releases/tag/v1.5.0"
    )
    # Valid official GitHub URLs
    assert updater._validate_github_zip_url(
        "https://github.com/Perczi96/AnonymousAgent/archive/refs/tags/v1.5.0.zip",
        "Perczi96/AnonymousAgent",
        "v1.5.0",
    )
    assert updater._validate_github_zip_url(
        "https://github.com/Perczi96/AnonymousAgent/releases/download/v1.5.0/nemo.zip",
        "Perczi96/AnonymousAgent",
        "v1.5.0",
    )
    # Malicious URLs rejected
    for bad in (
        "javascript:alert(1)",
        "http://github.com/Perczi96/AnonymousAgent/archive/refs/tags/v1.5.0.zip",
        "https://evil.example/Perczi96/AnonymousAgent/archive/refs/tags/v1.5.0.zip",
        "https://github.com/other/repo/archive/refs/tags/v1.5.0.zip",
        "https://github.com/Perczi96/AnonymousAgent/archive/refs/tags/v0.0.1.zip",
    ):
        with pytest.raises(ValueError):
            updater._validate_github_zip_url(bad, "Perczi96/AnonymousAgent", "v1.5.0")

    # check_update ignores malicious html_url from upstream JSON
    fake_payload = {
        "tag_name": "v9.9.9",
        "name": "Future",
        "body": "Notes",
        "html_url": "javascript:alert(1)",
        "assets": [
            {
                "name": "nemo.zip",
                "browser_download_url": "https://github.com/Perczi96/AnonymousAgent/releases/download/v9.9.9/nemo.zip",
                "digest": "sha256:" + ("a" * 64),
            }
        ],
    }

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return json.dumps(fake_payload).encode("utf-8")

    monkeypatch.setattr(updater.urllib.request, "urlopen", lambda *a, **k: FakeResp())
    info = updater.check_update(force=True)
    assert info["status"] == "ok"
    assert info["release_url"] == "https://github.com/Perczi96/AnonymousAgent/releases/tag/v9.9.9"
    assert "javascript:" not in info["release_url"]
    assert info["zip_sha256"] == "a" * 64


def test_updater_sha256_verification_rejects_mismatch(tmp_path, monkeypatch):
    monkeypatch.setenv("NEMO_UPDATE_REPO", "Perczi96/AnonymousAgent")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("VERSION", "9.9.9\n")
        z.writestr("app/__init__.py", "")
    zip_bytes = buf.getvalue()
    wrong_sha = hashlib.sha256(b"different").hexdigest()

    class FakeResp:
        def __init__(self, data, url):
            self._data = data
            self._pos = 0
            self._url = url
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def geturl(self): return self._url
        def read(self, n=-1):
            chunk = self._data[self._pos:self._pos + n]
            self._pos += len(chunk)
            return chunk

    zip_url = "https://github.com/Perczi96/AnonymousAgent/releases/download/v9.9.9/nemo.zip"
    class FakeOpener:
        def open(self, req, timeout=4):
            return FakeResp(zip_bytes, zip_url)

    monkeypatch.setattr(updater.urllib.request, "build_opener", lambda *a, **k: FakeOpener())
    res = updater.apply_update(
        release={
            "status": "ok",
            "update_available": True,
            "latest_version": "9.9.9",
            "tag_name": "v9.9.9",
            "zip_url": zip_url,
            "zip_sha256": wrong_sha,
        },
        root=tmp_path,
    )
    assert res["ok"] is False
    assert "SHA-256" in res["error"]


def test_nuclei_template_path_validation(tmp_path):
    td = tmp_path / "templates"
    td.mkdir()
    ok, err = nuc._validate_template_paths(["http/cve/test.yaml"], td)
    assert err is None and ok == ["http/cve/test.yaml"]
    for bad in (
        ["/etc/passwd"],
        ["../outside.yaml"],
        ["a.yaml,b.yaml"],
        ["https://evil.example/t.yaml"],
        ["file:///etc/passwd"],
        ["-flag"],
        ["sub\\bad.yaml"],
    ):
        res, err = nuc._validate_template_paths(bad, td)
        assert res is None and err


def test_nuclei_settings_validates_binary_name_and_version(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "_NUCLEI_CONFIG_PATH", tmp_path / "data" / "nuclei_config.json")
    client = TestClient(server.create_app())

    not_nuclei = tmp_path / "bash"
    not_nuclei.write_text("#!/bin/sh\necho hi\n")
    not_nuclei.chmod(0o755)
    r = client.post("/api/nuclei/settings", json={"enabled": True, "binary_path": str(not_nuclei)})
    assert r.status_code == 400

    valid_bin = tmp_path / "nuclei"
    valid_bin.write_text("#!/bin/sh\necho 'Nuclei Engine Version: v3.3.0'\n")
    valid_bin.chmod(0o755)
    monkeypatch.setattr(server, "_verify_nuclei_binary", lambda p: (True, ""))
    r2 = client.post("/api/nuclei/settings", json={"enabled": True, "binary_path": str(valid_bin)})
    assert r2.status_code == 200 and r2.json()["ok"] is True

    monkeypatch.setattr(server, "_verify_nuclei_binary", lambda p: (False, "bad version"))
    r3 = client.post("/api/nuclei/settings", json={"enabled": True, "binary_path": str(valid_bin)})
    assert r3.status_code == 400


def test_virtual_desktop_launch_app_uses_allowlist(tmp_path):
    m = VirtualDesktop(tmp_path)
    m.display = ":99"
    m._proc = type("P", (), {"poll": lambda self: None})()
    for denied in ("bash", "python3", "perl", "curl", "nc", "xterm", "thunar", "unknown_bin_xyz"):
        assert denied not in ALLOWED_GUI_APPS
        with pytest.raises(VirtualDesktopError):
            m.launch_app(denied, [])
    m._proc = None


def test_central_redactor_masks_extended_secrets():
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart123456"
    high_ent = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7d"
    sample = (
        f"Authorization: Basic dXNlcjpwYXNz\n"
        f"Cookie: sid=abc123; theme=dark\n"
        f"password=supersecretvalue\n"
        f'{{"api_key": "my-json-secret-value", "csrf": "csrf-val-123", "xsrf": "xsrf-val-123"}}\n'
        f"credential=cred-secret signature=sig-secret-123\n"
        f"https://example.com/api/data?access_token=qtok123&safe=1\n"
        f"https://example.com/token/veryLongPathToken12345\n"
        f"jwt={jwt}\n"
        f"raw={high_ent}\n"
    )
    masked = redaction.redact_text(sample)
    for leaked in (
        "dXNlcjpwYXNz",
        "sid=abc123",
        "supersecretvalue",
        "my-json-secret-value",
        "csrf-val-123",
        "xsrf-val-123",
        "cred-secret",
        "sig-secret-123",
        "qtok123",
        "veryLongPathToken12345",
        jwt,
        high_ent,
    ):
        assert leaked not in masked, f"Secret leaked: {leaked} in {masked}"
    assert "safe=1" in masked


def test_safe_url_fail_closed_and_cgnat(monkeypatch):
    def dns_fail(host, port):
        raise socket.gaierror("DNS failed")

    monkeypatch.setattr(socket, "getaddrinfo", dns_fail)
    with pytest.raises(ValueError):
        nt._safe_url("https://unresolvable.example/")

    for blocked in (
        "http://100.64.0.1/",
        "http://100.127.255.254/",
        "http://198.18.0.1/",
        "http://0.0.0.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data/",
    ):
        with pytest.raises(ValueError):
            nt._safe_url(blocked)

    assert nt._safe_url("https://93.184.216.34/") == "https://93.184.216.34/"


def test_zip_bomb_protection_in_attachments():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"<w:document>" + (b"A" * (2 * 1024 * 1024)) + b"</w:document>")
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as z:
        with pytest.raises(ValueError, match="ZIP bomb|limit"):
            safe_read_zip_member(z, "word/document.xml")

    ok_buf = io.BytesIO()
    with zipfile.ZipFile(ok_buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"<w:document><w:t>Hello</w:t></w:document>")
    ok_buf.seek(0)
    with zipfile.ZipFile(ok_buf, "r") as z:
        assert b"Hello" in safe_read_zip_member(z, "word/document.xml")


def test_background_process_env_scrub_isolation_and_tail(tmp_path):
    scrubbed = redaction.scrub_env({
        "PATH": "/usr/bin",
        "HOME": "/home/test",
        "OPENAI_API_KEY": "sk-secret",
        "MY_SECRET_TOKEN": "tok",
        "DB_PASSWORD": "pw",
    })
    assert "PATH" in scrubbed and "HOME" in scrubbed
    assert "OPENAI_API_KEY" not in scrubbed
    assert "MY_SECRET_TOKEN" not in scrubbed
    assert "DB_PASSWORD" not in scrubbed

    log = tmp_path / "big.log"
    lines = [f"line-{i}" for i in range(5000)]
    log.write_text("\n".join(lines), encoding="utf-8")
    tail = bg._read_log_tail(log, 3)
    assert tail == "line-4997\nline-4998\nline-4999"

    class DummyProc:
        def poll(self): return 0
        returncode = 0

    bg._PROCS.clear()
    try:
        bg._PROCS["p1"] = {
            "id": "p1", "session_id": "s1", "name": "a", "command": "echo",
            "process": DummyProc(), "state": "exited", "started_at": 1.0, "log": log,
        }
        bg._PROCS["p2"] = {
            "id": "p2", "session_id": "s2", "name": "b", "command": "echo",
            "process": DummyProc(), "state": "exited", "started_at": 1.0, "log": log,
        }
        assert [p["id"] for p in bg.list_processes("s1")] == ["p1"]
        assert bg.get_process("p2", session_id="s1") is None
        assert bg.get_process("p1", session_id="s1") is not None
    finally:
        bg._PROCS.clear()


def test_settings_pin_editable_dynamic_and_not_persisted(monkeypatch):
    saved = {}
    monkeypatch.setattr(server.settings_store, "save", lambda: saved.setdefault("ok", True))
    nw = server.settings_store.data.setdefault("app_network", {})
    nw["pin_hash"] = "dummy-hash"
    nw["pin_salt"] = "0011223344556677"

    local = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 50000), headers={"Host": "127.0.0.1:8765"})
    r_local = local.get("/api/settings")
    assert r_local.status_code == 200
    assert r_local.json()["app_network"]["pin_editable"] is True
    assert "pin_editable" not in server.settings_store.data["app_network"]

    lan = TestClient(server.create_app(), base_url="http://127.0.0.1:8765", client=("192.168.1.50", 50001), headers={"Host": "127.0.0.1:8765"})
    lan.cookies.set("nemo_lan_auth", server._pin_cookie_value())
    r_lan = lan.get("/api/settings")
    assert r_lan.status_code == 200
    assert r_lan.json()["app_network"]["pin_editable"] is False
    assert "pin_editable" not in server.settings_store.data["app_network"]
