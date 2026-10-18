"""Closed transition attacks; OS/Canonical proof has separate real-world tests."""
import copy
import hashlib
import json
from pathlib import Path
import pytest
from test_c2b_write_intent_transition_policy import _v2
from console_runtime import installation as i, restart_policy as p


def completed():
    r = _v2("V2_WRITABLE", revision=25)
    c = {"version": i.finalization.VERSION, "operation_id": "e" * 32,
         "installation_root": str(Path("D:/isolated-b4a")), "boot": "OLD_BOOT",
         "project_id": "project:fixture", "attempt_id": "AUD-fixture",
         "receipt_id": "EFR-fixture", "candidate_id": "CAND-fixture",
         "canonical_refs": {"ingestion_id": "ING-fixture", "memory_id": "MEM-fixture",
             "checkpoint_id": "CHK-fixture", "canonical_revision": "journal:" + "a" * 64},
         "source_revision": 24, "committed_revision": 25}
    for key in ("selection_digest", "controller_digest", "production_digest", "generation_digest",
                "generation_id", "request_fingerprint", "source_control_sha256"):
        c[key] = "a" * 64
    r["rollout_completion"] = c
    return r


def enrolled():
    b = completed()
    a = copy.deepcopy(b)
    a["guard"]["revision"] += 1
    a["restart_policy"] = {"version": p.VERSION, "policy_id": "f" * 32,
        "enabled": True, "epoch": 1, "binding": p.binding(b, "D:/isolated-b4a"),
        "causes": p.CAUSES[:], "max_attempts": 3, "used_attempts": 0,
        "attempt": None, "revocation_reason": None}
    i.authorize_control_write(i.WriteIntent.V2_RESTART_POLICY_ENROL, b, a)
    return a


def start(b, number=None):
    a = copy.deepcopy(b)
    policy = a["restart_policy"]
    number = number if number is not None else policy["used_attempts"] + 1
    attempt = {"id": str(number) * 32, "epoch": policy["epoch"], "number": number,
        "cause": "LOGON", "stage": "PREPARED", "incarnation": "c" * 32, "failure": None}
    policy.update(used_attempts=number, attempt=attempt)
    a["pending"] = {"id": attempt["id"], "kind": "start", "stage": "intent",
                    "before": b["current"], "target": b["current"], "retirement": {}}
    a["guard"].update(mode="WRITE_BLOCKED", revision=b["guard"]["revision"] + 1)
    return a


def advance(b, stage):
    a = copy.deepcopy(b)
    a["guard"]["revision"] += 1
    a["restart_policy"]["attempt"]["stage"] = stage
    return a


def test_exact_forward_taxonomy_and_history():
    root = Path(__file__).resolve().parents[2]
    overlay = json.loads((root / "tests/fixtures/c4/b4a-restart-forward-taxonomy-v1.json").read_bytes())
    names = [m.name for m in i.RUNTIME_WRITE_INTENTS]
    assert names[:49] == overlay["target_members_in_order"]
    assert names[:42] == overlay["base_members_in_order"]
    assert names[42:49] == list(p.INTENTS)
    upgrade = json.loads((root / "tests/fixtures/c4/committed-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
    assert names[:63] == upgrade["target_members_in_order"]
    successor = json.loads((root / "tests/fixtures/c4/tasks-ready-successor-forward-taxonomy-v1.json").read_bytes())
    assert names[:65] == successor["target_members_in_order"]
    correction = json.loads((root / "tests/fixtures/c4/unbound-first-request-forward-taxonomy-v1.json").read_bytes())
    assert names[:67] == correction["target_members_in_order"]
    assert names[67:71] == ["V1_SETUP_WRITE_ESTABLISH", "V2_SETUP_WRITE_PROMOTE_FULL",
                          "V2_SETUP_FORWARD_PREPARE", "V2_SETUP_FORWARD_ADVANCE"]
    normal = json.loads((root / "tests/fixtures/c4/normal-v2-upgrade-forward-taxonomy-v1.json").read_bytes())
    assert names[71:73] == normal["added_members"]
    assert names[:73] == normal["target_members_in_order"]
    compat_path = root / "tests/fixtures/c4/normal-compat-bind-forward-taxonomy-v1.json"
    compat = json.loads(compat_path.read_bytes())
    assert compat["predecessor"]["sha256"] == hashlib.sha256(
        (compat_path.parent / compat["predecessor"]["path"]).read_bytes()).hexdigest()
    assert compat["base_members_in_order"] == names[:73]
    assert names[73:] == compat["added_members"] == ["V2_NORMAL_COMPAT_BIND"]
    assert names == compat["target_members_in_order"]
    assert hashlib.sha256(json.dumps(names[:42], separators=(",", ":")).encode()).hexdigest() == overlay["base_names_sha256"]


def test_full_pure_positive_path_and_late_replay():
    b = enrolled()
    a = start(b)
    i.authorize_control_write(i.WriteIntent.V2_RESTART_BEGIN, b, a)
    for stage in p.STAGES[1:4]:
        b, a = a, advance(a, stage)
        i.authorize_control_write(i.WriteIntent.V2_RESTART_ADVANCE, b, a)
    b, a = a, advance(a, "COMPLETE")
    a["pending"] = None
    a["guard"]["mode"] = "V2_WRITABLE"
    i.authorize_control_write(i.WriteIntent.V2_RESTART_ACCEPT, b, a)
    with pytest.raises(i.InstallationError, match="RESTART_ATTEMPT_CONFLICT"):
        i.authorize_control_write(i.WriteIntent.V2_RESTART_ACCEPT, a, a)


@pytest.mark.parametrize("attack", ["current", "production", "controller", "root", "epoch", "cause", "budget", "history", "revision", "pending"])
def test_begin_cannot_smuggle_fields(attack):
    b = enrolled()
    a = start(b)
    if attack == "current": a["current"]["selection_id"] = "a" * 32
    elif attack in ("production", "controller"): a["guard"][attack]["unexpected"] = True
    elif attack == "root": a["restart_policy"]["binding"]["installation_root"] = "D:/wrong"
    elif attack == "epoch": a["restart_policy"]["attempt"]["epoch"] += 1
    elif attack == "cause": a["restart_policy"]["attempt"]["cause"] = "CALLER_APPROVED"
    elif attack == "budget": a["restart_policy"]["used_attempts"] = 0
    elif attack == "history": a["rollout_completion"]["boot"] = "rewritten"
    elif attack == "revision": a["guard"]["revision"] += 1
    else: a["pending"]["id"] = "b" * 32
    with pytest.raises(i.InstallationError) as exc:
        i.authorize_control_write(i.WriteIntent.V2_RESTART_BEGIN, b, a)
    assert exc.value.code in ("RESTART_TRANSITION_INVALID", "RESTART_ATTEMPT_INVALID",
        "CONTROL_SELECTION_CONFLICT", "CONTROL_GUARD_INVALID", "CONTROL_PRODUCTION_BINDING_INVALID",
        "PRODUCTION_BINDING_CONFLICT", "CONTROL_SELECTION_INVALID")


def test_budget_is_durable_and_boot_not_bound():
    b = enrolled()
    for n in range(1, 4):
        a = start(b)
        i.authorize_control_write(i.WriteIntent.V2_RESTART_BEGIN, b, a)
        b = copy.deepcopy(a)
        b["pending"] = None
        b["guard"]["revision"] += 1
        b["restart_policy"]["attempt"].update(stage="FAILED", failure="RECOVERY_INTERRUPTED")
        i.authorize_control_write(i.WriteIntent.V2_RESTART_FAIL, a, b)
    a = start(b)
    with pytest.raises(i.InstallationError, match="RESTART_POLICY_INVALID|RESTART_BUDGET_EXHAUSTED"):
        i.authorize_control_write(i.WriteIntent.V2_RESTART_BEGIN, b, a)
    assert b["restart_policy"]["used_attempts"] == 3
    assert not any(x in b["restart_policy"]["binding"] for x in ("boot", "pid", "incarnation"))


def test_revoke_own_pending_and_late_worker():
    b = start(enrolled())
    a = p.revoke_proposal(b, "STOP")
    a["guard"]["revision"] += 1
    i.authorize_control_write(i.WriteIntent.V2_RESTART_POLICY_REVOKE, b, a)
    assert a["pending"] is None and a["restart_policy"]["epoch"] == 2
    with pytest.raises(i.InstallationError, match="RESTART_REVOKED"):
        p.require_attempt(a, (b["pending"]["id"], 1))


def test_other_pending_preserved_on_revoke():
    b = enrolled()
    b["pending"] = {"id": "a" * 32, "kind": "stop", "stage": "intent", "before": b["current"], "target": b["current"], "retirement": {}}
    b["guard"]["mode"] = "WRITE_BLOCKED"
    a = p.revoke_proposal(b, "OWNER_REVOKED")
    a["guard"]["revision"] += 1
    i.authorize_control_write(i.WriteIntent.V2_RESTART_POLICY_REVOKE, b, a)
    assert a["pending"] == b["pending"]
    with pytest.raises(i.InstallationError, match="RESTART_OTHER_PENDING"):
        p.require_attempt(b)


def test_legacy_transition_must_atomically_revoke():
    b = enrolled()
    a = copy.deepcopy(b)
    a["guard"].update(mode="WRITE_BLOCKED", revision=b["guard"]["revision"] + 1)
    with pytest.raises(i.InstallationError, match="RESTART_ATOMIC_REVOCATION_REQUIRED"):
        i.authorize_control_write(i.WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH, b, a)
    a["restart_policy"] = p.revoked(b, "LEGACY_CONTROL_TRANSITION")
    i.authorize_control_write(i.WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH, b, a)
    assert a["restart_policy"]["epoch"] == 2


@pytest.mark.parametrize("policy", [None, {}, {"enabled": True}])
def test_missing_or_caller_policy_denied(policy):
    b = completed()
    if policy is not None: b["restart_policy"] = policy
    with pytest.raises(i.InstallationError, match="RESTART_POLICY_ABSENT|RESTART_POLICY_INVALID"):
        p.require_policy(b)
