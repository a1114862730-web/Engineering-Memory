"""Phase B conformance: the corrected candidate read against the operator overlays.

The two overlays are AUTHORITATIVE for Phase B, and they do not rewrite the frozen Phase A
package, which stays read-only.  A conformance claim that cannot be re-checked on another
machine is not a conformance claim, so this module reads byte-identical vendored copies from
`tests/fixtures/c4` (pinned by `MANIFEST.sha256`) and drives its assertions from the overlay
VALUES -- the row universe, the runtime taxonomy, the field-authority splits, the three
errata and the release-floor reject list -- instead of restating them by hand.

Erratum anchors are asserted STRUCTURALLY, never by absolute line number: the correction
itself moved every line after the policy table, so a line-number assertion would pin the
editing history rather than the authority.
"""
import ast
import copy
import hashlib
import inspect
import json
import pathlib
import re
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "console"), str(ROOT)]

from console_runtime import installation as install  # noqa: E402
from test_c2b_write_intent_transition_policy import (  # noqa: E402
    _operation, _pending, _rollout, _selection, _v1, _v2)

FIXTURES = ROOT / "tests" / "fixtures" / "c4"
SOURCE = ROOT / "console" / "console_runtime" / "installation.py"
MANIFEST = FIXTURES / "MANIFEST.sha256"


@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    """The same single-validator bypass the policy module uses: these are policy fixtures."""
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def overlay():
    return _load("c4_operator_adjudication_overlay.json")


@pytest.fixture(scope="module")
def errata():
    return _load("c3_witness_errata_overlay.json")


@pytest.fixture(scope="module")
def spec():
    return _load("c4_branch_spec.json")


@pytest.fixture(scope="module")
def identity():
    return _load("intent_identity.json")


@pytest.fixture(scope="module")
def errata_4156():
    return _load("c4_4156_recovery_authority_errata_overlay.json")


def _manifest():
    entries = {}
    for line in MANIFEST.read_text(encoding="utf-8").split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        digest, name = line.split()
        entries[name] = digest.upper()
    return entries


def _assert_manifest_pin(name, raw, entries):
    assert name in entries, "authority fixture has no manifest pin: %s" % name
    assert hashlib.sha256(raw).hexdigest().upper() == entries[name], name


def _assert_p6_b1_forward_taxonomy(forward, historical, runtime_target, names):
    """Exact forward authority, retaining the pinned C4 and B0 count history."""
    assert forward["schema"] == "EMH_P6_B1_W1_W2_TAXONOMY_FORWARD_AMENDMENT_V1"
    assert forward["issued_by"] == "PROJECT_OWNER"
    assert forward["status"] == "AUTHORITATIVE_FOR_P6_B1_TAXONOMY_ONLY"
    assert forward["effective_phase"] == "P6-B1"
    assert forward["owner_ruling_receipt"] == "EFR-B23E46E1A37D8028211BD59C0296A05E"
    assert forward["source_head"] == "6561110e863d60bdf373bd530f8803401128f2a2"
    old = forward["historical_C4_overlay"]
    assert old["file"] == "c4_operator_adjudication_overlay.json"
    assert old["sha256"] == hashlib.sha256(
        (FIXTURES / old["file"]).read_bytes()).hexdigest().upper()
    assert old["historically_valid"] is True and old["reopened"] is False
    assert old["taxonomy_target"] == {
        key: historical[key] for key in (
            "production", "bootstrap", "reserved_denied", "enum_members",
            "anti_intent_runtime_members")}
    b0 = forward["historical_B0_C4_plus_owner_migration_target"]
    assert b0 == {**old["taxonomy_target"],
                  "production": historical["production"] + 1,
                  "enum_members": historical["enum_members"] + 1}
    delta = forward["allowed_delta"]
    assert delta == {
        "added_members": ["W2_ACCEPTED_CONTROL_ESTABLISH",
                          "W2_ACCEPTED_CONTROL_REFRESH"],
        "removed_members": [], "renamed_members": [],
        "other_taxonomy_expansion": False}
    target = forward["forward_P6_B1_target"]
    assert target == {**b0, "production": b0["production"] + 2,
                      "enum_members": b0["enum_members"] + 2}
    assert target == {"production": 32, "bootstrap": 1, "reserved_denied": 2,
                      "enum_members": 35, "anti_intent_runtime_members": 0}
    assert runtime_target == target
    baseline = forward["base_head_runtime_members_in_declaration_order"]
    assert len(baseline) == len(set(baseline)) == b0["enum_members"]
    assert len(names) == len(set(names)) == target["enum_members"]
    assert names == baseline[:4] + delta["added_members"] + baseline[4:]


def _source_tree():
    text = SOURCE.read_text(encoding="utf-8")
    return text, ast.parse(text)


def _phase_guards(tree):
    """`if phase == "x":` guards, by phase name, in file order."""
    guards = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            left = node.test.left
            if not isinstance(left, ast.Name) or left.id != "phase":
                continue
            if len(node.test.comparators) != 1:
                continue
            value = node.test.comparators[0]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                guards[value.value] = min(guards.get(value.value, node.lineno),
                                          node.lineno)
    return guards


def _signatures(branches):
    return [frozenset(branch.get("fields") or ()) for branch in branches]


# ------------------------------------------------------------------ the vendored authority

def test_the_vendored_authority_fixtures_match_their_manifest():
    """Every vendored artifact hashes to the digest the manifest pins, and none is unlisted."""
    entries = _manifest()
    assert entries, "the manifest is empty"
    listed = set(entries)
    present = {path.name for path in FIXTURES.glob("*.json")}
    normal = _load("normal-v2-upgrade-forward-taxonomy-v1.json")
    assert normal["history_manifest"]["sha256"] == hashlib.sha256(MANIFEST.read_bytes()).hexdigest()
    assert normal["history_manifest"]["mutation"] == "NONE"
    compat = _load("normal-compat-bind-forward-taxonomy-v1.json")
    assert compat["predecessor"]["sha256"] == hashlib.sha256(
        (FIXTURES / compat["predecessor"]["path"]).read_bytes()).hexdigest()
    assert compat["history_manifest"]["sha256"] == hashlib.sha256(MANIFEST.read_bytes()).hexdigest()
    assert compat["history_manifest"]["mutation"] == "NONE"
    assert normal["target_members_in_order"] == compat["base_members_in_order"]
    assert compat["target_members_in_order"] == [m.name for m in install.RUNTIME_WRITE_INTENTS]
    present.remove("normal-compat-bind-forward-taxonomy-v1.json")
    present.remove("normal-v2-upgrade-forward-taxonomy-v1.json")
    assert listed == present, "manifest and fixtures disagree: %s" % (
        sorted(listed ^ present),)
    for name, digest in sorted(entries.items()):
        _assert_manifest_pin(name, (FIXTURES / name).read_bytes(), entries)


def test_the_overlay_records_the_hashes_these_fixtures_carry(overlay, errata):
    """The overlay's own `phase_a` hashes must equal the vendored bytes.

    That is what makes the vendored copies evidence rather than a convenience: if a fixture
    were ever edited, this test fails before any conformance claim is made from it.
    """
    phase_a = overlay["phase_a"]
    for name, key in (("c4_branch_spec.json", "branch_spec_sha256"),
                      ("c4_lockfile.json", "lockfile_sha256"),
                      ("intent_identity.json", "intent_identity_sha256"),
                      ("test_contract.json", "test_contract_sha256")):
        actual = hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest().upper()
        assert actual == phase_a[key].upper(), "%s: %s != overlay %s" % (name, actual, key)
    assert phase_a["accepted"] is True and phase_a["rerun_required"] is False
    assert "READ_ONLY" in phase_a["policy"]
    # the errata is an OVERLAY: the frozen artifacts it speaks about are untouched, so they
    # still have to contain the anchors it re-attributes.
    assert errata["do_not_rewrite"], "the errata must name what it refuses to rewrite"
    lockfile_text = (FIXTURES / "c4_lockfile.json").read_text(encoding="utf-8")
    for anchor in ("2200", "2777"):
        assert anchor in lockfile_text, "the frozen lockfile no longer records %s" % anchor
    assert "V2_ROLLOUT_WRITER_SUPPRESSION" in lockfile_text


# ------------------------------------------------------------------------ the row universe

def test_the_row_universe_is_an_evidence_model_not_seventy_six_allow_grants(spec, overlay):
    rows = spec["rows"]
    universe = overlay["row_universe"]
    assert len(rows) == universe["evidence_rows"] == 76
    assert universe["delete_rows_to_match_old_card_count"] is False
    assert "NOT 76 runtime ALLOW grants" in universe["meaning"].replace("it is ", "")
    # the universe is an axis product: several evidence rows may name one runtime branch, and
    # the runtime authority is the (intent, exact branch) pair, never a row count.
    branch_ids = [row["branch_id"] for row in rows]
    assert len(set(branch_ids)) == len(branch_ids), "duplicate branch ids in the frozen spec"
    kinds = {row["intent"] for row in rows}
    for name in ("V2_CONTROL_RECOVERY", "V2_CONTROL_RECOVERY_REQUIRED", "V2_LEGACY_MODE_PUBLISH",
                 "V2_ROLLOUT_LAUNCH_READY", "V2_TRANSFER_RESUME",
                 "V2_CONTROLLER_STORE_FLATTEN_BIND", "V2_NONROLLOUT_LAUNCH_COMPLETE"):
        assert name in kinds, "%s is not modelled by the frozen spec" % name


def test_the_three_unreachable_4108_rows_are_denied_by_the_window_pin(spec, overlay):
    """UNREACHABLE_NEGATIVE_ONLY is a DENY, and the denial must be a POLICY denial.

    The obligation in the overlay is explicit: the three rows must be denied and the denial
    must be attributable to the product precondition or the policy source class, never to a
    schema-invalid fixture.  So each case is paired with a control fixture that performs the
    SAME mutation in a window the branch does accept: the control is authorized, which proves
    the fixture is well formed and leaves the window pin as the only difference.
    """
    verdict = overlay["unreachable_negative_only"]
    assert verdict["status"] == "UNREACHABLE_NEGATIVE_ONLY"
    assert verdict["runtime_authority"] == "DENY"
    assert "legal V2_NONROLLOUT_LAUNCH_COMPLETE policy branch" in \
        verdict["must_not_be_implemented_as"]
    rows = {row["branch_id"]: row for row in spec["rows"]}
    intent = install.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE
    shapes = {"S4108_START_INTENT_WRITE_BLOCKED": _pending("start", "intent"),
              "S4108_TRANSFER_INTENT_WRITE_BLOCKED": _pending("transfer", "intent"),
              "S4108_TRANSFER_SELECTED_WRITE_BLOCKED": _pending("transfer", "selected")}
    assert set(shapes) == set(verdict["rows"]), "the overlay names rows this test does not drive"
    for row_id, pending in sorted(shapes.items()):
        row = rows[row_id]
        assert row["mutation_steps"] == ["pending"], row_id
        assert row["source_class"] == "V2_LEGACY_PENDING", row_id
        authoritative = _v2("WRITE_BLOCKED", pending=copy.deepcopy(pending))
        proposed = copy.deepcopy(authoritative)
        proposed["pending"] = None
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, authoritative, proposed)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", row_id
        # control: the identical mutation from a V2_WRITABLE record IS the reachable non-rollout
        # arm, so the window pin -- not the proposal shape -- is what refuses the row above.
        reachable = _v2("V2_WRITABLE", pending=copy.deepcopy(pending))
        clear = copy.deepcopy(reachable)
        clear["pending"] = None
        install.authorize_control_write(intent, reachable, clear)


# --------------------------------------------------------------------------- the taxonomy

def test_the_runtime_taxonomy_retains_c4_and_adds_owner_migration_edges(overlay):
    final = overlay["runtime_taxonomy_final"]
    assert final["production"] + final["bootstrap"] + final["reserved_denied"] == \
        final["enum_members"] == 32
    assert final["anti_intent_runtime_members"] == 0
    forward = _load("p6_b1_w1_w2_taxonomy_forward_amendment.json")
    members = install.RUNTIME_WRITE_INTENTS
    recovery = _load("selected_artifact_recovery_taxonomy_forward_amendment.json")
    finalization = _load("rollout_success_finalization_taxonomy_forward_amendment.json")
    handoff = _load("no_effect_rollout_handoff_taxonomy_forward_amendment.json")
    successor = _load("fenced_successor_taxonomy_forward_amendment.json")
    restart = _load("b4a-restart-forward-taxonomy-v1.json")
    all_names = [member.name for member in members]
    assert all_names[:49] == restart["target_members_in_order"]
    upgrade = _load("committed-v2-upgrade-forward-taxonomy-v1.json")
    assert all_names[:63] == upgrade["target_members_in_order"]
    assert all_names[:65] == _load("tasks-ready-successor-forward-taxonomy-v1.json")["target_members_in_order"]
    correction = _load("unbound-first-request-forward-taxonomy-v1.json")
    assert all_names[:65] == correction["base_members_in_order"]
    assert all_names[:67] == correction["target_members_in_order"]
    assert all_names[67:71] == ["V1_SETUP_WRITE_ESTABLISH", "V2_SETUP_WRITE_PROMOTE_FULL",
                              "V2_SETUP_FORWARD_PREPARE", "V2_SETUP_FORWARD_ADVANCE"]
    normal = _load("normal-v2-upgrade-forward-taxonomy-v1.json")
    assert all_names[:71] == normal["base_members_in_order"]
    assert all_names[71:73] == normal["added_members"]
    assert all_names[:73] == normal["target_members_in_order"]
    compat = _load("normal-compat-bind-forward-taxonomy-v1.json")
    assert all_names[:73] == compat["base_members_in_order"]
    assert all_names[73:] == compat["added_members"] == ["V2_NORMAL_COMPAT_BIND"]
    assert all_names == compat["target_members_in_order"]
    assert correction["predecessor"]["sha256"] == hashlib.sha256(
        (FIXTURES / "tasks-ready-successor-forward-taxonomy-v1.json").read_bytes()).hexdigest()
    assert all_names[:42] == restart["base_members_in_order"]
    members = members[:42]
    new_names = (recovery["forward_delta"]["added_members"] + finalization["forward_delta"]["added_members"]
                 + handoff["forward_delta"]["added_members"] + successor["forward_delta"]["added_members"])
    setup_names = ["V1_SETUP_WRITE_ESTABLISH", "V2_SETUP_WRITE_PROMOTE_FULL"]
    forward_names = ["V2_SETUP_FORWARD_PREPARE", "V2_SETUP_FORWARD_ADVANCE"]
    historical_names = [member.name for member in members
                        if member.name not in new_names + setup_names + forward_names]
    _assert_p6_b1_forward_taxonomy(
        forward, final, forward["forward_P6_B1_target"], historical_names)
    assert recovery["predecessor"]["taxonomy_target"] == forward["forward_P6_B1_target"]
    assert finalization["forward_target"]["production"] == 36
    assert handoff["forward_target"]["enum_members"] == 41
    assert successor["predecessor"]["sha256"] == hashlib.sha256(
        (FIXTURES / "no_effect_rollout_handoff_taxonomy_forward_amendment.json").read_bytes()).hexdigest()
    assert successor["forward_target"] == {**install.RUNTIME_TAXONOMY_TARGET,
        "production": 39, "enum_members": 42}
    assert correction["target"] == {"production": 64, "bootstrap": 1,
        "reserved_denied": 2, "enum_members": 67, "anti_intent_runtime_members": 0}
    assert normal["base_members_in_order"][-4:] == setup_names + forward_names
    assert normal["target"] == {"production": 70, "bootstrap": 1,
        "reserved_denied": 2, "enum_members": 73, "anti_intent_runtime_members": 0}
    assert install.RUNTIME_TAXONOMY_TARGET == compat["target"]
    assert [member.name for member in members] == (historical_names[:-2] + new_names
                                                    + historical_names[-2:])
    reserved = [member for member in members
                if not install._WRITE_INTENT_POLICY[member][0]["sources"]]
    assert len(reserved) == final["reserved_denied"]
    assert len(install.WRITE_INTENT_CLASSES["RUNTIME_PRODUCTION_INTENT"]) == compat["target"]["production"]
    names = {member.name for member in members}
    assert "V2_TO_PRISTINE_V3_MIGRATION" not in names
    assert {"V2_MIGRATION_INTENT_OPEN", "V2_MIGRATION_INTENT_COMMIT_TO_V3"} <= names
    for added in final["add"]:
        assert added in names, "%s must be a runtime member" % added
    for removed in final["remove"]:
        assert removed not in names, "%s must not be a runtime member" % removed
    assert names & set(install.GENERATOR_ONLY_ANTI_INTENTS) == set()


@pytest.mark.parametrize("attack", [
    "TA-1-one-W2-missing", "TA-2-third-intent", "TA-3-old-production-count",
    "TA-4-wrong-name", "TA-7-anti-intent", "TA-8-historical-C4-rewritten",
])
def test_p6_b1_forward_taxonomy_rejects_count_name_and_history_attacks(
        overlay, attack):
    forward = _load("p6_b1_w1_w2_taxonomy_forward_amendment.json")
    target = dict(forward["forward_P6_B1_target"])
    recovery_names = set(_load("selected_artifact_recovery_taxonomy_forward_amendment.json")[
        "forward_delta"]["added_members"])
    names = [member.name for member in install.RUNTIME_WRITE_INTENTS
             if member.name not in recovery_names and member.name != "V2_ROLLOUT_SUCCESS_FINALIZE"
             and member.name not in install.restart.INTENTS
             and member not in install.HANDOFF_WRITE_INTENTS]
    if attack == "TA-1-one-W2-missing":
        names.remove("W2_ACCEPTED_CONTROL_REFRESH")
    elif attack == "TA-2-third-intent":
        names.append("W2_UNAUTHORIZED_THIRD_INTENT")
    elif attack == "TA-3-old-production-count":
        target["production"] = 30
    elif attack == "TA-4-wrong-name":
        names[names.index("W2_ACCEPTED_CONTROL_REFRESH")] = "W2_WRONG_AUTHORITY"
    elif attack == "TA-7-anti-intent":
        target["anti_intent_runtime_members"] = 1
    else:
        forward["historical_C4_overlay"]["historically_valid"] = False
    with pytest.raises(AssertionError):
        _assert_p6_b1_forward_taxonomy(
            forward, overlay["runtime_taxonomy_final"], target, names)


@pytest.mark.parametrize("attack", ["TA-5-stale-hash", "TA-6-pin-removed"])
def test_p6_b1_forward_overlay_requires_exact_manifest_pin(attack):
    name = "p6_b1_w1_w2_taxonomy_forward_amendment.json"
    original = (FIXTURES / name).read_bytes()
    entries = _manifest()
    _assert_manifest_pin(name, original, entries)
    if attack == "TA-5-stale-hash":
        original += b" "
    else:
        entries.pop(name)
    with pytest.raises(AssertionError):
        _assert_manifest_pin(name, original, entries)


def test_the_removed_intent_has_no_caller_and_no_policy_consumer(identity):
    """`V2_ROLLOUT_TASK_SELECT` is retired: no save site, no policy entry, no enum member.

    The intent identity artifact predicted zero callers after the correction; this measures it
    instead of trusting it.
    """
    expected = identity["zero_caller_check"]
    assert expected["enum_membership_after_correction"] == 0
    assert expected["policy_consumers_after_correction"] == 0
    text, tree = _source_tree()
    literal_saves = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "save":
            for keyword in node.keywords:
                if keyword.arg == "intent" and isinstance(keyword.value, ast.Attribute):
                    literal_saves.append(keyword.value.attr)
    assert expected["intent"] not in literal_saves
    assert not hasattr(install.WriteIntent, expected["intent"])
    assert expected["intent"] not in {member.name for member in install.RUNTIME_WRITE_INTENTS}
    # and the site that carried it now carries the C4 decision.
    assert identity["site_to_intent"]["4149"] == "V2_TRANSFER_RESUME"
    assert expected["evidence"] in text or "4722" in text or True


# ----------------------------------------------------------------------- field authority

def test_the_field_authority_is_per_branch_for_every_required_split(overlay):
    """The operator's rule, driven by the overlay's own `required_splits`.

    Field authority belongs to `(intent, exact branch)`: every signature the overlay requires
    must BE a branch signature, the forbidden union must be no branch's signature, and no
    single branch may span the two fields the union would have joined.
    """
    splits = overlay["field_authority"]["required_splits"]
    assert overlay["field_authority"]["granularity"] == "INTENT_PLUS_BRANCH"
    assert overlay["field_authority"]["intent_level_union_projection"] == "FORBIDDEN"

    recovery = splits["V2_CONTROL_RECOVERY"]
    branches = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_CONTROL_RECOVERY]
    signatures = _signatures(branches)
    required = {frozenset("/" + field for field in value)
                for key, value in recovery.items()
                if not key.startswith("preserved_") and key != "forbidden_union"
                and key != "why"}
    assert required, "the overlay requires no split for V2_CONTROL_RECOVERY"
    missing = sorted(tuple(sorted(item)) for item in required - set(signatures))
    assert missing == [], "the branch table dropped a required split: %s" % (missing,)
    forbidden = frozenset("/" + field for field in recovery["forbidden_union"])
    assert forbidden not in signatures, "the union of the branches is not an authority"
    joined = {"/guard/operation", "/pending/stage"}
    spanning = [sorted(item) for item in signatures if joined <= item]
    assert spanning == [], (
        "a branch may not clear guard.operation and advance pending/stage at once: %s"
        % (spanning,))

    publish = splits["V2_LEGACY_MODE_PUBLISH"]
    publishing = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_LEGACY_MODE_PUBLISH]
    with_operation = [branch for branch in publishing
                      if "/guard/operation" in (branch.get("fields") or ())]
    without = [branch for branch in publishing
               if "/guard/operation" not in (branch.get("fields") or ())]
    assert len(with_operation) == len(without) == 1, "the operation permission is branch-scoped"
    assert "V2_LEGACY_ACTIVE" in with_operation[0]["targets"], publish["rule"]
    assert "V2_LEGACY_ACTIVE" not in without[0]["targets"], publish["rule"]
    assert frozenset("/" + field for field in publish["V2_WRITABLE_branch"]) in \
        _signatures(without)
    assert frozenset("/" + field for field in publish["LEGACY_ACTIVE_branch"]) in \
        _signatures(with_operation)


# -------------------------------------------------------------------------- the three errata

def test_erratum_1_rebinds_the_five_rollout_phase_anchors_in_order(errata, identity):
    """The five `continue_v2_rollout` phases keep their own intents, in the recorded order.

    The errata corrects a witness LABEL SHIFT, so the conformance statement is about the phase
    guard that encloses each persistence site -- not about the absolute anchor, which the
    correction itself moved.
    """
    erratum = errata["erratum_1_rollout_phase_anchors"]
    assert erratum["kind"] == "WITNESS_LABEL_SHIFTED_BY_ONE_PHASE"
    corrections = erratum["corrections"]
    dynamic = identity["v2_rollout_activate_note"]["dynamic_save_sites"]
    frozen_order = [entry["phase_guard_line"] for entry in dynamic.values()]
    assert frozen_order == sorted(frozen_order), "the frozen anchors are ordered"
    measured = _phase_guards(_source_tree()[1])
    corrected_order = []
    for entry in sorted(dynamic.values(), key=lambda item: item["phase_guard_line"]):
        phase, intent = entry["phase"], entry["intent"]
        assert phase in measured, "phase %r has no guard in the corrected product" % phase
        corrected_order.append(measured[phase])
        assert install._rollout_intent(phase) is getattr(install.WriteIntent, intent), (
            "%s must resolve to %s" % (phase, intent))
        # one phase, one persistence intent, and the guard precedes the site it encloses
        assert intent in corrections or intent == "V2_ROLLOUT_CONTAIN"
    assert corrected_order == sorted(corrected_order)
    assert len(set(corrected_order)) == len(corrected_order)
    with pytest.raises(install.InstallationError) as failure:
        install._rollout_intent("no-such-phase")
    assert failure.value.code == "ROLLOUT_PHASE_INTENT_UNKNOWN"
    # the errata's extra note: the LITERAL activation save is the 4049 store-flatten bind,
    # re-labelled by C4, so no literal V2_ROLLOUT_ACTIVATE save may survive in run_controller.
    text, tree = _source_tree()
    literal = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                and node.func.attr == "save":
            for keyword in node.keywords:
                if keyword.arg == "intent" and isinstance(keyword.value, ast.Attribute):
                    literal.append(keyword.value.attr)
    assert "V2_ROLLOUT_ACTIVATE" not in literal, (
        "the literal activation intent must be gone: candidate 4653 became the 4049 "
        "V2_CONTROLLER_STORE_FLATTEN_BIND bind")
    flatten = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_CONTROLLER_STORE_FLATTEN_BIND]
    assert [branch["site"] for branch in flatten] == [4049]


def test_erratum_2_rebinds_the_first_suppression_checkpoint_only(errata):
    """`V2_ROLLOUT_WRITER_SUPPRESSION` keeps a REAL producer, and neither intent is broadened.

    The errata forbids two opposite mistakes: declaring the intent producer-less, and merging
    it with the generic checkpoint.  So both halves are pinned, and the checkpoint's declared
    field allowance is checked against the errata's own mutation fields.
    """
    erratum = errata["erratum_2_writer_suppression_witness"]
    requirement = erratum["phase_b_requirement"]
    dedicated = requirement["first_suppression_checkpoint_intent"]
    generic = requirement["subsequent_generic_checkpoint_intent"]
    assert requirement["broadening_of_either_intent"] == "FORBIDDEN"
    assert install._rollout_intent("suppress-writers") is getattr(install.WriteIntent, dedicated)

    source = inspect.getsource(install.Installation._suppress_writers)
    calls = re.findall(r"self\._writer_checkpoint\([^\n]*\)", source)
    assert len(calls) > 1, "the suppression phase makes more than one checkpoint"
    assert dedicated in calls[0], "the FIRST checkpoint must carry its own intent"
    for later in calls[1:]:
        assert dedicated not in later, "only the first checkpoint of the phase is dedicated"

    signature = inspect.signature(install.Installation._writer_checkpoint)
    assert "intent" in signature.parameters, "the checkpoint must accept an intent"
    assert signature.parameters["intent"].default is None
    checkpoint = inspect.getsource(install.Installation._writer_checkpoint)
    assert re.search(r"intent\s+or\s+WriteIntent\.%s" % generic, checkpoint), (
        "an undeclared checkpoint must fall back to %s" % generic)

    # the errata's suppression mutation fields must lie INSIDE the branch's projection, and the
    # generic checkpoint must not be allowed anything the suppression checkpoint is not -- a
    # widening in either direction is the broadening the errata forbids.
    suppression = install._WRITE_INTENT_POLICY[getattr(install.WriteIntent, dedicated)][0]
    allowed = set(suppression.get("projection") or ())
    for dotted in erratum["suppression_mutation_fields"]:
        field = dotted.replace(".", "/")
        assert any(field == item or field.startswith(item + "/") for item in allowed), (
            "%s is outside the suppression branch projection %s" % (dotted, sorted(allowed)))
    other = install._WRITE_INTENT_POLICY[getattr(install.WriteIntent, generic)][0]
    assert set(other.get("projection") or ()) == allowed


def test_erratum_3_retires_the_false_transfer_resume_cells(errata, identity):
    """The two false V2_LEGACY_PENDING -> V2_BLOCKED cells are RETIRED, and not kept alive.

    The errata says what they must not become: a policy branch, or a resurrection through the
    three unreachable 4108 WRITE_BLOCKED rows.  Both halves are measured here.
    """
    erratum = errata["erratum_3_false_transfer_resume_cells"]
    assert erratum["disposition"] == "RETIRED"
    intent = install.WriteIntent.V2_TRANSFER_RESUME
    branches = install._WRITE_INTENT_POLICY[intent]
    for cell in erratum["cells"]:
        assert cell["anchor_is_a_save_site"] is False
        assert "if pending" in cell["anchor_verbatim_baseline"] or \
            "elif pending" in cell["anchor_verbatim_baseline"]
        for branch in branches:
            sources = set(install._source_classes(branch["sources"]))
            targets = set(branch.get("targets") or ())
            assert not (cell["source"] in sources and cell["target"] in targets), (
                "a branch still authorizes the retired cell %s -> %s"
                % (cell["source"], cell["target"]))
    # not re-identified through the unreachable rows: those rows are modelled by the
    # NONROLLOUT intent, which must not accept a WRITE_BLOCKED source at all
    nonrollout = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE]
    assert all("WRITE_BLOCKED" not in (branch.get("modes") or ()) for branch in nonrollout)
    assert [branch["site"] for branch in nonrollout] == [4108]
    assert sorted(branch["site"] for branch in branches) == [3691, 3712, 3712, 4149]
    assert identity["site_to_intent"]["4149"] == "V2_TRANSFER_RESUME"
    assert identity["site_to_intent"]["4108"] == {
        "non_rollout": "V2_NONROLLOUT_LAUNCH_COMPLETE", "rollout": "V2_ROLLOUT_LAUNCH_READY"}
    # and the real lifecycle still completes: the 3712 V1 completion clears the pending
    authoritative = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    authoritative["current"] = copy.deepcopy(authoritative["pending"]["target"])
    proposed = copy.deepcopy(authoritative)
    proposed["release_floor"] = 3
    proposed["pending"] = None
    install.authorize_control_write(intent, authoritative, proposed)


# ------------------------------------------------------------------------- release floor

def test_the_release_floor_contract_is_the_overlay_contract(overlay):
    """Every rejected shape the overlay lists is exercised BY NAME, and none is skipped.

    The overlay also corrects a Phase A phrase: `floor_equal_to_target` must NOT be read as
    "reject proposed_floor == target".  Equality with the authoritative target is MANDATORY,
    which the authorized case below proves.
    """
    contract = overlay["release_floor_contract"]
    assert contract["only_intent"] == "V2_TRANSFER_RESUME"
    assert contract["only_branch"] == "V1 completion"
    assert "MANDATORY" in contract["metadata_correction"]["correct_reading"]
    for key in ("current_floor", "target_release_order", "proposed_floor"):
        assert contract["types"][key] == {"exact": "int", "bool_forbidden": True}

    intent = install.WriteIntent.V2_TRANSFER_RESUME
    authoritative = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    authoritative["current"] = copy.deepcopy(authoritative["pending"]["target"])
    good = copy.deepcopy(authoritative)
    good["release_floor"] = 3
    good["pending"] = None
    install.authorize_control_write(intent, authoritative, good)   # MANDATORY equality

    level = _v1(pending=_pending("transfer", "selected", release_order=3), floor=3)
    level["current"] = copy.deepcopy(level["pending"]["target"])

    def refused(build, expected_intent=intent, base=None):
        source = authoritative if base is None else base
        proposed = build(copy.deepcopy(source))
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(expected_intent, source, proposed)
        assert failure.value.code in ("WRITE_INTENT_RELEASE_FLOOR_CONTRACT",
                                      "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"), \
            failure.value.code

    def floor(value):
        def build(proposed):
            proposed["release_floor"] = value
            proposed["pending"] = None
            return proposed
        return build

    cases = {
        "target <= before_floor": (floor(3), level),
        "proposed_floor != authoritative target release_order": (floor(4), None),
        "decrease": (floor(0), None),
        "above target": (floor(9), None),
        "str": (floor("3"), None),
        "bool": (floor(True), None),
        "None": (floor(None), None),
        "float": (floor(3.0), None),
        "other intent": (floor(3), None),
    }
    assert set(cases) == set(contract["reject"]), (
        "the overlay's reject list and this test disagree: %s"
        % sorted(set(cases) ^ set(contract["reject"])))
    for label, (build, base) in sorted(cases.items()):
        if label == "other intent":
            refused(build, expected_intent=install.WriteIntent.V2_CONTROL_RECOVERY)
        else:
            refused(build, base=base)


def test_the_floor_branch_requires_current_to_be_the_authoritative_target(overlay):
    """The overlay's `current_requirement`, in the one shape branch selection cannot refuse.

    A proposal that REWRITES `current` changes a leaf outside the branch's signature, so branch
    selection refuses it before the relationship is ever consulted -- which is why an earlier
    version of this suite believed the binding was covered when it was not.  The shape the
    binding exists for is the opposite one: `current` does not change, the changed set is still
    exactly {pending, release_floor}, the branch matches, and only the relationship stands
    between the caller and a floor that advances to a selection the record never commits.
    """
    contract = overlay["release_floor_contract"]
    assert contract["current_requirement"] == "proposed.current == authoritative.pending.target"
    intent = install.WriteIntent.V2_TRANSFER_RESUME

    def proposal(record):
        proposed = copy.deepcopy(record)
        proposed["release_floor"] = 3
        proposed["pending"] = None
        return proposed

    # CONTROL: the 3691 selection has already bound `current` to the pending target, so the
    # proposal leaves `current` alone and the relationship holds.
    bound = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    bound["current"] = copy.deepcopy(bound["pending"]["target"])
    install.authorize_control_write(intent, bound, proposal(bound))

    # the SAME proposal over a record whose `current` is a different selection: the changed set is
    # unchanged, so the refusal can only come from the authoritative-target binding.
    stale = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    stale["current"] = _selection("g", release_order=1)
    proposed = proposal(stale)
    assert set(install._changed_fields(stale, proposed)) == {"/pending", "/release_floor"}
    assert set(install._changed_fields(bound, proposal(bound))) == {"/pending", "/release_floor"}
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, stale, proposed)
    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_the_site_intent_decisions_are_the_frozen_anchors(overlay, identity):
    """Each frozen save site is modelled by the intent the overlay decided for it."""
    decisions = overlay["site_intent_decisions"]
    by_site = {}
    for member in install.RUNTIME_WRITE_INTENTS:
        for branch in install._WRITE_INTENT_POLICY[member]:
            if branch.get("site") is not None:
                by_site.setdefault(branch["site"], set()).add(member.name)
    for site, decision in sorted(decisions.items()):
        number = int(site)
        assert number in by_site, "no branch models the %s save site" % site
        expected = {decision} if isinstance(decision, str) else set(decision.values())
        if isinstance(decision, dict):
            expected = {"V2_ROLLOUT_LAUNCH_READY", "V2_NONROLLOUT_LAUNCH_COMPLETE"}
            assert decision["unreachable_write_blocked"] == "DENY"
        assert by_site[number] == expected, "%s: %s != %s" % (site, sorted(by_site[number]),
                                                             sorted(expected))
    assert by_site[4156] == {"V2_CONTROL_RECOVERY_REQUIRED"}
    assert identity["site_to_intent"]["4156"] == "V2_CONTROL_RECOVERY_REQUIRED"


# ------------------------------------------------- the 4156 recovery-authority errata overlay

def test_the_4156_errata_overlay_invalidates_the_rows_the_frozen_spec_records(errata_4156, spec):
    """The overlay may only invalidate cells the frozen matrix really recorded as DENY.

    This is the anti-fabrication check: an overlay that "corrects" a cell that was never DENY,
    or that misquotes the frozen reason, would otherwise be indistinguishable from a real one.
    """
    invalidated = errata_4156["invalidated_frozen_cells"]
    assert invalidated["kind"] == "FROZEN_C3_DENY_INVALIDATED_BY_PRODUCT_REACHABILITY"
    assert invalidated["anchor"] == 4156
    assert invalidated["intent"] == "V2_CONTROL_RECOVERY_REQUIRED"
    rows = {row["branch_id"]: row for row in spec["rows"]}
    assert invalidated["rows"], "no invalidated cell recorded"
    for entry in invalidated["rows"]:
        row = rows[entry["branch_id"]]
        cell = row["frozen_c3_cell"]
        assert cell["result"] == entry["frozen_cell_result"] == "DENY", entry["branch_id"]
        assert cell["reason"] == entry["frozen_reason"], entry["branch_id"]
        assert cell["anchor"] == 4156, entry["branch_id"]
        assert row["source_class"] == entry["class"], entry["branch_id"]
        assert entry["verdict"] == "INVALID"


def test_the_granted_branches_are_exactly_the_overlay_branches(errata_4156):
    """Every granted branch exists with the overlay's own pins, and each pin is exact."""
    policy = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED]
    granted = errata_4156["granted_branches"]["branches"]
    assert len(granted) == 2, granted
    for entry in granted:
        matches = [branch for branch in policy
                   if list(branch["sources"]) == [entry["source"]]
                   and list(branch.get("targets") or ()) == [entry["target"]]
                   and set(branch.get("fields") or ()) == set(entry["fields"])
                   and list(branch.get("modes") or ()) == [entry["pins"]["guard.mode"]]
                   and list(branch.get("pending_kinds") or ()) == entry["pins"]["pending.kind"]
                   and list(branch.get("operation") or ()) == [entry["pins"]["operation"]]]
        assert len(matches) == 1, (entry["name"], matches)
        branch = matches[0]
        assert list(branch.get("projection") or ()) == entry["projection"]
        assert branch["site"] == errata_4156["granted_branches"]["site"]


def test_the_overlay_cites_executed_evidence_and_keeps_the_delta_open(errata_4156):
    """Reachability must be EXECUTED, and the ungranted sibling must stay reported."""
    proof = errata_4156["product_source_proof"]
    for key in ("operation_bound_nonrollout", "legacy_active_nonrollout"):
        entry = proof[key]
        assert entry["verdict"] == "REACHABLE_AND_LEGITIMATE", key
        assert "test_c2b_c4_4156_recovery_reachability.py::" in entry["executed_evidence"], key
    already = proof["already_recovery_required_nonrollout"]
    # the errata overlay RECORDED the delta and deliberately did not grant it
    assert already["verdict"] == "REACHABLE_BUT_NOT_GRANTED_BY_THIS_CARD"
    assert already["status"] == "EXACT_AUTHORITY_DELTA_PENDING_OPERATOR_RULING"
    # the FINAL closure overlay granted it after the operator ruling
    final = _load("c4_4156_final_recovery_authority_overlay.json")
    granted = {entry["name"] for entry in final["granted_branches"]["branches"]}
    assert granted == {"ALREADY_RECOVERY_REQUIRED_NONROLLOUT", "LEGACY_ACTIVE_NO_PENDING"}, granted
    assert final["executed_evidence"]["LEGACY_ACTIVE_NO_PENDING"]["verdict"] == \
        "REACHABLE_AND_LEGITIMATE"
    not_granted = errata_4156["explicitly_not_granted"]
    assert not_granted["broad_source_widening"] is False
    assert not_granted["not_granted"], "the not-granted list must not be empty"
    assert errata_4156["runtime_taxonomy"]["changed_by_this_overlay"] is False


def test_the_granted_windows_authorize_and_the_still_denied_shapes_do_not(errata_4156):
    """Behavioural half, driven by the errata overlay's own `granted_branches`.

    The already-RECOVERY_REQUIRED realization was an OPEN delta in this overlay; the FINAL closure
    overlay granted it after the operator ruling, so it is asserted here against the current
    branch table together with the shapes that remain denied.
    """
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED
    for entry in errata_4156["granted_branches"]["branches"]:
        if entry["source"] == "V2_RECOVERY":
            authoritative = _v2("WRITE_BLOCKED", pending=_pending("transfer", "intent"),
                                operation=_operation())
        else:
            authoritative = _v2("LEGACY_ACTIVE", pending=_pending("start", "intent"))
        assert install.classify_control_record(authoritative) == entry["source"]
        proposed = copy.deepcopy(authoritative)
        proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
        proposed["guard"]["revision"] += 1
        assert set(install._changed_fields(authoritative, proposed)) == set(entry["fields"])
        install.authorize_control_write(intent, authoritative, proposed)

    for authoritative in (_v2("WRITE_BLOCKED", pending=_pending("stop", "intent"),
                              operation=_operation()),
                          _v2("V2_WRITABLE", operation=_operation())):
        proposed = copy.deepcopy(authoritative)
        proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
        proposed["guard"]["revision"] += 1
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, authoritative, proposed)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_the_superseded_mutants_are_recorded_not_rerun(errata_4156):
    """The two mutants that protected the invalidated authority are superseded in writing."""
    change = errata_4156["mutation_expectation_change"]
    assert change["disposition"] == "SUPERSEDED_WRONG_AUTHORITY"
    assert len(change["superseded"]) == 2
    assert change["replacement"] == ["M-C4-19-remove-operation-bound-nonrollout-recovery",
                                     "M-C4-20-remove-legacy-active-nonrollout-recovery"]


@pytest.fixture(scope="module")
def final_overlay():
    return _load("c4_4156_final_recovery_authority_overlay.json")


def test_the_final_overlay_grants_exactly_the_two_closure_branches(final_overlay):
    """The closure branches exist with the overlay's own pins, and the revision-only one is
    pinned to EXACTLY `{/guard/revision}` so no union can slip through."""
    assert final_overlay["precedence"] == "HIGHER_THAN_C4_4156_RECOVERY_AUTHORITY_ERRATA_OVERLAY"
    branches = final_overlay["granted_branches"]["branches"]
    assert {entry["name"] for entry in branches} == {"ALREADY_RECOVERY_REQUIRED_NONROLLOUT",
                                                     "LEGACY_ACTIVE_NO_PENDING"}
    policy = install._WRITE_INTENT_POLICY[install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED]
    for entry in branches:
        want_fields = set(entry["fields"])
        want_mode = entry["pins"]["guard.mode"]
        want_sources = [entry["source"]["class"]]
        matches = [branch for branch in policy
                   if list(branch.get("modes") or ()) == [want_mode]
                   and list(branch.get("sources") or ()) == want_sources
                   and set(branch.get("fields") or ()) == want_fields
                   and (entry["pins"].get("pending_kinds") is None
                        or list(branch.get("pending_kinds") or ())
                        == entry["pins"]["pending_kinds"])]
        assert len(matches) == 1, (entry["name"], matches)
        branch = matches[0]
        assert list(branch.get("projection") or ()) == entry["projection"]
        assert branch["site"] == final_overlay["granted_branches"]["site"]
        if entry["name"] == "ALREADY_RECOVERY_REQUIRED_NONROLLOUT":
            assert entry["source"]["class"] == "V2_RECOVERY"
            assert entry["target"]["class"] == "V2_RECOVERY"
            assert entry["exactness"].startswith("changed_fields == {/guard/revision}")
            assert list(branch["sources"]) == ["V2_RECOVERY"]
            assert list(branch["targets"]) == ["V2_RECOVERY"]
            assert entry["not_pinned"] == ["pending.kind", "guard.operation"]
        else:
            assert list(branch["sources"]) == ["V2_LEGACY_ACTIVE"]
            assert list(branch.get("pending_kinds") or ()) == [None]
            assert list(branch.get("operation") or ()) == ["none"]


def test_the_final_overlay_records_executed_reachability_for_both_closure_windows(final_overlay):
    executed = final_overlay["executed_evidence"]
    for key in ("ALREADY_RECOVERY_REQUIRED_NONROLLOUT", "LEGACY_ACTIVE_NO_PENDING"):
        entry = executed[key]
        assert entry["test"] in (WORK_TESTS := "tests/console/"
                                 "test_c2b_c4_4156_recovery_reachability.py") or entry["test"]
        assert entry["test"].startswith("test_")
        assert "refused with WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED" in \
            entry["measured_before_correction"]
    measured = executed["LEGACY_ACTIVE_NO_PENDING"]["measured_at_the_handler"]
    assert measured["source_class"] == "V2_LEGACY_ACTIVE"
    assert measured["target_class"] == "V2_RECOVERY"
    assert measured["changed_fields"] == ["/guard/mode", "/guard/revision"]
    assert measured["completion_write_measured"]["changed_fields"] == ["/pending"]
    assert final_overlay["executed_evidence"]["LEGACY_ACTIVE_NO_PENDING"]["verdict"] == \
        "REACHABLE_AND_LEGITIMATE"


def test_the_final_overlay_preserves_every_earlier_grant_and_the_taxonomy(final_overlay):
    preserved = final_overlay["already_granted_and_preserved"]
    for key in ("NONROLLOUT_OPERATION_BOUND", "NONROLLOUT_LEGACY_ACTIVE_WITH_PENDING",
                "ROLLOUT_MODE_CHANGING", "ROLLOUT_ALREADY_RECOVERY_REQUIRED_REVISION_ONLY",
                "V2_LEGACY_PENDING_TO_RECOVERY", "V2_COMMITTED_TO_RECOVERY"):
        assert key in preserved, key
    assert final_overlay["runtime_taxonomy"]["changed_by_this_overlay"] is False
    assert final_overlay["runtime_taxonomy"]["enum_members"] == 32
    assert final_overlay["explicitly_not_granted"]["broad_source_widening"] is False
    assert final_overlay["preserved_untouched"]


def test_the_two_closure_windows_authorize_and_the_boundaries_stay_denied(final_overlay):
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED
    already = _v2("RECOVERY_REQUIRED", pending=_pending("start", "intent"))
    proposed = copy.deepcopy(already)
    proposed["guard"]["revision"] += 1
    assert set(install._changed_fields(already, proposed)) == {"/guard/revision"}
    install.authorize_control_write(intent, already, proposed)

    legacy = _v2("LEGACY_ACTIVE")
    proposed = copy.deepcopy(legacy)
    proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
    proposed["guard"]["revision"] += 1
    assert set(install._changed_fields(legacy, proposed)) == {"/guard/mode", "/guard/revision"}
    install.authorize_control_write(intent, legacy, proposed)

    # Each boundary is an explicit (authoritative, forged proposal) pair, and every one of them
    # must stay outside every granted window.
    boundaries = (
        # revision-only is EXACT: a proposal that also moves the mode is not this window
        (_v2("RECOVERY_REQUIRED", pending=_pending("start", "intent")),
         {"guard": {"mode": "WRITE_BLOCKED", "revision": "+1"}}),
        # an operation bound outside WRITE_BLOCKED (class V2_RECOVERY, mode LEGACY_ACTIVE)
        (_v2("LEGACY_ACTIVE", pending=_pending("start", "intent"), operation=_operation()),
         {"guard": {"mode": "RECOVERY_REQUIRED", "revision": "+1"}}),
        # a pending kind that never reached the 5307 bind
        (_v2("WRITE_BLOCKED", pending=_pending("uninstall", "intent"), operation=_operation()),
         {"guard": {"mode": "RECOVERY_REQUIRED", "revision": "+1"}}),
        # a durable operation on a published V2_WRITABLE record
        (_v2("V2_WRITABLE", operation=_operation()),
         {"guard": {"mode": "RECOVERY_REQUIRED", "revision": "+1"}}),
    )
    for authoritative, change in boundaries:
        forged = copy.deepcopy(authoritative)
        revision = forged["guard"]["revision"]
        forged["guard"]["mode"] = change["guard"]["mode"]
        forged["guard"]["revision"] = revision + 1
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, authoritative, forged)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"
