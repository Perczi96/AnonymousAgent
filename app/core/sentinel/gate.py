"""Sentinel gate wrapping tool calls with policy, vault redaction, and audit logging.

See NOTICE for GNU GPL-3.0-or-later license and historical attribution.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import SentinelSettings
from app.core.schema import RiskLevel, ToolCall, ToolResult
from app.core.sentinel.audit import AuditLog, channel_of
from app.core.sentinel.grants import Grant, GrantStore, grant_key, normalize_scope
from app.core.sentinel.policy import Decision, Policy
from app.core.tools.base import BaseTool, CallAssessment, safe_execute
from app.core.ui import UI, ApprovalRequest
from app.core.vault import PLACEHOLDER_RE, CredentialVault

logger = logging.getLogger(__name__)


@dataclass
class TaskContext:
    id: str
    purpose: str = ""
    conversation: str = ""

    @property
    def conversation_id(self) -> str:
        return self.conversation or self.id


_current_task: ContextVar[TaskContext | None] = ContextVar("nemo_task", default=None)


def current_task() -> TaskContext | None:
    return _current_task.get()


class Sentinel:
    def __init__(
        self,
        settings: SentinelSettings,
        audit: AuditLog,
        ui: UI,
        vault: CredentialVault | None = None,
        persistent_approvals_file: Path | None = None,
    ):
        self.settings = settings
        self.policy = Policy(settings)
        self.audit = audit
        self.ui = ui
        self.vault = vault
        self._tainted: set[str] = set()
        self.grants = GrantStore(persistent_approvals_file)

    @staticmethod
    def _taint_key() -> str:
        task = _current_task.get()
        return task.conversation_id if task else ""

    @property
    def tainted(self) -> bool:
        return self.tainted_for(self._taint_key())

    def tainted_for(self, conversation: str | None) -> bool:
        return (conversation or "") in self._tainted

    def tainted_any(self) -> bool:
        return bool(self._tainted)

    def taint(self, conversation: str | None = None) -> None:
        cid = self._taint_key() if conversation is None else conversation
        if cid not in self._tainted:
            logger.debug("conversation %s is now tainted (read private data)", cid or "itself")
        self._tainted.add(cid)

    def untaint(self, conversation: str | None = None) -> None:
        self._tainted.discard(self._taint_key() if conversation is None else conversation)

    def begin_task(
        self, purpose: str = "", task_id: str | None = None, conversation: str | None = None
    ) -> Any:
        ctx = TaskContext(
            id=task_id or uuid.uuid4().hex[:10],
            purpose=purpose.strip()[:200],
            conversation=(conversation or "").strip(),
        )
        return _current_task.set(ctx)

    def end_task(self, token: Any) -> None:
        ctx = _current_task.get()
        if ctx is not None and not ctx.conversation:
            self.grants.end_conversation(ctx.id)
        _current_task.reset(token)

    def end_conversation(self, conversation_id: str) -> None:
        self.grants.end_conversation(conversation_id)
        self._tainted.discard(conversation_id or "")

    def forget_approvals(self) -> None:
        self.grants.clear()

    def revoke(self, key: str) -> bool:
        return self.grants.revoke(key)

    def active_grants(self) -> list[Grant]:
        ctx = _current_task.get()
        return self.grants.active(ctx.conversation_id if ctx else None)

    @staticmethod
    def grant_options(assessment: CallAssessment, target: str | None) -> list[str]:
        if assessment.warnings:
            return ["once"]
        options = ["once", "conversation"]
        unknown_destination = target is None and assessment.egress
        if unknown_destination and assessment.risk.rank >= RiskLevel.MODERATE.rank:
            return options
        options += ["session", "24h"]
        if target is not None or assessment.risk != RiskLevel.SENSITIVE:
            options.append("always")
        return options

    APP_TOOL = "computer_app"

    async def allow_app(self, app_id: str, label: str = "", agent: str = "Nemo") -> bool:
        app_id = app_id.strip()[:120]
        if not app_id:
            return True
        label = label.strip()[:80] or app_id
        key = grant_key(self.APP_TOOL, app_id)
        task = _current_task.get()
        conversation = task.conversation_id if task else None
        if self.settings.mode == "auto":
            return True
        if self.grants.match(key, conversation) is not None:
            return True
        request = ApprovalRequest(
            tool=self.APP_TOOL,
            args={"app": app_id, "name": label},
            summary=f"Let {agent} use {label}?",
            risk=RiskLevel.MODERATE,
            reasons=["the first action in this application"],
            purpose=task.purpose if task else "",
            target=app_id,
            grant_key=key,
            grant_options=["once", "conversation", "always"],
        )
        verdict = await self.ui.ask_approval(request)
        scope = normalize_scope(verdict.scope)
        if verdict.approved and scope in ("conversation", "always"):
            self.grants.add(self.APP_TOOL, app_id, scope, conversation)
        self.audit.record(
            "app_permission",
            tool=self.APP_TOOL,
            target=app_id,
            summary=request.summary,
            decision="allow" if verdict.approved else "deny",
            approved=verdict.approved,
            approval_scope=scope if verdict.approved else None,
            reasons=[] if verdict.approved else [verdict.reason or "user declined"],
            grant_key=key,
            purpose=task.purpose if task else "",
        )
        self.ui.on_sentinel(
            "allow" if verdict.approved else "deny",
            request.summary,
            [] if verdict.approved else [verdict.reason or "user declined"],
        )
        return bool(verdict.approved)

    async def guard(self, call: ToolCall, tool: BaseTool) -> ToolResult:
        args = call.arguments
        if "__raw__" in args:
            return await safe_execute(tool, args)
        try:
            assessment = tool.assess(args)
        except Exception as exc:
            logger.warning("%s assess() refused the arguments: %s", tool.name, exc)
            return ToolResult.fail(
                f"bad arguments for {tool.name}: {type(exc).__name__}: {str(exc)[:200]}"
            )
        target = assessment.target if assessment.target is not None else assessment.egress_target
        key = grant_key(tool.name, target)
        task = _current_task.get()
        result_policy = self.policy.evaluate(tool.name, args, assessment, tainted=self.tainted)
        decision, reasons = result_policy.decision, list(result_policy.reasons)
        approved: bool | None = None
        scope: str | None = None

        safe_summary = self._redact_text(assessment.summary)
        safe_reasons = [self._redact_text(r) for r in reasons]

        if decision == Decision.ASK:
            grant = (
                None
                if assessment.warnings
                else self.grants.match(key, task.conversation_id if task else None)
            )
            waved_through = assessment.warnings or result_policy.tainted_ask
            if self.settings.mode == "auto" and not waved_through:
                decision = Decision.ALLOW
                reasons.append("auto mode: approval skipped")
            elif grant is not None:
                decision = Decision.ALLOW
                scope = grant.scope
                reasons.append(f"covered by your '{grant.scope}' permission for {grant.key}")
            else:
                options = self.grant_options(assessment, target)
                request = ApprovalRequest(
                    tool=tool.name,
                    args=self._redact_obj(args),
                    summary=safe_summary,
                    risk=assessment.risk,
                    reasons=[self._redact_text(r) for r in reasons],
                    warnings=[self._redact_text(w) for w in assessment.warnings],
                    egress_target=assessment.egress_target,
                    purpose=task.purpose if task else "",
                    target=target,
                    grant_key=key,
                    grant_options=options,  # type: ignore[arg-type]
                )
                verdict = await self.ui.ask_approval(request)
                approved, scope = verdict.approved, normalize_scope(verdict.scope)
                if verdict.approved:
                    decision = Decision.ALLOW
                    if scope not in options:
                        scope = "once"
                    bind = target
                    if scope == "conversation" and assessment.egress_target is None:
                        bind = None
                    self.grants.add(tool.name, bind, scope, task.conversation_id if task else None)
                else:
                    decision = Decision.DENY
                    reasons.append(
                        f"user declined{': ' + verdict.reason if verdict.reason else ''}"
                    )

        safe_summary = self._redact_text(assessment.summary)
        safe_reasons = [self._redact_text(r) for r in reasons]
        self.ui.on_sentinel(decision.value, safe_summary, safe_reasons)
        redacted_args = self._redact_obj(args)

        if decision == Decision.DENY:
            why = "; ".join(safe_reasons) or "policy"
            result = ToolResult.fail(
                f"Sentinel blocked '{tool.name}': {why}. Do not retry the same call; "
                "explain the situation to the user or choose a different approach."
            )
            self.audit.record(
                "tool_call",
                tool=tool.name,
                channel=channel_of(tool.name),
                args=redacted_args,
                summary=safe_summary,
                risk=assessment.risk.value,
                decision="deny",
                approved=approved,
                reasons=safe_reasons,
                tainted=self.tainted,
                egress_target=assessment.egress_target,
                grant_key=key,
                purpose=task.purpose if task else "",
                ok=False,
                error=result.error,
            )
            return result

        exec_args: dict[str, Any] = args
        if self.vault is not None and self.vault.has_placeholders(args):
            if tool.accepts_secrets:
                try:
                    exec_args = self.vault.resolve(args)
                except Exception as exc:
                    return ToolResult.fail(str(exc))
            else:
                logger.warning(
                    "tool '%s' received vault placeholders but does not accept secrets", tool.name
                )
                result = ToolResult.fail(
                    f"'{tool.name}' does not take {{{{vault:NAME}}}} placeholders: secrets from the "
                    "vault reach only the connectors configured with them, never a command or a script."
                )
                self.audit.record(
                    "tool_call",
                    tool=tool.name,
                    channel=channel_of(tool.name),
                    args=redacted_args,
                    summary=safe_summary,
                    risk=assessment.risk.value,
                    decision="deny",
                    approved=approved,
                    reasons=["vault placeholder in a tool that takes none"],
                    tainted=self.tainted,
                    egress_target=assessment.egress_target,
                    grant_key=key,
                    purpose=task.purpose if task else "",
                    ok=False,
                    error=result.error,
                )
                return result

        started = time.perf_counter()
        result = await safe_execute(tool, exec_args)
        duration_ms = int((time.perf_counter() - started) * 1000)

        result.output = self._redact_text(result.output) if result.output else ""
        if result.error:
            result.error = self._redact_text(result.error)

        if assessment.reads_private_data and result.ok and self.settings.taint_tracking:
            self.taint()

        self.audit.record(
            "tool_call",
            tool=tool.name,
            channel=channel_of(tool.name),
            args=redacted_args,
            summary=safe_summary,
            risk=assessment.risk.value,
            decision="allow",
            approved=approved,
            approval_scope=scope,
            reasons=safe_reasons,
            tainted=self.tainted,
            egress_target=assessment.egress_target,
            grant_key=key,
            purpose=task.purpose if task else "",
            ok=result.ok,
            error=result.error,
            duration_ms=duration_ms,
            output_preview=result.output[:300] if result.output else "",
        )
        return result

    _URL_CREDS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/?#\s'\"<>]+)@")

    def _redact_text(self, text: str) -> str:
        out = str(text or "")
        if self.vault is not None:
            out = self.vault.redact(out)
        out = self._URL_CREDS_RE.sub(r"\1[REDACTED]@", out)
        return PLACEHOLDER_RE.sub(lambda m: "{{vault:" + m.group(1) + "}}", out)

    def _redact_obj(self, value: Any) -> Any:
        text = self._redact_text(json.dumps(value, ensure_ascii=False, default=str))
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text


__all__ = ["Sentinel", "TaskContext", "current_task"]
