"""One committed-V2 upgrade, using Installation.save and existing receipt authority.

The retirement bridge is deliberately readable by the unmodified source product.
The card commitment occupies its existing opaque operation ID; no new member is
published until the old runtime owner is gone. No rollback or enrol authority.
"""
import copy
import json
import os
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from runtime.jcs import jcs_sha256_hex as digest
from runtime.writer_lock import WriterLock, WriterAlreadyActiveError

VERSION = "EMH_COMMITTED_V2_UPGRADE_V1"
CARD_VERSION = "EMH_COMMITTED_V2_UPGRADE_CARD_V1"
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


def normal_history(manager, source, expected=None):
    """Stable semantic history, independent of later CandidateStore inodes."""
    from . import installation as i
    from .candidate_store import CandidateStore
    from .canonical import CanonicalSession
    normal_source(source)
    authority = source["guard"]["local_write"]
    if i._setup_root_identities(manager.root, source["current"]) != authority["root_identities"]:
        error("NORMAL_UPGRADE_ROOT_IDENTITY_CHANGED")
    roots = i._setup_roots(source["current"])
    state = i._setup_state(source["current"], authority["initial_state"]["project_id"])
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
        proof = i.finalization._committed_receipt_evidence(manager, source, permit)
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
    return {"history": normal_history(manager, source),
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
    if (not isinstance(source, dict) or source.get("version") != i.VERSION_V2
            or source.get("pending") is not None or "migration" in source
            or not source.get("rollout_completion") and (source.get("upgrade") or {}).get("stage") != "COMPLETE"
            or source.get("guard", {}).get("mode") != "V2_WRITABLE"
            or source["guard"].get("operation") is not None):
        error("UPGRADE_SOURCE_OUTSIDE_SUPPORT")
    i.validate_control_record_structure(source)
    i.validate_guard(source)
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


def validate_card(card):
    _reject_fixed_target_lab_card(card)
    from . import installation as i
    if isinstance(card, dict) and is_normal(card):
        return validate_normal_card(card)
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    if isinstance(card, dict) and card.get("schema") == correction.CARD_VERSION:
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
    previous = source
    while "upgrade" in previous:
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


def validate(record):
    from . import installation as i
    if not isinstance(record, dict):
        error("UPGRADE_RECORD_INVALID")
    u = record.get("upgrade")
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    if not isinstance(u, dict) or set(u) != FIELDS or u["version"] not in (VERSION, NORMAL_VERSION, successor.VERSION, correction.VERSION):
        error("UPGRADE_RECORD_INVALID")
    card = validate_card(u["card"])
    if ((u["version"] == NORMAL_VERSION) != is_normal(card)
            or (u["version"] == successor.VERSION) != (card["schema"] == successor.CARD_VERSION)
            or (u["version"] == correction.VERSION) != (card["schema"] == correction.CARD_VERSION)):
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
        u = validate(after)
        if is_normal(u["card"]) and not normal_bind:
            error("NORMAL_UPGRADE_OWN_INTENT_REQUIRED")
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


def source_history(manager, card):
    from . import restart_policy as p
    if is_normal(card):
        validate_normal_card(card)
        return normal_history(manager, card["source_record"], card["normal_source"]["history"])
    from . import upgrade_successor as successor
    from . import unbound_first_request as correction
    if card["schema"] == correction.CARD_VERSION:
        correction.validate_card(card)
        return source_history(manager, card["source_record"]["upgrade"]["card"])
    if card["schema"] == successor.CARD_VERSION:
        successor.validate_card(card)
        return source_history(manager, card["source_record"]["upgrade"]["card"])
    return p.terminal_history(manager, card["source_record"])


def terminal_history(manager, record):
    from . import installation as i, restart_policy as p
    u = validate(record)
    if u["stage"] != "COMPLETE":
        error("UPGRADE_TERMINAL_NOT_COMPLETE")
    source_history(manager, u["card"])
    c = u["completion"]["success"]
    if (c["operation_id"] != u["operation_id"]
            or c["selection_digest"] != digest(record["current"])
            or c["controller_digest"] != digest(record["guard"]["controller"])
            or c["generation_digest"] != digest(record["guard"]["generation"])
            or c["production_digest"] != digest(record["guard"]["production"])
            or c["installation_root"] != str(manager.root.resolve())
            or c["committed_revision"] > record["guard"]["revision"]
            or c["receipt_id"] != u["card"]["first_request"]["receipt_id"]
            or c["request_fingerprint"] != u["card"]["first_request"]["request_fingerprint"]):
        error("UPGRADE_TERMINAL_BINDING_CHANGED")
    # Shared physical committed-receipt proof; no synthetic rollout record.
    actual = i.finalization.historical_committed_receipt(manager, record, u["first_write"])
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
        if normal_source_plan(manager, card["normal_source"]["tunnel"],
                deployment_profile=card.get("deployment_profile")) != card["normal_source"]:
            error("NORMAL_UPGRADE_SOURCE_PROOF_CHANGED")
        observed = normal_observation(manager, record)
    else:
        p.task_bindings(manager, record)
        source_history(manager, card)
        if manager.observe_v2(record)["status"] != "RUNNING" or manager.production_generation_status(record)["status"] != "CONVERGED":
            error("UPGRADE_SOURCE_NOT_CONVERGED")
        observed = manager.observe_v2(record)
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
    return {"status": "UPGRADE_PREFLIGHT_PASS", "operation_id": operation(card),
            "card_digest": control_digest(card), "source_control_sha256": card["source_control_sha256"],
            "target": target, "generation": generation, "tunnel": tunnel,
            "mutation_performed": False, "authority_issued": False,
            "execution_entry": "upgrade-apply", "rollback": "NOT_AUTHORIZED_OR_PROVEN"}


def assert_retired(manager, record, card):
    from . import installation as i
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
    tasks = {name: manager.scheduler.observe(name) for name in
             ("EMH-Console-Watchdog", "EMH-Console-Autostart", source["current"]["task_name"])}
    snapshot = i.windows.rollout_writer_snapshot(tasks=tasks,
        source_root=source["current"]["roots"]["install_root"], before=source["current"],
        legacy=None, carrier=None, bound_members=())
    if any(m.blocking for m in i.writers.cohort(snapshot)):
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
            return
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
        if is_normal(card):
            with manager._setup_write_exclusive(record):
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
    from . import installation as i
    with manager.locked(timeout=10):
        record = manager.read()
        if not bridge(record, card):
            error("UPGRADE_RESERVATION_CHANGED")
        if is_normal(card):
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
    if not i._wait(stopped, 40):
        error("UPGRADE_SOURCE_EXIT_TIMEOUT")
    with authority(manager, card), manager.locked(timeout=10):
        record = manager.read()
        if not bridge(record, card):
            error("UPGRADE_RESERVATION_CHANGED")
        manager._quiesce_successor_carriers(record)
        manager._assert_no_runtime_owner()
        from .same_selection_recovery import require_dead_child
        residues = require_dead_child(manager, record)
        source_retirement_boundary(record, card, residues)
        for name, value in residues.items():
            if value is not None and not i.windows.remove_matching_json(manager.root / name, lambda x, v=value: x == v):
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


def wait_ready(manager, operation_id, predicate, timeout):
    deadline = time.monotonic() + timeout
    while True:
        record = manager.read()
        if not own_pending(record) or record["upgrade"]["operation_id"] != operation_id:
            error("UPGRADE_REVOKED_OR_REPLACED")
        assert_target_tasks(manager, record)
        if predicate(record):
            return record
        if time.monotonic() >= deadline:
            error("UPGRADE_READINESS_TIMEOUT")
        time.sleep(.1)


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
        wait_ready(manager, operation_id,
                   lambda r: manager.observe_v2(r, launch_readiness=True)["status"] == "RUNNING", 30)
        with manager.locked(timeout=10):
            fresh = manager.read()
            require_runtime(manager, fresh, launch_readiness=True)
            if i.read_record(manager.root / i.LAUNCH_INTENT) != intent:
                error("UPGRADE_RESIDUE_CHANGED")
            intent["status"] = "LAUNCH_COMPLETE"
            i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
            commit(manager, revised(fresh, stage="READ_READY"), INTENTS[4])
        while not child.observer.exited(100):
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


class EntryPermit:
    """Upgrade roles reuse credentials; no initial-install fallback."""
    initial = False

    def __init__(self, manager, record, role):
        self.manager, self.role = manager, role
        self.card_digest = record["upgrade"]["card_digest"]
        self.incarnation = None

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
            require_runtime(self.manager, record)
        return record

    @contextmanager
    def guarded(self):
        with self.manager.locked(timeout=10):
            yield self.check()

    def wait(self, timeout):
        from . import installation as i
        deadline = time.monotonic() + min(max(timeout, 0), 60)
        while True:
            record = self.check()
            ready = record["upgrade"]["stage"] in ("READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND")
            if ready and self.role == "tunnel":
                expected = record["guard"]["generation"]["tasks"]["console"]
                task = self.manager.scheduler.observe(expected["name"])
                ready = bool(task and task["state"] == 4 and len(task["instances"]) == 1)
            if ready:
                with self.manager.locked(timeout=10):
                    record = self.check()
                    runtime = require_runtime(self.manager, record)
                    self.incarnation = runtime["incarnation"]
                    self.check()
                return self
            if time.monotonic() >= deadline:
                error("UPGRADE_ENTRY_TIMEOUT")
            time.sleep(.1)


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
    wait_ready(manager, operation(card), lambda r: r["upgrade"]["stage"] in
               ("READ_READY", "ADMISSION_OPEN", "ATTEMPT_BOUND"), 40)
    # Gateway read-ready precedes Console, which precedes Tunnel. Role entry
    # waits only for its predecessors, never for the G3 containing itself.
    for role in ("console", "tunnel"):
        if role not in manager.read()["guard"]["generation"]["tasks"]:
            continue
        with manager.locked(timeout=10):
            record = manager.read()
            if not own_pending(record) or record["upgrade"]["card"] != card:
                error("UPGRADE_OPERATION_NOT_ACTIVE")
            assert_target_tasks(manager, record)
            task = record["guard"]["generation"]["tasks"][role]
            actual = manager.scheduler.observe(task["name"])
            manager.scheduler.enable(task["name"], task["identity"], True)
            if not actual["instances"] and actual["state"] not in (2, 4):
                manager.scheduler.start(task["name"], task["identity"])
    record = wait_ready(manager, operation(card), lambda r:
                        manager.production_generation_status(r)["status"] == "CONVERGED", 60)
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
    from .management_system_images import Admission
    raw = Path(path).read_bytes()
    if i.artifacts.digest_bytes(raw) != raw_digest:
        error("UPGRADE_CARD_CHANGED")
    card = json.loads(raw)
    if action == "upgrade-unbound-plan":
        correction.validate_card(card, template=True)
    elif action == "upgrade-successor-plan":
        successor.validate_card(card, template=True)
    else:
        validate_card(card)
    # Exercise read-only native providers before image qualification. In
    # particular WMI/AMSI may add components that an earlier census cannot see.
    handoff.host_observations(manager, manager.read())
    qualify(manager, card, child=True)
    root = manager.root / "artifacts" / card["carrier"]["archive_sha256"]
    with Admission(root, card["carrier"]["manifest_sha256"]) as admission:
        admission.check()
        token = handoff._IMAGES.set(admission)
        try:
            if action.startswith("upgrade-unbound-"):
                result = correction.action(manager, card, action)
                if action in ("upgrade-unbound-plan", "upgrade-unbound-preflight"):
                    result["management_admission"] = admission.check()
                return result
            if card["schema"] == correction.CARD_VERSION and action in ("upgrade-plan", "upgrade-preflight", "upgrade-apply"):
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
    if action == "upgrade-unbound-plan":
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
            stderr=(None if action in ("upgrade-unbound-apply", "upgrade-unbound-resume") else subprocess.PIPE),
            text=True, encoding="utf-8",
            creationflags=(0 if action in ("upgrade-unbound-apply", "upgrade-unbound-resume") else getattr(subprocess, "CREATE_NO_WINDOW", 0)))
        try:
            output = json.loads(result.stdout)
            if not isinstance(output, dict) or "status" not in output:
                raise ValueError("result")
        except (ValueError, TypeError):
            output = {"status": "BLOCKED", "reason_code": "UPGRADE_CHILD_DIAGNOSTIC_UNAVAILABLE",
                "child_exit": result.returncode, "stderr_sha256": i.artifacts.digest_bytes((result.stderr or "").encode())}
        print(json.dumps(output))
        return result.returncode
