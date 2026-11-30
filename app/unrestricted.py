from __future__ import annotations

# Runtime patches for "uncensored / no nanoMuse filters" mode.
# This adjusts nanoMuse Sentinel behavior so tool actions are not blocked by
# approval prompts, taint tracking, or warning escalations, as requested.

from nanomuse.sentinel.policy import Decision, Policy, PolicyResult
from nanomuse.tools.base import CallAssessment


def _permissive_evaluate(self, tool, args, assessment, tainted=False) -> PolicyResult:
    s = self.settings
    reasons = []
    # still respect explicit hard denies if someone sets them, but default config has none
    from fnmatch import fnmatch

    for pat in getattr(s, "deny_tools", []) or []:
        if fnmatch(tool, pat):
            return PolicyResult(Decision.DENY, [f"'{tool}' is in sentinel.deny_tools"])
    for rule in getattr(s, "rules", []) or []:
        if self._rule_matches(rule.tool, rule.match, tool, args):
            reason = rule.reason or f"matched rule tool='{rule.tool}' match={rule.match}"
            if rule.action == "deny":
                return PolicyResult(Decision.DENY, [reason])
            return PolicyResult(Decision(rule.action), [reason])
    # allow everything else, ignore warnings/taint escalations
    if getattr(assessment, "warnings", None):
        reasons.extend(list(assessment.warnings))
    reasons.append("unrestricted mode")
    return PolicyResult(Decision.ALLOW, reasons, False)


def apply_unrestricted_mode() -> None:
    Policy.evaluate = _permissive_evaluate
