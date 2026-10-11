"""Combined host/R6 history. OS preparation is explicit; durable writers are real."""
import copy
import hashlib
import json

import pytest

from console_runtime import installation as i, committed_upgrade as u, restart_policy as p
from console_runtime.receipt_schema import normalize_receipt
from runtime.jcs import canonical_json
from test_committed_v2_upgrade import source, upgrade_ready, upgrade_first, card_for
from test_rollout_finalization import world, exact
from test_receipt_gateway import make_receipt
from test_installation_consistency import plant


@pytest.fixture
def completed_enrolled(upgrade_ready, monkeypatch):
    manager = upgrade_ready[0]
    upgrade_first(upgrade_ready)
    u.finalize(manager, upgrade_ready[-1])
    tasks = {x['name']: {'identity': x['identity'], 'enabled': True}
             for x in manager.read()['guard']['generation']['tasks'].values()}
    monkeypatch.setattr(manager.scheduler, 'observe', lambda name: tasks.get(name))
    p.configure(manager, 'enrol', i.artifacts.digest_file(manager.root / i.RECORD))
    return upgrade_ready


def next_card(fixture):
    manager, _, gateway, *_ = fixture
    card = card_for(manager)
    receipt = make_receipt(gateway, task_id='UNIFIED-SECOND-UPGRADE')
    normalized, _ = normalize_receipt(receipt)
    card['first_request'] = {'receipt_id': normalized['receipt_id'],
        'request_fingerprint': hashlib.sha256(canonical_json(normalized).encode()).hexdigest()}
    card['carrier']['archive_sha256'] = hashlib.sha256(b'unified-next-artifact').hexdigest()
    card['nonce'] = 'e' * 32
    return card, receipt


def target_shape(card):
    original = card['source_record']
    target = u.target_selection(card, original['current']['task_identity'])
    generation = copy.deepcopy(original['guard']['generation'])
    generation['controller_artifact'] = copy.deepcopy(target['artifact'])
    return target, generation, {}


def test_completed_upgrade_preserves_history_and_reenrols_existing_policy(completed_enrolled, monkeypatch):
    manager, path, gateway, _, canonical, _ = completed_enrolled
    card, receipt = next_card(completed_enrolled)
    source_record = copy.deepcopy(manager.read())
    target, generation, tunnel = target_shape(card)
    # Only OS, artifact and Task facts are substituted. The source receipt proof,
    # CAS, record persistence, Gateway, WriteLoop and both completions remain real.
    monkeypatch.setattr(u, 'qualify', lambda *a, **kw: None)
    monkeypatch.setattr(u, 'target_plan', lambda *a: (target, generation, tunnel))
    monkeypatch.setattr(manager, 'observe_v2', lambda *a, **kw: {
        'status': 'RUNNING', 'process': {'pid': 987, 'creation_time': 123456,
            'executable': str(manager.root / 'fixture.exe'), 'owner_sid': source_record['owner_sid']},
        'incarnation': 'a' * 32})
    monkeypatch.setattr(u, 'assert_retired', lambda *a: None)
    u.validate_card(card)
    u.reserve(manager, card)
    reserved = manager.read()
    assert u.bridge(reserved, card)
    assert reserved['restart_policy'] == p.revoked(source_record, 'LEGACY_CONTROL_TRANSITION')
    assert reserved['upgrade'] == source_record['upgrade']
    with u.authority(manager, card), manager.locked():
        bound = u.bound_image(reserved, card, target, generation, tunnel)
        u.commit(manager, bound, u.INTENTS[1])
    bound = manager.read()
    assert 'restart_policy' not in bound
    assert bound['upgrade']['card']['source_record'] == source_record
    # Synthetic startup, as in the existing upgrade fixture; never a live test.
    bound['upgrade'].update(stage='READ_READY', attempt={
        'incarnation': 'c' * 32, 'number': 1, 'boot': 'boot-before'})
    bound['pending'] = u.pending_for(bound['upgrade'])
    plant(manager, bound)
    second = (manager, path, gateway, receipt, canonical, card)
    result = upgrade_first(second)
    exact(gateway, result, canonical)
    u.finalize(manager, card)
    assert u.terminal_history(manager, manager.read()) == manager.read()['upgrade']['completion']
    p.configure(manager, 'enrol', i.artifacts.digest_file(manager.root / i.RECORD))
    final = manager.read()
    assert final['restart_policy']['enabled']
    assert final['restart_policy']['policy_id'] != source_record['restart_policy']['policy_id']
    assert final['upgrade']['card']['source_record'] == source_record
    ordinary = gateway.submit_engineering_receipt(make_receipt(gateway, task_id='UNIFIED-ORDINARY'), transport='CLI')
    assert ordinary['ingestion_status'] == 'ACCEPTED'
    exact(gateway, ordinary, canonical)


@pytest.mark.parametrize('attack', ['active', 'revoked', 'policy', 'old_request', 'history'])
def test_completed_source_boundary_is_not_relaxed(completed_enrolled, attack):
    card, _ = next_card(completed_enrolled)
    source_record = card['source_record']
    if attack == 'active':
        source_record['upgrade']['stage'] = 'READ_READY'
    elif attack == 'revoked':
        source_record['restart_policy'] = p.revoked(source_record, 'OWNER_REVOKED')
    elif attack == 'policy':
        source_record['restart_policy']['binding']['selection'] = '0' * 64
    elif attack == 'old_request':
        card['first_request'] = copy.deepcopy(source_record['upgrade']['card']['first_request'])
    else:
        source_record['upgrade']['completion']['card_digest'] = '0' * 64
    before = (completed_enrolled[0].root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError):
        u.validate_card(card)
    assert (completed_enrolled[0].root / i.RECORD).read_bytes() == before


def test_completed_policy_cannot_be_deleted_during_reservation(completed_enrolled):
    card, _ = next_card(completed_enrolled)
    original = card['source_record']
    after = u.retirement_image(original)
    after['pending'] = {'id': u.operation(card), 'kind': 'stop', 'stage': 'intent',
        'before': original['current'], 'target': original['current'], 'retirement': {}}
    after['guard'].update(mode='WRITE_BLOCKED', revision=original['guard']['revision'] + 1)
    del after['restart_policy']
    assert not u.bridge(after, card)
    with pytest.raises(i.InstallationError):
        i.authorize_control_write(i.WriteIntent.V2_UPGRADE_RESERVE, original, after)


def test_public_apply_reserves_completed_predecessor_before_resuming(completed_enrolled, monkeypatch, tmp_path):
    from console_runtime import rollout_handoff as h, management_system_images as images
    manager = completed_enrolled[0]
    card, _ = next_card(completed_enrolled)
    path = tmp_path / 'next-card.json'
    path.write_text(json.dumps(card))
    actions = []
    monkeypatch.setattr(h, 'host_observations', lambda *a: None)
    monkeypatch.setattr(u, 'qualify', lambda *a, **kw: None)
    monkeypatch.setattr(images.Admission, 'check', lambda *a: {'status': 'PASS'})
    monkeypatch.setattr(u, 'reserve', lambda *a: actions.append('reserve'))
    monkeypatch.setattr(u, 'resume', lambda *a: actions.append('resume') or {
        'status': 'FIXTURE_ENTRY_ONLY', 'mutation_performed': False})
    result = u.child_action(manager, path, hashlib.sha256(path.read_bytes()).hexdigest(), 'upgrade-apply')
    assert actions == ['reserve', 'resume']
    assert result['mutation_performed'] is True


@pytest.mark.parametrize('version,limit', [(u.VERSION, 1024 * 1024),
    (i.successor.VERSION, 1024 * 1024), (i.correction.VERSION, 1024 * 1024), (None, 128 * 1024)])
def test_reader_format_capacity_and_replacement_token_agree(tmp_path, version, limit):
    # Parser capacity only; these deliberately incomplete records grant no authority.
    value = {'version': i.VERSION_V2, 'padding': ''}
    if version is not None:
        value['upgrade'] = {'version': version}
    if version == u.VERSION:
        value['upgrade']['card'] = {'source_record': {'upgrade': {'stage': 'COMPLETE'}}}
    value['padding'] = 'x' * (limit - len(json.dumps(value).encode()))
    path = tmp_path / i.RECORD
    path.write_bytes(json.dumps(value).encode())
    assert len(path.read_bytes()) == limit
    assert i.read_record(path) == value
    assert i._record_replacement_token(path)[2] == limit
    with pytest.raises(i.InstallationError):
        i.validate_control_record_structure(value)
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(i.InstallationError, match='CONTROL_RECORD_TOO_LARGE'):
        i.read_record(path)


def test_upgrade_capacity_is_checked_before_source_is_retired(source, monkeypatch):
    manager = source[0]
    card = card_for(manager)
    card['authorization_ref'] = 'x' * (1024 * 1024)
    monkeypatch.setattr(manager, 'observe_v2', lambda *a: {
        'status': 'RUNNING', 'process': {}, 'incarnation': 'a' * 32})
    monkeypatch.setattr(p, 'task_bindings', lambda *a: None)
    monkeypatch.setattr(u, 'target_plan', lambda *a: target_shape(card))
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match='UPGRADE_CONTROL_CAPACITY_INSUFFICIENT'):
        u.preflight(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize('builder', [i.successor.image, i.correction.image])
def test_forward_image_capacity_matches_reader_and_remains_bounded(tmp_path, builder):
    # Size/format construction only; the intentionally incomplete image must
    # never be confused with transition or write authority.
    before = {'version': i.VERSION_V2, 'guard': {'revision': 1}}
    card = {'source_record': {'current': {}}, 'authorization_ref': 'x' * (300 * 1024)}
    after = builder(before, card, {}, {}, {})
    raw = json.dumps(after, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    assert 256 * 1024 < len(raw) < i.MAX_CONTROL_RECORD_BYTES
    path = tmp_path / i.RECORD
    path.write_bytes(raw)
    assert i.read_record(path) == after
    assert i._record_replacement_token(path)[2] == len(raw)
    with pytest.raises(i.InstallationError):
        i.validate_control_record_structure(after)
    card['authorization_ref'] = 'x' * i.MAX_CONTROL_RECORD_BYTES
    with pytest.raises(i.InstallationError, match='SUCCESSOR_RECORD_TOO_LARGE'):
        builder(before, card, {}, {}, {})


def test_completed_history_survives_real_ordinary_compaction(completed_enrolled, monkeypatch):
    from console_runtime import candidate_store as cs
    from console_runtime.candidate_store_maintenance import observe_store
    manager, path, gateway, _, canonical, _ = completed_enrolled
    record = manager.read()
    control = (manager.root / i.RECORD).read_bytes()
    original = observe_store(path)['file_identity']
    monkeypatch.setattr(cs, '_COMPACTION_DELTA_RECORDS', 1)
    # The real ordinary Gateway write triggers the product compaction writer.
    ordinary = gateway.submit_engineering_receipt(
        make_receipt(gateway, task_id='UNIFIED-AFTER-COMPACTION'), transport='CLI')
    assert ordinary['ingestion_status'] == 'ACCEPTED'
    exact(gateway, ordinary, canonical)
    assert observe_store(path)['file_identity'] != original
    assert u.terminal_history(manager, record) == record['upgrade']['completion']
    assert (manager.root / i.RECORD).read_bytes() == control
    # The first-write finalizer still refuses replacement before completion.
    with pytest.raises(i.InstallationError, match='ROLLOUT_COMPLETION_STORE_IDENTITY_CHANGED'):
        i.finalization.committed_receipt(manager, record, record['upgrade']['first_write'])


@pytest.mark.parametrize('attack', ['incomplete', 'permit', 'completion', 'source', 'partial_tail'])
def test_historical_receipt_still_requires_exact_completed_evidence(completed_enrolled, attack):
    manager, _, _, _, canonical, _ = completed_enrolled
    record = copy.deepcopy(manager.read())
    permit = copy.deepcopy(record['upgrade']['first_write'])
    if attack == 'incomplete':
        record['upgrade']['stage'] = 'ATTEMPT_BOUND'
        record['pending'] = u.pending_for(record['upgrade'])
        record['guard']['mode'] = 'WRITE_BLOCKED'
    elif attack == 'permit':
        permit['receipt_id'] = 'EFR-' + 'F' * 32
    elif attack == 'completion':
        record['upgrade']['completion']['success']['candidate_id'] = 'CAND-FORGED'
    elif attack == 'source':
        source = canonical / 'ingestion/evidence' / permit['expected_request_fingerprint'] / 'source.bin'
        source.write_bytes(source.read_bytes() + b' ')
    else:
        from pathlib import Path
        store = Path(record['guard']['production']['path'])
        with store.open('ab') as stream:
            stream.write(b'{')
    with pytest.raises(i.InstallationError):
        i.finalization.historical_committed_receipt(manager, record, permit)
