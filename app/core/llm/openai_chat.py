"""Direct httpx OpenAI Chat Completions–compatible client.

Supports streaming SSE, native tool calling, reasoning content/tags, HTTP error
mapping, optional proxies, and round-trip preservation of provider tool-call
metadata such as Google AI Studio's ``extra_content.google.thought_signature``.

See NOTICE for GNU GPL-3.0-or-later license and historical attribution.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import httpx

from app.core.config import LLMSettings
from app.core.llm.base import (
    BaseLLM,
    DeltaCallback,
    ThinkStreamFilter,
    ToolsUnsupported,
    says_no_tools,
    split_think,
)
from app.core.llm.vision import content_parts, has_images, model_takes_images, says_no_images, without_images
from app.core.schema import Function, LLMResponse, Message, ToolCall, new_id

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class EmptyCompletion(RuntimeError):
    """HTTP 200 response with no ``choices``."""

    code = "upstream_empty"


class PartialStreamError(RuntimeError):
    """Stream failed after visible text or live reasoning was already emitted."""


class ProviderHTTPError(RuntimeError):
    """Non-2xx HTTP response from an OpenAI-compatible provider."""

    def __init__(self, status_code: int, message: str, body: str = ""):
        self.status_code = int(status_code)
        self.body = body
        super().__init__(message)


def _normalize_model_id(base_url: str | None, model: str) -> str:
    value = str(model or "").strip()
    try:
        host = (urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except Exception:
        host = ""
    if host == "generativelanguage.googleapis.com" and value.startswith("models/"):
        return value[len("models/") :]
    return value


def _chat_completions_url(base_url: str | None) -> str:
    base = str(base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _extract_error_message(status_code: int, raw_text: str) -> str:
    detail = ""
    if raw_text:
        try:
            payload = json.loads(raw_text)
            if isinstance(payload, dict):
                err = payload.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("detail") or err.get("code") or "")
                elif isinstance(err, str):
                    detail = err
                elif payload.get("message"):
                    detail = str(payload.get("message"))
        except ValueError:
            detail = raw_text.strip()
    detail = " ".join(detail.split())[:500]
    if detail:
        return f"Error code: {status_code} - {detail}"
    return f"HTTP {status_code}"


def _merge_extra_content(target: dict[str, Any] | None, incoming: Any) -> dict[str, Any] | None:
    if not isinstance(incoming, dict) or not incoming:
        return target
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in incoming.items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        if isinstance(value, dict):
            existing = out.get(key) if isinstance(out.get(key), dict) else None
            merged = _merge_extra_content(existing, value)
            if merged:
                out[key] = merged
        else:
            out[key] = value
    return out or target


class _SSEEventStream:
    """Async iterator yielding parsed JSON event dicts from an SSE HTTP response."""

    def __init__(self, response: httpx.Response):
        self._response = response

    async def __aiter__(self) -> AsyncIterator[dict[str, Any]]:
        data_lines: list[str] = []
        try:
            async for raw_line in self._response.aiter_lines():
                line = raw_line.rstrip("\r")
                if not line:
                    if data_lines:
                        payload = "\n".join(data_lines).strip()
                        data_lines.clear()
                        if payload == "[DONE]":
                            return
                        if payload:
                            try:
                                parsed = json.loads(payload)
                            except json.JSONDecodeError:
                                continue
                            if isinstance(parsed, dict):
                                yield parsed
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if data_lines:
                payload = "\n".join(data_lines).strip()
                if payload and payload != "[DONE]":
                    try:
                        parsed = json.loads(payload)
                    except json.JSONDecodeError:
                        parsed = None
                    if isinstance(parsed, dict):
                        yield parsed
        finally:
            await self._response.aclose()


class _CompletionsShim:
    """Thin OpenAI-SDK-shaped shim over ``httpx.AsyncClient`` for stream instrumentation."""

    def __init__(self, owner: "OpenAIChatLLM"):
        self._owner = owner

    async def create(self, **kwargs: Any) -> Any:
        return await self._owner._http_create(**kwargs)


class _ChatShim:
    def __init__(self, owner: "OpenAIChatLLM"):
        self.completions = _CompletionsShim(owner)


class _ClientShim:
    def __init__(self, owner: "OpenAIChatLLM", http_client: httpx.AsyncClient):
        self._client = http_client
        self.chat = _ChatShim(owner)

    async def close(self) -> None:
        await self._client.aclose()


class OpenAIChatLLM(BaseLLM):
    name = "openai"
    supports_native_tools = True

    def __init__(
        self,
        settings: LLMSettings,
        session_header: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.settings = settings
        self.session_header = session_header
        client_kwargs: dict[str, Any] = {"timeout": settings.timeout}
        if settings.proxy:
            client_kwargs.update(proxy=settings.proxy, trust_env=False)
        if transport is not None:
            client_kwargs["transport"] = transport
        self._http = httpx.AsyncClient(**client_kwargs)
        self.client = _ClientShim(self, self._http)
        if settings.vision == "auto":
            self.vision_available = model_takes_images(settings.model)

    def _build_headers(self, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.settings.api_key:
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        for k, v in (self.settings.extra_headers or {}).items():
            headers[str(k)] = str(v)
        for k, v in (extra_headers or {}).items():
            headers[str(k)] = str(v)
        return headers

    def _build_payload(self, params: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        extra_body = params.get("extra_body")
        for key, value in params.items():
            if key in ("extra_body", "extra_headers"):
                continue
            payload[key] = value
        if isinstance(extra_body, dict):
            for key, value in extra_body.items():
                payload[key] = value
        return payload

    async def _http_create(self, **params: Any) -> Any:
        url = _chat_completions_url(self.settings.base_url)
        headers = self._build_headers(params.get("extra_headers"))
        payload = self._build_payload(params)
        is_stream = bool(payload.get("stream"))

        if is_stream:
            req = self._http.build_request("POST", url, headers=headers, json=payload)
            response = await self._http.send(req, stream=True)
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", errors="replace")
                await response.aclose()
                raise ProviderHTTPError(
                    response.status_code,
                    _extract_error_message(response.status_code, body),
                    body=body,
                )
            return _SSEEventStream(response)

        response = await self._http.post(url, headers=headers, json=payload)
        if response.status_code >= 400:
            body = response.text
            raise ProviderHTTPError(
                response.status_code,
                _extract_error_message(response.status_code, body),
                body=body,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderHTTPError(
                response.status_code,
                f"Invalid JSON response from provider (HTTP {response.status_code})",
                body=response.text[:500],
            ) from exc

    async def ask(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        pictures = has_images(messages)
        with_images = (
            pictures and self.settings.vision != "off" and self.vision_available is not False
        )
        model_id = _normalize_model_id(self.settings.base_url, self.settings.model)
        params: dict[str, Any] = {
            "model": model_id,
            "messages": self._wire_messages(messages, with_images),
            "temperature": self.settings.temperature,
            "max_tokens": max_tokens or self.settings.max_tokens,
        }
        if tools:
            params["tools"] = tools
            params["tool_choice"] = tool_choice
        if self.settings.extra_body:
            params["extra_body"] = dict(self.settings.extra_body)
        logger.debug(
            "chat request: %d messages, %d with images",
            len(params["messages"]),
            sum(1 for m in params["messages"] if isinstance(m.get("content"), list)),
        )
        try:
            resp = await self._send(params, on_delta, on_reasoning_delta)
        except ProviderHTTPError as e:
            if e.status_code == 400 and tools and says_no_tools(str(e)):
                raise ToolsUnsupported(str(e)) from e
            if e.status_code == 400 and with_images and self.settings.vision == "auto" and says_no_images(str(e)):
                logger.warning(
                    "the endpoint rejected a message with images (%s); sending text only from now on",
                    str(e).splitlines()[0][:200],
                )
                self.vision_available = False
                params["messages"] = self._wire_messages(messages, False)
                return await self._send(params, on_delta, on_reasoning_delta)
            raise
        if with_images and self.vision_available is None:
            self.vision_available = True
        return resp

    def _wire_messages(self, messages: list[Message], with_images: bool) -> list[dict[str, Any]]:
        wire = messages if with_images or not has_images(messages) else without_images(messages)
        out: list[dict[str, Any]] = []
        for m in wire:
            if isinstance(m, dict):
                out.append(dict(m))
                continue
            d = m.to_openai(include_reasoning=self.settings.pass_reasoning)
            if with_images and m.images:
                d["content"] = content_parts(m)
            out.append(d)
        return out

    @staticmethod
    def _is_retryable(exc: Exception) -> bool:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout, EmptyCompletion)):
            return True
        if isinstance(exc, ProviderHTTPError):
            return exc.status_code in _RETRYABLE_STATUS_CODES
        return False

    async def _send(
        self,
        params: dict[str, Any],
        on_delta: DeltaCallback | None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        attempts = max(1, int(self.settings.max_retries) + 1)
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                if attempt > 1:
                    logger.warning("LLM retry %d/%d", attempt - 1, self.settings.max_retries)
                if self.settings.stream:
                    return await self._ask_stream(params, on_delta, on_reasoning_delta)
                return await self._ask_once(params)
            except PartialStreamError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt >= attempts or not self._is_retryable(exc):
                    raise
                delay = min(60.0, float(2 ** attempt))
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("unreachable")

    async def close(self) -> None:
        await self.client.close()

    async def _ask_once(self, params: dict[str, Any]) -> LLMResponse:
        data = await self.client.chat.completions.create(**params, stream=False)
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            raise EmptyCompletion("the endpoint answered with no choices")
        choice = choices[0] or {}
        msg = choice.get("message") or {}
        raw_content = msg.get("content")
        if isinstance(raw_content, list):
            raw_content = "\n".join(
                str(part.get("text") or "") if isinstance(part, dict) else str(part)
                for part in raw_content
            )
        content, think_reasoning = split_think(raw_content if isinstance(raw_content, str) else None)
        reasoning = msg.get("reasoning_content") or msg.get("reasoning") or think_reasoning
        tool_calls: list[ToolCall] = []
        for tc in msg.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function")
            if not isinstance(fn, dict):
                continue
            raw_args = fn.get("arguments")
            if isinstance(raw_args, dict):
                args_str = json.dumps(raw_args, ensure_ascii=False)
            else:
                args_str = raw_args if isinstance(raw_args, str) and raw_args else "{}"
            extra_content = _merge_extra_content(None, tc.get("extra_content"))
            tool_calls.append(
                ToolCall(
                    id=str(tc.get("id") or new_id()),
                    function=Function(name=str(fn.get("name") or ""), arguments=args_str),
                    extra_content=extra_content,
                )
            )
        raw_usage = data.get("usage")
        usage = {k: v for k, v in raw_usage.items() if v is not None} if isinstance(raw_usage, dict) else {}
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            reasoning=reasoning,
            finish_reason=choice.get("finish_reason"),
            usage=usage,
            model=data.get("model"),
        )

    async def _ask_stream(
        self,
        params: dict[str, Any],
        on_delta: DeltaCallback | None,
        on_reasoning_delta: DeltaCallback | None = None,
    ) -> LLMResponse:
        try:
            stream = await self.client.chat.completions.create(
                **params, stream=True, stream_options={"include_usage": True}
            )
        except ProviderHTTPError as exc:
            if exc.status_code == 400 and "stream_options" in str(exc).lower():
                stream = await self.client.chat.completions.create(**params, stream=True)
            else:
                raise

        think = ThinkStreamFilter()
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_acc: dict[int, dict[str, Any]] = {}
        tool_id_to_key: dict[str, int] = {}
        last_tool_key: int | None = None
        next_tool_key = 0
        finish_reason: str | None = None
        usage: dict[str, Any] = {}
        model: str | None = None

        try:
            async for chunk in stream:
                if not isinstance(chunk, dict):
                    continue
                err = chunk.get("error")
                if err:
                    if isinstance(err, dict):
                        raw_code = err.get("code")
                        if raw_code is None:
                            raw_code = err.get("status")
                        if raw_code is None:
                            raw_code = err.get("status_code")
                        try:
                            status_code = (
                                int(raw_code)
                                if raw_code is not None and not isinstance(raw_code, bool)
                                else 500
                            )
                        except (TypeError, ValueError):
                            status_code = 500
                        detail = str(err.get("message") or err.get("detail") or err.get("code") or "stream error")
                    else:
                        status_code = 500
                        detail = str(err)
                    detail = " ".join(detail.split())[:500]
                    raise ProviderHTTPError(
                        status_code,
                        f"Error code: {status_code} - {detail}",
                        body=json.dumps(chunk, ensure_ascii=False)[:1000],
                    )
                raw_usage = chunk.get("usage")
                if isinstance(raw_usage, dict) and raw_usage:
                    usage = {k: v for k, v in raw_usage.items() if v is not None}
                model = model or chunk.get("model")
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                choice = choices[0] or {}
                delta = choice.get("delta")
                if choice.get("finish_reason"):
                    finish_reason = choice.get("finish_reason")
                if not isinstance(delta, dict):
                    continue
                rc = delta.get("reasoning_content")
                if rc is None:
                    rc = delta.get("reasoning")
                if isinstance(rc, str) and rc:
                    reasoning_parts.append(rc)
                    if on_reasoning_delta:
                        on_reasoning_delta(rc)
                dc = delta.get("content")
                if isinstance(dc, str) and dc:
                    visible = think.feed(dc)
                    if visible:
                        content_parts.append(visible)
                        if on_delta:
                            on_delta(visible)
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get("index")
                    tc_id = str(tc["id"]) if tc.get("id") else None
                    fn = tc.get("function")
                    fn_name = str(fn["name"]) if isinstance(fn, dict) and fn.get("name") else ""
                    if idx is not None:
                        idx_key = int(idx)
                        next_tool_key = max(next_tool_key, idx_key + 1)
                    elif tc_id is not None:
                        if tc_id in tool_id_to_key:
                            idx_key = tool_id_to_key[tc_id]
                        else:
                            idx_key = next_tool_key
                            next_tool_key += 1
                            tool_id_to_key[tc_id] = idx_key
                    else:
                        if last_tool_key is None:
                            idx_key = next_tool_key
                            next_tool_key += 1
                        else:
                            prev = tool_acc[last_tool_key]
                            # Without index or id, a fresh name after existing arguments or a different name starts a new call.
                            if fn_name and prev["name"] and (prev["arguments"] or fn_name != prev["name"]):
                                idx_key = next_tool_key
                                next_tool_key += 1
                            else:
                                idx_key = last_tool_key
                    last_tool_key = idx_key
                    acc = tool_acc.setdefault(
                        idx_key, {"id": None, "name": "", "arguments": "", "extra_content": None}
                    )
                    if tc_id is not None:
                        acc["id"] = tc_id
                        tool_id_to_key[tc_id] = idx_key
                    if "extra_content" in tc:
                        acc["extra_content"] = _merge_extra_content(
                            acc["extra_content"], tc.get("extra_content")
                        )
                    if isinstance(fn, dict):
                        if fn_name:
                            acc["name"] += fn_name
                        raw_args = fn.get("arguments")
                        if raw_args is not None and raw_args != "":
                            if isinstance(raw_args, (dict, list)):
                                acc["arguments"] += json.dumps(raw_args, ensure_ascii=False)
                            else:
                                acc["arguments"] += str(raw_args)
        except Exception as exc:
            if content_parts or (reasoning_parts and on_reasoning_delta is not None):
                raise PartialStreamError(
                    "the model stream failed after visible text was shown; it was not retried"
                ) from exc
            raise

        tail = think.flush()
        if tail:
            content_parts.append(tail)
            if on_delta:
                on_delta(tail)

        tool_calls = [
            ToolCall(
                id=acc["id"] or new_id(),
                function=Function(name=acc["name"], arguments=acc["arguments"] or "{}"),
                extra_content=acc["extra_content"],
            )
            for _, acc in sorted(tool_acc.items())
            if acc["name"]
        ]
        content = "".join(content_parts).strip() or None
        reasoning = "".join(reasoning_parts).strip() or think.reasoning
        if content is None and reasoning is None and not tool_calls:
            raise EmptyCompletion("the endpoint stream ended with no content, reasoning or tool calls")
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            reasoning=reasoning,
            finish_reason=finish_reason,
            usage=usage,
            model=model,
        )


__all__ = [
    "EmptyCompletion",
    "OpenAIChatLLM",
    "PartialStreamError",
    "ProviderHTTPError",
]
