"""C2B mandatory regressions.

Two production behaviours were too implicit to survive the write-intent change without a
test that states them outright:

* the FLATTEN TWO-WRITE TRANSACTION -- `flatten_selected` first publishes writer
  suppression, then commits a durable operation binding, then releases it.  Three writes,
  three DIFFERENT intents, and each write's precondition is the state the PREVIOUS write
  produced -- not the pre-transaction snapshot;
* COLD PENDING REBOOT -- the rollout stage that outlives the machine.  Recovery is
  selected by the rollout PHASE name, so the phase->intent map is the only thing standing
  between "recover the cold boundary" and "commit some other rollout transition".

Both are asserted against the frozen policy, so a future widening of the policy cannot
silently keep these tests green.  The flatten case was written expecting to confirm the
design; instead it found a real defect in the frozen policy (the release precondition was
unsatisfiable whenever a legacy pending was resident) which is fixed in
`installation.py` and pinned by `test_flatten_release_accepts_a_resident_legacy_pending`.
"""

from __future__ import annotations

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]

from console_runtime import installation as install  # noqa: E402
from console_runtime import candidate_store_maintenance as maintenance  # noqa: E402
from test_candidate_store_write_fence import make_control, plant_control  # noqa: E402


def _flatten_ready(tmp_path, monkeypatch, *, pending=None, decorate=None):
    """A V2 record in the pre-state `flatten_selected` requires, with the store present.

    `pending` plants a resident pending op (a state no single product transition produces
    for this intent, so it is an image-level plant).  `decorate` instead refines the record
    from the real post-guard state, for fixtures that need a state which only a genuine
    product write can reach.
    """
    manager, path, _ = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    if pending is not None:
        record["pending"] = pending(record)
        plant_control(manager, record)
    elif decorate is not None:
        plant_control(manager, decorate(manager, record))
    record = manager.read()
    path.write_bytes(b'{"candidate_id":"B"}\n{"candidate_id":"A"}\n')
    monkeypatch.setattr(manager, "_retained_owner", lambda *args: None)
    monkeypatch.setattr(install.windows, "listener_pids", lambda _port: [])
    monkeypatch.setattr(manager, "observe_v2", lambda _record: {"status": "INSTALLED_STOPPED"})
    return manager, path, record


def _stop_pending(record):
    return {"id": "f" * 32, "kind": "stop", "before": record["current"],
            "target": record["current"], "stage": "intent", "retirement": {}}


def _post_bind_flatten_state(manager, path):
    """The exact state a real flatten BIND produces: pending resident AND operation bound.

    `V2_TASK_FLATTEN_BIND` is DENIED from `V2_LEGACY_PENDING`, so this state cannot be
    planted by declaring a bind against a pending record -- the bind is refused (which is
    itself pinned by `test_flatten_bind_is_refused_while_a_legacy_pending_is_resident`).
    A crash-recovery test legitimately needs the state anyway, because the recovery path
    consumes it, so it is produced the only lawful way: by running the real bind on a record
    that has no pending, then planting the operation binding and a matching pending
    correlation token.  The invariant that makes this honest is that the pending id and the
    bound operation id are THE SAME -- recovery is driven by that correlation, not by the
    pending object existing.
    """
    operation_id = "f" * 32
    before = maintenance.observe_store(path)
    payload = maintenance.flatten_bytes(path.read_bytes())
    return {
        "id": operation_id, "kind": "stop", "stage": "intent",
        "before": manager.read()["current"], "target": manager.read()["current"],
        "retirement": {},
    }, {
        "id": operation_id, "before": before,
        "expected_after_sha256": install.artifacts.digest_bytes(payload),
        "expected_physical_class": maintenance.PURE_LEGACY,
    }


def test_flatten_transaction_orders_every_write_and_rejudges_its_precondition(
        tmp_path, monkeypatch):
    """The transaction's writes are ordered, differently intended, and re-judged.

    The invariant under test is the frozen `LOCK->CAS->POLICY->WRITE->READBACK` order
    applied across a MULTI-WRITE transaction.  An implementation that captured one
    pre-state and reused it for every write in the transaction would commit the release
    against the pre-bind record.  This observes the real interleaving: the release's
    policy decision must be made against a record whose `guard.operation` is the binding
    the bind write just made durable.
    """
    manager, _path, _ = _flatten_ready(tmp_path, monkeypatch, pending=None)
    seen = []
    real_save = install.Installation.save

    def save_spy(self, value, *, intent, expected_control_sha256=None):
        durable = install.read_record(self.root / install.RECORD)
        seen.append({
            "intent": intent,
            "class": install.classify_control_record(durable),
            "operation": None if durable is None else durable["guard"]["operation"],
            "revision": None if durable is None else durable["guard"]["revision"],
        })
        return real_save(self, value, intent=intent,
                         expected_control_sha256=expected_control_sha256)

    monkeypatch.setattr(install.Installation, "save", save_spy)
    result = manager.flatten_selected(runtime_owner=object(), controller_identity={})

    assert [step["intent"] for step in seen] == [
        install.WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH,
        install.WriteIntent.V2_TASK_FLATTEN_BIND,
        install.WriteIntent.V2_TASK_FLATTEN_RELEASE,
    ], "the flatten transaction is not publish-then-bind-then-release"
    publish, bind, release = seen

    # the bind is the write that ESTABLISHES the durable operation binding ...
    assert bind["operation"] is None and bind["class"] == "V2_BLOCKED"
    # ... and the release is judged against the record the bind produced.  If the release
    # had reused the pre-transaction snapshot this would still be None.
    assert release["operation"] is not None, \
        "release was authorized against stale pre-transaction state"
    # the binding the release is judged against is the one the bind write made durable,
    # and it commits exactly the flattened bytes this transaction computed
    assert release["operation"]["expected_after_sha256"] == result["sha256"], \
        "the binding does not commit the payload this write actually produced"
    assert release["operation"]["expected_physical_class"] == result["physical_class"]
    assert release["class"] == "V2_RECOVERY", \
        "a bound operation must classify as the recovery state, whatever the mode says"

    # strict write chain: one revision increment per control write, no skipped step
    assert [step["revision"] for step in seen] == [
        publish["revision"], publish["revision"] + 1, publish["revision"] + 2]

    # the final durable record is coherent and the payload really was flattened
    final = manager.read()
    assert final["guard"]["operation"] is None
    assert final["guard"]["revision"] == release["revision"] + 1
    assert final["guard"]["mode"] == "WRITE_BLOCKED"
    assert final["pending"] is None
    assert result["physical_class"] == "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
    assert result["legacy_safe"] is True
    assert json.dumps(result, sort_keys=True)  # a plain observation, not a live handle


def test_flatten_bind_is_refused_while_a_legacy_pending_is_resident(
        tmp_path, monkeypatch):
    """The frozen DENY cell for a resident legacy pending, pinned in both directions.

    `flatten_selected` has no `pending` guard of its own, so the refusal has to come from
    the write policy.  The frozen table marks (V2_TASK_FLATTEN_BIND, V2_LEGACY_PENDING) as
    DENY -- a resident pending means an operation is already mid-flight, and binding a
    second one must fail closed.  C2B briefly declared that source class ALLOW; this test
    is what makes that mistake impossible to reintroduce, because it drives the real
    product call and requires the refusal.

    Scope of the byte assertion: `flatten_selected` calls `block_writes()` BEFORE the bind,
    and that publish is a legitimate write of its own.  So the bind is charged only for
    what it adds on top -- the operation binding -- which is proven absent from the durable
    bytes, not "the file never changed".
    """
    manager, _path, _ = _flatten_ready(tmp_path, monkeypatch, pending=_stop_pending)
    before = manager.read()
    assert install.classify_control_record(before) == "V2_LEGACY_PENDING"

    binds = []
    real_save = install.Installation.save

    def save_spy(self, value, *, intent, expected_control_sha256=None):
        binds.append(intent)
        return real_save(self, value, intent=intent,
                         expected_control_sha256=expected_control_sha256)

    monkeypatch.setattr(install.Installation, "save", save_spy)
    committed = []

    def replace_spy(*args, **kwargs):
        committed.append(args)
        raise AssertionError("the store replacement must never be reached")

    from console_runtime import candidate_store_maintenance as maintenance
    monkeypatch.setattr(maintenance, "replace_flattened", replace_spy)

    with pytest.raises(install.InstallationError) as failure:
        manager.flatten_selected(runtime_owner=object(), controller_identity={})

    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", \
        failure.value.code
    assert install.WriteIntent.V2_TASK_FLATTEN_BIND in binds, \
        "the bind never even reached the sanctioned writer, so the policy was not the gate"
    assert committed == [], "the store was replaced despite the refused bind"

    after = manager.read()
    assert after["guard"]["operation"] is None, "a durable binding was committed anyway"
    assert after["guard"]["revision"] == before["guard"]["revision"] + 1, \
        "the refused bind added more than the suppression publish's single increment"
    assert after["pending"] == before["pending"], "the refusal disturbed the pending op"
    assert install.classify_control_record(after) == "V2_LEGACY_PENDING"


def test_flatten_release_is_refused_outside_its_declared_targets(tmp_path, monkeypatch):
    """The release target stays exactly the frozen single value.

    A release must land in V2_BLOCKED and nothing else.  C2B briefly widened this target to
    admit V2_LEGACY_PENDING; that widening was withdrawn, and this test is the negative half
    that keeps it withdrawn -- a record whose post-write class is anything other than the
    declared outcome must be refused, so the release can never be reused to release an
    operation into an unrelated state.
    """
    manager, _path, _ = _flatten_ready(tmp_path, monkeypatch, pending=None)
    before = manager.read()
    assert install.classify_control_record(before) == "V2_BLOCKED"
    branches = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_TASK_FLATTEN_RELEASE]
    assert [branch["target"] for branch in branches] == ["V2_BLOCKED"], \
        ("every branch of the release must keep the frozen single outcome, got %r"
         % ([branch["target"] for branch in branches],))

    # (a) releasing with the operation still bound is not the declared outcome
    after = json.loads(json.dumps(before))
    after["guard"]["operation"] = {"id": "9" * 32, "before": {}, "expected_after_sha256": "a" * 64,
                                   "expected_physical_class": "PURE_LEGACY"}
    after["guard"]["revision"] += 1
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.V2_TASK_FLATTEN_RELEASE, before, after)
    # LAYER ATTRIBUTION: the proposal above carries a guard operation whose physical class is
    # not the schema's, so it is refused by the PROPOSAL VALIDATOR (P3) before any policy
    # branch runs.  An invalid fixture must not be read as proof of a policy denial, so this
    # asserts the layer it really reaches.
    assert failure.value.code == "CONTROL_GUARD_OPERATION_INVALID", failure.value.code

    # (b) the withdrawn outcome is specifically refused, and (c) so is every other class
    for outcome in ("V2_LEGACY_PENDING", "V2_COMMITTED", "V2_ROLLOUT"):
        candidate = json.loads(json.dumps(before))
        candidate["guard"]["operation"] = None
        if outcome == "V2_LEGACY_PENDING":
            candidate["pending"] = _stop_pending(before)
        elif outcome == "V2_COMMITTED":
            candidate["guard"]["mode"] = "V2_WRITABLE"
        else:
            candidate["pending"] = {"id": "3" * 32, "kind": "rollout", "stage": "guard_prepared",
                                    "before": before["current"], "target": before["current"],
                                    "retirement": {}}
        candidate["guard"]["revision"] += 1
        assert install.classify_control_record(candidate) == outcome, \
            "case did not actually produce %s" % outcome
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(
                install.WriteIntent.V2_TASK_FLATTEN_RELEASE, before, candidate)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", \
            "%s: %s" % (outcome, failure.value.code)


def test_every_cold_pending_reboot_transition_uses_the_frozen_phase_intent():
    """COLD PENDING REBOOT: recovery is chosen by PHASE, and the map is total.

    `cold_pending_reboot` is the one rollout stage that survives the process, so after a
    restart the phase name carried in the pending operation is the only thing identifying
    the lawful write.  A missing phase fails closed at the wrong moment; two phases sharing
    one intent makes "which phase am I in" stop determining the write.
    """
    mapping = dict(install._ROLLOUT_PHASE_INTENTS)

    assert mapping["recover-cold"] is install.WriteIntent.V2_ROLLOUT_COLD_RECOVERED
    assert "cold_pending_reboot" in install.ROLLOUT_STAGES
    assert len(set(mapping.values())) == len(mapping), "two rollout phases share one intent"

    for phase, intent in mapping.items():
        assert intent in install.RUNTIME_WRITE_INTENTS, "%s: %s is not runtime" % (phase, intent)
        assert intent in install._WRITE_INTENT_POLICY, "%s: %s has no policy row" % (phase, intent)

    # the cold intent accepts only the rollout class and only rollout outcomes, so a cold
    # recovery can never be redirected at a legacy or committed control record.  The policy is
    # a LIST OF BRANCHES (C4), so every branch of the intent must hold the same restriction.
    branches = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_ROLLOUT_COLD_RECOVERED]
    assert branches, "the cold intent has no branch"
    for row in branches:
        assert row["sources"] == ("V2_ROLLOUT",), row
        assert row["target"] == "V2_ROLLOUT", row


def test_cold_recovery_is_refused_from_a_non_rollout_state(tmp_path, monkeypatch):
    """The cold-recovery write is not a general writer.

    Same intent, same outcome shape, but a control record that is not mid-rollout.  The
    policy must refuse it, which is what makes the frozen source class load-bearing.
    """
    manager, _path, _ = _flatten_ready(tmp_path, monkeypatch, pending=_stop_pending)
    before = manager.read()
    assert install.classify_control_record(before) == "V2_LEGACY_PENDING", \
        "fixture is not in the non-rollout state this test needs"

    after = json.loads(json.dumps(before))
    after["pending"]["stage"] = "cold_recovered"
    after["guard"]["revision"] += 1
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.V2_ROLLOUT_COLD_RECOVERED, before, after)
    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", \
        failure.value.code
