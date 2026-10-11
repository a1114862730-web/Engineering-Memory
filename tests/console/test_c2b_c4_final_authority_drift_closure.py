"""FINAL AUTHORITY DRIFT CLOSURE -- the two pre-adjudicated rules the candidate had not enforced.

F4: an ABSENT control root may be bootstrapped as V1 only.  Before this correction the bootstrap
    token created a plain V2 record whenever it carried no generation fields -- measured, not
    inferred: `authorize_control_write(CONTROL_RECORD_INITIAL_ESTABLISH, None, <valid V2>)`
    returned AUTHORIZED.  F9's generation fuse is a DIFFERENT rule (it refuses minting generation
    AUTHORITY) and stays independently in force, with its own code, which these tests prove.

DRIFT 2: `_SOURCE_FAMILY` implicitly merged `V2_LEGACY_PENDING` with the write-barren
    `V2_UNINSTALLED` exit state, so a branch naming only the former also served the latter.  The
    measured widening: the `V2_WRITER_SUPPRESSION_PUBLISH` branch MATCHED a
    `V2_UNINSTALLED` (V2_WRITABLE, current null) pre-state at the branch layer.  End to end it was
    masked by the P3b record validator (`validate_guard` requires a non-null `current`), which is
    why the regressions below assert the BRANCH layer as well: masking is not authority, and any
    future relaxation of the validator would have made the widening executable.
"""
import copy
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT),
                str(pathlib.Path(__file__).resolve().parent)]

from console_runtime import installation as install  # noqa: E402
from test_c2b_write_intent_transition_policy import _v1, _v2  # noqa: E402
from test_c2b_c4_phase_b_overlay_conformance import _load  # noqa: E402

BOOTSTRAP = install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH
F4_CODE = "WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION"
F9_CODE = "WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION"


@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    """Only `validate_selection`: these are policy fixtures, not installable selections."""
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


@pytest.fixture(scope="module")
def drift_overlay():
    return _load("c4_final_authority_drift_closure_overlay.json")


def _refusal(authoritative, proposed, intent=BOOTSTRAP):
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, proposed)
    return failure.value.code


def _uninstalled():
    """The write-barren exit state: V2, V2_WRITABLE, no current selection."""
    return _v2("V2_WRITABLE", current=False)


# ------------------------------------------------------------------------------- F4

def test_an_absent_root_cannot_be_bootstrapped_as_v2():
    """F4, with the exact shape the bootstrap token used to smuggle through: a VALID V2 record
    that carries no generation authority at all."""
    proposal = _v2("WRITE_BLOCKED")
    assert proposal["version"] == install.VERSION_V2
    for field in ("current_generation", "accepted_baseline", "rollback_target"):
        assert field not in proposal
    assert "generation" not in proposal["guard"]
    assert _refusal(None, proposal) == F4_CODE


def test_an_absent_root_cannot_be_bootstrapped_as_v3():
    pristine = {"version": install.VERSION_V3, "owner_sid": "sid", "current": None,
                "pending": None, "release_floor": 1}
    assert _refusal(None, pristine) in (F4_CODE, "V3_GENERATION_AUTHORITY_NOT_ENABLED")


def test_an_absent_root_still_bootstraps_as_v1():
    record = _v1()
    install.authorize_control_write(BOOTSTRAP, None, record)
    assert record["version"] == install.VERSION
    # idempotent re-establishment of the same bytes is still allowed, and only that: over an
    # EXISTING record the creation token may not change anything (bootstrap fuse (a)).
    install.authorize_control_write(BOOTSTRAP, record, copy.deepcopy(record))
    # over an EXISTING record the creation token may not change anything.  Two shapes, both
    # refused inside the mutation-authority layer (owner_sid is caught as a frozen field, a
    # pending write as a path outside the branch projection); neither is a version refusal.
    for mutate in (lambda value: value.__setitem__("owner_sid", "other"),
                   lambda value: value.__setitem__("pending", {"kind": "start"})):
        changed = copy.deepcopy(record)
        mutate(changed)
        code = _refusal(record, changed)
        assert code.startswith("WRITE_INTENT_FIELD_FROZEN") or \
            code.startswith("WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY"), code
        assert code != F4_CODE


def test_f4_and_f9_are_independent_rules_with_distinct_reason_codes():
    """F4 refuses creating a V2 record; F9 refuses minting generation AUTHORITY.

    The two are proven distinct in both directions: a generation-FREE V2 proposal is refused by
    F4's code, and a V1 proposal that carries generation authority is refused by F9's code -- so
    closing F4 demonstrably did not swallow, weaken or replace the F9 fuse.
    """
    generation_free = _v2("WRITE_BLOCKED")
    assert _refusal(None, generation_free) == F4_CODE

    with_baseline = _v1()
    with_baseline["accepted_baseline"] = {"accepted": True}
    assert _refusal(None, with_baseline) == F9_CODE

    with_generation = _v1()
    with_generation["guard"] = {"generation": {"selected_manifest_sha256": "a" * 64}}
    assert _refusal(None, with_generation) == F9_CODE

    assert F4_CODE != F9_CODE


# ------------------------------------------------------- V2_UNINSTALLED is write-barren

def _members():
    return list(install.RUNTIME_WRITE_INTENTS)


def test_no_branch_of_any_runtime_intent_serves_the_v2_uninstalled_exit_state():
    """The authority-level statement, independent of the record validators.

    A branch that matches this pre-state is a claim to serve a class the frozen matrix treats as a
    write-barren exit state, whether or not a validator currently masks the write.
    """
    authoritative = _uninstalled()
    assert install.classify_control_record(authoritative) == "V2_UNINSTALLED"
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    next_class = install.classify_control_record(proposed)
    changed = install._changed_fields(authoritative, proposed)

    matching = []
    for member in _members():
        for branch in install._WRITE_INTENT_POLICY[member]:
            if install._branch_matches(branch, authoritative, proposed, "V2_UNINSTALLED",
                                       next_class, changed):
                matching.append((member.name, branch.get("site"), branch.get("sources")))
    assert matching == [], "branches still serve V2_UNINSTALLED: %s" % (matching,)


def test_the_v2_uninstalled_exit_state_is_denied_end_to_end_for_every_runtime_intent():
    """Every runtime member refuses it, and no refusal is a schema accident on the PROPOSAL."""
    authoritative = _uninstalled()
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    accepted = []
    for member in _members():
        try:
            install.authorize_control_write(member, authoritative, proposed)
        except install.InstallationError:
            continue
        accepted.append(member.name)
    assert accepted == [], "intents that authorise a V2_UNINSTALLED mutation: %s" % (accepted,)


def test_the_known_widening_v2_writer_suppression_publish_is_denied():
    """The concrete counterexample: this branch used to MATCH the exit state through the family
    merge.  Asserting the branch layer is what makes the regression load-bearing rather than a
    string test."""
    intent = install.WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH
    authoritative = _uninstalled()
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    changed = install._changed_fields(authoritative, proposed)

    branches = install._WRITE_INTENT_POLICY[intent]
    assert branches, "the intent must still declare its branch"
    for branch in branches:
        assert not install._branch_matches(branch, authoritative, proposed, "V2_UNINSTALLED",
                                          install.classify_control_record(proposed), changed), \
            "the branch still serves V2_UNINSTALLED"
    assert install._source_classes(("V2_LEGACY_PENDING",)) == ("V2_LEGACY_PENDING",)
    assert "V2_UNINSTALLED" not in install._source_classes(("V2_LEGACY_PENDING",))
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(intent, authoritative, proposed)


def test_v2_transfer_stop_is_denied_on_the_v2_uninstalled_exit_state():
    """The second previously family-expanded branch, pinned explicitly.

    Its source list DID expand to V2_UNINSTALLED; measured, its target pin ('V2_BLOCKED', 'V1')
    already blocked the match.  Both facts are asserted so the branch cannot gain the exit state
    through either the family map or a later target relaxation.
    """
    intent = install.WriteIntent.V2_TRANSFER_STOP
    authoritative = _uninstalled()
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    changed = install._changed_fields(authoritative, proposed)
    for branch in install._WRITE_INTENT_POLICY[intent]:
        assert not install._branch_matches(branch, authoritative, proposed, "V2_UNINSTALLED",
                                          install.classify_control_record(proposed), changed)
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(intent, authoritative, proposed)


def test_the_source_family_no_longer_merges_v2_exit_states():
    """Structural conformance (card section 6): no implicit V2 exit-state inheritance."""
    assert "V2_UNINSTALLED" not in install._source_classes(("V2_LEGACY_PENDING",))
    assert install._source_classes(("V2_UNINSTALLED",)) == ("V2_UNINSTALLED",)
    assert install._source_classes(("V2_LEGACY_PENDING",)) == ("V2_LEGACY_PENDING",)
    # the V1 family is deliberately preserved by this correction
    assert install._source_classes(("V1",)) == ("V1", "V1_UNINSTALLED")
    assert install._source_classes(("V1_UNINSTALLED",)) == ("V1", "V1_UNINSTALLED")
    # the family map itself must not name a V2 class at all
    assert set(install._SOURCE_FAMILY) == {"V1", "V1_UNINSTALLED"}, install._SOURCE_FAMILY
    for members in install._SOURCE_FAMILY.values():
        assert not any(name.startswith("V2") for name in members), install._SOURCE_FAMILY


# ------------------------------------------------------------ the overlay is the authority

def test_the_drift_closure_overlay_records_both_rulings(drift_overlay):
    f4 = drift_overlay["F4"]
    assert f4["absent_to_v1"] == "ALLOW"
    assert f4["absent_to_v2"] == "REJECT"
    assert f4["absent_to_v3"] == "REJECT"
    assert f4["even_without_generation_fields"] is True
    exit_state = drift_overlay["V2_EXIT_STATE"]["V2_UNINSTALLED"]
    assert exit_state == {"implicit_family_membership": False, "write_barren": True}
    widening = drift_overlay["V2_EXIT_STATE"]["measured_before_this_overlay"]["known_widening"]
    assert widening["intent"] == "V2_WRITER_SUPPRESSION_PUBLISH"
    assert widening["branch_match_measured"] is True
    assert widening["end_to_end_measured"] == "refused with CONTROL_GUARD_INVALID"
    assert drift_overlay["runtime_taxonomy"]["changed_by_this_overlay"] is False
    assert drift_overlay["runtime_taxonomy"]["enum_members"] == 32


def test_the_overlay_recorded_the_measured_before_state_truthfully(drift_overlay):
    """The overlay claims the drift was executable; the candidate must now disagree with it, and
    the claim itself must remain checkable against the shape it recorded."""
    recorded = drift_overlay["F4"]["measured_before_this_overlay"]
    assert recorded["result"].startswith("AUTHORIZED")
    proposal = _v2("WRITE_BLOCKED")
    assert proposal["version"] == install.VERSION_V2
    assert _refusal(None, proposal) != recorded["result"]
    assert _refusal(None, proposal) == F4_CODE
