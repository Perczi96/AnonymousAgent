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
    # OpenAI-compatible function names are restricted and commonly capped at 64 chars.
    base = f"mcp__{_server_slug(server)}__{_safe_name(tool_name)}"
    if len(base) <= 64:
        return base
    suffix = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(tool_name or "tool")).strip("_-")[-18:] or "tool"
    prefix = f"mcp__{_server_slug(server)}__"[:40]
    return f"{prefix}{suffix}"[:64]


def _normalize_schema(schema: Any) -> dict[str, Any]:
    """Normalize MCP JSON schema to a provider-friendly object schema recursively."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    out = dict(schema)
    typ = out.get("type")
    if not typ:
        typ = "object" if isinstance(out.get("properties"), dict) else "object"
        out["type"] = typ
    if typ == "object" or isinstance(out.get("properties"), dict):
        props = out.get("properties")
        if not isinstance(props, dict): props = {}
        out["properties"] = {str(k): _normalize_schema(v) for k,v in props.items() if isinstance(k,str) and isinstance(v,dict)}
        req = out.get("required")
        if isinstance(req,list): out["required"] = [str(x) for x in req if str(x) in out["properties"]]
        else: out.pop("required",None)
    if typ == "array":
        out["items"] = _normalize_schema(out.get("items") or {})
    if isinstance(out.get("additionalProperties"),dict):
        out["additionalProperties"] = _normalize_schema(out["additionalProperties"])
    return out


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
        import inspect
        from mcp.client import streamable_http as streamable_module
        transport_fn=getattr(streamable_module,"streamable_http_client",None)
        if transport_fn is None:
            transport_fn=getattr(streamable_module,"streamablehttp_client",None)
        if transport_fn is None:
            raise RuntimeError("Ten pakiet MCP nie udostępnia klienta transportu Streamable HTTP.")
        url = str(server.get("url") or "").strip()
        if not url:
            raise RuntimeError("Brak URL dla serwera MCP (HTTP).")
        headers = server.get("headers") or {}
        if not isinstance(headers, dict):headers={}
        headers = {str(k): str(v) for k, v in headers.items()}
        params=inspect.signature(transport_fn).parameters
        if "headers" in params:
            # Older SDK transport exposes headers directly.
            async with transport_fn(url,headers=headers) as streams:
                read,write=streams[0],streams[1]
                async with ClientSession(read,write) as session:
                    await asyncio.wait_for(session.initialize(),timeout=timeout)
                    yield session
        elif "http_client" in params:
            # Current SDK (mcp 2.x) uses its httpx2 compatibility layer; use its
            # official factory so transport and client types remain compatible.
            client_factory=getattr(streamable_module,"create_mcp_http_client",None)
            if client_factory:
                http_client=client_factory(headers=headers or None)
            else:
                compat_httpx=getattr(streamable_module,"httpx2",None)
                client_cls=getattr(compat_httpx,"AsyncClient",None)
                if client_cls is None:
                    raise RuntimeError("Brak zgodnego klienta HTTP w pakiecie MCP.")
                http_client=client_cls(headers=headers or None)
            async with http_client:
                async with transport_fn(url,http_client=http_client) as streams:
                    read,write=streams[0],streams[1]
                    async with ClientSession(read,write) as session:
                        await asyncio.wait_for(session.initialize(),timeout=timeout)
                        yield session
        else:
            raise RuntimeError("Nieznana sygnatura klienta Streamable HTTP MCP; aktualizuj pakiet mcp.")
        return

    raise RuntimeError(f"Nieznany typ transportu MCP: {transport}")


async def list_server_tools(server: dict[str, Any]) -> list[dict[str, Any]]:
    async with _connect_server(server) as session:
        res = await session.list_tools()
        tools = getattr(res, "tools", None) or []
        out = []
        for t in tools:
            schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
            if schema is None and hasattr(t, "model_dump"):
                try: schema = t.model_dump().get("input_schema") or t.model_dump().get("inputSchema")
                except Exception: schema = None
            out.append({
                "name": getattr(t, "name", ""),
                "description": getattr(t, "description", "") or "",
                "inputSchema": _normalize_schema(schema),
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
        schema = _normalize_schema(tool_def.get("inputSchema") or tool_def.get("input_schema"))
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
            return ToolResult.fail(f"Błąd MCP ({self._server.get('name','?')} / {self._original_name}): {_friendly_mcp_error(e,self._server)}")


def _friendly_mcp_error(error: Exception | str, server: dict[str, Any] | None = None) -> str:
    message=str(error or "").strip()
    lower=message.lower()
    if "streamablehttp_client" in message or "streamable_http_client" in message or "cannot import name" in lower:
        message="Nie można załadować transportu Streamable HTTP MCP. Zainstalowany pakiet MCP ma niezgodne API; Nemo używa teraz kompatybilnego importu."
    elif "401" in message or "403" in message or "unauthorized" in lower or "forbidden" in lower:
        message="Serwer MCP odrzucił autoryzację (401/403). Sprawdź nagłówki Authorization/token w konfiguracji serwera."
    elif any(x in lower for x in ("connection refused","connecterror","connection error","name or service not known","nodename nor servname","network is unreachable")):
        message="Nie udało się połączyć z serwerem MCP. Sprawdź URL, port, sieć i czy serwer działa."
    elif "ssl" in lower or "certificate" in lower or "tls" in lower:
        message="Błąd certyfikatu TLS serwera MCP. Sprawdź certyfikat i konfigurację HTTPS."
    elif "timeout" in lower:
        message="Serwer MCP przekroczył limit czasu. Sprawdź jego dostępność i ustawienie timeout."
    if isinstance(server,dict):
        headers=server.get("headers") or {}
        if isinstance(headers,dict):
            for key,value in headers.items():
                if value and any(term in str(key).lower() for term in ("auth","token","key","secret")):
                    message=message.replace(str(value),"[REDACTED]")
    message=re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", message)
    message=re.sub(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@", r"\1[credentials]@", message)
    return message[:300]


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
            statuses.append({"name": name, "enabled": True, "ok": False, "tools": 0, "error": _friendly_mcp_error(e,server)})
    return tools, statuses
