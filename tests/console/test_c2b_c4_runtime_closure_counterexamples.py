"""Runtime-closure counterexamples (card §5): the minimal falsifiers for P1-1, P2-1 and P2-4.

Written BEFORE any implementation change, so each one has a recorded red state on the reviewed
candidate.  The card forbids "fixing" these by loosening authority, skipping validation, swallowing
errors or editing expectations; every assertion below is phrased against the product invariants:

  INVARIANT_1  a recovery handler must not replace the original failure with a secondary policy
               failure merely because the pre-failure state was not enumerated;
  INVARIANT_2  if the policy calls a mutation unchanged or authorized, that judgement must match the
               actual typed persisted value, not Python cross-type equality;
  INVARIANT_3  a sanctioned writer must not persist a record the authoritative reader immediately
               rejects under the same contract.

P1-1 fixtures are the three states the independent review proved product-reachable:
  A. (V2_BLOCKED, WRITE_BLOCKED, no pending, no operation)   -- the 5351 EXPLICIT_START raise
  B. (V2_LEGACY_ACTIVE, LEGACY_ACTIVE, pending=stop)          -- the 5348 loop-head raise
  C. (V2_LEGACY_ACTIVE, LEGACY_ACTIVE, pending=uninstall)     -- the same raise
"""
import copy
import pathlib
import sys
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT),
                str(pathlib.Path(__file__).resolve().parent)]

from console_runtime import installation as install  # noqa: E402
from test_candidate_store_write_fence import make_control  # noqa: E402
from test_installation_consistency import plant  # noqa: E402
from test_c2b_write_intent_transition_policy import _pending, _v1, _v2  # noqa: E402


@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


def _record_pending(record, kind):
    """A reader-valid non-transfer pending for THIS record.

    The authoritative reader (installation.py 3657-3693) requires, for start/stop/uninstall:
    an exact key set, kind in the four legal kinds, stage in ("intent","selected"),
    `current == before` for stage "intent", and `before == target`.  That is exactly what the
    product's own `request()` writes (4738-4740); anything else is refused with
    CONTROL_PENDING_INVALID / CONTROL_SELECTION_CONFLICT before the controller's entry gates run.
    """
    selection = copy.deepcopy(record["current"])
    return {"id": "a" * 32, "kind": kind, "stage": "intent",
            "before": selection, "target": copy.deepcopy(selection), "retirement": {}}


def _controller_with(tmp_path, monkeypatch, record_mutator):
    """A real Installation whose run_controller is entered with a chosen durable pre-state.

    Every transition the test observes is executed by the product: the pre-state is planted with
    the repository's image-level helper, and `run_controller` then runs for real.
    """
    manager, _legacy_path, _original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    record_mutator(record)
    plant(manager, record)
    selected = record["current"]

    # the production store the sanctioned writer touches once a save gets past the policy
    store = pathlib.Path(record["guard"]["production"]["path"])
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_bytes(b"legacy-store-bytes\n")

    owner = {"pid": __import__("os").getpid(), "creation_time": 1001,
             "executable": str(install._roots(selected).install_root / "pythonw.exe"),
             "owner_sid": "synthetic-owner"}
    monkeypatch.setattr(install.sys, "executable", owner["executable"])
    monkeypatch.setattr(manager, "_verify", lambda selection: None)
    monkeypatch.setattr(manager, "_verify_stores", lambda selection: None)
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
    monkeypatch.setattr(install, "launch_checkpoint", lambda stage: None)
    # the desired application mode is read from the artifact directory (5304 verifies
    # runtime-manifest.json); this fixture has no installable artifact, exactly like the other
    # product-driven fixtures in this suite, so the mode is declared instead
    monkeypatch.setattr(install, "application_write_mode", lambda selection: "LEGACY_ACTIVE")
    return manager, record


def _observe(manager, record):
    """Run the controller and report the surfaced error plus the durable state."""
    before = copy.deepcopy(manager.read())
    try:
        install.run_controller(manager, record)
        outcome = None
    except install.InstallationError as exc:
        outcome = exc.code
    except BaseException as exc:                      # noqa: BLE001 - reported verbatim
        outcome = type(exc).__name__
    return outcome, before, manager.read()


# ------------------------------------------------------------------------------------- P1-1

def test_p1_1_idle_write_blocked_record_keeps_its_entry_refusal(tmp_path, monkeypatch):
    """A. An idle V2_BLOCKED record has no pending: the controller refuses with
    EXPLICIT_START_OPERATION_REQUIRED and must NOT write a recovery state.

    Nothing in this invocation has been persisted, so there is nothing to recover from; the
    handler's write would turn a healthy idle record into RECOVERY_REQUIRED.
    """
    def mutate(record):
        record["guard"]["mode"] = "WRITE_BLOCKED"
        record["guard"]["operation"] = None
        record["pending"] = None
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)

    outcome, before, after = _observe(manager, record)
    assert outcome == "EXPLICIT_START_OPERATION_REQUIRED", (
        "the original entry refusal was replaced by %r" % (outcome,))
    assert outcome != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"
    assert after == before, "a recovery write reached the disk for a state with nothing to recover"


def test_p1_1_legacy_active_with_stop_pending_keeps_its_entry_refusal(tmp_path, monkeypatch):
    """B. LEGACY_ACTIVE + stop pending is refused at the loop head; the controller cannot serve it,
    so no recovery state may be written over it."""
    def mutate(record):
        record["guard"]["mode"] = "LEGACY_ACTIVE"
        record["guard"]["operation"] = None
        record["pending"] = _record_pending(record, "stop")
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)

    outcome, before, after = _observe(manager, record)
    assert outcome == "RUNTIME_NOT_SELECTED_OR_FENCED", (
        "the original entry refusal was replaced by %r" % (outcome,))
    assert outcome != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"
    assert after == before


def test_p1_1_legacy_active_with_uninstall_pending_keeps_its_entry_refusal(tmp_path, monkeypatch):
    """C. The same window with an uninstall pending."""
    def mutate(record):
        record["guard"]["mode"] = "LEGACY_ACTIVE"
        record["guard"]["operation"] = None
        record["pending"] = _record_pending(record, "uninstall")
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)

    outcome, before, after = _observe(manager, record)
    assert outcome == "RUNTIME_NOT_SELECTED_OR_FENCED", (
        "the original entry refusal was replaced by %r" % (outcome,))
    assert outcome != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"
    assert after == before


def test_p1_1_the_approved_recovery_window_still_leaves_a_durable_recovery_state(
        tmp_path, monkeypatch):
    """CONTROL for the two-sided rule: the operator-approved window (mode already
    RECOVERY_REQUIRED) is IN the recovery domain, so it must still leave the record in a durable
    recovery state that the reader accepts -- narrowing the domain must not delete this window."""
    def mutate(record):
        record["guard"]["mode"] = "RECOVERY_REQUIRED"
        record["guard"]["operation"] = None
        record["pending"] = _record_pending(record, "start")
    manager, record = _controller_with(tmp_path, monkeypatch, mutate)
    before = copy.deepcopy(manager.read())

    outcome, _, after = _observe(manager, record)
    assert outcome == "RUNTIME_NOT_SELECTED_OR_FENCED", outcome
    assert after["guard"]["mode"] == "RECOVERY_REQUIRED"
    assert after["guard"]["revision"] == before["guard"]["revision"] + 1, (
        "the recovery realization was lost")
    install.validate_guard(after)          # the reader accepts what was persisted


# ------------------------------------------------------------------------------------- P2-1

@pytest.mark.parametrize("before,after,path", [
    (1, True, "/release_floor"),
    (1, 1.0, "/release_floor"),
    (0, False, "/release_floor"),
    (True, 1, "/release_floor"),
])
def test_p2_1_typed_scalar_change_is_visible_in_the_policy_delta(before, after, path):
    """INVARIANT_2, at the primitive: int/bool/float are different values.

    `True == 1` and `1.0 == 1` must not make a real typed mutation look unchanged; the delta the
    policy judges has to be the delta that is actually persisted.
    """
    authoritative = _v1()
    authoritative["release_floor"] = before
    proposed = copy.deepcopy(authoritative)
    proposed["release_floor"] = after
    assert install._changed_fields(authoritative, proposed) != (), (
        "%r -> %r persisted different bytes but the policy delta is empty" % (before, after))
    assert path in install._changed_fields(authoritative, proposed)
    assert path in install._changed_paths(authoritative, proposed)


def test_p2_1_typed_change_nested_and_in_an_array_is_visible():
    """The same blind spot one level down, and inside an array element."""
    authoritative = {"a": {"n": 1}, "x": [{"flag": 1}]}
    proposed = {"a": {"n": True}, "x": [{"flag": 1.0}]}
    # Field granularity reports an ATOMIC container once by design (installation.py 2213-2223),
    # so visibility there means the covering atom appears; the LEAF layer must name the exact
    # leaves.  Both layers previously saw nothing at all for a type-only nested change.
    fields = install._changed_fields(authoritative, proposed)
    assert "/a" in fields, fields
    assert "/x" in fields, fields
    paths = install._changed_paths(authoritative, proposed)
    assert "/a/n" in paths, paths
    assert any("flag" in path for path in paths), paths


def test_p2_1_a_boolean_floor_cannot_be_authorized_end_to_end():
    """The end-to-end consequence: the reader rejects a bool floor, so the writer must not
    authorize it (a sanctioned writer must not persist what the reader refuses)."""
    authoritative = _v1()
    authoritative["release_floor"] = 1
    proposed = copy.deepcopy(authoritative)
    proposed["release_floor"] = True
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST,
                                        authoritative, proposed)


# ------------------------------------------------------------------------------------- P2-4
#
# The invariant is stated at the DURABLE boundary, not at the policy boundary: a sanctioned writer
# must not persist a record the authoritative reader immediately rejects, and must not silently
# launder a pre-state the reader rejects into a legal one.  Each test asserts the reviewer's own
# three-part shape:
#
#   (i)   AUTHORIZATION -- the policy alone authorizes the pair.  Pinned as a measured fact so the
#         test cannot pass by making authorization stricter: authorization and validation are two
#         decisions, and this is the layer split that let the reviewed candidate persist the record;
#   (ii)  DURABLE WRITE -- the SINGLE persistence path (`Installation.save`, reached through the
#         production manager) refuses, and the on-disk bytes are unchanged;
#   (iii) READER RESULT -- the reader's own verdict on what is actually on disk.
#
# Only `validate_selection` is bypassed in this module (the harness's standard policy-fixture
# bypass), so no refusal below can be a selection-shape accident: each one is the structural rule
# under test.


def _durable_pre_state(tmp_path, monkeypatch, mode="V2_WRITABLE"):
    """A real manager whose on-disk record is a reader-accepted V2 record of T1's class."""
    manager, _legacy_path, _original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    record["guard"]["mode"] = mode
    plant(manager, record)
    return manager, manager.read()


def test_p2_4_t1_a_malformed_nonrollout_pending_is_not_persistable(tmp_path, monkeypatch):
    """T1, in the reviewer's exact shape (attack2_policy.py), measured at the durable boundary.

    authoritative: V2_COMMITTED, no pending.  target: a stop pending with stage "bogus_stage",
    guard mode WRITE_BLOCKED, revision 2.  On the reviewed candidate the policy AUTHORIZES that
    pair and the sanctioned writer persists it -- and read() then refuses the record just written.
    """
    manager, authoritative = _durable_pre_state(tmp_path, monkeypatch)
    malformed = copy.deepcopy(authoritative)
    malformed["pending"] = {"id": "3" * 32, "kind": "stop", "stage": "bogus_stage",
                            "before": None, "target": None, "retirement": {}}
    malformed["guard"]["mode"] = "WRITE_BLOCKED"
    malformed["guard"]["revision"] += 1

    # (i) authorization alone does not judge whether the result is a state the product may hold
    install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST,
                                    authoritative, malformed)

    # (ii) the durable write refuses the malformed target
    path = manager.root / install.RECORD
    digest = install.artifacts.digest_file(path)
    with manager.locked():
        with pytest.raises(install.InstallationError) as failure:
            manager.save(malformed, intent=install.WriteIntent.V2_TRANSFER_REQUEST,
                         expected_control_sha256=digest)
    assert failure.value.code == "CONTROL_PENDING_INVALID", failure.value.code
    # nothing landed: the record the writer was handed is not the record on disk
    assert install.artifacts.digest_file(path) == digest

    # (iii) and the reader still accepts exactly what is on disk
    assert manager.read()["pending"] is None


def test_p2_4_t3_a_writer_never_launders_a_pre_state_the_reader_refuses(tmp_path, monkeypatch):
    """T3: a pre-state the reader refuses must not be reasoned about, even when the sanctioned write
    would repair it.  Repairing a corrupt record through a sanctioned write is exactly how an
    unauthorized state becomes an accepted one."""
    manager, _legacy_path, _original = make_control(tmp_path, monkeypatch)
    record = manager.establish_guard()
    record["pending"] = {"id": "3" * 32, "kind": "stop", "stage": "bogus_stage",
                         "before": None, "target": None, "retirement": {}}
    plant(manager, record)
    with pytest.raises(install.InstallationError) as corrupt:
        manager.read()
    assert corrupt.value.code == "CONTROL_PENDING_INVALID", corrupt.value.code

    repaired = copy.deepcopy(record)
    repaired["pending"] = None

    # (i) the policy alone authorizes the clearing
    install.authorize_control_write(install.WriteIntent.V2_TRANSFER_STOP, record, repaired)

    # (ii) the durable write refuses, so the corrupt pre-state is never laundered
    path = manager.root / install.RECORD
    digest = install.artifacts.digest_file(path)
    with manager.locked():
        with pytest.raises(install.InstallationError) as failure:
            manager.save(repaired, intent=install.WriteIntent.V2_TRANSFER_STOP,
                         expected_control_sha256=digest)
    assert failure.value.code == "CONTROL_PENDING_INVALID", failure.value.code
    assert install.artifacts.digest_file(path) == digest

    # (iii) byte-identical, and still refused by the reader
    with pytest.raises(install.InstallationError) as still:
        manager.read()
    assert still.value.code == "CONTROL_PENDING_INVALID", still.value.code


def test_p2_4_t2_an_absent_store_cannot_bootstrap_v1_with_a_rollout_pending(tmp_path, monkeypatch):
    """T2: ABSENT -> V1 carrying a rollout pending.  The reader refuses that record
    (CONTROL_ROLLOUT_REQUIRES_V2), so the writer must refuse the bootstrap at the same boundary."""
    manager, _legacy_path, _original = make_control(tmp_path, monkeypatch)
    path = manager.root / install.RECORD
    path.unlink()                                   # the reviewer's ABSENT pre-state
    assert manager.read() is None
    proposal = _v1(pending={"id": "b" * 32, "kind": "rollout", "stage": "activation_pending",
                            "before": None, "target": None, "retirement": {}})

    # (i) the bootstrap is authorized by the policy
    install.authorize_control_write(install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,
                                    None, proposal)

    # (ii) the durable write refuses the record the reader would reject
    with manager.locked():
        with pytest.raises(install.InstallationError) as failure:
            manager.save(proposal, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert failure.value.code == "CONTROL_ROLLOUT_REQUIRES_V2", failure.value.code

    # (iii) no control record exists, and the reader accepts the ABSENT state
    assert not path.exists()
    assert manager.read() is None
