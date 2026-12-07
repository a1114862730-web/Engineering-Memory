"""Bounded recovery inside the existing selected controller and role entries."""
import copy
import hashlib
import json
import re
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import sys
import time
import uuid
from . import restart_policy as p

CONTROL_LOCK_WAIT_SECONDS = 30

_STABILITY = ContextVar("b4a_continuous_controller_observation", default=None)


def require_stability(manager, record):
    from . import installation as i
    proof = _STABILITY.get()
    a = record["restart_policy"]["attempt"]
    if (not proof or proof[0] is not manager or proof[1] is not manager._runtime_owner
            or proof[2:4] != (a["id"], a["incarnation"])
            or proof[5] != i._execution_identity()
            or time.monotonic() - proof[4] < p.STABLE_SECONDS):
        p.error("RESTART_STABILITY_NOT_PROVEN")


def controller_identity(manager, record):
    from . import installation as i
    controller = record["guard"]["controller"]
    manager._retained_owner(manager._runtime_owner, manager._controller_identity)
    spec = i.controller_launch_spec(controller, manager.root)
    task = manager.scheduler.observe(controller["task_name"])
    if (not task or task.get("enabled") is not True or task["identity"] != controller["task_identity"]
            or len(task["instances"]) != 1 or task["instances"][0]["engine_pid"] != os.getpid()
            or len(task["actions"]) != 1 or not i._argv_matches(
                [task["actions"][0]["path"], *task["actions"][0]["arguments"]], spec)
            or not i._argv_matches(i.windows.process_details(os.getpid())["argv"], spec)
            or i.windows.path_key(sys.executable) != i.windows.path_key(spec[0])):
        p.error("RESTART_CONTROLLER_IDENTITY_INVALID")


_BOOT_FILE = Path("runtime-owner") / "last-logon-boot.json"


def _boot_stamp():
    from . import installation as i
    from .committed_upgrade import _cold_filetime
    session = i.windows.boot_session_identity()
    started = _cold_filetime(i.windows.boot_identity())
    if session != i.windows.boot_session_identity() or started <= 0:
        p.error("RESTART_BOOT_UNCERTAIN")
    domain, sequence = session.rsplit(":", 1)
    return domain, int(sequence, 16), started


def _digest(value):
    # FILETIME and NTFS IDs must survive hashing without float conversion.
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode("ascii")).hexdigest()


def _optional_stamp():
    # Native observation, CIM and COM have different failure types. This
    # fallback is for publication only. Collision checks use _boot_stamp.
    try:
        return _boot_stamp()
    except Exception:
        return None


def _boot_incarnation(operation_id, stamp):
    return _digest(["EMH_LOGON_BOOT_V1", operation_id, stamp])[:32]


def _witness(manager, record, residues, stamp):
    root = manager.root.stat()
    policy = record["restart_policy"]
    return {"version": 1, "domain": stamp[0], "counter": stamp[1], "filetime": stamp[2],
            "binding": _digest([stamp, root.st_dev, root.st_ino, policy["policy_id"],
                                policy["epoch"], p.binding(record, manager.root), residues])}


def _read_witness(manager):
    from . import installation as i
    path = manager.root / _BOOT_FILE
    if not os.path.lexists(path):
        return None
    with i.windows.dependency_file_guard(path):
        info = path.stat()
        if info.st_nlink != 1 or info.st_size > 1024:
            p.error("RESTART_BOOT_UNCERTAIN")
        proof = i.read_record(path)
        if (not isinstance(proof, dict) or set(proof) != {
                "version", "domain", "counter", "filetime", "binding"}
                or type(proof["version"]) is not int or proof["version"] != 1
                or type(proof["counter"]) is not int or not 0 < proof["counter"] < 0xffffffff
                or type(proof["filetime"]) is not int or proof["filetime"] <= 0
                or not isinstance(proof["domain"], str)
                or not isinstance(proof["binding"], str)
                or not re.fullmatch("[a-f0-9]{64}", proof["binding"])):
            p.error("RESTART_BOOT_UNCERTAIN")
        return proof


def _residues(manager):
    from . import installation as i
    return {n: i.read_record(manager.root / n)
            for n in (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2)}


def _upgrade_policy_id(manager, record, residues, stamp, revision):
    """Commit a live upgrade's provenance to the first policy, outside the side file."""
    from . import installation as i
    from .committed_upgrade import _cold_filetime
    u = record.get("upgrade") or {}
    intent, runtime = residues[i.LAUNCH_INTENT], residues[i.RUNTIME_RECORD_V2]
    if (u.get("stage") != "COMPLETE" or not u.get("completion")
            or not intent or not runtime or intent.get("status") != "LAUNCH_COMPLETE"
            or u["operation_id"] != intent["operation_id"]
            or u["attempt"]["incarnation"] != runtime["incarnation"]
            or runtime.get("version") != i.VERSION_V2
            or runtime.get("control_root") != str(manager.root)
            or runtime.get("controller_artifact") != record["guard"]["controller"]["artifact"]
            or not i.launch_matches(intent, runtime, record, manager.root)
            or _cold_filetime(u["attempt"]["boot"]) != stamp[2]
            or not 0 < stamp[1] < 0xffffffff):
        return None
    owner, child = runtime["controller"], runtime["application"]
    for proc in (owner, child):
        i.validate_process(proc)
    if (owner["pid"] == child["pid"]
            or not 0 < stamp[2] <= owner["creation_time"] <= child["creation_time"]
            or residues[i.RUNTIME_RECORD] != {
                "version": i.VERSION, "selection_id": runtime["selection_id"],
                "incarnation": runtime["incarnation"], "process": child}):
        return None
    root = manager.root.stat()
    digest = _digest(["EMH_UPGRADE_ENROL_V1", revision, root.st_dev, root.st_ino,
                      p.binding(record, manager.root), u, stamp, residues])
    # Distinct from every legacy uuid4 policy, even after an interrupted save.
    return digest[:12] + "8" + digest[13:32]


def _enrol_id(manager, before):
    from . import installation as i
    if type(manager) is i.Installation and (before.get("upgrade") or {}).get("stage") == "COMPLETE":
        stamp = _optional_stamp()
        if stamp is not None:
            return _upgrade_policy_id(manager, before, _residues(manager), stamp,
                                      before["guard"]["revision"] + 1)
    return None


def _publish_upgrade_boot(manager, before, after):
    """Called only by the enrol writer under both locks, before selection CAS."""
    from . import installation as i
    policy_id = after["restart_policy"]["policy_id"]
    if policy_id[12:13] != "8":
        return
    if (type(manager) is not i.Installation or "restart_policy" in before
            or (before.get("upgrade") or {}).get("stage") != "COMPLETE"):
        p.error("RESTART_BOOT_UNCERTAIN")
    stamp, trio = _boot_stamp(), _residues(manager)
    revision = after["guard"]["revision"]
    if _upgrade_policy_id(manager, before, trio, stamp, revision) != policy_id:
        p.error("RESTART_BOOT_UNCERTAIN")
    runtime = trio[i.RUNTIME_RECORD_V2]
    with ExitStack() as stack:
        live = [(stack.enter_context(i.windows.ProcessHandle(proc["pid"])), proc)
                for proc in (runtime["controller"], runtime["application"])]
        p.task_bindings(manager, before)
        if manager.production_generation_status(before)["status"] != "CONVERGED":
            p.error("RESTART_GENERATION_NOT_READY")

        def check():
            if (manager.read() != before or _boot_stamp() != stamp or _residues(manager) != trio
                    or _upgrade_policy_id(manager, before, trio, stamp, revision) != policy_id
                    or any(h.identity() != proc or h.exited() for h, proc in live)):
                p.error("RESTART_BOOT_UNCERTAIN")

        check()
        _save_witness(manager, after, trio, stamp)
        check()


def _upgrade_first_logon(manager, record, residues, stamp):
    policy = record["restart_policy"]
    if policy["epoch"] != 1 or policy["policy_id"][12:13] != "8":
        return False
    revision = record["guard"]["revision"]
    a = policy["attempt"]
    if a is None:
        if (policy["used_attempts"] or record["pending"] is not None
                or record["guard"]["mode"] != "V2_WRITABLE"):
            return False
    elif (a["stage"] == "PREPARED" and a["cause"] == "LOGON"
          and record["guard"]["mode"] == "WRITE_BLOCKED"
          and a["number"] == policy["used_attempts"] == 1 and p.own_pending(record)):
        revision -= 1
    else:
        return False
    return policy["policy_id"] == _upgrade_policy_id(manager, record, residues, stamp, revision)


def _publish_boot(manager, record, residues):
    from . import installation as i
    a = record["restart_policy"]["attempt"]
    if a["cause"] != "LOGON" or type(manager) is not i.Installation:
        return
    stamp = _optional_stamp()
    if stamp is None or a["incarnation"] != _boot_incarnation(a["id"], stamp):
        return  # Old or interrupted attempt. Never backfill its provenance.
    _save_witness(manager, record, residues, stamp)


def _save_witness(manager, record, residues, stamp):
    from . import installation as i
    path = manager.root / _BOOT_FILE
    with i.windows.path_guard(path.parent):
        _read_witness(manager)
        if _residues(manager) != residues:
            p.error("RESTART_RESIDUE_CHANGED")
        proof = _witness(manager, record, residues, stamp)
        i.atomic_record(path, proof)
        if _read_witness(manager) != proof:
            p.error("RESTART_BOOT_UNCERTAIN")


def _snapshot_occupant(pid):
    """Observe birth and image only. This cannot establish controller ownership."""
    from . import installation as i
    rows = i.windows._nt_process_snapshot()
    matches = [row for row in rows or () if row[0] == pid]
    if len(matches) != 1:
        return None
    number, birth, image = matches[0]
    if (type(number) is not int or type(birth) is not int or birth <= 0
            or not isinstance(image, str) or not re.fullmatch(r"[a-z0-9_-][a-z0-9_.-]*\.exe", image)):
        return None
    return birth, image


def _prior_boot(manager, record, residues, expected, actual):
    from . import installation as i
    intent, runtime = residues[i.LAUNCH_INTENT], residues[i.RUNTIME_RECORD_V2]
    if (not runtime or not intent or intent.get("status") != "LAUNCH_COMPLETE"
            or runtime.get("version") != i.VERSION_V2
            or runtime.get("control_root") != str(manager.root)
            or runtime.get("controller_artifact") != record["guard"]["controller"]["artifact"]):
        return False
    if actual is None:
        # Only a denied OpenProcess on the old child uses this observation.
        # Bracket all boot and role checks with independent kernel snapshots.
        occupant = _snapshot_occupant(expected["pid"])
        if occupant is None or expected["pid"] == manager._controller_identity["pid"]:
            return False
        birth, image = occupant
    else:
        if actual["pid"] != expected["pid"]:
            return False
        birth = actual["creation_time"]
        image = Path(actual["executable"]).name.casefold()
    p.require_policy(record, manager.root)
    controller_identity(manager, record)
    p.task_bindings(manager, record)
    controller, child = runtime["controller"], runtime["application"]
    current = manager._controller_identity
    for process in (controller, child, current):
        i.validate_process(process)
    proof = _read_witness(manager)
    if not proof:
        return False
    old = proof["domain"], proof["counter"], proof["filetime"]
    domain, sequence, started = _boot_stamp()
    if (domain != old[0] or not 0 < old[1] < sequence < 0xffffffff
            or not 0 < old[2] <= controller["creation_time"] <= child["creation_time"] < started
            or started > min(current["creation_time"], birth)
            or proof != _witness(manager, record, residues, old)):
        return False
    if intent["operation_id"] == (record.get("upgrade") or {}).get("operation_id"):
        if not _upgrade_first_logon(manager, record, residues, old):
            return False
    elif runtime["incarnation"] != _boot_incarnation(intent["operation_id"], old):
        return False
    # Do not mistake another installation's interpreter for an unrelated app.
    if actual == current:
        return True
    if image in {
        Path(v["executable"]).name.casefold() for v in (controller, child, current)
    } | {"python.exe", "pythonw.exe", "tunnel-client.exe", "cloudflared.exe"}:
        return False
    return actual is not None or _snapshot_occupant(expected["pid"]) == occupant


def require_dead_child(manager, record):
    """All callers outside same-selection LOGON retain strict PID checks."""
    return _require_dead_child(manager, record)


def _require_dead_child(manager, record, *, logon=False):
    from . import installation as i
    residues = _residues(manager)
    runtime, legacy, intent = (residues[n] for n in
                              (i.RUNTIME_RECORD_V2, i.RUNTIME_RECORD, i.LAUNCH_INTENT))

    def check(process, alive_reason):
        with ExitStack() as stack:
            try:
                handle = stack.enter_context(i.windows.ProcessHandle(process["pid"]))
            except i.windows.ProcessNotRunning:
                return
            except Exception as exc:
                if (not logon or not runtime or process is not runtime["application"]
                        or getattr(exc, "winerror", None) != 5
                        or getattr(exc, "funcname", None) != "OpenProcess"):
                    raise
                import pywintypes
                if type(exc) is not pywintypes.error:
                    raise
                if not _prior_boot(manager, record, residues, process, None):
                    p.error("RESTART_PID_REUSED")
                return
            actual = handle.identity()
            i.validate_process(actual)
            if actual != process:
                if not logon or not _prior_boot(manager, record, residues, process, actual):
                    p.error("RESTART_PID_REUSED")
            elif not handle.exited():
                p.error(alive_reason)
    if i.windows.listener_pids(record["current"]["port"]):
        p.error("RESTART_UNKNOWN_LISTENER")
    if runtime:
        if not intent or not i.launch_matches(intent, runtime, record, manager.root):
            p.error("RESTART_RESIDUE_IDENTITY_INVALID")
        expected = {"version": i.VERSION, "selection_id": runtime["selection_id"],
                    "incarnation": runtime["incarnation"], "process": runtime["application"]}
        if legacy != expected:
            p.error("RESTART_RESIDUE_IDENTITY_INVALID")
        i.validate_process(runtime["application"])
        check(runtime["application"], "RESTART_CHILD_STILL_ALIVE")
    elif legacy:
        p.error("RESTART_RESIDUE_IDENTITY_INVALID")
    if intent:
        if (intent.get("selection_id") != record["current"]["selection_id"]
                or intent.get("application_artifact") != record["current"]["artifact"]):
            p.error("RESTART_RESIDUE_IDENTITY_INVALID")
        owner = intent.get("controller_identity")
        i.validate_process(owner)
        if owner != getattr(manager, "_controller_identity", None):
            check(owner, "RESTART_OLD_CONTROLLER_ALIVE")
    if residues != _residues(manager):
        p.error("RESTART_RESIDUE_CHANGED")
    return residues


def require_runtime(manager, record):
    from . import installation as i
    a = record["restart_policy"]["attempt"]
    runtime = i.read_record(manager.root / i.RUNTIME_RECORD_V2)
    intent = i.read_record(manager.root / i.LAUNCH_INTENT)
    if (not runtime or not intent or not i.launch_matches(intent, runtime, record, manager.root)
            or runtime["incarnation"] != a["incarnation"] or intent["operation_id"] != a["id"]
            or runtime["controller"] != manager._controller_identity
            or manager.observe_v2(record, launch_readiness=True)["status"] != "RUNNING"):
        p.error("RESTART_RUNTIME_IDENTITY_INVALID")
    return runtime


def edge(manager, expected, name, stage=None, failure=None):
    with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
        before = manager.read()
        policy = p.require_policy(before, manager.root)
        a = policy["attempt"]
        if (name == p.INTENTS[5] and before["pending"] is None and a
                and a["stage"] == "COMPLETE" and (a["id"], a["epoch"]) == expected):
            pass  # The writer additionally re-proves the exact child's death.
        else:
            a = p.require_attempt(before, expected)
        after = copy.deepcopy(before)
        if stage:
            after["restart_policy"]["attempt"]["stage"] = stage
        if name == p.INTENTS[4]:
            after["pending"] = None
            after["guard"]["mode"] = "V2_WRITABLE"
        if name == p.INTENTS[5]:
            after["restart_policy"]["attempt"].update(stage="FAILED", failure=failure)
            after["pending"] = None
            after["guard"]["mode"] = "WRITE_BLOCKED"
        return p.commit(manager, before, after, name)


def begin(manager, cause):
    from . import installation as i
    with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
        before = manager.read()
        policy = p.require_policy(before, manager.root)
        if p.own_pending(before):
            return before
        if before["pending"] is not None:
            p.error("RESTART_OTHER_PENDING")
        if policy["used_attempts"] >= policy["max_attempts"]:
            p.error("RESTART_BUDGET_EXHAUSTED")
        after = copy.deepcopy(before)
        a = {"id": uuid.uuid4().hex, "epoch": policy["epoch"],
             "number": policy["used_attempts"] + 1, "cause": cause,
             "stage": "PREPARED", "incarnation": uuid.uuid4().hex, "failure": None}
        if cause == "LOGON" and type(manager) is i.Installation:
            stamp = _optional_stamp()
            if stamp is not None:
                a["incarnation"] = _boot_incarnation(a["id"], stamp)
        after["restart_policy"].update(used_attempts=a["number"], attempt=a)
        after["pending"] = {"id": a["id"], "kind": "start", "stage": "intent",
                            "before": before["current"], "target": before["current"], "retirement": {}}
        after["guard"]["mode"] = "WRITE_BLOCKED"
        return p.commit(manager, before, after, p.INTENTS[2])


def wait_ready(manager, expected, predicate, seconds):
    from . import installation as i
    started = time.monotonic()
    deadline = started + seconds
    while True:
        fresh = manager.read()
        p.require_attempt(fresh, expected)
        p.task_bindings(manager, fresh)
        if predicate(fresh):
            return fresh
        if time.monotonic() >= deadline:
            p.error("RESTART_READINESS_TIMEOUT")
        i.progressive_poll_sleep(started, deadline)


def run(manager, record, *, cause="LOGON"):
    """Invoked after original run_selected acquired its lifetime owner lock."""
    from . import installation as i
    controller_identity(manager, record)
    while True:
        record = begin(manager, cause)
        a = record["restart_policy"]["attempt"]
        expected = (a["id"], a["epoch"])
        if a["stage"] in ("SPAWN_RESERVED", "CHILD_READ_READY"):
            # A restarted controller cannot own its predecessor's kill-on-close
            # Job. Establish actual death before retiring this consumed attempt.
            require_dead_child(manager, record)
            edge(manager, expected, p.INTENTS[5], failure="RECOVERY_INTERRUPTED")
            continue
        child = job = None
        stability_token = None
        try:
            if a["stage"] == "PREPARED":
                with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
                    fresh = manager.read()
                    p.require_attempt(fresh, expected)
                    residues = _require_dead_child(manager, fresh, logon=a["cause"] == "LOGON")
                    for name, value in residues.items():
                        if value is not None and not i.windows.remove_matching_json(
                                manager.root / name, lambda actual, value=value: actual == value):
                            p.error("RESTART_RESIDUE_CHANGED")
                record = edge(manager, expected, p.INTENTS[3], "RESIDUE_RETIRED")
            record = edge(manager, expected, p.INTENTS[3], "SPAWN_RESERVED")
            a = record["restart_policy"]["attempt"]
            application = record["current"]
            argv = i.child_launch_spec(application, manager.root, a["incarnation"])
            intent = {"operation_id": a["id"], "selection_id": application["selection_id"],
                "application_artifact": application["artifact"], "launch_incarnation": a["incarnation"],
                "expected_child_spec": argv, "controller_identity": manager._controller_identity,
                "control_revision": record["guard"]["revision"], "status": "LAUNCH_PENDING"}
            with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
                fresh = manager.read()
                if fresh != record:
                    p.error("CONTROL_DIGEST_CONFLICT")
                p.require_attempt(fresh, expected)
                controller_identity(manager, fresh)
                i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
                i.launch_checkpoint("RESTART_BEFORE_SPAWN")
                job = i.windows.ChildJob()
                child = i.windows.SuspendedApplicationChild(argv,
                    i.child_environment(application, manager.root), i._roots(application).install_root, job=job)
                i.launch_checkpoint("RESTART_AFTER_SPAWN_BEFORE_RECORD")
                identity = {"version": i.VERSION, "selection_id": application["selection_id"],
                            "incarnation": a["incarnation"], "process": child.observer.identity()}
                i.validate_runtime(identity)
                runtime = {"version": i.VERSION_V2, "controller": manager._controller_identity,
                    "application": identity["process"], "incarnation": a["incarnation"],
                    "selection_id": application["selection_id"], "control_root": str(manager.root),
                    "launch_control_revision": record["guard"]["revision"],
                    "controller_artifact": record["guard"]["controller"]["artifact"],
                    "application_artifact": application["artifact"]}
                i.atomic_record(manager.root / i.RUNTIME_RECORD, identity)
                i.atomic_record(manager.root / i.RUNTIME_RECORD_V2, runtime)
                i.launch_checkpoint("RESTART_AFTER_RECORD_BEFORE_RESUME")
                child.resume(identity)
            child_ready_timeout = i.bounded_timeout(
                "EMH_RESTART_CHILD_READY_TIMEOUT_SECONDS", 60.0, minimum=30.0, maximum=180.0
            )
            wait_ready(manager, expected,
                lambda fresh: manager.observe_v2(fresh, launch_readiness=True)["status"] == "RUNNING",
                child_ready_timeout)
            with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS), i.artifacts.verification_scope():
                fresh = manager.read()
                p.require_attempt(fresh, expected)
                require_runtime(manager, fresh)
                if i.read_record(manager.root / i.LAUNCH_INTENT) != intent:
                    p.error("RESTART_RESIDUE_CHANGED")
                intent["status"] = "LAUNCH_COMPLETE"
                i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
                _publish_boot(manager, fresh, {i.LAUNCH_INTENT: intent,
                    i.RUNTIME_RECORD: identity, i.RUNTIME_RECORD_V2: runtime})
            record = edge(manager, expected, p.INTENTS[3], "CHILD_READ_READY")
            converge_timeout = i.bounded_timeout(
                "EMH_RESTART_CONVERGE_TIMEOUT_SECONDS", 90.0, minimum=60.0, maximum=240.0
            )
            wait_ready(manager, expected,
                lambda fresh: manager.production_generation_status(fresh)["status"] == "CONVERGED",
                converge_timeout)
            record = edge(manager, expected, p.INTENTS[4], "COMPLETE")
            i.launch_checkpoint("RESTART_AFTER_ACCEPT")
            stable_since = time.monotonic()
            stability_token = _STABILITY.set((manager, manager._runtime_owner,
                a["id"], a["incarnation"], stable_since, i._execution_identity()))
            native_poll = (
                type(manager) is i.Installation
                and getattr(manager.read, "__func__", None) is i.Installation.read
            )
            record_path = manager.root / i.RECORD
            last_poll_sig = None
            last_full_poll_at = 0.0
            last_policy_attempt = None
            while not child.observer.exited(100):
                now_mono = time.monotonic()
                if (native_poll and last_poll_sig is not None
                        and (now_mono - last_full_poll_at) < 10.0
                        and not (last_policy_attempt and now_mono - stable_since >= p.STABLE_SECONDS)):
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
                policy = p.require_policy(fresh, manager.root)
                if policy["epoch"] != expected[1] or fresh["pending"] is not None:
                    p.error("RESTART_REVOKED")
                if policy["attempt"] and time.monotonic() - stable_since >= p.STABLE_SECONDS:
                    with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
                        before = manager.read()
                        p.require_policy(before, manager.root)
                        after = copy.deepcopy(before)
                        after["restart_policy"].update(used_attempts=0, attempt=None)
                        p.commit(manager, before, after, p.INTENTS[6])
                    last_poll_sig = None
                    continue
                if native_poll and pre_poll is not None:
                    try:
                        post_poll = record_path.read_bytes()
                        if post_poll == pre_poll:
                            last_poll_sig = (len(post_poll), hashlib.sha256(post_poll).digest())
                            last_full_poll_at = time.monotonic()
                            last_policy_attempt = policy["attempt"]
                        else:
                            last_poll_sig = None
                    except OSError:
                        last_poll_sig = None
            # Child death is observed through retained handle, not a caller cause.
            if manager.read()["restart_policy"]["attempt"] is not None:
                edge(manager, expected, p.INTENTS[5], failure="RECOVERY_INTERRUPTED")
            cause = "SAME_SELECTION_PROCESS_EXIT"
        except Exception:
            with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
                fresh = manager.read()
                if p.own_pending(fresh) and (fresh["restart_policy"]["attempt"]["id"],
                        fresh["restart_policy"]["epoch"]) == expected:
                    after = copy.deepcopy(fresh)
                    after["pending"] = None
                    after["restart_policy"]["attempt"].update(stage="FAILED", failure="RECOVERY_FAILED")
                    p.commit(manager, fresh, after, p.INTENTS[5])
            raise
        finally:
            # Only the job/child constructed by this invocation is owned here.
            if job is not None:
                job.close()
            if child is not None:
                child.close()
            if stability_token is not None:
                _STABILITY.reset(stability_token)


class EntryPermit:
    def __init__(self, manager, record, role, initial, *, waiting=False):
        self.manager, self.role, self.initial = manager, role, initial
        self.waiting = waiting and not initial
        self.runtime_bound = False
        self.binding = p.binding(record, manager.root)
        policy = record.get("restart_policy")
        self.epoch = policy["epoch"] if policy else None
        self.operation = record["pending"]["id"] if record["pending"] else None
        self.incarnation = (policy.get("attempt") or {}).get("incarnation") if policy else None

    def check(self):
        record = self.manager.read()
        if p.binding(record, self.manager.root) != self.binding:
            p.error("RESTART_ENTRY_BINDING_CHANGED")
        if self.initial:
            if not initial_rollout(record) or record["pending"]["id"] != self.operation:
                p.error("RESTART_ENTRY_CONTEXT_CHANGED")
        else:
            policy = p.require_policy(record, self.manager.root)
            if policy["epoch"] != self.epoch:
                p.error("RESTART_REVOKED")
            if not self.waiting and self.incarnation:
                from . import installation as i
                active = policy.get("attempt")
                observed = (active or {}).get("incarnation")
                if active is None:
                    observed = (i.read_record(self.manager.root / i.RUNTIME_RECORD_V2) or {}).get("incarnation")
                if observed != self.incarnation or active and active["stage"] == "FAILED":
                    p.error("RESTART_ENTRY_CONTEXT_CHANGED")
            if record["pending"] is not None and (not p.own_pending(record)
                    or not self.waiting and record["pending"]["id"] != self.operation):
                p.error("RESTART_ENTRY_CONTEXT_CHANGED")
        role_identity(self.manager, record, self.role)
        if self.runtime_bound:
            self._runtime(record)
        return record

    def _runtime(self, record):
        from . import installation as i
        with i.artifacts.verification_scope():
            runtime = i.read_record(self.manager.root / i.RUNTIME_RECORD_V2)
            intent = i.read_record(self.manager.root / i.LAUNCH_INTENT)
            a = record["restart_policy"]["attempt"]
            if (not runtime or not intent
                    or intent.get("status") != "LAUNCH_COMPLETE"
                    or not i.launch_matches(intent, runtime, record, self.manager.root)
                    or self.manager.observe_v2(record)["status"] != "RUNNING"
                    or a and (a["incarnation"] != runtime["incarnation"]
                        or a["id"] != intent["operation_id"]
                        or a["stage"] not in ("SPAWN_RESERVED", "CHILD_READ_READY", "COMPLETE"))
                    or self.runtime_bound and (runtime["incarnation"] != self.incarnation
                        or intent["operation_id"] != self.operation)):
                p.error("RESTART_ENTRY_RUNTIME_INVALID")
            return runtime, intent

    def seal(self):
        # Waiting can span BEGIN or retirement of an interrupted attempt. Only
        # a ready, exact instance is bound; sealed permits never switch instance.
        with self.manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
            record = self.check()
            runtime, intent = self._runtime(record)
            if record["pending"] is not None and record["pending"]["id"] != intent["operation_id"]:
                p.error("RESTART_ENTRY_CONTEXT_CHANGED")
            self.operation = intent["operation_id"]
            self.incarnation = runtime["incarnation"]
            self.waiting = False
            self.runtime_bound = True
        return self

    @contextmanager
    def guarded(self):
        with self.manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
            yield self.check()


def initial_rollout(record):
    pending = (record or {}).get("pending")
    return bool(record and record.get("restart_policy") is None and pending
                and pending.get("kind") == "rollout" and pending.get("stage") in (
                    "activation_pending", "waiting_g3", "first_write_admission_open", "first_write_attempt_bound")
                and record["guard"]["mode"] in ("WRITE_BLOCKED", "V2_WRITABLE"))


def role_identity(manager, record, role):
    from . import installation as i
    p.task_bindings(manager, record)
    roots = i._roots(record["current"])
    expected = record["guard"]["generation"]["tasks"][role]
    task = manager.scheduler.observe(expected["name"])
    if (len(task["instances"]) != 1 or task["instances"][0]["engine_pid"] != os.getpid()
            or len(task["actions"]) != 1
            or i.windows.path_key(sys.executable) != i.windows.path_key(roots.install_root / "pythonw.exe")
            or not i._argv_matches(i.windows.process_details(os.getpid())["argv"],
                [task["actions"][0]["path"], *task["actions"][0]["arguments"]])):
        p.error("RESTART_ENTRY_TASK_IDENTITY_INVALID")


def admit_entry(role, *, control_root=None, run_root=None, canonical_root=None,
                selected_runtime_root=None, timeout=60):
    """Argument paths are locators only; task+artifact+control provide authority."""
    from . import installation as i
    module_root = Path(__file__).resolve().parents[2]
    packaged = (module_root / "runtime-manifest.json").is_file()
    if not packaged and control_root is None:
        return None  # Existing source/development initialization; no installation authority.
    manager = i.Installation(control_root)
    record = manager.read()
    if not record or not record.get("current"):
        p.error("RESTART_ENTRY_CONTEXT_MISSING")
    roots = i._roots(record["current"])
    expected_run = (Path(record["guard"]["generation"]["tunnel_restart"]["runtime_attestation_locator"]).parent
                    if role == "tunnel" else roots.runtime_root)
    if (i.windows.path_key(module_root) != i.windows.path_key(roots.install_root)
            or run_root is None or i.windows.path_key(run_root) != i.windows.path_key(expected_run)
            or role == "console" and (canonical_root is None
                or i.windows.path_key(canonical_root) != i.windows.path_key(roots.data_root / "canonical-main"))
            or role == "tunnel" and (selected_runtime_root is None
                or i.windows.path_key(selected_runtime_root) != i.windows.path_key(roots.install_root))):
        p.error("RESTART_ENTRY_ROOTS_MISMATCH")
    from . import committed_upgrade
    if committed_upgrade.own_pending(record):
        return committed_upgrade.EntryPermit(manager, record, role).wait(timeout)
    if ("restart_policy" not in record and
            (record.get("root_relocation") or {}).get("role") == "TARGET" and
            (record.get("root_relocation") or {}).get("state") == "ACTIVE"):
        from .root_relocation import admit_relocation_entry
        return admit_relocation_entry(manager, record, role, timeout=timeout)
    initial = initial_rollout(record)
    if not initial:
        p.require_policy(record, manager.root)
        if record["pending"] is not None and not p.own_pending(record):
            p.error("RESTART_OTHER_PENDING")
    permit = EntryPermit(manager, record, role, initial, waiting=True)
    deadline = time.monotonic() + min(max(timeout, 0), 60)
    while True:
        fresh = permit.check()
        ready = manager.observe_v2(fresh)["status"] == "RUNNING"
        if ready and role == "tunnel":
            expected = fresh["guard"]["generation"]["tasks"]["console"]
            task = manager.scheduler.observe(expected["name"])
            ready = bool(task and task["enabled"] and task["identity"] == expected["identity"]
                         and task["state"] == 4 and len(task["instances"]) == 1)
        if ready:
            return permit if initial else permit.seal()
        if time.monotonic() >= deadline:
            p.error("RESTART_ENTRY_TIMEOUT")
        time.sleep(0.1)
