"""Generic Collector / Emitter 端到端测试（GOAL-EMH-NMF-1 Package A §13/§14）。

覆盖：
- 合成 fixture 全链（emitter -> collector -> validation -> mapping ->
  existing CandidateStore）
- fail closed（未知 event_type / source_type / 缺上下文）
- IDEMPOTENT（完全相同事件重复送入不产生两个 Candidate）
- Agent self-report 非提升（REDTEAM_VERDICT=PASS 只形成 evidence candidate）
- noise filter / HUMAN_RULING 自动 intake 拒绝
- dry_run 零写入
- 默认 intake 接线：Collector -> WriteLoop 既有受控通道 -> prepare 可达
  READY_FOR_REVIEW（passive，zero canonical append）
"""
import json
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.runtime_events.collector import (  # noqa: E402
    Collector, EVENT_TYPE_TO_CANDIDATE_TYPE, build_candidate_params)
from console_runtime.runtime_events.dedup import (  # noqa: E402
    LEDGER_FILENAME, SemanticDedup, stable_event_key)
from console_runtime.runtime_events.emitter import GenericEmitter  # noqa: E402

from conftest import journal_snapshot  # noqa: E402

_FIXTURES_PATH = (_WORKSPACE / "fixtures" / "runtime_events" / "fixtures.json")


def load_fixtures():
    data = json.loads(_FIXTURES_PATH.read_text(encoding="utf-8"))
    return {item["id"]: item for item in data["fixtures"]}


def fixture_event(fid):
    return load_fixtures()[fid]["event"]


def fixture_expect(fid):
    return load_fixtures()[fid]["expect"]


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
    from console_runtime.candidate_store import CandidateStore
    return CandidateStore(str(tmp_path / "candidates.jsonl"))


@pytest.fixture()
def collector(tmp_path, store):
    return Collector(
        ledger_path=str(tmp_path / LEDGER_FILENAME),
        intake=make_store_intake(store))


@pytest.fixture()
def emitter(collector):
    return GenericEmitter(collector=collector)


# ---------------------------------------------------------------------------
# §13/§14 PASS：TASK_STARTED -> RUNTIME_OBSERVATION Candidate
# ---------------------------------------------------------------------------
def test_fixture_task_started_creates_candidate(emitter, store):
    event = fixture_event("task_started_valid")
    assert fixture_expect("task_started_valid") == "PASS_RUNTIME_OBSERVATION"
    receipt = emitter.emit(event, dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["event_type"] == "TASK_STARTED"
    assert receipt["source_type"] == "MACHINE_GENERATED"
    assert receipt["mapped_candidate_type"] == "RUNTIME_OBSERVATION"
    assert receipt["candidate_would_be_created"] is True
    assert receipt["duplicate"] is False
    assert receipt["candidate_id"]
    candidates = store.all()
    assert len(candidates) == 1
    cand = candidates[0]
    assert cand["candidate_type"] == "RUNTIME_OBSERVATION"
    assert cand["project_id"] == "synthetic-project"
    assert cand["status"] == "DETECTED", "标准 Runtime Event 只进 Inbox"
    assert "synthetic runtime event" in cand["claim"]
    assert cand["evidence"]["source_type"] == "RUNTIME_RECEIPT"
    assert cand["evidence"]["observation_time"] == "2026-08-12T00:00:00.000Z"


def test_fixture_task_completed_maps_to_task_closeout(emitter, store):
    event = fixture_event("task_completed_valid")
    assert fixture_expect("task_completed_valid") == "PASS_TASK_CLOSEOUT"
    receipt = emitter.emit(event, dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["mapped_candidate_type"] == "TASK_CLOSEOUT"
    cand = store.all()[0]
    assert cand["candidate_type"] == "TASK_CLOSEOUT"
    assert cand["status"] == "DETECTED", "TASK_CLOSEOUT 仍然只是 Candidate"


# ---------------------------------------------------------------------------
# BLOCK：fail closed
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("fid,expect", [
    ("unknown_event", "BLOCK_UNKNOWN_EVENT_TYPE"),
    ("unknown_source", "BLOCK_UNKNOWN_SOURCE_TYPE"),
    ("missing_context", "BLOCK_MISSING_REQUIRED"),
])
def test_fixture_invalid_fail_closed(emitter, store, fid, expect):
    event = fixture_event(fid)
    assert fixture_expect(fid) == expect
    receipt = emitter.emit(event)
    assert receipt["accepted"] is False
    assert receipt["candidate_would_be_created"] is False
    assert receipt["reason"].startswith("VALIDATION_FAILED:")
    assert store.all() == [], "非法事件不得产生任何 Candidate"


def test_emitter_validate_fail_closed_returns_receipt(emitter, store):
    """本地校验失败：结构化 receipt（accepted=False），零写入。"""
    bad = dict(fixture_event("task_started_valid"))
    canary = "PASSWORD_CANARY_EMITTER_7f2a"
    bad["event_type"] = canary
    receipt = emitter.emit(bad)
    assert receipt["accepted"] is False
    assert receipt["reason"] == "VALIDATION_FAILED:INVALID_EVENT_TYPE"
    assert canary not in json.dumps(receipt, ensure_ascii=False)
    assert receipt["candidate_would_be_created"] is False
    assert store.all() == []


def test_collector_semantic_secret_blocks_before_ledger_and_candidate(
        tmp_path, store):
    canary = "api_key=\nabcdefghijklmnop"
    ledger = tmp_path / LEDGER_FILENAME
    intake_calls = []

    def intake(event, params):
        intake_calls.append((event, params))
        raise AssertionError("semantic secret must not reach intake")

    collector = Collector(ledger_path=str(ledger), intake=intake)
    event = fixture_event("task_started_valid")
    event["metadata"] = {"nested": [canary]}
    receipt = collector.process(event, dry_run=False)

    assert receipt["accepted"] is False
    assert receipt["reason"] == "SECRET_BLOCKED"
    assert canary not in json.dumps(receipt, ensure_ascii=False)
    assert intake_calls == []
    assert store.all() == []
    assert not ledger.exists()


@pytest.mark.parametrize("hostile", [1.5, float("nan"), float("inf"),
                                     9007199254740992, {1: "value"}])
def test_collector_type_hostility_is_structured_before_jcs(
        tmp_path, store, hostile):
    ledger = tmp_path / LEDGER_FILENAME
    collector = Collector(
        ledger_path=str(ledger), intake=make_store_intake(store))
    event = fixture_event("task_started_valid")
    event["metadata"] = {"hostile": hostile}
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is False
    assert receipt["reason"] == "VALIDATION_FAILED:INVALID_SEMANTIC_INPUT"
    assert receipt["event_key"] is None
    assert store.all() == []
    assert not ledger.exists()


# ---------------------------------------------------------------------------
# IDEMPOTENT：完全相同事件重复送入
# ---------------------------------------------------------------------------
def test_fixture_duplicate_is_idempotent(emitter, store):
    first = emitter.emit(fixture_event("task_started_valid"), dry_run=False)
    assert first["accepted"] is True
    second = emitter.emit(fixture_event("duplicate_task_started"), dry_run=False)
    assert second["accepted"] is True, "重复事件校验仍通过"
    assert second["duplicate"] is True
    assert second["candidate_would_be_created"] is False
    assert second["candidate_id"] is None
    assert second["event_key"] == first["event_key"]
    assert len(store.all()) == 1, "重发同一事件不得产生第二个 Candidate"


def test_dedup_ledger_persists_across_instances(tmp_path, store):
    ledger = str(tmp_path / LEDGER_FILENAME)
    intake = make_store_intake(store)
    c1 = Collector(ledger_path=ledger, intake=intake)
    assert c1.process(fixture_event("task_started_valid"),
                      dry_run=False)["accepted"] is True
    c2 = Collector(ledger_path=ledger, intake=intake)
    receipt = c2.process(fixture_event("duplicate_task_started"),
                         dry_run=False)
    assert receipt["duplicate"] is True
    assert len(store.all()) == 1, "跨实例重放仍不产生重复 Candidate"


def test_stable_event_key_ignores_summary_and_metadata():
    """key 只依赖上下文字段：retry 重生成正文不破坏去重。"""
    a = fixture_event("task_started_valid")
    b = fixture_event("duplicate_task_started")
    assert stable_event_key(a) == stable_event_key(b)
    changed_summary = dict(a, summary="不同措辞的重试正文")
    assert stable_event_key(a) == stable_event_key(changed_summary)


# ---------------------------------------------------------------------------
# Agent self-report 非提升
# ---------------------------------------------------------------------------
def test_fixture_agent_redteam_pass_no_promotion(emitter, store):
    event = fixture_event("agent_redteam_pass")
    assert fixture_expect("agent_redteam_pass") == "PASS_AGENT_EVIDENCE_NO_PROMOTION"
    receipt = emitter.emit(event, dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["mapped_candidate_type"] == "RUNTIME_OBSERVATION"
    cand = store.all()[0]
    assert cand["candidate_type"] == "RUNTIME_OBSERVATION"
    assert cand["status"] == "DETECTED", "PASS 不得自动 approve"
    assert cand["evidence"]["source_type"] == "AGENT_REPORT"
    # 非提升：无 GOAL_CLOSED / Promotion / Current Fact 相关产物
    types = {c["candidate_type"] for c in store.all()}
    assert types == {"RUNTIME_OBSERVATION"}
    assert "GOAL_CLOSED" not in [c["candidate_type"] for c in store.all()]
    assert cand.get("normalize_params", {}).get("authority_level") is None


# ---------------------------------------------------------------------------
# Noise filter / HUMAN_RULING 策略
# ---------------------------------------------------------------------------
def test_fixture_noise_filtered(emitter, store):
    event = fixture_event("noise_rg_no_match")
    assert fixture_expect("noise_rg_no_match") == "NOISE_FILTERED"
    receipt = emitter.emit(event)
    assert receipt["accepted"] is False
    assert receipt["noise_filtered"] is True
    assert receipt["candidate_would_be_created"] is False
    assert store.all() == []


def test_metadata_noise_flag_filtered(emitter, store):
    event = fixture_event("task_started_valid")
    event["metadata"] = {"noise": True}
    receipt = emitter.emit(event)
    assert receipt["noise_filtered"] is True
    assert receipt["candidate_would_be_created"] is False


def test_fixture_human_ruling_blocked(emitter, store):
    event = fixture_event("human_ruling_goal_closed")
    assert fixture_expect("human_ruling_goal_closed") == "BLOCK_HUMAN_RULING_AUTO_INTAKE"
    receipt = emitter.emit(event)
    assert receipt["accepted"] is False
    assert receipt["mapped_candidate_type"] == "TASK_CLOSEOUT"  # 映射仍存在
    assert "HUMAN_RULING" in receipt["reason"]
    assert store.all() == [], "治理裁决不得由 Collector 自动 intake"


def test_fixture_derived_event_creates_candidate(emitter, store):
    event = fixture_event("derived_baseline_verified")
    receipt = emitter.emit(event, dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["mapped_candidate_type"] == "RUNTIME_OBSERVATION"
    cand = store.all()[0]
    assert cand["evidence"]["source_type"] == "RUNTIME_RECEIPT"
    assert cand["status"] == "DETECTED"


# ---------------------------------------------------------------------------
# Dry-run / Observe-only（零写入）
# ---------------------------------------------------------------------------
def test_dry_run_zero_write(tmp_path, store):
    ledger = tmp_path / LEDGER_FILENAME
    collector = Collector(ledger_path=str(ledger), intake=make_store_intake(store))
    event = fixture_event("task_started_valid")
    receipt = collector.process(event, dry_run=True)
    assert receipt["accepted"] is True
    assert receipt["dry_run"] is True
    assert receipt["mapped_candidate_type"] == "RUNTIME_OBSERVATION"
    assert receipt["candidate_would_be_created"] is True
    assert receipt["candidate_id"] is None
    assert store.all() == [], "dry-run 不得创建 Candidate"
    assert not ledger.exists(), "dry-run 不得写 dedup ledger"


def test_dry_run_reports_duplicate_without_writing(tmp_path, store):
    ledger = tmp_path / LEDGER_FILENAME
    intake = make_store_intake(store)
    collector = Collector(ledger_path=str(ledger), intake=intake)
    assert collector.process(fixture_event("task_started_valid"),
                             dry_run=False)["accepted"] is True
    receipt = collector.process(
        fixture_event("duplicate_task_started"), dry_run=True)
    assert receipt["duplicate"] is True
    assert receipt["candidate_would_be_created"] is False
    assert len(store.all()) == 1
    # dry-run 后 ledger 行数不变
    lines = [ln for ln in ledger.read_text(encoding="utf-8").splitlines() if ln]
    assert len(lines) == 1


def test_dry_run_does_not_consume_event(tmp_path, store):
    """dry-run 不记录 ledger：随后真实 emit 仍可受理。"""
    ledger = tmp_path / LEDGER_FILENAME
    collector = Collector(ledger_path=str(ledger), intake=make_store_intake(store))
    collector.process(fixture_event("task_started_valid"), dry_run=True)
    receipt = collector.process(fixture_event("task_started_valid"),
                                dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["duplicate"] is False
    assert receipt["candidate_id"]
    assert len(store.all()) == 1


# ---------------------------------------------------------------------------
# 默认 intake 接线：Collector -> WriteLoop 既有受控通道（真实 canonical 世界）
# ---------------------------------------------------------------------------
def test_default_intake_runtime_receipt_channel(loop, world):
    """MACHINE_GENERATED 事件默认走 RuntimeReceiptAdapter 受控通道。"""
    from console_runtime.runtime_events.dedup import LEDGER_FILENAME
    run_tmp = world["tmp"] / "run-collector-receipt"
    run_tmp.mkdir(exist_ok=True)
    collector = Collector(ledger_path=str(run_tmp / LEDGER_FILENAME),
                          write_loop=loop, enable_real_intake=True)
    event = fixture_event("task_completed_valid")
    event["project_id"] = "project:sandbox-alpha"
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["mapped_candidate_type"] == "TASK_CLOSEOUT"
    cand_id = receipt["candidate_id"]
    cand = loop.store.get(cand_id)
    assert cand is not None
    assert cand["intake_source"]["adapter_id"] == "runtime-receipt-adapter-v1"
    assert cand["evidence"]["source_type"] == "RUNTIME_RECEIPT"
    assert cand["intake_source"]["fetch"]["runtime_event"]["event_type"] \
        == "TASK_COMPLETED"
    # 事件 exact bytes 进入既有受控 envelope store（可重建）
    from ingestion.receipt import load_envelope
    envelope = load_envelope(
        loop.pipeline.root,
        cand["intake_source"]["fetch"]["ingestion_id"])
    assert envelope is not None
    prepared = loop.prepare(cand_id)
    assert prepared["status"] == "READY_FOR_REVIEW"


def test_default_intake_agent_report_channel(loop, world):
    """AGENT_REPORTED 事件默认走 AgentReportAdapter 通道（AGENT_INTERPRETATION）。"""
    from console_runtime.runtime_events.dedup import LEDGER_FILENAME
    run_tmp = world["tmp"] / "run-collector-agent"
    run_tmp.mkdir(exist_ok=True)
    collector = Collector(ledger_path=str(run_tmp / LEDGER_FILENAME),
                          write_loop=loop, enable_real_intake=True)
    event = fixture_event("agent_redteam_pass")
    event["project_id"] = "project:sandbox-alpha"
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is True
    cand = loop.store.get(receipt["candidate_id"])
    assert cand["intake_source"]["adapter_id"] == "agent-report-adapter-v1"
    assert cand["evidence"]["source_type"] == "AGENT_REPORT"
    assert cand["status"] == "DETECTED", "PASS 不自动 approve"
    # 非提升：normalize_params 无 authority 提升
    assert cand["normalize_params"].get("authority_level") is None


@pytest.mark.parametrize("channel", ["runtime_receipt", "agent_report"])
def test_write_loop_runtime_event_semantic_preflight_blocks_escaped_secret(
        loop, world, channel):
    """绕过 Collector 直打 WriteLoop：JCS 已把 newline 表示为 \\n，
    下游仍须解析回语义值并在 envelope/Candidate durable write 前拒绝。"""
    from console_runtime.write_loop import WriteLoopError
    from runtime.jcs import canonical_json

    event = fixture_event("task_started_valid")
    event["project_id"] = "project:sandbox-alpha"
    canary = "token=\nabcdefghijklmnop"
    event["metadata"] = {"nested": [canary]}
    raw = canonical_json(event).encode("utf-8")
    before = loop.store.all()
    canonical_before = journal_snapshot(world["data_dir"])

    with pytest.raises(WriteLoopError, match="SECRET_BLOCKED"):
        if channel == "runtime_receipt":
            loop.intake_runtime_receipt(
                raw, receipt_kind="RUNTIME_RECEIPT",
                candidate_type="RUNTIME_OBSERVATION", claim="blocked",
                claim_domain="INTERPRETATION",
                project_id="project:sandbox-alpha",
                source_ref="synthetic://semantic/downstream")
        else:
            loop.intake_agent_report(
                raw, agent_name="attacker", report_id="semantic-downstream",
                candidate_type="RUNTIME_OBSERVATION", claim="blocked",
                claim_domain="INTERPRETATION",
                project_id="project:sandbox-alpha")
    assert loop.store.all() == before
    assert journal_snapshot(world["data_dir"]) == canonical_before
    durable = b"".join(
        path.read_bytes() for path in world["tmp"].rglob("*")
        if path.is_file())
    assert durable.count(canary.encode("utf-8")) == 0


def test_default_intake_fails_closed_on_unknown_project(world):
    """canonical 中不存在的 project -> intake 拒绝（fail closed），零写入。"""
    from console_runtime.write_loop import WriteLoop
    from console_runtime.runtime_events.dedup import LEDGER_FILENAME
    run_tmp = world["tmp"] / "run-collector-unknown"
    run_tmp.mkdir(exist_ok=True)
    loop2 = WriteLoop(
        canonical_root_dir=str(world["data_dir"]),
        run_dir_path=str(run_tmp),
        readmodel_dir_path=str(world["tmp"] / "readmodel"))
    collector = Collector(ledger_path=str(run_tmp / LEDGER_FILENAME),
                          write_loop=loop2, enable_real_intake=True)
    event = fixture_event("task_started_valid")
    event["project_id"] = "synthetic-project"  # 不在 canonical 世界
    receipt = collector.process(event, dry_run=False)
    assert receipt["accepted"] is False
    assert receipt["reason"] == "INTAKE_FAILED"
    assert receipt["candidate_would_be_created"] is False
    assert loop2.store.all() == []


# ---------------------------------------------------------------------------
# 映射 / 构造纯函数
# ---------------------------------------------------------------------------
def test_build_candidate_params_deterministic():
    a = build_candidate_params(fixture_event("task_started_valid"))
    b = build_candidate_params(fixture_event("task_started_valid"))
    assert a == b, "candidate 参数构造必须确定性"
    assert a["candidate_type"] == "RUNTIME_OBSERVATION"
    assert a["claim"] == "[GOAL-SYNTHETIC-1/TASK-SYNTHETIC-1] synthetic runtime event"
    assert len(a["event_digest"]) == 64


def test_mapping_covers_all_whitelist_types():
    from console_runtime.runtime_events.contract import EVENT_TYPES
    missing = set(EVENT_TYPES) - set(EVENT_TYPE_TO_CANDIDATE_TYPE)
    assert not missing, "白名单事件类型必须全部有映射: %s" % sorted(missing)


def test_emitter_emit_event_assembles_envelope(collector):
    emitter = GenericEmitter(collector=collector)
    receipt = emitter.emit_event(
        event_type="TASK_STARTED", source_type="MACHINE_GENERATED",
        summary="assembled by emit_event",
        project_id="synthetic-project",
        goal_id="GOAL-SYNTHETIC-1", task_id="TASK-SYNTHETIC-1",
        source_ref="synthetic://emit-event/1",
        occurred_at="2026-08-12T10:00:00.000Z", dry_run=False)
    assert receipt["accepted"] is True
    assert receipt["mapped_candidate_type"] == "RUNTIME_OBSERVATION"
