"""SemanticDedup 跨进程原子去重测试（GOAL-EMH-NMF-1 Pre-B §23）。

必须真实 multiprocess（禁止纯 mock）：Windows spawn 模式下 worker 函数
全部位于模块顶层（可 pickle），worker 内部自行引导 sys.path（spawn 子
进程以 __mp_main__ 重新执行本模块，path 不保证继承）。

覆盖（§23）：
- 多进程 Barrier 同步同时 claim 同一事件 -> 恰好一个赢家（真实并发）
- 多进程完整 process 同一事件 -> 至多一个 Candidate 落库
- 多进程 claim 不同事件 -> 全部成功（锁不阻塞不同事件）
- claim -> confirm -> release 生命周期（PENDING/CONFIRMED 状态机）
- crash/orphan：进程 claim 后 os._exit 不 confirm（PENDING 残留 + OS 释放
  锁）-> TTL 内被挡、TTL 后自动回收
- intake 明确失败 -> release 删除 PENDING -> 安全 retry
- 旧格式兼容：无 status 字段的历史行视为 CONFIRMED
"""
import json
import multiprocessing
import os
import sys
import time
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.runtime_events.dedup import (  # noqa: E402
    LEDGER_FILENAME, STATUS_CONFIRMED, STATUS_PENDING,
    SemanticDedup, stable_event_key)

_FIXTURES_PATH = (_WORKSPACE / "fixtures" / "runtime_events" / "fixtures.json")
_N_WORKERS = 6
_STALE_TTL = 0.2        # 测试用保守短 TTL（生产默认 600s）
_STALE_WAIT = 0.35      # 必须 > _STALE_TTL


def load_fixtures():
    data = json.loads(_FIXTURES_PATH.read_text(encoding="utf-8"))
    return {item["id"]: item for item in data["fixtures"]}


def fixture_event(fid):
    return load_fixtures()[fid]["event"]


def unique_event(tag):
    """每测试独立事件（唯一 source_ref），避免 fixture 固定 key 跨测试干扰。"""
    event = dict(fixture_event("task_started_valid"))
    event["source_ref"] = "synthetic://dedup-concurrency/%s" % tag
    event["summary"] = "dedup concurrency %s" % tag
    return event


def _read_ledger(path):
    if not Path(path).exists():
        return []
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


# ---------------------------------------------------------------------------
# 顶层 worker（Windows spawn 可 pickle；内部自行引导 sys.path）
# ---------------------------------------------------------------------------
def _claim_worker(ledger_path, event, claimer, barrier, queue):
    sys.path.insert(0, str(_WORKSPACE))
    sys.path.insert(0, str(_WORKSPACE / "console"))
    from console_runtime.runtime_events.dedup import SemanticDedup
    dedup = SemanticDedup(path=ledger_path, lock_timeout_seconds=30.0)
    barrier.wait()  # 全部就绪后同时抢 claim
    key = dedup.claim(event, claimer=claimer)
    queue.put({"claimer": claimer, "key": key})


def _process_worker(ledger_path, store_path, event, worker_id, barrier, queue):
    """完整 Collector.process：claim -> intake -> confirm（或 duplicate）。"""
    sys.path.insert(0, str(_WORKSPACE))
    sys.path.insert(0, str(_WORKSPACE / "console"))
    from console_runtime.candidate_store import CandidateStore
    from console_runtime.runtime_events.collector import Collector

    store = CandidateStore(store_path)

    def intake(ev, params):
        return store.create(
            candidate_type=params["candidate_type"],
            project_id=params["project_id"],
            room_id=ev.get("room_id") or "room:synthetic",
            claim=params["claim"],
            claim_domain=params["claim_domain"],
            evidence=params["evidence"],
            sensitivity_hint="NONE",
            extra={"intake_method": "dedup_concurrency_test",
                   "runtime_event": {"event_type": ev["event_type"]}})

    collector = Collector(ledger_path=ledger_path, intake=intake,
                          enable_real_intake=True)
    barrier.wait()
    receipt = collector.process(event, dry_run=False)
    queue.put({
        "worker_id": worker_id,
        "accepted": receipt["accepted"],
        "duplicate": receipt["duplicate"],
        "candidate_id": receipt["candidate_id"],
        "reason": receipt.get("reason"),
    })


def _contains_worker(ledger_path, event, worker_id, barrier, queue):
    """只读并发查询：全部实例应看到一致状态且零写入。"""
    sys.path.insert(0, str(_WORKSPACE))
    sys.path.insert(0, str(_WORKSPACE / "console"))
    from console_runtime.runtime_events.dedup import SemanticDedup
    dedup = SemanticDedup(path=ledger_path)
    barrier.wait()
    queue.put((worker_id, dedup.contains(event)))


def _crash_worker(ledger_path, event, marker_path, claimer):
    """claim 成功后 os._exit 模拟 crash：不 confirm 不 release，锁由 OS 释放。"""
    sys.path.insert(0, str(_WORKSPACE))
    sys.path.insert(0, str(_WORKSPACE / "console"))
    from console_runtime.runtime_events.dedup import SemanticDedup
    dedup = SemanticDedup(path=ledger_path, stale_ttl_seconds=_STALE_TTL,
                          lock_timeout_seconds=30.0)
    key = dedup.claim(event, claimer=claimer)
    with open(marker_path, "w", encoding="utf-8") as f:
        f.write(key or "")
        f.flush()
        os.fsync(f.fileno())
    os._exit(0)  # crash：跳过 confirm/release


def _run_workers(worker_fn, workers_args, timeout=90):
    """启动 N 进程（Barrier 同步起点），收齐结果并校验正常退出。"""
    n = len(workers_args)
    barrier = multiprocessing.Barrier(n)
    queue = multiprocessing.Queue()
    procs = []
    for args in workers_args:
        proc = multiprocessing.Process(target=worker_fn, args=args + (barrier, queue))
        proc.start()
        procs.append(proc)
    results = []
    try:
        for _ in procs:
            results.append(queue.get(timeout=timeout))
    except Exception as exc:  # noqa: BLE001 - 任一 worker 无响应则终止全部
        for proc in procs:
            proc.terminate()
        raise AssertionError("worker 未返回结果: %r" % (exc,))
    for proc in procs:
        proc.join(timeout=30)
        assert proc.exitcode == 0, "worker 异常退出 exitcode=%s" % proc.exitcode
    return results


# ---------------------------------------------------------------------------
# 多进程同时 claim 同一事件 -> 恰好一个赢家（§23）
# ---------------------------------------------------------------------------
def test_concurrent_claim_single_winner(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    event = unique_event("claim-race")
    workers = [(ledger, event, "w%d" % i) for i in range(_N_WORKERS)]
    results = _run_workers(_claim_worker, workers)

    keys = [r["key"] for r in results if r["key"] is not None]
    assert len(keys) == 1, "恰好一个进程 claim 成功: %r" % results
    assert len(results) == _N_WORKERS
    # ledger 只有一行 PENDING（赢家），无 lost update
    rows = _read_ledger(ledger)
    assert len(rows) == 1
    assert rows[0]["key"] == keys[0]
    assert rows[0]["status"] == STATUS_PENDING
    assert rows[0]["candidate_id"] is None
    # 赢家状态可查
    dedup = SemanticDedup(path=ledger)
    assert dedup.status(event) == STATUS_PENDING


def test_concurrent_claim_different_events_all_winners(tmp_path):
    """对照：不同事件并发 claim -> 全部成功（锁不阻塞不同 key）。"""
    ledger = str(tmp_path / LEDGER_FILENAME)
    events = [unique_event("distinct-%d" % i) for i in range(_N_WORKERS)]
    workers = [(ledger, ev, "w%d" % i) for i, ev in enumerate(events)]
    results = _run_workers(_claim_worker, workers)

    keys = [r["key"] for r in results]
    assert all(k is not None for k in keys)
    assert len(set(keys)) == _N_WORKERS
    rows = _read_ledger(ledger)
    assert len(rows) == _N_WORKERS
    assert all(r["status"] == STATUS_PENDING for r in rows)


# ---------------------------------------------------------------------------
# 多进程完整 process 同一事件 -> 至多一个 Candidate（§23）
# ---------------------------------------------------------------------------
def test_concurrent_process_single_candidate(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    store_path = str(tmp_path / "candidates.jsonl")
    event = unique_event("process-race")
    workers = [(ledger, store_path, event, "w%d" % i) for i in range(_N_WORKERS)]
    results = _run_workers(_process_worker, workers)

    assert all(r["accepted"] for r in results), \
        "所有 receipt 必须 accepted（duplicate 也是合法接受）: %r" % results
    created = [r for r in results if r["candidate_id"] is not None]
    assert len(created) == 1, "至多一个 Candidate: %r" % results
    assert created[0]["duplicate"] is False
    dupes = [r for r in results if r["duplicate"]]
    assert len(dupes) == _N_WORKERS - 1
    assert all(r["candidate_id"] is None for r in dupes)
    # store 恰好一个 Candidate；ledger 一行 CONFIRMED
    from console_runtime.candidate_store import CandidateStore
    store = CandidateStore(store_path)
    assert len(store.all()) == 1
    rows = _read_ledger(ledger)
    assert len(rows) == 1
    assert rows[0]["status"] == STATUS_CONFIRMED
    assert rows[0]["candidate_id"] == created[0]["candidate_id"]


# ---------------------------------------------------------------------------
# claim -> confirm -> release 生命周期（§21 状态机）
# ---------------------------------------------------------------------------
def test_claim_confirm_release_lifecycle(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    event = unique_event("lifecycle")
    dedup = SemanticDedup(path=ledger)

    # claim -> PENDING
    key = dedup.claim(event, claimer="test-lifecycle")
    assert key == stable_event_key(event)
    assert dedup.status(event) == STATUS_PENDING
    assert dedup.contains(event) is True
    # 同实例重复 claim 被挡
    assert dedup.claim(event) is None

    # confirm -> CONFIRMED（幂等）
    dedup.confirm(event, candidate_id="cand-1")
    assert dedup.status(event) == STATUS_CONFIRMED
    assert dedup.contains(event) is True
    # 新实例 claim 也被挡（CONFIRMED 持久挡住）
    assert SemanticDedup(path=ledger).claim(event) is None

    # release 对 CONFIRMED 无效（只回收 PENDING；CONFIRMED 是受理终态）
    dedup.release(event)
    assert dedup.status(event) == STATUS_CONFIRMED

    # 另一事件：claim -> release -> 可安全重 claim
    other = unique_event("lifecycle-other")
    other_key = dedup.claim(other)
    assert other_key is not None
    assert dedup.status(other) == STATUS_PENDING
    dedup.release(other)
    assert dedup.status(other) is None
    assert dedup.contains(other) is False
    assert dedup.claim(other) is not None, "release 后必须允许 retry"

    # ledger：CONFIRMED 行保留；release 的 PENDING 行已删
    rows = _read_ledger(ledger)
    assert len(rows) == 2
    assert {r["key"] for r in rows} == {key, other_key}
    assert {r["status"] for r in rows} == {STATUS_CONFIRMED, STATUS_PENDING}


# ---------------------------------------------------------------------------
# crash/orphan：PENDING 残留 -> TTL 内被挡、TTL 后自动回收（§22）
# ---------------------------------------------------------------------------
def test_crash_orphan_pending_recovered_after_ttl(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    event = unique_event("crash-orphan")
    marker = tmp_path / "crash-marker.txt"

    proc = multiprocessing.Process(
        target=_crash_worker, args=(ledger, event, str(marker), "crash-w"))
    proc.start()
    # 等待 crash worker 完成 claim（marker 落盘）
    deadline = time.monotonic() + 30
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    proc.join(timeout=30)
    assert proc.exitcode == 0
    assert marker.read_text(encoding="utf-8") == stable_event_key(event)

    # crash 后：PENDING 残留但锁已由 OS 释放；TTL 内被挡
    dedup = SemanticDedup(path=ledger, stale_ttl_seconds=_STALE_TTL)
    assert dedup.status(event) == STATUS_PENDING
    assert dedup.claim(event) is None, "TTL 内 crash 残留 PENDING 必须挡住"

    # TTL 过后：后续 claim 锁内自动回收 -> 重新 claim 成功
    time.sleep(_STALE_WAIT)
    recovered = SemanticDedup(path=ledger, stale_ttl_seconds=_STALE_TTL)
    key = recovered.claim(event, claimer="recover-w")
    assert key is not None, "stale PENDING 必须被回收并允许重 claim"
    assert recovered.status(event) == STATUS_PENDING
    rows = _read_ledger(ledger)
    assert len(rows) == 1, "stale 行被物理删除，仅剩新 claim 行"
    assert rows[0]["claimer"] == "recover-w"


# ---------------------------------------------------------------------------
# intake 明确失败 -> release 删除 PENDING -> 安全 retry（§21）
# ---------------------------------------------------------------------------
def test_intake_failure_release_allows_retry(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    event = unique_event("intake-retry")

    attempts = {"n": 0}

    def flaky_intake(ev, params):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("synthetic intake failure")
        return {"candidate_id": "cand-retry-%d" % attempts["n"]}

    from console_runtime.runtime_events.collector import Collector
    collector = Collector(ledger_path=ledger, intake=flaky_intake,
                          enable_real_intake=True)

    first = collector.process(event, dry_run=False)
    assert first["accepted"] is False
    assert first["reason"].startswith("INTAKE_FAILED:")
    assert first["candidate_would_be_created"] is False
    # release 已生效：ledger 无 PENDING 残留，状态回到未受理
    assert collector.dedup.status(event) is None
    assert _read_ledger(ledger) == []

    second = collector.process(event, dry_run=False)
    assert second["accepted"] is True
    assert second["reason"] == "CANDIDATE_CREATED"
    assert second["candidate_id"] == "cand-retry-2"
    assert collector.dedup.status(event) == STATUS_CONFIRMED


# ---------------------------------------------------------------------------
# 旧格式兼容：无 status 字段的历史行视为 CONFIRMED（§21）
# ---------------------------------------------------------------------------
def test_legacy_ledger_row_treated_as_confirmed(tmp_path):
    ledger = tmp_path / LEDGER_FILENAME
    event = unique_event("legacy")
    key = stable_event_key(event)
    legacy_row = {"key": key, "candidate_id": "legacy-1",
                  "event_type": event["event_type"]}  # 无 status 字段
    ledger.write_text(json.dumps(legacy_row) + "\n", encoding="utf-8")

    dedup = SemanticDedup(path=ledger)
    assert dedup.status(event) == STATUS_CONFIRMED
    assert dedup.contains(event) is True
    assert dedup.claim(event) is None, "旧格式已受理行必须挡住重复 claim"


# ---------------------------------------------------------------------------
# dry-run 并发只读：不写 ledger 不被阻塞（§23 安全网）
# ---------------------------------------------------------------------------
def test_concurrent_contains_readonly_no_mutation(tmp_path):
    ledger = str(tmp_path / LEDGER_FILENAME)
    event = unique_event("readonly")
    # 先真实受理一个事件（ledger 1 行 CONFIRMED）
    dedup = SemanticDedup(path=ledger)
    dedup.record(event, candidate_id="cand-ro")
    before = _read_ledger(ledger)
    assert len(before) == 1

    # 并发 contains 查询：全部一致且零写入
    workers = [(ledger, event, "r%d" % i) for i in range(_N_WORKERS)]
    results = _run_workers(_contains_worker, workers)
    assert all(found for _, found in results), "已受理事件必须全部 contains"
    assert _read_ledger(ledger) == before, "只读查询不得改 ledger"
