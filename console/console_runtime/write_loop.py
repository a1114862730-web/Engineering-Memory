"""Write Loop：Intake -> Prepare -> Review -> Approve -> Canonical（GOAL-EMH-9 §15）。

正式链（任务卡 §15，不可跳过、不可乱序）：
  Candidate -> Prepare -> Sensitivity -> Room -> Review Packet -> User Approve
  -> Existing Canonical Ingestion -> Journal -> Checkpoint -> SQLite -> FTS
  -> Local Read Model -> Receipt

不变量（V1 P0）：
- Passive != Canonical Write（§11）：candidate 进入 Inbox 后 journal bytes /
  event sequence / state_digest 全部不变，直到用户 approve；
- DETECTED 阶段不存档 envelope payload（未过 sensitivity gate，零 secret
  bytes）；prepare 通过 gate 后才把 envelope 快照写入 candidate；
- Approve 必须显式确认 candidate_id + candidate_digest + review_packet_digest
  （§14 Approval Binding）；binding 失效 -> STALE（terminal），拒绝提交旧内容；
- 禁止 auto-approve / 自动 supersession；UI/CLI 永远不直接写 Journal/SQLite/FTS
  （全部 canonical 写入经由 frozen IngestionPipeline 的 dry_run/approve 链）。
"""
import hashlib
import os
import time
from pathlib import Path

from ingestion.adapters.agent_report import (AgentReportAdapter,
                                              SOURCE_TYPE_AGENT_REPORT)
from ingestion.adapters.git_file import GitFileAdapter
from ingestion.adapters.local_file import LocalFileAdapter
from ingestion.adapters.runtime_receipt import RuntimeReceiptAdapter
from ingestion.envelope import validate_envelope
from ingestion.pipeline import IngestionPipeline
from ingestion.receipt import load_envelope, load_receipt, save_envelope
from ingestion.sensitivity import (SECRET_BLOCKED, SEMANTIC_INVALID_INPUT,
                                   SEMANTIC_SECRET_BLOCKED,
                                   classify_source_content,
                                   classify_structured_source)
from runtime.jcs import canonical_json

from .candidate_store import (CandidateConflictError, CandidateStore,
                              candidate_digest, evidence_from_envelope, now_iso)
from .canonical import CanonicalSession
from .contracts import (MEMORY_TYPE_BY_CANDIDATE_TYPE, PROJECT_CONTEXT_REQUIRED)
from .paths import canonical_root, readmodel_dir, run_dir
from .projects import (GLOBAL_GOVERNANCE_RESOLUTION_METHOD,
                       ProjectResolutionError, ResolvedRoomBinding,
                       resolve_project)

# candidate 状态机合法推进（REJECTED/APPROVED terminal；STALE/FAILED 可重试）
_PREPARE_ALLOWED_FROM = ("DETECTED", "FAILED", "STALE")

# dry_run/approve 全链校验后由 pipeline 报告的失败类状态（zero canonical append）
PIPELINE_REJECT_STATUSES = frozenset({
    "SECRET_BLOCKED", "ROOM_ADMISSION_DENIED", "REJECTED",
    "IDEMPOTENT_REPLAY", "DUPLICATE_SOURCE",
})
_UNSET = object()


def _preflight_structured_material(raw, context=None, project_roots=()):
    """结构化内容扫 semantic leaves；raw text 保留原 scanner。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WriteLoopError("INVALID_SEMANTIC_INPUT:INVALID_UNICODE")
    reports = [classify_source_content(
        text, project_roots=project_roots)]
    if context is not None:
        reports.append(classify_structured_source(
            context, project_roots=project_roots))
    for inspection in reports:
        if inspection["decision"] == SEMANTIC_SECRET_BLOCKED:
            raise WriteLoopError(
                "SECRET_BLOCKED: structured material 未持久化")
        if inspection["decision"] == SEMANTIC_INVALID_INPUT:
            raise WriteLoopError(
                "INVALID_SEMANTIC_INPUT:%s" % inspection["reason_code"])


def _compact_persisted_report(report):
    """Strip fields already persisted at candidate top level to bound JSONL bloat.

    The full report is still returned to callers; candidate top-level fields
    (review_packet, review_packet_digest, normalize_params) remain authoritative
    and unchanged, so candidate_digest and approval bindings are unaffected.
    """
    if not isinstance(report, dict):
        return report
    compact = {
        key: value for key, value in report.items()
        if key not in ("review_packet", "normalize_params")
    }
    downstream = compact.get("downstream")
    if isinstance(downstream, dict) and isinstance(downstream.get("read_model"), dict):
        rm = downstream["read_model"]
        slim_rm = {
            key: value for key, value in rm.items()
            if key not in ("files", "blocked_entities", "shard_fingerprints")
        }
        if "blocked_entities" in rm and isinstance(rm["blocked_entities"], list):
            slim_rm["blocked_entity_count"] = len(rm["blocked_entities"])
        compact["downstream"] = {**downstream, "read_model": slim_rm}
    return compact


class WriteLoopError(ValueError):
    """write loop 层错误（状态机非法 / 配置错误）。"""


class ApprovalBindingError(WriteLoopError):
    """Approval Binding 校验失败（内容变化后复用旧批准）。"""

    def __init__(self, message, stale_report=None):
        super().__init__(message)
        self.stale_report = stale_report


def _observe_replay(counters, field, reason=None):
    if counters is None:
        return
    counters[field] += 1
    if reason is not None:
        counters["reuse_rejected_reason"].append(reason)


class _ControlledGlobalAdmissionState:
    """Read-only admission view for one system-resolved GLOBAL Room."""

    def __init__(self, state, binding):
        self._state = state
        self._binding = binding

    def get(self, entity_id):
        entry = self._state.get(entity_id)
        if entity_id != self._binding.room_id or entry is None:
            return entry
        entity_type, room = entry
        if (entity_type != "ROOM"
                or room.get("room_type") != "GLOBAL"
                or room.get("status") != "ALWAYS"
                or room.get("project_id") is not None
                or room.get("authority_scope") != "GLOBAL"):
            return entry
        # Reuse the frozen Pipeline unchanged.  Only this instance-local,
        # read-only admission view maps the already verified GLOBAL target to
        # the router's ACTIVE PROJECT shape; the normalized entity retains the
        # canonical Room id and GLOBAL authority_scope.
        room = dict(room)
        room["room_type"] = "PROJECT"
        room["status"] = "ACTIVE"
        room["project_id"] = self._binding.project_id
        return entity_type, room


class _ControlledGlobalAdmissionEngine:
    def __init__(self, engine, binding):
        self._engine = engine
        self.state = _ControlledGlobalAdmissionState(engine.state, binding)

    def close(self):
        self._engine.close()


class _ObservationBoundNormalizer:
    """Bind one validated occurrence time into the existing Normalizer."""

    def __init__(self, delegate, observed_at):
        self._delegate = delegate
        self._observed_at = observed_at

    def normalize(self, *args, **kwargs):
        supplied = kwargs.get("observed_at")
        if supplied is not None and supplied != self._observed_at:
            raise WriteLoopError("OBSERVED_AT_BINDING_CONFLICT")
        kwargs["observed_at"] = self._observed_at
        return self._delegate.normalize(*args, **kwargs)


class _ObservationBoundPipelineMixin:
    """Keep observed_at in WriteLoop params without changing Pipeline APIs."""

    def __init__(self, *args, observed_at=None, **kwargs):
        self._bound_observed_at = observed_at
        super().__init__(*args, **kwargs)
        if observed_at is not None:
            self._normalizer = _ObservationBoundNormalizer(
                self._normalizer, observed_at)

    def _prepare(self, *args, **kwargs):
        prepared = super()._prepare(*args, **kwargs)
        if (self._bound_observed_at is not None
                and prepared.get("normalize_params") is not None):
            params = dict(prepared["normalize_params"])
            params["observed_at"] = self._bound_observed_at
            prepared["normalize_params"] = params
        return prepared

    def retry(self, ingestion_id, approval_note=None):
        if self._bound_observed_at is None:
            receipt = load_receipt(self.root, ingestion_id)
            observed_at = ((receipt or {}).get("normalize_params") or {}).get(
                "observed_at")
            if observed_at is not None:
                return self._clone_with_observed_at(observed_at).retry(
                    ingestion_id, approval_note=approval_note)
        return super().retry(ingestion_id, approval_note=approval_note)

    def _clone_with_observed_at(self, observed_at):
        kwargs = {
            "data_dir": self.data_dir,
            "root": self.root,
            "readmodel_dir": self.readmodel_dir,
            "registry": self.registry,
            "classifier": self._classifier,
            "project_roots": self._project_roots,
            "observed_at": observed_at,
        }
        if hasattr(self, "_resolved_binding"):
            kwargs["resolved_binding"] = self._resolved_binding
        return type(self)(**kwargs)


class _ObservationBoundIngestionPipeline(
        _ObservationBoundPipelineMixin, IngestionPipeline):
    pass


class _ControlledGlobalIngestionPipeline(
        _ObservationBoundPipelineMixin, IngestionPipeline):
    """Existing Pipeline with a bounded, instance-local GLOBAL admission view."""

    def __init__(self, *args, resolved_binding, **kwargs):
        super().__init__(*args, **kwargs)
        self._resolved_binding = resolved_binding

    def _admission_state(self, engine):
        return _ControlledGlobalAdmissionState(engine.state, self._resolved_binding)

    def _readonly_engine(self):
        engine = super()._readonly_engine()
        return _ControlledGlobalAdmissionEngine(
            engine, self._resolved_binding)


def build_normalize_params(candidate_type, claim, claim_domain, *,
                           confidence="MEDIUM", authority_level=None,
                           verification_status=None, sensitivity_class=None,
                           observed_at=None):
    """candidate -> pipeline normalize 参数（claim_text/memory_type 机械映射）。"""
    params = {
        "claim_text": claim,
        "memory_type": MEMORY_TYPE_BY_CANDIDATE_TYPE[candidate_type],
        "confidence": confidence,
        "authority_level": authority_level,
        "claim_domain": claim_domain,
        "verification_status": verification_status,
        "sensitivity_class": sensitivity_class,
    }
    if observed_at is not None:
        params["observed_at"] = observed_at
    return params


class WriteLoop:
    """Intake -> Prepare -> Review -> Approve -> Canonical 的完整编排。

    操作层事实源 = CandidateStore（console/run/candidates.jsonl）；
    canonical 事实源 = 冻结 IngestionPipeline + CanonicalSession。
    """

    def __init__(self, canonical_root_dir=None, run_dir_path=None,
                 readmodel_dir_path=None, store=None, *,
                 candidate_store_path=None, candidate_lock_root=None,
                 project_registry_root=None):
        self.data_dir = str(Path(canonical_root_dir or canonical_root()).resolve())
        self.run_dir = Path(run_dir_path or run_dir())
        self.readmodel_dir = readmodel_dir_path or readmodel_dir()
        self.store = store if store is not None else CandidateStore(
            candidate_store_path or self.run_dir / "candidates.jsonl",
            lock_root=candidate_lock_root)
        self.project_registry_root = Path(
            project_registry_root) if project_registry_root is not None else self.run_dir
        self._pipeline = None

    # ======================================================================
    # Intake（被动投递：只进 Inbox，零 canonical 写入）
    # ======================================================================
    def intake_git(self, repo_root, commit_revision, relative_path, *,
                   candidate_type, claim, claim_domain,
                   project_id=None, working_dir=None, sensitivity_hint=None,
                   confidence="MEDIUM", authority_level=None,
                   verification_status=None, source_filename=None,
                   note=None):
        """Git committed evidence -> Candidate（DETECTED，进 Inbox）。

        repo_root/commit/relative_path 仅存为 operation metadata（fetch
        参数）；DETECTED 阶段零 payload 落盘。返回 candidate 记录。
        """
        return self._intake(
            candidate_type=candidate_type, claim=claim, claim_domain=claim_domain,
            project_id=project_id, working_dir=working_dir,
            sensitivity_hint=sensitivity_hint, confidence=confidence,
            authority_level=authority_level, verification_status=verification_status,
            intake_source={
                "adapter_id": GitFileAdapter.adapter_id,
                "adapter_version": GitFileAdapter.adapter_version,
                "source_type": GitFileAdapter.default_source_type,
                "fetch": {
                    "repo_root": str(Path(repo_root).resolve()),
                    "commit_revision": commit_revision,
                    "relative_path": relative_path,
                    "source_filename": source_filename,
                },
            },
            note=note)

    def intake_file(self, path, *, candidate_type, claim, claim_domain,
                    source_type, project_id=None, working_dir=None,
                    sensitivity_hint=None, confidence="MEDIUM",
                    authority_level=None, verification_status=None,
                    source_filename=None, note=None):
        """本地文件 evidence -> Candidate（DETECTED，进 Inbox）。"""
        return self._intake(
            candidate_type=candidate_type, claim=claim, claim_domain=claim_domain,
            project_id=project_id, working_dir=working_dir,
            sensitivity_hint=sensitivity_hint, confidence=confidence,
            authority_level=authority_level, verification_status=verification_status,
            intake_source={
                "adapter_id": LocalFileAdapter.adapter_id,
                "adapter_version": LocalFileAdapter.adapter_version,
                "source_type": source_type,
                "fetch": {
                    "path": str(Path(path).resolve()),
                    "source_filename": source_filename,
                },
            },
            note=note)

    def intake_agent_report(self, report, *, agent_name, report_id,
                            candidate_type, claim, claim_domain,
                            project_id=None, working_dir=None,
                            source_revision=None, sensitivity_hint=None,
                            confidence="MEDIUM", authority_level=None,
                            verification_status=None, source_filename=None,
                            note=None, observed_at=None,
                            _resolved_room_binding=None,
                            _verified_request_context=None,
                            _replay_counters=None):
        """Inline AgentReport -> Candidate（硬上限 1 MiB，先 gate 后存原文）。

        report 只接受 inline str/bytes；Adapter 的 1 MiB / UTF-8 strict 守卫在
        任何 durable write 之前运行。通过现有 pipeline 的只读全链预检后，
        exact bytes 才进入既有 ingestion envelope store；candidate JSONL 仅存
        source ref/hash，不复制 payload。
        """
        if isinstance(report, str):
            raw = report.encode("utf-8")
        elif isinstance(report, (bytes, bytearray)):
            raw = bytes(report)
        else:
            raise WriteLoopError("inline AgentReport 必须为 str 或 bytes")
        _preflight_structured_material(
            raw, project_roots=self._known_project_roots(
                str(self.project_registry_root)))
        claim = claim.strip()
        if not claim:
            raise WriteLoopError("claim 必须为非空字符串")
        verified_state = None
        if _verified_request_context is None:
            _observe_replay(_replay_counters, "replay_executed")
            project, room = self._resolve_project_room(
                project_id, working_dir,
                resolved_binding=_resolved_room_binding)
        else:
            try:
                project, room, verified_state = self._reuse_request_context(
                    project_id, _resolved_room_binding,
                    _verified_request_context)
            except WriteLoopError as exc:
                _observe_replay(
                    _replay_counters, "reuse_rejected", reason=str(exc))
                raise
            _observe_replay(
                _replay_counters, "request_context_reuse_hits")
            _observe_replay(_replay_counters, "replay_avoided")
        result = AgentReportAdapter().read_source(
            raw, agent_name=agent_name, report_id=report_id,
            source_revision=source_revision,
            requested_room_id=room["room_id"],
            source_filename=source_filename,
            sensitivity_hint=sensitivity_hint,
            claim_domain_hint=claim_domain)
        envelope = result.to_envelope()
        envelope["source_revision"] = result.source_revision
        validate_envelope(envelope)
        normalize_params = build_normalize_params(
            candidate_type, claim, claim_domain, confidence=confidence,
            authority_level=authority_level,
            verification_status=verification_status,
            observed_at=observed_at)
        pipeline = self._pipeline_for_binding(
            _resolved_room_binding, observed_at=observed_at)
        self._preflight_envelope(
            envelope, normalize_params, pipeline=pipeline,
            verified_canonical_state=verified_state,
            replay_counters=_replay_counters)
        # 仅在 sensitivity 已通过后复用现有受控 envelope store；不另造
        # Candidate payload store，也不把原文写进 candidates.jsonl。
        save_envelope(pipeline.root, envelope)
        intake_source = {
            "adapter_id": AgentReportAdapter.adapter_id,
            "adapter_version": AgentReportAdapter.adapter_version,
            "source_type": SOURCE_TYPE_AGENT_REPORT,
            "source_store": "INGESTION_ENVELOPE_STORE",
            "fetch": {
                "ingestion_id": envelope["ingestion_id"],
                "agent_name": agent_name,
                "report_id": report_id,
                "source_filename": result.source_filename,
            },
            "source_ref": envelope["source_ref"],
            "source_revision": envelope.get("source_revision"),
            "source_content_hash": envelope["source_content_hash"],
            "sensitivity_hint": sensitivity_hint,
        }
        if _resolved_room_binding is not None:
            intake_source["controlled_room_binding"] = {
                "project_id": _resolved_room_binding.project_id,
                "room_id": _resolved_room_binding.room_id,
                "authority_scope": _resolved_room_binding.authority_scope,
                "resolution_method": _resolved_room_binding.resolution_method,
            }
        evidence = evidence_from_envelope(
            envelope, source_filename=result.source_filename)
        extra = {"intake_method": "inline_agent_report", "note": note,
                 "project_resolution": {k: project[k]
                                        for k in ("project_id", "method")}}
        return self.store.create(
            candidate_type=candidate_type,
            project_id=project["project_id"], room_id=room["room_id"],
            claim=claim, claim_domain=claim_domain, evidence=evidence,
            normalize_params=normalize_params,
            sensitivity_hint=sensitivity_hint, intake_source=intake_source,
            extra=extra)

    def intake_runtime_receipt(self, receipt, *, receipt_kind, candidate_type,
                               claim, claim_domain, project_id=None,
                               working_dir=None, source_ref=None,
                               source_revision=None, sensitivity_hint=None,
                               confidence="MEDIUM", authority_level=None,
                               verification_status=None, source_filename=None,
                               note=None, extra=None):
        """Inline runtime receipt bytes -> Candidate（DETECTED，进 Inbox）。

        普通材料 intake 通道（镜像 intake_agent_report 模式）：receipt_kind
        必须是 RuntimeReceiptAdapter 白名单内的 frozen
        source_type 形态（TEST_RESULT / RUNTIME_RECEIPT / POWERSHELL_FACT），
        adapter 自身强制该约束；exact bytes 先过只读 gate 再进入既有
        envelope store；candidate JSONL 仅存 source ref/hash，不复制 payload。
        """
        if isinstance(receipt, str):
            raw = receipt.encode("utf-8")
        elif isinstance(receipt, (bytes, bytearray)):
            raw = bytes(receipt)
        else:
            raise WriteLoopError("runtime receipt 必须为 str 或 bytes")
        _preflight_structured_material(
            raw, project_roots=self._known_project_roots(
                str(self.project_registry_root)))
        claim = claim.strip()
        if not claim:
            raise WriteLoopError("claim 必须为非空字符串")
        project, room = self._resolve_project_room(project_id, working_dir)
        result = RuntimeReceiptAdapter().read_source(
            raw, receipt_kind=receipt_kind, source_ref=source_ref,
            source_revision=source_revision,
            requested_room_id=room["room_id"],
            source_filename=source_filename,
            sensitivity_hint=sensitivity_hint,
            claim_domain_hint=claim_domain)
        envelope = result.to_envelope()
        envelope["source_revision"] = result.source_revision
        validate_envelope(envelope)
        normalize_params = build_normalize_params(
            candidate_type, claim, claim_domain, confidence=confidence,
            authority_level=authority_level,
            verification_status=verification_status)
        self._preflight_envelope(envelope, normalize_params)
        save_envelope(self.pipeline.root, envelope)
        intake_source = {
            "adapter_id": RuntimeReceiptAdapter.adapter_id,
            "adapter_version": RuntimeReceiptAdapter.adapter_version,
            "source_type": result.source_type,
            "source_store": "INGESTION_ENVELOPE_STORE",
            "fetch": {
                "ingestion_id": envelope["ingestion_id"],
                "receipt_kind": receipt_kind,
                "source_ref": result.source_ref,
                "source_filename": result.source_filename,
            },
            "source_ref": envelope["source_ref"],
            "source_revision": envelope.get("source_revision"),
            "source_content_hash": envelope["source_content_hash"],
            "sensitivity_hint": sensitivity_hint,
        }
        evidence = evidence_from_envelope(
            envelope, source_filename=result.source_filename)
        extra = dict(extra or {})
        extra.update({
            "intake_method": "runtime_receipt",
            "note": note,
            "project_resolution": {k: project[k]
                                    for k in ("project_id", "method")}})
        return self.store.create(
            candidate_type=candidate_type,
            project_id=project["project_id"], room_id=room["room_id"],
            claim=claim, claim_domain=claim_domain, evidence=evidence,
            normalize_params=normalize_params,
            sensitivity_hint=sensitivity_hint, intake_source=intake_source,
            extra=extra)

    def revise(self, candidate_id, *, claim=_UNSET, claim_domain=_UNSET,
               confidence=_UNSET, authority_level=_UNSET,
               verification_status=_UNSET, sensitivity_hint=_UNSET):
        """修改 Candidate 内容并机械失效旧 prepare/approval binding。"""
        current = self.store.get(candidate_id)
        if current is None:
            raise WriteLoopError("candidate 不存在: %s" % candidate_id)
        fields = {}
        params = dict(current.get("normalize_params") or {})
        params_changed = False
        if claim is not _UNSET:
            fields["claim"] = claim
        if claim_domain is not _UNSET:
            fields["claim_domain"] = claim_domain
        if confidence is not _UNSET:
            params["confidence"] = confidence
            params_changed = True
        if authority_level is not _UNSET:
            params["authority_level"] = authority_level
            params_changed = True
        if verification_status is not _UNSET:
            params["verification_status"] = verification_status
            params_changed = True
        if sensitivity_hint is not _UNSET:
            fields["sensitivity_hint"] = sensitivity_hint
        if params_changed:
            fields["normalize_params"] = params
        try:
            return self.store.revise(candidate_id, **fields)
        except (KeyError, ValueError) as exc:
            raise WriteLoopError(str(exc)) from exc

    def attach_evidence(self, candidate_id, report, *, agent_name, report_id,
                        source_revision=None, sensitivity_hint=None,
                        source_filename=None, attachment_type="SUPPORTING"):
        """给 Candidate 附加 bounded inline AgentReport evidence。

        附件原文与主 evidence 一样先过只读 gate，再进入既有 envelope store；
        attach 会提升 candidate revision、清空旧 Review Packet 并回到 DETECTED。
        """
        candidate = self.store.get(candidate_id)
        if candidate is None:
            raise WriteLoopError("candidate 不存在: %s" % candidate_id)
        if candidate["status"] in ("APPROVED", "REJECTED", "PREPARED"):
            raise WriteLoopError(
                "candidate %s 状态 %s 不允许 attach evidence"
                % (candidate_id, candidate["status"]))
        if isinstance(report, str):
            raw = report.encode("utf-8")
        elif isinstance(report, (bytes, bytearray)):
            raw = bytes(report)
        else:
            raise WriteLoopError("inline AgentReport 必须为 str 或 bytes")
        result = AgentReportAdapter().read_source(
            raw, agent_name=agent_name, report_id=report_id,
            source_revision=source_revision,
            requested_room_id=candidate["room_id"],
            source_filename=source_filename,
            sensitivity_hint=sensitivity_hint,
            claim_domain_hint=candidate["claim_domain"])
        envelope = result.to_envelope()
        envelope["source_revision"] = result.source_revision
        validate_envelope(envelope)
        params = dict(candidate.get("normalize_params") or {})
        params["claim_text"] = candidate["claim"]
        params["claim_domain"] = candidate["claim_domain"]
        self._preflight_envelope(envelope, params)
        save_envelope(self.pipeline.root, envelope)
        intake_source = {
            "adapter_id": AgentReportAdapter.adapter_id,
            "adapter_version": AgentReportAdapter.adapter_version,
            "source_type": SOURCE_TYPE_AGENT_REPORT,
            "source_store": "INGESTION_ENVELOPE_STORE",
            "fetch": {
                "ingestion_id": envelope["ingestion_id"],
                "agent_name": agent_name,
                "report_id": report_id,
                "source_filename": result.source_filename,
            },
            "source_ref": envelope["source_ref"],
            "source_revision": envelope.get("source_revision"),
            "source_content_hash": envelope["source_content_hash"],
            "sensitivity_hint": sensitivity_hint,
        }
        evidence = evidence_from_envelope(
            envelope, source_filename=result.source_filename)
        try:
            return self.store.attach_evidence(
                candidate_id, evidence=evidence, intake_source=intake_source,
                attachment_type=attachment_type)
        except (KeyError, ValueError) as exc:
            raise WriteLoopError(str(exc)) from exc

    def _intake(self, *, candidate_type, claim, claim_domain, project_id,
                working_dir, sensitivity_hint, confidence, authority_level,
                verification_status, intake_source, note):
        claim = claim.strip()
        if not claim:
            raise WriteLoopError("claim 必须为非空字符串")
        project, room = self._resolve_project_room(project_id, working_dir)
        # 读取 source 验证 fetch 参数有效（envelope 仅内存使用，不落盘）
        envelope = self._fetch_envelope(
            intake_source, room["room_id"], sensitivity_hint)
        evidence = evidence_from_envelope(
            envelope, source_filename=intake_source["fetch"].get("source_filename"))
        intake_source = dict(intake_source)
        intake_source["source_ref"] = envelope["source_ref"]
        intake_source["source_revision"] = envelope["source_revision"]
        intake_source["source_content_hash"] = envelope["source_content_hash"]
        normalize_params = build_normalize_params(
            candidate_type, claim, claim_domain, confidence=confidence,
            authority_level=authority_level,
            verification_status=verification_status)
        return self.store.create(
            candidate_type=candidate_type,
            project_id=project["project_id"],
            room_id=room["room_id"],
            claim=claim,
            claim_domain=claim_domain,
            evidence=evidence,
            normalize_params=normalize_params,
            sensitivity_hint=sensitivity_hint,
            intake_source=intake_source,
            extra={"intake_method": "api", "note": note,
                   "project_resolution": {k: project[k]
                                          for k in ("project_id", "method")}})

    def _resolve_project_room(self, project_id, working_dir,
                              resolved_binding=None):
        with CanonicalSession(self.data_dir) as canon:
            project = resolve_project(
                project_id, working_dir, canonical=canon,
                run_dir_path=str(self.project_registry_root))
            if not project["verified"]:
                raise WriteLoopError(
                    "%s: canonical 中无 ACTIVE PROJECT Room（%s）"
                    % (PROJECT_CONTEXT_REQUIRED, project["project_id"]))
            if resolved_binding is None:
                room = canon.active_project_room(project["project_id"])
                if room is None:
                    raise WriteLoopError(
                        "%s: project 无 ACTIVE Room 可接收候选（%s）"
                        % (PROJECT_CONTEXT_REQUIRED, project["project_id"]))
            else:
                if not isinstance(resolved_binding, ResolvedRoomBinding):
                    raise WriteLoopError("CONTROLLED_ROOM_BINDING_REQUIRED")
                room = canon.global_room()
                if (resolved_binding.project_id != project["project_id"]
                        or resolved_binding.authority_scope != "GLOBAL"
                        or resolved_binding.resolution_method
                        != GLOBAL_GOVERNANCE_RESOLUTION_METHOD
                        or room is None
                        or resolved_binding.room_id != room.get("room_id")
                        or room.get("room_type") != "GLOBAL"
                        or room.get("status") != "ALWAYS"
                        or room.get("project_id") is not None
                        or room.get("authority_scope") != "GLOBAL"):
                    raise WriteLoopError("CONTROLLED_ROOM_BINDING_INVALID")
        return project, room

    @staticmethod
    def _reuse_request_context(project_id, resolved_binding, context):
        """Reuse one request's already verified Canonical routing snapshot.

        This is an in-memory, request-local capability supplied only by the
        Receipt Gateway.  Prepare and approve still perform their normal fresh
        Canonical validation before any authoritative append.
        """
        if not isinstance(context, dict) or set(context) != {
                "project", "room", "canonical_state", "canonical_revision",
                "canonical_state_digest", "identity_anchor"}:
            raise WriteLoopError("VERIFIED_REQUEST_CONTEXT_INVALID")
        project = context["project"]
        room = context["room"]
        revision = context["canonical_revision"]
        state = context["canonical_state"]
        state_digest = context["canonical_state_digest"]
        identity_anchor = context["identity_anchor"]
        if (not isinstance(project, dict) or not isinstance(room, dict)
                or not isinstance(revision, str)
                or not revision.startswith("journal:")
                or state is None
                or not isinstance(state_digest, str)
                or state.aggregate_digest() != state_digest
                or not isinstance(identity_anchor, str)
                or project.get("project_id") != project_id):
            raise WriteLoopError("VERIFIED_REQUEST_CONTEXT_INVALID")
        expected_anchor = hashlib.sha256(canonical_json({
            "project_id": project_id,
            "room_id": room.get("room_id"),
            "canonical_revision": revision,
            "canonical_state_digest": state_digest,
        }).encode("utf-8")).hexdigest()
        if identity_anchor != expected_anchor:
            raise WriteLoopError("VERIFIED_REQUEST_CONTEXT_IDENTITY_MISMATCH")
        if resolved_binding is None:
            valid_room = (
                room.get("project_id") == project_id
                and room.get("room_type") == "PROJECT"
                and room.get("status") == "ACTIVE"
                and room.get("default_detail_search") is True)
        else:
            valid_room = (
                isinstance(resolved_binding, ResolvedRoomBinding)
                and resolved_binding.project_id == project_id
                and resolved_binding.room_id == room.get("room_id")
                and resolved_binding.authority_scope == "GLOBAL"
                and resolved_binding.resolution_method ==
                GLOBAL_GOVERNANCE_RESOLUTION_METHOD
                and room.get("room_type") == "GLOBAL"
                and room.get("status") == "ALWAYS"
                and room.get("project_id") is None
                and room.get("authority_scope") == "GLOBAL")
        if not valid_room:
            raise WriteLoopError("VERIFIED_REQUEST_CONTEXT_INVALID")
        if resolved_binding is not None:
            state = _ControlledGlobalAdmissionState(state, resolved_binding)
        return dict(project), dict(room), state

    # ======================================================================
    # Prepare（dry_run 全链校验 -> Review Packet；zero canonical append）
    # ======================================================================
    def prepare(self, candidate_id, *, _replay_counters=None):
        """全链校验（admission + sensitivity + normalize）+ Review Packet。

        通过 -> READY_FOR_REVIEW（envelope + review_packet + digests 存档）；
        SECRET_BLOCKED / admission denied / 其他失败 -> FAILED（zero append）。
        """
        candidate = self.store.get(candidate_id)
        if candidate is None:
            raise WriteLoopError("candidate 不存在: %s" % candidate_id)
        if candidate["status"] not in _PREPARE_ALLOWED_FROM:
            raise WriteLoopError(
                "candidate %s 状态 %s 不允许 prepare（允许: %s）"
                % (candidate_id, candidate["status"],
                   "/".join(_PREPARE_ALLOWED_FROM)))
        intake_source = candidate.get("intake_source")
        if not intake_source or "fetch" not in intake_source:
            return self._prepare_failed(
                candidate_id, errors=["intake_source 缺失，无法重建 evidence envelope"],
                expected_candidate_digest=candidate["candidate_digest"])
        try:
            envelope = self._fetch_envelope(
                intake_source, candidate["room_id"],
                candidate.get("sensitivity_hint"))
        except Exception as exc:
            return self._prepare_failed(
                candidate_id, errors=["source 重建失败: %r" % (exc,)],
                expected_candidate_digest=candidate["candidate_digest"])
        np = dict(candidate.get("normalize_params") or {})
        np["claim_text"] = candidate["claim"]
        np["claim_domain"] = candidate["claim_domain"]
        pipeline = self._pipeline_for_candidate(candidate)
        attachment_envelopes = []
        try:
            for attachment in candidate.get("evidence_attachments") or []:
                attached_source = attachment.get("intake_source") or {}
                attached_envelope = self._fetch_envelope(
                    attached_source, candidate["room_id"],
                    attached_source.get(
                        "sensitivity_hint", candidate.get("sensitivity_hint")))
                expected_hash = (attachment.get("evidence") or {}).get(
                    "content_hash")
                if expected_hash != attached_envelope["source_content_hash"]:
                    raise WriteLoopError(
                        "attached evidence content_hash 不匹配")
                self._preflight_envelope(
                    attached_envelope, np, pipeline=pipeline)
                attachment_envelopes.append(attached_envelope)
        except Exception as exc:
            return self._prepare_failed(
                candidate_id,
                errors=["attached evidence 校验失败: %r" % (exc,)],
                expected_candidate_digest=candidate["candidate_digest"])
        report = pipeline.dry_run(
            envelope,
            claim_text=np["claim_text"],
            memory_type=np.get("memory_type") or "FACT",
            confidence=np.get("confidence") or "MEDIUM",
            authority_level=np.get("authority_level"),
            claim_domain=np.get("claim_domain"),
            verification_status=np.get("verification_status"),
            sensitivity_class=np.get("sensitivity_class"),
            additional_envelopes=attachment_envelopes,
            _replay_counters=_replay_counters)
        status = report["status"]
        if status != "NOT_COMMITTED":
            errors = list(report.get("errors") or [])
            if not errors:
                errors = ["dry_run 未通过: %s" % status]
            return self._prepare_failed(
                candidate_id, report=report, errors=errors,
                expected_candidate_digest=candidate["candidate_digest"])
        try:
            prepared_candidate = self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="READY_FOR_REVIEW",
                envelope=envelope,
                normalize_params=np,
                review_packet=report["review_packet"],
                review_packet_digest=report["review_packet_digest"],
                sensitivity=report["sensitivity"],
                admission=report["admission"],
                authority_proposal=report["authority_decided"],
                prepare_report=_compact_persisted_report(report),
                prepared_at=now_iso())
        except CandidateConflictError as exc:
            raise WriteLoopError(str(exc)) from exc
        return {"candidate_id": candidate_id, "status": "READY_FOR_REVIEW",
                "prepare_report": report, "candidate": prepared_candidate}

    def _prepare_failed(self, candidate_id, report=None, errors=None,
                        expected_candidate_digest=None):
        try:
            self.store.update(
                candidate_id,
                expected_candidate_digest=expected_candidate_digest,
                status="FAILED",
                prepare_report=report,
                errors=list(errors or []),
                prepared_at=now_iso())
        except CandidateConflictError as exc:
            raise WriteLoopError(str(exc)) from exc
        return {"candidate_id": candidate_id, "status": "FAILED",
                "errors": list(errors or [])}

    # ======================================================================
    # Approve（§14 Approval Binding；zero auto-approve）
    # ======================================================================
    def approve(self, candidate_id, *, candidate_digest_confirm,
                review_packet_digest_confirm, approved_by, approval_note=None,
                _replay_counters=None):
        """显式人工批准（三重 binding：candidate_id + candidate_digest +
        review_packet_digest）-> 冻结 IngestionPipeline 完整 COMMIT 链。"""
        candidate = self.store.get(candidate_id)
        if candidate is None:
            raise WriteLoopError("candidate 不存在: %s" % candidate_id)
        if candidate["status"] != "READY_FOR_REVIEW":
            raise WriteLoopError(
                "candidate %s 状态 %s 不允许 approve（必须 READY_FOR_REVIEW）"
                % (candidate_id, candidate["status"]))
        stale = self._binding_check(
            candidate_id, candidate, candidate_digest_confirm,
            review_packet_digest_confirm)
        if stale is not None:
            try:
                self.store.update(
                    candidate_id,
                    expected_candidate_digest=candidate["candidate_digest"],
                    status="STALE", stale_report=stale,
                    errors=["approval binding 失效（内容变更后复用旧批准）"],
                    updated_at=now_iso())
            except CandidateConflictError as exc:
                raise WriteLoopError(str(exc)) from exc
            raise ApprovalBindingError(
                "APPROVAL_STALE: candidate %s 内容已变化，请重新查看 Review "
                "Packet 后再批准" % candidate_id, stale_report=stale)
        envelope = candidate.get("envelope")
        if envelope is None:
            raise WriteLoopError("candidate %s 无 envelope（请先 prepare）"
                                 % candidate_id)
        # A delayed local approval cannot promote a correction whose exact
        # closeout target has ceased to be the effective one.
        from .goal_projection import (CorrectionTargetError,
                                     canonical_sequences, correction_token,
                                     validate_correction_target)
        from .goal_ledger import GoalLedgerStore
        ledger = GoalLedgerStore(
            self.run_dir, canonical_root_dir=self.data_dir,
            candidates_path=self.store._path)
        bound_receipt = ledger._resolve_receipt(candidate)
        if bound_receipt is not None and correction_token(bound_receipt):
            if approved_by == "EMH_MACHINE_CONTRACT":
                raise WriteLoopError("CORRECTION_REQUIRES_HIGH_APPROVAL")
            if (candidate.get("normalize_params") or {}).get(
                    "authority_level") != "AUTHORITATIVE_RULING":
                raise WriteLoopError("CORRECTION_REQUIRES_HIGH_APPROVAL")
            try:
                validate_correction_target(
                    bound_receipt,
                    [(item["receipt"], item["candidate"])
                     for item in ledger.receipt_inputs(candidate["project_id"])],
                    canonical_sequences(self.data_dir))
            except CorrectionTargetError as exc:
                raise WriteLoopError(exc.code) from exc
        np = candidate.get("normalize_params") or {}
        pipeline = self._pipeline_for_candidate(candidate)
        attachment_envelopes = []
        try:
            for attachment in candidate.get("evidence_attachments") or []:
                attached_source = attachment.get("intake_source") or {}
                attached_envelope = self._fetch_envelope(
                    attached_source, candidate["room_id"],
                    attached_source.get(
                        "sensitivity_hint", candidate.get("sensitivity_hint")))
                expected_hash = (attachment.get("evidence") or {}).get(
                    "content_hash")
                if expected_hash != attached_envelope["source_content_hash"]:
                    raise WriteLoopError(
                        "attached evidence content_hash 不匹配")
                attachment_envelopes.append(attached_envelope)
        except Exception as exc:
            self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="FAILED",
                errors=["attached evidence 重建失败: %r" % (exc,)],
                updated_at=now_iso())
            raise
        # 原子占位阻止并发 revise/attach/第二次 approve 在 canonical commit
        # 期间改变同一 candidate；PREPARED 仅作为短暂 in-flight 状态。
        try:
            self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="PREPARED", updated_at=now_iso())
        except CandidateConflictError as exc:
            raise WriteLoopError(str(exc)) from exc
        try:
            report = pipeline.approve(
                envelope,
                claim_text=np.get("claim_text") or candidate["claim"],
                memory_type=np.get("memory_type") or "FACT",
                confidence=np.get("confidence") or "MEDIUM",
                authority_level=np.get("authority_level"),
                claim_domain=np.get("claim_domain"),
                verification_status=np.get("verification_status"),
                sensitivity_class=np.get("sensitivity_class"),
                approved_by=approved_by,
                approval_digest=candidate["review_packet_digest"],
                approval_note=approval_note,
                additional_envelopes=attachment_envelopes,
                _replay_counters=_replay_counters)
        except BaseException as exc:
            self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="FAILED", errors=["approve pipeline 异常: %r" % (exc,)],
                updated_at=now_iso())
            raise
        status = report["status"]
        if status == "COMMITTED_CHECKPOINTED":
            refs = self._canonical_refs(report)
            finalize_started = time.perf_counter()
            approved_candidate = self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="APPROVED", commit_report=_compact_persisted_report(report),
                canonical_refs=refs, approved_at=now_iso())
            if report.get("telemetry") is not None:
                report["telemetry"].setdefault("timing_ms", {})[
                    "candidate_finalize_ms"] = int(round(
                        (time.perf_counter() - finalize_started) * 1000.0))
            return {"candidate_id": candidate_id, "status": "APPROVED",
                    "commit_report": report, "canonical_refs": refs,
                    "candidate": approved_candidate}
        if status == "APPROVAL_STALE":
            stale_candidate = self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="STALE",
                stale_report=report.get("stale_approval"),
                errors=list(report.get("errors") or []),
                updated_at=now_iso())
            return {"candidate_id": candidate_id, "status": "STALE",
                    "stale_report": report.get("stale_approval"),
                    "candidate": stale_candidate}
        # PARTIALLY_COMMITTED / COMMITTED_UNCHECKPOINTED /
        # DOWNSTREAM_PROJECTION_FAILED / 其他：如实记录（不伪装成功）
        failed_candidate = self.store.update(
            candidate_id,
            expected_candidate_digest=candidate["candidate_digest"],
            status="FAILED", commit_report=report,
            errors=list(report.get("errors") or ["commit 未完成: %s" % status]),
            updated_at=now_iso())
        return {"candidate_id": candidate_id, "status": "FAILED",
                "commit_report": report,
                "errors": list(report.get("errors") or []),
                "candidate": failed_candidate}

    def _binding_check(self, candidate_id, candidate, candidate_digest_confirm,
                       review_packet_digest_confirm):
        """§14 三重 binding 校验；返回 stale report 或 None。"""
        actual_candidate_digest = candidate_digest(candidate)
        expected_digest = candidate["candidate_digest"]
        mismatches = []
        if candidate_digest_confirm != expected_digest:
            mismatches.append("candidate_digest")
        if actual_candidate_digest != expected_digest:
            mismatches.append("candidate_digest_integrity")
        if review_packet_digest_confirm != candidate.get("review_packet_digest"):
            mismatches.append("review_packet_digest")
        if not mismatches:
            return None
        return {
            "status": "APPROVAL_STALE",
            "reason": "binding mismatch: %s（candidate 内容或 review packet "
                      "已变化，禁止批准旧页面内容）" % ", ".join(mismatches),
            "candidate_id": candidate_id,
            "expected_candidate_digest": expected_digest,
            "actual_candidate_digest": actual_candidate_digest,
            "expected_review_packet_digest": candidate.get("review_packet_digest"),
            "given_review_packet_digest": review_packet_digest_confirm,
        }

    def _canonical_refs(self, report):
        refs = {"ingestion_id": report["ingestion_id"]}
        if report.get("checkpoint"):
            refs["checkpoint_id"] = report["checkpoint"]["checkpoint_id"]
            refs["canonical_revision"] = report["checkpoint"]["canonical_revision"]
        refs["events_appended"] = report.get("journal_effects", {}).get(
            "events_appended", 0)
        provenance_ids = []
        for cand in report.get("candidates") or []:
            if cand["entity_type"] == "MEMORY":
                refs["memory_id"] = cand["entity_id"]
            elif cand["entity_type"] == "PROVENANCE":
                provenance_ids.append(cand["entity_id"])
        if provenance_ids:
            # 单证据兼容字段保留；多证据调用方使用完整有序列表。
            refs["provenance_id"] = provenance_ids[0]
            refs["provenance_ids"] = provenance_ids
        return refs

    # ======================================================================
    # Reject
    # ======================================================================
    def reject(self, candidate_id, reason):
        """用户显式拒绝（terminal；零 canonical 写入）。"""
        candidate = self.store.get(candidate_id)
        if candidate is None:
            raise WriteLoopError("candidate 不存在: %s" % candidate_id)
        if candidate["status"] in ("APPROVED", "REJECTED", "PREPARED"):
            raise WriteLoopError(
                "candidate %s 状态 %s 不允许 reject" % (candidate_id, candidate["status"]))
        if not (isinstance(reason, str) and reason.strip()):
            raise WriteLoopError("reject reason 必须为非空字符串")
        try:
            self.store.update(
                candidate_id,
                expected_candidate_digest=candidate["candidate_digest"],
                status="REJECTED", reject_reason=reason.strip(),
                rejected_at=now_iso())
        except CandidateConflictError as exc:
            raise WriteLoopError(str(exc)) from exc
        return self.store.get(candidate_id)

    # ======================================================================
    # 队列查询 / 摘要
    # ======================================================================
    def needs_review(self):
        return self.store.needs_review()

    def summary(self):
        counts = {}
        for c in self.store.all():
            counts[c["status"]] = counts.get(c["status"], 0) + 1
        return {
            "total": sum(counts.values()),
            "by_status": counts,
            "needs_review": counts.get("READY_FOR_REVIEW", 0),
            "pending": self.store.pending_count(),
        }

    # ======================================================================
    # 内部：envelope 重建 / pipeline
    # ======================================================================
    def _fetch_envelope(self, intake_source, requested_room_id, sensitivity_hint):
        """按 intake_source 实时重建 envelope（唯一 source 是 adapter）。"""
        if not isinstance(intake_source, dict) or "fetch" not in intake_source:
            raise WriteLoopError("intake_source.fetch 缺失")
        fetch = intake_source["fetch"]
        if intake_source.get("source_store") == "INGESTION_ENVELOPE_STORE":
            ingestion_id = fetch.get("ingestion_id")
            if not ingestion_id:
                raise WriteLoopError("stored material 缺 ingestion_id")
            envelope = load_envelope(self.pipeline.root, ingestion_id)
            if envelope is None:
                raise WriteLoopError(
                    "stored material 不存在: %s" % ingestion_id)
            validate_envelope(envelope)
            expected_hash = intake_source.get("source_content_hash")
            if (expected_hash
                    and envelope["source_content_hash"] != expected_hash):
                raise WriteLoopError(
                    "stored material content_hash 不匹配: %s" % ingestion_id)
            if envelope["requested_room_id"] != requested_room_id:
                raise WriteLoopError(
                    "stored material requested_room_id 不匹配: %s"
                    % ingestion_id)
            if (envelope["adapter_id"] != intake_source.get("adapter_id")
                    or envelope["source_type"]
                    != intake_source.get("source_type")):
                raise WriteLoopError(
                    "stored material adapter/type 不匹配: %s" % ingestion_id)
            return envelope
        if intake_source["adapter_id"] == GitFileAdapter.adapter_id:
            result = GitFileAdapter().read_source(
                fetch["repo_root"], fetch["commit_revision"],
                fetch["relative_path"],
                source_type=intake_source.get("source_type"),
                requested_room_id=requested_room_id,
                sensitivity_hint=sensitivity_hint,
                source_filename=fetch.get("source_filename"))
            return result.to_envelope()
        if intake_source["adapter_id"] == LocalFileAdapter.adapter_id:
            return LocalFileAdapter().ingest(
                fetch["path"], requested_room_id,
                intake_source.get("source_type") or "LOCAL_FILE",
                sensitivity_hint=sensitivity_hint,
                source_filename=fetch.get("source_filename"))
        if intake_source["adapter_id"] == AgentReportAdapter.adapter_id:
            ingestion_id = fetch.get("ingestion_id")
            if not ingestion_id:
                raise WriteLoopError("AgentReport intake_source 缺 ingestion_id")
            envelope = load_envelope(self.pipeline.root, ingestion_id)
            if envelope is None:
                raise WriteLoopError(
                    "AgentReport 受控 source 不存在: %s" % ingestion_id)
            validate_envelope(envelope)
            expected = intake_source.get("source_content_hash")
            if expected and envelope["source_content_hash"] != expected:
                raise WriteLoopError(
                    "AgentReport 受控 source hash 不匹配: %s" % ingestion_id)
            if envelope["requested_room_id"] != requested_room_id:
                raise WriteLoopError(
                    "AgentReport requested_room_id 不匹配: %s" % ingestion_id)
            if (envelope["adapter_id"] != AgentReportAdapter.adapter_id
                    or envelope["source_type"] != SOURCE_TYPE_AGENT_REPORT):
                raise WriteLoopError(
                    "AgentReport 受控 source adapter/type 不匹配: %s"
                    % ingestion_id)
            return envelope
        if intake_source["adapter_id"] == RuntimeReceiptAdapter.adapter_id:
            ingestion_id = fetch.get("ingestion_id")
            if not ingestion_id:
                raise WriteLoopError("RuntimeReceipt intake_source 缺 ingestion_id")
            envelope = load_envelope(self.pipeline.root, ingestion_id)
            if envelope is None:
                raise WriteLoopError(
                    "RuntimeReceipt 受控 source 不存在: %s" % ingestion_id)
            validate_envelope(envelope)
            expected = intake_source.get("source_content_hash")
            if expected and envelope["source_content_hash"] != expected:
                raise WriteLoopError(
                    "RuntimeReceipt 受控 source hash 不匹配: %s" % ingestion_id)
            if envelope["requested_room_id"] != requested_room_id:
                raise WriteLoopError(
                    "RuntimeReceipt requested_room_id 不匹配: %s" % ingestion_id)
            if envelope["adapter_id"] != RuntimeReceiptAdapter.adapter_id:
                raise WriteLoopError(
                    "RuntimeReceipt 受控 source adapter 不匹配: %s"
                    % ingestion_id)
            return envelope
        raise WriteLoopError("未知 adapter: %r"
                             % intake_source.get("adapter_id"))

    def _preflight_envelope(self, envelope, normalize_params, pipeline=None,
                            verified_canonical_state=None,
                            replay_counters=None):
        """零 durable write 的完整 gate；供 inline 原文落 source store 前调用。"""
        np = dict(normalize_params or {})
        active_pipeline = pipeline or self.pipeline
        prep = active_pipeline._prepare(
            envelope,
            claim_text=np.get("claim_text") or "AgentReport evidence",
            memory_type=np.get("memory_type") or "FACT",
            confidence=np.get("confidence") or "MEDIUM",
            authority_level=np.get("authority_level"),
            claim_domain=np.get("claim_domain"),
            verification_status=np.get("verification_status"),
            sensitivity_class=np.get("sensitivity_class"),
            dedup=False,
            verified_canonical_state=verified_canonical_state,
            replay_counters=replay_counters)
        if prep.get("encoding_error"):
            raise WriteLoopError(prep["encoding_error"]["code"])
        admission = prep.get("admission") or {}
        if admission.get("decision") != "ADMITTED":
            raise WriteLoopError(
                "ROOM_ADMISSION_DENIED: %s" % admission.get("reason"))
        sensitivity = prep.get("sensitivity") or {}
        if sensitivity.get("class") == SECRET_BLOCKED:
            raise WriteLoopError(
                "SECRET_BLOCKED: inline source 原文未持久化")
        if not sensitivity.get("class"):
            raise WriteLoopError("SENSITIVITY_NOT_EVALUATED")
        return {"admission": admission, "sensitivity": sensitivity}

    def _pipeline_for_candidate(self, candidate):
        raw = (candidate.get("intake_source") or {}).get(
            "controlled_room_binding")
        if raw is None:
            observed_at = (candidate.get("normalize_params") or {}).get(
                "observed_at")
            return self._pipeline_for_binding(
                None, observed_at=observed_at)
        expected = {
            "project_id", "room_id", "authority_scope", "resolution_method"}
        if not isinstance(raw, dict) or set(raw) != expected:
            raise WriteLoopError("CONTROLLED_ROOM_BINDING_INVALID")
        binding = ResolvedRoomBinding(**raw)
        self._resolve_project_room(
            candidate.get("project_id"), None, resolved_binding=binding)
        if candidate.get("room_id") != binding.room_id:
            raise WriteLoopError("CONTROLLED_ROOM_BINDING_INVALID")
        observed_at = (candidate.get("normalize_params") or {}).get(
            "observed_at")
        return self._pipeline_for_binding(binding, observed_at=observed_at)

    def _pipeline_for_binding(self, binding, observed_at=None):
        if binding is None:
            if observed_at is None:
                return self.pipeline
            return _ObservationBoundIngestionPipeline(
                data_dir=self.data_dir,
                root=os.path.join(self.data_dir, "ingestion"),
                readmodel_dir=self.readmodel_dir,
                project_roots=self._known_project_roots(
                    str(self.project_registry_root)),
                observed_at=observed_at)
        if not isinstance(binding, ResolvedRoomBinding):
            raise WriteLoopError("CONTROLLED_ROOM_BINDING_REQUIRED")
        return _ControlledGlobalIngestionPipeline(
            data_dir=self.data_dir,
            root=os.path.join(self.data_dir, "ingestion"),
            readmodel_dir=self.readmodel_dir,
            project_roots=self._known_project_roots(
                str(self.project_registry_root)),
            resolved_binding=binding,
            observed_at=observed_at)

    @property
    def pipeline(self):
        if self._pipeline is None:
            self._pipeline = _ObservationBoundIngestionPipeline(
                data_dir=self.data_dir,
                root=os.path.join(self.data_dir, "ingestion"),
                readmodel_dir=self.readmodel_dir,
                project_roots=self._known_project_roots(
                    str(self.project_registry_root)))
        return self._pipeline

    @staticmethod
    def _known_project_roots(run_dir_path=None):
        """已知项目根路径（PROJECT_DIR_MAP + registry），供 sensitivity 掩蔽。"""
        from .projects import PROJECT_DIR_MAP, load_registry
        roots = set(PROJECT_DIR_MAP)
        for entry in load_registry(run_dir_path).values():
            roots.update(entry.get("directories") or [])
        return sorted(r for r in roots if r)
