"""Real control/Gateway/Canonical proofs with explicitly synthetic OS/carriers.

These tests do not claim private artifact or native Scheduler acceptance.
"""
import copy
import hashlib
import json
import sys
import time
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from console_runtime import installation as i, committed_upgrade as u, unbound_first_request as c
from console_runtime.receipt_schema import normalize_receipt, ReceiptValidationError
from runtime.jcs import canonical_json
from test_committed_v2_upgrade import source, upgrade_ready
from test_rollout_finalization import world, exact
from test_installation_consistency import plant
from test_receipt_gateway import make_receipt

REAL_SEMANTIC_PREFLIGHT = c.semantic_preflight


@pytest.fixture
def correction_ready(upgrade_ready, monkeypatch):
    manager, path, gateway, _, canonical, old_card = upgrade_ready
    u.admit(manager, old_card)
    before = manager.read()
    gateway.bind_actor_project('WEB_CHATGPT', 'project:sandbox-alpha')
    request, _ = normalize_receipt(make_receipt(gateway, task_id='CORRECTED-FIRST',
        receipt_type='VERIFICATION', extensions={'observation': {
            'observed_at': '2026-09-30T15:42:54Z', 'target': 'isolated successor', 'target_revision': None}}))
    card = {key: copy.deepcopy(old_card[key]) for key in u.CARD_FIELDS}
    card.update(schema=c.CARD_VERSION, nonce='f' * 32, source_record=before,
        source_control_sha256=i.artifacts.digest_file(manager.root / i.RECORD),
        release_order=before['current']['release_order'] + 1,
        first_request={'receipt_id': request['receipt_id'],
            'request_fingerprint': hashlib.sha256(canonical_json(request).encode()).hexdigest()},
        no_effect_proof=None, request=request,
        sender={'actor_id': 'WEB_CHATGPT', 'attestation': {'status': 'SYNTHETIC_OS_FIXTURE'}},
        request_validation=None, permit_revision=1,
        predecessor_binding_digest=u.control_digest(before['upgrade']['card']['first_request']))
    card['carrier']['archive_sha256'] = hashlib.sha256(b'unbound-correction-fixture').hexdigest()
    card['no_effect_proof'] = c.no_effect(manager, card)
    card['request_validation'] = gateway.receipts.preflight(request, transport_actor='WEB_CHATGPT')
    target = u.target_selection(card, before['current']['task_identity'])
    generation = copy.deepcopy(before['guard']['generation'])
    generation['controller_artifact'] = copy.deepcopy(target['artifact'])
    monkeypatch.setattr(u, 'target_plan', lambda *_: (copy.deepcopy(target), copy.deepcopy(generation), {}))
    monkeypatch.setattr(u, 'qualify', lambda *_a, **_k: None)
    # Only carrier/OS observation is substituted. Real Gateway validation runs.
    monkeypatch.setattr(c, 'semantic_preflight', lambda _m, actual, _t:
                        gateway.receipts.preflight(actual['request'], transport_actor=actual['sender']['actor_id']))
    monkeypatch.setattr(u, 'assert_target_tasks', lambda *_a, **_k: None)
    monkeypatch.setattr(i.windows, 'current_sid', lambda: before['owner_sid'])
    return manager, card, gateway, canonical, target, generation


@contextmanager
def synthetic_local_operator(manager, card):
    token = c._OWNER.set((manager.root.resolve(), u.operation(card), i._execution_identity(), time.monotonic()))
    try:
        yield
    finally:
        c._OWNER.reset(token)


def fence(fixture):
    manager, card, *_ = fixture
    with synthetic_local_operator(manager, card), c.leases(manager, card, retired=False):
        return u.commit(manager, c.reservation(card), c.INTENTS[0])


def bind(fixture, monkeypatch):
    manager, card, _, _, target, generation = fixture
    # Explicitly model all old native tasks, owner, runtime and cohort gone.
    monkeypatch.setattr(c.s, 'quiescent', lambda *_a, **_k: None)
    with c.leases(manager, card, retired=True):
        return u.commit(manager, c.image(manager.read(), card, target, generation, {}), c.INTENTS[1])


def test_source_is_admission_not_rewound_and_history_is_exact(correction_ready, monkeypatch):
    manager, card, _, _, _, _ = correction_ready
    original = copy.deepcopy(manager.read())
    assert original['upgrade']['stage'] == 'ADMISSION_OPEN'
    assert manager.first_write_effect(original) == 'ATTEMPT_NOT_BOUND'
    c.validate_card(card)
    reserved = fence(correction_ready)
    assert set(reserved['upgrade']) == u.FIELDS
    assert reserved['upgrade']['card'] == original['upgrade']['card']
    assert reserved['upgrade']['operation_id'] == original['upgrade']['operation_id']
    assert reserved['upgrade']['attempt'] == original['upgrade']['attempt']
    assert reserved['upgrade']['first_write'] == original['upgrade']['first_write']
    assert reserved['guard']['mode'] == 'WRITE_BLOCKED'
    corrected = bind(correction_ready, monkeypatch)
    assert corrected['upgrade']['card']['source_record'] == original
    assert corrected['rollout_completion'] == original['rollout_completion']
    assert corrected['upgrade']['operation_id'] != original['upgrade']['operation_id']
    assert corrected['upgrade']['stage'] == 'TARGET_BOUND'
    assert corrected['guard']['mode'] == 'WRITE_BLOCKED'
    assert corrected['upgrade']['first_write'] is None
    u.source_history(manager, card)


def test_disabled_existing_carriers_retire_before_binding(correction_ready, monkeypatch):
    manager, card, *_ = correction_ready
    reserved = fence(correction_ready)
    tasks = copy.deepcopy(card['source_record']['guard']['generation']['tasks'])
    observed = {row['name']: dict(identity=row['identity'], enabled=True,
        instances=[] if role == 'gateway' else [{'guid': role + '-existing'}],
        state=3 if role == 'gateway' else 4) for role, row in tasks.items()}
    stopped = []
    def disable(name, identity, value):
        assert observed[name]['identity'] == identity
        observed[name]['enabled'] = value
        # Native Scheduler Disable leaves an already running instance intact.
    def stop_instance(name, identity, guid):
        assert c.bridge(manager.read(), card)
        assert manager.read()['guard']['mode'] == 'WRITE_BLOCKED'
        assert observed[name]['identity'] == identity
        assert observed[name]['instances'] == [{'guid': guid}]
        stopped.append((name, identity, guid))
        observed[name].update(instances=[], state=3)
    monkeypatch.setattr(manager.scheduler, 'observe', lambda name: copy.deepcopy(observed.get(name)))
    monkeypatch.setattr(manager.scheduler, 'enable', disable)
    monkeypatch.setattr(manager.scheduler, 'stop_instance', stop_instance, raising=False)
    class RetiredBeforeBind(Exception):
        pass
    def quiescent(*_args, **_kwargs):
        assert len(stopped) == 2
        assert all(not row['instances'] and not row['enabled'] for row in observed.values())
        assert manager.read() == reserved
        raise RetiredBeforeBind
    monkeypatch.setattr(c.s, 'quiescent', quiescent)
    with pytest.raises(RetiredBeforeBind):
        c.apply(manager, card)
    assert {entry[2] for entry in stopped} == {'console-existing', 'tunnel-existing'}
    assert manager.read() == reserved


@pytest.mark.parametrize('attack', ['bound', 'receipt', 'stage', 'mode', 'completion', 'restart', 'same_request', 'revision'])
def test_exact_domain_refuses_bound_unknown_or_wrong_predecessor(correction_ready, attack):
    _, card, *_ = correction_ready
    changed = copy.deepcopy(card)
    source = changed['source_record']
    if attack == 'bound': source['upgrade']['first_write']['bound_attempt_id'] = 'AUD-UNKNOWN'
    elif attack == 'receipt': source['upgrade']['first_write']['receipt_id'] = 'EFR-UNKNOWN'
    elif attack == 'stage': source['upgrade']['stage'] = 'ATTEMPT_BOUND'
    elif attack == 'mode': source['guard']['mode'] = 'WRITE_BLOCKED'
    elif attack == 'completion': source['upgrade']['completion'] = {}
    elif attack == 'restart': source['restart_policy'] = {}
    elif attack == 'same_request': changed['first_request'] = source['upgrade']['card']['first_request']
    else: changed['permit_revision'] = 2
    with pytest.raises(i.InstallationError):
        c.validate_card(changed)


def test_missing_observation_is_refused_before_authority(correction_ready):
    manager, card, *_ = correction_ready
    before = (manager.root / i.RECORD).read_bytes()
    changed = copy.deepcopy(card)
    changed['request'].pop('receipt_id')
    changed['request']['extensions'].pop('observation')
    changed['request'], _ = normalize_receipt(changed['request'])
    with pytest.raises(ReceiptValidationError) as refusal:
        c.validate_card(changed)
    assert refusal.value.code == 'OBSERVATION_REQUIRED'
    assert (manager.root / i.RECORD).read_bytes() == before


def test_public_writer_has_no_confirmation_or_lease_authority(correction_ready):
    manager, card, *_ = correction_ready
    before = (manager.root / i.RECORD).read_bytes()
    with manager.locked():
        with pytest.raises(i.InstallationError, match='UNBOUND_PRIVATE_AUTHORITY_REQUIRED'):
            u.commit(manager, c.reservation(card), c.INTENTS[0])
    with c.leases(manager, card, retired=False):
        with pytest.raises(i.InstallationError, match='UNBOUND_LOCAL_OWNER_CONFIRMATION_REQUIRED'):
            u.commit(manager, c.reservation(card), c.INTENTS[0])
    assert (manager.root / i.RECORD).read_bytes() == before


def test_noninteractive_owner_text_cannot_confirm(correction_ready, monkeypatch):
    manager, card, *_ = correction_ready
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match='UNBOUND_LOCAL_OWNER_CONFIRMATION_REQUIRED'):
        with c.local_confirmation(manager, card):
            pytest.fail('no trusted confirmation may be issued')
    assert (manager.root / i.RECORD).read_bytes() == before


def test_stale_confirmation_cannot_fence(correction_ready):
    manager, card, *_ = correction_ready
    before = (manager.root / i.RECORD).read_bytes()
    token = c._OWNER.set((manager.root.resolve(), u.operation(card), i._execution_identity(), time.monotonic() - 301))
    try:
        with c.leases(manager, card, retired=False):
            with pytest.raises(i.InstallationError, match='UNBOUND_LOCAL_OWNER_CONFIRMATION_REQUIRED'):
                u.commit(manager, c.reservation(card), c.INTENTS[0])
    finally:
        c._OWNER.reset(token)
    assert (manager.root / i.RECORD).read_bytes() == before


def test_different_card_and_containment_cannot_resume_bridge(correction_ready, monkeypatch):
    manager, card, *_ = correction_ready
    reserved = fence(correction_ready)
    changed = copy.deepcopy(card)
    changed['authorization_ref'] += '-DIFFERENT'
    assert not c.bridge(reserved, changed)
    contained = copy.deepcopy(reserved)
    contained['guard']['revision'] += 1
    plant(manager, contained)
    before = (manager.root / i.RECORD).read_bytes()
    with pytest.raises(i.InstallationError, match='UNBOUND_BRIDGE_CHANGED'):
        c.apply(manager, card)
    assert (manager.root / i.RECORD).read_bytes() == before


def test_old_runtime_and_lease_prevent_new_shape(correction_ready, monkeypatch):
    manager, card, _, _, target, generation = correction_ready
    fence(correction_ready)
    before = (manager.root / i.RECORD).read_bytes()
    from runtime.writer_lock import WriterLock
    owner = WriterLock(str(manager.root / 'runtime-owner'))
    owner.acquire()
    try:
        with pytest.raises(i.InstallationError, match='UNBOUND_OLD_RUNTIME_OWNER_ACTIVE'):
            with c.leases(manager, card, retired=True):
                pass
    finally:
        owner.release()
    def active(*_a, **_k):
        raise i.InstallationError('SUCCESSOR_OLD_TASK_ACTIVE')
    monkeypatch.setattr(c.s, 'quiescent', active)
    with c.leases(manager, card, retired=True):
        with pytest.raises(i.InstallationError, match='SUCCESSOR_OLD_TASK_ACTIVE'):
            u.commit(manager, c.image(manager.read(), card, target, generation, {}), c.INTENTS[1])
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize('effect', ['store', 'material', 'legacy_material', 'receipt', 'envelope',
                                 'registry_hash', 'registry_receipt', 'registry_unknown', 'audit'])
def test_joint_no_effect_proof_rechecked_inside_writer(correction_ready, effect):
    manager, card, *_ = correction_ready
    before = (manager.root / i.RECORD).read_bytes()
    if effect == 'store':
        with Path(manager.read()['guard']['production']['path']).open('ab') as handle:
            handle.write(b'\n')
    elif effect in ('material', 'legacy_material'):
        root = i._roots(manager.read()['current']).data_root / 'canonical-main'
        root = root / ('ingestion/evidence' if effect == 'material' else 'evidence')
        (root / card['first_request']['request_fingerprint']).mkdir(parents=True)
    elif effect in ('receipt', 'envelope'):
        root = i._roots(manager.read()['current']).data_root / 'canonical-main/ingestion'
        root = root / ('receipts' if effect == 'receipt' else 'envelopes')
        root.mkdir(parents=True, exist_ok=True)
        envelope = {'source_content_hash': card['first_request']['request_fingerprint']}
        (root / 'ORPHAN.json').write_text(json.dumps({'envelope': envelope} if effect == 'receipt' else envelope))
    elif effect.startswith('registry_'):
        root = i._roots(manager.read()['current']).data_root / 'canonical-main/ingestion'
        root.mkdir(parents=True, exist_ok=True)
        row = ({'ingestion_id': 'ING-ORPHAN', 'status': 'NOT_COMMITTED',
                'source_content_hash': card['first_request']['request_fingerprint']}
               if effect == 'registry_hash' else
               {'ingestion_id': 'ING-ORPHAN', 'source_revision': card['first_request']['receipt_id']})
        with (root / 'registry.jsonl').open('ab') as handle:
            handle.write((('{unknown' if effect == 'registry_unknown' else json.dumps(row)) + '\n').encode())
    else:
        audit = i._roots(manager.read()['current']).runtime_root / 'gateway-audit/receipts.jsonl'
        with audit.open('ab') as handle:
            handle.write((json.dumps({'input_reference': 'receipt:' + card['first_request']['receipt_id']}) + '\n').encode())
    with synthetic_local_operator(manager, card), c.leases(manager, card, retired=False):
        with pytest.raises(i.InstallationError) as refusal:
            u.commit(manager, c.reservation(card), c.INTENTS[0])
        if effect.startswith('registry_'):
            assert refusal.value.code == ('UNBOUND_INGESTION_EFFECT_UNKNOWN' if effect == 'registry_unknown'
                                          else 'UNBOUND_INGESTION_EFFECT_PRESENT')
    assert (manager.root / i.RECORD).read_bytes() == before


@pytest.mark.parametrize('authority_padding', [0, 300 * 1024])
def test_corrected_first_write_finalization_and_two_distinct_ordinary_facts(correction_ready, monkeypatch, authority_padding):
    manager, card, gateway, canonical, target, generation = correction_ready
    card['authorization_ref'] += 'x' * authority_padding
    target.update(u.target_selection(card, generation['tasks']['gateway']['identity']))
    fence(correction_ready)
    corrected = bind(correction_ready, monkeypatch)
    if authority_padding:
        assert 256 * 1024 < len((manager.root / i.RECORD).read_bytes()) < i.MAX_CONTROL_RECORD_BYTES
        assert manager.read() == corrected
    # Model only the new native process becoming READ_READY. Product admission,
    # attempt, sole writer, Gateway, ingestion and finalization stay real.
    corrected = u.revised(corrected, stage='READ_READY')
    corrected['upgrade']['attempt'] = {'incarnation': 'e' * 32, 'number': 1, 'boot': 'boot-before'}
    plant(manager, corrected)
    u.admit(manager, card)
    old = card['source_record']['upgrade']['card']['first_request']
    with pytest.raises(i.InstallationError, match='UNBOUND_OLD_REQUEST_REVOKED'):
        c.reject_revoked_request(manager.read(), old['request_fingerprint'], old['receipt_id'])
    old_operation = card['source_record']['upgrade']['operation_id']
    before = (manager.root / i.RECORD).read_bytes()
    assert manager.block_writes(expected_rollout_operation_id=old_operation)['status'] == 'STALE_REQUEST_SCOPE'
    assert (manager.root / i.RECORD).read_bytes() == before
    first = gateway.submit_engineering_receipt(card['request'], transport='CLI')
    assert first['ingestion_status'] == 'ACCEPTED', first
    exact(gateway, first, canonical)
    assert u.finalize(manager, card)['status'] == 'UPGRADE_FINALIZED'
    assert u.terminal_history(manager, manager.read())['success']['receipt_id'] == card['first_request']['receipt_id']
    for task in ('ORDINARY-CORRECTED-ONE', 'ORDINARY-CORRECTED-TWO'):
        result = gateway.submit_engineering_receipt(make_receipt(gateway, task_id=task), transport='CLI')
        assert result['ingestion_status'] == 'ACCEPTED', result
        exact(gateway, result, canonical)
    assert u.finalize(manager, card)['status'] == 'ALREADY_FINALIZED'
    manager.block_writes()
    contained = (manager.root / i.RECORD).read_bytes()
    assert u.finalize(manager, card)['current_write_mode'] == 'WRITE_BLOCKED'
    assert (manager.root / i.RECORD).read_bytes() == contained


@pytest.mark.parametrize('template', [False, True])
@pytest.mark.parametrize('target_bytes', [375670, 1024 * 1024 - 32 * 1024, 1024 * 1024 + 1])
def test_capacity_preflight_uses_observed_proof_before_retirement(correction_ready, monkeypatch, template, target_bytes):
    manager, card, _, _, target, generation = correction_ready
    original = (manager.root / i.RECORD).read_bytes()
    encoded = lambda value: len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                           separators=(',', ':')).encode('utf-8')) + 1
    initial = c.image(c.reservation(card), card, target, generation, {})
    card['authorization_ref'] += 'x' * (target_bytes - encoded(initial))
    target.update(u.target_selection(card, generation['tasks']['gateway']['identity']))
    # Only the current native-process observation is synthetic. The card,
    # physical no-effect proof, semantic validation and capacity code stay real.
    monkeypatch.setattr(u, 'require_runtime', lambda *_a, **_k: None)
    if template:
        card.update(no_effect_proof=None, request_validation=None)
    if target_bytes <= i.MAX_CONTROL_RECORD_BYTES - 64 * 1024:
        result = c.preflight(manager, card, template=template)
        assert result['status'] == ('UNBOUND_PLAN_OBSERVED' if template else 'UNBOUND_PREFLIGHT_PASS')
        assert result['mutation_performed'] is False
        observed = dict(card, no_effect_proof=result['no_effect_proof'], request_validation=result['request_validation'])
        assert encoded(c.image(c.reservation(observed), observed, target, generation, {})) == target_bytes
    else:
        expected = ('SUCCESSOR_RECORD_TOO_LARGE' if target_bytes > i.MAX_CONTROL_RECORD_BYTES
                    else 'UPGRADE_CONTROL_CAPACITY_INSUFFICIENT')
        with pytest.raises(i.InstallationError, match=expected):
            c.preflight(manager, card, template=template)
    assert (manager.root / i.RECORD).read_bytes() == original


def test_forward_taxonomy_and_packaging_are_bound():
    root = Path(__file__).resolve().parents[2]
    directory = root / 'tests/fixtures/c4'
    overlay = json.loads((directory / 'unbound-first-request-forward-taxonomy-v1.json').read_bytes())
    assert overlay['predecessor']['sha256'] == hashlib.sha256(
        (directory / overlay['predecessor']['path']).read_bytes()).hexdigest()
    names = [member.name for member in i.RUNTIME_WRITE_INTENTS]
    assert names[:65] == overlay['base_members_in_order']
    assert names[65:67] == overlay['added_members'] == list(c.INTENTS)
    assert names[:67] == overlay['target_members_in_order']
    assert names[67:71] == ['V1_SETUP_WRITE_ESTABLISH', 'V2_SETUP_WRITE_PROMOTE_FULL',
                          'V2_SETUP_FORWARD_PREPARE', 'V2_SETUP_FORWARD_ADVANCE']
    normal = json.loads((directory / 'normal-v2-upgrade-forward-taxonomy-v1.json').read_bytes())
    assert names[71:73] == normal['added_members']
    assert names[:73] == normal['target_members_in_order']
    compat = json.loads((directory / 'normal-compat-bind-forward-taxonomy-v1.json').read_bytes())
    assert compat['predecessor']['sha256'] == hashlib.sha256(
        (directory / compat['predecessor']['path']).read_bytes()).hexdigest()
    assert names[:73] == compat['base_members_in_order']
    assert names[73:] == compat['added_members'] == ['V2_NORMAL_COMPAT_BIND']
    assert names == compat['target_members_in_order']
    assert overlay['target'] == dict(i.RUNTIME_TAXONOMY_TARGET,
                                    enum_members=67, production=64)


def test_real_request_binding_wins_before_correction(correction_ready, upgrade_ready):
    manager, card, gateway, canonical, *_ = correction_ready
    old_request = upgrade_ready[3]
    entered, release = threading.Event(), threading.Event()
    def old_writer():
        with i.finalization.lifetime(manager):
            record = manager.read()
            expected = record['upgrade']['card']['first_request']
            with i._gateway_attempt_scope(manager.read()['guard']['production']['path'],
                    {'audit_id': 'AUD-ISOLATED-CONCURRENT'},
                    expected['request_fingerprint'], expected['receipt_id']):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('isolated barrier timeout')
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(old_writer)
        try:
            assert entered.wait(10)
            assert manager.read()['upgrade']['first_write']['bound_attempt_id'] == 'AUD-ISOLATED-CONCURRENT'
            before = (manager.root / i.RECORD).read_bytes()
            with pytest.raises(i.InstallationError, match='FIRST_WRITE_ATTEMPT_ALREADY_BOUND'):
                with c.leases(manager, card, retired=False):
                    pytest.fail('correction crossed an active request lifetime')
            assert (manager.root / i.RECORD).read_bytes() == before
        finally:
            release.set()
        future.result(timeout=10)
    assert manager.read()['upgrade']['stage'] == 'ATTEMPT_BOUND'
    with pytest.raises(i.InstallationError):
        c.apply(manager, card)
    # No business effect was fabricated by the concurrency harness.
    assert not gateway.write_loop.store.by_receipt_id(card['first_request']['receipt_id'])


def test_two_corrections_have_one_linearization_winner(correction_ready):
    manager, card, *_ = correction_ready
    second = copy.deepcopy(card)
    second['nonce'] = '1' * 32
    start = threading.Barrier(2)
    def contender(candidate):
        start.wait(timeout=10)
        try:
            with synthetic_local_operator(manager, candidate), c.leases(manager, candidate, retired=False):
                u.commit(manager, c.reservation(candidate), c.INTENTS[0])
            return 'COMMITTED', u.operation(candidate)
        except i.InstallationError as exc:
            return exc.code, u.operation(candidate)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(contender, (card, second)))
    winners = [operation for outcome, operation in results if outcome == 'COMMITTED']
    assert len(winners) == 1, results
    assert manager.read()['pending']['id'] == winners[0]
    assert manager.read()['guard']['mode'] == 'WRITE_BLOCKED'
    assert manager.read()['upgrade']['first_write']['bound_attempt_id'] is None


# This child uses real OS locks, real proof scans and the sole product writer.
# Only OS/carrier observations and local Owner input are synthetic fixtures.
CRASH_CHILD = r'''
import json, os, sys, time
from pathlib import Path
from contextlib import nullcontext
sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]) / 'console')]
from console_runtime import installation as i, committed_upgrade as u, unbound_first_request as c
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.receipt_gateway import ReceiptGateway
payload = json.loads(Path(sys.argv[2]).read_text())
card, target, generation = payload['card'], payload['target'], payload['generation']
i.windows.current_sid = lambda: card['owner_sid']
i.windows.boot_identity = lambda: card['no_effect_proof']['boot']
i.windows.path_guard = lambda _root: nullcontext()
manager = i.Installation(card['control_root'], scheduler=object())
manager._carrier = lambda _selection: None
u.qualify = lambda *_a, **_k: None
u.require_runtime = lambda *_a, **_k: None
u.target_plan = lambda *_a: (target, generation, {})
c.s.quiescent = lambda *_a, **_k: None
roots = i._roots(card['source_record']['current'])
gateway = OrchestratorGateway(canonical_root_dir=str(roots.data_root / 'canonical-main'),
    run_dir_path=str(roots.runtime_root), readmodel_dir_path=payload['readmodel'],
    delegation_mode='CONFIRM_ON_HIGH_IMPACT', read_only=True)
receipts = ReceiptGateway(data_dir=gateway.data_dir, run_dir=gateway.run_dir,
    readmodel_dir=gateway.readmodel_dir, write_loop=None, policy=gateway.policy,
    audit=None, goal_ledger=gateway.goal_ledger, actor_registry=gateway.actors,
    actor_project_bindings=gateway.actor_project_bindings, config_root=gateway.config_root)
c.semantic_preflight = lambda _m, actual, _t: receipts.preflight(
    actual['request'], transport_actor=actual['sender']['actor_id'])
original = manager.save
def save(value, **kwargs):
    if sys.argv[4] == 'before': os._exit(97)
    original(value, **kwargs)
    os._exit(97)
manager.save = save
c._OWNER.set((manager.root.resolve(), u.operation(card), i._execution_identity(), time.monotonic()))
edge = int(sys.argv[3])
with c.leases(manager, card, retired=bool(edge)):
    after = c.reservation(card) if edge == 0 else c.image(manager.read(), card, target, generation, {})
    u.commit(manager, after, c.INTENTS[edge])
raise RuntimeError('crash point was not reached')
'''


@pytest.mark.parametrize('edge,cut', [(0, 'before'), (0, 'after'), (1, 'before'), (1, 'after')])
def test_real_process_exit_at_control_cuts_releases_leases(correction_ready, monkeypatch, tmp_path, edge, cut):
    manager, card, gateway, _, target, generation = correction_ready
    if edge:
        fence(correction_ready)
    before = (manager.root / i.RECORD).read_bytes()
    payload = tmp_path / 'isolated-crash-input.json'
    payload.write_text(json.dumps({'card': card, 'target': target, 'generation': generation,
                                  'readmodel': str(gateway.readmodel_dir)}))
    root = Path(__file__).resolve().parents[2]
    result = subprocess.run([sys.executable, '-I', '-B', '-c', CRASH_CHILD, str(root),
        str(payload), str(edge), cut], capture_output=True, text=True, timeout=30)
    assert result.returncode == 97, (result.stdout, result.stderr)
    if cut == 'before':
        assert (manager.root / i.RECORD).read_bytes() == before
    elif edge == 0:
        assert c.bridge(manager.read(), card)
    else:
        assert manager.read()['upgrade']['version'] == c.VERSION
    # Abrupt process death releases the actual lifetime/control/store/journal locks.
    # Exact durable readback determines continuation; no lock file is removed.
    if manager.read() == card['source_record']:
        fence(correction_ready)
    if c.bridge(manager.read(), card):
        bind(correction_ready, monkeypatch)
    bound = (manager.root / i.RECORD).read_bytes()
    with c.leases(manager, card, retired=True):
        assert manager.read()['upgrade']['operation_id'] == u.operation(card)
    assert (manager.root / i.RECORD).read_bytes() == bound


def test_exact_4b_reader_accepts_fence_and_refuses_new_shape(correction_ready, monkeypatch):
    import ast
    from types import ModuleType
    manager, card, *_ = correction_ready
    base = '4b6c0da34079d91af7f6263e43a6d03a13f01174'
    raw = subprocess.check_output(['git', 'show', base + ':console/console_runtime/installation.py'])
    old_upgrade = ModuleType('console_runtime._exact_4b_upgrade_reader')
    old_upgrade.__package__ = 'console_runtime'
    upgrade_source = subprocess.check_output(['git', 'show', base + ':console/console_runtime/committed_upgrade.py'])
    exec(compile(upgrade_source, 'exact_4b_committed_upgrade.py', 'exec'), vars(old_upgrade))
    parsed = ast.parse(raw)
    cls = next(node for node in parsed.body if isinstance(node, ast.ClassDef) and node.name == 'Installation')
    read = copy.deepcopy(next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == 'read'))
    read.name = 'exact_4b_read'
    functions = [copy.deepcopy(node) for node in parsed.body if isinstance(node, ast.FunctionDef)
                 and node.name in ('read_record', 'validate_control_record_structure')]
    namespace = dict(vars(i), upgrade=old_upgrade)
    exec(compile(ast.fix_missing_locations(ast.Module(body=functions + [read], type_ignores=[])),
                 'exact_4b_installation_reader.py', 'exec'), namespace)
    reserved = fence(correction_ready)
    assert namespace['exact_4b_read'](manager) == reserved
    corrected = bind(correction_ready, monkeypatch)
    with pytest.raises(i.InstallationError, match='UPGRADE_RECORD_INVALID'):
        namespace['exact_4b_read'](manager)
    assert manager.read() == corrected


@pytest.mark.parametrize('attack', [None, 'missing_attestation', 'generation', 'future'])
def test_native_semantic_and_generation_preflight(correction_ready, monkeypatch, attack):
    manager, card, _, _, target, generation = correction_ready
    target = copy.deepcopy(target)
    target['delegation_mode'] = 'CONFIRM_ON_HIGH_IMPACT'
    contract = generation['artifact_contract']
    card = copy.deepcopy(card)
    card['sender']['attestation'] = {'status': 'ATTESTED', 'protocol': i.generations.INGRESS_PROTOCOL,
        'carrier_generation': contract['generation_id'],
        'runtime_manifest_sha256': target['artifact']['manifest_sha256'],
        'source_commit': contract['source']['commit'], 'source_tree': contract['source']['tree'],
        'application_identity_sha256': contract['application_identity_sha256']}
    # Artifact disk verification is an explicit carrier fixture substitution.
    # The read-only Gateway and generation ingress classifier are both real.
    monkeypatch.setattr(i.artifacts, 'verify_directory', lambda *_a, **_k:
                        {'production_generation_contract': contract})
    if attack == 'missing_attestation': card['sender']['attestation'] = None
    elif attack == 'generation': card['sender']['attestation']['carrier_generation'] = '0' * 64
    elif attack == 'future': card['request']['extensions']['observation']['observed_at'] = '2100-01-01T00:00:00Z'
    before = (manager.root / i.RECORD).read_bytes()
    if attack:
        with pytest.raises(i.InstallationError) as refusal:
            REAL_SEMANTIC_PREFLIGHT(manager, card, target)
        assert refusal.value.code == {'missing_attestation': 'CARRIER_ATTESTATION_MISSING',
            'generation': 'CARRIER_GENERATION_MISMATCH', 'future': 'UNBOUND_FUTURE_OBSERVATION'}[attack]
    else:
        result = REAL_SEMANTIC_PREFLIGHT(manager, card, target)
        assert result == card['request_validation']
        assert result['network_authentication_verified'] is False
    assert (manager.root / i.RECORD).read_bytes() == before
