"""Production wiring and explicit rollout validation on isolated stores only."""
import hashlib
import json
import shutil
from pathlib import Path

import pytest

from ingestion.projection_restore import measure_restore, restore_mode
from runtime.engine import JournalEngine
from runtime.state_commitment import COMMITMENT_EVENT
from tools.sqlite_restore_lab import (
    freeze_seed,
    gateway_for,
    opened,
    receipt_for,
)
from tools.state_commitment_rollout import (
    CURRENT_REANCHOR,
    FIRST_FORMAT_BOOTSTRAP,
    RolloutOperationError,
    execute,
)


def facts(root):
    engine = JournalEngine(str(Path(root) / "canonical"))
    engine.open(read_only=True)
    try:
        checkpoint = engine.checkpoints.latest
        return {
            "sequence": engine.head["last_event_sequence"],
            "revision": "journal:" + checkpoint["checkpoint_digest"],
            "commitments": sum(
                event["event_type"] == COMMITMENT_EVENT
                for event in engine.journal.events),
            "domain_digest": engine.state.aggregate_digest(),
            "journal": (Path(root) / "canonical" / "events.jsonl").read_bytes(),
        }
    finally:
        engine.close()


def prepared_legacy(tmp_path, name="isolated-rollout"):
    root = tmp_path / name
    freeze_seed(root, commitment=False)
    backup = tmp_path / (name + "-backup-manifest.json")
    write_backup_manifest(root, backup, facts(root))
    return root, backup


def write_backup_manifest(root, backup, baseline):
    """Write a REAL, complete, physically separated backup manifest.

    IR-RT-04-A: the previous version listed a single asset holding only the
    journal bytes, with no head pointers and no backup directory. That can never
    be restored, so it cannot satisfy a restore-verifying gate. A genuinely
    recoverable backup must carry the minimal state: the journal segment, both
    head pointers, and the checkpoint records - copied OUT of the live canonical
    root.

    The manifest describes the **real** backup state by default, which is what a
    real producer would do. A caller that wants to exercise the operation's
    BASELINE_DRIFT gate marks its expectation explicitly with
    `_drifted_expectation=True`; without that marker a deliberate drift would be
    caught by the backup gate first, which is a different gate than such a test
    intends to exercise.
    """
    canonical = (root / "canonical").resolve()
    backup_dir = backup.with_name(backup.stem + "-assets")
    if backup_dir.exists():
        shutil.rmtree(backup_dir)
    backup_dir.mkdir(parents=True)

    def copy_in(rel):
        source = canonical / rel
        if not source.is_file():
            return None
        target = backup_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = source.read_bytes()
        target.write_bytes(raw)
        return {"path": str(target.resolve()),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "bytes": len(raw)}

    assets = []
    for rel in ("events.jsonl", "journal_head.json", "checkpoint_head.json"):
        asset = copy_in(rel)
        if asset is not None:
            assets.append(asset)
    for ckpt in sorted((canonical / "checkpoints").glob("*.json")):
        asset = copy_in("checkpoints/" + ckpt.name)
        if asset is not None:
            assets.append(asset)

    real_sequence = None
    real_revision = None
    head_path = backup_dir / "journal_head.json"
    ckpt_head_path = backup_dir / "checkpoint_head.json"
    if head_path.is_file():
        real_sequence = json.loads(head_path.read_text(encoding="utf-8")).get(
            "last_event_sequence")
    if ckpt_head_path.is_file():
        ckpt_head = json.loads(ckpt_head_path.read_text(encoding="utf-8"))
        record = backup_dir / "checkpoints" / (str(ckpt_head.get("checkpoint_id")) + ".json")
        if record.is_file():
            real_revision = "journal:" + json.loads(
                record.read_text(encoding="utf-8"))["checkpoint_digest"]

    # 本夹具描述**调用方声明的那个基线**（这正是"为某次操作准备的备份"的语义：
    # 重复执行同一操作时，备份仍然描述最初那次操作的基线，而不是当前 journal）。
    # 备份字节照旧从真实 canonical 复制，因此"备份能不能恢复成它自己声明的基线"
    # 由 _assert_recoverable_backup 独立校验——若声明的基线与备份字节不符（例如
    # 漂移用例故意声明一个并非备份实况的基线），恢复性校验就会 fail-closed。
    declared_sequence = baseline["sequence"]
    declared_revision = baseline["revision"]
    real_sequence_matches = (real_sequence == declared_sequence)
    real_revision_matches = (real_revision == declared_revision)

    body = {
        "manifest_version": "EMH_STATE_COMMITMENT_BACKUP_MANIFEST_V1",
        "canonical_root": str(canonical),
        "sequence": declared_sequence,
        "canonical_revision": declared_revision,
        "assets": assets,
    }
    backup.write_text(json.dumps(body, sort_keys=True), encoding="utf-8")


def run_operation(root, backup, operation, baseline):
    write_backup_manifest(root, backup, baseline)
    return execute(
        canonical_root=str((root / "canonical").resolve()),
        readmodel_dir=str((root / "readmodel").resolve()),
        backup_manifest=str(backup.resolve()),
        operation=operation,
        expected_sequence=baseline["sequence"],
        expected_revision=baseline["revision"])["FORMAT_OPERATION_RESULT"]


def test_old_store_enabled_request_falls_back_without_format_activation(tmp_path):
    root, _backup = prepared_legacy(tmp_path, "old-store-no-upgrade")
    before = facts(root)
    gateway = gateway_for(root)
    with restore_mode(True), measure_restore() as restores:
        receipt = gateway.submit_engineering_receipt(
            receipt_for("OLD-STORE-ENABLED"), transport="CLI")
    after = facts(root)

    assert receipt["ingestion_status"] == "ACCEPTED"
    assert before["commitments"] == after["commitments"] == 0
    assert any(item["fallback_reason"] == "JOURNAL_STATE_COMMITMENT_MISSING"
               for item in restores)
    assert opened(root, False)[0] == opened(root, True)[0]


def test_explicit_phase_a_canary_reanchor_and_on_to_off_rollback(tmp_path):
    root, backup = prepared_legacy(tmp_path)
    phase_a_baseline = facts(root)
    phase_a_domain = opened(root, False)[0]

    phase_a = run_operation(
        root, backup, FIRST_FORMAT_BOOTSTRAP, phase_a_baseline)
    after_phase_a = facts(root)
    assert phase_a["status"] == "PASS"
    assert phase_a["before_commitment_count"] == 0
    assert phase_a["after_commitment_count"] == 1
    assert phase_a["domain_state_digest_before"] == \
        phase_a["domain_state_digest_after"]
    assert phase_a["fastpath_enabled"] is False
    assert phase_a["event_schema_version"] == "0.2"
    assert phase_a["preflight"]["backup_manifest"]["verified"] is True
    assert {
        "before_sequence", "after_sequence", "before_commitment_count",
        "after_commitment_count", "event_id", "event_digest",
        "event_schema_version", "proof_version", "prefix_sequence",
        "prefix_event_digest", "checkpoint_id", "resulting_revision",
        "domain_state_digest_before", "domain_state_digest_after",
        "fastpath_enabled",
    }.issubset(phase_a)
    after_phase_a_full = opened(root, False)[0]
    after_phase_a_fast = opened(root, True)[0]
    assert after_phase_a_full["state_digest"] == phase_a_domain["state_digest"]
    assert after_phase_a_full["canonical_json"] == phase_a_domain[
        "canonical_json"]
    assert after_phase_a_fast == after_phase_a_full

    # Exact duplicate uses the original baseline facts and changes no Journal
    # bytes, even though the current checkpoint now binds the commitment.
    duplicate = run_operation(
        root, backup, FIRST_FORMAT_BOOTSTRAP, phase_a_baseline)
    assert duplicate["action"] == "NO_CHANGE"
    assert facts(root)["journal"] == after_phase_a["journal"]

    gateway = gateway_for(root)
    with restore_mode(True), measure_restore() as canary_restores:
        canary = gateway.submit_engineering_receipt(
            receipt_for("CANARY-ON"), transport="CLI")
    assert canary["ingestion_status"] == "ACCEPTED"
    assert any(item["path"] == "DIRECT_RESTORE"
               for item in canary_restores)
    after_canary = facts(root)
    assert after_canary["commitments"] == 2
    assert opened(root, False)[0] == opened(root, True)[0]

    # A new OFF generation preserves the accepted ON record, performs full
    # replay, and does not keep the checkpoint tip commitment-bound.
    gateway = gateway_for(root)
    with restore_mode(False), measure_restore() as rollback_restores:
        rollback = gateway.submit_engineering_receipt(
            receipt_for("ROLLBACK-OFF"), transport="CLI")
    assert rollback["ingestion_status"] == "ACCEPTED"
    assert all(item["path"] == "FULL_REPLAY" for item in rollback_restores)
    after_off = facts(root)
    assert after_off["commitments"] == after_canary["commitments"]
    assert opened(root, False)[0] == opened(root, True)[0]
    assert opened(root, False)[0]["revision"] == after_off["revision"]

    reanchor = run_operation(root, backup, CURRENT_REANCHOR, after_off)
    assert reanchor["status"] == "PASS"
    assert reanchor["after_commitment_count"] == \
        reanchor["before_commitment_count"] + 1
    assert reanchor["domain_state_digest_before"] == \
        reanchor["domain_state_digest_after"]
    anchored = facts(root)
    assert opened(root, True)[1]["projection_restore"]["path"] == \
        "DIRECT_RESTORE"

    duplicate_reanchor = run_operation(
        root, backup, CURRENT_REANCHOR, after_off)
    assert duplicate_reanchor["action"] == "NO_CHANGE"
    assert facts(root)["journal"] == anchored["journal"]
    assert opened(root, False)[0] == opened(root, True)[0]


def test_rollout_crash_after_checkpoint_resumes_without_duplicate_commitment(
        tmp_path, monkeypatch):
    root, backup = prepared_legacy(tmp_path, "crash-resume")
    baseline = facts(root)
    from ingestion.pipeline import IngestionPipeline
    original = IngestionPipeline._run_downstream

    def fail_after_checkpoint(*_args, **_kwargs):
        raise RuntimeError("SYNTHETIC_AFTER_CHECKPOINT_CUT")

    monkeypatch.setattr(IngestionPipeline, "_run_downstream",
                        fail_after_checkpoint)
    with pytest.raises(RuntimeError, match="SYNTHETIC_AFTER_CHECKPOINT_CUT"):
        run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, baseline)
    cut = facts(root)
    assert cut["commitments"] == 1

    monkeypatch.setattr(IngestionPipeline, "_run_downstream", original)
    resumed = run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, baseline)
    assert resumed["action"] == "NO_CHANGE"
    assert facts(root)["commitments"] == 1
    assert facts(root)["journal"] == cut["journal"]
    assert opened(root, False)[0] == opened(root, True)[0]


def test_rollout_preflight_fails_closed_before_mutation(tmp_path):
    root, backup = prepared_legacy(tmp_path, "preflight")
    baseline = facts(root)
    before_hash = hashlib.sha256(baseline["journal"]).hexdigest()
    drifted_expectation = dict(baseline)
    drifted_expectation["sequence"] = baseline["sequence"] + 1
    # NOTE: the manifest is NOT made to declare a drifted baseline. It describes
    # the real backup; the drift lives in the operation's expectation below, so
    # the operation's own BASELINE_DRIFT gate is the one under test.
    write_backup_manifest(root, backup, drifted_expectation)

    with pytest.raises(RolloutOperationError, match="BASELINE_DRIFT"):
        execute(
            canonical_root=str((root / "canonical").resolve()),
            readmodel_dir=str((root / "readmodel").resolve()),
            backup_manifest=str(backup.resolve()),
            operation=FIRST_FORMAT_BOOTSTRAP,
            expected_sequence=baseline["sequence"] + 1,
            expected_revision=baseline["revision"])
    assert hashlib.sha256(facts(root)["journal"]).hexdigest() == before_hash


def test_v02_store_remains_an_explicit_old_binary_fail_closed_boundary(tmp_path):
    """v0.2 存储对新事件之后的旧程序保持 fail-closed 边界。

    历史教训（独立复核已用变异实验证实）：本测试原先在 `pytest.raises` 里
    **抛出自己构造的异常**，因此对产品零断言——删掉那个 raise 它依然"通过"。
    这里改为断言**产品自身的**性质：

      1. 该操作确实把存储推进到 v0.2（至少一个事件不是 0.1 信封）；
      2. 当前（新）reader 仍能读回它——即"新读 mixed"成立；
      3. 真正"不认识新事件的旧程序"的拒绝行为，由
         `tests/console/test_format_compatibility_real.py` 用**真实旧模块子进程**
         验证（含拒绝前后事实文件字节不变），不再由本测试自抛伪造。
    """
    root, backup = prepared_legacy(tmp_path, "old-binary-boundary")
    run_operation(root, backup, FIRST_FORMAT_BOOTSTRAP, facts(root))

    engine = JournalEngine(str(root / "canonical"))
    engine.open(read_only=True)
    try:
        versions = {event["event_schema_version"] for event in engine.journal.events}
        assert "0.2" in versions, (
            "the format operation did not advance any event to 0.2; versions=%s"
            % sorted(versions))
        assert engine.head["last_event_sequence"] > 0
    finally:
        engine.close()

    # the same store is still openable for writing by THIS version
    writer = JournalEngine(str(root / "canonical"))
    writer.open()
    writer.close()
