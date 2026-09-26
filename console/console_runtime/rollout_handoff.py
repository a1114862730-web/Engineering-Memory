"""Exact no-effect rollout replacement, using the installation writer only.

Two durable edges: revoke admission (FENCED), then prepare a distinct blocked
rollout (PREPARED). Request lifetime -> control -> CandidateStore -> Canonical.
Host retirement is outside control/store locks. Neither edge grants data writes.
"""
import copy
import json
import os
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

VERSION = "EMH_NO_EFFECT_ROLLOUT_HANDOFF_V1"
CARD_VERSION = "EMH_NO_EFFECT_ROLLOUT_HANDOFF_CARD_V1"
_AUTHORITY = ContextVar("no_effect_handoff_authority", default=None)
_IMAGES = ContextVar("no_effect_management_images", default=None)
FIELDS = frozenset(("version", "status", "card_digest", "old_control_sha256",
    "old_revision", "old_current", "old_guard", "old_pending", "proof",
    "new_operation_id", "new_request_fingerprint", "target_artifact", "authorization_ref"))
PROOF_FIELDS = frozenset(("status", "store_token", "canonical_revision", "receipt_id",
    "request_fingerprint", "audit_sha256", "audit_bytes", "boot", "generation_id"))


def error(code):
    from .installation import InstallationError
    raise InstallationError(code)


def receipt_binding(value):
    from .receipt_schema import normalize_receipt
    normalized, _ = normalize_receipt(value)
    return normalized, artifacts.digest_bytes(canonical_json(normalized).encode("utf-8"))


def validate(value):
    from . import installation as i
    if (not isinstance(value, dict) or set(value) != FIELDS
            or not isinstance(value["old_pending"], dict)
            or not isinstance(value["old_guard"], dict)
            or not isinstance(value["proof"], dict)
            or value["version"] != VERSION or value["status"] not in ("FENCED", "PREPARED")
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
    if (set(proof) != PROOF_FIELDS or type(proof["audit_bytes"]) is not int
            or proof["audit_bytes"] < 0
            or any(not artifacts.valid_digest(proof[key]) for key in
                   ("audit_sha256","request_fingerprint","generation_id"))
            or proof["store_token"] != permit["before_store_token"]
            or proof["request_fingerprint"] != permit["expected_request_fingerprint"]
            or proof["generation_id"] != value["old_guard"]["generation"]["generation_id"]
            or proof["boot"] != value["old_pending"]["retirement"]["boot_after"]
            or not isinstance(proof["receipt_id"], str) or not proof["receipt_id"].startswith("EFR-")
            or not isinstance(proof["canonical_revision"], str)
            or not proof["canonical_revision"].startswith("journal:")
            or not isinstance(value["target_artifact"], dict)
            or set(value["target_artifact"]) != {"archive_sha256","manifest_sha256"}
            or not all(artifacts.valid_digest(item) for item in value["target_artifact"].values())):
        error("HANDOFF_RECORD_INVALID")
    if (value["old_revision"] != value["old_guard"]["revision"]
            or value["old_pending"]["stage"] != "first_write_admission_open"
            or value["old_pending"]["retirement"]["first_write"]["bound_attempt_id"] is not None
            or value["old_pending"]["retirement"]["first_write"]["receipt_id"] is not None
            or value["target_artifact"] == value["old_current"]["artifact"]):
        error("HANDOFF_RECORD_INVALID")


def validate_card(card):
    from . import installation as i
    if (not isinstance(card, dict) or set(card) != {"schema", "carrier", "project_id",
            "authorization_ref", "old_control_sha256", "old_revision", "old_operation_id",
            "old_receipt", "new_receipt", "new_operation_id", "canonical_revision"}
            or card["schema"] != CARD_VERSION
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


def prove_no_effect(manager, record, card):
    """No boolean alone proves absence; require stable physical and journal facts."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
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
    if windows.boot_identity() != pending["retirement"].get("boot_after"):
        error("HANDOFF_BOOT_CHANGED")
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
    return {"status": "NO_EFFECT_PROVEN", "store_token": token,
        "canonical_revision": revision, "receipt_id": old["receipt_id"],
        "request_fingerprint": fingerprint,
        "audit_sha256": historical["proof"]["audit_sha256"] if historical else artifacts.digest_bytes(raw_audit),
        "audit_bytes": historical["proof"]["audit_bytes"] if historical else len(raw_audit),
        "boot": windows.boot_identity(), "generation_id": record["guard"]["generation"]["generation_id"]}


def transition(intent, before, after):
    """Pure closed before/after shape; save separately rederives the proof."""
    expected = copy.deepcopy(before)
    if intent.endswith("FENCE"):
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
    if windows.boot_identity() != h["proof"]["boot"]:
        error("HANDOFF_BOOT_CHANGED")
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
        tunnel=tunnel, legacy_tasks=h["old_guard"]["generation"]["legacy_tasks"])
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
    return result


def execute(manager, card, card_digest):
    from . import installation as i
    _, _, _, new_fp = validate_card(card)
    with finalization.lifetime(manager):
        with manager.locked(timeout=10):
            record = manager.read()
            qualify(manager, record, card, child=True)
            h = record.get("rollout_handoff")
            if h:
                if h["card_digest"] != card_digest:
                    error("HANDOFF_REPLAY_BINDING_CHANGED")
                if h["status"] == "PREPARED":
                    return {"status": "HANDOFF_ALREADY_PREPARED", "mutation_performed": False,
                        "current_write_mode": record["guard"]["mode"]}
            else:
                if (record["guard"]["revision"] != card["old_revision"]
                        or artifacts.digest_file(manager.root/i.RECORD) != card["old_control_sha256"]
                        or record["guard"]["mode"] != "V2_WRITABLE"
                        or record["pending"]["id"] != card["old_operation_id"]
                        or manager.observe_v2(record)["status"] != "RUNNING"):
                    error("HANDOFF_OLD_BINDING_CHANGED")
                with manager.store_exclusive(record, first_write=True) as lock:
                    token = finalization._STORE.set(lock)
                    auth = _AUTHORITY.set({"manager":manager,"card":card,"prepared":None})
                    try:
                        proof = prove_no_effect(manager, record, card)
                        proposed = copy.deepcopy(record)
                        proposed["rollout_handoff"] = {"version": VERSION, "status":"FENCED",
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
            with manager.store_exclusive(record) as lock:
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


def child_action(manager, path, digest):
    raw = Path(path).read_bytes()
    if artifacts.digest_bytes(raw) != digest:
        error("HANDOFF_CARD_CHANGED")
    card = json.loads(raw)
    qualify(manager, manager.read(), card, child=True)
    from .management_system_images import Admission
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with Admission(root, card["carrier"]["manifest_sha256"]) as admission:
        scope = _IMAGES.set(admission)
        try:
            return execute(manager, card, digest)
        finally:
            _IMAGES.reset(scope)


def launch(manager, path):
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
        env["PATH"] = str(git_root) + os.pathsep + str(Path(env["SystemRoot"])/"System32")
        return subprocess.run([str(root/"python.exe"),"-I","-B",str(root/"console"/"emh.py"),
            "installation","no-effect-rollout-handoff","--control-root",str(manager.root),
            "--execution-card",str(Path(path).resolve()),"--card-sha256",artifacts.digest_bytes(raw)],
            env=env,cwd=tempfile.gettempdir(),check=False,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)).returncode
