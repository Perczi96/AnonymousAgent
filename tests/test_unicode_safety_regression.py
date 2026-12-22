from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from nanomuse.schema import Message, ToolCall, Function, ToolResult


def test_sanitize_text_preserves_unicode_and_repairs_only_unpaired_surrogates():
    from app.unicode_safety import sanitize_text

    valid = "🚀 ⚠️ 🔍 ąęćłńóśźż"
    assert sanitize_text(valid) == valid
    # Explicit UTF-16 pair is normalized to the same scalar as a normal Python emoji.
    assert sanitize_text("A\ud83d\ude80B") == "A🚀B"
    repaired = sanitize_text("przed\ud83d po\ude80 końcu")
    assert repaired == "przed\ufffd po\ufffd końcu"
    repaired.encode("utf-8")


def test_nested_message_and_tool_result_are_sanitized_without_losing_valid_text():
    from app.unicode_safety import sanitize_text_tree

    message = Message(
        role="assistant",
        content="tekst\ud83d 🚀 ąęćłńóśźż",
        reasoning="myśl\udfff ⚠️",
        tool_calls=[ToolCall(id="call\ud800", function=Function(name="shell", arguments='{"cmd":"x\ud83d"}'))],
    )
    sanitize_text_tree(message)
    assert message.content == "tekst\ufffd 🚀 ąęćłńóśźż"
    assert message.reasoning == "myśl\ufffd ⚠️"
    assert message.tool_calls[0].id == "call\ufffd"
    assert message.tool_calls[0].function.arguments == '{"cmd":"x\ufffd"}'
    ToolResult(output="wynik\ud83d 🚀").__dict__ if hasattr(ToolResult(output="x"), "__dict__") else None
    result = sanitize_text_tree(ToolResult(output="wynik\ud83d 🚀"))
    result.output.encode("utf-8")
    assert result.output == "wynik\ufffd 🚀"


def test_prune_tool_outputs_never_cuts_through_utf16_pair():
    from app.context_compress import prune_tool_outputs

    # A valid pair becomes one scalar before truncation, so no lone half can remain.
    message = Message.tool("x" * 1390 + "\ud83d\ude80" + "y" * 200, "call-1", "shell")
    pruned = prune_tool_outputs([message], recent_results=0, max_chars=1400, recent_max_chars=1400)
    text = pruned[0].content
    text.encode("utf-8")
    assert "🚀" in text


def test_poisoned_session_load_is_repaired_and_session_json_saves_cleanly(tmp_path):
    from app import session_persist
    from app.unicode_safety import sanitize_text_tree

    sid = "unicode-poison"
    path = session_persist.session_path(tmp_path, sid)
    path.write_text(json.dumps({
        "id": sid,
        "messages": [
            {"role": "user", "content": "pytanie\ud83d 🚀 ąęćłńóśźż"},
            {"role": "tool", "name": "shell", "tool_call_id": "c1", "content": "wynik\udfff"},
            {"role": "assistant", "content": "gotowe", "reasoning": "myśl\ud83d"},
        ],
        "archived_messages": [{"role": "tool", "content": "archiwum\ud800"}],
    }, ensure_ascii=True), encoding="utf-8")

    data = session_persist.load_session_data(tmp_path, sid)
    messages = session_persist.load_session_messages(tmp_path, sid)
    archived = session_persist.load_session_archived_messages(tmp_path, sid)
    assert data["messages"][0]["content"] == "pytanie\ufffd 🚀 ąęćłńóśźż"
    assert messages[0].content == "pytanie\ufffd 🚀 ąęćłńóśźż"
    assert messages[1].content == "wynik\ufffd"
    assert messages[2].reasoning == "myśl\ufffd"
    assert archived[0].content == "archiwum\ufffd"
    for msg in messages + archived:
        sanitize_text_tree(msg)
        msg.model_dump_json().encode("utf-8")

    sess = SimpleNamespace(
        session_id=sid, created_at=1, updated_at=1, messages=[Message.user("save\ud83d 🚀")],
        archived_messages=[Message.tool("archive\udfff", "c2", "shell")], title="unicode",
        app_settings={}, llm_config={}, plan=[], attachments=[], subagent_cards=[], last_usage={},
        last_compression_summary={}, workspace_dir_name="unicode-poison", workspace=None,
    )
    session_persist.save_session(tmp_path, sess, touch=False)
    saved = path.read_text(encoding="utf-8")
    saved.encode("utf-8")
    parsed = json.loads(saved)
    assert parsed["messages"][0]["content"] == "save\ufffd 🚀"
    assert parsed["archived_messages"][0]["content"] == "archive\ufffd"


def test_mock_llm_receives_utf8_safe_sanitized_payload_from_history(tmp_path):
    from app.context_compress import prune_tool_outputs
    from app.session_persist import load_session_messages, session_path
    from app.unicode_safety import sanitize_text_tree

    sid = "llm-unicode"
    path = session_path(tmp_path, sid)
    path.write_text(json.dumps({"id": sid, "messages": [
        {"role": "user", "content": "zapytanie\ud83d 🚀"},
        {"role": "tool", "name": "shell", "tool_call_id": "t1", "content": "wynik\ud83d ąęć"},
    ]}, ensure_ascii=True), encoding="utf-8")
    captured = {}

    class MockLLM:
        async def ask(self, messages, **kwargs):
            captured["messages"] = sanitize_text_tree(messages)
            payload = json.dumps([m.model_dump(mode="json") for m in messages], ensure_ascii=False)
            captured["wire"] = payload.encode("utf-8")
            return SimpleNamespace(content="OK 🚀")

    messages = prune_tool_outputs(load_session_messages(tmp_path, sid))
    response = asyncio.run(MockLLM().ask(sanitize_text_tree(messages), tools=None))
    assert response.content == "OK 🚀"
    assert b"\\ufffd" not in captured["wire"]  # replacement is encoded as UTF-8, not escaped JSON
    assert "zapytanie� 🚀".encode("utf-8") in captured["wire"]
    assert "wynik� ąęć".encode("utf-8") in captured["wire"]


def test_unicode_safety_does_not_change_kv_cache_tool_prefix(tmp_path):
    from app.nemo_session import NemoSession

    session = NemoSession(tmp_path, {}, "unicode-kv-prefix", "workspace", load_existing=False)
    params = session._get_kv_tool_params()
    assert len(params) == 36
    before = session._get_kv_prefix_bytes()
    session.messages = [Message.system(session.messages[0].content), Message.user("🚀 ąęćłńóśźż")]
    after = session._get_kv_prefix_bytes()
    assert before == after


def test_nemo_session_constructor_repairs_poisoned_restored_history(tmp_path, monkeypatch):
    from app.nemo_session import NemoSession
    from app.session_persist import session_path

    monkeypatch.setattr(NemoSession, "_build", lambda self, restore=False: None)
    sid = "restored-surrogate"
    path = session_path(tmp_path, sid)
    path.write_text(json.dumps({
        "id": sid,
        "created_at": 1,
        "messages": [{"role": "user", "content": "wznowienie\ud83d 🚀 ąęćłńóśźż"}],
        "archived_messages": [{"role": "tool", "content": "wynik\udfff"}],
    }, ensure_ascii=True), encoding="utf-8")
    session = NemoSession(tmp_path, {"ui_language": "pl"}, sid, "workspace", load_existing=True)
    assert session.messages[0].content == "wznowienie\ufffd 🚀 ąęćłńóśźż"
    assert session.archived_messages[0].content == "wynik\ufffd"
    session.messages[0].content.encode("utf-8")
    session.archived_messages[0].content.encode("utf-8")
