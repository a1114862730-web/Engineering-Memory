"""Runtime Capture e2e 测试（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §63）。

覆盖既有管线全链路（禁止第二套 pipeline）：
  Sensor 事件 -> Bridge.capture(commit) -> DurableOutbox -> Submitter
  -> GenericEmitter -> GenericCollector（noise/dedup/mapping/claim）
  -> intake -> 既有 CandidateStore（DETECTED）

关键场景：
- Guard / AgentReceipt / GitCloseout Sensor 事件真实链路 -> Candidate
- 临时 intake 失败 -> PENDING 保留 -> 恢复后 flush -> Candidate
- duplicate retry（同 stable key 跨实例）-> ACKNOWLEDGED_DUPLICATE 幂等
- noise / HUMAN_RULING 自动拒绝通道（fail closed，零 Candidate）

全部 isolated tmp world（ledger + CandidateStore + outbox 均指向 tmp）。
"""
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.candidate_store import CandidateStore  # noqa: E402
from console_runtime.runtime_capture.bridge import (  # noqa: E402
    RuntimeCaptureBridge)
from console_runtime.runtime_capture.outbox import (  # noqa: E402
    DurableOutbox, STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
    STATUS_FILTERED, STATUS_PENDING)
from console_runtime.runtime_capture.sensor_contract import (  # noqa: E402
    build_agent_receipt_event, build_git_closeout_event,
    build_guard_completed_event, build_guard_started_event, probe_git_facts)
from console_runtime.runtime_capture.submitter import Submitter  # noqa: E402
from console_runtime.runtime_events.collector import Collector  # noqa: E402
from console_runtime.runtime_events.dedup import (  # noqa: E402
    LEDGER_FILENAME, stable_event_key)
from console_runtime.runtime_events.emitter import GenericEmitter  # noqa: E402


def make_store_intake(store):
    """fixture 用 intake：直接进入 isolated CandidateStore（既有模式）。"""
    def intake(event, params):
        return store.create(
            candidate_type=params["candidate_type"],
            project_id=params["project_id"],
            room_id=event.get("room_id") or "room:synthetic",
            claim=params["claim"],
            claim_domain=params["claim_domain"],
            evidence=params["evidence"],
            sensitivity_hint="NONE",
            extra={"intake_method": "runtime_capture_e2e",
                   "runtime_event": {
                       "event_type": event["event_type"],
                       "source_type": event["source_type"],
                       "goal_id": event.get("goal_id"),
                       "task_id": event.get("task_id")}})
    return intake


class FailingIntake:
    """可编程 intake：第一次抛异常（模拟 EMH 临时不可达），之后放行。"""

    def __init__(self, store, fail_first=1):
        self.store = store
        self._failures_left = fail_first

    def __call__(self, event, params):
        if self._failures_left > 0:
            self._failures_left -= 1
            raise RuntimeError("simulated intake outage")
        return make_store_intake(self.store)(event, params)


def make_submitter(tmp_path, store, intake=None):
    collector = Collector(ledger_path=str(tmp_path / LEDGER_FILENAME),
                          intake=intake or make_store_intake(store),
                          enable_real_intake=True)
    return Submitter(emitter=GenericEmitter(collector=collector))


@pytest.fixture()
def store(tmp_path):
    return CandidateStore(str(tmp_path / "candidates.jsonl"))


@pytest.fixture()
def healthy_submitter(tmp_path, store):
    return make_submitter(tmp_path, store)


def _git(repo, *args):
    import subprocess
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=test",
         "-c", "user.email=test@test", "-c", "commit.gpgsign=false"]
        + list(args),
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60)


@pytest.fixture()
def git_repo(tmp_path):
    """isolated 干净 git repo（一个 init commit）。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "file.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


# ---------------------------------------------------------------------------
# Sensor -> Candidate 全链路（§63）
# ---------------------------------------------------------------------------
def test_e2e_guard_started_full_chain(tmp_path, store, healthy_submitter):
    bridge = RuntimeCaptureBridge(outbox=DurableOutbox(str(tmp_path / "outbox")),
                                  submitter=healthy_submitter)
    event = build_guard_started_event(
        task_id="TASK-E2E-1", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc123", approved_write_count=2,
        guard_session_ref="s1", research_only=True, session_digest="d1",
        occurred_at="2026-08-12T00:00:00.000Z")
    result = bridge.capture(event, commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED
    assert result["accepted"] is True
    assert result["collector_receipt"]["candidate_id"]
    assert bridge.status()["pending_count"] == 0
    candidates = store.all()
    assert len(candidates) == 1
    assert candidates[0]["candidate_type"] == "RUNTIME_OBSERVATION"
    assert candidates[0]["audit"]["intake_method"] == "runtime_capture_e2e"
    assert "execution guard session established" in candidates[0]["claim"]


def test_e2e_guard_completed_maps_task_closeout(tmp_path, store,
                                                healthy_submitter):
    event = build_guard_completed_event(
        task_id="TASK-E2E-2", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc123", changed_file_count=3,
        targeted_test_result="PASS: 9 passed", guard_result="PASS",
        completion_digest="d2", occurred_at="2026-08-12T00:00:00.000Z")
    bridge = RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=healthy_submitter)
    result = bridge.capture(event, commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED
    assert store.all()[0]["candidate_type"] == "TASK_CLOSEOUT"


def test_e2e_agent_receipt_full_chain(tmp_path, store, healthy_submitter):
    event = build_agent_receipt_event({
        "actor": "codex", "project": "project:quant",
        "goal": "GOAL-E2E", "task": "TASK-E2E-3",
        "receipt_type": "TASK_REPORT", "summary": "e2e agent report",
        "source_ref": "agent-receipt://codex/e2e-3",
        "occurred_at": "2026-08-12T00:00:00.000Z"})
    bridge = RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=healthy_submitter)
    result = bridge.capture(event, commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED
    candidates = store.all()
    assert len(candidates) == 1
    assert candidates[0]["evidence"]["source_type"] == "AGENT_REPORT"
    assert candidates[0]["audit"]["intake_method"] == "runtime_capture_e2e"


def test_e2e_control_char_secret_zero_durable_artifacts(
        tmp_path, store, healthy_submitter):
    """重放旧突破方向：capture 后仍调用 flush，并扫描 outbox/ledger/
    CandidateStore；semantic secret 不得跨过第一层或形成任何 durable canary。"""
    canary = "api_key=\nabcdefghijklmnop"
    event = build_guard_started_event(
        task_id="TASK-SECRET-E2E", goal_id="GOAL-SECRET-E2E",
        project_id="project:quant", baseline_head="abc123",
        approved_write_count=0, guard_session_ref="semantic-secret-e2e",
        research_only=True, session_digest="secret-e2e",
        occurred_at="2026-08-12T00:00:00.000Z")
    event["summary"] = "surrounding " + canary + " text"
    event["metadata"]["nested_attack"] = [canary]
    outbox = DurableOutbox(str(tmp_path / "outbox-secret"))
    bridge = RuntimeCaptureBridge(outbox=outbox, submitter=healthy_submitter)

    capture_result = bridge.capture(event, commit=True, submit=True)
    flush_result = bridge.flush()

    assert capture_result["accepted"] is False
    assert capture_result["reason"].startswith("SECRET_BLOCKED")
    assert flush_result["flushed"] == 0
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 0
    assert outbox.status()["quarantine_count"] == 0
    assert store.all() == []
    durable = b"".join(
        path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    assert durable.count(canary.encode("utf-8")) == 0


def test_e2e_git_closeout_full_chain(tmp_path, store, healthy_submitter,
                                     git_repo):
    facts = probe_git_facts(git_repo)
    event = build_git_closeout_event(facts, project_id="project:quant")
    bridge = RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=healthy_submitter)
    result = bridge.capture(event, commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED
    candidates = store.all()
    assert len(candidates) == 1
    assert candidates[0]["candidate_type"] == "TASK_CLOSEOUT"
    assert "git closeout verified" in candidates[0]["claim"]


# ---------------------------------------------------------------------------
# 临时失败 -> pending -> 恢复后 flush（§49/§63）
# ---------------------------------------------------------------------------
def test_e2e_temporary_intake_failure_then_flush(tmp_path, store):
    outbox = DurableOutbox(str(tmp_path / "outbox"))
    failing = make_submitter(tmp_path, store, intake=FailingIntake(store))
    bridge = RuntimeCaptureBridge(outbox=outbox, submitter=failing)
    event = build_guard_started_event(
        task_id="TASK-E2E-4", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc", approved_write_count=0,
        guard_session_ref="s4", research_only=True, session_digest="d4",
        occurred_at="2026-08-12T00:00:00.000Z")
    result = bridge.capture(event, commit=True)
    # intake 首次失败 -> INTAKE_FAILED -> PENDING 保留（不丢失）
    assert result["outbox_status"] == STATUS_PENDING
    assert "INTAKE_FAILED" in result["reason"]
    assert outbox.status()["pending_count"] == 1
    assert store.all() == []
    # EMH 恢复后 flush（healthy submitter；claim 已被 release，可安全 retry）
    healthy = make_submitter(tmp_path, store)
    flush_result = RuntimeCaptureBridge(outbox=outbox,
                                        submitter=healthy).flush()
    assert flush_result["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED
    assert outbox.status()["pending_count"] == 0
    assert len(store.all()) == 1


def test_e2e_duplicate_retry_idempotent(tmp_path, store, healthy_submitter):
    """同 stable key 重放（跨实例）-> duplicate，候选不重复（幂等）。"""
    outbox = DurableOutbox(str(tmp_path / "outbox"))
    event = build_guard_started_event(
        task_id="TASK-E2E-5", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc", approved_write_count=0,
        guard_session_ref="s5", research_only=True, session_digest="d5",
        occurred_at="2026-08-12T00:00:00.000Z")
    first = RuntimeCaptureBridge(outbox=outbox,
                                 submitter=healthy_submitter).capture(
                                     event, commit=True)
    assert first["outbox_status"] == STATUS_ACKNOWLEDGED
    # 重放原始事件（不重新生成 occurred_at / source_ref）
    second = RuntimeCaptureBridge(outbox=outbox,
                                  submitter=healthy_submitter).capture(
                                      event, commit=True)
    assert second["outbox_status"] == STATUS_ACKNOWLEDGED_DUPLICATE
    assert second["accepted"] is True
    assert len(store.all()) == 1
    assert outbox.status()["pending_count"] == 0


# ---------------------------------------------------------------------------
# fail-closed 通道（§63：noise / HUMAN_RULING 零 Candidate）
# ---------------------------------------------------------------------------
def test_e2e_noise_filtered_zero_candidate(tmp_path, store, healthy_submitter):
    event = build_guard_started_event(
        task_id="TASK-E2E-6", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc", approved_write_count=0,
        guard_session_ref="s6", research_only=True, session_digest="d6",
        occurred_at="2026-08-12T00:00:00.000Z")
    event["summary"] = "rg: no matches found"  # 命中保守机械噪声模式
    bridge = RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=healthy_submitter)
    result = bridge.capture(event, commit=True)
    assert result["outbox_status"] == STATUS_FILTERED
    assert store.all() == []
    assert bridge.status()["pending_count"] == 0


def test_e2e_human_ruling_never_auto_intake(tmp_path, store, healthy_submitter):
    """治理裁决必须人工通道：Collector 拒绝自动 intake（fail closed）。"""
    event = build_guard_completed_event(
        task_id="TASK-E2E-7", goal_id="GOAL-E2E", project_id="project:quant",
        baseline_head="abc", changed_file_count=0,
        targeted_test_result="n/a", guard_result="PASS",
        completion_digest="d7", occurred_at="2026-08-12T00:00:00.000Z")
    event["source_type"] = "HUMAN_RULING"  # 恶意/错误输入模拟
    bridge = RuntimeCaptureBridge(
        outbox=DurableOutbox(str(tmp_path / "outbox")),
        submitter=healthy_submitter)
    result = bridge.capture(event, commit=True)
    # HUMAN_RULING 是确定性治理过滤（不是契约失败）-> FILTERED，零 Candidate
    assert result["outbox_status"] == STATUS_FILTERED
    assert store.all() == []
    assert bridge.status()["pending_count"] == 0
