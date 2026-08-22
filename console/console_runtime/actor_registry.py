"""Actor identity interpretation for the current three-Agent boundary.

This registry is descriptive only.  It is not IAM, does not grant permissions,
and is intentionally disconnected from policy and approval decisions.
"""


_ACTORS = {
    "chatgpt": {
        "actor_id": "chatgpt",
        "role": "ENGINEERING_ORCHESTRATOR",
        "status": "registered",
    },
    "codex": {
        "actor_id": "codex",
        "role": "CONSTRUCTOR",
        "status": "registered",
    },
    "deepseek": {
        "actor_id": "deepseek",
        "role": "READ_ONLY_REVIEWER",
        "status": "registered",
    },
}


def interpret_actor(actor_id):
    """Return a detached identity description without authorization effects."""
    normalized = str(actor_id or "").strip().lower()
    known = _ACTORS.get(normalized)
    if known is not None:
        return dict(known)
    return {
        "actor_id": normalized or None,
        "role": None,
        "status": "pending_authorization",
    }
