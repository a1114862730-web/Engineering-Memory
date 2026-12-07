"""Exact no-effect rollout replacement, using the installation writer only.

Two durable edges: revoke admission (FENCED), then prepare a distinct blocked
rollout (PREPARED). Request lifetime -> control -> CandidateStore -> Canonical.
Host retirement is outside control/store locks. Neither edge grants data writes.
"""
import copy
import json
import os
import re
from datetime import datetime, timedelta, timezone
from contextlib import contextmanager
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from contextvars import ContextVar

from runtime.jcs import canonical_json, jcs_sha256_hex
from . import artifact_verification as artifacts
from . import rollout_finalization as finalization
from . import selected_artifact_recovery as carrier
from . import windows_installation as windows
from . import fenced_successor as successor
from . import task_identity_compat as task_compat

VERSION = "EMH_NO_EFFECT_ROLLOUT_HANDOFF_V1"
CROSS_BOOT_VERSION = "EMH_NO_EFFECT_ROLLOUT_HANDOFF_V2"
CARD_VERSION = "EMH_NO_EFFECT_ROLLOUT_HANDOFF_CARD_V1"
_AUTHORITY = ContextVar("no_effect_handoff_authority", default=None)
_IMAGES = ContextVar("no_effect_management_images", default=None)
_BOOT_OWNER = ContextVar("no_effect_retired_boot_owner", default=None)
FIELDS = frozenset(("version", "status", "card_digest", "old_control_sha256",
    "old_revision", "old_current", "old_guard", "old_pending", "proof",
    "new_operation_id", "new_request_fingerprint", "target_artifact", "authorization_ref"))
PROOF_FIELDS = frozenset(("status", "store_token", "canonical_revision", "receipt_id",
    "request_fingerprint", "audit_sha256", "audit_bytes", "boot", "generation_id"))
CROSS_BOOT_FIELDS = PROOF_FIELDS | {"old_boot", "termination", "runtime_records"}


def error(code):
    from .installation import InstallationError
    raise InstallationError(code)


def receipt_binding(value):
    from .receipt_schema import normalize_receipt
    normalized, _ = normalize_receipt(value)
    return normalized, artifacts.digest_bytes(canonical_json(normalized).encode("utf-8"))


def validate(value):
    from . import installation as i
    is_successor = isinstance(value, dict) and value.get("version") == successor.VERSION
    if (not isinstance(value, dict) or set(value) != (FIELDS | successor.EXTRA_FIELDS if is_successor else FIELDS)
            or not isinstance(value["old_pending"], dict)
            or not isinstance(value["old_guard"], dict)
            or not isinstance(value["proof"], dict)
            or value["version"] not in (VERSION, CROSS_BOOT_VERSION, successor.VERSION)
            or value["status"] not in ("FENCED", "PREPARED")
            or not artifacts.valid_digest(value["card_digest"])
            or not artifacts.valid_digest(value["old_control_sha256"])
            or not artifacts.valid_digest(value["new_request_fingerprint"])
            or not i._identifier(value["new_operation_id"])
            or value["new_operation_id"] == value["old_pending"].get("id")
            or value["proof"].get("status") != "NO_EFFECT_PROVEN"
            or not isinstance(value["authorization_ref"], str) or not value["authorization_ref"]):
        error("HANDOFF_RECORD_INVALID")
    i.validate_selection(value["old_current"])
    i.validate_rollout(value["old_pending"])
    i.validate_guard({"current":value["old_current"],"pending":value["old_pending"],
                      "guard":value["old_guard"]})
    proof = value["proof"]
    permit = value["old_pending"]["retirement"]["first_write"]
    if is_successor:
        successor.validate_extension(value)
    cross_boot = value["version"] == CROSS_BOOT_VERSION or is_successor and value["predecessor"]["version"] == CROSS_BOOT_VERSION
    if (set(proof) != (CROSS_BOOT_FIELDS if cross_boot else PROOF_FIELDS)
            or type(proof["audit_bytes"]) is not int
            or proof["audit_bytes"] < 0
            or any(not artifacts.valid_digest(proof[key]) for key in
                   ("audit_sha256","request_fingerprint","generation_id"))
            or proof["store_token"] != permit["before_store_token"]
            or proof["request_fingerprint"] != permit["expected_request_fingerprint"]
            or proof["generation_id"] != value["old_guard"]["generation"]["generation_id"]
            or (not cross_boot and proof["boot"] != value["old_pending"]["retirement"]["boot_after"])
            or not isinstance(proof["receipt_id"], str) or not proof["receipt_id"].startswith("EFR-")
            or not isinstance(proof["canonical_revision"], str)
            or not proof["canonical_revision"].startswith("journal:")
            or not isinstance(value["target_artifact"], dict)
            or set(value["target_artifact"]) != {"archive_sha256","manifest_sha256"}
            or not all(artifacts.valid_digest(item) for item in value["target_artifact"].values())):
        error("HANDOFF_RECORD_INVALID")
    if cross_boot:
        if (proof["old_boot"] != value["old_pending"]["retirement"]["boot_after"]
                or proof["termination"] != "OLD_BOOT_ENDED_WITH_NO_EFFECT"
                or not isinstance(proof["runtime_records"], dict)
                or set(proof["runtime_records"]) != {i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT}
                or any(x is not None and not artifacts.valid_digest(x)
                       for x in proof["runtime_records"].values())):
            error("HANDOFF_RECORD_INVALID")
        require_later_boot(proof["old_boot"], proof["boot"])
    if (value["old_revision"] != value["old_guard"]["revision"]
            or value["old_pending"]["stage"] != "first_write_admission_open"
            or value["old_pending"]["retirement"]["first_write"]["bound_attempt_id"] is not None
            or value["old_pending"]["retirement"]["first_write"]["receipt_id"] is not None
            or value["target_artifact"] == value["old_current"]["artifact"]):
        error("HANDOFF_RECORD_INVALID")


def validate_card(card):
    from . import installation as i
    extra = successor.CARD_FIELDS if isinstance(card, dict) and card.get("schema") == successor.CARD_VERSION else set()
    if (not isinstance(card, dict) or set(card) != {"schema", "carrier", "project_id",
            "authorization_ref", "old_control_sha256", "old_revision", "old_operation_id",
            "old_receipt", "new_receipt", "new_operation_id", "canonical_revision"} | extra
            or card["schema"] not in (CARD_VERSION, successor.CARD_VERSION)
            or not artifacts.valid_digest(card["old_control_sha256"])
            or type(card["old_revision"]) is not int
            or not i._identifier(card["old_operation_id"])
            or not i._identifier(card["new_operation_id"])
            or card["old_operation_id"] == card["new_operation_id"]
            or not isinstance(card["authorization_ref"], str) or not card["authorization_ref"]):
        error("HANDOFF_CARD_INVALID")
    old, old_fp = receipt_binding(card["old_receipt"])
    new, new_fp = receipt_binding(card["new_receipt"])
    if (old_fp == new_fp or old["project_id"] != card["project_id"]
            or new["project_id"] != card["project_id"]):
        error("HANDOFF_NEW_REQUEST_NOT_DISTINCT")
    if extra:
        successor.check_card(card)
    return old, old_fp, new, new_fp


def qualify(manager, record, card, *, child):
    from . import installation as i
    validate_card(card)
    identity = carrier.qualify_carrier(manager, record, card["carrier"],
                                      child=child, allow_registered_worktree=True, management_images=True)
    registry = i._roots(record["current"]).config_root
    binding = i.projects.validate_project_worktree(card["project_id"],
        working_dir=card["carrier"]["source_root"], run_dir_path=registry)
    if binding["root"] != Path(card["carrier"]["source_root"]).resolve():
        error("HANDOFF_PROJECT_SOURCE_UNBOUND")
    return identity


def boot_time(value):
    """Parse the exact Windows CIM boot identity; unknown formats fail closed."""
    if not isinstance(value, str) or not re.fullmatch(r"\d{14}\.\d{6}[+-]\d{3}", value):
        error("HANDOFF_BOOT_IDENTITY_UNKNOWN")
    try:
        offset = int(value[22:]) * (1 if value[21] == "+" else -1)
        return datetime.strptime(value[:21], "%Y%m%d%H%M%S.%f").replace(
            tzinfo=timezone(timedelta(minutes=offset))).astimezone(timezone.utc)
    except ValueError:
        error("HANDOFF_BOOT_IDENTITY_UNKNOWN")


def require_later_boot(old, current):
    if boot_time(current) <= boot_time(old):
        error("HANDOFF_OLD_BOOT_TERMINATION_UNPROVEN")


@contextmanager
def boot_owner_exclusion(manager, record):
    """Hold the existing runtime-owner lock across a cross-boot control write."""
    from . import installation as i
    h = record.get("rollout_handoff")
    pending = h["old_pending"] if h else record["pending"]
    old = pending["retirement"].get("boot_after")
    current = windows.boot_identity()
    if old == current:
        yield
        return
    require_later_boot(old, current)
    lock = i.WriterLock(str(manager.root / "runtime-owner"))
    try:
        lock.acquire()
    except i.WriterAlreadyActiveError as exc:
        raise i.InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
    token = _BOOT_OWNER.set(manager)
    try:
        yield
    finally:
        _BOOT_OWNER.reset(token)
        lock.release()


def retired_runtime_records(manager, record, old_boot, current_boot):
    """Bind stale records to the old selection and prove their processes predate boot.

    PID reuse never authorizes touching the new process. Runtime records are only
    removed later by recover_control under its existing ownership/identity gates.
    """
    from . import installation as i
    require_later_boot(old_boot, current_boot)
    task_binding = record["guard"]["generation"]["tasks"]["gateway"]
    task = manager.scheduler.observe(task_binding["name"])
    if (not task or task["identity"] != task_binding["identity"]
            or task.get("instances") or task.get("state") in (2, 4)
            or windows.listener_pids(record["current"]["port"])):
        error("HANDOFF_CURRENT_BOOT_RUNTIME_PRESENT")
    values = {name:i.read_record(manager.root/name)
              for name in (i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT)}
    # Host FILETIME integers exceed the Canonical JCS safe-number domain.
    # Use the existing host-contract encoding; never round process identities.
    digests = {name:None if value is None else i.generations.contract_sha256(value)
               for name,value in values.items()}
    sealed = record.get("rollout_handoff")
    if sealed and "old_boot" in sealed["proof"]:
        # Recovery can be interrupted between exact file removals. Every
        # surviving file must still match the coherent set sealed before FENCE.
        expected = sealed["proof"]["runtime_records"]
        if any(value is not None and value != expected[name] for name,value in digests.items()):
            error("HANDOFF_STALE_RUNTIME_IDENTITY_CHANGED")
        return digests
    runtime, legacy, intent = values[i.RUNTIME_RECORD_V2], values[i.RUNTIME_RECORD], values[i.LAUNCH_INTENT]
    if any(v is not None for v in values.values()):
        if (not isinstance(runtime, dict) or not isinstance(legacy, dict) or not isinstance(intent, dict)
                or set(runtime) != {"version", "controller", "application", "incarnation", "control_root",
                    "selection_id", "launch_control_revision", "controller_artifact", "application_artifact"}
                or runtime.get("version") != i.VERSION_V2
                or not i._identifier(runtime.get("incarnation"))
                or runtime.get("control_root") != str(manager.root)
                or runtime.get("selection_id") != record["current"]["selection_id"]
                or runtime.get("controller_artifact") != record["guard"]["controller"]["artifact"]
                or runtime.get("application_artifact") != record["current"]["artifact"]
                or not i.launch_matches(intent, runtime, record, manager.root)):
            error("HANDOFF_STALE_RUNTIME_IDENTITY_UNKNOWN")
        i.validate_runtime(legacy)
        if legacy != {"version":i.VERSION,"selection_id":runtime["selection_id"],
                      "incarnation":runtime["incarnation"],"process":runtime["application"]}:
            error("HANDOFF_STALE_RUNTIME_IDENTITY_UNKNOWN")
        epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
        def filetime(boot):
            delta = boot_time(boot) - epoch
            return (delta.days * 86400 + delta.seconds) * 10000000 + delta.microseconds * 10
        lower, upper = filetime(old_boot), filetime(current_boot)
        for process, selection in ((runtime["controller"], record["guard"]["controller"]),
                                   (runtime["application"], record["current"])):
            i.validate_process(process)
            if (process["owner_sid"] != record["owner_sid"]
                    or windows.path_key(process["executable"]) != windows.path_key(
                        Path(selection["roots"]["install_root"]) / "pythonw.exe")):
                error("HANDOFF_STALE_RUNTIME_IDENTITY_UNKNOWN")
            if not lower <= process["creation_time"] < upper:
                error("HANDOFF_STALE_PROCESS_BOOT_UNPROVEN")
    return digests


def cross_boot_retirement_proven(manager, record):
    """recover_control may retire only the exact stale records sealed by FENCE."""
    h = record.get("rollout_handoff")
    if (not h or "old_boot" not in h["proof"] or h["status"] != "FENCED"
            or not record.get("pending") or record["pending"]["id"] != h["old_pending"]["id"]):
        return False
    validate(h)
    proof = h["proof"]
    if windows.boot_identity() != proof["boot"]:
        error("HANDOFF_BOOT_CHANGED")
    retired_runtime_records(manager, record, proof["old_boot"], proof["boot"])
    return True


def prove_no_effect(manager, record, card):
    """No boolean alone proves absence; require stable physical and journal facts."""
    return _no_effect_facts(manager, record, card, retained_leases=True)


def observe_no_effect(manager, record, card):
    """Same facts without leases: diagnostic only, never a writer proof."""
    result = _no_effect_facts(manager, record, card, retained_leases=False)
    result["status"] = "NO_EFFECT_OBSERVED_NOT_AUTHORITY"
    return result


def _no_effect_facts(manager, record, card, *, retained_leases):
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    if retained_leases:
        finalization.require_lease(manager)
        finalization.require_store(record)
    old, fingerprint, _, _ = validate_card(card)
    historical = record.get("rollout_handoff")
    pending = historical["old_pending"] if historical else record.get("pending")
    if (not pending or pending["id"] != card["old_operation_id"]
            or pending["stage"] != "first_write_admission_open"
            or record["guard"]["operation"] is not None):
        error("HANDOFF_EFFECT_UNKNOWN")
    permit = pending["retirement"].get("first_write") or {}
    if permit.get("bound_attempt_id") is not None or permit.get("receipt_id") is not None:
        error("HANDOFF_EFFECT_PRESENT")
    if permit.get("expected_request_fingerprint") != fingerprint:
        error("HANDOFF_REQUEST_BINDING_CHANGED")
    path = Path(record["guard"]["production"]["path"])
    token = i.first_write_token(path)
    if token != permit.get("before_store_token"):
        error("HANDOFF_EFFECT_UNKNOWN")
    candidates = CandidateStore(path, read_only=True)
    if candidates.by_receipt_id(old["receipt_id"]):
        error("HANDOFF_EFFECT_PRESENT")
    roots = i._roots(record["current"])
    boot = windows.boot_identity()
    old_boot = pending["retirement"].get("boot_after")
    cross = {}
    if historical and boot != historical["proof"]["boot"]:
        error("HANDOFF_BOOT_CHANGED")
    if boot != old_boot:
        if retained_leases and _BOOT_OWNER.get() is not manager:
            error("HANDOFF_RETIRED_BOOT_OWNER_LEASE_REQUIRED")
        records = retired_runtime_records(manager, record, old_boot, boot)
        if historical:
            previous_records = historical["proof"].get("runtime_records")
            records = previous_records
        cross = {"old_boot":old_boot, "termination":"OLD_BOOT_ENDED_WITH_NO_EFFECT",
                 "runtime_records":records}
    canonical = roots.data_root / "canonical-main"
    with CanonicalSession(str(canonical)) as session:
        session.require_current_projection()
        revision = session.canonical_revision()
        if revision != card["canonical_revision"]:
            error("HANDOFF_CANONICAL_SNAPSHOT_CHANGED")
        events = session.engine.journal.events
        # Exact submitted Receipt provenance is immutable journal evidence.
        for event in events:
            entity = event.get("payload", {}).get("entity", {})
            if (entity.get("source_revision") == old["receipt_id"]
                    or entity.get("content_hash") == fingerprint):
                error("HANDOFF_EFFECT_PRESENT")
    audit = ((roots.runtime_root / "gateway-audit") if record["current"]["layout"] == "legacy"
             else roots.data_root / "audit") / "receipts.jsonl"
    raw_audit = audit.read_bytes() if audit.exists() else b""
    if historical:
        previous = historical["proof"]
        if artifacts.digest_bytes(raw_audit[:previous["audit_bytes"]]) != previous["audit_sha256"]:
            error("HANDOFF_AUDIT_HISTORY_CHANGED")
    for raw in raw_audit.splitlines():
        row = json.loads(raw)
        if row.get("input_reference") != "receipt:" + old["receipt_id"]:
            continue
        committed_digest = row.pop("receipt_digest", None)
        if committed_digest != jcs_sha256_hex(row):
            error("HANDOFF_AUDIT_UNKNOWN")
        # Pre-admission rejection evidence is retained. Any actual receipt.submit
        # intent means a write may have entered and excludes this narrow path.
        if row.get("action") == "receipt.submit":
            outcome = row.get("result", {})
            if (row.get("metadata", {}).get("audit_phase") is not None
                    or outcome.get("canonical_write") is not False
                    or outcome.get("ingestion_status") not in ("REJECTED", "CONFLICT")
                    or row.get("canonical_before") != row.get("canonical_after")):
                error("HANDOFF_EFFECT_UNKNOWN")
    if i.first_write_token(path) != token:
        error("HANDOFF_EFFECT_UNKNOWN")
    if windows.boot_identity() != boot:
        error("HANDOFF_BOOT_CHANGED")
    return {"status": "NO_EFFECT_PROVEN", "store_token": token,
        "canonical_revision": revision, "receipt_id": old["receipt_id"],
        "request_fingerprint": fingerprint,
        "audit_sha256": historical["proof"]["audit_sha256"] if historical else artifacts.digest_bytes(raw_audit),
        "audit_bytes": historical["proof"]["audit_bytes"] if historical else len(raw_audit),
        "boot": boot, "generation_id": record["guard"]["generation"]["generation_id"], **cross}


def transition(intent, before, after):
    """Pure closed before/after shape; save separately rederives the proof."""
    expected = copy.deepcopy(before)
    if intent == "V2_FENCED_HANDOFF_SUCCESSOR":
        scope = _AUTHORITY.get()
        if not scope or not scope.get("successor_digest"):
            error("HANDOFF_EXECUTION_SCOPE_REQUIRED")
        expected = successor.image(before, scope["card"], scope["successor_digest"])
        validate(expected["rollout_handoff"])
    elif intent.endswith("FENCE"):
        h = after.get("rollout_handoff")
        validate(h)
        if (before.get("rollout_handoff") or before.get("rollout_completion")
                or before["pending"] != h["old_pending"]
                or before["current"] != h["old_current"]
                or before["guard"] != h["old_guard"]
                or h["status"] != "FENCED"):
            error("HANDOFF_TRANSITION_INVALID")
        expected["rollout_handoff"] = h
        expected["guard"]["mode"] = "WRITE_BLOCKED"
        expected["guard"]["revision"] += 1
        expected["pending"]["stage"] = "containment"
    else:
        h = before.get("rollout_handoff")
        validate(h)
        if (h["status"] != "FENCED" or before["guard"]["mode"] != "WRITE_BLOCKED"
                or before["pending"]["stage"] != "containment"):
            error("HANDOFF_TRANSITION_INVALID")
        # The authoritative execution scope supplies the fully derived image.
        scope = _AUTHORITY.get()
        if scope is None or scope.get("prepared") is None:
            error("HANDOFF_EXECUTION_SCOPE_REQUIRED")
        expected = scope["prepared"]
    if expected != after:
        error("HANDOFF_MUTATION_OUTSIDE_AUTHORITY")


def verify_execution_images():
    if _IMAGES.get() is not None:
        _IMAGES.get().check()


def writer_proof(manager, before, after, intent):
    scope = _AUTHORITY.get()
    if not scope or scope["manager"] is not manager:
        error("HANDOFF_EXECUTION_SCOPE_REQUIRED")
    if intent.name == "V2_FENCED_HANDOFF_SUCCESSOR":
        successor.check_binding(manager, before, scope["card"], scope["successor_digest"])
    if before.get("rollout_handoff", {}).get("version") == successor.VERSION:
        task_compat.check_tasks(manager, before, require_stopped=True)
    proof = prove_no_effect(manager, before, scope["card"])
    stored = after["rollout_handoff"]["proof"]
    if proof != stored:
        error("HANDOFF_PROOF_CHANGED")
    transition(intent.name, before, after)


def retire_old(manager, record):
    """Exact owned task instances only; no force process kill or ACL changes."""
    from . import installation as i
    h = record["rollout_handoff"]
    tasks = h["old_guard"]["generation"]["tasks"]
    for role in ("tunnel", "console", "gateway"):
        binding = tasks[role]
        task = manager.scheduler.observe(binding["name"])
        if not task or task["identity"] != binding["identity"]:
            error("HANDOFF_TASK_IDENTITY_CHANGED")
        if task["enabled"]:
            manager.scheduler.enable(binding["name"], binding["identity"], False)
        for instance in task.get("instances", []):
            manager.scheduler.stop_instance(binding["name"], binding["identity"], instance["guid"])
    for binding in tasks.values():
        if not i._wait(lambda b=binding: not (manager.scheduler.observe(b["name"]) or {}).get("instances"), 15):
            error("HANDOFF_TASK_EXIT_UNPROVEN")
    # Process identity, listener, task and lifetime-owner checks are re-used from
    # control recovery; no receipt or plain PID can substitute for quiescence.
    manager.recover_control(expected_operation_id=h["old_pending"]["id"],
        expected_revision=manager.read()["guard"]["revision"],
        expected_control_sha256=artifacts.digest_file(manager.root / i.RECORD))


def prepared_image(manager, record, card):
    from . import installation as i
    h = record["rollout_handoff"]
    if h["version"] == successor.VERSION:
        task_compat.check_tasks(manager, record, require_stopped=True)
    if windows.boot_identity() != h["proof"]["boot"]:
        error("HANDOFF_BOOT_CHANGED")
    if _BOOT_OWNER.get() is not manager:
        manager._assert_no_runtime_owner()
    if any(i.read_record(manager.root / n) is not None for n in (i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT)):
        error("HANDOFF_RUNTIME_RESIDUE")
    if any(windows.listener_pids(p) for p in (8787, record["current"]["port"])):
        error("HANDOFF_LISTENER_RESIDUE")
    if any(member.blocking for member in manager._writer_cohort(record)):
        error("HANDOFF_WRITER_RESIDUE")
    target = copy.deepcopy(record["current"])
    target["artifact"] = h["target_artifact"]
    target["selection_id"] = card["new_operation_id"]
    for key in ("install_root", "resource_root"):
        target["roots"][key] = str(manager.root / "artifacts" / target["artifact"]["archive_sha256"])
    manager._verify(target)
    manager._verify_stores(target)
    tunnel = copy.deepcopy(h["old_pending"]["retirement"]["tunnel"])
    manifest = artifacts.verify_directory(manager.root / "artifacts" / target["artifact"]["archive_sha256"],
        manifest_sha256=target["artifact"]["manifest_sha256"], require_application_identity=True)
    tunnel["expected_generation"] = manifest["production_generation_contract"]["generation_id"]
    target_task = manager.scheduler.plan(manager._xml(target))["identity"]
    contract = manager._generation_contract(target, controller_artifact=target["artifact"], tasks={
        "gateway": {"name": target["task_name"], "identity": target_task},
        "console": {"name": i.CONSOLE_TASK, "identity": manager.scheduler.plan(manager._console_xml(target))["identity"]},
        "tunnel": {"name": i.TUNNEL_TASK, "identity": manager.scheduler.plan(manager._tunnel_xml(target,tunnel))["identity"]}},
        tunnel=tunnel, legacy_tasks={name:task_compat.stable_expected(manager, record, name, identity)
            for name,identity in h["old_guard"]["generation"]["legacy_tasks"].items()})
    if contract["generation_id"] == h["old_guard"]["generation"]["generation_id"]:
        error("HANDOFF_GENERATION_NOT_DISTINCT")
    result = copy.deepcopy(record)
    result["guard"].update(controller=copy.deepcopy(target), generation=contract,
        mode="WRITE_BLOCKED", revision=record["guard"]["revision"] + 1)
    result["pending"] = {"kind": "rollout", "id": card["new_operation_id"],
        "stage": "cold_recovered", "before": copy.deepcopy(record["current"]), "target": target,
        "retirement": {"boot_before": h["proof"]["boot"], "boot_after": h["proof"]["boot"],
            "source_root": card["carrier"]["source_root"], "task_before": record["current"]["task_identity"],
            "task_target": target_task, "suppressed": copy.deepcopy(h["old_pending"]["retirement"]["suppressed"]),
            "legacy_runtime": None, "old_artifact": record["current"]["artifact"],
            "execution_card": card["authorization_ref"], "tunnel": tunnel}}
    result["rollout_handoff"]["status"] = "PREPARED"
    result["pending"]["retirement"]["suppressed"] = {
        name:task_compat.stable_expected(manager, record, name, identity)
        for name,identity in h["old_pending"]["retirement"]["suppressed"].items()}
    return result


def check_start_binding(manager, record, card, card_digest):
    """Shared observational binding check; never a locked zero-effect proof."""
    from . import installation as i
    if card["schema"] == successor.CARD_VERSION:
        return successor.check_binding(manager, record, card, card_digest)
    marker = record.get("rollout_handoff")
    if marker:
        if marker["card_digest"] != card_digest:
            error("HANDOFF_REPLAY_BINDING_CHANGED")
    else:
        if (record["guard"]["revision"] != card["old_revision"]
                or artifacts.digest_file(manager.root/i.RECORD) != card["old_control_sha256"]
                or record["guard"]["mode"] != "V2_WRITABLE"
                or (record.get("pending") or {}).get("id") != card["old_operation_id"]):
            error("HANDOFF_OLD_BINDING_CHANGED")
        if (windows.boot_identity() == record["pending"]["retirement"].get("boot_after")
                and manager.observe_v2(record)["status"] != "RUNNING"):
            error("HANDOFF_OLD_BINDING_CHANGED")


def execute(manager, card, card_digest):
    validate_card(card)
    if card["schema"] == successor.CARD_VERSION:
        return successor.execute(manager, card, card_digest)
    with finalization.lifetime(manager):
        return execute_admitted(manager, card, card_digest)


def execute_admitted(manager, card, card_digest):
    from . import installation as i
    _, _, _, new_fp = validate_card(card)
    # lifetime is already held by execute/successor.execute across all edges.
    with _existing_lifetime(manager):
        with manager.locked(timeout=10):
            record = manager.read()
            qualify(manager, record, card, child=True)
            check_start_binding(manager, record, card, card_digest)
            h = record.get("rollout_handoff")
            if h:
                if h["status"] == "PREPARED":
                    return {"status": "HANDOFF_ALREADY_PREPARED", "mutation_performed": False,
                        "current_write_mode": record["guard"]["mode"]}
            else:
                task_compat.check_tasks(manager, record)
                with boot_owner_exclusion(manager, record), manager.store_exclusive(record, first_write=True) as lock:
                    token = finalization._STORE.set(lock)
                    auth = _AUTHORITY.set({"manager":manager,"card":card,"prepared":None})
                    try:
                        proof = prove_no_effect(manager, record, card)
                        proposed = copy.deepcopy(record)
                        proposed["rollout_handoff"] = {"version": CROSS_BOOT_VERSION if "old_boot" in proof else VERSION, "status":"FENCED",
                            "card_digest":card_digest,"old_control_sha256":card["old_control_sha256"],
                            "old_revision":card["old_revision"],"old_current":copy.deepcopy(record["current"]),
                            "old_guard":copy.deepcopy(record["guard"]),"old_pending":copy.deepcopy(record["pending"]),
                            "proof":proof,"new_operation_id":card["new_operation_id"],"new_request_fingerprint":new_fp,
                            "target_artifact":{"archive_sha256":card["carrier"]["archive_sha256"],
                                "manifest_sha256":card["carrier"]["manifest_sha256"]},
                            "authorization_ref":card["authorization_ref"]}
                        proposed["guard"]["mode"] = "WRITE_BLOCKED"
                        proposed["guard"]["revision"] += 1
                        proposed["pending"]["stage"] = "containment"
                        manager.save(proposed, intent=i.WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE,
                                     expected_control_sha256=card["old_control_sha256"])
                    finally:
                        _AUTHORITY.reset(auth); finalization._STORE.reset(token)
        retire_old(manager, manager.read())
        with manager.locked(timeout=10):
            record = manager.read()
            if record["rollout_handoff"]["card_digest"] != card_digest:
                error("HANDOFF_REPLAY_BINDING_CHANGED")
            with boot_owner_exclusion(manager, record), manager.store_exclusive(record) as lock:
                token = finalization._STORE.set(lock)
                try:
                    proposed = prepared_image(manager, record, card)
                    auth = _AUTHORITY.set({"manager":manager,"card":card,"prepared":proposed})
                    try:
                        manager.save(proposed, intent=i.WriteIntent.V2_NO_EFFECT_HANDOFF_PREPARE,
                            expected_control_sha256=artifacts.digest_file(manager.root/i.RECORD))
                    finally:_AUTHORITY.reset(auth)
                finally:finalization._STORE.reset(token)
        return {"status":"HANDOFF_PREPARED","operation_id":card["new_operation_id"],
                "write_mode":"WRITE_BLOCKED","next_action":"migrate-controller-task",
                "first_write_admitted":False,"normal_writes_allowed":False}


def host_observations(manager, record, task_bindings=None):
    """Read only; exercise the same Scheduler/WMI/process providers before FENCE."""
    if task_bindings is None:
        task_bindings = record["guard"]["generation"]["tasks"]
    tasks = {}
    for role, binding in task_bindings.items():
        value = manager.scheduler.observe(binding["name"])
        tasks[role] = None if value is None else {
            key: value[key] for key in ("identity", "enabled", "state", "instances") if key in value}
    with windows.ProcessHandle(os.getpid()) as process:
        identity = process.identity()
    with windows.ProcessHandle(os.getppid()) as process:
        parent_identity = process.identity()
    return {"tasks": tasks, "boot": windows.boot_identity(),
            "listener_pids": windows.listener_pids(record["current"]["port"]),
            "process": identity, "parent_process": parent_identity,
            "isolated": sys.flags.isolated, "dont_write_bytecode": sys.dont_write_bytecode,
            "cwd": str(Path.cwd())}


@contextmanager
def _existing_lifetime(manager):
    finalization.require_lease(manager)
    yield


def observation_snapshot(manager):
    from . import installation as i
    record = manager.read()
    return {"control_sha256": artifacts.digest_file(manager.root / i.RECORD),
            "store_token": i.first_write_token(Path(record["guard"]["production"]["path"])),
            "first_write": copy.deepcopy((record.get("pending") or {}).get("retirement", {}).get("first_write"))}


def child_action(manager, path, digest, *, preflight=False):
    raw = Path(path).read_bytes()
    if artifacts.digest_bytes(raw) != digest:
        error("HANDOFF_CARD_CHANGED")
    card = json.loads(raw)
    validate_card(card)
    from .management_system_images import Admission, exception_chain
    before = observation_snapshot(manager)
    stage = "HOST_OBSERVATION"
    observations = None
    try:
        # These are observations, not admission. Even when module admission
        # fails, all actual read-provider imports have been exercised. Neither
        # this block nor preflight takes a writer lease or calls a writer.
        observations = host_observations(manager, manager.read())
        stage = "CARRIER_AND_IMAGE_QUALIFICATION"
        identity = qualify(manager, manager.read(), card, child=True)
        root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
        with Admission(root, card["carrier"]["manifest_sha256"]) as admission:
            report = admission.check()
            after = observation_snapshot(manager)
            if after != before:
                error("HANDOFF_PREFLIGHT_STATE_CHANGED")
            if preflight:
                check_start_binding(manager, manager.read(), card, digest)
                task_report = task_compat.check_tasks(manager, manager.read(),
                    card.get("identity_compatibility"),
                    require_stopped=card["schema"] == successor.CARD_VERSION)
                no_effect = observe_no_effect(manager, manager.read(), card)
                report = admission.check()
                after = observation_snapshot(manager)
                if after != before:
                    error("HANDOFF_PREFLIGHT_STATE_CHANGED")
                return {"status": "HANDOFF_PREFLIGHT_PASS", "mode": "READ_ONLY",
                    "recovery_tasks": task_report,
                    "no_effect_observation": no_effect,
                    "resume_preflight": bool(manager.read().get("rollout_handoff")),
                    "carrier": identity, "observations": observations, "admission": report,
                    "before": before, "after": after, "control_store_permit_unchanged": True,
                    "fence_performed": False, "permit_revoked": False, "new_pending_created": False,
                    "reusable_authority": False, "execution_requires_fresh_checks": True}
            stage = "HANDOFF_EXECUTION"
            scope = _IMAGES.set(admission)
            try:
                return execute(manager, card, digest)
            finally:
                _IMAGES.reset(scope)
    except Exception as exc:
        diagnostic = {"checkpoint": stage, "preflight": preflight,
                      "observations": observations, "exception_chain": exception_chain(exc),
                      "admission": getattr(exc, "management_admission", None), "before": before}
        try:
            diagnostic["after"] = observation_snapshot(manager)
            diagnostic["control_store_permit_unchanged"] = diagnostic["after"] == before
        except Exception as read_error:
            diagnostic["readback_exception_chain"] = exception_chain(read_error)
            diagnostic["control_store_permit_unchanged"] = None
        diagnostic["fence_execution_entered"] = stage == "HANDOFF_EXECUTION"
        exc.management_diagnostics = diagnostic
        raise


def launch(manager, path, *, preflight=False):
    from .management_system_images import system_directory
    raw = Path(path).read_bytes(); card = json.loads(raw)
    source = carrier._clean_source(card["carrier"], require_master=False)
    if (Path(__file__).resolve() != source/"console"/"console_runtime"/"rollout_handoff.py"
            or Path(sys.executable).resolve() != source/".venv"/"Scripts"/"python.exe"):
        error("HANDOFF_SOURCE_CARRIER_REQUIRED")
    qualify(manager, manager.read(), card, child=False)
    root = manager.root/"artifacts"/card["carrier"]["archive_sha256"]
    git_command = shutil.which("git")
    if not git_command or Path(git_command).suffix.lower() != ".exe":
        error("HANDOFF_GIT_EXECUTABLE_REQUIRED")
    git_root = Path(git_command).resolve().parent
    # The private interpreter still needs the existing trusted Git executable
    # to repeat source qualification. Do not inherit arbitrary PATH entries.
    with windows.path_guard(root), windows.dependency_file_guard(Path(git_command).resolve()):
        env = {k:v for k,v in os.environ.items() if not k.upper().startswith("PYTHON")}
        # Native Windows identity, never a case-sensitive copied environment key
        # or a caller-supplied system-root value.
        env["PATH"] = str(git_root) + os.pathsep + str(system_directory())
        action = "no-effect-rollout-handoff-preflight" if preflight else "no-effect-rollout-handoff"
        result = subprocess.run([str(root/"python.exe"),"-I","-B",str(root/"console"/"emh.py"),
            "installation",action,"--control-root",str(manager.root),
            "--execution-card",str(Path(path).resolve()),"--card-sha256",artifacts.digest_bytes(raw)],
            env=env,cwd=tempfile.gettempdir(),check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        # Forward only a structured product result, never raw stderr/traceback
        # which could contain caller input. Preserve the child's failure code.
        try:
            output = json.loads(result.stdout)
            if not isinstance(output, dict) or "status" not in output:
                raise ValueError("not a product result")
        except (ValueError, TypeError):
            output = {"status": "BLOCKED", "reason_code": "HANDOFF_CHILD_DIAGNOSTIC_UNAVAILABLE",
                      "child_exit": result.returncode,
                      "stderr_sha256": artifacts.digest_bytes((result.stderr or "").encode())}
            print(json.dumps(output))
            return result.returncode or 2
        print(json.dumps(output))
        return result.returncode
