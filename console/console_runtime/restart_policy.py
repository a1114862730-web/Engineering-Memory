"""B4-A closed, same-selection permission and writer proofs.

No sidecar authority and no independent writer. Configuration and every recovery
edge go through Installation.save, its retained lock, raw-byte CAS and readback.
"""
import copy
import json
import time
import uuid
from pathlib import Path
from runtime.jcs import jcs_sha256_hex as digest

VERSION = "EMH_SAME_SELECTION_RESTART_V1"
CAUSES = ["LOGON", "SAME_SELECTION_PROCESS_EXIT"]
INTENTS = (
    "V2_RESTART_POLICY_ENROL", "V2_RESTART_POLICY_REVOKE", "V2_RESTART_BEGIN",
    "V2_RESTART_ADVANCE", "V2_RESTART_ACCEPT", "V2_RESTART_FAIL",
    "V2_RESTART_STABLE_RESET",
)
STAGES = ("PREPARED", "RESIDUE_RETIRED", "SPAWN_RESERVED", "CHILD_READ_READY", "COMPLETE", "FAILED")
FIELDS = {"version", "policy_id", "enabled", "epoch", "binding", "causes",
          "max_attempts", "used_attempts", "attempt", "revocation_reason"}
ATTEMPT_FIELDS = {"id", "epoch", "number", "cause", "stage", "incarnation", "failure"}
BINDING_FIELDS = {"installation_root", "owner_sid", "selection", "controller",
                  "production", "generation", "completion"}
REASONS = {"OWNER_REVOKED", "LEGACY_CONTROL_TRANSITION", "STOP", "UNINSTALL"}
FAILURES = {"RECOVERY_INTERRUPTED", "RECOVERY_FAILED", "POLICY_REVOKED"}
STABLE_SECONDS = 600


def error(code):
    from .installation import InstallationError
    raise InstallationError(code)


def validate(policy):
    from . import installation as i
    if (not isinstance(policy, dict) or set(policy) != FIELDS
            or policy["version"] != VERSION or not i._identifier(policy["policy_id"])
            or type(policy["enabled"]) is not bool
            or type(policy["epoch"]) is not int or policy["epoch"] < 1
            or policy["causes"] != CAUSES or policy["max_attempts"] != 3
            or type(policy["used_attempts"]) is not int or not 0 <= policy["used_attempts"] <= 3
            or not isinstance(policy["binding"], dict) or set(policy["binding"]) != BINDING_FIELDS
            or not Path(policy["binding"]["installation_root"]).is_absolute()
            or not policy["binding"]["owner_sid"]
            or any(not i.artifacts.valid_digest(policy["binding"][k])
                   for k in BINDING_FIELDS - {"installation_root", "owner_sid"})
            or (policy["enabled"] and policy["revocation_reason"] is not None)
            or (not policy["enabled"] and policy["revocation_reason"] not in REASONS)):
        error("RESTART_POLICY_INVALID")
    a = policy["attempt"]
    if a is not None and (not isinstance(a, dict) or set(a) != ATTEMPT_FIELDS
            or not i._identifier(a["id"]) or not i._identifier(a["incarnation"])
            or type(a["epoch"]) is not int or not 1 <= a["epoch"] <= policy["epoch"]
            or type(a["number"]) is not int or not 1 <= a["number"] == policy["used_attempts"] <= 3
            or a["cause"] not in CAUSES or a["stage"] not in STAGES
            or (a["stage"] == "FAILED" and a["failure"] not in FAILURES)
            or (a["stage"] != "FAILED" and a["failure"] is not None)):
        error("RESTART_ATTEMPT_INVALID")
    return policy


def _active_relocation_marker(record):
    marker = record.get("root_relocation")
    if (isinstance(marker, dict) and (marker.get("role"), marker.get("state")) == ("TARGET", "ACTIVE")
            and "rollout_completion" not in record and "upgrade" not in record
            and "retired_history_anchor" not in record):
        return marker
    return None


def binding(record, root):
    g = record["guard"]
    completion = (record.get("upgrade") or {}).get("completion", record.get("rollout_completion"))
    if completion is None and isinstance(record.get("retired_history_anchor"), dict):
        completion = record["retired_history_anchor"].get("latest_completion")
    marker = _active_relocation_marker(record)
    if marker is not None:
        # The writer still proves terminal history through the immutable activation.
        completion = {"root_relocation": marker}
    return {"installation_root": str(Path(root).resolve()), "owner_sid": record["owner_sid"],
            "selection": digest(record["current"]), "controller": digest(g["controller"]),
            "production": digest(g["production"]), "generation": digest(g.get("generation")),
            "completion": digest(completion)}


def require_policy(record, root=None):
    if not record or record.get("restart_policy") is None:
        error("RESTART_POLICY_ABSENT")
    p = validate(record["restart_policy"])
    if not p["enabled"]:
        error("RESTART_REVOKED")
    if (record.get("version") != "EMH_INSTALLATION_SELECTION_V2"
            or "migration" in record or record["guard"]["operation"] is not None
            or record["guard"]["mode"] not in ("V2_WRITABLE", "WRITE_BLOCKED")
            or binding(record, root or p["binding"]["installation_root"]) != p["binding"]):
        error("RESTART_BINDING_CHANGED")
    return p


def own_pending(record):
    p = record.get("restart_policy") or {}
    a, pending = p.get("attempt"), record.get("pending")
    return bool(a and pending == {"id": a["id"], "kind": "start", "stage": "intent",
        "before": record["current"], "target": record["current"], "retirement": {}}
        and a["epoch"] == p.get("epoch") and a["stage"] not in ("COMPLETE", "FAILED"))


def require_attempt(record, expected=None):
    p = require_policy(record)
    if not own_pending(record):
        error("RESTART_OTHER_PENDING" if record.get("pending") else "RESTART_ATTEMPT_CONFLICT")
    a = p["attempt"]
    if expected is not None and (a["id"], a["epoch"]) != expected:
        error("RESTART_ATTEMPT_CONFLICT")
    if record["guard"]["mode"] != "WRITE_BLOCKED":
        error("RESTART_WRITE_FENCE_REQUIRED")
    return a


def revoked(record, reason):
    result = copy.deepcopy(record["restart_policy"])
    if result["enabled"]:
        result["enabled"] = False
        result["epoch"] += 1
        result["revocation_reason"] = reason
    return result


def legacy_projection(before, after):
    """Pure composition: legacy branch never receives new policy authority."""
    b, a = copy.deepcopy(before), copy.deepcopy(after)
    p = (b or {}).pop("restart_policy", None)
    q = a.pop("restart_policy", None)
    if p is None:
        if q is not None:
            error("RESTART_ENROL_INTENT_REQUIRED")
    else:
        validate(p)
        expected = revoked(before, "LEGACY_CONTROL_TRANSITION")
        if q != expected:
            error("RESTART_ATOMIC_REVOCATION_REQUIRED")
        if own_pending(before):
            error("RESTART_OWN_PENDING_REQUIRES_RESTART_INTENT")
    return b, a


def transition(name, before, after):
    """Reconstruct exact allowed result; no caller-selected field union."""
    from . import installation as i
    if name not in INTENTS or not before or before.get("version") != i.VERSION_V2:
        error("RESTART_TRANSITION_INVALID")
    i.validate_control_record_structure(before)
    i.validate_control_record_structure(after)
    i.validate_guard(before)
    i.validate_guard(after)
    q = after.get("restart_policy")
    validate(q)
    result = copy.deepcopy(before)
    result["guard"]["revision"] += 1
    p = before.get("restart_policy")
    if name == INTENTS[0]:
        if (before["pending"] is not None or before["guard"]["operation"] is not None
                or before["guard"]["mode"] != "V2_WRITABLE" or "migration" in before
                or p is not None or not (before.get("rollout_completion")
                    or (before.get("upgrade") or {}).get("stage") == "COMPLETE"
                    or _active_relocation_marker(before) is not None)):
            error("RESTART_ENROL_PRECONDITION")
        expected = {"version": VERSION, "policy_id": q["policy_id"], "enabled": True,
            "epoch": 1, "binding": binding(before, q["binding"]["installation_root"]),
            "causes": CAUSES, "max_attempts": 3, "used_attempts": 0,
            "attempt": None, "revocation_reason": None}
        result["restart_policy"] = expected
    elif name == INTENTS[1]:
        if p is None or not validate(p)["enabled"] or q["revocation_reason"] not in REASONS:
            error("RESTART_REVOKE_PRECONDITION")
        result["restart_policy"] = revoked(before, q["revocation_reason"])
        result["guard"]["mode"] = "WRITE_BLOCKED"
        if own_pending(before):
            result["pending"] = None
            result["restart_policy"]["attempt"].update(stage="FAILED", failure="POLICY_REVOKED")
    else:
        require_policy(before)
        if name == INTENTS[2]:
            if before["pending"] is not None:
                error("RESTART_OTHER_PENDING")
            if p["used_attempts"] >= 3:
                error("RESTART_BUDGET_EXHAUSTED")
            if before["guard"]["mode"] != "V2_WRITABLE" and not (
                    p["attempt"] and p["attempt"]["stage"] == "FAILED"):
                error("RESTART_EXPLICIT_FENCE")
            a = q["attempt"]
            if a is None or a["id"] == (p["attempt"] or {}).get("id"):
                error("RESTART_ATTEMPT_CONFLICT")
            a = {"id": a["id"], "epoch": p["epoch"], "number": p["used_attempts"] + 1,
                 "cause": a["cause"], "stage": "PREPARED", "incarnation": a["incarnation"], "failure": None}
            result["restart_policy"]["used_attempts"] += 1
            result["restart_policy"]["attempt"] = a
            result["pending"] = {"id": a["id"], "kind": "start", "stage": "intent",
                "before": before["current"], "target": before["current"], "retirement": {}}
            result["guard"]["mode"] = "WRITE_BLOCKED"
        elif name == INTENTS[6]:
            if (before["pending"] is not None or before["guard"]["mode"] != "V2_WRITABLE"
                    or not p["attempt"] or p["attempt"]["stage"] != "COMPLETE"):
                error("RESTART_STABILITY_NOT_PROVEN")
            result["restart_policy"].update(used_attempts=0, attempt=None)
        else:
            completed_exit = (name == INTENTS[5] and before["pending"] is None
                and before["guard"]["mode"] == "V2_WRITABLE" and p["attempt"]
                and p["attempt"]["stage"] == "COMPLETE")
            a = p["attempt"] if completed_exit else require_attempt(before)
            if name == INTENTS[3]:
                if a["stage"] not in STAGES[:3]:
                    error("RESTART_STAGE_CONFLICT")
                result["restart_policy"]["attempt"]["stage"] = STAGES[STAGES.index(a["stage"]) + 1]
            elif name == INTENTS[4]:
                if a["stage"] != "CHILD_READ_READY":
                    error("RESTART_STAGE_CONFLICT")
                result["restart_policy"]["attempt"]["stage"] = "COMPLETE"
                result["pending"] = None
                result["guard"]["mode"] = "V2_WRITABLE"
            elif name == INTENTS[5]:
                result["restart_policy"]["attempt"].update(stage="FAILED", failure=q["attempt"]["failure"])
                result["pending"] = None
                result["guard"]["mode"] = "WRITE_BLOCKED"
            else:
                error("RESTART_TRANSITION_INVALID")
    if result != after:
        error("RESTART_TRANSITION_INVALID")


def terminal_history(manager, record, *, physical_context=None):
    """Read-only completed history proof, including legal later selection IDs."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    from ingestion.receipt import load_receipt
    if physical_context is None and (record.get("root_relocation") or {}).get("state") == "ACTIVE":
        from .root_relocation import completed_history
        return completed_history(manager, record)
    context = None
    original_root = str(manager.root.resolve())
    if physical_context is not None:
        from .root_relocation import checked_history_context
        context = checked_history_context(physical_context, manager, record)
        original_root = context.original_root(manager, record)
    if "upgrade" in record:
        from . import committed_upgrade
        return (committed_upgrade.terminal_history(manager, record) if physical_context is None else
                committed_upgrade.terminal_history(manager, record, physical_context=physical_context))
    c = record.get("rollout_completion")
    if not c:
        error("RESTART_TERMINAL_COMPLETION_MISSING")
    i.finalization.validate(c)
    g, current = record["guard"], record["current"]
    controller = g["controller"]
    if (c["installation_root"] != original_root
            or c["controller_digest"] != digest(controller)
            or c["production_digest"] != digest(g["production"])
            or c["generation_digest"] != digest(g.get("generation"))
            or c["generation_id"] != g["generation"]["generation_id"]
            or c["committed_revision"] > g["revision"]):
        error("RESTART_TERMINAL_BINDING_CHANGED")
    if c["selection_digest"] != digest(current):
        if (c["selection_digest"] != digest(controller)
                or {k: v for k, v in current.items() if k != "selection_id"}
                != {k: v for k, v in controller.items() if k != "selection_id"}):
            error("RESTART_TERMINAL_SUCCESSOR_INVALID")
    marker = record.get("rollout_handoff")
    if marker:
        i.handoff.validate(marker)
        op = marker.get("new_operation_id", marker.get("operation_id"))
        fp = marker.get("new_request_fingerprint", marker.get("request_fingerprint"))
        if (marker["status"] != "PREPARED" or op != c["operation_id"]
                or fp != c["request_fingerprint"] or marker.get("target_artifact") != current["artifact"]):
            error("RESTART_TERMINAL_MARKER_CONFLICT")
    candidate_path = g["production"]["path"] if context is None else context.candidate_path(manager, record)
    candidates = CandidateStore(candidate_path, read_only=True).by_receipt_id(c["receipt_id"])
    if len(candidates) != 1:
        error("RESTART_TERMINAL_CANDIDATE_MISSING")
    candidate = candidates[0]
    refs = c["canonical_refs"]
    if (candidate.get("status") != "APPROVED" or candidate["candidate_id"] != c["candidate_id"]
            or candidate.get("canonical_refs") != refs or candidate["project_id"] != c["project_id"]):
        error("RESTART_TERMINAL_CANDIDATE_CONFLICT")
    canonical = i._roots(current).data_root / "canonical-main"
    if context is not None:
        canonical = context.canonical_root(manager, record)
    report = load_receipt(str(canonical / "ingestion"), refs["ingestion_id"])
    cp = (report or {}).get("checkpoint", {})
    approval = (report or {}).get("approval", {})
    if (not report or report.get("status") != "COMMITTED_CHECKPOINTED"
            or cp.get("checkpoint_id") != refs["checkpoint_id"]
            or cp.get("canonical_revision") != refs["canonical_revision"]
            or approval.get("status") != "APPROVED"
            or approval.get("candidate_digest") != report.get("candidate_digest")
            or approval != candidate.get("commit_report", {}).get("approval")
            or approval.get("review_packet_digest") != candidate.get("review_packet_digest")):
        error("RESTART_TERMINAL_COMMIT_CONFLICT")
    source = (canonical / "ingestion" / "evidence" / c["request_fingerprint"] / "source.bin").read_bytes()
    if i.artifacts.digest_bytes(source) != c["request_fingerprint"] or json.loads(source).get("project_id") != c["project_id"]:
        error("RESTART_TERMINAL_RECEIPT_CONFLICT")
    with CanonicalSession(str(canonical)) as session:
        session.require_current_projection()
        matches = [x for x in session.engine.checkpoints.all_checkpoints
                   if x["checkpoint_id"] == refs["checkpoint_id"]
                   and "journal:" + x["checkpoint_digest"] == refs["canonical_revision"]]
        if len(matches) != 1:
            error("RESTART_TERMINAL_CHECKPOINT_MISSING")
        cp = matches[0]
        events = session.engine.journal.events
        seq = cp["last_event_sequence"]
        if seq < 1 or seq > len(events) or events[seq - 1]["event_digest"] != cp["last_event_digest"]:
            error("RESTART_TERMINAL_JOURNAL_CONFLICT")
        ids = report.get("journal", {}).get("event_ids", [])
        if not ids or not set(ids) <= {e["event_id"] for e in events[:seq]}:
            error("RESTART_TERMINAL_JOURNAL_CONFLICT")
        entities = {e.get("payload", {}).get("entity_id"): e.get("payload", {}).get("entity", {})
            for e in events[:seq] if e["event_id"] in ids and e.get("event_type") == "ENTITY_CREATED"
            and e.get("actor") == "ingestion:" + refs["ingestion_id"]}
        memory, provenance = entities.get(refs["memory_id"], {}), entities.get(refs.get("provenance_id"), {})
        room = session.active_project_room(c["project_id"])
        if (memory.get("room_id") != candidate["room_id"] or not room or room["room_id"] != candidate["room_id"]
                or refs.get("provenance_id") not in memory.get("provenance_refs", [])
                or provenance.get("content_hash") != c["request_fingerprint"]
                or provenance.get("source_revision") != c["receipt_id"]):
            error("RESTART_TERMINAL_PROVENANCE_CONFLICT")
    return c


def task_bindings(manager, record):
    from . import installation as i
    if record["owner_sid"] != i.windows.current_sid():
        error("RESTART_OWNER_CHANGED")
    manager._verify(record["current"])
    if record["guard"]["controller"] != record["current"]:
        manager._verify(record["guard"]["controller"])
    manager._verify_stores(record["current"])
    for role, expected in record["guard"]["generation"]["tasks"].items():
        task = manager.scheduler.observe(expected["name"])
        if not task or task.get("identity") != expected["identity"] or task.get("enabled") is not True:
            error("RESTART_TASK_CHANGED")


def writer_proof(manager, before, after, name):
    """Physical authorization stays in the sole writer, including direct callers."""
    from . import installation as i
    manager._carrier(before["guard"]["controller"])
    if name == INTENTS[1]:
        return
    task_bindings(manager, before)
    if name == INTENTS[0]:
        if manager.production_generation_status(before)["status"] != "CONVERGED":
            error("RESTART_GENERATION_NOT_READY")
        # Enrol observes an already writable terminal installation. The legacy
        # maintenance helper requires WRITE_BLOCKED and is intentionally not
        # widened. Retain the same CandidateStore lock for this read-only proof.
        lock = i.WriterLock(before["guard"]["production"]["lock_root"])
        try:
            lock.acquire()
        except i.WriterAlreadyActiveError:
            error("RESTART_STORE_BUSY")
        try:
            if manager.read() != before:
                error("CONTROL_DIGEST_CONFLICT")
            terminal_history(manager, before)
            from . import same_selection_recovery as run
            run._publish_upgrade_boot(manager, before, after)
        finally:
            lock.release()
        return
    if getattr(manager, "_runtime_owner", None) is None:
        error("EXACT_RETAINED_RUNTIME_OWNER_REQUIRED")
    manager._retained_owner(manager._runtime_owner, getattr(manager, "_controller_identity", None))
    from . import same_selection_recovery as run
    run.controller_identity(manager, before)
    if name == INTENTS[2]:
        run._require_dead_child(manager, before,
                                logon=after["restart_policy"]["attempt"]["cause"] == "LOGON")
    elif name == INTENTS[5] and before["pending"] is None:
        run.require_dead_child(manager, before)
    elif name == INTENTS[3]:
        stage = after["restart_policy"]["attempt"]["stage"]
        if stage in ("RESIDUE_RETIRED", "SPAWN_RESERVED"):
            if any(i.read_record(manager.root / n) is not None for n in (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2)):
                error("RESTART_RESIDUE_NOT_RETIRED")
            if i.windows.listener_pids(before["current"]["port"]):
                error("RESTART_UNKNOWN_LISTENER")
        else:
            run.require_runtime(manager, before)
    elif name in (INTENTS[4], INTENTS[6]):
        run.require_runtime(manager, before)
        observation = manager.production_generation_status(before)
        if observation["status"] != "CONVERGED":
            exc = i.InstallationError("RESTART_GENERATION_NOT_READY")
            exc.restart_intent = name
            exc.generation_status = observation
            raise exc
        if name == INTENTS[6]:
            run.require_stability(manager, before)


def commit(manager, before, after, name):
    from . import installation as i
    if manager.read() != before:
        error("CONTROL_DIGEST_CONFLICT")
    after["guard"]["revision"] = before["guard"]["revision"] + 1
    manager.save(after, intent=getattr(i.WriteIntent, name),
                 expected_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD))
    return after


def configure(manager, action, expected_sha=None):
    from . import installation as i
    if action == "status":
        record = manager.read()
        try:
            p = require_policy(record, manager.root)
            return {"status": "ENROLLED", "enabled": True, "epoch": p["epoch"],
                    "used_attempts": p["used_attempts"], "attempt": p["attempt"],
                    "pending_class": "OWN_RECOVERY" if own_pending(record) else "OTHER_READ_ONLY" if record["pending"] else "NONE",
                    "mutation_performed": False}
        except i.InstallationError as exc:
            return {"status": "NOT_ENROLLED" if exc.code == "RESTART_POLICY_ABSENT" else "BLOCKED",
                    "reason_code": exc.code, "mutation_performed": False}
    if action not in ("enrol", "revoke") or not i.artifacts.valid_digest(expected_sha):
        error("EXACT_CONTROL_BINDING_REQUIRED")
    with manager.locked():
        before = manager.read()
        if i.artifacts.digest_file(manager.root / i.RECORD) != expected_sha:
            error("CONTROL_DIGEST_CONFLICT")
        after = copy.deepcopy(before)
        if action == "enrol":
            from . import same_selection_recovery as run
            policy_id = run._enrol_id(manager, before) or uuid.uuid4().hex
            after["restart_policy"] = {"version": VERSION, "policy_id": policy_id,
                "enabled": True, "epoch": 1, "binding": binding(before, manager.root),
                "causes": CAUSES, "max_attempts": 3, "used_attempts": 0,
                "attempt": None, "revocation_reason": None}
            name = INTENTS[0]
        else:
            after = revoke_proposal(before, "OWNER_REVOKED")
            name = INTENTS[1]
        commit(manager, before, after, name)
    return {"status": "ENROLLED" if action == "enrol" else "REVOKED", "mutation_performed": True}


def revoke_proposal(before, reason):
    after = copy.deepcopy(before)
    after["restart_policy"] = revoked(before, reason)
    after["guard"]["mode"] = "WRITE_BLOCKED"
    if own_pending(before):
        after["pending"] = None
        after["restart_policy"]["attempt"].update(stage="FAILED", failure="POLICY_REVOKED")
    return after
