from __future__ import annotations

import asyncio
from pathlib import Path
from starlette.requests import Request

from app import main as nemo_main
from app import server


def test_skill_description_skips_markdown_quotes_and_truncates_at_word_boundary():
    from app.skills import _metadata_and_description
    text = ">\n>\n---\n> **Opis właściwego skilla** zawiera długie wyjaśnienie."
    _version, description = _metadata_and_description(text)
    assert description.startswith("Opis właściwego skilla")
    assert description != ">"
    _version, heading_description = _metadata_and_description("# Opis z nagłówka")
    assert heading_description == ""
    long_text = " ".join(["pełne_słowo"] * 30)
    _version, clipped = _metadata_and_description(long_text)
    assert clipped.endswith("…")
    assert not clipped[:-1].endswith("pełne_")


def test_safe_http_500_handler_masks_secrets_and_omits_request_headers_and_body(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    app = server.create_app()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/_test/error",
        "raw_path": b"/_test/error", "query_string": b"token=QUERY_SECRET",
        "headers": [(b"authorization", b"Bearer HEADER_SECRET"), (b"cookie", b"session=COOKIE_SECRET")],
        "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 8766),
    }
    request = Request(scope)
    exc = RuntimeError("provider failed nvapi-1234567890 Authorization: Bearer ERROR_SECRET Cookie: session=ERROR_COOKIE PIN=123456")
    response = asyncio.run(app.exception_handlers[Exception](request, exc))
    assert response.status_code == 500
    log = (tmp_path / "data" / "app.log").read_text(encoding="utf-8")
    assert "POST /_test/error" in log
    assert "RuntimeError" in log
    assert "[SECRET MASKED]" in log
    for secret in ("nvapi-1234567890", "HEADER_SECRET", "COOKIE_SECRET", "QUERY_SECRET", "ERROR_SECRET", "ERROR_COOKIE", "123456"):
        assert secret not in log


def test_linux_memory_diagnostics_normal_and_diag_error(monkeypatch):
    normal = nemo_main.collect_windows_diagnostics()
    assert normal.get("os") == "linux"
    assert isinstance(normal.get("avail_ram_mb"), int)
    assert isinstance(normal.get("swap_free_mb"), int)
    assert "diag_error" not in normal

    original_open = open
    def failing_open(path, *args, **kwargs):
        if str(path) == "/proc/meminfo":
            raise OSError("simulated meminfo read failure")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr("builtins.open", failing_open)
    failed = nemo_main.collect_windows_diagnostics()
    assert failed.get("os") == "linux"
    assert "diag_error" in failed
    assert "simulated meminfo read failure" in failed["diag_error"]
