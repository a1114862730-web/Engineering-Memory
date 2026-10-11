"""Pure preparation checks share submission semantics, never request authority."""
import hashlib
from pathlib import Path

import pytest
from test_receipt_gateway import receipt_world, make_receipt
from console_runtime.receipt_schema import ReceiptValidationError


def tree(root):
    # SQLite read connection teardown may remove empty WAL/SHM auxiliaries.
    # Main database, journals, evidence, audit and all product records stay bound.
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path(root).rglob('*') if p.is_file() and not p.name.endswith(('-wal', '-shm'))}


def prepare(world):
    gateway = world['gateway']
    gateway.bind_actor_project('WEB_CHATGPT', 'project:sandbox-alpha')
    return gateway.receipts


def test_prepare_and_submit_use_same_missing_observation_rule(receipt_world):
    gateway = receipt_world['gateway']
    receipts = prepare(receipt_world)
    request = make_receipt(gateway, receipt_type='VERIFICATION')
    before = tree(receipt_world['root'].parent)
    with pytest.raises(ReceiptValidationError, match='observation') as error:
        receipts.preflight(request, transport_actor='WEB_CHATGPT')
    assert error.value.code == 'OBSERVATION_REQUIRED'
    assert tree(receipt_world['root'].parent) == before
    result = gateway.submit_engineering_receipt(request, transport='CLI')
    assert result['reason_code'] == error.value.code
    assert tree(receipt_world['root'].parent) == before


def test_complete_preflight_is_zero_effect_and_binds_exact_input(receipt_world):
    gateway = receipt_world['gateway']
    receipts = prepare(receipt_world)
    request = make_receipt(gateway, receipt_type='VERIFICATION', extensions={'observation': {
        'observed_at': '2026-09-30T15:42:54Z', 'target': 'isolated preparation', 'target_revision': None}})
    before = tree(receipt_world['root'].parent)
    result = receipts.preflight(request, transport_actor='WEB_CHATGPT')
    assert result['status'] == 'RECEIPT_PREFLIGHT_PASS'
    assert result['authority_issued'] is False
    assert result['network_authentication_verified'] is False
    assert tree(receipt_world['root'].parent) == before
    changed = dict(request, task_id='different-exact-input')
    assert receipts.preflight(changed, transport_actor='WEB_CHATGPT')['request_fingerprint'] != result['request_fingerprint']


def test_preflight_catches_current_manual_promotion_requirement(receipt_world):
    receipts = prepare(receipt_world)
    receipts.policy.delegation_mode = 'MANUAL'
    before = tree(receipt_world['root'].parent)
    with pytest.raises(ReceiptValidationError) as refusal:
        receipts.preflight(make_receipt(receipt_world['gateway']), transport_actor='WEB_CHATGPT')
    assert refusal.value.code == 'POLICY_REQUIRE_CONFIRMATION'
    assert tree(receipt_world['root'].parent) == before


@pytest.mark.parametrize('attack', ['actor', 'baseline', 'sender', 'git', 'secret'])
def test_current_semantic_rejections_are_zero_effect(receipt_world, attack):
    gateway = receipt_world['gateway']
    receipts = prepare(receipt_world)
    request = make_receipt(gateway)
    sender = 'WEB_CHATGPT'
    if attack == 'actor': request['actor'] = 'UNREGISTERED_FIXTURE'
    elif attack == 'baseline': request['baseline'] = {'revision': 'journal:' + '0' * 64}
    elif attack == 'sender': sender = None
    elif attack == 'git': request['git'] = {'before': None, 'after': {'head': '0' * 40}}
    else: request['facts'] = [{'detail': 'Bearer fixture-secret-not-real-00000000000'}]
    before = tree(receipt_world['root'].parent)
    with pytest.raises(ReceiptValidationError):
        receipts.preflight(request, transport_actor=sender)
    assert tree(receipt_world['root'].parent) == before
