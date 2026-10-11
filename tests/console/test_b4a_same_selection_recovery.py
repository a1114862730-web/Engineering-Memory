"""Real terminal Candidate/Canonical proof and sanctioned control writes.

Explicit source-suite OS/artifact fixture inherited from rollout finalization;
no approval, ingestion, historical proof, policy, writer, CAS or lock is mocked.
"""
import copy
import os
import sys
from types import SimpleNamespace
import pytest
from test_rollout_finalization import world, submit_first
from test_no_effect_rollout_handoff import handoff_world
from test_task_identity_fenced_successor import fenced
from console_runtime import installation as i, restart_policy as p
from console_runtime import same_selection_recovery as r


@pytest.fixture
def terminal(world, monkeypatch):
    manager, path, gateway, receipt, canonical = world
    first, args = submit_first(world)
    manager.finalize_rollout(**args)
    record = manager.read()
    tasks = {v["name"]: {"identity": v["identity"], "enabled": True}
             for v in record["guard"]["generation"]["tasks"].values()}
    monkeypatch.setattr(manager.scheduler, "observe", lambda name: tasks.get(name))
    return world, tasks


def test_real_terminal_proof_enrol_and_revoke(terminal):
    (manager, path, gateway, receipt, canonical), tasks = terminal
    before = manager.read()
    completion = p.terminal_history(manager, before)
    assert completion == before["rollout_completion"]
    raw = i.artifacts.digest_file(manager.root / i.RECORD)
    result = p.configure(manager, "enrol", raw)
    assert result["status"] == "ENROLLED"
    enrolled = manager.read()
    assert enrolled["guard"]["mode"] == "V2_WRITABLE" and enrolled["pending"] is None
    with pytest.raises(i.InstallationError, match="CONTROL_DIGEST_CONFLICT"):
        p.configure(manager, "revoke", raw)
    p.configure(manager, "revoke", i.artifacts.digest_file(manager.root / i.RECORD))
    final = manager.read()
    assert final["guard"]["mode"] == "WRITE_BLOCKED" and final["restart_policy"]["epoch"] == 2
    assert final["rollout_completion"] == before["rollout_completion"]


@pytest.mark.parametrize("attack", ["candidate", "source", "checkpoint", "selection", "task", "mode", "pending"])
def test_enrol_refuses_physical_or_state_gap_without_control_effect(terminal, attack):
    (manager, path, gateway, receipt, canonical), tasks = terminal
    from test_installation_consistency import plant
    record = manager.read()
    c = record["rollout_completion"]
    if attack == "candidate": path.write_bytes(path.read_bytes().replace(b'APPROVED', b'REJECTED'))
    elif attack == "source": (canonical / "ingestion/evidence" / c["request_fingerprint"] / "source.bin").write_bytes(b'{}')
    elif attack == "checkpoint":
        cp = canonical / "checkpoints" / ("checkpoint-" + c["canonical_refs"]["checkpoint_id"] + ".json")
        cp.write_bytes(cp.read_bytes().replace(c["canonical_refs"]["checkpoint_id"].encode(), b'CHK-BROKEN'))
    elif attack == "selection":
        record["current"]["projection_restore"] = not record["current"]["projection_restore"]
        plant(manager, record)
    elif attack == "task": next(iter(tasks.values()))["enabled"] = False
    elif attack == "mode":
        manager.block_writes()
    else:
        record["pending"] = {"id": "d" * 32, "kind": "stop", "stage": "intent", "before": record["current"], "target": record["current"], "retirement": {}}
        plant(manager, record)
    raw = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(Exception) as exc:
        p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))
    # A concrete diagnostic must exist; schema/journal corruption may be raised
    # by the owning reader rather than wrapped as a restart-specific error.
    if attack == "candidate":
        from console_runtime.candidate_store import CandidateStoreCorruptError
        assert isinstance(exc.value, CandidateStoreCorruptError)
    elif attack == "checkpoint":
        from runtime.checkpoint import CorruptionError
        assert isinstance(exc.value, CorruptionError) and "checkpoint_id" in str(exc.value)
    else:
        expected = {"candidate": "RESTART_TERMINAL_CANDIDATE_CONFLICT",
                    "source": "RESTART_TERMINAL_RECEIPT_CONFLICT",
                    "selection": "RESTART_TERMINAL_SUCCESSOR_INVALID",
                    "task": "RESTART_TASK_CHANGED", "mode": "RESTART_ENROL_PRECONDITION",
                    "pending": "RESTART_ENROL_PRECONDITION"}
        assert exc.value.code == expected[attack]
    assert (manager.root / i.RECORD).read_bytes() == raw


def test_direct_new_intent_requires_real_carrier_and_lock(terminal):
    (manager, *_), tasks = terminal
    before = manager.read()
    p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))
    after = p.revoke_proposal(manager.read(), "STOP")
    after["guard"]["revision"] += 1
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_WRITE_WITHOUT_LOCK"):
        manager.save(after, intent=i.WriteIntent.V2_RESTART_POLICY_REVOKE,
                     expected_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD))


def test_role_wait_has_no_final_generation_cycle(monkeypatch):
    from test_b4a_restart_policy import enrolled, start
    record = start(enrolled())
    called = []
    manager = SimpleNamespace(read=lambda: record)
    monkeypatch.setattr(p, "task_bindings", lambda *a: None)
    r.wait_ready(manager, (record["pending"]["id"], 1), lambda value: called.append(value) or True, 1)
    assert called == [record]


def test_wait_timeout_and_revocation(monkeypatch):
    from test_b4a_restart_policy import enrolled, start
    record = start(enrolled())
    manager = SimpleNamespace(read=lambda: record)
    monkeypatch.setattr(p, "task_bindings", lambda *a: None)
    with pytest.raises(i.InstallationError, match="RESTART_READINESS_TIMEOUT"):
        r.wait_ready(manager, (record["pending"]["id"], 1), lambda _: False, 0)
    record["restart_policy"].update(enabled=False, epoch=2, revocation_reason="STOP")
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        r.wait_ready(manager, (record["pending"]["id"], 1), lambda _: True, 0)


@pytest.fixture
def controller_world(terminal, monkeypatch):
    """Real writer/lock/policy, deterministic child/Scheduler observation only."""
    (manager, *_), tasks = terminal
    p.configure(manager, "enrol", i.artifacts.digest_file(manager.root / i.RECORD))
    record = manager.read()
    owner = i.WriterLock(str(manager.root / "runtime-owner"))
    owner.acquire()
    manager._runtime_owner = owner
    real_process = i.windows.ProcessHandle
    with real_process(os.getpid()) as handle:
        manager._controller_identity = handle.identity()
    spec = i.controller_launch_spec(record["guard"]["controller"], manager.root)
    task = tasks[record["guard"]["controller"]["task_name"]]
    task.update(instances=[{"engine_pid": os.getpid()}], actions=[{"path": spec[0], "arguments": spec[1:]}])
    monkeypatch.setattr(sys, "executable", spec[0])
    monkeypatch.setattr(i.windows, "process_details", lambda pid: {"argv": spec, "parent_pid": os.getpid()})
    observers = {}
    effects = []
    class Observer:
        def __init__(self, pid):
            self.pid = pid
            self.alive = False
            self.polls = 0
        def identity(self):
            return {"pid": self.pid, "creation_time": 123456 + self.pid,
                    "executable": spec[0], "owner_sid": i.windows.current_sid()}
        def exited(self, timeout=0):
            if timeout == 100:
                self.polls += 1
                if self.polls >= 2: self.alive = False
            return not self.alive
        def __enter__(self): return self
        def __exit__(self, *args): pass
    class Job:
        def __init__(self): self.child = None
        def close(self):
            if self.child: self.child.alive = False
    class Child:
        def __init__(self, argv, environment, cwd, *, job):
            self.observer = Observer(95000 + len(observers))
            observers[self.observer.pid] = self.observer
            job.child = self.observer
            effects.append(("SPAWN", manager.read()["restart_policy"]["used_attempts"], manager.read()["guard"]["mode"]))
        def resume(self, identity):
            assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
            self.observer.alive = True
        def close(self): pass
    monkeypatch.setattr(i.windows, "ProcessHandle", lambda pid: observers[pid] if pid in observers else real_process(pid))
    monkeypatch.setattr(i.windows, "ChildJob", Job)
    monkeypatch.setattr(i.windows, "SuspendedApplicationChild", Child)
    monkeypatch.setattr(manager, "observe_v2", lambda record, launch_readiness=False: {
        "status": "RUNNING" if any(x.alive for x in observers.values()) else "INSTALLED_STOPPED"})
    try:
        yield manager, effects, observers
    finally:
        owner.release()


def test_controller_three_attempts_are_durable_before_spawn(controller_world):
    manager, effects, _ = controller_world
    with pytest.raises(i.InstallationError, match="RESTART_BUDGET_EXHAUSTED"):
        r.run(manager, manager.read())
    assert effects == [("SPAWN", n, "WRITE_BLOCKED") for n in (1, 2, 3)]
    record = manager.read()
    assert record["restart_policy"]["used_attempts"] == 3
    # On last child exit BEGIN refusal must leave the writer safely fenced.
    assert record["pending"] is None
    assert record["guard"]["mode"] == "WRITE_BLOCKED"


def test_interrupted_reservation_consumed_once_then_next_attempt(controller_world):
    manager, effects, _ = controller_world
    before = r.begin(manager, "LOGON")
    expected = (before["pending"]["id"], 1)
    assert r.begin(manager, "LOGON")["pending"]["id"] == expected[0]
    r.edge(manager, expected, p.INTENTS[3], "RESIDUE_RETIRED")
    r.edge(manager, expected, p.INTENTS[3], "SPAWN_RESERVED")
    with pytest.raises(i.InstallationError, match="RESTART_BUDGET_EXHAUSTED"):
        r.run(manager, manager.read())
    assert effects == [("SPAWN", 2, "WRITE_BLOCKED"), ("SPAWN", 3, "WRITE_BLOCKED")]


@pytest.mark.parametrize("point", ["RESTART_BEFORE_SPAWN", "RESTART_AFTER_SPAWN_BEFORE_RECORD", "RESTART_AFTER_RECORD_BEFORE_RESUME"])
def test_injected_interruption_retains_budget_and_write_fence(controller_world, monkeypatch, point):
    manager, effects, observers = controller_world
    def crash(stage):
        if stage == point: raise RuntimeError(point)
    monkeypatch.setattr(i, "launch_checkpoint", crash)
    with pytest.raises(RuntimeError, match=point): r.run(manager, manager.read())
    record = manager.read()
    assert record["guard"]["mode"] == "WRITE_BLOCKED"
    assert record["restart_policy"]["used_attempts"] == 1
    assert record["restart_policy"]["attempt"]["stage"] == "FAILED"
    assert all(not x.alive for x in observers.values())


def test_maintenance_revokes_own_attempt_and_late_advance(controller_world):
    manager, effects, _ = controller_world
    before = r.begin(manager, "LOGON")
    manager.block_writes()
    record = manager.read()
    assert record["pending"] is None and record["restart_policy"]["enabled"] is False
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        r.edge(manager, (before["pending"]["id"], 1), p.INTENTS[3], "RESIDUE_RETIRED")
    assert not effects


def test_caller_wall_clock_cannot_forge_stable_window(controller_world):
    manager, _, _ = controller_world
    record = r.begin(manager, "LOGON")
    a = record["restart_policy"]["attempt"]
    manager._restart_stability = (a["id"], a["incarnation"], -1000000)
    with pytest.raises(i.InstallationError, match="RESTART_STABILITY_NOT_PROVEN"):
        r.require_stability(manager, record)


def test_second_owner_cannot_acquire_same_lifetime_lease(controller_world):
    manager, _, _ = controller_world
    second = i.WriterLock(str(manager.root / "runtime-owner"))
    with pytest.raises(i.WriterAlreadyActiveError):
        second.acquire()


def test_other_pending_only_classified_and_preserved(controller_world):
    manager, effects, _ = controller_world
    from test_installation_consistency import plant
    record = manager.read()
    record["pending"] = {"id": "9" * 32, "kind": "stop", "stage": "intent", "before": record["current"], "target": record["current"], "retirement": {}}
    record["guard"]["mode"] = "WRITE_BLOCKED"
    plant(manager, record)
    before = (manager.root / i.RECORD).read_bytes()
    assert p.configure(manager, "status")["pending_class"] == "OTHER_READ_ONLY"
    with pytest.raises(i.InstallationError, match="RESTART_OTHER_PENDING"):
        r.begin(manager, "LOGON")
    assert before == (manager.root / i.RECORD).read_bytes() and not effects


def test_real_successor_marker_and_real_completion_proof(fenced, monkeypatch):
    from test_installation_consistency import plant, m7_phase
    from console_runtime import rollout_handoff as h
    (manager, path, gateway, old_receipt, canonical), card, predecessor = fenced
    assert h.execute(manager, card, "a" * 64)["status"] == "HANDOFF_PREPARED"
    record = manager.read()
    historical_marker = copy.deepcopy(record["rollout_handoff"])
    # Synthetic OS ready fixture, exactly like the existing finalization world.
    # Successor marker, Receipt/approval/ingestion/finalize and terminal proof
    # execute the actual product; this unit case is not packaged OS acceptance.
    record["current"] = copy.deepcopy(record["pending"]["target"])
    record["pending"]["stage"] = "waiting_g3"
    record["pending"]["retirement"]["boot_after"] = "boot-before"
    record["guard"]["mode"] = "V2_WRITABLE"
    plant(manager, record)
    _, fp = h.receipt_binding(card["new_receipt"])
    m7_phase(manager, "admit-first-write", request_fingerprint=fp)
    submitted = gateway.submit_engineering_receipt(card["new_receipt"], transport="CLI")
    assert submitted["ingestion_status"] == "ACCEPTED", submitted
    record = manager.read()
    manager.finalize_rollout(operation_id=record["pending"]["id"],
        expected_revision=record["guard"]["revision"],
        expected_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD))
    record = manager.read()
    assert record["rollout_handoff"] == historical_marker
    assert historical_marker["predecessor"] == predecessor["rollout_handoff"]
    assert p.terminal_history(manager, record)["receipt_id"] == submitted["receipt_id"]
    bad = copy.deepcopy(record)
    bad["rollout_handoff"]["new_request_fingerprint"] = "0" * 64
    with pytest.raises(i.InstallationError) as exc:
        p.terminal_history(manager, bad)
    assert exc.value.code in ("RESTART_TERMINAL_MARKER_CONFLICT", "HANDOFF_RECORD_INVALID", "SUCCESSOR_RECORD_INVALID")


@pytest.mark.parametrize("event", ["child_exit", "runner_denial", "owner_revoke"])
def test_initial_controller_enrol_bridge_preserves_new_runner_authority(tmp_path, monkeypatch, event):
    """Drive the real old loop with an explicit concurrent-enrol fixture.

    Real enrol proof is covered above. This isolates dispatch, owned cleanup,
    and exclusion of the legacy recovery publisher after delegation.
    """
    from test_c2b_c4_4156_recovery_reachability import _controller
    from test_installation_consistency import plant
    from test_b4a_restart_policy import completed
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at="after_completion")
    monkeypatch.setattr(i, "application_write_mode", lambda selection: "V2_WRITABLE")
    monkeypatch.setattr(i, "validate_selection", lambda selection: None)
    real_save = manager.save
    writes, dispatch = [], []
    def save(value, *, intent, **kwargs):
        writes.append(intent.name)
        result = real_save(value, intent=intent, **kwargs)
        if intent == i.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE:
            fresh = manager.read()
            fresh["rollout_completion"] = completed()["rollout_completion"]
            fresh["restart_policy"] = {"version": p.VERSION, "policy_id": "f" * 32,
                "enabled": event != "owner_revoke", "epoch": 1 if event != "owner_revoke" else 2,
                "binding": p.binding(fresh, manager.root), "causes": p.CAUSES[:],
                "max_attempts": 3, "used_attempts": 0, "attempt": None,
                "revocation_reason": "OWNER_REVOKED" if event == "owner_revoke" else None}
            if event == "owner_revoke": fresh["guard"]["mode"] = "WRITE_BLOCKED"
            plant(manager, fresh)
        return result
    monkeypatch.setattr(manager, "save", save)
    def runner(actual, fresh, *, cause):
        dispatch.append((actual is manager, cause, fresh["pending"]))
        p.require_policy(fresh, actual.root)
        if event == "runner_denial": raise i.InstallationError("RESTART_BUDGET_EXHAUSTED")
        return 17
    monkeypatch.setattr(r, "run", runner)
    if event == "owner_revoke":
        real_child = i.windows.SuspendedApplicationChild
        def child(*args, **kwargs):
            value = real_child(*args, **kwargs)
            value.observer.exited = lambda timeout=0: False
            return value
        monkeypatch.setattr(i.windows, "SuspendedApplicationChild", child)
    try:
        if event == "runner_denial":
            with pytest.raises(i.InstallationError, match="RESTART_BUDGET_EXHAUSTED"):
                i.run_controller(manager, record)
        else:
            assert i.run_controller(manager, record) == (0 if event == "owner_revoke" else 17)
    finally:
        manager._runtime_owner.release()
    assert "V2_CONTROL_RECOVERY_REQUIRED" not in writes
    assert dispatch == ([] if event == "owner_revoke" else [(True, "SAME_SELECTION_PROCESS_EXIT", None)])
    assert manager.read()["guard"]["mode"] == ("WRITE_BLOCKED" if event == "owner_revoke" else "V2_WRITABLE")
