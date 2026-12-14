"""Canonical 只读会话管理：Engine / SQLite Projection / FTS5 的 read-only 访问。

全部 Recall / Health / Explorer 查询一律 read-only：
- engine.open(read_only=True)：不获取 writer 锁、不写任何文件（journal head
  重建、partial tail 截断全部跳过）——与活动 writer（ingestion 管道）并存；
- projection / fts 只调用查询方法，绝不 apply/bind/rebuild（下游推进只由
  ingestion 管道在 approve 后执行）。

Read-only 会话退出自动 close（with 语句），保证 Windows 下 SQLite 句柄释放。
"""
import json
import hashlib
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from runtime.checkpoint import CheckpointStore
from runtime.segments import journal_files
from runtime.engine import JournalEngine, EngineError
from runtime.fts5_discovery import Fts5DiscoveryIndex, DEFAULT_FTS_FILENAME
from runtime.sqlite_projection import (
    SQLiteProjection, DEFAULT_DB_FILENAME, _unsafe_sidecar_state, _full_db_wal_signature,
)
from ingestion.projection_restore import open_canonical, restore_enabled, _METRICS as _RESTORE_METRICS


_REQUEST_READ = ContextVar("bootstrap_verified_read", default=None)


def _task_identity():
    import asyncio
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


class CanonicalReadConflict(EngineError):
    """The sources changed while a verified Bootstrap view was in use."""


class CanonicalProjectionStaleError(EngineError):
    """投影与 journal 不同代：返回的实体会被贴上更新的版本标签（RC-13）。

    这是**读侧 fail-closed**：不允许"旧数据 + 新标签"。需要历史/陈旧读取时，
    必须走显式来源（例如 Journal 重放或 bootstrap 的既有关卡），不得静默返回。
    """

    #: 稳定错误码：客户端可用它区分"投影落后"与"投影内容不可信"。
    code = "CANONICAL_PROJECTION_NOT_CURRENT"
    status = "ERROR"

    def __init__(self, message, *, detail=None):
        super().__init__(message)
        self.detail = detail or {}


# 读门状态：投影可用性的四态，供调用方决策与诊断使用。
READ_GATE_OK = "OK"
READ_GATE_STALE = "STALE_PROJECTION"
READ_GATE_ABSENT = "NO_PROJECTION"
READ_GATE_INTEGRITY = "PROJECTION_INTEGRITY_FAILED"


#: 全文件字节级 SHA-256 见证的只读快照缓存（仅对 >= 256 KB 生产级库生效）。
#: 每次命中前对 events.jsonl / journal_head.json / checkpoint_head.json /
#: canonical_projection.sqlite3 / -wal 全量字节做 SHA-256 核对，任何单比特变化
#: 立即失效回退完整验证路径，绝不降低篡改覆盖率。
_READONLY_CANONICAL_CACHE = {}
_READONLY_CANONICAL_CACHE_LOCK = threading.RLock()
_READONLY_CANONICAL_CACHE_MAX = 4
_READONLY_CACHE_MIN_BYTES = 256 * 1024


def _file_sha256_or_none(path):
    try:
        with open(path, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest()
    except FileNotFoundError:
        return None


def _readonly_byte_witness(data_dir):
    root = Path(data_dir).resolve()
    events_path = root / "events.jsonl"
    # The process-wide witness only covers a single physical journal.
    if os.path.lexists(root / "journal-layout.json") or events_path.is_dir():
        return None
    db_path = root / DEFAULT_DB_FILENAME
    try:
        if events_path.stat().st_size < _READONLY_CACHE_MIN_BYTES:
            return None
        if not db_path.is_file():
            return None
    except OSError:
        return None
    kind, _ = _unsafe_sidecar_state(db_path)
    if kind != "safe":
        return None
    wal_path = Path(str(db_path) + "-wal")
    wal_digest = None
    try:
        if wal_path.is_file() and wal_path.stat().st_size > 0:
            wal_digest = _file_sha256_or_none(wal_path)
    except OSError:
        return None
    events_digest = _file_sha256_or_none(events_path)
    jhead_digest = _file_sha256_or_none(root / "journal_head.json")
    cphead_digest = _file_sha256_or_none(root / "checkpoint_head.json")
    db_digest = _file_sha256_or_none(db_path)
    if events_digest is None or db_digest is None:
        return None
    return (
        str(root),
        events_digest,
        jhead_digest,
        cphead_digest,
        db_digest,
        wal_digest,
        bool(restore_enabled()),
    )


class _RequestRead:
    def __init__(self, data_dir, project_id, actor_id, extra_paths, metadata_paths):
        self.data_dir = Path(data_dir).resolve()
        self.project_id = project_id
        self.actor_id = actor_id
        self.extra_paths = tuple(Path(p) for p in extra_paths)
        self.metadata_paths = tuple(Path(p) for p in metadata_paths)
        self.thread = threading.get_ident()
        self.task = _task_identity()
        self.active = True
        self.session = None
        self.generation = None
        self.state_digest = None

    def _generation(self, *, opening=False):
        # These are invalidation witnesses, NEVER proof of authority. The first
        # open still performs all existing Journal/checkpoint/restore checks.
        parts = journal_files(self.data_dir)
        if opening and parts[0].parent == self.data_dir / "events.jsonl":
            # The verified segmented open supplies the hashes from the exact
            # bytes it decoded. Bind these slots before lending the view.
            content = [(str(p), None) for p in parts]
        elif len(parts) >= 4:
            # Re-read every byte independently on exit. Limit both outstanding
            # futures and open handles, even with many small historical files.
            content = []
            with ThreadPoolExecutor(max_workers=3) as pool:
                for offset in range(0, len(parts), 12):
                    batch = parts[offset:offset + 12]
                    content.extend(zip(map(str, batch), pool.map(_file_sha256_or_none, batch)))
        else:
            content = [(str(p), _file_sha256_or_none(p)) for p in parts]
        paths = []
        paths.extend(self.data_dir / name for name in (
            "journal-layout.json", "journal_head.json", "checkpoint_head.json"))
        paths.extend(self.extra_paths)
        content.extend((str(path), _file_sha256_or_none(path)) for path in paths)
        checkpoints = []
        cp_dir = self.data_dir / "checkpoints"
        if cp_dir.is_dir():
            with os.scandir(cp_dir) as entries:
                cp_entries = sorted(
                    (e for e in entries if e.name.endswith(".json")),
                    key=lambda e: e.name)
                for entry in cp_entries:
                    st = entry.stat()
                    checkpoints.append((entry.name, st.st_size, st.st_mtime_ns,
                                        st.st_ctime_ns))
        databases = []
        for path in sorted(self.data_dir.glob("*.sqlite3*")):
            # SQLite readers may update the shared-memory reader table. WAL
            # and main DB generation changes invalidate the read; SHM does not.
            if path.name.endswith("-shm"):
                continue
            stat = path.stat()
            if path.name.endswith("-wal") and stat.st_size == 0:
                # A read-only SQLite open may allocate an empty WAL companion.
                # Empty and absent both contain no new committed frames.
                continue
            databases.append((path.name, stat.st_size, stat.st_mtime_ns,
                              stat.st_ctime_ns))
        metadata = []
        for path in self.metadata_paths:
            try:
                stat = path.stat()
                metadata.append((str(path), stat.st_ino, stat.st_size,
                                 stat.st_mtime_ns, stat.st_ctime_ns))
            except FileNotFoundError:
                metadata.append((str(path), None))
        return content, checkpoints, databases, metadata

    def matches(self, data_dir):
        return (self.active and self.thread == threading.get_ident()
                and self.task is _task_identity()
                and self.data_dir == Path(data_dir).resolve())

    @staticmethod
    def _check_database(store, opened):
        if store._conn is None:
            return
        # File metadata alone cannot detect an equal-size rewrite on Windows.
        # Ignore only the identity of an absent/empty WAL, never committed bytes.
        current = _full_db_wal_signature(store.db_path)
        if (opened is None or current is None or opened[:4] != current[:4]
                or (opened[2] is not None and opened[4] != current[4])):
            raise CanonicalReadConflict("CANONICAL_REVISION_MISMATCH")

    def check_current(self):
        if self.generation is None:
            return
        projection, index = self.session.projection, self.session.fts
        self._check_database(projection, projection._ro_pin_signature)
        self._check_database(index, index._ro_marker)
        if self._generation() != self.generation:
            raise CanonicalReadConflict("CANONICAL_REVISION_MISMATCH")

    def borrow(self, tokenizer):
        if self.session is None:
            generation = self._generation(opening=True)
            session = CanonicalSession(self.data_dir, tokenizer, _owned=True)
            try:
                session.open()
                content = generation[0]
                if Path(content[0][0]).parent == self.data_dir / "events.jsonl":
                    segments = session._engine.journal._segments
                    if segments is None:
                        raise CanonicalReadConflict("CANONICAL_REVISION_MISMATCH")
                    n = len(segments.files)
                    marker = self.data_dir / "journal-layout.json"
                    if ([str(p) for p in segments.files] != [p for p, _ in content[:n]]
                            or len(segments.scanned_sealed) != n - 1
                            or content[n] != (str(marker), hashlib.sha256(segments._marker()).digest())):
                        raise CanonicalReadConflict("CANONICAL_REVISION_MISMATCH")
                    hashes = [digest for digest, _ in segments.scanned_sealed]
                    hashes.append(segments.active.digest())
                    content[:n] = list(zip(map(str, segments.files), hashes))
                self.generation = generation
                self.session = session
            except BaseException:
                session.close()
                raise
        elif self.session._tokenizer != tokenizer:
            raise CanonicalReadConflict("READ_VIEW_TOKENIZER_MISMATCH")
        return self.session

    def close(self):
        self.active = False
        try:
            if self.session is not None:
                self.session.close()
        finally:
            self.session = None
            self.generation = None
            self.state_digest = None
            self.task = None
            self.actor_id = None
            self.project_id = None
            self.extra_paths = ()
            self.metadata_paths = ()


@contextmanager
def bootstrap_read_scope(data_dir, project_id, *, actor_id=None, extra_paths=(),
                         metadata_paths=()):
    """One synchronous request owns handles; nested composition may borrow.

    An authenticated entry always creates a new view, even for the same Actor.
    Context copies on other threads and copies retained after exit cannot borrow.
    No Candidate or returned JSON objects are cached here.
    """
    parent = _REQUEST_READ.get()
    if (actor_id is None and parent is not None and parent.matches(data_dir)
            and parent.project_id == project_id):
        yield parent
        return
    view = _RequestRead(data_dir, project_id, actor_id, extra_paths, metadata_paths)
    token = _REQUEST_READ.set(view)
    try:
        yield view
        view.check_current()
    finally:
        try:
            view.close()
        finally:
            _REQUEST_READ.reset(token)


class ProjectRoomBindingError(ValueError):
    """A project must resolve to exactly one canonical ACTIVE detail Room."""


class CanonicalSession:
    """一个 read-only canonical 快照会话（engine + projection + fts）。"""

    def __init__(self, data_dir, tokenizer="trigram", *, read_only=True, _owned=False):
        if read_only is not True:
            raise ValueError("CanonicalSession is a read-only authority surface")
        self.data_dir = data_dir
        self._engine = None
        self._projection = None
        self._fts = None
        self._tokenizer = tokenizer
        self._owned = _owned
        self._borrowed = False
        self._cached_engine = False
        self._verified_witness_key = None
        self._verified_attestation = None

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self):
        view = _REQUEST_READ.get()
        if not self._owned and view is not None and view.matches(self.data_dir):
            owner = view.borrow(self._tokenizer)
            self._engine, self._projection, self._fts = (
                owner._engine, owner._projection, owner._fts)
            self._authority_digest_cache = getattr(
                owner, "_authority_digest_cache", None)
            self._verified_witness_key = owner._verified_witness_key
            self._verified_attestation = owner._verified_attestation
            self._borrowed = True
            return self
        witness_key = _readonly_byte_witness(self.data_dir)
        if witness_key is not None:
            with _READONLY_CANONICAL_CACHE_LOCK:
                cached = _READONLY_CANONICAL_CACHE.get(witness_key)
            if cached is not None:
                # The checkpoint record is durable before the head hint changes.
                # A verified tip binds every ancestor through its predecessor digest.
                checkpoints = CheckpointStore(self.data_dir)
                checkpoints.load(read_only=True)
                if checkpoints.canonical_revision() != cached["engine"].canonical_revision():
                    cached = None
            if cached is not None:
                self._engine = cached["engine"]
                self._cached_engine = True
                self._authority_digest_cache = cached["authority_digest"]
                self._verified_witness_key = witness_key
                self._verified_attestation = cached.get("attestation")
                metrics = _RESTORE_METRICS.get()
                if isinstance(metrics, list) and cached.get("restore_metric") is not None:
                    metrics.append(dict(cached["restore_metric"]))
                self._projection = SQLiteProjection(self.data_dir, read_only=True)
                self._projection.open(_skip_ro_state_restore=True)
                self._projection._ro_witness_cache = cached
                self._fts = Fts5DiscoveryIndex(
                    self.data_dir, projection=self._projection,
                    tokenizer=self._tokenizer, read_only=True,
                    projection_pinned=True)
                self._fts._ro_witness_cache = cached
                return self
        self._engine = JournalEngine(self.data_dir)
        open_stats = open_canonical(self._engine, read_only=True)
        pr = (open_stats or {}).get("projection_restore") or {}
        identity = pr.get("identity") or {}
        if (pr.get("path") == "DIRECT_RESTORE"
                and identity.get("source_canonical_revision") == self._engine.canonical_revision()):
            self._authority_digest_cache = identity.get("state_digest")
        elif pr.get("path") == "RESTORE_PLUS_TAIL":
            # open_canonical checked the final H4 after applying the tail.
            # identity still describes the old prefix, never reuse its digest.
            tip = self._engine.checkpoints.latest
            if (tip is not None and pr.get("checkpoint_id") == tip["checkpoint_id"]
                    and pr.get("canonical_revision") == self._engine.canonical_revision()
                    and tip["last_event_sequence"] == self._engine.head["last_event_sequence"]
                    and tip["last_event_digest"] == self._engine.head["last_event_digest"]):
                self._authority_digest_cache = tip["state_digest"]
        self._projection = SQLiteProjection(self.data_dir, read_only=True)
        self._projection._replay_state = self._engine.state
        self._projection.open()
        self._fts = Fts5DiscoveryIndex(self.data_dir, projection=self._projection,
                                       tokenizer=self._tokenizer, read_only=True,
                                       # 本会话把投影快照 pin 到会话结束（IR-C1-F01），
                                       # FTS 复用同一份快照而不是另开事务。
                                       projection_pinned=True)
        if witness_key is not None:
            auth_digest = self._authority_digest()
            latest_cp = self._engine.checkpoints.latest
            restore_metric = {
                "path": pr.get("path") or "DIRECT_RESTORE",
                "restore_ms": 0.0,
                "tail_replay_ms": 0.0,
                "chain_scan_ms": 0.0,
                "full_replay_ms": None,
                "tail_events_ms": 0.0,
                "final_state_validation_ms": 0.0,
                "unmeasured_value": "null means NOT_MEASURED",
                "timing_relationship": "inclusive total; tail_replay includes tail_events and final_state_validation",
                "full_replay_fallbacks": 0,
                "tail_events": 0,
                "replay_executed": 0,
                "restored_entities": pr.get("restored_entities", 0),
                "fallback_reason": pr.get("fallback_reason"),
                "checkpoint_id": (
                    pr.get("checkpoint_id")
                    or (latest_cp.get("checkpoint_id") if isinstance(latest_cp, dict) else None)
                ),
                "canonical_revision": self._engine.canonical_revision(),
                "read_only": True,
                "replay_counter_unit": "EVENTS",
                "total_ms": 0.0,
            }
            entry = {
                "engine": self._engine,
                "authority_digest": auth_digest,
                "attestation": None,
                "restore_metric": restore_metric,
                "proj_verify": None,
                "proj_state_digest": None,
                "fts_health": {},
            }
            with _READONLY_CANONICAL_CACHE_LOCK:
                if (witness_key not in _READONLY_CANONICAL_CACHE
                        and len(_READONLY_CANONICAL_CACHE) >= _READONLY_CANONICAL_CACHE_MAX):
                    _READONLY_CANONICAL_CACHE.pop(next(iter(_READONLY_CANONICAL_CACHE)))
                _READONLY_CANONICAL_CACHE[witness_key] = entry
            self._projection._ro_witness_cache = entry
            self._fts._ro_witness_cache = entry
            self._cached_engine = True
            self._verified_witness_key = witness_key
        return self

    def close(self):
        self._authority_digest_cache = None
        self._verified_attestation = None
        self._verified_witness_key = None
        if self._borrowed:
            self._engine = self._projection = self._fts = None
            self._borrowed = False
            return
        error = None
        resources = ("_fts", "_projection") if self._cached_engine else ("_fts", "_projection", "_engine")
        for attribute in resources:
            resource = getattr(self, attribute)
            try:
                if resource is not None:
                    resource.close()
            except BaseException as exc:
                if error is None:
                    error = exc
            finally:
                setattr(self, attribute, None)
        if self._cached_engine:
            self._engine = None
            self._cached_engine = False
        if error is not None:
            raise error

    # ---- 只读事实 ----
    @property
    def engine(self):
        return self._engine

    @property
    def projection(self):
        return self._projection

    @property
    def fts(self):
        return self._fts

    def canonical_revision(self):
        return self._engine.canonical_revision()

    # ---- 共用读门（RC-13 / RC-17）----
    #
    # 机制：engine 由 Journal 全量重放建立内存态，SQLite 投影是**另一条链**，由
    # ingestion 管道在 approve 之后推进。两者可以不同代——此时 CanonicalSession
    # 会把**旧投影的实体**连同**engine 的最新 revision / state_digest** 一起返回，
    # 即"旧数据 + 新标签"。本门在返回实体之前机械比对两边的**已应用事件序**。
    #
    # 设计取舍：
    #   * 只比对序列，不重新校验每个实体的 digest —— 全表校验是 O(实体数)，
    #     会把每次读都变成全量校验；内容级完整性由 health().verify() 承担。
    #   * 不做隐式 rebuild、不获取 writer lock、不重试 —— 读路径保持只读且有界。
    #   * 投影文件完全不存在时记为 ABSENT：那是"世界尚未构建投影"，与"投影落后"
    #     是不同的缺口，单独登记而不是伪装成同一类。
    def read_gate(self):
        """返回 (state, detail)。detail 含两侧序列与投影绑定身份，且不含内容。"""
        engine_seq = self._engine.head["last_event_sequence"]
        if not os.path.exists(self._projection.db_path):
            return READ_GATE_ABSENT, {
                "journal_sequence": engine_seq,
                "projection_present": False,
                "reason": "NO_PROJECTION_FILE",
            }
        meta = self._projection.metadata()
        if meta is None:
            return READ_GATE_ABSENT, {
                "journal_sequence": engine_seq,
                "projection_present": True,
                "reason": "NO_PROJECTION_METADATA_ROW",
            }
        applied = meta.get("last_applied_sequence")
        detail = {
            "journal_sequence": engine_seq,
            "projection_last_applied_sequence": applied,
            "projection_binding_revision": meta.get("source_canonical_revision"),
            "projection_binding_checkpoint_digest": meta.get("source_checkpoint_digest"),
            "canonical_revision": self.canonical_revision(),
        }
        if not isinstance(applied, int) or applied != engine_seq:
            detail["reason"] = "PROJECTION_LAGS_JOURNAL"
            return READ_GATE_STALE, detail
        # 代次一致 → 再做内容级证明（RC-17 / C1-R1）：投影行被改写、整行被删除、
        # 等数量替换，都必须被发现。**关键是必须有权威对照**——只证明派生数据
        # 自洽（逐行 digest 与自身一致）挡不住"改内容并重算该行摘要"。
        integrity = self._attest_projection(meta, engine_seq)
        detail.update(integrity)
        if not integrity["projection_content_verified"]:
            detail["reason"] = integrity["projection_content_reason"]
            return READ_GATE_INTEGRITY, detail
        return READ_GATE_OK, detail

    def projection_binding_consistency(self):
        """派生投影是否与其**自声明来源状态**一致（IR-C1-F06 的上下文层证明）。

        读门（`read_gate`）需要投影与 Journal 的**序列**相等；写侧/health 不能要求
        这一点——落后的投影正是它们要修复或报告的对象。但"落后"不等于"内容可以被
        任意改写"：`projection_metadata.state_digest` 是投影在自己声明的序列上对实体集
        算出的聚合摘要，因此把**当前行**重算一遍即可机械地判断"投影自上次应用以来是
        否被改过"。

        这条检查把两件事分开：

          * **合法落后**：行仍与 metadata 自洽（例如投影尚未 apply 到最新事件）；
          * **语义伪造**：行被改成别的状态而 metadata 未变——例如把一个 CLOSED Room
            改成 ACTIVE，从而让"需要 ACTIVE scope"的路径接受一个 Journal 里并不存在
            的 scope。

        注意它的**证明范围**：这是"派生状态未被改写"的自洽证明，不是"派生状态等于
        Journal 权威状态"的证明——后者只有 `read_gate` 的集合级对照能给出。返回结构
        明确区分 `consistent` 与 `authority_verified`，调用方不得把前者当后者用。

        只读、有界（一次 metadata 读 + 一次全表聚合，与 `state_digest()` 同阶）。
        """
        meta = self._projection.metadata()
        if meta is None:
            return {
                "consistent": False,
                "reason": "NO_PROJECTION_METADATA_ROW",
                "authority_verified": False,
                "last_applied_sequence": None,
            }
        applied = meta.get("last_applied_sequence")
        declared = meta.get("state_digest")
        try:
            observed = self._projection.state_digest()
        except Exception as exc:  # noqa: BLE001 - 拿不到投影内容即 fail-closed
            return {
                "consistent": False,
                "reason": "PROJECTION_DIGEST_UNAVAILABLE",
                "projection_error": type(exc).__name__,
                "authority_verified": False,
                "last_applied_sequence": applied,
                "declared_state_digest": declared,
                "observed_state_digest": None,
            }
        if declared is None:
            return {
                "consistent": False,
                "reason": "PROJECTION_METADATA_HAS_NO_BOUND_STATE_DIGEST",
                "authority_verified": False,
                "last_applied_sequence": applied,
                "declared_state_digest": None,
                "observed_state_digest": observed,
            }
        consistent = (declared == observed)
        return {
            "consistent": consistent,
            "reason": "OK" if consistent else "PROJECTION_CONTENT_DIVERGES_FROM_ITS_BINDING",
            "authority_verified": False,
            "last_applied_sequence": applied,
            "declared_state_digest": declared,
            "observed_state_digest": observed,
            "source_canonical_revision": meta.get("source_canonical_revision"),
        }

    def _authority_digest(self):
        """本会话权威聚合摘要，**每次会话只算一次**。

        正确性依据：`CanonicalSession` 以 read_only 打开，`engine._state` 只在
        `engine.open()` 期间被赋值（`runtime/engine.py:113`），此后本会话不会再
        `apply_event`。因此该摘要在本会话内是**冻结值**，缓存它不引入失效风险，
        而省下每次读约 57 ms（828 实体）的重复聚合。
        """
        cached = getattr(self, "_authority_digest_cache", None)
        if cached is None:
            cached = self._engine.state.aggregate_digest()
            self._authority_digest_cache = cached
        return cached

    def _attest_projection(self, meta, engine_seq):
        """对**确定的投影可见快照**做集合+内容证明，并与权威状态对照。

        证明内容（不可缩减）：
          1. 投影可见实体集合的聚合摘要 == Journal 重建出的权威聚合摘要。
             这一步同时覆盖**内容被改**、**整行被删**、**等数量替换**、
             **多出不属于权威状态的行**——独立复核与本轮复现都证实，逐行自洽
             证明挡不住后两者中除"插入"之外的情形。
          2. 逐行 digest 自洽（保留原检查，用于给出更具体的诊断定位）。

        在固定的 SQLite 读事务内一次完成逐行与聚合校验。不可用跨连接的
        data_version 或文件时间戳替代逐行证明。
        """
        if self._verified_attestation is not None:
            return dict(self._verified_attestation)
        try:
            authority = self._authority_digest()
        except Exception as exc:  # noqa: BLE001 - 拿不到权威即 fail-closed
            return {"projection_content_verified": False,
                    "projection_content_reason": "AUTHORITY_STATE_UNAVAILABLE",
                    "authority_error": type(exc).__name__}
        try:
            # A successful verify also binds the independently computed H4 to
            # this pinned transaction. The FTS health check can reuse it.
            verified, _ = self._projection.verify()
            projection_digest = self._projection.state_digest()
        except Exception as exc:  # noqa: BLE001
            return {"projection_content_verified": False,
                    "projection_content_reason": "PROJECTION_DIGEST_UNAVAILABLE",
                    "projection_error": type(exc).__name__}

        detail = {
            "authority_state_digest": authority,
            "projection_state_digest": projection_digest,
        }
        if projection_digest != authority:
            result = {
                "projection_content_verified": False,
                "projection_content_reason": "PROJECTION_SET_OR_CONTENT_MISMATCH",
                **detail,
            }
        else:
            # 权威对照已通过；逐行自洽检查保留，用于给出更具体的诊断定位。
            try:
                # Preserve the row-specific diagnosis on an unverified projection.
                rows_ok, row_problems = (True, ()) if verified else self._projection.verify_rows()
            except Exception as exc:  # noqa: BLE001
                result = {"projection_content_verified": False,
                          "projection_content_reason": "PROJECTION_VERIFY_ROWS_RAISED",
                          "projection_verify_error": type(exc).__name__, **detail}
            else:
                result = {
                    "projection_content_verified": bool(rows_ok),
                    "projection_content_reason": ("OK" if rows_ok
                                                  else "PROJECTION_ROW_INTEGRITY"),
                    "projection_verify_problems": [str(p)[:120]
                                                   for p in (row_problems or [])][:5],
                    **detail,
                }
        if self._verified_witness_key is not None and result.get("projection_content_verified"):
            self._verified_attestation = dict(result)
            with _READONLY_CANONICAL_CACHE_LOCK:
                entry = _READONLY_CANONICAL_CACHE.get(self._verified_witness_key)
                if entry is not None and entry["engine"] is self._engine:
                    entry["attestation"] = dict(result)
        return result

    def require_current_projection(self):
        """读路径强制门：不同代即 fail-closed，绝不返回带新标签的旧实体。"""
        state, detail = self.read_gate()
        if state == READ_GATE_OK:
            return detail
        raise CanonicalProjectionStaleError(
            "CANONICAL_PROJECTION_NOT_CURRENT: %s" % detail.get("reason"),
            detail=detail)

    def state_digest(self):
        return self._authority_digest()

    def sequence(self):
        return self._engine.head["last_event_sequence"]

    def entities_by_type(self, entity_type):
        return self._projection.entities_by_type(entity_type)

    def memory_candidates(self, *, policy=False, statuses=(), superseded_ids=()):
        return self._projection.memory_candidates(
            policy=policy, statuses=statuses, superseded_ids=superseded_ids)

    def iter_fields(self, entity_type, fields):
        return self._projection.iter_fields(entity_type, fields)

    def get_entity(self, entity_id):
        row = self._projection.get_entity(entity_id)
        return None if row is None else json.loads(row["canonical_json"])

    def rooms(self):
        return self.entities_by_type("ROOM")

    def project_rooms(self, project_id):
        """project_id -> ACTIVE/ALWAYS PROJECT ROOM 实体列表（按 room_id 排序）。"""
        rooms = []
        for room in self.rooms():
            if room.get("project_id") == project_id and room.get("room_type") == "PROJECT":
                rooms.append(room)
        rooms.sort(key=lambda r: r["room_id"])
        return rooms

    def active_project_room(self, project_id):
        active = [room for room in self.project_rooms(project_id)
                  if room.get("status") == "ACTIVE"
                  and room.get("default_detail_search")]
        if len(active) > 1:
            raise ProjectRoomBindingError(
                "PROJECT_ROOM_NOT_UNIQUE: %s has %d ACTIVE detail Rooms"
                % (project_id, len(active)))
        return active[0] if active else None

    def global_room(self):
        for room in self.rooms():
            if room.get("room_type") == "GLOBAL":
                return room
        return None
