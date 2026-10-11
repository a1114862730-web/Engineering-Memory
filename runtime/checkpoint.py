"""Checkpoint Runtime：创建 / digest / checkpoint_head / 分支检测。

checkpoint_record（Stage-1 Final Correction 后）：
  checkpoint_id / created_at / schema_version / event_schema_version /
  previous_checkpoint_digest / last_event_id / last_event_digest /
  last_event_sequence / event_count / state_digest / stream_id / checkpoint_digest
checkpoint_digest = SHA-256( JCS( record 去除 checkpoint_digest 自身 ) )
canonical_revision = "journal:" + checkpoint_digest（纯派生，不存 record）

Commit 流程：temp 写 -> fsync -> 原子 rename -> durable checkpoint exists
           -> 原子更新 checkpoint_head（head 不是 authority，可从 checkpoint 链重建）
分支策略：单链；一个 parent 两个合法后继 -> AMBIGUOUS_CHECKPOINT_BRANCH（禁止选最长/最新）。
"""
import json
import os

from .atomic_files import replace_synced_file

from .ids import CHK_ID_RE, new_checkpoint_id
from .envelope import COUNTER_MIN, RUNTIME_COUNTER_MAX
from .jcs import canonical_json, jcs_sha256_hex

CHECKPOINT_DIR = "checkpoints"
HEAD_FILENAME = "checkpoint_head.json"

STREAM_ID = "canonical-main"
SCHEMA_VERSION = "0.1"
EVENT_SCHEMA_VERSION = "0.1"

REQUIRED_CHECKPOINT_FIELDS = (
    "checkpoint_id", "created_at", "schema_version", "event_schema_version",
    "previous_checkpoint_digest", "last_event_id", "last_event_digest",
    "last_event_sequence", "event_count", "state_digest", "stream_id", "checkpoint_digest",
)


class CheckpointError(Exception):
    """Checkpoint 层错误基类。"""


class AmbiguousBranchError(CheckpointError):
    """AMBIGUOUS_CHECKPOINT_BRANCH：出现竞争合法后继，必须 HUMAN_RULING_REQUIRED。"""


class CorruptionError(CheckpointError):
    """Checkpoint 文件损坏 / 链断裂。"""


def _atomic_write(path, data):
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    replace_synced_file(tmp, path)


class CheckpointStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.dir_path = os.path.join(data_dir, CHECKPOINT_DIR)
        self.head_path = os.path.join(data_dir, HEAD_FILENAME)
        self._all = {}       # checkpoint_digest -> record
        self._latest = None

    @property
    def latest(self):
        return None if self._latest is None else dict(self._latest)

    @property
    def all_checkpoints(self):
        return [dict(cp) for cp in self._all.values()]

    # ---- 校验 ----
    def verify_record(self, record):
        """record 必须字段齐全且 digest 自洽。"""
        if not isinstance(record, dict):
            raise CorruptionError("checkpoint 不是对象")
        for field in REQUIRED_CHECKPOINT_FIELDS:
            if field not in record:
                raise CorruptionError("checkpoint 缺字段: %s" % field)
        if not CHK_ID_RE.match(record["checkpoint_id"]):
            raise CorruptionError("checkpoint_id 格式非法: %r" % (record["checkpoint_id"],))
        # G2: runtime counters 边界（event_count / last_event_sequence: [0, max]）
        for field in ("event_count", "last_event_sequence"):
            v = record[field]
            if (not isinstance(v, int) or isinstance(v, bool)
                    or not (COUNTER_MIN <= v <= RUNTIME_COUNTER_MAX)):
                raise CorruptionError(
                    "checkpoint %s 非法（超出 runtime counter 域）: %r" % (field, v))
        preimage = {k: v for k, v in record.items() if k != "checkpoint_digest"}
        recomputed = jcs_sha256_hex(preimage)
        if recomputed != record["checkpoint_digest"]:
            raise CorruptionError(
                "checkpoint %s digest 自校验失败（内容被篡改）" % record["checkpoint_id"])

    # ---- load ----
    def load(self, read_only=False):
        """扫描 checkpoint 目录：清理 temp 残留；digest 校验；链完整性；分支检测；重建 head。

        read_only=True：不写盘——不清理 temp、不重建 head 文件（仅内存链解析）；
        供 read-only scan/replay 与 writer 并存。
        """
        self._all = {}
        self._latest = None
        if not os.path.isdir(self.dir_path):
            if read_only:
                return None
            os.makedirs(self.dir_path, exist_ok=True)
            return None
        for name in os.listdir(self.dir_path):
            path = os.path.join(self.dir_path, name)
            if ".tmp" in name:
                # partial checkpoint（*.tmp-<pid> 残留）：从未 rename 成功 -> 未提交，允许清理
                if not read_only:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                continue
            if not name.endswith(".json"):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    record = json.load(f)
            except (OSError, json.JSONDecodeError):
                raise CorruptionError("checkpoint 文件损坏: %s" % name)
            self.verify_record(record)
            self._all[record["checkpoint_digest"]] = record
        self._latest = self._resolve_chain()
        if read_only:
            return self._latest
        # checkpoint_head：不是 authority，只作快速入口；stale/missing -> 重建
        head = self._load_head_file()
        if self._latest is None:
            if head is not None:
                self._save_head(None)
        elif head is None or head.get("checkpoint_digest") != self._latest["checkpoint_digest"]:
            self._save_head({
                "checkpoint_id": self._latest["checkpoint_id"],
                "checkpoint_digest": self._latest["checkpoint_digest"],
            })
        return self._latest

    def _resolve_chain(self):
        """单链解析：previous 链连续；parent 至多一个子；末端唯一。"""
        children = {}
        for digest, record in self._all.items():
            prev = record.get("previous_checkpoint_digest")
            if prev is not None:
                if prev not in self._all:
                    raise CorruptionError("checkpoint 链断裂：%s 的前驱 %s 缺失" % (record["checkpoint_id"], prev))
                children.setdefault(prev, []).append(digest)
        for prev, kids in children.items():
            if len(kids) > 1:
                raise AmbiguousBranchError(
                    "AMBIGUOUS_CHECKPOINT_BRANCH: checkpoint %s 存在 %d 个竞争合法后继 %s"
                    % (prev, len(kids), [self._all[k]["checkpoint_id"] for k in kids]))
        tips = [d for d, cp in self._all.items() if d not in children]
        if len(tips) > 1:
            raise AmbiguousBranchError(
                "AMBIGUOUS_CHECKPOINT_BRANCH: 检测到 %d 个链末端 %s"
                % (len(tips), [self._all[t]["checkpoint_id"] for t in tips]))
        if not tips:
            return None
        return self._all[tips[0]]

    def _load_head_file(self):
        try:
            with open(self.head_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or "checkpoint_digest" not in data:
            return None
        return data

    def _save_head(self, head):
        if head is None:
            _atomic_write(self.head_path, b"null\n")
        else:
            _atomic_write(self.head_path, (canonical_json(head) + "\n").encode("utf-8"))

    # ---- create ----
    def create(self, state_digest, journal_head, now_iso, event_schema_version=EVENT_SCHEMA_VERSION):
        """创建 checkpoint：构造 record -> 计算 digest -> temp + fsync + rename -> 更新 head。"""
        record = {
            "checkpoint_id": new_checkpoint_id(),
            "created_at": now_iso,
            "schema_version": SCHEMA_VERSION,
            "event_schema_version": event_schema_version,
            "previous_checkpoint_digest": (self._latest["checkpoint_digest"]
                                           if self._latest is not None else None),
            "last_event_id": journal_head["last_event_id"],
            "last_event_digest": journal_head["last_event_digest"],
            "last_event_sequence": journal_head["last_event_sequence"],
            "event_count": journal_head["last_event_sequence"],
            "state_digest": state_digest,
            "stream_id": STREAM_ID,
        }
        record["checkpoint_digest"] = jcs_sha256_hex(
            {k: v for k, v in record.items() if k != "checkpoint_digest"})
        os.makedirs(self.dir_path, exist_ok=True)
        target = os.path.join(self.dir_path, "checkpoint-%s.json" % record["checkpoint_id"])
        _atomic_write(target, (canonical_json(record) + "\n").encode("utf-8"))
        self._all[record["checkpoint_digest"]] = record
        self._latest = record
        self._save_head({
            "checkpoint_id": record["checkpoint_id"],
            "checkpoint_digest": record["checkpoint_digest"],
        })
        return dict(record)

    def canonical_revision(self):
        """canonical_revision = "journal:" + checkpoint_digest（纯派生）。"""
        if self._latest is None:
            return None
        return "journal:" + self._latest["checkpoint_digest"]
