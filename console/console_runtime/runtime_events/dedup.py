"""Runtime Event 级最小语义去重（GOAL-EMH-NMF-1 / Package A §10）。

现有系统已有：source hash dedup、Journal duplicate protection、
IDEMPOTENT_REPLAY。本模块只补 **Runtime Event 级最小语义去重**——目标：

> 同一个 emitter 因 retry 重发同一事件，不产生重复 Candidate。

stable event key 由以下上下文机械构成（§10）：
  same project + same goal/task + same event_type + same source_ref
  + same occurred_at / stable event key

缺失的 optional 字段一律以空串参与 key（规范化），使 key 稳定可复算。
key = SHA-256(JCS({event_type, project_id, goal_id, task_id, source_ref,
occurred_at}))；JCS 保证字段/键序与平台无关。

ledger：运行目录 JSONL（非 canonical；可重建、无 authority）。每行一条
已受理事件记录 {key, event_type, source_type, candidate_id, received_at}。
dry-run 不写 ledger；重复事件只做检查，不产生新 Candidate。

首版限制：dedup 检查与 record 不做跨进程原子化（顺序 retry 场景已覆盖；
并发双写同一事件的首版策略是接受后由 Candidate 层 review 兜底）。
"""
import hashlib
import json
import os

from runtime.jcs import canonical_json

LEDGER_FILENAME = "runtime_event_ledger.jsonl"


def stable_event_key(event):
    """确定性语义 key：同 emitter retry 重发 -> 同 key。

    只使用事件上下文（§10 字段），不使用 summary 正文（retry 时正文
    可能因重新生成而差异，但上下文不变）。
    """
    preimage = {
        "event_type": event.get("event_type") or "",
        "project_id": event.get("project_id") or "",
        "goal_id": event.get("goal_id") or "",
        "task_id": event.get("task_id") or "",
        "source_ref": event.get("source_ref") or "",
        "occurred_at": event.get("occurred_at") or "",
    }
    return hashlib.sha256(canonical_json(preimage).encode("utf-8")).hexdigest()


class SemanticDedup:
    """事件级去重 ledger（JSONL 追加；进程内 set 缓存 + 启动全量加载）。"""

    def __init__(self, path=None):
        self._path = os.fspath(path)
        self._keys = set()
        if os.path.exists(self._path):
            self._load()

    def _load(self):
        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                key = rec.get("key")
                if isinstance(key, str) and key:
                    self._keys.add(key)

    def contains(self, event):
        """该事件是否已被受理（重复检查；不写 ledger）。"""
        return stable_event_key(event) in self._keys

    def record(self, event, candidate_id=None):
        """受理成功后记录 key（追加一行；幂等，重复记录只写一次）。"""
        key = stable_event_key(event)
        if key in self._keys:
            return key
        parent = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(parent, exist_ok=True)
        rec = {
            "key": key,
            "event_type": event.get("event_type"),
            "source_type": event.get("source_type"),
            "candidate_id": candidate_id,
            "received_at": event.get("occurred_at"),
        }
        with open(self._path, "a", encoding="utf-8") as f:
            f.write(canonical_json(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self._keys.add(key)
        return key
