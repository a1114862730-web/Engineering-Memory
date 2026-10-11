"""Journal 存储：单 active JSONL segment、append + fsync、scan/load、head 重建、partial tail 恢复。

物理布局（数据目录 data_dir）：
  events.jsonl             活动 segment（JSONL，每行 = canonical_json(event)）
  journal_head.json        journal head 指针（NOT CANONICAL AUTHORITY，可重建）
  checkpoints/            checkpoint 文件 + temp 残留
  checkpoint_head.json    checkpoint head 指针（可重建）

canonical identity 不依赖文件名/offset/segment id：事件 digest 不含物理信息
（SEGMENT_ROLLING: DEFERRED，不假装支持 sealed segment）。
"""
import json
import os

from .atomic_files import replace_synced_file

from .envelope import (
    EVENT_TYPES, EVENT_SCHEMA_VERSION, PRODUCERS, REQUIRED_ENVELOPE_FIELDS,
    OPTIONAL_ENVELOPE_FIELDS, RUNTIME_COUNTER_MAX, SEQUENCE_MIN,
)
from .ids import EVT_ID_RE, SHA256_RE
from .jcs import canonical_json, jcs_sha256_hex
from .envelope import event_version
from .state_commitment import COMMITMENT_EVENT, verify_prefix

SEGMENT_FILENAME = "events.jsonl"
HEAD_FILENAME = "journal_head.json"


class JournalError(Exception):
    """Journal 层错误基类。"""


class RejectedError(JournalError):
    """写入/扫描拒绝（REJECT / REJECT_AS_DUPLICATE_HISTORY）。"""


class CorruptionError(JournalError):
    """CORRUPTION：链断裂 / 内容篡改 / committed 区域损坏。"""


class IntegrityAnomalyError(JournalError):
    """INTEGRITY_ANOMALY_HASH_COLLISION：不同 event_id 相同 event_digest。"""


def _load_json_file(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write(path, data):
    """temp 写入 + flush + fsync + os.replace（原子替换；平台限制见 durability 报告）。"""
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    replace_synced_file(tmp, path)


def _empty_head():
    return {
        "last_event_id": None,
        "last_event_digest": None,
        "last_event_sequence": 0,
        "active_segment": SEGMENT_FILENAME,
        "byte_offset": 0,
    }


class JournalStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.events_path = os.path.join(data_dir, SEGMENT_FILENAME)
        self.head_path = os.path.join(data_dir, HEAD_FILENAME)
        self._events = []       # 已加载事件（内存镜像）
        self._by_id = {}        # event_id -> event
        self._head = _empty_head()

    # ---- 属性 ----
    @property
    def events(self):
        return list(self._events)

    @property
    def head(self):
        return dict(self._head)

    @property
    def last_event(self):
        return None if not self._events else dict(self._events[-1])

    # ---- 扫描 ----
    def _scan(self):
        """扫描 segment：返回 (events, last_good_offset, partial)。partial=None 表示文件完整。"""
        events = []
        last_good = 0
        partial = None
        if not os.path.exists(self.events_path):
            return events, last_good, partial
        with open(self.events_path, "rb") as f:
            while True:
                off = f.tell()
                line = f.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    last_good = off + len(line)
                    continue
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError:
                    partial = (off, line)
                    break
                events.append(ev)
                last_good = off + len(line)
        return events, last_good, partial

    # ---- 链校验 ----
    @staticmethod
    def validate_chain(events):
        """校验事件流：字段 / digest 自洽 / sequence 严格 +1 / 链连续性 / 重复检测。

        duplicate sequence -> REJECT；duplicate event_id -> REJECT_AS_DUPLICATE_HISTORY；
        same id diff digest -> CORRUPTION；diff id same digest -> INTEGRITY_ANOMALY。
        纯函数（不访问实例状态）；SQLite Projection full rebuild 复用同一校验。
        """
        seen_ids = {}
        seen_digests = {}
        seen_seqs = set()
        for i, ev in enumerate(events):
            if not isinstance(ev, dict):
                raise CorruptionError("事件不是对象: %r" % (ev,))
            for field in REQUIRED_ENVELOPE_FIELDS:
                if field not in ev:
                    raise CorruptionError("事件 %s 缺字段 %s" % (i + 1, field))
            if not EVT_ID_RE.match(ev["event_id"]):
                raise CorruptionError("事件 event_id 格式非法: %r" % (ev["event_id"],))
            if ev["event_type"] not in EVENT_TYPES:
                raise CorruptionError("未知 event_type: %r" % (ev["event_type"],))
            if ev["producer"] not in PRODUCERS:
                raise CorruptionError("未知 producer: %r" % (ev["producer"],))
            if ev["event_schema_version"] != event_version(ev["event_type"]):
                raise CorruptionError("不支持的 event_schema_version: %r" % (ev["event_schema_version"],))
            if (not isinstance(ev["sequence_number"], int)
                    or isinstance(ev["sequence_number"], bool)
                    or not (SEQUENCE_MIN <= ev["sequence_number"] <= RUNTIME_COUNTER_MAX)):
                raise CorruptionError(
                    "sequence_number 非法（超出 runtime counter 域）: %r"
                    % (ev.get("sequence_number"),))
            if not SHA256_RE.match(ev["event_digest"]):
                raise CorruptionError("event_digest 格式非法: %r" % (ev.get("event_digest"),))
            # digest 自洽
            preimage = {k: v for k, v in ev.items() if k != "event_digest"}
            if jcs_sha256_hex(preimage) != ev["event_digest"]:
                raise CorruptionError("事件 %s event_digest 自校验失败（内容被篡改）" % (i + 1,))
            # sequence：唯一且严格 +1（重复 -> REJECT；缺口/乱序 -> CORRUPTION）
            expected = i + 1
            if ev["sequence_number"] in seen_seqs:
                raise RejectedError("duplicate sequence -> REJECT: %d" % ev["sequence_number"])
            if ev["sequence_number"] != expected:
                raise CorruptionError("sequence gap / 乱序: 期望 %d 实际 %d" % (expected, ev["sequence_number"]))
            seen_seqs.add(ev["sequence_number"])
            # duplicate event_id
            if ev["event_id"] in seen_ids:
                if seen_ids[ev["event_id"]] != ev["event_digest"]:
                    raise CorruptionError("same event_id different digest -> CORRUPTION: %s" % ev["event_id"])
                raise RejectedError("same event_id same digest -> REJECT_AS_DUPLICATE_HISTORY: %s" % ev["event_id"])
            # different event_id same digest -> INTEGRITY_ANOMALY
            if ev["event_digest"] in seen_digests:
                raise IntegrityAnomalyError(
                    "different event_id same digest -> INTEGRITY_ANOMALY_HASH_COLLISION: %s vs %s"
                    % (seen_digests[ev["event_digest"]], ev["event_id"]))
            # hash chain 连续性
            if i == 0:
                if ev["previous_event_digest"] is not None:
                    raise CorruptionError("genesis 事件 previous_event_digest 必须为 null")
            else:
                if ev["previous_event_digest"] != events[i - 1]["event_digest"]:
                    raise CorruptionError("事件 %d previous_event_digest 链断裂" % (i + 1,))
            seen_ids[ev["event_id"]] = ev["event_digest"]
            seen_digests[ev["event_digest"]] = ev["event_id"]
            if ev["event_type"] == COMMITMENT_EVENT:
                try:
                    verify_prefix(ev, events)
                except ValueError as exc:
                    raise CorruptionError(str(exc)) from exc

    # ---- head ----
    def _load_head_file(self):
        data = _load_json_file(self.head_path)
        if not isinstance(data, dict):
            return None
        required = ("last_event_id", "last_event_digest", "last_event_sequence", "active_segment", "byte_offset")
        for field in required:
            if field not in data:
                return None
        return data

    def _head_matches_chain(self, head, events):
        if not events:
            return head.get("last_event_sequence") == 0 and head.get("last_event_id") is None
        last = events[-1]
        return (head.get("last_event_sequence") == last["sequence_number"]
                and head.get("last_event_id") == last["event_id"]
                and head.get("last_event_digest") == last["event_digest"])

    def _rebuild_head_from_chain(self, events, last_good_offset):
        if not events:
            return _empty_head()
        last = events[-1]
        return {
            "last_event_id": last["event_id"],
            "last_event_digest": last["event_digest"],
            "last_event_sequence": last["sequence_number"],
            "active_segment": SEGMENT_FILENAME,
            "byte_offset": last_good_offset,
        }

    def _save_head(self, head):
        _atomic_write(self.head_path, (canonical_json(head) + "\n").encode("utf-8"))

    def _truncate_tail(self, last_good_offset):
        """截断 partial tail 到最后一个完整事件（未 committed 区域允许自动恢复）。"""
        if last_good_offset == 0:
            # 无任何完整事件：清空文件
            with open(self.events_path, "r+b") as f:
                f.truncate(0)
                f.flush()
                os.fsync(f.fileno())
            return
        with open(self.events_path, "r+b") as f:
            f.truncate(last_good_offset)
            f.flush()
            os.fsync(f.fileno())

    # ---- load ----
    def load(self, committed_event_count=None, read_only=False):
        """加载 segment + 校验链 + 重建 head + 恢复 partial tail。

        committed_event_count: 最新 checkpoint 的 event_count；用于判定 partial tail
        是否触及 committed 区域（触及 -> CORRUPTION，禁止自动恢复）。
        read_only=True：不写盘——不截断 partial tail、不落盘重建 head
        （仅内存重建；供 read-only scan/replay 与 writer 并存）。
        返回 (events, head, stats)。
        """
        events, last_good, partial = self._scan()
        if events:
            self.validate_chain(events)
        self._events = events
        self._by_id = {ev["event_id"]: ev for ev in events}

        stats = {"partial_recovered": False, "head_rebuilt": False}

        # partial tail：先判定 committed 边界
        if partial is not None:
            if committed_event_count is not None and len(events) < committed_event_count:
                raise CorruptionError(
                    "committed 区域出现 partial/缺失：checkpoint event_count=%d 但仅 %d 个完整事件"
                    % (committed_event_count, len(events)))
            if read_only:
                stats["partial_detected"] = True
            else:
                self._truncate_tail(last_good)
                stats["partial_recovered"] = True

        head = self._load_head_file()
        if head is None or not self._head_matches_chain(head, events):
            head = self._rebuild_head_from_chain(events, last_good)
            if read_only:
                stats["head_rebuilt_in_memory"] = True
            else:
                self._save_head(head)
                stats["head_rebuilt"] = True
        self._head = head
        return events, head, stats

    # ---- append ----
    def append(self, env_with_digest):
        """追加完整事件行：写 + flush + fsync -> DURABLE -> 原子更新 journal_head。"""
        line = (canonical_json(env_with_digest) + "\n").encode("utf-8")
        with open(self.events_path, "ab") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        self._events.append(env_with_digest)
        self._by_id[env_with_digest["event_id"]] = env_with_digest
        self._head = self._rebuild_head_from_chain(self._events, os.path.getsize(self.events_path))
        self._save_head(self._head)
        return env_with_digest

    def has_event(self, event_id):
        return event_id in self._by_id
