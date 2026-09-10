"""Canonical 只读会话管理：Engine / SQLite Projection / FTS5 的 read-only 访问。

全部 Recall / Health / Explorer 查询一律 read-only：
- engine.open(read_only=True)：不获取 writer 锁、不写任何文件（journal head
  重建、partial tail 截断全部跳过）——与活动 writer（ingestion 管道）并存；
- projection / fts 只调用查询方法，绝不 apply/bind/rebuild（下游推进只由
  ingestion 管道在 approve 后执行）。

Read-only 会话退出自动 close（with 语句），保证 Windows 下 SQLite 句柄释放。
"""
import json

from runtime.engine import JournalEngine
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.sqlite_projection import SQLiteProjection
from ingestion.projection_restore import open_canonical


class ProjectRoomBindingError(ValueError):
    """A project must resolve to exactly one canonical ACTIVE detail Room."""


class CanonicalSession:
    """一个 read-only canonical 快照会话（engine + projection + fts）。"""

    def __init__(self, data_dir, tokenizer="trigram", *, read_only=True):
        if read_only is not True:
            raise ValueError("CanonicalSession is a read-only authority surface")
        self.data_dir = data_dir
        self._engine = None
        self._projection = None
        self._fts = None
        self._tokenizer = tokenizer

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def open(self):
        self._engine = JournalEngine(self.data_dir)
        open_canonical(self._engine, read_only=True)
        self._projection = SQLiteProjection(self.data_dir, read_only=True)
        self._projection.open()
        self._fts = Fts5DiscoveryIndex(self.data_dir, projection=self._projection,
                                       tokenizer=self._tokenizer, read_only=True)
        return self

    def close(self):
        if self._fts is not None:
            try:
                self._fts.close()
            finally:
                self._fts = None
        if self._projection is not None:
            try:
                self._projection.close()
            finally:
                self._projection = None
        if self._engine is not None:
            try:
                self._engine.close()
            finally:
                self._engine = None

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
