"""JournalEngine 门面：open / append_event / create_checkpoint / canonical_revision。

Append Contract（冻结）：
  validate proposed event payload
  -> read canonical journal head
  -> assign next sequence（strict +1）
  -> assign previous_event_digest
  -> construct envelope
  -> compute event_digest
  -> serialize canonical JSON line
  -> append complete line -> flush -> fsync -> event DURABLE
  -> atomically update journal_head

open 流程：checkpoints.load（分支检测）-> journal.load（链校验 + head 重建 + partial tail）
  -> journal <-> checkpoint 一致性校验（last_event_* / state_digest）-> 全量重放重建 state。

禁止自动恢复：committed corruption / ambiguous branch / checkpoint state mismatch /
hash collision anomaly（一律 STOP 抛错）。
"""
import os
from datetime import datetime, timezone

from .atomic_files import sync_directory
from .checkpoint import CheckpointStore
from .envelope import build_envelope, compute_event_digest, validate_payload as validate_envelope_payload
from .journal import JournalStore, RejectedError
from .schema_gate import SchemaGate
from .state import CanonicalState
from .writer_lock import WriterLock


def now_iso():
    """ISO-8601 UTC 时间戳（带 Z 时区，满足 common.timestamp pattern）。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class EngineError(Exception):
    """Engine 层错误基类。"""


class CheckpointMismatchError(EngineError):
    """checkpoint 与 journal 不一致（last_event_* mismatch）。"""


class StateMismatchError(EngineError):
    """checkpoint state_digest 与重建状态不一致。"""


class JournalEngine:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.journal = JournalStore(data_dir)
        self.checkpoints = CheckpointStore(data_dir)
        self._writer_lock = WriterLock(data_dir)
        self._schema_gate = SchemaGate()
        self._write_mode = False
        self._state = None
        self._opened = False
        self._open_stats = {}

    # ---- open ----
    def open(self, read_only=False):
        """加载并验证：checkpoint 链 -> journal 链 -> 一致性 -> 全量重放重建 state。

        read_only=True：只读 scan/replay——不获取 writer 锁、不写任何文件
        （不重建 head 落盘、不截断 partial tail、不清理 checkpoint temp），
        可与活动 writer 并存。read_only=False（默认）：先机械获取
        single-writer 所有权（WRITER_MODEL: SINGLE_WRITER / MECHANICAL）。
        """
        if self._write_mode and not self._opened:
            raise EngineError("Close the failed writer before reopening the journal")
        if read_only:
            if not os.path.isdir(self.data_dir):
                raise EngineError("read-only 打开失败：journal root 不存在: %s" % self.data_dir)
        else:
            os.makedirs(self.data_dir, exist_ok=True)
            self._writer_lock.acquire()
            self._write_mode = True
        try:
            latest = self.checkpoints.load(read_only=read_only)
            committed_count = None if latest is None else latest["event_count"]
            events, head, jstats = self.journal.load(
                committed_event_count=committed_count, read_only=read_only)

            if latest is not None:
                seq = latest["last_event_sequence"]
                if seq > len(events):
                    raise CheckpointMismatchError(
                        "checkpoint 引用的事件超出 journal：checkpoint seq=%d 但 journal 仅 %d 事件"
                        % (seq, len(events)))
                if seq > 0:
                    ev = events[seq - 1]
                    if latest["last_event_id"] != ev["event_id"]:
                        raise CheckpointMismatchError("checkpoint last_event_id 与 journal 不一致")
                    if latest["last_event_digest"] != ev["event_digest"]:
                        raise CheckpointMismatchError("checkpoint last_event_digest 与 journal 不一致")

            # 全量重放（deterministic rebuild）：Empty State + events（sequence 升序已由链校验保证）
            state = CanonicalState(schema_gate=self._schema_gate)
            state.enable_replay_digest_cache()
            try:
                for ev in events:
                    state.validate_payload(ev["event_type"], ev["payload"])
                    state.apply_event(ev["event_type"], ev["payload"])
            finally:
                # Always clear replay cache before final checkpoint digest check
                # and before exposing state outside open().
                state.disable_replay_digest_cache()

            if latest is not None:
                rebuilt = state.aggregate_digest()
                if rebuilt != latest["state_digest"]:
                    raise StateMismatchError(
                        "checkpoint state_digest 与重建状态不一致：checkpoint=%s rebuilt=%s"
                        % (latest["state_digest"], rebuilt))
        except BaseException:
            if self._write_mode:
                self._writer_lock.release()
                self._write_mode = False
            raise

        self._state = state
        self._opened = True
        self._write_mode = not read_only
        self._open_stats = {"events": len(events), "checkpointed_events": committed_count or 0}
        return self._open_stats

    def close(self):
        """释放 writer 所有权（幂等；read-only 打开则无操作）。"""
        if self._write_mode:
            self._writer_lock.release()
            self._write_mode = False

    # ---- 查询 ----
    @property
    def state(self):
        return self._state

    @property
    def head(self):
        return self.journal.head

    @property
    def last_event(self):
        return self.journal.last_event

    def canonical_revision(self):
        return self.checkpoints.canonical_revision()

    # ---- append ----
    def append_event(self, event_id, event_type, payload, producer,
                     occurred_at=None, actor=None, recorded_at=None):
        """一次原子 journal mutation（one event = one atomic journal mutation）。"""
        if event_type == "STATE_COMMITMENT":
            raise EngineError("COMMITMENT_REQUIRES_INDEPENDENT_REPLAY_PUBLISHER")
        if not self._opened:
            raise EngineError("engine 未 open")
        if not self._write_mode:
            raise EngineError("engine 以 read-only 打开，禁止 append")
        # 1. validate proposed event payload（结构 + 状态语义 + G1 full schema gate，均不修改状态）
        validate_envelope_payload(event_type, payload)
        self._state.validate_payload(event_type, payload)
        if self.journal.has_event(event_id):
            raise RejectedError("duplicate event_id -> REJECT: %s" % event_id)
        # 2-4. head / sequence / previous digest
        seq = self._head_next_sequence()
        prev = self.journal.head["last_event_digest"]
        # 5-6. envelope + digest
        env = build_envelope(
            event_id=event_id, event_type=event_type, sequence_number=seq,
            payload=payload, producer=producer,
            previous_event_digest=prev,
            recorded_at=recorded_at or now_iso(),
            occurred_at=occurred_at, actor=actor,
        )
        env["event_digest"] = compute_event_digest(env)
        # 7-11. serialize -> append -> flush -> fsync -> durable -> 原子更新 head
        self._append_to_journal(env)
        # 12. 内存状态推进
        self._state.apply_event(event_type, payload)
        return dict(env)

    def _head_next_sequence(self):
        return self.journal.head["last_event_sequence"] + 1

    def _append_to_journal(self, event):
        try:
            self.journal.append(event)
        except OSError:
            # The event may already be on disk while _state still precedes it.
            # Preserve lock ownership until the caller has recorded the failure
            # and closed, then require a fresh verified open.
            self._opened = False
            self._state = None
            raise

    # ---- checkpoint ----
    def create_checkpoint(self):
        """在事务边界无关的任意事件边界创建 checkpoint（本包无 multi-event transaction）。"""
        if not self._opened:
            raise EngineError("engine 未 open")
        if not self._write_mode:
            raise EngineError("engine 以 read-only 打开，禁止创建 checkpoint")
        proven_digest = None
        if getattr(self, "_state_commitment_on_checkpoint", False):
            commitment = self.publish_state_commitment()
            if isinstance(commitment, dict):
                proven_digest = (commitment.get("payload") or {}).get("state_digest")
        return self.checkpoints.create(
            state_digest=(proven_digest if proven_digest is not None else self._state.aggregate_digest()),
            journal_head=self.journal.head,
            now_iso=now_iso(),
            event_schema_version=("0.2" if any(event["event_type"] == "STATE_COMMITMENT"
                                              for event in self.journal.events) else "0.1"),
        )

    def publish_state_commitment(self):
        """Prove fresh Journal bytes under the existing lock; never trust _state.

        Publication is opt-in and exceptional proof work. Repeated publication
        at an unchanged proof tip is idempotent. No checkpoint/SQLite input is
        used to establish a first proof. Later publication may reuse engine-local
        bytes only after checking their digest against a proof in fresh Journal
        bytes, then semantically replay the suffix. A bad caller is rejected.
        """
        from .ids import new_event_id
        from .state_commitment import (COMMITMENT_EVENT, COMMITMENT_EVENT_VERSION,
                                       PROOF_VERSION, scope_digest, snapshot,
                                       restore_proven_snapshot)
        if not self._opened or not self._write_mode or not self._writer_lock.held:
            raise EngineError("COMMITMENT_WRITER_LOCK_REQUIRED")
        fresh = JournalStore(self.data_dir)
        events, head, stats = fresh.load(read_only=True)
        if stats.get("partial_detected"):
            raise EngineError("COMMITMENT_PARTIAL_JOURNAL")
        if (head["last_event_digest"] != self.head["last_event_digest"]
                or len(events) != self.head["last_event_sequence"]):
            raise EngineError("COMMITMENT_WRITER_GENERATION_DRIFT")
        verified, sequence = CanonicalState(schema_gate=self._schema_gate), 0
        base = getattr(self, "_commitment_base", None)
        if base is not None:
            try:
                verified, sequence = restore_proven_snapshot(
                    base, events, self._schema_gate, keep_replay_digests=True)
            except (ValueError, TypeError, KeyError):
                # Cache bytes never establish authority; a rejected base only
                # makes proof generation fall back to fresh semantic replay.
                verified, sequence = CanonicalState(schema_gate=self._schema_gate), 0
        if verified._replay_digests is None:
            verified.enable_replay_digest_cache()
        try:
            for event in events[sequence:]:
                verified.validate_payload(event["event_type"], event["payload"])
                verified.apply_event(event["event_type"], event["payload"])
            digest = verified.aggregate_digest()
        finally:
            verified.disable_replay_digest_cache()
        # Exact structural equality on every entity proves caller _state is
        # bit-for-bit identical to Journal-derived `verified`, avoiding a
        # redundant O(N) JCS aggregate_digest recomputation on self._state.
        if (set(verified.entity_ids()) != set(self._state.entity_ids())
                or any(verified._entities.get(key) != self._state._entities.get(key)
                       for key in verified.entity_ids())):
            raise StateMismatchError("COMMITMENT_CALLER_STATE_NOT_JOURNAL_DERIVED")
        if not events:
            return None
        if events[-1]["event_type"] == COMMITMENT_EVENT:
            self._commitment_base = snapshot(verified, len(events), _trusted_canonical_json=True)
            return dict(events[-1])
        payload = {"proof_version": PROOF_VERSION, "prefix_sequence": len(events),
                   "prefix_event_digest": events[-1]["event_digest"],
                   "genesis_event_digest": events[0]["event_digest"],
                   "state_digest": digest, "scope_digest": scope_digest(verified)}
        event = build_envelope(new_event_id(), COMMITMENT_EVENT, len(events) + 1,
            payload, "SYSTEM", head["last_event_digest"], now_iso(),
            event_schema_version=COMMITMENT_EVENT_VERSION)
        event["event_digest"] = compute_event_digest(event)
        # Replace a possibly stale in-memory Journal mirror with the fresh scan.
        self.journal = fresh
        self._append_to_journal(event)
        self._commitment_base = snapshot(verified, len(events) + 1, _trusted_canonical_json=True)
        return dict(event)

    # ---- 平台耐久性事实（如实报告，不冒充 power-loss durable）----
    def durability_report(self):
        import sys
        report = {
            "fsync": "file-level flush + os.fsync applied on every append / head / checkpoint write",
            "atomic_rename": "os.replace used for all head and checkpoint files",
            "directory_fsync": "NOT_AVAILABLE_ON_THIS_PLATFORM",
            "platform": sys.platform,
            "power_loss_durability": "BEST_EFFORT_NOT_PROVEN",
        }
        try:
            if sync_directory(self.data_dir):
                report["directory_fsync"] = "AVAILABLE"
        except OSError as exc:
            report["directory_fsync"] = "CHECK_FAILED"
            report["directory_fsync_errno"] = exc.errno
        return report
