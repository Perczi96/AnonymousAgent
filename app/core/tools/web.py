"""Web tools: search and public read-only fetch with SSRF protection.

See NOTICE for GNU GPL-3.0-or-later license and historical attribution.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import socket
from typing import Any
from urllib.parse import urlparse

import httpx
from pydantic import Field

from app.core.config import SearchSettings
from app.core.schema import RiskLevel, ToolResult
from app.core.tools.base import BaseTool, CallAssessment, int_arg
from app.version import APP_VERSION

USER_AGENT = (
    f"Mozilla/5.0 (X11; Linux x86_64) AnonymousAgent-Nemo/{APP_VERSION} "
    "(+https://github.com/Perczi96/AnonymousAgent)"
)

MAX_REDIRECTS = 5
MAX_BODY_BYTES = 8 * 1024 * 1024


def _default_search_provider() -> Any:
    from app.core.search import WebSearchProvider

    return WebSearchProvider(SearchSettings())


def host_of(url: str) -> str | None:
    try:
        host = urlparse(url).hostname
    except ValueError:
        return None
    return host.lower() if host else None


import re

_URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/?#\s'\"<>]+)@")


def _redact_url_creds(text: str) -> str:
    return _URL_CREDS_RE.sub(r"\1[REDACTED]@", str(text or ""))


def _has_url_credentials(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return True
    return parsed.username is not None or parsed.password is not None


def _is_private_host(host: str) -> bool:
    """SSRF guard (fail-closed) refusing non-global, local, reserved, and unresolvable hosts."""
    clean = (host or "").strip().lower().rstrip(".")
    if not clean or clean in ("localhost", "localhost.localdomain") or clean.endswith(
        (".local", ".internal", ".localhost")
    ):
        return True
    try:
        ips = [ipaddress.ip_address(clean)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(clean, None)
        except (socket.gaierror, OSError):
            return True
        ips = []
        for info in infos:
            try:
                ips.append(ipaddress.ip_address(info[4][0]))
            except (IndexError, ValueError):
                continue
        if not ips:
            return True
    for raw_ip in ips:
        ip = getattr(raw_ip, "ipv4_mapped", None) or raw_ip
        if (
            not ip.is_global
            or ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return True
    return False


async def read_capped(resp: httpx.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in resp.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= limit:
            break
    return b"".join(chunks)[:limit]


async def fetch_public(
    url: str,
    timeout: float,
    headers: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.Response:
    """GET ``url`` following up to ``MAX_REDIRECTS`` hops with SSRF checks on every hop."""
    from app.core.http import create_async_http_client

    async with create_async_http_client(
        follow_redirects=False, timeout=timeout, headers=headers, transport=transport
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            try:
                parsed = urlparse(url)
            except ValueError as exc:
                raise PermissionError("invalid url") from exc
            if parsed.scheme.lower() not in ("http", "https"):
                raise PermissionError("invalid url")
            if parsed.username is not None or parsed.password is not None:
                raise PermissionError("refusing URL with embedded credentials")
            host = host_of(url)
            if not host:
                raise PermissionError("invalid url")
            if await asyncio.to_thread(_is_private_host, host):
                raise PermissionError(f"refusing to fetch private/internal host '{host}'")
            resp = await client.send(client.build_request("GET", url), stream=True)
            try:
                if resp.is_redirect and "location" in resp.headers:
                    url = (
                        str(resp.next_request.url)
                        if resp.next_request
                        else resp.headers["location"]
                    )
                    continue
                body = await read_capped(resp, MAX_BODY_BYTES)
            finally:
                await resp.aclose()
            kept = [
                (k, v)
                for k, v in resp.headers.multi_items()
                if k.lower() not in ("content-encoding", "content-length")
            ]
            return httpx.Response(
                resp.status_code, headers=kept, content=body, request=resp.request
            )
        raise PermissionError(f"more than {MAX_REDIRECTS} redirects")


class WebSearch(BaseTool):
    name: str = "web_search"
    description: str = (
        "Search the web. Returns titles, URLs and snippets. Use `web_fetch` to read a result in "
        "full."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
            "region": {
                "type": "string",
                "description": "e.g. 'wt-wt' (default), 'cn-zh', 'us-en'.",
            },
        },
        "required": ["query"],
    }
    risk: RiskLevel = RiskLevel.SAFE
    egress: bool = True
    provider: Any = Field(default_factory=_default_search_provider)

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        return CallAssessment(
            risk=RiskLevel.MODERATE,
            egress=True,
            egress_target=self.provider.host,
            egress_configured=True,
            summary=f"web_search: {str(args.get('query', ''))[:120]}",
        )

    async def execute(
        self, query: str = "", max_results: int = 6, region: str = "wt-wt", **_: Any
    ) -> ToolResult:
        if not query.strip():
            return ToolResult.fail("empty query")
        max_results = int_arg(max_results, 6, 1, 20)
        try:
            results, note = await self.provider.search(query, max_results, region or "")
        except Exception as exc:
            return ToolResult.fail(f"search failed: {exc}")
        if not results:
            return ToolResult(output=f"({note})\nNo results." if note else "No results.")
        lines = [r.render(i) for i, r in enumerate(results, 1)]
        if note:
            lines.insert(0, f"({note})")
        return ToolResult(output="\n".join(lines))


class WebFetch(BaseTool):
    name: str = "web_fetch"
    description: str = (
        "Fetch a public web page or API (HTTP GET only) and return its readable content as "
        "markdown/text (HTML is converted, JSON is pretty-printed). Use for reading articles, docs, "
        "prices, schedules."
    )
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "max_chars": {"type": "integer", "description": "Truncate output (default 8000)."},
        },
        "required": ["url"],
    }
    risk: RiskLevel = RiskLevel.MODERATE
    egress: bool = True
    timeout: float = 30.0

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        url = str(args.get("url", ""))
        return CallAssessment(
            risk=RiskLevel.MODERATE,
            egress=True,
            egress_target=host_of(url),
            summary=f"web_fetch: {_redact_url_creds(url)[:160]}",
        )

    async def execute(self, url: str = "", max_chars: int = 8_000, **_: Any) -> ToolResult:
        url = url.strip()
        if not url:
            return ToolResult.fail("empty url")
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        if _has_url_credentials(url):
            return ToolResult.fail("refusing URL with embedded credentials")
        if not host_of(url):
            return ToolResult.fail("invalid url")
        max_chars = int_arg(max_chars, 8_000, 500, 60_000)
        try:
            resp = await fetch_public(
                url,
                timeout=self.timeout,
                headers={"User-Agent": USER_AGENT, "Accept-Language": "en,zh;q=0.8"},
            )
        except PermissionError as exc:
            return ToolResult.fail(str(exc))
        except httpx.HTTPError as exc:
            return ToolResult.fail(f"request failed: {exc}")
        ctype = resp.headers.get("content-type", "")
        text = await asyncio.to_thread(_to_text, resp, ctype)
        if resp.status_code >= 400:
            return ToolResult(output=text[:max_chars], error=f"HTTP {resp.status_code}")
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n... [truncated, {len(text)} chars total]"
        return ToolResult(output=f"URL: {resp.url}\nContent-Type: {ctype}\n\n{text}")


def _to_text(resp: httpx.Response, ctype: str) -> str:
    if "json" in ctype:
        try:
            return json.dumps(resp.json(), ensure_ascii=False, indent=2)
        except ValueError:
            return resp.text
    if "html" in ctype or resp.text.lstrip()[:15].lower().startswith(("<!doctype html", "<html")):
        return html_to_markdown(resp.text)
    return resp.text


def html_to_markdown(html: str) -> str:
    from bs4 import BeautifulSoup
    from html2text import HTML2Text

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer", "header"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else ""
    main = soup.find("main") or soup.find("article") or soup.body or soup
    h = HTML2Text()
    h.ignore_images = True
    h.ignore_emphasis = False
    h.body_width = 0
    h.skip_internal_links = True
    text = h.handle(str(main))
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    body = "\n".join(out).strip()
    return f"# {title}\n\n{body}" if title else body


__all__ = [
    "MAX_BODY_BYTES",
    "MAX_REDIRECTS",
    "USER_AGENT",
    "WebFetch",
    "WebSearch",
    "_is_private_host",
    "_to_text",
    "fetch_public",
    "host_of",
    "html_to_markdown",
    "read_capped",
]
