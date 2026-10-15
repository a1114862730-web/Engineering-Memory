"""P6-B0 C2B/C4: the transition policy is a BRANCH table, and it reproduces the C4 authority.

REWRITTEN for the C4 bounded correction.  The previous version of this file enforced the
Correction-3 C3 matrix: a flat `intent -> sources -> target -> union projection` table over 31
runtime intents, hand-transcribed from `frozen_lockfile.json`.  C4 replaced that authority, so
the expectations here are re-derived from the frozen C4 artifacts:

  * `_WRITE_INTENT_POLICY[intent]` is a LIST OF BRANCHES.  Each branch carries a changed-field
    signature (`fields`), an authoritative-class set (`sources`), a target class (`target`), the
    authoritative discriminator pins (`modes`, `pending_kinds`, `pending_stages`, `operation`)
    and the leaf paths it may write (`projection`).
  * the owner migration adds one net member: 30 production + 1 bootstrap + 2 reserved-denied.
    `V2_ROLLOUT_TASK_SELECT` is RETIRED (its 4149 write is the V2 arm of `V2_TRANSFER_RESUME`);
    `V2_CONTROLLER_STORE_FLATTEN_BIND` and `V2_NONROLLOUT_LAUNCH_COMPLETE` are ADDED.
  * every decision is made on the EXACT BRANCH: field authority belongs to
    (intent, exact branch), and the union of a multi-branch intent's fields is never an
    authority.  The tests below pin that structurally and behaviourally.
  * the three 4108 `WRITE_BLOCKED` evidence rows are NEGATIVE_ONLY (unreachable in the
    product), and the two frozen `V2_TRANSFER_RESUME` V2LP->V2B cells are RETIRED errata.

Source-of-truth chain: task card PHASE B + C4_OPERATOR_ADJUDICATION_OVERLAY + C3_WITNESS_ERRATA
(hashes recorded in the Phase-A lockfile).  Nothing here is derived from the candidate's own
policy helpers: the structural expectations are literals, and the behavioural ones drive
`authorize_control_write` and assert the reason code.
"""
import copy
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import installation as install  # noqa: E402

CLASS_ORDER = ["V1", "V1_UNINSTALLED", "V2_ROLLOUT", "V2_COMMITTED", "V2_LEGACY_PENDING",
               "V2_BLOCKED", "V2_RECOVERY", "V2_LEGACY_ACTIVE", "V2_UNINSTALLED",
               "V2_UNREACHABLE_GUARD", "V3_PRISTINE", "V3_AUTHORITY_BEARING"]

HISTORICAL_MEMBER_COUNT = 67
HISTORICAL_PRODUCTION_COUNT = 64
SETUP_INTENTS = frozenset(("V1_SETUP_WRITE_ESTABLISH", "V2_SETUP_WRITE_PROMOTE_FULL"))
FORWARD_INTENTS = frozenset(("V2_SETUP_FORWARD_PREPARE", "V2_SETUP_FORWARD_ADVANCE"))
NORMAL_INTENTS = frozenset(("V2_NORMAL_UPGRADE_RESERVE", "V2_NORMAL_UPGRADE_BIND"))
# Existing fixed-target compatibility intent was appended before MCA01. Keep the
# historical 73-member prefix; MCA02 adds no runtime intent.
COMPAT_INTENTS = frozenset(("V2_NORMAL_COMPAT_BIND",))
RUNTIME_MEMBER_COUNT = HISTORICAL_MEMBER_COUNT + 2 + 2 + 2 + 1
PRODUCTION_COUNT = HISTORICAL_PRODUCTION_COUNT + 2 + 2 + 2 + 1
BOOTSTRAP_COUNT = 1
RESERVED_COUNT = 2
#: Intents that produce no matrix cell by construction.
NO_CELL_INTENTS = ("CONTROL_RECORD_INITIAL_ESTABLISH", "V2_ROLLBACK_PREPARE",
                   "V2_ROLLBACK_EXECUTE")
RETIRED_INTENT = "V2_ROLLOUT_TASK_SELECT"
ADDED_INTENTS = ("V2_CONTROLLER_STORE_FLATTEN_BIND", "V2_NONROLLOUT_LAUNCH_COMPLETE")
#: The three 4108 WRITE_BLOCKED evidence rows are unreachable in the product: 4055 publishes
#: guard.mode and 4058 requires it to equal application_write_mode(...), which is V2_WRITABLE
#: or LEGACY_ACTIVE.  They are DENY-only and must never select a policy branch.
UNREACHABLE_4108_MODES = ("WRITE_BLOCKED",)
#: Retired by the C3 witness errata: both cells are anchored at branch TESTS, not saves, and
#: the real non-rollout completion path never produces V2_LEGACY_PENDING -> V2_BLOCKED.
RETIRED_CELLS = (("V2_TRANSFER_RESUME", "V2_LEGACY_PENDING", "V2_BLOCKED"),)

#: The member names the taxonomy must contain, as literals (not read from the policy).
RUNTIME_MEMBER_NAMES = frozenset((
    "CONTROL_RECORD_INITIAL_ESTABLISH", "V1_TO_V2_GUARD_ESTABLISH",
    "V2_MIGRATION_INTENT_OPEN", "V2_MIGRATION_INTENT_COMMIT_TO_V3",
    "W2_ACCEPTED_CONTROL_ESTABLISH", "W2_ACCEPTED_CONTROL_REFRESH",
    "V2_ROLLOUT_PREPARE", "V2_ROLLOUT_WRITER_SUPPRESSION",
    "V2_WRITER_CHECKPOINT", "V2_ROLLOUT_COLD_RECOVERED", "V2_ROLLOUT_TASK_MIGRATED",
    "V2_ROLLOUT_ACTIVATE", "V2_ROLLOUT_FIRST_WRITE_ADMISSION", "V2_FIRST_WRITE_ATTEMPT_BIND",
    "V2_ROLLOUT_CONTAIN", "V2_CONTROL_RECOVERY", "V2_ROLLOUT_LAUNCH_READY",
    "V2_LEGACY_MODE_PUBLISH", "V2_CONTROL_RECOVERY_REQUIRED",
    "V2_CONTROLLER_STORE_FLATTEN_BIND", "V2_NONROLLOUT_LAUNCH_COMPLETE",
    "V2_WRITER_SUPPRESSION_PUBLISH", "V2_TASK_FLATTEN_BIND", "V2_TASK_FLATTEN_RELEASE",
    "V2_TASK_FLATTEN_RECOVERY", "V2_GUARD_MODE_UPDATE", "V2_TRANSFER_REQUEST",
    "V2_TRANSFER_SELECT", "V2_TRANSFER_RESUME", "V2_TRANSFER_ABORT", "V2_TRANSFER_UNINSTALL",
    "V2_TRANSFER_STOP", "V2_APPLICATION_SELECT",
    "V1_SELECTED_ARTIFACT_RECOVERY_OPEN", "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE",
    "V1_SELECTED_ARTIFACT_RECOVERY_CLEAR", "V2_ROLLOUT_SUCCESS_FINALIZE", "V2_ROLLBACK_PREPARE", "V2_ROLLBACK_EXECUTE",
    "V2_NO_EFFECT_HANDOFF_FENCE", "V2_NO_EFFECT_HANDOFF_PREPARE",
    "V2_FENCED_HANDOFF_SUCCESSOR",
    "V2_RESTART_POLICY_ENROL", "V2_RESTART_POLICY_REVOKE", "V2_RESTART_BEGIN",
    "V2_RESTART_ADVANCE", "V2_RESTART_ACCEPT", "V2_RESTART_FAIL", "V2_RESTART_STABLE_RESET",
))

UPGRADE_OVERLAY = json.loads((ROOT / "tests/fixtures/c4/committed-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
assert RUNTIME_MEMBER_NAMES == frozenset(UPGRADE_OVERLAY["base_members_in_order"])
RUNTIME_MEMBER_NAMES |= frozenset(UPGRADE_OVERLAY["added_members"])
SUCCESSOR_OVERLAY = json.loads((ROOT / "tests/fixtures/c4/tasks-ready-successor-forward-taxonomy-v1.json").read_bytes())
assert RUNTIME_MEMBER_NAMES == frozenset(SUCCESSOR_OVERLAY["base_members_in_order"])
RUNTIME_MEMBER_NAMES |= frozenset(SUCCESSOR_OVERLAY["added_members"])
CORRECTION_OVERLAY = json.loads((ROOT / "tests/fixtures/c4/unbound-first-request-forward-taxonomy-v1.json").read_bytes())
assert RUNTIME_MEMBER_NAMES == frozenset(CORRECTION_OVERLAY["base_members_in_order"])
RUNTIME_MEMBER_NAMES |= frozenset(CORRECTION_OVERLAY["added_members"])

#: (intent, source class, target class) triples the C4 branch table must authorize.  Every one
#: comes from a frozen C4 row that `policy_authority_current_enum` marks FROZEN_C3_ALLOW, or
#: from the errata overlay for the two retired cells' replacements.
REQUIRED_TRIPLES = (
    ("V2_CONTROLLER_STORE_FLATTEN_BIND", "V2_LEGACY_PENDING", "V2_RECOVERY"),
    ("V2_CONTROLLER_STORE_FLATTEN_BIND", "V2_ROLLOUT", "V2_ROLLOUT"),
    ("V2_LEGACY_MODE_PUBLISH", "V2_LEGACY_PENDING", "V2_COMMITTED"),
    ("V2_LEGACY_MODE_PUBLISH", "V2_ROLLOUT", "V2_ROLLOUT"),
    ("V2_LEGACY_MODE_PUBLISH", "V2_RECOVERY", "V2_LEGACY_ACTIVE"),
    ("V2_CONTROL_RECOVERY", "V2_ROLLOUT", "V2_ROLLOUT"),
    ("V2_CONTROL_RECOVERY", "V2_RECOVERY", "V2_LEGACY_PENDING"),
    ("V2_CONTROL_RECOVERY_REQUIRED", "V2_ROLLOUT", "V2_ROLLOUT"),
    ("V2_CONTROL_RECOVERY_REQUIRED", "V2_COMMITTED", "V2_RECOVERY"),
    ("V2_CONTROL_RECOVERY_REQUIRED", "V2_LEGACY_PENDING", "V2_RECOVERY"),
    ("V2_ROLLOUT_LAUNCH_READY", "V2_ROLLOUT", "V2_ROLLOUT"),
    ("V2_NONROLLOUT_LAUNCH_COMPLETE", "V2_COMMITTED", "V2_COMMITTED"),
    ("V2_NONROLLOUT_LAUNCH_COMPLETE", "V2_LEGACY_ACTIVE", "V2_LEGACY_ACTIVE"),
    ("V2_TRANSFER_RESUME", "V1", "V1"),
    ("V2_TRANSFER_RESUME", "V2_LEGACY_PENDING", "V2_LEGACY_PENDING"),
)


# --------------------------------------------------------------------------- fixtures
#: Policy fixtures need ABSOLUTE roots without .. (the storage-route gate refuses anything
#: else) and a guard production that equals production_binding(selection).
_FIXTURE_ROOT = pathlib.Path(r"D:\\EMH-P6-B0-C2B-C4-PHASE-B-1\\policy-fixture-root")
_ARCHIVE = "a" * 64


def _selection(tag="d", release_order=1):
    install_root = str(_FIXTURE_ROOT / "artifacts" / _ARCHIVE)
    data_root = str(_FIXTURE_ROOT / "data")
    run_root = str(_FIXTURE_ROOT / "data" / "console" / "run")
    return {"selection_id": tag * 32,
            "artifact": {"archive_sha256": _ARCHIVE, "manifest_sha256": "c" * 64},
            "layout": "legacy",
            "roots": {"install_root": install_root, "resource_root": install_root,
                      "data_root": data_root, "runtime_root": run_root,
                      "config_root": run_root},
            "task_name": "ISOLATED-C2B", "task_identity": "d" * 64, "port": 19191,
            "delegation_mode": "MANUAL", "projection_restore": False,
            "release_order": release_order,
            "locator_path": str(_FIXTURE_ROOT / "locator.json")}


def _operation(identifier="3" * 32):
    """A guard operation that satisfies `validate_guard`, so a refusal cannot be a schema one."""
    return {"id": identifier, "before": {}, "expected_after_sha256": "e" * 64,
            "expected_physical_class": "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"}


def _guard(mode, operation=None, revision=1, current=None):
    return {"controller": _selection("e"),
            "production": install.production_binding(current or _selection()),
            "mode": mode, "revision": revision, "operation": operation}


def _v1(current=True, pending=None, floor=1):
    return {"version": install.VERSION, "owner_sid": "sid",
            "current": _selection() if current else None, "pending": pending,
            "release_floor": floor}


def _rollout_operation(pending):
    """An operation whose id equals the ROLLOUT pending's id.

    validate_guard requires exactly that for a rollout record, so a rollout fixture with a
    bound operation must bind the same id or the refusal would be a schema one.
    """
    return _operation(identifier=pending["id"])


def _v2(mode, pending=None, operation=None, current=True, revision=1, floor=1):
    selection = _selection() if current else None
    return {"version": install.VERSION_V2, "owner_sid": "sid",
            "current": selection,
            "pending": copy.deepcopy(pending), "release_floor": floor,
            "guard": _guard(mode, operation, revision, current=selection)}


def _v3(accepted_baseline=None):
    """A V3 control record.

    Exported because the sibling attack suites import it: V3 is not a C2B write target at all,
    which is exactly what those suites exercise.
    """
    return {"version": install.VERSION_V3, "owner_sid": "sid", "current": _selection(),
            "pending": None, "release_floor": 1,
            "current_generation": {"installed_generation_id": None,
                                    "active_generation_id": None},
            "accepted_baseline": accepted_baseline, "rollback_target": None,
            "guard": _guard("WRITE_BLOCKED")}


def _pending(kind="stop", stage="intent", release_order=1):
    return {"id": "2" * 32, "kind": kind, "stage": stage, "before": _selection(),
            "target": _selection("f", release_order=release_order), "retirement": {}}


def _rollout(stage="activation_pending"):
    return {"id": "1" * 32, "kind": "rollout", "stage": stage, "before": _selection(),
            "target": _selection("f"), "retirement": {}}


#: The fixtures below are POLICY fixtures: they carry the state-class shape the branch table
#: decides on, and deliberately do NOT try to be installable selections (no artifact is built).
#: `validate_selection` is therefore bypassed -- and ONLY that validator, so every guard/record
#: validation the policy performs still runs.  A refusal in this module is therefore a POLICY
#: refusal, never a schema accident: that is the C4 layer-attribution rule.
@pytest.fixture(autouse=True)
def _bypass_selection_validator(monkeypatch):
    """Bypass exactly one validator, for the duration of ONE test.

    This must be a fixture and never a module-level assignment: rebinding a product global at
    import time changes the behaviour of every test collected after this module in the same
    process, which is how an unrelated corruption suite began failing in full runs only.
    """
    monkeypatch.setattr(install, "validate_selection", lambda selection: None)


CLASS_RECORDS = {
    "V1": _v1(),
    "V1_UNINSTALLED": _v1(current=False),
    "V2_ROLLOUT": _v2("WRITE_BLOCKED", pending=_rollout()),
    "V2_COMMITTED": _v2("V2_WRITABLE"),
    "V2_LEGACY_PENDING": _v2("WRITE_BLOCKED", pending=_pending()),
    "V2_BLOCKED": _v2("WRITE_BLOCKED"),
    "V2_RECOVERY": _v2("WRITE_BLOCKED", operation=_operation()),
    "V2_LEGACY_ACTIVE": _v2("LEGACY_ACTIVE"),
    "V2_UNINSTALLED": _v2("V2_WRITABLE", current=False),
    "V2_UNREACHABLE_GUARD": {"version": install.VERSION_V2, "owner_sid": "sid",
                             "current": _selection(), "pending": None, "release_floor": 1,
                             "guard": {"mode": "V3_WRITABLE"}},
    # The V3 classes are part of the class order this suite sweeps, and the sibling suites
    # import this mapping, so both V3 shapes are present even though no C2B intent serves them.
    "V3_PRISTINE": _v3(),
    "V3_AUTHORITY_BEARING": _v3(accepted_baseline={"generation_id": "a" * 64}),
}
for _cls, _rec in CLASS_RECORDS.items():
    assert install.classify_control_record(_rec) == _cls, (
        "CLASS_RECORDS drifted", _cls, install.classify_control_record(_rec))


def _branches(intent_name):
    return install._WRITE_INTENT_POLICY[getattr(install.WriteIntent, intent_name)]


def _declared_triples(intent_name):
    """Every (source, target) pair the branch table authorizes, by the C4 rules."""
    out = set()
    for branch in _branches(intent_name):
        for source in install._source_classes(tuple(branch["sources"])):
            if branch.get("target_from_source"):
                out.add((source, source))
                continue
            # a C4 branch spells its outcome set 	arget/	argets as a LIST; a carried-over
            # branch spells a single outcome, possibly as a tuple or None.
            raw = branch.get("target")
            if raw is None:
                raw = branch.get("targets")
            if raw is None:
                out.add((source, None))
                continue
            names = raw if isinstance(raw, (list, tuple)) else (raw,)
            for name in names:
                out.add((source, name))
    return out


# --------------------------------------------------------------------------- taxonomy
def test_runtime_taxonomy_is_the_c4_split():
    """The historical C4/W2 members and three recovery members stay closed."""
    classes = install.WRITE_INTENT_CLASSES
    assert len(install.RUNTIME_WRITE_INTENTS) == RUNTIME_MEMBER_COUNT
    assert len(set(install.RUNTIME_WRITE_INTENTS)) == RUNTIME_MEMBER_COUNT
    assert len(classes["RUNTIME_PRODUCTION_INTENT"]) == PRODUCTION_COUNT
    assert len(classes["RUNTIME_BOOTSTRAP_INTENT"]) == BOOTSTRAP_COUNT
    assert len(classes["RUNTIME_RESERVED_DENIED_INTENT"]) == RESERVED_COUNT
    assert len(RUNTIME_MEMBER_NAMES) == HISTORICAL_MEMBER_COUNT
    names = {member.name for member in install.RUNTIME_WRITE_INTENTS}
    assert names - RUNTIME_MEMBER_NAMES == SETUP_INTENTS | FORWARD_INTENTS | NORMAL_INTENTS | COMPAT_INTENTS
    assert names - SETUP_INTENTS - FORWARD_INTENTS - NORMAL_INTENTS - COMPAT_INTENTS == RUNTIME_MEMBER_NAMES
    assert tuple(x.name for x in install.RUNTIME_WRITE_INTENTS[:-1]) == install._HISTORICAL_WRITE_INTENT_DECLARATION
    assert install.RUNTIME_WRITE_INTENTS[-1].name == "V2_NORMAL_COMPAT_BIND"
    assert not hasattr(install.WriteIntent, RETIRED_INTENT), (
        "C4 retires V2_ROLLOUT_TASK_SELECT; its 4149 write is V2_TRANSFER_RESUME")
    assert install.RUNTIME_TAXONOMY_TARGET == {"production": PRODUCTION_COUNT,
                                               "bootstrap": BOOTSTRAP_COUNT,
                                               "reserved_denied": RESERVED_COUNT,
                                               "enum_members": RUNTIME_MEMBER_COUNT,
                                               "anti_intent_runtime_members": 0}


def test_policy_has_exactly_one_branch_list_per_member():
    assert set(install._WRITE_INTENT_POLICY) == set(install.RUNTIME_WRITE_INTENTS)
    for member in install.RUNTIME_WRITE_INTENTS:
        branches = install._WRITE_INTENT_POLICY[member]
        assert isinstance(branches, list) and branches, member.name
        for branch in branches:
            assert set(branch) >= {"sources", "target", "projection"}, branch
            assert branch["projection"] is not None, (
                "%s: a branch with an empty projection could never authorize anything"
                % member.name)


def test_the_closed_intent_type_rejects_raw_strings():
    """P0 must refuse a bare string even when its text matches a member."""
    record = _v1()
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write("V2_TRANSFER_RESUME", record, copy.deepcopy(record))
    assert failure.value.code == "WRITE_INTENT_UNKNOWN"
    assert "V2_TRANSFER_RESUME" not in install.RUNTIME_WRITE_INTENTS
    assert install.WriteIntent.V2_TRANSFER_RESUME != "V2_TRANSFER_RESUME"
    assert install.WriteIntent.V2_TRANSFER_RESUME.name == "V2_TRANSFER_RESUME"


def test_unknown_intent_is_refused():
    record = _v1()
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write("NOT_AN_INTENT", record, copy.deepcopy(record))
    assert failure.value.code == "WRITE_INTENT_UNKNOWN"


def test_the_generator_only_anti_intent_is_not_a_runtime_intent():
    for token in install.GENERATOR_ONLY_ANTI_INTENTS:
        assert token not in install.RUNTIME_WRITE_INTENTS
        assert not hasattr(install.WriteIntent, token)
    assert len(install.GENERATOR_ONLY_ANTI_INTENTS) == 1


def test_reserved_denied_intents_are_always_refused():
    for name in ("V2_ROLLBACK_PREPARE", "V2_ROLLBACK_EXECUTE"):
        intent = getattr(install.WriteIntent, name)
        for source_class, record in CLASS_RECORDS.items():
            with pytest.raises(install.InstallationError) as failure:
                install.authorize_control_write(intent, record, copy.deepcopy(record))
            assert failure.value.code == "WRITE_INTENT_RESERVED_DENIED", (name, source_class)


def test_no_production_persistence_site_passes_a_non_runtime_intent():
    """Structural detector over the product source, so a later call site is caught too."""
    import ast
    source = pathlib.Path(install.__file__).read_text(encoding="utf-8")
    non_runtime = tuple(install.GENERATOR_ONLY_ANTI_INTENTS) + (RETIRED_INTENT,)
    offenders = []
    call_sites = 0
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name not in ("save", "save_binding"):
            continue
        call_sites += 1
        for keyword in node.keywords:
            if keyword.arg != "intent":
                continue
            text = ast.unparse(keyword.value)
            for token in non_runtime:
                if token in text:
                    offenders.append((node.lineno, token))
    assert offenders == [], ("a persistence site passes a retired or anti intent: %s"
                             % (offenders,))
    # every save/save_binding call must pass an intent (mandatory keyword)
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name not in ("save", "save_binding"):
            continue
        assert any(keyword.arg == "intent" for keyword in node.keywords), (
            "line %d: persistence call without an intent" % node.lineno)


# --------------------------------------------------------------------------- branch authority
def test_the_declared_branch_authority_covers_the_frozen_requirement():
    """Each required (intent, source, target) triple must be authorized by some branch."""
    missing = []
    for intent_name, source, target in REQUIRED_TRIPLES:
        declared = _declared_triples(intent_name)
        if (source, target) not in declared:
            missing.append((intent_name, source, target))
    assert missing == [], "the branch table dropped frozen authority: %s" % (missing,)


def test_intent_level_union_is_not_an_authority():
    """The operator's central rule, pinned structurally AND behaviourally.

    Field authority belongs to `(intent, exact branch)`.  Two branches of one intent may carry
    the SAME field signature, provided no single pre-state can satisfy both: the exception
    handler's rollout, legacy-pending and committed windows all publish `guard.mode` plus
    `guard.revision` and are separated by their source class and mode/operation pins.  What is
    forbidden is an intent-level UNION, where a write that no single branch accepts is
    authorized because some branch accepts part of it.
    """
    separated = ("modes", "pending_kinds", "pending_stages", "operation")
    ambiguous = []
    for member in install.RUNTIME_WRITE_INTENTS:
        branches = install._WRITE_INTENT_POLICY[member]
        for index, first in enumerate(branches):
            for second in branches[index + 1:]:
                if set(first.get("fields") or ()) != set(second.get("fields") or ()):
                    continue     # one changed-set signature can never be two signatures
                if not set(install._source_classes(first["sources"])) & \
                        set(install._source_classes(second["sources"])):
                    continue     # the acceptance classes are already disjoint
                for key in separated:
                    left, right = first.get(key), second.get(key)
                    if left is None or right is None:
                        continue
                    if not set(left) & set(right):
                        break    # a real pre-state pin separates the two branches
                else:
                    ambiguous.append((member.name, first.get("site"), second.get("site")))
    assert ambiguous == [], (
        "two branches share one field signature and no pin separates them: %s" % (ambiguous,))

    # Behavioural half.  Every write this intent still DENIES lies inside the union of its
    # branch signatures, so an intent-level union authority would have allowed them: the refusal
    # can only come from exact branch selection.  The shapes below stay denied after the 4156
    # errata overlay -- the already-RECOVERY_REQUIRED realization (reported as a separate delta,
    # not granted), an operation-bound record whose pending kind never reached the 5307 bind,
    # and a V2_WRITABLE record that still holds a durable operation.
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED
    union = set()
    for branch in install._WRITE_INTENT_POLICY[intent]:
        union |= set(branch.get("fields") or ())
    assert union == {"/guard/mode", "/guard/revision"}, union
    for authoritative in (_v2("WRITE_BLOCKED", pending=_pending("stop", "intent"),
                              operation=_operation()),
                          _v2("LEGACY_ACTIVE", pending=_pending("start", "intent"),
                              operation=_operation()),
                          _v2("V2_WRITABLE", operation=_operation())):
        proposed = copy.deepcopy(authoritative)
        proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
        proposed["guard"]["revision"] += 1
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, authoritative, proposed)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_the_exception_handler_authorizes_exactly_the_frozen_windows():
    """The `run_controller` exception handler publishes RECOVERY_REQUIRED, and moves nothing
    else: `pending` and `guard.operation` are read back and written unchanged.

    Authority at baseline 4156 (writer `run_controller`), after the errata overlay
    C4_4156_RECOVERY_AUTHORITY_ERRATA_OVERLAY.json: ALLOW for a rollout pending in every mode and
    both operation bindings, ALLOW for a non-rollout pending in the WRITE_BLOCKED-with-no-
    operation window, in the published V2_WRITABLE window, in the operation-BOUND window
    (V2_RECOVERY -> V2_RECOVERY) and in the LEGACY_ACTIVE window (V2_LEGACY_ACTIVE ->
    V2_RECOVERY); DENY with `WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED` for the
    already-RECOVERY_REQUIRED realization (reported as a separate delta, not granted), for an
    operation-bound record whose pending kind never reached the bind, and for a V2_WRITABLE
    record that still holds a durable operation.  The pending KIND is not a discriminator between
    the WRITE_BLOCKED windows: a stop or uninstall pending is the same V2_LEGACY_PENDING window a
    start or transfer pending is, which is why a branch keyed on a six-member pending vocabulary
    refuses a legitimate handler save.  The two operation/legacy grants are pinned to
    start/transfer because that is the complete set the bind can serve.
    """
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED

    def published(authoritative):
        proposed = copy.deepcopy(authoritative)
        proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
        proposed["guard"]["revision"] += 1
        return proposed

    allowed = (_v2("WRITE_BLOCKED", pending=_rollout()),
               _v2("V2_WRITABLE", pending=_rollout()),
               _v2("V2_WRITABLE", pending=_pending("start", "intent")),
               _v2("V2_WRITABLE", pending=_pending("stop", "intent")),
               _v2("WRITE_BLOCKED", pending=_pending("stop", "intent")),
               _v2("WRITE_BLOCKED", pending=_pending("uninstall", "intent")),
               _v2("WRITE_BLOCKED", pending=_pending("transfer", "selected")))
    for authoritative in allowed:
        install.authorize_control_write(intent, authoritative, published(authoritative))

    # A rollout pending outranks the mode and the operation in the class function, so this is
    # the one window a durable operation does NOT close.
    bound = _v2("WRITE_BLOCKED", pending=_rollout())
    bound["guard"]["operation"] = _rollout_operation(bound["pending"])
    install.authorize_control_write(intent, bound, published(bound))

    # the two windows the errata overlay grants, measured from the product in
    # test_c2b_c4_4156_recovery_reachability.py
    granted = (_v2("WRITE_BLOCKED", pending=_pending("transfer", "intent"),
                   operation=_operation()),
               _v2("LEGACY_ACTIVE", pending=_pending("start", "intent")),
               _v2("LEGACY_ACTIVE", pending=_pending("transfer", "intent")),
               _v2("LEGACY_ACTIVE"),
               _v2("RECOVERY_REQUIRED", pending=_pending("start", "intent")),
               _v2("RECOVERY_REQUIRED", pending=_pending("stop", "intent")))
    for authoritative in granted:
        install.authorize_control_write(intent, authoritative, published(authoritative))

    # NOTE: a pre-mode RECOVERY_REQUIRED record is NOT in this list -- the closure overlay grants
    # the revision-only realization of exactly that pre-state, and `published()` only ever
    # publishes RECOVERY_REQUIRED, so it can express no other shape on that window.
    for authoritative in (_v2("WRITE_BLOCKED", pending=_pending("stop", "intent"),
                              operation=_operation()),
                          _v2("LEGACY_ACTIVE", pending=_pending("start", "intent"),
                              operation=_operation()),
                          _v2("V2_WRITABLE", operation=_operation())):
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(intent, authoritative, published(authoritative))
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_a_handler_write_over_a_record_already_in_recovery_moves_only_the_revision():
    """The handler assigns the mode the record already holds, so the realized change is the
    revision alone -- for the rollout form and, since the FINAL closure overlay, for the
    non-rollout form too.

    Both are the same idempotent recovery realization and both are reachable: the controller can
    be re-invoked while the durable mode is already RECOVERY_REQUIRED (`run_selected` has no mode
    gate) and the loop-head refusal is raised from INSIDE the try the handler guards.
    """
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED
    for authoritative in (_v2("RECOVERY_REQUIRED", pending=_rollout()),
                          _v2("RECOVERY_REQUIRED", pending=_pending("start", "intent")),
                          _v2("RECOVERY_REQUIRED", pending=_pending("stop", "intent")),
                          _v2("RECOVERY_REQUIRED")):
        proposed = copy.deepcopy(authoritative)
        proposed["guard"]["revision"] += 1
        install.authorize_control_write(intent, authoritative, proposed)

    # EXACTNESS: the window is revision-ONLY.  A proposal that also moves the mode is not this
    # window, and equality (not a subset test) is what keeps a field union out.
    authoritative = _v2("RECOVERY_REQUIRED", pending=_pending("start", "intent"))
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, proposed)
    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_branch_selection_is_exact_and_ambiguity_is_refused(monkeypatch):
    """A write matching no branch is refused; two matching branches are a policy defect."""
    authoritative = _v2("WRITE_BLOCKED", pending=_pending("transfer", "intent"))
    proposed = copy.deepcopy(authoritative)
    proposed["current"] = copy.deepcopy(proposed["pending"]["target"])
    proposed["pending"]["stage"] = "selected"
    proposed["guard"]["revision"] += 1
    intent = install.WriteIntent.V2_TRANSFER_RESUME
    # the honest write is authorized
    install.authorize_control_write(intent, authoritative, proposed)

    # two identical branches -> ambiguity is a defect, not a permission
    original = install._WRITE_INTENT_POLICY[intent]
    monkeypatch.setitem(install._WRITE_INTENT_POLICY, intent,
                        [dict(original[2]), dict(original[2])])
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, proposed)
    assert failure.value.code == "WRITE_INTENT_BRANCH_AMBIGUOUS"

    # a write that matches NO branch -> unsatisfied precondition.  (An EMPTY branch list is
    # the reserved-denied shape and is refused earlier, with its own code, so the no-match case
    # is expressed with a branch that is well-formed but cannot match this write.)
    non_matching = dict(original[2])
    non_matching["sources"] = ["V3_PRISTINE"]
    monkeypatch.setitem(install._WRITE_INTENT_POLICY, intent, [non_matching])
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, proposed)
    assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_deny_by_default_over_every_class_and_intent():
    """An intent may not accept a source class outside every branch's declared set."""
    problems = []
    for member in install.RUNTIME_WRITE_INTENTS:
        if member.name in NO_CELL_INTENTS:
            continue
        declared = _declared_triples(member.name)
        allowed_sources = {source for source, _ in declared}
        if not allowed_sources:
            continue
        for source_class, record in CLASS_RECORDS.items():
            if source_class in allowed_sources:
                continue
            if source_class.startswith("V3"):
                continue          # V3 is refused by its own version rule, tested elsewhere
            authoritative = copy.deepcopy(record)
            proposed = copy.deepcopy(record)
            # make the proposal differ so the refusal cannot be "nothing changed"
            if isinstance(proposed.get("guard"), dict):
                proposed["guard"]["revision"] = proposed["guard"].get("revision", 1) + 1
            try:
                install.authorize_control_write(member, authoritative, proposed)
            except install.InstallationError:
                continue
            problems.append((member.name, source_class))
    assert problems == [], "an intent accepted a source outside its branches: %s" % (problems,)


# --------------------------------------------------------------------------- errata / negatives
def test_the_three_unreachable_4108_rows_are_deny_only():
    """The card's negative-only rows: no branch of the non-rollout intent may accept
    guard.mode == WRITE_BLOCKED, so those three evidence rows stay DENY."""
    for branch in _branches("V2_NONROLLOUT_LAUNCH_COMPLETE"):
        assert not set(branch["modes"] or ()) & set(UNREACHABLE_4108_MODES), branch
    # and behaviourally: clearing pending from a WRITE_BLOCKED record is refused
    for kind, stage in (("start", "intent"), ("transfer", "selected")):
        authoritative = _v2("WRITE_BLOCKED", pending=_pending(kind, stage))
        proposed = copy.deepcopy(authoritative)
        proposed["pending"] = None
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(
                install.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE, authoritative, proposed)
        assert failure.value.code == "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED", \
            (kind, stage, failure.value.code)


def test_the_retired_transfer_resume_cells_are_not_authorized():
    """The C3 errata retires V2_TRANSFER_RESUME V2LP -> V2B; no branch may re-admit it."""
    for intent_name, source, target in RETIRED_CELLS:
        assert (source, target) not in _declared_triples(intent_name), (intent_name, source)
    authoritative = _v2("WRITE_BLOCKED", pending=_pending("transfer", "selected"))
    proposed = copy.deepcopy(authoritative)
    proposed["pending"] = None
    proposed["guard"]["mode"] = "WRITE_BLOCKED"
    proposed["guard"]["revision"] += 1
    assert install.classify_control_record(proposed) == "V2_BLOCKED"
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.V2_TRANSFER_RESUME, authoritative, proposed)


def test_rollout_readiness_is_rollout_only_and_the_nonrollout_intent_refuses_rollout():
    """C4 splits 4108 into two intents; neither may accept the other's pending kind."""
    for branch in _branches("V2_ROLLOUT_LAUNCH_READY"):
        assert "rollout" in (branch["pending_kinds"] or ()), branch
    for branch in _branches("V2_NONROLLOUT_LAUNCH_COMPLETE"):
        assert "rollout" not in (branch["pending_kinds"] or ()), branch

    # rollout readiness advances the stage and RETAINS pending
    authoritative = _v2("LEGACY_ACTIVE", pending=_rollout("activation_pending"))
    proposed = copy.deepcopy(authoritative)
    proposed["pending"]["stage"] = "legacy_ready"
    proposed["guard"]["revision"] += 1
    install.authorize_control_write(
        install.WriteIntent.V2_ROLLOUT_LAUNCH_READY, authoritative, proposed)
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE, authoritative, proposed)

    # the non-rollout completion CLEARS pending and must not serve a rollout
    authoritative = _v2("V2_WRITABLE", pending=_pending("start", "intent"))
    proposed = copy.deepcopy(authoritative)
    proposed["pending"] = None
    install.authorize_control_write(
        install.WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE, authoritative, proposed)
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.V2_ROLLOUT_LAUNCH_READY, authoritative, proposed)


def test_the_4149_transfer_resume_selection_keeps_pending():
    """The V2 arm of resume selects a target and must NOT clear pending."""
    authoritative = _v2("WRITE_BLOCKED", pending=_pending("transfer", "intent"))
    proposed = copy.deepcopy(authoritative)
    proposed["current"] = copy.deepcopy(proposed["pending"]["target"])
    proposed["pending"]["stage"] = "selected"
    proposed["guard"]["revision"] += 1
    install.authorize_control_write(
        install.WriteIntent.V2_TRANSFER_RESUME, authoritative, proposed)

    # clearing pending on the same intent is a different branch and must not be authorized here
    clearing = copy.deepcopy(authoritative)
    clearing["pending"] = None
    clearing["guard"]["revision"] += 1
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.V2_TRANSFER_RESUME, authoritative, clearing)


def test_recovery_branches_have_distinct_authority():
    """V2_CONTROL_RECOVERY must not become one broad intent.

    3012 (unknown effect) may only publish the mode and bump the revision; the 3023
    completion clears the operation for a non-rollout pending and advances a rollout stage.
    """
    # 3012 on a rollout: publish RECOVERY_REQUIRED, keep operation and pending
    pending = _rollout("rollback_pre_write")
    authoritative = _v2("WRITE_BLOCKED", pending=pending,
                        operation=_rollout_operation(pending))
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
    proposed["guard"]["revision"] += 1
    install.authorize_control_write(
        install.WriteIntent.V2_CONTROL_RECOVERY, authoritative, proposed)

    # 3012 must NOT be able to clear the operation
    escalated = copy.deepcopy(authoritative)
    escalated["guard"]["operation"] = None
    escalated["guard"]["mode"] = "RECOVERY_REQUIRED"
    escalated["guard"]["revision"] += 1
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(
            install.WriteIntent.V2_CONTROL_RECOVERY, authoritative, escalated)


# --------------------------------------------------------------------------- release floor
def test_the_release_floor_binds_to_the_authoritative_target_only():
    """The exact contract: target > before, proposed floor == target release_order,
    proposed current == the AUTHORITATIVE pending target, pending cleared, V1 class."""
    # The AUTHORITATIVE pre-state is the state the previous sanctioned write left behind: the
    # selection step (3691) already moved current to the pending target and set the stage to
    # selected, so the completion changes exactly pending and the floor.
    authoritative = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    authoritative["current"] = copy.deepcopy(authoritative["pending"]["target"])
    good = copy.deepcopy(authoritative)
    good["release_floor"] = 3
    good["pending"] = None
    install.authorize_control_write(install.WriteIntent.V2_TRANSFER_RESUME,
                                    authoritative, good)

    def refused(label, mutate, reason):
        proposed = copy.deepcopy(good)
        mutate(proposed)
        with pytest.raises(install.InstallationError) as failure:
            install.authorize_control_write(install.WriteIntent.V2_TRANSFER_RESUME,
                                            authoritative, proposed)
        assert failure.value.code in ("WRITE_INTENT_RELEASE_FLOOR_CONTRACT",
                                      "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"), \
            "%s: %s" % (label, failure.value.code)
        return reason

    refused("bool floor", lambda p: p.__setitem__("release_floor", True),
            "a bool is an int subclass and must be refused")
    refused("str floor", lambda p: p.__setitem__("release_floor", "3"), "str refused")
    refused("None floor", lambda p: p.__setitem__("release_floor", None), "None refused")
    refused("float floor", lambda p: p.__setitem__("release_floor", 3.0), "float refused")
    refused("equal to before", lambda p: p.__setitem__("release_floor", 1),
            "the target must ADVANCE the floor")
    refused("above target", lambda p: p.__setitem__("release_floor", 4),
            "the floor must land exactly on the authoritative target")
    refused("current is not the authoritative target",
            lambda p: p.__setitem__("current", _selection("z")),
            "binding to proposed.current instead of the authoritative pending target")
    refused("pending retained", lambda p: p.__setitem__("pending", _pending("transfer",
                                                                          "selected")),
            "completion clears pending")


def test_the_floor_binding_cannot_be_satisfied_by_proposed_current_alone():
    """A caller who rewrites `current` to match the floor must still be refused.

    This is the substitution the operator called out: the floor's authority is the
    AUTHORITATIVE pending target, so a proposal that invents a current with the right
    release_order cannot authorize itself.
    """
    authoritative = _v1(pending=_pending("transfer", "selected", release_order=3), floor=1)
    authoritative["current"] = copy.deepcopy(authoritative["pending"]["target"])
    forged = copy.deepcopy(authoritative)
    forged["current"] = _selection("z", release_order=3)
    forged["release_floor"] = 3
    forged["pending"] = None
    with pytest.raises(install.InstallationError):
        install.authorize_control_write(install.WriteIntent.V2_TRANSFER_RESUME,
                                        authoritative, forged)


# --------------------------------------------------------------------------- array identity
def test_validation_is_two_sided_and_precedes_branch_selection():
    """Both records are validated with the same pure validators, before branch selection.

    A caller-held snapshot is never authority: the authoritative record is the one the write
    path read inside its own lock, and a corrupt one is refused rather than reasoned about.
    The layer attribution is the point -- an invalid proposal is refused as an INVALID PROPOSAL
    and an invalid authoritative record as an INVALID AUTHORITATIVE RECORD, never as a policy
    denial, because branch selection has not run yet when either refusal is raised.
    """
    intent = install.WriteIntent.V2_CONTROL_RECOVERY_REQUIRED
    authoritative = _v2("WRITE_BLOCKED", pending=_pending("stop", "intent"))
    proposed = copy.deepcopy(authoritative)
    proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
    proposed["guard"]["revision"] += 1

    # CONTROL: the clean write is authorized, so each refusal below belongs to its injected fault
    install.authorize_control_write(intent, authoritative, proposed)

    # (1) PROPOSAL side, version layer
    broken = copy.deepcopy(proposed)
    broken["version"] = "EMH_INSTALLATION_SELECTION_V9"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, broken)
    assert failure.value.code == "WRITE_INTENT_NEXT_RECORD_INVALID"

    # (2) AUTHORITATIVE side, version layer
    broken = copy.deepcopy(authoritative)
    broken["version"] = "EMH_INSTALLATION_SELECTION_V9"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, broken, proposed)
    assert failure.value.code == "WRITE_INTENT_AUTHORITATIVE_RECORD_INVALID"

    # (3) both sides, SEMANTIC layer: the guard validator sees the proposal and the authority
    broken = copy.deepcopy(proposed)
    broken["guard"]["revision"] = "7"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, authoritative, broken)
    assert failure.value.code == "CONTROL_GUARD_INVALID"

    broken = copy.deepcopy(authoritative)
    broken["guard"]["revision"] = "7"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, broken, proposed)
    assert failure.value.code == "CONTROL_GUARD_INVALID"

    # (4) a ROLLOUT pending is validated on the authoritative side too
    rollout = _v2("WRITE_BLOCKED", pending=_rollout())
    rollout_proposed = copy.deepcopy(rollout)
    rollout_proposed["guard"]["mode"] = "RECOVERY_REQUIRED"
    rollout_proposed["guard"]["revision"] += 1
    install.authorize_control_write(intent, rollout, rollout_proposed)

    broken = copy.deepcopy(rollout)
    broken["pending"]["stage"] = "not-a-rollout-stage"
    with pytest.raises(install.InstallationError) as failure:
        install.authorize_control_write(intent, broken, rollout_proposed)
    assert failure.value.code == "CONTROL_ROLLOUT_INVALID"

    # (5) the layer order itself: a record whose SHAPE is broken is never reported as a policy
    # denial, even when the write it attempts would have matched a branch had it been valid.
    for broken_side in ("proposal", "authoritative"):
        broken = copy.deepcopy(proposed if broken_side == "proposal" else authoritative)
        broken["guard"]["mode"] = "NOT-A-WRITE-MODE"
        with pytest.raises(install.InstallationError) as failure:
            if broken_side == "proposal":
                install.authorize_control_write(intent, authoritative, broken)
            else:
                install.authorize_control_write(intent, broken, proposed)
        assert failure.value.code == "CONTROL_GUARD_INVALID", broken_side
        assert failure.value.code != "WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED"


def test_array_leaf_delta_keeps_element_identity():
    """An equal-length list compares per element; a length change is a node-level change."""
    base = {"a": [1, 2, 3]}
    element0 = {"a": [9, 2, 3]}
    element1 = {"a": [1, 9, 3]}
    shorter = {"a": [1, 2]}
    longer = {"a": [1, 2, 3, 4]}

    d0 = install._changed_paths(base, element0)
    d1 = install._changed_paths(base, element1)
    ds = install._changed_paths(base, shorter)
    dl = install._changed_paths(base, longer)
    assert d0 == {"/a[]/0"}, d0
    assert d1 == {"/a[]/1"}, d1
    assert d0 != d1, "element identity collapsed"
    assert ds == {"/a"}, ds
    assert dl == {"/a"}, dl
    assert d0 != ds and d1 != ds, "a length change was confused with an element change"

def test_the_suppression_checkpoint_carries_its_own_intent():
    """C3 ERRATA: the FIRST suppress-writers checkpoint is the suppression phase's
    authoritative write and must carry V2_ROLLOUT_WRITER_SUPPRESSION, while the later
    checkpoints of that phase stay generic.

    The errata overlay rebinds an intent that previously had NO producer, so this pins both
    halves: losing the rebind, and merging the two intents into one.
    """
    import inspect as _inspect
    import re as _re
    source = _inspect.getsource(install.Installation._suppress_writers)
    dedicated = _re.findall(
        r"self\._writer_checkpoint\(record, intent=WriteIntent\.(\w+)\)", source)
    bare = _re.findall(r"self\._writer_checkpoint\(record\)", source)
    assert dedicated == ["V2_ROLLOUT_WRITER_SUPPRESSION"], (
        "the first suppression checkpoint must carry exactly its own intent, got %r"
        % (dedicated,))
    assert bare, ("every checkpoint names the suppression intent, so "
                  "V2_WRITER_CHECKPOINT has no producer")
    assert source.index("V2_ROLLOUT_WRITER_SUPPRESSION") < source.index(
        "self._writer_checkpoint(record)"), (
        "the dedicated intent must be on the FIRST checkpoint of the phase")
