"""Final Closure Adversarial Tests（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §21/§2/§3）。

EMH 侧机器事实（hooks 层 PowerShell 场景见 Quant
tests/test_memory_natural_wiring.py）：

P0 — quarantine secret safety：
- 所有 invalid event value / validation exception message 都不得进入 durable
  quarantine；只保留固定 reason_code / validator / known field
- contract-invalid pending + credential-shaped dummy data -> quarantine JSON
  全目录逐字节扫描绝不含原 secret canary
- 原 pending 删除前 sanitized record 已 durable（quarantine-before-delete）

P1 — receipt before pending delete（证据黑洞消灭）：
- submit accepted 后 write_receipt 抛 OSError（fsync / atomic replace
  故障注入）-> pending 保留，receipt 为 0
- crash after accepted before receipt（BaseException 冒泡）-> pending 保留
- restart -> retry -> duplicate acknowledged -> receipt durable ->
  pending removed（宁可多投一次，不可两种证据一起消失）

全部 isolated tmp world；不触碰真实 EMH 环境。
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
    STATUS_PENDING, STATUS_QUARANTINED)
from console_runtime.runtime_events.dedup import stable_event_key  # noqa: E402


def valid_event(**overrides):
    event = {
        "runtime_event_version": "0.1",
        "event_type": "TASK_STARTED",
        "source_type": "MACHINE_GENERATED",
        "occurred_at": "2026-08-12T00:00:00.000Z",
        "summary": "synthetic task started",
        "project_id": "project:quant",
        "goal_id": "GOAL-FC",
        "task_id": "TASK-FC-1",
        "source_ref": "fc://bridge/unit-1",
    }
    event.update(overrides)
    return event


class DuplicateSubmitter:
    """retry 场景：下游 idempotency -> ACKNOWLEDGED_DUPLICATE。"""

    def __init__(self, duplicate=False):
        self.calls = 0
        self.duplicate = duplicate

    def submit(self, event):
        self.calls += 1
        return {"accepted": True, "reason": "CANDIDATE_CREATED",
                "duplicate": self.duplicate, "candidate_id": "c-1",
                "event_key": stable_event_key(event),
                "mapped_candidate_type": "X"}


@pytest.fixture()
def outbox(tmp_path):
    return DurableOutbox(str(tmp_path / "outbox"))


def _all_quarantine_text(outbox):
    """quarantine 目录全部文件内容拼接（用于 canary 全文扫描）。"""
    text = []
    for path in sorted(outbox.quarantine_dir.glob("*.json")):
        text.append(path.read_text(encoding="utf-8"))
    return "\n".join(text)


# ---------------------------------------------------------------------------
# P0 — quarantine secret safety（§2 / §21）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("canary", [
    "super-secret-password-9f3a",
    "ghp_token_canary_41b7",
    "sk-api-key-canary-7c2e",
    "WINCRED\\bob:Pa$$w0rd-canary-5f1d",
    "AKIAIOSFODNN7EXAMPLE-canary",
])
def test_quarantine_unreadable_never_contains_canary(outbox, canary):
    """损坏 pending（非法 JSON 含 credential 形状文本）-> quarantine 只存
    哈希/大小/原因；全文扫描绝不含原 canary 明文。"""
    key = "corrupt-canary-%d" % (abs(hash(canary)) % 100000)
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    raw = ("{broken json with secret: " + canary + " ...")
    (outbox.pending_dir / (key + ".json")).write_text(raw, encoding="utf-8")

    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter()).flush()
    quarantined = [r for r in result["results"]
                   if r["outbox_status"] == STATUS_QUARANTINED]
    assert len(quarantined) == 1
    assert quarantined[0]["reason"] == "UNPARSEABLE_PENDING"
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["quarantine_count"] == 1

    text = _all_quarantine_text(outbox)
    assert canary not in text, "quarantine 泄露 secret canary 明文"
    # sanitized record 必须含来源指纹（证明来源可审计而非丢证据）
    assert "source_sha256" in text
    assert "source_size" in text


@pytest.mark.parametrize("canary", [
    "password-canary-e2f1",
    "token-canary-9b41",
    "api_key-canary-c3d8",
    "bob:Pa$$w0rd-canary-7a2c",
])
def test_quarantine_contract_invalid_pending_no_canary(outbox, canary):
    """合法 JSON 但缺 event（contract-invalid pending）且含 credential 形状
    元数据 -> quarantine safe_context 必须整体省略（白名单值命中 high-risk
    secret 形态 -> None），canary 绝不出现在 quarantine。"""
    key = "contract-invalid-canary"
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / (key + ".json")).write_text(
        json.dumps({"schema_version": 1, "stable_event_key": key,
                    "note": "password=" + canary}), encoding="utf-8")

    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter()).flush()
    assert [r for r in result["results"]
            if r["outbox_status"] == STATUS_QUARANTINED]
    text = _all_quarantine_text(outbox)
    assert canary not in text


def test_quarantine_nested_metadata_secret_omitted(outbox):
    """nested metadata secret（绕开 capture secret gate 直接进入 quarantine
    路径的防御）：白名单外的 metadata 整体绝不进入 quarantine；若白名单
    上下文自身命中 secret 形状则整体省略。"""
    event = valid_event()
    event["metadata"] = {"nested": {"credential": "pwd-canary-nested-77aa"}}
    # 直接调用 write_quarantine（等价于 flush 中 validate 失败路径；capture
    # secret gate 在更上层，这里测 quarantine 自身防线）
    outbox.write_quarantine(stable_event_key(event), event, {
        "reason_code": "INVALID_EVENT_CONTRACT",
        "safe_field": "metadata",
    })
    text = _all_quarantine_text(outbox)
    assert "pwd-canary-nested-77aa" not in text
    record = json.loads(
        (outbox.quarantine_dir / (stable_event_key(event) + ".json"))
        .read_text(encoding="utf-8"))
    assert record["safe_context"] is None
    assert "source_sha256" in record  # 来源指纹仍在（可审计不丢证据）


def test_quarantine_invalid_event_persists_no_context_values(outbox):
    """validation 失败后整个 event 不可信，不持久化任何 context value。"""
    event = valid_event(summary="normal diagnostic text abc123")
    outbox.write_quarantine(stable_event_key(event), event, {
        "reason_code": "INVALID_FIELD_TYPE", "safe_field": "summary"})
    text = _all_quarantine_text(outbox)
    assert "normal diagnostic text" not in text
    record = json.loads(
        (outbox.quarantine_dir / (stable_event_key(event) + ".json"))
        .read_text(encoding="utf-8"))
    assert record["source_sha256"]  # 来源指纹存在
    assert record["safe_context"] is None
    assert record["reason_code"] == "INVALID_FIELD_TYPE"
    assert record["safe_field"] == "summary"
    assert "reason" not in record


def test_quarantine_all_validation_paths_zero_canary_matches(outbox):
    """P0：扫描整个 quarantine 的所有字节，任何输入 canary 都不得出现。"""
    canaries = {
        "event_type": "PASSWORD_CANARY_X",
        "source_type": "ghp_CANARY_X",
        "occurred_at": "sk-CANARY-X",
        "goal_id": "AKIA_CANARY_X",
        "task_id": "WINDOWS_CREDENTIAL_CANARY_X",
        "metadata": "TOKEN_CANARY_X",
        "unknown_field": "UNKNOWN_KEY_CANARY_X",
        "invalid_json": "INVALID_JSON_CANARY_X",
    }
    events = []
    for field in ("event_type", "source_type", "occurred_at"):
        events.append(valid_event(
            source_ref="fc://canary/%s" % field,
            **{field: canaries[field]}))
    for field in ("goal_id", "task_id"):
        event = valid_event(
            source_ref="fc://canary/%s" % field,
            **{field: canaries[field]})
        event["force_invalid"] = True
        events.append(event)
    event = valid_event(
        source_ref="fc://canary/metadata",
        metadata={"nested": {"secret": canaries["metadata"]}})
    event["force_invalid"] = True
    events.append(event)
    event = valid_event(source_ref="fc://canary/unknown-field")
    event[canaries["unknown_field"]] = True
    events.append(event)
    for event in events:
        outbox.persist_pending(event, stable_event_key(event))
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / "invalid-json.json").write_text(
        "{broken:" + canaries["invalid_json"], encoding="utf-8")

    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter()).flush()
    assert len(result["results"]) == len(canaries)
    assert all(r["outbox_status"] == STATUS_QUARANTINED
               for r in result["results"])
    assert outbox.status()["pending_count"] == 0
    blob = b"".join(path.read_bytes()
                    for path in outbox.quarantine_dir.glob("*.json"))
    for canary in canaries.values():
        assert canary.encode("utf-8") not in blob
    for path in outbox.quarantine_dir.glob("*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        assert "reason" not in record
        assert "event" not in record
        assert record["safe_context"] is None


def test_quarantine_written_before_pending_deleted(outbox, monkeypatch):
    """quarantine-before-delete：pending 删除失败 -> 原始保留（不丢证据）。"""
    key = "quarantine-order"
    outbox.pending_dir.mkdir(parents=True, exist_ok=True)
    (outbox.pending_dir / (key + ".json")).write_text(
        "{broken", encoding="utf-8")
    real_unlink = __import__("os").unlink
    calls = {"n": 0}

    def flaky_unlink(path, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated unlink failure")
        return real_unlink(path, *a, **kw)

    monkeypatch.setattr(__import__("os"), "unlink", flaky_unlink)
    with pytest.raises(Exception):
        RuntimeCaptureBridge(
            outbox=outbox, submitter=DuplicateSubmitter()).flush()
    # quarantine record 已 durable，原 pending 保留
    assert outbox.status()["quarantine_count"] == 1
    assert (outbox.pending_dir / (key + ".json")).is_file()


# ---------------------------------------------------------------------------
# P1 — receipt before pending delete（§3 / §21）
# ---------------------------------------------------------------------------
def test_receipt_fsync_failure_pending_remains(outbox, monkeypatch):
    """submit accepted -> receipt 持久化抛 OSError（fsync 故障注入）
    -> pending 保留、receipt 为 0（证据黑洞消灭）。"""
    event = valid_event(source_ref="fc://receipt/fsync")
    key = stable_event_key(event)
    outbox.persist_pending(event, key)

    def broken_write_receipt(*args, **kwargs):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(outbox, "write_receipt", broken_write_receipt)
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter()).flush()
    assert result["results"][0]["outbox_status"] == STATUS_PENDING
    assert "RECEIPT_PERSIST_FAILED" in result["results"][0]["reason"]
    assert outbox.status()["pending_count"] == 1  # pending 保留
    assert outbox.status()["receipt_count"] == 0


def test_receipt_atomic_replace_failure_pending_remains(outbox, monkeypatch):
    """receipt 原子替换阶段故障（os.replace 抛 OSError）-> pending 保留。"""
    event = valid_event(source_ref="fc://receipt/replace")
    key = stable_event_key(event)
    outbox.persist_pending(event, key)

    def broken_write_receipt(*args, **kwargs):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(outbox, "write_receipt", broken_write_receipt)
    result = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter()).flush()
    assert result["results"][0]["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1
    assert outbox.status()["receipt_count"] == 0


class CrashAfterAccept(BaseException):
    """模拟 crash：非 OSError，直接冒泡（不在 catch 范围内）。"""


def test_crash_after_accepted_before_receipt_pending_remains(outbox,
                                                             monkeypatch):
    """submit accepted 后、receipt 前进程崩溃 -> pending 保留（重试可恢复）。"""
    event = valid_event(source_ref="fc://crash/accepted")
    key = stable_event_key(event)
    outbox.persist_pending(event, key)

    def crash_write_receipt(*args, **kwargs):
        raise CrashAfterAccept("simulated crash after accepted")

    monkeypatch.setattr(outbox, "write_receipt", crash_write_receipt)
    with pytest.raises(CrashAfterAccept):
        RuntimeCaptureBridge(
            outbox=outbox, submitter=DuplicateSubmitter()).flush()
    # 崩溃后证据仍在 pending（receipt 未写）
    assert outbox.status()["pending_count"] == 1
    assert outbox.status()["receipt_count"] == 0


def test_restart_duplicate_recovery_full_chain(outbox, monkeypatch):
    """完整链路（§14/§21）：capture 已持久化 -> submit accepted 但 receipt
    持久化故障 -> "restart" -> flush -> duplicate acknowledged -> receipt
    durable -> pending removed。

    宁可多投一次（duplicate 被下游幂等吸收），不可两种证据一起消失。
    """
    event = valid_event(source_ref="fc://restart/dup")
    key = stable_event_key(event)
    outbox.persist_pending(event, key)  # capture 已持久化（首次 attempt）

    # 第一次投递：submit 成功但 receipt 持久化失败（故障注入）
    def broken_write_receipt(*args, **kwargs):
        raise OSError("simulated receipt outage")

    monkeypatch.setattr(outbox, "write_receipt", broken_write_receipt)
    bridge1 = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter(duplicate=False))
    result1 = bridge1.flush()
    assert result1["results"][0]["outbox_status"] == STATUS_PENDING
    assert outbox.status()["pending_count"] == 1
    assert outbox.status()["receipt_count"] == 0

    # "restart"：新 bridge 实例 + 下游已受理（duplicate -> ACKNOWLEDGED_DUPLICATE）
    monkeypatch.undo()
    bridge2 = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter(duplicate=True))
    result2 = bridge2.flush()
    assert result2["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED_DUPLICATE
    assert outbox.status()["pending_count"] == 0  # pending 最后删除
    assert outbox.status()["receipt_count"] == 1  # receipt durable
    receipt = json.loads(
        (outbox.receipts_dir / (key + ".json")).read_text(encoding="utf-8"))
    assert receipt["status"] == STATUS_ACKNOWLEDGED_DUPLICATE


def test_normal_submit_receipt_before_pending_order(outbox):
    """正常路径顺序验证：receipt 先于 pending 删除（drop 前 receipt 必须
    已 durable）。"""
    event = valid_event(source_ref="fc://order/normal")
    key = stable_event_key(event)
    outbox.persist_pending(event, key)
    bridge = RuntimeCaptureBridge(
        outbox=outbox, submitter=DuplicateSubmitter(duplicate=False))
    result = bridge.flush()
    assert result["results"][0]["outbox_status"] == STATUS_ACKNOWLEDGED
    assert outbox.status()["pending_count"] == 0
    assert outbox.status()["receipt_count"] == 1
    # 完成时刻：receipt 文件存在且 pending 不存在
    assert (outbox.receipts_dir / (key + ".json")).is_file()
    assert not (outbox.pending_dir / (key + ".json")).exists()
