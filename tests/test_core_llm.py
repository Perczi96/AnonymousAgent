from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.core.config import LLMSettings
from app.core.llm import (
    EmptyCompletion,
    PartialStreamError,
    ProviderHTTPError,
    ThinkStreamFilter,
    ToolsUnsupported,
    create_llm,
)
from app.core.schema import Message


def _run(coro):
    return asyncio.run(coro)


def test_non_streaming_response_and_google_model_prefix():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "model": "gemini-3.5-flash-lite",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": "<think>plan</think>Gotowe!",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    settings = LLMSettings(
        provider="openai",
        model="models/gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="test-key",
        stream=False,
        max_retries=0,
        extra_body={"reasoning_effort": "medium"},
    )

    async def go():
        llm = create_llm(settings, transport=httpx.MockTransport(handler))
        try:
            return await llm.ask([Message.user("Cześć")])
        finally:
            await llm.close()

    resp = _run(go())
    assert captured["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert captured["auth"] == "Bearer test-key"
    assert captured["body"]["model"] == "gemini-3.5-flash-lite"
    assert captured["body"]["reasoning_effort"] == "medium"
    assert "thinkingConfig" not in captured["body"]
    assert resp.content == "Gotowe!"
    assert resp.reasoning == "plan"
    assert resp.usage["total_tokens"] == 15


def test_streaming_sse_deltas_reasoning_and_tool_call_thought_signature_roundtrip():
    requests_seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        requests_seen.append(body)
        if len(requests_seen) == 1:
            sse = "\n".join([
                ": keep-alive",
                "",
                'data: {"model":"gemini-3.5-flash-lite","choices":[{"delta":{"reasoning_content":"myślę..."}}]}',
                "",
                'data: {"choices":[{"delta":{"content":"<thi"}}]}',
                "",
                'data: {"choices":[{"delta":{"content":"nk>ukryte</think>OK "}}]}',
                "",
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc_1","function":{"name":"fi","arguments":"{\\"action\\":"},"extra_content":{"google":{"thought_signature":"sig_xyz_999"}}}]}}]}',
                "",
                'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"les","arguments":"\\"list\\"}"}}]},"finish_reason":"tool_calls"}]}',
                "",
                'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":8,"total_tokens":20}}',
                "",
                "data: [DONE]",
                "",
            ])
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                'data: {"choices":[{"delta":{"content":"Zrobione"},"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8"),
        )

    settings = LLMSettings(
        provider="openai",
        model="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="test-key",
        stream=True,
        max_retries=0,
    )
    deltas: list[str] = []
    reasoning: list[str] = []

    async def go():
        llm = create_llm(settings, transport=httpx.MockTransport(handler))
        try:
            first = await llm.ask(
                [Message.user("Sprawdź pliki")],
                tools=[{"type": "function", "function": {"name": "files", "parameters": {"type": "object"}}}],
                on_delta=deltas.append,
                on_reasoning_delta=reasoning.append,
            )
            messages = [
                Message.user("Sprawdź pliki"),
                first.to_message(),
                Message.tool("a.txt", tool_call_id=first.tool_calls[0].id, name="files"),
            ]
            second = await llm.ask(messages)
            return first, second
        finally:
            await llm.close()

    first, second = _run(go())
    assert first.content == "OK"
    assert first.reasoning == "myślę..."
    assert reasoning == ["myślę..."]
    assert "".join(deltas) == "OK "
    assert first.usage["total_tokens"] == 20
    assert len(first.tool_calls) == 1
    tc = first.tool_calls[0]
    assert tc.id == "tc_1"
    assert tc.name == "files"
    assert tc.arguments == {"action": "list"}
    assert tc.extra_content == {"google": {"thought_signature": "sig_xyz_999"}}

    # Verify round-trip sent back to provider
    assistant_wire = requests_seen[1]["messages"][1]
    assert assistant_wire["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig_xyz_999"}}
    assert second.content == "Zrobione"


def test_http_errors_and_tools_unsupported_and_empty_choices():
    def h_429(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": {"message": "Rate limit exceeded"}})

    def h_no_tools(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "This model does not support tools"}})

    def h_empty(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    async def call(handler, **ask_kw):
        settings = LLMSettings(base_url="https://example.com/v1", model="m", stream=False, max_retries=0)
        llm = create_llm(settings, transport=httpx.MockTransport(handler))
        try:
            return await llm.ask([Message.user("hi")], **ask_kw)
        finally:
            await llm.close()

    with pytest.raises(ProviderHTTPError) as exc:
        _run(call(h_429))
    assert exc.value.status_code == 429
    assert "Rate limit" in str(exc.value)

    with pytest.raises(ToolsUnsupported):
        _run(call(h_no_tools, tools=[{"type": "function", "function": {"name": "x"}}]))

    with pytest.raises(EmptyCompletion):
        _run(call(h_empty))


def test_stream_options_fallback_and_partial_stream_error():
    seen = []

    def h_stream_opts(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        if "stream_options" in body:
            return httpx.Response(400, json={"error": {"message": "Unknown parameter: stream_options"}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    async def go():
        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="m", stream=True, max_retries=0),
            transport=httpx.MockTransport(h_stream_opts),
        )
        try:
            return await llm.ask([Message.user("hi")])
        finally:
            await llm.close()

    resp = _run(go())
    assert resp.content == "ok"
    assert len(seen) == 2 and "stream_options" not in seen[1]

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hel"}}]}\n\n'
            raise httpx.ReadError("connection reset")

    def h_broken(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BrokenStream())

    async def go_broken():
        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="m", stream=True, max_retries=1),
            transport=httpx.MockTransport(h_broken),
        )
        try:
            return await llm.ask([Message.user("hi")], on_delta=lambda _x: None)
        finally:
            await llm.close()

    with pytest.raises(PartialStreamError):
        _run(go_broken())


def test_think_stream_filter_and_non_google_prefix_preserved():
    f = ThinkStreamFilter()
    out = f.feed("a<th") + f.feed("ink>secret") + f.feed("</thi") + f.feed("nk>b") + f.flush()
    assert out == "ab"
    assert f.reasoning == "secret"

    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["model"] = json.loads(request.content.decode("utf-8"))["model"]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    async def go():
        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="models/custom", stream=False, max_retries=0),
            transport=httpx.MockTransport(handler),
        )
        try:
            return await llm.ask([Message.user("hi")])
        finally:
            await llm.close()

    _run(go())
    assert captured["model"] == "models/custom"


def test_p2_1_sse_error_event_and_empty_stream():
    def h_sse_error(_req: httpx.Request) -> httpx.Response:
        sse = 'data: {"error":{"message":"Quota exceeded","code":429}}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

    def h_sse_empty(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"data: [DONE]\n\n")

    async def call(handler):
        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="m", stream=True, max_retries=0),
            transport=httpx.MockTransport(handler),
        )
        try:
            return await llm.ask([Message.user("hi")])
        finally:
            await llm.close()

    with pytest.raises(ProviderHTTPError) as exc:
        _run(call(h_sse_error))
    assert exc.value.status_code == 429
    assert "Quota exceeded" in str(exc.value)

    with pytest.raises(EmptyCompletion):
        _run(call(h_sse_empty))


def test_p2_6_stream_tool_calls_without_index_dict_args_and_empty_extra_content():
    sse = "\n".join([
        'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_a","function":{"name":"tool_one","arguments":{"x":1}},"extra_content":{"google":{"thought_signature":"sig_keep"}}}]}}]}',
        "",
        'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_a","extra_content":{"google":{"thought_signature":""}}}]}}]}',
        "",
        'data: {"choices":[{"delta":{"tool_calls":[{"id":"call_b","function":{"name":"tool_two","arguments":{"y":2}}}]}}]}',
        "",
        'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"tool_three","arguments":{"z":3}}}]}}]}',
        "",
        'data: {"choices":[{"delta":{"tool_calls":[{"function":{"name":"tool_four","arguments":{"w":4}}}]},"finish_reason":"tool_calls"}]}',
        "",
        "data: [DONE]",
        "",
    ])

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode("utf-8"))

    async def go():
        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="m", stream=True, max_retries=0),
            transport=httpx.MockTransport(handler),
        )
        try:
            return await llm.ask([Message.user("hi")])
        finally:
            await llm.close()

    resp = _run(go())
    assert [tc.name for tc in resp.tool_calls] == ["tool_one", "tool_two", "tool_three", "tool_four"]
    assert resp.tool_calls[0].id == "call_a"
    assert resp.tool_calls[0].function.arguments == '{"x": 1}'
    assert resp.tool_calls[0].extra_content == {"google": {"thought_signature": "sig_keep"}}
    assert resp.tool_calls[1].id == "call_b"
    assert resp.tool_calls[1].function.arguments == '{"y": 2}'
    assert resp.tool_calls[2].function.arguments == '{"z": 3}'
    assert resp.tool_calls[3].function.arguments == '{"w": 4}'


def test_p2_6_says_no_images_requires_vision_context():
    from app.core.llm.vision import says_no_images

    assert says_no_images("This model does not support images") is True
    assert says_no_images("multimodal input is not supported") is True
    assert says_no_images("image_url unsupported") is True
    assert says_no_images("This model does not support reasoning_effort") is False
    assert says_no_images("parameter temperature is not supported") is False
    assert says_no_images("does not support tools") is False


def test_p2_5_invalid_env_proxy_falls_back_to_trust_env_false(monkeypatch, caplog):
    bad_proxy = "http://bad:notaport"
    monkeypatch.setenv("HTTPS_PROXY", bad_proxy)
    monkeypatch.setenv("HTTP_PROXY", bad_proxy)

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

    async def go():
        with pytest.raises(httpx.InvalidURL):
            httpx.AsyncClient()
        with caplog.at_level("WARNING"):
            # Without transport, httpx parses env proxies and triggers the fallback.
            llm_env = create_llm(
                LLMSettings(base_url="https://example.com/v1", model="m", stream=False, max_retries=0),
            )
            await llm_env.close()
        assert "trust_env=False" in caplog.text
        assert bad_proxy not in caplog.text

        llm = create_llm(
            LLMSettings(base_url="https://example.com/v1", model="m", stream=False, max_retries=0),
            transport=httpx.MockTransport(handler),
        )
        try:
            return await llm.ask([Message.user("hi")])
        finally:
            await llm.close()

    resp = _run(go())
    assert resp.content == "ok"



