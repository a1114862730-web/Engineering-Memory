"""Runtime Capture Bridge 编排（GOAL-EMH-RUNTIME-CAPTURE-BRIDGE-1 §14/§21/§49）。

Sensor 统一入口（capture / flush / status）：

  capture_runtime_event(event, commit=False, submit=True)
    1. validate（fail closed）
    2. semantic secret/type gate（raw leaf；total/fail closed）
    3. stable_event_key
    4. atomic persist to outbox（temp -> fsync -> replace）
    5. best-effort submit（capture 后立即尝试投递）
    6. 结构化 receipt（collector receipt）
    7. mark/remove pending
    8. persist receipt

  flush_pending()
    遍历 pending -> validate -> submit -> receipt -> success cleanup；
    单个坏事件不得阻断全部队列（quarantine 后继续）。

  status()
    通用只读状态（pending/receipt/quarantine 计数 + 最近 submit/error）。

Pre-B 继承：CLI 默认 dry-run；真实 capture 必须显式 commit=True，且
commit 时 occurred_at 与稳定 producer 引用（source_ref / metadata.report_id）
必须显式提供，否则 REAL_WRITE_REJECTED（fail closed）。

Outbox 与 Collector dedup 职责分离（§16）：Outbox 负责 durability 与
delivery retry；Collector SemanticDedup 负责逻辑重复抑制。两者不可混淆。
"""
import sys
from pathlib import Path

_CONSOLE_ROOT = str(Path(__file__).resolve().parents[2])
if _CONSOLE_ROOT not in sys.path:
    sys.path.insert(0, _CONSOLE_ROOT)
_WORKSPACE = str(Path(__file__).resolve().parents[3])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from console_runtime.runtime_capture.outbox import (  # noqa: E402
    DurableOutbox, STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
    STATUS_FILTERED, STATUS_PENDING, STATUS_QUARANTINED, STATUS_REJECT,
    outbox_root)
from console_runtime.runtime_capture.submitter import Submitter  # noqa: E402
from console_runtime.runtime_events.contract import (  # noqa: E402
    PERSISTENT_VALIDATION_REASON_CODES, RuntimeEventError,
    normalize_persistent_validation_diagnostic, safe_validation_diagnostic,
    validate_event)
from console_runtime.runtime_events.dedup import stable_event_key  # noqa: E402

# secret gate：复用既有 ingestion sensitivity（GOAL-EMH-3 §9 五级分类；
# secret 形态是内容事实，hint 不可覆盖 -> capture 层拒绝入 outbox）
from ingestion.sensitivity import (  # noqa: E402
    SEMANTIC_INVALID_INPUT, SEMANTIC_SAFE, SEMANTIC_SECRET_BLOCKED,
    inspect_semantic_content)

# collector 确定性业务过滤（不是契约失败；重试永远得到同样结果）
DETERMINISTIC_FILTER_PREFIXES = ("NOISE_FILTERED", "HUMAN_RULING")

# collector 永久契约失败（重试无意义 -> QUARANTINED）
PERMANENT_FAILURE_PREFIX = "VALIDATION_FAILED"

# 真实 capture 必须稳定 producer 引用（Pre-B §17；capture 层强制，不依赖
# emitter——outbox-only 模式不经过 emitter）
REAL_WRITE_REJECTED = "REAL_WRITE_REJECTED"


class CaptureError(ValueError):
    """capture 编排层错误。"""


def _semantic_inspection_detail(inspection):
    """只返回固定机器码；不复制攻击者控制的 value/path。"""
    return {
        "reason_code": "INVALID_SEMANTIC_INPUT",
        "semantic_reason_code": inspection["reason_code"],
    }


class RuntimeCaptureBridge:
    """Sensor 统一入口：capture / flush / status（与 CLI 同一数据事实源）。"""

    def __init__(self, outbox=None, submitter=None):
        self.outbox = outbox if outbox is not None else DurableOutbox()
        self.submitter = submitter if submitter is not None else Submitter()

    # ------------------------------------------------------------------
    # capture（§14 顺序：validate -> key -> persist -> fsync -> submit ->
    # receipt -> mark -> persist receipt）
    # ------------------------------------------------------------------
    def capture(self, event, *, commit=False, submit=True):
        """capture 一条 Runtime Event。

        commit=False（默认，Pre-B §13）：只做校验/预测，零写入（不写 outbox、
        不 submit），返回 dry_run receipt。
        commit=True：显式真实 capture——先本地 durable persist，再
        best-effort submit（submit 失败 -> PENDING 保留，不丢失）。
        submit=False：outbox-only capture（§67 受控探针；不投递，仅持久化）。
        """
        # 1) validate（fail closed）
        try:
            validate_event(event)
        except RuntimeEventError as exc:
            diagnostic = safe_validation_diagnostic(exc)
            return self._capture_receipt(
                STATUS_REJECT, event,
                reason="VALIDATION_FAILED:%s" % diagnostic["reason_code"],
                detail=diagnostic, dry_run=not commit,
                redact_event=True)
        # 2) semantic gate：raw string leaf / metadata key 逐一复用既有
        # SensitivityClassifier；类型域在任何 JCS/dedup/durable write 前裁决。
        inspection = inspect_semantic_content(event)
        if inspection["decision"] == SEMANTIC_SECRET_BLOCKED:
            return self._capture_receipt(
                STATUS_REJECT, event, dry_run=not commit,
                reason="SECRET_BLOCKED: semantic Runtime Event 命中既有 "
                       "high-risk secret 形态（零 durable write）",
                redact_event=True)
        if inspection["decision"] == SEMANTIC_INVALID_INPUT:
            return self._capture_receipt(
                STATUS_REJECT, event, dry_run=not commit,
                reason="VALIDATION_FAILED:INVALID_SEMANTIC_INPUT",
                detail=_semantic_inspection_detail(inspection),
                redact_event=True)
        # 3) stable_event_key（§17：仅在 semantic gate PASS 后序列化）
        try:
            key = stable_event_key(event)
        except Exception:
            return self._capture_receipt(
                STATUS_REJECT, event, dry_run=not commit,
                reason="VALIDATION_FAILED:INVALID_SEMANTIC_INPUT",
                detail={"reason_code": "INVALID_SEMANTIC_INPUT",
                        "semantic_reason_code": "SERIALIZATION_FAILURE"},
                redact_event=True)
        # 4) dry-run：观察模式提前返回（零写入）
        if not commit:
            return self._capture_receipt(
                STATUS_PENDING, event, dry_run=True, event_key=key,
                reason="DRY_RUN",
                detail={"would_persist": True, "would_submit": submit})
        # 5) 稳定 producer identity（Pre-B §17：真实写必须显式 occurred_at +
        #    稳定引用；capture 层强制，outbox-only 同样要求）
        if not event.get("occurred_at"):
            return self._capture_receipt(
                STATUS_REJECT, event, event_key=key, dry_run=False,
                reason="%s: 真实 capture 必须显式提供 occurred_at（retry "
                       "重放原始事件，不得重新生成）" % REAL_WRITE_REJECTED)
        if not (event.get("source_ref")
                or (event.get("metadata") or {}).get("report_id")):
            return self._capture_receipt(
                STATUS_REJECT, event, event_key=key, dry_run=False,
                reason="%s: 真实 capture 必须带稳定生产者引用（source_ref 或 "
                       "metadata.report_id）" % REAL_WRITE_REJECTED)
        # 6) atomic persist（§51：temp -> fsync -> replace）——持久化先于 submit
        try:
            self.outbox.persist_pending(event, key)
        except OSError as exc:
            return self._capture_receipt(
                STATUS_REJECT, event, event_key=key, dry_run=False,
                reason="PERSIST_FAILED")
        # 7) outbox-only：不投递（受控探针 / K3 review 前）
        if not submit:
            return self._capture_receipt(
                STATUS_PENDING, event, event_key=key, dry_run=False,
                reason="OUTBOX_ONLY")
        # 8) best-effort submit（失败 -> PENDING 保留，不丢失）
        return self._submit_one(key, event, captured=True)

    def _submit_one(self, key, event, captured=False):
        """投递单条事件并完成 outbox 状态推进（capture 与 flush 共用）。"""
        try:
            receipt = self.submitter.submit(event)
        except Exception as exc:  # EMH intake 临时不可达 / 异常
            self.outbox.record_submit(ok=False, error="SUBMIT_FAILED")
            return self._capture_receipt(
                STATUS_PENDING, event, event_key=key, dry_run=False,
                reason="SUBMIT_FAILED", captured=captured)
        outcome, reason = self._classify(receipt)
        if outcome == STATUS_QUARANTINED:
            # sanitized quarantine record 先 durable，成功后才删除 pending
            # （Final Closure §2：quarantine 不复制 raw payload）
            self.outbox.write_quarantine(
                key, event, _collector_validation_diagnostic(reason),
                source_ref=event.get("source_ref"))
            self.outbox.drop_pending(key)
            self.outbox.record_submit(ok=False, error=reason)
        elif outcome in (STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
                         STATUS_FILTERED):
            # Final Closure §3（P1）：receipt 必须先于 pending 删除——
            #   submit accepted -> durable write receipt（temp->fsync->
            #   replace）-> 成功后才 drop pending。
            # receipt 持久化失败 -> pending 保留（可重试；下游 idempotency：
            # duplicate -> ACKNOWLEDGED_DUPLICATE）。宁可多投一次，不可本地
            # 两种证据一起消失（证据黑洞）。
            try:
                self.outbox.write_receipt(key, event, outcome, receipt)
            except OSError as exc:
                self.outbox.record_submit(
                    ok=False, error="RECEIPT_PERSIST_FAILED")
                return self._capture_receipt(
                    STATUS_PENDING, event, event_key=key, dry_run=False,
                    reason="RECEIPT_PERSIST_FAILED",
                    captured=captured)
            self.outbox.drop_pending(key)
            self.outbox.record_submit(ok=True)
        else:  # STATUS_PENDING：可重试失败 -> 保留
            self.outbox.record_submit(ok=False, error=reason)
        return self._capture_receipt(
            outcome, event, event_key=key, dry_run=False, reason=reason,
            captured=captured, collector_receipt=receipt)

    @staticmethod
    def _classify(receipt):
        """Collector receipt -> Outbox 状态机分类（§18）。"""
        reason = receipt.get("reason") or ""
        if receipt.get("accepted") is True:
            if receipt.get("duplicate"):
                return STATUS_ACKNOWLEDGED_DUPLICATE, "ACKNOWLEDGED_DUPLICATE"
            return STATUS_ACKNOWLEDGED, "CANDIDATE_CREATED"
        if reason.startswith(PERMANENT_FAILURE_PREFIX):
            diagnostic = _collector_validation_diagnostic(reason)
            return STATUS_QUARANTINED, (
                "VALIDATION_FAILED:%s" % diagnostic["reason_code"])
        if reason.startswith(DETERMINISTIC_FILTER_PREFIXES):
            return STATUS_FILTERED, reason.split(":", 1)[0]
        # INTAKE_FAILED / INTAKE_DISABLED / 其他：可重试 -> PENDING
        prefix = reason.split(":", 1)[0]
        if prefix not in ("INTAKE_FAILED", "INTAKE_DISABLED"):
            prefix = "SUBMIT_UNACCEPTED"
        return STATUS_PENDING, prefix

    @staticmethod
    def _capture_receipt(status, event, *, event_key=None, dry_run=False,
                         reason=None, detail=None, captured=False,
                         collector_receipt=None, redact_event=False):
        safe_event = (event if isinstance(event, dict) and not redact_event
                      else {})
        receipt = {
            "accepted": status in (
                STATUS_ACKNOWLEDGED, STATUS_ACKNOWLEDGED_DUPLICATE,
                STATUS_PENDING),
            "outbox_status": status,
            "event_type": safe_event.get("event_type"),
            "source_type": safe_event.get("source_type"),
            "event_key": (None if redact_event else
                          (event_key or stable_event_key(safe_event))),
            "source_ref": safe_event.get("source_ref"),
            "reason": reason,
            "dry_run": dry_run,
            "captured": captured,
        }
        if collector_receipt is not None:
            receipt["collector_receipt"] = collector_receipt
        if detail:
            receipt["detail"] = detail
        return receipt

    # ------------------------------------------------------------------
    # flush（§19/§49：遍历 pending -> validate -> submit -> receipt -> cleanup）
    # ------------------------------------------------------------------
    def flush(self):
        """flush pending：一个坏事件不得阻断全部队列（quarantine 后继续）。

        红队整改（§10/§11）：损坏/非法 pending 先 atomic move -> quarantine
        （带最小 sidecar），再处理可加载条目；status 的 pending_count /
        quarantine_count 反映真实可处理队列。
        """
        results = []
        entries, broken = self.outbox.load_pending_detailed()
        for item in broken:
            sidecar = self.outbox.quarantine_unreadable(
                item["path"], item["reason"])
            results.append({
                "event_key": sidecar["stable_event_key_if_known"],
                "outbox_status": STATUS_QUARANTINED,
                "reason": sidecar["reason_code"]})
        for entry in entries:
            key, event = entry["key"], entry["event"]
            try:
                validate_event(event)
            except RuntimeEventError as exc:
                diagnostic = safe_validation_diagnostic(exc)
                reason = "VALIDATION_FAILED:%s" % diagnostic["reason_code"]
                self.outbox.quarantine_pending_file(
                    entry["path"], diagnostic["reason_code"])
                self.outbox.record_submit(ok=False, error=reason)
                results.append({"event_key": key, "outbox_status":
                                STATUS_QUARANTINED, "reason": reason})
                continue
            inspection = inspect_semantic_content(event)
            if inspection["decision"] != SEMANTIC_SAFE:
                if inspection["decision"] == SEMANTIC_SECRET_BLOCKED:
                    reason = "SECRET_BLOCKED"
                    reason_code = "SECRET_BLOCKED"
                else:
                    reason = "VALIDATION_FAILED:INVALID_SEMANTIC_INPUT"
                    reason_code = "INVALID_SEMANTIC_INPUT"
                self.outbox.quarantine_pending_file(entry["path"], reason_code)
                self.outbox.record_submit(ok=False, error=reason)
                results.append({"event_key": key, "outbox_status":
                                STATUS_QUARANTINED, "reason": reason})
                continue
            result = self._submit_one(key, event, captured=True)
            results.append({"event_key": key,
                            "outbox_status": result["outbox_status"],
                            "reason": result["reason"]})
        return {"flushed": len(results), "results": results,
                "status": self.outbox.status()}

    # ------------------------------------------------------------------
    # status（§48）
    # ------------------------------------------------------------------
    def status(self):
        return self.outbox.status()


def _collector_validation_diagnostic(reason):
    """从 Collector reason 只提取白名单 code，绝不复制原始 message。"""
    code = "INVALID_EVENT_CONTRACT"
    if isinstance(reason, str) and reason.startswith("VALIDATION_FAILED:"):
        candidate = reason.split(":", 1)[1]
        if candidate in PERSISTENT_VALIDATION_REASON_CODES:
            code = candidate
    return normalize_persistent_validation_diagnostic({
        "reason_code": code,
        "safe_field": "UNKNOWN_FIELD",
    })
