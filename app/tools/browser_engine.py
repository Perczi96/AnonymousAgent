"""Thin, opt-in browser backend router. CDP remains the untouched default."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from app.tools.browser_bidi import (
    BrowserEngineProxy,
    browser_focus_active_tab_engine,
    browser_new_tab_engine,
    browser_reconnect_engine,
    browser_screenshot_engine,
    browser_status_engine,
    make_browser_engine_tools,
    shutdown_browser_bidi,
)

__all__ = [
    "BrowserEngineProxy", "make_browser_engine_tools",
    "browser_focus_active_tab_engine", "browser_new_tab_engine",
    "browser_reconnect_engine", "browser_screenshot_engine",
    "browser_status_engine", "shutdown_browser_bidi",
]
