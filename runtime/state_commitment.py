"""Versioned, derived replay proof carried inside the existing Journal chain.

This is not a Canonical entity. Only JournalEngine's independent replay publisher
creates it. Readers may ignore the acceleration and replay the same entity facts.
"""
from .jcs import SAFE_INT_MAX, SAFE_INT_MIN, _C_JSON_ENCODE, jcs_sha256_hex
from .ids import SHA256_RE
from collections import namedtuple
import hashlib
import io
import json
import sys
from json.encoder import encode_basestring
import threading
from .search_text import search_text
from types import MappingProxyType

COMMITMENT_EVENT = "STATE_COMMITMENT"
COMMITMENT_EVENT_VERSION = "0.2"
PROOF_VERSION = 1
FIELDS = frozenset({"proof_version", "prefix_sequence", "prefix_event_digest",
                    "genesis_event_digest", "state_digest", "scope_digest"})

_proven_snapshot_lock = threading.Lock()
_proven_snapshot_cache = {}  # exact raw UTF-8 identity -> True or one immutable row index
_proven_snapshot_max = 4
_INDEX_MIN_BYTES = 64 * 1024
_INDEX_MAX_BYTES = 256 * 1024 * 1024
_INDEX_MAX_ROWS = 262144
_Document = namedtuple("_Document", "size digest checkpoint_digest sequence state_json")
_Indexed = namedtuple("_Indexed", "rows document blocks")


def _resident_document(size):
    """One immutable document at most. This is only a candidate, not a file witness."""
    with _proven_snapshot_lock:
        for cached in _proven_snapshot_cache.values():
            if isinstance(cached, _Indexed) and cached.document is not None:
                if cached.document.size == size:
                    return cached.document
    return None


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
    from .state import _SnapshotEntities
    entities = getattr(state, "_entities", None)
    if not isinstance(entities, (dict, _SnapshotEntities)):
        entities = {key: state.get(key) for key in state.entity_ids()}
    if len(entities) <= 512:
        return sequence, canonical_json(dict(entities))
    # Keep only a bounded batch of encoded entities alongside the result.
    # Sort globally before splitting, including JCS's UTF-16 key ordering.
    keys = sorted(entities, key=lambda key: key.encode("utf-16-be"))
    output = io.BytesIO()
    output.write(b"{")
    cached = getattr(state, "_canonical_json_by_id", {}) if _trusted_canonical_json else {}
    for start in range(0, len(keys), 512):
        if start:
            output.write(b",")
        batch = keys[start:start + 512]
        if not cached:
            encoded = canonical_json({key: entities[key] for key in batch})[1:-1]
        else:
            parts = []
            for key in batch:
                kind, entity = entities[key]
                hit = cached.get(key)
                text = (hit[1] if hit is not None and hit[0] == kind and hit[3] is entity
                        else canonical_json(entity))
                parts.append(encode_basestring(key) + ":[" + encode_basestring(kind) + "," + text + "]")
            encoded = ",".join(parts)
        output.write(encoded.encode("utf-8"))
    output.write(b"}")
    return sequence, output.getvalue().decode("utf-8")


def _snapshot_key(raw):
    if type(raw) is not str or len(raw) < min(4096, _INDEX_MIN_BYTES):
        return None
    digest = hashlib.sha256()
    size = 0
    for start in range(0, len(raw), 65536):
        block = raw[start:start + 65536].encode("utf-8")
        digest.update(block)
        size += len(block)
    return size, digest.digest()


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("COMMITMENT_BASE_DUPLICATE_KEY")
    return obj


class _UseReference(Exception):
    """This input needs the ordinary JSON decoder and reference JCS path."""


def _safe_int(text):
    value = int(text)
    if not SAFE_INT_MIN <= value <= SAFE_INT_MAX:
        raise _UseReference
    return value


def _other_number(text):
    raise _UseReference


def _ascii_keys(obj):
    if not all(map(str.isascii, obj)):
        raise _UseReference
    return obj


def _digest_decoder(*, unique=False, pairs_hook=_unique_object):
    # JSON creates only plain scalars and containers. Checking every number
    # and decoded key here proves the exact _is_fast_jcs_safe subset, even
    # for escaped keys. Snapshot objects also require unique decoded keys.
    hooks = ({"object_pairs_hook": lambda pairs: _ascii_keys(pairs_hook(pairs))}
             if unique else {"object_hook": _ascii_keys})
    return json.JSONDecoder(parse_float=_other_number, parse_constant=_other_number,
                            parse_int=_safe_int, **hooks)


def _decoded_hash(preimage):
    # Only for a freshly decoded value (minus its top-level digest).
    # Re-encode and sort, never hash a slice of untrusted source text.
    return hashlib.sha256(_C_JSON_ENCODE(preimage).encode("utf-8")).digest()


def _checked_digest(entity):
    preimage = entity.copy()
    preimage.pop("entity_digest", None)
    digest = _decoded_hash(preimage)
    if entity.get("entity_digest") != digest.hex():
        raise ValueError("COMMITMENT_BASE_ENTITY_DIGEST_INVALID")
    return digest


def _snapshot_decoder(text, pairs_hook=_unique_object):
    # No non-ASCII scalar can be hidden in a key without a Unicode escape.
    # Retain duplicate-key, numeric-domain and canonical re-encoding checks.
    if text.isascii() and "\\u" not in text:
        return json.JSONDecoder(parse_float=_other_number, parse_constant=_other_number,
                                parse_int=_safe_int, object_pairs_hook=pairs_hook)
    return _digest_decoder(unique=True, pairs_hook=pairs_hook)


def _verify_piece(data):
    """Verify a contiguous run of complete outer members, with no braces.

    No partially parsed member, non-canonical number, duplicate nested field
    or invalid H1 may produce a positive response. The parent independently
    checks the complete outer object, including cross-piece duplicates.
    """
    return _verify_piece_text(data.decode("utf-8"))


def _verify_piece_text(text):
    decoder = _snapshot_decoder(text)
    count = pos = 0
    while True:
        key, pos = decoder.raw_decode(text, pos)
        if type(key) is not str or not text.startswith(':[', pos):
            raise ValueError("COMMITMENT_BASE_ENTITY_INVALID")
        pair, pos = decoder.raw_decode(text, pos + 1)
        if type(pair) is not list or len(pair) != 2 or type(pair[1]) is not dict:
            raise ValueError("COMMITMENT_BASE_ENTITY_INVALID")
        _checked_digest(pair[1])
        count += 1
        if pos == len(text):
            return count
        if text[pos] != ",":
            raise ValueError("COMMITMENT_BASE_ENTITY_INVALID")
        pos += 1


def _serve_pieces():
    from .journal import _read_frame, _send_frame
    while sys.stdin.buffer.peek(1):
        data = _read_frame(sys.stdin.buffer, 64 << 20)
        witness = hashlib.sha256(data).digest()
        text = data.decode("utf-8")
        # The immutable text and witness both came from this complete frame.
        # Release the byte buffer before walking potentially millions of fields.
        del data
        count = _verify_piece_text(text)
        del text
        _send_frame(sys.stdout.buffer, witness + count.to_bytes(4, "big"))


def _verified_frame(key, pair, known, canonical, *, checked=False):
    if (not isinstance(pair, list) or len(pair) != 2
            or not isinstance(pair[0], str) or not isinstance(pair[1], dict)):
        raise ValueError("COMMITMENT_BASE_ENTITY_INVALID")
    kind, entity = pair
    if known:
        raw_digest = bytes.fromhex(entity["entity_digest"])
    elif checked:
        raw_digest = _checked_digest(entity)
    else:
        raw_digest = canonical.entity_digest_of(entity)
        if entity.get("entity_digest") != raw_digest.hex():
            raise ValueError("COMMITMENT_BASE_ENTITY_DIGEST_INVALID")
    return canonical.entity_digest_frame(kind, key, raw_digest)


def _over_row_budget(raw):
    # Compact V1 has N 64-hex digests and N-1 member boundaries. A nested
    # digest or a list delimiter alone should not demote an at-limit index.
    # Even together these are hints only: the decoder enforces the actual
    # row limit and verifies every member regardless of the selected path.
    return (len(raw) > 64 * _INDEX_MAX_ROWS
            and raw.count('"entity_digest":') > _INDEX_MAX_ROWS
            and raw.count('}],"') >= _INDEX_MAX_ROWS)


def _index_rows(raw, known):
    return _read_rows(raw, known)


def _index_labels():
    """Share short immutable labels only within one snapshot index."""
    labels = {}

    def share(value):
        if value is None or len(value) > 64:
            return value
        if len(labels) < 256:
            return labels.setdefault(value, value)
        return labels.get(value, value)
    return share


def _shared_fields():
    # raw_decode clears its key memo at every member. Retain only a small
    # per-restore vocabulary, never the mutable dictionaries or values.
    names = {}

    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if len(names) < 256 and len(key) <= 64:
                key = names.setdefault(key, key)
            else:
                key = names.get(key, key)
            obj[key] = value
        if len(obj) != len(pairs):
            raise ValueError("COMMITMENT_BASE_DUPLICATE_KEY")
        return obj
    return unique


def _read_rows(raw, known, restore=None):
    """Index compact members or stream them directly into a private full state.

    The standard decoder consumes each key and pair. For other formatting,
    discard any partial state and retry with the ordinary document decoder.
    """
    # Late import avoids the state/envelope cycle. Resolve it once per index.
    from . import state as canonical
    if not raw.startswith('{"') or not raw.endswith("}"):
        return None
    hook = _shared_fields() if restore is not None else _unique_object
    decoder = json.JSONDecoder(object_pairs_hook=hook)
    fast = decoder if known else _snapshot_decoder(raw, hook)
    if restore is not None:
        kinds = {k: k for k in canonical.ID_FIELD_BY_TYPE}
    else:
        share = _index_labels()
    rows = {}
    # Reuse only the exact source text derived from a verified entity.
    # Large fields and excess rows are checked from the full record on demand.
    text_budget = 48 << 20
    pos = 1
    while restore is not None or len(rows) < _INDEX_MAX_ROWS:
        if not raw.startswith('"', pos):
            return None
        key, pos = decoder.raw_decode(raw, pos)
        if key in rows:
            raise ValueError("COMMITMENT_BASE_DUPLICATE_KEY")
        if not raw.startswith(':[', pos):
            return None
        start = pos + 1
        try:
            pair, pos = fast.raw_decode(raw, start)
            frame = _verified_frame(key, pair, known, canonical, checked=not known)
        except _UseReference:
            pair, pos = decoder.raw_decode(raw, start)
            frame = _verified_frame(key, pair, known, canonical)
        if restore is not None:
            # Retain the H4 frames required for proof and tail replay, but
            # no extra container of decoded pairs or row index.
            rows[key] = frame
            restore.restore_entity(key, kinds.get(pair[0], pair[0]), pair[1], _already_cloned=True)
        else:
            kind = share(pair[0])
            summary = (canonical._snapshot_summary(kind, key, pair[1])
                       if pair[1].get("entity_digest") == frame[-32:].hex() else None)
            if summary is not None:
                room, category, status, freshness, refs, evidence = summary
                summary = (share(room), share(category), share(status), share(freshness),
                           refs, evidence)
            text = None
            if summary is not None and text_budget > 0:
                value = search_text(kind, pair[1])
                size = sys.getsizeof(value)
                if len(value) <= 4096 and size <= text_budget:
                    text = value
                    text_budget -= size
            rows[key] = canonical._SnapshotRow(kind, start, pos, frame, summary, text)
        if pos == len(raw) - 1:
            return rows if restore is not None else MappingProxyType(rows)
        if not raw.startswith(",", pos):
            return None
        pos += 1
    return None


def restore_proven_snapshot(base, events, schema_gate, *, keep_replay_digests=False,
                            _document=None, _prepared=None):
    from . import state as canonical
    sequence, raw = base
    if type(sequence) is not int or not 1 <= sequence <= len(events):
        raise ValueError("COMMITMENT_BASE_SEQUENCE_INVALID")
    event = events[sequence - 1]
    if event["event_type"] != COMMITMENT_EVENT:
        raise ValueError("COMMITMENT_BASE_PROOF_MISSING")
    verify_prefix(event, events)
    state = canonical.CanonicalState(schema_gate=schema_gate)
    # The same immutable string has the same inner fingerprint. An equal
    # length or a freshly supplied fingerprint can never establish identity.
    with _proven_snapshot_lock:
        cache_key = next((key for key, item in _proven_snapshot_cache.items()
                          if isinstance(item, _Indexed) and item.document is not None
                          and item.document.state_json is raw), None)
    candidate = None
    if (_prepared is not None and _prepared[1].document is _document
            and _document is not None and _document.state_json is raw):
        cache_key, candidate = _prepared
    if cache_key is None:
        cache_key = _snapshot_key(raw)
    with _proven_snapshot_lock:
        known = _proven_snapshot_cache.get(cache_key)
    index = (candidate.rows if candidate is not None else
             known.rows if isinstance(known, _Indexed) else None)
    frames = None
    if index is None and cache_key and cache_key[0] >= _INDEX_MIN_BYTES:
        if cache_key[0] > _INDEX_MAX_BYTES or _over_row_budget(raw):
            frames = _read_rows(raw, known, state)
            if frames is None:
                state = canonical.CanonicalState(schema_gate=state._schema_gate)
        else:
            index = _index_rows(raw, known)
    if index is not None:
        blocks = (candidate.blocks if candidate is not None else
                  known.blocks if isinstance(known, _Indexed) else canonical._snapshot_blocks(index))
        state._entities = canonical._SnapshotEntities(raw, index, blocks)
        if keep_replay_digests:
            state.enable_replay_digest_cache()
    elif frames is not None:
        state._replay_digests = frames
    else:
        entities = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(entities, dict):
            raise ValueError("COMMITMENT_BASE_ENTITIES_INVALID")
        replay_digests = {}
        for key, pair in entities.items():
            replay_digests[key] = _verified_frame(key, pair, known, canonical)
            state.restore_entity(key, pair[0], pair[1], _already_cloned=True)
        del entities
        state._replay_digests = replay_digests
    # Always bind H4 and room scope to the proof in THIS verified Journal.
    try:
        verify_state(event["payload"], state)
    except BaseException:
        state.disable_replay_digest_cache()
        raise
    entry = known if isinstance(known, _Indexed) else True
    if index is not None:
        if (isinstance(_document, _Document) and _document.state_json is raw
                and sys.getsizeof(raw) <= _INDEX_MAX_BYTES
                and (entry is True or entry.document is not _document)):
            entry = _Indexed(index, _document, blocks)
        elif entry is True:
            entry = _Indexed(index, None, blocks)
    if cache_key is not None and known is not entry:
        with _proven_snapshot_lock:
            if len(_proven_snapshot_cache) >= _proven_snapshot_max and cache_key not in _proven_snapshot_cache:
                _proven_snapshot_cache.pop(next(iter(_proven_snapshot_cache)))
            if index is not None:
                for key in _proven_snapshot_cache:
                    _proven_snapshot_cache[key] = True
            _proven_snapshot_cache[cache_key] = entry
    if not keep_replay_digests:
        state.disable_replay_digest_cache()
    return state, sequence
