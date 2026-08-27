"""Mechanical Actor + Action + Scope policy for WEB_CHATGPT."""
import os

from .gateway_contracts import ACTOR, DELEGATION_MODES


READ_ACTIONS = frozenset({
    "project_context", "recall", "explain", "inspect", "health",
    "candidate.inspect", "relation.inspect",
})
OPERATIONAL_ACTIONS = frozenset({
    "candidate.create", "candidate.revise", "candidate.attach_evidence",
    "candidate.reject", "candidate.prepare", "relation.prepare",
    "receipt.submit",
})
PERMANENT_DENY_ACTIONS = frozenset({
    "direct_journal_mutation", "direct_sqlite_mutation", "history_overwrite",
    "history_delete", "forge_evidence", "implicit_supersession",
    "newest_wins", "bypass_canonical_transaction",
})
HIGH_IMPACT_RELATIONS = frozenset({
    "SUPERSEDES", "CONTRADICTS", "RESOLVES", "TRIGGERED_BY", "INVALIDATES",
})


class PolicyEngine:
    def __init__(self, delegation_mode=None):
        mode = delegation_mode or os.environ.get(
            "EMH_DELEGATION_MODE", "CONFIRM_ON_HIGH_IMPACT")
        if mode not in DELEGATION_MODES:
            raise ValueError("invalid delegation mode: %r" % mode)
        self.delegation_mode = mode

    def evaluate(self, action, *, scope=None, authority_impact="ROUTINE",
                 evidence_complete=True, relation_type=None,
                 bound_confirmation=False):
        scope = scope or {}
        base = {
            "actor": dict(ACTOR),
            "action": action,
            "delegation_mode": self.delegation_mode,
            "authority_impact": authority_impact,
            "evidence_complete": bool(evidence_complete),
            "relation_type": relation_type,
        }
        if action in PERMANENT_DENY_ACTIONS or action.startswith("direct_"):
            return self._result(base, "DENY", "permanent canonical invariant")
        if action in READ_ACTIONS or action in OPERATIONAL_ACTIONS:
            return self._result(base, "ALLOW", "read or operational workflow action")

        high_impact = (
            authority_impact == "HIGH"
            or not evidence_complete
            or scope.get("authority_scope") == "GLOBAL"
            or relation_type in HIGH_IMPACT_RELATIONS
        )
        if action not in ("candidate.approve", "relation.commit"):
            return self._result(base, "DENY", "action is not in the gateway allowlist")
        # Content importance is not write-action risk.  Routine engineering
        # records may include decisions, failures, or closeouts without
        # becoming authority-changing mutations.  High-impact action metadata,
        # GLOBAL scope, incomplete evidence, or MANUAL mode still gates commit.
        # bound_confirmation is supplied only by a trusted local approval
        # store.  Public request fields can never set it.
        if bound_confirmation:
            return self._result(
                base, "ALLOW", "trusted local confirmation bound to current review digest",
                confirmation_used=True)
        if self.delegation_mode == "MANUAL":
            return self._result(
                base, "REQUIRE_CONFIRMATION", "MANUAL requires Console approval")
        if self.delegation_mode == "DELEGATED" and not high_impact:
            return self._result(base, "ALLOW", "delegated routine complete-evidence write")
        if self.delegation_mode == "CONFIRM_ON_HIGH_IMPACT" and not high_impact:
            return self._result(base, "ALLOW", "routine complete-evidence write")
        return self._result(
            base, "REQUIRE_CONFIRMATION",
            "high-impact, global, or incomplete-evidence write")

    @staticmethod
    def _result(base, decision, reason, confirmation_used=False):
        result = dict(base)
        result.update({
            "decision": decision,
            "reason": reason,
            "confirmation_used": bool(confirmation_used),
        })
        return result
