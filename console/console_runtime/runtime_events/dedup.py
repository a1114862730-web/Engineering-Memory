"""Runtime Event 级最小语义去重（GOAL-EMH-NMF-1 / Package A §10 / Pre-B §19-§23）。

现有系统已有：source hash dedup、Journal duplicate protection、
IDEMPOTENT_REPLAY。本模块只补 **Runtime Event 级最小语义去重**——目标：

> 同一 emitter 因 retry 重发同一事件，不产生重复 Candidate；
> 同一机器多个 producer 进程并发提交同一事件，至多一个 Candidate。

stable event key 由以下上下文机械构成（§10）：
  same project + same goal/task + same event_type + same source_ref
  + same occurred_at / stable event key

缺失的 optional 字段一律以空串参与 key（规范化），使 key 稳定可复算。
key = SHA-256(JCS({event_type, project_id, goal_id, task_id, source_ref,
occurred_at}))；JCS 保证字段/键序与平台无关。

ledger：运行目录 JSONL（非 canonical；可重建、无 authority）。每行一条
claim 记录 {key, status, event_type, source_type, candidate_id, claimer,
claimed_at, confirmed_at}。

跨进程原子性（Pre-B §19-§23）：
- claim(event)   锁内 reload ledger -> 检查 stable_event_key（PENDING /
                 CONFIRMED 均视为已受理）-> 追加 PENDING 行 -> fsync；
                 只有 claim 成功者才能进入 Candidate intake。
- confirm(event, candidate_id)  intake 成功后 PENDING -> CONFIRMED。
- release(event)                intake 明确失败：删除 PENDING 行，允许安全 retry。
- crash 恢复：进程 crash 由 OS 释放文件锁；残留 PENDING 行超过
  stale_ttl_seconds 后由后续 claim 在锁内自动回收（保守 TTL，确定性可测）。

锁模式复用 existing CandidateStore / WriterLock（平台原生文件锁，进程级；
锁文件 .runtime_event_ledger.jsonl.lock/ 常驻，不删除，避免 TOCTOU）。
禁止 Redis / Kafka / broker / daemon / 新 DB service。

旧格式兼容：无 status 字段的历史行视为 CONFIRMED（已受理）。
dry-run 不写 ledger（仅 contains 只读查询）。
"""
import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from runtime.jcs import canonical_json
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

LEDGER_FILENAME = "runtime_event_ledger.jsonl"

# 去重生命周期（§21：PENDING / CONFIRMED；release = 删除 PENDING 行）
STATUS_PENDING = "PENDING"
STATUS_CONFIRMED = "CONFIRMED"

_DEFAULT_STALE_TTL_SECONDS = 600
_DEFAULT_LOCK_TIMEOUT_SECONDS = 10.0
_CLAIMER_PREFIX = "runtime-event-dedup-pid-"


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z")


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
    """事件级去重 ledger（JSONL；跨进程原子 claim-first 协议）。

    - path: ledger 文件；进程锁目录为同父目录下 .<basename>.lock/（WriterLock）
    - stale_ttl_seconds: 残留 PENDING 的保守回收阈值（crash/orphan 恢复）
    - lock_timeout_seconds: 进程锁等待上限（超时抛异常，fail closed）
    """

    def __init__(self, path=None, stale_ttl_seconds=_DEFAULT_STALE_TTL_SECONDS,
                 lock_timeout_seconds=_DEFAULT_LOCK_TIMEOUT_SECONDS):
        self._path = os.fspath(path)
        self._stale_ttl = stale_ttl_seconds
        self._lock_timeout = lock_timeout_seconds
        parent = os.path.dirname(os.path.abspath(self._path))
        self._lock_dir = os.path.join(
            parent, ".%s.lock" % os.path.basename(self._path))
        self._thread_lock = threading.RLock()
        self._keys = set()    # 锁内状态：有效（PENDING/CONFIRMED）key
        self._pending = {}    # key -> {"claimed_at": ..., "claimer": ...}
        with self._mutation():
            pass

    # ---- 锁内状态 ----
    def _load(self):
        """重读 ledger 并重建状态（旧格式行视为 CONFIRMED）。"""
        self._keys = set()
        self._pending = {}
        if not os.path.exists(self._path):
            return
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
                if not (isinstance(key, str) and key):
                    continue
                status = rec.get("status") or STATUS_CONFIRMED
                self._keys.add(key)
                if status == STATUS_PENDING:
                    self._pending[key] = {
                        "claimed_at": rec.get("claimed_at"),
                        "claimer": rec.get("claimer"),
                    }

    def _is_stale(self, key):
        claimed_at = (self._pending.get(key) or {}).get("claimed_at")
        if not claimed_at:
            return False
        try:
            claimed = datetime.fromisoformat(claimed_at.replace("Z", "+00:00"))
            now = datetime.now(timezone.utc)
            age = (now - claimed).total_seconds()
        except ValueError:
            return True  # 时间戳不可解析 -> 保守回收
        return age > self._stale_ttl

    def _read_rows(self):
        if not os.path.exists(self._path):
            return []
        rows = []
        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return rows

    def _write_ledger(self, rows):
        """原子全量写回（tmp + os.replace，同 CandidateStore 模式）。"""
        parent = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(
            prefix=".%s." % os.path.basename(self._path), dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                for rec in rows:
                    f.write(canonical_json(rec) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self._path)
        except Exception:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

    # ---- 进程锁（复用 WriterLock；同 CandidateStore._acquire_process_lock）----
    def _acquire_process_lock(self):
        lock = WriterLock(self._lock_dir)
        deadline = time.monotonic() + self._lock_timeout
        while True:
            try:
                lock.acquire(_CLAIMER_PREFIX + str(os.getpid()))
                return lock
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @contextmanager
    def _mutation(self):
        """串行化 reload/read-modify-write；锁内 reload 防止 lost update。"""
        with self._thread_lock:
            lock = self._acquire_process_lock()
            try:
                self._load()
                yield
            finally:
                lock.release()

    # ---- 状态查询（只读；dry-run 也走锁内 reload 保证最新）----
    def contains(self, event):
        """该事件是否已被受理（PENDING 或 CONFIRMED）。"""
        key = stable_event_key(event)
        with self._mutation():
            return key in self._keys

    def status(self, event):
        """当前生命周期状态：None / PENDING / CONFIRMED。"""
        key = stable_event_key(event)
        with self._mutation():
            if key in self._pending:
                return STATUS_PENDING
            if key in self._keys:
                return STATUS_CONFIRMED
            return None

    # ---- claim-first 协议（§21）----
    def claim(self, event, claimer=None):
        """原子 claim：锁内 reload -> 检查 -> 追加 PENDING 行并 fsync。

        返回 stable key（claim 成功）；已被 claim（PENDING/CONFIRMED，
        或 stale 回收后仍被占）返回 None —— 调用方不得进入 intake。
        """
        key = stable_event_key(event)
        with self._mutation():
            if key in self._keys:
                if self._is_stale(key):
                    self._drop_pending(key)
                else:
                    return None
            rows = self._read_rows()
            rows.append({
                "key": key,
                "status": STATUS_PENDING,
                "event_type": event.get("event_type"),
                "source_type": event.get("source_type"),
                "candidate_id": None,
                "claimer": claimer or (_CLAIMER_PREFIX + str(os.getpid())),
                "claimed_at": _now_iso(),
                "confirmed_at": None,
            })
            self._write_ledger(rows)
        return key

    def confirm(self, event, candidate_id=None):
        """Candidate intake 成功后 PENDING -> CONFIRMED（幂等）。"""
        key = stable_event_key(event)
        with self._mutation():
            rows = self._read_rows()
            found = False
            for rec in reversed(rows):
                if rec.get("key") == key and rec.get("status") == STATUS_PENDING:
                    rec["status"] = STATUS_CONFIRMED
                    rec["candidate_id"] = candidate_id
                    rec["confirmed_at"] = _now_iso()
                    found = True
                    break
            if found:
                self._write_ledger(rows)
                self._pending.pop(key, None)
        return key

    def release(self, event):
        """Candidate intake 明确失败：删除 PENDING 行，允许安全 retry（幂等）。"""
        with self._mutation():
            self._drop_pending(stable_event_key(event))
        return stable_event_key(event)

    def record(self, event, candidate_id=None):
        """受理成功后记录 key（兼容 API = claim + confirm 组合，幂等）。"""
        key = self.claim(event)
        if key is None:
            return stable_event_key(event)
        self.confirm(event, candidate_id=candidate_id)
        return key

    def _drop_pending(self, key):
        """锁内删除该 key 的 PENDING 行并同步内存状态（等效 release）。"""
        rows = self._read_rows()
        before = len(rows)
        rows = [rec for rec in rows
                if not (rec.get("key") == key
                        and rec.get("status") == STATUS_PENDING)]
        if len(rows) != before:
            if rows:
                self._write_ledger(rows)
            elif os.path.exists(self._path):
                # release 后完全恢复原状（零数据残留）；进程锁内删除无 TOCTOU
                os.unlink(self._path)
        self._keys.discard(key)
        self._pending.pop(key, None)
