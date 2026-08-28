"""Registered AI Partner identities for the operational EMH boundary.

The registry answers only whether an identity is registered and enabled.  It
is not IAM, a permanent role table, or an action-permission matrix.  Receipt
roles describe one task's execution context and are validated by the Receipt
contract, not assigned here.
"""
from copy import deepcopy


AGENT_REGISTRY_VERSION = "EMH_AI_PARTNER_IDENTITY_REGISTRY_V2"
ENABLED = "ENABLED"
PENDING_AUTHORIZATION = "PENDING_AUTHORIZATION"

_PARTNERS = {
    "WEB_CHATGPT": {
        "agent_id": "WEB_CHATGPT",
        "actor_id": "WEB_CHATGPT",
        "onboarding_status": ENABLED,
    },
    "CODEX": {
        "agent_id": "CODEX",
        "actor_id": "CODEX",
        "onboarding_status": ENABLED,
    },
    "DEEPSEEK": {
        "agent_id": "DEEPSEEK",
        "actor_id": "DEEPSEEK",
        "onboarding_status": ENABLED,
    },
}


def _pending_agent(agent_id):
    return {
        "agent_id": agent_id,
        "actor_id": agent_id,
        "onboarding_status": PENDING_AUTHORIZATION,
    }


def interpret_actor(actor_id):
    """Return detached registration facts; unknown identities fail closed."""
    normalized = str(actor_id or "").strip().upper() or None
    known = _PARTNERS.get(normalized)
    record = deepcopy(known) if known is not None else _pending_agent(normalized)
    record["registered"] = known is not None
    record["registry_version"] = AGENT_REGISTRY_VERSION
    record["registry_semantics"] = "IDENTITY_REGISTRATION_ONLY"
    return record
