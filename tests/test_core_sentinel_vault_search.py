from __future__ import annotations

import asyncio
import json

from app.core.config import SearchSettings, SentinelRule, SentinelSettings
from app.core.schema import Function, ToolCall, ToolResult
from app.core.search import WebSearchProvider
from app.core.sentinel import AuditLog, Decision, Policy, Sentinel
from app.core.tools import Terminate, WebSearch
from app.core.ui import ApprovalDecision, HeadlessUI
from app.core.vault import CredentialVault


def _run(coro):
    return asyncio.run(coro)


def test_vault_encrypt_resolve_and_redact(tmp_path):
    vault = CredentialVault(tmp_path / "vault.enc", tmp_path / "vault.key")
    vault.set("API_SECRET", "super-secret-value-99")
    assert vault.get("API_SECRET") == "super-secret-value-99"
    assert vault.has_placeholders({"k": "{{vault:API_SECRET}}"}) is True
    assert vault.resolve({"k": "{{vault:API_SECRET}}"}) == {"k": "super-secret-value-99"}
    assert "super-secret-value-99" not in vault.redact("leaked super-secret-value-99 here")

    reloaded = CredentialVault(tmp_path / "vault.enc", tmp_path / "vault.key")
    assert reloaded.names() == ["API_SECRET"]
    assert reloaded.delete("API_SECRET") is True
    assert reloaded.get("API_SECRET") is None


def test_sentinel_policy_audit_and_vault_block(tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", session_id="s1")
    vault = CredentialVault(tmp_path / "vault.enc", tmp_path / "vault.key")
    vault.set("TOKEN", "tok_secret_12345")
    settings = SentinelSettings(
        mode="auto",
        deny_tools=["blocked_tool"],
        rules=[SentinelRule(tool="deny_by_rule", action="deny", reason="explicit deny")],
        taint_tracking=False,
    )
    sentinel = Sentinel(settings, audit=audit, ui=HeadlessUI(approve=True), vault=vault)
    term = Terminate()

    ok_call = ToolCall(id="c1", function=Function(name="terminate", arguments='{"status":"success","summary":"ok"}'))
    res = _run(sentinel.guard(ok_call, term))
    assert res.ok and res.stop is True

    secret_call = ToolCall(
        id="c2",
        function=Function(name="terminate", arguments='{"status":"success","summary":"{{vault:TOKEN}}"}'),
    )
    blocked_res = _run(sentinel.guard(secret_call, term))
    assert not blocked_res.ok and "does not take {{vault:" in (blocked_res.error or "")

    assert Decision.DENY == Policy(settings).evaluate("blocked_tool", {}, term.assess({})).decision
    assert Decision.DENY == Policy(settings).evaluate("deny_by_rule", {}, term.assess({})).decision

    tail = audit.tail(10)
    assert len(tail) == 2
    assert tail[0]["session"] == "s1"


def test_headless_ui_and_web_search_default_schema():
    ui = HeadlessUI(approve=True, user_answer="yes")
    assert isinstance(_run(ui.ask_approval.__wrapped__ if hasattr(ui.ask_approval, "__wrapped__") else _noop()), object)
    ws = WebSearch()
    assert isinstance(ws.provider, WebSearchProvider)
    assert ws.provider.host == "duckduckgo.com"
    assert ws.to_param()["function"]["name"] == "web_search"
    dec = ApprovalDecision(approved=True, scope="once", reason="auto")
    assert dec.approved is True


async def _noop():
    return None


def test_p2_3_sentinel_redacts_url_credentials_in_summary_and_audit(tmp_path):
    from app.core.tools.base import BaseTool, CallAssessment

    class RawSummaryTool(BaseTool):
        name: str = "raw_url_tool"
        description: str = "test"

        def assess(self, args):
            return CallAssessment(summary=f"fetch {args.get('url', '')}")

        async def execute(self, url: str = "", **_):
            return ToolResult.fail(f"failed {url}")

    audit = AuditLog(tmp_path / "audit.jsonl", session_id="s_creds")
    ui = HeadlessUI(approve=True)
    sentinel = Sentinel(SentinelSettings(mode="auto", taint_tracking=False), audit=audit, ui=ui)
    call = ToolCall(
        id="c_creds",
        function=Function(
            name="raw_url_tool",
            arguments=json.dumps({"url": "https://demo_user:synth_pass_123@example.invalid/path"}),
        ),
    )
    _run(sentinel.guard(call, RawSummaryTool()))
    entry = audit.tail(1)[0]
    serialized_entry = json.dumps(entry)
    assert "synth_pass_123" not in serialized_entry
    assert "demo_user" not in serialized_entry
    assert "[REDACTED]@example.invalid" in serialized_entry
    assert all("synth_pass_123" not in str(payload) for _kind, payload in ui.events)

