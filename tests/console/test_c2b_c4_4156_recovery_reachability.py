"""C4 4156 RECOVERY AUTHORITY -- writer reachability of the two recovery windows.

The frozen Phase A matrix recorded DENY cells at anchor 4156 for two pre-states, and the C4
deriver classified them `PROPOSE_NARROW_CHANGE`.  The product source says otherwise, so these
tests drive the REAL `run_controller` and assert the DURABLE outcome:

  A) the 4049-equivalent flatten bind (line 5307) is durable and the store replacement at 5310
     fails before the 4057-equivalent mode publish at 5315, so the record the 4156 handler
     re-reads is `WRITE_BLOCKED` + a BOUND operation + a non-rollout pending = class V2_RECOVERY.
     The handler publishes RECOVERY_REQUIRED, advances the revision and PRESERVES the operation,
     so the legitimate write is V2_RECOVERY -> V2_RECOVERY.

  B) after the 4057-equivalent publish at 5315 the durable record is `LEGACY_ACTIVE` with the
     operation cleared and the pending still resident = class V2_LEGACY_ACTIVE; any later
     failure in the same try region (here the launch checkpoint at 5333) reaches the handler,
     so the legitimate write is V2_LEGACY_ACTIVE -> V2_RECOVERY.

Both tests fail if `authorize_control_write` refuses that write: the refusal is raised INSIDE the
handler, which (i) replaces the original failure with a policy error and (ii) leaves the durable
record without a proven recovery state -- the exact "secondary policy error" the card forbids.

The pre-state image is planted with the repository's `plant()` helper (the same technique the
consistency suite uses) and is byte-for-byte what the sanctioned `request("start")` write leaves
behind: mode WRITE_BLOCKED with a start pending.  Every transition UNDER TEST is executed by the
real curated writer; nothing here calls `authorize_control_write` directly.
"""
import copy
import pathlib
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT),
                str(pathlib.Path(__file__).resolve().parent)]

from console_runtime import candidate_store_maintenance as maintenance  # noqa: E402
from console_runtime import installation as install  # noqa: E402
from test_candidate_store_write_fence import make_control  # noqa: E402
from test_installation_consistency import plant  # noqa: E402


class InjectedFailure(RuntimeError):
    """The failure the product must survive with a PROVEN durable recovery state."""


@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    """Only `validate_selection`: these are policy fixtures, not installable selections."""
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


def _controller(tmp_path, monkeypatch, *, fail_at):
    """A real Installation whose `run_controller` walks the LEGACY_ACTIVE flatten arm.

    `fail_at` is `"replace_flattened"` for window A and `"launch_checkpoint"` for window B: both
    sit inside the same `try`, on either side of the 4057-equivalent publish.
    """
    manager, legacy_path, original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    record["guard"]["mode"] = "WRITE_BLOCKED"
    record["pending"] = {"id": "a" * 32, "kind": "start", "before": record["current"],
                         "target": record["current"], "stage": "intent", "retirement": {}}
    plant(manager, record)
    selected = record["current"]

    # the production store the flatten arm rewrites
    store = pathlib.Path(record["guard"]["production"]["path"])
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(b"legacy-store-bytes\n")

    owner = {"pid": __import__("os").getpid(), "creation_time": 1001,
             "executable": str(install._roots(selected).install_root / "pythonw.exe"),
             "owner_sid": "synthetic-owner"}
    monkeypatch.setattr(install.sys, "executable", owner["executable"])
    monkeypatch.setattr(manager, "_verify", lambda selection: None)
    monkeypatch.setattr(manager, "_verify_stores", lambda selection: None)
    monkeypatch.setattr(install, "application_write_mode", lambda selection: "LEGACY_ACTIVE")
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    spec = install.controller_launch_spec(selected, manager.root)
    task = {"identity": selected["task_identity"], "state": 4, "enabled": True,
            "instances": [{"engine_pid": __import__("os").getpid()}],
            "actions": [{"path": spec[0], "arguments": spec[1:]}]}
    manager.scheduler = SimpleNamespace(observe=lambda _: task)
    owner_handle = SimpleNamespace(identity=lambda: owner, exited=lambda: False)
    monkeypatch.setattr(install.windows, "ProcessHandle",
                        lambda pid: __import__("contextlib").nullcontext(owner_handle))
    manager._controller_identity = owner
    manager._runtime_owner = install.WriterLock(str(manager.root / "runtime-owner"))
    manager._runtime_owner.acquire()
    monkeypatch.setattr(install, "_wait", lambda predicate, timeout: predicate())
    # the legacy restart surfaces are already suppressed in this fixture
    monkeypatch.setattr(manager, "suppress_task", lambda name: {})
    monkeypatch.setattr(manager, "observe_v2", lambda record, **kw: {"status": "RUNNING"})

    # the store maintenance the flatten arm calls: durable bind, then either the replacement or
    # a later checkpoint fails, so the handler's pre-state differs between the two windows.
    monkeypatch.setattr(maintenance, "observe_store", lambda path: {"class": maintenance.PURE_LEGACY})
    monkeypatch.setattr(maintenance, "flatten_bytes", lambda data: b"flattened\n")
    if fail_at == "replace_flattened":
        def explode(*args, **kwargs):
            raise InjectedFailure("INJECTED_AFTER_OPERATION_BIND_BEFORE_MODE_PUBLISH")
        monkeypatch.setattr(maintenance, "replace_flattened", explode)
        monkeypatch.setattr(install, "launch_checkpoint", lambda stage: None)
    elif fail_at == "launch_checkpoint":
        monkeypatch.setattr(maintenance, "replace_flattened", lambda *a, **k: None)

        def checkpoint(stage):
            if stage == "CRASH_BEFORE_SPAWN":
                raise InjectedFailure("INJECTED_AFTER_MODE_PUBLISH")
        monkeypatch.setattr(install, "launch_checkpoint", checkpoint)
    else:
        # "after_completion": the launch really happens, the non-rollout completion write clears
        # the pending, and the post-completion child observation is what fails.  The child stub
        # reports the 100 ms wait as exited, so the `while ... else` at 5375-5383 raises
        # UNEXPECTED_CHILD_EXIT_NO_RESTART -- a genuine product failure inside the same try.
        monkeypatch.setattr(maintenance, "replace_flattened", lambda *a, **k: None)
        monkeypatch.setattr(install, "launch_checkpoint", lambda stage: None)
        child_identity = {**owner, "pid": __import__("os").getpid() + 100000,
                          "creation_time": 1002}

        class _Observer(object):
            def identity(self):
                return child_identity

            def exited(self, timeout=0):
                return timeout == 100

        class _Child(object):
            def __init__(self, argv, env, cwd, *, job):
                self.observer, self.process = _Observer(), 77

            def resume(self, identity):
                return None

            def close(self):
                return None

        class _Job(object):
            def close(self):
                return None

        monkeypatch.setattr(install.windows, "SuspendedApplicationChild", _Child)
        monkeypatch.setattr(install.windows, "ChildJob", _Job)
    return manager, record, legacy_path


def test_operation_bound_nonrollout_recovery_is_a_legitimate_window(tmp_path, monkeypatch):
    """Window A: V2_RECOVERY -> V2_RECOVERY, with the durable operation PRESERVED."""
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at="replace_flattened")

    with pytest.raises(InjectedFailure) as failure:
        install.run_controller(manager, record)
    assert not isinstance(failure.value, install.InstallationError), (
        "the handler raised a POLICY error instead of proving the recovery state")

    durable = manager.read()
    assert durable["guard"]["mode"] == "RECOVERY_REQUIRED", (
        "the recovery state was not proven: the durable mode never moved")
    assert durable["guard"]["operation"] is not None, (
        "the handler must PRESERVE the durable operation")
    assert durable["guard"]["operation"]["id"] == record["pending"]["id"]
    assert durable["pending"]["kind"] == "start"
    # the 4049-equivalent bind does NOT bump the revision (4056 is the only bump on that
    # path); the handler adds exactly one
    assert durable["guard"]["revision"] == record["guard"]["revision"] + 1


def test_legacy_active_nonrollout_recovery_is_a_legitimate_window(tmp_path, monkeypatch):
    """Window B: V2_LEGACY_ACTIVE -> V2_RECOVERY, with the operation already released."""
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at="launch_checkpoint")

    with pytest.raises(InjectedFailure) as failure:
        install.run_controller(manager, record)
    assert not isinstance(failure.value, install.InstallationError), (
        "the handler raised a POLICY error instead of proving the recovery state")

    durable = manager.read()
    assert durable["guard"]["mode"] == "RECOVERY_REQUIRED", (
        "the recovery state was not proven: the durable mode never moved")
    assert durable["guard"]["operation"] is None
    assert durable["pending"]["kind"] == "start"


@pytest.mark.parametrize("fail_at,expected_source", [
    ("replace_flattened", "V2_RECOVERY"),
    ("launch_checkpoint", "V2_LEGACY_ACTIVE")])
def test_the_windows_are_reached_with_the_classes_the_authority_names(
        tmp_path, monkeypatch, fail_at, expected_source):
    """The pre-state classes are MEASURED at the handler, not argued from the frozen matrix.

    The probe is installed after the fixture is built, so the captures are exactly the writes
    `run_controller` performs: the 4057-equivalent publish in window B, and the handler's own
    recovery write in both windows.
    """
    seen = []
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at=fail_at)
    real_authorize = install.authorize_control_write

    def probe(intent, authoritative, proposed):
        seen.append((install.classify_control_record(authoritative),
                     install.classify_control_record(proposed),
                     install._changed_fields(authoritative, proposed)))
        return real_authorize(intent, authoritative, proposed)

    monkeypatch.setattr(install, "authorize_control_write", probe)
    with pytest.raises(InjectedFailure):
        install.run_controller(manager, record)

    assert seen, "the handler never attempted its recovery save"
    source, target, changed = seen[-1]
    assert source == expected_source, seen
    assert target == "V2_RECOVERY", seen
    assert set(changed) == {"/guard/mode", "/guard/revision"}, seen


def test_already_recovery_required_nonrollout_recovery_is_a_legitimate_window(tmp_path,
                                                                               monkeypatch):
    """Window C (operator-approved): V2_RECOVERY -> V2_RECOVERY, revision-only.

    `run_selected` gates a V2 record only on the controller selection_id, so the controller can be
    re-invoked while the durable mode is already RECOVERY_REQUIRED; the loop-head refusal at 5280
    is raised from INSIDE the try, and the handler's mode assignment is then a no-op, so the
    realized write is exactly revision + 1.  The original RUNTIME_NOT_SELECTED_OR_FENCED may still
    be re-raised afterwards -- what must NOT happen is the recovery save being refused and the
    original failure being replaced by WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED.
    """
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at="launch_checkpoint")
    record["guard"]["mode"] = "RECOVERY_REQUIRED"
    record["guard"]["operation"] = None
    plant(manager, record)
    before = copy.deepcopy(manager.read())

    with pytest.raises(install.InstallationError) as failure:
        install.run_controller(manager, record)
    assert failure.value.code != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", (
        "the recovery save was refused, so no durable recovery state is proven")
    assert failure.value.code == "RUNTIME_NOT_SELECTED_OR_FENCED"

    durable = manager.read()
    assert durable["guard"]["mode"] == "RECOVERY_REQUIRED"
    assert durable["guard"]["revision"] == before["guard"]["revision"] + 1
    assert install.classify_control_record(durable) == "V2_RECOVERY"
    # every other field is byte-semantically unchanged
    untouched = copy.deepcopy(durable)
    untouched["guard"]["revision"] = before["guard"]["revision"]
    assert untouched == before


def test_legacy_active_no_pending_recovery_is_reached_after_the_completion_write(
        tmp_path, monkeypatch):
    """Window D: the no-pending sibling, EXECUTED rather than argued.

    The real product performs the non-rollout launch-completion write (which clears the pending),
    then the child exits and the post-completion observation raises
    UNEXPECTED_CHILD_EXIT_NO_RESTART inside the same try.  The record the handler re-reads is
    therefore LEGACY_ACTIVE with `pending` and `guard.operation` both null: class V2_LEGACY_ACTIVE.
    """
    manager, record, _ = _controller(tmp_path, monkeypatch, fail_at="after_completion")
    initial_revision = record["guard"]["revision"]
    probes = []
    real_authorize = install.authorize_control_write

    def probe(intent, authoritative, proposed):
        probes.append((intent.name,
                       install.classify_control_record(authoritative),
                       install.classify_control_record(proposed),
                       tuple(sorted(install._changed_fields(authoritative, proposed)))))
        return real_authorize(intent, authoritative, proposed)

    monkeypatch.setattr(install, "authorize_control_write", probe)
    with pytest.raises(install.InstallationError) as failure:
        install.run_controller(manager, record)

    completions = [entry for entry in probes if entry[0] == "V2_NONROLLOUT_LAUNCH_COMPLETE"]
    assert completions, "the non-rollout launch-completion write never ran: %s" % (probes,)
    assert completions[0][1] == "V2_LEGACY_ACTIVE", completions
    assert completions[0][3] == ("/pending",), completions

    recovery = [entry for entry in probes if entry[0] == "V2_CONTROL_RECOVERY_REQUIRED"]
    assert recovery, "the handler never attempted its recovery save: %s" % (probes,)
    assert recovery[-1][1] == "V2_LEGACY_ACTIVE", recovery
    assert recovery[-1][2] == "V2_RECOVERY", recovery
    assert recovery[-1][3] == ("/guard/mode", "/guard/revision"), recovery

    assert failure.value.code != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", (
        "the recovery save was refused, so no durable recovery state is proven")
    assert failure.value.code == "UNEXPECTED_CHILD_EXIT_NO_RESTART"

    durable = manager.read()
    assert durable["guard"]["mode"] == "RECOVERY_REQUIRED"
    assert durable["pending"] is None and durable["guard"]["operation"] is None
    assert durable["guard"]["revision"] == initial_revision + 2


# --------------------------------------------------------------- section 10: the boundaries

def _fixtures():
    from test_c2b_write_intent_transition_policy import (_operation, _pending, _rollout,
                                                          _rollout_operation, _v2)
    return _operation, _pending, _rollout, _rollout_operation, _v2


def _refused(authoritative, proposed, intent_name="V2_CONTROL_RECOVERY_REQUIRED"):
    """Refused as a POLICY denial, never as a schema accident (the C4 attribution rule)."""
    intent = getattr(install.WriteIntent, intent_name)
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, proposed)
    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", \
        (intent_name, failure.value.code)
    return True


def test_the_two_granted_windows_do_not_widen_into_a_broad_source_grant():
    """Section 10: the boundaries the correction must NOT cross, asserted one by one."""
    _operation, _pending, _rollout, _rollout_operation, _v2 = _fixtures()
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED

    def recovery(record):
        proposed = copy.deepcopy(record)
        proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
        proposed["guard"]["revision"] += 1
        return proposed

    # CONTROL: the two granted windows are authorized
    bound = _v2("WRITE_BLOCKED", pending=_pending("start", "intent"), operation=_operation())
    install.authorize_control_write(intent, bound, recovery(bound))
    legacy = _v2("LEGACY_ACTIVE", pending=_pending("transfer", "intent"))
    install.authorize_control_write(intent, legacy, recovery(legacy))

    # (1) an impossible LEGACY_ACTIVE state with a bound operation is not a window.  The class is
    # V2_RECOVERY, not V2_LEGACY_ACTIVE, so the legacy branch cannot reach it -- and this is the
    # proof that the pins are class-faithful rather than name-based.
    impossible = _v2("LEGACY_ACTIVE", pending=_pending("start", "intent"),
                     operation=_operation())
    assert install.classify_control_record(impossible) == "V2_RECOVERY"
    _refused(impossible, recovery(impossible))

    # (2) V2_RECOVERY with an unrelated pending kind: stop/uninstall never reach the 5307 bind
    for kind in ("stop", "uninstall"):
        unrelated = _v2("WRITE_BLOCKED", pending=_pending(kind, "intent"),
                        operation=_operation())
        _refused(unrelated, recovery(unrelated))

    # (3) a rollout pending belongs to the ROLLOUT window, not to the two non-rollout grants
    rollout_pending = _rollout()
    rollout = _v2("WRITE_BLOCKED", pending=rollout_pending,
                  operation=_rollout_operation(rollout_pending))
    install.authorize_control_write(intent, rollout, recovery(rollout))

    # (4) a proposal that CLEARS the operation is outside the granted projection
    cleared = recovery(bound)
    cleared["guard"]["operation"] = None
    _refused(bound, cleared)

    # (5) a proposal that MUTATES the pending is outside the granted projection
    mutated = recovery(bound)
    mutated["pending"]["stage"] = "selected"
    _refused(bound, mutated)

    # (6) an ordinary intent may not perform the same recovery mutation.  V2_CONTROL_RECOVERY
    # is deliberately NOT used here: its 3012 arm models the same transition shape inside
    # recover_control, so sharing it is by design and not a leak.
    _refused(bound, recovery(bound), intent_name="V2_WRITER_CHECKPOINT")
    _refused(legacy, recovery(legacy), intent_name="V2_LEGACY_MODE_PUBLISH")


def test_the_granted_branches_are_pinned_to_their_measured_windows():
    """The branch table itself: exact pins, disjoint from every other branch of the intent."""
    branches = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED]
    by_source = {}
    for branch in branches:
        for source in branch["sources"]:
            by_source.setdefault(source, []).append(branch)
    assert "V2_RECOVERY" in by_source and "V2_LEGACY_ACTIVE" in by_source, (
        "the two proven windows are not modelled")
    operation_bound = [branch for branch in by_source["V2_RECOVERY"]
                       if branch.get("modes") == ["WRITE_BLOCKED"]]
    assert len(operation_bound) == 1, by_source["V2_RECOVERY"]
    assert operation_bound[0]["operation"] == ["bound"]
    assert operation_bound[0]["pending_kinds"] == ["start", "transfer"]
    assert operation_bound[0]["projection"] == ("guard/mode", "guard/revision")
    # two legacy windows: WITH a start/transfer pending, and the post-completion NO-pending one
    legacy = sorted(by_source["V2_LEGACY_ACTIVE"],
                    key=lambda branch: [str(kind) for kind in branch["pending_kinds"]])
    assert len(legacy) == 2, legacy
    assert [branch["operation"] for branch in legacy] == [["none"], ["none"]]
    assert [branch["pending_kinds"] for branch in legacy] == [[None], ["start", "transfer"]]
    assert all(branch["fields"] == ["/guard/mode", "/guard/revision"] for branch in legacy)
    already = [branch for branch in by_source["V2_RECOVERY"]
               if branch.get("modes") == ["RECOVERY_REQUIRED"]]
    assert len(already) == 1, by_source["V2_RECOVERY"]
    assert already[0]["fields"] == ["/guard/revision"]
    assert already[0]["projection"] == ("guard/revision",)
    assert already[0]["targets"] == ["V2_RECOVERY"]
    # Every branch of the intent is still pairwise separated: a distinct field signature, or a
    # disjoint source class, or a disjoint declared pre-state pin -- the Phase B separability
    # rule.  The two legacy windows share both their signature and their source class and are
    # separated by `pending_kinds`, which is exactly the case that rule has to admit.
    pins = ("modes", "pending_kinds", "pending_stages", "operation")
    for index, first in enumerate(branches):
        for second in branches[index + 1:]:
            if set(first.get("fields") or ()) != set(second.get("fields") or ()):
                continue
            if not set(install._source_classes(first["sources"])) & \
                    set(install._source_classes(second["sources"])):
                continue
            for key in pins:
                left, right = first.get(key), second.get(key)
                if left is None or right is None:
                    continue
                if not set(left) & set(right):
                    break
            else:
                raise AssertionError(
                    "two branches share one signature and no pin separates them: %s"
                    % ((first.get("pending_kinds"), second.get("pending_kinds")),))
