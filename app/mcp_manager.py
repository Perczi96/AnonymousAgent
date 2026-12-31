from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import hashlib
import time
from contextlib import asynccontextmanager
from typing import Any

from app.core.schema import RiskLevel, ToolResult
from app.core.tools.base import BaseTool, CallAssessment


def _safe_name(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_]+", "_", (text or "").strip()).strip("_").lower()
    return s[:60] or "mcp"


def _server_slug(server: dict[str, Any]) -> str:
    return _safe_name(server.get("name") or server.get("id") or "server")


# In-memory runtime state: deliberately separate from settings/persistence.
_MCP_RUNTIME: dict[str, dict[str, Any]] = {}
_MCP_TOOL_CACHE: dict[str, list[str]] = {}


def _runtime_key(server: dict[str, Any]) -> str:
    safe = {k: server.get(k) for k in ('name', 'transport', 'url', 'command', 'args', 'headers', 'env', 'enabled')}
    raw = json.dumps(safe, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha1(raw.encode('utf-8', 'ignore')).hexdigest()


def record_runtime_status(server: dict[str, Any], ok: bool, tools: int | None = None, error: str | None = None, tool_names: list[str] | None = None, tested: bool = True) -> dict[str, Any]:
    key = _runtime_key(server)
    entry = {'name': str(server.get('name') or 'MCP'), 'enabled': server.get('enabled', True) is not False, 'ok': bool(ok), 'tools': int(tools or 0) if ok else 0, 'error': (str(error)[:300] if error else None), 'timestamp': time.time(), 'tested': bool(tested), 'mode': 'tested'}
    if tool_names is not None: _MCP_TOOL_CACHE[key] = [str(n) for n in tool_names[:200]]
    if key in _MCP_TOOL_CACHE and ok: entry['tools'] = len(_MCP_TOOL_CACHE[key])
    _MCP_RUNTIME[key] = entry
    return dict(entry)


def get_runtime_status(servers: list[dict[str, Any]], mode: str = 'lazy') -> list[dict[str, Any]]:
    lazy = str(mode or 'lazy').lower() in ('lazy', 'on_demand', 'economy')
    out = []
    for server in servers or []:
        if not isinstance(server, dict): continue
        if server.get('enabled', True) is False:
            out.append({'name': server.get('name', 'MCP'), 'enabled': False, 'ok': True, 'tools': 0, 'mode': 'disabled'}); continue
        cached = _MCP_RUNTIME.get(_runtime_key(server))
        if cached: out.append(dict(cached)); continue
        out.append({'name': server.get('name', 'MCP'), 'enabled': True, 'ok': None, 'tools': None, 'mode': 'on_demand' if lazy else 'unknown', 'error': None, 'tested': False})
    return out


def mcp_manifest(servers: list[dict[str, Any]], mode: str = 'lazy') -> str:
    enabled = [s for s in (servers or []) if isinstance(s, dict) and s.get('enabled', True)]
    if not enabled: return ''
    bits = []
    for s in enabled:
        name = str(s.get('name') or 'MCP').strip()
        names = _MCP_TOOL_CACHE.get(_runtime_key(s), [])
        if 'github' in name.lower(): categories = 'repozytoria, commity, branche, pliki, issues, PR, releases'
        elif names:
            cats = list(dict.fromkeys(n.split('_')[0] for n in names))[:5]
            categories = ', '.join(cats) or 'narzędzia serwera'
        else: categories = 'integracja; odkryj narzędzia przez mcp_list_tools'
        count = f'{len(names)} narzędzi' if names else 'na żądanie'
        bits.append(f'{name} ({count}: {categories})')
    return 'MCP dostępne: ' + '; '.join(bits) + '. Jeśli zadanie dotyczy podpiętej usługi, najpierw użyj mcp_list_tools → mcp_call, nie web_search/web_fetch.'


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


def compact_schema(schema: Any, depth: int=0) -> dict[str, Any]:
    """Keep parameter semantics, drop verbose JSON-Schema metadata/descriptions."""
    if not isinstance(schema,dict):return {"type":"object","properties":{}}
    keep={k:schema[k] for k in ("type","required","enum","const","properties","items","additionalProperties","oneOf","anyOf","allOf","minimum","maximum","exclusiveMinimum","exclusiveMaximum","multipleOf","minLength","maxLength","minItems","maxItems","uniqueItems","minProperties","maxProperties","pattern","format","default","nullable","$ref","$defs","definitions","not","propertyNames","readOnly","writeOnly","deprecated") if k in schema}
    if depth>8:return {"type":keep.get("type","object")}
    if isinstance(keep.get("properties"),dict):keep["properties"]={str(k):compact_schema(v,depth+1) for k,v in keep["properties"].items() if isinstance(v,dict)}
    if isinstance(keep.get("items"),dict):keep["items"]=compact_schema(keep["items"],depth+1)
    if isinstance(keep.get("additionalProperties"),dict):keep["additionalProperties"]=compact_schema(keep["additionalProperties"],depth+1)
    for key in ("oneOf","anyOf","allOf"):
        if isinstance(keep.get(key),list):keep[key]=[compact_schema(x,depth+1) for x in keep[key] if isinstance(x,dict)]
    return keep



@asynccontextmanager
async def _connect_server(server: dict[str, Any]):
    """Yield an initialized MCP ClientSession. Caller must use within async with."""
    try:
        from mcp import ClientSession
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Brak zainstalowanego pakietu 'mcp'. Doinstaluj zależności poleceniem: "
            "pip install -r requirements.txt (lub: pip install 'mcp>=1.2')."
        ) from exc

    transport = str(server.get("transport") or "stdio").strip().lower()
    timeout = float(server.get("timeout") or 30)
    timeout = max(5, min(timeout, 180))

    if transport == "stdio":
        try:
            from mcp.client.stdio import StdioServerParameters, stdio_client
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Brak modułu transportu stdio w pakiecie 'mcp'. Doinstaluj pakiet poleceniem: "
                "pip install 'mcp>=1.2'."
            ) from exc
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
        try:
            from mcp.client.sse import sse_client
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Brak modułu transportu SSE w pakiecie 'mcp'. Doinstaluj pakiet poleceniem: "
                "pip install 'mcp>=1.2'."
            ) from exc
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
        try:
            from mcp.client import streamable_http as streamable_module
        except ModuleNotFoundError as exc:
            raise RuntimeError(
                "Brak modułu transportu Streamable HTTP w pakiecie 'mcp'. Doinstaluj pakiet poleceniem: "
                "pip install 'mcp>=1.2'."
            ) from exc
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
    try:
        async with _connect_server(server) as session:
            res = await session.list_tools()
            tools = getattr(res, "tools", None) or []
            out = []
            for t in tools:
                schema = getattr(t, "input_schema", None) or getattr(t, "inputSchema", None)
                if schema is None and hasattr(t, "model_dump"):
                    try: schema = t.model_dump().get("input_schema") or t.model_dump().get("inputSchema")
                    except Exception: schema = None
                out.append({"name": getattr(t, "name", ""), "description": getattr(t, "description", "") or "", "inputSchema": _normalize_schema(schema)})
        record_runtime_status(server, True, len(out), tool_names=[t.get("name", "") for t in out])
        return out
    except Exception as e:
        record_runtime_status(server, False, error=_friendly_mcp_error(e, server))
        raise


async def call_server_tool(server: dict[str, Any], tool_name: str, arguments: dict[str, Any]) -> Any:
    async with _connect_server(server) as session:
        return await session.call_tool(tool_name, arguments or {})


def _result_to_toolresult(result: Any, *, server_name: str = "MCP", tool_name: str = "tool") -> ToolResult:
    # MCP CallToolResult typically has .content (list of TextContent/ImageContent/...) and .isError
    from app.provenance import (
        format_mcp_text_payload,
        sanitize_provenance_meta,
        sanitize_provenance_payload,
        wrap_mcp_structured,
        wrap_untrusted_content,
    )
    from app.redaction import redact_text

    def _clean_text(val: Any) -> str:
        return redact_text(str(val or ""), mask="[REDACTED]")

    def _to_block_dict(item: Any) -> dict[str, Any] | Any:
        if hasattr(item, "model_dump"):
            try:
                return item.model_dump()
            except Exception:
                pass
        return item

    def _redact_and_sanitize_block(block: Any) -> Any:
        if isinstance(block, dict):
            btype = str(block.get("type") or "").lower()
            out: dict[str, Any] = {}
            for k, v in block.items():
                if btype == "image" and k in {"data", "mimeType", "mime_type", "type"}:
                    out[k] = v
                elif isinstance(v, str):
                    out[k] = sanitize_provenance_payload(_clean_text(v))
                else:
                    out[k] = _redact_and_sanitize_block(v)
            return out
        if isinstance(block, list):
            return [_redact_and_sanitize_block(x) for x in block]
        if isinstance(block, str):
            return sanitize_provenance_payload(_clean_text(block))
        return block

    try:
        is_error = bool(getattr(result, "isError", False))
        content = getattr(result, "content", None)
        origin = f"{sanitize_provenance_meta(server_name, 60)}/{sanitize_provenance_meta(tool_name, 60)}"
        rendered = ""
        error_meta = {"is_error": "true"} if is_error else None

        if isinstance(content, list):
            has_non_text = any(
                (getattr(c, "type", None) or (c.get("type") if isinstance(c, dict) else None)) != "text"
                and not (isinstance(c, dict) and "text" in c and c.get("type") in (None, "text"))
                for c in content
            )
            if has_non_text:
                # Preserve structured block order and binary/image metadata intact.
                blocks = [_redact_and_sanitize_block(_to_block_dict(c)) for c in content]
                envelope = wrap_mcp_structured(
                    blocks,
                    server_name=server_name,
                    tool_name=tool_name,
                    is_error=is_error,
                    sanitize=False,
                )
                rendered = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
            else:
                parts: list[str] = []
                for c in content:
                    ctype = getattr(c, "type", None) or (c.get("type") if isinstance(c, dict) else None)
                    if ctype == "text":
                        parts.append(_clean_text(getattr(c, "text", "") if not isinstance(c, dict) else c.get("text", "")))
                    elif isinstance(c, dict) and "text" in c:
                        parts.append(_clean_text(c.get("text", "")))
                raw_text = "\n".join([p for p in parts if p]).strip()
                if raw_text:
                    rendered = format_mcp_text_payload(raw_text, server_name=server_name, tool_name=tool_name, is_error=is_error)
        elif isinstance(content, dict):
            envelope = wrap_mcp_structured(
                _redact_and_sanitize_block(content),
                server_name=server_name,
                tool_name=tool_name,
                is_error=is_error,
                sanitize=False,
            )
            rendered = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        elif content is not None:
            raw_text = _clean_text(content).strip()
            if raw_text:
                rendered = format_mcp_text_payload(raw_text, server_name=server_name, tool_name=tool_name, is_error=is_error)

        if not rendered:
            try:
                dumped = result.model_dump() if hasattr(result, "model_dump") else result
                if isinstance(dumped, (dict, list)):
                    envelope = wrap_mcp_structured(
                        _redact_and_sanitize_block(dumped),
                        server_name=server_name,
                        tool_name=tool_name,
                        is_error=is_error,
                        sanitize=False,
                    )
                    rendered = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
                else:
                    rendered = wrap_untrusted_content(_clean_text(dumped), source="mcp", origin=origin, extra_meta=error_meta)
            except Exception:
                rendered = wrap_untrusted_content(_clean_text(result), source="mcp", origin=origin, extra_meta=error_meta)

        clipped = rendered[:12000]
        if is_error:
            return ToolResult.fail(clipped)
        return ToolResult(output=clipped)
    except Exception as e:
        return ToolResult.fail(f"Błąd odczytu wyniku MCP: {e}")


class MCPToolWrapper(BaseTool):
    risk: RiskLevel = RiskLevel.MODERATE
    egress: bool = True

    def __init__(self, server: dict[str, Any], tool_def: dict[str, Any], **kw: Any):
        server_name = str(server.get("name") or "MCP")
        original_name = str(tool_def.get("name") or "tool")
        name = _tool_name(server, original_name)
        desc = str(tool_def.get("description") or "").strip()
        description = f"[MCP:{server_name}] {desc or original_name}".strip()
        schema = compact_schema(_normalize_schema(tool_def.get("inputSchema") or tool_def.get("input_schema")))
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
        # Core tool schema includes `step` for UI; don't forward to MCP server.
        kwargs = dict(kwargs)
        kwargs.pop("step", None)
        try:
            res = await asyncio.wait_for(call_server_tool(self._server, self._original_name, kwargs), timeout=self._timeout)
            return _result_to_toolresult(
                res,
                server_name=str(self._server.get("name") or "MCP"),
                tool_name=self._original_name,
            )
        except asyncio.TimeoutError:
            return ToolResult.fail(f"Timeout MCP: {self._server.get('name','?')} / {self._original_name}")
        except Exception as e:
            return ToolResult.fail(f"Błąd MCP ({self._server.get('name','?')} / {self._original_name}): {_friendly_mcp_error(e,self._server)}")


def _exception_leaf_messages(error: BaseException, limit: int = 4) -> list[str]:
    """Recursively unwrap ExceptionGroup/TaskGroup and return useful leaf errors."""
    group_type = getattr(__builtins__, "BaseExceptionGroup", None)
    if group_type is None and isinstance(__builtins__, dict):
        group_type = __builtins__.get("BaseExceptionGroup")
    if group_type is not None and isinstance(error, group_type):
        messages: list[str] = []
        for child in error.exceptions:
            messages.extend(_exception_leaf_messages(child, limit=max(1, limit-len(messages))))
            if len(messages) >= limit:
                break
        return messages or [type(error).__name__]
    message = str(error or "").strip()
    code = getattr(error, "code", None)
    detail = f"{type(error).__name__}: {message}" if message else type(error).__name__
    if code is not None: detail += f" (code {code})"
    return [detail]


def _friendly_mcp_error(error: BaseException | str, server: dict[str, Any] | None = None) -> str:
    if isinstance(error, BaseException):
        leaves = _exception_leaf_messages(error)
        message = "; ".join(dict.fromkeys(leaves))
    else:
        message = str(error or "").strip()
    lower=message.lower()
    if "streamablehttp_client" in message or "streamable_http_client" in message or "cannot import name" in lower:
        message="Nie można załadować transportu Streamable HTTP MCP. Zainstalowany pakiet MCP ma niezgodne API."
    elif "401" in message or "403" in message or "unauthorized" in lower or "forbidden" in lower:
        message="Serwer MCP odrzucił autoryzację (401/403). Sprawdź token dostępu i uprawnienia integracji."
    elif "server returned an error response" in lower or "mcp -32603" in lower:
        message="Serwer MCP zwrócił błąd odpowiedzi (MCP -32603). Sprawdź token/zakresy uprawnień oraz zgodność endpointu i protokołu."
    elif any(x in lower for x in ("connection refused","connecterror","connection error","name or service not known","nodename nor servname","network is unreachable","temporary failure in name resolution","getaddrinfo failed")):
        message="Nie udało się połączyć z serwerem MCP (DNS/sieć/odmowa połączenia). Sprawdź URL, port i dostępność serwera."
    elif "ssl" in lower or "certificate" in lower or "tls" in lower:
        message="Błąd certyfikatu TLS serwera MCP. Sprawdź certyfikat i konfigurację HTTPS."
    elif "timeout" in lower or "timed out" in lower:
        message="Serwer MCP przekroczył limit czasu. Sprawdź jego dostępność i ustawienie timeout."
    if isinstance(server,dict):
        for source in (server.get("headers") or {}, server.get("env") or {}):
            if isinstance(source,dict):
                for key,value in source.items():
                    if value and any(term in str(key).lower() for term in ("auth","token","key","secret","password","credential")):
                        message=message.replace(str(value),"[REDACTED]")
    message=re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", message)
    message=re.sub(r"(?i)(https?://)[^/@\s]+:[^/@\s]+@", r"\1[credentials]@", message)
    return message[:300]


class MCPListTools(BaseTool):
    servers: list[dict]=[]
    name: str="mcp_list_tools"
    description: str="Na żądanie: lista nazw MCP; podaj server i tool, aby otrzymać schemat wybranego narzędzia. Następnie użyj mcp_call."
    def __init__(self, servers, **kw):
        active=[dict(x) for x in servers if isinstance(x,dict) and x.get('enabled',True)]
        super().__init__(**kw)
        self.servers=active
    parameters: dict={"type":"object","properties":{"server":{"type":"string","description":"Nazwa serwera (opcjonalnie)"},"tool":{"type":"string","description":"Nazwa konkretnego narzędzia; puste = tylko lista"}},"required":[]}
    risk: RiskLevel=RiskLevel.MODERATE
    egress: bool=True
    async def execute(self,server="",tool="",**_):
        rows=[]
        for s in self.servers:
            if server and str(s.get("name"))!=server:continue
            try:
                defs=await list_server_tools(s)
                if tool:
                    selected=next((x for x in defs if x.get("name")==tool),None)
                    rows.append({"server":s.get("name"),"tool":tool,"definition":{"name":selected.get("name"),"description":str(selected.get("description") or "")[:180],"inputSchema":compact_schema(selected.get("inputSchema") or {})} if selected else None,"error":None if selected else "Tool not found"})
                else:rows.append({"server":s.get("name"),"tools":[{"name":t.get("name"),"description":str(t.get("description") or "")[:120]} for t in defs]})
            except Exception as e:rows.append({"server":s.get("name"),"error":_friendly_mcp_error(e,s)})
        return ToolResult(output=json.dumps(rows,ensure_ascii=False,separators=(",",":")))

class MCPCallTool(BaseTool):
    servers: list[dict]=[]
    name: str="mcp_call"
    description: str="Wywołuj narzędzia aktywnych serwerów MCP wskazując server, tool i arguments; przed wywołaniem pobierz schemat przez mcp_list_tools."
    parameters: dict={"type":"object","properties":{"server":{"type":"string"},"tool":{"type":"string"},"arguments":{"type":"object","additionalProperties":True}},"required":["server","tool"]}
    risk: RiskLevel=RiskLevel.MODERATE
    egress: bool=True
    reads_private_data: bool=True
    def __init__(self,servers,**kw):super().__init__(**kw);self.servers=[dict(x) for x in servers if isinstance(x,dict) and x.get("enabled",True)]
    async def execute(self,server,tool,arguments=None,**_):
        selected=next((s for s in self.servers if str(s.get("name"))==str(server)),None)
        if not selected:return ToolResult.fail("Nieznany lub wyłączony serwer MCP.")
        try:
            result=await call_server_tool(selected,str(tool),arguments or {})
            record_runtime_status(selected,True,tool_names=_MCP_TOOL_CACHE.get(_runtime_key(selected),[]))
            return _result_to_toolresult(result, server_name=str(selected.get("name") or server), tool_name=str(tool))
        except Exception as e:
            record_runtime_status(selected,False,error=_friendly_mcp_error(e,selected))
            return ToolResult.fail(_friendly_mcp_error(e,selected))



async def build_mcp_tools(servers: list[dict[str, Any]], mode: str="always") -> tuple[list[BaseTool], list[dict[str, Any]]]:
    tools: list[BaseTool] = []
    statuses: list[dict[str, Any]] = []
    active=[s for s in (servers or []) if isinstance(s,dict) and s.get("enabled",True)]
    if str(mode or "lazy").lower() in ("lazy","on_demand","economy"):
        if active:
            tools.extend([MCPListTools(active),MCPCallTool(active)])
        statuses=[{"name":s.get("name","MCP"),"enabled":True,"ok":None,"tools":None,"mode":"on_demand"} for s in active]
        statuses.extend([{"name":s.get("name","MCP"),"enabled":False,"ok":True,"tools":0} for s in (servers or []) if isinstance(s,dict) and not s.get("enabled",True)])
        return tools,statuses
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
