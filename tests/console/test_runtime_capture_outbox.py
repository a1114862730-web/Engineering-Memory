"""Runtime Capture Outbox 单元测试（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §59）。

覆盖：capture 顺序（validate -> key -> persist -> fsync -> submit -> receipt
-> remove pending）、状态机（PENDING/ACKNOWLEDGED/ACKNOWLEDGED_DUPLICATE/
FILTERED/QUARANTINED/REJECT）、flush 单坏事件不阻断、secret gate、稳定
identity、原子写（无 .tmp 残留）、status 只读轻量。

全部使用 isolated tmp world；禁止触碰 production canonical / CandidateStore。
"""
import json
import sys
from pathlib import Path

import pytest

_WORKSPACE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_WORKSPACE))
sys.path.insert(0, str(_WORKSPACE / "console"))

from console_runtime.runtime_capture.bridge import (  # noqa: E402
    RuntimeCaptureBridge)
from console_runtime.runtime_capture.outbox import (  # noqa: E402
    DurableOutbox, STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
    STATUS_FILTERED, STATUS_PENDING, STATUS_QUARANTINED, STATUS_REJECT)
from console_runtime.runtime_events.dedup import stable_event_key  # noqa: E402


def valid_event(**overrides):
    event = {
        "runtime_event_version": "0.1",
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": "2026-08-12T00:00:00.000Z",
        "summary": "synthetic task started",
        "project_id": "synthetic-project",
        "goal_id": "GOAL-SYNTHETIC-1",
        "task_id": "TASK-SYNTHETIC-1",
        "source_ref": "synthetic://bridge/unit-1",
    }
    event.update(overrides)
    return event


class FakeSubmitter:
    """可编程 submitter：按序返回预设 collector receipt 或抛异常。"""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def submit(self, event):
        self.calls.append(event)
        if not self.results:
            raise RuntimeError("unexpected submit")
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result


def collector_receipt(accepted, reason=None, duplicate=False,
                      candidate_id=None):
    return {
        "accepted": accepted, "reason": reason,
        "duplicate": duplicate, "candidate_id": candidate_id,
        "event_key": "k", "mapped_candidate_type": "RUNTIME_OBSERVATION",
    }


@pytest.fixture()
def outbox(tmp_path):
    return DurableOutbox(str(tmp_path / "outbox"))


@pytest.fixture()
def bridge(outbox):
    return RuntimeCaptureBridge(outbox=outbox)


# ---------------------------------------------------------------------------
# capture：dry-run / fail-closed / 顺序
# ---------------------------------------------------------------------------
def test_capture_dry_run_zero_write(bridge, outbox, tmp_path):
    result = bridge.capture(valid_event())
    assert result["accepted"] is True
    assert result["dry_run"] is True
    assert result["reason"] == "DRY_RUN"
    assert result["outbox_status"] == STATUS_PENDING
    # 零写入：pending 目录不存在或为空
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 0
    assert outbox.status()["quarantine_count"] == 0


def test_capture_invalid_event_reject(bridge, outbox):
    canary = "PASSWORD_CANARY_CAPTURE_RECEIPT_91e4"
    result = bridge.capture(valid_event(event_type=canary),
                            commit=True)
    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"] == "VALIDATION_FAILED:INVALID_EVENT_TYPE"
    assert canary not in json.dumps(result, ensure_ascii=False)
    assert result["event_type"] is None
    assert result["source_type"] is None
    assert result["source_ref"] is None
    assert result["event_key"] is None
    assert outbox.status()["pending_count"] == 0


def test_capture_real_write_requires_occurred_at(bridge, outbox):
    event = valid_event()
    del event["occurred_at"]
    result = bridge.capture(event, commit=True)
    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"] == "VALIDATION_FAILED:MISSING_REQUIRED_FIELD"
    assert result["detail"]["safe_field"] == "occurred_at"
    assert outbox.status()["pending_count"] == 0


def test_capture_real_write_requires_stable_source_ref(bridge, outbox):
    event = valid_event()
    del event["source_ref"]
    result = bridge.capture(event, commit=True)
    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert "REAL_WRITE_REJECTED" in result["reason"]
    assert outbox.status()["pending_count"] == 0


def test_capture_metadata_report_id_counts_as_stable_ref(bridge, outbox):
    event = valid_event()
    del event["source_ref"]
    event["metadata"] = {"report_id": "report-1"}
    result = bridge.capture(event, commit=True, submit=False)
    assert result["accepted"] is True
    assert result["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1


def test_capture_persist_before_submit_order(outbox):
    """persist 必须在 submit 之前（§14；§51 原子性）。"""
    calls = []

    class RecordingSubmitter:
        def submit(self, event):
            calls.append(outbox.status()["pending_count"])
            return collector_receipt(True, "CANDIDATE_CREATED")

    bridge = RuntimeCaptureBridge(outbox=outbox,
                                  submitter=RecordingSubmitter())
    bridge.capture(valid_event(), commit=True)
    assert calls == [1], "submit 时事件必须已 durable persist"


# ---------------------------------------------------------------------------
# 状态机（§18）
# ---------------------------------------------------------------------------
def test_capture_acknowledged(bridge, outbox):
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(True, "CANDIDATE_CREATED"))).capture(
                valid_event(), commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED
    assert result["captured"] is True
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1


def test_capture_acknowledged_duplicate(bridge, outbox):
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(True, "DUPLICATE_RUNTIME_EVENT",
                              duplicate=True))).capture(valid_event(),
                                                         commit=True)
    assert result["outbox_status"] == STATUS_ACKNOWLEDGED_DUPLICATE
    assert result["accepted"] is True
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1


def test_capture_submit_failure_keeps_pending(bridge, outbox):
    event = valid_event()
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            RuntimeError("intake temporarily down"))).capture(event,
                                                               commit=True)
    assert result["outbox_status"] == STATUS_PENDING
    assert result["accepted"] is True
    assert "SUBMIT_FAILED" in result["reason"]
    # durable：pending 保留，事件不丢失
    assert outbox.status()["pending_count"] == 1
    assert outbox.status()["last_submit_ok"] is False
    assert outbox.status()["last_error"] is not None
    entry = outbox.load_pending_entry(stable_event_key(event))
    assert entry is not None and entry["event"]["event_type"] == "TASK_STARTED"


def test_capture_noise_filtered(bridge, outbox):
    event = valid_event(summary="rg: no matches found")
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(False,
                              "NOISE_FILTERED: summary 命中模式"))).capture(
                                  event, commit=True)
    assert result["outbox_status"] == STATUS_FILTERED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1


def test_capture_permanent_failure_quarantined(bridge, outbox):
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(False,
                              "VALIDATION_FAILED:INVALID_EVENT_TYPE"))).capture(
                                  valid_event(), commit=True)
    assert result["outbox_status"] == STATUS_QUARANTINED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    qdir = outbox.quarantine_dir
    qfiles = list(qdir.glob("*.json"))
    assert len(qfiles) == 1
    q = json.loads(qfiles[0].read_text(encoding="utf-8"))
    # Final Closure §2（P0）：quarantine 只存 sanitized metadata——
    # source hash / size / fixed diagnostic，无 raw payload / raw exception
    assert q["stable_event_key_if_known"] and q["reason_code"]
    assert q["source_sha256"] and q["source_size"]
    assert "event" not in q
    assert "reason" not in q
    assert q["safe_context"] is None


def test_capture_intake_failed_retryable(bridge, outbox):
    result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(False, "INTAKE_FAILED: err"))).capture(
                valid_event(), commit=True)
    assert result["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1


# ---------------------------------------------------------------------------
# secret gate（§45）
# ---------------------------------------------------------------------------
def test_capture_secret_shape_rejected(bridge, outbox):
    event = valid_event(summary="token=sk-abc123secret456 raw credential")
    result = bridge.capture(event, commit=True, submit=False)
    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert "SECRET_BLOCKED" in result["reason"]
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 0


def test_capture_metadata_secret_shape_rejected(bridge, outbox):
    event = valid_event(metadata={"api_key": "Bearer eyJhbGciOiJIUzI1NiJ9.secret"})
    result = bridge.capture(event, commit=True, submit=False)
    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert "SECRET_BLOCKED" in result["reason"]
    assert outbox.status()["pending_count"] == 0


@pytest.mark.parametrize("field", [
    "project_id", "goal_id", "task_id", "actor", "source_ref",
    "evidence_refs", "summary", "metadata",
])
def test_capture_secret_gate_covers_complete_untrusted_surface(
        outbox, field):
    """P0 delta：所有外部可控 capture 字段统一在 durable write 前扫描。"""
    canary = "api_key=secretcanary%s00000001" % field.replace("_", "")
    event = valid_event(actor="codex", evidence_refs=["evidence:normal"],
                        metadata={"nested": {"note": "normal"}})
    if field == "evidence_refs":
        event[field] = ["evidence:normal", canary]
    elif field == "metadata":
        event[field] = {"nested": {"credential": canary}}
    else:
        event[field] = canary
    submitter = FakeSubmitter()
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=submitter).capture(
            event, commit=True, submit=True)

    assert result["accepted"] is False
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"].startswith("SECRET_BLOCKED")
    assert canary not in json.dumps(result, ensure_ascii=False)
    assert submitter.calls == [], "secret event 不得到达 submit/Candidate 路径"
    status = outbox.status()
    assert status["pending_count"] == 0
    assert status["receipt_count"] == 0
    assert status["quarantine_count"] == 0
    durable = b"".join(
        path.read_bytes() for path in outbox.root.rglob("*")
        if path.is_file())
    assert canary.encode("utf-8") not in durable


def test_capture_secret_gate_benign_surface_control(outbox):
    """统一扫描面不能误杀正常 project/task/source/evidence/metadata。"""
    event = valid_event(
        project_id="project:quant-research-workbench",
        goal_id="GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1",
        task_id="FINAL-BLOCKER-REMEDIATION",
        actor="codex",
        source_ref="guard:FINAL-BLOCKER-REMEDIATION:complete:abc123",
        summary="runtime capture blocker remediation completed",
        evidence_refs=["evidence:test:runtime-capture"],
        metadata={"nested": {"status": "verified"}})
    result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert result["accepted"] is True
    assert result["outbox_status"] == STATUS_PENDING
    assert result["reason"] == "OUTBOX_ONLY"
    assert outbox.status()["pending_count"] == 1


@pytest.mark.parametrize("separator", [
    "\n", "\t", "\r", "\n\t\r", "\u2028", "\u2029",
])
def test_capture_semantic_secret_representation_attacks_zero_artifacts(
        outbox, separator):
    canary = "api_key=" + separator + "abcdefghijklmnop"
    event = valid_event(
        summary="surrounding before " + canary + " surrounding after",
        metadata={"nested": ["safe", {"value": canary}]},
        evidence_refs=["safe://evidence", canary])
    submitter = FakeSubmitter()
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=submitter).capture(
            event, commit=True, submit=True)

    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"].startswith("SECRET_BLOCKED")
    assert submitter.calls == []
    durable = b"".join(path.read_bytes() for path in outbox.root.rglob("*")
                       if path.is_file())
    assert durable.count(canary.encode("utf-8")) == 0
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 0
    assert outbox.status()["quarantine_count"] == 0


def test_capture_semantic_secret_in_metadata_key_and_multiple_fields(outbox):
    canary = "password=\nabcdefghijklmnop"
    event = valid_event(
        summary=canary,
        evidence_refs=[canary],
        metadata={canary: {"nested": [canary]}})
    result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"].startswith("SECRET_BLOCKED")
    assert canary not in json.dumps(result, ensure_ascii=False)
    assert not any(path.is_file() for path in outbox.root.rglob("*"))


@pytest.mark.parametrize("value,reason_code", [
    (1.5, "FLOAT_FORBIDDEN"),
    (float("nan"), "FLOAT_FORBIDDEN"),
    (float("inf"), "FLOAT_FORBIDDEN"),
    (9007199254740992, "INTEGER_OUT_OF_RANGE"),
    ({1: "hostile"}, "NON_STRING_KEY"),
    (("tuple",), "UNSUPPORTED_TYPE"),
    (b"bytes", "UNSUPPORTED_TYPE"),
])
def test_capture_type_hostility_structured_fail_closed_zero_artifacts(
        outbox, value, reason_code):
    event = valid_event(metadata={"hostile": value})
    result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"] == "VALIDATION_FAILED:INVALID_SEMANTIC_INPUT"
    assert result["detail"]["semantic_reason_code"] == reason_code
    assert result["event_key"] is None
    assert not any(path.is_file() for path in outbox.root.rglob("*"))


def test_capture_null_bool_and_safe_integer_are_not_over_rejected(outbox):
    event = valid_event(metadata={
        "null": None, "bool": True, "integer": 9007199254740991})
    result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert result["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1


def test_capture_cycles_and_deep_structures_are_total_zero_artifacts(outbox):
    cycle = []
    cycle.append(cycle)
    event = valid_event(metadata={"cycle": cycle})
    cycle_result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert cycle_result["detail"]["semantic_reason_code"] == "CYCLIC_STRUCTURE"

    deep = "leaf"
    for _ in range(70):
        deep = [deep]
    deep_result = RuntimeCaptureBridge(outbox=outbox).capture(
        valid_event(metadata={"deep": deep}), commit=True, submit=False)
    assert deep_result["detail"]["semantic_reason_code"] == \
        "MAX_DEPTH_EXCEEDED"
    assert not any(path.is_file() for path in outbox.root.rglob("*"))


def test_capture_non_string_top_key_returns_structured_validation_receipt(outbox):
    event = valid_event()
    event[1] = "hostile"
    result = RuntimeCaptureBridge(outbox=outbox).capture(
        event, commit=True, submit=False)
    assert result["outbox_status"] == STATUS_REJECT
    assert result["reason"] == "VALIDATION_FAILED:INVALID_FIELD_TYPE"
    assert result["event_key"] is None
    assert not any(path.is_file() for path in outbox.root.rglob("*"))


# ---------------------------------------------------------------------------
# stable identity（§17）与原子性（§51）
# ---------------------------------------------------------------------------
def test_same_stable_key_single_pending(bridge, outbox):
    event_a = valid_event()
    event_b = valid_event(summary="different summary text, same context")
    assert stable_event_key(event_a) == stable_event_key(event_b)
    bridge.capture(event_a, commit=True, submit=False)
    bridge.capture(event_b, commit=True, submit=False)
    assert outbox.status()["pending_count"] == 1
    # 同 key 只允许一份逻辑 pending（§17）
    assert len(outbox.load_pending()) == 1


def test_no_partial_files_after_persist(bridge, outbox):
    bridge.capture(valid_event(), commit=True, submit=False)
    leftovers = [p for p in outbox.pending_dir.glob("*")
                 if p.name.endswith(".partial")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# flush（§19/§49）：一个坏事件不得阻断全部队列
# ---------------------------------------------------------------------------
def test_flush_skips_bad_event_and_submits_rest(bridge, outbox):
    good = valid_event(source_ref="synthetic://bridge/flush-good")
    bad = valid_event(source_ref="synthetic://bridge/flush-bad",
                      event_type="TASK_FINISHED")
    bridge.capture(good, commit=True, submit=False)
    # 手工写入一条非法 pending（模拟文件损坏/版本升级后残留）
    outbox.persist_pending(bad, stable_event_key(bad))
    submitter = FakeSubmitter(
        collector_receipt(True, "CANDIDATE_CREATED"))
    flush_result = RuntimeCaptureBridge(
        outbox=outbox, submitter=submitter).flush()
    by_key = {r["event_key"]: r for r in flush_result["results"]}
    assert len(by_key) == 2
    bad_key = stable_event_key(bad)
    good_key = stable_event_key(good)
    assert by_key[bad_key]["outbox_status"] == STATUS_QUARANTINED
    assert by_key[good_key]["outbox_status"] == STATUS_ACKNOWLEDGED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    assert outbox.status()["receipt_count"] == 1
    assert len(submitter.calls) == 1  # 坏事件未投递


def test_flush_legacy_secret_pending_is_sanitized_without_submit(outbox):
    """模拟修复前已落盘 escaped event：flush 语义 gate 必须删除 raw pending，
    仅留下无 canary 的 sanitized quarantine，且不触达 Collector/Candidate。"""
    canary = "api_key=\nabcdefghijklmnop"
    event = valid_event(metadata={"nested": [canary]})
    key = "a" * 64
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / (key + ".json")).write_text(json.dumps({
        "schema_version": 1, "stable_event_key": key, "event": event,
        "captured_at": "2026-08-12T00:00:00.000Z",
    }, ensure_ascii=False), encoding="utf-8")
    submitter = FakeSubmitter()

    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=submitter).flush()
    assert result["results"][0]["reason"] == "SECRET_BLOCKED"
    assert result["results"][0]["outbox_status"] == STATUS_QUARANTINED
    assert submitter.calls == []
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    durable = b"".join(path.read_bytes() for path in outbox.root.rglob("*")
                       if path.is_file())
    assert durable.count(canary.encode("utf-8")) == 0


@pytest.mark.parametrize("hostile", [1.5, float("nan"), float("inf"),
                                     9007199254740992])
def test_flush_legacy_numeric_hostility_is_structured_and_sanitized(
        outbox, hostile):
    event = valid_event(metadata={"hostile": hostile})
    key = "b" * 64
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / (key + ".json")).write_text(json.dumps({
        "schema_version": 1, "stable_event_key": key, "event": event,
        "captured_at": "2026-08-12T00:00:00.000Z",
    }, ensure_ascii=False), encoding="utf-8")
    submitter = FakeSubmitter()

    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=submitter).flush()
    assert result["results"][0]["reason"] == \
        "VALIDATION_FAILED:INVALID_SEMANTIC_INPUT"
    assert result["results"][0]["outbox_status"] == STATUS_QUARANTINED
    assert submitter.calls == []
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1


@pytest.mark.parametrize("raw", [
    b"\xff\xfe{invalid-utf8",
    (b'{"schema_version":1,"stable_event_key":"' + b"c" * 64
     + b'","event":{"runtime_event_version":"0.1","event_type":'
       b'"TASK_STARTED","source_type":"MACHINE_GENERATED",'
       b'"occurred_at":"2026-08-12T00:00:00.000Z",'
       b'"summary":"probe","source_ref":"probe://large-int",'
       b'"metadata":{"n":' + b"9" * 5000 + b'}}}'),
])
def test_flush_parser_hostility_never_escapes_or_leaves_raw_pending(
        outbox, raw):
    key = "c" * 64
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    path = outbox.pending_dir / (key + ".json")
    path.write_bytes(raw)

    result = RuntimeCaptureBridge(outbox=outbox).flush()
    assert result["results"][0]["reason"] == "UNPARSEABLE_PENDING"
    assert result["results"][0]["outbox_status"] == STATUS_QUARANTINED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1
    assert not path.exists()


def test_flush_retry_after_submit_failure(bridge, outbox):
    event = valid_event()
    RuntimeCaptureBridge(
        outbox=outbox, submitter=FakeSubmitter(RuntimeError("down"))).capture(
            event, commit=True)
    assert outbox.status()["pending_count"] == 1
    # EMH 恢复后 flush -> ACKNOWLEDGED，pending 清理
    flush_result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(
            collector_receipt(True, "CANDIDATE_CREATED"))).flush()
    assert flush_result["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1


def test_flush_duplicate_retry_idempotent(bridge, outbox):
    """重试时 collector 已受理过 -> duplicate -> 同样视为 delivery 成功。"""
    event = valid_event()
    RuntimeCaptureBridge(
        outbox=outbox, submitter=FakeSubmitter(RuntimeError("down"))).capture(
            event, commit=True)
    flush_result = RuntimeCaptureBridge(
        outbox=outbox,
        submitter=FakeSubmitter(collector_receipt(
            True, "DUPLICATE_RUNTIME_EVENT", duplicate=True))).flush()
    assert flush_result["results"][0][
        "outbox_status"] == STATUS_ACKNOWLEDGED_DUPLICATE
    assert outbox.status()["pending_count"] == 0


# ---------------------------------------------------------------------------
# status（§48）：不读全部 payload
# ---------------------------------------------------------------------------
def test_status_counts_and_last_submit(bridge, outbox):
    assert bridge.status()["pending_count"] == 0
    bridge.capture(valid_event(), commit=True, submit=False)
    status = bridge.status()
    assert status["pending_count"] == 1
    assert status["last_submit_at"] is None  # outbox-only 未尝试 submit
