"""Versioned, derived replay proof carried inside the existing Journal chain.

This is not a Canonical entity. Only JournalEngine's independent replay publisher
creates it. Readers may ignore the acceleration and replay the same entity facts.
"""
from .jcs import jcs_sha256_hex
from .ids import SHA256_RE
import hashlib
import json
from json.encoder import encode_basestring
import threading

COMMITMENT_EVENT = "STATE_COMMITMENT"
COMMITMENT_EVENT_VERSION = "0.2"
PROOF_VERSION = 1
FIELDS = frozenset({"proof_version", "prefix_sequence", "prefix_event_digest",
                    "genesis_event_digest", "state_digest", "scope_digest"})

_proven_snapshot_lock = threading.Lock()
_proven_snapshot_cache = {}  # (len(raw), sha256(raw)) -> tuple of (key, kind, cjson_str, raw_digest_32)
_proven_snapshot_max = 4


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
    if hasattr(state, "room_entities"):
        rooms = state.room_entities()
    else:
        rooms = {key: value[1] for key in state.entity_ids()
                 if (value := state.get(key))[0] == "ROOM"}
    return jcs_sha256_hex(rooms)


def verify_state(payload, state, *, computed_state_digest=None):
    validate_proof(payload)
    digest = state.aggregate_digest() if computed_state_digest is None else computed_state_digest
    if (payload["state_digest"] != digest
            or payload["scope_digest"] != scope_digest(state)):
        raise ValueError("COMMITMENT_REPLAY_STATE_MISMATCH")


def snapshot(state, sequence, *, _trusted_canonical_json=False):
    """Serialize the actual state with JCS. Restore verifies those exact bytes."""
    from .jcs import canonical_json
    entities = getattr(state, "_entities", None)
    if isinstance(entities, dict):
        cjson_map = getattr(state, "_canonical_json_by_id", None)
        if _trusted_canonical_json and isinstance(cjson_map, dict) and len(cjson_map) >= 50:
            from .state import entity_digest_of
            keys = list(entities.keys())
            if all(type(k) is str and k.isascii() for k in keys):
                keys.sort()
            else:
                keys.sort(key=lambda k: k.encode("utf-16-be"))
            parts = []
            verified_items = []
            all_verified = True
            for key in keys:
                kind, entity = entities[key]
                cached = cjson_map.get(key)
                if (cached is not None and cached[0] == kind and cached[3] is entity):
                    cjson_str = cached[1]
                    raw_digest = cached[2]
                else:
                    cjson_str = canonical_json(entity)
                    raw_digest = entity_digest_of(entity)
                    if entity.get("entity_digest") != raw_digest.hex():
                        all_verified = False
                parts.append(encode_basestring(key) + ":[" + encode_basestring(kind) + "," + cjson_str + "]")
                if all_verified:
                    verified_items.append((key, kind, cjson_str, raw_digest))
            raw = "{" + ",".join(parts) + "}"
            if all_verified and verified_items:
                cache_key = (len(raw), hashlib.sha256(raw.encode("utf-8")).digest())
                with _proven_snapshot_lock:
                    if len(_proven_snapshot_cache) >= _proven_snapshot_max and cache_key not in _proven_snapshot_cache:
                        _proven_snapshot_cache.pop(next(iter(_proven_snapshot_cache)))
                    _proven_snapshot_cache[cache_key] = tuple(verified_items)
            return sequence, raw
        return sequence, canonical_json(entities)
    return sequence, canonical_json({key: state.get(key) for key in state.entity_ids()})


def restore_proven_snapshot(base, events, schema_gate, *, keep_replay_digests=False):
    from .state import CanonicalState, entity_digest_frame, entity_digest_of
    sequence, raw = base
    if type(sequence) is not int or not 1 <= sequence <= len(events):
        raise ValueError("COMMITMENT_BASE_SEQUENCE_INVALID")
    event = events[sequence - 1]
    if event["event_type"] != COMMITMENT_EVENT:
        raise ValueError("COMMITMENT_BASE_PROOF_MISSING")
    verify_prefix(event, events)
    state = CanonicalState(schema_gate=schema_gate)
    replay_digests = {}
    cached_items = None
    if isinstance(raw, str) and len(raw) >= 4096:
        cache_key = (len(raw), hashlib.sha256(raw.encode("utf-8")).digest())
        with _proven_snapshot_lock:
            cached_items = _proven_snapshot_cache.get(cache_key)
    if cached_items is not None:
        state._replay_digests = replay_digests
        detached_items = [
            (key, kind, json.loads(cjson_str), cjson_str, raw_digest)
            for key, kind, cjson_str, raw_digest in cached_items
        ]
        state.restore_bulk(detached_items)
    else:
        for key, (kind, entity) in json.loads(raw).items():
            raw_digest = entity_digest_of(entity)
            if entity.get("entity_digest") != raw_digest.hex():
                raise ValueError("COMMITMENT_BASE_ENTITY_DIGEST_INVALID")
            # json.loads created a private tree for this restoration.
            state.restore_entity(key, kind, entity, _already_cloned=True)
            replay_digests[key] = entity_digest_frame(kind, key, raw_digest)
        state._replay_digests = replay_digests
    try:
        verify_state(event["payload"], state)
    except BaseException:
        state.disable_replay_digest_cache()
        raise
    if not keep_replay_digests:
        state.disable_replay_digest_cache()
    return state, sequence
