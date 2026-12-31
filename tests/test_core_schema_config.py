from __future__ import annotations

import codecs
import json
import os
import sys

from app.core.config import LLMSettings, SearchSettings, SentinelRule, SentinelSettings
from app.core.private import keep_private
from app.core.schema import Function, LLMResponse, Message, RiskLevel, Role, ToolCall, ToolResult
from app.core.stdio import decode_output


def test_role_and_risk_level_compatibility():
    assert Role.SYSTEM.value == "system"
    assert Role.USER.value == "user"
    assert Role.ASSISTANT.value == "assistant"
    assert Role.TOOL.value == "tool"
    assert RiskLevel.SAFE.rank < RiskLevel.MODERATE.rank < RiskLevel.SENSITIVE.rank


def test_tool_call_extra_content_roundtrip_and_omission():
    plain = ToolCall(id="call_1", function=Function(name="files", arguments='{"action":"list","step":"Sprawdź"}'))
    assert plain.arguments == {"action": "list"}
    assert plain.step == "Sprawdź"
    msg_plain = Message.assistant(content="", tool_calls=[plain])
    wire_plain = msg_plain.to_openai()
    assert "extra_content" not in wire_plain["tool_calls"][0]

    signed = ToolCall(
        id="call_2",
        function=Function(name="files", arguments='{"action":"read","path":"a.txt"}'),
        extra_content={"google": {"thought_signature": "sig_abc123"}},
    )
    msg_signed = Message.assistant(content="", tool_calls=[signed])
    wire_signed = msg_signed.to_openai()
    assert wire_signed["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig_abc123"}}

    dumped = msg_signed.model_dump(mode="json")
    restored = Message.model_validate(dumped)
    assert restored.tool_calls[0].extra_content == {"google": {"thought_signature": "sig_abc123"}}
    assert restored.to_openai()["tool_calls"][0]["extra_content"] == {"google": {"thought_signature": "sig_abc123"}}


def test_message_to_openai_matches_legacy_shape():
    tc = ToolCall(id="c1", function=Function(name="shell", arguments="{broken"))
    msg = Message.assistant(content=None, tool_calls=[tc], reasoning="thinking")
    assert msg.to_openai(include_reasoning=False) == {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}],
    }
    assert msg.to_openai(include_reasoning=True)["reasoning_content"] == "thinking"

    tool_msg = Message.tool("ok", tool_call_id="c1", name="shell")
    assert tool_msg.to_openai() == {"role": "tool", "tool_call_id": "c1", "content": "ok", "name": "shell"}


def test_tool_result_and_llm_response():
    r = ToolResult.fail("boom")
    assert not r.ok
    assert r.for_model() == "Error: boom"
    long_r = ToolResult(output="x" * 200)
    assert "truncated" in long_r.for_model(max_chars=50)

    resp = LLMResponse(content="hi", finish_reason="stop", usage={"total_tokens": 5})
    assert resp.to_message().role == Role.ASSISTANT
    assert resp.to_message().content == "hi"


def test_settings_defaults_and_model_copy():
    llm = LLMSettings(provider="openai", model="gpt-4o-mini", base_url="https://example.com/v1/")
    assert llm.base_url == "https://example.com/v1"
    copied = llm.model_copy(update={"max_tokens": 8192})
    assert copied.max_tokens == 8192
    assert llm.max_tokens == 4096

    custom = LLMSettings(provider="nvidia", model="m", base_url="https://integrate.api.nvidia.com/v1")
    assert custom.provider == "nvidia"
    assert custom.protocol == "openai"
    assert custom.endpoint == "https://integrate.api.nvidia.com/v1"

    ss = SentinelSettings(mode="auto", rules=[SentinelRule(tool="shell", action="deny")])
    assert ss.rules[0].action == "deny"
    srch = SearchSettings()
    assert srch.provider == "duckduckgo"
    assert srch.fallback is True


def test_decode_output_and_keep_private(tmp_path):
    assert decode_output(codecs.BOM_UTF8 + "zażółć".encode("utf-8")) == "zażółć"
    assert decode_output(codecs.BOM_UTF16_LE + "abc".encode("utf-16-le")) == "abc"
    secret_file = tmp_path / "vault.key"
    secret_file.write_bytes(b"test")
    keep_private(secret_file)
    if sys.platform != "win32":
        assert (os.stat(secret_file).st_mode & 0o777) == 0o600
