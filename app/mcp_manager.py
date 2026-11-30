from __future__ import annotations

import asyncio
import os
import re
import shlex
from contextlib import asynccontextmanager
from typing import Any

from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool, CallAssessment


def _safe_name(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", (text or "").strip()).strip("_").lower()
    return s[:60] or "mcp"


def _server_slug(server: dict[str, Any]) -> str:
    return _safe_name(server.get("name") or server.get("id") or "server")


def _tool_name(server: dict[str, Any], tool_name: str) -> str:
    # Keep name short and model-friendly; MCP tools can have long names.
    base = f"mcp__{_server_slug(server)}__{_safe_name(tool_name)}"
    return base[:120]


@asynccontextmanager
async def _connect_server(server: dict[str, Any]):
    """Yield an initialized MCP ClientSession. Caller must use within async with."""
    from mcp import ClientSession

    transport = str(server.get("transport") or "stdio").strip().lower()
    timeout = float(server.get("timeout") or 30)
    timeout = max(5, min(timeout, 180))

    if transport == "stdio":
        from mcp.client.stdio import StdioServerParameters, stdio_client
        command = str(server.get("command") or "").strip()
        if not command:
            raise RuntimeError("Brak komendy dla serwera MCP (stdio).")
        args = server.get("args") or []
        if isinstance(args, str):
            try:
                args = shlex.split(args, posix=os.name != "nt")
            except Exception:
                args = [args]
        if not isinstance(args, list):
            args = []
        env = server.get("env") or {}
        if not isinstance(env, dict):
            env = {}
        merged_env = os.environ.copy()
        for k, v in env.items():
            if k is None:
                continue
            merged_env[str(k)] = str(v)
        params = StdioServerParameters(command=command, args=[str(a) for a in args], env=merged_env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                yield session
        return

    if transport == "sse":
        from mcp.client.sse import sse_client
        url = str(server.get("url") or "").strip()
        if not url:
            raise RuntimeError("Brak URL dla serwera MCP (SSE).")
        headers = server.get("headers") or {}
        if not isinstance(headers, dict):
            headers = {}
        headers = {str(k): str(v) for k, v in headers.items()}
        async with sse_client(url, headers=headers) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                yield session
        return

    if transport in ("streamable_http", "http", "streamable-http"):
        from mcp.client.streamable_http import streamablehttp_client
        url = str(server.get("url") or "").strip()
        if not url:
            raise RuntimeError("Brak URL dla serwera MCP (HTTP).")
        headers = server.get("headers") or {}
        if not isinstance(headers, dict):
            headers = {}
        headers = {str(k): str(v) for k, v in headers.items()}
        async with streamablehttp_client(url, headers=headers) as streams:
            # streamable_http_client may return (read, write) or (read, write, get_session_id)
            read, write = streams[0], streams[1]
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=timeout)
                yield session
        return

    raise RuntimeError(f"Nieznany typ transportu MCP: {transport}")


async def list_server_tools(server: dict[str, Any]) -> list[dict[str, Any]]:
    async with _connect_server(server) as session:
        res = await session.list_tools()
        tools = getattr(res, "tools", None) or []
        out = []
        for t in tools:
            out.append({
                "name": getattr(t, "name", ""),
                "description": getattr(t, "description", "") or "",
                "inputSchema": getattr(t, "inputSchema", None) or {"type": "object", "properties": {}},
            })
        return out


async def call_server_tool(server: dict[str, Any], tool_name: str, arguments: dict[str, Any]) -> Any:
    async with _connect_server(server) as session:
        return await session.call_tool(tool_name, arguments or {})


def _result_to_toolresult(result: Any) -> ToolResult:
    # MCP CallToolResult typically has .content (list of TextContent/ImageContent/...) and .isError
    try:
        is_error = bool(getattr(result, "isError", False))
        content = getattr(result, "content", None)
        parts: list[str] = []
        if isinstance(content, list):
            for c in content:
                ctype = getattr(c, "type", None) or (c.get("type") if isinstance(c, dict) else None)
                if ctype == "text":
                    parts.append(str(getattr(c, "text", "") if not isinstance(c, dict) else c.get("text", "")))
                elif isinstance(c, dict) and "text" in c:
                    parts.append(str(c.get("text", "")))
                else:
                    try:
                        parts.append(str(c.model_dump() if hasattr(c, "model_dump") else c))
                    except Exception:
                        parts.append(str(c))
        elif content is not None:
            parts.append(str(content))
        text = "\n".join([p for p in parts if p]).strip()
        if not text:
            try:
                text = str(result.model_dump() if hasattr(result, "model_dump") else result)
            except Exception:
                text = str(result)
        if is_error:
            return ToolResult.fail(text[:12000])
        return ToolResult(output=text[:12000])
    except Exception as e:
        return ToolResult.fail(f"Błąd odczytu wyniku MCP: {e}")


class MCPToolWrapper(BaseTool):
    risk: RiskLevel = RiskLevel.MODERATE

    def __init__(self, server: dict[str, Any], tool_def: dict[str, Any], **kw: Any):
        server_name = str(server.get("name") or "MCP")
        original_name = str(tool_def.get("name") or "tool")
        name = _tool_name(server, original_name)
        desc = str(tool_def.get("description") or "").strip()
        description = f"[MCP:{server_name}] {desc or original_name}".strip()
        schema = tool_def.get("inputSchema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        super().__init__(name=name, description=description[:500], parameters=schema, **kw)
        self._server = dict(server)
        self._original_name = original_name
        self._timeout = max(5, min(float(server.get("timeout") or 60), 180))

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        return CallAssessment(
            risk=RiskLevel.MODERATE,
            summary=f"MCP {self._server.get('name','?')}:{self._original_name}(...)",
        )

    async def execute(self, **kwargs: Any) -> ToolResult:
        # nanoMuse passes `step` for UI; don't forward to MCP server.
        kwargs = dict(kwargs)
        kwargs.pop("step", None)
        try:
            res = await asyncio.wait_for(call_server_tool(self._server, self._original_name, kwargs), timeout=self._timeout)
            return _result_to_toolresult(res)
        except asyncio.TimeoutError:
            return ToolResult.fail(f"Timeout MCP: {self._server.get('name','?')} / {self._original_name}")
        except Exception as e:
            return ToolResult.fail(f"Błąd MCP ({self._server.get('name','?')} / {self._original_name}): {e}")


async def build_mcp_tools(servers: list[dict[str, Any]]) -> tuple[list[BaseTool], list[dict[str, Any]]]:
    tools: list[BaseTool] = []
    statuses: list[dict[str, Any]] = []
    for server in servers or []:
        if not isinstance(server, dict):
            continue
        if not server.get("enabled", True):
            statuses.append({"name": server.get("name", ""), "enabled": False, "ok": True, "tools": 0})
            continue
        name = str(server.get("name") or "MCP")
        try:
            defs = await list_server_tools(server)
            for td in defs:
                try:
                    tools.append(MCPToolWrapper(server, td))
                except Exception:
                    pass
            statuses.append({"name": name, "enabled": True, "ok": True, "tools": len(defs)})
        except Exception as e:
            statuses.append({"name": name, "enabled": True, "ok": False, "tools": 0, "error": str(e)[:300]})
    return tools, statuses
