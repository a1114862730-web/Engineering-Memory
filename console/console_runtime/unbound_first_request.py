"""Forward correction of one unconsumed admission, with an old-readable fence.

The source operation is retained byte-for-value in the new card. A distinct
operation owns the corrected permit and carrier; no historical card is edited.
"""
import copy
import json
import os
import sys
import time
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from pathlib import Path

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from runtime.jcs import canonical_json
from . import committed_upgrade as u, upgrade_successor as s

VERSION = "EMH_UNBOUND_FIRST_REQUEST_CORRECTION_V1"
CARD_VERSION = "EMH_UNBOUND_FIRST_REQUEST_CORRECTION_CARD_V1"
INTENTS = ("V2_UNBOUND_REQUEST_FENCE", "V2_UNBOUND_REQUEST_BIND")
PROJECTIONS = {
    INTENTS[0]: ("upgrade/stage", "pending", "guard/mode", "guard/revision"),
    INTENTS[1]: ("upgrade", "pending", "current", "guard/controller", "guard/generation", "guard/revision"),
}
CARD_FIELDS = u.CARD_FIELDS | {"no_effect_proof", "request", "sender", "request_validation",
                              "permit_revision", "predecessor_binding_digest"}
VALIDATION_FIELDS = {"status", "rule_version", "receipt_id", "receipt_digest", "request_fingerprint",
    "request_bytes", "canonical_revision", "transport_actor", "candidate_type", "git_status",
    "sensitivity_classification", "mutation_performed", "authority_issued", "network_authentication_verified"}
_AUTHORITY = ContextVar("unbound_request_authority", default=None)
_OWNER = ContextVar("unbound_request_local_owner", default=None)


def error(code):
    u.error(code)


def validate_card(card, *, template=False):
    from . import installation as i
    from .receipt_schema import normalize_receipt
    from .receipt_gateway import ReceiptGateway
    if not isinstance(card, dict) or set(card) != CARD_FIELDS or card.get("schema") != CARD_VERSION:
        error("UNBOUND_CARD_INVALID")
    source = card["source_record"]
    if (not isinstance(source, dict) or source.get("version") != i.VERSION_V2
            or source.get("restart_policy") is not None or "migration" in source
            or source.get("guard", {}).get("mode") != "V2_WRITABLE"
            or source["guard"].get("operation") is not None):
        error("UNBOUND_SOURCE_OUTSIDE_SUPPORT")
    old = u.validate(source)
    if (old["version"] not in (u.VERSION, s.VERSION) or old["stage"] != "ADMISSION_OPEN"
            or not old["attempt"] or old["completion"] is not None or not old["first_write"]
            or old["first_write"]["bound_attempt_id"] is not None
            or old["first_write"]["receipt_id"] is not None):
        error("UNBOUND_SOURCE_OUTSIDE_SUPPORT")
    i.validate_control_record_structure(source)
    i.validate_guard(source)
    base = {k: copy.deepcopy(card[k]) for k in u.CARD_FIELDS}
    predecessor = old["card"]
    while predecessor["schema"] == s.CARD_VERSION:
        predecessor = predecessor["source_record"]["upgrade"]["card"]
    base.update(schema=u.CARD_VERSION, source_record=predecessor["source_record"])
    u.validate_card(base)
    prior = old["card"]["first_request"]
    if (card["owner_sid"] != source["owner_sid"]
            or card["control_root"] != old["card"]["control_root"]
            or card["release_order"] <= source["current"]["release_order"]
            or card["carrier"]["archive_sha256"] == source["current"]["artifact"]["archive_sha256"]
            or card["first_request"]["receipt_id"] == prior["receipt_id"]
            or card["first_request"]["request_fingerprint"] == prior["request_fingerprint"]
            or type(card["permit_revision"]) is not int or card["permit_revision"] != 1
            or card["predecessor_binding_digest"] != u.control_digest(prior)):
        error("UNBOUND_DISTINCT_BINDING_REQUIRED")
    receipt, _ = normalize_receipt(card["request"])
    if ReceiptGateway._validate_observation(receipt) is None:
        error("UNBOUND_OBSERVATION_REQUIRED")
    if (receipt != card["request"] or card["first_request"] != {
            "receipt_id": receipt["receipt_id"],
            "request_fingerprint": i.artifacts.digest_bytes(canonical_json(receipt).encode("utf-8"))}
            or not isinstance(card["sender"], dict) or set(card["sender"]) != {"actor_id", "attestation"}
            or not isinstance(card["sender"]["actor_id"], str) or not card["sender"]["actor_id"]):
        error("UNBOUND_REQUEST_BYTES_OR_SENDER_INVALID")
    if template and card["no_effect_proof"] is None and card["request_validation"] is None:
        return card
    proof = card["no_effect_proof"]
    validation = card["request_validation"]
    if (not isinstance(proof, dict) or set(proof) != s.PROOF_FIELDS
            or not isinstance(proof["canonical_revision"], str)
            or not proof["canonical_revision"].startswith("journal:")
            or not i.artifacts.valid_digest(proof["audit_sha256"])
            or type(proof["audit_bytes"]) is not int or proof["audit_bytes"] < 0
            or not isinstance(proof["boot"], str) or not proof["boot"]
            or proof["store_token"] != old["first_write"]["before_store_token"]
            or not isinstance(validation, dict) or set(validation) != VALIDATION_FIELDS
            or validation.get("status") != "RECEIPT_PREFLIGHT_PASS"
            or validation.get("rule_version") != "EMH_RECEIPT_SEMANTIC_PREFLIGHT_V1"
            or validation.get("request_fingerprint") != card["first_request"]["request_fingerprint"]
            or validation.get("receipt_id") != card["first_request"]["receipt_id"]
            or validation.get("canonical_revision") != proof["canonical_revision"]
            or validation.get("transport_actor") != card["sender"]["actor_id"]
            or any(validation.get(key) is not False for key in
                   ("mutation_performed", "authority_issued", "network_authentication_verified"))):
        error("UNBOUND_PROOF_REQUIRED")
    return card


def reservation(card):
    """No new field is published to an old reader or running role."""
    after = u.revised(card["source_record"], stage="REVOKED")
    after["guard"]["mode"] = "WRITE_BLOCKED"
    after["pending"] = {"id": u.operation(card), "kind": "stop", "stage": "intent",
        "before": copy.deepcopy(after["current"]), "target": copy.deepcopy(after["current"]),
        "retirement": {}}
    return after


def bridge(record, card):
    return record == reservation(card)


def image(before, card, target, generation, tunnel):
    from . import installation as i
    after = s.image(before, card, target, generation, tunnel)
    after["upgrade"]["version"] = VERSION
    if len(json.dumps(after, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")) + 1 > i.control_record_limit(after):
        error("SUCCESSOR_RECORD_TOO_LARGE")
    return after


def reject_revoked_request(record, fingerprint, receipt_id):
    upgrade = record.get("upgrade") or {}
    if upgrade.get("version") != VERSION:
        return
    card = validate_card(upgrade["card"])
    source = card["source_record"]
    prior = source["upgrade"]["card"]["first_request"]
    if fingerprint == prior["request_fingerprint"] or receipt_id == prior["receipt_id"]:
        error("UNBOUND_OLD_REQUEST_REVOKED")
    s.reject_revoked_request(source, fingerprint, receipt_id)


def installation_binding(manager, card):
    s.installation_binding(manager, card)


def no_effect(manager, card):
    from . import installation as i
    proof = s.no_effect(manager, card)
    root = i._roots(card["source_record"]["current"]).data_root / "canonical-main"
    requests = (card["source_record"]["upgrade"]["card"]["first_request"], card["first_request"])
    hashes = {request["request_fingerprint"] for request in requests}
    ids = {request["receipt_id"] for request in requests}
    # Both historical and current ingestion roots are read, never migrated.
    for intake in (root, root / "ingestion"):
        registry = intake / "ingestion" / "registry.jsonl"
        try:
            rows = registry.read_bytes().splitlines() if registry.exists() else ()
            for line in rows:
                if not line.strip():
                    continue
                row = json.loads(line)
                if not isinstance(row, dict) or not row.get("ingestion_id"):
                    error("UNBOUND_INGESTION_EFFECT_UNKNOWN")
                if row.get("source_content_hash") in hashes or row.get("source_revision") in ids:
                    error("UNBOUND_INGESTION_EFFECT_PRESENT")
        except (ValueError, OSError):
            error("UNBOUND_INGESTION_EFFECT_UNKNOWN")
        if any((intake / "evidence" / fingerprint).exists() for fingerprint in hashes):
            error("UNBOUND_MATERIAL_EFFECT_PRESENT")
        for kind in ("receipts", "envelopes"):
            for path in (intake / "ingestion" / kind).glob("*.json"):
                try:
                    row = json.loads(path.read_bytes())
                    if not isinstance(row, dict):
                        error("UNBOUND_INGESTION_EFFECT_UNKNOWN")
                    envelope = row.get("envelope", {}) if kind == "receipts" else row
                    if not isinstance(envelope, dict):
                        error("UNBOUND_INGESTION_EFFECT_UNKNOWN")
                    if (envelope.get("source_content_hash") in hashes
                            or envelope.get("source_revision") in ids):
                        error("UNBOUND_INGESTION_EFFECT_PRESENT")
                except (ValueError, OSError):
                    error("UNBOUND_INGESTION_EFFECT_UNKNOWN")
    return proof


def semantic_preflight(manager, card, target):
    """Read-only Gateway validation, before permission or task mutation."""
    from . import installation as i, selected_artifact_recovery as carrier
    from .orchestrator import OrchestratorGateway
    from .receipt_gateway import ReceiptGateway
    from datetime import datetime, timezone
    observed = datetime.fromisoformat(card["request"]["extensions"]["observation"]["observed_at"].replace("Z", "+00:00"))
    if observed > datetime.now(timezone.utc):
        error("UNBOUND_FUTURE_OBSERVATION")
    roots = i._roots(target)
    routes = carrier._selected_routes(target)
    gateway = (OrchestratorGateway(root_routes=routes, read_only=True,
               delegation_mode=target["delegation_mode"]) if routes is not None else
               OrchestratorGateway(canonical_root_dir=roots.data_root / "canonical-main",
               run_dir_path=roots.runtime_root,
               readmodel_dir_path=roots.data_root / "readmodel/generated-v0.1",
               read_only=True, delegation_mode=target["delegation_mode"]))
    receipts = ReceiptGateway(data_dir=gateway.data_dir, run_dir=gateway.run_dir,
        readmodel_dir=gateway.readmodel_dir, write_loop=None, policy=gateway.policy,
        audit=None, goal_ledger=gateway.goal_ledger, actor_registry=gateway.actors,
        actor_project_bindings=gateway.actor_project_bindings, config_root=gateway.config_root)
    result = receipts.preflight(card["request"], transport_actor=card["sender"]["actor_id"],
        project_roots=(str(roots.install_root),), working_dir=None)
    verdict = i.generations.classify_external_ingress(
        artifact_contract=i.artifacts.verify_directory(roots.install_root,
            manifest_sha256=target["artifact"]["manifest_sha256"], require_application_identity=True)["production_generation_contract"],
        selected_manifest_sha256=target["artifact"]["manifest_sha256"],
        attestation=card["sender"]["attestation"])
    if not verdict["production_write_ingress_allowed"]:
        error(verdict["reason_code"])
    return result


def preflight(manager, card, *, template=False):
    from . import installation as i
    validate_card(card, template=template)
    installation_binding(manager, card)
    source = manager.read()
    if source != card["source_record"] or i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]:
        error("UNBOUND_SOURCE_CHANGED")
    u.require_runtime(manager, source, converged=True)
    target, generation, tunnel = u.target_plan(manager, card)
    manager._verify_stores(target)
    proof = no_effect(manager, card)
    validation = semantic_preflight(manager, card, target)
    if proof["store_token"] != source["upgrade"]["first_write"]["before_store_token"]:
        error("UNBOUND_STORE_BASELINE_CHANGED")
    if not template and (proof != card["no_effect_proof"] or validation != card["request_validation"]):
        error("UNBOUND_PRECONDITION_CHANGED")
    observed_card = dict(card, no_effect_proof=proof, request_validation=validation)
    if template:
        target, generation, tunnel = u.target_plan(manager, observed_card)
    reserved = reservation(observed_card)
    bound = image(reserved, observed_card, target, generation, tunnel)
    u.validate(bound)
    s.check_capacity(source, reserved, bound)
    if manager.read() != source:
        error("UNBOUND_SOURCE_CHANGED")
    return {"status": "UNBOUND_PLAN_OBSERVED" if template else "UNBOUND_PREFLIGHT_PASS",
        "operation_id": None if template else u.operation(card), "no_effect_proof": proof,
        "request_validation": validation, "target": target, "generation": generation, "tunnel": tunnel,
        "mutation_performed": False, "authority_issued": False}


@contextmanager
def local_confirmation(manager, card):
    """Only the local interactive Owner can issue this narrow forward authority.

    authorization_ref is provenance, never a grant. No public confirm boolean,
    Actor name, assistant statement or old card can create this context.
    The durable fence commits its exact operation for crash resume.
    """
    from . import installation as i
    if not sys.stdin.isatty() or not sys.stderr.isatty() or i.windows.current_sid() != card["owner_sid"]:
        error("UNBOUND_LOCAL_OWNER_CONFIRMATION_REQUIRED")
    operation = u.operation(card)
    print("Approve forward unbound-request correction " + operation +
          "; old roles will retire and a new carrier will start. Type APPROVE " + operation,
          file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != "APPROVE " + operation:
        error("UNBOUND_LOCAL_OWNER_CONFIRMATION_REFUSED")
    token = _OWNER.set((manager.root.resolve(), operation, i._execution_identity(), time.monotonic()))
    try:
        yield
    finally:
        _OWNER.reset(token)


@contextmanager
def leases(manager, card, *, retired):
    from . import installation as i
    with i.finalization.lifetime(manager), ExitStack() as stack:
        owner = None
        if retired:
            owner = WriterLock(str(manager.root / "runtime-owner"))
            try:
                owner.acquire()
            except WriterAlreadyActiveError:
                error("UNBOUND_OLD_RUNTIME_OWNER_ACTIVE")
            stack.callback(owner.release)
        stack.enter_context(manager.locked(timeout=10))
        store = stack.enter_context(manager.store_exclusive(manager.read(), first_write=not retired))
        journal = WriterLock(str(i._roots(card["source_record"]["current"]).data_root / "canonical-main"))
        try:
            journal.acquire()
        except WriterAlreadyActiveError:
            error("UNBOUND_JOURNAL_WRITER_ACTIVE")
        stack.callback(journal.release)
        token = _AUTHORITY.set((manager, card, i._execution_identity(), owner, store, journal))
        try:
            yield
        finally:
            _AUTHORITY.reset(token)


def transition(name, before, after):
    if name == INTENTS[0]:
        scope = _AUTHORITY.get()
        if not scope:
            error("UNBOUND_PRIVATE_AUTHORITY_REQUIRED")
        card = validate_card(scope[1])
        if before != card["source_record"] or after != reservation(card):
            error("UNBOUND_SOURCE_CHANGED")
    elif name == INTENTS[1]:
        new = u.validate(after)
        card = validate_card(new["card"])
        if not bridge(before, card) or after != image(before, card, new["target"], new["generation"], new["tunnel"]):
            error("UNBOUND_BRIDGE_CHANGED")
    else:
        error("UNBOUND_EDGE_INVALID")


def writer_proof(manager, before, after, name):
    from . import installation as i
    scope = _AUTHORITY.get()
    if (not scope or scope[0] is not manager or scope[2] != i._execution_identity()
            or not scope[4].held or not scope[5].held):
        error("UNBOUND_PRIVATE_AUTHORITY_REQUIRED")
    i.finalization.require_lease(manager)
    card = validate_card(scope[1])
    installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    if no_effect(manager, card) != card["no_effect_proof"]:
        error("UNBOUND_NO_EFFECT_BASELINE_CHANGED")
    target, generation, tunnel = u.target_plan(manager, card)
    if semantic_preflight(manager, card, target) != card["request_validation"]:
        error("UNBOUND_REQUEST_VALIDATION_CHANGED")
    if name == INTENTS[0]:
        owner = _OWNER.get()
        if (not owner or owner[:3] != (manager.root.resolve(), u.operation(card), i._execution_identity())
                or time.monotonic() - owner[3] > 300
                or i.windows.current_sid() != card["owner_sid"]):
            error("UNBOUND_LOCAL_OWNER_CONFIRMATION_REQUIRED")
        if i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]:
            error("UNBOUND_SOURCE_CHANGED")
        u.require_runtime(manager, before, converged=True)
    else:
        if not scope[3] or not scope[3].held:
            error("UNBOUND_OLD_RUNTIME_OWNER_ACTIVE")
        s.quiescent(manager, card["source_record"], disabled=True, retained=True)
        if after != image(before, card, target, generation, tunnel):
            error("UNBOUND_TARGET_CHANGED")


def apply(manager, card):
    from . import installation as i
    validate_card(card)
    installation_binding(manager, card)
    u.qualify(manager, card, child=True)
    before = manager.read()
    if before == card["source_record"]:
        preflight(manager, card)
        with local_confirmation(manager, card), leases(manager, card, retired=False):
            before = manager.read()
            target, generation, tunnel = u.target_plan(manager, card)
            image(reservation(card), card, target, generation, tunnel)
            u.commit(manager, reservation(card), INTENTS[0])
    before = manager.read()
    if not bridge(before, card):
        error("UNBOUND_BRIDGE_CHANGED")
    # Exact task identity checks precede every reversible disable. No hard stop.
    for task in card["source_record"]["guard"]["generation"]["tasks"].values():
        with manager.locked(timeout=10):
            if not bridge(manager.read(), card):
                error("UNBOUND_BRIDGE_CHANGED")
            manager.scheduler.enable(task["name"], task["identity"], False)
    # Disabling a Scheduler definition does not retire its existing instance.
    # The Gateway's original controller first drains its own child. Console and
    # Tunnel then use the existing exact-instance lifecycle retirement contract.
    gateway_task = card["source_record"]["guard"]["generation"]["tasks"]["gateway"]
    def gateway_retired():
        task = manager.scheduler.observe(gateway_task["name"])
        return bool(task and task["identity"] == gateway_task["identity"]
                    and not task["instances"] and task["state"] not in (2, 4))
    if not i._wait(gateway_retired, 40):
        error("UNBOUND_OLD_GATEWAY_EXIT_NOT_CONFIRMED")
    with manager.locked(timeout=10):
        before = manager.read()
        if not bridge(before, card):
            error("UNBOUND_BRIDGE_CHANGED")
        manager._quiesce_successor_carriers(before)
    deadline = time.monotonic() + 45
    while True:
        try:
            s.quiescent(manager, card["source_record"], disabled=True)
            break
        except i.InstallationError as exc:
            if time.monotonic() >= deadline or exc.code not in (
                    "UPGRADE_TARGET_TASK_CHANGED", "SUCCESSOR_OLD_TASK_ACTIVE",
                    "SUCCESSOR_LISTENER_PRESENT", "SUCCESSOR_RUNTIME_RESIDUE",
                    "SUCCESSOR_OLD_WRITER_PRESENT"):
                raise
            time.sleep(.1)
        except i.recovery.RecoveryContractError as exc:
            if time.monotonic() >= deadline or str(exc) != "RECOVERY_INSTALLATION_WRITER_ACTIVE":
                raise
            time.sleep(.1)
    with leases(manager, card, retired=True):
        before = manager.read()
        if not bridge(before, card):
            error("UNBOUND_BRIDGE_CHANGED")
        target, generation, tunnel = u.target_plan(manager, card)
        u.commit(manager, image(before, card, target, generation, tunnel), INTENTS[1])
    return u.resume(manager, card)


def action(manager, card, name):
    if name == "upgrade-unbound-plan":
        return preflight(manager, card, template=True)
    if name == "upgrade-unbound-preflight":
        return preflight(manager, card)
    record = manager.read()
    if name == "upgrade-unbound-status":
        if record == card["source_record"] or bridge(record, card):
            return {"status": "UNBOUND_SOURCE" if record == card["source_record"] else "UNBOUND_FENCED",
                    "operation_id": u.operation(card), "mutation_performed": False}
        return u.status(manager, card)
    if name in ("upgrade-unbound-apply", "upgrade-unbound-resume"):
        if record == card["source_record"] or bridge(record, card):
            return apply(manager, card)
        return u.resume(manager, card)
    error("UNBOUND_ACTION_INVALID")
