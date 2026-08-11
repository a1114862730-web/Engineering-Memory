"""DA 跨进程 worker：真实新进程验证 durable canonical root（GOAL-EMH-3 G1-G3）。

用法：
  python da_restart_worker.py <root> verify
  python da_restart_worker.py <root> replay <ingestion_id>
  python da_restart_worker.py <root> rebuild <readmodel_dir>
  python da_restart_worker.py <root> audit_reject <ingestion_id>
  python da_restart_worker.py <root> footprint <ingestion_id> <sentinel>

mode 语义：
  verify   read-only open（engine 全量重放 + digest 校验，StateMismatchError
           即 chain 损坏）-> checkpoint 加载 -> state/事件/实体摘要 JSON
  replay   载入 envelope 存档 -> approve 同 ingestion -> 期望
           IDEMPOTENT_REPLAY + 零新事件（跨进程 dedup，DA8）
  rebuild  SQLite / FTS / Read Model 从 durable journal 重建 -> health/digest
           JSON（DA9）
  audit_reject
           rejection receipt 可读 / 零 evidence / journal 不变 / registry 无条目
           （AR6）
  footprint 对整个 durable root 递归字节扫描 secret sentinel（SF8）：
           receipt 存在 / registry 无条目 / evidence 缺席 / journal 不变 /
           secret sentinel 出现次数 == 0

输出：stdout 单行 canonical JSON；任何失败以非零退出码结束。
"""
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.checkpoint import CheckpointStore  # noqa: E402
from runtime.engine import JournalEngine  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.journal import JournalStore  # noqa: E402
from runtime.readmodel_builder import ReadModelBuilder  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402

from tests.runtime.readmodel_fixture_world import journal_hashes  # noqa: E402

from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import STATUS_IDEMPOTENT_REPLAY  # noqa: E402
from ingestion.receipt import load_envelope, load_receipt  # noqa: E402


def mode_verify(root):
    """journal chain 重放校验 + checkpoint + state 摘要（G1 Durable Restart Test）。"""
    eng = JournalEngine(root)
    eng.open(read_only=True)  # 失败即 chain 校验不通过
    try:
        ck = eng.checkpoints.load(read_only=True)
        events, head, _stats = JournalStore(root).load(read_only=True)
        ingested = [{"entity_type": ev["payload"]["entity_type"],
                     "entity_id": ev["payload"]["entity_id"],
                     "entity": ev["payload"]["entity"]}
                    for ev in events if ev["event_type"] == "ENTITY_CREATED"]
        return {
            "mode": "verify",
            "ok": True,
            "canonical_revision": "journal:" + ck["checkpoint_digest"],
            "checkpoint_id": ck["checkpoint_id"],
            "state_digest": eng.state.aggregate_digest(),
            "journal_head_digest": head["last_event_digest"],
            "event_ids": [ev["event_id"] for ev in events],
            "entities": ingested,
        }
    finally:
        eng.close()


def mode_replay(root, ingestion_id):
    """跨进程重放同一 ingestion（DA8：重启后零新事件）。"""
    before = journal_hashes(root)
    env = load_envelope(root, ingestion_id)
    if env is None:
        raise SystemExit("envelope 存档缺失: %s" % ingestion_id)
    receipt = load_receipt(root, ingestion_id)
    params = (receipt or {}).get("normalize_params") or {}
    pipeline = IngestionPipeline(root, root=root)
    rep = pipeline.approve(
        env, claim_text=params.get("claim_text") or "replay",
        memory_type=params.get("memory_type") or "FACT",
        confidence=params.get("confidence") or "MEDIUM",
        authority_level=params.get("authority_level"),
        claim_domain=params.get("claim_domain"),
        verification_status=params.get("verification_status"),
        sensitivity_class=params.get("sensitivity_class"))
    after = journal_hashes(root)
    return {
        "mode": "replay",
        "ok": rep["status"] == STATUS_IDEMPOTENT_REPLAY and before == after,
        "status": rep["status"],
        "events_appended": rep["journal_effects"]["events_appended"],
        "journal_unchanged": before == after,
        "registry_status": pipeline.registry.get(ingestion_id)["status"],
    }


def mode_rebuild(root, readmodel_dir):
    """从 durable journal 重建 SQLite / FTS / Read Model（DA9）。"""
    proj = SQLiteProjection(root)
    fts = None
    try:
        proj.create()
        ck = CheckpointStore(root).load(read_only=True)
        events, _head, _stats = JournalStore(root).load(read_only=True)
        meta = proj.metadata()
        last = meta["last_applied_sequence"]
        target = ck["last_event_sequence"]
        missing = [ev for ev in events
                   if last < ev["sequence_number"] <= target]
        for ev in missing:
            proj.apply_event(ev)
        proj.bind_checkpoint(ck)
        health = proj.health(latest_checkpoint=ck)
        fts = Fts5DiscoveryIndex(root, projection=proj)
        fts.sync()
        fts_health = fts.health()
        builder = ReadModelBuilder(proj, output_dir=readmodel_dir)
        rm = builder.build(commit=True)
        return {
            "mode": "rebuild",
            "ok": True,
            "projection_health": health,
            "projection_digest": proj.state_digest(),
            "fts5_health": fts_health,
            "readmodel_build_status": rm["build_status"],
            "readmodel_file_count": rm["file_count"],
            "checkpoint_id": ck["checkpoint_id"],
            "checkpoint_digest": ck["checkpoint_digest"],
        }
    finally:
        if fts is not None:
            fts.close()
        proj.close()


def mode_audit_reject(root, ingestion_id):
    """跨进程验证拒绝 attempt 审计（AR6）：重开 durable root 后 rejection
    receipt 仍可读、零 evidence、journal 不变、accepted registry 无条目。"""
    receipt = load_receipt(root, ingestion_id)
    if receipt is None:
        raise SystemExit("rejection receipt 缺失: %s" % ingestion_id)
    pipeline = IngestionPipeline(root, root=root)
    store = EvidenceStore(root)
    audit = receipt.get("audit") or {}
    return {
        "mode": "audit_reject",
        "ok": True,
        "receipt_status": receipt["status"],
        "receipt_readable": True,
        "durable_rejection_receipt": audit.get("durable_rejection_receipt"),
        "secret_sanitized": audit.get("secret_sanitized"),
        "source_content_hash_persisted": audit.get("source_content_hash_persisted"),
        "evidence_entries": len(store.entries()),
        "evidence_bytes": store.total_bytes(),
        "registry_entry": pipeline.registry.get(ingestion_id),
        "journal_hashes": journal_hashes(root),
    }


def scan_secret_footprint(root, sentinel_bytes):
    """递归扫描 durable root 下全部文件的原始字节，返回 sentinel 出现次数。

    覆盖 ingestion/envelopes、receipts、registry、evidence、journal、
    checkpoints、SQLite/FTS、read model 及其它一切持久文件——只查字节，
    不看 Python object。
    """
    count = 0
    for path in Path(root).rglob("*"):
        if not path.is_file():
            continue
        try:
            count += path.read_bytes().count(sentinel_bytes)
        except OSError:
            continue
    return count


def mode_footprint(root, ingestion_id, sentinel):
    """跨进程 secret durable footprint 验证（SF8）：Process B 重开 durable
    root 后——rejection receipt 仍存在、accepted registry 无条目、evidence
    缺席、journal 不变、递归字节扫描 secret sentinel == 0。"""
    receipt = load_receipt(root, ingestion_id)
    if receipt is None:
        raise SystemExit("rejection receipt 缺失: %s" % ingestion_id)
    pipeline = IngestionPipeline(root, root=root)
    store = EvidenceStore(root)
    occurrences = scan_secret_footprint(root, sentinel.encode("utf-8"))
    return {
        "mode": "footprint",
        "ok": True,
        "receipt_exists": True,
        "receipt_status": receipt["status"],
        "registry_entry": pipeline.registry.get(ingestion_id),
        "evidence_entries": len(store.entries()),
        "evidence_bytes": store.total_bytes(),
        "journal_hashes": journal_hashes(root),
        "secret_sentinel_occurrences": occurrences,
    }


def main(argv):
    if len(argv) < 3:
        raise SystemExit(
            "usage: da_restart_worker.py <root> <verify|replay|rebuild|audit_reject|footprint> [arg]")
    root = argv[1]
    mode = argv[2]
    if mode == "verify":
        result = mode_verify(root)
    elif mode == "replay":
        result = mode_replay(root, argv[3])
    elif mode == "rebuild":
        result = mode_rebuild(root, argv[3])
    elif mode == "audit_reject":
        result = mode_audit_reject(root, argv[3])
    elif mode == "footprint":
        result = mode_footprint(root, argv[3], argv[4])
    else:
        raise SystemExit("unknown mode: %s" % mode)
    print(canonical_json(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
