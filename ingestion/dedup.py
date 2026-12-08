"""Duplicate / Replay Admission（GOAL-EMH-3 §11 / GOAL-EMH-4 §18）。

判定输入 = IngestionRegistry 历史 + 新 envelope；输出 action：
  PROCEED           无冲突，正常推进（首次摄入 / 同 ingestion 未提交重试）
  IDEMPOTENT_REPLAY 同一 ingestion_id 且 hash 一致且已 committed——零新事件，
                    返回既有状态（DOWNSTREAM_PROJECTION_FAILED 时允许 retry 继续）
  DUPLICATE_SOURCE  不同 ingestion_id 但同 source_content_hash——内容已被摄入，
                    不自动 append（同 claim 不同 hash 不在此列，允许走 review）
  REJECT            同一 ingestion_id 但 hash 不一致——id 复用冲突（伪造/错误）

语义边界（§11/§18）：DUPLICATE_SOURCE 与「new source with same claim」严格区分——
dedup 只认字节 identity（source_content_hash），不比较 claim 文本。

GOAL-EMH-4 §18（same content / different source revision）：
same content hash 但 source revision 不同 -> reason 显式标注
SAME_CONTENT_NEW_SOURCE_REVISION（内容没变、来源 revision 变了）；action 仍为
DUPLICATE_SOURCE（不自动制造第二条 Memory，不自动 append）——是否产生新
Provenance / canonical mutation 由 Review 决定，不得静默丢失 source revision。
Journal duplicate semantics 不变。
"""
from .registry import COMMITTED_STATUSES, STATUS_EFFECT_UNKNOWN

ACTION_PROCEED = "PROCEED"
ACTION_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
ACTION_DUPLICATE_SOURCE = "DUPLICATE_SOURCE"
ACTION_REJECT = "REJECT"
ACTION_RECONCILE = "RECONCILE"


class DedupError(ValueError):
    """id 复用冲突等不可自动处理的情况（REJECT）。"""


def dedup_decision(registry, envelope):
    """dedup 判定 -> (action, reason, existing_entry_or_None)。"""
    ingestion_id = envelope["ingestion_id"]
    existing = registry.get(ingestion_id)
    same_hash = registry.by_source_hash(envelope["source_content_hash"])
    if existing is not None and existing["source_content_hash"] != envelope["source_content_hash"]:
        return (ACTION_REJECT,
                "ingestion_id 复用冲突：同 id 但 source_content_hash 不同", existing)
    for entry in same_hash:
        if entry["status"] == STATUS_EFFECT_UNKNOWN:
            return ACTION_RECONCILE, "Unresolved journal append for this source", entry
    if existing is not None:
        if existing["status"] in COMMITTED_STATUSES:
            return (ACTION_IDEMPOTENT_REPLAY,
                    "同一 ingestion 已提交（%s），重放零新事件" % existing["status"],
                    existing)
        return (ACTION_PROCEED,
                "同一 ingestion 未提交（%s），重试继续推进" % existing["status"],
                existing)
    # 不同 ingestion_id：按字节 identity 查重
    if same_hash:
        other = same_hash[0]
        # §18：same content + different source revision 必须显式可见——
        # 内容没变、来源 revision 变了；是否产生新 canonical mutation 由
        # Review 决定（action 不变：DUPLICATE_SOURCE，不自动制造第二条 Memory）
        if other.get("source_revision") != envelope.get("source_revision"):
            return (ACTION_DUPLICATE_SOURCE,
                    "SAME_CONTENT_NEW_SOURCE_REVISION: source_content_hash 相同"
                    "（%s）但 source_revision 不同——既有=%r 当前=%r，内容未变、"
                    "来源 revision 已变化；是否产生新 provenance/canonical "
                    "mutation 由 review 决定"
                    % (other["ingestion_id"], other.get("source_revision"),
                       envelope.get("source_revision")),
                    other)
        return (ACTION_DUPLICATE_SOURCE,
                "source_content_hash 已被 %s 摄入（%s）"
                % (other["ingestion_id"], other["status"]),
                other)
    return ACTION_PROCEED, "首次摄入（无历史记录）", None
