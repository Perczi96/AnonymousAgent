"""Shared httpx AsyncClient helper resilient against malformed proxy env vars."""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def create_async_http_client(*, proxy: str = "", **kwargs: Any) -> httpx.AsyncClient:
    """Create an ``httpx.AsyncClient`` safely.

    Explicit ``proxy`` always uses ``trust_env=False``. When relying on environment
    proxy settings, malformed ``*_PROXY`` / ``NO_PROXY`` entries raising
    ``httpx.InvalidURL`` fall back to ``trust_env=False`` without logging env values.
    """
    if proxy:
        kwargs["proxy"] = proxy
        kwargs["trust_env"] = False
        return httpx.AsyncClient(**kwargs)
    try:
        return httpx.AsyncClient(**kwargs)
    except httpx.InvalidURL:
        logger.warning(
            "Invalid proxy configuration detected in environment variables; "
            "falling back to trust_env=False."
        )
        kwargs["trust_env"] = False
        return httpx.AsyncClient(**kwargs)


__all__ = ["create_async_http_client"]
