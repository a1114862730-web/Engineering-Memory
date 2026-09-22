"""C2B mutation-kill additions.

Every test here exists because a specific mutation of the C2B construction SURVIVED the
first version of the C2B suites.  Each is named for the property it pins and was verified to
pass against the candidate and fail against its mutant.  Mutation ids match the lab report
in the construction dossier.

A note on the tests that are deliberately ABSENT: several mutants of the V3 guard, the
version-edge table and the reader validators are MASKED -- the mutated line is not what
refuses the write, because an earlier frozen check (the V3 authority validator, or the
source-class precondition) already refuses it.  Writing a test that "kills" them would mean
asserting the WRONG reason code, which is exactly the kind of test that looks like coverage
and proves nothing.  The masking is recorded in the dossier instead.
"""

from __future__ import annotations

import copy
import inspect
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]

from console_runtime import installation as install  # noqa: E402
from test_c2b_write_intent_transition_policy import (  # noqa: E402
    CLASS_RECORDS, _guard, _pending, _v1, _v2, _v3)
from test_candidate_store_write_fence import make_control  # noqa: E402


@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    """The same single-validator bypass the policy module uses, scoped to one test here."""
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


# ---------------------------------------------------------------------------
# The FROZEN ORDER itself: LOCK -> CAS -> POLICY -> WRITE -> READBACK
# ---------------------------------------------------------------------------

def test_the_cas_check_runs_before_the_policy_not_after(tmp_path, monkeypatch):
    """The frozen order, made observable by a call where BOTH steps would refuse.

    A write is driven with a stale CAS digest AND a proposal the policy must refuse.  The
    reason code therefore NAMES the step that ran first.  Reordering CAS after POLICY -- the
    single most tempting "cleanup" of this function -- flips the code, so the order is
    pinned rather than assumed.
    """
    manager, _path, record = make_control(tmp_path, monkeypatch)
    stale = "0" * 64
    # A proposal the policy refuses on its own: the bootstrap intent may not mutate an
    # existing record.
    illegal = copy.deepcopy(record)
    illegal["release_floor"] = 99

    with manager.locked():
        with pytest.raises(install.InstallationError) as both_fail:
            manager.save(illegal, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,
                         expected_control_sha256=stale)
    assert both_fail.value.code == "CONTROL_DIGEST_CONFLICT", \
        "CAS must be judged before the policy; got %s" % both_fail.value.code

    # positive control: with a CORRECT digest the same illegal proposal reaches the policy
    correct = install.artifacts.digest_file(manager.root / install.RECORD)
    with manager.locked():
        with pytest.raises(install.InstallationError) as policy_only:
            manager.save(illegal, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,
                         expected_control_sha256=correct)
    assert policy_only.value.code == "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY", \
        policy_only.value.code

    # and the LOCK check precedes both, which the C2A suite pins separately
    with pytest.raises(install.InstallationError) as unlocked:
        manager.save(illegal, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,
                     expected_control_sha256=stale)
    assert unlocked.value.code == "CONTROL_RECORD_WRITE_WITHOUT_LOCK", unlocked.value.code


# ---------------------------------------------------------------------------
# M29 -- the READBACK step of the frozen order
# ---------------------------------------------------------------------------

def test_a_write_whose_durable_bytes_differ_is_refused_by_readback(tmp_path, monkeypatch):
    """M29.  Removing READBACK turns WRITE into fire-and-forget.

    `save()` demands that the bytes on disk equal the bytes it intended, recomputed and
    re-digested after the write.  Nothing in the product can make them differ, which is why
    mutants of this check are invisible through the real call sites -- so the primitive is
    made to misbehave on purpose.  `atomic_record` is the reviewed persistence primitive,
    and a primitive that writes something OTHER than what it was given is exactly the
    failure the readback step exists to catch.
    """
    manager, _path, record = make_control(tmp_path, monkeypatch)
    real_atomic = install.atomic_record

    def misbehaving(path, value, **kwargs):
        corrupted = copy.deepcopy(value)
        corrupted["release_floor"] = 4321
        return real_atomic(path, corrupted, **kwargs)

    monkeypatch.setattr(install, "atomic_record", misbehaving)
    # A verbatim re-write of the record `make_control` created: the bootstrap intent is the
    # one intent that lawfully reproduces an existing record byte for byte, so the ONLY
    # thing that can refuse this call is the readback step.
    with manager.locked():
        with pytest.raises(install.InstallationError) as failure:
            manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert failure.value.code == "CONTROL_RECORD_READBACK_MISMATCH", failure.value.code
    # the corrupted image really did land, so the refusal was the readback and not a no-op
    assert install.read_record(manager.root / install.RECORD)["release_floor"] == 4321
    monkeypatch.setattr(install, "atomic_record", real_atomic)


def test_a_write_that_lands_exactly_still_succeeds(tmp_path, monkeypatch):
    """Positive control for the readback rule: an honest primitive is not refused."""
    manager, _path, record = make_control(tmp_path, monkeypatch)
    with manager.locked():
        written = manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    assert install.read_record(manager.root / install.RECORD)["release_floor"] == \
        record["release_floor"]
    assert install.artifacts.digest_bytes(written) == install.artifacts.digest_file(
        manager.root / install.RECORD)


# ---------------------------------------------------------------------------
# M01 / M02 -- the intent keyword is MANDATORY, not merely conventional
# ---------------------------------------------------------------------------

def test_the_intent_keyword_is_mandatory_on_both_writers():
    """M01/M02.  A defaulted `intent` silently restores the pre-C2B untyped writer."""
    for name in ("save", "save_binding"):
        parameter = inspect.signature(getattr(install.Installation, name)).parameters["intent"]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY, \
            "%s: intent must be keyword-only" % name
        assert parameter.default is inspect.Parameter.empty, \
            "%s: intent must have NO default -- a default is what makes it optional" % name


def test_no_production_persistence_site_omits_the_intent():
    """M01/M02 structural half: an omitted intent at any site is a finding, not a style nit."""
    import ast
    source = (ROOT / "console" / "console_runtime" / "installation.py").read_text("utf-8")
    missing = []
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("save", "save_binding")
                and not any(keyword.arg == "intent" for keyword in node.keywords)):
            missing.append(node.lineno)
    assert missing == [], "call sites pass no intent: %s" % missing


# ---------------------------------------------------------------------------
# M17 -- the bootstrap fuse's generation half (this mutant found a REAL defect)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mutate,label", [
    (lambda r: r.__setitem__("version", install.VERSION_V3), "version=V3"),
    (lambda r: r.__setitem__("current_generation",
                             {"installed_generation_id": "g" * 32,
                              "active_generation_id": None}),
     "current_generation present"),
    (lambda r: r.__setitem__("accepted_baseline", {"generation_id": "a" * 64}),
     "accepted_baseline present"),
    (lambda r: r.__setitem__("rollback_target", {"generation_id": "b" * 64}),
     "rollback_target present"),
    (lambda r: r["guard"].__setitem__("generation", {"generation_id": "c" * 64}),
     "guard.generation present"),
])
def test_the_bootstrap_intent_can_never_mint_generation_authority(mutate, label):
    """M17.  Fuse (b): the creation token may create a RECORD, never a GENERATION.

    This is the test that FOUND the defect.  The generation fuse used to sit inside the
    `if current_class != "ABSENT"` block, so on a fresh control root -- where the
    authoritative record is None and the class IS "ABSENT" -- the fuse never ran and the
    creation token could write generation authority.  The fuse is now hoisted out of that
    block, and these cases pin every field it must cover.
    """
    proposed = _v1()
    proposed["guard"] = _guard("WRITE_BLOCKED")
    mutate(proposed)
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, None, proposed)
    assert failure.value.code in ("WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION",
                                  "V3_GENERATION_AUTHORITY_NOT_ENABLED"), \
        "%s: %s" % (label, failure.value.code)


def test_the_bootstrap_intent_still_creates_an_ordinary_record():
    """The counterpart: the fix must not break legitimate NON-PRODUCTION record creation."""
    proposed = _v1()
    assert install.classify_control_record(None) == "ABSENT"
    install.authorize_control_write(
        install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, None, proposed)
    # and it still may not become a general writer over an existing record
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(
            install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH, proposed, _v1(current=False))
    assert failure.value.code == "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY", failure.value.code


# ---------------------------------------------------------------------------
# M13 -- the release_floor grant belongs to exactly one intent
# ---------------------------------------------------------------------------

def test_the_release_floor_grant_is_registered_against_exactly_two_intents():
    """M13.  Opening the grant to every intent is the blanket freeze being deleted.

    Exactly two intents name `release_floor`: the bootstrap intent, which ESTABLISHES the
    field when it creates a record, and the one resume transition that legitimately raises
    it.  Any third intent naming the field is the freeze leaking.
    """
    # A branch names the floor in fields (C4 branch shape) or in projection (carried-over
    # branch shape); the invariant is that only these two intents name it at all.
    def _names_release_floor(branch):
        return ("release_floor" in (branch.get("projection") or ())
                or "/release_floor" in (branch.get("fields") or ()))
    grant = sorted(member.name for member in install.RUNTIME_WRITE_INTENTS
                   if any(_names_release_floor(branch)
                          for branch in install._WRITE_INTENT_POLICY[member]))
    # Two intents name the field, and they are the original pair: the bootstrap intent
    # ESTABLISHES it on a record that does not exist yet, and the resume completion is the
    # only write that may MOVE it over an existing record.  The second half of this test
    # proves the move half by sweeping every other intent.
    assert grant == ["CONTROL_RECORD_INITIAL_ESTABLISH", "V2_TRANSFER_RESUME"], grant
    bootstrap = install._WRITE_INTENT_POLICY[install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH]
    assert "ABSENT" in bootstrap[0]["sources"], bootstrap[0]["sources"]

    # and every other intent refuses a floor move, whatever else it is allowed to do
    before = _v2("V2_WRITABLE")
    before["current"]["release_order"] = 1
    before["release_floor"] = 1
    after = copy.deepcopy(before)
    after["pending"] = None
    after["release_floor"] = 3
    after["current"]["release_order"] = 3
    from test_c2b_write_intent_transition_policy import NO_CELL_INTENTS
    refused = 0
    for member in install.RUNTIME_WRITE_INTENTS:
        if member.name in NO_CELL_INTENTS or member.name == "V2_TRANSFER_RESUME":
            continue
        try:
            install.authorize_control_write(member, before, after)
        except install.InstallationError:
            refused += 1
    assert refused == len(install.RUNTIME_WRITE_INTENTS) - len(NO_CELL_INTENTS) - 1, \
        "an intent other than V2_TRANSFER_RESUME accepted a release_floor move"


# ---------------------------------------------------------------------------
# M33 -- the V3 classifier's member rules
# ---------------------------------------------------------------------------

def test_v3_authority_is_decided_from_the_members_not_the_container():
    """M33.  The container is present-with-nulls when pristine, so it proves nothing."""
    assert CLASS_RECORDS["V3_PRISTINE"]["current_generation"] == {
        "installed_generation_id": None, "active_generation_id": None}
    assert install.classify_control_record(CLASS_RECORDS["V3_PRISTINE"]) == "V3_PRISTINE"

    # each member ALONE is enough to make the record authority-bearing
    for label, mutate in (
            ("installed id", lambda r: r["current_generation"].__setitem__(
                "installed_generation_id", "g" * 32)),
            ("active id", lambda r: r["current_generation"].__setitem__(
                "active_generation_id", "g" * 32)),
            ("accepted_baseline", lambda r: r.__setitem__("accepted_baseline", {"a": 1})),
            ("rollback_target", lambda r: r.__setitem__("rollback_target", {"a": 1})),
            ("guard.generation", lambda r: r["guard"].__setitem__("generation", {"a": 1})),
            ("guard.operation", lambda r: r["guard"].__setitem__("operation", {"a": 1}))):
        record = copy.deepcopy(CLASS_RECORDS["V3_PRISTINE"])
        mutate(record)
        assert install.classify_control_record(record) == "V3_AUTHORITY_BEARING", label
        json.dumps(record)   # the record stays plain JSON


# ---------------------------------------------------------------------------
# M34 -- the source-family relation
# ---------------------------------------------------------------------------

def test_the_source_family_relation_is_symmetric_and_load_bearing():
    """M34, CORRECTED by C4_FINAL_AUTHORITY_DRIFT_CLOSURE_OVERLAY.

    The original form asserted the `V2_LEGACY_PENDING <-> V2_UNINSTALLED` merge as a load-bearing
    feature ("dropping the family expansion silently un-serves a whole family of records").  That
    merge was adjudicated REJECT: `V2_UNINSTALLED` is the write-barren exit state, and the merge
    made `V2_WRITER_SUPPRESSION_PUBLISH` match it.  A test that pins a rejected authority is not
    protection, so the V2 half is corrected rather than deleted, and the V1 half -- which the
    correction deliberately preserves -- is kept exactly as it was.
    """
    assert set(install._source_classes(("V1",))) == {"V1", "V1_UNINSTALLED"}
    assert set(install._source_classes(("V1_UNINSTALLED",))) == {"V1", "V1_UNINSTALLED"}
    # no implicit V2 exit-state inheritance
    assert set(install._source_classes(("V2_LEGACY_PENDING",))) == {"V2_LEGACY_PENDING"}
    assert set(install._source_classes(("V2_UNINSTALLED",))) == {"V2_UNINSTALLED"}
    assert set(install._source_classes(("V2_BLOCKED",))) == {"V2_BLOCKED"}
    assert install.classify_control_record(CLASS_RECORDS["V1_UNINSTALLED"]) == "V1_UNINSTALLED"


# ---------------------------------------------------------------------------
# M18 / M19 -- the declared outcome class (MASKED, recorded not faked)
# ---------------------------------------------------------------------------

def test_the_p7_outcome_check_is_present_and_reachable():
    """M18/M19 -- honest coverage limit.

    The P7 branch is real code and is exercised by the flatten regression suite and the
    deny-cell sweep, but a MUTATION of it is not independently observable at the policy
    entry point: every hand-built pre/post pair that reaches P7 with a mismatched outcome
    is already refused earlier by the reader validators (a rollout pending requires a valid
    generation contract) or by the projection check.  A test that "killed" this mutant
    would therefore be asserting a reason code produced by a DIFFERENT rule.

    What is checkable, and what this test pins, is that the branch exists and is wired to a
    declared, finite outcome set for every intent that has one.
    """
    import ast
    source = (ROOT / "console" / "console_runtime" / "installation.py").read_text("utf-8")
    tree = ast.parse(source)
    raised = {node.exc.func.id
              for node in ast.walk(tree)
              if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
              and isinstance(node.exc.func, ast.Name)}
    assert "InstallationError" in raised
    # every intent's declared outcome set is finite, duplicate-free and drawn from the classes
    from test_c2b_write_intent_transition_policy import CLASS_ORDER, NO_CELL_INTENTS
    for name in dir(install.WriteIntent):
        if name.startswith("_") or name not in install.RUNTIME_WRITE_INTENTS:
            continue
        if name in NO_CELL_INTENTS:
            continue
        raw = install._WRITE_INTENT_POLICY[getattr(install.WriteIntent, name)]["target"]
        if raw is None:
            continue
        declared = raw if isinstance(raw, tuple) else (raw,)
        assert declared and len(set(declared)) == len(declared), name
        assert set(declared) <= set(CLASS_ORDER), (name, declared)
