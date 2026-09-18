"""Owned loopback reliability trials; at most two concurrent requests.

Each tmp_path is disposable task-owned data; never discover a running service.
The server fixture binds port 0 on 127.0.0.1, joins only its own server thread.
"""
import asyncio
import json
import os
import threading
import time
from copy import deepcopy

import anyio
import pytest

from test_gateway_responsiveness import gateway_server, call, wait_until, PROJECT
from console_runtime.receipt_producer import ReceiptInputCompiler
from ingestion.pipeline import IngestionPipeline


@pytest.fixture(autouse=True)
def isolated_installation_locator(tmp_path, monkeypatch):
    # Only redirect the installation locator to this owned fixture. The real
    # candidate_mutation_context still proves that the store is under TEMP,
    # rejects aliases and enforces every production gate if a record exists.
    from console_runtime import installation
    monkeypatch.setattr(installation, "default_control_root",
                        lambda: tmp_path / "no-installed-product")

def source(key="operation-fixture-0001"):
    return {
        "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
        "project_id": PROJECT, "goal_id": "GOAL-CONVERGENCE",
        "task_id": "TASK-CONVERGENCE", "executor": {
            "actor": "WEB_CHATGPT", "actor_role": "ORCHESTRATOR"},
        "receipt_type": "CONSTRUCTION", "outcome": {
            "result": "PASS", "resulting_state": {"status": "VERIFIED"}},
        "facts": [{"fact": "Synthetic local reliability result"}],
        "decisions": [], "friction": [], "verification": [
            {"check": "owned fixture", "result": "PASS"}],
        "unresolved": [], "next_actions": [{"action": "INDEPENDENT_REVIEW"}],
        "constraints": [], "evidence": [], "git_evidence_mode": "NOT_APPLICABLE",
        "submission_key": key,
    }


def body(result):
    assert not result.isError, result
    return result.structuredContent


def declare(tmp_path):
    print(json.dumps({"fixture_root": str(tmp_path), "owner_pid": os.getpid(),
        "max_concurrent_requests": 2, "trial_timeout_seconds": 45,
        "cleanup_scope": str(tmp_path), "network": "OWNED_LOOPBACK_EPHEMERAL_PORT"}))


@pytest.mark.parametrize('fault', ['before-lock', 'constructor', 'acquire-metadata', 'ledger-acquire-metadata', 'ledger-open', 'connection-close', 'normal'])
def test_operation_lock_cleanup_preserves_exception_and_ownership(tmp_path, monkeypatch, fault):
    from console_runtime import submission_identity as identity
    declare(tmp_path)
    marker = RuntimeError('owned fixture early failure')
    locks = []
    setup_locks = []
    original_lock = identity.WriterLock

    class ObservedLock(original_lock):
        def __init__(self, *args, **kwargs):
            if fault == 'constructor':
                raise marker
            super().__init__(*args, **kwargs)
            self.releases = 0
            if os.path.basename(self.data_dir) == 'initialize':
                setup_locks.append(self)
            else:
                locks.append(self)

        def _write_meta(self, value):
            super()._write_meta(value)
            if (fault == 'acquire-metadata' and os.path.basename(self.data_dir) != 'initialize'
                    or fault == 'ledger-acquire-metadata' and os.path.basename(self.data_dir) == 'initialize'):
                assert self.held
                raise marker

        def release(self):
            assert self.held
            self.releases += 1
            super().release()

    monkeypatch.setattr(identity, 'WriterLock', ObservedLock)
    with gateway_server(tmp_path) as (_endpoint, gateway, _mcp, _root):
        def fail(*_args, **_kwargs):
            raise marker

        if fault == 'before-lock':
            monkeypatch.setattr(gateway.receipts, '_bind_policy_actor', fail)
        if fault == 'ledger-open':
            monkeypatch.setattr(identity.OperationLedger, 'open', fail)
        if fault == 'connection-close':
            open_ledger = identity.OperationLedger.open

            class CloseFailure:
                def __init__(self, connection):
                    self.connection = connection

                def execute(self, *args):
                    return self.connection.execute(*args)

                def close(self):
                    self.connection.close()
                    raise marker

            monkeypatch.setattr(identity.OperationLedger, 'open',
                                lambda ledger: CloseFailure(open_ledger(ledger)))
        submit = gateway.submit_engineering_receipt

        def submit_while_owned(*args, **kwargs):
            assert locks[-1].held and locks[-1].releases == 0
            return submit(*args, **kwargs)

        monkeypatch.setattr(gateway, 'submit_engineering_receipt', submit_while_owned)

        def invoke():
            return identity.submit_keyed(gateway, source(), transport='MCP',
                transport_actor='WEB_CHATGPT', compiler=ReceiptInputCompiler(gateway))

        if fault == 'normal':
            assert invoke()['ingestion_status'] == 'ACCEPTED'
        else:
            with pytest.raises(RuntimeError) as raised:
                invoke()
            assert raised.value is marker
        if fault in ('before-lock', 'constructor'):
            assert locks == []
        else:
            assert len(locks) == 1 and not locks[0].held and locks[0].releases == 1
        assert all(not lock.held and lock.releases == 1 for lock in setup_locks)


def test_commit_lost_response_replays_real_producer_without_compile(tmp_path, monkeypatch):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        print(json.dumps({"endpoint": endpoint, "fixture": str(root)}))
        original = gateway.submit_engineering_receipt
        committed = {}

        def lose_response(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result["ingestion_status"] == "ACCEPTED", result
            committed.update(result)
            raise OSError("fixture lost committed response")

        monkeypatch.setattr(gateway, "submit_engineering_receipt", lose_response)

        async def scenario():
            with anyio.fail_after(45):
                first = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source()}))
                assert first["canonical_effect"] == "UNKNOWN_REQUIRES_RECONCILIATION"
                monkeypatch.setattr(gateway, "submit_engineering_receipt", original)
                later = source('intervening-operation-0002')
                later['task_id'] = 'TASK-INTERVENING-COMMIT'
                advanced = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": later}))
                assert advanced['ingestion_status'] == 'ACCEPTED', advanced
                assert advanced['canonical_revision'] != committed['canonical_revision']
                before = (root / "canonical" / "events.jsonl").read_bytes()
                count = len(gateway.read_candidate_store().all())
                monkeypatch.setattr(ReceiptInputCompiler, "_compile", lambda *_: pytest.fail("replay recompiled"))
                retry = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source()}))
                assert retry["ingestion_status"] == "ACCEPTED", retry
                assert retry["receipt_id"] == committed["receipt_id"]
                assert retry["candidate_id"] == committed["candidate_id"]
                assert retry["canonical_revision"] == committed["canonical_revision"]
                assert (root / "canonical" / "events.jsonl").read_bytes() == before
                assert len(gateway.read_candidate_store().all()) == count
        anyio.run(scenario)


@pytest.mark.parametrize("mutation", ["facts", "baseline_starting_state", "git_evidence_mode"])
def test_key_binds_user_intent_and_preconditions(tmp_path, mutation):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            first = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source()}))
            assert first["ingestion_status"] == "ACCEPTED", first
            changed = source()
            changed[mutation] = ({"expected": "different"} if mutation == "baseline_starting_state"
                                 else "CURRENT_PROJECT_STATE" if mutation == "git_evidence_mode"
                                 else [{"fact": "changed business intent"}])
            retry = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": changed}))
            assert retry["reason_code"] == "IDEMPOTENCY_KEY_PAYLOAD_MISMATCH", retry
        anyio.run(scenario)


@pytest.mark.parametrize("fault", ["missing", "corrupt", "empty", "truncated", "stale"])
def test_ledger_fault_recovers_only_committed_evidence(tmp_path, fault):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            before_db = None
            if fault == "stale":
                initial = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source("earlier-operation-0001")}))
                assert initial["ingestion_status"] == "ACCEPTED", initial
                before_db = (root / "run" / "producer-operations.sqlite3").read_bytes()
            first = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source()}))
            assert first["ingestion_status"] == "ACCEPTED", first
            journal = (root / "canonical" / "events.jsonl").read_bytes()
            db = root / "run" / "producer-operations.sqlite3"
            if fault == "truncated":
                db.write_bytes(db.read_bytes()[:100])
            elif fault == "missing":
                db.rename(db.with_suffix(".held"))
            else:
                db.write_bytes(before_db if fault == "stale" else b"broken fixture database" if fault == "corrupt" else b"")
            retry = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source()}))
            assert retry["ingestion_status"] == "ACCEPTED", retry
            assert retry["candidate_id"] == first["candidate_id"]
            assert (root / "canonical" / "events.jsonl").read_bytes() == journal
        anyio.run(scenario)


@pytest.mark.parametrize("read_tool,args", [
    ("emh_actor_context", {}),
    ("emh_inspect", {"kind": "exact_lookup", "identifier": "TASK-CONVERGENCE", "project_id": PROJECT}),
    ("emh_recall", {"query": "current status", "intent": "CURRENT_CONTEXT", "project_id": PROJECT}),
])
def test_real_read_completes_while_commit_is_held(tmp_path, monkeypatch, read_tool, args):
    declare(tmp_path)
    entered, release = threading.Event(), threading.Event()
    original = IngestionPipeline._open_write_engine
    def hold(pipeline):
        result = original(pipeline)
        entered.set()
        assert release.wait(20), "fixture hold exceeded bound"
        return result
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            seed = body(await call(endpoint, "emh_submit_engineering_receipt", {"receipt": source("read-seed-operation")}))
            assert seed["ingestion_status"] == "ACCEPTED", seed
            revision = seed["canonical_revision"]
            monkeypatch.setattr(IngestionPipeline, "_open_write_engine", hold)
            held = source('held-write-operation')
            held['task_id'] = 'TASK-HELD-INDEPENDENT'
            write = asyncio.create_task(call(endpoint, "emh_submit_engineering_receipt", {"receipt": held}))
            try:
                await wait_until(entered.is_set, seconds=15)
                started = time.perf_counter()
                answer = body(await call(endpoint, read_tool, args))
                elapsed = time.perf_counter() - started
                assert answer["status"] == "OK", answer
                assert elapsed <= 2, elapsed
                assert not write.done()
                if read_tool != "emh_actor_context":
                    assert answer["canonical_revision"] == revision
                if read_tool == 'emh_inspect':
                    assert answer['result']['match_status'] == 'FOUND', answer
                    assert answer['result']['target']['receipt_id'] == seed['receipt_id']
                    assert answer['result']['target']['candidate_id'] == seed['candidate_id']
            finally:
                release.set()
                result = body(await write)
                assert result["ingestion_status"] == "ACCEPTED", result
        anyio.run(scenario)

@pytest.mark.parametrize('fault', ['pause', 'lost-commit', 'before-commit'])
def test_owned_process_lifetime_fences_and_recovers(tmp_path, fault):
    """Two real MCP servers share only this fixture; no lease takeover."""
    import subprocess
    import sys
    from pathlib import Path
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        info = root / 'worker-info.json'
        script = Path(__file__).resolve().parents[2] / 'tools/timeout_replay_lab.py'
        with (root / 'worker.log').open('w', encoding='utf-8') as output:
            process = subprocess.Popen([sys.executable, '-B', str(script), 'worker',
                '--root', str(root), '--fault', fault, '--info', str(info)],
                stdout=output, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            async def scenario():
                with anyio.fail_after(60):
                    await wait_until(lambda: info.exists() or process.poll() is not None, seconds=15)
                    assert info.exists(), (root / 'worker.log').read_text()
                    instance = json.loads(info.read_text())
                    assert process.pid in (instance['pid'], instance['parent_pid'])
                    assert instance['fixture_root'] == str(root.resolve())
                    assert instance['endpoint'].startswith('http://127.0.0.1:')
                    print(json.dumps(instance))
                    request = asyncio.create_task(call(instance['endpoint'],
                        'emh_submit_engineering_receipt', {'receipt': source()}))
                    if fault == 'pause':
                        await wait_until(lambda: (root / 'worker-paused').exists(), seconds=20)
                        journal = (root / 'canonical/events.jsonl').read_bytes()
                        denied = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
                        assert denied['reason_code'] == 'SUBMISSION_IN_PROGRESS', denied
                        assert (root / 'canonical/events.jsonl').read_bytes() == journal
                        (root / 'worker-release').write_text('release owned old owner')
                        committed = body(await request)
                        assert committed['ingestion_status'] == 'ACCEPTED', committed
                    else:
                        with pytest.raises(Exception):
                            await request
                        await wait_until(lambda: process.poll() is not None, seconds=10)
                        assert process.returncode == (90 if fault == 'before-commit' else 91)
                        if fault == 'before-commit':
                            assert len(gateway.read_candidate_store().all()) == 0
                            committed = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
                            assert committed['ingestion_status'] == 'ACCEPTED', committed
                        else:
                            committed = json.loads((root / 'worker-committed.json').read_text())
                    before = (root / 'canonical/events.jsonl').read_bytes()
                    retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
                    assert retry['ingestion_status'] == 'ACCEPTED', retry
                    assert retry['candidate_id'] == committed['candidate_id']
                    assert retry['receipt_id'] == committed['receipt_id']
                    assert (root / 'canonical/events.jsonl').read_bytes() == before
            try:
                anyio.run(scenario)
            finally:
                (root / 'worker-release').write_text('release owned worker in cleanup')
                (root / 'worker-stop').write_text('stop owned worker in cleanup')
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.terminate()  # This exact Popen child only, never process discovery.
                    process.wait(timeout=5)
                    pytest.fail('owned worker required bounded termination')


def test_completed_replay_rechecks_access_and_rejects_machine_identity(tmp_path):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert first['ingestion_status'] == 'ACCEPTED', first
            candidate = gateway.read_candidate_store().get(first['candidate_id'])
            compiled = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
            forged = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': compiled}))
            assert forged['reason_code'] == 'PRODUCER_OPERATION_MACHINE_OWNED', forged
            gateway.actor_project_bindings.unbind('WEB_CHATGPT', PROJECT)
            denied = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert denied.get('reason_code') == 'ACTOR_NOT_BOUND' or denied.get('status') == 'ACTOR_NOT_BOUND', denied
        anyio.run(scenario)


def test_prepared_candidate_is_never_a_commit_ack(tmp_path, monkeypatch):
    declare(tmp_path)
    from console_runtime.write_loop import WriteLoop
    original = WriteLoop.approve
    def unavailable(*args, **kwargs):
        raise OSError('owned fixture before any canonical commit')
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        monkeypatch.setattr(WriteLoop, 'approve', unavailable)
        async def scenario():
            before = (root / 'canonical/events.jsonl').read_bytes()
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert first['ingestion_status'] != 'ACCEPTED', first
            monkeypatch.setattr(WriteLoop, 'approve', original)
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert retry['ingestion_status'] != 'ACCEPTED', retry
            assert retry['canonical_effect'] != 'CANONICAL_COMMITTED', retry
            assert (root / 'canonical/events.jsonl').read_bytes() == before
            assert len(gateway.read_candidate_store().all()) == 1
        anyio.run(scenario)


def test_unkeyed_producer_does_not_claim_logical_retry_guarantee(tmp_path):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            payload = source()
            payload.pop('submission_key')
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            second = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            assert first['ingestion_status'] == second['ingestion_status'] == 'ACCEPTED'
            assert first['receipt_id'] != second['receipt_id']
            assert first['candidate_id'] != second['candidate_id']
        anyio.run(scenario)

@pytest.mark.parametrize('fault', ['telemetry', 'serialization'])
def test_response_encoding_does_not_change_committed_identity(tmp_path, monkeypatch, fault):
    from console_runtime import submission_identity
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        if fault == 'telemetry':
            monkeypatch.setenv('EMH_PIPELINE_TELEMETRY', '1')
        original = submission_identity._encode_outcome
        if fault == 'serialization':
            def fail(_):
                raise TypeError('owned fixture encoding failure after commit')
            monkeypatch.setattr(submission_identity, '_encode_outcome', fail)
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            if fault == 'serialization':
                assert first['reason_code'] == 'SUBMISSION_RESPONSE_NOT_SERIALIZABLE', first
            else:
                assert first['ingestion_status'] == 'ACCEPTED', first
                assert 'telemetry' in first
            before = (root / 'canonical/events.jsonl').read_bytes()
            assert len(gateway.read_candidate_store().all()) == 1
            monkeypatch.setattr(submission_identity, '_encode_outcome', original)
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert retry['ingestion_status'] == 'ACCEPTED', retry
            assert (root / 'canonical/events.jsonl').read_bytes() == before
            assert len(gateway.read_candidate_store().all()) == 1
        anyio.run(scenario)


def test_commit_survives_candidate_status_update_failure(tmp_path, monkeypatch):
    declare(tmp_path)
    from console_runtime.candidate_store import CandidateStore
    original = CandidateStore.update
    def fail(store, *args, **kwargs):
        if kwargs.get('status') == 'APPROVED':
            raise OSError('owned fixture interrupted before candidate status publication')
        return original(store, *args, **kwargs)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        monkeypatch.setattr(CandidateStore, 'update', fail)
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert first['ingestion_status'] != 'ACCEPTED', first
            candidates = gateway.read_candidate_store().all()
            assert len(candidates) == 1 and candidates[0]['status'] != 'APPROVED'
            journal = (root / 'canonical/events.jsonl').read_bytes()
            monkeypatch.setattr(CandidateStore, 'update', original)
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert retry['ingestion_status'] == 'ACCEPTED', retry
            assert retry['candidate_id'] == candidates[0]['candidate_id']
            assert (root / 'canonical/events.jsonl').read_bytes() == journal
        anyio.run(scenario)


def test_actor_and_project_namespace_do_not_expose_another_operation(tmp_path):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        gateway.actors.register('CODEX', credential='synthetic-second-principal')
        gateway.bind_actor_project('CODEX', PROJECT)
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert first['ingestion_status'] == 'ACCEPTED', first
            second = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()},
                credential='synthetic-second-principal'))
            assert second['ingestion_status'] == 'ACCEPTED', second
            assert second['candidate_id'] != first['candidate_id']
            assert second['receipt_id'] != first['receipt_id']
            foreign = source()
            foreign['project_id'] = 'project:sandbox-beta'
            denied = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': foreign}))
            assert denied.get('candidate_id') is None and denied.get('receipt_id') is None
            assert denied.get('status') == 'ACTOR_NOT_BOUND' or denied.get('reason_code') == 'ACTOR_NOT_BOUND'
        anyio.run(scenario)


def test_postcommit_readback_failure_is_unknown_and_replayable(tmp_path, monkeypatch):
    declare(tmp_path)
    from console_runtime.receipt_gateway import ReceiptGateway
    original = ReceiptGateway._committed_snapshot
    def fail(*args):
        raise ValueError('owned fixture unavailable postcommit readback')
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        monkeypatch.setattr(ReceiptGateway, '_committed_snapshot', fail)
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert first['canonical_effect'] == 'UNKNOWN_REQUIRES_RECONCILIATION', first
            before = (root / 'canonical/events.jsonl').read_bytes()
            monkeypatch.setattr(ReceiptGateway, '_committed_snapshot', original)
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert retry['ingestion_status'] == 'ACCEPTED', retry
            assert retry['candidate_id'] == first['candidate_id']
            assert (root / 'canonical/events.jsonl').read_bytes() == before
        anyio.run(scenario)

@pytest.mark.parametrize('fault', ['invalid_report', 'sensitive_input'])
def test_recovery_evidence_and_sensitive_payload_fail_closed(tmp_path, monkeypatch, fault):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            payload = source()
            if fault == 'sensitive_input':
                canary = 'sk-fixture-' + 'Q7x9' * 10
                payload['facts'] = [{'api_key': canary}]
                rejected = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
                assert rejected['reason_code'] == 'SECRET_BLOCKED', rejected
                assert len(gateway.read_candidate_store().all()) == 0
                for path in root.rglob('*'):
                    if path.is_file():
                        assert canary.encode() not in path.read_bytes()
                return
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            assert first['ingestion_status'] == 'ACCEPTED', first
            candidate = gateway.read_candidate_store().get(first['candidate_id'])
            ingestion_id = candidate['intake_source']['fetch']['ingestion_id']
            report = root / 'canonical/ingestion/ingestion/receipts' / (ingestion_id + '.json')
            assert report.is_file()
            report.write_text('{ invalid owned report', encoding='utf-8')
            before = (root / 'canonical/events.jsonl').read_bytes()
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            assert retry['reason_code'] == 'SUBMISSION_RECOVERY_EVIDENCE_INVALID', retry
            assert retry['canonical_effect'] == 'UNKNOWN_REQUIRES_RECONCILIATION'
            assert (root / 'canonical/events.jsonl').read_bytes() == before
        anyio.run(scenario)


def test_valid_but_misbound_ledger_row_is_not_commit_authority(tmp_path):
    import sqlite3
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            second = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source('separate-operation-0002')}))
            assert first['ingestion_status'] == second['ingestion_status'] == 'ACCEPTED'
            db = root / 'run/producer-operations.sqlite3'
            with sqlite3.connect(db) as conn:
                rows = conn.execute('SELECT identity,receipt,outcome FROM operations ORDER BY rowid').fetchall()
                assert len(rows) == 2
                conn.execute('UPDATE operations SET receipt=?,outcome=? WHERE identity=?',
                    (rows[1][1], rows[1][2], rows[0][0]))
            before = (root / 'canonical/events.jsonl').read_bytes()
            answer = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source()}))
            assert answer['reason_code'] == 'SUBMISSION_LEDGER_BINDING_INVALID', answer
            assert answer['canonical_effect'] == 'UNKNOWN_REQUIRES_RECONCILIATION'
            assert (root / 'canonical/events.jsonl').read_bytes() == before
        anyio.run(scenario)


def test_same_input_with_normalized_role_replays(tmp_path):
    declare(tmp_path)
    with gateway_server(tmp_path) as (endpoint, gateway, _mcp, root):
        async def scenario():
            payload = source()
            payload['executor']['actor_role'] = 'orchestrator'
            first = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            assert first['ingestion_status'] == 'ACCEPTED', first
            retry = body(await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload}))
            assert retry['ingestion_status'] == 'ACCEPTED', retry
            assert retry['candidate_id'] == first['candidate_id']
        anyio.run(scenario)
