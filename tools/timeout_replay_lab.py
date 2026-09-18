"""Bounded, owned-loopback reliability and timing lab. No installed stores.

All commands require an explicit new or existing fixture under the process TEMP.
No network except the ephemeral loopback listener created here. No cleanup of
anything outside the supplied fixture; failed trials remain as evidence.
"""
import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import sys
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
CODE_ROOT = (Path(sys.argv[sys.argv.index('--source-tree') + 1]).resolve()
             if '--source-tree' in sys.argv else ROOT)
for item in (CODE_ROOT, CODE_ROOT / 'console', CODE_ROOT / 'tests/runtime', CODE_ROOT / 'tests/mcp'):
    sys.path.insert(0, str(item))


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def owned(root):
    import tempfile
    root = Path(root).resolve()
    root.relative_to(Path(tempfile.gettempdir()).resolve())
    if root.exists():
        # Existing roots must carry the synthetic world's explicit identity,
        # not merely happen to be located beneath a temporary directory.
        assert (root / 'identity.json').is_file(), 'SYNTHETIC_FIXTURE_IDENTITY_REQUIRED'
    from console_runtime import installation
    installation.default_control_root = lambda: root / 'private-uninstalled-control'
    return root


def source(index=0):
    return {
        'producer_input_version': 'EMH_RECEIPT_PRODUCER_INPUT_V1',
        'project_id': 'project:sandbox-alpha', 'goal_id': 'GOAL-CONVERGENCE-LAB',
        'task_id': 'TASK-LAB-%04d' % index,
        'executor': {'actor': 'WEB_CHATGPT', 'actor_role': 'ORCHESTRATOR'},
        'receipt_type': 'CONSTRUCTION',
        'outcome': {'result': 'PASS', 'resulting_state': {'status': 'SYNTHETIC_VERIFIED'}},
        'facts': [{'fact': 'Owned synthetic reliability sample %d' % index}],
        'decisions': [], 'friction': [], 'verification': [{'check': 'fixture', 'result': 'PASS'}],
        'unresolved': [], 'next_actions': [], 'constraints': ['SYNTHETIC_ONLY'],
        'evidence': [], 'git_evidence_mode': 'NOT_APPLICABLE',
        'submission_key': 'synthetic-lab-operation-%04d' % index}


@contextmanager
def server(root, *, restore=True):
    import uvicorn
    from console_runtime import mcp_server
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    port = listener.getsockname()[1]
    mcp, gateway = mcp_server.build_mcp_server(
        canonical_root_dir=str(root / 'canonical'), run_dir_path=str(root / 'run'),
        readmodel_dir_path=str(root / 'readmodel'), projection_restore_enabled=restore, port=port)
    running = uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(),
        log_config=None, log_level='critical', access_log=False))
    thread = threading.Thread(target=running.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not running.started and time.monotonic() < deadline:
            time.sleep(.02)
        assert running.started, 'OWNED_SERVER_START_TIMEOUT'
        yield 'http://127.0.0.1:%d/mcp' % port, gateway
    finally:
        running.should_exit = True
        thread.join(10)
        listener.close()
        assert not thread.is_alive(), 'OWNED_SERVER_STOP_TIMEOUT'


def worker(root, fault, info):
    from console_runtime.orchestrator import OrchestratorGateway
    from ingestion.pipeline import IngestionPipeline
    if fault in ('lost-commit', 'before-commit'):
        original = OrchestratorGateway.submit_engineering_receipt
        def submit(self, *args, **kwargs):
            if fault == 'before-commit':
                os._exit(90)  # Compiled operation durable, no Gateway side effect.
            result = original(self, *args, **kwargs)
            assert result['ingestion_status'] == 'ACCEPTED', result
            (root / 'worker-committed.json').write_text(json.dumps(result), encoding='utf-8')
            os._exit(91)  # Only this lab-owned subprocess, after real commit.
        OrchestratorGateway.submit_engineering_receipt = submit
    elif fault == 'pause':
        original = IngestionPipeline._open_write_engine
        def hold(self):
            value = original(self)
            (root / 'worker-paused').write_text(str(os.getpid()), encoding='ascii')
            deadline = time.monotonic() + 30
            while not (root / 'worker-release').exists():
                if time.monotonic() > deadline:
                    value[0].close()
                    raise RuntimeError('OWNED_PAUSE_TIMEOUT')
                time.sleep(.02)
            return value
        IngestionPipeline._open_write_engine = hold
    with server(root) as (endpoint, _gateway):
        Path(info).write_text(json.dumps({'endpoint': endpoint, 'pid': os.getpid(), 'parent_pid': os.getppid(),
            'fixture_root': str(root), 'max_requests': 2, 'timeout': 60}), encoding='utf-8')
        deadline = time.monotonic() + 60
        while not (root / 'worker-stop').exists() and time.monotonic() < deadline:
            time.sleep(.05)


def seed(root):
    from tools.sqlite_restore_lab import freeze_seed, grow_seed, gateway_for, receipt_for, manifest
    from console_runtime.candidate_store import CandidateStore, _store_record_digest
    from ingestion.projection_restore import restore_mode
    from runtime.jcs import canonical_json
    assert not root.exists(), 'SEED_MUST_BE_NEW'
    freeze_seed(root)
    gateway = gateway_for(root)
    gateway.actors.register('WEB_CHATGPT', credential='synthetic-responsiveness-credential')
    gateway.bind_actor_project('WEB_CHATGPT', 'project:sandbox-alpha')
    # Preserve real lifecycle records from real Receipt -> Pipeline commits.
    # 211 operations x final four lifecycle snapshots = 844 historical rows.
    histories = {}
    original = CandidateStore._write_append
    def capture(store, payload):
        original(store, payload)
        for line in payload.splitlines():
            record = json.loads(line)
            record.pop('_candidate_store_record', None)
            histories.setdefault(record['candidate_id'], []).append(record)
    CandidateStore._write_append = capture
    started = time.perf_counter()
    try:
        with restore_mode(True):
            for index in range(211):
                receipt = receipt_for('SYNTHETIC-HISTORY-%04d' % index)
                receipt['facts'] = [{'fact': ('Fixture %d check %d: verify deterministic '
                    'journal checkpoint linkage, candidate revision consistency, source byte '
                    'hash and declared room membership before reporting a durable outcome.') % (index, check),
                    'component': ['producer', 'gateway', 'journal', 'projection'][check % 4],
                    'expected': 'CONSISTENT', 'observed': 'CONSISTENT'} for check in range(72)]
                result = gateway.submit_engineering_receipt(receipt, transport='CLI')
                assert result['ingestion_status'] == 'ACCEPTED', result
                if index % 20 == 0:
                    emit({'seed_commits': index + 1, 'elapsed_s': time.perf_counter() - started})
    finally:
        CandidateStore._write_append = original
    records = []
    for key in sorted(histories):
        chain = histories[key]
        assert len(chain) >= 4, len(chain)
        records.extend(chain[-4:])
    previous = None
    with gateway.candidate_store_path.open('wb') as handle:
        for sequence, record in enumerate(records, 1):
            digest = _store_record_digest(record, sequence, previous)
            record['_candidate_store_record'] = {'version': 'EMH_CANDIDATE_STORE_RECORD_V2',
                'sequence': sequence, 'previous_record_digest': previous, 'record_digest': digest}
            handle.write((canonical_json(record) + '\n').encode())
            previous = digest
        handle.flush()
        os.fsync(handle.fileno())
    assert len(gateway.read_candidate_store().all()) == 211
    grow_seed(root, 2117)
    # Fresh commitment proves this synthetic history; no production switch.
    from tools.sqlite_restore_lab import bind_seed_commitment, prepare_world
    bind_seed_commitment(root)
    prepare_world(root)
    facts = {'candidate_records': len(records), 'unique_candidates': len(histories),
        'candidate_bytes': gateway.candidate_store_path.stat().st_size,
        'journal_events': sum(1 for _ in (root / 'canonical/events.jsonl').open('rb')),
        'journal_bytes': (root / 'canonical/events.jsonl').stat().st_size,
        'data': 'synthetic structured facts; all candidates from real local commits',
        'version_history': 'four final actual lifecycle snapshots per operation',
        'seed_seconds': time.perf_counter() - started, 'manifest': manifest(root)}
    (root / 'seed-manifest.json').write_text(json.dumps(facts, indent=2), encoding='utf-8')
    emit({key: value for key, value in facts.items() if key != 'manifest'})


def finish_seed(root):
    """Resume only the known initial-chain-marker lab carrier error.

    Preserve its bytes. Validate every old record before replacing the fixture's
    initial previous digest with the existing store contract's None sentinel.
    No failed product assertion is waived; genuine commit reports stay intact.
    """
    from tools.sqlite_restore_lab import grow_seed, bind_seed_commitment, prepare_world, gateway_for, manifest
    from console_runtime.candidate_store import _store_record_digest
    from runtime.jcs import canonical_json
    path = root / 'run/candidates.jsonl'
    backup = root / 'candidate-chain-before-carrier-correction.jsonl'
    assert not backup.exists() and not (root / 'seed-manifest.json').exists()
    raw = path.read_bytes()
    rows = [json.loads(line) for line in raw.splitlines()]
    assert len(rows) == 844 and len({row['candidate_id'] for row in rows}) == 211
    previous = '0' * 64
    for sequence, row in enumerate(rows, 1):
        metadata = row.pop('_candidate_store_record')
        assert metadata['sequence'] == sequence and metadata['previous_record_digest'] == previous
        assert metadata['record_digest'] == _store_record_digest(row, sequence, previous)
        previous = metadata['record_digest']
    previous, payload = None, []
    for sequence, row in enumerate(rows, 1):
        digest = _store_record_digest(row, sequence, previous)
        row['_candidate_store_record'] = {'version': 'EMH_CANDIDATE_STORE_RECORD_V2',
            'sequence': sequence, 'previous_record_digest': previous, 'record_digest': digest}
        payload.append((canonical_json(row) + '\n').encode())
        previous = digest
    with backup.open('xb') as handle:
        handle.write(raw)
    corrected = b''.join(payload)
    path.write_bytes(corrected)
    gateway = gateway_for(root)
    assert len(gateway.read_candidate_store().all()) == 211
    grow_seed(root, 2117)
    bind_seed_commitment(root)
    prepare_world(root)
    facts = {'candidate_records': 844, 'unique_candidates': 211,
        'candidate_bytes': len(corrected),
        'journal_events': sum(1 for _ in (root / 'canonical/events.jsonl').open('rb')),
        'journal_bytes': (root / 'canonical/events.jsonl').stat().st_size,
        'data': 'synthetic structured facts, genuine Receipt commits',
        'carrier_correction': {'initial_previous_digest': 'zero64 -> null',
            'before_sha256': hashlib.sha256(raw).hexdigest(),
            'after_sha256': hashlib.sha256(corrected).hexdigest(), 'preserved_at': str(backup)},
        'manifest': manifest(root)}
    (root / 'seed-manifest.json').write_text(json.dumps(facts, indent=2), encoding='utf-8')
    emit({key: value for key, value in facts.items() if key != 'manifest'})


def summarize(samples):
    values = sorted(samples)
    return {'n': len(values), 'p50_s': values[math.ceil(len(values) * .5)-1],
        'p95_s': values[math.ceil(len(values) * .95)-1], 'max_s': max(values)}


def measure(root, count, output, restore, legacy=False, profile=False):
    import anyio
    import logging
    import httpx
    from datetime import timedelta
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from ingestion.projection_restore import measure_restore
    async def call(endpoint, name, arguments):
        async with httpx.AsyncClient(
                headers={'Authorization': 'Bearer synthetic-responsiveness-credential'},
                trust_env=False, timeout=180) as http:
            async with streamable_http_client(endpoint, http_client=http) as streams:
                async with ClientSession(streams[0], streams[1],
                        read_timeout_seconds=timedelta(seconds=180)) as session:
                    await session.initialize()
                    return await session.call_tool(name, arguments)
    # Existing sanitized request summaries expose queue/open phase timings,
    # never arguments or credentials. Only this owned diagnostic child logs.
    logger = logging.getLogger('emh.mcp')
    logger.setLevel(logging.INFO)
    logger.addHandler(logging.StreamHandler())
    logger.propagate = False
    os.environ['EMH_PIPELINE_TELEMETRY'] = '1'  # This diagnostic child only.
    measured_start, cpu_start = time.perf_counter(), time.process_time()
    facts = {'root': str(root), 'pid': os.getpid(), 'source_tree': str(CODE_ROOT), 'restore': restore, 'legacy': legacy,
        'max_concurrent_requests': 2, 'sample_deadline_seconds': 180,
        'candidate_bytes_before': (root / 'run/candidates.jsonl').stat().st_size,
        'fresh': [], 'replay': [], 'reads': {}}
    if profile:
        import cProfile
        import pstats
        from runtime.readmodel_builder import ReadModelBuilder
        original_build = ReadModelBuilder.build
        facts['readmodel_profiles'] = []
        facts['timing_use'] = 'DIAGNOSTIC_PROFILE_NOT_ACCEPTANCE'
        def profiled_build(builder, *args, **kwargs):
            profiler = cProfile.Profile()
            try:
                return profiler.runcall(original_build, builder, *args, **kwargs)
            finally:
                rows = pstats.Stats(profiler).stats
                facts['readmodel_profiles'].append([
                    {'file': key[0], 'line': key[1], 'function': key[2],
                     'calls': value[1], 'self_s': value[2], 'cumulative_s': value[3]}
                    for key, value in sorted(rows.items(), key=lambda item: item[1][3], reverse=True)[:35]])
        ReadModelBuilder.build = profiled_build
    with server(root, restore=restore) as (endpoint, gateway):
        facts['endpoint'] = endpoint
        async def scenario():
            for index in range(count):
                with anyio.fail_after(180):
                    started = time.perf_counter()
                    started_cpu = time.process_time()
                    payload = source(index)
                    if legacy:
                        payload.pop('submission_key')
                    result = await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload})
                    seconds = time.perf_counter() - started
                    assert not result.isError, result
                    answer = result.structuredContent
                    assert answer['ingestion_status'] == 'ACCEPTED', answer
                    facts['fresh'].append({'seconds': seconds,
                        'process_cpu_s': time.process_time()-started_cpu, 'result': answer})
                    emit({'fresh': index, 'seconds': seconds})
            for index in range(count):
                with anyio.fail_after(180):
                    payload = source(index)
                    if legacy:
                        candidate = gateway.read_candidate_store().get(facts['fresh'][index]['result']['candidate_id'])
                        payload = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
                    started = time.perf_counter()
                    started_cpu = time.process_time()
                    result = await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload})
                    seconds = time.perf_counter() - started
                    answer = result.structuredContent
                    assert answer['idempotent_replay'] and answer['ingestion_status'] == 'ACCEPTED', answer
                    assert answer['receipt_id'] == facts['fresh'][index]['result']['receipt_id']
                    facts['replay'].append({'seconds': seconds,
                        'process_cpu_s': time.process_time()-started_cpu, 'result': answer})
                    emit({'replay': index, 'seconds': seconds})
            for name, args in (
                ('emh_actor_context', {}),
                ('emh_inspect', {'kind': 'exact_lookup', 'identifier': 'TASK-LAB-0000', 'project_id': 'project:sandbox-alpha'}),
                ('emh_recall', {'query': 'current status', 'intent': 'CURRENT_CONTEXT', 'project_id': 'project:sandbox-alpha'})):
                samples = []
                for index in range(count):
                    with anyio.fail_after(180):
                        started = time.perf_counter()
                        result = await call(endpoint, name, args)
                        assert not result.isError, result
                        assert result.structuredContent['status'] == 'OK', result
                        samples.append(time.perf_counter()-started)
                facts['reads'][name] = {'samples_s': samples, **summarize(samples)}
                emit({'read': name, **summarize(samples)})
            if not legacy:
                from ingestion.pipeline import IngestionPipeline
                entered, release = threading.Event(), threading.Event()
                original = IngestionPipeline._open_write_engine
                def hold(pipeline):
                    result = original(pipeline)
                    entered.set()
                    if not release.wait(150):
                        result[0].close()
                        raise RuntimeError('OWNED_SCALE_HOLD_TIMEOUT')
                    return result
                IngestionPipeline._open_write_engine = hold
                write = asyncio.create_task(call(endpoint, 'emh_submit_engineering_receipt', {'receipt': source(99999)}))
                facts['held_reads'] = {}
                try:
                    with anyio.fail_after(45):
                        while not entered.is_set():
                            if write.done():
                                raise AssertionError((await write).structuredContent)
                            await anyio.sleep(.01)
                    for name, args in (
                        ('emh_actor_context', {}),
                        ('emh_inspect', {'kind': 'exact_lookup', 'identifier': 'TASK-LAB-0000', 'project_id': 'project:sandbox-alpha'}),
                        ('emh_recall', {'query': 'current status', 'intent': 'CURRENT_CONTEXT', 'project_id': 'project:sandbox-alpha'})):
                        samples = []
                        for _ in range(count):
                            started = time.perf_counter()
                            with anyio.fail_after(10):
                                result = await call(endpoint, name, args)
                            elapsed = time.perf_counter() - started
                            answer = result.structuredContent
                            assert not result.isError and answer['status'] == 'OK', answer
                            assert not write.done(), 'READ_DID_NOT_FINISH_BEFORE_RELEASE'
                            if name == 'emh_inspect':
                                assert answer['result']['match_status'] == 'FOUND', answer
                                assert answer['result']['target']['receipt_id'] == facts['fresh'][0]['result']['receipt_id']
                            if name != 'emh_actor_context':
                                assert answer['canonical_revision'] == facts['fresh'][-1]['result']['canonical_revision']
                            samples.append(elapsed)
                            if elapsed > 2:
                                # Preserve the failed sample; repair before spending
                                # a whole bound on a known failing distribution.
                                break
                        facts['held_reads'][name] = {'samples_s': samples, **summarize(samples),
                            'completed_before_release': True}
                        emit({'held_read': name, **summarize(samples)})
                finally:
                    release.set()
                    IngestionPipeline._open_write_engine = original
                    answer = (await write).structuredContent
                    facts['held_writer_result'] = answer
                    assert answer['ingestion_status'] == 'ACCEPTED', answer
        try:
            anyio.run(scenario)
        finally:
            facts['process_cpu_s'] = time.process_time() - cpu_start
            facts['measured_wall_s'] = time.perf_counter() - measured_start
            facts['candidate_bytes_after'] = (root / 'run/candidates.jsonl').stat().st_size
            for key in ('fresh', 'replay'):
                if facts[key]:
                    facts[key + '_summary'] = summarize([row['seconds'] for row in facts[key]])
            Path(output).write_text(json.dumps(facts, indent=2), encoding='utf-8')
    emit({key: value for key, value in facts.items() if key.endswith('_summary')})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['worker', 'seed', 'measure', 'open', 'finish-seed'])
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--source-tree')
    parser.add_argument('--legacy', action='store_true')
    parser.add_argument('--profile', action='store_true')
    parser.add_argument('--fault', choices=['pause', 'lost-commit', 'before-commit'])
    parser.add_argument('--info')
    parser.add_argument('--output')
    parser.add_argument('--count', type=int, default=20)
    parser.add_argument('--restore', action='store_true')
    args = parser.parse_args()
    root = owned(args.root)
    emit({'action': args.action, 'root': str(root), 'owner_pid': os.getpid(),
        'max_concurrency': 2, 'network': 'OWNED_LOOPBACK_ONLY', 'cleanup': 'NONE'})
    if args.action == 'worker': worker(root, args.fault, args.info)
    elif args.action == 'seed': seed(root)
    elif args.action == 'finish-seed': finish_seed(root)
    elif args.action == 'open':
        from tools.sqlite_restore_lab import opened
        started, cpu = time.perf_counter(), time.process_time()
        if args.profile:
            import cProfile
            import pstats
            profile = cProfile.Profile()
            profile.enable()
        state, stats = opened(root, args.restore)
        if args.profile:
            profile.disable()
        result = {'source_tree': str(CODE_ROOT), 'pid': os.getpid(), 'root': str(root),
            'restore': args.restore, 'stats': stats, 'wall_s': time.perf_counter()-started,
            'cpu_s': time.process_time()-cpu, 'revision': state['revision'],
            'state_digest': state['state_digest'], 'entities': len(state['entity_ids'])}
        if args.profile:
            rows = pstats.Stats(profile).stats
            result['profile_top_cumulative'] = [
                {'file': key[0], 'line': key[1], 'function': key[2],
                 'primitive_calls': value[0], 'calls': value[1],
                 'self_s': value[2], 'cumulative_s': value[3]}
                for key, value in sorted(rows.items(), key=lambda pair: pair[1][3], reverse=True)[:40]]
            result['timing_use'] = 'DIAGNOSTIC_PROFILE_NOT_ACCEPTANCE'
        Path(args.output).write_text(json.dumps(result, indent=2), encoding='utf-8')
        emit(result)
    else: measure(root, args.count, args.output, args.restore, args.legacy, args.profile)


if __name__ == '__main__':
    main()
