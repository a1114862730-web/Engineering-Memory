"""Emitter / Collector 默认 fail-safe 测试（GOAL-EMH-NMF-1 Pre-B §26）。

覆盖（§26 safety contract）：
- default CLI（无 --commit）-> zero Candidate
- default Python API -> zero Candidate
- non-dry-run without explicit enable -> BLOCK（INTAKE_DISABLED）
- explicit commit -> controlled intake
- missing stable source identity on real write -> BLOCK（REAL_WRITE_REJECTED）
- retry same original event -> IDEMPOTENT
- retry with same stable key across instance -> IDEMPOTENT
- dry-run -> zero ledger mutation / zero Candidate / zero canonical mutation
- CLI --commit 与 --dry-run 互斥（argparse 报错，fail closed）
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.candidate_store import CandidateStore  # noqa: E402
from console_runtime.runtime_events.collector import Collector  # noqa: E402
from console_runtime.runtime_events.dedup import (  # noqa: E402
    LEDGER_FILENAME, SemanticDedup)
from console_runtime.runtime_events.emitter import (  # noqa: E402
    GenericEmitter, main as emitter_cli_main)

_FIXTURES_PATH = (_WORKSPACE / "fixtures" / "runtime_events" / "fixtures.json")
_EMITTER_PATH = (_WORKSPACE / "console" / "console_runtime" / "runtime_events"
                 / "emitter.py")


def load_fixtures():
    data = json.loads(_FIXTURES_PATH.read_text(encoding="utf-8"))
    return {item["id"]: item for item in data["fixtures"]}


def fixture_event(fid):
    return load_fixtures()[fid]["event"]


def make_store_intake(store):
    """fixture 用 intake：直接进入 existing CandidateStore（synthetic project）。"""
    def intake(event, params):
        return store.create(
            candidate_type=params["candidate_type"],
            project_id=params["project_id"],
            room_id=event.get("room_id") or "room:synthetic",
            claim=params["claim"],
            claim_domain=params["claim_domain"],
            evidence=params["evidence"],
            sensitivity_hint="NONE",
            extra={"intake_method": "runtime_event_fixture",
                   "runtime_event": {
                       "event_type": event["event_type"],
                       "source_type": event["source_type"],
                       "goal_id": event.get("goal_id"),
                       "task_id": event.get("task_id")}})
    return intake


@pytest.fixture()
def store(tmp_path):
    return CandidateStore(str(tmp_path / "candidates.jsonl"))


def _run_cli(tmp_path, *args):
    """隔离世界运行 emitter CLI（EMH_WORKSPACE/EMH_RUN_DIR 指向 tmp）。"""
    env = dict(os.environ)
    env["EMH_WORKSPACE"] = str(tmp_path / "console")
    env["EMH_RUN_DIR"] = str(tmp_path / "run")
    cmd = [sys.executable, str(_EMITTER_PATH), "emit"] + list(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                          timeout=60)
    return proc


# ---------------------------------------------------------------------------
# default CLI -> zero Candidate（§26）
# ---------------------------------------------------------------------------
def test_cli_default_is_dry_run_zero_candidate(tmp_path):
    proc = _run_cli(
        tmp_path,
        "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "cli default safety",
        "--project-id", "synthetic-project",
        "--goal-id", "GOAL-SYNTHETIC-1", "--task-id", "TASK-SYNTHETIC-1",
        "--source-ref", "synthetic://cli/default-1",
        "--occurred-at", "2026-08-12T10:00:00.000Z")
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout)
    assert receipt["accepted"] is True
    assert receipt["dry_run"] is True
    assert receipt["candidate_would_be_created"] is True
    assert receipt["candidate_id"] is None
    # 零写入：run 目录无 candidate / ledger 产物。锁目录
    # .<ledger>.lock/ 为常驻基础设施（CandidateStore 同模式，防 TOCTOU），
    # dry-run 构造 Collector 时即创建，非业务写入。
    run_dir = tmp_path / "run"
    assert not (run_dir / "candidates.jsonl").exists()
    assert not (run_dir / LEDGER_FILENAME).exists()


def test_cli_explicit_dry_run_zero_candidate(tmp_path):
    proc = _run_cli(
        tmp_path, "--dry-run",
        "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "cli dry run",
        "--source-ref", "synthetic://cli/dryrun-1",
        "--occurred-at", "2026-08-12T10:00:00.000Z")
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout)
    assert receipt["dry_run"] is True
    assert receipt["candidate_id"] is None
    assert not (tmp_path / "run" / "candidates.jsonl").exists()
    assert not (tmp_path / "run" / LEDGER_FILENAME).exists()


def test_cli_commit_and_dry_run_mutually_exclusive(tmp_path):
    """--commit 与 --dry-run 必须互斥（argparse 确定性 fail closed）。"""
    proc = _run_cli(
        tmp_path, "--commit", "--dry-run",
        "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "conflict",
        "--occurred-at", "2026-08-12T10:00:00.000Z")
    assert proc.returncode != 0
    assert "not allowed with argument" in proc.stderr
    assert not (tmp_path / "run" / LEDGER_FILENAME).exists()


def test_cli_commit_enters_real_intake_fails_closed_isolated(tmp_path):
    """--commit 启用真实 intake 路径；隔离世界（无 canonical）-> 零写入。"""
    proc = _run_cli(
        tmp_path, "--commit",
        "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "cli commit isolated",
        "--project-id", "synthetic-project",
        "--source-ref", "synthetic://cli/commit-1",
        "--occurred-at", "2026-08-12T10:00:00.000Z")
    assert proc.returncode != 0  # 真实 intake 被 canonical 世界拒绝
    receipt = json.loads(proc.stdout)
    assert receipt["accepted"] is False
    assert receipt["candidate_would_be_created"] is False
    # 隔离世界零写入（ledger claim 后 intake 失败 -> release 恢复）
    run_dir = tmp_path / "run"
    assert not (run_dir / "candidates.jsonl").exists()
    assert not (run_dir / LEDGER_FILENAME).exists()


def test_cli_commit_without_occurred_at_rejected(tmp_path):
    """真实写必须显式 occurred_at（§17）。"""
    proc = _run_cli(
        tmp_path, "--commit",
        "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "no occurred at",
        "--source-ref", "synthetic://cli/no-ts-1")
    assert proc.returncode != 0
    receipt = json.loads(proc.stdout)
    assert receipt["accepted"] is False
    assert receipt["reason"].startswith("REAL_WRITE_REJECTED:")
    assert not (tmp_path / "run" / LEDGER_FILENAME).exists()


# ---------------------------------------------------------------------------
# default Python API -> zero Candidate（§26）
# ---------------------------------------------------------------------------
def test_emitter_default_dry_run_zero_candidate(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store))
    emitter = GenericEmitter(collector=collector)
    receipt = emitter.emit(fixture_event("task_started_valid"))
    assert receipt["accepted"] is True
    assert receipt["dry_run"] is True
    assert receipt["candidate_would_be_created"] is True
    assert receipt["candidate_id"] is None
    assert store.all() == [], "default emit 不得创建 Candidate"
    assert not (tmp_path / LEDGER_FILENAME).exists()


def test_collector_default_dry_run_zero_candidate(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store))
    receipt = collector.process(fixture_event("task_started_valid"))
    assert receipt["dry_run"] is True
    assert store.all() == []
    assert not (tmp_path / LEDGER_FILENAME).exists()


def test_non_dry_run_without_explicit_enable_blocked(tmp_path):
    """§16：non-dry-run 但未显式启用 real intake -> INTAKE_DISABLED。"""
    ledger = tmp_path / LEDGER_FILENAME
    collector = Collector(ledger_path=str(ledger))  # intake=None, enable=False
    receipt = collector.process(fixture_event("task_started_valid"),
                                dry_run=False)
    assert receipt["accepted"] is False
    assert receipt["reason"].startswith("INTAKE_DISABLED:")
    assert receipt["candidate_would_be_created"] is False
    assert receipt["dry_run"] is False
    assert not ledger.exists(), "INTAKE_DISABLED 不得写 ledger"
    assert not (tmp_path / "candidates.jsonl").exists()


# ---------------------------------------------------------------------------
# explicit commit -> controlled intake（§26）
# ---------------------------------------------------------------------------
def test_explicit_enable_real_intake_creates_candidate(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    receipt = collector.process(fixture_event("task_started_valid"),
                                dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["reason"] == "CANDIDATE_CREATED"
    assert receipt["candidate_id"]
    assert len(store.all()) == 1
    assert (tmp_path / LEDGER_FILENAME).exists()


def test_explicit_commit_via_emitter_creates_candidate(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    emitter = GenericEmitter(collector=collector)
    receipt = emitter.emit(fixture_event("task_started_valid"), dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["candidate_id"]
    assert len(store.all()) == 1


# ---------------------------------------------------------------------------
# missing stable source identity on real write -> BLOCK（§17）
# ---------------------------------------------------------------------------
def test_missing_source_identity_blocked_on_real_write(tmp_path, store):
    event = fixture_event("task_started_valid")
    del event["source_ref"]              # 无 source_ref
    event.pop("metadata", None)          # 无 report_id
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is False
    assert receipt["reason"].startswith("REAL_WRITE_REJECTED:")
    assert receipt["candidate_would_be_created"] is False
    assert store.all() == []
    assert not (tmp_path / LEDGER_FILENAME).exists(), "拒绝后不得写 ledger"


def test_report_id_counts_as_stable_identity(tmp_path, store):
    """metadata.report_id 是等价稳定生产者引用（§17）。"""
    event = fixture_event("task_started_valid")
    del event["source_ref"]
    event["metadata"] = {"report_id": "fixture-report-42"}
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is True
    assert len(store.all()) == 1


def test_emit_event_real_write_requires_explicit_occurred_at(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    emitter = GenericEmitter(collector=collector)
    receipt = emitter.emit_event(
        event_type="TASK_STARTED", source_type="MACHINE_GENERATED",
        summary="no explicit occurred_at",
        source_ref="synthetic://no-ts-1", dry_run=False)
    assert receipt["accepted"] is False
    assert receipt["reason"].startswith("REAL_WRITE_REJECTED:")
    assert store.all() == []
    assert not (tmp_path / LEDGER_FILENAME).exists()


# ---------------------------------------------------------------------------
# IDEMPOTENT（§18 / §26）
# ---------------------------------------------------------------------------
def test_retry_same_original_event_idempotent(tmp_path, store):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=make_store_intake(store),
                          enable_real_intake=True)
    first = collector.process(fixture_event("task_started_valid"),
                              dry_run=False)
    assert first["accepted"] is True
    # retry 重放完全相同的原始事件（same occurred_at / source_ref）
    second = collector.process(fixture_event("task_started_valid"),
                               dry_run=False)
    assert second["accepted"] is True
    assert second["duplicate"] is True
    assert second["candidate_would_be_created"] is False
    assert second["candidate_id"] is None
    assert second["event_key"] == first["event_key"]
    assert len(store.all()) == 1, "重放同一原始事件不得产生第二个 Candidate"


def test_retry_same_stable_key_across_instance_idempotent(tmp_path, store):
    ledger = str(tmp_path / LEDGER_FILENAME)
    intake = make_store_intake(store)
    c1 = Collector(ledger_path=ledger, intake=intake,
                   enable_real_intake=True)
    assert c1.process(fixture_event("task_started_valid"),
                      dry_run=False)["accepted"] is True
    c2 = Collector(ledger_path=ledger, intake=intake,
                   enable_real_intake=True)
    receipt = c2.process(fixture_event("duplicate_task_started"),
                         dry_run=False)
    assert receipt["duplicate"] is True
    assert len(store.all()) == 1


# ---------------------------------------------------------------------------
# dry-run -> zero ledger mutation / zero candidate / zero canonical（§26）
# ---------------------------------------------------------------------------
def test_dry_run_zero_mutation_everywhere(tmp_path, store):
    ledger = tmp_path / LEDGER_FILENAME
    collector = Collector(ledger_path=str(ledger),
                          intake=make_store_intake(store))
    receipt = collector.process(fixture_event("task_started_valid"),
                                dry_run=True)
    assert receipt["accepted"] is True
    assert receipt["dry_run"] is True
    assert receipt["candidate_would_be_created"] is True
    assert store.all() == []
    assert not ledger.exists(), "dry-run 不得写 ledger"
    # 锁目录为常驻基础设施（CandidateStore 同模式），允许存在；无业务写入
    # 随后真实受理仍可进行（dry-run 未消费事件）
    collector2 = Collector(ledger_path=str(ledger),
                           intake=make_store_intake(store),
                           enable_real_intake=True)
    real = collector2.process(fixture_event("task_started_valid"),
                              dry_run=False)
    assert real["accepted"] is True
    assert real["duplicate"] is False
    assert len(store.all()) == 1


def test_cli_main_returns_zero_for_dry_run(tmp_path, capsys, monkeypatch):
    """emitter.main() 直接调用：默认 dry-run 退出码 0 且零写入。"""
    monkeypatch.setenv("EMH_WORKSPACE", str(tmp_path / "console"))
    monkeypatch.setenv("EMH_RUN_DIR", str(tmp_path / "run"))
    code = emitter_cli_main([
        "emit", "--event-type", "TASK_STARTED",
        "--source-type", "MACHINE_GENERATED",
        "--summary", "main() default",
        "--source-ref", "synthetic://cli/main-1",
        "--occurred-at", "2026-08-12T10:00:00.000Z"])
    assert code == 0
    assert not (tmp_path / "run" / LEDGER_FILENAME).exists()
