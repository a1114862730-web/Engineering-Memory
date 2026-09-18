"""Deterministic sample accounting and event ordering; no network or sleep."""
from types import SimpleNamespace

import anyio
import pytest

from tools import timeout_replay_lab as lab


@pytest.mark.parametrize('case', ['incomplete', 'slow', 'after-release', 'normal'])
def test_read_series_counts_and_release_order_are_measured(monkeypatch, case):
    now = [1_000_000_000]
    monkeypatch.setattr(lab.time, 'perf_counter_ns', lambda: now[0])
    series = lab.new_read_series(20)
    hold = {'entered_ns': now[0] - 1}

    async def request(index):
        if case == 'incomplete' and index == 2:
            raise RuntimeError('owned incomplete sample')
        if case == 'after-release' and index == 19:
            hold['release_signal_ns'] = now[0]
            hold['writer_resumed_ns'] = now[0] + 1
        now[0] += 2_100_000_000 if case == 'slow' and index == 0 else 100_000_000
        return SimpleNamespace(isError=False, structuredContent={'status': 'OK', 'sample_index': index})

    def validate(result):
        assert not result.isError and result.structuredContent['status'] == 'OK'

    async def run():
        await lab.collect_read_series(series, request, validate,
            observe_hold=lambda: {'release_is_set': 'release_signal_ns' in hold,
                                  'writer_task_done': False})

    if case == 'incomplete':
        with pytest.raises(RuntimeError, match='owned incomplete sample'):
            anyio.run(run)
    else:
        anyio.run(run)
    hold.setdefault('release_signal_ns', now[0] + 1)
    hold.setdefault('writer_resumed_ns', now[0] + 2)
    hold['writer_completed_ns'] = now[0] + 3
    verdict = lab.read_verdict(series, hold)
    if case == 'incomplete':
        assert series['attempted_n'] == 3 and series['completed_n'] == 2
        assert len(series['samples_s']) == 2
        assert series['stop_reason'] == 'CALL_OR_RESPONSE_VALIDATION_FAILED'
        assert series['attempts'][-1]['error_type'] == 'RuntimeError'
        assert verdict['truncated'] and not verdict['complete']
        assert not verdict['completed_before_release'] and not verdict['budget_met']
    else:
        assert series['planned_n'] == series['attempted_n'] == series['completed_n'] == 20
        assert series['stop_reason'] == 'FIXED_COUNT_COMPLETED'
        assert verdict['complete'] and not verdict['truncated']
        assert [row['response']['sample_index'] for row in series['attempts']] == list(range(20))
        assert verdict['completed_before_release'] == (case != 'after-release')
        assert verdict['budget_met'] == (case != 'after-release')
    if case == 'slow':
        assert verdict['max_s'] == 2.1 and verdict['p95_s'] == .1
        assert len(series['samples_s']) == 20  # A slow first sample must not truncate.


def test_incomplete_measurement_cannot_report_pass():
    facts = {'planned_n': 20, 'attempted_n': {'fresh': 1, 'replay': 0},
             'fresh': [], 'replay': [], 'reads': {}, 'held_reads': {},
             'stop_reason': 'TimeoutError'}
    verdict = lab.measurement_verdict(facts)
    assert not verdict['passed']
    assert verdict['result'] == 'PERFORMANCE_FAIL_OR_INCOMPLETE'
    assert facts['fresh_summary']['attempted_n'] == 1
    assert facts['fresh_summary']['completed_n'] == 0
    assert facts['fresh_summary']['stop_reason'] == 'TimeoutError'


def test_hold_timeline_records_signal_resume_and_completion(monkeypatch):
    import threading
    stamps = iter((10, 20, 30, 40))
    monkeypatch.setattr(lab.time, 'perf_counter_ns', lambda: next(stamps))
    timeline = lab.HoldTimeline()
    release = threading.Event()
    writer = SimpleNamespace(done=lambda: False)
    timeline.mark('entered_ns')
    before = timeline.snapshot(release, writer)
    assert before == {'entered_ns': 10, 'release_is_set': False, 'writer_task_done': False}
    timeline.signal_release(release)
    assert release.is_set()
    timeline.mark('writer_resumed_ns')
    timeline.mark('writer_completed_ns')
    assert timeline.events == {'entered_ns': 10, 'release_signal_ns': 20,
                               'writer_resumed_ns': 30, 'writer_completed_ns': 40}
