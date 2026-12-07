"""Cold relocation and its operation-bound normal drain connection.

Only drain retires exact source roles; no start, credential or Canonical effect.
The source is fenced before a target control image can be prepared. Activation
uses a verified historical physical reader; discovery paths and an evidence
producer's assertions never grant that capability.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from enum import Enum
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import functools
import inspect
import uuid
import time
import math
import contextvars
import stat
import threading

from . import readiness_validation as rv
from . import windows_installation as host

VERSION = "EMH_ROOT_RELOCATION_V1"
PLAN_VERSION = "EMH_ROOT_RELOCATION_PLAN_V1"
SNAPSHOT_VERSION = "EMH_ROOT_RELOCATION_SNAPSHOT_V1"
MAX_PLAN_BYTES = 64 * 1024
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 100000
ABSENT = object()


class Intent(Enum):
    SOURCE_FENCE = "ROOT_RELOCATION_SOURCE_FENCE"
    TARGET_PREPARE = "ROOT_RELOCATION_TARGET_PREPARE"
    TARGET_ACTIVATE = "ROOT_RELOCATION_TARGET_ACTIVATE"
    SOURCE_ABORT = "ROOT_RELOCATION_SOURCE_ABORT"
    FORWARD_RECOVERY = "ROOT_RELOCATION_FORWARD_RECOVERY"


class DrainIntent(Enum):
    REQUEST = "ROOT_RELOCATION_DRAIN_REQUEST"
    STOPPED = "ROOT_RELOCATION_DRAIN_STOPPED"
    ROLE_BEGIN = "ROOT_RELOCATION_DRAIN_ROLE_BEGIN"
    ROLE_COMPLETE = "ROOT_RELOCATION_DRAIN_ROLE_COMPLETE"
    COLD = "ROOT_RELOCATION_DRAIN_COLD"


DRAIN_KEY = "root_relocation_drain"
DRAIN_VERSION = "EMH_ROOT_RELOCATION_DRAIN_V1"
_DRAIN_REQUEST = contextvars.ContextVar("root_relocation_drain_request", default=None)


def validate_drain(marker):
    from .artifact_verification import valid_digest
    fields = {"version", "operation_id", "source", "target", "source_control_sha256",
              "start_evidence_sha256", "stage", "cold_evidence_sha256", "role_effects"}
    if (not isinstance(marker, dict) or set(marker) != fields or marker["version"] != DRAIN_VERSION
            or not isinstance(marker["operation_id"], str) or len(marker["operation_id"]) != 32
            or any(c not in "0123456789abcdef" for c in marker["operation_id"])
            or marker["stage"] not in ("STOP_REQUESTED", "STOPPED", "COLD")
            or any(not valid_digest(marker[k]) for k in ("source_control_sha256", "start_evidence_sha256"))):
        fail("ROOT_RELOCATION_DRAIN_INVALID")
    for key in ("source", "target"):
        _root_shape(marker[key])
    if (marker["source"]["volume"], marker["source"]["file_id"]) == (
            marker["target"]["volume"], marker["target"]["file_id"]):
        fail("ROOT_RELOCATION_ROOTS_NOT_DISTINCT")
    effects = marker["role_effects"]
    if not isinstance(effects, list) or len(effects) > 2:
        fail("ROOT_RELOCATION_DRAIN_INVALID")
    for index, effect in enumerate(effects):
        if (not isinstance(effect, dict) or set(effect) != {"role", "status"}
                or effect["role"] != ("console", "tunnel")[index]
                or effect["status"] not in ("INTENT", "EXITED")
                or index < len(effects) - 1 and effect["status"] != "EXITED"):
            fail("ROOT_RELOCATION_DRAIN_INVALID")
    if marker["stage"] == "STOP_REQUESTED" and effects:
        fail("ROOT_RELOCATION_DRAIN_INVALID")
    if marker["stage"] == "COLD":
        if (effects != [{"role": role, "status": "EXITED"} for role in ("console", "tunnel")]
                or not valid_digest(marker["cold_evidence_sha256"])):
            fail("ROOT_RELOCATION_DRAIN_INVALID")
    elif marker["cold_evidence_sha256"] is not None:
        fail("ROOT_RELOCATION_DRAIN_INVALID")
    return marker


def _drain_directory(marker):
    validate_drain(marker)
    return Path(marker["target"]["path"]) / "root-relocation" / marker["operation_id"]


def validate_drain_record(record):
    from . import installation as i
    marker = validate_drain(record[DRAIN_KEY])
    if (record.get("version") != i.VERSION_V2 or record.get("current", {}).get("layout") != "legacy"
            or record.get("guard", {}).get("mode") != "WRITE_BLOCKED"
            or record["guard"].get("operation") is not None
            or "local_write" in record["guard"] or any(k in record for k in ("restart_policy", "migration"))
            or (record.get("upgrade") or {}).get("stage") != "COMPLETE"):
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    pending = record.get("pending")
    if marker["stage"] == "STOP_REQUESTED":
        if not pending or pending.get("id") != marker["operation_id"] or pending.get("kind") != "stop":
            fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    elif pending is not None:
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    if record.get("root_relocation") and marker["stage"] != "COLD":
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")


def _initial_drain_source(record, control_root):
    from . import installation as i
    if (not isinstance(record, dict) or record.get("version") != i.VERSION_V2
            or any(k in record for k in (DRAIN_KEY, "root_relocation", "restart_policy", "migration"))
            or "local_write" in record.get("guard", {})
            or (record.get("upgrade") or {}).get("stage") != "COMPLETE"
            or record.get("current", {}).get("layout") != "legacy"):
        fail("ROOT_RELOCATION_DRAIN_SOURCE_UNSUPPORTED")
    i.upgrade.supported_source(record, str(control_root))
    roots = i._roots(record["current"])
    if roots.config_root != roots.runtime_root or set(record["guard"]["generation"]["tasks"]) != {
            "gateway", "console", "tunnel"}:
        fail("ROOT_RELOCATION_DRAIN_SOURCE_UNSUPPORTED")
    return record


def _drain_inputs(marker):
    directory = _drain_directory(marker)
    original, raw = _bounded_json(directory / "drain-source-control.json", 16 * 1024 * 1024)
    start, start_raw = _bounded_json(directory / "drain-start.json", MAX_PLAN_BYTES)
    if (digest(raw) != marker["source_control_sha256"]
            or digest(start_raw) != marker["start_evidence_sha256"]
            or set(start) != {"version", "operation_id", "source", "target", "source_control_sha256", "retirement", "tasks"}
            or any(start[k] != marker[k] for k in ("version", "operation_id", "source", "target", "source_control_sha256"))):
        fail("ROOT_RELOCATION_DRAIN_PROOF_CHANGED")
    _initial_drain_source(original, marker["source"]["path"])
    return original, start


def _drain_image(original, start, marker):
    result = copy.deepcopy(original)
    result[DRAIN_KEY] = copy.deepcopy(marker)
    requested = marker["stage"] == "STOP_REQUESTED"
    result["pending"] = ({"id": marker["operation_id"], "kind": "stop", "stage": "intent",
        "before": original["current"], "target": original["current"],
        "retirement": start["retirement"]} if requested else None)
    increments = 1 if requested else 2 + sum(1 + (x["status"] == "EXITED") for x in marker["role_effects"])
    result["guard"].update(mode="WRITE_BLOCKED", revision=original["guard"]["revision"]
        + increments + (marker["stage"] == "COLD"))
    return result


def _check_drain_image(record, *, stage=None):
    marker = validate_drain(record.get(DRAIN_KEY))
    original, start = _drain_inputs(marker)
    if record != _drain_image(original, start, marker) or stage and marker["stage"] != stage:
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    return marker, original, start


def _drain_tasks(manager, record):
    """Bind API Task identity and actual instance/process facts; never persist argv."""
    result = {}
    for role, expected in record["guard"]["generation"]["tasks"].items():
        task = manager.scheduler.observe(expected["name"])
        if (not task or task["identity"] != expected["identity"]
                or task.get("principal") != record["owner_sid"] or len(task.get("actions", [])) != 1):
            fail("ROOT_RELOCATION_DRAIN_TASK_CHANGED")
        action = task["actions"][0]
        instances = []
        for instance in task.get("instances", []):
            if not instance.get("guid"):
                fail("ROOT_RELOCATION_DRAIN_INSTANCE_UNKNOWN")
            with host.ProcessHandle(instance["engine_pid"]) as process:
                identity = process.identity()
                details = host.process_details(process.pid)
                if (process.exited() or identity["owner_sid"] != record["owner_sid"]
                        or host.path_key(identity["executable"]) != host.path_key(action["path"])
                        or not details or not details.get("argv")
                        or host.path_key(details["argv"][0]) != host.path_key(action["path"])
                        or details["argv"][1:] != action["arguments"]):
                    fail("ROOT_RELOCATION_DRAIN_INSTANCE_CHANGED")
                instances.append({"guid": instance["guid"], "process": identity})
        if len(instances) > 1:
            fail("ROOT_RELOCATION_DRAIN_INSTANCE_UNKNOWN")
        result[role] = {"name": expected["name"], "identity": expected["identity"],
            "enabled": bool(task["enabled"]), "state": task["state"], "instances": instances}
    return result


def _drain_legacy(manager, record):
    for name, identity in record["guard"]["generation"]["legacy_tasks"].items():
        actual = manager.scheduler.observe(name)
        if (identity is None and actual is not None or identity is not None and (
                not actual or actual["identity"] != identity or actual["enabled"]
                or actual["instances"] or actual["state"] in (2, 4))):
            fail("ROOT_RELOCATION_DRAIN_LEGACY_NOT_RETIRED")


def _drain_carrier(manager, record, marker):
    from . import installation as i, owner_forward_permit as permits
    if getattr(i, "ROOT_RELOCATION_DRAIN_WRITER_VERSION", None) != DRAIN_VERSION:
        fail("ROOT_RELOCATION_DRAIN_WRITER_VERSION_MISMATCH")
    if record["owner_sid"] != host.current_sid() or native_root(str(manager.root)) != marker["source"]:
        fail("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
    if native_root(marker["target"]["path"]) != marker["target"]:
        fail("ROOT_RELOCATION_ROOT_IDENTITY_CHANGED")
    lab = permits.source_lab_environment()
    if lab is not None:
        lab.validate(manager.root, module_file=__file__)
        lab.validate(marker["target"]["path"], module_file=__file__)
    else:
        selected = Path(record["current"]["roots"]["install_root"])
        if host.path_key(sys.executable) != host.path_key(selected / "python.exe"):
            fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")
        manifest = i.artifacts.verify_directory(selected,
            manifest_sha256=record["current"]["artifact"]["manifest_sha256"])
        if ("console/console_runtime/root_relocation.py" not in manifest.get("application_paths", [])
                or Path(__file__).read_bytes() != (selected / "console/console_runtime/root_relocation.py").read_bytes()):
            fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")


def _drain_role_state(manager, record, start, role, *, retired=False):
    if (manager.root / "selection.json").read_bytes() != encoded(record):
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    expected = start["tasks"][role]
    actual = _drain_tasks(manager, record)[role]
    if actual["instances"] and actual["instances"] != expected["instances"]:
        fail("ROOT_RELOCATION_DRAIN_INSTANCE_CHANGED")
    for instance in expected["instances"]:
        try:
            with host.ProcessHandle(instance["process"]["pid"]) as process:
                if process.identity() != instance["process"]:
                    fail("ROOT_RELOCATION_DRAIN_INSTANCE_CHANGED")
                if retired and not process.exited():
                    fail("ROOT_RELOCATION_DRAIN_ROLE_OUTCOME_UNKNOWN")
        except host.ProcessNotRunning:
            pass
    if retired and (actual["enabled"] or actual["instances"] or actual["state"] in (2, 4)):
        fail("ROOT_RELOCATION_DRAIN_ROLE_OUTCOME_UNKNOWN")
    return actual


@contextmanager
def _drain_directory_guard(path):
    """Pin directory ancestry with counted read access through a bound effect."""
    import win32file
    # The shared path guard validates the native ancestry/ACL, but its
    # FILE_READ_ATTRIBUTES handles alone do not deny directory rename here.
    with host.path_guard(path) as chain:
        handles = []
        try:
            for name, device, file_id in chain:
                handle = win32file.CreateFile(str(name), 0x1, 0x3, None, 3,
                    0x02000000 | 0x00200000, None)  # FILE_LIST_DIRECTORY, no delete sharing.
                handles.append(handle)
                info = Path(name).lstat()
                if (info.st_file_attributes & 0x400 or not stat.S_ISDIR(info.st_mode)
                        or (info.st_dev, info.st_ino) != (device, file_id)):
                    fail("ROOT_RELOCATION_DRAIN_FILE_ALIAS_OR_LIMIT")
            yield
        finally:
            for handle in reversed(handles):
                handle.Close()


@contextmanager
def _drain_cold(manager, record):
    from . import installation as i
    marker, _, start = _check_drain_image(record)
    with ExitStack() as guards:
        guards.enter_context(manager.store_exclusive(record))
        journal = i.WriterLock(str(i._roots(record["current"]).data_root / "canonical-main"))
        journal.acquire()
        guards.callback(journal.release)
        i.upgrade.assert_retired(manager, record, {"schema": i.upgrade.CARD_VERSION, "source_record": record})
        if any(host.listener_pids(port) for port in {8787, record["current"]["port"]}):
            fail("ROOT_RELOCATION_DRAIN_LISTENER_ACTIVE")
        _drain_legacy(manager, record)
        for role in ("console", "tunnel"):
            _drain_role_state(manager, record, start, role, retired=True)
        roots = i._roots(record["current"])
        database_hash, directory_hash = hashlib.sha256(), hashlib.sha256()
        database_count = directory_count = 0
        components = []
        count = 0
        for role, root in (("canonical", roots.data_root / "canonical-main"),
                           ("operational", roots.runtime_root), ("readmodel", roots.data_root / "readmodel")):
            guards.enter_context(_drain_directory_guard(root))
            components.append({"role": role, **native_root(str(root))})
            for parent, directories, files in os.walk(root, followlinks=False):
                directories.sort()
                files.sort()
                for name in directories + files:
                    path = Path(parent) / name
                    info = path.lstat()
                    count += 1
                    if count > MAX_ENTRIES or info.st_file_attributes & 0x400 or stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
                        fail("ROOT_RELOCATION_DRAIN_FILE_ALIAS_OR_LIMIT")
                    if name.lower() in ("incarnation.json", "controller-child.json", "launch-intent.json", "tunnel-generation.json", "console.pid"):
                        fail("ROOT_RELOCATION_DRAIN_RUNTIME_RESIDUE")
                    if name in directories:
                        guards.enter_context(_drain_directory_guard(path))
                        observed = path.stat()
                        if (observed.st_dev, observed.st_ino) != (info.st_dev, info.st_ino):
                            fail("ROOT_RELOCATION_DRAIN_FILE_ALIAS_OR_LIMIT")
                        directory_hash.update(encoded({"role": role, "path": path.relative_to(root).as_posix(),
                            "volume": str(info.st_dev), "file_id": str(info.st_ino)}))
                        directory_count += 1
                    elif not stat.S_ISREG(info.st_mode):
                        fail("ROOT_RELOCATION_DRAIN_FILE_ALIAS_OR_LIMIT")
                    elif name.lower().endswith((".sqlite3", ".sqlite", ".db", "-wal", "-shm")):
                        guards.enter_context(host.dependency_file_guard(path))
                        observed = path.stat()
                        if (observed.st_dev, observed.st_ino, observed.st_size) != (info.st_dev, info.st_ino, info.st_size):
                            fail("ROOT_RELOCATION_DRAIN_FILE_ALIAS_OR_LIMIT")
                        database_hash.update(encoded({"role": role, "path": path.relative_to(root).as_posix(),
                            "volume": str(info.st_dev), "file_id": str(info.st_ino), "bytes": info.st_size}))
                        database_count += 1
        stopped_marker = dict(marker, stage="STOPPED", cold_evidence_sha256=None)
        original, _ = _drain_inputs(marker)
        yield {"version": DRAIN_VERSION, "operation_id": marker["operation_id"],
            "source": marker["source"], "target": marker["target"],
            "stopped_control_sha256": digest(encoded(_drain_image(original, start, stopped_marker))),
            "tasks": _drain_tasks(manager, record), "components": components,
            "directory_count": directory_count, "directories_sha256": directory_hash.hexdigest(),
            "database_count": database_count, "databases_sha256": database_hash.hexdigest()}


def drain_transition(intent, before, after):
    marker = validate_drain(after.get(DRAIN_KEY))
    original, start = _drain_inputs(marker)
    expected = _drain_image(original, start, marker)
    if after != expected:
        fail("ROOT_RELOCATION_DRAIN_TRANSITION_INVALID")
    if intent == DrainIntent.REQUEST:
        if before != original or marker["stage"] != "STOP_REQUESTED":
            fail("ROOT_RELOCATION_DRAIN_TRANSITION_INVALID")
    else:
        previous, _, _ = _check_drain_image(before)
        wanted = copy.deepcopy(previous)
        if intent == DrainIntent.STOPPED and previous["stage"] == "STOP_REQUESTED":
            wanted["stage"] = "STOPPED"
        elif intent == DrainIntent.ROLE_BEGIN and previous["stage"] == "STOPPED":
            if previous["role_effects"] and previous["role_effects"][-1]["status"] != "EXITED":
                fail("ROOT_RELOCATION_DRAIN_ROLE_OUTCOME_UNKNOWN")
            if len(previous["role_effects"]) >= 2:
                fail("ROOT_RELOCATION_DRAIN_TRANSITION_INVALID")
            wanted["role_effects"].append({"role": ("console", "tunnel")[len(previous["role_effects"])], "status": "INTENT"})
        elif intent == DrainIntent.ROLE_COMPLETE and previous["stage"] == "STOPPED" and previous["role_effects"] and previous["role_effects"][-1]["status"] == "INTENT":
            wanted["role_effects"][-1]["status"] = "EXITED"
        elif intent == DrainIntent.COLD and previous["stage"] == "STOPPED":
            wanted.update(stage="COLD", cold_evidence_sha256=marker["cold_evidence_sha256"])
        else:
            fail("ROOT_RELOCATION_DRAIN_TRANSITION_INVALID")
        if marker != wanted:
            fail("ROOT_RELOCATION_DRAIN_TRANSITION_INVALID")


def drain_writer_proof(manager, before, after, intent):
    from . import installation as i
    i.finalization.require_lease(manager)
    if (manager.root / i.RECORD).read_bytes() != encoded(before):
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    marker, original, start = _check_drain_image(after)
    _drain_carrier(manager, original, marker)
    if intent == DrainIntent.REQUEST:
        active = _DRAIN_REQUEST.get()
        if (active is None or active[0] is not manager or active[1] != i._execution_identity()
                or active[2] != marker or _drain_tasks(manager, before) != start["tasks"]):
            fail("ROOT_RELOCATION_DRAIN_REQUEST_AUTHORITY_REQUIRED")
        _prove_history(manager, before)
        _drain_legacy(manager, before)
    elif intent == DrainIntent.STOPPED:
        manager._assert_no_runtime_owner()
        gateway = original["guard"]["generation"]["tasks"]["gateway"]
        actual = manager.scheduler.observe(gateway["name"])
        if (not actual or actual["identity"] != gateway["identity"] or actual["enabled"]
                or actual["instances"] or actual["state"] in (2, 4)
                or host.listener_pids(original["current"]["port"])
                or any(i.read_record(manager.root / n) is not None for n in (i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2, i.LAUNCH_INTENT))):
            fail("ROOT_RELOCATION_DRAIN_GATEWAY_NOT_RETIRED")
    elif intent in (DrainIntent.ROLE_BEGIN, DrainIntent.ROLE_COMPLETE):
        _drain_role_state(manager, before, start, marker["role_effects"][-1]["role"],
            retired=intent == DrainIntent.ROLE_COMPLETE)
    elif intent == DrainIntent.COLD:
        _prove_history(manager, before)
        evidence, raw = _bounded_json(_drain_directory(marker) / "drain-cold.json", MAX_PLAN_BYTES)
        with _drain_cold(manager, before) as actual:
            if digest(raw) != marker["cold_evidence_sha256"] or evidence != actual:
                fail("ROOT_RELOCATION_DRAIN_PROOF_CHANGED")


def drain_request_marker(manager, record, retirement):
    from . import installation as i
    active = _DRAIN_REQUEST.get()
    if active is None:
        return None
    if active[0] is not manager or active[1] != i._execution_identity():
        fail("ROOT_RELOCATION_DRAIN_REQUEST_AUTHORITY_REQUIRED")
    marker = active[2]
    original, start = _drain_inputs(marker)
    if record != original or retirement != start["retirement"]:
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    return copy.deepcopy(marker)


def _drain_commit(manager, record, marker, intent):
    original, start = _drain_inputs(marker)
    manager.save(_drain_image(original, start, marker), intent=intent,
        expected_control_sha256=digest(encoded(record)))


def drain_resume_gate(manager, record, operation_id):
    from . import installation as i
    if DRAIN_KEY in (record or {}):
        marker, _, _ = _check_drain_image(record, stage="STOP_REQUESTED")
        if (manager.root / i.RECORD).read_bytes() != encoded(record):
            fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
        if operation_id != marker["operation_id"]:
            fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
        i.finalization.require_lease(manager)


@contextmanager
def _drain_evidence_guard(manager, marker, *, relocation=None):
    """Bind roots and proof paths before revalidation, through control readback."""
    with ExitStack() as retained:
        for key in ("source", "target"):
            expected = marker[key]
            path = Path(expected["path"])
            if native_root(str(path)) != expected:
                fail("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
            retained.enter_context(_drain_directory_guard(path))
            if native_root(str(path)) != expected:
                fail("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
        if native_root(str(manager.root)) != marker["source"]:
            fail("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
        directory = _drain_directory(marker)
        retained.enter_context(_drain_directory_guard(directory))
        names = ["drain-source-control.json", "drain-start.json"]
        if marker["cold_evidence_sha256"] is not None:
            names.append("drain-cold.json")
        if relocation is not None:
            relocation = validate(relocation)
            if (operation_directory(relocation) != directory
                    or any(relocation[key] != marker[key] for key in ("source", "target", "operation_id"))):
                fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
            names.extend(("plan.json", "source-control.json"))
        for name in names:
            retained.enter_context(host.dependency_file_guard(directory / name))
        yield


@contextmanager
def drain_final_guard(manager, before, after, intent):
    """Reprove each new durable transition under pins retained through readback."""
    drain_intent = isinstance(intent, DrainIntent)
    drained_fence = intent == Intent.SOURCE_FENCE and DRAIN_KEY in (before or {})
    if not drain_intent and not drained_fence:
        yield
        return
    marker = validate_drain(after[DRAIN_KEY])
    with _drain_evidence_guard(manager, marker,
            relocation=after["root_relocation"] if drained_fence else None):
        # The early policy/validation pass remains. Repeat the real proof after
        # acquiring effective path pins so it cannot race the durable effect.
        if drain_intent:
            drain_writer_proof(manager, before, after, intent)
        else:
            writer_proof(manager, before, after, intent)
        if intent == DrainIntent.COLD or drained_fence:
            evidence, raw = _bounded_json(_drain_directory(marker) / "drain-cold.json", MAX_PLAN_BYTES)
            with _drain_cold(manager, before) as actual:
                if digest(raw) != marker["cold_evidence_sha256"] or evidence != actual:
                    fail("ROOT_RELOCATION_DRAIN_PROOF_CHANGED")
                yield
        else:
            yield


def _drained_source(manager, record, *, operation_id, target):
    marker, original, _ = _check_drain_image(record, stage="COLD")
    if (manager.root / "selection.json").read_bytes() != encoded(record):
        fail("ROOT_RELOCATION_DRAIN_CONTROL_CHANGED")
    if marker["operation_id"] != operation_id or marker["target"] != native_root(str(target.root)):
        fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
    _drain_carrier(manager, original, marker)
    _prove_history(manager, record)
    evidence, raw = _bounded_json(_drain_directory(marker) / "drain-cold.json", MAX_PLAN_BYTES)
    with _drain_cold(manager, record) as actual:
        if digest(raw) != marker["cold_evidence_sha256"] or actual != evidence:
            fail("ROOT_RELOCATION_DRAIN_PROOF_CHANGED")
    return record


def drain(source, target, *, operation_id, resume=False):
    """Normal stop, exact role retirement, and closed cold proof; never start."""
    from . import installation as i
    with locked_roots(source, target):
        record = source.read()
        if DRAIN_KEY in record:
            marker, _, start = _check_drain_image(record)
            if not resume or marker["operation_id"] != operation_id or marker["target"] != native_root(str(target.root)):
                fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
        else:
            if resume:
                fail("ROOT_RELOCATION_DRAIN_NOT_BOUND")
            _initial_drain_source(record, source.root)
            if len(operation_id) != 32 or any(c not in "0123456789abcdef" for c in operation_id):
                fail("ROOT_RELOCATION_OPERATION_ID_INVALID")
            if operation_id == record["upgrade"]["operation_id"]:
                fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
            if os.path.lexists(target.root / i.RECORD):
                fail("ROOT_RELOCATION_TARGET_CONTROL_ALREADY_EXISTS")
            _prove_history(source, record)
            _drain_legacy(source, record)
            observed = source.observe(record["current"])
            if observed["status"] != "RUNNING":
                fail("ROOT_RELOCATION_DRAIN_LIVE_SOURCE_REQUIRED")
            raw = (source.root / i.RECORD).read_bytes()
            start = {"version": DRAIN_VERSION, "operation_id": operation_id,
                "source": native_root(str(source.root)), "target": native_root(str(target.root)),
                "source_control_sha256": digest(raw),
                "retirement": {k: observed[k] for k in ("process", "incarnation")},
                "tasks": _drain_tasks(source, record)}
            marker = {k: start[k] for k in ("version", "operation_id", "source", "target", "source_control_sha256")}
            marker.update(start_evidence_sha256=digest(encoded(start)), stage="STOP_REQUESTED",
                cold_evidence_sha256=None, role_effects=[])
            _drain_carrier(source, record, marker)
            directory = _drain_directory(marker)
            for path in (directory.parent, directory):
                if not path.exists(): host.protect_new_directory(path)
            _immutable_bytes(directory / "drain-source-control.json", raw, limit=16 * 1024 * 1024)
            _immutable_bytes(directory / "drain-start.json", encoded(start), limit=MAX_PLAN_BYTES)
    if marker["stage"] == "STOP_REQUESTED":
        with i.finalization.lifetime(source):
            if resume:
                source.resume(expected_operation_id=operation_id)
            else:
                token = _DRAIN_REQUEST.set((source, i._execution_identity(), marker))
                try:
                    source.request("stop")
                finally:
                    _DRAIN_REQUEST.reset(token)
    for role in ("console", "tunnel"):
        with i.finalization.lifetime(source), source.locked():
            record = source.read()
            marker, _, start = _check_drain_image(record)
            if marker["stage"] == "COLD":
                break
            effects = marker["role_effects"]
            existing = next((x for x in effects if x["role"] == role), None)
            if existing and existing["status"] == "EXITED":
                continue
            newly_bound = existing is None
            if newly_bound:
                marker = copy.deepcopy(marker)
                marker["role_effects"].append({"role": role, "status": "INTENT"})
                _drain_commit(source, record, marker, DrainIntent.ROLE_BEGIN)
            expected = start["tasks"][role]
        # Do not hold control while an owning role needs it to finish cleanup.
        if newly_bound:
            with ExitStack() as retained:
                retained.enter_context(_drain_directory_guard(source.root))
                retained.enter_context(_drain_directory_guard(target.root))
                if (native_root(str(source.root)) != marker["source"]
                        or native_root(str(target.root)) != marker["target"]):
                    fail("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
                retained.enter_context(host.dependency_file_guard(source.root / i.RECORD))
                processes = []
                for instance in expected["instances"]:
                    process = retained.enter_context(host.ProcessHandle(instance["process"]["pid"]))
                    if process.identity() != instance["process"]:
                        fail("ROOT_RELOCATION_DRAIN_INSTANCE_CHANGED")
                    processes.append(process)
                _drain_role_state(source, source.read(), start, role)
                source.scheduler.enable(expected["name"], expected["identity"], False)
                current = _drain_role_state(source, source.read(), start, role)
                for instance in current["instances"]:
                    source.scheduler.stop_instance(expected["name"], expected["identity"], instance["guid"])
                if not i._wait(lambda: not source.scheduler.observe(expected["name"])["instances"]
                        and all(process.exited() for process in processes), 5):
                    fail("ROOT_RELOCATION_DRAIN_ROLE_OUTCOME_UNKNOWN")
        with i.finalization.lifetime(source), source.locked():
            # A recovered INTENT can only observe exit, never resend StopInstance.
            _drain_role_state(source, source.read(), start, role, retired=True)
            marker = copy.deepcopy(marker)
            marker["role_effects"][-1]["status"] = "EXITED"
            _drain_commit(source, source.read(), marker, DrainIntent.ROLE_COMPLETE)
    with locked_roots(source, target):
        record = source.read()
        marker, _, _ = _check_drain_image(record)
        if marker["stage"] == "COLD":
            _drained_source(source, record, operation_id=operation_id, target=target)
            return marker
        _prove_history(source, record)
        with _drain_cold(source, record) as evidence:
            raw = encoded(evidence)
            _immutable_bytes(_drain_directory(marker) / "drain-cold.json", raw, limit=MAX_PLAN_BYTES)
        marker = dict(marker, stage="COLD", cold_evidence_sha256=digest(raw))
        _drain_commit(source, record, marker, DrainIntent.COLD)
        return marker


STATES = {
    ("SOURCE", "FENCED"): "FREEZE_COPY_VERIFY_OR_PROVE_SAME_OPERATION_NO_EFFECT",
    ("SOURCE", "ABORTED"): "SOURCE_WRITABLE_POLICY_REMAINS_REVOKED",
    ("TARGET", "PREPARED"): "READBACK_ONLY_ACTIVATION_REQUIRES_QUALIFIED_HISTORY_READER",
    ("TARGET", "ACTIVE"): "READBACK_OR_FORWARD_RECOVERY_NEVER_RESTORE_SOURCE",
}


def fail(code):
    from .installation import InstallationError
    raise InstallationError(code)


def _prove_history(manager, image, context=None):
    from . import installation as i
    if "upgrade" in image:
        return (i.upgrade.terminal_history(manager, image) if context is None else
                i.upgrade.terminal_history(manager, image, physical_context=context))
    return (i.restart.terminal_history(manager, image) if context is None else
            i.restart.terminal_history(manager, image, physical_context=context))


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def digest(value):
    return hashlib.sha256(value).hexdigest()


def _plain_root(value):
    if not isinstance(value, str):
        fail("ROOT_RELOCATION_ROOT_INVALID")
    root = Path(value)
    if (not value or value != value.strip() or not root.is_absolute()
            or value.startswith("\\\\") or ".." in root.parts or root == Path(root.anchor)):
        fail("ROOT_RELOCATION_ROOT_INVALID")
    return root


def native_root(value):
    """An existing private native root; no alias, creation or ACL repair."""
    root = _plain_root(os.fspath(value))
    if not root.is_dir():
        fail("ROOT_RELOCATION_ROOT_UNAVAILABLE")
    with host.path_guard(root):
        info = root.stat()
        return {"path": str(root.resolve()), "volume": str(info.st_dev), "file_id": str(info.st_ino)}


def check_control_location(record, root):
    marker = validate(record["root_relocation"])
    bound = marker["source" if marker["role"] == "SOURCE" else "target"]
    actual = native_root(os.fspath(root))
    if (actual["volume"], actual["file_id"], host.path_key(actual["path"])) != (
            bound["volume"], bound["file_id"], host.path_key(bound["path"])):
        fail("ROOT_RELOCATION_WRITER_ROOT_CHANGED")
    return marker


def _root_shape(value):
    if (not isinstance(value, dict) or set(value) != {"path", "volume", "file_id"}
            or any(not isinstance(value[k], str) or not value[k] for k in value)):
        fail("ROOT_RELOCATION_ROOT_BINDING_INVALID")
    _plain_root(value["path"])
    if not value["volume"].isdigit() or not value["file_id"].isdigit():
        fail("ROOT_RELOCATION_ROOT_BINDING_INVALID")


def validate(marker):
    fields = {"version", "operation_id", "epoch", "role", "state", "source", "target",
              "source_control_sha256", "plan_sha256", "snapshot_sha256", "activation_sha256"}
    if not isinstance(marker, dict) or set(marker) != fields or marker["version"] != VERSION:
        fail("ROOT_RELOCATION_RECORD_INVALID")
    if (not isinstance(marker["operation_id"], str) or len(marker["operation_id"]) != 32
            or any(c not in "0123456789abcdef" for c in marker["operation_id"])
            or type(marker["epoch"]) is not int or not 1 <= marker["epoch"] <= 2147483647
            or (marker["role"], marker["state"]) not in STATES):
        fail("ROOT_RELOCATION_STATE_INVALID")
    from .artifact_verification import valid_digest
    if any(not valid_digest(marker[k]) for k in ("source_control_sha256", "plan_sha256")):
        fail("ROOT_RELOCATION_DIGEST_INVALID")
    if marker["snapshot_sha256"] is not None and not valid_digest(marker["snapshot_sha256"]):
        fail("ROOT_RELOCATION_DIGEST_INVALID")
    if marker["role"] == "TARGET" and marker["snapshot_sha256"] is None:
        fail("ROOT_RELOCATION_SNAPSHOT_REQUIRED")
    if (marker["state"] == "ACTIVE") != (marker["activation_sha256"] is not None):
        fail("ROOT_RELOCATION_ACTIVATION_BINDING_INVALID")
    if marker["activation_sha256"] is not None and not valid_digest(marker["activation_sha256"]):
        fail("ROOT_RELOCATION_DIGEST_INVALID")
    for key in ("source", "target"):
        _root_shape(marker[key])
    a, b = marker["source"], marker["target"]
    if (host.path_key(a["path"]) == host.path_key(b["path"])
            or (a["volume"], a["file_id"]) == (b["volume"], b["file_id"])):
        fail("ROOT_RELOCATION_ROOTS_NOT_DISTINCT")
    return marker


def require_writable(record):
    if isinstance(record, dict) and "root_relocation" in record:
        marker = validate(record["root_relocation"])
        if (marker["role"], marker["state"]) not in (("SOURCE", "ABORTED"), ("TARGET", "ACTIVE")):
            fail("ROOT_RELOCATION_WRITE_FENCED")
        if marker["state"] == "ACTIVE":
            validate_active_binding(record, materialize=False)
    return record


@contextmanager
def locked_roots(source, target, *, timeout=0):
    """One fixed order, native identities and real still-held root leases."""
    from . import installation as i
    before = [native_root(str(manager.root)) for manager in (source, target)]
    identities = [(row["volume"], row["file_id"]) for row in before]
    if identities[0] == identities[1]:
        fail("ROOT_RELOCATION_ROOTS_NOT_DISTINCT")
    for a, b in ((source.root, target.root), (target.root, source.root)):
        if Path(a).is_relative_to(Path(b)):
            fail("ROOT_RELOCATION_OVERLAPPING_CONTROL_ROOTS")
    order = sorted(zip((source, target), before),
                   key=lambda pair: (int(pair[1]["volume"]), int(pair[1]["file_id"]),
                                     host.path_key(pair[1]["path"])))
    with ExitStack() as guards:
        guards.enter_context(i.finalization.lifetime(source))
        for manager, _ in order:
            guards.enter_context(manager.locked(timeout=timeout))
        if [native_root(str(m.root)) for m in (source, target)] != before:
            fail("ROOT_RELOCATION_ROOT_IDENTITY_CHANGED")
        if any(i._owned_control_lock(m.root) is None for m in (source, target)):
            fail("ROOT_RELOCATION_BOTH_LOCKS_REQUIRED")
        yield


_canonical_evidence_lock = threading.Lock()
_canonical_evidence_digests = set()  # (len(raw), raw_sha256) proven canonical JSON


def _bounded_json(path, limit):
    if not path.is_file() or path.stat().st_size > limit:
        fail("ROOT_RELOCATION_EVIDENCE_SIZE_OR_ABSENCE")
    with host.dependency_file_guard(path):
        raw = path.read_bytes()
    if len(raw) > limit:
        fail("ROOT_RELOCATION_EVIDENCE_SIZE_OR_ABSENCE")
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        from .installation import InstallationError
        raise InstallationError("ROOT_RELOCATION_EVIDENCE_INVALID") from exc
    sig = (len(raw), digest(raw))
    with _canonical_evidence_lock:
        proven = sig in _canonical_evidence_digests
    if not proven:
        if encoded(value) != raw:
            fail("ROOT_RELOCATION_EVIDENCE_NONCANONICAL")
        with _canonical_evidence_lock:
            if len(_canonical_evidence_digests) >= 32:
                _canonical_evidence_digests.clear()
            _canonical_evidence_digests.add(sig)
    return value, raw


def operation_directory(marker):
    validate(marker)
    return Path(marker["target"]["path"]) / "root-relocation" / marker["operation_id"]


def _plan_file_stat(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _validate_plan_structure(marker, plan, image):
    fields = {"version", "operation_id", "epoch", "source", "target", "source_control_sha256", "components",
              "target_roots", "target_selection", "target_generation", "task_xml", "historical_roots"}
    if not isinstance(plan, dict) or set(plan) != fields or plan["version"] != PLAN_VERSION:
        fail("ROOT_RELOCATION_PLAN_INVALID")
    for key in ("operation_id", "epoch", "source", "target", "source_control_sha256"):
        if plan[key] != marker[key]:
            fail("ROOT_RELOCATION_PLAN_BINDING_CHANGED")
    for key in ("source", "target"):
        if key == "source" and marker["state"] == "ACTIVE":
            continue
        if native_root(plan[key]["path"]) != plan[key]:
            fail("ROOT_RELOCATION_ROOT_IDENTITY_CHANGED")
    components = plan["components"]
    if not isinstance(components, list) or not 1 <= len(components) <= 16:
        fail("ROOT_RELOCATION_COMPONENT_SET_INVALID")
    roles = []
    for item in components:
        if not isinstance(item, dict) or set(item) != {"role", "source", "target"}:
            fail("ROOT_RELOCATION_COMPONENT_SET_INVALID")
        if item["role"] not in ("canonical", "operational", "readmodel", "configuration", "data"):
            fail("ROOT_RELOCATION_COMPONENT_SET_INVALID")
        roles.append(item["role"])
        for key in ("source", "target"):
            _plain_root(item[key])
    if len(set(roles)) != len(roles):
        fail("ROOT_RELOCATION_COMPONENT_SET_INVALID")
    for key in ("source", "target"):
        paths = [Path(item[key]) for item in components]
        for n, path in enumerate(paths):
            for other in paths[n + 1:]:
                if path.is_relative_to(other) or other.is_relative_to(path):
                    fail("ROOT_RELOCATION_COMPONENT_OVERLAP")
        for path in paths:
            for control in (Path(plan["source"]["path"]), Path(plan["target"]["path"])):
                if control.is_relative_to(path) or path.is_relative_to(control):
                    fail("ROOT_RELOCATION_COMPONENT_CONTROL_OVERLAP")
    # Coverage is derived from the real source layout, never supplied PASS flags.
    from . import installation as i
    i.validate_control_record_structure(image)
    i.validate_guard(image)
    if components != _components(image, plan["target_roots"]):
        fail("ROOT_RELOCATION_COMPONENT_MAPPING_CHANGED")
    carrier = Path(plan["target"]["path"]) / "artifacts" / image["current"]["artifact"]["archive_sha256"]
    if any(host.path_key(plan["target_roots"][key]) != host.path_key(carrier)
           for key in ("install_root", "resource_root")):
        fail("ROOT_RELOCATION_TARGET_CARRIER_OUTSIDE_CONTROL")
    roots = i._roots(image["current"])
    expected = {roots.data_root / "canonical-main", roots.runtime_root,
                roots.config_root, roots.data_root / "readmodel"}
    declared = [Path(item["source"]) for item in components]
    if any(not any(path == root or path.is_relative_to(root) for root in declared) for path in expected):
        fail("ROOT_RELOCATION_STATE_COVERAGE_INCOMPLETE")
    i.validate_selection(plan["target_selection"])
    i.generations.validate_host_contract(plan["target_generation"])
    if (plan["target_selection"]["roots"] != plan["target_roots"]
            or plan["target_selection"]["artifact"] != image["current"]["artifact"]
            or plan["target_generation"]["artifact_contract"] != image["guard"]["generation"]["artifact_contract"]
            or plan["target_selection"]["layout"] != image["current"]["layout"]):
        fail("ROOT_RELOCATION_TARGET_BLUEPRINT_CHANGED")
    expected_target = copy.deepcopy(image["current"])
    expected_target["roots"] = plan["target_roots"]
    expected_target["selection_id"] = digest((marker["operation_id"] + ":target").encode())[:32]
    expected_target["task_identity"] = plan["target_generation"]["tasks"]["gateway"]["identity"]
    if expected_target != plan["target_selection"]:
        fail("ROOT_RELOCATION_TARGET_BLUEPRINT_CHANGED")


@rv.bind_relocation_reader
def load_plan(scoped_entries):
    proven_plans = set()
    proof_lock = threading.Lock()

    def read(marker, *, materialize=True):
        directory = operation_directory(marker)
        plan_path = directory / "plan.json"
        image_path = directory / "source-control.json"
        cache = scoped_entries() if marker.get("state") == "ACTIVE" else None
        cache_key = None
        if cache is not None:
            plan_stat = _plan_file_stat(plan_path)
            image_stat = _plan_file_stat(image_path)
            if plan_stat is not None and image_stat is not None:
                target_id = native_root(marker["target"]["path"])
                cache_key = (
                    encoded(marker),
                    plan_stat,
                    image_stat,
                    encoded(target_id),
                    rv._dependencies(),
                )
                cached = cache.get(cache_key)
                if cached is not None:
                    if materialize:
                        return json.loads(cached[0]), json.loads(cached[1])
                    return
        plan, raw = _bounded_json(plan_path, MAX_PLAN_BYTES)
        if digest(raw) != marker["plan_sha256"]:
            fail("ROOT_RELOCATION_PLAN_CHANGED")
        image_path = directory / "source-control.json"
        image, image_raw = _bounded_json(image_path, 16 * 1024 * 1024)
        if digest(image_raw) != marker["source_control_sha256"]:
            fail("ROOT_RELOCATION_SOURCE_IMAGE_CHANGED")
        proof_key = None
        proven = False
        if marker["state"] == "ACTIVE":
            target_id = native_root(marker["target"]["path"])
            if target_id != marker["target"]:
                fail("ROOT_RELOCATION_ROOT_IDENTITY_CHANGED")
            proof_key = (
                encoded(marker),
                marker["plan_sha256"],
                marker["source_control_sha256"],
                encoded(target_id),
                rv._dependencies(),
            )
            with proof_lock:
                proven = proof_key in proven_plans
        if proven:
            rv._physical(image)
        else:
            _validate_plan_structure(marker, plan, image)
            if proof_key is not None and rv._dependencies() == proof_key[4]:
                with proof_lock:
                    if len(proven_plans) >= 16:
                        proven_plans.clear()
                    proven_plans.add(proof_key)
        if (cache is not None and cache_key is not None and len(cache) < 8
                and _plan_file_stat(plan_path) == cache_key[1]
                and _plan_file_stat(image_path) == cache_key[2]
                and rv._dependencies() == cache_key[4]):
            # Callers own the parsed values they receive. The ledger retains immutable bytes.
            cache[cache_key] = (raw, image_raw)
        if materialize:
            return plan, image

    return read


def inventory(root, *, max_entries=MAX_ENTRIES):
    """Exact files and empty directories, native identities and change epochs."""
    root = _plain_root(os.fspath(root))
    native_root(str(root))
    rows = []
    pending = [root]
    with host.path_guard(root):
        while pending:
            parent = pending.pop()
            with os.scandir(parent) as children:
                entries = sorted(children, key=lambda x: x.name.casefold())
            for entry in entries:
                if len(rows) >= max_entries:
                    fail("ROOT_RELOCATION_SNAPSHOT_MEMBER_LIMIT")
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                if info.st_file_attributes & 0x400 or info.st_nlink > 1 and not entry.is_dir(follow_symlinks=False):
                    fail("ROOT_RELOCATION_SNAPSHOT_LINK_REJECTED")
                directory = entry.is_dir(follow_symlinks=False)
                if entry.name in ("incarnation.json", "controller-child.json", "launch-intent.json",
                                  "tunnel-generation.json", "console.pid"):
                    fail("ROOT_RELOCATION_LIVE_INCARNATION_IN_SNAPSHOT")
                with host.path_guard(path.parent):
                    host.assert_no_alternate_streams(path)
                    if directory:
                        with host.path_guard(path):
                            identity = host.monotonic_file_identity(path, directory=True)
                        pending.append(path)
                        sha, size = None, 0
                    else:
                        with host.dependency_file_guard(path):
                            identity = host.monotonic_file_identity(path)
                            sha = hashlib.sha256()
                            with path.open("rb") as stream:
                                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                    sha.update(chunk)
                            sha, size = sha.hexdigest(), info.st_size
                rows.append({"path": path.relative_to(root).as_posix(), "directory": directory,
                             "bytes": size, "sha256": sha, "native": identity})
    return sorted(rows, key=lambda row: row["path"])


def verify_ledger_pair(root):
    """A valid existing nonempty genesis is accepted; never open/reinitialize DB."""
    from .submission_identity import VERSION as LEDGER_VERSION
    database = Path(root) / "producer-operations.sqlite3"
    witness = Path(root) / "producer-operations.initialized"
    if database.exists() != witness.exists():
        fail("ROOT_RELOCATION_PRODUCER_LEDGER_INCOMPLETE")
    if database.exists():
        with host.dependency_file_guard(database), host.dependency_file_guard(witness):
            with database.open("rb") as stream:
                header = stream.read(16)
            if header != b"SQLite format 3\x00" or witness.read_bytes() != LEDGER_VERSION.encode("ascii"):
                fail("ROOT_RELOCATION_PRODUCER_LEDGER_INVALID")
    elif any(Path(root).glob("producer-operations.sqlite3-*")):
        fail("ROOT_RELOCATION_PRODUCER_LEDGER_INCOMPLETE")
    return "EXISTING_PAIR" if database.exists() else "ABSENT_PAIR_NO_INITIALIZATION"


def _without_native(rows):
    return [{k: v for k, v in row.items() if k != "native"} for row in rows]


def verify_snapshot(marker, *, require_source=True):
    plan, _ = load_plan(marker)
    snapshot, raw = _bounded_json(operation_directory(marker) / "snapshot.json", MAX_SNAPSHOT_BYTES)
    if (marker["snapshot_sha256"] != digest(raw) or not isinstance(snapshot, dict)
            or set(snapshot) != {"version", "plan_sha256", "components"}
            or snapshot["version"] != SNAPSHOT_VERSION or snapshot["plan_sha256"] != marker["plan_sha256"]
            or not isinstance(snapshot["components"], list)
            or len(snapshot["components"]) != len(plan["components"])):
        fail("ROOT_RELOCATION_SNAPSHOT_BINDING_INVALID")
    for item, actual in zip(plan["components"], snapshot["components"]):
        if (not isinstance(actual, dict) or set(actual) != {"role", "source_root", "target_root", "source", "target"}
                or actual["role"] != item["role"]):
            fail("ROOT_RELOCATION_SNAPSHOT_BINDING_INVALID")
        target = inventory(item["target"])
        if native_root(item["target"]) != actual["target_root"]:
            fail("ROOT_RELOCATION_SNAPSHOT_ROOT_CHANGED")
        if target != actual["target"] or _without_native(actual["source"]) != _without_native(target):
            fail("ROOT_RELOCATION_SNAPSHOT_CHANGED")
        if require_source and (inventory(item["source"]) != actual["source"]
                               or native_root(item["source"]) != actual["source_root"]):
            fail("ROOT_RELOCATION_SNAPSHOT_CHANGED")
        if item["role"] in ("operational", "data"):
            if require_source: verify_ledger_pair(item["source"])
            verify_ledger_pair(item["target"])
    return snapshot


def transition(intent, before, after):
    if not isinstance(intent, Intent):
        fail("WRITE_INTENT_UNKNOWN")
    marker = validate(after.get("root_relocation"))
    if intent == Intent.SOURCE_FENCE:
        if before is None or "root_relocation" in before or marker["role"] != "SOURCE" or marker["state"] != "FENCED":
            fail("ROOT_RELOCATION_TRANSITION_INVALID")
        from . import installation as i, restart_policy as restart
        if DRAIN_KEY in before:
            drained, _, _ = _check_drain_image(before, stage="COLD")
            if any(drained[k] != marker[k] for k in ("operation_id", "source", "target")):
                fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
        else:
            i.upgrade.supported_source(before, marker["source"]["path"])
        expected = copy.deepcopy(before)
        expected["root_relocation"] = marker
        expected["guard"]["mode"] = "WRITE_BLOCKED"
        expected["guard"]["revision"] += 1
        if "restart_policy" in before:
            expected["restart_policy"] = restart.revoked(before, "LEGACY_CONTROL_TRANSITION")
        if marker["snapshot_sha256"] is not None:
            fail("ROOT_RELOCATION_TRANSITION_INVALID")
    elif intent == Intent.TARGET_PREPARE:
        if before is not None or marker["role"] != "TARGET" or marker["state"] != "PREPARED":
            fail("ROOT_RELOCATION_TRANSITION_INVALID")
        _, image = load_plan(marker)
        source = copy.deepcopy(image)
        source_marker = dict(marker, role="SOURCE", state="FENCED", snapshot_sha256=None)
        source["root_relocation"] = source_marker
        source["guard"]["mode"] = "WRITE_BLOCKED"
        source["guard"]["revision"] += 1
        from . import restart_policy as restart
        if "restart_policy" in image:
            source["restart_policy"] = restart.revoked(image, "LEGACY_CONTROL_TRANSITION")
        expected = dict(source, root_relocation=marker)
    elif intent == Intent.SOURCE_ABORT:
        previous = validate((before or {}).get("root_relocation"))
        if (previous["role"], previous["state"]) != ("SOURCE", "FENCED"):
            fail("ROOT_RELOCATION_ABORT_NOT_AVAILABLE")
        expected = copy.deepcopy(before)
        expected["root_relocation"]["state"] = "ABORTED"
        expected["guard"]["mode"] = "WRITE_BLOCKED" if DRAIN_KEY in before else "V2_WRITABLE"
        expected["guard"]["revision"] += 1
    elif intent == Intent.TARGET_ACTIVATE:
        previous = validate((before or {}).get("root_relocation"))
        if (previous["role"], previous["state"]) != ("TARGET", "PREPARED"):
            fail("ROOT_RELOCATION_TRANSITION_INVALID")
        plan, image = load_plan(previous)
        expected = activation_image(before, plan, image)
    elif intent == Intent.FORWARD_RECOVERY:
        if marker["role"] != "TARGET" or marker["state"] != "ACTIVE":
            fail("ROOT_RELOCATION_FORWARD_ONLY")
        expected = before
    else:
        fail("ROOT_RELOCATION_TRANSITION_INVALID")
    if after != expected:
        fail("ROOT_RELOCATION_TRANSITION_INVALID")
    return True


def writer_proof(manager, before, after, intent):
    from . import installation as i
    marker = validate(after["root_relocation"])
    plan, image = load_plan(marker)
    if image["owner_sid"] != host.current_sid() or after["owner_sid"] != image["owner_sid"]:
        fail("ROOT_RELOCATION_OWNER_CHANGED")
    if intent == Intent.FORWARD_RECOVERY:
        if i._owned_control_lock(manager.root) is None or native_root(str(manager.root)) != plan["target"]:
            fail("ROOT_RELOCATION_BOTH_LOCKS_REQUIRED")
        with historical_context(manager) as context:
            _prove_history(manager, image, context)
        return
    for key in ("source", "target"):
        if i._owned_control_lock(plan[key]["path"]) is None:
            fail("ROOT_RELOCATION_BOTH_LOCKS_REQUIRED")
    expected_root = plan["target" if intent in (Intent.TARGET_PREPARE, Intent.TARGET_ACTIVATE) else "source"]
    if native_root(str(manager.root)) != expected_root:
        fail("ROOT_RELOCATION_WRITER_ROOT_CHANGED")
    if intent == Intent.SOURCE_FENCE:
        i.finalization.require_lease(manager)
        if digest((manager.root / i.RECORD).read_bytes()) != marker["source_control_sha256"] or before != image:
            fail("ROOT_RELOCATION_SOURCE_IMAGE_CHANGED")
        target_manager = i.Installation(Path(plan["target"]["path"]), scheduler=manager.scheduler)
        if DRAIN_KEY in image:
            _drained_source(manager, image, operation_id=marker["operation_id"], target=target_manager)
        selection, generation, xml = _target_blueprint(manager, target_manager, image,
            plan["target_roots"], marker["operation_id"])
        if (selection, generation, xml) != (plan["target_selection"], plan["target_generation"], plan["task_xml"]):
            fail("ROOT_RELOCATION_TARGET_BLUEPRINT_CHANGED")
        # A source-only lab binding is an explicit fixture domain, never a
        # production carrier qualifier. Real callers must run the selected image.
        from . import owner_forward_permit as permits
        lab = permits.source_lab_environment()
        if lab is not None:
            lab.validate(manager.root, module_file=__file__)
            lab.validate(plan["target"]["path"], module_file=__file__)
        else:
            selected = Path(image["current"]["roots"]["install_root"])
            if host.path_key(sys.executable) != host.path_key(selected / "python.exe"):
                fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")
            manifest = i.artifacts.verify_directory(selected,
                manifest_sha256=image["current"]["artifact"]["manifest_sha256"])
            paths = manifest.get("application_paths", [])
            if "console/console_runtime/root_relocation.py" not in paths:
                fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")
            if Path(__file__).read_bytes() != (selected / "console/console_runtime/root_relocation.py").read_bytes():
                fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")
        _prove_history(manager, image)
        i.upgrade.assert_retired(manager, image, {"schema": i.upgrade.CARD_VERSION, "source_record": image})
    else:
        source_record = i.read_record(Path(plan["source"]["path"]) / i.RECORD)
        sm = validate((source_record or {}).get("root_relocation"))
        if (sm["role"], sm["state"]) != ("SOURCE", "FENCED"):
            fail("ROOT_RELOCATION_SOURCE_NOT_FENCED")
        source_binding = {k: v for k, v in sm.items() if k not in ("role", "state", "snapshot_sha256", "activation_sha256")}
        if source_binding != {k: v for k, v in marker.items() if k not in ("role", "state", "snapshot_sha256", "activation_sha256")}:
            fail("ROOT_RELOCATION_OPERATION_CHANGED")
        if intent == Intent.TARGET_PREPARE:
            verify_snapshot(marker)
        elif intent == Intent.TARGET_ACTIVATE:
            verify_snapshot(before["root_relocation"], require_source=False)
            _verify_target_carrier(manager, plan, image)
            _verify_target_tasks(manager, plan)
            # The source's persisted fence is re-read under its real root lock.
            # A late old entry cannot be accepted merely because Task is stopped.
            source_manager = i.Installation(Path(plan["source"]["path"]), scheduler=manager.scheduler)
            source_manager._assert_no_runtime_owner()
            with historical_context(manager) as context:
                _prove_history(manager, image, context)
            binding, raw = _bounded_json(operation_directory(marker) / "activation.json", MAX_PLAN_BYTES)
            if binding != activation_binding(before, plan, image) or digest(raw) != marker["activation_sha256"]:
                fail("ROOT_RELOCATION_ACTIVATION_BINDING_INVALID")
        elif intent == Intent.SOURCE_ABORT:
            target_path = Path(plan["target"]["path"]) / i.RECORD
            target = i.read_record(target_path)
            if target is None:
                # Absence is not no-effect evidence if any target data exists.
                if any(os.path.lexists(item["target"]) and inventory(item["target"]) for item in plan["components"]):
                    fail("ROOT_RELOCATION_NO_EFFECT_UNPROVEN")
            else:
                tm = validate(target.get("root_relocation"))
                if (tm["role"], tm["state"]) != ("TARGET", "PREPARED") or any(tm[k] != sm[k] for k in source_binding):
                    fail("ROOT_RELOCATION_NO_EFFECT_UNPROVEN")
                verify_snapshot(tm)
                expected_target = copy.deepcopy(source_record)
                expected_target["root_relocation"] = tm
                if target != expected_target:
                    fail("ROOT_RELOCATION_NO_EFFECT_UNPROVEN")


def requires_lifetime(record):
    if not record or not record.get("current"):
        return False
    if "root_relocation" in record:
        return True
    selected = record.get("current") or {}
    directory = (selected.get("roots") or {}).get("install_root")
    if not directory:
        return False
    directory = Path(directory)
    manifest_path = directory / "runtime-manifest.json"
    member = "console/console_runtime/root_relocation.py"
    if not manifest_path.is_file() or not (directory / member).is_file():
        return False
    # A source checkout's untracked helper is not a selected capable artifact.
    from . import installation as i
    with host.dependency_file_guard(manifest_path):
        with manifest_path.open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            fail("ROOT_RELOCATION_CARRIER_MANIFEST_TOO_LARGE")
        manifest, _files = i.artifacts.parse_manifest(raw, selected["artifact"]["manifest_sha256"])
    return member in manifest.get("application_paths", [])


def bind_native_temporary_roots(*, control_root=None, management_root=None):
    """Routing before COM, never launch/policy/Canonical authority.

    Only a real ACTIVE target control or the explicit management realm opts in.
    Existing qualified temp roots on that volume are retained; inherited C temp
    does not redirect a relocated native process back to its previous volume.
    """
    from .paths import validate_producer_environment, _bind_process_temporary_roots

    def temporary_root(value):
        # A standalone Scheduler observer loads only console/. Native cache
        # routing must not import Installation or its Canonical/runtime graph.
        root = host._management_cache_root(value)
        with host.path_guard(root):
            info = root.stat()
            return {"path": str(root.resolve()), "volume": str(info.st_dev), "file_id": str(info.st_ino)}

    if management_root is not None:
        anchor = temporary_root(os.fspath(management_root))
    elif control_root is not None:
        from . import installation as i
        image = i.read_record(Path(control_root) / i.RECORD)
        marker = (image or {}).get("root_relocation") or {}
        if (marker.get("role"), marker.get("state")) != ("TARGET", "ACTIVE"):
            return None
        record = i.Installation(control_root, scheduler=object()).read()
        check_control_location(record, control_root)
        validate_active_binding(record, materialize=False)
        anchor = native_root(os.fspath(control_root))
    else:
        return None
    if os.environ.get("EMH_EXPLICIT_PRODUCER_ROOTS") == "1":
        scope_name = "EMH_CONTROL_ROOT" if control_root is not None else "EMH_MANAGEMENT_CACHE_ROOT"
        declared = os.environ.get(scope_name)
        if declared is not None and host.path_key(declared) != host.path_key(anchor["path"]):
            fail("ROOT_RELOCATION_EXPLICIT_PRODUCER_SCOPE_MISMATCH")
        roots = validate_producer_environment()
        return {"TEMP": str(roots["TEMP"]), "TMP": str(roots["TMP"])}
    try:
        proposed = [temporary_root(os.environ[name]) for name in ("TEMP", "TMP")]
        if any(item["volume"] != anchor["volume"] for item in proposed):
            raise ValueError("INHERITED_TEMP_ON_PREVIOUS_VOLUME")
        temporary, alternate = (Path(item["path"]) for item in proposed)
    except (KeyError, TypeError, ValueError, OSError, host.WindowsInstallationError):
        temporary = Path(anchor["path"]) / "producer-temp"
        with host.path_guard(anchor["path"]):
            if not os.path.lexists(temporary):
                host.protect_new_directory(temporary)
            temporary_root(str(temporary))
        alternate = temporary
    _bind_process_temporary_roots(temporary, alternate)
    return {"TEMP": str(temporary), "TMP": str(alternate)}


_receipt_ingress = contextvars.ContextVar("emh_ordinary_receipt_ingress", default=None)


def require_original_ingress(manager, current):
    """An ingress snapshot can reject drift. It never grants a write."""
    from . import installation as i
    original = _receipt_ingress.get()
    if original is not None and original != (
            i._execution_identity(), host.path_key(manager.root), digest(encoded(current))):
        fail("PRODUCTION_CONTROL_CHANGED")


@contextmanager
def business_scope(manager, *, ingress_record=None, mutation_record=None):
    """Drain capable formal writers before fencing; reuse only a real own lease."""
    from . import installation as i
    if ingress_record is None:
        record = manager.read()
        if not requires_lifetime(record):
            yield
            return
    else:
        # This snapshot only selects the mandatory lease. Admission always
        # reads the authoritative record again while that lease is held.
        record = ingress_record
        marker = record.get("root_relocation") or {}
        if (marker.get("role"), marker.get("state")) != ("TARGET", "ACTIVE") or record.get("pending") is not None:
            fail("PRODUCTION_CONTROL_CHANGED")
    if not isinstance(getattr(manager, "root", None), Path) or not manager.root.is_dir():
        fail("ROOT_RELOCATION_CONTROL_CONTEXT_REQUIRED")
    observer = manager
    if (record.get("root_relocation") or {}).get("state") == "ACTIVE" and type(manager.scheduler) is object:
        from . import owner_forward_permit as permits
        laboratory = permits.source_lab_environment()
        if laboratory is None:
            observer = i.Installation(manager.root)
        else:
            laboratory.validate(manager.root, module_file=__file__)
    stage = nullcontext
    if ingress_record is not None and mutation_record is None and os.environ.get("EMH_PIPELINE_TELEMETRY") == "1":
        from .bootstrap import receipt_admission_stage as stage

    def admit(fresh):
        i.require_no_migration_intent(fresh)
        if ingress_record is not None and fresh != ingress_record:
            fail("PRODUCTION_CONTROL_CHANGED")
        if (fresh.get("root_relocation") or {}).get("state") == "ACTIVE":
            check_control_location(fresh, manager.root)
            validate_active_binding(fresh, materialize=False)
            if fresh["guard"]["mode"] != "V2_WRITABLE":
                fail("ROOT_RELOCATION_BUSINESS_WRITE_NOT_READY")
            if i.upgrade.own_pending(fresh):
                upgrade = i.upgrade.validate(fresh)
                if upgrade["stage"] == "ADMISSION_OPEN":
                    # This outer lifetime is not write authority. The original
                    # Gateway must still bind its exact audit/request attempt.
                    i.upgrade.request_gate(fresh)
                elif upgrade["stage"] == "ATTEMPT_BOUND":
                    # Entry observes the exact attempt; only the public mutation
                    # boundary can admit a later Candidate change.
                    context = i._observe_first_write_context(fresh["guard"]["production"]["path"])
                    if not context or not context.get("first_write"):
                        fail("ROOT_RELOCATION_UPGRADE_EXACT_ATTEMPT_REQUIRED")
                else:
                    fail("ROOT_RELOCATION_BUSINESS_WRITE_NOT_READY")
                i.upgrade.require_runtime(observer, fresh, converged=True)
                return
            if fresh["pending"] is not None:
                fail("ROOT_RELOCATION_BUSINESS_WRITE_NOT_READY")
            if "restart_policy" in fresh:
                i.restart.require_policy(fresh, manager.root)
            with stage("generation"):
                status = observer.production_generation_status(fresh)
            if not i.generations.ordinary_generation_allowed(fresh["guard"]["generation"], status):
                error = i.InstallationError("ROOT_RELOCATION_BUSINESS_GENERATION_NOT_CONVERGED")
                error.generation_status = status
                raise error
    lease = i.finalization._LEASE.get()
    own = (lease and lease[0].held and lease[1] == i._execution_identity()
           and host.path_key(lease[0].data_dir) == host.path_key(manager.root / "first-write-scope"))
    with ExitStack() as stack:
        if not own:
            stack.enter_context(i.finalization.lifetime(manager))
        locked_record = None
        if mutation_record is not None:
            # Use the bytes read inside the native Owner mutex for both the
            # original-ingress comparison and the immediately following admission.
            # Standalone entry and special states retain their own fresh read.
            locked_record = stack.enter_context(i._ordinary_receipt_control_fence(manager, mutation_record))
        with stage("control_and_admit"):
            if locked_record is None:
                with stage("authoritative_read"):
                    locked_record = manager.read()
            admit(locked_record)
        if ingress_record is not None:
            original = (i._execution_identity(), host.path_key(manager.root),
                        digest(encoded(ingress_record)))
            token = _receipt_ingress.set(original)
            stack.callback(_receipt_ingress.reset, token)
        yield


class RelocationEntryPermit:
    """Attach console/tunnel to one completed, actual retained start lifetime.

    No controller start, policy enrol, recovery, monitor or process termination.
    A process without the coherent completed start has no admission here.
    """
    initial = False

    def __init__(self, manager, record, role):
        if role not in ("console", "tunnel") or "restart_policy" in record:
            fail("ROOT_RELOCATION_ENTRY_CONTEXT_INVALID")
        check_control_location(record, manager.root)
        validate_active_binding(record, materialize=False)
        from . import owner_forward_permit as permits
        laboratory = permits.source_lab_environment()
        if laboratory is not None:
            laboratory.validate(manager.root, module_file=__file__)
        elif Path(__file__).resolve().parents[2] != Path(record["current"]["roots"]["install_root"]).resolve():
            fail("ROOT_RELOCATION_ENTRY_CARRIER_MISMATCH")
        self.manager, self.role = manager, role
        self.root_binding = copy.deepcopy(record["root_relocation"])
        self.relocation_operation_id = self.root_binding["operation_id"]
        self.relocation_epoch = self.root_binding["epoch"]
        self.static_binding = self._static(record)
        self.start_operation_id = None
        self.incarnation = None
        self.controller_identity = self.child_identity = None
        self.policy_pin = None
        self.sealed = False
        self._controller_handle = self._child_handle = None
        self._role_handle = host.ProcessHandle(os.getpid())
        self.role_identity = self._role_handle.identity()

    def _static(self, record):
        return {"root": native_root(str(self.manager.root)) if hasattr(self, "manager") else None,
                "move": digest(encoded(record["root_relocation"])), "owner": record["owner_sid"],
                "selection": digest(encoded(record["current"])),
                "controller": digest(encoded(record["guard"]["controller"])),
                "generation": digest(encoded(record["guard"]["generation"]))}

    def _current(self):
        from . import installation as i
        from .same_selection_recovery import role_identity
        record = self.manager.read()
        check_control_location(record, self.manager.root)
        validate_active_binding(record, materialize=False)
        if self._static(record) != self.static_binding or record["owner_sid"] != host.current_sid():
            fail("ROOT_RELOCATION_ENTRY_BINDING_CHANGED")
        pending = record["pending"]
        if pending is not None:
            if (self.sealed or not isinstance(pending, dict) or pending.get("kind") != "start"
                    or pending.get("target") != record["current"] or pending.get("before") != record["current"]
                    or pending["id"] == self.relocation_operation_id
                    or self.start_operation_id not in (None, pending["id"])):
                fail("ROOT_RELOCATION_ENTRY_OTHER_PENDING")
            self.start_operation_id = pending["id"]
        if record["guard"]["mode"] not in (("V2_WRITABLE",) if self.sealed else ("WRITE_BLOCKED", "V2_WRITABLE")):
            fail("ROOT_RELOCATION_ENTRY_NOT_WRITABLE")
        if "restart_policy" in record:
            if not self.sealed:
                fail("ROOT_RELOCATION_ENTRY_POLICY_HANDOVER_REQUIRED")
            policy = i.restart.require_policy(record, self.manager.root)
            pin = (policy["policy_id"], policy["epoch"], digest(encoded(policy["binding"])))
            if self.policy_pin is None:
                self.policy_pin = pin
            elif self.policy_pin != pin:
                fail("ROOT_RELOCATION_ENTRY_POLICY_CHANGED")
        elif self.policy_pin is not None:
            fail("ROOT_RELOCATION_ENTRY_POLICY_DISAPPEARED")
        if (self._role_handle.exited() or self._role_handle.identity() != self.role_identity
                or self.role_identity["pid"] != os.getpid() or self.role_identity["owner_sid"] != record["owner_sid"]
                or host.path_key(self.role_identity["executable"]) != host.path_key(
                    Path(record["current"]["roots"]["install_root"]) / "pythonw.exe")):
            fail("ROOT_RELOCATION_ENTRY_ROLE_IDENTITY_CHANGED")
        role_identity(self.manager, record, self.role)
        task = self.manager.scheduler.observe(record["guard"]["generation"]["tasks"][self.role]["name"])
        if task.get("state") != 4:
            fail("ROOT_RELOCATION_ENTRY_ROLE_NOT_RUNNING")
        return record

    def _runtime(self, record):
        from . import installation as i
        runtime = i.read_lifecycle_record(self.manager.root / i.RUNTIME_RECORD_V2)
        intent = i.read_lifecycle_record(self.manager.root / i.LAUNCH_INTENT)
        if not runtime or not intent:
            if self.sealed or record["pending"] is None:
                fail("ROOT_RELOCATION_ENTRY_EXACT_START_REQUIRED")
            return None
        if (not i.launch_matches(intent, runtime, record, self.manager.root)
                or intent["operation_id"] == self.relocation_operation_id
                or self.start_operation_id not in (None, intent["operation_id"])):
            fail("ROOT_RELOCATION_ENTRY_LAUNCH_CHANGED")
        if intent["status"] != "LAUNCH_COMPLETE" or record["pending"] is not None:
            if self.sealed: fail("ROOT_RELOCATION_ENTRY_LAUNCH_CHANGED")
            return None
        if record["guard"]["mode"] != "V2_WRITABLE":
            fail("ROOT_RELOCATION_ENTRY_NOT_WRITABLE")
        if self.sealed and (runtime["incarnation"] != self.incarnation
                or runtime["controller"] != self.controller_identity
                or runtime["application"] != self.child_identity):
            fail("ROOT_RELOCATION_ENTRY_INSTANCE_CHANGED")
        if self.manager.observe_v2(record).get("status") != "RUNNING":
            fail("ROOT_RELOCATION_ENTRY_CONTROLLER_NOT_RETAINED")
        if self.sealed:
            if (self._controller_handle.exited() or self._child_handle.exited()
                    or self._controller_handle.identity() != self.controller_identity
                    or self._child_handle.identity() != self.child_identity):
                fail("ROOT_RELOCATION_ENTRY_INSTANCE_CHANGED")
        return runtime, intent

    def check(self):
        if not self.sealed:
            fail("ROOT_RELOCATION_ENTRY_NOT_SEALED")
        record = self._current()
        self._runtime(record)
        return record

    @contextmanager
    def guarded(self):
        with self.manager.locked(timeout=10):
            yield self.check()

    def wait(self, timeout=60):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
            fail("ROOT_RELOCATION_ENTRY_WAIT_INVALID")
        deadline = time.monotonic() + min(timeout, 60)
        while True:
            with self.manager.locked(timeout=min(10, max(0, deadline - time.monotonic()))):
                record = self._current()
                observed = self._runtime(record)
                ready = observed is not None
                if ready and self.role == "tunnel":
                    binding = record["guard"]["generation"]["tasks"]["console"]
                    console = self.manager.scheduler.observe(binding["name"])
                    ready = bool(console and console["identity"] == binding["identity"]
                        and console.get("enabled") is True and console.get("state") == 4
                        and len(console.get("instances", [])) == 1)
                    if ready:
                        with host.ProcessHandle(console["instances"][0]["engine_pid"]) as process:
                            identity = process.identity()
                            details = host.process_details(process.pid)
                            ready = (not process.exited() and identity["owner_sid"] == record["owner_sid"]
                                and len(console.get("actions", [])) == 1
                                and host.path_key(identity["executable"]) == host.path_key(console["actions"][0]["path"])
                                and i_argv_matches(details["argv"], [console["actions"][0]["path"], *console["actions"][0]["arguments"]]))
                if ready:
                    runtime, intent = observed
                    controller = host.ProcessHandle(runtime["controller"]["pid"])
                    child = None
                    try:
                        child = host.ProcessHandle(runtime["application"]["pid"])
                        if (controller.exited() or child.exited() or controller.identity() != runtime["controller"]
                                or child.identity() != runtime["application"]
                                or any(value["owner_sid"] != record["owner_sid"]
                                       for value in (controller.identity(), child.identity()))):
                            fail("ROOT_RELOCATION_ENTRY_INSTANCE_CHANGED")
                        self._controller_handle, self._child_handle = controller, child
                        self.start_operation_id, self.incarnation = intent["operation_id"], runtime["incarnation"]
                        self.controller_identity, self.child_identity = copy.deepcopy(runtime["controller"]), copy.deepcopy(runtime["application"])
                        self.sealed = True
                        self.check()
                        return self
                    except BaseException:
                        controller.close()
                        if child is not None: child.close()
                        self._controller_handle = self._child_handle = None
                        self.sealed = False
                        raise
            if time.monotonic() >= deadline:
                fail("ROOT_RELOCATION_ENTRY_TIMEOUT")
            time.sleep(min(.1, max(0, deadline - time.monotonic())))

    def close(self):
        for handle in (self._child_handle, self._controller_handle, self._role_handle):
            if handle is not None: handle.close()
        self._child_handle = self._controller_handle = self._role_handle = None
        self.sealed = False


def i_argv_matches(actual, expected):
    from .installation import _argv_matches
    return _argv_matches(actual, expected)


def admit_relocation_entry(manager, record, role, *, timeout=60):
    permit = RelocationEntryPermit(manager, record, role)
    try:
        return permit.wait(timeout)
    except BaseException:
        permit.close()
        raise


def guard_write_routes(app, manager):
    """Keep each real Console handler's lifetime in its executing task/thread."""
    from fastapi.routing import APIRoute
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.methods - {"GET", "HEAD", "OPTIONS"}:
            continue
        original = route.dependant.call
        if inspect.iscoroutinefunction(original):
            @functools.wraps(original)
            async def guarded(*args, __original=original, **kwargs):
                with business_scope(manager):
                    return await __original(*args, **kwargs)
        else:
            @functools.wraps(original)
            def guarded(*args, __original=original, **kwargs):
                with business_scope(manager):
                    return __original(*args, **kwargs)
        route.dependant.call = guarded


def _fenced_image(image, marker):
    from . import restart_policy as restart
    result = copy.deepcopy(image)
    result["root_relocation"] = dict(marker, role="SOURCE", state="FENCED",
                                     snapshot_sha256=None, activation_sha256=None)
    result["guard"].update(mode="WRITE_BLOCKED", revision=image["guard"]["revision"] + 1)
    if "restart_policy" in image:
        result["restart_policy"] = restart.revoked(image, "LEGACY_CONTROL_TRANSITION")
    return result


def prepared_reference_root(record, control_root):
    """Read the exact inactive source image without granting target live use."""
    marker = check_control_location(record, control_root)
    if (marker["role"], marker["state"]) != ("TARGET", "PREPARED"):
        fail("ROOT_RELOCATION_TARGET_NOT_PREPARED")
    plan, image = load_plan(marker)
    expected = _fenced_image(image, marker)
    expected["root_relocation"] = marker
    if record != expected:
        fail("ROOT_RELOCATION_PREPARED_IMAGE_CHANGED")
    return Path(plan["source"]["path"])


def _active_core(marker, plan, image):
    from . import installation as i
    target = copy.deepcopy(plan["target_selection"])
    return {"version": i.VERSION_V2, "owner_sid": image["owner_sid"], "current": target,
            "pending": None, "release_floor": image["release_floor"],
            "guard": {"controller": copy.deepcopy(target), "production": i.production_binding(target),
                      "mode": "V2_WRITABLE", "revision": image["guard"]["revision"] + 2,
                      "operation": None, "generation": copy.deepcopy(plan["target_generation"])}}


def activation_binding(prepared, plan, image):
    marker = prepared["root_relocation"]
    core = _active_core(marker, plan, image)
    return {"version": VERSION, "operation_id": marker["operation_id"], "epoch": marker["epoch"],
            "plan_sha256": marker["plan_sha256"], "snapshot_sha256": marker["snapshot_sha256"],
            "source_fence_sha256": digest(encoded(_fenced_image(image, marker))),
            "prepared_control_sha256": digest(encoded(prepared)),
            "target_core_sha256": digest(encoded(core))}


def activation_image(prepared, plan, image):
    marker = prepared["root_relocation"]
    result = _active_core(marker, plan, image)
    result["root_relocation"] = dict(marker, state="ACTIVE",
        activation_sha256=digest(encoded(activation_binding(prepared, plan, image))))
    return result


@rv.bind_relocation_reader
def validate_active_binding(scoped_entries):
    proven_activations = {}
    proof_lock = threading.Lock()

    root_keys = ("data_root", "runtime_root", "config_root")
    original_load_plan = load_plan

    def read(record, *, materialize=True):
        marker = validate(record.get("root_relocation"))
        if (marker["role"], marker["state"]) != ("TARGET", "ACTIVE"):
            fail("ROOT_RELOCATION_TARGET_NOT_ACTIVE")
        directory = operation_directory(marker)
        activation_path = directory / "activation.json"
        cache = scoped_entries()
        bounds = None
        active_key = None
        if cache is not None and load_plan is original_load_plan:
            plan_stat = _plan_file_stat(directory / "plan.json")
            image_stat = _plan_file_stat(directory / "source-control.json")
            act_stat = _plan_file_stat(activation_path)
            if plan_stat is not None and image_stat is not None and act_stat is not None:
                target_id = native_root(marker["target"]["path"])
                active_key = (
                    "active_binding",
                    encoded(marker),
                    plan_stat,
                    image_stat,
                    act_stat,
                    encoded(target_id),
                    rv._dependencies(),
                )
                bounds = cache.get(active_key)
        if bounds is None or materialize:
            plan, image = load_plan(marker)
        else:
            # The plan reader owns an independent bounded ledger. It may need to
            # authenticate the bytes again even when the activation bounds are known.
            load_plan(marker, materialize=False)
        if bounds is None:
            binding, raw = _bounded_json(activation_path, MAX_PLAN_BYTES)
            act_digest = digest(raw)
            if act_digest != marker["activation_sha256"]:
                fail("ROOT_RELOCATION_ACTIVATION_BINDING_INVALID")
            target_id = native_root(marker["target"]["path"])
            act_proof_key = (
                encoded(marker),
                marker["plan_sha256"],
                marker["source_control_sha256"],
                act_digest,
                encoded(target_id),
                rv._dependencies(),
            )
            with proof_lock:
                revision = proven_activations.get(act_proof_key)
            if revision is None:
                prepared_marker = dict(marker, state="PREPARED", activation_sha256=None)
                prepared = _fenced_image(image, marker)
                prepared["root_relocation"] = prepared_marker
                if binding != activation_binding(prepared, plan, image):
                    fail("ROOT_RELOCATION_ACTIVATION_BINDING_INVALID")
                revision = _active_core(marker, plan, image)["guard"]["revision"]
                if rv._dependencies() == act_proof_key[5]:
                    with proof_lock:
                        if len(proven_activations) >= 16:
                            proven_activations.clear()
                        proven_activations[act_proof_key] = revision
            bounds = (revision, image["owner_sid"], image["release_floor"],
                      tuple(plan["target_roots"][key] for key in root_keys))
            # Only this reader can publish these immutable operands. A fresh read
            # still opens and authenticates all three evidence files.
            if (cache is not None and active_key is not None and len(cache) < 8
                    and encoded(marker) == active_key[1]
                    and _plan_file_stat(directory / "plan.json") == active_key[2]
                    and _plan_file_stat(directory / "source-control.json") == active_key[3]
                    and _plan_file_stat(activation_path) == active_key[4]
                    and encoded(native_root(marker["target"]["path"])) == active_key[5]
                    and rv._dependencies() == active_key[6]):
                cache[active_key] = bounds
        revision, owner_sid, release_floor, roots = bounds
        if (record["owner_sid"] != owner_sid or record["pending"] is not None
                and not isinstance(record["pending"], dict)
                or record["guard"]["revision"] < revision
                or record["release_floor"] < release_floor
                or tuple(record["current"]["roots"][key] for key in root_keys) != roots):
            fail("ROOT_RELOCATION_ACTIVE_ROOT_BINDING_CHANGED")
        if materialize:
            return plan, image

    return read


def _history_nodes(image):
    """Preserve sanctioned intermediate snapshots; depth follows bounded bytes."""
    nodes = {}
    pending = [image]
    while pending:
        node = pending.pop()
        key = digest(encoded(node))
        if key in nodes:
            fail("ROOT_RELOCATION_HISTORY_CYCLE")
        nodes[key] = node
        if "upgrade" in node:
            from . import committed_upgrade
            committed_upgrade.validate(node)
            pending.append(node["upgrade"]["card"]["source_record"])
    return nodes


_HISTORY_CAPABILITY = object()


class PhysicalHistoryContext:
    """Read-only, operation/node-bound physical evidence capability."""
    __slots__ = ("_capability", "_manager", "_marker", "_control_sha", "_plan", "_image", "_nodes", "_snapshot", "_store_cache")

    def __init__(self, capability, manager, record, plan, image, snapshot):
        if capability is not _HISTORY_CAPABILITY:
            fail("ROOT_RELOCATION_HISTORY_CONTEXT_REQUIRED")
        self._capability = capability
        self._manager = manager
        self._marker = copy.deepcopy(record["root_relocation"])
        self._control_sha = digest((manager.root / "selection.json").read_bytes())
        self._plan, self._image, self._snapshot = plan, image, snapshot
        self._nodes = _history_nodes(image)
        self._store_cache = {}

    def check(self, manager, record):
        from . import installation as i
        if (type(self) is not PhysicalHistoryContext or self._capability is not _HISTORY_CAPABILITY
                or manager is not self._manager or native_root(str(manager.root)) != self._plan["target"]
                or digest((manager.root / i.RECORD).read_bytes()) != self._control_sha
                or digest(encoded(record)) not in self._nodes):
            fail("ROOT_RELOCATION_HISTORY_CONTEXT_CHANGED")
        if self._marker["state"] == "PREPARED":
            for key in ("source", "target"):
                if i._owned_control_lock(self._plan[key]["path"]) is None:
                    fail("ROOT_RELOCATION_BOTH_LOCKS_REQUIRED")
            source = i.read_record(Path(self._plan["source"]["path"]) / i.RECORD)
            if source != _fenced_image(self._image, self._marker):
                fail("ROOT_RELOCATION_SOURCE_NOT_FENCED")
        return self

    def original_root(self, manager, record):
        self.check(manager, record)
        return self._plan["source"]["path"]

    def _mapped(self, manager, record, value):
        self.check(manager, record)
        path = _plain_root(os.fspath(value))
        matches = []
        for item, observed in zip(self._plan["components"], self._snapshot["components"]):
            source = Path(item["source"])
            if path == source or path.is_relative_to(source):
                target = Path(item["target"])
                if native_root(str(target)) != observed["target_root"]:
                    fail("ROOT_RELOCATION_SNAPSHOT_ROOT_CHANGED")
                result = target / path.relative_to(source)
                with host.path_guard(result if result.is_dir() else result.parent):
                    pass
                matches.append(result)
        if len(matches) != 1:
            fail("ROOT_RELOCATION_HISTORICAL_PATH_UNBOUND")
        return matches[0]

    def candidate_path(self, manager, record):
        return self._mapped(manager, record, record["guard"]["production"]["path"])

    def observed_candidate_store(self, manager, record):
        """Read-only, stat-bound CandidateStore index scoped strictly to this context."""
        from .candidate_store import CandidateStore
        from .candidate_store_maintenance import observe_store
        path = self.candidate_path(manager, record)
        stat = _plan_file_stat(path)
        key = str(path)
        entry = self._store_cache.get(key)
        if entry is not None:
            cached_stat, before, by_receipt = entry
            if stat is not None and stat == cached_stat:
                return path, stat, before, by_receipt
            self._store_cache.pop(key, None)
        before = observe_store(path)
        store = CandidateStore(path, read_only=True)
        by_receipt = {}
        for item in store._read_snapshot().values():
            fetch = (item.get("intake_source") or {}).get("fetch") or {}
            rid = fetch.get("report_id")
            if rid:
                by_receipt.setdefault(rid, []).append(item)
        for rid in by_receipt:
            by_receipt[rid].sort(key=lambda item: item.get("candidate_id") or "")
        after_stat = _plan_file_stat(path)
        if stat is not None and after_stat == stat:
            self._store_cache[key] = (stat, before, by_receipt)
        return path, after_stat, before, by_receipt

    def verify_observed_stores(self):
        from .candidate_store_maintenance import observe_store
        from .rollout_finalization import error as rf_error
        for path_str, (cached_stat, before, _) in list(self._store_cache.items()):
            path = Path(path_str)
            if _plan_file_stat(path) != cached_stat or observe_store(path) != before:
                rf_error("ROLLOUT_COMPLETION_STORE_IDENTITY_CHANGED")

    def canonical_root(self, manager, record):
        from . import installation as i
        return self._mapped(manager, record, i._roots(record["current"]).data_root / "canonical-main")

    def setup_roots(self, manager, record):
        from . import installation as i
        from .paths import ResolvedEmhRoots
        roots = i._setup_roots(record["current"])
        current = i.read_record(manager.root / i.RECORD)["current"]
        run = self._mapped(manager, record, roots.run_root)
        return ResolvedEmhRoots.resolve(state_root=run.parent,
            install_root=current["roots"]["install_root"], resource_root=current["roots"]["resource_root"],
            data_root=self._mapped(manager, record, roots.data_root),
            config_root=self._mapped(manager, record, roots.config_root), run_root=run)

    def original_identities(self, manager, record):
        self.check(manager, record)
        value = self._plan["historical_roots"].get(digest(encoded(record)))
        if value is None:
            fail("ROOT_RELOCATION_HISTORICAL_IDENTITY_UNBOUND")
        return value

    def _relocated_console_lifecycle_context(self, manager, record, roots, context):
        import stat
        from . import setup as setup_mod
        if context is None:
            return None
        if (not isinstance(context, dict)
                or set(context) != setup_mod._CONSOLE_LIFECYCLE_CONTEXT_KEYS
                or context["lifecycle"] not in setup_mod._CONSOLE_ALLOWED_LIFECYCLES
                or context["role"] != "console"
                or not isinstance(context["expected_run_root"], str)
                or not context["expected_run_root"]
                or not isinstance(context["owner_sid"], str)
                or context["owner_sid"] != record.get("owner_sid")
                or not isinstance(context["allow_startup_failure"], bool)):
            fail("CONSOLE_LIFECYCLE_CONTEXT_INVALID")
        orig_run_root = record["current"]["roots"]["runtime_root"]
        orig_identities = self.original_identities(manager, record)
        if (host.path_key(context["expected_run_root"]) != host.path_key(orig_run_root)
                or not isinstance(context["expected_run_root_identity"], (list, tuple))
                or list(context["expected_run_root_identity"]) != list(orig_identities["runtime_root"])):
            fail("CONSOLE_LIFECYCLE_CONTEXT_INVALID")
        planned_target_run = self._plan["target_roots"]["runtime_root"]
        if host.path_key(roots.run_root) != host.path_key(planned_target_run):
            fail("CONSOLE_LIFECYCLE_CONTEXT_INVALID")
        with host.path_guard(roots.run_root):
            target_info = os.lstat(roots.run_root)
            if (not stat.S_ISDIR(target_info.st_mode)
                    or roots.run_root.is_symlink()
                    or (getattr(target_info, "st_file_attributes", 0) & 0x400)
                    or target_info.st_ino <= 0):
                fail("CONSOLE_LIFECYCLE_CONTEXT_INVALID")
            target_identity = [target_info.st_dev, target_info.st_ino]
        return {
            "lifecycle": context["lifecycle"],
            "role": context["role"],
            "expected_run_root": str(roots.run_root),
            "expected_run_root_identity": target_identity,
            "owner_sid": context["owner_sid"],
            "allow_startup_failure": context["allow_startup_failure"],
        }

    def setup_state(self, manager, record, project_id, *, console_lifecycle_context=None):
        from .setup import observe_setup_write_state
        roots = self.setup_roots(manager, record)
        for path in (roots.candidate_store_path, roots.canonical_root / "events.jsonl",
                     roots.canonical_root / "journal_head.json", roots.canonical_root / "checkpoint_head.json",
                     roots.canonical_root / "checkpoints"):
            from . import installation as i
            i._plain_path(path)
            if path.is_file() and path.stat().st_nlink != 1:
                fail("SETUP_WRITE_FILE_ALIAS_REJECTED")
        relocated_context = self._relocated_console_lifecycle_context(
            manager, record, roots, console_lifecycle_context)
        return observe_setup_write_state(
            roots, project_id=project_id, require_genesis=False,
            console_lifecycle_context=relocated_context)


def checked_history_context(context, manager, record):
    if type(context) is not PhysicalHistoryContext:
        fail("ROOT_RELOCATION_HISTORY_CONTEXT_REQUIRED")
    return context.check(manager, record)


@contextmanager
def historical_context(manager):
    from . import installation as i
    with host.path_guard(manager.root), ExitStack() as snapshot_guards:
        record = i.read_record(manager.root / i.RECORD)
        marker = validate((record or {}).get("root_relocation"))
        if marker["role"] != "TARGET" or marker["state"] not in ("PREPARED", "ACTIVE"):
            fail("ROOT_RELOCATION_HISTORY_CONTEXT_REQUIRED")
        plan, image = load_plan(marker)
        if marker["state"] == "PREPARED":
            snapshot = verify_snapshot(marker, require_source=False)
            # Keep the original cold snapshot read-only for the whole proof.
            # WAL-aware SQLite can read an existing SHM under native read-only
            # sharing; it must not dirty a writable SHM mapping between checks.
            for item, observed in zip(plan["components"], snapshot["components"]):
                target = Path(item["target"])
                snapshot_guards.enter_context(host.path_guard(target))
                for row in observed["target"]:
                    path = target / row["path"]
                    snapshot_guards.enter_context(host.path_guard(path) if row["directory"]
                        else host.dependency_file_guard(path))
            snapshot = verify_snapshot(marker, require_source=False)
        else:
            validate_active_binding(record, materialize=False)
            snapshot, raw = _bounded_json(operation_directory(marker) / "snapshot.json", MAX_SNAPSHOT_BYTES)
            if digest(raw) != marker["snapshot_sha256"] or snapshot["plan_sha256"] != marker["plan_sha256"]:
                fail("ROOT_RELOCATION_SNAPSHOT_BINDING_INVALID")
        context = PhysicalHistoryContext(_HISTORY_CAPABILITY, manager, record, plan, image, snapshot)
        context.check(manager, image)
        from . import canonical as _canonical
        if _canonical._REQUEST_READ.get() is None:
            snapshot_guards.enter_context(
                _canonical.bootstrap_read_scope(context.canonical_root(manager, image), None)
            )
        try:
            yield context
            context.verify_observed_stores()
            if marker["state"] == "PREPARED":
                verify_snapshot(marker, require_source=False)
        finally:
            context._store_cache.clear()
            context._capability = None


def _origin_core(record, plan, image):
    """The migration anchor is not a replacement for a later completion."""
    core = _active_core(record["root_relocation"], plan, image)
    if (record["current"] != core["current"] or record["release_floor"] != core["release_floor"]
            or any(record["guard"][key] != core["guard"][key]
                   for key in ("controller", "production", "generation"))):
        fail("ROOT_RELOCATION_ORIGIN_CORE_CHANGED")


def upgrade_source_anchor(record, control_root=None):
    """Prove the first post-relocation source without inventing completion."""
    marker = validate(record.get("root_relocation"))
    root = Path(marker["target"]["path"] if control_root is None else control_root)
    check_control_location(record, root)
    plan, image = validate_active_binding(record)
    if "upgrade" in record:
        fail("ROOT_RELOCATION_ORIGIN_UPGRADE_PRESENT")
    _origin_core(record, plan, image)
    # Structural anchor verification only; full recursive completed_history is
    # reserved for authoritative boundary checks (terminal_history / activate).
    return record


def completed_history(manager, record):
    from . import installation as i
    check_control_location(record, manager.root)
    plan, image = validate_active_binding(record)
    if "upgrade" in record:
        # New completions are checked at their actual G identity, then recurse
        # through the old source record until the immutable relocation anchor.
        return i.upgrade.terminal_history(manager, record)
    _origin_core(record, plan, image)
    with historical_context(manager) as context:
        image = context._image
        if "upgrade" in image:
            return i.upgrade.terminal_history(manager, image, physical_context=context)
        return i.restart.terminal_history(manager, image, physical_context=context)


def _immutable_bytes(path, raw, *, limit):
    if len(raw) > limit:
        fail("ROOT_RELOCATION_EVIDENCE_SIZE_OR_ABSENCE")
    if path.exists():
        with host.dependency_file_guard(path):
            if path.read_bytes() != raw:
                fail("ROOT_RELOCATION_IMMUTABLE_EVIDENCE_CHANGED")
        return
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    with host.dependency_file_guard(path):
        if path.read_bytes() != raw:
            fail("ROOT_RELOCATION_EVIDENCE_READBACK_CHANGED")


def _target_blueprint(source_manager, target_manager, image, roots, operation_id):
    """Plan native Task XML; does not register, enable, start or stop anything."""
    from . import installation as i
    target = copy.deepcopy(image["current"])
    if set(roots) != set(target["roots"]):
        fail("ROOT_RELOCATION_TARGET_ROOT_SET_INVALID")
    for path in roots.values():
        native_root(path)
    carrier = target_manager.root / "artifacts" / target["artifact"]["archive_sha256"]
    if any(host.path_key(roots[key]) != host.path_key(carrier) for key in ("install_root", "resource_root")):
        fail("ROOT_RELOCATION_TARGET_CARRIER_OUTSIDE_CONTROL")
    manifest = i.artifacts.verify_directory(carrier,
        manifest_sha256=target["artifact"]["manifest_sha256"], require_application_identity=True)
    if ("console/console_runtime/root_relocation.py" not in manifest.get("application_paths", [])
            or manifest["production_generation_contract"] != image["guard"]["generation"]["artifact_contract"]):
        fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")
    target["roots"] = copy.deepcopy(roots)
    target["selection_id"] = digest((operation_id + ":target").encode())[:32]
    old = image["guard"]["generation"]
    profile = i.generations.deployment_profile(old)
    tunnel = None
    if profile != "LOCAL_CORE":
        binding = old["tasks"]["tunnel"]
        observed = source_manager.scheduler.observe(binding["name"])
        if not observed or observed["identity"] != binding["identity"] or len(observed.get("actions", [])) != 1:
            fail("ROOT_RELOCATION_SOURCE_TUNNEL_BINDING_INVALID")
        argv = observed["actions"][0]["arguments"]
        def flag(name):
            key = "--" + name.replace("_", "-")
            if argv.count(key) != 1 or argv.index(key) + 1 >= len(argv):
                fail("ROOT_RELOCATION_SOURCE_TUNNEL_BINDING_INVALID")
            return argv[argv.index(key) + 1]
        tunnel = {key: flag(key) for key in ("profile", "runtime_key_file", "actor_credential_target")}
        try:
            dependencies = i.generations.validate_external_dependencies(old["tunnel_dependencies"])
        except i.generations.GenerationConvergenceError as exc:
            fail(exc.code)
        # Provisioning is a separate prerequisite. The original XML builder
        # verifies these target-owned files, hashes and versions before use.
        dependencies = [{**item, "locator": str(target_manager.external_dependency_root
                        / item["name"] / Path(item["locator"]).name)} for item in dependencies]
        tunnel.update(run_dir=roots["runtime_root"], external_dependency_root=str(target_manager.external_dependency_root),
            external_dependencies=dependencies,
            bundled_cloudflared=copy.deepcopy(old["bundled_cloudflared"]),
            expected_generation=old["artifact_contract"]["generation_id"])
    with ExitStack() as dependency_guards:
        if tunnel is not None:
            try:
                for item in dependencies:
                    path = Path(item["locator"])
                    dependency_guards.enter_context(host.dependency_file_guard(path))
                    if path.stat().st_nlink != 1:
                        fail("TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED")
            except (OSError, host.WindowsInstallationError):
                fail("TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED")
        xml = i.upgrade.task_xml(target_manager, target, tunnel)
        tasks = {role: {"name": old["tasks"][role]["name"],
                        "identity": target_manager.scheduler.plan(value)["identity"]} for role, value in xml.items()}
        target["task_identity"] = tasks["gateway"]["identity"]
        generation = target_manager._generation_contract(target, controller_artifact=target["artifact"],
            tasks=tasks, tunnel=tunnel, legacy_tasks=copy.deepcopy(old["legacy_tasks"]),
            **({"deployment_profile": profile, "inactive_tasks": copy.deepcopy(old["inactive_tasks"])}
               if profile == "LOCAL_CORE" else {}))
        i.validate_selection(target)
        return target, generation, xml


def _components(image, target_roots):
    from . import installation as i
    roots = i._roots(image["current"])
    if image["current"]["layout"] == "legacy":
        rows = [{"role": "canonical", "source": str(roots.data_root / "canonical-main"),
                 "target": str(Path(target_roots["data_root"]) / "canonical-main")},
                {"role": "operational", "source": str(roots.runtime_root), "target": target_roots["runtime_root"]},
                {"role": "readmodel", "source": str(roots.data_root / "readmodel"),
                 "target": str(Path(target_roots["data_root"]) / "readmodel")}]
    else:
        rows = [{"role": "data", "source": str(roots.data_root), "target": target_roots["data_root"]},
                {"role": "operational", "source": str(roots.runtime_root), "target": target_roots["runtime_root"]}]
    if not any(roots.config_root == Path(row["source"]) or roots.config_root.is_relative_to(Path(row["source"])) for row in rows):
        rows.append({"role": "configuration", "source": str(roots.config_root), "target": target_roots["config_root"]})
    elif roots.config_root == roots.runtime_root and target_roots["config_root"] != target_roots["runtime_root"]:
        fail("ROOT_RELOCATION_LAYOUT_CHANGE_NOT_SUPPORTED")
    return rows


def create_plan(source, target, *, target_roots, operation_id, epoch=1):
    from . import installation as i
    with locked_roots(source, target):
        raw = (source.root / i.RECORD).read_bytes()
        image = i.read_record(source.root / i.RECORD)
        if "root_relocation" in image or epoch != 1:
            fail("ROOT_RELOCATION_NEW_EPOCH_REQUIRES_SEPARATE_TRANSFER")
        if DRAIN_KEY in image:
            _drained_source(source, image, operation_id=operation_id, target=target)
        else:
            i.upgrade.supported_source(image, str(source.root))
        if "upgrade" in image:
            i.upgrade.terminal_history(source, image)
        else:
            i.restart.terminal_history(source, image)
        if os.path.lexists(target.root / i.RECORD):
            fail("ROOT_RELOCATION_TARGET_CONTROL_ALREADY_EXISTS")
        selection, generation, xml = _target_blueprint(source, target, image, target_roots, operation_id)
        components = _components(image, target_roots)
        for row in components:
            native_root(row["source"])
            destination = Path(row["target"])
            if destination.exists() and inventory(destination):
                fail("ROOT_RELOCATION_TARGET_NOT_EMPTY")
            if destination.exists() and native_root(str(destination))["volume"] != native_root(str(target.root))["volume"]:
                fail("ROOT_RELOCATION_TARGET_VOLUME_MISMATCH")
        historical_roots = {}
        for key, node in _history_nodes(image).items():
            if "local_write" in node.get("guard", {}):
                historical_roots[key] = i._setup_root_identities(source.root, node["current"])
        plan = {"version": PLAN_VERSION, "operation_id": operation_id, "epoch": epoch,
                "source": native_root(str(source.root)), "target": native_root(str(target.root)),
                "source_control_sha256": digest(raw), "components": components,
                "target_roots": copy.deepcopy(target_roots), "target_selection": selection,
                "target_generation": generation, "task_xml": xml, "historical_roots": historical_roots}
        plan_raw = encoded(plan)
        marker = {k: plan[k] for k in ("operation_id", "epoch", "source", "target", "source_control_sha256")}
        marker.update(version=VERSION, role="SOURCE", state="FENCED", plan_sha256=digest(plan_raw),
                      snapshot_sha256=None, activation_sha256=None)
        validate(marker)
        directory = operation_directory(marker)
        for path in (directory.parent, directory):
            if not path.exists(): host.protect_new_directory(path)
        _immutable_bytes(directory / "source-control.json", raw, limit=16 * 1024 * 1024)
        _immutable_bytes(directory / "plan.json", plan_raw, limit=MAX_PLAN_BYTES)
        load_plan(marker)
        return marker


def fence(source, target, marker):
    from . import installation as i
    with locked_roots(source, target):
        plan, image = load_plan(marker)
        current = i.read_record(source.root / i.RECORD)
        expected = _fenced_image(image, marker)
        if current == expected:
            return current["root_relocation"]
        source.save(expected, intent=Intent.SOURCE_FENCE,
                    expected_control_sha256=marker["source_control_sha256"])
        return expected["root_relocation"]


def _copy_member(source, destination, temporary_root, *, private_owner_sid=None):
    from . import security, setup as setup_mod
    if private_owner_sid is not None:
        source_bytes, _ = setup_mod._read_verified_single_object(
            source, max_bytes=setup_mod._CONSOLE_WRITE_TOKEN_MAX_BYTES,
            code="CONSOLE_CREDENTIAL_INVALID", private_owner_sid=private_owner_sid)
        if destination.exists():
            dest_bytes, _ = setup_mod._read_verified_single_object(
                destination, max_bytes=setup_mod._CONSOLE_WRITE_TOKEN_MAX_BYTES,
                code="CONSOLE_CREDENTIAL_INVALID", private_owner_sid=private_owner_sid)
            if dest_bytes != source_bytes:
                fail("ROOT_RELOCATION_PARTIAL_COPY_REQUIRES_RECONCILIATION")
            return
        temporary = temporary_root / ("copy-" + uuid.uuid4().hex + ".tmp")
        try:
            fd = os.open(os.fspath(temporary), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            security._harden_private_file(temporary)
            with host.dependency_file_guard(source), temporary.open("wb") as output:
                output.write(source_bytes)
                output.flush()
                os.fsync(output.fileno())
            import win32file
            win32file.MoveFileEx(str(temporary), str(destination), 8)
        finally:
            if temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass
        copied_bytes, _ = setup_mod._read_verified_single_object(
            destination, max_bytes=setup_mod._CONSOLE_WRITE_TOKEN_MAX_BYTES,
            code="CONSOLE_CREDENTIAL_INVALID", private_owner_sid=private_owner_sid)
        if copied_bytes != source_bytes:
            fail("ROOT_RELOCATION_PARTIAL_COPY_REQUIRES_RECONCILIATION")
        return
    if destination.exists():
        with host.dependency_file_guard(destination), host.dependency_file_guard(source):
            if (destination.stat().st_size != source.stat().st_size
                    or _file_digest(destination) != _file_digest(source)):
                fail("ROOT_RELOCATION_PARTIAL_COPY_REQUIRES_RECONCILIATION")
        return
    temporary = temporary_root / ("copy-" + uuid.uuid4().hex + ".tmp")
    with host.dependency_file_guard(source), temporary.open("xb") as output, source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            output.write(chunk)
        output.flush()
        os.fsync(output.fileno())
    # Same-volume atomic publish, no replacement. Interrupted temporaries remain
    # in this operation's private directory and cannot become data or authority.
    import win32file
    win32file.MoveFileEx(str(temporary), str(destination), 8)


def _file_digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def copy_snapshot(source, target, marker, *, byte_budget):
    from . import installation as i
    if type(byte_budget) is not int or byte_budget < 1:
        fail("ROOT_RELOCATION_EXPLICIT_COPY_BUDGET_REQUIRED")
    with locked_roots(source, target):
        plan, image = load_plan(marker)
        if i.read_record(source.root / i.RECORD) != _fenced_image(image, marker):
            fail("ROOT_RELOCATION_SOURCE_NOT_FENCED")
        if os.path.lexists(target.root / i.RECORD):
            existing = i.read_record(target.root / i.RECORD)
            if (existing.get("root_relocation") or {}).get("state") == "PREPARED":
                verify_snapshot(existing["root_relocation"], require_source=False)
                return existing["root_relocation"]
            fail("ROOT_RELOCATION_TARGET_EFFECT_UNKNOWN")
        seed = {"version": SNAPSHOT_VERSION, "plan_sha256": marker["plan_sha256"],
                "components": [{"role": item["role"], "source_root": native_root(item["source"]),
                                "source": inventory(item["source"])} for item in plan["components"]]}
        required = sum(row["bytes"] for item in seed["components"] for row in item["source"])
        if required > byte_budget:
            fail("ROOT_RELOCATION_COPY_BUDGET_EXCEEDED")
        directory = operation_directory(marker)
        _immutable_bytes(directory / "snapshot-source.json", encoded(seed), limit=MAX_SNAPSHOT_BYTES)
        actual = []
        for item, initial in zip(plan["components"], seed["components"]):
            destination = Path(item["target"])
            if not destination.exists(): host.protect_new_directory(destination)
            if native_root(str(destination))["volume"] != plan["target"]["volume"]:
                fail("ROOT_RELOCATION_TARGET_VOLUME_MISMATCH")
            allowed = {row["path"] for row in initial["source"]}
            if any(row["path"] not in allowed for row in inventory(destination)):
                fail("ROOT_RELOCATION_TARGET_NOT_EMPTY")
            for row in initial["source"]:
                src, dest = Path(item["source"]) / row["path"], destination / row["path"]
                if row["directory"]:
                    if not dest.exists(): host.protect_new_directory(dest)
                else:
                    private_owner = (
                        image["owner_sid"]
                        if (item["role"] == "operational"
                            and row["path"] == "write_token"
                            and host.path_key(destination) == host.path_key(plan["target_roots"]["runtime_root"]))
                        else None
                    )
                    with host.path_guard(dest.parent):
                        _copy_member(src, dest, directory, private_owner_sid=private_owner)
            after = inventory(item["source"])
            copied = inventory(destination)
            if after != initial["source"] or _without_native(after) != _without_native(copied):
                fail("ROOT_RELOCATION_SNAPSHOT_CHANGED")
            if item["role"] in ("data", "operational"):
                verify_ledger_pair(item["source"])
                verify_ledger_pair(destination)
            actual.append(dict(initial, target_root=native_root(str(destination)), target=copied))
        snapshot = {"version": SNAPSHOT_VERSION, "plan_sha256": marker["plan_sha256"], "components": actual}
        raw = encoded(snapshot)
        _immutable_bytes(directory / "snapshot.json", raw, limit=MAX_SNAPSHOT_BYTES)
        prepared_marker = dict(marker, role="TARGET", state="PREPARED", snapshot_sha256=digest(raw))
        prepared = _fenced_image(image, marker)
        prepared["root_relocation"] = prepared_marker
        target.save(prepared, intent=Intent.TARGET_PREPARE, expected_control_sha256=ABSENT)
        verify_snapshot(prepared_marker, require_source=False)
        return prepared_marker


def _verify_target_tasks(manager, plan):
    from . import installation as i
    generation = plan["target_generation"]
    if set(plan["task_xml"]) != set(generation["tasks"]):
        fail("ROOT_RELOCATION_TARGET_TASK_SET_CHANGED")
    for role, binding in generation["tasks"].items():
        planned = manager.scheduler.plan(plan["task_xml"][role])["identity"]
        actual = manager.scheduler.observe(binding["name"])
        if (planned != binding["identity"] or not actual or actual["identity"] != planned
                or actual.get("enabled") or actual.get("instances") or actual.get("state") in (2, 4)
                or actual.get("principal") != i.windows.current_sid()):
            fail("ROOT_RELOCATION_TARGET_TASK_NOT_COLD_BOUND")
    manager._assert_no_runtime_owner()


def _verify_target_carrier(manager, plan, image):
    from . import installation as i
    root = Path(plan["target_roots"]["install_root"])
    if host.path_key(root) != host.path_key(manager.root / "artifacts" / image["current"]["artifact"]["archive_sha256"]):
        fail("ROOT_RELOCATION_TARGET_CARRIER_OUTSIDE_CONTROL")
    manifest = i.artifacts.verify_directory(root,
        manifest_sha256=image["current"]["artifact"]["manifest_sha256"], require_application_identity=True)
    if ("console/console_runtime/root_relocation.py" not in manifest.get("application_paths", [])
            or manifest["production_generation_contract"] != plan["target_generation"]["artifact_contract"]):
        fail("ROOT_RELOCATION_CAPABLE_SELECTED_CARRIER_REQUIRED")


def activate(source, target, marker):
    from . import installation as i
    with locked_roots(source, target):
        before = i.read_record(target.root / i.RECORD)
        tm = validate((before or {}).get("root_relocation"))
        if tm["operation_id"] != marker["operation_id"] or tm["epoch"] != marker["epoch"]:
            fail("ROOT_RELOCATION_OPERATION_CHANGED")
        if tm["state"] == "ACTIVE":
            validate_active_binding(before, materialize=False)
            return tm
        if tm["state"] != "PREPARED":
            fail("ROOT_RELOCATION_TARGET_NOT_PREPARED")
        plan, image = load_plan(tm)
        verify_snapshot(tm, require_source=False)
        with historical_context(target) as context:
            if "upgrade" in image:
                i.upgrade.terminal_history(target, image, physical_context=context)
            else:
                i.restart.terminal_history(target, image, physical_context=context)
        binding = activation_binding(before, plan, image)
        _immutable_bytes(operation_directory(tm) / "activation.json", encoded(binding), limit=MAX_PLAN_BYTES)
        after = activation_image(before, plan, image)
        target.save(after, intent=Intent.TARGET_ACTIVATE,
                    expected_control_sha256=digest((target.root / i.RECORD).read_bytes()))
        return after["root_relocation"]


def abort(source, target, marker):
    from . import installation as i
    with locked_roots(source, target):
        before = i.read_record(source.root / i.RECORD)
        sm = validate((before or {}).get("root_relocation"))
        if sm["operation_id"] != marker["operation_id"] or sm["epoch"] != marker["epoch"]:
            fail("ROOT_RELOCATION_OPERATION_CHANGED")
        if sm["state"] == "ABORTED": return sm
        after = copy.deepcopy(before)
        after["root_relocation"]["state"] = "ABORTED"
        after["guard"].update(mode="WRITE_BLOCKED" if DRAIN_KEY in before else "V2_WRITABLE",
            revision=before["guard"]["revision"] + 1)
        source.save(after, intent=Intent.SOURCE_ABORT,
                    expected_control_sha256=digest((source.root / i.RECORD).read_bytes()))
        return after["root_relocation"]


def status(source, target):
    """Read original operation effects under both locks; UNKNOWN never aborts."""
    from . import installation as i
    with target.locked():
        active = i.read_record(target.root / i.RECORD)
        if active and (active.get("root_relocation") or {}).get("state") == "ACTIVE":
            validate_active_binding(active, materialize=False)
            completed_history(target, active)
            return {"source": "PERSISTENTLY_FENCED_AT_ACTIVATION", "target": active["root_relocation"],
                    "formal_writable_roots": 1, "next_action": "FORWARD_ONLY", "parent_goal_closed": False}
    with locked_roots(source, target):
        records = [i.read_record(manager.root / i.RECORD) for manager in (source, target)]
        markers = [validate(record["root_relocation"]) if record and "root_relocation" in record else None
                   for record in records]
        for marker in markers:
            if marker is not None:
                load_plan(marker)
        if markers[1] is not None and markers[0] is None:
            fail("ROOT_RELOCATION_OPERATION_CHANGED")
        if all(markers):
            if any(markers[0][k] != markers[1][k] for k in
                   ("operation_id", "epoch", "source", "target", "source_control_sha256", "plan_sha256")):
                fail("ROOT_RELOCATION_OPERATION_CHANGED")
            verify_snapshot(markers[1], require_source=False)
        return {"source": markers[0], "target": markers[1],
                "formal_writable_roots": int((markers[0] is None or markers[0]["state"] == "ABORTED")
                    and DRAIN_KEY not in (records[0] or {})),
                "parent_goal_closed": False, "next_action": "READBACK_SAME_OPERATION_BEFORE_NEXT_TRANSITION"}


def recover(target, *, operation_id, epoch, plan_sha256):
    """An ACTIVE unknown reply is read back without reopening the old root."""
    from . import installation as i
    with target.locked():
        record = i.read_record(target.root / i.RECORD)
        marker = validate((record or {}).get("root_relocation"))
        if (marker["operation_id"], marker["epoch"], marker["plan_sha256"]) != (operation_id, epoch, plan_sha256):
            fail("ROOT_RELOCATION_OPERATION_CHANGED")
        if marker["state"] != "ACTIVE":
            fail("ROOT_RELOCATION_FORWARD_ONLY")
        raw = (target.root / i.RECORD).read_bytes()
        target.save(copy.deepcopy(record), intent=Intent.FORWARD_RECOVERY, expected_control_sha256=digest(raw))
        if (target.root / i.RECORD).read_bytes() != raw:
            fail("ROOT_RELOCATION_IMMUTABLE_EVIDENCE_CHANGED")
        return {"status": "ACTIVE_READBACK", "marker": marker,
                "source_reopened": False, "control_mutated": False, "request_replayed": False}


def main(argv=None):
    import argparse
    from . import installation as i
    parser = argparse.ArgumentParser(prog="emh root-relocation")
    parser.add_argument("action", choices=("plan", "fence", "copy", "activate", "abort", "status", "recover", "drain", "drain-resume", "drain-status"))
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--target-root", required=True)
    parser.add_argument("--operation-id", required=True)
    parser.add_argument("--epoch", type=int, default=1)
    parser.add_argument("--plan-sha256")
    parser.add_argument("--target-roots-file")
    parser.add_argument("--copy-byte-budget", type=int)
    args = parser.parse_args(argv)
    try:
        if (len(args.operation_id) != 32 or any(c not in "0123456789abcdef" for c in args.operation_id)
                or not 1 <= args.epoch <= 2147483647):
            fail("ROOT_RELOCATION_OPERATION_ID_INVALID")
        if args.action.startswith("drain") and (args.epoch != 1 or any(value is not None for value in (
                args.plan_sha256, args.target_roots_file, args.copy_byte_budget))):
            fail("ROOT_RELOCATION_DRAIN_ACTION_INPUT_CONFLICT")
        source = i.Installation(_plain_root(args.source_root), scheduler=object())
        target = i.Installation(_plain_root(args.target_root), scheduler=object())
        if args.action == "status":
            result = status(source, target)
        elif args.action == "drain-status":
            record = source.read()
            marker, _, _ = _check_drain_image(record)
            if marker["operation_id"] != args.operation_id or marker["target"] != native_root(str(target.root)):
                fail("ROOT_RELOCATION_DRAIN_OPERATION_CHANGED")
            result = marker
        elif args.action == "recover":
            result = recover(target, operation_id=args.operation_id, epoch=args.epoch, plan_sha256=args.plan_sha256)
        else:
            # This is the actual native observer, not a registration callback.
            scheduler = host.Scheduler()
            source.scheduler = target.scheduler = scheduler
            if args.action in ("drain", "drain-resume"):
                result = drain(source, target, operation_id=args.operation_id, resume=args.action == "drain-resume")
            elif args.action == "plan":
                if not args.target_roots_file:
                    fail("ROOT_RELOCATION_TARGET_ROOTS_FILE_REQUIRED")
                roots, _ = _bounded_json(Path(args.target_roots_file), MAX_PLAN_BYTES)
                result = create_plan(source, target, target_roots=roots,
                    operation_id=args.operation_id, epoch=args.epoch)
            else:
                if not i.artifacts.valid_digest(args.plan_sha256):
                    fail("ROOT_RELOCATION_PLAN_DIGEST_REQUIRED")
                directory = target.root / "root-relocation" / args.operation_id
                plan, raw = _bounded_json(directory / "plan.json", MAX_PLAN_BYTES)
                if digest(raw) != args.plan_sha256 or plan["source"]["path"] != str(source.root) or plan["target"]["path"] != str(target.root):
                    fail("ROOT_RELOCATION_PLAN_BINDING_CHANGED")
                marker = {k: plan[k] for k in ("operation_id", "epoch", "source", "target", "source_control_sha256")}
                marker.update(version=VERSION, role="SOURCE", state="FENCED", plan_sha256=args.plan_sha256,
                              snapshot_sha256=None, activation_sha256=None)
                if args.action == "fence": result = fence(source, target, marker)
                elif args.action == "copy": result = copy_snapshot(source, target, marker, byte_budget=args.copy_byte_budget)
                elif args.action == "activate": result = activate(source, target, marker)
                else: result = abort(source, target, marker)
        print(json.dumps({"status": "PASS", "result": result}, ensure_ascii=True))
        return 0
    except (i.InstallationError, host.WindowsInstallationError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"status": "BLOCKED", "reason_code": getattr(exc, "code", type(exc).__name__),
                          "automatic_source_unlock": False, "request_replayed": False}))
        return 2
