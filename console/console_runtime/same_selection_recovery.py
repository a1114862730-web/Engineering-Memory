"""Bounded recovery inside the existing selected controller and role entries."""
import copy
from contextlib import contextmanager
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


def require_dead_child(manager, record):
    """Zero termination authority: ambiguous/live/reused process means refusal."""
    from . import installation as i
    runtime = i.read_record(manager.root / i.RUNTIME_RECORD_V2)
    legacy = i.read_record(manager.root / i.RUNTIME_RECORD)
    intent = i.read_record(manager.root / i.LAUNCH_INTENT)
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
        try:
            with i.windows.ProcessHandle(runtime["application"]["pid"]) as handle:
                if handle.identity() != runtime["application"]:
                    p.error("RESTART_PID_REUSED")
                if not handle.exited():
                    p.error("RESTART_CHILD_STILL_ALIVE")
        except i.windows.ProcessNotRunning:
            pass
    elif legacy:
        p.error("RESTART_RESIDUE_IDENTITY_INVALID")
    if intent:
        if (intent.get("selection_id") != record["current"]["selection_id"]
                or intent.get("application_artifact") != record["current"]["artifact"]):
            p.error("RESTART_RESIDUE_IDENTITY_INVALID")
        owner = intent.get("controller_identity")
        i.validate_process(owner)
        if owner != getattr(manager, "_controller_identity", None):
            try:
                with i.windows.ProcessHandle(owner["pid"]) as handle:
                    if handle.identity() != owner:
                        p.error("RESTART_PID_REUSED")
                    if not handle.exited():
                        p.error("RESTART_OLD_CONTROLLER_ALIVE")
            except i.windows.ProcessNotRunning:
                pass
    return {name: i.read_record(manager.root / name)
            for name in (i.LAUNCH_INTENT, i.RUNTIME_RECORD, i.RUNTIME_RECORD_V2)}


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
        after["restart_policy"].update(used_attempts=a["number"], attempt=a)
        after["pending"] = {"id": a["id"], "kind": "start", "stage": "intent",
                            "before": before["current"], "target": before["current"], "retirement": {}}
        after["guard"]["mode"] = "WRITE_BLOCKED"
        return p.commit(manager, before, after, p.INTENTS[2])


def wait_ready(manager, expected, predicate, seconds):
    deadline = time.monotonic() + seconds
    while True:
        fresh = manager.read()
        p.require_attempt(fresh, expected)
        p.task_bindings(manager, fresh)
        if predicate(fresh):
            return fresh
        if time.monotonic() >= deadline:
            p.error("RESTART_READINESS_TIMEOUT")
        time.sleep(0.1)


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
                    residues = require_dead_child(manager, fresh)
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
            wait_ready(manager, expected,
                lambda fresh: manager.observe_v2(fresh, launch_readiness=True)["status"] == "RUNNING", 30)
            with manager.locked(timeout=CONTROL_LOCK_WAIT_SECONDS):
                fresh = manager.read()
                p.require_attempt(fresh, expected)
                require_runtime(manager, fresh)
                if i.read_record(manager.root / i.LAUNCH_INTENT) != intent:
                    p.error("RESTART_RESIDUE_CHANGED")
                intent["status"] = "LAUNCH_COMPLETE"
                i.atomic_record(manager.root / i.LAUNCH_INTENT, intent)
            record = edge(manager, expected, p.INTENTS[3], "CHILD_READ_READY")
            wait_ready(manager, expected,
                lambda fresh: manager.production_generation_status(fresh)["status"] == "CONVERGED", 60)
            record = edge(manager, expected, p.INTENTS[4], "COMPLETE")
            i.launch_checkpoint("RESTART_AFTER_ACCEPT")
            stable_since = time.monotonic()
            stability_token = _STABILITY.set((manager, manager._runtime_owner,
                a["id"], a["incarnation"], stable_since, i._execution_identity()))
            while not child.observer.exited(100):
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
            self.operation = intent["operation_id"]
            self.incarnation = runtime["incarnation"]
            self.waiting = False
            self.runtime_bound = True
            self.check()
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
