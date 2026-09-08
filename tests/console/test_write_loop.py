"""Write Loop 测试（任务卡 C1-C5 / C1 passive candidate appears 等）。

覆盖：
- C1 passive candidate appears（intake -> DETECTED 进 Inbox）
- C2 candidate != canonical（intake/prepare 前后 journal bytes/sequence/state 不变）
- C3 sensitivity（prepare 通过 sensitivity gate；HIGH_RISK 路径在
  pipeline 冻结逻辑，此处验证 gate 结果进入 review packet）
- C4 approval required（无 approve 绝不写 canonical；binding 错误拒绝）
- C5 canonical full chain（approve -> journal+checkpoint+sqlite+fts+readmodel）
- C1 系列：状态机 / stale binding / reject
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.contracts import CANDIDATE_TYPES, CANDIDATE_STATUSES  # noqa: E402
from console_runtime.canonical import CanonicalSession  # noqa: E402
from console_runtime.projects import (  # noqa: E402
    GLOBAL_GOVERNANCE_RESOLUTION_METHOD, ResolvedRoomBinding,
    resolve_global_governance_binding)
from console_runtime.write_loop import (  # noqa: E402
    ApprovalBindingError, WriteLoopError, _ControlledGlobalAdmissionState)

from conftest import journal_snapshot  # noqa: E402

pytestmark = pytest.mark.usefixtures("world")


def _concurrent_candidate_create(path, index):
    """spawn worker：每个进程使用独立 CandidateStore 实例写同一 JSONL。"""
    from console_runtime.candidate_store import CandidateStore
    store = CandidateStore(path)
    candidate = store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id="project:sandbox-alpha", room_id="room:sandbox-alpha",
        claim="concurrent candidate %d" % index,
        claim_domain="INTERPRETATION",
        evidence={
            "source_type": "TEST_RESULT",
            "source_ref": "test://concurrent/%d" % index,
            "source_revision": str(index),
            "content_hash": ("%064x" % index),
            "observation_time": "2026-08-11T00:00:00.000Z",
        })
    return candidate["candidate_id"]


# ---------------------------------------------------------------------------
# C1 / C2：passive candidate & candidate != canonical
# ---------------------------------------------------------------------------
def test_C1_passive_candidate_appears(loop, world):
    before = journal_snapshot(world["data_dir"])
    cand = loop.intake_file(
        world["sources"][0], candidate_type="RUNTIME_OBSERVATION",
        claim="被动投递测试：candidate 应进入 Inbox",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha",
        sensitivity_hint="NONE")
    assert cand["status"] == "DETECTED"
    assert cand["candidate_id"].startswith("CAND-")
    assert cand["project_id"] == "project:sandbox-alpha"
    # prepare 仍然零 canonical 写入
    loop.prepare(cand["candidate_id"])
    after = journal_snapshot(world["data_dir"])
    assert before == after, "passive intake + prepare 不得改变 journal/checkpoint"
    c = loop.store.get(cand["candidate_id"])
    assert c["status"] == "READY_FOR_REVIEW"
    assert c["review_packet_digest"]


def test_C2_candidate_contract_fields(loop, world):
    cand = loop.intake_file(
        world["sources"][1], candidate_type="DECISION",
        claim="Candidate 契约字段完整性测试",
        claim_domain="POLICY", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    assert cand["candidate_contract_version"] == "EMH_MEMORY_CANDIDATE_V1"
    for f in ("candidate_id", "candidate_type", "project_id", "room_id",
              "claim", "claim_domain", "evidence", "created_at",
              "candidate_digest", "status"):
        assert f in cand, "缺少契约字段: %s" % f
    for f in ("source_type", "source_ref", "source_revision",
              "content_hash", "observation_time"):
        assert f in cand["evidence"], "evidence 缺字段: %s" % f
    assert len(cand["candidate_digest"]) == 64


def test_C2_detected_stage_no_payload_persisted(loop, world):
    """DETECTED 阶段 envelope 不落盘（未过 sensitivity gate，零 secret bytes）。"""
    cand = loop.intake_file(
        world["sources"][2], candidate_type="RUNTIME_OBSERVATION",
        claim="DETECTED 阶段不得持久化 envelope",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    assert cand.get("envelope") is None, "DETECTED 阶段不允许保存 envelope"
    c = loop.store.get(cand["candidate_id"])
    assert c.get("envelope") is None


def test_C2_candidate_store_process_safe_atomic_jsonl(tmp_path):
    """并发进程 read-modify-write 不丢 candidate，最终 JSONL 每行均完整。"""
    import json
    import multiprocessing

    path = tmp_path / "concurrent-candidates.jsonl"
    ctx = multiprocessing.get_context("spawn")
    with ctx.Pool(processes=6) as pool:
        candidate_ids = pool.starmap(
            _concurrent_candidate_create,
            [(str(path), index) for index in range(1, 13)])
    assert len(set(candidate_ids)) == 12
    lines = path.read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert len(records) == 12
    assert {record["candidate_id"] for record in records} == set(candidate_ids)


def test_C2_inline_agent_report_is_bounded_and_gate_first(loop):
    """1 MiB/secret 拒绝发生在 envelope/candidate payload 持久化之前。"""
    from ingestion.adapters.contract import AdapterError, ERR_OVERSIZE_SOURCE

    envelope_dir = Path(loop.pipeline.root) / "ingestion" / "envelopes"
    before_files = ({p.name for p in envelope_dir.glob("*.json")}
                    if envelope_dir.exists() else set())
    candidate_path = Path(loop.store._path)
    candidate_path.touch(exist_ok=True)
    candidate_before = candidate_path.read_bytes()
    with pytest.raises(AdapterError) as oversize:
        loop.intake_agent_report(
            b"x" * (1024 * 1024 + 1), agent_name="Codex",
            report_id="oversize-report", candidate_type="RUNTIME_OBSERVATION",
            claim="oversize AgentReport 必须被拒绝",
            claim_domain="INTERPRETATION",
            project_id="project:sandbox-alpha")
    assert oversize.value.code == ERR_OVERSIZE_SOURCE

    secret_text = "api_key=" + ("A" * 24)
    with pytest.raises(WriteLoopError, match="SECRET_BLOCKED"):
        loop.intake_agent_report(
            secret_text, agent_name="Codex", report_id="secret-report",
            candidate_type="RUNTIME_OBSERVATION",
            claim="secret AgentReport 必须零 payload",
            claim_domain="INTERPRETATION",
            project_id="project:sandbox-alpha")
    after_files = ({p.name for p in envelope_dir.glob("*.json")}
                   if envelope_dir.exists() else set())
    assert after_files == before_files
    assert candidate_path.read_bytes() == candidate_before
    assert secret_text.encode("utf-8") not in candidate_before


def test_C2_inline_agent_report_reuses_controlled_envelope_store(loop):
    report_text = "AgentReport inline intake: bounded, non-sensitive evidence."
    cand = loop.intake_agent_report(
        report_text, agent_name="Codex", report_id="inline-success",
        source_revision="rev-1", candidate_type="RUNTIME_OBSERVATION",
        claim="inline AgentReport 进入 Candidate",
        claim_domain="INTERPRETATION",
        project_id="project:sandbox-alpha", sensitivity_hint="INTERNAL")
    assert cand["status"] == "DETECTED"
    assert cand["normalize_params"]["memory_type"] == "FACT"
    assert cand["evidence"]["source_revision"] == "rev-1"
    assert report_text not in Path(loop.store._path).read_text(encoding="utf-8")
    from ingestion.receipt import load_envelope
    envelope = load_envelope(
        loop.pipeline.root, cand["intake_source"]["fetch"]["ingestion_id"])
    assert envelope is not None
    assert envelope["source_content_hash"] == cand["evidence"]["content_hash"]
    assert loop.prepare(cand["candidate_id"])["status"] == "READY_FOR_REVIEW"


def test_C2_system_resolved_global_binding_prepares_without_canonical_write(
        loop, world):
    before = journal_snapshot(world["data_dir"])
    with CanonicalSession(world["data_dir"]) as canonical:
        _project, global_room, binding = resolve_global_governance_binding(
            "project:sandbox-alpha", canonical=canonical,
            run_dir_path=loop.run_dir)

    candidate = loop.intake_agent_report(
        "Controlled GLOBAL governance evidence.",
        agent_name="Codex", report_id="global-binding-success",
        candidate_type="DECISION", claim="GLOBAL governance candidate",
        claim_domain="POLICY", project_id="project:sandbox-alpha",
        sensitivity_hint="INTERNAL", _resolved_room_binding=binding)
    assert candidate["room_id"] == global_room["room_id"]
    assert candidate["status"] == "DETECTED"
    prepared = loop.prepare(candidate["candidate_id"])
    assert prepared["status"] == "READY_FOR_REVIEW", prepared
    assert journal_snapshot(world["data_dir"]) == before


def test_C2_global_admission_view_is_copy_on_read():
    room = {
        "room_id": "ROOM-GLOBAL",
        "room_type": "GLOBAL",
        "status": "ALWAYS",
        "project_id": None,
        "authority_scope": "GLOBAL",
    }

    class SharedState:
        def get(self, _entity_id):
            return "ROOM", room

    binding = ResolvedRoomBinding(
        project_id="project:sandbox-alpha", room_id="ROOM-GLOBAL",
        authority_scope="GLOBAL",
        resolution_method=GLOBAL_GOVERNANCE_RESOLUTION_METHOD)
    view = _ControlledGlobalAdmissionState(SharedState(), binding)

    first = view.get("ROOM-GLOBAL")
    second = view.get("ROOM-GLOBAL")

    assert room == {
        "room_id": "ROOM-GLOBAL",
        "room_type": "GLOBAL",
        "status": "ALWAYS",
        "project_id": None,
        "authority_scope": "GLOBAL",
    }
    assert first == second
    assert first[1]["room_type"] == "PROJECT"
    assert first[1]["status"] == "ACTIVE"
    assert first[1]["project_id"] == "project:sandbox-alpha"
    assert first[1]["authority_scope"] == "GLOBAL"


def test_C2_global_binding_rejects_forged_non_global_room(loop, world):
    forged = ResolvedRoomBinding(
        project_id="project:sandbox-alpha",
        room_id=world["ids"]["active_room"],
        authority_scope="GLOBAL",
        resolution_method=GLOBAL_GOVERNANCE_RESOLUTION_METHOD)
    with pytest.raises(WriteLoopError, match="CONTROLLED_ROOM_BINDING_INVALID"):
        loop.intake_agent_report(
            "Forged Room binding must fail closed.",
            agent_name="Codex", report_id="global-binding-forged",
            candidate_type="DECISION", claim="Forged binding",
            claim_domain="POLICY", project_id="project:sandbox-alpha",
            sensitivity_hint="INTERNAL", _resolved_room_binding=forged)


def test_C2_revise_and_attach_evidence_invalidate_old_binding(loop):
    cand = loop.intake_agent_report(
        "Primary AgentReport evidence for candidate revision.",
        agent_name="Codex", report_id="revision-primary",
        candidate_type="DECISION", claim="原始 Candidate claim",
        claim_domain="POLICY", project_id="project:sandbox-alpha",
        sensitivity_hint="INTERNAL")
    loop.prepare(cand["candidate_id"])
    prepared = loop.store.get(cand["candidate_id"])
    old_digest = prepared["candidate_digest"]
    old_review_digest = prepared["review_packet_digest"]

    revised = loop.revise(cand["candidate_id"], claim="修订后的 Candidate claim")
    assert revised["status"] == "DETECTED"
    assert revised["revision"] == 2
    assert revised["candidate_digest"] != old_digest
    assert revised.get("review_packet_digest") is None
    assert revised["revision_history"][-1]["candidate_digest"] == old_digest
    loop.prepare(cand["candidate_id"])
    prepared_again = loop.store.get(cand["candidate_id"])
    assert prepared_again["review_packet_digest"] != old_review_digest

    attachment_text = "Supporting AgentReport evidence attached after revision."
    attached = loop.attach_evidence(
        cand["candidate_id"], attachment_text,
        agent_name="Codex", report_id="revision-support",
        source_revision="support-rev-1", sensitivity_hint="INTERNAL")
    assert attached["status"] == "DETECTED"
    assert attached["revision"] == 3
    assert len(attached["evidence_attachments"]) == 1
    assert attached.get("review_packet_digest") is None
    assert attachment_text not in Path(loop.store._path).read_text(encoding="utf-8")
    rep = loop.prepare(cand["candidate_id"])
    assert rep["status"] == "READY_FOR_REVIEW"
    assert len(rep["prepare_report"]["evidence_attachments"]) == 1


# ---------------------------------------------------------------------------
# C3：sensitivity / admission gate
# ---------------------------------------------------------------------------
def test_C3_sensitivity_gate_runs_at_prepare(loop, world):
    cand = loop.intake_file(
        world["sources"][3], candidate_type="RUNTIME_OBSERVATION",
        claim="sensitivity gate 验证候选",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    rep = loop.prepare(cand["candidate_id"])
    assert rep["status"] == "READY_FOR_REVIEW"
    report = rep["prepare_report"]
    assert "sensitivity" in report and "class" in report["sensitivity"]
    assert report["admission"]["decision"] in ("ADMITTED", "DENIED")


# ---------------------------------------------------------------------------
# C4：approval required / binding / stale
# ---------------------------------------------------------------------------
def test_C4_approve_requires_binding(loop, world):
    cand = loop.intake_file(
        world["sources"][4], candidate_type="DECISION",
        claim="approval binding 必须匹配",
        claim_domain="POLICY", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    loop.prepare(cand["candidate_id"])
    c = loop.store.get(cand["candidate_id"])
    with pytest.raises(ApprovalBindingError):
        loop.approve(cand["candidate_id"],
                     candidate_digest_confirm="0" * 64,
                     review_packet_digest_confirm=c["review_packet_digest"],
                     approved_by="test")
    st = loop.store.get(cand["candidate_id"])
    assert st["status"] == "STALE", "binding 失效必须转 STALE（terminal）"


def test_C4_approve_rejects_unprepared(loop, world):
    cand = loop.intake_file(
        world["sources"][5], candidate_type="RUNTIME_OBSERVATION",
        claim="未 prepare 不得 approve",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    with pytest.raises(WriteLoopError):
        loop.approve(cand["candidate_id"],
                     candidate_digest_confirm=cand["candidate_digest"],
                     review_packet_digest_confirm="x" * 64,
                     approved_by="test")


def test_C4_reject_is_terminal_zero_canonical(loop, world):
    before = journal_snapshot(world["data_dir"])
    cand = loop.intake_file(
        world["sources"][6], candidate_type="RUNTIME_OBSERVATION",
        claim="reject 不应写入 canonical",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    loop.prepare(cand["candidate_id"])
    updated = loop.reject(cand["candidate_id"], "测试拒绝")
    assert updated["status"] == "REJECTED"
    assert updated["reject_reason"] == "测试拒绝"
    assert journal_snapshot(world["data_dir"]) == before
    with pytest.raises(WriteLoopError):
        loop.reject(cand["candidate_id"], "再次拒绝不允许")


# ---------------------------------------------------------------------------
# C5：canonical full chain（真实 commit）
# ---------------------------------------------------------------------------
def test_C5_approve_commits_full_chain(loop, world):
    before_seq = world["head"]["last_event_sequence"]
    cand = loop.intake_file(
        world["sources"][7], candidate_type="DECISION",
        claim="批准后必须完成 journal+checkpoint+sqlite+fts+readmodel 全链",
        claim_domain="POLICY", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    loop.prepare(cand["candidate_id"])
    c = loop.store.get(cand["candidate_id"])
    res = loop.approve(cand["candidate_id"],
                       candidate_digest_confirm=c["candidate_digest"],
                       review_packet_digest_confirm=c["review_packet_digest"],
                       approved_by="pytest")
    assert res["status"] == "APPROVED"
    refs = res["canonical_refs"]
    assert refs["canonical_revision"]
    assert refs["checkpoint_id"].startswith("CHK-")
    assert refs["events_appended"] >= 2  # PROVENANCE + MEMORY
    assert refs.get("memory_id", "").startswith("MEM-")
    assert refs.get("provenance_id", "").startswith("PROV-")

    # journal 推进（head last_event_sequence > before_seq）
    import json as _json
    after_head = _json.loads(journal_snapshot(world["data_dir"])["head"])
    assert after_head["last_event_sequence"] > before_seq
    # checkpoint 推进
    assert (Path(world["data_dir"]) / "checkpoint_head.json").exists()
    # sqlite 含新 memory
    from console_runtime.canonical import CanonicalSession
    with CanonicalSession(str(world["data_dir"])) as canon:
        mem = canon.get_entity(refs["memory_id"])
        assert mem is not None
        assert mem["claim"].startswith("批准后必须完成")
        # fts 可检索
        hits = canon.fts.search("批准后必须完成")
        ids = {c["entity_id"] for c in hits.get("candidates", [])}
        assert refs["memory_id"] in ids or hits.get("candidates"), \
            "FTS 应发现新提交 memory"
    # candidate 状态机终态
    assert loop.store.get(cand["candidate_id"])["status"] == "APPROVED"


def test_C5_controlled_global_binding_uses_existing_commit_chain(loop, world):
    with CanonicalSession(world["data_dir"]) as canonical:
        _project, global_room, binding = resolve_global_governance_binding(
            "project:sandbox-alpha", canonical=canonical,
            run_dir_path=loop.run_dir)
    candidate = loop.intake_agent_report(
        "Human-approved GLOBAL governance evidence.",
        agent_name="Codex", report_id="global-binding-approved",
        candidate_type="DECISION", claim="Approved GLOBAL governance fact",
        claim_domain="POLICY", project_id="project:sandbox-alpha",
        sensitivity_hint="INTERNAL", _resolved_room_binding=binding)
    loop.prepare(candidate["candidate_id"])
    prepared = loop.store.get(candidate["candidate_id"])

    result = loop.approve(
        candidate["candidate_id"],
        candidate_digest_confirm=prepared["candidate_digest"],
        review_packet_digest_confirm=prepared["review_packet_digest"],
        approved_by="pytest-human")

    assert result["status"] == "APPROVED"
    with CanonicalSession(world["data_dir"]) as canonical:
        memory = canonical.get_entity(result["canonical_refs"]["memory_id"])
    assert memory["room_id"] == global_room["room_id"]
    assert memory["authority_scope"] == "GLOBAL"


def test_C5_approve_recorded_in_candidate(loop, world):
    cand = loop.intake_file(
        world["sources"][8], candidate_type="TASK_CLOSEOUT",
        claim="approve 后 candidate 记录 canonical refs",
        claim_domain="INTERPRETATION", source_type="DOCUMENT",
        project_id="project:sandbox-alpha", sensitivity_hint="NONE")
    loop.prepare(cand["candidate_id"])
    c = loop.store.get(cand["candidate_id"])
    res = loop.approve(cand["candidate_id"],
                       candidate_digest_confirm=c["candidate_digest"],
                       review_packet_digest_confirm=c["review_packet_digest"],
                       approved_by="pytest", approval_note="测试备注")
    stored = loop.store.get(cand["candidate_id"])
    assert stored["status"] == "APPROVED"
    assert stored["canonical_refs"]["ingestion_id"].startswith("ING-")
    assert stored["commit_report"]["status"] == "COMMITTED_CHECKPOINTED"
    assert res["canonical_refs"]["canonical_revision"]


def test_C5_attached_evidence_commits_distinct_provenance(loop):
    """附件必须进入同一审批包并成为 Memory 的独立 Provenance 引用。"""
    from console_runtime.canonical import CanonicalSession

    cand = loop.intake_agent_report(
        "Primary AgentReport for multi-evidence canonical commit.",
        agent_name="Codex", report_id="multi-evidence-primary",
        candidate_type="DECISION", claim="多证据批准必须保留完整来源链",
        claim_domain="POLICY", project_id="project:sandbox-alpha",
        sensitivity_hint="INTERNAL", verification_status="VERIFIED")
    loop.attach_evidence(
        cand["candidate_id"],
        "Independent supporting AgentReport for the same decision.",
        agent_name="Codex", report_id="multi-evidence-support",
        source_revision="support-v1", sensitivity_hint="INTERNAL")

    prepared = loop.prepare(cand["candidate_id"])
    assert prepared["status"] == "READY_FOR_REVIEW"
    report = prepared["prepare_report"]
    assert len(report["review_packet"]["attachments"]) == 1
    assert [item["entity_type"] for item in report["candidates"]] == [
        "PROVENANCE", "PROVENANCE", "MEMORY"]

    current = loop.store.get(cand["candidate_id"])
    result = loop.approve(
        cand["candidate_id"],
        candidate_digest_confirm=current["candidate_digest"],
        review_packet_digest_confirm=current["review_packet_digest"],
        approved_by="pytest")
    assert result["status"] == "APPROVED"
    refs = result["canonical_refs"]
    assert refs["events_appended"] == 3
    assert len(refs["provenance_ids"]) == 2
    assert refs["provenance_id"] == refs["provenance_ids"][0]

    with CanonicalSession(loop.data_dir) as canon:
        memory = canon.get_entity(refs["memory_id"])
        assert memory["provenance_refs"] == refs["provenance_ids"]
        hashes = {
            canon.get_entity(provenance_id)["content_hash"]
            for provenance_id in refs["provenance_ids"]}
    stored = loop.store.get(cand["candidate_id"])
    expected_hashes = {
        stored["evidence"]["content_hash"],
        stored["evidence_attachments"][0]["evidence"]["content_hash"],
    }
    assert hashes == expected_hashes
    evidence = result["commit_report"]["evidence"]
    assert evidence["verify"] is True
    assert len(evidence["attachments"]) == 1
    assert evidence["attachments"][0]["verify"] is True


# ---------------------------------------------------------------------------
# 状态机 / 契约枚举
# ---------------------------------------------------------------------------
def test_contract_enums():
    assert "DECISION" in CANDIDATE_TYPES
    assert "EXPLICIT_REMEMBER" in CANDIDATE_TYPES
    assert "READY_FOR_REVIEW" in CANDIDATE_STATUSES
    assert "APPROVED" in CANDIDATE_STATUSES
    assert "STALE" in CANDIDATE_STATUSES
    assert "FAILED" in CANDIDATE_STATUSES
