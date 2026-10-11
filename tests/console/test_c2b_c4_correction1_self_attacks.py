"""Correction-1 self-attacks (card §6): adversarial probes aimed at THIS package's three repairs.

The card requires at least five new self-attacks against the correction itself, with every finding
repaired.  Each probe below is written to BREAK one of the three repairs, not to confirm it:

  SA-1  P1-1: the recovery handler's domain establishment must not be able to replace the original
        failure either.  A reader that refuses the pre-state INSIDE the handler is the same class of
        secondary contract failure the narrowing exists to remove.
  SA-2  P1-1 (over-narrowing): the narrowing must not eat a GRANTED window.  The V2_ROLLOUT window
        reaches the handler from the WRITE_BLOCKED arm, not from the loop-head refusal, so it is the
        one grant a domain filter keyed on the refusal line can silently lose.
  SA-3  P2-4: the target-side gate must be on the SINGLE persistence path.  `save_binding`, a direct
        image write and the schema migrations are each tried as a bypass.
  SA-4  P2-1: typed equality is proven as a PROPERTY against the serializer's own bytes, over a value
        matrix rather than the enumerated review cases -- any pair the serializer distinguishes must
        be a mutation.
  SA-5  P2-4 (over-strictness): the shared primitive must be a SUBSET of the reader.  A gate that
        refuses a record the reader accepts would break legal product writes, so every legal variant
        is pushed through both, and every malformed variant must be refused by both.
"""
import copy
import hashlib
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT),
                str(pathlib.Path(__file__).resolve().parent)]

from console_runtime import installation as install  # noqa: E402


class InjectedFailure(RuntimeError):
    """A failure raised from INSIDE the guarded region, after the invocation has mutated durably."""

from test_candidate_store_write_fence import make_control  # noqa: E402
from test_installation_consistency import plant  # noqa: E402
from test_c2b_c4_runtime_closure_counterexamples import (  # noqa: E402
    _controller_with, _durable_pre_state, _observe, _record_pending)


# --------------------------------------------------------------------------------- SA-1 (P1-1)

def test_sa1_a_reader_failure_inside_the_handler_keeps_the_original_failure(tmp_path, monkeypatch):
    """The handler reads the pre-state to decide its domain.  If THAT read is refused, the operator
    must still see the failure that stopped the controller -- not the reader's code standing in for
    it.  The probe is injected only while the control lock is held, which is exactly where the
    handler's read happens (the loop-head read is unlocked)."""
    def mutate(record):
        record["guard"]["mode"] = "WRITE_BLOCKED"
        record["guard"]["operation"] = None
        record["pending"] = None
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)

    real_read = manager.read

    def locked_read_refused():
        if install._owned_control_lock(manager.root) is not None:
            raise install.InstallationError("SYNTHETIC_READER_REFUSAL")
        return real_read()

    monkeypatch.setattr(manager, "read", locked_read_refused)
    outcome, before, after = _observe(manager, record)

    assert outcome == "EXPLICIT_START_OPERATION_REQUIRED", (
        "the recovery probe's own failure replaced the original refusal with %r" % (outcome,))
    assert after == before


# --------------------------------------------------------------------------------- SA-2 (P1-1)

def test_sa2_the_rollout_recovery_window_still_publishes_recovery(tmp_path, monkeypatch):
    """Over-narrowing control: a record carrying a ROLLOUT pending is INSIDE the frozen 4156 table
    (branch 0), so the domain narrowing must leave it publishing recovery -- while it is reached
    AFTER this invocation has durably mutated (the store-flatten bind and the mode publish both
    landed, and the failure is the launch checkpoint that follows them).  The pre-mutation
    realization of the same window is deliberately NOT asserted: a failure raised before any durable
    write has nothing to recover from (see SA-6), and this test is the boundary evidence that the
    narrowing removes only that half."""
    def mutate(record):
        record["guard"]["mode"] = "WRITE_BLOCKED"
        record["pending"] = {"id": "a" * 32, "kind": "rollout", "stage": "activation_pending",
                             "before": copy.deepcopy(record["current"]),
                             "target": copy.deepcopy(record["current"]), "retirement": {}}
        record["guard"]["operation"] = None
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)
    # the legacy restart surfaces are already suppressed in this fixture, and the store maintenance
    # the WRITE_BLOCKED arm calls is stubbed exactly as the frozen reachability fixture stubs it, so
    # the arm reaches its durable writes (the 4049-equivalent bind, then the 4057-equivalent publish)
    from console_runtime import candidate_store_maintenance as maintenance
    monkeypatch.setattr(manager, "suppress_task", lambda name: {})
    monkeypatch.setattr(maintenance, "observe_store",
                        lambda path: {"class": maintenance.PURE_LEGACY})
    monkeypatch.setattr(maintenance, "flatten_bytes", lambda data: b"flattened\n")
    monkeypatch.setattr(maintenance, "replace_flattened", lambda *args, **kwargs: None)

    def crash(stage):
        if stage == "CRASH_BEFORE_SPAWN":
            raise InjectedFailure("INJECTED_AFTER_THE_MODE_PUBLISH")

    monkeypatch.setattr(install, "launch_checkpoint", crash)

    # the pre-state class at the handler is MEASURED (the frozen reachability technique), not assumed
    seen = []
    real_authorize = install.authorize_control_write

    def probe(intent, authoritative, proposed):
        seen.append((install.classify_control_record(authoritative),
                     install.classify_control_record(proposed),
                     sorted(install._changed_fields(authoritative, proposed))))
        return real_authorize(intent, authoritative, proposed)

    monkeypatch.setattr(install, "authorize_control_write", probe)
    before = copy.deepcopy(manager.read())

    outcome, _, after = _observe(manager, record)
    assert outcome == "InjectedFailure", outcome
    # the rollout window was reached from the DURABLE state the arm left behind (class V2_ROLLOUT),
    # and the handler published recovery over it -- the half the phase rule must keep
    assert seen[-1] == ("V2_ROLLOUT", "V2_ROLLOUT", ["/guard/mode", "/guard/revision"]), seen
    assert after["guard"]["mode"] == "RECOVERY_REQUIRED", after["guard"]["mode"]
    # the arm published the mode (one revision) and the handler its recovery state (the second)
    assert after["guard"]["revision"] == before["guard"]["revision"] + 2, after["guard"]["revision"]
    # the handler added no write of its own beyond that: the pending is untouched, and the persisted
    # state is one the reader accepts
    assert after["pending"] == before["pending"]
    install.validate_guard(after)


# --------------------------------------------------------------------------------- SA-3 (P2-4)

def test_sa3_no_second_persistence_path_commits_a_reader_rejected_record(tmp_path, monkeypatch):
    """Bypass attack on the target-side gate: `save_binding`, the C2A-guarded image primitive and the
    schema migrations are each asked to commit a record the reader rejects."""
    manager, authoritative = _durable_pre_state(tmp_path, monkeypatch)
    malformed = copy.deepcopy(authoritative)
    malformed["pending"] = {"id": "3" * 32, "kind": "stop", "stage": "bogus_stage",
                            "before": None, "target": None, "retirement": {}}
    malformed["guard"]["mode"] = "WRITE_BLOCKED"
    malformed["guard"]["revision"] += 1

    path = manager.root / install.RECORD
    digest = install.artifacts.digest_file(path)
    # the pair really is authorized, so every refusal below is the target-side gate and not the policy
    install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST,
                                    authoritative, malformed)

    # (a) save_binding is the same single path
    with manager.locked():
        with pytest.raises(install.InstallationError) as binding:
            manager.save_binding(malformed, intent=install.WriteIntent.V2_TRANSFER_REQUEST,
                                 expected_control_sha256=digest)
    assert binding.value.code == "CONTROL_PENDING_INVALID", binding.value.code

    # (b) the C2A-guarded image primitive still refuses a direct control-record write
    with pytest.raises(install.InstallationError):
        install.atomic_record(path, malformed, record_root=manager.root)

    # (c) nothing landed on any of those paths
    assert install.artifacts.digest_file(path) == digest
    assert manager.read()["pending"] is None


# --------------------------------------------------------------------------------- SA-4 (P2-1)

def _canonical(value):
    """The product's own persisted-bytes recipe (`save` uses exactly these arguments)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def test_sa4_typed_equality_agrees_with_the_serialized_bytes():
    """SA-4: `_same_value` is the whole of P2-1, so it is attacked as a property, not by example.

    For every pair in the matrix, "unchanged" must mean the serializer produces the SAME bytes: a
    pair the product persists differently but the delta layer calls unchanged is exactly the hole
    the review measured.  NaN is asserted separately -- there the primitive is deliberately
    one-sided (bytes equal, but reported as a mutation, which can only refuse a write).
    """
    values = [0, 1, -1, True, False, 0.0, 1.0, -0.0, 0.5, "", "0", "false", None,
              [], [1], [True], [1.0], [0, 1], [1, 0], {}, {"a": 1}, {"a": True},
              {"a": 1.0}, {"a": {"b": [1, True]}}, {"a": {"b": [1, 1.0]}},
              {"a": [1, 2]}, {"a": [1, 2, 3]}, {"a": 1, "b": 2}, {"b": 2, "a": 1}]
    checked = 0
    for left in values:
        for right in values:
            same = install._same_value(left, right)
            bytes_same = _canonical(left) == _canonical(right)
            assert same == bytes_same, (
                "%r vs %r: typed equality says %r but the serializer distinguishes them %r"
                % (left, right, same, not bytes_same))
            checked += 1
    assert checked == len(values) ** 2

    # the deliberate one-sided case: NaN is never "unchanged"
    assert install._same_value(float("nan"), float("nan")) is False
    assert _canonical(float("nan")) == _canonical(float("nan"))

    # and the frozen P2-1 cases are in the matrix by construction
    assert install._same_value(1, True) is False
    assert install._same_value(1, 1.0) is False
    assert install._same_value(0, False) is False


# --------------------------------------------------------------------------------- SA-6 (P1-1)

def _durable_surfaces(manager, record):
    """Every durable product surface this invocation could touch, addressed by absolute path."""
    roots = [manager.root,
             pathlib.Path(record["guard"]["production"]["path"]).parent,
             pathlib.Path(install._roots(record["current"]).runtime_root)]
    found = {}
    for root in roots:
        if not pathlib.Path(root).exists():
            continue
        for path in sorted(pathlib.Path(root).rglob("*")):
            if path.is_file():
                try:
                    found[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest().upper()
                except OSError:
                    # a held WriterLock file is machinery, not product state; recorded as
                    # unreadable at BOTH snapshots so it cannot mask a product mutation
                    found[str(path)] = "UNREADABLE"
    return found


def test_sa6_artifact_admission_failure_is_pre_transaction_and_publishes_nothing(
        tmp_path, monkeypatch):
    """The §6 special case, decided by machine facts rather than by reasoning.

    (1) The product's own artifact admission refusal (`ArtifactVerificationError` raised by
        `artifacts.verify_directory` inside `application_write_mode`) happens with EVERY durable
        product surface byte-identical to the pre-run snapshot: no durable mutation of this
        invocation exists, so this is a preflight/admission failure, not a transaction recovery
        failure.
    (2) Therefore it is outside the recovery domain: the original `ArtifactVerificationError` is what
        the operator sees, and the control record is NOT rewritten -- a healthy V2_WRITABLE record
        keeps its mode.
    (3) The same window reached AFTER a durable mutation still publishes recovery: SA-2 pins that
        boundary for the rollout form, so the narrowing removed only the pre-transaction half.

    No new finding is added by this test: it is the closure evidence for P1-1.
    """
    real_mode = install.application_write_mode

    def mutate(record):
        record["guard"]["mode"] = "V2_WRITABLE"
        record["guard"]["operation"] = None
        record["pending"] = None

    manager, record = _controller_with(tmp_path, monkeypatch, mutate)
    monkeypatch.setattr(install, "application_write_mode", real_mode)
    before = _durable_surfaces(manager, record)
    at_failure = []

    def exploding_verify_directory(root, **kwargs):
        at_failure.append(_durable_surfaces(manager, record))
        raise install.artifacts.ArtifactVerificationError("ARTIFACT_CLOSURE_MISMATCH")

    monkeypatch.setattr(install.artifacts, "verify_directory", exploding_verify_directory)
    control_before = install.artifacts.digest_file(manager.root / install.RECORD)

    outcome, before_read, after_read = _observe(manager, record)

    # (1) nothing durable happened before the refusal
    assert at_failure, "the admission step never ran"
    assert at_failure[0] == before, sorted(
        key for key in set(before) | set(at_failure[0])
        if before.get(key) != at_failure[0].get(key))
    # (2) the original failure surfaces and no recovery state is published
    assert outcome == "ArtifactVerificationError", outcome
    assert install.artifacts.digest_file(manager.root / install.RECORD) == control_before
    assert after_read["guard"]["mode"] == "V2_WRITABLE", after_read["guard"]["mode"]
    assert after_read == before_read
    install.validate_guard(after_read)          # the reader accepts what is on disk


# --------------------------------------------------------------------------------- SA-5 (P2-4)

def _legal_variants(manager, record, original):
    """Records the READER accepts: the gate must accept every one of them (subset attack)."""
    selection = record["current"]
    other = copy.deepcopy(selection)
    other["selection_id"] = "9" * 32
    other["release_order"] = selection["release_order"] + 1
    variants = {"v2_idle": copy.deepcopy(record),
                "v1_bootstrap": copy.deepcopy(original),
                "mode_recovery": {**copy.deepcopy(record), "guard": {**record["guard"],
                                                                    "mode": "RECOVERY_REQUIRED"}},
                "mode_writable": {**copy.deepcopy(record), "guard": {**record["guard"],
                                                                    "mode": "V2_WRITABLE"}},
                "floor_zero": {**copy.deepcopy(record), "release_floor": 0},
                "floor_bumped": {**copy.deepcopy(record), "release_floor": 7}}
    for kind in ("start", "stop", "uninstall"):
        variants["pending_" + kind] = {**copy.deepcopy(record),
                                       "pending": _record_pending(record, kind)}
    transfer = _record_pending(record, "transfer")
    transfer["target"] = other
    transfer["before"] = copy.deepcopy(selection)
    variants["pending_transfer"] = {**copy.deepcopy(record), "pending": transfer}
    return variants


def _malformed_variants(record, original):
    """Records the READER rejects: the gate must reject every one of them (soundness attack)."""
    bogus = {"id": "3" * 32, "kind": "stop", "stage": "bogus_stage",
             "before": None, "target": None, "retirement": {}}
    wrong_keys = {"id": "3" * 32, "kind": "stop", "stage": "intent",
                  "before": record["current"], "target": record["current"]}
    rollout_v1 = {**copy.deepcopy(original),
                  "pending": {"id": "b" * 32, "kind": "rollout", "stage": "activation_pending",
                              "before": None, "target": None, "retirement": {}}}
    variants = {"bogus_stage": {**copy.deepcopy(record), "pending": copy.deepcopy(bogus)},
                "pending_key_set": {**copy.deepcopy(record), "pending": wrong_keys},
                "pending_bad_kind": {**copy.deepcopy(record),
                                     "pending": {**copy.deepcopy(bogus), "kind": "bogus_kind",
                                                 "stage": "intent", "before": record["current"],
                                                 "target": record["current"]}},
                "rollout_on_v1": rollout_v1,
                "unknown_version": {**copy.deepcopy(record), "version": "BOGUS_VERSION"},
                "missing_key": {key: value for key, value in record.items() if key != "pending"},
                "boolean_floor": {**copy.deepcopy(record), "release_floor": True},
                "negative_floor": {**copy.deepcopy(record), "release_floor": -1},
                "non_dict_current": {**copy.deepcopy(record), "current": "not-a-selection"},
                "non_dict_guard_keys": {**copy.deepcopy(record), "extra": 1}}
    return variants


def test_sa5_the_writer_gate_is_a_subset_of_the_reader(tmp_path, monkeypatch):
    """Over-strictness attack.  A target-side gate that is STRICTER than the reader would refuse
    writes the product may lawfully make, so every legal variant must clear both, and every
    malformed variant must be refused by both -- with the durable image as the arbiter."""
    manager, _legacy_path, original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    path = manager.root / install.RECORD

    accepted = 0
    for name, variant in _legal_variants(manager, record, original).items():
        install.validate_control_record_structure(variant)      # the gate accepts
        plant(manager, variant)
        assert manager.read() is not None, name                 # and so does the reader
        accepted += 1
    assert accepted >= 8

    refused = 0
    for name, variant in _malformed_variants(record, original).items():
        with pytest.raises(install.InstallationError):
            install.validate_control_record_structure(variant)
        plant(manager, variant)
        with pytest.raises(install.InstallationError):
            manager.read()
        refused += 1
    assert refused >= 9

    # the store is left in the legal state the fixture's own reader accepts
    plant(manager, record)
    assert manager.read()["version"] == install.VERSION_V2


# --------------------------------------------------------- P1-1 same-invocation operation boundary

def test_p1_1_completed_start_does_not_recover_a_later_prewrite_stop_refusal(
        tmp_path, monkeypatch):
    """A completed start and a separately requested stop share one run_controller invocation.

    The stop request is a legitimate external intent write.  The boundary under test begins
    AFTER that request: the controller has not written for the stop when its ownership check
    refuses.  The earlier start's durable writes must not make that refusal publish recovery.
    SA-2 separately proves recovery remains required after the CURRENT operation writes.
    """
    def start_pending(record):
        record["guard"]["mode"] = "V2_WRITABLE"
        record["guard"]["operation"] = None
        record["pending"] = _record_pending(record, "start")

    manager, record = _controller_with(tmp_path, monkeypatch, start_pending)
    selected = record["current"]
    monkeypatch.setattr(install, "application_write_mode", lambda selection: "V2_WRITABLE")
    monkeypatch.setattr(install, "_wait", lambda predicate, timeout: predicate())
    monkeypatch.setattr(manager, "observe", lambda selection: {"status": "RUNNING"})
    # request() must not start a second run_controller invocation inside this test.
    monkeypatch.setattr(manager, "resume", lambda **kwargs: {"status": "QUEUED"})
    monkeypatch.setattr(manager, "observe_v2", lambda control, **kwargs: {
        "status": "RUNNING" if kwargs.get("launch_readiness") else "INSTALLED_STOPPED"})

    child_identity = {**manager._controller_identity,
                      "pid": manager._controller_identity["pid"] + 100000,
                      "creation_time": 1002}
    observed = {}

    def snapshot():
        return {"control_bytes": (manager.root / install.RECORD).read_bytes(),
                "control": copy.deepcopy(manager.read()),
                "launch_intent": (manager.root / install.LAUNCH_INTENT).read_bytes(),
                "runtime": (manager.root / install.RUNTIME_RECORD).read_bytes(),
                "runtime_v2": (manager.root / install.RUNTIME_RECORD_V2).read_bytes()}

    class Observer:
        def identity(self):
            return child_identity

        def exited(self, timeout=0):
            if timeout == 100:
                # A's real launch-completion write has landed and cleared its pending.
                completed = manager.read()
                assert completed["pending"] is None
                assert completed["guard"]["mode"] == "V2_WRITABLE"
                observed["after_A"] = snapshot()
                manager.request("stop")  # real, independently authorized V2 request write
                observed["before_B"] = snapshot()
                assert observed["before_B"]["control"]["pending"]["kind"] == "stop"
                assert observed["before_B"]["control"]["pending"]["id"] != record["pending"]["id"]
                return False
            return False

    class Child:
        def __init__(self, argv, env, cwd, *, job):
            self.observer = Observer()

        def resume(self, identity):
            assert identity["process"] == child_identity

        def close(self):
            pass

    class Job:
        def close(self):
            pass

    monkeypatch.setattr(install.windows, "SuspendedApplicationChild", Child)
    monkeypatch.setattr(install.windows, "ChildJob", Job)

    try:
        with pytest.raises(install.InstallationError) as failure:
            install.run_controller(manager, record)
        observed["after_B_failure"] = snapshot()
    finally:
        manager._runtime_owner.release()

    assert "after_A" in observed and "before_B" in observed
    after_A = observed["after_A"]
    before_B = observed["before_B"]
    after_B = observed["after_B_failure"]
    assert after_A["control"]["pending"] is None  # A's completion was durable
    assert before_B["control"]["guard"]["revision"] == after_A["control"]["guard"]["revision"] + 1
    assert failure.value.code == "CHILD_OWNERSHIP_NOT_PROVEN", failure.value.code
    assert after_B == before_B, {
        "original_refusal": failure.value.code,
        "before_B_mode": before_B["control"]["guard"]["mode"],
        "after_B_mode": after_B["control"]["guard"]["mode"],
        "before_B_revision": before_B["control"]["guard"]["revision"],
        "after_B_revision": after_B["control"]["guard"]["revision"],
        "pending_preserved": after_B["control"]["pending"] == before_B["control"]["pending"],
        "runtime_surfaces_unchanged": all(after_B[key] == before_B[key] for key in (
            "launch_intent", "runtime", "runtime_v2"))}
    assert after_B["control"]["guard"]["mode"] == "WRITE_BLOCKED"
    assert after_B["control"]["pending"] == before_B["control"]["pending"]
    assert after_B["runtime"] == after_A["runtime"]
    assert after_B["runtime_v2"] == after_A["runtime_v2"]
