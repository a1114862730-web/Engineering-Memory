"""Bounded selection.json history compaction and verifiable archive recovery.

Replaces unbounded recursive `upgrade.card.source_record` chains in terminal
V2 control records with a constant-depth `retired_history_anchor` while
preserving:
  1. Complete replay protection across every retired `first_request`
     (`receipt_id` and `request_fingerprint`) in O(1) JSON depth.
  2. Flat release ledger and latest terminal completion proof.
  3. Cryptographic SHA-256 binding to the exact immutable pre-compaction
     archive bytes, enabling byte-for-byte forensic verification and recovery.
"""
import copy
from enum import Enum
import hashlib
import json
from runtime.jcs import canonical_json

ANCHOR_KEY = "retired_history_anchor"
ANCHOR_SCHEMA = "EMH_SELECTION_HISTORY_ANCHOR_V1"


class RestoreIntent(Enum):
    """Sanctioned control-record write intent for verified compaction restore."""

    RESTORE_FROM_ARCHIVE = "V2_SELECTION_COMPACTION_RESTORE"
_ANCHOR_FIELDS = frozenset((
    "schema",
    "original_record_sha256",
    "archive_sha256",
    "original_bytes",
    "original_chain_length",
    "original_json_depth",
    "bound_selection_id",
    "bound_release_order",
    "retired_requests",
    "retired_releases",
    "latest_completion",
))


def json_nesting_depth(value, _depth=0):
    """Exact maximum container nesting depth of a JSON-compatible object."""
    if isinstance(value, dict):
        if not value:
            return _depth + 1
        return max(json_nesting_depth(v, _depth + 1) for v in value.values())
    if isinstance(value, list):
        if not value:
            return _depth + 1
        return max(json_nesting_depth(v, _depth + 1) for v in value)
    return _depth


def _valid_sha256(val):
    return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def validate_anchor(anchor, record=None):
    """Fail-closed structural and binding validation for retired_history_anchor."""
    from . import installation as i

    if not isinstance(anchor, dict) or set(anchor) != _ANCHOR_FIELDS:
        raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")
    if (anchor["schema"] != ANCHOR_SCHEMA
            or not _valid_sha256(anchor["original_record_sha256"])
            or not _valid_sha256(anchor["archive_sha256"])
            or type(anchor["original_bytes"]) is not int or anchor["original_bytes"] <= 0
            or type(anchor["original_chain_length"]) is not int or anchor["original_chain_length"] < 1
            or type(anchor["original_json_depth"]) is not int or anchor["original_json_depth"] < 1
            or not isinstance(anchor["bound_selection_id"], str) or not anchor["bound_selection_id"]
            or type(anchor["bound_release_order"]) is not int or anchor["bound_release_order"] < 0
            or not isinstance(anchor["retired_requests"], list)
            or not isinstance(anchor["retired_releases"], list) or not anchor["retired_releases"]
            or not isinstance(anchor["latest_completion"], dict)):
        raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")

    seen_req = set()
    for req in anchor["retired_requests"]:
        if (not isinstance(req, dict) or set(req) != {"receipt_id", "request_fingerprint"}
                or not isinstance(req["receipt_id"], str) or not req["receipt_id"].startswith("EFR-")
                or not _valid_sha256(req["request_fingerprint"])):
            raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")
        pair = (req["receipt_id"], req["request_fingerprint"])
        if pair in seen_req:
            raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")
        seen_req.add(pair)

    for rel in anchor["retired_releases"]:
        if (not isinstance(rel, dict)
                or set(rel) != {"release_order", "selection_id", "artifact_sha256",
                                "stage", "card_schema", "operation_id", "card_digest", "receipt_id"}
                or (rel["release_order"] is not None and type(rel["release_order"]) is not int)
                or (rel["selection_id"] is not None and not isinstance(rel["selection_id"], str))
                or (rel["artifact_sha256"] is not None and not _valid_sha256(rel["artifact_sha256"]))
                or (rel["card_digest"] is not None and not _valid_sha256(rel["card_digest"]))):
            raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")

    comp = anchor["latest_completion"]
    if (set(comp) != {"version", "predecessor_digest", "card_digest", "success"}
            or not _valid_sha256(comp["predecessor_digest"])
            or not _valid_sha256(comp["card_digest"])):
        raise i.InstallationError("SELECTION_HISTORY_ANCHOR_INVALID")
    i.finalization.validate(comp["success"])

    if record is not None:
        current = record.get("current") or {}
        if (current.get("selection_id") != anchor["bound_selection_id"]
                or current.get("release_order") != anchor["bound_release_order"]):
            raise i.InstallationError("SELECTION_HISTORY_ANCHOR_BINDING_MISMATCH")
        if record.get("release_floor", -1) < anchor["bound_release_order"]:
            raise i.InstallationError("SELECTION_HISTORY_ANCHOR_BINDING_MISMATCH")
    return anchor


def retired_request_pairs(record):
    """Return all retired (receipt_id, request_fingerprint) tuples from an anchor if present."""
    if not isinstance(record, dict):
        return ()
    anchor = record.get(ANCHOR_KEY)
    if not isinstance(anchor, dict):
        return ()
    out = []
    for item in anchor.get("retired_requests") or ():
        if isinstance(item, dict) and "receipt_id" in item and "request_fingerprint" in item:
            out.append((item["receipt_id"], item["request_fingerprint"]))
    return tuple(out)


def _extract_chain_facts(record):
    """Walk an active V2 selection upgrade chain and absorb any prior anchor."""
    from . import committed_upgrade as cu

    requests = {}  # (receipt_id, request_fingerprint) -> dict
    releases = []
    cur = record
    chain_len = 0

    def add_req(rid, fp):
        if isinstance(rid, str) and rid.startswith("EFR-") and _valid_sha256(fp):
            requests[(rid, fp)] = {"receipt_id": rid, "request_fingerprint": fp}

    while isinstance(cur, dict):
        # Absorb any prior compacted anchor so repeated compactions never lose history
        prior_anchor = cur.get(ANCHOR_KEY)
        if isinstance(prior_anchor, dict):
            for req in prior_anchor.get("retired_requests") or ():
                add_req(req.get("receipt_id"), req.get("request_fingerprint"))
            for rel in prior_anchor.get("retired_releases") or ():
                releases.append(copy.deepcopy(rel))

        rc = cur.get("rollout_completion")
        if isinstance(rc, dict):
            add_req(rc.get("receipt_id"), rc.get("request_fingerprint"))

        sel = cur.get("current") or {}
        art = (sel.get("artifact") or {}).get("archive_sha256")
        if "upgrade" not in cur or not isinstance(cur["upgrade"], dict):
            if not prior_anchor:
                releases.append({
                    "release_order": sel.get("release_order"),
                    "selection_id": sel.get("selection_id"),
                    "artifact_sha256": art if _valid_sha256(art) else None,
                    "stage": "BASE",
                    "card_schema": None,
                    "operation_id": None,
                    "card_digest": None,
                    "receipt_id": (rc or {}).get("receipt_id") if isinstance(rc, dict) else None,
                })
                chain_len += 1
            break

        u = cur["upgrade"]
        card = u.get("card") or {}
        fr = card.get("first_request") or {}
        add_req(fr.get("receipt_id"), fr.get("request_fingerprint"))
        if cu.is_normal(card):
            for b in ((card.get("normal_source") or {}).get("history") or {}).get("candidates") or ():
                add_req(b.get("receipt_id"), b.get("request_fingerprint"))

        releases.append({
            "release_order": sel.get("release_order"),
            "selection_id": sel.get("selection_id"),
            "artifact_sha256": art if _valid_sha256(art) else None,
            "stage": u.get("stage"),
            "card_schema": card.get("schema"),
            "operation_id": u.get("operation_id"),
            "card_digest": u.get("card_digest") if _valid_sha256(u.get("card_digest")) else None,
            "receipt_id": fr.get("receipt_id"),
        })
        chain_len += 1
        cur = card.get("source_record")

    sorted_requests = [requests[k] for k in sorted(requests)]
    return chain_len, sorted_requests, releases


def compact_selection_bytes(raw_bytes):
    """Compact a terminal COMPLETE V2 selection.json into O(1)-depth anchored form.

    Returns `(compacted_bytes, archive_bytes, report)` where `archive_bytes` is
    the exact immutable original bytes bound by `archive_sha256`.
    """
    from . import installation as i

    raw_bytes = bytes(raw_bytes)
    try:
        record = json.loads(raw_bytes.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise i.InstallationError("SELECTION_COMPACT_INVALID_JSON") from exc

    if (not isinstance(record, dict)
            or record.get("version") != i.VERSION_V2
            or record.get("pending") is not None
            or (record.get("guard") or {}).get("mode") != "V2_WRITABLE"
            or (record.get("guard") or {}).get("operation") is not None):
        raise i.InstallationError("SELECTION_NOT_TERMINAL_WRITABLE")

    u = record.get("upgrade")
    if not isinstance(u, dict) or u.get("stage") != "COMPLETE" or not isinstance(u.get("completion"), dict):
        raise i.InstallationError("SELECTION_NO_COMPLETE_UPGRADE_CHAIN")

    i.validate_control_record_structure(record)

    before_depth = json_nesting_depth(record)
    chain_len, retired_requests, retired_releases = _extract_chain_facts(record)
    archive_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    original_record_sha256 = hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()

    anchor = {
        "schema": ANCHOR_SCHEMA,
        "original_record_sha256": original_record_sha256,
        "archive_sha256": archive_sha256,
        "original_bytes": len(raw_bytes),
        "original_chain_length": chain_len,
        "original_json_depth": before_depth,
        "bound_selection_id": record["current"]["selection_id"],
        "bound_release_order": record["current"]["release_order"],
        "retired_requests": retired_requests,
        "retired_releases": retired_releases,
        "latest_completion": copy.deepcopy(u["completion"]),
    }

    compacted = {k: copy.deepcopy(v) for k, v in record.items() if k != "upgrade"}
    compacted[ANCHOR_KEY] = anchor

    # Fail-closed structural & binding self-verification before returning
    i.validate_control_record_structure(compacted)
    validate_anchor(compacted[ANCHOR_KEY], compacted)

    compacted_bytes = (json.dumps(compacted, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    after_depth = json_nesting_depth(compacted)
    verify_compacted_archive(compacted_bytes, raw_bytes)

    report = {
        "before_bytes": len(raw_bytes),
        "after_bytes": len(compacted_bytes),
        "bytes_saved": len(raw_bytes) - len(compacted_bytes),
        "reduction_pct": round((1.0 - len(compacted_bytes) / max(1, len(raw_bytes))) * 100.0, 2),
        "before_json_depth": before_depth,
        "after_json_depth": after_depth,
        "retired_chain_length": chain_len,
        "retired_requests_count": len(retired_requests),
        "retired_releases_count": len(retired_releases),
        "archive_sha256": archive_sha256,
        "compacted_sha256": hashlib.sha256(compacted_bytes).hexdigest(),
    }
    return compacted_bytes, raw_bytes, report


def verify_compacted_archive(compacted_bytes, archive_bytes):
    """Cryptographically verify a compacted selection against its archived pre-compaction bytes."""
    from . import installation as i

    compacted = json.loads(bytes(compacted_bytes).decode("utf-8"))
    anchor = compacted.get(ANCHOR_KEY)
    validate_anchor(anchor, compacted)
    if hashlib.sha256(bytes(archive_bytes)).hexdigest() != anchor["archive_sha256"]:
        raise i.InstallationError("SELECTION_ARCHIVE_SHA256_MISMATCH")
    try:
        original = json.loads(bytes(archive_bytes).decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise i.InstallationError("SELECTION_ARCHIVE_INVALID_JSON") from exc
    if hashlib.sha256(canonical_json(original).encode("utf-8")).hexdigest() != anchor["original_record_sha256"]:
        raise i.InstallationError("SELECTION_ARCHIVE_CANONICAL_MISMATCH")
    chain_len, reqs, rels = _extract_chain_facts(original)
    if (chain_len != anchor["original_chain_length"]
            or reqs != anchor["retired_requests"]
            or rels != anchor["retired_releases"]):
        raise i.InstallationError("SELECTION_ARCHIVE_FACTS_MISMATCH")
    return {
        "verified": True,
        "archive_sha256": anchor["archive_sha256"],
        "original_bytes": len(archive_bytes),
        "retired_requests_count": len(reqs),
        "retired_releases_count": len(rels),
    }


def restore_original_from_archive(compacted_bytes, archive_bytes, *, expected_compacted_sha256):
    """Verify and recover exact pre-compaction selection.json bytes for rollback.

    Fail-closed requirements:
    1. `expected_compacted_sha256` MUST be the independently saved digest recorded
       at compaction time (never computed on-the-fly from the target file).
    2. Current `compacted_bytes` MUST match `expected_compacted_sha256` byte-for-byte.
    3. `guard.revision`, `restart_policy`, `release_order`, and `release_floor` MUST
       match the pre-compaction archive so restoring can never clobber post-compaction
       upgrades, restart-policy changes, or revision advances.
    """
    from . import installation as i

    if not _valid_sha256(expected_compacted_sha256):
        raise i.InstallationError("SELECTION_RESTORE_EXPECTED_SHA256_REQUIRED")

    compacted_bytes = bytes(compacted_bytes)
    archive_bytes = bytes(archive_bytes)

    actual_compacted_sha = hashlib.sha256(compacted_bytes).hexdigest()
    if actual_compacted_sha != expected_compacted_sha256:
        raise i.InstallationError("SELECTION_RESTORE_TARGET_CHANGED")

    verify_compacted_archive(compacted_bytes, archive_bytes)

    compacted = json.loads(compacted_bytes.decode("utf-8"))
    original = json.loads(archive_bytes.decode("utf-8"))

    if (compacted.get("guard") or {}).get("revision") != (original.get("guard") or {}).get("revision"):
        raise i.InstallationError("SELECTION_RESTORE_REVISION_CHANGED")
    if canonical_json(compacted.get("restart_policy")) != canonical_json(original.get("restart_policy")):
        raise i.InstallationError("SELECTION_RESTORE_RESTART_POLICY_CHANGED")
    if ((compacted.get("current") or {}).get("release_order") != (original.get("current") or {}).get("release_order")
            or compacted.get("release_floor") != original.get("release_floor")):
        raise i.InstallationError("SELECTION_RESTORE_ORDER_CHANGED")

    return archive_bytes


def _canonical_control_bytes(record):
    return (
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def restore_transition(intent, authoritative_record, proposed_record):
    """Central C2B policy check for restoring a compacted selection record from its archive.

    Enforces fail-closed equivalence between the live compacted authoritative record and
    the proposed restored archive record: no pending operation, exact retired_history_anchor
    digest match, and unchanged order/floor/guard.revision/restart_policy/current/owner.
    """
    from . import installation as i

    if intent is not RestoreIntent.RESTORE_FROM_ARCHIVE:
        raise i.InstallationError("WRITE_INTENT_UNKNOWN")
    if not isinstance(authoritative_record, dict) or not isinstance(proposed_record, dict):
        raise i.InstallationError("SELECTION_RESTORE_INVALID_RECORD")
    if authoritative_record.get("pending") is not None or proposed_record.get("pending") is not None:
        raise i.InstallationError("SELECTION_RESTORE_PENDING_PRESENT")
    anchor = authoritative_record.get(ANCHOR_KEY)
    if not isinstance(anchor, dict) or anchor.get("schema") != ANCHOR_SCHEMA:
        raise i.InstallationError("SELECTION_RESTORE_NO_ANCHOR")
    if ANCHOR_KEY in proposed_record:
        raise i.InstallationError("SELECTION_RESTORE_ARCHIVE_HAS_ANCHOR")
    expected_orig_sha = anchor.get("original_record_sha256")
    expected_archive_sha = anchor.get("archive_sha256")
    if not _valid_sha256(expected_orig_sha) or not _valid_sha256(expected_archive_sha):
        raise i.InstallationError("SELECTION_RESTORE_ARCHIVE_DIGEST_MISMATCH")
    if (hashlib.sha256(canonical_json(proposed_record).encode("utf-8")).hexdigest() != expected_orig_sha
            or hashlib.sha256(_canonical_control_bytes(proposed_record)).hexdigest() != expected_archive_sha):
        raise i.InstallationError("SELECTION_RESTORE_ARCHIVE_DIGEST_MISMATCH")
    if (authoritative_record.get("version") != proposed_record.get("version")
            or authoritative_record.get("owner_sid") != proposed_record.get("owner_sid")
            or authoritative_record.get("release_floor") != proposed_record.get("release_floor")
            or authoritative_record.get("current") != proposed_record.get("current")):
        raise i.InstallationError("SELECTION_RESTORE_ORDER_CHANGED")
    if ((authoritative_record.get("guard") or {}).get("revision")
            != (proposed_record.get("guard") or {}).get("revision")
            or (authoritative_record.get("guard") or {}).get("mode")
            != (proposed_record.get("guard") or {}).get("mode")):
        raise i.InstallationError("SELECTION_RESTORE_REVISION_CHANGED")
    if (canonical_json(authoritative_record.get("restart_policy"))
            != canonical_json(proposed_record.get("restart_policy"))):
        raise i.InstallationError("SELECTION_RESTORE_RESTART_POLICY_CHANGED")
    return None


def restore_selection_file_under_lock(
    manager,
    archive_bytes,
    *,
    expected_compacted_sha256,
    timeout=10,
    _before_lock_hook=None,
):
    """Hold the real Installation control write lock, re-verify live selection.json,
    and persist the restored archive exclusively through `Installation.save()`.

    Eliminates any parallel file-replacement path: `Installation.save()` enforces the
    sole `_CONTROL_RECORD_WRITE_CAPABILITY`, real `_owned_control_lock(root)`, raw-byte
    compare-and-swap, `authorize_control_write()`, Windows `WRITE_THROUGH` durability,
    and post-write readback digest verification.
    """
    from . import installation as i

    if not isinstance(manager, i.Installation):
        raise i.InstallationError("CONTROL_RECORD_WRITE_WITHOUT_LOCK")
    if not _valid_sha256(expected_compacted_sha256):
        raise i.InstallationError("SELECTION_RESTORE_EXPECTED_SHA256_REQUIRED")

    selection_path = manager.root / i.RECORD
    # Phase 1: pre-check before acquiring write lock (fast fail on obviously stale restore)
    pre_bytes = selection_path.read_bytes()
    restore_original_from_archive(
        pre_bytes,
        archive_bytes,
        expected_compacted_sha256=expected_compacted_sha256,
    )

    if _before_lock_hook is not None:
        _before_lock_hook()

    # Phase 2: acquire the REAL exclusive Installation control write lock, re-read live
    # bytes, re-verify, and delegate persistence exclusively to manager.save().
    with manager.locked(timeout=timeout):
        live_bytes = selection_path.read_bytes()
        recovered = restore_original_from_archive(
            live_bytes,
            archive_bytes,
            expected_compacted_sha256=expected_compacted_sha256,
        )
        restored_record = json.loads(recovered.decode("utf-8"))
        if _canonical_control_bytes(restored_record) != recovered:
            raise i.InstallationError("SELECTION_RESTORE_NON_CANONICAL_ARCHIVE")
        written = manager.save(
            restored_record,
            intent=RestoreIntent.RESTORE_FROM_ARCHIVE,
            expected_control_sha256=expected_compacted_sha256,
        )
        if written != recovered:
            raise i.InstallationError("SELECTION_RESTORE_READBACK_MISMATCH")
        return {
            "restored": True,
            "before_sha256": expected_compacted_sha256,
            "after_sha256": hashlib.sha256(written).hexdigest(),
            "restored_bytes": len(written),
        }
