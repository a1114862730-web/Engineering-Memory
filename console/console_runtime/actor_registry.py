"""Descriptive Agent identity registry for the operational EMH boundary.

The registry is not IAM and never grants approval or Canonical authority.
Unknown Agents remain visible as PENDING_AUTHORIZATION so a human-controlled
onboarding flow can register them later; no mutation API is exposed here.
"""
from copy import deepcopy


AGENT_REGISTRY_VERSION = "EMH_AGENT_IDENTITY_REGISTRY_V1"
ENABLED = "ENABLED"
PENDING_AUTHORIZATION = "PENDING_AUTHORIZATION"

_COMMON_FORBIDDEN_ACTIONS = (
    "APPROVE",
    "INGEST",
    "JOURNAL_WRITE",
    "CANONICAL_WRITE",
    "SELF_REGISTER",
)

_AGENTS = {
    "WEB_CHATGPT": {
        "agent_id": "WEB_CHATGPT",
        "actor_id": "WEB_CHATGPT",
        "role": "ENGINEERING_ORCHESTRATOR",
        "receipt_actor_role": "ORCHESTRATOR",
        "responsibility": (
            "ENGINEERING_GATE_DECISION",
            "ROUTE_PLANNING",
            "HUMAN_CONFIRMATION_ENTRY",
        ),
        "allowed_actions": (
            "ORCHESTRATE",
            "REQUEST_HUMAN_CONFIRMATION",
            "GENERATE_ENGINEERING_RECEIPT",
            "SUBMIT_ENGINEERING_RECEIPT",
        ),
        "forbidden_actions": _COMMON_FORBIDDEN_ACTIONS,
        "approval_authority": False,
        "onboarding_status": ENABLED,
    },
    "CODEX": {
        "agent_id": "CODEX",
        "actor_id": "CODEX",
        "role": "CONSTRUCTOR",
        "receipt_actor_role": "CONSTRUCTOR",
        "responsibility": (
            "ENGINEERING_CONSTRUCTION",
            "TEST_EXECUTION",
            "RECEIPT_PRODUCTION",
        ),
        "allowed_actions": (
            "COLLECT_TASK_RESULT",
            "COLLECT_GIT_FACT",
            "GENERATE_ENGINEERING_RECEIPT",
            "SUBMIT_ENGINEERING_RECEIPT",
        ),
        "forbidden_actions": _COMMON_FORBIDDEN_ACTIONS,
        "approval_authority": False,
        "onboarding_status": ENABLED,
    },
    "DEEPSEEK": {
        "agent_id": "DEEPSEEK",
        "actor_id": "DEEPSEEK",
        "role": "READ_ONLY_REVIEWER",
        "receipt_actor_role": "READ_ONLY_REVIEWER",
        "responsibility": (
            "READ_ONLY_AUDIT",
            "ARCHITECTURE_REVIEW",
            "RISK_DISCOVERY",
        ),
        "allowed_actions": (
            "READ",
            "REVIEW",
            "GENERATE_ENGINEERING_RECEIPT",
            "SUBMIT_ENGINEERING_RECEIPT",
        ),
        "forbidden_actions": _COMMON_FORBIDDEN_ACTIONS,
        "approval_authority": False,
        "onboarding_status": ENABLED,
    },
}


def _pending_agent(agent_id):
    return {
        "agent_id": agent_id,
        "actor_id": agent_id,
        "role": None,
        "receipt_actor_role": None,
        "responsibility": (),
        "allowed_actions": (),
        "forbidden_actions": _COMMON_FORBIDDEN_ACTIONS,
        "approval_authority": False,
        "onboarding_status": PENDING_AUTHORIZATION,
    }


def interpret_actor(actor_id):
    """Return detached attribution; unknown identity stays non-authoritative."""
    normalized = str(actor_id or "").strip().upper() or None
    known = _AGENTS.get(normalized)
    record = deepcopy(known) if known is not None else _pending_agent(normalized)
    for field in ("responsibility", "allowed_actions", "forbidden_actions"):
        record[field] = list(record[field])
    record["registry_version"] = AGENT_REGISTRY_VERSION
    record["authority"] = {
        "approval": False,
        "canonical_write": False,
    }
    return record


def enabled_for(actor_id, action):
    """Check a declared action without turning the registry into authority."""
    record = interpret_actor(actor_id)
    return (record["onboarding_status"] == ENABLED
            and str(action or "").strip().upper() in record["allowed_actions"])
