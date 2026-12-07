"""One committed-V2 upgrade, using Installation.save and existing receipt authority.

The retirement bridge is deliberately readable by the unmodified source product.
The card commitment occupies its existing opaque operation ID; no new member is
published until the old runtime owner is gone. No rollback or enrol authority.
"""
import copy
import hashlib
import json
import logging
import os
import time
import uuid
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from pathlib import Path
from runtime.jcs import jcs_sha256_hex as digest
from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import readiness_validation
from .candidate_store_maintenance import store_observation_scope

VERSION = "EMH_COMMITTED_V2_UPGRADE_V1"
CARD_VERSION = "EMH_COMMITTED_V2_UPGRADE_CARD_V1"
COLD_CARD_VERSION = "EMH_COMMITTED_V2_COLD_SOURCE_CARD_V1"
# Cooperative admission budget for each source lease region. OS/COM/file calls
# already entered are not preempted; expiry never grants cancellation or replay.
COLD_SOURCE_LEASE_BUDGET_SECONDS = 3600
NORMAL_VERSION = "EMH_NORMAL_V2_UPGRADE_V1"
NORMAL_CARD_VERSION = "EMH_NORMAL_V2_UPGRADE_CARD_V1"
NORMAL_LOCAL_CARD_VERSION = "EMH_NORMAL_V2_UPGRADE_LOCAL_CARD_V2"
NORMAL_INTENTS = ("V2_NORMAL_UPGRADE_RESERVE", "V2_NORMAL_UPGRADE_BIND")
INTENTS = ("V2_UPGRADE_RESERVE", "V2_UPGRADE_BIND", "V2_UPGRADE_TASKS_READY",
           "V2_UPGRADE_SPAWN", "V2_UPGRADE_READ_READY", "V2_UPGRADE_ADMIT",
           "V2_UPGRADE_ATTEMPT_BIND", "V2_UPGRADE_CLOSE", "V2_UPGRADE_FINALIZE",
           "V2_UPGRADE_INTERRUPT", "V2_UPGRADE_REVOKE", "V2_UPGRADE_RESUME_BOUND",
           "V2_UPGRADE_RESUME_COMPLETE", "V2_UPGRADE_RESET_NO_EFFECT")
STAGES = ("TARGET_BOUND", "TASKS_READY", "SPAWN_RESERVED", "READ_READY",
          "ADMISSION_OPEN", "ATTEMPT_BOUND", "INTERRUPTED", "COMPLETE", "REVOKED")
FIELDS = {"version", "card", "card_digest", "operation_id", "stage", "target",
          "generation", "tunnel", "attempt", "first_write", "completion"}
CARD_FIELDS = {"schema", "nonce", "owner_sid", "control_root", "source_control_sha256",
               "source_record", "carrier", "release_order", "first_request", "authorization_ref"}
_AUTHORITY = ContextVar("committed_upgrade_authority", default=None)
_ENTRY_ORDER = ContextVar("upgrade_entry_order", default=False)
_COLD_LEASES = ContextVar("committed_upgrade_cold_source_leases", default=None)
NORMAL_FIELDS = CARD_FIELDS | {"normal_source"}
PROJECTIONS = {
    INTENTS[0]: ("pending", "guard/mode", "guard/revision", "restart_policy"),
    INTENTS[1]: ("upgrade", "pending", "current", "guard/controller", "guard/generation", "guard/revision", "restart_policy"),
    INTENTS[2]: ("upgrade/stage", "pending/stage", "guard/revision"),
    INTENTS[3]: ("upgrade/stage", "upgrade/attempt", "pending/stage", "guard/revision"),
    INTENTS[4]: ("upgrade/stage", "pending/stage", "guard/revision"),
    INTENTS[5]: ("upgrade/stage", "upgrade/first_write", "pending/stage", "pending/retirement/first_write", "guard/mode", "guard/revision"),
    INTENTS[6]: ("upgrade/stage", "upgrade/first_write/bound_attempt_id", "upgrade/first_write/receipt_id", "pending/stage", "pending/retirement/first_write/bound_attempt_id", "pending/retirement/first_write/receipt_id", "guard/revision"),
    INTENTS[7]: ("guard/mode", "guard/revision"),
    INTENTS[8]: ("upgrade/stage", "upgrade/completion", "pending", "guard/mode", "guard/revision", "release_floor"),
    INTENTS[9]: ("upgrade/stage", "upgrade/first_write", "pending", "guard/mode", "guard/revision"),
    INTENTS[10]: ("upgrade/stage", "pending", "guard/mode", "guard/revision"),
    INTENTS[11]: ("upgrade/stage", "pending/stage", "guard/mode", "guard/revision"),
    INTENTS[12]: ("upgrade/stage", "pending", "guard/mode", "guard/revision"),
    INTENTS[13]: ("upgrade/stage", "upgrade/first_write/bound_attempt_id", "upgrade/first_write/receipt_id", "pending/stage", "pending/retirement/first_write/bound_attempt_id", "pending/retirement/first_write/receipt_id", "guard/mode", "guard/revision"),
}


def error(code):
    from .installation import InstallationError
    raise InstallationError(code)


def control_digest(value):
    """Versioned lossless JSON commitment for native 64-bit historical IDs.

    The public JCS number domain is unchanged. Its input here is one JSON string;
    sorted compact JSON preserves the complete control values and their types.
    """
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=True, allow_nan=False)
    return digest({"format": "EMH_UPGRADE_CONTROL_JSON_V1", "json": encoded})


def operation(card):
    return control_digest(card)[:32]


def normal_source(source):
    """A separate closed steady NORMAL domain; never infer a FULL history."""
    from . import installation as i
    i.validate_control_record_structure(source)
    i.validate_setup_write_authority(source)
    if any(k in source for k in ("migration", "upgrade", "rollout_completion",
                                "rollout_handoff", "setup_full_completion", "restart_policy")):
        error("NORMAL_UPGRADE_SOURCE_OUTSIDE_SUPPORT")
    return source


def _normal_console_lifecycle_context(source, *, allow_startup_failure=True):
    """Build a product-verified Console lifecycle context bound to source control."""
    return {
        "lifecycle": "NORMAL_FULL_UPGRADE",
        "role": "console",
        "expected_run_root": source["current"]["roots"]["runtime_root"],
        "expected_run_root_identity": list(
            source["guard"]["local_write"]["root_identities"]["runtime_root"]),
        "owner_sid": source["owner_sid"],
        "allow_startup_failure": bool(allow_startup_failure),
    }


def normal_history(manager, source, expected=None, *, physical_context=None,
                   console_lifecycle_context=None):
    """Stable semantic history, independent of later CandidateStore inodes."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    normal_source(source)
    authority = source["guard"]["local_write"]
    context = None
    if physical_context is not None:
        from .root_relocation import checked_history_context
        context = checked_history_context(physical_context, manager, source)
    identities = (i._setup_root_identities(manager.root, source["current"]) if context is None
                  else context.original_identities(manager, source))
    if identities != authority["root_identities"]:
        error("NORMAL_UPGRADE_ROOT_IDENTITY_CHANGED")
    roots = i._setup_roots(source["current"]) if context is None else context.setup_roots(manager, source)
    state = (i._setup_state(
                 source["current"], authority["initial_state"]["project_id"],
                 console_lifecycle_context=console_lifecycle_context)
             if context is None
             else context.setup_state(
                 manager, source, authority["initial_state"]["project_id"],
                 console_lifecycle_context=console_lifecycle_context))
    if any(state[k] != authority["initial_state"][k] for k in ("room_id", "genesis_event_digest")):
        error("NORMAL_UPGRADE_GENESIS_CHANGED")
    candidates = CandidateStore(roots.candidate_store_path, read_only=True).all()
    indexed = {c["candidate_id"]: c for c in candidates}
    if len(indexed) != len(candidates):
        error("NORMAL_UPGRADE_CANDIDATE_DUPLICATE")
    with CanonicalSession(str(roots.canonical_root)) as session:
        session.require_current_projection()
        events = session.engine.journal.events
        if not events or events[0]["event_digest"] != authority["initial_state"]["genesis_event_digest"]:
            error("NORMAL_UPGRADE_GENESIS_CHANGED")
        if expected is None:
            selected = candidates
            prefix = {"sequence": len(events), "digest": events[-1]["event_digest"]}
        else:
            if (not isinstance(expected, dict) or set(expected) != {"prefix", "candidates"}
                    or not isinstance(expected["candidates"], list)):
                error("NORMAL_UPGRADE_HISTORY_INVALID")
            prefix = expected["prefix"]
            if (not isinstance(prefix, dict) or set(prefix) != {"sequence", "digest"}
                    or type(prefix["sequence"]) is not int or prefix["sequence"] < 1
                    or prefix["sequence"] > len(events)
                    or events[prefix["sequence"] - 1]["event_digest"] != prefix["digest"]):
                error("NORMAL_UPGRADE_JOURNAL_PREFIX_CHANGED")
            selected = []
            for binding in expected["candidates"]:
                if (not isinstance(binding, dict) or set(binding) != {
                        "candidate_id", "receipt_id", "request_fingerprint", "candidate_digest", "committed"}
                        or binding["candidate_id"] not in indexed):
                    error("NORMAL_UPGRADE_HISTORY_CANDIDATE_MISSING")
                selected.append(indexed[binding["candidate_id"]])
        bindings = []
        for c in sorted(selected, key=lambda c: c["candidate_id"]):
            packet = c.get("review_packet") or {}
            fingerprint = packet.get("source_content_hash")
            if c.get("status") != "APPROVED" or not i.artifacts.valid_digest(fingerprint):
                error("NORMAL_UPGRADE_UNFINISHED_BUSINESS")
            raw = (roots.canonical_root / "ingestion" / "evidence" / fingerprint / "source.bin").read_bytes()
            receipt = json.loads(raw)
            rid = receipt.get("receipt_id")
            if not isinstance(rid, str) or not rid.startswith("EFR-"):
                error("NORMAL_UPGRADE_SOURCE_RECEIPT_INVALID")
            permit = {"receipt_id": rid, "expected_request_fingerprint": fingerprint}
            proof = (i.finalization._committed_receipt_evidence(
                         manager, source, permit, canonical_session=session)
                     if physical_context is None else
                     i.finalization._committed_receipt_evidence(
                         manager, source, permit, physical_context=physical_context,
                         canonical_session=session))
            if proof["candidate_id"] != c["candidate_id"] or proof["project_id"] != state["project_id"]:
                error("NORMAL_UPGRADE_HISTORY_BINDING_CHANGED")
            bindings.append({"candidate_id": c["candidate_id"], "receipt_id": rid,
                             "request_fingerprint": fingerprint,
                             "candidate_digest": control_digest(c), "committed": proof})
    result = {"prefix": prefix, "candidates": bindings}
    if expected is not None and result != expected:
        error("NORMAL_UPGRADE_HISTORY_CHANGED")
    return result


def normal_tasks(manager, source, tunnel, *, deployment_profile=None):
    """Actual present/absent roles; an old generation is never manufactured."""
    from . import installation as i
    local_core = deployment_profile == "LOCAL_CORE"
    if deployment_profile is not None and not local_core:
        error("DEPLOYMENT_PROFILE_INVALID")
    if local_core and tunnel is not None:
        error("LOCAL_CORE_REMOTE_CONFIGURATION_CONFLICT")
    if not local_core and not isinstance(tunnel, dict):
        error("NORMAL_UPGRADE_TUNNEL_CONFIGURATION_REQUIRED")
    xml = task_xml(manager, source["current"], tunnel)
    names = {"gateway": source["current"]["task_name"], "console": i.CONSOLE_TASK,
             "tunnel": i.TUNNEL_TASK}
    roles = {}
    for role, name in names.items():
        actual = manager.scheduler.observe(name)
        expected = (source["current"]["task_identity"] if role == "gateway"
                    else (actual or {}).get("identity") if local_core
                    else manager.scheduler.plan(xml[role])["identity"])
        if local_core and role != "gateway" and actual is not None and (
                actual.get("enabled") is not False or actual.get("instances") != []
                or type(actual.get("state")) is not int or actual["state"] in (2, 4)):
            error("LOCAL_CORE_OPTIONAL_WRITER_NOT_RETIRED")
        if (role == "gateway" and actual is None or actual is not None and (
                actual.get("identity") != expected or type(actual.get("enabled")) is not bool
                or type(actual.get("state")) is not int or not isinstance(actual.get("instances"), list))):
            error("NORMAL_UPGRADE_SOURCE_TASK_CHANGED")
        roles[role] = {"name": name, "identity": expected if actual is not None else None}
    legacy = {}
    for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart", "EMH-MCP-Tunnel"):
        if name in names.values():
            continue
        task = manager.scheduler.observe(name)
        if task and (task.get("enabled") or task.get("instances") or task.get("state") in (2, 4)):
            error("NORMAL_UPGRADE_LEGACY_WRITER_ACTIVE")
        legacy[name] = task["identity"] if task else None
    return {"roles": roles, "legacy_tasks": legacy}


def normal_source_plan(manager, tunnel, *, deployment_profile=None):
    """Read-only exact-card input. It does not issue execution authority."""
    from . import installation as i
    source = normal_source(manager.read())
    manager._verify(source["current"])
    console_context = (_normal_console_lifecycle_context(source, allow_startup_failure=True)
                       if deployment_profile is None and isinstance(tunnel, dict) else None)
    return {"history": normal_history(manager, source,
                                      console_lifecycle_context=console_context),
            **normal_tasks(manager, source, tunnel, deployment_profile=deployment_profile), "tunnel": copy.deepcopy(tunnel),
            "runtime": normal_observation(manager, source)}


def validate_normal_card(card):
    from . import installation as i
    local_core = card.get("schema") == NORMAL_LOCAL_CARD_VERSION
    fields = NORMAL_FIELDS | {"deployment_profile"} if local_core else NORMAL_FIELDS
    if (set(card) != fields or local_core and card.get("deployment_profile") != "LOCAL_CORE"
            or not i._identifier(card.get("nonce"))
            or not isinstance(card.get("authorization_ref"), str) or not card["authorization_ref"]
            or not Path(card["control_root"]).is_absolute()
            or not i.artifacts.valid_digest(card["source_control_sha256"])):
        error("NORMAL_UPGRADE_CARD_INVALID")
    source = normal_source(card["source_record"])
    n = card["normal_source"]
    if local_core and (not isinstance(n, dict) or n.get("tunnel") is not None):
        error("LOCAL_CORE_REMOTE_CONFIGURATION_CONFLICT")
    if not local_core and isinstance(n, dict) and not isinstance(n.get("tunnel"), dict):
        error("NORMAL_UPGRADE_CARD_INVALID")
    if (source["owner_sid"] != card["owner_sid"] or type(card["release_order"]) is not int
            or card["release_order"] <= source["release_floor"]
            or not isinstance(n, dict) or set(n) != {"history", "roles", "legacy_tasks", "tunnel", "runtime"}
            or not isinstance(n["roles"], dict) or set(n["roles"]) != {"gateway", "console", "tunnel"}):
        error("NORMAL_UPGRADE_CARD_INVALID")
    for role, binding in n["roles"].items():
        if (not isinstance(binding, dict) or set(binding) != {"name", "identity"}
                or not isinstance(binding["name"], str) or not binding["name"]
                or binding["identity"] is not None and not i.artifacts.valid_digest(binding["identity"])):
            error("NORMAL_UPGRADE_CARD_INVALID")
    if (n["roles"]["gateway"] != {"name": source["current"]["task_name"], "identity": source["current"]["task_identity"]}
            or n["roles"]["console"]["name"] != i.CONSOLE_TASK or n["roles"]["tunnel"]["name"] != i.TUNNEL_TASK
            or not isinstance(n["history"], dict) or not isinstance(n["history"].get("candidates"), list)
            or not isinstance(n["runtime"], dict) or n["runtime"].get("status") not in ("RUNNING", "INSTALLED_STOPPED")
            or card["nonce"] == source["guard"]["local_write"]["operation_id"]):
        error("NORMAL_UPGRADE_CARD_INVALID")
    if "legacy_runtime" in n["runtime"]:
        witness = n["runtime"]["legacy_runtime"]
        if (set(n["runtime"]) != {"status", "legacy_runtime"} or n["runtime"]["status"] != "INSTALLED_STOPPED"
                or not isinstance(witness, dict) or set(witness) != {"stop_operation_id", "volume", "file_index", "sha256"}
                or not i._identifier(witness["stop_operation_id"]) or not i.artifacts.valid_digest(witness["sha256"])
                or type(witness["volume"]) is not int or witness["volume"] < 0
                or type(witness["file_index"]) is not int or witness["file_index"] <= 0):
            error("NORMAL_UPGRADE_CARD_INVALID")
    request = card["first_request"]
    if (not isinstance(request, dict) or set(request) != {"receipt_id", "request_fingerprint"}
            or not isinstance(request["receipt_id"], str) or not request["receipt_id"].startswith("EFR-")
            or not i.artifacts.valid_digest(request["request_fingerprint"])):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    excluded = n["history"].get("candidates", [])
    if (request["receipt_id"] in {b["receipt_id"] for b in excluded}
            or request["request_fingerprint"] in {b["request_fingerprint"] for b in excluded}
            or request["request_fingerprint"] == source["guard"]["local_write"]["source_control_sha256"]):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    c = card["carrier"]
    if (not isinstance(c, dict) or set(c) != {"source_root", "source_commit", "source_tree", "archive_path",
            "archive_sha256", "manifest_sha256", "descriptor_path", "descriptor_sha256"}
            or any(not i.artifacts.valid_digest(c[k]) for k in ("archive_sha256", "manifest_sha256", "descriptor_sha256"))
            or c["archive_sha256"] == source["current"]["artifact"]["archive_sha256"]):
        error("UPGRADE_CARRIER_CARD_INVALID")
    return card


def is_normal(card):
    return card.get("schema") in (NORMAL_CARD_VERSION, NORMAL_LOCAL_CARD_VERSION)


def _completed_setup_stop(manager, source, marker_change):
    """Find the original protected setup operation immediately preceding this revision."""
    import win32file
    from . import installation as i
    previous = copy.deepcopy(source)
    previous["guard"]["revision"] -= 2
    operations = manager.root / "setup-lifecycle-operations"
    if previous["guard"]["revision"] < 0 or not operations.is_dir():
        error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
    root_id = i._setup_control_identity(manager.root)
    expected = i._canonical_record_bytes(previous)
    match = None
    with i.windows.path_guard(operations):
        for directory in operations.iterdir():
            if not i._identifier(directory.name):
                continue
            path = directory / "source.json"
            if not path.is_file():
                error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
            with i.windows.dependency_file_guard(path) as handle:
                info = path.stat()
                if info.st_nlink != 1 or info.st_size > i._MAX_SETUP_SOURCE_PROOF_BYTES:
                    error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
                created = win32file.GetFileInformationByHandleEx(handle, win32file.FileBasicInfo)["CreationTime"]
                # A stop whose immutable preimage predates the last native metadata
                # change cannot have retired this object. Avoid loading old preimages.
                if marker_change >= created:
                    continue
                with path.open("rb") as stream:
                    raw = stream.read(i._MAX_SETUP_SOURCE_PROOF_BYTES + 1)
                try:
                    proof = json.loads(raw)
                    if (not isinstance(proof, dict) or set(proof) != {"proof_version", "nonce", "kind", "control_root", "source_raw"}
                            or proof["proof_version"] != "EMH_SETUP_LIFECYCLE_SOURCE_V1"
                            or not i._identifier(proof["nonce"]) or proof["kind"] not in ("start", "stop")
                            or proof["control_root"] != root_id
                            or raw != i._canonical_record_bytes(proof)
                            or i.artifacts.digest_bytes(raw)[:32] != directory.name):
                        error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
                    prior = json.loads(bytes.fromhex(proof["source_raw"]))
                except (ValueError, TypeError, UnicodeError) as exc:
                    raise i.InstallationError("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE") from exc
                if i._canonical_record_bytes(prior) != expected:
                    continue
                if match is not None or proof["kind"] != "stop":
                    error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
                match = directory.name
    if match is None:
        error("NORMAL_UPGRADE_STOP_PROOF_UNAVAILABLE")
    return match


def _legacy_marker_snapshot(path):
    """Read bytes and native file identity through the same delete-sharing handle."""
    import msvcrt
    import win32file
    from . import installation as i
    with i.windows.open_lifecycle_metadata(path) as handle:
        info = os.fstat(handle.fileno())
        basic = win32file.GetFileInformationByHandleEx(msvcrt.get_osfhandle(handle.fileno()), win32file.FileBasicInfo)
        raw = handle.read(32769)
        if (info.st_nlink != 1 or not info.st_ino or not 0 < len(raw) <= 32768
                or info.st_size != len(raw)):
            error("NORMAL_UPGRADE_LEGACY_RUNTIME_INVALID")
    marker = i._decode_record_snapshot(raw, path)
    i.validate_runtime(marker)
    return marker, {"volume": info.st_dev, "file_index": info.st_ino,
                    "sha256": i.artifacts.digest_bytes(raw)}, basic["ChangeTime"]


def _stopped_source_residues(manager, record, *, source=None):
    """A lone setup gateway has a different publisher from a controller/child pair."""
    from . import installation as i
    from .same_selection_recovery import require_dead_child
    if source is None:
        source = record
    path = manager.root / i.RUNTIME_RECORD
    if (not os.path.lexists(path) or i.read_lifecycle_record(manager.root / i.RUNTIME_RECORD_V2) is not None
            or i.read_lifecycle_record(manager.root / i.LAUNCH_INTENT) is not None):
        return require_dead_child(manager, record), None
    task = manager.scheduler.observe(source["current"]["task_name"])
    if (not task or task["identity"] != source["current"]["task_identity"] or task["enabled"] is not False
            or task["instances"] or task["state"] in (2, 4) or i.windows.listener_pids(source["current"]["port"])
            or i.windows.writer_lock_active(manager.root / "runtime-owner" / "writer.lock")):
        error("NORMAL_UPGRADE_LEGACY_RUNTIME_NOT_RETIRED")
    with i.windows.dependency_file_guard(path):
        marker, witness, written = _legacy_marker_snapshot(path)
        process = marker["process"]
        expected_exe = i._roots(source["current"]).install_root / "pythonw.exe"
        if (marker["selection_id"] != source["current"]["selection_id"] or process["owner_sid"] != source["owner_sid"]
                or i._plain_path(process["executable"]) != i.windows.path_key(expected_exe)
                or i.windows.same_file_identity(process["executable"], expected_exe) is not True):
            error("NORMAL_UPGRADE_LEGACY_RUNTIME_INVALID")
        try:
            with i.windows.ProcessHandle(process["pid"]) as handle:
                observed_process = handle.identity()
                i.validate_process(observed_process)
                if observed_process != process:
                    # A live occupant at the same PID proves the recorded setup
                    # gateway lifetime ended ONLY when its validated four-field
                    # native identity matches the queried PID with a strictly
                    # different creation_time. Same creation_time with differing
                    # fields, incomplete identity, or access-denied handles fail
                    # closed without touching the current occupant.
                    if (observed_process["pid"] == process["pid"]
                            and observed_process["creation_time"] != process["creation_time"]):
                        pass
                    else:
                        error("RESTART_PID_REUSED")
                elif not handle.exited():
                    error("RESTART_CHILD_STILL_ALIVE")
        except i.windows.ProcessNotRunning:
            pass
        except i.InstallationError:
            raise
        except Exception:
            error("NORMAL_UPGRADE_LEGACY_RUNTIME_UNKNOWN")
        witness["stop_operation_id"] = _completed_setup_stop(manager, source, written)
    return {i.LAUNCH_INTENT: None, i.RUNTIME_RECORD: marker, i.RUNTIME_RECORD_V2: None}, witness


def _reserved_stopped_residues(manager, record, card):
    residues, observed = _stopped_source_residues(manager, record, source=card["source_record"])
    expected = card["normal_source"]["runtime"].get("legacy_runtime")
    if observed != expected and (observed is not None or any(v is not None for v in residues.values())):
        error("NORMAL_UPGRADE_SOURCE_PROOF_CHANGED")
    # A lost response after the exact unlink can leave the same reservation with no records.
    return residues


def normal_observation(manager, source):
    """Stopped with Task enabled is supported, but not already retired."""
    from . import installation as i
    observed = manager.observe_v2(source)
    if observed.get("status") not in ("RUNNING", "INSTALLED_STOPPED"):
        error("NORMAL_UPGRADE_SOURCE_RUNTIME_UNKNOWN")
    task = manager.scheduler.observe(source["current"]["task_name"])
    if (not task or task["identity"] != source["current"]["task_identity"]
            or bool(task["instances"] or task["state"] in (2, 4)) != (observed["status"] == "RUNNING")):
        error("NORMAL_UPGRADE_SOURCE_RUNTIME_UNKNOWN")
    result = {"status": observed["status"]}
    if observed["status"] == "RUNNING":
        for role in ("controller", "process"):
            i.validate_process(observed.get(role))
            if observed[role]["owner_sid"] != source["owner_sid"]:
                error("NORMAL_UPGRADE_SOURCE_RUNTIME_UNKNOWN")
            result[role] = copy.deepcopy(observed[role])
        if not i._identifier(observed.get("incarnation")):
            error("NORMAL_UPGRADE_SOURCE_RUNTIME_UNKNOWN")
        result["incarnation"] = observed["incarnation"]
    else:
        _, witness = _stopped_source_residues(manager, source)
        if witness is not None:
            result["legacy_runtime"] = witness
    return result


def reservation_image(source, card, observed):
    after = retirement_image(source)
    if is_normal(card):
        after["guard"].pop("local_write")
    retirement = ({"process": observed["process"], "incarnation": observed["incarnation"]}
                  if observed["status"] == "RUNNING" else {})
    after["pending"] = {"id": operation(card), "kind": "stop", "stage": "intent",
                        "before": source["current"], "target": source["current"], "retirement": retirement}
    after["guard"].update(mode="WRITE_BLOCKED", revision=source["guard"]["revision"] + 1)
    return after


def normal_transition(name, before, after):
    from . import installation as i
    if name == NORMAL_INTENTS[0]:
        normal_source(before)
        pending = after.get("pending") or {}
        if (pending.get("kind") != "stop" or pending.get("stage") != "intent"
                or pending.get("before") != before["current"] or pending.get("target") != before["current"]
                or not i._identifier(pending.get("id"))):
            error("UPGRADE_RESERVATION_INVALID")
        expected = copy.deepcopy(before)
        expected["guard"].pop("local_write")
        expected["guard"].update(mode="WRITE_BLOCKED", revision=before["guard"]["revision"] + 1)
        expected["pending"] = copy.deepcopy(pending)
        if after != expected:
            error("UPGRADE_TRANSITION_INVALID")
        i.validate_control_record_structure(after)
    elif name == NORMAL_INTENTS[1] and is_normal(after.get("upgrade", {}).get("card", {})):
        transition(INTENTS[1], before, after, normal_bind=True)
    else:
        error("NORMAL_UPGRADE_EDGE_INVALID")


def supported_source(source, control_root=None):
    """Existing writable completion; an in-flight or revoked source is excluded."""
    from . import installation as i, restart_policy as p
    from . import root_relocation
    root_relocation.require_writable(source)
    relocated_anchor = (isinstance(source, dict) and "upgrade" not in source
        and "retired_history_anchor" not in source
        and (source.get("root_relocation") or {}).get("role") == "TARGET"
        and source["root_relocation"].get("state") == "ACTIVE")
    compacted_anchor = (isinstance(source, dict) and "upgrade" not in source
        and isinstance(source.get("retired_history_anchor"), dict))
    if (not isinstance(source, dict) or source.get("version") != i.VERSION_V2
            or source.get("pending") is not None or "migration" in source
            or not source.get("rollout_completion") and (source.get("upgrade") or {}).get("stage") != "COMPLETE"
            and not relocated_anchor and not compacted_anchor
            or source.get("guard", {}).get("mode") != "V2_WRITABLE"
            or source["guard"].get("operation") is not None):
        error("UPGRADE_SOURCE_OUTSIDE_SUPPORT")
    i.validate_control_record_structure(source)
    i.validate_guard(source)
    if relocated_anchor:
        root_relocation.upgrade_source_anchor(source, control_root)
    elif "root_relocation" in source:
        root_relocation.check_control_location(source, Path(control_root or source["root_relocation"]["target"]["path"]))
        if source["root_relocation"].get("state") != "ACTIVE":
            root_relocation.validate_active_binding(source, materialize=False)
    if "upgrade" in source and source["upgrade"]["stage"] != "COMPLETE":
        error("UPGRADE_SOURCE_OUTSIDE_SUPPORT")
    if source.get("restart_policy") is not None:
        try:
            policy = p.require_policy(source, control_root)
            if policy["attempt"] is not None and policy["attempt"]["stage"] != "COMPLETE":
                error("UPGRADE_SOURCE_OUTSIDE_SUPPORT")
        except i.InstallationError as exc:
            raise i.InstallationError("UPGRADE_SOURCE_OUTSIDE_SUPPORT") from exc
    return source


def is_cold(card):
    return isinstance(card, dict) and card.get("schema") == COLD_CARD_VERSION


def _cold_filetime(boot):
    from datetime import datetime, timezone
    from .rollout_handoff import boot_time
    delta = boot_time(boot) - datetime(1601, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 10000000 + delta.microseconds * 10


def _cold_root_identities(manager, source):
    """Equality bindings, never a grant of protected-source trust to legacy data."""
    from . import installation as i
    if source["current"]["layout"] == "split_setup":
        i._setup_root_identities(manager.root, source["current"])
    # Preserve the original legacy executable trust boundary. The existing
    # legacy retirement transaction already uses these data/store roots; their
    # handle identities do not turn them into qualified executable sources.
    dependency_root = source["guard"]["generation"]["tunnel_dependency_root"]
    with i.windows.path_guard(manager.root), i.windows.path_guard(i._roots(source["current"]).install_root), i.windows.path_guard(dependency_root):
        identities = {}
        for name, value in {"control": str(manager.root), **source["current"]["roots"],
                            "tunnel_dependency_root": dependency_root}.items():
            i._plain_path(value)
            for path in i.windows.path_chain(value):
                i.windows.assert_regular(path)
            identities[name] = i.windows.retirement_file_identity(value, directory=True)
        return identities


def _validate_cold_source(source, root, cold):
    from . import installation as i, rollout_handoff as h
    supported_source(source, root)
    if (source.get("restart_policy") is not None or source.get("root_relocation") is not None
            or source["current"]["layout"] != "legacy"
            or (source.get("upgrade") or {}).get("stage") != "COMPLETE"
            or set(source["guard"]["generation"]["tasks"]) != {"gateway", "console", "tunnel"}
            or not isinstance(cold, dict) or set(cold) != {"boot", "old_boot", "roots", "lifecycle"}
            or cold["old_boot"] != source["upgrade"]["attempt"]["boot"]):
        error("COLD_SOURCE_OUTSIDE_SUPPORT")
    h.require_later_boot(cold["old_boot"], cold["boot"])
    names = (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2)
    if (not isinstance(cold["roots"], dict)
            or set(cold["roots"]) != {"control", *source["current"]["roots"], "tunnel_dependency_root"}
            or not isinstance(cold["lifecycle"], dict) or set(cold["lifecycle"]) != set(names)):
        error("COLD_SOURCE_BINDING_INVALID")
    for identity in cold["roots"].values():
        if (not isinstance(identity, dict) or set(identity) != {"volume", "file_index", "resolved_path"}
                or type(identity["volume"]) is not int or type(identity["file_index"]) is not int
                or identity["file_index"] <= 0 or not isinstance(identity["resolved_path"], str)):
            error("COLD_SOURCE_ROOT_IDENTITY_INVALID")
    for row in cold["lifecycle"].values():
        if (not isinstance(row, dict) or set(row) != {"bytes", "sha256", "value"}
                or type(row["bytes"]) is not int or not 0 < row["bytes"] <= 32768
                or not i.artifacts.valid_digest(row["sha256"]) or not isinstance(row["value"], dict)):
            error("COLD_SOURCE_LIFECYCLE_INVALID")
    runtime = cold["lifecycle"][i.RUNTIME_RECORD_V2]["value"]
    legacy = cold["lifecycle"][i.RUNTIME_RECORD]["value"]
    intent = cold["lifecycle"][i.LAUNCH_INTENT]["value"]
    if (set(runtime) != {"version", "controller", "application", "incarnation", "control_root",
            "selection_id", "launch_control_revision", "controller_artifact", "application_artifact"}
            or runtime["version"] != i.VERSION_V2 or runtime["control_root"] != str(root)
            or runtime["selection_id"] != source["current"]["selection_id"]
            or runtime["controller_artifact"] != source["guard"]["controller"]["artifact"]
            or runtime["application_artifact"] != source["current"]["artifact"]
            or runtime["incarnation"] != source["upgrade"]["attempt"]["incarnation"]
            or type(runtime["launch_control_revision"]) is not int
            or not 0 < runtime["launch_control_revision"] <= source["guard"]["revision"]
            or set(intent) != {"operation_id", "selection_id", "application_artifact", "launch_incarnation",
                "expected_child_spec", "controller_identity", "control_revision", "status"}
            or intent.get("operation_id") != source["upgrade"]["operation_id"]
            or intent["status"] != "LAUNCH_COMPLETE"
            or intent["selection_id"] != runtime["selection_id"]
            or intent["application_artifact"] != runtime["application_artifact"]
            or intent["launch_incarnation"] != runtime["incarnation"]
            or intent["controller_identity"] != runtime["controller"]
            or intent["control_revision"] != runtime["launch_control_revision"]
            or not isinstance(intent["expected_child_spec"], list)
            or not intent["expected_child_spec"]
            or any(not isinstance(value, str) for value in intent["expected_child_spec"])):
        error("COLD_SOURCE_LIFECYCLE_INVALID")
    i.validate_runtime(legacy)
    if legacy != {"version": i.VERSION, "selection_id": runtime["selection_id"],
                  "incarnation": runtime["incarnation"], "process": runtime["application"]}:
        error("COLD_SOURCE_LIFECYCLE_INVALID")
    lower, upper = _cold_filetime(cold["old_boot"]), _cold_filetime(cold["boot"])
    for process, selection in ((runtime["controller"], source["guard"]["controller"]),
                               (runtime["application"], source["current"])):
        i.validate_process(process)
        if (process["owner_sid"] != source["owner_sid"]
                or i.windows.path_key(process["executable"]) != i.windows.path_key(
                    Path(selection["roots"]["install_root"]) / "pythonw.exe")
                or not lower <= process["creation_time"] < upper):
            error("COLD_SOURCE_PREBOOT_IDENTITY_UNPROVEN")


def cold_source_plan(manager):
    """Read-only snapshot for an explicit new card, not admission or authority."""
    from . import installation as i
    source = manager.read()
    supported_source(source, manager.root)
    if ((source.get("upgrade") or {}).get("stage") != "COMPLETE"
            or source.get("restart_policy") is not None or source.get("root_relocation") is not None
            or source["current"]["layout"] != "legacy"):
        error("COLD_SOURCE_OUTSIDE_SUPPORT")
    raw = (manager.root / i.RECORD).read_bytes()
    cold = {"boot": i.windows.boot_identity(), "old_boot": source["upgrade"]["attempt"]["boot"],
            "roots": _cold_root_identities(manager, source), "lifecycle": {}}
    for name in (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2):
        value = (manager.root / name).read_bytes()
        cold["lifecycle"][name] = {"bytes": len(value), "sha256": i.artifacts.digest_bytes(value),
                                   "value": json.loads(value)}
    _validate_cold_source(source, manager.root, cold)
    if not i.launch_matches(cold["lifecycle"][i.LAUNCH_INTENT]["value"],
            cold["lifecycle"][i.RUNTIME_RECORD_V2]["value"], source, manager.root):
        error("COLD_SOURCE_LIFECYCLE_INVALID")
    if manager.read() != source or (manager.root / i.RECORD).read_bytes() != raw:
        error("COLD_SOURCE_CONTROL_CHANGED")
    return {"status": "COLD_SOURCE_SNAPSHOT_NOT_AUTHORITY", "cold_source": cold,
            "source_control_sha256": i.artifacts.digest_bytes(raw),
            "mutation_performed": False, "authority_issued": False}


def _cold_lock_paths(manager, card):
    from . import installation as i
    source = card["source_record"]
    return (manager.root / "runtime-owner", Path(source["guard"]["production"]["lock_root"]),
            i._roots(source["current"]).data_root / "canonical-main")


def _cold_require_leases(manager, card):
    from . import installation as i
    lease = _COLD_LEASES.get()
    paths = _cold_lock_paths(manager, card)
    if (not lease or lease[:3] != (manager, control_digest(card), i._execution_identity())
            or len(lease[3]) != len(paths) or any(not lock.held
                or i.windows.path_key(lock.data_dir) != i.windows.path_key(path)
                for lock, path in zip(lease[3], paths))):
        error("COLD_SOURCE_LEASES_REQUIRED")


def _cold_now():
    return time.monotonic()


def _cold_budget_check(manager, card):
    _cold_require_leases(manager, card)
    lease = _COLD_LEASES.get()
    if len(lease) != 5 or _cold_now() >= lease[4]:
        error("COLD_SOURCE_BUDGET_EXCEEDED")


@contextmanager
def _cold_leases(manager, card):
    """Original control -> runtime owner -> Candidate -> journal lock ordering."""
    from . import installation as i
    locks = []
    token = None
    try:
        for path in _cold_lock_paths(manager, card):
            lock = WriterLock(str(path))
            lock.acquire()
            locks.append(lock)
        token = _COLD_LEASES.set((manager, control_digest(card), i._execution_identity(),
                                  tuple(locks), _cold_now() + COLD_SOURCE_LEASE_BUDGET_SECONDS))
        yield
    except WriterAlreadyActiveError as exc:
        raise i.InstallationError("COLD_SOURCE_LEASE_CONFLICT") from exc
    finally:
        if token is not None:
            _COLD_LEASES.reset(token)
        for lock in reversed(locks):
            lock.release()


def _cold_quick_check(manager, record, card, *, retiring, observed_boot=None):
    from . import installation as i
    source, cold = card["source_record"], card["cold_source"]
    expected_raw = card["source_control_sha256"]
    expected_boot = cold["boot"]
    if retiring:
        if not bridge(record, card) or record["guard"]["revision"] != source["guard"]["revision"] + 1:
            error("COLD_SOURCE_RESERVATION_CHANGED")
        expected_raw = i.artifacts.digest_bytes(json.dumps(record, ensure_ascii=False,
            sort_keys=True, separators=(",", ":")).encode("utf-8") + b"\n")
        if observed_boot is not None:
            _cold_require_leases(manager, card)
            expected_boot = observed_boot
    elif record != source:
        error("COLD_SOURCE_CONTROL_CHANGED")
    if (manager.read() != record or i.artifacts.digest_file(manager.root / i.RECORD) != expected_raw
            or i.windows.boot_identity() != expected_boot):
        error("COLD_SOURCE_CONTROL_OR_BOOT_CHANGED")
    if _cold_root_identities(manager, source) != cold["roots"]:
        error("COLD_SOURCE_ROOT_CHANGED")
    if source["owner_sid"] != i.windows.current_sid():
        error("COLD_SOURCE_OWNER_CHANGED")
    for expected in source["guard"]["generation"]["tasks"].values():
        actual = manager.scheduler.observe(expected["name"])
        if (not actual or actual["identity"] != expected["identity"]
                or actual.get("definition_security_valid") is not True
                or actual.get("instances") or actual.get("state") in (2, 4)
                or (actual.get("enabled") is not True if not retiring else type(actual.get("enabled")) is not bool)):
            error("COLD_SOURCE_TASK_CHANGED_OR_ACTIVE")
    if i.windows.listener_pids(source["current"]["port"]):
        error("COLD_SOURCE_LISTENER_PRESENT")


def _cold_effect_check(manager, record, card, observed):
    _cold_quick_check(manager, record, card, retiring=True,
                      observed_boot=observed["observed_boot"])
    _cold_budget_check(manager, card)


@contextmanager
def cold_source_proof(manager, record, card, *, retiring=False):
    """Fresh proof; native observation handles remain held across the caller's effect."""
    from . import installation as i
    validate_card(card)
    if not is_cold(card):
        error("COLD_SOURCE_EXPLICIT_CARD_REQUIRED")
    source, cold = card["source_record"], card["cold_source"]
    observed_boot = cold["boot"]
    if retiring:
        from .rollout_handoff import require_later_boot
        _cold_require_leases(manager, card)
        observed_boot = i.windows.boot_identity()
        # This is a new physical qualification of the frozen operation, not a
        # changed card or a tolerance around its old observation. Invalid or
        # non-later observations cannot establish the ended source lifetime.
        _cold_filetime(observed_boot)
        require_later_boot(cold["old_boot"], observed_boot)
    _cold_quick_check(manager, record, card, retiring=retiring,
                      observed_boot=observed_boot if retiring else None)
    if _COLD_LEASES.get() is not None:
        _cold_require_leases(manager, card)
        _cold_budget_check(manager, card)
    else:
        for path in _cold_lock_paths(manager, card):
            if i.windows.writer_lock_active(path / "writer.lock"):
                error("COLD_SOURCE_WRITER_ACTIVE")
    manager._verify(source["current"])
    manager._verify(source["guard"]["controller"])
    manager._verify_stores(source["current"])
    generation = source["guard"]["generation"]
    i.generations.require_external_dependencies(generation["tunnel_dependencies"],
        dependency_root=generation["tunnel_dependency_root"])
    with ExitStack() as held:
        runtime = cold["lifecycle"][i.RUNTIME_RECORD_V2]["value"]
        for name, expected in cold["lifecycle"].items():
            path = manager.root / name
            try:
                with i.windows.open_lifecycle_metadata(path) as metadata:
                    raw = metadata.read(32769)
            except FileNotFoundError:
                if retiring:
                    continue
                error("COLD_SOURCE_LIFECYCLE_MISSING")
            if (len(raw) != expected["bytes"] or i.artifacts.digest_bytes(raw) != expected["sha256"]
                    or json.loads(raw) != expected["value"]):
                error("COLD_SOURCE_LIFECYCLE_CHANGED")
        # Producer-template IO belongs to physical admission, not the pure card
        # validator: completed history must remain inspectable after retirement.
        if not i.launch_matches(cold["lifecycle"][i.LAUNCH_INTENT]["value"], runtime, source, manager.root):
            error("COLD_SOURCE_LIFECYCLE_INVALID")
        for expected in (runtime["controller"], runtime["application"]):
            try:
                handle = held.enter_context(i.windows.ProcessHandle(expected["pid"]))
            except i.windows.ProcessNotRunning:
                continue
            actual = handle.identity()
            if actual == expected:
                if not handle.exited():
                    error("COLD_SOURCE_ORIGINAL_PROCESS_ALIVE")
            elif actual["creation_time"] < _cold_filetime(observed_boot):
                error("COLD_SOURCE_NATIVE_LIFETIME_UNPROVEN")
            # An unrelated native handle gives NO process-operation authority.
        terminal_history(manager, source)
        _cold_quick_check(manager, record, card, retiring=retiring,
                          observed_boot=observed_boot if retiring else None)
        if _COLD_LEASES.get() is not None:
            _cold_budget_check(manager, card)
        yield {"status": "COLD_SOURCE_PREBOOT_COMPLETE_PROVEN", "mutation_performed": False,
               "authority_issued": False, "old_business_request_replayed": False,
               "observed_boot": observed_boot}


def _cold_retire_and_bind(manager, card):
    from . import installation as i
    with authority(manager, card), manager.locked(timeout=10):
        record = manager.read()
        if not bridge(record, card):
            error("COLD_SOURCE_RESERVATION_CHANGED")
        with _cold_leases(manager, card):
            for binding in card["source_record"]["guard"]["generation"]["tasks"].values():
                _cold_budget_check(manager, card)
                actual = manager.scheduler.observe(binding["name"])
                if actual and actual.get("enabled") is False:
                    continue  # No effect; the next effect still requalifies all roles.
                with cold_source_proof(manager, record, card, retiring=True) as observed:
                    _cold_effect_check(manager, record, card, observed)
                    manager.scheduler.enable(binding["name"], binding["identity"], False)
            for name, expected in card["cold_source"]["lifecycle"].items():
                path = manager.root / name
                _cold_budget_check(manager, card)
                if not path.exists():
                    continue  # Known operation readback, not permission for another deletion.
                with cold_source_proof(manager, record, card, retiring=True) as observed:
                    i.launch_checkpoint("COLD_UPGRADE_BEFORE_RETIRE:" + name)
                    _cold_effect_check(manager, record, card, observed)
                    def matches(value):
                        # remove_matching_json already holds the SAME object
                        # against writes/replacement; open a read/delete-sharing
                        # observer for the exact raw-byte comparison.
                        with i.windows.open_lifecycle_metadata(path) as stream:
                            raw = stream.read(32769)
                        _cold_budget_check(manager, card)
                        return (value == expected["value"] and len(raw) == expected["bytes"]
                                and i.artifacts.digest_bytes(raw) == expected["sha256"])
                    if not i.windows.remove_matching_json(path, matches):
                        error("COLD_SOURCE_LIFECYCLE_CHANGED")
                    i.launch_checkpoint("COLD_UPGRADE_AFTER_RETIRE:" + name)
            with cold_source_proof(manager, record, card, retiring=True) as observed:
                assert_retired(manager, record, card)
                target, generation, tunnel = target_plan(manager, card)
                after = bound_image(record, card, target, generation, tunnel)
                i.launch_checkpoint("COLD_UPGRADE_BEFORE_BIND")
                _cold_effect_check(manager, record, card, observed)
                result = commit(manager, after, INTENTS[1])
                i.launch_checkpoint("COLD_UPGRADE_AFTER_BIND")
                return result


def retirement_image(source):
    """Revoke only the predecessor's policy; its original bytes stay in the card."""
    from . import restart_policy as p
    result = copy.deepcopy(source)
    if result.get("restart_policy") is not None:
        result["restart_policy"] = p.revoked(source, "LEGACY_CONTROL_TRANSITION")
    return result


def _reject_fixed_target_lab_card(card):
    if isinstance(card, dict) and card.get("schema") == "EMH_NORMAL_FIXED_TARGET_PRIVATE_PERSONAL_CARD_V1":
        error("PERSONAL_MANAGEMENT_LOCAL_ENTRY_REQUIRED")
    # The fixed-target LAB card is a distinct management/target contract.
    # Production upgrade entrances must not reinterpret it as an old carrier.
    if isinstance(card, dict) and card.get("schema") == "EMH_NORMAL_FIXED_TARGET_LAB_CARD_V1":
        from .normal_target_handoff import production_request
        production_request(card)
    if isinstance(card, dict) and card.get("schema") == "EMH_NORMAL_E821_OWNER_REQUEST_V1":
        from .normal_target_handoff import production_request
        production_request(card)


_prevalidated_source = ContextVar("emh_prevalidated_upgrade_source", default=None)


@contextmanager
def _validated_source_scope(source, control_root):
    token = _prevalidated_source.set((source, control_root))
    try:
        yield
    finally:
        _prevalidated_source.reset(token)


def validate_card(card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    if is_cold(card):
        if set(card) != CARD_FIELDS | {"cold_source"}:
            error("COLD_SOURCE_CARD_INVALID")
        original = {key: value for key, value in card.items() if key != "cold_source"}
        original["schema"] = CARD_VERSION
        validate_card(original)
        _validate_cold_source(card["source_record"], Path(card["control_root"]), card["cold_source"])
        return card
    if isinstance(card, dict) and is_normal(card):
        return validate_normal_card(card)
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    from . import restart_blocked_upgrade as restart_blocked
    if isinstance(card, dict) and restart_blocked.is_restart_blocked(card):
        return restart_blocked.validate_card(card)
    if isinstance(card, dict) and card.get("schema") in (correction.CARD_VERSION, correction.READ_READY_CARD_VERSION):
        return correction.validate_card(card)
    if isinstance(card, dict) and card.get("schema") == successor.CARD_VERSION:
        return successor.validate_card(card)
    if (not isinstance(card, dict) or set(card) != CARD_FIELDS
            or card["schema"] != CARD_VERSION or not i._identifier(card["nonce"])
            or not isinstance(card["authorization_ref"], str) or not card["authorization_ref"]
            or not isinstance(card["owner_sid"], str) or not card["owner_sid"]
            or not Path(card["control_root"]).is_absolute()
            or not i.artifacts.valid_digest(card["source_control_sha256"])
            or type(card["release_order"]) is not int):
        error("UPGRADE_CARD_INVALID")
    source = card["source_record"]
    prevalidated = _prevalidated_source.get()
    if not (prevalidated is not None and prevalidated[0] is source and prevalidated[1] == card["control_root"]):
        supported_source(source, card["control_root"])
    if (source["owner_sid"] != card["owner_sid"]
            or card["release_order"] <= source["release_floor"]):
        error("UPGRADE_SOURCE_OUTSIDE_SUPPORT")
    request = card["first_request"]
    if (not isinstance(request, dict) or set(request) != {"receipt_id", "request_fingerprint"}
            or not isinstance(request["receipt_id"], str) or not request["receipt_id"].startswith("EFR-")
            or not i.artifacts.valid_digest(request["request_fingerprint"])
            or source.get("rollout_completion") and (
                request["receipt_id"] == source["rollout_completion"]["receipt_id"]
                or request["request_fingerprint"] == source["rollout_completion"]["request_fingerprint"])):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    from . import selection_compaction
    previous = source
    while True:
        for old_rid, old_fp in selection_compaction.retired_request_pairs(previous):
            if request["receipt_id"] == old_rid or request["request_fingerprint"] == old_fp:
                error("UPGRADE_NEW_REQUEST_REQUIRED")
        if "upgrade" not in previous:
            break
        old = previous["upgrade"]["card"]
        if any(request[k] == old["first_request"][k] for k in request):
            error("UPGRADE_NEW_REQUEST_REQUIRED")
        if is_normal(old) and any(request[k] == b[k] for b in old["normal_source"]["history"]["candidates"] for k in request):
            error("UPGRADE_NEW_REQUEST_REQUIRED")
        previous = old["source_record"]
    c = card["carrier"]
    if (not isinstance(c, dict) or set(c) != {"source_root", "source_commit", "source_tree", "archive_path",
            "archive_sha256", "manifest_sha256", "descriptor_path", "descriptor_sha256"}
            or any(not i.artifacts.valid_digest(c[k]) for k in ("archive_sha256", "manifest_sha256", "descriptor_sha256"))
            or c["archive_sha256"] == source["current"]["artifact"]["archive_sha256"]):
        error("UPGRADE_CARRIER_CARD_INVALID")
    return card


def target_selection(card, task_identity):
    target = copy.deepcopy(card["source_record"]["current"])
    target.update(selection_id=digest({"operation": operation(card), "role": "TARGET"})[:32],
                  artifact={k: card["carrier"][k] for k in ("archive_sha256", "manifest_sha256")},
                  release_order=card["release_order"], task_identity=task_identity)
    root = str(Path(card["control_root"]) / "artifacts" / card["carrier"]["archive_sha256"])
    target["roots"].update(install_root=root, resource_root=root)
    return target


def bridge(record, card):
    """Only the exact old-reader stop shape for this entire frozen card."""
    pending = record.get("pending") or {}
    source = card["source_record"]
    if (pending.get("id") != operation(card) or pending.get("kind") != "stop"
            or pending.get("stage") != "intent" or pending.get("before") != source["current"]
            or pending.get("target") != source["current"]
            or set(pending) != {"id", "kind", "stage", "before", "target", "retirement"}
            or record["guard"]["mode"] != "WRITE_BLOCKED"
            or record["guard"]["revision"] - source["guard"]["revision"] not in (1, 2)):
        return False
    comparison = copy.deepcopy(record)
    comparison["pending"] = None
    comparison["guard"]["mode"] = source["guard"]["mode"]
    comparison["guard"]["revision"] = source["guard"]["revision"]
    if is_normal(card):
        runtime = card["normal_source"]["runtime"]
        retirement = {"process": runtime["process"], "incarnation": runtime["incarnation"]} if runtime["status"] == "RUNNING" else {}
        if pending["retirement"] != retirement:
            return False
        comparison["guard"]["local_write"] = copy.deepcopy(source["guard"]["local_write"])
    return comparison == retirement_image(source)


def own_pending(record):
    u = record.get("upgrade") or {}
    pending = record.get("pending") or {}
    return bool(u and u.get("stage") not in ("COMPLETE", "REVOKED")
                and pending.get("kind") == "upgrade" and pending.get("id") == u.get("operation_id"))


def source_retirement_boundary(record, card, residues):
    """An additional containment publication cannot be inherited as upgrade authority.

    The old controller publishes suppression exactly once, then removes all its
    runtime records before exit. A second revision with residue cannot distinguish
    that interrupted path from external containment following a controller crash.
    """
    if not bridge(record, card):
        error("UPGRADE_RESERVATION_CHANGED")
    if (record["guard"]["revision"] == card["source_record"]["guard"]["revision"] + 2
            and any(value is not None for value in residues.values())):
        error("UPGRADE_SOURCE_AUTHORITY_AMBIGUOUS")


@readiness_validation.upgrade_shape
def validate(record):
    from . import installation as i
    if not isinstance(record, dict):
        error("UPGRADE_RECORD_INVALID")
    u = record.get("upgrade")
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    from . import restart_blocked_upgrade as restart_blocked
    if not isinstance(u, dict) or set(u) != FIELDS or u["version"] not in (
            VERSION, NORMAL_VERSION, successor.VERSION, correction.VERSION,
            correction.READ_READY_VERSION, restart_blocked.VERSION):
        error("UPGRADE_RECORD_INVALID")
    card = validate_card(u["card"])
    if ((u["version"] == NORMAL_VERSION) != is_normal(card)
            or (u["version"] == successor.VERSION) != (card["schema"] == successor.CARD_VERSION)
            or (u["version"] == correction.VERSION) != (card["schema"] == correction.CARD_VERSION)
            or (u["version"] == correction.READ_READY_VERSION) != (card["schema"] == correction.READ_READY_CARD_VERSION)
            or (u["version"] == restart_blocked.VERSION) != restart_blocked.is_restart_blocked(card)):
        error("UPGRADE_RECORD_VERSION_INVALID")
    if (u["card_digest"] != control_digest(card) or u["operation_id"] != operation(card)
            or u["stage"] not in STAGES or record["owner_sid"] != card["owner_sid"]
            or record.get("rollout_completion") != card["source_record"].get("rollout_completion")
            or record.get("rollout_handoff") != card["source_record"].get("rollout_handoff")
            or record["current"] != u["target"] or record["guard"]["controller"] != u["target"]
            or record["guard"]["generation"] != u["generation"]
            or record["guard"]["production"] != card["source_record"]["guard"]["production"]):
        error("UPGRADE_BINDING_CHANGED")
    i.validate_selection(u["target"])
    if u["target"] != target_selection(card, u["generation"]["tasks"]["gateway"]["identity"]):
        error("UPGRADE_TARGET_BINDING_CHANGED")
    i.generations.validate_host_contract(u["generation"])
    if u["attempt"] is not None:
        a = u["attempt"]
        if (not isinstance(a, dict) or set(a) != {"incarnation", "number", "boot"}
                or not i._identifier(a["incarnation"]) or type(a["number"]) is not int
                or a["number"] < 1 or not isinstance(a["boot"], str) or not a["boot"]):
            error("UPGRADE_ATTEMPT_INVALID")
    if u["first_write"] is not None:
        p = u["first_write"]
        if (not isinstance(p, dict) or set(p) != {"rollout_operation_id", "expected_request_fingerprint",
                "bound_attempt_id", "receipt_id", "before_store_token"}
                or p["rollout_operation_id"] != u["operation_id"]
                or p["expected_request_fingerprint"] != card["first_request"]["request_fingerprint"]
                or (p["bound_attempt_id"] is None) != (p["receipt_id"] is None)
                or p["receipt_id"] not in (None, card["first_request"]["receipt_id"])):
            error("UPGRADE_FIRST_WRITE_INVALID")
        token = p["before_store_token"]
        if (not isinstance(token, dict) or set(token) != {"store_file_identity", "sha256", "bytes", "rows", "physical_class", "last_sequence", "last_record_digest"}
                or not i.artifacts.valid_digest(token["sha256"])
                or any(type(token[k]) is not int or token[k] < 0 for k in ("bytes", "rows", "last_sequence"))
                or not isinstance(token["store_file_identity"], list) or len(token["store_file_identity"]) != 2
                or token["physical_class"] not in ("PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT", "V2_OR_MIXED_VALID_CHAIN")
                or token["last_record_digest"] is not None and not i.artifacts.valid_digest(token["last_record_digest"])):
            error("UPGRADE_STORE_TOKEN_INVALID")
    if u["stage"] not in ("COMPLETE", "REVOKED") and not own_pending(record):
        error("UPGRADE_PENDING_INVALID")
    if own_pending(record):
        if record["pending"] != pending_for(u):
            error("UPGRADE_PENDING_INVALID")
    elif record.get("pending") and record["pending"].get("kind") == "upgrade":
        error("UPGRADE_PENDING_INVALID")
    if u["completion"] is not None:
        c = u["completion"]
        if (not isinstance(c, dict) or set(c) != {"version", "predecessor_digest", "card_digest", "success"}
                or c["version"] != u["version"] or c["predecessor_digest"] != control_digest(card["source_record"])
                or c["card_digest"] != u["card_digest"]):
            error("UPGRADE_COMPLETION_INVALID")
        i.finalization.validate(c["success"])
    elif u["stage"] == "COMPLETE":
        error("UPGRADE_COMPLETION_INVALID")
    return u


def pending_for(u):
    return {"id": u["operation_id"], "kind": "upgrade", "stage": u["stage"],
            "before": u["card"]["source_record"]["current"], "target": u["target"],
            "retirement": {"first_write": u["first_write"]}}


def revised(before, *, stage=None):
    after = copy.deepcopy(before)
    after["guard"]["revision"] += 1
    if stage:
        after["upgrade"]["stage"] = stage
        after["pending"] = None if stage in ("COMPLETE", "REVOKED") else pending_for(after["upgrade"])
    return after


def transition(name, before, after, *, normal_bind=False):
    """Closed exact reconstruction. Physical proof remains inside the writer."""
    from . import installation as i
    if name == INTENTS[0]:
        pending = after.get("pending") or {}
        supported_source(before)
        if (pending.get("kind") != "stop"
                or pending.get("before") != before["current"] or pending.get("target") != before["current"]
                or pending.get("stage") != "intent" or not i._identifier(pending.get("id"))):
            error("UPGRADE_RESERVATION_INVALID")
        expected = retirement_image(before)
        expected["pending"] = copy.deepcopy(pending)
        expected["guard"].update(mode="WRITE_BLOCKED", revision=before["guard"]["revision"] + 1)
    elif name == INTENTS[1]:
        from . import restart_blocked_upgrade as restart_blocked
        u = validate(after)
        if is_normal(u["card"]) and not normal_bind:
            error("NORMAL_UPGRADE_OWN_INTENT_REQUIRED")
        if restart_blocked.is_restart_blocked(u["card"]):
            error("RESTART_BLOCKED_OWN_INTENT_REQUIRED")
        if not bridge(before, u["card"]) or u["stage"] != "TARGET_BOUND" or any(
                u[k] is not None for k in ("attempt", "first_write", "completion")):
            error("UPGRADE_RESERVATION_CHANGED")
        expected = copy.deepcopy(before)
        # The historical policy authorizes only the retired selection. Its exact
        # original is retained in the card; a new policy uses the existing enrol.
        expected.pop("restart_policy", None)
        expected.update(upgrade=copy.deepcopy(u), current=copy.deepcopy(u["target"]), pending=pending_for(u))
        expected["guard"].update(controller=copy.deepcopy(u["target"]), generation=copy.deepcopy(u["generation"]),
                                 revision=before["guard"]["revision"] + 1)
    else:
        u = validate(before)
        if not own_pending(before) and not (name == INTENTS[9] and u["stage"] == "COMPLETE"):
            error("UPGRADE_OPERATION_NOT_ACTIVE")
        expected = revised(before)
        if name == INTENTS[2] and u["stage"] == "TARGET_BOUND":
            expected = revised(before, stage="TASKS_READY")
        elif name == INTENTS[3] and u["stage"] in ("TASKS_READY", "INTERRUPTED"):
            attempt = after["upgrade"]["attempt"]
            if (not attempt or attempt["number"] != (u["attempt"]["number"] + 1 if u["attempt"] else 1)
                    or u["attempt"] and attempt["incarnation"] == u["attempt"]["incarnation"]):
                error("UPGRADE_ATTEMPT_INVALID")
            expected = revised(before, stage="SPAWN_RESERVED")
            expected["upgrade"]["attempt"] = copy.deepcopy(attempt)
        elif name == INTENTS[4] and u["stage"] == "SPAWN_RESERVED":
            expected = revised(before, stage="READ_READY")
        elif name == INTENTS[5] and u["stage"] == "READ_READY" and u["first_write"] is None:
            expected = revised(before, stage="ADMISSION_OPEN")
            expected["upgrade"]["first_write"] = copy.deepcopy(after["upgrade"]["first_write"])
            expected["guard"]["mode"] = "V2_WRITABLE"
        elif name == INTENTS[6] and u["stage"] == "ADMISSION_OPEN" and u["first_write"]["bound_attempt_id"] is None:
            expected = revised(before, stage="ATTEMPT_BOUND")
            expected["upgrade"]["first_write"].update(bound_attempt_id=after["upgrade"]["first_write"]["bound_attempt_id"],
                                                      receipt_id=after["upgrade"]["first_write"]["receipt_id"])
        elif name == INTENTS[7] and u["stage"] == "ATTEMPT_BOUND":
            expected["guard"]["mode"] = "WRITE_BLOCKED"
        elif name == INTENTS[8] and u["stage"] == "ATTEMPT_BOUND" and before["guard"]["mode"] == "WRITE_BLOCKED":
            expected = revised(before, stage="COMPLETE")
            expected["upgrade"]["completion"] = copy.deepcopy(after["upgrade"]["completion"])
            expected["guard"]["mode"] = "V2_WRITABLE"
            expected["release_floor"] = u["target"]["release_order"]
        elif name == INTENTS[9] and u["stage"] in ("SPAWN_RESERVED", "READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND", "COMPLETE"):
            if u["stage"] == "COMPLETE" and (before.get("restart_policy") is not None
                    or before["pending"] is not None or before["guard"]["mode"] != "V2_WRITABLE"):
                error("UPGRADE_RESUME_SUPERSEDED")
            expected = revised(before, stage="INTERRUPTED")
            expected["guard"]["mode"] = "WRITE_BLOCKED"
            if not u["first_write"] or not u["first_write"]["bound_attempt_id"]:
                expected["upgrade"]["first_write"] = None
        elif name == INTENTS[10] and u["stage"] not in ("COMPLETE", "REVOKED"):
            expected = revised(before, stage="REVOKED")
            expected["guard"]["mode"] = "WRITE_BLOCKED"
            expected["pending"] = stop_pending(before)
        elif name == INTENTS[11] and u["stage"] == "READ_READY" and u["first_write"] and u["first_write"]["bound_attempt_id"] and u["completion"] is None:
            expected = revised(before, stage="ATTEMPT_BOUND")
            expected["guard"]["mode"] = "WRITE_BLOCKED"
        elif name == INTENTS[12] and u["stage"] == "READ_READY" and u["completion"] is not None:
            expected = revised(before, stage="COMPLETE")
            expected["guard"]["mode"] = "V2_WRITABLE"
        elif name == INTENTS[13] and u["stage"] == "ATTEMPT_BOUND" and u["completion"] is None and before["guard"]["mode"] == "WRITE_BLOCKED":
            expected = revised(before, stage="ADMISSION_OPEN")
            expected["upgrade"]["first_write"].update(bound_attempt_id=None, receipt_id=None)
            expected["guard"]["mode"] = "V2_WRITABLE"
        else:
            error("UPGRADE_EDGE_INVALID")
        if expected["pending"] is not None and expected["pending"]["kind"] == "upgrade":
            expected["pending"] = pending_for(expected["upgrade"])
    if after != expected:
        error("UPGRADE_TRANSITION_INVALID")
    if "upgrade" in after:
        validate(after)


@contextmanager
def authority(manager, card):
    from . import installation as i
    token = _AUTHORITY.set((manager.root.resolve(), validate_card(card), i._execution_identity()))
    try:
        yield
    finally:
        _AUTHORITY.reset(token)


def commit(manager, after, name):
    from . import installation as i
    manager.save(after, intent=getattr(i.WriteIntent, name),
                 expected_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD))
    return manager.read()


def source_history(manager, card, *, physical_context=None):
    from . import restart_policy as p
    if is_normal(card):
        validate_normal_card(card)
        console_context = (
            _normal_console_lifecycle_context(card["source_record"], allow_startup_failure=True)
            if card.get("schema") == NORMAL_CARD_VERSION else None)
        return (normal_history(manager, card["source_record"], card["normal_source"]["history"],
                               console_lifecycle_context=console_context)
                if physical_context is None else
                normal_history(manager, card["source_record"], card["normal_source"]["history"],
                               physical_context=physical_context,
                               console_lifecycle_context=console_context))
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    from . import restart_blocked_upgrade as restart_blocked
    if restart_blocked.is_restart_blocked(card):
        restart_blocked.validate_card(card)
        return (p.terminal_history(manager, card["source_record"]) if physical_context is None else
                p.terminal_history(manager, card["source_record"], physical_context=physical_context))
    if card["schema"] in (correction.CARD_VERSION, correction.READ_READY_CARD_VERSION):
        correction.validate_card(card)
        return (source_history(manager, card["source_record"]["upgrade"]["card"]) if physical_context is None else
                source_history(manager, card["source_record"]["upgrade"]["card"], physical_context=physical_context))
    if card["schema"] == successor.CARD_VERSION:
        successor.validate_card(card)
        return (source_history(manager, card["source_record"]["upgrade"]["card"]) if physical_context is None else
                source_history(manager, card["source_record"]["upgrade"]["card"], physical_context=physical_context))
    return (p.terminal_history(manager, card["source_record"]) if physical_context is None else
            p.terminal_history(manager, card["source_record"], physical_context=physical_context))


@store_observation_scope()
def terminal_history(manager, record, *, physical_context=None):
    from . import installation as i, restart_policy as p
    with readiness_validation.relocation_validation_scope():
        if physical_context is None and (record.get("root_relocation") or {}).get("state") == "ACTIVE":
            from .root_relocation import completed_history, check_control_location, validate_active_binding
            check_control_location(record, manager.root)
            if "upgrade" not in record:
                return completed_history(manager, record)
            validate_active_binding(record, materialize=False)
        original_root = str(manager.root.resolve())
        if physical_context is not None:
            from .root_relocation import checked_history_context
            original_root = checked_history_context(physical_context, manager, record).original_root(manager, record)
        if "upgrade" not in record and isinstance(record.get("retired_history_anchor"), dict):
            from . import selection_compaction
            anchor = selection_compaction.validate_anchor(record["retired_history_anchor"], record)
            return anchor["latest_completion"]
        u = validate(record)
        if u["stage"] != "COMPLETE":
            error("UPGRADE_TERMINAL_NOT_COMPLETE")
        if physical_context is None:
            source_history(manager, u["card"])
        else:
            source_history(manager, u["card"], physical_context=physical_context)
        c = u["completion"]["success"]
        if (c["operation_id"] != u["operation_id"]
                or c["selection_digest"] != digest(record["current"])
                or c["controller_digest"] != digest(record["guard"]["controller"])
                or c["generation_digest"] != digest(record["guard"]["generation"])
                or c["production_digest"] != digest(record["guard"]["production"])
                or c["installation_root"] != original_root
                or c["committed_revision"] > record["guard"]["revision"]
                or c["receipt_id"] != u["card"]["first_request"]["receipt_id"]
                or c["request_fingerprint"] != u["card"]["first_request"]["request_fingerprint"]):
            error("UPGRADE_TERMINAL_BINDING_CHANGED")
        # Shared physical committed-receipt proof; no synthetic rollout record.
        actual = (i.finalization.historical_committed_receipt(manager, record, u["first_write"]) if physical_context is None else
                  i.finalization.historical_committed_receipt(manager, record, u["first_write"], physical_context=physical_context))
        if any(c[k] != actual[k] for k in ("candidate_id", "project_id", "canonical_refs")):
            error("UPGRADE_TERMINAL_CANONICAL_CHANGED")
        return u["completion"]


def task_xml(manager, target, tunnel):
    if tunnel is None:
        return {"gateway": manager._xml(target)}
    return {"gateway": manager._xml(target), "console": manager._console_xml(target),
            "tunnel": manager._tunnel_xml(target, tunnel)}


def target_plan(manager, card):
    from . import installation as i
    source = card["source_record"]
    carrier = card["carrier"]
    root = manager.root / "artifacts" / carrier["archive_sha256"]
    target = target_selection(card, source["current"]["task_identity"])
    if target["artifact"] == source["current"]["artifact"]:
        error("UPGRADE_DISTINCT_TARGET_REQUIRED")
    manifest = i.artifacts.verify_directory(root, manifest_sha256=carrier["manifest_sha256"],
                                            require_application_identity=True)
    if is_normal(card):
        old = i.artifacts.verify_directory(i._roots(source["current"]).install_root,
            manifest_sha256=source["current"]["artifact"]["manifest_sha256"], require_application_identity=True)
        if manifest["production_generation_contract"]["state_compatibility"] != old["production_generation_contract"]["state_compatibility"]:
            error("UPGRADE_STATE_COMPATIBILITY_UNPROVEN")
        n = card["normal_source"]
        tunnel = copy.deepcopy(n["tunnel"])
        if card["schema"] == NORMAL_LOCAL_CARD_VERSION:
            xml = task_xml(manager, target, None)
            tasks = {"gateway": {"name": n["roles"]["gateway"]["name"],
                "identity": manager.scheduler.plan(xml["gateway"])["identity"]}}
            target["task_identity"] = tasks["gateway"]["identity"]
            generation = manager._generation_contract(target,
                controller_artifact=target["artifact"], tasks=tasks, tunnel=None,
                legacy_tasks=n["legacy_tasks"], deployment_profile="LOCAL_CORE",
                inactive_tasks={r: copy.deepcopy(n["roles"][r]) for r in ("console", "tunnel")})
            return target, generation, None
        tunnel["expected_generation"] = manifest["production_generation_contract"]["generation_id"]
        xml = task_xml(manager, target, tunnel)
        tasks = {role: {"name": binding["name"], "identity": manager.scheduler.plan(xml[role])["identity"]}
                 for role, binding in n["roles"].items()}
        target["task_identity"] = tasks["gateway"]["identity"]
        generation = manager._generation_contract(target, controller_artifact=target["artifact"],
            tasks=tasks, tunnel=tunnel, legacy_tasks=n["legacy_tasks"])
        return target, generation, tunnel
    old_g = source["guard"]["generation"]
    new_contract = manifest["production_generation_contract"]
    if new_contract["state_compatibility"] != old_g["artifact_contract"]["state_compatibility"]:
        # minimum readable generation is artifact-bound and may advance; this
        # smallest domain presently requires the same explicit format contract.
        error("UPGRADE_STATE_COMPATIBILITY_UNPROVEN")
    if i.generations.deployment_profile(old_g) == "LOCAL_CORE":
        xml = task_xml(manager, target, None)
        tasks = {"gateway": {"name": old_g["tasks"]["gateway"]["name"],
            "identity": manager.scheduler.plan(xml["gateway"])["identity"]}}
        target["task_identity"] = tasks["gateway"]["identity"]
        generation = manager._generation_contract(target,
            controller_artifact=target["artifact"], tasks=tasks, tunnel=None,
            legacy_tasks=old_g["legacy_tasks"], deployment_profile="LOCAL_CORE",
            inactive_tasks=copy.deepcopy(old_g["inactive_tasks"]))
        return target, generation, None
    task = manager.scheduler.observe(old_g["tasks"]["tunnel"]["name"])
    if not task or len(task["actions"]) != 1:
        error("UPGRADE_TUNNEL_TASK_INVALID")
    args = task["actions"][0]["arguments"]
    def flag(name):
        if args.count(name) != 1 or args.index(name) + 1 >= len(args):
            error("UPGRADE_TUNNEL_TASK_INVALID")
        return args[args.index(name) + 1]
    tunnel = {key: flag("--" + key.replace("_", "-")) for key in
              ("profile", "runtime_key_file", "actor_credential_target", "run_dir")}
    tunnel.update(external_dependency_root=old_g["tunnel_dependency_root"],
                  external_dependencies=copy.deepcopy(old_g["tunnel_dependencies"]),
                  bundled_cloudflared=copy.deepcopy(old_g["bundled_cloudflared"]),
                  expected_generation=new_contract["generation_id"])
    xml = task_xml(manager, target, tunnel)
    tasks = {role: {"name": old_g["tasks"][role]["name"],
                    "identity": manager.scheduler.plan(value)["identity"]} for role, value in xml.items()}
    target["task_identity"] = tasks["gateway"]["identity"]
    generation = manager._generation_contract(target, controller_artifact=target["artifact"],
                                              tasks=tasks, tunnel=tunnel, legacy_tasks=old_g["legacy_tasks"])
    return target, generation, tunnel


def preflight(manager, card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i, restart_policy as p
    validate_card(card)
    record = manager.read()
    if (i.windows.path_key(card["control_root"]) != i.windows.path_key(manager.root)
            or card["owner_sid"] != i.windows.current_sid()):
        error("UPGRADE_INSTALLATION_BINDING_CHANGED")
    if record != card["source_record"] or i.artifacts.digest_file(manager.root / i.RECORD) != card["source_control_sha256"]:
        error("UPGRADE_SOURCE_CHANGED")
    if is_normal(card):
        planned = normal_source_plan(manager, card["normal_source"]["tunnel"],
                                     deployment_profile=card.get("deployment_profile"))
        if planned != card["normal_source"]:
            error("NORMAL_UPGRADE_SOURCE_PROOF_CHANGED")
        observed = planned["runtime"]
    elif is_cold(card):
        with cold_source_proof(manager, record, card) as observed:
            return _preflight_target(manager, card, record, observed)
    else:
        p.task_bindings(manager, record)
        source_history(manager, card)
        if manager.observe_v2(record)["status"] != "RUNNING" or manager.production_generation_status(record)["status"] != "CONVERGED":
            error("UPGRADE_SOURCE_NOT_CONVERGED")
        observed = manager.observe_v2(record)
    return _preflight_target(manager, card, record, observed)


def _preflight_target(manager, card, record, observed):
    from . import installation as i
    from .candidate_store import CandidateStore
    store = CandidateStore(record["guard"]["production"]["path"], read_only=True)
    request = card["first_request"]
    if store.by_receipt_id(request["receipt_id"]) or any(
            (c.get("review_packet") or {}).get("source_content_hash") == request["request_fingerprint"] for c in store.all()):
        error("UPGRADE_NEW_REQUEST_REQUIRED")
    target, generation, tunnel = target_plan(manager, card)
    reserved = reservation_image(record, card, observed)
    bound = bound_image(reserved, card, target, generation, tunnel)
    # Reject before stopping any owner. The bridge keeps the source version's
    # existing size domain; the target reserves 64 KiB for completion/restart.
    encoded = lambda v: len(json.dumps(v, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode("utf-8")) + 1
    if (encoded(reserved) > i.control_record_limit(record)
            or encoded(bound) + 64 * 1024 > i.control_record_limit(bound)):
        error("UPGRADE_CONTROL_CAPACITY_INSUFFICIENT")
    manager._verify_stores(target)
    if manager.read() != record:
        error("UPGRADE_SOURCE_CHANGED")
    result = {"status": "UPGRADE_PREFLIGHT_PASS", "operation_id": operation(card),
            "card_digest": control_digest(card), "source_control_sha256": card["source_control_sha256"],
            "target": target, "generation": generation, "tunnel": tunnel,
            "mutation_performed": False, "authority_issued": False,
            "execution_entry": "upgrade-apply", "rollback": "NOT_AUTHORIZED_OR_PROVEN"}
    if is_cold(card):
        result["source_state"] = observed["status"]
    return result


def assert_retired(manager, record, card):
    from . import installation as i
    if is_cold(card):
        _cold_require_leases(manager, card)
    else:
        manager._assert_no_runtime_owner()
    source = card["source_record"]
    if is_normal(card):
        for name, identity in card["normal_source"]["legacy_tasks"].items():
            actual = manager.scheduler.observe(name)
            if (identity is None and actual is not None or identity is not None and (
                    not actual or actual["identity"] != identity or actual["enabled"]
                    or actual["instances"] or actual["state"] in (2, 4))):
                error("UPGRADE_SOURCE_TASK_NOT_RETIRED")
    roles = card["normal_source"]["roles"] if is_normal(card) else source["guard"]["generation"]["tasks"]
    for role, expected in roles.items():
        actual = manager.scheduler.observe(expected["name"])
        if expected["identity"] is None:
            if actual is not None:
                error("UPGRADE_SOURCE_TASK_NOT_RETIRED")
            continue
        if (not actual or actual["identity"] != expected["identity"] or actual["enabled"]
                or actual["instances"] or actual["state"] in (2, 4)):
            error("UPGRADE_SOURCE_TASK_NOT_RETIRED")
    if any(i.read_record(manager.root / name) is not None for name in
           (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2)):
        error("UPGRADE_SOURCE_RUNTIME_RESIDUE")
    def cohort_retired():
        tasks = {name: manager.scheduler.observe(name) for name in
                 ("EMH-Console-Watchdog", "EMH-Console-Autostart", source["current"]["task_name"])}
        snapshot = i.windows.rollout_writer_snapshot(tasks=tasks,
            source_root=source["current"]["roots"]["install_root"], before=source["current"],
            legacy=None, carrier=None, bound_members=())
        return not any(m.blocking for m in i.writers.cohort(snapshot))
    if not i._wait(cohort_retired, 10):
        error("UPGRADE_WRITER_COHORT_NOT_RETIRED")


def assert_target_tasks(manager, record, *, stopped=False):
    u = record["upgrade"]
    xml = task_xml(manager, u["target"], u["tunnel"])
    for role, expected in u["generation"]["tasks"].items():
        task = manager.scheduler.observe(expected["name"])
        if (manager.scheduler.plan(xml[role])["identity"] != expected["identity"]
                or not task or task["identity"] != expected["identity"]
                or stopped and (task["enabled"] or task["instances"] or task["state"] in (2, 4))):
            error("UPGRADE_TARGET_TASK_CHANGED")


def require_runtime(manager, record, *, converged=False, launch_readiness=False):
    from . import installation as i
    u = record["upgrade"]
    runtime = i.read_record(manager.root / i.RUNTIME_RECORD_V2)
    intent = i.read_record(manager.root / i.LAUNCH_INTENT)
    if (not u["attempt"] or not runtime or not intent
            or runtime["incarnation"] != u["attempt"]["incarnation"]
            or intent["operation_id"] != u["operation_id"]
            or not i.launch_matches(intent, runtime, record, manager.root)
            or manager.observe_v2(record, launch_readiness=launch_readiness)["status"] != "RUNNING"
            or converged and manager.production_generation_status(record)["status"] != "CONVERGED"):
        error("UPGRADE_RUNTIME_NOT_READY")
    return runtime


def completion_proof(manager, record, raw_digest):
    from . import installation as i
    i.finalization.require_lease(manager)
    i.finalization.require_store(record)
    require_runtime(manager, record, converged=True)
    u = validate(record)
    if not own_pending(record) or u["stage"] != "ATTEMPT_BOUND" or record["guard"]["mode"] != "WRITE_BLOCKED":
        error("UPGRADE_COMPLETION_NOT_READY")
    if manager._first_write_effect(record) != "ATTEMPT_BOUND_PRODUCT_EFFECT":
        error("UPGRADE_CANONICAL_EFFECT_NOT_PROVEN")
    source_history(manager, u["card"])
    success = {"version": i.finalization.VERSION, **i.finalization.binding(manager, record),
        **i.finalization.committed_receipt(manager, record, u["first_write"]),
        "operation_id": u["operation_id"], "attempt_id": u["first_write"]["bound_attempt_id"],
        "receipt_id": u["first_write"]["receipt_id"],
        "request_fingerprint": u["first_write"]["expected_request_fingerprint"],
        "source_control_sha256": raw_digest, "source_revision": record["guard"]["revision"],
        "committed_revision": record["guard"]["revision"] + 1}
    i.finalization.validate(success)
    return {"version": u["version"], "predecessor_digest": control_digest(u["card"]["source_record"]),
            "card_digest": u["card_digest"], "success": success}


def writer_proof(manager, before, after, name):
    from . import installation as i
    if name in INTENTS[:2] + NORMAL_INTENTS:
        auth = _AUTHORITY.get()
        if not auth or auth[0] != manager.root.resolve() or auth[2] != i._execution_identity():
            error("UPGRADE_PRIVATE_AUTHORITY_REQUIRED")
        card = auth[1]
        if name in INTENTS[:2] and is_normal(card):
            error("NORMAL_UPGRADE_OWN_INTENT_REQUIRED")
        if is_cold(card):
            _cold_require_leases(manager, card)
        qualify(manager, card, child=True)
        if name in (INTENTS[0], NORMAL_INTENTS[0]):
            if is_normal(card):
                manager._require_setup_locks(before)
            preflight(manager, card)
            if after["pending"]["id"] != operation(card):
                error("UPGRADE_RESERVATION_CHANGED")
            observed = normal_observation(manager, before) if is_normal(card) else manager.observe_v2(before)
            if after != reservation_image(before, card, observed):
                error("UPGRADE_RETIREMENT_BINDING_CHANGED")
            if is_cold(card):
                _cold_budget_check(manager, card)
            return
        if is_cold(card):
            with cold_source_proof(manager, before, card, retiring=True) as observed:
                assert_retired(manager, before, card)
                source_history(manager, card)
                target, generation, tunnel = target_plan(manager, card)
                u = after["upgrade"]
                if (u["card"] != card or u["target"] != target
                        or u["generation"] != generation or u["tunnel"] != tunnel):
                    error("UPGRADE_TARGET_CHANGED")
                _cold_effect_check(manager, before, card, observed)
            return
        else:
            assert_retired(manager, before, card)
        source_history(manager, card)
        target, generation, tunnel = target_plan(manager, card)
        u = after["upgrade"]
        if (u["card"] != card or u["target"] != target or u["generation"] != generation or u["tunnel"] != tunnel):
            error("UPGRADE_TARGET_CHANGED")
        return
    manager._carrier(before["guard"]["controller"])
    u = validate(before)
    if name == INTENTS[2]:
        assert_target_tasks(manager, before, stopped=True)
    elif name in (INTENTS[3], INTENTS[9]):
        from .same_selection_recovery import controller_identity, require_dead_child
        if name == INTENTS[3]:
            controller_identity(manager, before)
            if after["upgrade"]["attempt"]["boot"] != i.windows.boot_identity():
                error("UPGRADE_BOOT_CHANGED")
        require_dead_child(manager, before)
        if name == INTENTS[9] and u["stage"] == "COMPLETE":
            auth = _AUTHORITY.get()
            if (not auth or auth[0] != manager.root.resolve() or auth[1] != u["card"]
                    or auth[2] != i._execution_identity()):
                error("UPGRADE_PRIVATE_AUTHORITY_REQUIRED")
    elif name == INTENTS[4]:
        require_runtime(manager, before)
    elif name == INTENTS[5]:
        require_runtime(manager, before, converged=True)
        p = after["upgrade"]["first_write"]
        if p["bound_attempt_id"] is not None or p["before_store_token"] != i.first_write_token(before["guard"]["production"]["path"]):
            error("UPGRADE_STORE_BASELINE_CHANGED")
    elif name == INTENTS[6]:
        i.finalization.require_lease(manager)
        p = after["upgrade"]["first_write"]
        if not p["bound_attempt_id"] or p["before_store_token"] != i.first_write_token(before["guard"]["production"]["path"]):
            error("UPGRADE_ATTEMPT_BINDING_INVALID")
    elif name == INTENTS[8]:
        proof = completion_proof(manager, before, i.artifacts.digest_file(manager.root / i.RECORD))
        if after["upgrade"]["completion"] != proof:
            error("UPGRADE_COMPLETION_PROOF_CHANGED")
    elif name in (INTENTS[11], INTENTS[12], INTENTS[13]):
        require_runtime(manager, before, converged=True)
        if name == INTENTS[12]:
            terminal_history(manager, after)
        if name == INTENTS[13]:
            i.finalization.require_lease(manager)
            if manager._first_write_effect(before) != "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT":
                error("UPGRADE_FIRST_WRITE_EFFECT_UNCERTAIN")


def reserve(manager, card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    with authority(manager, card), manager.locked(timeout=10):
        record = manager.read()
        if is_cold(card):
            with _cold_leases(manager, card):
                preflight(manager, card)
                with cold_source_proof(manager, record, card):
                    i.launch_checkpoint("COLD_UPGRADE_BEFORE_RESERVE")
                    result = commit(manager, reservation_image(record, card,
                        {"status": "COLD_SOURCE_PREBOOT_COMPLETE_PROVEN"}), INTENTS[0])
                    i.launch_checkpoint("COLD_UPGRADE_AFTER_RESERVE")
                    return result
        if is_normal(card):
            validate_normal_card(card)
            with manager._setup_write_exclusive(record), ExitStack() as pins:
                if "legacy_runtime" in card["normal_source"]["runtime"]:
                    pins.enter_context(i.windows.dependency_file_guard(manager.root / i.RUNTIME_RECORD))
                preflight(manager, card)
                return commit(manager, reservation_image(record, card, normal_observation(manager, record)), NORMAL_INTENTS[0])
        preflight(manager, card)
        observed = manager.observe_v2(record)
        after = copy.deepcopy(record)
        after["pending"] = {"id": operation(card), "kind": "stop", "stage": "intent",
            "before": record["current"], "target": record["current"],
            "retirement": {"process": observed["process"], "incarnation": observed["incarnation"]}}
        after["guard"].update(mode="WRITE_BLOCKED", revision=record["guard"]["revision"] + 1)
        return commit(manager, after, INTENTS[0])


def retire_and_bind(manager, card):
    _reject_fixed_target_lab_card(card)
    if is_cold(card):
        return _cold_retire_and_bind(manager, card)
    from . import installation as i
    with manager.locked(timeout=10):
        record = manager.read()
        if not bridge(record, card):
            error("UPGRADE_RESERVATION_CHANGED")
        stopped_setup = is_normal(card) and card["normal_source"]["runtime"]["status"] == "INSTALLED_STOPPED"
        if is_normal(card):
            if stopped_setup:
                _reserved_stopped_residues(manager, record, card)
            for expected in card["normal_source"]["roles"].values():
                actual = manager.scheduler.observe(expected["name"])
                if expected["identity"] is None:
                    if actual is not None:
                        error("NORMAL_UPGRADE_SOURCE_TASK_CHANGED")
                elif not actual or actual["identity"] != expected["identity"]:
                    error("NORMAL_UPGRADE_SOURCE_TASK_CHANGED")
                else:
                    manager.scheduler.enable(expected["name"], expected["identity"], False)
        else:
            manager.suppress_task(record["guard"]["controller"]["task_name"])
    # The source controller observes a normal stop, performs its original
    # graceful child retirement, and releases its native runtime owner.
    def stopped():
        task = manager.scheduler.observe(card["source_record"]["guard"]["controller"]["task_name"])
        if not (task and task["identity"] == card["source_record"]["current"]["task_identity"]
                and not task["instances"] and task["state"] not in (2, 4)):
            return False
        if is_normal(card):
            for binding in card["normal_source"]["roles"].values():
                actual = manager.scheduler.observe(binding["name"])
                if binding["identity"] is None:
                    if actual is not None:
                        return False
                elif (not actual or actual["identity"] != binding["identity"] or actual["enabled"]
                      or actual["instances"] or actual["state"] in (2, 4)):
                    return False
        return True
    source_exit_timeout = i.bounded_timeout(
        "EMH_UPGRADE_SOURCE_EXIT_TIMEOUT_SECONDS", 60.0, minimum=30.0, maximum=180.0
    )
    if not i._wait(stopped, source_exit_timeout):
        error("UPGRADE_SOURCE_EXIT_TIMEOUT")
    with authority(manager, card), manager.locked(timeout=10):
        record = manager.read()
        if not bridge(record, card):
            error("UPGRADE_RESERVATION_CHANGED")
        manager._quiesce_successor_carriers(record)
        manager._assert_no_runtime_owner()
        from .same_selection_recovery import require_dead_child
        residues = (_reserved_stopped_residues(manager, record, card) if stopped_setup
                    else require_dead_child(manager, record))
        source_retirement_boundary(record, card, residues)
        for name, value in residues.items():
            if value is None:
                continue
            path = manager.root / name
            expected = card["normal_source"]["runtime"].get("legacy_runtime") if stopped_setup else None
            def matches(actual):
                if actual != value:
                    return False
                if expected is None:
                    return True
                # remove_matching_json holds this object against all writes and replacement.
                marker, physical, _ = _legacy_marker_snapshot(path)
                return (marker == value and all(expected[k] == v for k, v in physical.items())
                        and all(i.read_lifecycle_record(manager.root / n) is None
                                for n in (i.LAUNCH_INTENT, i.RUNTIME_RECORD_V2)))
            if not i.windows.remove_matching_json(path, matches):
                error("UPGRADE_SOURCE_RESIDUE_CHANGED")
        assert_retired(manager, record, card)
        with manager.store_exclusive(record):
            journal = WriterLock(str(i._roots(record["current"]).data_root / "canonical-main"))
            try:
                journal.acquire()
            except WriterAlreadyActiveError:
                error("UPGRADE_JOURNAL_WRITER_ACTIVE")
            try:
                target, generation, tunnel = target_plan(manager, card)
                after = bound_image(record, card, target, generation, tunnel)
                return commit(manager, after, NORMAL_INTENTS[1] if is_normal(card) else INTENTS[1])
            finally:
                journal.release()


def bound_image(record, card, target, generation, tunnel):
    u = {"version": NORMAL_VERSION if is_normal(card) else VERSION, "card": copy.deepcopy(card), "card_digest": control_digest(card),
        "operation_id": operation(card), "stage": "TARGET_BOUND", "target": copy.deepcopy(target),
        "generation": copy.deepcopy(generation), "tunnel": copy.deepcopy(tunnel), "attempt": None,
        "first_write": None, "completion": None}
    after = copy.deepcopy(record)
    after.pop("restart_policy", None)
    after.update(upgrade=u, current=copy.deepcopy(target), pending=pending_for(u))
    after["guard"].update(controller=copy.deepcopy(target), generation=copy.deepcopy(generation),
                         revision=record["guard"]["revision"] + 1)
    return after


def migrate_tasks(manager, card):
    with manager.locked(timeout=10):
        record = manager.read()
        u = validate(record)
        if u["card"] != card or u["stage"] != "TARGET_BOUND":
            error("UPGRADE_OPERATION_NOT_ACTIVE")
        manager._assert_no_runtime_owner()
        xml = task_xml(manager, u["target"], u["tunnel"])
        for role, target in u["generation"]["tasks"].items():
            old = card["normal_source"]["roles"][role] if is_normal(card) else card["source_record"]["guard"]["generation"]["tasks"][role]
            observed = manager.scheduler.observe(target["name"])
            if is_normal(card) and old["identity"] is None and observed is None:
                if manager.scheduler.plan(xml[role])["identity"] != target["identity"]:
                    error("UPGRADE_TASK_EFFECT_UNKNOWN")
                manager.scheduler.register(target["name"], xml[role], expected_identity=None)
                continue
            if (not observed or observed["identity"] not in (old["identity"], target["identity"])
                    or observed["enabled"] or observed["instances"] or observed["state"] in (2, 4)
                    or manager.scheduler.plan(xml[role])["identity"] != target["identity"]):
                error("UPGRADE_TASK_EFFECT_UNKNOWN")
            if observed["identity"] != target["identity"]:
                manager.scheduler.register(target["name"], xml[role], expected_identity=old["identity"])
        return commit(manager, revised(record, stage="TASKS_READY"), INTENTS[2])


def request_gate(record):
    u = validate(record)
    if u["first_write"] and u["first_write"]["bound_attempt_id"]:
        error("FIRST_WRITE_ATTEMPT_ALREADY_BOUND")
    if u["stage"] != "ADMISSION_OPEN":
        error("PRODUCTION_WRITE_BLOCKED")


def bind_request(manager, path, attempt, fingerprint, receipt_id):
    from . import installation as i
    i.finalization.require_lease(manager)
    with manager.locked(timeout=10):
        record = manager.read()
        request_gate(record)
        u = record["upgrade"]
        expected = u["card"]["first_request"]
        if (expected != {"receipt_id": receipt_id, "request_fingerprint": fingerprint}
                or record["guard"]["mode"] != "V2_WRITABLE"
                or not isinstance(attempt.get("audit_id"), str) or not attempt["audit_id"]):
            error("UPGRADE_FIRST_REQUEST_CHANGED")
        with manager.store_exclusive(record, first_write=True):
            after = revised(record, stage="ATTEMPT_BOUND")
            after["upgrade"]["first_write"].update(bound_attempt_id=attempt["audit_id"], receipt_id=receipt_id)
            after["pending"] = pending_for(after["upgrade"])
            commit(manager, after, INTENTS[6])
        return {"audit_attempt_id": attempt["audit_id"], "rollout_operation_id": u["operation_id"],
                "request_fingerprint": fingerprint, "receipt_identity": receipt_id, "execution": i._execution_identity()}


def close_request(manager, record):
    if record["upgrade"]["stage"] != "ATTEMPT_BOUND":
        return {"status": "STALE_REQUEST_SCOPE", "mutation_performed": False}
    after = revised(record)
    after["guard"]["mode"] = "WRITE_BLOCKED"
    return commit(manager, after, INTENTS[7])


def stop_pending(record):
    return {"id": record["upgrade"]["operation_id"], "kind": "stop", "stage": "intent",
            "before": record["current"], "target": record["current"], "retirement": {}}


def revoke_proposal(record):
    after = revised(record, stage="REVOKED")
    after["guard"]["mode"] = "WRITE_BLOCKED"
    after["pending"] = stop_pending(record)
    return after


def retire_owned_child(manager, application, identity, runtime, intent, child):
    from . import installation as i
    fresh = manager.read()
    pending = fresh["pending"]
    if not pending or pending["kind"] not in ("stop", "uninstall") or fresh["guard"]["mode"] != "WRITE_BLOCKED":
        error("UPGRADE_RETIREMENT_CONTEXT_CHANGED")
    with manager.store_exclusive(fresh):
        pass
    request = {**identity, "operation_id": pending["id"], "request": "GRACEFUL_STOP"}
    i.validate_stop_request(request)
    i.atomic_record(i._roots(application).runtime_root / "gateway-stop.request", request)
    if not child.observer.exited(30000):
        error("UPGRADE_GRACEFUL_STOP_TIMEOUT")
    for name, value in ((i.RUNTIME_RECORD, identity), (i.RUNTIME_RECORD_V2, runtime), (i.LAUNCH_INTENT, intent)):
        if not i.windows.remove_matching_json(manager.root / name, lambda x, v=value: x == v):
            error("UPGRADE_RESIDUE_CHANGED")


def admit(manager, card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    with manager.locked(timeout=10):
        record = manager.read()
        u = validate(record)
        if u["card"] != card or u["stage"] != "READ_READY":
            error("UPGRADE_OPERATION_NOT_ACTIVE")
        with manager.store_exclusive(record):
            after = revised(record, stage="ADMISSION_OPEN")
            after["upgrade"]["first_write"] = {"rollout_operation_id": u["operation_id"],
                "expected_request_fingerprint": card["first_request"]["request_fingerprint"],
                "bound_attempt_id": None, "receipt_id": None,
                "before_store_token": i.first_write_token(record["guard"]["production"]["path"])}
            after["pending"] = pending_for(after["upgrade"])
            after["guard"]["mode"] = "V2_WRITABLE"
            return commit(manager, after, INTENTS[5])


@store_observation_scope()
def finalize(manager, card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    with i.finalization.lifetime(manager), manager.locked(timeout=10):
        record = manager.read()
        u = validate(record)
        if u["card"] != card:
            error("UPGRADE_CARD_CHANGED")
        if u["stage"] == "COMPLETE":
            terminal_history(manager, record)
            return {"status": "ALREADY_FINALIZED", "mutation_performed": False,
                    "current_write_mode": record["guard"]["mode"], "completion": u["completion"]}
        with manager.store_exclusive(record) as lock:
            token = i.finalization._STORE.set(lock)
            try:
                proof = completion_proof(manager, record, i.artifacts.digest_file(manager.root / i.RECORD))
                after = revised(record, stage="COMPLETE")
                after["upgrade"]["completion"] = proof
                after["guard"]["mode"] = "V2_WRITABLE"
                after["release_floor"] = u["target"]["release_order"]
                commit(manager, after, INTENTS[8])
                return {"status": "UPGRADE_FINALIZED", "mutation_performed": True,
                        "current_write_mode": "V2_WRITABLE", "completion": proof}
            finally:
                i.finalization._STORE.reset(token)


def _readiness_timeout(record, operation_id, phase, started, deadline):
    logging.getLogger("emh.upgrade").warning(
        "UPGRADE_READINESS_TIMEOUT phase=%s operation_id=%s stage=%s elapsed_s=%.2f timeout_s=%.2f",
        phase or "UNSPECIFIED", operation_id, (record.get("upgrade") or {}).get("stage"),
        time.monotonic() - started, deadline - started)
    error("UPGRADE_READINESS_TIMEOUT")


def wait_ready(manager, operation_id, predicate, timeout, *, phase=None):
    from . import installation as i
    started = time.monotonic()
    deadline = started + timeout
    while True:
        record = manager.read()
        if not own_pending(record) or record["upgrade"]["operation_id"] != operation_id:
            error("UPGRADE_REVOKED_OR_REPLACED")
        assert_target_tasks(manager, record)
        if predicate(record):
            return record
        now = time.monotonic()
        if now >= deadline:
            _readiness_timeout(record, operation_id, phase, started, deadline)
        i.progressive_poll_sleep(started, deadline)


def run_controller(manager, record):
    """Native retained-owner runner; interruption never silently grants retry."""
    from . import installation as i
    from .same_selection_recovery import controller_identity, require_dead_child
    controller_identity(manager, record)
    with manager.locked(timeout=10):
        record = manager.read()
        u = validate(record)
        if u["stage"] not in ("TASKS_READY", "INTERRUPTED"):
            error("UPGRADE_EXPLICIT_RESUME_REQUIRED")
        residues = require_dead_child(manager, record)
        for name, value in residues.items():
            if value is not None and not i.windows.remove_matching_json(manager.root / name, lambda x, v=value: x == v):
                error("UPGRADE_RESIDUE_CHANGED")
        after = revised(record, stage="SPAWN_RESERVED")
        after["upgrade"]["attempt"] = {"incarnation": uuid.uuid4().hex,
            "number": u["attempt"]["number"] + 1 if u["attempt"] else 1, "boot": i.windows.boot_identity()}
        record = commit(manager, after, INTENTS[3])
    u = record["upgrade"]
    operation_id, incarnation = u["operation_id"], u["attempt"]["incarnation"]
    application = record["current"]
    argv = i.child_launch_spec(application, manager.root, incarnation)
    intent = {"operation_id": operation_id, "selection_id": application["selection_id"],
        "application_artifact": application["artifact"], "launch_incarnation": incarnation,
        "expected_child_spec": argv, "controller_identity": manager._controller_identity,
        "control_revision": record["guard"]["revision"], "status": "LAUNCH_PENDING"}
    child = job = None
    try:
        with manager.locked(timeout=10):
            if manager.read() != record:
                error("CONTROL_DIGEST_CONFLICT")
            i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
            i.launch_checkpoint("UPGRADE_BEFORE_SPAWN")
            job = i.windows.ChildJob()
            child = i.windows.SuspendedApplicationChild(argv, i.child_environment(application, manager.root),
                                                       i._roots(application).install_root, job=job)
            i.launch_checkpoint("UPGRADE_AFTER_SPAWN_BEFORE_RECORD")
            identity = {"version": i.VERSION, "selection_id": application["selection_id"],
                        "incarnation": incarnation, "process": child.observer.identity()}
            runtime = {"version": i.VERSION_V2, "controller": manager._controller_identity,
                "application": identity["process"], "incarnation": incarnation,
                "selection_id": application["selection_id"], "control_root": str(manager.root),
                "launch_control_revision": record["guard"]["revision"],
                "controller_artifact": application["artifact"], "application_artifact": application["artifact"]}
            i.atomic_record(manager.root / i.RUNTIME_RECORD, identity)
            i.atomic_record(manager.root / i.RUNTIME_RECORD_V2, runtime)
            i.launch_checkpoint("UPGRADE_AFTER_RECORD_BEFORE_RESUME")
            child.resume(identity)
        child_ready_timeout = i.bounded_timeout(
            "EMH_UPGRADE_CHILD_READY_TIMEOUT_SECONDS", 60.0, minimum=30.0, maximum=180.0
        )
        wait_ready(manager, operation_id,
                   lambda r: manager.observe_v2(r, launch_readiness=True)["status"] == "RUNNING",
                   child_ready_timeout, phase="CHILD_LAUNCH_RUNNING")
        with manager.locked(timeout=10), i.artifacts.verification_scope():
            fresh = manager.read()
            require_runtime(manager, fresh, launch_readiness=True)
            if i.read_record(manager.root / i.LAUNCH_INTENT) != intent:
                error("UPGRADE_RESIDUE_CHANGED")
            intent["status"] = "LAUNCH_COMPLETE"
            i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
            commit(manager, revised(fresh, stage="READ_READY"), INTENTS[4])
        native_poll = (
            type(manager) is i.Installation
            and getattr(manager.read, "__func__", None) is i.Installation.read
        )
        record_path = manager.root / i.RECORD
        last_poll_sig = None
        last_full_poll_at = 0.0
        while not child.observer.exited(100):
            if (native_poll and last_poll_sig is not None
                    and (time.monotonic() - last_full_poll_at) < 10.0):
                try:
                    raw_poll = record_path.read_bytes()
                    if (len(raw_poll), hashlib.sha256(raw_poll).digest()) == last_poll_sig:
                        continue
                except OSError:
                    pass
            pre_poll = None
            if native_poll:
                try:
                    pre_poll = record_path.read_bytes()
                except OSError:
                    pre_poll = None
            fresh = manager.read()
            state = fresh.get("upgrade", {})
            if state.get("operation_id") != operation_id or state.get("stage") == "REVOKED":
                if state.get("stage") == "REVOKED":
                    retire_owned_child(manager, application, identity, runtime, intent, child)
                return 0
            if state.get("stage") == "COMPLETE":
                policy = fresh.get("restart_policy")
                if (policy is not None and not policy["enabled"] or fresh["pending"] is not None
                        or fresh["guard"]["mode"] != "V2_WRITABLE"):
                    if fresh["pending"] and fresh["pending"]["kind"] in ("stop", "uninstall"):
                        retire_owned_child(manager, application, identity, runtime, intent, child)
                    return 0
            elif not own_pending(fresh):
                return 0
            if native_poll and pre_poll is not None:
                try:
                    post_poll = record_path.read_bytes()
                    if post_poll == pre_poll:
                        last_poll_sig = (len(post_poll), hashlib.sha256(post_poll).digest())
                        last_full_poll_at = time.monotonic()
                    else:
                        last_poll_sig = None
                except OSError:
                    last_poll_sig = None
        fresh = manager.read()
        if fresh.get("restart_policy") is not None and fresh["pending"] is None:
            from .same_selection_recovery import run
            child.close(); child = None
            job.close(); job = None
            return run(manager, fresh, cause="SAME_SELECTION_PROCESS_EXIT")
        error("UPGRADE_CHILD_EXIT_EXPLICIT_RESUME_REQUIRED")
    finally:
        if job is not None:
            job.close()
        if child is not None:
            child.close()


@contextmanager
def _entry_order_file(root):
    """Pin the scheduling file before WriterLock may write diagnostics to it.

    The caller pins the protected root. Exclusive creation never overwrites an
    existing alias; the original native path guard then pins the actual file.
    """
    from . import installation as i
    path = root / "entry-order.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            os.write(fd, b"\n")
        finally:
            os.close(fd)
    with i.windows.path_guard(path):
        if not path.is_file() or path.stat().st_nlink != 1:
            error("UPGRADE_ENTRY_ORDER_ALIAS")
        yield


def _console_task_instance(task, expected):
    if not task or task["identity"] != expected["identity"] or task["enabled"] is not True:
        error("UPGRADE_TARGET_TASK_CHANGED")
    instances = task["instances"]
    if len(instances) > 1:
        error("UPGRADE_ENTRY_INSTANCE_CHANGED")
    if task["state"] != 4 or not instances:
        return None
    guid, pid = instances[0].get("guid"), instances[0].get("engine_pid")
    if not isinstance(guid, str) or not guid or type(pid) is not int or pid <= 0:
        error("UPGRADE_ENTRY_INSTANCE_CHANGED")
    return guid, pid


def _console_listener(manager, expected):
    """Identify the selected Task instance and its own kernel-observed loopback listener."""
    from . import windows_installation as windows
    task = manager.scheduler.observe(expected["name"])
    instance = _console_task_instance(task, expected)
    if instance is None:
        return None, False
    # The port belongs to the verified Task definition, including on resume.
    actions = task.get("actions") or []
    args = actions[0].get("arguments") if len(actions) == 1 else None
    if not isinstance(args, list) or args.count("--port") != 1:
        error("UPGRADE_TARGET_TASK_CHANGED")
    try:
        port = int(args[args.index("--port") + 1])
    except (IndexError, TypeError, ValueError):
        error("UPGRADE_TARGET_TASK_CHANGED")
    if not 1 <= port <= 65535:
        error("UPGRADE_TARGET_TASK_CHANGED")
    return instance, port in windows.selected_loopback_listeners(instance[1])


class EntryPermit:
    """Upgrade roles reuse credentials; no initial-install fallback."""
    initial = False

    def __init__(self, manager, record, role):
        self.manager, self.role = manager, role
        self.card_digest = record["upgrade"]["card_digest"]
        self.incarnation = None
        self._console_instance = None

    def check(self):
        from .same_selection_recovery import role_identity
        record = self.manager.read()
        u = validate(record)
        completed_same_instance = (u["stage"] == "COMPLETE" and self.incarnation is not None
            and record["pending"] is None and record["guard"]["mode"] == "V2_WRITABLE"
            and (record.get("restart_policy") is None or record["restart_policy"]["enabled"]))
        if (u["card_digest"] != self.card_digest or not (completed_same_instance or own_pending(record)
                and u["stage"] in ("TASKS_READY", "SPAWN_RESERVED", "READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND"))):
            error("UPGRADE_ENTRY_REVOKED")
        role_identity(self.manager, record, self.role)
        if self.incarnation is not None:
            if u["attempt"]["incarnation"] != self.incarnation:
                error("UPGRADE_ENTRY_INSTANCE_CHANGED")
            if self.role == "tunnel" and _console_listener(self.manager,
                    record["guard"]["generation"]["tasks"]["console"]) != (self._console_instance, True):
                error("UPGRADE_ENTRY_INSTANCE_CHANGED")
            require_runtime(self.manager, record)
        return record

    @contextmanager
    def guarded(self):
        from . import installation as i
        manager = self.manager
        root = Path(manager.root)
        binding = (manager, self.role, self.card_digest, self.incarnation)
        # Never wait for entry order while holding a control lease. A waiter
        # takes only control for its short seal and cannot form the reverse edge.
        if _ENTRY_ORDER.get() or i._CONTROL_ROOT_LOCKS.get():
            raise WriterAlreadyActiveError("UPGRADE_ENTRY_LOCK_ORDER")
        deadline = time.monotonic() + 60
        with i.windows.path_guard(root), _entry_order_file(root):
            order = WriterLock(str(root))
            order.path = str(root / "entry-order.lock")
            while True:
                if time.monotonic() >= deadline:
                    error("UPGRADE_ENTRY_TIMEOUT")
                try:
                    order.acquire()
                    break
                except WriterAlreadyActiveError:
                    time.sleep(.01)
            token = _ENTRY_ORDER.set(True)
            try:
                # Scheduling is not authority. Each actual effect still obtains
                # the original control lease and all original fresh checks.
                with manager.locked(timeout=min(10, max(0, deadline - time.monotonic()))):
                    if ((self.manager, self.role, self.card_digest, self.incarnation) != binding
                            or Path(manager.root) != root):
                        error("UPGRADE_ENTRY_CONTROL_CHANGED")
                    snapshot = self._admission_snapshot(root)
                    record = self.check()
                    if ((self.manager, self.role, self.card_digest, self.incarnation) != binding
                            or Path(manager.root) != root
                            or self._admission_snapshot(root) != snapshot
                            or json.loads(snapshot[2]) != record):
                        error("UPGRADE_ENTRY_CONTROL_CHANGED")
                    if time.monotonic() >= deadline:
                        error("UPGRADE_ENTRY_TIMEOUT")
                    yield record
            finally:
                _ENTRY_ORDER.reset(token)
                order.release()

    def _admission_snapshot(self, root):
        """One bounded control image, never cached native authority."""
        from . import installation as i
        with i.windows.path_guard(root):
            before = root.stat()
            with i._open_record_for_read(root / i.RECORD) as handle:
                raw = handle.read(i.MAX_CONTROL_RECORD_BYTES + 1)
            after = root.stat()
        if (len(raw) > i.MAX_CONTROL_RECORD_BYTES
                or (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)):
            error("UPGRADE_ENTRY_CONTROL_CHANGED")
        return before.st_dev, before.st_ino, raw

    def _prove_read_ready_to_admission_open(self, root, before_snapshot, before_record, *, before_runtime=None):
        """Prove a single concurrent control update was only same-operation READ_READY -> ADMISSION_OPEN.

        Returns the verified target binding (root physical identity, snapshot,
        record and incarnation) so the reread pass and final locked seal stay
        bound to this exact proven transition, or None if anything is unproven.
        """
        from . import installation as i
        if (before_snapshot is None or before_record is None
                or Path(self.manager.root) != root):
            return None
        try:
            snap_record = json.loads(before_snapshot[2])
        except (ValueError, TypeError, UnicodeError):
            return None
        if (not isinstance(snap_record, dict)
                or not isinstance(snap_record.get("upgrade"), dict)
                or snap_record["upgrade"].get("stage") != "READ_READY"
                or snap_record["upgrade"].get("card_digest") != self.card_digest
                or snap_record["upgrade"].get("first_write") is not None
                or not isinstance(snap_record.get("guard"), dict)
                or snap_record["guard"].get("mode") != "WRITE_BLOCKED"):
            return None
        try:
            after_snapshot = self._admission_snapshot(root)
            if ((after_snapshot[0], after_snapshot[1]) != (before_snapshot[0], before_snapshot[1])
                    or after_snapshot[2] == before_snapshot[2]):
                return None
            after_snap_record = json.loads(after_snapshot[2])
        except Exception:
            return None
        if (not isinstance(after_snap_record, dict)
                or not isinstance(after_snap_record.get("upgrade"), dict)
                or after_snap_record["upgrade"].get("stage") != "ADMISSION_OPEN"):
            return None
        # Re-validate current control state, card binding, and live role/task identity.
        after_record = self.check()
        if (after_record != after_snap_record
                or before_record not in (snap_record, after_record)):
            return None
        before_u = validate(snap_record)
        after_u = validate(after_record)
        if (before_u["card_digest"] != self.card_digest
                or after_u["card_digest"] != self.card_digest
                or before_u["operation_id"] != after_u["operation_id"]
                or before_u["attempt"] != after_u["attempt"]
                or not isinstance(before_u.get("attempt"), dict)
                or not isinstance(before_u["attempt"].get("incarnation"), str)
                or not before_u["attempt"]["incarnation"]):
            return None
        incarnation = before_u["attempt"]["incarnation"]
        if (before_runtime is not None
                and before_runtime.get("incarnation") != incarnation):
            return None
        live_runtime = i.read_record(root / i.RUNTIME_RECORD_V2)
        if (live_runtime is not None
                and live_runtime.get("incarnation") != incarnation):
            return None
        before_tasks = (snap_record.get("guard") or {}).get("generation", {}).get("tasks") or {}
        after_tasks = (after_record.get("guard") or {}).get("generation", {}).get("tasks") or {}
        if self.role not in before_tasks or before_tasks.get(self.role) != after_tasks.get(self.role):
            return None
        # Independently observe the consistent CandidateStore baseline on this
        # reread boundary instead of copying before_store_token from after_record.
        try:
            observed_store_token = i.first_write_token(snap_record["guard"]["production"]["path"])
            if self._admission_snapshot(root) != after_snapshot:
                return None
        except Exception:
            return None
        expected_after = revised(snap_record, stage="ADMISSION_OPEN")
        expected_after["upgrade"]["first_write"] = {
            "rollout_operation_id": before_u["operation_id"],
            "expected_request_fingerprint": before_u["card"]["first_request"]["request_fingerprint"],
            "bound_attempt_id": None,
            "receipt_id": None,
            "before_store_token": observed_store_token,
        }
        expected_after["pending"] = pending_for(expected_after["upgrade"])
        expected_after["guard"]["mode"] = "V2_WRITABLE"
        if expected_after != after_record:
            return None
        return {
            "root_identity": (after_snapshot[0], after_snapshot[1]),
            "snapshot": after_snapshot,
            "record": after_record,
            "incarnation": incarnation,
        }

    def wait(self, timeout):
        from . import installation as i
        import math
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or not math.isfinite(timeout)):
            error("UPGRADE_ENTRY_TIMEOUT_INVALID")
        max_entry_timeout = i.bounded_timeout(
            "EMH_UPGRADE_ENTRY_MAX_TIMEOUT_SECONDS", 90.0, minimum=60.0, maximum=180.0
        )
        started = time.monotonic()
        deadline = started + min(max(timeout, 0), max_entry_timeout)
        previous = self.incarnation
        binding = (self.manager, self.role, self.card_digest, previous)
        root = Path(self.manager.root)
        proven_admit_advance = None
        console_instance = self._console_instance
        while True:
            if time.monotonic() >= deadline:
                error("UPGRADE_ENTRY_TIMEOUT")
            record = self.check()
            if time.monotonic() >= deadline:
                error("UPGRADE_ENTRY_TIMEOUT")
            ready = record["upgrade"]["stage"] in ("READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND")
            if ready and self.role == "tunnel":
                expected = record["guard"]["generation"]["tasks"]["console"]
                observed, ready = _console_listener(self.manager, expected)
                if console_instance is not None and observed != console_instance:
                    error("UPGRADE_ENTRY_INSTANCE_CHANGED")
                console_instance = observed
            if ready:
                snapshot = None
                observed_record = None
                runtime = None
                try:
                    # Readiness work is observational and may outlast a peer's
                    # short effect acquisition budget. Do it without that lock.
                    with i.artifacts.verification_scope():
                        snapshot = self._admission_snapshot(root)
                        record = self.check()
                        observed_record = record
                        if (proven_admit_advance is not None and (
                                (snapshot[0], snapshot[1]) != proven_admit_advance["root_identity"]
                                or snapshot != proven_admit_advance["snapshot"]
                                or record != proven_admit_advance["record"])):
                            error("UPGRADE_ENTRY_CONTROL_CHANGED")
                        runtime = require_runtime(self.manager, record)
                        if (proven_admit_advance is not None
                                and runtime["incarnation"] != proven_admit_advance["incarnation"]):
                            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
                        if time.monotonic() >= deadline:
                            error("UPGRADE_ENTRY_TIMEOUT")
                        record = self.check()
                        if time.monotonic() >= deadline:
                            error("UPGRADE_ENTRY_TIMEOUT")
                        if record["upgrade"]["attempt"]["incarnation"] != runtime["incarnation"]:
                            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
                        require_runtime(self.manager, record)
                        if (snapshot != self._admission_snapshot(root)
                                or json.loads(snapshot[2]) != record):
                            error("UPGRADE_ENTRY_CONTROL_CHANGED")
                        if time.monotonic() >= deadline:
                            error("UPGRADE_ENTRY_TIMEOUT")
                    remaining = max(0, deadline - time.monotonic())
                    with self.manager.locked(timeout=remaining):
                        if ((self.manager, self.role, self.card_digest, self.incarnation) != binding
                                or Path(self.manager.root) != root
                                or self._admission_snapshot(root) != snapshot
                                or (proven_admit_advance is not None and (
                                    snapshot != proven_admit_advance["snapshot"]
                                    or (snapshot[0], snapshot[1]) != proven_admit_advance["root_identity"]
                                    or runtime["incarnation"] != proven_admit_advance["incarnation"]))):
                            error("UPGRADE_ENTRY_CONTROL_CHANGED")
                        if self.role == "tunnel" and _console_listener(
                                self.manager, expected) != (console_instance, True):
                            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
                        if time.monotonic() >= deadline:
                            error("UPGRADE_ENTRY_TIMEOUT")
                        # This seals local waiting state only. Every real effect
                        # still performs guarded()'s full fresh checks above.
                        self.incarnation = runtime["incarnation"]
                        self._console_instance = console_instance
                except i.InstallationError as exc:
                    self.incarnation = previous
                    if (proven_admit_advance is None
                            and exc.code in ("UPGRADE_RUNTIME_NOT_READY", "UPGRADE_ENTRY_CONTROL_CHANGED")):
                        if time.monotonic() >= deadline:
                            error("UPGRADE_ENTRY_TIMEOUT")
                        proven = self._prove_read_ready_to_admission_open(
                            root, snapshot, observed_record, before_runtime=runtime)
                        if proven is not None:
                            if time.monotonic() >= deadline:
                                error("UPGRADE_ENTRY_TIMEOUT")
                            proven_admit_advance = proven
                            continue
                    raise
                except i.WriterAlreadyActiveError:
                    self.incarnation = previous
                    if time.monotonic() >= deadline:
                        error("UPGRADE_ENTRY_TIMEOUT")
                    raise
                except BaseException:
                    self.incarnation = previous
                    raise
                return self
            if time.monotonic() >= deadline:
                error("UPGRADE_ENTRY_TIMEOUT")
            i.progressive_poll_sleep(started, deadline)


def _verify_runtime_snapshot(manager, record):
    """Read the existing observers and their concrete identities, without effects."""
    from . import installation as i
    generation = record["guard"]["generation"]
    tasks = {role: manager.scheduler.observe(binding["name"])
             for role, binding in generation["tasks"].items()}
    paths = [manager.root / name for name in
             (i.RUNTIME_RECORD_V2, i.RUNTIME_RECORD, i.LAUNCH_INTENT)]
    paths.append(i._roots(record["current"]).runtime_root / i.TUNNEL_RUNTIME_ATTESTATION)
    files = {str(path): i.artifacts.digest_file(path) if path.is_file() else None
             for path in paths}
    runtime = manager.observe_v2(record)
    convergence = manager.production_generation_status(record)
    if (not isinstance(runtime, dict) or runtime.get("status") not in
            ("RUNNING", "INSTALLED_STOPPED", "OWNERSHIP_CONFLICT")
            or not isinstance(convergence, dict) or convergence.get("status") not in
            ("CONVERGED", "NOT_READY")
            or "selected_generation" not in convergence or "carriers" not in convergence
            or convergence.get("observation_errors")):
        error("UPGRADE_RUNTIME_EVIDENCE_MISSING")
    remote = convergence.get("remote_tunnel")
    if isinstance(remote, dict) and "observed_at" in remote:
        # Keep the field's presence in the identity, but not the per-read clock.
        convergence = {**convergence, "remote_tunnel": {**remote, "observed_at": None}}
    return {"tasks": tasks, "files": files, "runtime": runtime,
            "convergence": convergence}


def _verify_write_surface(record):
    """An observed condition, never a write permit or a repair operation."""
    mode = record["guard"]["mode"]
    ready = (mode == "V2_WRITABLE" and record["pending"] is None
             and record["guard"].get("operation") is None
             and (record.get("restart_policy") is None
                  or record["restart_policy"]["enabled"]))
    return {"status": "CURRENT_WRITE_READY" if ready else
            "CURRENT_WRITE_BLOCKED" if mode == "WRITE_BLOCKED" else "CURRENT_WRITE_NOT_READY",
            "mode": mode, "pending_present": record["pending"] is not None,
            "operation_present": record["guard"].get("operation") is not None,
            "observed_ready": bool(ready)}


@store_observation_scope()
def verify(manager, card):
    _reject_fixed_target_lab_card(card)
    """Verify history separately from a bounded, consistent current observation."""
    from . import installation as i
    validate_card(card)
    started = time.monotonic()
    raw_before = i.artifacts.digest_file(manager.root / i.RECORD)
    record = manager.read()
    u = validate(record)
    if u["card"] != card:
        error("UPGRADE_CARD_CHANGED")
    manager._verify(record["current"])
    completion = terminal_history(manager, record)
    snapshot = {"status": "UNKNOWN", "control_sha256": raw_before}
    runtime = {"status": "UNKNOWN", "reason_code": "UPGRADE_RUNTIME_OBSERVATION_FAILED"}
    try:
        first = _verify_runtime_snapshot(manager, record)
        second = _verify_runtime_snapshot(manager, record)
        stable = first == second
        snapshot.update(status="STABLE" if stable else "CHANGED",
                        runtime_identity_sha256=control_digest(second))
        observation, convergence = second["runtime"], second["convergence"]
        required_roles = (("gateway", "local_cli") if
            i.generations.deployment_profile(record["guard"]["generation"]) == "LOCAL_CORE"
            else ("gateway", "console", "tunnel", "local_cli"))
        converged = (observation["status"] == "RUNNING"
                     and convergence["status"] == "CONVERGED"
                     and isinstance(convergence["selected_generation"], dict)
                     and all(convergence["selected_generation"].get(role) ==
                             record["guard"]["generation"]["generation_id"]
                             for role in required_roles))
        runtime = {"status": "CURRENT_RUNTIME_CONVERGED" if converged else
                   "CURRENT_RUNTIME_NOT_CONVERGED",
                   "runtime_status": observation["status"],
                   "generation_status": convergence["status"],
                   "selected_generation": convergence["selected_generation"],
                   "reason_code": convergence.get("reason_code") or observation.get("reason")}
        if "readiness" in convergence:
            runtime["readiness"] = copy.deepcopy(convergence["readiness"])
            runtime["deployment_profile"] = convergence["deployment_profile"]
    except Exception as exc:
        runtime.update(exception_type=type(exc).__name__,
                       observation_reason_code=getattr(exc, "code", None))
    # Preserve physical/history safety refusals, including corruption during observation.
    manager._verify(record["current"])
    if terminal_history(manager, record) != completion:
        error("UPGRADE_TERMINAL_CANONICAL_CHANGED")
    raw_after = i.artifacts.digest_file(manager.root / i.RECORD)
    snapshot["control_sha256_after"] = raw_after
    if raw_after != raw_before:
        snapshot["status"] = "CHANGED"
    write_surface = _verify_write_surface(record)
    unknown = snapshot["status"] != "STABLE" or runtime["status"] == "UNKNOWN"
    usable = (not unknown and runtime["status"] == "CURRENT_RUNTIME_CONVERGED"
              and write_surface["observed_ready"])
    return {"status": "UPGRADE_VERIFIED" if usable else
            "UPGRADE_VERIFICATION_UNKNOWN" if unknown else "UPGRADE_CURRENT_UNAVAILABLE",
            "verified_ok": usable,
            "verification_scope": "HISTORY_AND_ARTIFACT_ONLY" if unknown else "CURRENT_OBSERVATION",
            "operation_id": u["operation_id"], "completion": completion,
            "history": {"status": "HISTORY_VERIFIED"},
            "artifact": {"status": "CURRENT_ARTIFACT_VERIFIED",
                         "selection_id": record["current"]["selection_id"]},
            "runtime": runtime, "write_surface": write_surface, "snapshot": snapshot,
            "current_write_mode": record["guard"]["mode"], "mutation_performed": False,
            "observation_window_seconds": time.monotonic() - started}


def status(manager, card):
    _reject_fixed_target_lab_card(card)
    record = manager.read()
    if bridge(record, card):
        return {"status": "SOURCE_RETIREMENT_RESERVED", "operation_id": operation(card),
                "next_action": "upgrade-resume", "mutation_performed": False}
    u = record.get("upgrade")
    if is_normal(card) and u is None:
        return {"status": "BLOCKED", "reason_code": "NORMAL_UPGRADE_RESERVATION_CHANGED",
                "operation_id": operation(card), "current_write_mode": record["guard"]["mode"],
                "mutation_performed": False, "next_action": "INDEPENDENT_EFFECT_RECONCILIATION"}
    if not u or u.get("card_digest") != control_digest(card):
        error("UPGRADE_OPERATION_NOT_FOUND")
    validate(record)
    effect = manager.first_write_effect(record) if own_pending(record) else "TERMINAL_OR_REVOKED"
    return {"status": u["stage"], "operation_id": u["operation_id"], "first_write_effect": effect,
            "current_write_mode": record["guard"]["mode"], "mutation_performed": False,
            "next_action": None if u["stage"] in ("COMPLETE", "REVOKED") else
                "upgrade-finalize" if effect == "ATTEMPT_BOUND_PRODUCT_EFFECT" else "upgrade-resume"}


def _start_upgrade_roles(manager, card, gateway_ready, started, deadline):
    from . import installation as i
    tasks = gateway_ready["guard"]["generation"]["tasks"]
    if "console" not in tasks:  # LOCAL_CORE has only the gateway.
        return
    console, tunnel = tasks["console"], tasks["tunnel"]
    upgrade = gateway_ready["upgrade"]

    def active_record():
        record = manager.read()
        if (not own_pending(record) or record["upgrade"]["card"] != card
                or record["upgrade"]["stage"] not in ("READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND")):
            error("UPGRADE_OPERATION_NOT_ACTIVE")
        if record["upgrade"]["attempt"] != upgrade["attempt"]:
            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
        return record

    def idle(task):
        return not task["instances"] and task["state"] not in (2, 4)

    with manager.locked(timeout=10):
        record = active_record()
        assert_target_tasks(manager, record)
        # Both role permits check all registered task bindings, including enabled state.
        for task in (console, tunnel):
            actual = manager.scheduler.observe(task["name"])
            if not actual or actual["identity"] != task["identity"]:
                error("UPGRADE_TARGET_TASK_CHANGED")
            if not actual["enabled"]:
                manager.scheduler.enable(task["name"], task["identity"], True)
        console_task = manager.scheduler.observe(console["name"])
        instance = _console_task_instance(console_task, console)
        dispatched_guid = None
        dispatched_at = time.monotonic()
        if dispatched_at >= deadline:
            _readiness_timeout(record, upgrade["operation_id"], "CONSOLE_TASK_STARTED", started, deadline)
        if idle(console_task):
            dispatched_guid = manager.scheduler.start(console["name"], console["identity"])

    # A running scheduler task can still be in entry validation or building
    # Console routes. Poll only the predecessor until it actually owns the port.
    dispatch_deadline = min(deadline, dispatched_at + i.bounded_timeout(
        "EMH_UPGRADE_CONSOLE_START_TIMEOUT_SECONDS", 25.0, minimum=10.0, maximum=90.0))
    while True:
        record = active_record()
        observed, listening = _console_listener(manager, console)
        if (instance is not None and observed != instance
                or dispatched_guid is not None and observed is not None and observed[0] != dispatched_guid):
            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
        instance = observed
        limit = deadline if instance is not None else dispatch_deadline
        if time.monotonic() >= limit:
            if instance is None:
                _readiness_timeout(record, upgrade["operation_id"], "CONSOLE_TASK_STARTED", dispatched_at, limit)
            _readiness_timeout(record, upgrade["operation_id"], "CONSOLE_LISTENER_READY", started, limit)
        if listening:
            break
        i.progressive_poll_sleep(started, limit)

    with manager.locked(timeout=min(10, max(0, deadline - time.monotonic()))):
        record = active_record()
        assert_target_tasks(manager, record)
        actual = manager.scheduler.observe(tunnel["name"])
        if not actual or actual["identity"] != tunnel["identity"] or actual["enabled"] is not True:
            error("UPGRADE_TARGET_TASK_CHANGED")
        if _console_listener(manager, console) != (instance, True):
            error("UPGRADE_ENTRY_INSTANCE_CHANGED")
        if time.monotonic() >= deadline:
            _readiness_timeout(record, upgrade["operation_id"], "CONSOLE_LISTENER_READY", started, deadline)
        if idle(actual):
            manager.scheduler.start(tunnel["name"], tunnel["identity"])


def resume(manager, card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    mutation_performed = False
    record = manager.read()
    if is_normal(card) and not bridge(record, card) and "upgrade" not in record:
        error("NORMAL_UPGRADE_RESERVATION_CHANGED")
    if bridge(record, card):
        retire_and_bind(manager, card)
        mutation_performed = True
    record = manager.read()
    u = validate(record)
    if u["card"] != card:
        error("UPGRADE_CARD_CHANGED")
    if u["stage"] == "TARGET_BOUND":
        migrate_tasks(manager, card)
        mutation_performed = True
    record = manager.read()
    u = record["upgrade"]
    if u["stage"] == "REVOKED" or (u["stage"] == "COMPLETE" and (
            record.get("restart_policy") is not None or record["guard"]["mode"] != "V2_WRITABLE"
            or record["pending"] is not None or manager.observe_v2(record)["status"] == "RUNNING")):
        result = status(manager, card)
        result["mutation_performed"] = mutation_performed
        return result
    with authority(manager, card), manager.locked(timeout=10):
        record = manager.read()
        u = validate(record)
        assert_target_tasks(manager, record)
        gateway = u["generation"]["tasks"]["gateway"]
        task = manager.scheduler.observe(gateway["name"])
        if not task["instances"] and task["state"] not in (2, 4):
            manager._assert_no_runtime_owner()
            if u["stage"] not in ("TASKS_READY", "INTERRUPTED"):
                after = revised(record, stage="INTERRUPTED")
                after["guard"]["mode"] = "WRITE_BLOCKED"
                if not u["first_write"] or not u["first_write"]["bound_attempt_id"]:
                    after["upgrade"]["first_write"] = None
                after["pending"] = pending_for(after["upgrade"])
                record = commit(manager, after, INTENTS[9])
            for expected in record["guard"]["generation"]["tasks"].values():
                manager.scheduler.enable(expected["name"], expected["identity"], True)
            manager.scheduler.start(gateway["name"], gateway["identity"])
    gateway_ready_timeout = i.bounded_timeout(
        "EMH_UPGRADE_GATEWAY_READY_TIMEOUT_SECONDS", 90.0, minimum=30.0, maximum=300.0
    )
    gateway_ready = wait_ready(manager, operation(card), lambda r: r["upgrade"]["stage"] in
                               ("READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND"),
                               gateway_ready_timeout, phase="GATEWAY_READ_READY")
    converge_timeout = i.bounded_timeout(
        "EMH_UPGRADE_CONVERGE_TIMEOUT_SECONDS", 150.0, minimum=60.0, maximum=300.0
    )
    started = time.monotonic()
    deadline = started + converge_timeout
    _start_upgrade_roles(manager, card, gateway_ready, started, deadline)
    record = wait_ready(manager, operation(card), lambda r:
                        manager.production_generation_status(r)["status"] == "CONVERGED" and time.monotonic() < deadline,
                        max(0, deadline - time.monotonic()), phase="GENERATION_CONVERGED")
    if record["upgrade"]["stage"] == "READ_READY":
        if record["upgrade"]["completion"] is not None or (record["upgrade"]["first_write"] or {}).get("bound_attempt_id"):
            with manager.locked(timeout=10):
                record = manager.read()
                completed = record["upgrade"]["completion"] is not None
                after = revised(record, stage="COMPLETE" if completed else "ATTEMPT_BOUND")
                after["guard"]["mode"] = "V2_WRITABLE" if completed else "WRITE_BLOCKED"
                commit(manager, after, INTENTS[12] if completed else INTENTS[11])
        else:
            admit(manager, card)
    record = manager.read()
    if (own_pending(record) and record["upgrade"]["stage"] == "ATTEMPT_BOUND"
            and manager.first_write_effect(record) == "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT"):
        with i.finalization.lifetime(manager), manager.locked(timeout=10):
            record = manager.read()
            with manager.store_exclusive(record):
                after = revised(record, stage="ADMISSION_OPEN")
                after["upgrade"]["first_write"].update(bound_attempt_id=None, receipt_id=None)
                after["pending"] = pending_for(after["upgrade"])
                after["guard"]["mode"] = "V2_WRITABLE"
                commit(manager, after, INTENTS[13])
    result = status(manager, card)
    # The active path has invoked the Scheduler/control transition writers.
    result["mutation_performed"] = True
    return result


def qualify(manager, card, *, child):
    """Recheck the exact artifact on both sides of the selection transition."""
    import sys
    from . import installation as i, selected_artifact_recovery as carrier
    if is_normal(card):
        from . import normal_owner_authority as personal
        managed = personal.qualify_management_projection(manager, card, child=child)
        if managed is not None:
            return managed
    record = manager.read()
    if record["current"]["artifact"]["archive_sha256"] != card["carrier"]["archive_sha256"]:
        return carrier.qualify_carrier(manager, record, card["carrier"], child=child,
                                       allow_registered_worktree=True, management_images=True)
    u = validate(record)
    if u["card"] != card:
        error("UPGRADE_CARRIER_CARD_CHANGED")
    c = card["carrier"]
    source = carrier._clean_source(c, require_master=False)
    root = manager.root / "artifacts" / c["archive_sha256"]
    descriptor_raw = Path(c["descriptor_path"]).read_bytes()
    descriptor = json.loads(descriptor_raw)
    if (i.artifacts.digest_bytes(descriptor_raw) != c["descriptor_sha256"]
            or descriptor.get("artifact_contract") != "EMH_PRIVATE_RUNTIME_ARTIFACT_V1"
            or descriptor.get("artifact_sha256") != c["archive_sha256"]
            or descriptor.get("runtime_manifest_sha256") != c["manifest_sha256"]
            or descriptor.get("source_commit") != c["source_commit"]
            or descriptor.get("source_tree") != c["source_tree"]):
        error("UPGRADE_DESCRIPTOR_CHANGED")
    archive = i.artifacts.verify_archive(c["archive_path"], archive_sha256=c["archive_sha256"],
                                        manifest_sha256=c["manifest_sha256"], require_application_identity=True)
    with i.windows.path_guard(root):
        manifest = i.artifacts.verify_directory(root, manifest_sha256=c["manifest_sha256"], require_application_identity=True)
        if manifest != archive or manifest.get("source") != {"repository": "Engineering-Memory", "commit": c["source_commit"], "tree": c["source_tree"]}:
            error("UPGRADE_CARRIER_SOURCE_CHANGED")
        i.windows.assert_no_alternate_streams(root)
        for path in root.rglob("*"):
            i.windows.assert_no_alternate_streams(path)
        _, listed = i.artifacts.parse_manifest((root / "runtime-manifest.json").read_bytes(), c["manifest_sha256"])
        carrier._builder_pth(root, listed)
        if child:
            manager._carrier(record["guard"]["controller"])
            if Path(sys.executable).resolve() != root / "python.exe":
                error("UPGRADE_MANAGEMENT_INTERPRETER_REQUIRED")
            carrier._loaded_origin_gate(root, Path(card["source_record"]["current"]["roots"]["install_root"]),
                                        management_manifest=c["manifest_sha256"])
    return {"archive_sha256": c["archive_sha256"], "manifest_sha256": c["manifest_sha256"], "selected": True}


def child_action(manager, path, raw_digest, action):
    from . import installation as i, rollout_handoff as handoff
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    from . import restart_blocked_upgrade as restart_blocked
    from .management_system_images import Admission
    raw = Path(path).read_bytes()
    if i.artifacts.digest_bytes(raw) != raw_digest:
        error("UPGRADE_CARD_CHANGED")
    card = json.loads(raw)
    if action in ("upgrade-unbound-plan", "upgrade-read-ready-plan"):
        correction.validate_card(card, template=True)
    elif action == "upgrade-successor-plan":
        successor.validate_card(card, template=True)
    else:
        validate_card(card)
    # Exercise read-only native providers before image qualification. In
    # particular WMI/AMSI may add components that an earlier census cannot see.
    record = manager.read()
    if not record or "guard" not in record:
        error("UPGRADE_SOURCE_CHANGED")
    if "generation" in record["guard"]:
        handoff.host_observations(manager, record)
    elif is_normal(card) and (record == card["source_record"] or bridge(record, card)):
        # Neither the NORMAL source nor its exact stop reservation has a generation.
        # The validated card binds all three task names, including absent optional roles.
        handoff.host_observations(manager, record, card["normal_source"]["roles"])
    else:
        error("UPGRADE_SOURCE_CHANGED")
    qualify(manager, card, child=True)
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with Admission(root, card["carrier"]["manifest_sha256"]) as admission:
        admission.check()
        token = handoff._IMAGES.set(admission)
        try:
            if action.startswith("upgrade-restart-blocked-"):
                result = restart_blocked.action(manager, card, action)
                if action in ("upgrade-restart-blocked-plan", "upgrade-restart-blocked-preflight"):
                    result["management_admission"] = admission.check()
                return result
            if restart_blocked.is_restart_blocked(card) and action in ("upgrade-plan", "upgrade-preflight", "upgrade-apply"):
                error("RESTART_BLOCKED_EXPLICIT_ENTRY_REQUIRED")
            if action.startswith(("upgrade-unbound-", "upgrade-read-ready-")):
                result = correction.action(manager, card, action)
                if action in ("upgrade-unbound-plan", "upgrade-unbound-preflight", "upgrade-read-ready-plan", "upgrade-read-ready-preflight"):
                    result["management_admission"] = admission.check()
                return result
            if card["schema"] in (correction.CARD_VERSION, correction.READ_READY_CARD_VERSION) and action in ("upgrade-plan", "upgrade-preflight", "upgrade-apply"):
                error("UNBOUND_EXPLICIT_ENTRY_REQUIRED")
            if action.startswith("upgrade-successor-"):
                result = successor.action(manager, card, action)
                if action in ("upgrade-successor-plan", "upgrade-successor-preflight"):
                    result["management_admission"] = admission.check()
                return result
            if card["schema"] == successor.CARD_VERSION and action in ("upgrade-plan", "upgrade-preflight", "upgrade-apply"):
                error("SUCCESSOR_EXPLICIT_ENTRY_REQUIRED")
            if action in ("upgrade-plan", "upgrade-preflight"):
                result = preflight(manager, card)
                result["management_admission"] = admission.check()
                return result
            if action == "upgrade-status":
                return status(manager, card)
            if action == "upgrade-finalize":
                return finalize(manager, card)
            if action == "upgrade-verify":
                return verify(manager, card)
            reserved = False
            if action == "upgrade-apply":
                record = manager.read()
                if not bridge(record, card) and record == card["source_record"]:
                    reserve(manager, card)
                    reserved = True
            result = resume(manager, card)
            result["mutation_performed"] = reserved or result["mutation_performed"]
            return result
        finally:
            handoff._IMAGES.reset(token)


def launch(manager, path, action):
    import shutil
    import subprocess
    import sys
    import tempfile
    from . import installation as i, selected_artifact_recovery as carrier
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    from .management_system_images import system_directory
    raw = Path(path).read_bytes()
    card = json.loads(raw)
    if action in ("upgrade-unbound-plan", "upgrade-read-ready-plan"):
        correction.validate_card(card, template=True)
    elif action == "upgrade-successor-plan":
        successor.validate_card(card, template=True)
    else:
        validate_card(card)
    source = carrier._clean_source(card["carrier"], require_master=False)
    if (Path(__file__).resolve() != source / "console" / "console_runtime" / "committed_upgrade.py"
            or Path(sys.executable).resolve() != source / ".venv" / "Scripts" / "python.exe"):
        error("UPGRADE_SOURCE_LAUNCHER_REQUIRED")
    qualify(manager, card, child=False)
    command = shutil.which("git")
    if not command or Path(command).suffix.lower() != ".exe":
        error("UPGRADE_GIT_EXECUTABLE_REQUIRED")
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with i.windows.path_guard(root), i.windows.dependency_file_guard(Path(command).resolve()):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PYTHON")}
        env["PATH"] = str(Path(command).resolve().parent) + os.pathsep + str(system_directory())
        result = subprocess.run([str(root / "python.exe"), "-I", "-B", str(root / "console" / "emh.py"),
            "installation", action, "--control-root", str(manager.root), "--execution-card", str(Path(path).resolve()),
            "--card-sha256", i.artifacts.digest_bytes(raw)], env=env, cwd=tempfile.gettempdir(),
            stdout=subprocess.PIPE,
            stderr=(None if action in ("upgrade-unbound-apply", "upgrade-unbound-resume",
                                       "upgrade-read-ready-apply", "upgrade-read-ready-resume",
                                       "upgrade-restart-blocked-apply", "upgrade-restart-blocked-resume") else subprocess.PIPE),
            text=True, encoding="utf-8",
            creationflags=(0 if action in ("upgrade-unbound-apply", "upgrade-unbound-resume",
                                           "upgrade-read-ready-apply", "upgrade-read-ready-resume",
                                           "upgrade-restart-blocked-apply", "upgrade-restart-blocked-resume") else getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        try:
            output = json.loads(result.stdout)
            if not isinstance(output, dict) or "status" not in output:
                raise ValueError("result")
        except (ValueError, TypeError):
            output = {"status": "BLOCKED", "reason_code": "UPGRADE_CHILD_DIAGNOSTIC_UNAVAILABLE",
                "child_exit": result.returncode, "stderr_sha256": i.artifacts.digest_bytes((result.stderr or "").encode())}
        print(json.dumps(output))
        return result.returncode
