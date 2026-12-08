"""IngestionRegistry：ingestion 状态机持久化（GOAL-EMH-3 §12/§18）。

存储：{root}/ingestion/registry.jsonl（append-only 审计日志；每次状态变更追加
一行并全量重载到内存，无就地修改）。写入用 canonical JSON 序列化保证确定性。

状态枚举（§12 语义）：
  NOT_COMMITTED                dry_run 通过，等待人工 approve
  PARTIALLY_COMMITTED          部分事件已 append（无 multi-event transaction，
                               如实记录；重试补完）
  UNKNOWN_REQUIRES_RECONCILIATION  已尝试写入但未能证明其效果；保留 event ID，禁止自动续写
  COMMITTED_UNCHECKPOINTED     journal 已写入但 checkpoint 未建（下游可继续）
  COMMITTED_CHECKPOINTED       全部完成（journal + checkpoint + 下游）
  DOWNSTREAM_PROJECTION_FAILED journal/checkpoint 已提交，下游投影失败（重试继续）
  IDEMPOTENT_REPLAY            同一 ingestion 重放（零新事件，返回既有状态）
  DUPLICATE_SOURCE             同 source_content_hash 已被其他 ingestion 摄入
"""
import json
import os
import time
from contextlib import contextmanager

from runtime.atomic_files import sync_directory
from runtime.jcs import canonical_json
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .envelope import INGESTION_SCHEMA_VERSION

STATUS_NOT_COMMITTED = "NOT_COMMITTED"
STATUS_EFFECT_UNKNOWN = "UNKNOWN_REQUIRES_RECONCILIATION"
STATUS_PARTIALLY_COMMITTED = "PARTIALLY_COMMITTED"
STATUS_COMMITTED_UNCHECKPOINTED = "COMMITTED_UNCHECKPOINTED"
STATUS_COMMITTED_CHECKPOINTED = "COMMITTED_CHECKPOINTED"
STATUS_DOWNSTREAM_PROJECTION_FAILED = "DOWNSTREAM_PROJECTION_FAILED"
STATUS_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
STATUS_DUPLICATE_SOURCE = "DUPLICATE_SOURCE"

# committed 类状态：同 ingestion 重放必须零新事件
COMMITTED_STATUSES = (
    STATUS_COMMITTED_UNCHECKPOINTED, STATUS_COMMITTED_CHECKPOINTED,
    STATUS_DOWNSTREAM_PROJECTION_FAILED,
)

REGISTRY_SCHEMA_VERSION = "0.1"


class RegistryError(ValueError):
    """registry 读写失败。"""


class IngestionRegistry:
    """persistent ingestion registry（JSONL append-only）。"""

    def __init__(self, root):
        self.root = root
        self.path = os.path.join(root, "ingestion", "registry.jsonl")
        self._entries = {}
        self._loaded_generation = None
        self._load()

    # ---- 持久化 ----
    @contextmanager
    def publication(self):
        """Serialize receipt and registry publication independently of the canonical writer."""
        lock = WriterLock(os.path.dirname(self.path))
        deadline = time.monotonic() + 60.0
        while True:
            try:
                lock.acquire()
                break
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        try:
            yield
        finally:
            lock.release()

    def _load(self):
        try:
            fh = open(self.path, "r", encoding="utf-8")
        except FileNotFoundError:
            return
        with fh:
            st = os.fstat(fh.fileno())
            generation = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            if generation == self._loaded_generation:
                return
            entries = {}
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError as exc:
                    raise RegistryError("registry 行损坏: %s" % exc) from exc
                if "ingestion_id" not in entry:
                    raise RegistryError("registry 行缺 ingestion_id")
                previous = entries.get(entry["ingestion_id"])
                if previous and previous["status"] == STATUS_EFFECT_UNKNOWN and (
                        not previous.get("pending_event_ids")
                        or entry.get("resolves_pending_ids") != previous["pending_event_ids"]
                        or entry["source_content_hash"] != previous["source_content_hash"]):
                    # A stale publisher cannot supersede an unresolved attempt.
                    continue
                entries[entry["ingestion_id"]] = entry
            self._entries = entries
            self._loaded_generation = generation

    def _append(self, entry):
        directory = os.path.dirname(self.path)
        os.makedirs(directory, exist_ok=True)
        line = (canonical_json(entry) + "\n").encode("utf-8")
        with open(self.path, "ab") as fh:
            if fh.tell() == 0:
                sync_directory(self.root)
                sync_directory(directory)
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        self._entries[entry["ingestion_id"]] = entry

    # ---- 查询 ----
    def get(self, ingestion_id):
        """返回 entry dict 副本或 None。"""
        self._load()
        entry = self._entries.get(ingestion_id)
        return None if entry is None else dict(entry)

    def by_source_hash(self, source_content_hash):
        """按 source_content_hash 查全部历史 ingestion（dedup 用）。"""
        self._load()
        return [dict(e) for e in self._entries.values()
                if e["source_content_hash"] == source_content_hash]

    def all(self):
        self._load()
        return [dict(e) for e in self._entries.values()]

    def status(self, ingestion_id):
        entry = self.get(ingestion_id)
        return None if entry is None else entry["status"]

    # ---- 写入 ----
    def record(self, ingestion_id, source_content_hash, source_type, source_ref,
               source_revision, requested_room_id, status, *, candidate_ids=None,
               committed_event_ids=None, checkpoint_id=None, receipt_path=None,
               note=None, now_iso=None, uncertain_event_id=None, pending_event_ids=None,
               resolves_pending_ids=None):
        """记录/更新一个 ingestion 的状态条目（每次状态变更 append 一行）。"""
        from .envelope import now_iso as _now
        now = now_iso or _now()
        prev = self.get(ingestion_id)
        if prev and prev["status"] == STATUS_EFFECT_UNKNOWN and (
                not prev.get("pending_event_ids") or resolves_pending_ids != prev["pending_event_ids"]
                or source_content_hash != prev["source_content_hash"]):
            raise RegistryError("Cannot replace unresolved journal append")
        entry = {
            "ingestion_id": ingestion_id,
            "registry_schema_version": REGISTRY_SCHEMA_VERSION,
            "ingestion_schema_version": INGESTION_SCHEMA_VERSION,
            "source_content_hash": source_content_hash,
            "source_type": source_type,
            "source_ref": source_ref,
            "source_revision": source_revision,
            "requested_room_id": requested_room_id,
            "status": status,
            "candidate_ids": list(candidate_ids) if candidate_ids
            else (list(prev["candidate_ids"]) if prev else []),
            "committed_event_ids": list(committed_event_ids) if committed_event_ids
            else (list(prev["committed_event_ids"]) if prev else []),
            "checkpoint_id": checkpoint_id if checkpoint_id is not None
            else (prev.get("checkpoint_id") if prev else None),
            "receipt_path": receipt_path if receipt_path is not None
            else (prev.get("receipt_path") if prev else None),
            "note": note,
            "first_seen_at": prev["first_seen_at"] if prev else now,
            "last_updated_at": now,
        }
        if uncertain_event_id is not None:
            entry["uncertain_event_id"] = uncertain_event_id
        if pending_event_ids is not None:
            entry["pending_event_ids"] = list(pending_event_ids)
        if resolves_pending_ids:
            entry["resolves_pending_ids"] = list(resolves_pending_ids)
        self._append(entry)
        return dict(entry)
