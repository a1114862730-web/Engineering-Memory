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
from copy import deepcopy
from functools import lru_cache
import atexit
import ctypes
import json
import os
import stat
import threading

from .atomic_files import replace_synced_file, sync_directory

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


# The only cached inputs are immutable bytes from the current physical read
# and scalar preimages of pure JCS calculations. Directory membership, record
# rules, branch resolution and the durable head are always checked anew.
_RECORD_CACHE_ENTRIES = 4096
_RECORD_CACHE_BYTES = 2048


def _compact_fields(record):
    if type(record) is not dict:
        return False
    # bool and int compare equal in Python while their JCS encodings differ.
    return all(type(v) is str or type(v) is int or v is None for v in record.values())


@lru_cache(maxsize=_RECORD_CACHE_ENTRIES)
def _decoded_fields(raw):
    record = json.loads(raw.decode("utf-8"))
    if _compact_fields(record):
        return tuple(record.items())
    return None


@lru_cache(maxsize=_RECORD_CACHE_ENTRIES)
def _scalar_digest(fields):
    return jcs_sha256_hex(dict(fields))


def _copy_decoded_json(value):
    """Detach mutable containers from decoded JSON trees; leaves are immutable."""
    if type(value) is dict:
        return {k: _copy_decoded_json(v) for k, v in value.items()}
    if type(value) is list:
        return [_copy_decoded_json(v) for v in value]
    return value


_cp_watcher_lock = threading.Lock()
_cp_watcher_cache = {}
_cp_watcher_max = 8
_cp_watcher_min_count = 64
_cp_kernel32 = None
_cp_invalid_handle = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
_cp_notify_all = 0x00000001 | 0x00000002 | 0x00000004 | 0x00000008 | 0x00000010 | 0x00000100
_cp_wait_timeout = 0x00000102


def _cp_win32():
    global _cp_kernel32
    if _cp_kernel32 is None and os.name == "nt":
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.FindFirstChangeNotificationW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL, wintypes.DWORD]
        k.FindFirstChangeNotificationW.restype = wintypes.HANDLE
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.FindCloseChangeNotification.argtypes = [wintypes.HANDLE]
        k.FindCloseChangeNotification.restype = wintypes.BOOL
        _cp_kernel32 = k
    return _cp_kernel32


def _cp_close_handle(handle):
    if handle is None:
        return
    k = _cp_win32()
    if k is not None:
        try:
            k.FindCloseChangeNotification(handle)
        except Exception:
            pass


def _cp_open_watcher(dir_path):
    k = _cp_win32()
    if k is None:
        return None
    try:
        handle = k.FindFirstChangeNotificationW(str(dir_path), False, _cp_notify_all)
    except Exception:
        return None
    if not handle or int(handle) == _cp_invalid_handle:
        return None
    return handle


def _cp_dir_identity(dir_path):
    try:
        info = os.lstat(dir_path)
    except OSError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    if getattr(info, "st_file_attributes", 0) & 0x400:
        return None
    return (info.st_dev, info.st_ino)


def release_checkpoint_watchers(canonical_root=None):
    """Close Windows change notifications for one canonical root, or all on exit."""
    with _cp_watcher_lock:
        if canonical_root is None:
            entries = list(_cp_watcher_cache.values())
            _cp_watcher_cache.clear()
        else:
            directory = os.path.join(canonical_root, CHECKPOINT_DIR)
            key = os.path.normcase(os.path.abspath(directory))
            entry = _cp_watcher_cache.pop(key, None)
            entries = [entry] if entry is not None else []
    for entry in entries:
        _cp_close_handle(entry.get("handle"))


atexit.register(release_checkpoint_watchers)


def _atomic_write(path, data):
    tmp = path + ".tmp-" + str(os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    replace_synced_file(tmp, path)


def _is_checkpoint_temp(name):
    record, separator, pid = name.partition(".json.tmp-")
    return (bool(separator) and record.startswith("checkpoint-")
            and CHK_ID_RE.fullmatch(record.removeprefix("checkpoint-")) is not None
            and pid.isascii() and pid.isdecimal() and not pid.startswith("0"))


class CheckpointStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.dir_path = os.path.join(data_dir, CHECKPOINT_DIR)
        self.head_path = os.path.join(data_dir, HEAD_FILENAME)
        self._all = {}       # checkpoint_digest -> record
        self._latest = None
        self._record_write_uncertain = False

    def empty_for_reopen(self):
        """Drop loaded records without losing a pending directory-sync check."""
        store = CheckpointStore(self.data_dir)
        store._record_write_uncertain = self._record_write_uncertain
        return store

    @property
    def latest(self):
        return deepcopy(self._latest)

    @property
    def all_checkpoints(self):
        return [deepcopy(cp) for cp in self._all.values()]

    def get_by_digest(self, digest):
        """Return a detached record from this store's loaded checkpoint chain."""
        return deepcopy(self._all.get(digest))

    def checkpoint_sequences(self):
        """Return immutable mapping of canonical_revision -> last_event_sequence."""
        return {
            "journal:" + cp["checkpoint_digest"]: cp["last_event_sequence"]
            for cp in self._all.values()
        }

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
        if record["event_count"] != record["last_event_sequence"]:
            raise CorruptionError("Checkpoint count differs from last sequence")
        preimage = {k: v for k, v in record.items() if k != "checkpoint_digest"}
        if _compact_fields(preimage) and sum(
                len(k) + (len(v) if type(v) is str else 1) for k, v in preimage.items()
        ) <= _RECORD_CACHE_BYTES and all(
                type(v) is not int or v.bit_length() <= 53 for v in preimage.values()):
            recomputed = _scalar_digest(tuple(preimage.items()))
        else:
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
        dir_key = os.path.normcase(os.path.abspath(self.dir_path))
        dir_id = _cp_dir_identity(self.dir_path)
        k32 = _cp_win32()
        if k32 is not None and dir_id is not None:
            hit_entry = None
            stale_handle = None
            with _cp_watcher_lock:
                entry = _cp_watcher_cache.get(dir_key)
                if entry is not None:
                    if (entry["dir_id"] == dir_id
                            and k32.WaitForSingleObject(entry["handle"], 0) == _cp_wait_timeout):
                        hit_entry = entry
                    else:
                        if _cp_watcher_cache.get(dir_key) is entry:
                            _cp_watcher_cache.pop(dir_key, None)
                            stale_handle = entry["handle"]
            if stale_handle is not None:
                _cp_close_handle(stale_handle)
            if hit_entry is not None:
                self._all = {d: _copy_decoded_json(rec) for d, rec in hit_entry["all"].items()}
                self._latest = self._all.get(hit_entry["latest_digest"])
                if read_only:
                    return self.latest
                head = self._load_head_file()
                if self._latest is None:
                    if head is not None:
                        self._save_head(None)
                elif head is None or head.get("checkpoint_digest") != self._latest["checkpoint_digest"]:
                    self._save_head({
                        "checkpoint_id": self._latest["checkpoint_id"],
                        "checkpoint_digest": self._latest["checkpoint_digest"],
                    })
                return self.latest
        watch_handle = _cp_open_watcher(self.dir_path) if (k32 is not None and dir_id is not None) else None
        saw_tmp = False
        try:
            for name in os.listdir(self.dir_path):
                path = os.path.join(self.dir_path, name)
                if _is_checkpoint_temp(name):
                    saw_tmp = True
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
                    with open(path, "rb") as f:
                        raw = f.read()
                    fields = _decoded_fields(raw) if len(raw) <= _RECORD_CACHE_BYTES else None
                    record = dict(fields) if fields is not None else json.loads(raw.decode("utf-8"))
                except (OSError, json.JSONDecodeError):
                    raise CorruptionError("checkpoint 文件损坏: %s" % name)
                self.verify_record(record)
                self._all[record["checkpoint_digest"]] = record
            self._latest = self._resolve_chain()
        except BaseException:
            _cp_close_handle(watch_handle)
            raise
        if (watch_handle is not None and not saw_tmp
                and len(self._all) >= _cp_watcher_min_count
                and self._latest is not None):
            after_id = _cp_dir_identity(self.dir_path)
            if after_id == dir_id:
                snapshot_all = {d: _copy_decoded_json(rec) for d, rec in self._all.items()}
                latest_digest = self._latest["checkpoint_digest"]
                old_handles = []
                installed = False
                with _cp_watcher_lock:
                    if k32.WaitForSingleObject(watch_handle, 0) == _cp_wait_timeout:
                        old = _cp_watcher_cache.pop(dir_key, None)
                        if old is not None:
                            old_handles.append(old["handle"])
                        while len(_cp_watcher_cache) >= _cp_watcher_max:
                            _, evicted = _cp_watcher_cache.popitem()
                            old_handles.append(evicted["handle"])
                        _cp_watcher_cache[dir_key] = {
                            "handle": watch_handle,
                            "dir_id": dir_id,
                            "all": snapshot_all,
                            "latest_digest": latest_digest,
                        }
                        installed = True
                for h in old_handles:
                    _cp_close_handle(h)
                if not installed:
                    _cp_close_handle(watch_handle)
            else:
                _cp_close_handle(watch_handle)
        else:
            _cp_close_handle(watch_handle)
        if read_only:
            return self.latest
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
        return self.latest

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
        if self._record_write_uncertain:
            # A previous rename may have succeeded before its directory sync
            # failed. Resolve the physical chain before choosing another parent.
            sync_directory(self.dir_path)
            self.load(read_only=True)
            self._record_write_uncertain = False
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
        if self._latest is None:
            # The first record must survive independently of checkpoint_head.
            sync_directory(self.data_dir)
        target = os.path.join(self.dir_path, "checkpoint-%s.json" % record["checkpoint_id"])
        try:
            _atomic_write(target, (canonical_json(record) + "\n").encode("utf-8"))
        except OSError:
            self._record_write_uncertain = True
            raise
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
