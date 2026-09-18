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


class HoldTimeline:
    """Thread-safe observations from one process-wide perf_counter_ns clock."""
    def __init__(self):
        self._lock = threading.Lock()
        self.events = {}

    def mark(self, event):
        with self._lock:
            self.events[event] = time.perf_counter_ns()

    def signal_release(self, release):
        with self._lock:
            self.events['release_signal_ns'] = time.perf_counter_ns()
            release.set()

    def snapshot(self, release, writer):
        with self._lock:
            return {**self.events, 'release_is_set': release.is_set(),
                    'writer_task_done': writer.done()}


def new_read_series(planned_n):
    if planned_n <= 0:
        raise ValueError('positive fixed sample count required')
    return {'planned_n': planned_n, 'attempted_n': 0, 'completed_n': 0,
            'stop_reason': 'NOT_STARTED', 'samples_s': [], 'attempts': []}


def read_verdict(series, hold_events=None):
    rows = series['attempts']
    complete = (series['planned_n'] == series['attempted_n'] == series['completed_n']
                == len(rows) == len(series['samples_s'])
                and series['stop_reason'] == 'FIXED_COUNT_COMPLETED'
                and all(row.get('response_valid') for row in rows))
    result = {'complete': complete, 'truncated': not complete,
              **(summarize(series['samples_s']) if series['samples_s'] else {'n': 0})}
    if hold_events is not None:
        entered = hold_events.get('entered_ns')
        released = hold_events.get('release_signal_ns')
        resumed = hold_events.get('writer_resumed_ns')
        finished = hold_events.get('writer_completed_ns')
        ordered = (all(value is not None for value in (entered, released, resumed, finished))
                   and entered <= released <= resumed <= finished
                   and 'hold_timeout_ns' not in hold_events)
        result['completed_before_release'] = bool(complete and ordered and all(
            entered <= row['started_ns'] <= row['response_received_ns'] < released
            and not row['hold_at_response']['release_is_set']
            and not row['hold_at_response']['writer_task_done'] for row in rows))
    result['budget_met'] = bool(complete and result['p95_s'] <= 2
        and (hold_events is None or result['completed_before_release']))
    return result


async def collect_read_series(series, request, validate, *, observe_hold=None, timeout=10):
    import anyio
    series['stop_reason'] = 'RUNNING'
    try:
        for index in range(series['planned_n']):
            row = {'index': index, 'started_ns': time.perf_counter_ns(), 'response_valid': False}
            series['attempts'].append(row)
            series['attempted_n'] += 1
            with anyio.fail_after(timeout):
                result = await request(index)
            row['response_received_ns'] = time.perf_counter_ns()
            row['seconds'] = (row['response_received_ns'] - row['started_ns']) / 1e9
            series['completed_n'] += 1
            series['samples_s'].append(row['seconds'])
            if observe_hold is not None:
                row['hold_at_response'] = observe_hold()
            row['response'] = result.structuredContent
            row['is_error'] = bool(result.isError)
            validate(result)
            row['response_valid'] = True
        series['stop_reason'] = 'FIXED_COUNT_COMPLETED'
    except BaseException as exc:
        series['stop_reason'] = 'CALL_OR_RESPONSE_VALIDATION_FAILED'
        series['attempts'][-1]['error_type'] = type(exc).__name__
        raise


def measurement_verdict(facts):
    writer = facts.get('held_writer_result') or {}
    checks = {'scenario_completed': facts['stop_reason'] == 'FIXED_COUNT_COMPLETED',
              'held_writer_committed': (writer.get('ingestion_status') == 'ACCEPTED'
                  and writer.get('canonical_effect') == 'CANONICAL_COMMITTED'
                  and not writer.get('idempotent_replay'))}
    for name in ('fresh', 'replay'):
        rows = facts[name]
        complete = (facts['planned_n'] == facts['attempted_n'][name] == len(rows)
                    and all(row.get('response_valid') for row in rows))
        stats = summarize([row['seconds'] for row in rows]) if rows else {'n': 0}
        facts[name + '_summary'] = {**stats, 'planned_n': facts['planned_n'],
            'attempted_n': facts['attempted_n'][name], 'completed_n': len(rows),
            'complete': complete, 'truncated': not complete,
            'stop_reason': 'FIXED_COUNT_COMPLETED' if complete else facts['stop_reason']}
        checks[name + '_complete'] = complete
        checks[name + '_budget'] = bool(complete and stats['p95_s'] <= (10 if name == 'fresh' else 2)
                                      and (name != 'fresh' or stats['max_s'] <= 15))
    for category in ('reads', 'held_reads'):
        groups = facts.get(category, {})
        checks[category + '_present'] = set(groups) == {'emh_actor_context', 'emh_inspect', 'emh_recall'}
        for name, series in groups.items():
            series.update(read_verdict(series, facts.get('hold_events', {}) if category == 'held_reads' else None))
            checks[category + '/' + name] = series['budget_met']
    return {'checks': checks, 'passed': all(checks.values()),
            'result': 'ISOLATED_PERFORMANCE_PASS' if all(checks.values()) else 'PERFORMANCE_FAIL_OR_INCOMPLETE'}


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
    if count <= 0:
        raise ValueError('positive fixed sample count required')
    facts = {'root': str(root), 'pid': os.getpid(), 'source_tree': str(CODE_ROOT), 'restore': restore, 'legacy': legacy,
        'planned_n': count, 'attempted_n': {'fresh': 0, 'replay': 0}, 'stop_reason': 'RUNNING',
        'clock': 'perf_counter_ns, same process and clock domain for client and writer thread',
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
                    facts['attempted_n']['fresh'] += 1
                    started = time.perf_counter()
                    started_cpu = time.process_time()
                    payload = source(index)
                    if legacy:
                        payload.pop('submission_key')
                    result = await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload})
                    seconds = time.perf_counter() - started
                    answer = result.structuredContent
                    valid = (not result.isError and isinstance(answer, dict)
                             and answer.get('ingestion_status') == 'ACCEPTED'
                             and answer.get('canonical_effect') == 'CANONICAL_COMMITTED'
                             and answer.get('idempotent_replay') is False)
                    facts['fresh'].append({'seconds': seconds, 'response_valid': valid,
                        'process_cpu_s': time.process_time()-started_cpu, 'result': answer})
                    assert valid, answer
                    emit({'fresh': index, 'seconds': seconds})
            for index in range(count):
                with anyio.fail_after(180):
                    facts['attempted_n']['replay'] += 1
                    payload = source(index)
                    if legacy:
                        candidate = gateway.read_candidate_store().get(facts['fresh'][index]['result']['candidate_id'])
                        payload = gateway.goal_ledger._resolve_receipt(candidate, require_goal=False)
                    started = time.perf_counter()
                    started_cpu = time.process_time()
                    result = await call(endpoint, 'emh_submit_engineering_receipt', {'receipt': payload})
                    seconds = time.perf_counter() - started
                    answer = result.structuredContent
                    valid = (not result.isError and isinstance(answer, dict)
                        and answer.get('idempotent_replay') is True
                        and answer.get('ingestion_status') == 'ACCEPTED'
                        and answer.get('canonical_effect') == 'EXISTING_CANONICAL'
                        and all(answer.get(key) == facts['fresh'][index]['result'][key]
                                for key in ('receipt_id', 'candidate_id', 'canonical_revision')))
                    facts['replay'].append({'seconds': seconds, 'response_valid': valid,
                        'process_cpu_s': time.process_time()-started_cpu, 'result': answer})
                    assert valid, answer
                    emit({'replay': index, 'seconds': seconds})
            for name, args in (
                ('emh_actor_context', {}),
                ('emh_inspect', {'kind': 'exact_lookup', 'identifier': 'TASK-LAB-0000', 'project_id': 'project:sandbox-alpha'}),
                ('emh_recall', {'query': 'current status', 'intent': 'CURRENT_CONTEXT', 'project_id': 'project:sandbox-alpha'})):
                series = facts['reads'][name] = new_read_series(count)
                def validate(result):
                    assert not result.isError and result.structuredContent['status'] == 'OK', result
                await collect_read_series(series, lambda _i: call(endpoint, name, args), validate, timeout=180)
                series.update(read_verdict(series))
                emit({'read': name, **read_verdict(series)})
            if not legacy:
                from ingestion.pipeline import IngestionPipeline
                entered, release = threading.Event(), threading.Event()
                timeline = HoldTimeline()
                facts['hold_events'] = timeline.events
                original = IngestionPipeline._open_write_engine
                def hold(pipeline):
                    result = original(pipeline)
                    timeline.mark('entered_ns')
                    entered.set()
                    if not release.wait(count * 3 * 10 + 30):
                        timeline.mark('hold_timeout_ns')
                        result[0].close()
                        raise RuntimeError('OWNED_SCALE_HOLD_TIMEOUT')
                    timeline.mark('writer_resumed_ns')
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
                        series = facts['held_reads'][name] = new_read_series(count)
                        def validate(result):
                            answer = result.structuredContent
                            assert not result.isError and answer['status'] == 'OK', answer
                            if name == 'emh_inspect':
                                assert answer['result']['match_status'] == 'FOUND', answer
                                assert answer['result']['target']['receipt_id'] == facts['fresh'][0]['result']['receipt_id']
                            if name != 'emh_actor_context':
                                assert answer['canonical_revision'] == facts['fresh'][-1]['result']['canonical_revision']
                        await collect_read_series(series, lambda _i: call(endpoint, name, args), validate,
                            observe_hold=lambda: timeline.snapshot(release, write))
                        emit({'held_read': name, **summarize(series['samples_s'])})
                finally:
                    timeline.signal_release(release)
                    IngestionPipeline._open_write_engine = original
                    answer = (await write).structuredContent
                    timeline.mark('writer_completed_ns')
                    facts['held_writer_result'] = answer
                    assert answer['ingestion_status'] == 'ACCEPTED', answer
            facts['stop_reason'] = 'FIXED_COUNT_COMPLETED'
        try:
            anyio.run(scenario)
        except BaseException as exc:
            facts['stop_reason'] = type(exc).__name__
            raise
        finally:
            facts['process_cpu_s'] = time.process_time() - cpu_start
            facts['measured_wall_s'] = time.perf_counter() - measured_start
            facts['candidate_bytes_after'] = (root / 'run/candidates.jsonl').stat().st_size
            facts['acceptance'] = measurement_verdict(facts)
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
