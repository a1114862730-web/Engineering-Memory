"""One explicitly pinned successor for an unattempted TASKS_READY upgrade.

The intermediate stop uses only shapes accepted by the predecessor reader.
All durable writes use Installation.save, its lock, CAS and closed intents.
"""
import copy
import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import committed_upgrade as u

VERSION = "EMH_TASKS_READY_SUCCESSOR_V1"
CARD_VERSION = "EMH_TASKS_READY_SUCCESSOR_CARD_V1"
INTENTS = ("V2_UPGRADE_SUCCESSOR_RESERVE", "V2_UPGRADE_SUCCESSOR_BIND")
PROJECTIONS = {
    INTENTS[0]: ("upgrade/stage", "pending", "guard/revision"),
    INTENTS[1]: ("upgrade", "pending", "current", "guard/controller", "guard/generation", "guard/revision"),
}
PROOF_FIELDS = {"store_token", "canonical_revision", "audit_sha256", "audit_bytes", "boot"}
_AUTHORITY = ContextVar("tasks_ready_successor_authority", default=None)


def error(code):
    u.error(code)


def validate_card(card, *, template=False):
    from . import installation as i
    if (not isinstance(card, dict) or set(card) != u.CARD_FIELDS | {"no_effect_proof"}
            or card.get("schema") != CARD_VERSION):
        error("SUCCESSOR_CARD_INVALID")
    source = card["source_record"]
    if (not isinstance(source, dict) or source.get("version") != i.VERSION_V2
            or source.get("restart_policy") is not None or "migration" in source
            or source.get("guard", {}).get("mode") != "WRITE_BLOCKED"
            or source["guard"].get("operation") is not None):
        error("SUCCESSOR_SOURCE_OUTSIDE_SUPPORT")
    old = u.validate(source)
    if (old["version"] != u.VERSION or old["card"]["schema"] != u.CARD_VERSION
            or old["stage"] != "TASKS_READY"
            or any(old[k] is not None for k in ("attempt", "first_write", "completion"))):
        error("SUCCESSOR_SOURCE_OUTSIDE_SUPPORT")
    with i._validated_upgrade_scope(source):
        i.validate_control_record_structure(source)
    i.validate_guard(source)
    # Validate the inherited fields against the original committed predecessor;
    # the real source remains the complete TASKS_READY record in this card.
    base = {k: copy.deepcopy(v) for k, v in card.items() if k != "no_effect_proof"}
    base.update(schema=u.CARD_VERSION, source_record=old["card"]["source_record"])
    with u._validated_source_scope(old["card"]["source_record"], old["card"].get("control_root")):
        u.validate_card(base)
    if (card["owner_sid"] != source["owner_sid"]
            or card["control_root"] != old["card"]["control_root"]
            or card["release_order"] <= source["current"]["release_order"]
            or card["carrier"]["archive_sha256"] == source["current"]["artifact"]["archive_sha256"]
            or card["first_request"]["receipt_id"] == old["card"]["first_request"]["receipt_id"]
            or card["first_request"]["request_fingerprint"] == old["card"]["first_request"]["request_fingerprint"]):
        error("SUCCESSOR_DISTINCT_BINDING_REQUIRED")
    proof = card["no_effect_proof"]
    if template and proof is None:
        return card
    if (not isinstance(proof, dict) or set(proof) != PROOF_FIELDS
            or not isinstance(proof["store_token"], dict)
            or not isinstance(proof["canonical_revision"], str)
            or not proof["canonical_revision"].startswith("journal:")
            or not i.artifacts.valid_digest(proof["audit_sha256"])
            or type(proof["audit_bytes"]) is not int or proof["audit_bytes"] < 0
            or not isinstance(proof["boot"], str) or not proof["boot"]):
        error("SUCCESSOR_PROOF_REQUIRED")
    token = proof["store_token"]
    if (set(token) != {"store_file_identity", "sha256", "bytes", "rows", "physical_class",
                       "last_sequence", "last_record_digest"}
            or not i.artifacts.valid_digest(token["sha256"])
            or not isinstance(token["store_file_identity"], list) or len(token["store_file_identity"]) != 2
            or any(type(x) is not int or x < 0 for x in token["store_file_identity"])
            or any(type(token[k]) is not int or token[k] < 0 for k in ("bytes", "rows", "last_sequence"))
            or token["physical_class"] not in ("PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT", "V2_OR_MIXED_VALID_CHAIN")
            or token["last_record_digest"] is not None and not i.artifacts.valid_digest(token["last_record_digest"])):
        error("SUCCESSOR_STORE_TOKEN_INVALID")
    return card


def reservation(card):
    after = u.revised(card["source_record"], stage="REVOKED")
    after["pending"] = {"id": u.operation(card), "kind": "stop", "stage": "intent",
        "before": copy.deepcopy(after["current"]), "target": copy.deepcopy(after["current"]),
        "retirement": {}}
    return after


def bridge(record, card):
    return record == reservation(card)


def image(before, card, target, generation, tunnel):
    from . import installation as i
    after = copy.deepcopy(before)
    upgrade = {"version": VERSION, "card": copy.deepcopy(card), "card_digest": u.control_digest(card),
        "operation_id": u.operation(card), "stage": "TARGET_BOUND", "target": target,
        "generation": generation, "tunnel": tunnel, "attempt": None, "first_write": None,
        "completion": None}
    after.update(upgrade=upgrade, current=copy.deepcopy(target), pending=u.pending_for(upgrade))
    after["guard"].update(controller=copy.deepcopy(target), generation=copy.deepcopy(generation),
                            revision=before["guard"]["revision"] + 1)
    if len(json.dumps(after, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")) + 1 > i.control_record_limit(after):
        error("SUCCESSOR_RECORD_TOO_LARGE")
    return after


def reject_revoked_request(record, fingerprint, receipt_id):
    upgrade = record.get("upgrade") or {}
    if upgrade.get("version") != VERSION:
        return
    card = validate_card(upgrade["card"])
    old = card["source_record"]["upgrade"]["card"]["first_request"]
    if fingerprint == old["request_fingerprint"] or receipt_id == old["receipt_id"]:
        error("SUCCESSOR_OLD_REQUEST_REVOKED")


def transition(name, before, after):
    if name == INTENTS[0]:
        scope = _AUTHORITY.get()
        if not scope:
            error("SUCCESSOR_PRIVATE_AUTHORITY_REQUIRED")
        card = validate_card(scope[1])
        if before != card["source_record"] or after != reservation(card):
            error("SUCCESSOR_SOURCE_CHANGED")
    elif name == INTENTS[1]:
        new = u.validate(after)
        card = validate_card(new["card"])
        if (not bridge(before, card) or after != image(before, card, new["target"],
                new["generation"], new["tunnel"])):
            error("SUCCESSOR_BRIDGE_CHANGED")
    else:
        error("SUCCESSOR_EDGE_INVALID")


def quiescent(manager, source, *, disabled=False, retained=False):
    from . import installation as i, selected_artifact_recovery as carrier
    if not retained:
        carrier._writer_idle(manager.root / "runtime-owner")
    u.assert_target_tasks(manager, source, stopped=disabled)
    for expected in source["guard"]["generation"]["tasks"].values():
        task = manager.scheduler.observe(expected["name"])
        if task["instances"] or task["state"] in (2, 4):
            error("SUCCESSOR_OLD_TASK_ACTIVE")
    if i.windows.listener_pids(source["current"]["port"]):
        error("SUCCESSOR_LISTENER_PRESENT")
    if any(i.read_record(manager.root / name) is not None for name in
           (i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT)):
        error("SUCCESSOR_RUNTIME_RESIDUE")
    tasks = {t["name"]: manager.scheduler.observe(t["name"])
             for t in source["guard"]["generation"]["tasks"].values()}
    snapshot = i.windows.rollout_writer_snapshot(tasks=tasks,
        source_root=source["current"]["roots"]["install_root"], before=source["current"],
        legacy=None, carrier=None, bound_members=())
    if any(member.blocking for member in i.writers.cohort(snapshot)):
        error("SUCCESSOR_OLD_WRITER_PRESENT")


def no_effect(manager, card):
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    from runtime.jcs import jcs_sha256_hex
    boot = i.windows.boot_session_identity()
    source = card["source_record"]
    old_request = source["upgrade"]["card"]["first_request"]
    requests = (old_request, card["first_request"])
    path = Path(source["guard"]["production"]["path"])
    token = i.first_write_token(path)
    store = CandidateStore(path, read_only=True)
    if any(store.by_receipt_id(request["receipt_id"]) for request in requests):
        error("SUCCESSOR_RECEIPT_EFFECT_PRESENT")
    if any(candidate.get("evidence", {}).get("content_hash") in
           {r["request_fingerprint"] for r in requests} for candidate in store.all()):
        error("SUCCESSOR_RECEIPT_EFFECT_PRESENT")
    roots = i._roots(source["current"])
    with CanonicalSession(str(roots.data_root / "canonical-main")) as session:
        session.require_current_projection()
        revision = session.canonical_revision()
        for event in session.engine.journal.events:
            entity = event.get("payload", {}).get("entity", {})
            if any(entity.get("source_revision") == r["receipt_id"]
                   or entity.get("content_hash") == r["request_fingerprint"] for r in requests):
                error("SUCCESSOR_CANONICAL_EFFECT_PRESENT")
    audit = ((roots.runtime_root / "gateway-audit") if source["current"]["layout"] == "legacy"
             else roots.data_root / "audit") / "receipts.jsonl"
    raw = audit.read_bytes() if audit.exists() else b""
    try:
        for line in raw.splitlines():
            row = json.loads(line)
            if not isinstance(row, dict):
                error("SUCCESSOR_AUDIT_UNKNOWN")
            if row.get("input_reference") not in {"receipt:" + r["receipt_id"] for r in requests}:
                continue
            if row.pop("receipt_digest", None) != jcs_sha256_hex(row):
                error("SUCCESSOR_AUDIT_UNKNOWN")
            result = row.get("result", {})
            if (row.get("action") == "receipt.submit" and (
                    row.get("metadata", {}).get("audit_phase") is not None
                    or result.get("canonical_write") is not False
                    or result.get("ingestion_status") not in ("REJECTED", "CONFLICT")
                    or row.get("canonical_before") != row.get("canonical_after"))):
                error("SUCCESSOR_AUDIT_EFFECT_UNKNOWN")
    except (ValueError, TypeError, AttributeError):
        error("SUCCESSOR_AUDIT_UNKNOWN")
    if i.first_write_token(path) != token:
        error("SUCCESSOR_STORE_CHANGED")
    u.source_history(manager, source["upgrade"]["card"])
    if i.windows.boot_session_identity() != boot:
        error("SUCCESSOR_BOOT_SESSION_CHANGED")
    return {"store_token": token, "canonical_revision": revision,
        "audit_sha256": i.artifacts.digest_bytes(raw), "audit_bytes": len(raw),
        "boot": boot}


def check_capacity(source, reserved, bound):
    """Prove both write images fit before retirement; capacity grants no authority."""
    from . import installation as i
    encoded = lambda value: len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode("utf-8")) + 1
    if (encoded(reserved) > i.control_record_limit(source)
            or encoded(bound) + 64 * 1024 > i.control_record_limit(bound)):
        error("UPGRADE_CONTROL_CAPACITY_INSUFFICIENT")


def preflight(manager, card, *, template=False):
    from . import installation as i, selected_artifact_recovery as carrier
    validate_card(card, template=template)
    installation_binding(manager, card)
    source = manager.read()
    if (source != card["source_record"]
            or i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]):
        error("SUCCESSOR_SOURCE_CHANGED")
    for root in (manager.root, manager.root / "first-write-scope", manager.root / "runtime-owner",
                 Path(source["guard"]["production"]["lock_root"]),
                 i._roots(source["current"]).data_root / "canonical-main"):
        carrier._writer_idle(root)
    quiescent(manager, source)
    target, generation, tunnel = u.target_plan(manager, card)
    manager._verify_stores(target)
    proof = no_effect(manager, card)
    if not template and proof != card["no_effect_proof"]:
        error("SUCCESSOR_NO_EFFECT_BASELINE_CHANGED")
    observed_card = dict(card, no_effect_proof=proof)
    if template:
        target, generation, tunnel = u.target_plan(manager, observed_card)
    reserved = reservation(observed_card)
    bound = image(reserved, observed_card, target, generation, tunnel)
    u.validate(bound)
    check_capacity(source, reserved, bound)
    if manager.read() != source:
        error("SUCCESSOR_SOURCE_CHANGED")
    return {"status": "SUCCESSOR_PLAN_OBSERVED" if template else "SUCCESSOR_PREFLIGHT_PASS",
        "operation_id": None if template else u.operation(card), "no_effect_proof": proof,
        "target": target, "generation": generation, "tunnel": tunnel,
        "mutation_performed": False, "authority_issued": False}


def installation_binding(manager, card):
    from . import installation as i
    if (i.windows.path_key(manager.root) != i.windows.path_key(card["control_root"])
            or i.windows.current_sid() != card["owner_sid"]):
        error("SUCCESSOR_OWNER_OR_ROOT_CHANGED")


@contextmanager
def leases(manager, card):
    from . import installation as i
    with i.finalization.lifetime(manager):
        owner = WriterLock(str(manager.root / "runtime-owner"))
        journal = WriterLock(str(i._roots(card["source_record"]["current"]).data_root / "canonical-main"))
        try:
            owner.acquire()
        except WriterAlreadyActiveError:
            error("SUCCESSOR_RUNTIME_OWNER_ACTIVE")
        try:
            with manager.locked(timeout=10), manager.store_exclusive(manager.read()) as store:
                try:
                    journal.acquire()
                except WriterAlreadyActiveError:
                    error("SUCCESSOR_JOURNAL_WRITER_ACTIVE")
                token = _AUTHORITY.set((manager, card, i._execution_identity(), owner, store, journal))
                try:
                    yield
                finally:
                    _AUTHORITY.reset(token)
                    journal.release()
        finally:
            owner.release()


def writer_proof(manager, before, after, name):
    from . import installation as i
    scope = _AUTHORITY.get()
    if (not scope or scope[0] is not manager or scope[2] != i._execution_identity()
            or not all(lock.held for lock in scope[3:])):
        error("SUCCESSOR_PRIVATE_AUTHORITY_REQUIRED")
    i.finalization.require_lease(manager)
    card = validate_card(scope[1])
    installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    quiescent(manager, card["source_record"], disabled=True, retained=True)
    if no_effect(manager, card) != card["no_effect_proof"]:
        error("SUCCESSOR_NO_EFFECT_BASELINE_CHANGED")
    if name == INTENTS[0]:
        if i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]:
            error("SUCCESSOR_SOURCE_CHANGED")
    elif name == INTENTS[1]:
        target, generation, tunnel = u.target_plan(manager, card)
        if after != image(before, card, target, generation, tunnel):
            error("SUCCESSOR_TARGET_CHANGED")


def apply(manager, card):
    validate_card(card)
    installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    with leases(manager, card):
        before = manager.read()
        if before == card["source_record"]:
            quiescent(manager, before, retained=True)
            # Freeze the complete target image and its bounded serialization
            # before retiring even a task definition or the old request permit.
            target, generation, tunnel = u.target_plan(manager, card)
            image(reservation(card), card, target, generation, tunnel)
            if no_effect(manager, card) != card["no_effect_proof"]:
                error("SUCCESSOR_NO_EFFECT_BASELINE_CHANGED")
            for task in before["guard"]["generation"]["tasks"].values():
                manager.scheduler.enable(task["name"], task["identity"], False)
            before = u.commit(manager, reservation(card), INTENTS[0])
        if not bridge(before, card):
            error("SUCCESSOR_BRIDGE_CHANGED")
        target, generation, tunnel = u.target_plan(manager, card)
        u.commit(manager, image(before, card, target, generation, tunnel), INTENTS[1])
    return u.resume(manager, card)


def action(manager, card, name):
    if name == "upgrade-successor-plan":
        return preflight(manager, card, template=True)
    if name == "upgrade-successor-preflight":
        return preflight(manager, card)
    record = manager.read()
    if name == "upgrade-successor-status":
        if record == card["source_record"] or bridge(record, card):
            return {"status": "SUCCESSOR_SOURCE" if record == card["source_record"] else "SUCCESSOR_RESERVED",
                    "operation_id": u.operation(card), "mutation_performed": False}
        return u.status(manager, card)
    if name in ("upgrade-successor-apply", "upgrade-successor-resume"):
        if record == card["source_record"] or bridge(record, card):
            return apply(manager, card)
        return u.resume(manager, card)
    error("SUCCESSOR_ACTION_INVALID")
