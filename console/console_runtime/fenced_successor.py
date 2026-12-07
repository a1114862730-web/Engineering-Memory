"""One explicit successor of a V1/V2 FENCE, never a force-writable path."""
import copy
import json
from pathlib import Path
from . import artifact_verification as artifacts
from . import task_identity_compat as compat

VERSION = "EMH_FENCED_ROLLOUT_SUCCESSOR_V1"
CARD_VERSION = "EMH_FENCED_ROLLOUT_SUCCESSOR_CARD_V1"
EXTRA_FIELDS = {"predecessor", "identity_compatibility", "fenced_control_sha256", "fenced_revision"}
CARD_FIELDS = {"predecessor_card", "fenced_control_sha256", "fenced_revision",
               "identity_compatibility", "target_artifact", "predecessor_card_file"}


def validate_extension(h):
    from . import rollout_handoff as base
    old = h["predecessor"]
    if not isinstance(old, dict) or old.get("version") not in (base.VERSION, base.CROSS_BOOT_VERSION):
        base.error("FENCED_SUCCESSOR_PREDECESSOR_INVALID")
    base.validate(old)
    if old["status"] != "FENCED":
        base.error("FENCED_SUCCESSOR_PREDECESSOR_INVALID")
    if (not artifacts.valid_digest(h["fenced_control_sha256"])
            or type(h["fenced_revision"]) is not int or h["fenced_revision"] <= old["old_revision"]):
        base.error("FENCED_SUCCESSOR_PREDECESSOR_INVALID")
    # The previous FENCE is preserved byte-for-value, including its authority,
    # proof and reserved operation. Only the new binding fields differ.
    for key in base.FIELDS - {"version", "status", "card_digest", "new_operation_id",
                              "new_request_fingerprint", "target_artifact", "authorization_ref"}:
        if h[key] != old[key]:
            base.error("FENCED_SUCCESSOR_HISTORY_CHANGED")
    if (h["new_operation_id"] in (old["new_operation_id"], old["old_pending"]["id"])
            or h["new_request_fingerprint"] in (old["new_request_fingerprint"], old["proof"]["request_fingerprint"])
            or h["target_artifact"] in (old["target_artifact"], old["old_current"]["artifact"])
            or not isinstance(h["identity_compatibility"], list)):
        base.error("FENCED_SUCCESSOR_NOT_DISTINCT")
    for witness in h["identity_compatibility"]:
        compat.validate(witness)


def check_card(card):
    from . import rollout_handoff as base
    old_card = card["predecessor_card"]
    if old_card.get("schema") != base.CARD_VERSION:
        base.error("FENCED_SUCCESSOR_CARD_INVALID")
    base.validate_card(old_card)
    if (not artifacts.valid_digest(card["fenced_control_sha256"])
            or type(card["fenced_revision"]) is not int
            or card["fenced_revision"] <= card["old_revision"]
            or card["target_artifact"] != {"archive_sha256": card["carrier"]["archive_sha256"],
                                          "manifest_sha256": card["carrier"]["manifest_sha256"]}
            or not isinstance(card["identity_compatibility"], list)):
        base.error("FENCED_SUCCESSOR_CARD_INVALID")
    for key in ("project_id", "old_control_sha256", "old_revision", "old_operation_id",
                "old_receipt", "canonical_revision"):
        if card[key] != old_card[key]:
            base.error("FENCED_SUCCESSOR_HISTORY_CHANGED")
    _, old_fp, _, old_new_fp = base.validate_card(old_card)
    _, new_fp = base.receipt_binding(card["new_receipt"])
    if (new_fp in (old_fp, old_new_fp)
            or card["new_operation_id"] in (old_card["old_operation_id"], old_card["new_operation_id"])
            or card["target_artifact"]["archive_sha256"] == old_card["carrier"]["archive_sha256"]):
        base.error("FENCED_SUCCESSOR_NOT_DISTINCT")


def predecessor_digest(card):
    # The original card's exact bytes are supplied separately, not reserialized.
    # The execution card envelope carries its raw-byte SHA; the preserved FENCE
    # pins that digest. The normalized predecessor content is also fully checked.
    ref = card["predecessor_card_file"]
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"} or not artifacts.valid_digest(ref["sha256"]):
        from .rollout_handoff import error
        error("FENCED_SUCCESSOR_CARD_INVALID")
    from . import windows_installation as windows
    path = Path(ref["path"])
    with windows.path_guard(path):
        raw = path.read_bytes()
    if artifacts.digest_bytes(raw) != ref["sha256"] or json.loads(raw) != card["predecessor_card"]:
        from .rollout_handoff import error
        error("FENCED_SUCCESSOR_PREDECESSOR_CARD_CHANGED")
    return ref["sha256"]


def check_binding(manager, record, card, digest):
    from . import rollout_handoff as base
    from . import installation as i
    check_card(card)
    old_digest = predecessor_digest(card)
    h = record.get("rollout_handoff")
    if not h:
        base.error("FENCED_SUCCESSOR_REQUIRES_FENCE")
    if h["version"] == VERSION:
        if h["card_digest"] != digest or h["predecessor"]["card_digest"] != old_digest:
            base.error("HANDOFF_REPLAY_BINDING_CHANGED")
        return
    old = card["predecessor_card"]
    _, old_fp, _, reserved_fp = base.validate_card(old)
    if (h["card_digest"] != old_digest or h["status"] != "FENCED" or record["guard"]["mode"] != "WRITE_BLOCKED"
            or record["pending"]["stage"] != "containment"
            or record["pending"]["id"] != old["old_operation_id"]
            or record["guard"]["revision"] != card["fenced_revision"]
            or artifacts.digest_file(manager.root / i.RECORD) != card["fenced_control_sha256"]
            or h["old_control_sha256"] != old["old_control_sha256"]
            or h["old_revision"] != old["old_revision"]
            or h["proof"]["request_fingerprint"] != old_fp
            or h["new_request_fingerprint"] != reserved_fp
            or h["new_operation_id"] != old["new_operation_id"]
            or h["authorization_ref"] != old["authorization_ref"]
            or h["target_artifact"] != {"archive_sha256":old["carrier"]["archive_sha256"],
                                        "manifest_sha256":old["carrier"]["manifest_sha256"]}):
        base.error("FENCED_SUCCESSOR_BINDING_CHANGED")
    compat.check_tasks(manager, record, card["identity_compatibility"], require_stopped=True)


def image(record, card, digest):
    from . import rollout_handoff as base
    after = copy.deepcopy(record)
    old = copy.deepcopy(record["rollout_handoff"])
    marker = after["rollout_handoff"]
    marker.update(version=VERSION, predecessor=old,
        fenced_control_sha256=card["fenced_control_sha256"], fenced_revision=card["fenced_revision"],
        identity_compatibility=copy.deepcopy(card["identity_compatibility"]),
        card_digest=digest, new_operation_id=card["new_operation_id"],
        new_request_fingerprint=base.receipt_binding(card["new_receipt"])[1],
        target_artifact=copy.deepcopy(card["target_artifact"]), authorization_ref=card["authorization_ref"])
    after["guard"]["revision"] += 1
    return after


def execute(manager, card, digest):
    from . import rollout_handoff as base
    from . import rollout_finalization as f
    from . import installation as i
    with f.lifetime(manager):
        with manager.locked(timeout=10):
            record = manager.read()
            base.qualify(manager, record, card, child=True)
            check_binding(manager, record, card, digest)
            if record["rollout_handoff"]["version"] != VERSION:
                with base.boot_owner_exclusion(manager, record), manager.store_exclusive(record) as lock:
                    token = f._STORE.set(lock)
                    proposed = image(record, card, digest)
                    auth = base._AUTHORITY.set({"manager":manager, "card":card, "prepared":proposed,
                                               "successor_digest":digest})
                    try:
                        manager.save(proposed, intent=i.WriteIntent.V2_FENCED_HANDOFF_SUCCESSOR,
                                     expected_control_sha256=card["fenced_control_sha256"])
                    finally:
                        base._AUTHORITY.reset(auth)
                        f._STORE.reset(token)
        return base.execute_admitted(manager, card, digest)
