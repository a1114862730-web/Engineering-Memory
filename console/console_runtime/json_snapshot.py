"""Detached JSON snapshots without serializing immutable payload strings."""
import json

from runtime.jcs import SAFE_INT_MAX, SAFE_INT_MIN, canonical_json


def detach_json_snapshot(value):
    """Preserve ``json.loads(canonical_json(value))`` read-side semantics.

    Rebuild every mutable occurrence (no deepcopy memo/borrowed containers).
    Share only builtin immutable strings, safe ints, bools and None. Sort plain
    ASCII dict keys directly to match RFC 8785 UTF-16 order without round-trip
    JSON serialization; delegate non-ASCII keys, out-of-range ints, floats, and
    subclasses to the existing JCS implementation, including its rejection rules.
    This is a copy, never a digest or verification cache.
    """
    kind = type(value)
    if kind is str or kind is bool or value is None:
        return value
    if kind is int:
        if SAFE_INT_MIN <= value <= SAFE_INT_MAX:
            return value
        return json.loads(canonical_json(value))
    if kind is dict:
        if all(type(key) is str and key.isascii() for key in value):
            keys = sorted(value)
        else:
            keys = json.loads(canonical_json(dict.fromkeys(value)))
        return {key: detach_json_snapshot(value[key]) for key in keys}
    if kind is list or kind is tuple:
        return [detach_json_snapshot(item) for item in value]
    return json.loads(canonical_json(value))
