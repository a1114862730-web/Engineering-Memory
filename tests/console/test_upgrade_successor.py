"""Narrow successor tests; synthetic OS fixture is not packaged acceptance."""
import copy
import hashlib
import json
from contextlib import nullcontext

import pytest
from console_runtime import installation as i, committed_upgrade as u, upgrade_successor as s
from test_rollout_finalization import world
from test_committed_v2_upgrade import source, upgrade_ready
from test_installation_consistency import plant


@pytest.fixture
def successor_ready(upgrade_ready, monkeypatch):
    manager = upgrade_ready[0]
    record = manager.read()
    record["upgrade"].update(stage="TASKS_READY", attempt=None)
    record["pending"] = u.pending_for(record["upgrade"])
    plant(manager, record)
    old = record["upgrade"]["card"]
    card = copy.deepcopy(old)
    card.update(schema=s.CARD_VERSION, nonce="e" * 32, source_record=record,
        source_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD),
        release_order=record["current"]["release_order"] + 1,
        first_request={"receipt_id": "EFR-SUCCESSOR-NEW", "request_fingerprint": "e" * 64},
        no_effect_proof=None)
    card["carrier"]["archive_sha256"] = hashlib.sha256(b"successor-target-fixture").hexdigest()
    card["no_effect_proof"] = s.no_effect(manager, card)
    return manager, card


def new_image(manager, card):
    source = card["source_record"]
    target = u.target_selection(card, source["current"]["task_identity"])
    generation = copy.deepcopy(source["guard"]["generation"])
    generation["controller_artifact"] = copy.deepcopy(target["artifact"])
    return s.image(s.reservation(card), card, target, generation, {})


def test_history_is_retained_in_distinct_card_and_operation(successor_ready):
    manager, card = successor_ready
    s.validate_card(card)
    after = new_image(manager, card)
    u.validate(after)
    assert after["upgrade"]["operation_id"] != card["source_record"]["upgrade"]["operation_id"]
    assert after["guard"]["mode"] == "WRITE_BLOCKED"
    assert after["upgrade"]["card"]["source_record"] == manager.read()
    assert after["rollout_completion"] == manager.read()["rollout_completion"]
    assert after["upgrade"]["version"] == s.VERSION
    assert u.source_history(manager, card)


@pytest.mark.parametrize("field,value", [("stage", "INTERRUPTED"), ("stage", "REVOKED"),
    ("stage", "ADMISSION_OPEN"), ("attempt", {}), ("first_write", {}), ("completion", {})])
def test_source_domain_refuses_effect_or_unknown(successor_ready, field, value):
    _, card = successor_ready
    card["source_record"]["upgrade"][field] = value
    with pytest.raises(i.InstallationError):
        s.validate_card(card)


@pytest.mark.parametrize("field", ["nonce", "authorization_ref", "source_control_sha256", "no_effect_proof"])
def test_bridge_commits_whole_card(successor_ready, field):
    _, card = successor_ready
    bridge = s.reservation(card)
    changed = copy.deepcopy(card)
    changed[field] = "CHANGED"
    assert u.operation(changed) != u.operation(card)
    assert not s.bridge(bridge, changed)


def test_containment_revision_cannot_be_absorbed(successor_ready):
    _, card = successor_ready
    before = s.reservation(card)
    before["guard"]["revision"] += 1
    assert not s.bridge(before, card)


def test_transition_cannot_skip_bridge_or_forge_history(successor_ready):
    manager, card = successor_ready
    after = new_image(manager, card)
    with pytest.raises(i.InstallationError, match="SUCCESSOR_BRIDGE_CHANGED"):
        s.transition(s.INTENTS[1], manager.read(), after)
    s.transition(s.INTENTS[1], s.reservation(card), after)
    after["release_floor"] += 1
    with pytest.raises(i.InstallationError, match="SUCCESSOR_BRIDGE_CHANGED"):
        s.transition(s.INTENTS[1], s.reservation(card), after)


def test_direct_writer_without_lease_fails_without_effect(successor_ready):
    manager, card = successor_ready
    raw = (manager.root / i.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(i.InstallationError, match="SUCCESSOR_PRIVATE_AUTHORITY_REQUIRED"):
            u.commit(manager, s.reservation(card), s.INTENTS[0])
    assert (manager.root / i.RECORD).read_bytes() == raw


def test_store_and_audit_baseline_is_not_receipt_lookup_only(successor_ready):
    manager, card = successor_ready
    original = s.no_effect(manager, card)
    assert original == card["no_effect_proof"]
    audit = i._roots(manager.read()["current"]).runtime_root / "gateway-audit" / "receipts.jsonl"
    audit.parent.mkdir(exist_ok=True, parents=True)
    with audit.open("ab") as handle:
        handle.write(b'{"input_reference":"receipt:UNRELATED"}\n')
    changed = s.no_effect(manager, card)
    assert changed["audit_sha256"] != original["audit_sha256"]


def test_unknown_matching_audit_cannot_be_called_no_effect(successor_ready):
    manager, card = successor_ready
    audit = i._roots(manager.read()["current"]).runtime_root / "gateway-audit" / "receipts.jsonl"
    audit.parent.mkdir(exist_ok=True, parents=True)
    with audit.open("ab") as handle:
        handle.write((json.dumps({"input_reference": "receipt:" + card["first_request"]["receipt_id"]}) + "\n").encode())
    with pytest.raises(i.InstallationError, match="SUCCESSOR_AUDIT_UNKNOWN"):
        s.no_effect(manager, card)


def test_old_finally_cannot_change_successor(successor_ready):
    manager, card = successor_ready
    old_operation = manager.read()["upgrade"]["operation_id"]
    for record in (s.reservation(card), new_image(manager, card)):
        plant(manager, record)
        raw = (manager.root / i.RECORD).read_bytes()
        assert manager.block_writes(expected_rollout_operation_id=old_operation)["status"] == "STALE_REQUEST_SCOPE"
        assert (manager.root / i.RECORD).read_bytes() == raw


def test_new_card_does_not_allow_recursive_replacement(successor_ready):
    manager, card = successor_ready
    second = copy.deepcopy(card)
    second["source_record"] = new_image(manager, card)
    with pytest.raises(i.InstallationError, match="SUCCESSOR_SOURCE_OUTSIDE_SUPPORT"):
        s.validate_card(second)


def test_bind_requires_retained_locks_even_with_exact_images(successor_ready):
    manager, card = successor_ready
    plant(manager, s.reservation(card))
    raw = (manager.root / i.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(i.InstallationError, match="SUCCESSOR_PRIVATE_AUTHORITY_REQUIRED"):
            u.commit(manager, new_image(manager, card), s.INTENTS[1])
    assert (manager.root / i.RECORD).read_bytes() == raw


@pytest.mark.parametrize("authority_padding", [0, 140000, 300 * 1024])
def test_real_writer_reservation_crash_and_same_card_bind(successor_ready, monkeypatch, authority_padding):
    manager, card = successor_ready
    card["authorization_ref"] += "x" * authority_padding
    target_image = new_image(manager, card)
    if authority_padding:
        lower = 256 * 1024 if authority_padding > 256 * 1024 else 128 * 1024
        assert lower < len(json.dumps(target_image).encode()) < i.MAX_CONTROL_RECORD_BYTES
    # OS/artifact adapter only. Store, journal, request lifetime, control writer,
    # CAS and physical no-effect proof remain real.
    monkeypatch.setattr(s, "quiescent", lambda *a, **kw: None)
    monkeypatch.setattr(u, "qualify", lambda *a, **kw: None)
    monkeypatch.setattr(u, "target_plan", lambda *a: (target_image["current"], target_image["guard"]["generation"], {}))
    monkeypatch.setattr(manager.scheduler, "enable", lambda *a: None)
    monkeypatch.setattr(u, "resume", lambda m, c: {"status": "LAB_STOP_AT_TARGET_BOUND"})
    with s.leases(manager, card):
        u.commit(manager, s.reservation(card), s.INTENTS[0])
    # The next call has no previous manager scope; it reconstructs from disk.
    assert s.apply(manager, card)["status"] == "LAB_STOP_AT_TARGET_BOUND"
    assert manager.read() == target_image
    old = card["source_record"]["upgrade"]["card"]["first_request"]
    for receipt_id, fingerprint in ((old["receipt_id"], "0" * 64), ("EFR-OTHER", old["request_fingerprint"])):
        with pytest.raises(i.InstallationError, match="SUCCESSOR_OLD_REQUEST_REVOKED"):
            s.reject_revoked_request(manager.read(), fingerprint, receipt_id)


@pytest.mark.parametrize('template', [False, True])
@pytest.mark.parametrize('target_bytes', [375670, 1024 * 1024 - 32 * 1024, 1024 * 1024 + 1])
def test_preflight_capacity_uses_actual_observed_card(successor_ready, monkeypatch, template, target_bytes):
    manager, card = successor_ready
    original = (manager.root / i.RECORD).read_bytes()
    encoded = lambda value: len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')) + 1
    initial = new_image(manager, card)
    card['authorization_ref'] += 'x' * (target_bytes - encoded(initial))
    target = u.target_selection(card, initial['guard']['generation']['tasks']['gateway']['identity'])
    generation = initial['guard']['generation']
    monkeypatch.setattr(s, 'quiescent', lambda *_a, **_k: None)
    monkeypatch.setattr(u, 'target_plan', lambda *_a: (target, generation, {}))
    if template:
        card['no_effect_proof'] = None
    if target_bytes <= i.MAX_CONTROL_RECORD_BYTES - 64 * 1024:
        result = s.preflight(manager, card, template=template)
        assert result['status'] == ('SUCCESSOR_PLAN_OBSERVED' if template else 'SUCCESSOR_PREFLIGHT_PASS')
        assert result['mutation_performed'] is False
        observed = dict(card, no_effect_proof=result['no_effect_proof'])
        assert encoded(new_image(manager, observed)) == target_bytes
    else:
        expected = ('SUCCESSOR_RECORD_TOO_LARGE' if target_bytes > i.MAX_CONTROL_RECORD_BYTES
                    else 'UPGRADE_CONTROL_CAPACITY_INSUFFICIENT')
        with pytest.raises(i.InstallationError, match=expected):
            s.preflight(manager, card, template=template)
    assert (manager.root / i.RECORD).read_bytes() == original


def test_exact_unmodified_old_reader_bridge_and_new_shape(successor_ready):
    import ast
    import subprocess
    import types
    manager, card = successor_ready
    ref = "6d511956e2f0fae47a0333eaaa84284ae3f75306"
    old_upgrade = types.ModuleType("console_runtime.old_upgrade_reader")
    old_upgrade.__package__ = "console_runtime"
    raw = subprocess.check_output(["git", "show", ref + ":console/console_runtime/committed_upgrade.py"])
    exec(compile(raw, "unmodified_6d51195_upgrade.py", "exec"), old_upgrade.__dict__)
    source = ast.parse(subprocess.check_output(["git", "show", ref + ":console/console_runtime/installation.py"]))
    cls = next(n for n in source.body if isinstance(n, ast.ClassDef) and n.name == "Installation")
    read = copy.deepcopy(next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "read"))
    read.name = "old_read"
    structure = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == "validate_control_record_structure")
    namespace = dict(vars(i), upgrade=old_upgrade)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[structure, read], type_ignores=[])),
                 "unmodified_6d51195_reader.py", "exec"), namespace)
    plant(manager, s.reservation(card))
    assert namespace["old_read"](manager) == s.reservation(card)
    plant(manager, new_image(manager, card))
    with pytest.raises(i.InstallationError, match="UPGRADE_RECORD_INVALID"):
        namespace["old_read"](manager)


def test_reader_size_bound_only_expands_for_successor(tmp_path):
    path = tmp_path / i.RECORD
    record = {"version": i.VERSION_V2, "upgrade": {"version": s.VERSION}, "padding": "x" * 150000}
    path.write_text(json.dumps(record))
    assert i.read_record(path) == record  # structure validation remains separate
    record["upgrade"]["version"] = u.VERSION
    path.write_text(json.dumps(record))
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_TOO_LARGE"):
        i.read_record(path)
    record["upgrade"]["version"] = s.VERSION
    record["padding"] = "x" * 270000
    path.write_text(json.dumps(record))
    assert i.read_record(path) == record
    record["padding"] = "x" * i.MAX_CONTROL_RECORD_BYTES
    path.write_text(json.dumps(record))
    with pytest.raises(i.InstallationError, match="CONTROL_RECORD_TOO_LARGE"):
        i.read_record(path)


def test_exact_forward_taxonomy_preserves_63_member_prefix():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "tests/fixtures/c4"
    overlay = json.loads((root / "tasks-ready-successor-forward-taxonomy-v1.json").read_bytes())
    predecessor = root / overlay["predecessor"]["path"]
    assert hashlib.sha256(predecessor.read_bytes()).hexdigest() == overlay["predecessor"]["sha256"]
    names = [member.name for member in i.RUNTIME_WRITE_INTENTS]
    assert names[:63] == overlay["base_members_in_order"]
    assert names[63:65] == overlay["added_members"] == list(s.INTENTS)
    assert names[:65] == overlay["target_members_in_order"]
    assert overlay["target"] == {**i.RUNTIME_TAXONOMY_TARGET, "production": 62, "enum_members": 65}
    for name in s.INTENTS:
        assert list(i._WRITE_INTENT_POLICY[getattr(i.WriteIntent, name)][0]["projection"]) == overlay["projections"][name]


@pytest.mark.parametrize("field", ["canonical_revision", "store_token", "audit_sha256", "audit_bytes", "boot"])
def test_apply_revalidates_frozen_proof_before_task_effect(successor_ready, monkeypatch, field):
    manager, card = successor_ready
    expected = new_image(manager, card)
    monkeypatch.setattr(u, "qualify", lambda *a, **kw: None)
    monkeypatch.setattr(s, "quiescent", lambda *a, **kw: None)
    monkeypatch.setattr(u, "target_plan", lambda *a: (expected["current"], expected["guard"]["generation"], {}))
    original = s.no_effect(manager, card)
    changed = copy.deepcopy(original)
    changed[field] = "drift"
    monkeypatch.setattr(s, "no_effect", lambda *a: changed)
    calls = []
    monkeypatch.setattr(manager.scheduler, "enable", lambda *a: calls.append(a))
    raw = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match="SUCCESSOR_NO_EFFECT_BASELINE_CHANGED"):
        s.apply(manager, card)
    assert not calls and (manager.root / i.RECORD).read_bytes() == raw
