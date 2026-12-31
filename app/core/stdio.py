"""Cross-platform console encoding helpers (stdlib only).

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import codecs
import contextlib
import locale
import sys


def utf8_console() -> None:
    """Reconfigure stdout and stderr to UTF-8 with replacement errors when supported."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(Exception):
                reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def _console_code_page() -> int | None:
    codepage = 0
    with contextlib.suppress(Exception):
        import ctypes

        codepage = int(ctypes.windll.kernel32.GetConsoleOutputCP())  # type: ignore[attr-defined]
    return codepage or None


def console_encoding() -> str:
    """Return the active console output code page or locale preferred encoding."""
    codepage = _console_code_page()
    if codepage:
        return f"cp{codepage}"
    return locale.getpreferredencoding(False) or "utf-8"


_BOMS = (
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
    (codecs.BOM_UTF8, "utf-8"),
)


def decode_output(data: bytes) -> str:
    """Decode subprocess or file bytes: BOM first, then strict UTF-8, then console code page."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            return data[len(bom) :].decode(encoding, errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    encoding = console_encoding()
    if encoding.replace("-", "").lower() in {"utf8", "utf8mb4"}:
        return data.decode("utf-8", errors="replace")
    try:
        return data.decode(encoding)
    except (LookupError, UnicodeDecodeError):
        return data.decode("utf-8", errors="replace")


__all__ = ["console_encoding", "decode_output", "utf8_console"]
