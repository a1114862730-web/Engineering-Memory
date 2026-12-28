"""Machine-readable EMH write front door contract.

This module exposes existing Receipt Gateway and Candidate workflow contracts;
it does not grant authority, mutate lifecycle state, or write Canonical data.
The candidate request-field registry is shared with the orchestrator so the
public discovery surface and closed-field validation cannot drift.
"""

from .contracts import (
    CANDIDATE_STATUSES,
    CANDIDATE_TYPES,
    CURRENT_CONTEXT_LANE_STATES,
    CURRENT_CONTEXT_PROJECTION_READABLE_FIELDS,
    LEGACY_RECEIPT_SEMANTIC_OVERRIDES,
    MAINLINE_NAVIGATION_REQUIRED_FIELDS,
    RECEIPT_SEMANTIC_PROFILES,
    RECEIPT_SEMANTIC_PROFILE_VERSION,
    UNKNOWN_RECEIPT_SEMANTIC_PROFILE,
    receipt_semantic_contract,
)
from .receipt_schema import (
    ACTOR_ROLES,
    CONTENT_SECTIONS,
    OPTIONAL_FIELDS as RECEIPT_OPTIONAL_FIELDS,
    OUTCOME_RESULTS,
    RECEIPT_VERSION,
    REQUIRED_FIELDS as RECEIPT_REQUIRED_FIELDS,
)
from .receipt_producer import (
    GIT_EVIDENCE_MODES,
    MACHINE_OWNED_FIELDS,
    PRODUCER_INPUT_VERSION,
    PRODUCER_OPTIONAL_FIELDS,
    PRODUCER_REQUIRED_FIELDS,
)


WRITE_FRONTDOOR_CONTRACT_VERSION = "EMH_WRITE_FRONTDOOR_CONTRACT_V1"
WRITE_CONTRACT_SECTIONS = (
    "FULL", "INDEX", "ONBOARDING", "RECEIPT_FIRST", "RECEIPT_PRODUCER",
    "GIT", "CANDIDATE", "RELATION", "SECURITY", "EPISTEMIC", "PROTOCOL",
)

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


_EXECUTOR_GUIDANCE = (
    "Use the enabled, registered ID of the actual executor. Check emh_actor_context "
    "for your own ID only when you did the work. Never guess a model name or borrow an ID."
)


def _receipt_example(example_actor):
    return {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:example",
        "goal_id": "GOAL-EXAMPLE",
        "task_id": None,
        "actor": example_actor,
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": None, "starting_state": {}},
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CONSTRUCTION_RECORDED"},
        },
        "facts": [{"fact": "Bounded engineering work completed."}],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": [{"action": "INDEPENDENT_REVIEW"}],
        "constraints": [{"constraint": "NO_DIRECT_CANONICAL_WRITE"}],
        "evidence": [],
        "git": {"before": None, "after": None},
    }


def _producer_input_example(example_actor):
    return {
        "producer_input_version": PRODUCER_INPUT_VERSION,
        "project_id": "project:example",
        "goal_id": "GOAL-EXAMPLE",
        "task_id": "TASK-EXAMPLE",
        "executor": {"actor": example_actor, "actor_role": "CONSTRUCTOR"},
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "CONSTRUCTION_RECORDED"},
        },
        "facts": [{"fact": "Bounded engineering work completed."}],
        "decisions": [],
        "friction": [],
        "verification": [],
        "unresolved": [],
        "next_actions": [],
        "constraints": [],
        "evidence": [],
        "git_evidence_mode": "NOT_APPLICABLE",
        "submission_key": "example-persist-once-8c17f360",
    }


def _receipt_response_examples(query_version):
    """Selected fields from structuredContent, without any caller data."""
    accepted = {
        "receipt_gateway_version": "EMH_RECEIPT_GATEWAY_V1",
        "transport_status": "OK", "ingestion_status": "ACCEPTED",
        "reason_code": "MACHINE_CONTRACT_COMMITTED",
        "canonical_effect": "CANONICAL_COMMITTED",
    }
    rejected = {
        "transport_status": "OK", "ingestion_status": "REJECTED",
        "reason_code": "UNKNOWN_PRODUCER_FIELD", "canonical_effect": "NONE",
    }
    resolved = {"receipt_result_query_version": query_version, "query_status": "RESOLVED"}
    return {
        "submit_accepted": accepted,
        "submit_rejected": rejected,
        "status_only_resolved": {**resolved, "result": dict(accepted)},
        "status_only_resolved_rejection": {**resolved, "result": dict(rejected)},
        "status_only_pending": {
            "receipt_result_query_version": query_version, "query_status": "PENDING",
            "result": {"result_state": "UNRESOLVED", "reason_code": "RECEIPT_RESULT_NOT_FOUND",
                       "automatic_retry": False},
        },
    }


def _receipt_producer_contract(example_actor):
    return {
        "input_version": PRODUCER_INPUT_VERSION,
        "same_tool": "emh_submit_engineering_receipt",
        "result_confirmation": {
            "version": "EMH_RECEIPT_RESULT_QUERY_V1",
            "examples_section": "RECEIPT_PRODUCER",
            "request": {"receipt": "UNCHANGED_ORIGINAL_INPUT", "status_only": True},
            "read_only": True,
            "response": {"receipt_result_query_version": "EMH_RECEIPT_RESULT_QUERY_V1",
                         "query_status": "RESOLVED_OR_PENDING", "result": "ORIGINAL_RESULT_OR_OBSERVATION"},
            "identity": "AUTHENTICATED_ACTOR_PROJECT_AND_FULL_RECEIPT_OR_KEYED_PRODUCER",
            "resubmit": False,
            "live_reply": "BOUNDED_PROCESS_LOCAL_ORIGINAL_RESULT",
            "after_restart": "EXISTING_RECEIPT_AND_VERIFIED_COMMIT_EVIDENCE",
            "missing_result": "NOT_PROOF_OF_NO_EFFECT",
        },
        "request_shape": {"receipt": _producer_input_example(example_actor)},
        "required_fields": sorted(PRODUCER_REQUIRED_FIELDS),
        "optional_fields": sorted(PRODUCER_OPTIONAL_FIELDS),
        "submission_key_semantics": {
            "create": "CREATE_AND_PERSIST_BEFORE_FIRST_ATTEMPT",
            "retry": "REUSE_SAME_KEY_AND_ALL_CALLER_FIELDS",
            "scope": "AUTHENTICATED_MCP_ACTOR_PROJECT_PRODUCER_OPERATION",
            "unkeyed": "EXACT_RECEIPT_CONTENT_PROTECTION_ONLY",
            "live_owner": "IN_PROGRESS_NO_LEASE_TAKEOVER",
        },
        "actor_roles": sorted(ACTOR_ROLES),
        "outcome_values": sorted(OUTCOME_RESULTS),
        "closed_input": True,
        "unknown_fields": "REJECTED",
        "machine_owned_fields": sorted(MACHINE_OWNED_FIELDS),
        "machine_owned_nested_fields": [
            "baseline.revision", "git.before", "git.after",
        ],
        "git_evidence_modes": sorted(GIT_EVIDENCE_MODES),
        "canonical_revision_source": "FRESH_PROJECT_CANONICAL_ON_COMPILE_REUSED_FOR_KEYED_RETRY",
        "git_root_source": "VALIDATED_REGISTERED_PROJECT_WORKTREE",
        "working_dir_semantics": {
            "required": False,
            "role": "LOCATOR_ONLY",
            "normalization": "CONCRETE_GIT_WORKTREE_ROOT",
            "membership_authority": "REGISTERED_PROJECT_REPOSITORY_IDENTITY",
            "gateway_revalidation": True,
            "requires_git_evidence_mode": "CURRENT_PROJECT_STATE",
        },
        "executor_source": "producer_input.executor",
        "transport_actor_source": "AUTHENTICATED_MCP_CONTEXT",
        "transport_actor_rewrites_executor": False,
        "compiled_receipt_immutable_for_submit_call": True,
        "automatic_fact_rewriting": False,
        "automatic_conflict_retry": False,
        "new_candidate_state": False,
        "new_human_approval": False,
        "failure": {
            "before_candidate": True,
            "candidate_id": None,
            "canonical_effect": "NONE",
            "diagnostic_fields": ["field_path", "rule_id"],
            "raw_value_returned": False,
        },
    }


def _receipt_semantics_contract():
    return {
        "profile_version": RECEIPT_SEMANTIC_PROFILE_VERSION,
        "classification_rule": "EXACT_RECEIPT_TYPE_PROFILE",
        "mapping": {
            receipt_type: receipt_semantic_contract(profile)
            for receipt_type, profile in sorted(
                RECEIPT_SEMANTIC_PROFILES.items())
        },
        "unknown_fallback": {
            "receipt_type": "UNKNOWN_OR_UNMAPPED",
            **receipt_semantic_contract(UNKNOWN_RECEIPT_SEMANTIC_PROFILE),
            "rule": "EXPLICIT_HISTORY_FALLBACK_NEVER_TASK_CLOSEOUT",
            "recording_allowed": True,
            "authority_escalation": False,
            "task_closeout_semantics": False,
            "incident_semantics": False,
            "policy_semantics": False,
        },
        "rules": {
            "responsibility": "IDENTITY_BOUNDARY_AND_ELIGIBILITY_ONLY",
            "downstream_autonomy": [
                "RECALL_RANKING", "BUDGET_COMPARTMENTS",
                "CURRENT_CONTEXT_CURRENTNESS", "GOAL_LIFECYCLE_PROJECTION",
            ],
            "true_closeout": "ONLY_GOAL_CLOSEOUT",
            "incident": (
                "INCIDENT_HISTORY and ENGINEERING_USAGE_FRICTION map to "
                "INCIDENT -> MEMORY/EVENT -> INCIDENT/HISTORY recall."),
            "runtime_observation": (
                "RUNTIME_ACCEPTANCE, SELF_USAGE_TEST and VERIFICATION map to "
                "RUNTIME_OBSERVATION -> MEMORY/FACT."),
            "historical_current_context": (
                "Retrospective records are not current merely because they are "
                "latest. CONDITIONAL profiles require explicit structured "
                "current-state evidence and downstream lifecycle judgment."),
            "failure_compatibility": (
                "For known mapped non-closeout receipt types, FAILED, BLOCKED "
                "and EVIDENCE_GAP outcomes map to INCIDENT. Unknown types stay "
                "on the neutral fallback."),
        },
        "current_context_navigation": {
            "explicit_mainline_receipt_type": "MAINLINE_NAVIGATION",
            "mainline_change_authority": (
                "ONLY_VALID_EXPLICIT_MAINLINE_NAVIGATION"),
            "required_resulting_state_fields": list(
                MAINLINE_NAVIGATION_REQUIRED_FIELDS),
            "lane_state": {
                "source_path": "outcome.resulting_state.lane_state",
                "allowed_values": list(CURRENT_CONTEXT_LANE_STATES),
                "explicit_only": True,
                "inference_forbidden_from": [
                    "blocker_class", "friction_owner", "goal_id",
                    "goal_name", "free_text",
                ],
            },
            "selection_precedence": [
                "EXPLICIT_MAINLINE_NAVIGATION",
                "LEGACY_SELECTION_FALLBACK_WHEN_NO_VALID_EXPLICIT_ANCHOR",
            ],
            "ordinary_receipt_effect": (
                "ENGINEERING_FACT_ONLY_NO_EXPLICIT_MAINLINE_OVERRIDE"),
            "legacy_direct_goal_id_fallback": {
                "allowed_when_no_explicit_mainline_anchor": True,
                "allowed_to_override_explicit_anchor": False,
            },
            "projection_readable_fields": list(
                CURRENT_CONTEXT_PROJECTION_READABLE_FIELDS),
            "parallel_lane_fields": [
                "goal_id", "lane_state", "current_phase", "next_action",
                "blockers", "source_ref",
            ],
            "historical_lane_backfill": False,
            "scheduler_or_priority_semantics": False,
        },
        "read_time_compatibility": {
            entity_id: {
                "reinterpret_as_receipt_type": receipt_type,
                "mutation": "NONE",
            }
            for entity_id, receipt_type in sorted(
                LEGACY_RECEIPT_SEMANTIC_OVERRIDES.items())
        },
    }


def _observation_binding_contract():
    return {
        "purpose": (
            "Bind version/runtime-specific observations to occurrence time "
            "and target."),
        "source_of_truth": "receipt.extensions.observation",
        "derived_recall_view": "claim header derived one-way by ReceiptGateway",
        "existing_identity": {
            "observer": "receipt.actor + provenance",
            "captured_at": "provenance.captured_at",
        },
        "extension": {
            "observed_at": {
                "type": "RFC3339 timestamp",
                "meaning": "fact occurrence or observation time",
            },
            "target": {"type": "non-empty bounded string"},
            "target_revision": {
                "type": "string_or_null",
                "vocabulary": "OPEN",
            },
        },
        "required_for": [
            "RUNTIME_ACCEPTANCE",
            "INCIDENT_HISTORY",
            "ENGINEERING_USAGE_FRICTION",
            "VERIFICATION",
            "SELF_USAGE_TEST",
        ],
        "recommended_for": ["READ_ONLY_INVESTIGATION", "READ_ONLY_REVIEW"],
        "not_required_for": [
            "CONSTRUCTION", "FIX", "TASK_ADMISSION", "TASK_COMPLETED",
            "TASK_EXECUTION_RECEIPT", "GOAL_CLOSEOUT", "ARCHITECTURE_DESIGN",
            "ARCHITECTURE_RED_TEAM", "GOAL_TREE_RECONCILIATION",
            "POLICY_RECONCILIATION", "UNKNOWN_OR_UNMAPPED",
        ],
        "mcp_transport_identity": {
            "actor": "WEB_CHATGPT",
            "actor_role": "ORCHESTRATOR",
            "mismatch": "ACTOR_IDENTITY_CONFLICT",
            "rewrite": False,
            "scope": "MCP_ONLY",
        },
        "mcp_transport_identity_status": (
            "RETIRED_FIXED_IDENTITY_COMPATIBILITY_EXAMPLE"),
        "mcp_authenticated_transport_actor": {
            "source": "OPAQUE_LOCAL_BEARER_CREDENTIAL",
            "resolution": "credential_to_registered_actor_id",
            "credential_storage": "SALTED_SHA256_VERIFIER_ONLY",
            "caller_actor_string_trusted": False,
            "membership_required_for_project_scope": True,
            "separate_from_receipt_executor": True,
            "credential_in_receipt_or_audit": False,
        },
        "rules": [
            "observed_at and captured_at are distinct clocks and must not substitute for each other",
            "captured_at is machine generated and cannot be caller overridden",
            "target_revision vocabulary is open",
            "observation metadata does not elevate authority",
            "unknown receipt types remain recordable without mandatory observation registration",
        ],
    }


def _git_contract():
    return {
        "shape": {
            "git": {
                "required": True,
                "type": "object",
                "allowed_fields": ["before", "after"],
                "closed": True,
            },
            "before": {
                "type": "object_or_null",
                "object_schema": "BOUNDED_JSON_OBJECT_OPEN_FIELDS",
                "gateway_machine_checked_fields": [],
                "semantics": (
                    "Optional pre-work or historical worktree evidence; it is not "
                    "the submission-time HEAD guard."
                ),
            },
            "after": {
                "type": "object_or_null",
                "object_schema": "BOUNDED_JSON_OBJECT_OPEN_FIELDS",
                "receipt_producer_fields": {
                    "head": "git rev-parse HEAD",
                    "status_porcelain": (
                        "git status --porcelain=v1 --untracked-files=all as a list"
                    ),
                },
                "gateway_machine_checked_fields": ["head"],
                "head_semantics": "SUBMISSION_TIME_HEAD_GUARD",
            },
        },
        "nullability": {
            "read_only_reviewer": {
                "actor_role": "READ_ONLY_REVIEWER",
                "required_value": {"before": None, "after": None},
                "non_null_result": "ROLE_GIT_CONFLICT",
            },
            "not_applicable": {
                "required_value": {"before": None, "after": None},
                "git_verification": {
                    "status": "NOT_APPLICABLE",
                    "machine_checked": False,
                },
                "examples": ["DESIGN_WITH_NO_GIT_GUARD", "NO_GIT_CHANGE_OR_CLAIM"],
            },
            "non_null_git_claim": {
                "rule": "git.after.head is required for a machine-checkable Git claim",
                "missing_after_head": {
                    "status": "EVIDENCE_GAP",
                    "reason_code": "GIT_AFTER_HEAD_REQUIRED",
                },
            },
        },
        "required_when": {
            "receipt_schema_by_receipt_type": "NO_NON_NULL_CONDITIONAL_REQUIREMENT",
            "receipt_producer_non_read_only": {
                "before": None,
                "after_required": True,
                "after_fields": ["head", "status_porcelain"],
            },
            "construction_with_git_change_or_git_closeout": {
                "machine_checkable_guard": "git.after.head",
                "current_head_required": True,
                "before_object_required_by_schema": False,
                "branch_required": False,
                "clean_or_dirty_field_required": False,
            },
            "no_git_change_or_no_authorized_current_guard": {
                "value": {"before": None, "after": None},
                "result": "NOT_APPLICABLE",
            },
        },
        "guards": {
            "head_consistency": {
                "receipt_field": "git.after.head",
                "runtime_fact": (
                    "git rev-parse HEAD from the exactly one registered project Git root"
                ),
                "stage": "BEFORE_POLICY_EVALUATION_AND_CANDIDATE_INTAKE",
                "comparison": "TRIMMED_CASE_INSENSITIVE_EQUALITY",
                "match_status": "VERIFIED",
                "mismatch": {
                    "git_verification_status": "CONFLICT",
                    "git_verification_reason_code": "GIT_HEAD_MISMATCH",
                    "gateway_ingestion_status": "CONFLICT",
                    "gateway_reason_code": "GIT_EVIDENCE_CONFLICT",
                    "candidate_created": False,
                    "machine_contract_promotion_continues": False,
                },
            },
        },
        "states": {
            "dirty": {
                "after": {
                    "head": "<current HEAD>",
                    "status_porcelain": ["<non-empty porcelain-v1 line>"],
                },
                "status_porcelain_machine_checked_by_gateway": False,
            },
            "clean": {
                "after": {"head": "<current HEAD>", "status_porcelain": []},
                "status_porcelain_machine_checked_by_gateway": False,
            },
            "no_commit": {
                "dedicated_field": False,
                "encoding": (
                    "Use the current HEAD guard and status_porcelain; do not claim a "
                    "commit that did not occur."
                ),
            },
            "committed": {
                "dedicated_field": False,
                "encoding": (
                    "git.after.head is the current submission-time commit; place "
                    "historical commit provenance in evidence[]."
                ),
            },
            "branch": {
                "dedicated_field": False,
                "required": False,
                "machine_checked_by_gateway": False,
            },
        },
        "routine_machine_contract": {
            "machine_approver": "EMH_MACHINE_CONTRACT",
            "git_gate_required": True,
            "satisfying_git_verification_statuses": [
                "VERIFIED", "NOT_APPLICABLE",
            ],
            "evidence_gap_behavior": {
                "candidate_status": "READY_FOR_REVIEW",
                "ingestion_status": "REVIEW_REQUIRED",
                "machine_contract_promotion": False,
            },
            "routine_per_record_human_confirmation_required": False,
            "all_machine_contract_gates_must_pass": True,
        },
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
        "at_least_one_of": list(requirements["at_least_one_of"]),
        "forbidden_fields": {
            "rule": "ALL_FIELDS_NOT_LISTED_IN_REQUIRED_OR_OPTIONAL_FIELDS",
            "examples": ["room_id", "canonical_room_id", "payload", "canonical"],
        },
    }


def _onboarding_contract(*, detailed=True):
    contract = {
        "contract_version": "EMH_GENERIC_AI_ONBOARDING_V1",
        "lifecycle": [
            "EMH_LOCATE", "SELF_DISCOVER", "CAPABILITY_CHECK",
            "ACTOR_RESOLVE_OR_REGISTER", "PROJECT_DISCOVER",
            "PROJECT_BINDING", "TRANSPORT_CONFIG",
            "SECRET_INJECTION_BOUNDARY", "RELOAD_IF_REQUIRED",
            "AUTH_PROBE", "BOOTSTRAP", "WRITE_CONTRACT",
            "REAL_ACCEPTANCE", "READY",
        ],
        "responsibilities": {
            "AI": [
                "EMH_LOCATE", "SELF_DISCOVER", "CAPABILITY_CHECK",
                "PROJECT_DISCOVER", "TRANSPORT_CONFIG", "AUTH_PROBE",
                "BOOTSTRAP", "WRITE_CONTRACT", "REAL_ACCEPTANCE",
                "CHECK_CLIENT_VISIBLE_TOOL_SCHEMA",
                "COMPARE_CLIENT_SCHEMA_TO_SERVER_TOOLS_LIST",
                "FAIL_CLOSED_ON_SCHEMA_MISMATCH",
                "REPORT_REQUIRED_SCHEMA_REFRESH_CLASS",
                "DO_NOT_GUESS_UNDECLARED_PARAMETERS",
            ],
            "OWNER": [
                "ACTOR_REGISTRATION_AUTHORIZATION",
                "PROJECT_BINDING_AUTHORIZATION", "SECRET_INJECTION",
                "CLIENT_RELOAD_APPROVAL_WHEN_REQUIRED",
                "CLIENT_ADAPTER_OR_HOST_RELOAD_WHEN_REQUIRED",
            ],
            "EMH": [
                "STABLE_DISCOVERY_ENTRY", "NON_SECRET_LOCATOR_FACTS",
                "IDENTITY_AUTHENTICATION", "MEMBERSHIP_ENFORCEMENT",
                "PROJECT_RESOLUTION", "DIAGNOSTIC_RESPONSES",
                "BOOTSTRAP_RECALL_RECEIPT_FRONT_DOOR",
                "PUBLISH_CURRENT_TOOLS_LIST",
                "MACHINE_READABLE_SCHEMA_LIFECYCLE_CONTRACT",
                "DO_NOT_ASSERT_NEW_CONVERSATION_REFRESHES_SCHEMA",
            ],
            "CLIENT_ADAPTER": [
                "MACHINE_LEVEL_DISCOVERY_INVOCATION",
                "MCP_CAPABILITY_DECLARATION", "USER_OWNED_CONFIG_LOCATION",
                "SECRET_CARRIER_MECHANISM", "RELOAD_SEMANTICS",
                "TOOL_NAMESPACE_BEHAVIOR", "TOOL_SCHEMA_REFRESH_SEMANTICS",
            ],
        },
        "discovery": {
            "step": "EMH_LOCATE",
            "cli_command": "emh discover --json",
            "machine_readable": True,
            "locator_semantics": "STANDARD_USER_CONFIG_HOME",
            "published_by": "MCP_GATEWAY_RESIDENT_STARTUP",
            "source_of_truth": "CURRENT_GATEWAY_RUNTIME_CONFIGURATION",
            "requires_repository_path": False,
            "requires_project_path": False,
            "requires_project_id": False,
            "embeds_project_membership": False,
            "contains_secret_material": False,
            "endpoint_is_deployment_fact_not_protocol_semantics": True,
            "next_step": "emh_project_discover",
        },
        "auth_probe": {
            "tool": "emh_actor_context",
            "mandatory_before": "BOOTSTRAP",
            "tools_list_establishes_authentication": False,
            "tool_visibility_establishes_onboarding_success": False,
            "pass_conditions": {
                "result.actor.registered": True,
                "result.actor.onboarding_status": "ENABLED",
                "result.actor.actor_id": "EXPECTED_ACTOR_ID",
                "transport_authentication": "VALID",
            },
            "write_allowed_after_failure": False,
        },
        "diagnostics": {
            "MCP_UNREACHABLE": {
                "owner": "CLIENT_ADAPTER",
                "action": "VERIFY_DISCOVERED_ENDPOINT_AND_RUNTIME",
            },
            "ACTOR_CREDENTIAL_REQUIRED": {"action": "OWNER_SECRET_INJECTION"},
            "ACTOR_CREDENTIAL_INVALID": {
                "action": "VERIFY_CARRIER_OR_ROTATE_CREDENTIAL_AND_RELOAD_IF_REQUIRED",
            },
            "ACTOR_DISABLED": {"action": "OWNER_ENABLE_ACTOR"},
            "ACTOR_NOT_BOUND": {
                "contract_meaning": "ACTOR_NOT_MEMBER",
                "action": "OWNER_BIND_ACTOR_TO_PROJECT",
            },
            "PROJECT_NOT_FOUND": {
                "action": "PROJECT_DISCOVER_OR_OWNER_REGISTER_PROJECT",
            },
            "SECRET_BLOCKED": {
                "diagnostic_fields": ["field_path", "rule_id"],
                "raw_value_returned": False,
                "matched_substring_returned": False,
                "credential_returned": False,
            },
            "CLIENT_SCHEMA_REFRESH_REQUIRED": {
                "owner": "OWNER",
                "action": "APPLY_SCHEMA_REFRESH_DECISION_AND_RECHECK",
                "gateway_restart_required_when_server_raw_schema_current": False,
            },
        },
        "receipt_producer_preflight": {
            "sanitize_before_submit": True,
            "machine_local_absolute_paths_allowed": False,
            "portable_path_examples": [
                "$CLIENT_HOME/config.yml", "<USER_HOME>/.client/config.yml",
                "<PROJECT_ROOT>/relative/path",
            ],
            "secret_blocked_is_not_a_discovery_strategy": True,
        },
        "secret_injection": {
            "LOCAL_ENV_CARRIER": {
                "applicable_to": ["LOCAL_AI", "SELF_HOSTED_AI"],
                "config_stores_env_reference_only": True,
                "owner_injects_secret": True,
                "ai_reads_secret_value": False,
                "reload_may_be_required": True,
            },
            "HOST_UI_SECRET": {
                "applicable_to": ["HOSTED_AI", "HOST_CONNECTOR"],
                "trusted_host_ui_or_secret_mechanism": True,
                "emh_authorization_protocol": "BEARER",
                "credential_in_prompt_config_report_or_git": False,
                "host_ui_implementation_in_scope": False,
            },
        },
        "reload": {
            "vocabulary": ["RELOAD_NOT_REQUIRED", "RELOAD_REQUIRED"],
            "reasons": [
                "SECRET_INJECTED_AFTER_CLIENT_START",
                "TRANSPORT_CONFIGURATION_CHANGED",
                "SERVER_TOOL_SCHEMA_CHANGED_WITHOUT_LIVE_SCHEMA_REFRESH",
            ],
            "client_adapter_supplies_hint": True,
            "emh_hardcodes_client_restart_commands": False,
            "client_reload_is_owner_action": True,
            "gateway_restart_required_when_server_raw_schema_current": False,
            "credential_change_required_for_schema_refresh": False,
        },
        "tool_schema_lifecycle": {
            "source_of_truth": "CURRENT_MCP_SERVER_TOOLS_LIST",
            "registration_scope": {
                "client_adapter_defined": True,
                "possible_scopes": [
                    "PER_TOOLS_LIST_CALL", "TRANSPORT_CONNECTION",
                    "ADAPTER_PLUGIN_INSTANCE", "HOST_PROCESS", "SESSION",
                ],
            },
            "fresh_conversation_proves_fresh_schema": False,
            "schema_refresh_triggers": [
                "TOOLS_LIST_CHANGED_NOTIFICATION", "MCP_TRANSPORT_RECONNECT",
                "CLIENT_ADAPTER_RELOAD", "CLIENT_HOST_PROCESS_RELOAD",
            ],
            "schema_change_acceptance": {
                "compare_client_visible_schema_to_current_server_tools_list": True,
            },
            "fresh_session": {
                "sufficient_when": [
                    "SCHEMA_REGISTRATION_SCOPE_IS_SESSION",
                    "ADAPTER_FETCHES_TOOLS_LIST_FOR_EVERY_SESSION",
                ],
                "insufficient_when": {
                    "registration_scope": [
                        "ADAPTER_PLUGIN_INSTANCE", "HOST_PROCESS"],
                    "and_no_refresh_event": [
                        "TOOLS_LIST_CHANGED_NOTIFICATION",
                        "MCP_TRANSPORT_RECONNECT",
                    ],
                },
            },
            "schema_refresh_decision": {
                "server_schema_current_client_schema_current": {
                    "action": "RELOAD_NOT_REQUIRED"},
                "server_schema_current_client_schema_stale_tools_list_changed_"
                "supported_and_received": {"action": "RELOAD_NOT_REQUIRED"},
                "server_schema_current_client_schema_stale_transport_reconnect_"
                "available": {"action": "MCP_TRANSPORT_RECONNECT"},
                "server_schema_current_client_schema_stale_process_registry": {
                    "action": "CLIENT_HOST_PROCESS_RELOAD"},
                "static_client_tool_descriptor": {
                    "action": "REGENERATE_OR_REFRESH_CLIENT_DESCRIPTOR"},
                "server_raw_schema_stale": {"action": "SERVER_SCHEMA_REPAIR"},
            },
        },
        "client_adapter_descriptor": {
            "form": "DOCUMENTED_DESCRIPTOR_NOT_CODE_REGISTRY",
            "fields": [
                "client", "emh_discovery_method", "mcp_transport",
                "config_layer", "secret_carrier", "reload_semantics",
                "tool_namespace", "self_discovery_hint",
                "tool_schema_registration_scope",
                "tool_schema_refresh_events",
                "fresh_session_refreshes_tool_schema",
                "server_schema_change_reload_semantics",
            ],
            "deepseek_harness_example": {
                "client": "DeepSeek Harness",
                "emh_discovery_method": "STANDARD_USER_CONFIG_EMH_LOCATOR",
                "mcp_transport": "streamable-http",
                "config_layer": "user-owned Cordis patch",
                "secret_carrier": "LOCAL_ENV_CARRIER",
                "reload_semantics": (
                    "RELOAD_REQUIRED when env is injected after process start or "
                    "server schema changes without a live refresh event"),
                "tool_namespace": "mcp__<serverName>__<tool>",
                "self_discovery_hint": "read the standard per-user EMH locator",
                "tool_schema_registration_scope": (
                    "HOST_PROCESS_OR_PLUGIN_INSTANCE"),
                "tool_schema_refresh_events": [
                    "TOOLS_LIST_CHANGED_NOTIFICATION", "MCP_TRANSPORT_RECONNECT",
                ],
                "fresh_session_refreshes_tool_schema": False,
                "server_schema_change_reload_semantics": (
                    "RELOAD_REQUIRED_WHEN_NO_LIST_CHANGED_OR_RECONNECT_OCCURRED"),
            },
        },
        "credential_owner_actions": {
            "ISSUE": "actor register",
            "ROTATE_OR_RENEW": "actor rotate-credential",
            "REVOKE_ACCESS": "actor disable",
            "RESTORE_ACCESS": "actor enable",
            "new_aliases_added": False,
        },
    }
    if detailed:
        return contract

    task_responsibilities = {
        "AI": {
            "CHECK_CLIENT_VISIBLE_TOOL_SCHEMA",
            "COMPARE_CLIENT_SCHEMA_TO_SERVER_TOOLS_LIST",
            "FAIL_CLOSED_ON_SCHEMA_MISMATCH",
            "REPORT_REQUIRED_SCHEMA_REFRESH_CLASS",
            "DO_NOT_GUESS_UNDECLARED_PARAMETERS",
        },
        "OWNER": {"CLIENT_ADAPTER_OR_HOST_RELOAD_WHEN_REQUIRED"},
        "EMH": {
            "PUBLISH_CURRENT_TOOLS_LIST",
            "MACHINE_READABLE_SCHEMA_LIFECYCLE_CONTRACT",
            "DO_NOT_ASSERT_NEW_CONVERSATION_REFRESHES_SCHEMA",
        },
        "CLIENT_ADAPTER": {"TOOL_SCHEMA_REFRESH_SEMANTICS"},
    }
    for owner, values in task_responsibilities.items():
        contract["responsibilities"][owner] = [
            value for value in contract["responsibilities"][owner]
            if value not in values]
    contract["diagnostics"].pop("CLIENT_SCHEMA_REFRESH_REQUIRED")
    contract["reload"] = {
        "vocabulary": ["RELOAD_NOT_REQUIRED", "RELOAD_REQUIRED"],
        "reasons": list(contract["reload"]["reasons"]),
        "client_adapter_supplies_hint": True,
        "emh_hardcodes_client_restart_commands": False,
        "detail_section": "ONBOARDING",
    }
    contract["tool_schema_lifecycle"] = {
        "source_of_truth": "CURRENT_MCP_SERVER_TOOLS_LIST",
        "fresh_conversation_proves_fresh_schema": False,
        "detail_section": "ONBOARDING",
    }
    descriptor = contract["client_adapter_descriptor"]
    descriptor["fields"] = descriptor["fields"][:8]
    descriptor["schema_refresh_detail_section"] = "ONBOARDING"
    example = descriptor["deepseek_harness_example"]
    example["reload_semantics"] = (
        "RELOAD_REQUIRED when env is injected after process start")
    for field in (
            "tool_schema_registration_scope", "tool_schema_refresh_events",
            "fresh_session_refreshes_tool_schema",
            "server_schema_change_reload_semantics"):
        example.pop(field)
    return contract


def _section_metadata(section):
    return {
        "contract_version": WRITE_FRONTDOOR_CONTRACT_VERSION,
        "selected_section": section,
        "authoritative": True,
        "available_sections": list(WRITE_CONTRACT_SECTIONS),
        "result": "OK",
    }


def _section_index():
    return {
        **_section_metadata("INDEX"),
        "primary_receipt_route": {
            "executor_guidance": _EXECUTOR_GUIDANCE,
            "response_examples_section": "RECEIPT_PRODUCER",
            "response_handling": (
                "Read submit outcomes at the top level. For status_only check query_status "
                "and result. If uncertain, query the unchanged request without resubmitting."),
            "tool": "emh_submit_engineering_receipt",
            "request_shape": {"receipt": {"producer_input_version": PRODUCER_INPUT_VERSION}},
            "producer_input_discriminator": "producer_input_version",
            "producer_input_version": PRODUCER_INPUT_VERSION,
            "required_fields": sorted(PRODUCER_REQUIRED_FIELDS),
            "routine_boundary": {
                "machine_approver": "EMH_MACHINE_CONTRACT",
                "per_record_human_confirmation_required": False,
                "manual_or_high_impact": "HUMAN_REVIEW_AND_DIGEST_BOUND_APPROVAL",
            },
            "sequence": [
                "READ_INDEX",
                "READ_RECEIPT_PRODUCER",
                "ASSEMBLE_CLOSED_PRODUCER_INPUT",
                "SUBMIT_WITH_emh_submit_engineering_receipt",
                "READBACK",
            ],
        },
        "field_semantics": _field_semantics(),
        "git_evidence_overview": {
            "modes": sorted(GIT_EVIDENCE_MODES),
            "submission_guard": "git.after.head",
            "read_section_when_needed": "GIT",
            "security_detail_section": "SECURITY",
            "full_contract_section": "FULL",
        },
        "sections": {
            "FULL": "Complete authoritative write Front Door Contract.",
            "INDEX": "Bounded closed section catalog.",
            "ONBOARDING": "Generic AI lifecycle, AUTH_PROBE, secrets and reload.",
            "RECEIPT_FIRST": "Primary engineering Receipt route and outcomes.",
            "RECEIPT_PRODUCER": "Start here for first write, types and status checks.",
            "GIT": "Git evidence shape, guards, nullability and actor roles.",
            "CANDIDATE": "Controlled Candidate exception route and lifecycle.",
            "RELATION": "Relation preparation and trusted confirmation boundary.",
            "SECURITY": "Authority, secret and routine-record invariants.",
            "EPISTEMIC": "Evidence qualification, applicability scope, conflicts, UNKNOWN and effect classification.",
            "PROTOCOL": "Platform-independent EMH_PROTOCOL_V1 spec, JCS profile, error precedence and policy-diff attribution.",
        },
        "unknown_section": {
            "result": "REJECTED",
            "reason_code": "UNKNOWN_WRITE_CONTRACT_SECTION",
        },
    }


def _field_semantics():
    return {
        "baseline.revision": {
            "domain": "EMH_CANONICAL_REVISION",
            "example": "journal:<digest>",
            "not": ["GIT_HEAD", "BRANCH", "COMMIT_HASH"],
        },
        "git.after.head": {
            "domain": "SUBMISSION_TIME_GIT_HEAD_GUARD",
            "example": "<git commit SHA>",
        },
        "outcome.resulting_state": {
            "current_context_readable_keys": list(
                CURRENT_CONTEXT_PROJECTION_READABLE_FIELDS[:-1])
                + ["lane_state"],
            "unknown_keys_change_current_context": False,
            "navigation_contract": (
                "receipt_semantics.current_context_navigation"),
        },
        "producer_input_machine_owned": [
            "baseline.revision", "git.before", "git.after",
        ],
        "baseline_revision_conflict": {
            "field_path": "baseline.revision",
            "expected_domain": "EMH_CANONICAL_REVISION",
            "observed_value_returned": False,
            "next_action": [
                "READ_CURRENT_CANONICAL_REVISION",
                "USE_EMH_RECEIPT_PRODUCER_INPUT_V1",
            ],
        },
    }


def _compact_receipt_semantics():
    semantics = _receipt_semantics_contract()
    return {
        "profile_version": semantics["profile_version"],
        "classification_rule": semantics["classification_rule"],
        "known_receipt_types": sorted(semantics["mapping"]),
        "unknown_fallback": semantics["unknown_fallback"],
        "rules": semantics["rules"],
        "current_context_navigation": semantics[
            "current_context_navigation"],
        "full_mapping_section": "FULL",
    }


def _compact_onboarding_contract():
    contract = _onboarding_contract(detailed=False)
    return {
        "contract_version": contract["contract_version"],
        "lifecycle": contract["lifecycle"],
        "auth_probe": contract["auth_probe"],
        "discovery": contract["discovery"],
        "project_resolution": {
            "explicit": "VALIDATE_PROJECT_AND_ACTOR_MEMBERSHIP",
            "omitted_with_one_enabled_binding": "SOLE_AUTHORIZED_ACTOR_BINDING",
            "omitted_with_zero_or_multiple_bindings": "FAIL_CLOSED",
        },
        "secret_injection": contract["secret_injection"],
        "reload": contract["reload"],
        "tool_schema_lifecycle": contract["tool_schema_lifecycle"],
        "diagnostic_boundary": {
            "server_can_observe": [
                "MCP_TRANSPORT", "TOOLS_LIST_AT_GATEWAY", "CURRENT_SERVER_SCHEMA",
            ],
            "server_cannot_observe": [
                "HOST_TOOL_REGISTRATION", "MODEL_CALLABLE_TOOL_VISIBILITY",
            ],
        },
    }


def _compact_observation_binding_contract():
    contract = _observation_binding_contract()
    return {
        "source_of_truth": contract["source_of_truth"],
        "extension": contract["extension"],
        "required_for": contract["required_for"],
        "identity_separation": {
            "transport_actor": "AUTHENTICATED_MCP_CONTEXT",
            "executor": "RECEIPT_ACTOR_PROVENANCE",
            "separate": True,
        },
        "authority_elevation": False,
        "detail_section": "RECEIPT_FIRST",
    }


def _epistemic_contract(*, detailed=False):
    from .epistemic import (
        AUTHORITY_COMPARISON_RULE,
        EPISTEMIC_ASSESSMENT_VERSION,
        PRIMARY_AUTHORITY_LEVELS,
        SECONDARY_AUTHORITY_LEVELS,
        SYNTHETIC_AUTHORITY_LEVELS,
    )
    from .receipt_schema import APPLICABILITY_SCOPE_VERSION
    qualification_notes = {
        "source_conditions": (
            "has_declared_applicability=false implies NOT_VERIFIED. Other checks can also "
            "cause NOT_VERIFIED. SOURCE_BINDING_ONLY confirms provenance linkage only."),
        "verification_summary": (
            "Summarizes evidence for the claim. Approval and source binding do not verify "
            "facts. Treat UNVERIFIED claims as reported."),
    } if detailed else {}
    return {
        "assessment_version": EPISTEMIC_ASSESSMENT_VERSION,
        "canonical_schema_mutated": False,
        "inspection_entry": {
            "mcp": "emh_inspect(kind='epistemic', identifier='<entity_id_or_null>')",
            "cli": "emh epistemic [--project <project_id>] [--entity-id <entity_id>]",
            "recall_and_explain": "emh_recall and emh_explain attach compact epistemic status, active conflicts, and required_checks.",
        },
        "evidence_qualification": {
            "authority_comparison_rule": AUTHORITY_COMPARISON_RULE,
            "primary_authority_levels": sorted(PRIMARY_AUTHORITY_LEVELS),
            "secondary_authority_levels": sorted(SECONDARY_AUTHORITY_LEVELS),
            "synthetic_floor": sorted(SYNTHETIC_AUTHORITY_LEVELS),
            "claim_domains": ["INTERPRETATION", "POLICY", "RUNTIME", "SOURCE"],
            "verification_statuses": ["VERIFIED", "PARTIAL", "UNVERIFIED", "FAILED", "SYNTHETIC"],
            "agent_report_default": "OPERATIONAL_SECONDARY / INTERPRETATION / UNVERIFIED",
            **qualification_notes,
        },
        "applicability_scope": {
            "observation_extension": "receipt.extensions.observation",
            "optional_applicability_extension": {
                "path": "receipt.extensions.applicability",
                "version": APPLICABILITY_SCOPE_VERSION,
                "required_fields": ["version", "scope"],
                "optional_fields": [
                    "applies_to_environment", "applies_to_version",
                    "valid_from", "valid_to", "preconditions", "exclusions",
                ],
                "time_order_rule": "valid_from <= valid_to when both present",
                "unknown_fields": "REJECTED (INVALID_APPLICABILITY_SCOPE)",
            },
            "freshness_orthogonal_to_lifecycle": True,
        },
        "conflicts_and_corrections": {
            "contradiction_relation": "CONTRADICTS",
            "disputed_auto_winner_selected": False,
            "supersession_relation": "SUPERSEDES (direction: new -> old)",
            "resolution_requires": "Explicit verified evidence + SUPERSEDES relation or Owner ruling; never inferred.",
        },
        "effect_classification_and_unknown": {
            "classification_version": "EMH_EFFECT_CLASSIFICATION_V1",
            "canonical_effect_states": ["COMMITTED", "NONE", "UNKNOWN"],
            "missing_result_not_proof_of_no_effect": True,
            "unknown_recovery": "Query emh_submit_engineering_receipt(receipt=<unchanged>, status_only=True) before any retry; never change receipt_id or submission_key.",
            "strict_separations": [
                "CANONICAL_HISTORY_VS_DERIVED_PROJECTION",
                "FACT_AUTHORITY_VS_ACTION_PERMISSION",
                "FACT_CORRECTION_VS_FORWARD_PERMIT_VS_UNKNOWN_EFFECT_RECOVERY",
            ],
        },
    }


def _compact_git_contract():
    return {
        "field_semantics": _field_semantics(),
        "submission_guard": {
            "field": "git.after.head",
            "runtime_fact": "git rev-parse HEAD from the registered project Git root",
            "mismatch": "GIT_EVIDENCE_CONFLICT",
        },
        "nullability": {
            "read_only_or_not_applicable": {"before": None, "after": None},
            "machine_checkable_claim_requires": "git.after.head",
        },
        "routine_machine_contract": {
            "machine_approver": "EMH_MACHINE_CONTRACT",
            "per_record_human_confirmation_required": False,
        },
        "detail_section": "GIT",
    }


def build_write_frontdoor_contract(section="INDEX", *, example_actor=None):
    """Render a per-request example. Never infer or rewrite submitted provenance."""
    example_actor = example_actor or "YOUR_ACTOR_ID"
    actions = {
        action: _candidate_action_contract(action)
        for action in (
            "list", "inspect", "create", "revise", "attach_evidence",
            "reject", "prepare", "approve", "ingest",
        )
    }
    receipt_example = _receipt_example(example_actor)
    full = {
        "contract_version": WRITE_FRONTDOOR_CONTRACT_VERSION,
        "tool_identity": {
            "name": "emh_write_contract",
            "purpose": "Discover the controlled EMH write entry before any write call.",
            "read_only": True,
            "requires_project_context": False,
        },
        "generic_ai_onboarding": _compact_onboarding_contract(),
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
            "input_dispatch": {
                "full_receipt": {"discriminator": "receipt_version"},
                "producer_input": {
                    "discriminator": "producer_input_version",
                    "version": PRODUCER_INPUT_VERSION,
                },
                "both_discriminators": "REJECTED",
                "missing_discriminator": "REJECTED",
            },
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
                "RETRYABLE_ERROR": "No terminal outcome. Query status_only.",
            },
            "receipt_semantics": _receipt_semantics_contract(),
            "field_semantics": _field_semantics(),
            "identity_separation": {
                "transport_actor": (
                    "authenticated MCP client identity resolved from a local credential"),
                "executor_actor": "Actual registered executor, self only for own work. Role describes work.",
                "may_differ": True,
                "transport_actor_rewrites_executor": False,
            },
            "cross_ai_continuity_challenge": {
                "secret": False,
                "system_grade_csprng": True,
                "minimum_entropy_bits": 128,
                "implementation_neutral": True,
                "required_runtime_api": None,
            },
            "late_discovered_friction": {
                "consolidation_required": True,
                "historical_receipt_mutation": "FORBIDDEN",
                "approved_candidate_claim_mutation": "FORBIDDEN",
                "allowed_routes": [
                    "FINAL_ACCEPTANCE_RECEIPT",
                    "ENGINEERING_USAGE_FRICTION_RECEIPT",
                ],
                "chat_only_or_silent_omission": "FORBIDDEN",
            },
        },
        "receipt_producer": _receipt_producer_contract(example_actor),
        "observation_binding": _compact_observation_binding_contract(),
        "git_contract": _compact_git_contract(),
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
            "server_actor_identity_is_fixed": False,
            "mcp_caller_actor_self_claim_trusted": False,
            "mcp_credential_material_recorded": False,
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
    # FULL preserves every callable route and authority boundary while avoiding
    # duplicate explanatory examples that are available from focused sections.
    full["candidate_route"].pop("incorrect_examples", None)
    full["candidate_route"].pop("correct_example", None)
    full.pop("discovery_sequence", None)
    full.pop("global_governance_route", None)
    full["architecture_invariants"] = {
        "routine_record_pipeline_non_blocking": True,
        "routine_per_record_human_confirmation_required": False,
        "protected_high_impact_boundaries": [
            "DESTRUCTIVE_MUTATION", "AUTHORITY_CHANGE", "HIGH_IMPACT_RELATION",
        ],
        "detail_section": "SECURITY",
    }
    full["lifecycle"] = {
        "receipt_flow": full["lifecycle"]["receipt_flow"],
        "candidate_statuses": full["lifecycle"]["candidate_statuses"],
        "candidate_lifecycle_detail_section": "CANDIDATE",
    }
    full.pop("repair_record", None)
    full["epistemic_contract"] = _epistemic_contract(detailed=section == "EPISTEMIC")
    full.update(_section_metadata("FULL"))
    if section == "FULL":
        return full
    if section == "INDEX":
        return _section_index()
    metadata = _section_metadata(section)
    if section == "ONBOARDING":
        return {**metadata, "generic_ai_onboarding": _compact_onboarding_contract()}
    if section == "RECEIPT_FIRST":
        receipt_first = dict(full["receipt_first"])
        receipt_first["response_examples_section"] = "RECEIPT_PRODUCER"
        receipt_first["receipt_semantics"] = _compact_receipt_semantics()
        example = dict(receipt_first["request_shape"]["receipt"])
        example.update(project_id="project:example", goal_id=None, task_id="TASK",
                       outcome={"result": "PASS", "resulting_state": {}},
                       facts=[{"fact": "Example."}], friction=[],
                       next_actions=[], constraints=[])
        receipt_first["request_shape"] = {"receipt": example}
        receipt_first["identity_separation"] = {
            **receipt_first["identity_separation"],
            "transport_actor": "credential-authenticated Actor",
            "executor_actor": "Actual registered executor. Self only for own work.",
        }
        # Keep every field and machine rule while fitting the focused budget.
        # FULL retains its detailed prose; the same observation binding is used.
        receipt_first["result_meaning"] = {
            "REVIEW_REQUIRED": "Manual/high-impact review. No commit.",
            "ACCEPTED": "Check canonical_effect for commit/replay.",
            "CONFLICT": "Do not overwrite.",
            "REJECTED": "Refused.",
            "RETRYABLE_ERROR": "Unresolved. Check status.",
        }
        receipt_first["receipt_semantics"]["rules"].update({
            "incident": "INCIDENT_HISTORY/ENGINEERING_USAGE_FRICTION -> INCIDENT -> MEMORY/EVENT -> INCIDENT/HISTORY.",
            "runtime_observation": "RUNTIME_ACCEPTANCE/SELF_USAGE_TEST/VERIFICATION -> RUNTIME_OBSERVATION -> MEMORY/FACT.",
            "historical_current_context": "Recency is not currentness; CONDITIONAL needs structured current-state evidence and lifecycle judgment.",
            "failure_compatibility": "Mapped non-closeout FAILED/BLOCKED/EVIDENCE_GAP -> INCIDENT; unknown types keep neutral fallback.",
        })
        # Keep room for every legal Actor identifier in the actual envelope.
        # Only focused descriptive text/example values change, never identity.
        routes = {name: dict(route) for name, route in full["intent_routes"].items()}
        routes["record_engineering_result_or_friction"]["reason"] = (
            "Receipt first.")
        return {
            **metadata,
            "intent_routes": routes,
            "receipt_first": receipt_first,
            "observation_binding": full["observation_binding"],
        }
    if section == "RECEIPT_PRODUCER":
        producer = full["receipt_producer"]
        example = producer["request_shape"]["receipt"]
        return {
            **metadata,
            "receipt_producer": {
                **producer,
                # Show complete tool arguments in this focused section. Keep the
                # compact FULL contract and build independent example objects.
                "result_confirmation": {
                    **producer["result_confirmation"],
                    "request": {"receipt": _producer_input_example(example_actor), "status_only": True},
                },
                "first_write": {
                    "instructions": (
                        "Check write_admission. "
                        "Submit the whole request_shape. Its only key is receipt. "
                        "Use real values and a new submission_key. Keep unused arrays as []. "
                        "Omit unused optional fields. Do not stringify objects. Save the exact input. "
                        "Check via result_confirmation.request only. Send the unchanged receipt "
                        "and status_only=true at top level. Omit version and request. "
                        "Stop on rejection, never auto-retry."),
                    "objects": ["executor", "outcome"],
                    "strings": [name for name, value in example.items() if isinstance(value, str)]
                               + ["executor.actor", "executor.actor_role", "outcome.result", "facts[].fact"],
                    "arrays": [name for name, value in example.items() if isinstance(value, list)],
                    "baseline_starting_state": {"type": "object", "required": False},
                },
                "executor_guidance": _EXECUTOR_GUIDANCE,
                "response_examples": _receipt_response_examples(
                    producer["result_confirmation"]["version"]),
                "response_handling": {
                    "examples": "Selected structuredContent fields only.",
                    "submit": (
                        "Read ingestion_status, reason_code and canonical_effect at the top level. "
                        "Do not require result. Early refusals can omit receipt_gateway_version."),
                    "status_only": (
                        "Check query_status. RESOLVED can include a refusal. Inspect "
                        "result.ingestion_status, result.reason_code and result.canonical_effect "
                        "before claiming success."),
                    "commit_effects": ["CANONICAL_COMMITTED", "EXISTING_CANONICAL"],
                    "unknown": (
                        "For PENDING, lost or unreadable replies, or unknown effects, use "
                        "status_only=true with the original actor, project and unchanged input "
                        "including receipt_id or submission_key. Never resubmit while uncertain."),
                    "resubmit_while_unknown": False,
                },
            },
            "identity_separation": full["receipt_first"]["identity_separation"],
        }
    if section == "GIT":
        return {
            **metadata,
            "git_contract": _git_contract(),
            "git_evidence_modes": full["receipt_producer"]["git_evidence_modes"],
            "failure": full["receipt_producer"]["failure"],
        }
    if section == "CANDIDATE":
        candidate_route = dict(full["candidate_route"])
        candidate_route["correct_example"] = {
            "action": "create",
            "request": {
                "project_id": "project:example",
                "candidate_type": "INCIDENT",
                "claim": "A bounded engineering friction was observed.",
                "claim_domain": "RUNTIME",
                "evidence_text": "Exact sanitized evidence for review.",
            },
        }
        return {
            **metadata,
            "candidate_route": candidate_route,
            "lifecycle": full["lifecycle"],
        }
    if section == "RELATION":
        return {
            **metadata,
            "relation_confirmation_route": full["relation_confirmation_route"],
            "review_guidance": (
                "Relation evidence requires at least one provenance reference and "
                "all must be VERIFIED. A committed receipt can have UNVERIFIED "
                "provenance. Incomplete evidence requires trusted local confirmation "
                "even for same-project RELATES_TO. Inspect the original operation. "
                "If its baseline changed, do not resubmit or reuse confirmation. "
                "Start a fresh review against the current baseline."),
        }
    if section == "SECURITY":
        return {
            **metadata,
            "security_boundaries": full["security_boundaries"],
            "architecture_invariants": full["architecture_invariants"],
        }
    if section == "EPISTEMIC":
        return {
            **metadata,
            "epistemic_contract": full["epistemic_contract"],
        }
    if section == "PROTOCOL":
        from .protocol_conformance import protocol_contract_summary
        return {
            **metadata,
            "protocol_contract": protocol_contract_summary(),
        }
    raise ValueError("UNKNOWN_WRITE_CONTRACT_SECTION")
