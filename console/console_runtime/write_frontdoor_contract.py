"""Machine-readable EMH write front door contract.

This module exposes existing Receipt Gateway and Candidate workflow contracts;
it does not grant authority, mutate lifecycle state, or write Canonical data.
The candidate request-field registry is shared with the orchestrator so the
public discovery surface and closed-field validation cannot drift.
"""

from .contracts import CANDIDATE_STATUSES, CANDIDATE_TYPES
from .receipt_schema import (
    ACTOR_ROLES,
    CONTENT_SECTIONS,
    OPTIONAL_FIELDS as RECEIPT_OPTIONAL_FIELDS,
    OUTCOME_RESULTS,
    RECEIPT_VERSION,
    REQUIRED_FIELDS as RECEIPT_REQUIRED_FIELDS,
)


WRITE_FRONTDOOR_CONTRACT_VERSION = "EMH_WRITE_FRONTDOOR_CONTRACT_V1"

WRITE_ACTIONS = frozenset({
    "create", "revise", "attach_evidence", "reject", "prepare", "approve",
    "ingest",
})

CANDIDATE_REQUEST_FIELDS = {
    "list": frozenset({"project_id", "actor"}),
    "inspect": frozenset({"project_id", "candidate_id", "actor"}),
    "create": frozenset({
        "project_id", "candidate_type", "claim", "claim_domain",
        "evidence_text", "report_id", "source_revision", "sensitivity_hint",
        "confidence", "source_filename", "actor",
    }),
    "revise": frozenset({
        "project_id", "candidate_id", "claim", "claim_domain", "confidence",
        "sensitivity_hint", "actor",
    }),
    "attach_evidence": frozenset({
        "project_id", "candidate_id", "evidence_text", "report_id",
        "source_revision", "sensitivity_hint", "source_filename",
        "attachment_type", "actor",
    }),
    "reject": frozenset({"project_id", "candidate_id", "reason", "actor"}),
    "prepare": frozenset({"project_id", "candidate_id", "actor"}),
    "approve": frozenset({
        "project_id", "candidate_id", "confirm", "candidate_digest_confirm",
        "review_packet_digest_confirm", "approval_note", "actor",
    }),
    "ingest": frozenset({
        "project_id", "candidate_id", "confirm", "candidate_digest_confirm",
        "review_packet_digest_confirm", "approval_note", "actor",
    }),
}

_ACTION_REQUIREMENTS = {
    "list": {"required": (), "at_least_one_of": ()},
    "inspect": {"required": ("candidate_id",), "at_least_one_of": ()},
    "create": {"required": ("claim", "evidence_text"), "at_least_one_of": ()},
    "revise": {
        "required": ("candidate_id",),
        "at_least_one_of": (
            "claim", "claim_domain", "confidence", "sensitivity_hint",
        ),
    },
    "attach_evidence": {
        "required": ("candidate_id", "evidence_text"),
        "at_least_one_of": (),
    },
    "reject": {"required": ("candidate_id", "reason"), "at_least_one_of": ()},
    "prepare": {"required": ("candidate_id",), "at_least_one_of": ()},
    "approve": {"required": ("candidate_id",), "at_least_one_of": ()},
    "ingest": {"required": ("candidate_id",), "at_least_one_of": ()},
}

_ACTION_PURPOSES = {
    "list": "List project-scoped Candidate summaries.",
    "inspect": "Inspect one sanitized Candidate by candidate_id.",
    "create": "Create a Candidate from explicitly authorized inline evidence.",
    "revise": "Revise mutable Candidate metadata and invalidate old review binding.",
    "attach_evidence": "Attach separately gated supporting evidence.",
    "reject": "Reject a Candidate without a Canonical write.",
    "prepare": "Run controlled validation and prepare a human review packet.",
    "approve": "Request the existing approval route; public self-confirmation is not trusted.",
    "ingest": "Compatibility alias for approve; it is not a bypass or separate authority.",
}


def _receipt_example():
    return {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:example",
        "goal_id": "GOAL-EXAMPLE",
        "task_id": None,
        "actor": "CODEX",
        "actor_role": "CONSTRUCTOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CONSTRUCTION_RECORDED"},
        },
        "facts": [{"fact": "Bounded engineering work completed."}],
        "decisions": [],
        "friction": [{"incident": "EXAMPLE_ENGINEERING_FRICTION"}],
        "verification": [],
        "unresolved": [],
        "next_actions": [{"action": "INDEPENDENT_REVIEW"}],
        "constraints": [{"constraint": "NO_DIRECT_CANONICAL_WRITE"}],
        "evidence": [],
        "git": {"before": None, "after": None},
    }


def _candidate_action_contract(action):
    requirements = _ACTION_REQUIREMENTS[action]
    allowed = CANDIDATE_REQUEST_FIELDS[action]
    required = frozenset(requirements["required"])
    return {
        "purpose": _ACTION_PURPOSES[action],
        "effect": "READ_ONLY" if action in ("list", "inspect") else "CONTROLLED_WRITE",
        "availability": (
            "HUMAN_CONFIRMATION_BOUNDARY" if action in ("approve", "ingest")
            else "EXPLICIT_TASK_AUTHORIZATION_REQUIRED"
            if action not in ("list", "inspect") else "READ_ONLY"
        ),
        "required_fields": sorted(required),
        "optional_fields": sorted(allowed - required),
        "allowed_fields": sorted(allowed),
        "at_least_one_of": list(requirements["at_least_one_of"]),
        "forbidden_fields": {
            "rule": "ALL_FIELDS_NOT_LISTED_IN_ALLOWED_FIELDS",
            "examples": ["room_id", "canonical_room_id", "payload", "canonical"],
        },
    }


def build_write_frontdoor_contract():
    """Return a fresh JSON-compatible discovery contract with no runtime state."""
    actions = {
        action: _candidate_action_contract(action)
        for action in (
            "list", "inspect", "create", "revise", "attach_evidence",
            "reject", "prepare", "approve", "ingest",
        )
    }
    receipt_example = _receipt_example()
    return {
        "contract_version": WRITE_FRONTDOOR_CONTRACT_VERSION,
        "tool_identity": {
            "name": "emh_write_contract",
            "purpose": "Discover the controlled EMH write entry before any write call.",
            "read_only": True,
            "requires_project_context": False,
        },
        "intent_routes": {
            "record_engineering_result_or_friction": {
                "tool": "emh_submit_engineering_receipt",
                "priority": "PRIMARY",
                "reason": (
                    "Receipt-first preserves evidence and promotes routine records "
                    "only after the machine contract passes."),
            },
            "inspect_existing_candidate": {
                "tool": "emh_memory_work",
                "action": "inspect",
                "priority": "READ_ONLY",
            },
            "direct_candidate_operation": {
                "tool": "emh_memory_work",
                "priority": "EXCEPTION",
                "requires": ["EXPLICIT_TASK_AUTHORIZATION", "POLICY_ALLOW"],
                "warning": "Do not replace the Receipt-first engineering path.",
            },
        },
        "discovery_sequence": [
            {"step": 1, "tool": "emh_write_contract", "effect": "NONE"},
            {
                "step": 2,
                "tool": "emh_submit_engineering_receipt",
                "when": "record completed, blocked, failed, or friction-bearing engineering work",
            },
            {
                "step": 3,
                "route": "MACHINE_CONTRACT_DIGEST_BOUND_APPROVAL",
                "when": "routine record and delegation_mode is not MANUAL",
            },
            {
                "step": 4,
                "boundary": "HUMAN_REVIEW_AND_DIGEST_BOUND_APPROVAL",
                "when": "delegation_mode is MANUAL or write action is high impact",
            },
        ],
        "receipt_first": {
            "tool": "emh_submit_engineering_receipt",
            "request_shape": {"receipt": receipt_example},
            "receipt_version": RECEIPT_VERSION,
            "required_fields": sorted(RECEIPT_REQUIRED_FIELDS),
            "optional_fields": sorted(RECEIPT_OPTIONAL_FIELDS),
            "content_sections": list(CONTENT_SECTIONS),
            "actor_roles": sorted(ACTOR_ROLES),
            "outcome_results": sorted(OUTCOME_RESULTS),
            "forbidden_fields": {
                "rule": "ALL_FIELDS_NOT_LISTED_IN_REQUIRED_OR_OPTIONAL_FIELDS",
                "explicit_examples": ["room_id", "canonical_room_id"],
            },
            "result_meaning": {
                "REVIEW_REQUIRED": "MANUAL or high-impact boundary; no Canonical effect.",
                "ACCEPTED": (
                    "Routine record committed by EMH_MACHINE_CONTRACT, or an "
                    "idempotent approved fact already exists."),
                "CONFLICT": "Stop; do not overwrite baseline, Git, or identity conflict.",
                "REJECTED": "Contract, project, sensitivity, policy, or prepare gate rejected.",
                "RETRYABLE_ERROR": "Transport friction; no ingestion terminal state formed.",
            },
        },
        "global_governance_route": {
            "availability": "LOCAL_CLI_ONLY",
            "command_option": "--submission-scope GLOBAL_GOVERNANCE",
            "mcp_available": False,
            "room_resolution": "CANONICAL_GLOBAL_ROOM",
            "caller_may_select_room": False,
            "authority_scope": "GLOBAL",
            "requires_human_confirmation": True,
            "machine_auto_promotion": False,
            "canonical_effect_before_approval": "NONE",
        },
        "candidate_route": {
            "tool": "emh_memory_work",
            "wire_request_shape": {"action": "create", "request": {}},
            "wire_actions": list(actions),
            "actions": actions,
            "candidate_types": list(CANDIDATE_TYPES),
            "candidate_statuses": list(CANDIDATE_STATUSES),
            "correct_example": {
                "action": "create",
                "request": {
                    "project_id": "project:example",
                    "candidate_type": "INCIDENT",
                    "claim": "A bounded engineering friction was observed.",
                    "claim_domain": "RUNTIME",
                    "evidence_text": "Exact sanitized evidence for review.",
                },
            },
            "incorrect_examples": [
                {
                    "request": {"action": "candidate.create", "request": {}},
                    "reason": "Wire actions are unprefixed; candidate.create is a policy name.",
                },
                {
                    "request": {"action": "create", "request": {"room_id": "ROOM-..."}},
                    "reason": "Caller-selected Room and unknown fields are forbidden.",
                },
                {
                    "request": {"action": "approve", "request": {"confirm": True}},
                    "reason": "Public caller confirmation cannot satisfy trusted human approval.",
                },
            ],
        },
        "relation_confirmation_route": {
            "prepare_and_commit_tool": "emh_relation_work",
            "local_confirmation_command": (
                "emh relation confirm-local <operation_id> "
                "--review-packet-digest-confirm <digest> --approved-by <local_actor>"),
            "high_impact_relations": [
                "SUPERSEDES", "CONTRADICTS", "RESOLVES", "TRIGGERED_BY",
                "INVALIDATES",
            ],
            "confirmation_properties": [
                "OPERATION_BOUND", "ONE_SHOT", "TTL_BOUND", "AUDITABLE",
            ],
            "public_confirm_fields_issue_confirmation": False,
        },
        "lifecycle": {
            "receipt_flow": [
                "ENGINEERING_FACT_RECEIPT_V1", "RECEIPT_GATEWAY", "CANDIDATE",
                "READY_FOR_REVIEW", "MACHINE_CONTRACT_APPROVAL",
                "CANONICAL_COMMIT", "READBACK",
            ],
            "candidate_statuses": list(CANDIDATE_STATUSES),
            "status_notes": {
                "DETECTED": "Candidate exists; no Canonical effect.",
                "PREPARED": "Internal controlled transition; not an Agent success claim.",
                "READY_FOR_REVIEW": (
                    "Machine contract passed; routine Receipt flow may immediately "
                    "promote it, while MANUAL/high-impact routes stop here."),
                "APPROVED": "Trusted approval completed and canonical_refs record the effect.",
                "REJECTED": "Terminal rejection with no Canonical write.",
                "STALE": "Old review binding is invalid and cannot be reused.",
                "FAILED": "Controlled prepare/approval failed; no success may be inferred.",
            },
            "not_candidate_statuses": ["DRAFT", "CANONICAL"],
        },
        "security_boundaries": {
            "agent_is_canonical_writer": False,
            "receipt_is_canonical_memory": False,
            "unconditional_auto_approve": False,
            "routine_receipt_machine_promotion": True,
            "machine_approver": "EMH_MACHINE_CONTRACT",
            "caller_may_select_room": False,
            "caller_confirm_or_public_digests_are_trusted_approval": False,
            "tool_visibility_grants_write_authority": False,
            "server_actor_identity_is_fixed": True,
            "secrets_allowed_in_receipt_or_candidate": False,
        },
        "architecture_invariants": {
            "ROUTINE_RECORD_PIPELINE_NON_BLOCKING": (
                "Routine append-only engineering recording is a default authorized "
                "capability of EMH. Future authorization, confirmation, security, "
                "policy or governance mechanisms MUST NOT make per-record human "
                "approval a prerequisite for routine engineering memory ingestion."),
            "security_scope": [
                "DESTRUCTIVE_MUTATION", "AUTHORITY_CHANGE",
                "HIGH_IMPACT_RELATION",
            ],
            "future_approval_systems_inside_routine_record_path": False,
        },
        "repair_record": {
            "authority": "NON_CANONICAL_IMPLEMENTATION_EVIDENCE",
            "incident": {
                "id": "EMH_WRITE_FRONTDOOR_CONTRACT_DISCOVERY_FRICTION",
                "observed": (
                    "MCP-only callers could see emh_memory_work but not its exact "
                    "action/request contract."
                ),
                "cause": "CAPABILITY_EXISTS_CONTRACT_HIDDEN",
                "repair": "TOOLS_LIST_VISIBLE_READ_ONLY_WRITE_CONTRACT",
            },
            "decision": {
                "id": "EMH_EXTERNAL_TOOL_CONTRACT_VISIBILITY_POLICY",
                "rule": (
                    "Every core AI-callable capability must expose a Front Door "
                    "Contract and must not depend on source-code guessing."
                ),
            },
            "canonical_effect": "NONE",
        },
    }
