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
