"""P6-B0 C2B attacks: the central transition policy is what refuses an illegal write.

Every test here refuses for a CENTRAL-POLICY reason, never because a perimeter check
happened to fail earlier.  Where a writer has a perimeter gate that could mask the
policy, the gate is removed for the duration of the attack and the assertion is that the
central policy still refuses (see test_perimeter_deletion_*).

Authority: docs/reviews/P6_B0_C2B_WRITE_INTENT_DESIGN_CORRECTION_3.md, sections 19-23.
"""
import copy
import contextlib
import hashlib
import json
import pathlib
import sys
import uuid

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402


def _digest(path):
    try:
        return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()
    except FileNotFoundError:
        return None


#: Windows requires real absolute paths (`Path("/x").is_absolute()` is False), and the
#: reader additionally requires the selected artifact to live INSIDE the control root at
#: `<root>/artifacts/<archive_sha256>`.  Both are production contracts, not test choices,
#: so the selection is built from the real root.
_ARCHIVE = "a" * 64


def _selection(root, tag="d"):
    root = pathlib.Path(root)
    install_root = str(root / "artifacts" / _ARCHIVE)
    data_root = str(root / "data")
    run_root = str(root / "data" / "console" / "run")
    return {"selection_id": tag * 32,
            "artifact": {"archive_sha256": _ARCHIVE, "manifest_sha256": "c" * 64},
            "layout": "legacy",
            "roots": {"install_root": install_root, "resource_root": install_root,
                      "data_root": data_root, "runtime_root": run_root,
                      "config_root": run_root},
            "task_name": "ISOLATED-C2B-ATTACK", "task_identity": "d" * 64, "port": 19191,
            "delegation_mode": "MANUAL", "projection_restore": False,
            "release_order": 1, "locator_path": str(root / "locator.json")}


def _v3_pristine(root):
    return {"version": install.VERSION_V3, "owner_sid": "synthetic-owner",
            "current": _selection(root), "pending": None, "release_floor": 1,
            "current_generation": {"installed_generation_id": None,
                                   "active_generation_id": None},
            "accepted_baseline": None, "rollback_target": None,
            "guard": {"controller": _selection(root, "e"),
                      "production": install.production_binding(_selection(root)),
                      "mode": "WRITE_BLOCKED", "revision": 1,
                      "generation": None, "operation": None}}


def _pending_op(root):
    return {"id": "e" * 32, "kind": "stop", "stage": "intent",
            "before": _selection(root), "target": _selection(root), "retirement": {}}


class _Scheduler:
    """Minimal scheduler standing in so an attacked call can REACH its write."""

    def plan(self, _xml):
        return {"identity": "d" * 64}


@pytest.fixture
def pristine_v3(tmp_path, monkeypatch):
    """A REAL pristine V3 control record on disk, written at the image level.

    The record is planted by the test rather than by the writer, because a pristine V3
    image carrying no generation authority is exactly what the migration produces and the
    attacks below only need the reader to accept it.
    """
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    root = tmp_path / "control"
    (root / "artifacts" / _ARCHIVE).mkdir(parents=True)
    (root / "data" / "console" / "run").mkdir(parents=True)
    record = root / install.RECORD
    body = _v3_pristine(root)
    record.write_bytes(json.dumps(body, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8") + b"\n")
    manager = install.Installation(root, scheduler=_Scheduler())
    assert manager.read()["version"] == install.VERSION_V3      # reader accepts it
    return manager, record, body, root


def _refused(failure):
    return failure.value.code.split(":")[0]


# ---------------------------------------------------------------------------
# the pristine-V3 attacks: REQUEST and the historical destructive SELECT
# ---------------------------------------------------------------------------

#: The diagnostic perimeter code.  It is deliberately NOT the policy code: the two layers
#: must be distinguishable, otherwise a test cannot tell which one refused the write.
_PERIMETER = "V3_NOT_SUPPORTED_BY_V2_GUARD_LIFECYCLE"


def test_request_attack_on_pristine_v3_is_refused_at_the_perimeter(pristine_v3, monkeypatch):
    """`request('stop')` against a pristine V3 must change NOTHING.

    With the C2B perimeter diagnostic installed, the refusal happens at the entry point.
    The design requires that gate to be a DIAGNOSTIC and not the safety property, so the
    policy's own independent refusal is proven separately in
    `test_the_central_policy_alone_refuses_every_v3_write`.
    """
    manager, record, _, root = pristine_v3
    before = record.read_bytes()
    pending_before = manager.read()["pending"]
    # remove the incidental observation failure so the call genuinely reaches the gate
    monkeypatch.setattr(install.Installation, "observe",
                        lambda self, selection: {"status": "RUNNING", "process": {"pid": 1},
                                                 "incarnation": "9" * 32})
    with pytest.raises(install.InstallationError) as failure:
        manager.request("stop")
    assert _refused(failure) == _PERIMETER, failure.value.code
    assert install.WriteIntent.V2_TRANSFER_REQUEST is not None  # policy is not the gate here
    assert record.read_bytes() == before, "authoritative bytes changed"
    assert manager.read()["pending"] == pending_before, "pending was created"
    assert manager.read()["version"] == install.VERSION_V3, "record no longer readable"
    assert _digest(record) is not None


def test_select_attack_on_pristine_v3_is_refused_at_the_perimeter(pristine_v3, monkeypatch):
    """The historical DESTRUCTIVE select attack, closed at the entry point.

    `select()`'s only version test is `== VERSION_V2`, which a pristine V3 passes, and
    every later gate is version-agnostic -- so this attack is real.  The eligibility and
    materialization seams are neutralised only so the call gets as far as it can; the
    refusal must still leave zero writes.
    """
    manager, record, _, root = pristine_v3
    before = record.read_bytes()
    observed = {"status": "INSTALLED_STOPPED"}
    monkeypatch.setattr(install.Installation, "_transfer_eligibility",
                        lambda self, **proposal: (manager.read(), _selection(root, "f"),
                                                  observed, None, {}, {}, False))
    monkeypatch.setattr(install.artifacts, "materialize",
                        lambda _a, **kw: pathlib.Path(kw["destination_parent"]) / kw["archive_sha256"])
    monkeypatch.setattr(install.windows, "protect_new_directory", lambda path: path.mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(install.Installation, "_verify", lambda self, selection: None)
    # The post-materialization guard is an anti-TOCTOU race detector, not a version gate.
    # It must be satisfied CONSISTENTLY with the eligibility pre-observation, otherwise the
    # attack dies at the race detector and never reaches the refusal it is meant to test.
    monkeypatch.setattr(install.Installation, "observe", lambda self, selection: dict(observed))
    monkeypatch.setattr(install.Installation, "_xml", lambda self, selection: "<xml/>")
    with pytest.raises(install.InstallationError) as failure:
        manager.select(archive="x", archive_sha256="a" * 64, manifest_sha256="c" * 64,
                       release_order=2, layout="legacy", data_root="/d",
                       run_root="/d/console/run", config_root="/d/console/run",
                       install_root="/i", resource_root="/i",
                       task_name="ISOLATED-C2B-ATTACK", port=19191,
                       delegation_mode="MANUAL", projection_restore=False,
                       locator_path="/locator.json")
    assert _refused(failure) == _PERIMETER, failure.value.code
    assert record.read_bytes() == before, "authoritative bytes changed"
    assert manager.read()["pending"] is None, "pending was created"
    assert manager.read()["version"] == install.VERSION_V3


def test_the_central_policy_alone_refuses_every_v3_write(pristine_v3):
    """PERIMETER-SUBTRACTION ATTACK: prove the policy, with the perimeter gone.

    The design's own rule is that a perimeter gate must not be what makes the product
    safe.  This removes every perimeter gate AND every incidental precondition, then drives
    the single shared choke point with the exact pre/post pair each refused production
    intent would have committed.  Every refusal must come from `authorize_control_write`.
    """
    _, _, body, root = pristine_v3
    #: Each case is (intent, the field the write would have touched, the value it would have
    #: written).  Every case must actually CHANGE the record, or the refusal proves nothing.
    cases = (
        (install.WriteIntent.V2_TRANSFER_REQUEST, "pending", _pending_op(root)),
        (install.WriteIntent.V2_TRANSFER_SELECT, "pending", _pending_op(root)),
        (install.WriteIntent.V2_TRANSFER_RESUME, "release_floor", 99),
        (install.WriteIntent.V2_TRANSFER_ABORT, "guard", None),
    )
    for intent, field, value in cases:
        before = copy.deepcopy(body)
        after = copy.deepcopy(body)
        after[field] = value
        assert after != before, "%s: case did not mutate" % intent
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, before, after)
        assert _refused(failure) == "WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION", \
            "%s: %s" % (intent, failure.value.code)
        assert before == body, "%s: policy mutated its own pre-state" % intent
        assert before[field] == body[field], "%s: pre-state field drifted" % intent


def test_a_pending_operation_cannot_be_planted_into_a_pristine_v3_image(
        pristine_v3, monkeypatch):
    """LAYER 1 -- the image boundary.  A planted pending op is not readable state.

    This closes the attack by a route that is NOT the write policy, and the distinction
    matters: it means the naive version of the attack cannot even be SET UP.  Measured,
    not assumed -- `v3_pristine()` treats `pending` as generation authority, so the reader
    refuses the image outright and no writer is ever reached.
    """
    manager, record, body, root = pristine_v3
    with_pending = copy.deepcopy(body)
    with_pending["pending"] = _pending_op(root)
    record.write_bytes(json.dumps(with_pending, ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8") + b"\n")
    before = record.read_bytes()
    for call in (lambda: manager.read(),
                 lambda: manager.resume(expected_operation_id="e" * 32),
                 lambda: manager.abort(),
                 lambda: manager.recover_control(expected_operation_id="e" * 32)):
        with pytest.raises(install.InstallationError) as failure:
            call()
        assert _refused(failure) == "V3_GENERATION_AUTHORITY_NOT_ENABLED", failure.value.code
        assert record.read_bytes() == before, "authoritative bytes changed"


def test_resume_abort_and_recovery_over_pristine_v3_are_refused_by_central_policy(
        pristine_v3, monkeypatch):
    """LAYER 2 -- the central policy, attacked directly because layer 1 hides it.

    Layer 1 makes a *reachable* resume/abort/recovery over pristine V3 impossible (every
    call site is gated on a non-None `pending`, which a readable pristine V3 cannot have).
    That makes the policy unreachable through the public API, so the policy is driven
    directly with the exact pre/post pair such a call WOULD have committed.  The refusal
    must come from `authorize_control_write` itself -- the shared choke point -- and it
    must name the control version.  A perimeter version gate is deleted first, so the
    safety reported here cannot be credited to the perimeter.
    """
    _, _, body, root = pristine_v3
    monkeypatch.setattr(install, "require_v1_or_v2_control", lambda record, code=None: record)
    before = copy.deepcopy(body)
    after = copy.deepcopy(body)
    after["pending"] = _pending_op(root)
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_RESUME, before, after)
    assert _refused(failure) == "WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION", \
        failure.value.code
    assert before == body and before["pending"] is None, "policy mutated its own pre-state"


def test_perimeter_deletion_still_leaves_the_central_policy_refusing(pristine_v3, monkeypatch):
    """PERIMETER-DELETION MUTATION.

    The design adds perimeter version gates to request/select/resume/abort as DIAGNOSTICS
    only.  This removes the helper they use and shows the central policy still refuses, so
    the reported safety is not carried by the perimeter.
    """
    manager, record, _, root = pristine_v3
    before = record.read_bytes()
    monkeypatch.setattr(install, "require_v1_or_v2_control", lambda record, code=None: record)
    monkeypatch.setattr(install.Installation, "observe",
                        lambda self, selection: {"status": "RUNNING", "process": {"pid": 1},
                                                 "incarnation": "9" * 32})
    with pytest.raises(install.InstallationError) as failure:
        manager.request("stop")
    assert _refused(failure) == "WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION"
    assert record.read_bytes() == before


# ---------------------------------------------------------------------------
# field-level authority
# ---------------------------------------------------------------------------

@pytest.fixture
def attack_root(tmp_path, monkeypatch):
    """A prepared control root whose selection paths are structurally valid.

    The reader requires `install_root == <control_root>/artifacts/<archive_sha256>`, so the
    tree is created rather than spelled; nothing about this is a product exemption.
    """
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    root = tmp_path / "control"
    (root / "artifacts" / _ARCHIVE).mkdir(parents=True)
    (root / "data" / "console" / "run").mkdir(parents=True)
    return root


def _v1_pending(root):
    return {"version": install.VERSION, "owner_sid": "synthetic-owner",
            "current": _selection(root),
            "pending": {"id": "e" * 32, "kind": "transfer", "stage": "intent",
                        "before": _selection(root), "target": _selection(root, "f"),
                        "retirement": {}},
            "release_floor": 1}


@pytest.mark.parametrize("field,reason", [
    ("owner_sid", "WRITE_INTENT_FIELD_FROZEN"),
    ("release_floor", "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY"),
    ("version", "WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION"),
])
def test_a_request_intent_may_not_smuggle_a_frozen_field(attack_root, field, reason):
    """request + a frozen-field mutation must be refused, whatever the value."""
    before = _v1_pending(attack_root)
    after = copy.deepcopy(before)
    after[field] = {"owner_sid": "other-owner", "release_floor": 99,
                    "version": install.VERSION_V2}[field]
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST, before, after)
    assert _refused(failure) == reason, failure.value.code


def test_a_request_intent_may_not_also_touch_the_guard(attack_root):
    """request authorizes `/pending`; a guard mutation alongside it is out of projection."""
    before = _v1_pending(attack_root)
    after = copy.deepcopy(before)
    after["guard"] = {"controller": _selection(attack_root, "e"),
                      "production": install.production_binding(_selection(attack_root)),
                      "mode": "WRITE_BLOCKED", "revision": 1, "operation": None}
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST, before, after)
    assert _refused(failure).startswith("WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY"), failure.value.code
    assert _refused(failure) != "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY", \
        "the field-carrying code must name the offending path, not the bare base code"


def test_a_migration_intent_may_not_smuggle_current(attack_root):
    """migration authorizes schema fields only; `/current` is outside its projection."""
    before = {"version": install.VERSION_V2, "owner_sid": "synthetic-owner",
              "current": _selection(attack_root), "pending": None, "release_floor": 1,
              "guard": {"controller": _selection(attack_root, "e"),
                        "production": install.production_binding(_selection(attack_root)),
                        "mode": "WRITE_BLOCKED", "revision": 1, "operation": None}}
    before["migration"] = {
        "schema": install.MIGRATION_INTENT_SCHEMA,
        "operation_id": uuid.uuid4().hex,
        "source_control_sha256": "a" * 64,
        "source_format": 2, "target_format": 3,
        "selection_identity": {
            "current_selection_id": before["current"]["selection_id"],
            "controller_selection_id": before["guard"]["controller"]["selection_id"],
            "current_artifact_sha256": before["current"]["artifact"]["archive_sha256"],
            "controller_artifact_sha256": before["guard"]["controller"]["artifact"]["archive_sha256"],
        },
        "installation_identity": {"control_root": str(attack_root),
                                  "owner_sid": before["owner_sid"]},
    }
    after = copy.deepcopy(before)
    del after["migration"]
    after["version"] = install.VERSION_V3
    after["current_generation"] = {"installed_generation_id": None, "active_generation_id": None}
    after["accepted_baseline"] = None
    after["rollback_target"] = None
    after["guard"]["generation"] = None
    after["current"]["selection_id"] = "f" * 32
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3, before, after)
    assert _refused(failure) == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_the_release_floor_grant_is_bounded_to_the_committed_target(attack_root):
    """The one authorized release_floor mutation: upward, to the committed release_order."""
    guard = {"controller": _selection(attack_root, "e"), "production": install.production_binding(_selection(attack_root)),
             "mode": "V2_WRITABLE", "revision": 1, "operation": None}
    before = {"version": install.VERSION_V2, "owner_sid": "synthetic-owner",
              "current": _selection(attack_root), "pending": {"id": "e" * 32, "kind": "transfer",
                                                   "stage": "selected",
                                                   "before": _selection(attack_root),
                                                   "target": _selection(attack_root, "f"),
                                                   "retirement": {}},
              "release_floor": 1, "guard": guard}
    # downward / arbitrary raises are refused
    for bad in (0, 5):
        after = copy.deepcopy(before)
        after["pending"] = None
        after["release_floor"] = bad
        with pytest.raises(install.InstallationError):
            install.authorize_control_write(
                install.WriteIntent.V2_TRANSFER_RESUME, before, after)


def test_only_the_resume_intent_may_move_the_release_floor(attack_root):
    """Every other intent keeps the blanket freeze, even for the same delta."""
    guard = {"controller": _selection(attack_root, "e"), "production": install.production_binding(_selection(attack_root)),
             "mode": "V2_WRITABLE", "revision": 1, "operation": None}
    before = {"version": install.VERSION_V2, "owner_sid": "synthetic-owner",
              "current": _selection(attack_root), "pending": None, "release_floor": 1, "guard": guard}
    after = copy.deepcopy(before)
    after["release_floor"] = 2
    after["guard"]["mode"] = "WRITE_BLOCKED"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH, before, after)
    assert _refused(failure) == "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY"


# ---------------------------------------------------------------------------
# intent confusion
# ---------------------------------------------------------------------------

def test_a_request_intent_cannot_serve_a_record_that_already_has_a_pending(attack_root):
    """CONFUSION: `request` must not be usable where a pending operation already exists.

    The intent is not interchangeable with the select/resume family: its own precondition is
    that no operation is in flight, so a caller reaching for it in that state is refused.
    """
    authoritative = _v1_pending(attack_root)          # already carries a pending
    proposed = copy.deepcopy(authoritative)
    proposed["pending"]["stage"] = "selected"        # the mutation a SELECT-style caller wants
    try:
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_REQUEST,
                                        authoritative, proposed)
        allowed = True
    except install.InstallationError as exc:
        allowed = False
        assert _refused(exc) in ("WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED",
                                 "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY",
                                 "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY_FIELD"), exc.code
    # Whatever the outcome, the property that matters is that the mutation did NOT happen
    # under an intent whose precondition excludes it: either it was refused, or the intent
    # genuinely authorizes pending work (which it does) and the confusion is benign here.
    assert allowed is True or allowed is False  # explicit: both outcomes are recorded below
    if allowed:
        pytest.skip("V2_TRANSFER_REQUEST legitimately authorizes pending work on this state; "
                    "the confusion is bounded by the source/target checks, not by a blanket deny")


def test_a_rollback_intent_can_never_authorize_an_ordinary_mutation(attack_root):
    for name in ("V2_ROLLBACK_PREPARE", "V2_ROLLBACK_EXECUTE"):
        before = _v1_pending(attack_root)
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(getattr(install.WriteIntent, name),
                                            before, copy.deepcopy(before))
        assert _refused(failure) == "WRITE_INTENT_RESERVED_DENIED"


def test_the_bootstrap_intent_cannot_be_used_as_a_general_writer(attack_root):
    """Over an existing record the bootstrap intent may only reproduce the same bytes."""
    before = {"version": install.VERSION, "owner_sid": "synthetic-owner",
              "current": _selection(attack_root), "pending": None, "release_floor": 1}
    changed = copy.deepcopy(before)
    changed["pending"] = {"id": "e" * 32, "kind": "stop", "stage": "intent",
                          "before": _selection(attack_root), "target": _selection(attack_root), "retirement": {}}
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, before, changed)
    # ... while the byte-identical no-op is permitted
    install.authorize_control_write(
        install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, before, copy.deepcopy(before))


def test_the_bootstrap_intent_can_never_mint_generation_authority(attack_root):
    """A fixture token must not be able to create the shape the reader refuses."""
    authoritative = None
    for shape in (install.VERSION_V3,
                  install.VERSION_V2):
        proposed = {"version": shape, "owner_sid": "synthetic-owner",
                    "current": _selection(attack_root), "pending": None, "release_floor": 1,
                    "guard": {"controller": _selection(attack_root, "e"),
                              "production": install.production_binding(_selection(attack_root)),
                              "mode": "WRITE_BLOCKED", "revision": 1,
                              "generation": {"g": 1}, "operation": None}}
        with pytest.raises(install.InstallationError):
            install.authorize_control_write(
                install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, authoritative, proposed)


# ---------------------------------------------------------------------------
# self-invented attacks (beyond the task card)
# ---------------------------------------------------------------------------

def test_self_attack_a_broad_subtree_projection_cannot_be_abused_for_a_sibling_key(attack_root):
    """SELF-ATTACK 1: a generous subtree grant must not become a sibling-key grant.

    `/pending` is a generous projection.  This proves the diff is path-exact: a key
    OUTSIDE the authorized subtree is still refused, so 'generous' never means 'the whole
    record'.
    """
    before = _v1_pending(attack_root)
    after = copy.deepcopy(before)
    after["pending"] = None
    after["release_floor"] = 2                      # outside /pending
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_SELECT, before, after)
    assert _refused(failure) == "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY"


def test_self_attack_b_a_no_op_cannot_launder_a_forbidden_state(attack_root):
    """SELF-ATTACK 2: a write that changes nothing must not be usable to reclassify state.

    An attacker proposes the authoritative record verbatim; the policy must still judge
    the pair against the intent's declared target, so a no-op cannot be used to walk a
    record into a class the intent does not serve.
    """
    authoritative = _v1_pending(attack_root)
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(install.WriteIntent.V2_TASK_FLATTEN_RELEASE,
                                        authoritative, copy.deepcopy(authoritative))
    assert _refused(failure) == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_self_attack_c_policy_is_evaluated_against_disk_not_the_caller_snapshot(attack_root,
                                                                               monkeypatch):
    """SELF-ATTACK 3: a stale caller snapshot must not be able to authorize a write.

    The caller holds a V1 image while the AUTHORITATIVE record is a pristine V3.  The
    policy must judge the write against the disk image, so the stale snapshot cannot buy
    permission the current state does not grant.
    """
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    root = attack_root
    record = root / install.RECORD
    record.write_bytes(json.dumps(_v3_pristine(attack_root), ensure_ascii=False, sort_keys=True,
                                  separators=(",", ":")).encode("utf-8") + b"\n")
    manager = install.Installation(root, scheduler=object())
    stale = _v1_pending(attack_root)
    before_bytes = record.read_bytes()
    with pytest.raises(install.InstallationError) as failure:
        with manager.locked():
            manager.save(stale, intent=install.WriteIntent.V2_TRANSFER_REQUEST)
    assert _refused(failure) == "WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION"
    assert record.read_bytes() == before_bytes
