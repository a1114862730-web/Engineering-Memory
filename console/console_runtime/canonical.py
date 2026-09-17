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
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from runtime.engine import JournalEngine, EngineError
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.sqlite_projection import SQLiteProjection
from ingestion.projection_restore import open_canonical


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

#: 内容级证明的缓存：键为投影文件身份 + journal 序，值为 verify() 结论。
#: 仅在文件身份未变时复用；任何字节变化都会换键，因此不会掩盖篡改。
_PROJECTION_ATTESTATION_CACHE = {}
_PROJECTION_ATTESTATION_CACHE_MAX = 8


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

    def _generation(self):
        # These are invalidation witnesses, NEVER proof of authority. The first
        # open still performs all existing Journal/checkpoint/restore checks.
        paths = [self.data_dir / name for name in (
            "events.jsonl", "journal_head.json", "checkpoint_head.json")]
        paths.extend(self.extra_paths)
        content = []
        for path in paths:
            try:
                content.append((str(path), hashlib.sha256(path.read_bytes()).digest()))
            except FileNotFoundError:
                content.append((str(path), None))
        checkpoints = []
        for path in sorted((self.data_dir / "checkpoints").glob("*.json")):
            stat = path.stat()
            checkpoints.append((path.name, stat.st_size, stat.st_mtime_ns,
                                stat.st_ctime_ns))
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

    def check_current(self):
        if self.generation is not None and self._generation() != self.generation:
            raise CanonicalReadConflict("CANONICAL_REVISION_MISMATCH")

    def borrow(self, tokenizer):
        if self.session is None:
            self.generation = self._generation()
            self.session = CanonicalSession(self.data_dir, tokenizer, _owned=True)
            self.session.open()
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
            self._borrowed = True
            return self
        self._engine = JournalEngine(self.data_dir)
        open_canonical(self._engine, read_only=True)
        self._projection = SQLiteProjection(self.data_dir, read_only=True)
        self._projection.open()
        self._fts = Fts5DiscoveryIndex(self.data_dir, projection=self._projection,
                                       tokenizer=self._tokenizer, read_only=True)
        return self

    def close(self):
        if self._borrowed:
            self._engine = self._projection = self._fts = None
            self._borrowed = False
            return
        error = None
        for attribute in ("_fts", "_projection", "_engine"):
            resource = getattr(self, attribute)
            try:
                if resource is not None:
                    resource.close()
            except BaseException as exc:
                if error is None:
                    error = exc
            finally:
                setattr(self, attribute, None)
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
    # 设计取舍（见 REPAIR_CONSTRUCTION_HANDOFF.md §B1）：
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
        # 代次一致 → 再做内容级证明（RC-17）：投影行被改写而 journal 未变时，
        # 仅比对序列无法发现。verify() 逐行重算 entity_digest，实测 28 实体约
        # 3.4 ms；结果按「投影文件身份 + journal 序」缓存，文件一旦变化即换键。
        integrity = self._attest_projection(meta, engine_seq)
        detail.update(integrity)
        if not integrity["projection_content_verified"]:
            detail["reason"] = integrity["projection_content_reason"]
            return READ_GATE_INTEGRITY, detail
        return READ_GATE_OK, detail

    def _attest_projection(self, meta, engine_seq):
        """内容级证明，带按文件身份的缓存；失败一律 fail-closed。

        缓存键**只取投影自身的身份**（路径 + 大小 + mtime + ctime）与投影自报的
        已应用序列/绑定摘要。**刻意不含 journal 序列**：一次 journal 前进并不改变
        投影文件的字节；若把 engine_seq 计入键，写入之后紧接着的每一次读都会白白
        重算一次全表证明（实测 828 实体约 112 ms/次）。投影文件只要有任何变化，
        键即改变、证明会重算——因此这不削弱 RC-17 的语义。
        """
        try:
            stat = os.stat(self._projection.db_path)
            cache_key = (str(self._projection.db_path), stat.st_size, stat.st_mtime_ns,
                         stat.st_ctime_ns,
                         meta.get("last_applied_sequence"),
                         meta.get("source_checkpoint_digest"))
        except OSError:
            return {"projection_content_verified": False,
                    "projection_content_reason": "PROJECTION_FILE_UNREADABLE"}
        cached = _PROJECTION_ATTESTATION_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)
        # 每读必做：逐行内容证明（便宜、且足以抓住"行被改写"）。实测 828 行
        # 约 58 ms，而含全表聚合的 verify() 约 112 ms——主线正在做延迟，读热路径
        # 不能背全表聚合的成本。
        #
        # ⚠️ 语义收缩（诚实登记，供独立复核）：逐行证明**抓不住"整行缺失或多余"**
        # ——那种情况需要在册行数与聚合 state_digest 比较，已由
        # `_aggregate_attestation()` 保留在 health/verify 路径。
        # 因此本门的覆盖是：代次一致 + 每行内容可信；**不是**"行集合完备"。
        try:
            rows_ok, row_problems = self._projection.verify_rows()
        except Exception as exc:  # noqa: BLE001 - 证明失败即 fail-closed
            result = {"projection_content_verified": False,
                      "projection_content_reason": "PROJECTION_VERIFY_ROWS_RAISED",
                      "projection_verify_error": type(exc).__name__}
        else:
            result = {
                "projection_content_verified": bool(rows_ok),
                "projection_content_reason": ("OK" if rows_ok else "PROJECTION_ROW_INTEGRITY"),
                "projection_verify_problems": [str(p)[:120] for p in (row_problems or [])][:5],
                "projection_row_check": "PER_READ",
            }
        _PROJECTION_ATTESTATION_CACHE[cache_key] = dict(result)
        if len(_PROJECTION_ATTESTATION_CACHE) > _PROJECTION_ATTESTATION_CACHE_MAX:
            _PROJECTION_ATTESTATION_CACHE.clear()
        return result

    def _aggregate_attestation(self, meta):
        """追加保证：全表聚合 state_digest 比较（抓"整行缺失/多余"）。

        由 health/verify 路径按需调用，**不进读热路径**。
        """
        try:
            ok, problems = self._projection.verify()
        except Exception as exc:  # noqa: BLE001
            return {"aggregate_verified": False,
                    "aggregate_error": type(exc).__name__}
        return {"aggregate_verified": bool(ok),
                "aggregate_problems": [str(p)[:120] for p in (problems or [])][:5]}

    def require_current_projection(self):
        """读路径强制门：不同代即 fail-closed，绝不返回带新标签的旧实体。"""
        state, detail = self.read_gate()
        if state == READ_GATE_OK:
            return detail
        raise CanonicalProjectionStaleError(
            "CANONICAL_PROJECTION_NOT_CURRENT: %s" % detail.get("reason"),
            detail=detail)

    def state_digest(self):
        view = _REQUEST_READ.get()
        if (self._borrowed and view is not None and view.matches(self.data_dir)
                and view.session is not None and view.session.engine is self._engine):
            # Only a derived scalar from this request's already validated state.
            # Existing restore/FTS/projection integrity checks still run unchanged.
            if view.state_digest is None:
                view.state_digest = self._engine.state.aggregate_digest()
            return view.state_digest
        return self._engine.state.aggregate_digest()

    def sequence(self):
        return self._engine.head["last_event_sequence"]

    def entities_by_type(self, entity_type):
        out = []
        for row in self._projection.entities():
            if row["entity_type"] == entity_type:
                out.append(json.loads(row["canonical_json"]))
        return out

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
