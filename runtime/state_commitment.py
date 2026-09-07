"""Versioned, derived replay proof carried inside the existing Journal chain.

This is not a Canonical entity. Only JournalEngine's independent replay publisher
creates it. Readers may ignore the acceleration and replay the same entity facts.
"""
from .jcs import jcs_sha256_hex
from .ids import SHA256_RE
import json

COMMITMENT_EVENT = "STATE_COMMITMENT"
COMMITMENT_EVENT_VERSION = "0.2"
PROOF_VERSION = 1
FIELDS = frozenset({"proof_version", "prefix_sequence", "prefix_event_digest",
                    "genesis_event_digest", "state_digest", "scope_digest"})


def validate_proof(payload):
    if not isinstance(payload, dict) or set(payload) != FIELDS:
        raise ValueError("COMMITMENT_FIELDS_INVALID")
    if type(payload["proof_version"]) is not int or payload["proof_version"] != PROOF_VERSION:
        raise ValueError("COMMITMENT_VERSION_UNSUPPORTED")
    if type(payload["prefix_sequence"]) is not int or payload["prefix_sequence"] < 1:
        raise ValueError("COMMITMENT_PREFIX_INVALID")
    for field in FIELDS - {"proof_version", "prefix_sequence"}:
        if not isinstance(payload[field], str) or not SHA256_RE.fullmatch(payload[field]):
            raise ValueError("COMMITMENT_DIGEST_INVALID")


def verify_prefix(event, events):
    """Binding uses verified Journal bytes, never checkpoint or sidecar identity."""
    payload = event["payload"]
    validate_proof(payload)
    seq = payload["prefix_sequence"]
    if (seq + 1 != event["sequence_number"] or seq > len(events)
            or payload["prefix_event_digest"] != event["previous_event_digest"]
            or payload["prefix_event_digest"] != events[seq - 1]["event_digest"]
            or payload["genesis_event_digest"] != events[0]["event_digest"]):
        raise ValueError("COMMITMENT_JOURNAL_BINDING_MISMATCH")


def scope_digest(state):
    rooms = {key: value[1] for key in state.entity_ids()
             if (value := state.get(key))[0] == "ROOM"}
    return jcs_sha256_hex(rooms)


def verify_state(payload, state):
    validate_proof(payload)
    if (payload["state_digest"] != state.aggregate_digest()
            or payload["scope_digest"] != scope_digest(state)):
        raise ValueError("COMMITMENT_REPLAY_STATE_MISMATCH")


def snapshot(state, sequence):
    """Untrusted, engine-local bytes. Every consumption checks Journal proof."""
    from .jcs import canonical_json
    return sequence, canonical_json({key: state.get(key) for key in state.entity_ids()})


def restore_proven_snapshot(base, events, schema_gate):
    from .state import CanonicalState, entity_digest_of
    sequence, raw = base
    if type(sequence) is not int or not 1 <= sequence <= len(events):
        raise ValueError("COMMITMENT_BASE_SEQUENCE_INVALID")
    event = events[sequence - 1]
    if event["event_type"] != COMMITMENT_EVENT:
        raise ValueError("COMMITMENT_BASE_PROOF_MISSING")
    verify_prefix(event, events)
    state = CanonicalState(schema_gate=schema_gate)
    for key, (kind, entity) in json.loads(raw).items():
        if entity.get("entity_digest") != entity_digest_of(entity).hex():
            raise ValueError("COMMITMENT_BASE_ENTITY_DIGEST_INVALID")
        state.restore_entity(key, kind, entity)
    verify_state(event["payload"], state)
    return state, sequence
