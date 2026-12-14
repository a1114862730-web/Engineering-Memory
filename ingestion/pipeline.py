"""IngestionPipeline：受控摄入状态机（GOAL-EMH-3 §12/§13）。

流程：validate envelope -> dedup/replay admission -> room admission ->
sensitivity（SECRET_BLOCKED -> zero canonical append）-> normalize（CANDIDATE_ONLY）
-> DRY_RUN（zero journal append/sequence/checkpoint）-> 人工 approve -> COMMIT
（journal append -> checkpoint -> SQLite projection -> FTS5 -> Read Model candidate）。

状态机（registry 持久化）：
  NOT_COMMITTED / PARTIALLY_COMMITTED / COMMITTED_UNCHECKPOINTED /
  COMMITTED_CHECKPOINTED / DOWNSTREAM_PROJECTION_FAILED / IDEMPOTENT_REPLAY /
  DUPLICATE_SOURCE

约束（frozen runtime 之上叠加）：
- 无 multi-event transaction（Journal Contract 冻结）——部分失败如实记录
  PARTIALLY_COMMITTED；
- journal event producer = INGESTOR，actor = ingestion:{id}；
- 绝不修改 runtime/ 任何文件（Journal / Checkpoint / Schema Gate / Projection /
  FTS5 / Read Model Builder 全部冻结）；
- SECRET_BLOCKED / admission denied 一律 zero canonical append。
"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import sys
import threading
import time
from pathlib import Path

from runtime.checkpoint import CheckpointError, CheckpointStore
from runtime.engine import JournalEngine
from runtime.segments import SegmentError, SegmentedJournal, _inspect
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.ids import new_event_id
from runtime.readmodel_builder import ReadModelBuilder
from runtime.sqlite_projection import SQLiteProjection
from runtime.writer_lock import WriterAlreadyActiveError

from .approval import (build_review_packet, candidate_digest,
                       review_packet_digest)
from .projection_restore import open_canonical
from .dedup import (ACTION_DUPLICATE_SOURCE, ACTION_IDEMPOTENT_REPLAY,
                    ACTION_PROCEED, ACTION_RECONCILE, ACTION_REJECT, dedup_decision)
from .envelope import now_iso, payload_to_bytes, validate_envelope
from .evidence_store import EvidenceStore
from .normalizer import Normalizer
from .receipt import (RECEIPT_SCHEMA_VERSION, ReceiptError, load_envelope,
                      load_receipt, save_envelope, write_receipt)
from .registry import (STATUS_COMMITTED_CHECKPOINTED, STATUS_COMMITTED_UNCHECKPOINTED,
                       STATUS_DOWNSTREAM_PROJECTION_FAILED, STATUS_IDEMPOTENT_REPLAY,
                       STATUS_DUPLICATE_SOURCE, STATUS_EFFECT_UNKNOWN, STATUS_NOT_COMMITTED,
                       STATUS_PARTIALLY_COMMITTED, IngestionRegistry)
from .router import DECISION_ADMITTED, admit
from .sensitivity import (SECRET_BLOCKED, SensitivityClassifier,
                          classify_source_content)

PRODUCER = "INGESTOR"  # journal event producer（ingestion 管道是 journal 生产者）
ACTOR_PREFIX = "ingestion:"

_TELEMETRY_ENV = "EMH_PIPELINE_TELEMETRY"


_ADMISSION = ContextVar("emh_receipt_admission", default=None)


def _owner():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return os.getpid(), threading.get_ident(), task


@contextmanager
def _receipt_admission():
    """One synchronous receipt. Revocation also reaches copied contexts."""
    scope = {"owner": _owner()}
    token = _ADMISSION.set(scope)
    try:
        yield
    finally:
        scope.clear()
        _ADMISSION.reset(token)


def _bind_admission(engine, room_id):
    """Capture only a project room from the verified, checkpoint-aligned read."""
    scope = _ADMISSION.get()
    if not scope or scope["owner"] != _owner() or "room" in scope:
        return
    layout = engine.journal._segments
    cp = engine.checkpoints.latest
    # Opening the engine checked the head against the continuous event chain.
    # JournalStore.events would decode every historical event just to count it.
    head = engine.head
    if (layout is None or not cp or cp["last_event_sequence"] != head["last_event_sequence"]
            or cp["last_event_digest"] != head["last_event_digest"]
            or cp["event_count"] != cp["last_event_sequence"]):
        return
    entry = engine.state.get(room_id)
    if entry and entry[0] == "ROOM" and entry[1].get("room_type") == "PROJECT":
        # The marker comes from hashing the exact streams consumed by the
        # validated reader, never from a later read of journal-layout.json.
        scope["room"] = (Path(engine.data_dir).resolve(), room_id, json.dumps(entry),
                         layout._marker(), cp["checkpoint_digest"])


def _hash_segment(reader, size, offset):
    # SegmentedJournal owns the file handles, checks every file identity and
    # hashes the bytes. Equal authenticated layouts imply equal ordered bytes.
    remaining = size
    while remaining:
        chunk = reader.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise SegmentError("Short admission journal read")
        remaining -= len(chunk)
    return 0, offset + size, None


def _current_room(data_dir, room_id):
    """Recheck the complete authority on each admission. Misses open normally."""
    scope = _ADMISSION.get()
    if not scope or scope["owner"] != _owner() or "room" not in scope:
        return None
    root, key, raw, marker, checkpoint = scope["room"]
    if key != room_id or root != Path(data_dir).resolve():
        return None
    try:
        checkpoints = CheckpointStore(root)
        cp = checkpoints.load(read_only=True)
        if not cp or cp["checkpoint_digest"] != checkpoint:
            return None
        current = SegmentedJournal.load(root, None, [], consume=_hash_segment)
        if current is None or current._marker() != marker:
            return None
        cp = checkpoints.load(read_only=True)
        if (not cp or cp["checkpoint_digest"] != checkpoint
                or _inspect(root) != (current.files, current.limit, marker)):
            return None
    except (OSError, CheckpointError, SegmentError):
        return None
    # admit() only reads the requested room. Never recycle its mutable result.
    return {room_id: tuple(json.loads(raw))}


def _telemetry_enabled():
    return os.environ.get(_TELEMETRY_ENV) == "1"


def _elapsed_ms(start):
    return int(round((time.perf_counter() - start) * 1000.0))


class _TimedReadModelBuilder(ReadModelBuilder):
    """Measure the existing builder without changing publish semantics."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.publish_ms = 0
        self.files_written = 0
        self.bytes_written = 0

    def _commit(self, files):
        started = time.perf_counter()
        self.files_written = len(files)
        self.bytes_written = sum(
            len(content.encode("utf-8")) for content in files.values())
        try:
            return super()._commit(files)
        finally:
            self.publish_ms = _elapsed_ms(started)

# Concurrent Gateway requests may reach the frozen Canonical single-writer
# boundary together.  Preserve that authority model, but wait for a bounded
# interval instead of turning ordinary local contention into a failed
# Candidate.  The engine still reloads Canonical only after owning the lock.
# A full local commit includes checkpoint and downstream projection publication
# while the frozen Canonical writer lock is held.  The four-write field trial
# observed a single valid owner holding that interval for more than ten seconds,
# so queued local writers need a larger (still bounded) acquisition window.
_CANONICAL_WRITER_WAIT_SECONDS = 60.0
_CANONICAL_WRITER_POLL_SECONDS = 0.01

# G3：批准与 review packet 绑定失败（阻断态，不入 registry；zero canonical append）
STATUS_APPROVAL_STALE = "APPROVAL_STALE"

# Attempt Audit（Rejected Attempt Audit Closure）：拒绝已确定但 attempt receipt
# 持久化自身失败 -> 显式失败态（不得伪装成正常拒绝完成；zero canonical append）
STATUS_AUDIT_PERSISTENCE_FAILED = "AUDIT_PERSISTENCE_FAILED"

# 拒绝/幂等类 terminal 状态：receipt 一律 secret-sanitized（不含 source_content_hash
# 与 sensitivity reasons；durable_rejection_receipt=True）
REJECTION_STATUSES = frozenset({
    "REJECTED", "ROOM_ADMISSION_DENIED", SECRET_BLOCKED, STATUS_APPROVAL_STALE,
    STATUS_IDEMPOTENT_REPLAY, STATUS_DUPLICATE_SOURCE,
})

# 全部已知 terminal/中间状态（audit_completeness 机械检查用）
KNOWN_RECEIPT_STATUSES = frozenset({
    STATUS_NOT_COMMITTED, STATUS_PARTIALLY_COMMITTED, STATUS_COMMITTED_UNCHECKPOINTED, STATUS_EFFECT_UNKNOWN,
    STATUS_COMMITTED_CHECKPOINTED, STATUS_DOWNSTREAM_PROJECTION_FAILED,
    STATUS_IDEMPOTENT_REPLAY, STATUS_DUPLICATE_SOURCE, "REJECTED",
    "ROOM_ADMISSION_DENIED", SECRET_BLOCKED, STATUS_APPROVAL_STALE,
})

_ID_FIELD = {"PROVENANCE": "provenance_id", "MEMORY": "memory_id"}


class PipelineError(ValueError):
    """pipeline 层错误（配置/状态机非法）。"""


class IngestionPipeline:
    """受控摄入管道：dry_run / approve / retry / status。

    data_dir: canonical journal root（JournalEngine / SQLiteProjection / FTS5
    共用目录）；root: pipeline 数据根（registry / receipts / envelopes），
    缺省等于 data_dir；readmodel_dir: Read Model 输出目录，None 则跳过构建。
    """

    def __init__(self, data_dir, root=None, readmodel_dir=None, registry=None,
                 classifier=None, normalizer=None, project_roots=None):
        self.data_dir = str(Path(data_dir).resolve())
        self.root = str(Path(root).resolve()) if root else self.data_dir
        self.readmodel_dir = readmodel_dir
        self.registry = registry if registry is not None else IngestionRegistry(self.root)
        self._classifier = classifier if classifier is not None else SensitivityClassifier()
        self._normalizer = normalizer if normalizer is not None else Normalizer(self._classifier)
        self._evidence = EvidenceStore(self.root)
        # GOAL-EMH-10 P1 fix：已知项目根路径列表（应用层注入；None=不掩蔽，
        # 冻结行为不变）。仅用于 sensitivity 扫描输入，不落盘、不改 envelope。
        self._project_roots = tuple(project_roots or ())

    # ======================================================================
    # 内部：全链校验（不写 journal）
    # ======================================================================
    def _source_text(self, envelope):
        """payload exact bytes -> UTF-8 strict 文本（§16）。

        Adapter 是 byte-oriented，exact bytes 可 hash；但 Normalizer 需要
        textual interpretation 时必须显式验证 supported text encoding
        （第一版：UTF-8 strict）。unsupported binary -> UnicodeDecodeError，
        调用方转 UNSUPPORTED_SOURCE_ENCODING 拒绝（零 append），
        禁止 decode(errors='ignore'/'replace') 后假装原文完整。
        """
        raw = payload_to_bytes(envelope["payload"])
        return raw.decode("utf-8")  # strict：unsupported binary 显式失败

    def _prepare(self, envelope, *, claim_text, memory_type="FACT", confidence="MEDIUM",
                 authority_level=None, claim_domain=None, verification_status=None,
                 sensitivity_class=None, dedup=True, additional_envelopes=(),
                 verified_canonical_state=None, replay_counters=None):
        """全链校验 -> prepared dict；dedup 提前终止 -> (action, reason, existing)。

        dedup=False：retry 续跑已提交 ingestion 时跳过（COMMITTED_UNCHECKPOINTED /
        DOWNSTREAM_PROJECTION_FAILED 会被判 IDEMPOTENT_REPLAY 短路，但实际仍有
        checkpoint/downstream 未完成）。"""
        validate_envelope(envelope)  # E1-E4（重复校验保证 approve 时 envelope 未被篡改）
        if dedup:
            action, reason, existing = dedup_decision(self.registry, envelope)
            if action != ACTION_PROCEED:
                return {"dedup": {"action": action, "reason": reason,
                                  "existing": existing}}
        if verified_canonical_state is None:
            verified_canonical_state = _current_room(self.data_dir, envelope["requested_room_id"])
        if verified_canonical_state is None:
            eng = self._readonly_engine()
            if replay_counters is not None:
                replay_counters["replay_executed"] += 1
            try:
                decision, reason, room = admit(
                    eng.state, envelope["requested_room_id"])
            finally:
                eng.close()
        else:
            if replay_counters is not None:
                replay_counters["request_context_reuse_hits"] += 1
                replay_counters["replay_avoided"] += 1
            decision, reason, room = admit(
                verified_canonical_state, envelope["requested_room_id"])
        admission = {"decision": decision, "reason": reason,
                     "room_id": room["room_id"] if room else None}
        if decision != DECISION_ADMITTED:
            return {"admission": admission, "room": None}
        # §16：textual interpretation 必须显式验证 supported text encoding
        # （第一版 UTF-8 strict）；unsupported binary -> REJECTED（零 append）
        try:
            source_text = self._source_text(envelope)
        except UnicodeDecodeError as exc:
            return {"encoding_error": {
                "code": "UNSUPPORTED_SOURCE_ENCODING",
                "reason": "source 不是受支持文本编码（UTF-8 strict 验证失败）"
                           "；不得 decode(errors='ignore'/'replace') 后假装原文"
                           "完整: %s" % exc}}
        # JSON source 按 semantic leaves 判定；非 JSON/raw text 保留 frozen raw
        # scanner。project-root masking 由同一 helper 统一应用，不修改 source bytes。
        classification = classify_source_content(
            source_text, classifier=self._classifier,
            hint=envelope.get("sensitivity_hint"),
            source_type=envelope["source_type"],
            project_roots=self._project_roots)
        cls = classification["classification"]
        sens_reasons = classification["reasons"]
        sensitivity = {"class": cls, "reasons": sens_reasons,
                       "canonical": (self._classifier.canonical_sensitivity(cls)
                                     if cls != SECRET_BLOCKED else None)}
        normalize_params = {
            "claim_text": claim_text, "memory_type": memory_type,
            "confidence": confidence, "authority_level": authority_level,
            "claim_domain": claim_domain, "verification_status": verification_status,
            "sensitivity_class": sensitivity_class,
        }
        ordered_additional = sorted(
            list(additional_envelopes or ()),
            key=lambda item: (item["source_content_hash"], item["ingestion_id"]))
        attachment_sensitivity = []
        seen_hashes = {envelope["source_content_hash"]}
        for attached in ordered_additional:
            validate_envelope(attached)
            if attached["requested_room_id"] != envelope["requested_room_id"]:
                return {"envelope": envelope, "room": room, "admission": admission,
                        "sensitivity": sensitivity,
                        "attachment_error": "attached evidence room mismatch"}
            if attached["source_content_hash"] in seen_hashes:
                return {"envelope": envelope, "room": room, "admission": admission,
                        "sensitivity": sensitivity,
                        "attachment_error": "duplicate attached evidence hash"}
            seen_hashes.add(attached["source_content_hash"])
            try:
                attached_text = self._source_text(attached)
            except UnicodeDecodeError:
                return {"envelope": envelope, "room": room, "admission": admission,
                        "sensitivity": sensitivity,
                        "attachment_error": "attached evidence encoding unsupported"}
            attached_classification = classify_source_content(
                attached_text, classifier=self._classifier,
                hint=attached.get("sensitivity_hint"),
                source_type=attached["source_type"],
                project_roots=self._project_roots)
            attached_class = attached_classification["classification"]
            attached_reasons = attached_classification["reasons"]
            if attached_class == SECRET_BLOCKED:
                return {"envelope": envelope, "room": room, "admission": admission,
                        "sensitivity": sensitivity,
                        "attachment_error": "attached evidence SECRET_BLOCKED"}
            attachment_sensitivity.append({
                "ingestion_id": attached["ingestion_id"],
                "class": attached_class,
                "canonical": self._classifier.canonical_sensitivity(attached_class),
                "reasons": attached_reasons,
            })
        # Source content has already passed the semantic/raw classification
        # appropriate to its source shape.  The claim is an internal derived
        # representation and must not be reclassified from its serialized
        # rendering.  Direct Normalizer callers that do not supply a decision
        # retain the existing claim-level safety gate.
        effective_sensitivity_class = (
            sensitivity_class if sensitivity_class is not None
            else sensitivity["canonical"])
        result = self._normalizer.normalize(
            envelope, room, claim_text=claim_text, memory_type=memory_type,
            confidence=confidence, authority_level=authority_level,
            claim_domain=claim_domain, verification_status=verification_status,
            sensitivity_class=effective_sensitivity_class,
            additional_envelopes=ordered_additional)
        return {
            "envelope": envelope, "room": room, "admission": admission,
            "sensitivity": sensitivity, "normalize": result,
            "normalize_params": normalize_params,
            "additional_envelopes": ordered_additional,
            "attachment_sensitivity": attachment_sensitivity,
        }

    def _readonly_engine(self):
        """read-only engine（不抢 writer 锁、零写入；admission 事实源）。"""
        eng = JournalEngine(self.data_dir)
        open_canonical(eng, read_only=True)
        return eng

    # ======================================================================
    # 公开：dry_run
    # ======================================================================
    def dry_run(self, envelope, *, claim_text, memory_type="FACT", confidence="MEDIUM",
                authority_level=None, claim_domain=None, verification_status=None,
                sensitivity_class=None, additional_envelopes=(),
                _replay_counters=None):
        """完整校验 + candidate 生成；zero journal append/sequence/checkpoint。

        返回 DryRunReport（含 review packet：确定性 candidate + admission +
        sensitivity + provenance check 结果）。
        """
        validate_envelope(envelope)
        prep = self._prepare(
            envelope, claim_text=claim_text, memory_type=memory_type,
            confidence=confidence, authority_level=authority_level,
            claim_domain=claim_domain, verification_status=verification_status,
            sensitivity_class=sensitivity_class,
            additional_envelopes=additional_envelopes,
            replay_counters=_replay_counters)
        dedup = prep.get("dedup")
        if dedup is not None:
            action = dedup["action"]
            if action == ACTION_RECONCILE:
                return self._unresolved_report(envelope, dedup["existing"])
            status = {ACTION_IDEMPOTENT_REPLAY: STATUS_IDEMPOTENT_REPLAY,
                      ACTION_DUPLICATE_SOURCE: STATUS_DUPLICATE_SOURCE}.get(action)
            if status is None:  # REJECT
                # 同 ingestion_id 不同 hash：篡改源未经过 sensitivity gate——
                # 不得存档 full payload（零 secret bytes）
                return self._rejection(envelope, prep, status="REJECTED",
                                       errors=[dedup["reason"]])
            # IDEMPOTENT_REPLAY / DUPLICATE_SOURCE：source_content_hash 已被
            # accepted registry 条目验证非 secret -> full envelope 存档安全
            # （跨进程 replay 依赖 envelopes 存档）
            return self._rejection(envelope, prep, status=status)
        if prep.get("encoding_error"):
            # §16：unsupported binary/encoding -> REJECTED（零 append；source
            # 未经 sensitivity 判定，不存档 full payload）。_prepare 只在
            # admission 通过后才产生 encoding_error——必须在此先于 admission
            # 分支检查（prep 无 admission 键，避免 KeyError）
            return self._rejection(envelope, prep, status="REJECTED",
                                   errors=[prep["encoding_error"]["reason"]])
        if prep["admission"]["decision"] != DECISION_ADMITTED:
            # room 拒绝发生在 sensitivity gate 之前：source 未经判定，不存档
            return self._rejection(envelope, prep, status="ROOM_ADMISSION_DENIED",
                                   errors=["admission denied: %s" % prep["admission"]["reason"]])
        if prep["sensitivity"]["class"] == SECRET_BLOCKED:
            # SECRET_BLOCKED：durable root 内零 secret bytes——不得保存 full
            # envelope payload（sanitized metadata 已进 rejection receipt）
            return self._rejection(envelope, prep, status="SECRET_BLOCKED",
                                   errors=["secret pattern hit -> zero canonical append"])
        if prep.get("attachment_error"):
            return self._rejection(
                envelope, prep, status="SECRET_BLOCKED"
                if "SECRET_BLOCKED" in prep["attachment_error"] else "REJECTED",
                errors=[prep["attachment_error"]])
        with self.registry.publication():
            blocked = self._blocked_publication(envelope, check_known=True)
            if blocked is not None:
                return blocked
            return self._publish_dry_run(envelope, prep)

    def _publish_dry_run(self, envelope, prep):
        # All metadata below belongs to the same admitted attempt.
        save_envelope(self.root, envelope)
        for attached in prep.get("additional_envelopes") or []:
            save_envelope(self.root, attached)
        # 全过：registry + receipt（NOT_COMMITTED，等待人工 approve）
        result = prep["normalize"]
        candidate_ids = [entity[_ID_FIELD[etype]] for etype, entity in result.candidates]
        receipt = self._receipt_payload(envelope, prep, status=STATUS_NOT_COMMITTED)
        receipt_path = self._persist_attempt_receipt(envelope, receipt)
        self.registry.record(
            envelope["ingestion_id"], envelope["source_content_hash"],
            envelope["source_type"], envelope["source_ref"],
            envelope["source_revision"], envelope["requested_room_id"],
            STATUS_NOT_COMMITTED, candidate_ids=candidate_ids,
            receipt_path=receipt_path, note="dry_run passed, awaiting approve")
        return self._report(envelope, prep, status=STATUS_NOT_COMMITTED,
                            receipt_path=receipt_path, audit=receipt["audit"])

    # ======================================================================
    # 公开：approve / commit
    # ======================================================================
    def approve(self, envelope, *, claim_text, memory_type="FACT", confidence="MEDIUM",
                authority_level=None, claim_domain=None, verification_status=None,
                sensitivity_class=None, approved_by=None, approval_digest=None,
                approval_note=None, additional_envelopes=(),
                _replay_counters=None):
        """显式人工批准后的完整 commit 链（G3 approval binding）。

        先重跑全链校验（与 dry_run 相同的 envelope 必须通过），再执行：
        approval gate（review packet digest 绑定）-> immutable evidence
        snapshot -> journal append -> checkpoint -> SQLite -> FTS5 -> Read Model。

        approved_by: 批准人（who）；approval_digest: 可选显式批准 digest——
        与当前 review packet digest 不一致 -> APPROVAL_STALE（zero append）；
        缺省从同 ingestion 的 dry_run receipt 读取绑定。
        """
        revalidation_started = time.perf_counter()
        validate_envelope(envelope)
        prep = self._prepare(
            envelope, claim_text=claim_text, memory_type=memory_type,
            confidence=confidence, authority_level=authority_level,
            claim_domain=claim_domain, verification_status=verification_status,
            sensitivity_class=sensitivity_class,
            additional_envelopes=additional_envelopes,
            replay_counters=_replay_counters)
        admission_revalidation_ms = _elapsed_ms(revalidation_started)
        dedup = prep.get("dedup")
        if dedup is not None:
            if dedup["action"] == ACTION_RECONCILE:
                return self._unresolved_report(envelope, dedup["existing"])
            status = {ACTION_IDEMPOTENT_REPLAY: STATUS_IDEMPOTENT_REPLAY,
                      ACTION_DUPLICATE_SOURCE: STATUS_DUPLICATE_SOURCE}.get(dedup["action"])
            if status is None:
                # 同 ingestion_id 不同 hash：篡改源未经过 sensitivity gate——
                # 不得存档 full payload（零 secret bytes）
                return self._rejection(envelope, prep, status="REJECTED",
                                       errors=[dedup["reason"]])
            # IDEMPOTENT_REPLAY / DUPLICATE_SOURCE：source_content_hash 已被
            # accepted registry 条目验证非 secret -> full envelope 存档安全
            return self._rejection(envelope, prep, status=status)
        if prep.get("encoding_error"):
            # §16：unsupported binary/encoding -> REJECTED（零 append；同
            # dry_run——encoding_error 先于 admission 分支检查）
            return self._rejection(envelope, prep, status="REJECTED",
                                   errors=[prep["encoding_error"]["reason"]])
        if prep["admission"]["decision"] != DECISION_ADMITTED:
            # room 拒绝发生在 sensitivity gate 之前：source 未经判定，不存档
            return self._rejection(envelope, prep, status="ROOM_ADMISSION_DENIED",
                                   errors=["admission denied: %s" % prep["admission"]["reason"]])
        if prep["sensitivity"]["class"] == SECRET_BLOCKED:
            # SECRET_BLOCKED：durable root 内零 secret bytes——不得保存 full
            # envelope payload（sanitized metadata 已进 rejection receipt）
            return self._rejection(envelope, prep, status="SECRET_BLOCKED",
                                   errors=["secret pattern hit -> zero canonical append"])
        if prep.get("attachment_error"):
            return self._rejection(
                envelope, prep, status="SECRET_BLOCKED"
                if "SECRET_BLOCKED" in prep["attachment_error"] else "REJECTED",
                errors=[prep["attachment_error"]])
        # 通过 sensitivity gate：full envelope 存档（审计 + 跨进程 replay 依赖）
        with self.registry.publication():
            blocked = self._blocked_publication(envelope, check_known=True)
            if blocked is not None:
                return blocked
            save_envelope(self.root, envelope)
            for attached in prep.get("additional_envelopes") or []:
                save_envelope(self.root, attached)
        approval, stale = self._approval_gate(
            prep, approved_by=approved_by, approval_digest=approval_digest,
            approval_note=approval_note)
        if stale is not None:
            return self._rejection(envelope, prep, status=STATUS_APPROVAL_STALE,
                                   errors=[stale["reason"]], stale_approval=stale)
        evidence = self._snapshot_evidence(
            envelope, prep.get("additional_envelopes") or ())
        report = self._commit(
            prep, approval_note=approval_note, approval=approval,
            evidence=evidence, _fresh_approval=True)
        if report.get("telemetry") is not None:
            report["telemetry"].setdefault("timing_ms", {})[
                "admission_revalidation_ms"] = admission_revalidation_ms
        return report

    # ======================================================================
    # 公开：retry / status
    # ======================================================================
    def retry(self, ingestion_id, approval_note=None):
        """对未完成/下游失败 ingestion 重试（幂等推进，零新事件重复）。

        COMMITTED_CHECKPOINTED -> IDEMPOTENT_REPLAY（零操作）；
        COMMITTED_UNCHECKPOINTED / DOWNSTREAM_PROJECTION_FAILED -> 继续
        checkpoint + downstream；
        PARTIALLY_COMMITTED -> 从已提交事件之后继续 append；
        NOT_COMMITTED -> 以 receipt 记录参数重新走完整 commit。
        """
        entry = self.registry.get(ingestion_id)
        if entry is None:
            raise PipelineError("registry 无此 ingestion: %s" % ingestion_id)
        envelope = load_envelope(self.root, ingestion_id)
        if envelope is None:
            raise PipelineError("envelope 存档缺失: %s" % ingestion_id)
        receipt = load_receipt(self.root, ingestion_id)
        status = entry["status"]
        action, _, unresolved = dedup_decision(self.registry, envelope)
        if action == ACTION_RECONCILE:
            return self._unresolved_report(envelope, unresolved)
        if status == STATUS_COMMITTED_CHECKPOINTED:
            return self._rejection(envelope, {}, status=STATUS_IDEMPOTENT_REPLAY)
        # 部分失败可能留下 journal 领先于 checkpoint 的不可打开状态（engine.open
        # 要求 head == checkpoint，冻结 runtime）：先对齐，否则 retry 无法继续
        self._heal_checkpoint_if_needed()
        params = (receipt or {}).get("normalize_params") or {}
        # G3：retry 是同一批准链的续跑——沿用首次 approve 的批准与 evidence
        #（不重新 gate：continuation 语义，避免已批准后被误判 stale）
        approval = (receipt or {}).get("approval")
        evidence = (receipt or {}).get("evidence")
        additional_envelopes = []
        for attached_id in (receipt or {}).get("additional_ingestion_ids") or []:
            attached = load_envelope(self.root, attached_id)
            if attached is None:
                raise PipelineError("attached envelope 存档缺失: %s" % attached_id)
            additional_envelopes.append(attached)
        # 已提交但下游未完成：dedup 视为 IDEMPOTENT_REPLAY 会短路，必须跳过 dedup
        # 才能继续 checkpoint/downstream（§12 retry 语义）
        continuation = status in (STATUS_COMMITTED_UNCHECKPOINTED,
                                  STATUS_DOWNSTREAM_PROJECTION_FAILED)
        prep = self._prepare(
            envelope, dedup=not continuation,
            claim_text=params.get("claim_text") or "retry: claim 未存档",
            memory_type=params.get("memory_type") or "FACT",
            confidence=params.get("confidence") or "MEDIUM",
            authority_level=params.get("authority_level"),
            claim_domain=params.get("claim_domain"),
            verification_status=params.get("verification_status"),
            sensitivity_class=params.get("sensitivity_class"),
            additional_envelopes=additional_envelopes)
        if "normalize" not in prep:
            raise PipelineError(
                "retry 前置校验失败（%s）: %s" % (status, prep.get("dedup", {}).get("reason")))
        if status == STATUS_PARTIALLY_COMMITTED:
            # 从已提交事件之后继续（无 multi-event transaction，如实补齐）
            return self._commit(prep, approval_note=approval_note,
                                skip_events=len(entry["committed_event_ids"]),
                                approval=approval, evidence=evidence)
        if status == STATUS_NOT_COMMITTED:
            return self._commit(prep, approval_note=approval_note,
                                approval=approval, evidence=evidence)
        if status == STATUS_COMMITTED_UNCHECKPOINTED:
            # journal 已完整：heal 已补对齐 checkpoint，直接加载后跑下游
            return self._commit(prep, approval_note=approval_note,
                                journal_complete=True, checkpoint_exists=True,
                                approval=approval, evidence=evidence)
        # DOWNSTREAM_PROJECTION_FAILED：journal + checkpoint 已提交，重跑下游
        return self._commit(prep, approval_note=approval_note,
                            journal_complete=True, checkpoint_exists=True,
                            approval=approval, evidence=evidence)

    def _heal_checkpoint_if_needed(self):
        """对齐 checkpoint：engine.open 要求 journal head == checkpoint head
        （冻结 runtime 的确定性重放校验）。append/checkpoint 阶段部分失败会留下
        journal 领先于 checkpoint 的状态——此时任何 engine 会话（含 read-only）
        都无法打开；retry 必须先手动补一个覆盖当前 head 的 checkpoint。

        重放逻辑与 engine.open 相同（read-only 重放 + CanonicalState 重建 +
        aggregate_digest）；只使用 runtime 公共 API，不修改 runtime 文件。"""
        from runtime.checkpoint import CheckpointStore
        from runtime.journal import JournalStore
        from runtime.schema_gate import SchemaGate
        from runtime.state import CanonicalState
        from runtime.writer_lock import WriterLock
        from .envelope import now_iso

        store = CheckpointStore(self.data_dir)
        latest = store.load(read_only=True)
        events, head, _stats = JournalStore(self.data_dir).load(read_only=True)
        if not events:
            return None  # 空 journal：无 checkpoint 可对齐
        if latest is not None and latest["last_event_digest"] == head["last_event_digest"]:
            return None  # 已对齐（最新 checkpoint 覆盖 head）
        lock = WriterLock(self.data_dir)
        lock.acquire(writer_id="ingestion:heal")
        try:
            # Another writer could have published a checkpoint or recorded an
            # uncertain append since the optimistic read above.
            latest = store.load(read_only=True)
            events, head, _stats = JournalStore(self.data_dir).load(read_only=True)
            if not events or (latest and latest["last_event_digest"] == head["last_event_digest"]):
                return None
            unresolved = {event_id for row in self.registry.all() if row["status"] == STATUS_EFFECT_UNKNOWN
                          for event_id in row.get("pending_event_ids", [row["uncertain_event_id"]])}
            first = latest["last_event_sequence"] if latest else 0
            if unresolved and any(ev["event_id"] in unresolved for ev in events[first:]):
                raise PipelineError("Cannot checkpoint an unresolved journal append")
            state = CanonicalState(schema_gate=SchemaGate())
            for ev in events:
                state.validate_payload(ev["event_type"], ev["payload"])
                state.apply_event(ev["event_type"], ev["payload"])
            version = "0.2" if any(e["event_type"] == "STATE_COMMITMENT" for e in events) else "0.1"
            return store.create(state_digest=state.aggregate_digest(), journal_head=head,
                                now_iso=now_iso(), event_schema_version=version)
        finally:
            lock.release()

    def status(self, ingestion_id):
        """registry 状态查询。"""
        return self.registry.status(ingestion_id)

    def audit_completeness(self):
        """attempt audit completeness invariant（机械检查，测试/报告用）。

        1. 每个 durable receipt 的 status 属于已知 terminal/中间状态集合；
        2. 每个 accepted registry 条目都有对应 receipt（registry ⊆ receipts）；
        3. 拒绝/幂等类 receipt 必已 secret-sanitized（无 source_content_hash）；
        4. attempt 计数无丢失：Σ attempt_seq（全部 receipt）== 全部 attempt 数
           （同一 ingestion 多次 attempt 覆盖写同一文件，历史在
           audit.attempt_history——以 Σ attempt_seq 计数不被重试覆盖误导）。

        返回 {"ok", "receipt_count", "attempt_count", "status_counts",
        "violations"}。
        """
        receipts_dir = os.path.join(self.root, "ingestion", "receipts")
        violations = []
        receipt_count = 0
        attempt_count = 0
        status_counts = {}
        if os.path.isdir(receipts_dir):
            for name in sorted(os.listdir(receipts_dir)):
                if not name.endswith(".json"):
                    continue
                receipt_count += 1
                rid = name[:-5]
                rep = load_receipt(self.root, rid)
                status = rep.get("status")
                status_counts[status] = status_counts.get(status, 0) + 1
                audit = rep.get("audit") or {}
                seq = audit.get("attempt_seq")
                if isinstance(seq, int):
                    attempt_count += seq
                if status not in KNOWN_RECEIPT_STATUSES:
                    violations.append("receipt 未知 status: %s（%s）" % (status, name))
                if status in REJECTION_STATUSES:
                    if audit.get("secret_sanitized") is not True:
                        violations.append("%s 拒绝/幂等 receipt 未 sanitize" % name)
                    if "source_content_hash" in (rep.get("envelope") or {}):
                        violations.append("%s 拒绝/幂等 receipt 含 source_content_hash" % name)
        for entry in self.registry.all():
            if load_receipt(self.root, entry["ingestion_id"]) is None:
                violations.append("accepted registry 条目无 receipt: %s"
                                  % entry["ingestion_id"])
        return {"ok": not violations, "receipt_count": receipt_count,
                "attempt_count": attempt_count, "status_counts": status_counts,
                "violations": violations}

    # ======================================================================
    # G2/G3：evidence snapshot + approval gate
    # ======================================================================
    def _review_packet(self, prep):
        """确定性 review packet（G3 what was approved）。"""
        return build_review_packet(prep["envelope"], prep)

    def _approval_gate(self, prep, *, approved_by=None, approval_digest=None,
                       approval_note=None):
        """G3 approval binding：批准必须绑定 specific review packet digest。

        返回 (approval_dict, None) 或 (None, stale_report)：
        - approval_digest 显式提供 -> 以它为准（跨 id 复用旧 digest 会被拒绝）；
        - 否则从同 ingestion 的 dry_run receipt 读绑定 digest；
        - 都无（approve 自包含、无先期 dry_run）-> 本次即批准（绑定本次 digest）；
        - digest 不匹配 -> APPROVAL_STALE（zero append），必须重新 dry-run/approve。
        """
        env = prep["envelope"]
        actual = review_packet_digest(self._review_packet(prep))
        expected, source = approval_digest, "explicit_approval_digest"
        if expected is None:
            receipt = load_receipt(self.root, env["ingestion_id"])
            if receipt is not None and receipt.get("review_packet_digest"):
                expected, source = receipt["review_packet_digest"], "dry_run_receipt"
        if expected is not None and expected != actual:
            return None, {
                "status": STATUS_APPROVAL_STALE,
                "reason": ("approved review packet digest 与当前 candidate 不一致"
                           "（source 变更后复用旧批准）"),
                "expected_digest": expected, "actual_digest": actual,
                "binding_source": source,
            }
        return {
            "status": "APPROVED",
            "approved_by": approved_by or "UNSPECIFIED_APPROVER",
            "approved_at": now_iso(),
            "review_packet_digest": actual,
            "candidate_digest": candidate_digest(prep["normalize"].candidates),
            "binding_source": source,
            "note": approval_note,
        }, None

    def _snapshot_evidence(self, envelope, additional_envelopes=()):
        """G2 immutable evidence snapshot（approve 通过后、commit 前）。"""
        record = self._evidence.snapshot(envelope)
        result = {"content_hash": record["content_hash"], "bytes": record["bytes"],
                  "path": record["path"],
                  "verify": self._evidence.verify(record["content_hash"]),
                  "attachments": []}
        for attached in additional_envelopes or ():
            item = self._evidence.snapshot(attached)
            result["attachments"].append({
                "content_hash": item["content_hash"], "bytes": item["bytes"],
                "path": item["path"],
                "verify": self._evidence.verify(item["content_hash"]),
            })
        result["attachments"].sort(key=lambda item: item["content_hash"])
        return result

    # ======================================================================
    # 内部：commit 执行
    # ======================================================================
    def _admission_state(self, engine):
        return engine.state

    def _commit(self, prep, approval_note=None, skip_events=None,
                journal_complete=False, checkpoint_exists=False,
                approval=None, evidence=None, _fresh_approval=False):
        """journal append（跳过已提交）-> checkpoint -> 下游 -> 状态机推进。

        skip_events: PARTIALLY_COMMITTED 重试时跳过已提交 candidate 数；
        journal_complete: journal 已完整（COMMITTED_UNCHECKPOINTED /
        DOWNSTREAM_PROJECTION_FAILED 重试，零新事件）；
        checkpoint_exists: checkpoint 已存在（DOWNSTREAM_PROJECTION_FAILED
        重试，直接加载后重跑下游）。
        """
        env = prep["envelope"]
        ingestion_id = env["ingestion_id"]
        result = prep["normalize"]
        telemetry = None
        commit_started = time.perf_counter()
        eng, open_metrics = self._open_write_engine()
        lock_hold_started = open_metrics.pop("lock_hold_started")
        if _telemetry_enabled():
            telemetry = {
                "schema_version": "EMH_LOCAL_PIPELINE_TELEMETRY_V1",
                "timing_ms": dict(open_metrics),
                "data_amplification": {
                    "input": {
                        "receipt_bytes": (evidence or {}).get("bytes"),
                        "new_canonical_events": 0,
                    },
                    "canonical": {
                        "historical_events_read": eng.head["last_event_sequence"],
                        "historical_bytes_read": eng.journal.head["byte_offset"],
                        "bytes_appended": 0,
                    },
                },
            }
        new_events = []
        checkpoint = None
        downstream = None
        phase = "append"
        errors = []
        attempted_id = None
        attempted_sequence = None
        start = skip_events or 0
        pending_ids = []
        try:
            # A concurrent writer can close the project after review. Check
            # the authoritative room again under WriterLock before reserving
            # event IDs. Retry only needs this if it will append more events.
            if not journal_complete and start < len(result.candidates):
                decision, reason, current = admit(
                    self._admission_state(eng), env["requested_room_id"])
                if decision != DECISION_ADMITTED or current != prep["room"]:
                    if not _fresh_approval:
                        # Preserve the existing receipt, approval and committed IDs.
                        raise PipelineError("ROOM_ADMISSION_DENIED: room changed before retry")
                    eng.close()
                    return self._rejection(
                        env, prep, status="ROOM_ADMISSION_DENIED",
                        errors=["Room changed after review: %s" % reason])
            with self.registry.publication():
                blocked = self._blocked_publication(env, check_known=not (journal_complete or skip_events))
                if blocked is not None:
                    eng.close()
                    return blocked
                if not journal_complete:
                    pending_ids = [new_event_id() for _ in result.candidates[start:]]
                if pending_ids:
                    # Persist exact IDs before any append. A crash at any later
                    # instruction leaves this reservation until explicitly resolved.
                    self.registry.record(
                        ingestion_id, env["source_content_hash"], env["source_type"],
                        env["source_ref"], env["source_revision"], env["requested_room_id"],
                        STATUS_EFFECT_UNKNOWN, uncertain_event_id=pending_ids[0],
                        pending_event_ids=pending_ids, note="Journal append intent")
                    provisional = self._receipt_payload(
                        env, prep, status=STATUS_EFFECT_UNKNOWN, approval_note=approval_note,
                        approval=approval, evidence=evidence)
                    provisional["journal"].update(events_appended=None, uncertain_event_id=pending_ids[0],
                                                  pending_event_ids=pending_ids)
                    self._persist_attempt_receipt(env, provisional)
        except BaseException:
            eng.close()
            raise
        try:
            if not journal_complete:
                stage_started = time.perf_counter()
                for attempted_id, (entity_type, entity) in zip(pending_ids, result.candidates[start:]):
                    attempted_sequence = eng.head["last_event_sequence"] + 1
                    ev = eng.append_event(
                        event_id=attempted_id, event_type="ENTITY_CREATED",
                        payload={"entity_type": entity_type,
                                 "entity_id": entity[_ID_FIELD[entity_type]],
                                 "entity": entity},
                        producer=PRODUCER, actor=ACTOR_PREFIX + ingestion_id,
                        occurred_at=env["received_at"])
                    new_events.append(ev)
                    attempted_id = None
                if telemetry is not None:
                    telemetry["timing_ms"]["canonical_append_ms"] = \
                        _elapsed_ms(stage_started)
                    telemetry["data_amplification"]["input"][
                        "new_canonical_events"] = len(new_events)
            phase = "checkpoint"
            stage_started = time.perf_counter()
            if checkpoint_exists:
                checkpoint = eng.checkpoints.load(read_only=False)
                if checkpoint is None:
                    raise PipelineError("checkpoint_exists=True 但 checkpoint 目录为空")
            else:
                checkpoint = eng.create_checkpoint()
            if telemetry is not None:
                telemetry["timing_ms"]["checkpoint_ms"] = \
                    _elapsed_ms(stage_started)
                # Include any automatic proof in physical byte counts. Only
                # the actual business events belong to the original receipt.
                journal_metrics = telemetry["data_amplification"]["canonical"]
                journal_metrics["bytes_appended"] = (
                    eng.head["byte_offset"] - journal_metrics["historical_bytes_read"])
                journal_metrics["snapshot_maintenance"] = (
                    "NOT_DUE" if checkpoint_exists else eng.snapshot_maintenance)
                telemetry["data_amplification"]["checkpoint"] = {
                    "entities_read": eng.state.entity_count(),
                    "entities_written": 0,
                    "records_written": 0 if checkpoint_exists else 2,
                    "bytes_written": None,
                    "bytes_written_reason": "EVIDENCE_GAP",
                }
            phase = "downstream"
            downstream = self._run_downstream(
                new_events, checkpoint,
                validated_journal_events=eng.journal)
            if telemetry is not None:
                downstream_telemetry = downstream.pop("telemetry", None) or {}
                telemetry["timing_ms"].update(
                    downstream_telemetry.get("timing_ms") or {})
                telemetry["data_amplification"].update(
                    downstream_telemetry.get("data_amplification") or {})
        except BaseException as exc:
            errors.append("%s 阶段失败: %r" % (phase, exc))
            uncertain_id = None
            if phase == "append":
                # This is the failed writer's own mirror, advanced only after
                # its segment fsync. Another writer cannot contribute an ID.
                last = eng.last_event
                if (attempted_id and last and last["event_id"] == attempted_id
                        and last["sequence_number"] == attempted_sequence
                        and (not new_events or new_events[-1]["event_id"] != attempted_id)):
                    new_events.append(last)
                if attempted_id and getattr(exc, "uncertain_journal_event_id", None) == attempted_id:
                    uncertain_id = attempted_id
                    status = STATUS_EFFECT_UNKNOWN
                else:
                    total_appended = (skip_events or 0) + len(new_events)
                    if total_appended == len(result.candidates):
                        status = STATUS_COMMITTED_UNCHECKPOINTED
                    elif total_appended:
                        status = STATUS_PARTIALLY_COMMITTED
                    else:
                        status = STATUS_NOT_COMMITTED
            elif phase == "checkpoint":
                status = STATUS_COMMITTED_UNCHECKPOINTED
            else:
                status = STATUS_DOWNSTREAM_PROJECTION_FAILED
            return self._finalize(prep, eng, new_events, checkpoint, status,
                                  errors, approval_note=approval_note,
                                  approval=approval, evidence=evidence, uncertain_id=uncertain_id,
                                  pending_ids=pending_ids)
        finally:
            eng.close()
            if telemetry is not None:
                telemetry["timing_ms"]["writer_lock_hold_ms"] = \
                    _elapsed_ms(lock_hold_started)
        finalize_started = time.perf_counter()
        report = self._finalize(
            prep, eng, new_events, checkpoint, STATUS_COMMITTED_CHECKPOINTED,
            errors, downstream=downstream, approval_note=approval_note,
            approval=approval, evidence=evidence, pending_ids=pending_ids)
        if telemetry is not None:
            telemetry["timing_ms"]["pipeline_finalize_ms"] = \
                _elapsed_ms(finalize_started)
            telemetry["timing_ms"]["pipeline_total_ms"] = \
                _elapsed_ms(commit_started)
            report["telemetry"] = telemetry
        return report

    def _open_write_engine(self):
        """Acquire frozen Canonical writer ownership with a bounded wait."""
        acquisition_started = time.perf_counter()
        deadline = time.monotonic() + _CANONICAL_WRITER_WAIT_SECONDS
        attempt_setup_seconds = 0.0
        attempts = 0
        while True:
            attempts += 1
            setup_started = time.perf_counter()
            eng = JournalEngine(self.data_dir)
            attempt_setup_seconds += time.perf_counter() - setup_started
            attempt_started = time.perf_counter()
            try:
                open_canonical(eng)
                return eng, {
                    "writer_acquisition_total_ms": _elapsed_ms(
                        acquisition_started),
                    "writer_acquisition_attempt_setup_ms": int(round(
                        attempt_setup_seconds * 1000.0)),
                    "writer_acquisition_attempts": attempts,
                    "canonical_open_replay_ms": _elapsed_ms(attempt_started),
                    "lock_hold_started": attempt_started,
                }
            except WriterAlreadyActiveError:
                eng.close()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                sleep_for = min(_CANONICAL_WRITER_POLL_SECONDS, remaining)
                time.sleep(sleep_for)

    def _run_downstream(self, new_events, checkpoint,
                        validated_journal_events=None):
        """SQLite Projection + FTS5 + Read Model（journal/checkpoint 已提交）。

        Projection 推进以 checkpoint 为目标：从 journal 重放投影缺失的事件
        （覆盖全新投影 / 上次下游中途失败的部分 apply / 正常增量三种状态），
        new_events 仅供报告统计，不直接决定 apply 序列。
        """
        proj = SQLiteProjection(self.data_dir)
        fts = None
        try:
            telemetry = None
            if _telemetry_enabled():
                telemetry = {
                    "schema_version": "EMH_LOCAL_PIPELINE_TELEMETRY_V1",
                    "timing_ms": {},
                    "data_amplification": {},
                }
            stage_started = time.perf_counter()
            proj.create()
            missing, scan = self._missing_projection_events(
                proj, checkpoint,
                validated_journal_events=validated_journal_events)
            for ev in missing:
                proj.apply_event(ev)
            proj.bind_checkpoint(checkpoint)
            health = proj.health(latest_checkpoint=checkpoint)
            state_digest = proj.state_digest()
            entity_count = len(proj.entities()) if telemetry is not None else None
            if telemetry is not None:
                telemetry["timing_ms"]["sqlite_ms"] = _elapsed_ms(stage_started)
                telemetry["data_amplification"]["sqlite"] = {
                    "journal_events_scanned": scan["events_read"],
                    "journal_bytes_scanned": scan["bytes_read"],
                    "events_applied": len(missing),
                    "rows_read": None,
                    "rows_read_reason": "EVIDENCE_GAP",
                    "rows_written": len(missing),
                    "entity_count_after": entity_count,
                }
            fts = Fts5DiscoveryIndex(self.data_dir, projection=proj)
            stage_started = time.perf_counter()
            fts_report = fts.sync()
            fts_health = fts.health_after_sync()
            if telemetry is not None:
                telemetry["timing_ms"]["fts_ms"] = _elapsed_ms(stage_started)
                telemetry["data_amplification"]["fts"] = {
                    "docs_read": entity_count,
                    "docs_reindexed": fts_report.get("documents_changed"),
                    "docs_written": fts_report.get("documents_changed"),
                }
            rm = None
            if self.readmodel_dir:
                rm_format = os.environ.get("EMH_READMODEL_FORMAT", "v2").strip().lower()
                if rm_format == "v1":
                    builder_class = (_TimedReadModelBuilder if telemetry is not None
                                     else ReadModelBuilder)
                    builder = builder_class(proj, output_dir=self.readmodel_dir)
                    stage_started = time.perf_counter()
                    rm = builder.build(commit=True)
                    if telemetry is not None:
                        readmodel_total = _elapsed_ms(stage_started)
                        telemetry["timing_ms"].update({
                            "readmodel_build_ms": round(
                                max(0, readmodel_total - builder.publish_ms)),
                            "readmodel_publish_ms": builder.publish_ms,
                            "readmodel_ms": readmodel_total,
                        })
                        telemetry["data_amplification"]["readmodel"] = {
                            "entities_read": entity_count,
                            "entities_written": entity_count,
                            "files_read": 0,
                            "files_written": builder.files_written,
                            "bytes_read": None,
                            "bytes_read_reason": "EVIDENCE_GAP",
                            "bytes_written": builder.bytes_written,
                        }
                else:
                    from runtime.readmodel_v2_sharded import ReadModelBuilderV2
                    builder = ReadModelBuilderV2(proj, output_dir=self.readmodel_dir)
                    stage_started = time.perf_counter()
                    rm = builder.build(commit=True)
                    if telemetry is not None:
                        readmodel_total = _elapsed_ms(stage_started)
                        st = builder.stats or {}
                        telemetry["timing_ms"].update({
                            "readmodel_build_ms": int(st.get("build_ms", max(0, readmodel_total - builder.publish_ms))),
                            "readmodel_publish_ms": int(st.get("publish_ms", builder.publish_ms)),
                            "readmodel_ms": readmodel_total,
                        })
                        telemetry["data_amplification"]["readmodel"] = {
                            "entities_read": entity_count,
                            "entities_written": entity_count,
                            "files_read": 0,
                            "files_written": int(st.get("files_written", builder.files_written)),
                            "files_hardlinked": int(st.get("files_hardlinked", 0)),
                            "bytes_read": None,
                            "bytes_read_reason": "EVIDENCE_GAP",
                            "bytes_written": int(st.get("bytes_written", builder.bytes_written)),
                            "bytes_hardlinked": int(st.get("bytes_hardlinked", 0)),
                            "shards_reused": int(st.get("shards_reused", 0)),
                            "shards_rebuilt": int(st.get("shards_rebuilt", 0)),
                        }
            return {
                "projection": {"health": health,
                                "state_digest": state_digest},
                "fts5": {"health": fts_health},
                "read_model": rm,
                **({"telemetry": telemetry} if telemetry is not None else {}),
            }
        finally:
            # 关闭连接（Windows 下未关闭的 SQLite 句柄会锁文件）
            if fts is not None:
                fts.close()
            proj.close()

    def _missing_projection_events(self, proj, checkpoint,
                                   validated_journal_events=None):
        """投影推进目标 = checkpoint：返回投影缺失的 journal 事件（seq 升序）。

        read-only journal 重放（不抢 writer 锁）；投影已包含的事件不重复 apply
        （apply_event 严格 last+1）。"""
        from runtime.journal import JournalStore
        meta = proj.metadata()
        last_applied = meta["last_applied_sequence"]
        target = checkpoint["last_event_sequence"]
        if last_applied >= target:
            return [], {"events_read": 0, "bytes_read": 0}
        if validated_journal_events is None:
            store = JournalStore(self.data_dir)
            events, _head, _stats = store.load(read_only=True)
            bytes_read = _head["byte_offset"]
        elif isinstance(validated_journal_events, JournalStore):
            # The writer has verified the complete contiguous chain. Decode
            # only the missing suffix, even if it spans a recovery checkpoint.
            count = validated_journal_events.head["last_event_sequence"]
            if target > count or last_applied < 0:
                raise PipelineError("projection target exceeds validated journal events")
            missing = validated_journal_events.event_window(last_applied, target)
            if len(missing) != target - last_applied or any(
                    e["sequence_number"] != n for n, e in enumerate(missing, last_applied + 1)):
                raise PipelineError("projection window is not contiguous")
            return missing, {"events_read": count, "bytes_read": 0}
        else:
            events = list(validated_journal_events)
            bytes_read = 0
        if target > len(events):
            raise PipelineError(
                "projection target exceeds validated journal events")
        return (
            [ev for ev in events
             if last_applied < ev["sequence_number"] <= target],
            {
                "events_read": len(events),
                "bytes_read": bytes_read,
            },
        )

    def _finalize(self, prep, eng, new_events, checkpoint, status, errors,
                  downstream=None, approval_note=None, approval=None,
                  evidence=None, uncertain_id=None, pending_ids=None):
        """registry + receipt 收尾（如实记录部分失败）。"""
        env = prep["envelope"]
        ingestion_id = env["ingestion_id"]
        if eng is not None and uncertain_id is None:
            eng.close()
        with self.registry.publication():
            if pending_ids:
                entry = self.registry.get(ingestion_id)
                if (not entry or entry["status"] != STATUS_EFFECT_UNKNOWN
                        or entry.get("pending_event_ids") != pending_ids
                        or entry["source_content_hash"] != env["source_content_hash"]):
                    raise PipelineError("Journal append intent changed before finalization")
            else:
                blocked = self._blocked_publication(env)
                if blocked is not None:
                    return blocked
            return self._publish_result(prep, new_events, checkpoint, status, errors, downstream,
                                        approval_note, approval, evidence, uncertain_id, pending_ids)

    def _publish_result(self, prep, new_events, checkpoint, status, errors, downstream,
                        approval_note, approval, evidence, uncertain_id, pending_ids):
        env = prep["envelope"]
        ingestion_id = env["ingestion_id"]
        result = prep["normalize"]
        event_ids = [ev["event_id"] for ev in new_events]
        # The durable receipt and registry describe the entire ingestion.
        # The operation report below counts only events added on this attempt.
        previous = self.registry.get(ingestion_id) or {}
        committed_ids = list(dict.fromkeys([*previous.get("committed_event_ids", ()), *event_ids]))
        receipt = self._receipt_payload(
            env, prep, status=status, event_ids=committed_ids,
            checkpoint=checkpoint, downstream=downstream, errors=errors,
            approval_note=approval_note, approval=approval, evidence=evidence)
        if uncertain_id is not None:
            receipt["journal"].update(events_appended=None, uncertain_event_id=uncertain_id)
        receipt_path = self._persist_attempt_receipt(env, receipt, pending_ids=pending_ids)
        self.registry.record(
            ingestion_id, env["source_content_hash"], env["source_type"],
            env["source_ref"], env["source_revision"], env["requested_room_id"],
            status,
            candidate_ids=[entity[_ID_FIELD[etype]]
                           for etype, entity in result.candidates],
            committed_event_ids=committed_ids, uncertain_event_id=uncertain_id,
            resolves_pending_ids=pending_ids,
            checkpoint_id=None if checkpoint is None else checkpoint["checkpoint_id"],
            receipt_path=receipt_path,
            note=(errors[0] if errors else None))
        return self._report(env, prep, status=status, receipt_path=receipt_path,
                            event_ids=event_ids, checkpoint=checkpoint,
                            downstream=downstream, errors=errors,
                            approval=approval, evidence=evidence,
                            audit=receipt["audit"], uncertain_id=uncertain_id)

    def _unresolved_report(self, envelope, entry):
        report = self._report(
            envelope, {}, status=STATUS_EFFECT_UNKNOWN, receipt_path=entry["receipt_path"],
            event_ids=entry["committed_event_ids"], uncertain_id=entry["uncertain_event_id"],
            errors=["Journal append requires reconciliation using the original event ID."])
        report["unresolved_ingestion_id"] = entry["ingestion_id"]
        if entry.get("pending_event_ids"):
            report["journal_effects"]["pending_event_ids"] = list(entry["pending_event_ids"])
        return report

    def _blocked_publication(self, envelope, *, check_known=False):
        entry = self.registry.get(envelope["ingestion_id"])
        if entry and entry["status"] == STATUS_EFFECT_UNKNOWN and (
                entry["source_content_hash"] != envelope["source_content_hash"]):
            return self._report(envelope, {}, status="REJECTED",
                                errors=["ingestion_id conflicts with a pending append"])
        action, reason, entry = dedup_decision(self.registry, envelope)
        if action == ACTION_RECONCILE:
            return self._unresolved_report(envelope, entry)
        if check_known and entry is not None:
            if action in (ACTION_IDEMPOTENT_REPLAY, ACTION_DUPLICATE_SOURCE):
                return self._report(envelope, {"dedup": {"action": action, "reason": reason}},
                                    status=action, receipt_path=entry["receipt_path"])
            if entry["status"] == STATUS_PARTIALLY_COMMITTED:
                return self._report(envelope, {}, status=STATUS_PARTIALLY_COMMITTED,
                                    receipt_path=entry["receipt_path"],
                                    errors=["Continue the original partially committed ingestion using retry."])
        return None

    # ======================================================================
    # 报告 / receipt 构造
    # ======================================================================
    def _report(self, envelope, prep, *, status, dedup_only=False, receipt_path=None,
                event_ids=None, checkpoint=None, downstream=None, errors=None,
                approval=None, evidence=None, stale_approval=None, audit=None, uncertain_id=None):
        """统一报告结构（DryRunReport / CommitReport 共用骨架）。"""
        report = {
            "report_type": ("DEDUP" if status in (STATUS_IDEMPOTENT_REPLAY,
                                                   STATUS_DUPLICATE_SOURCE)
                            else ("DRY_RUN" if status in (
                                STATUS_NOT_COMMITTED, "ROOM_ADMISSION_DENIED",
                                "SECRET_BLOCKED", "REJECTED")
                                  else "COMMIT")),
            "ingestion_id": envelope["ingestion_id"],
            "status": status,
            "envelope": self._envelope_summary(envelope),
        }
        if audit is not None:
            report["audit"] = audit
        if prep.get("dedup") is not None:
            report["dedup"] = prep["dedup"]
        if prep.get("admission") is not None:
            report["admission"] = prep["admission"]
        if prep.get("sensitivity") is not None:
            report["sensitivity"] = prep["sensitivity"]
        if prep.get("additional_envelopes"):
            report["evidence_attachments"] = [{
                "ingestion_id": item["ingestion_id"],
                "source_type": item["source_type"],
                "source_ref": item["source_ref"],
                "source_revision": item.get("source_revision"),
                "content_hash": item["source_content_hash"],
            } for item in prep["additional_envelopes"]]
        if not dedup_only and prep.get("normalize") is not None:
            result = prep["normalize"]
            report["candidates"] = [
                {"entity_type": etype, "entity_id": entity[_ID_FIELD[etype]],
                 "entity_digest": entity.get("entity_digest")}
                for etype, entity in result.candidates]
            report["authority_decided"] = {
                k: {"value": v[0], "used_default": v[1]}
                for k, v in result.authority_decided.items()}
            report["normalize_params"] = prep["normalize_params"]
            # G3：review packet 与绑定 digest（dry_run / commit 均机械可核对）
            report["review_packet"] = self._review_packet(prep)
            report["review_packet_digest"] = review_packet_digest(
                report["review_packet"])
        report["journal_effects"] = {
            "events_appended": len(event_ids) if event_ids else 0,
            "new_event_ids": event_ids or [],
            "sequence_delta": len(event_ids) if event_ids else 0,
            "checkpoint_created": checkpoint is not None,
        }
        if uncertain_id is not None:
            report["journal_effects"].update(events_appended=None, sequence_delta=None,
                                             uncertain_event_id=uncertain_id)
        if checkpoint is not None:
            report["checkpoint"] = {
                "checkpoint_id": checkpoint["checkpoint_id"],
                "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
            }
        if downstream is not None:
            report["downstream"] = downstream
        if receipt_path is not None:
            report["receipt_path"] = receipt_path
        if approval is not None:
            report["approval"] = approval
        if evidence is not None:
            report["evidence"] = evidence
        if stale_approval is not None:
            report["stale_approval"] = stale_approval
        if errors:
            report["errors"] = errors
        return report

    def _envelope_summary(self, envelope, sanitize=False):
        """envelope 非敏感审计摘要；sanitize=True（拒绝/幂等 receipt）剥离
        source_content_hash（secret source 的 hash 可能构成敏感指纹，保守不落）。"""
        summary = {k: envelope[k] for k in (
            "ingestion_id", "ingestion_schema_version", "received_at", "source_type",
            "source_ref", "source_revision", "source_content_hash",
            "requested_room_id", "producer", "adapter_id", "adapter_version")}
        if sanitize:
            summary.pop("source_content_hash", None)
        return summary

    def _audit_payload(self, ingestion_id, status, sanitize, evidence_retained=False):
        """attempt audit 块：attempt_seq 递增 + 前次 attempt 历史摘要（非敏感）。

        同一 ingestion 多次 attempt（dry_run -> commit -> replay -> retry）覆盖写
        同一 receipt 文件——历史在 attempt_history 中机械保留，audit completeness
        以 Σ attempt_seq == 全部 attempt 数 为 invariant（不被重试覆盖误导）。
        """
        old = load_receipt(self.root, ingestion_id) or {}
        old_audit = old.get("audit") or {}
        prev_seq = old_audit.get("attempt_seq") or 0
        history = list(old_audit.get("attempt_history") or [])
        if old:
            history.append({"attempt_seq": prev_seq,
                            "status": old_audit.get("attempt_status", old.get("status")),
                            "attempted_at": old_audit.get("attempted_at")})
        return {
            "audit_schema_version": "0.1",
            "attempt_seq": prev_seq + 1,
            "attempted_at": now_iso(),
            "attempt_status": status,
            "attempt_history": history[-32:],
            "durable_rejection_receipt": status in REJECTION_STATUSES,
            "secret_sanitized": sanitize,
            "source_content_hash_persisted": not sanitize,
            "evidence_retained": evidence_retained,
        }

    def _persist_attempt_receipt(self, envelope, payload, *, pending_ids=None):
        """写 attempt receipt（覆盖写最新状态）。

        旧 receipt 的成功审计字段（approval / evidence / checkpoint / journal /
        downstream / review_packet_digest / candidate_digest / candidates /
        normalize_params）在新 payload 缺失时继承——幂等重放 / 拒绝覆盖不丢失
        G3 approval trace 与既有审计轨迹。"""
        old = load_receipt(self.root, envelope["ingestion_id"]) or {}
        if pending_ids and old.get("journal", {}).get("pending_event_ids") == pending_ids:
            # The intent and its outcome are one attempt and share the audit sequence.
            payload["audit"] = {**old["audit"], "attempt_status": payload["status"]}
        for key in ("approval", "evidence", "checkpoint", "journal", "downstream",
                    "review_packet_digest", "candidate_digest", "candidates",
                    "normalize_params", "authority_decided",
                    "additional_ingestion_ids"):
            if key in old and key not in payload:
                payload[key] = old[key]
        return write_receipt(self.root, envelope["ingestion_id"], payload)

    def _rejection(self, envelope, prep, status, *, errors=None,
                   stale_approval=None):
        """拒绝/幂等 terminal 统一出口：写 durable non-sensitive attempt receipt
        （不入 accepted registry；SECRET_BLOCKED 零 secret 零 hash）。

        receipt 持久化自身失败 -> AUDIT_PERSISTENCE_FAILED（显式失败态，保留错误
        证据；不伪装成正常拒绝完成；不因此保存 secret bytes）。"""
        try:
            with self.registry.publication():
                blocked = self._blocked_publication(envelope)
                if blocked is not None:
                    return blocked
                key = envelope["ingestion_id"]
                original = load_receipt(self.root, key) or {}
                if original.get("status") == STATUS_COMMITTED_CHECKPOINTED:
                    # A later attempt may update the audit, never the original
                    # successful binding used by reconciliation and backup.
                    audit = self._audit_payload(key, status, sanitize=True,
                                                evidence_retained=bool(original.get("evidence")))
                    receipt = {**original, "audit": audit}
                    path = write_receipt(self.root, key, receipt)
                else:
                    if status in (STATUS_IDEMPOTENT_REPLAY, STATUS_DUPLICATE_SOURCE):
                        save_envelope(self.root, envelope)
                    receipt = self._receipt_payload(envelope, prep, status=status, errors=errors,
                                                    stale_approval=stale_approval, sanitize=True)
                    path = self._persist_attempt_receipt(envelope, receipt)
        except (OSError, ReceiptError) as exc:
            return self._report(
                envelope, prep, status=STATUS_AUDIT_PERSISTENCE_FAILED,
                errors=["attempt receipt 持久化失败（拒绝已确定，zero canonical "
                        "append）: %r" % (exc,)])
        return self._report(envelope, prep, status=status, receipt_path=path,
                            errors=errors, stale_approval=stale_approval,
                            audit=receipt["audit"])

    def _receipt_payload(self, envelope, prep, *, status, event_ids=None,
                         checkpoint=None, downstream=None, errors=None,
                         approval_note=None, approval=None, evidence=None,
                         stale_approval=None, sanitize=False):
        """receipt 完整负载（含 normalize 参数，retry 可恢复）。

        sanitize=True（拒绝/幂等 attempt receipt）：剥离 envelope 的
        source_content_hash 与 sensitivity reasons——secret source 的 hash 与
        匹配模式描述均可能构成敏感指纹，保守不落审计文件。"""
        payload = {
            "receipt_schema_version": RECEIPT_SCHEMA_VERSION,
            "ingestion_id": envelope["ingestion_id"],
            "status": status,
            "envelope": self._envelope_summary(envelope, sanitize=sanitize),
            "audit": self._audit_payload(
                envelope["ingestion_id"], status, sanitize,
                evidence_retained=evidence is not None),
        }
        if prep.get("additional_envelopes"):
            payload["additional_ingestion_ids"] = [
                item["ingestion_id"] for item in prep["additional_envelopes"]]
        if prep.get("admission") is not None:
            payload["admission"] = prep["admission"]
        if prep.get("sensitivity") is not None:
            sens = dict(prep["sensitivity"])
            if sanitize and "reasons" in sens:
                sens = {"class": sens["class"], "canonical": sens.get("canonical")}
            payload["sensitivity"] = sens
        if prep.get("normalize") is not None:
            result = prep["normalize"]
            payload["candidates"] = [
                {"entity_type": etype, "entity_id": entity[_ID_FIELD[etype]],
                 "entity_digest": entity.get("entity_digest"),
                 "claim": entity.get("claim")}
                for etype, entity in result.candidates]
            payload["authority_decided"] = {
                k: {"value": v[0], "used_default": v[1]}
                for k, v in result.authority_decided.items()}
            payload["normalize_params"] = prep["normalize_params"]
            # G3：binding digest（dry_run 时即存入；approve/commit 机械比对）
            payload["review_packet_digest"] = review_packet_digest(
                build_review_packet(envelope, prep))
            payload["candidate_digest"] = candidate_digest(result.candidates)
        payload["journal"] = {
            "events_appended": len(event_ids) if event_ids else 0,
            "event_ids": event_ids or [],
        }
        if checkpoint is not None:
            payload["checkpoint"] = {
                "checkpoint_id": checkpoint["checkpoint_id"],
                "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
            }
        if downstream is not None:
            payload["downstream"] = downstream
        if errors:
            payload["errors"] = errors
        if approval is not None:
            payload["approval"] = approval
        elif approval_note is not None:
            payload["approval"] = {"note": approval_note, "status": "APPROVED"}
        elif sanitize:
            # 拒绝/幂等 attempt：approval 不适用（任务允许项 approval_status=
            # NOT_APPLICABLE），显式标注避免与“已通过审批”混淆。若旧 receipt
            # 已有批准的 approval trace（拒绝覆盖旧 attempt 时），继承之——
            # G3 approval 绑定不因拒绝覆盖而丢失（AR9）
            old = load_receipt(self.root, envelope["ingestion_id"]) or {}
            payload["approval"] = old.get("approval") or {"status": "NOT_APPLICABLE"}
        if evidence is not None:
            payload["evidence"] = evidence
        return payload
