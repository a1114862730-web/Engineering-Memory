"""Detached JSON snapshots without serializing immutable payload strings."""
import json

from runtime.jcs import canonical_json


def detach_json_snapshot(value):
    """Preserve ``json.loads(canonical_json(value))`` read-side semantics.

    Rebuild every mutable occurrence (no deepcopy memo/borrowed containers).
    Share only builtin immutable strings, bools and None. Canonicalize the
    key-only skeleton to retain JCS ordering/key behavior; delegate numbers
    and uncommon types to the existing JCS implementation, including its
    rejection rules. This is a copy, never a digest or verification cache.
    """
    kind = type(value)
    if kind is str or kind is bool or value is None:
        return value
    if kind is dict:
        keys = json.loads(canonical_json(dict.fromkeys(value)))
        return {key: detach_json_snapshot(value[key]) for key in keys}
    if kind is list or kind is tuple:
        return [detach_json_snapshot(item) for item in value]
    return json.loads(canonical_json(value))
