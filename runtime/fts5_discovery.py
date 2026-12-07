"""FTS5 Discovery Index v0.1（GOAL-EMH-2）。

权威边界（冻结，与 SQLite Projection 同构）：
  Journal = Canonical Event Truth
  SQLite canonical_entities = Derived State Projection
  FTS5 = Derived Discovery Index

唯一数据方向：Journal -> SQLite Projection -> FTS5。禁止 FTS5 -> SQLite / FTS5 -> Journal。
FTS Search Result = candidate discovery，不是 authoritative answer；current-answer
eligibility / authority / as_of 必须由上层读取 canonical entity 后独立裁决。

本模块是投影之上的第二层派生资产：
- 独立 SQLite 文件 fts5_discovery.sqlite3（与投影文件分离）：DELETE 后可从
  canonical_entities 全量重建；FTS 失败/损坏绝不反向影响 Projection（S5）。
- search_documents 普通表 + fts5_discovery 虚拟表（tokenize='trigram'，已真实
  建表探测：SQLite 3.53.1 / FTS5 / trigram / unicode61 全部可用）。
- tokenizer 选择（如实记录，不静默降级）：
  - trigram：>=3 字符子串匹配，大小写不敏感，适合中文词片（"审批规" 可命中
    "审批规则"）与标识符片段（"MEM-1234" 可命中 "MEM-1234567890ABCDEF"）；
  - 已知限制：<3 字符 token 的查询不返回结果（如中文 2 字词 "审批"），
    unicode61 同样无法命中且对更长 token 只做整词/前缀匹配（更弱）；
  - 若 trigram 不可用：create() 抛 FtsUnavailableError，由调用方显式选择
    unicode61 fallback 并知悉中文检索效果不足，不得静默宣称 PASS。
- SEARCH_FIELD_POLICY：只索引有发现价值的 textual canonical 字段（字段名与
  冻结 schema/v0.1/*.schema.json 逐一对齐，测试机械校验）；entity_id 单独
  作为 FTS 列索引（标识符查询）；digest/时间戳/枚举/引用结构字段明确不索引。
- Room Scope：每类实体按其 schema 归一化为所属 ROOM-ULID（ROOM 自身 /
  room_id / provenance.room_scope（"GLOBAL" 解析为 GLOBAL Room）/ relation
  递归双端点并集 / promotion 按 source_room_id）。RELATION 的 required Room
  set = rooms(from_entity) ∪ rooms(to_entity)（R2），多层嵌套 Relation 保持
  完整 transitive Room requirement（_resolve_entity_rooms 递归）；任一端点
  缺失 / scope 不可解析 / Relation 环 / 超最大深度一律 UNRESOLVED 不索引
  （fail-closed，绝不返回部分 room set，不猜 scope）；多 Room membership 由
  派生表 search_document_rooms(entity_id, room_id) 机械表达（非 Canonical
  Entity，绝不写回 canonical_entities / Journal / Schema v0.1）。Search API
  强制
  allowed_room_scope：省略时默认 = GLOBAL + default_detail_search=true 的
  ALWAYS/ACTIVE Room（schema 语义），CLOSED/ARCHIVED Room detail 必须显式列入
  才返回；RELATION 仅在 required non-GLOBAL room set ⊆ allowed_room_scope 时返回。
- 健康状态五态：EMPTY / CURRENT_AT_PROJECTION / LAGGING / REBUILD_REQUIRED /
  UNAVAILABLE。Projection 自身 REBUILD_REQUIRED/CORRUPTED/UNSUPPORTED_SCHEMA 时
  FTS = UNAVAILABLE（§10，不得继续声称健康）。
- 同步（§11）：Projection commit 后 sync() 增量推进（updated_sequence 比较 +
  digest 防御核对）；FTS 失败 -> Projection 保持有效，FTS 报 LAGGING 后重建。
- 查询（§14）：v1 仅 literal_search——用户输入转义为 FTS5 双引号短语
  （内部引号加倍），杜绝 MATCH DSL 注入（引号/星号/减号/括号/NEAR/OR 均为
  字面量）。bm25 仅表示搜索相关度，不参与任何 authority 裁决。
"""
import copy
import functools
import hashlib
import json
import os
import sqlite3
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

from .envelope import ENTITY_TYPES
from .ids import SHA256_RE
from .jcs import SAFE_INT_MAX
from .sqlite_projection import (
    HEALTH_CORRUPTED,
    HEALTH_REBUILD_REQUIRED,
    HEALTH_UNSUPPORTED_SCHEMA,
    SQLiteProjection,
    _open_read_only_snapshot,
    _unsafe_sidecar_state,
)

DEFAULT_FTS_FILENAME = "fts5_discovery.sqlite3"

# FTS 自身表结构版本（与 projection_schema_version / canonical 0.1 完全独立）
FTS_SCHEMA_VERSION = 2

TOKENIZER_TRIGRAM = "trigram"
TOKENIZER_UNICODE61 = "unicode61"

# §10 FTS Health State 五态
FTS_HEALTH_EMPTY = "EMPTY"
FTS_HEALTH_CURRENT_AT_PROJECTION = "CURRENT_AT_PROJECTION"
FTS_HEALTH_LAGGING = "LAGGING"
FTS_HEALTH_REBUILD_REQUIRED = "REBUILD_REQUIRED"
FTS_HEALTH_UNAVAILABLE = "UNAVAILABLE"

# Projection 自身不健康 -> FTS 不得对外声称健康（§10）
_UNHEALTHY_PROJECTION_STATES = (
    HEALTH_REBUILD_REQUIRED, HEALTH_CORRUPTED, HEALTH_UNSUPPORTED_SCHEMA)

# §5 SEARCH_FIELD_POLICY：每类实体只索引下列 textual canonical 字段。
# 字段名与冻结 schema/v0.1/*.schema.json 的 properties 逐一对应（测试机械校验）。
# RELATION 冻结 schema 无自由文本字段（无 note），只索引关系类型与两端标识；
# PROMOTION 索引候选声明/理由与评审者/推广目标标识。
SEARCH_FIELD_POLICY = {
    "ROOM": ("title", "description", "project_id", "legacy_ids"),
    "MEMORY": ("claim", "summary", "topics"),
    "DECISION": ("title", "decision", "rationale", "alternatives_considered"),
    "INCIDENT": ("title", "description", "symptoms", "impact", "root_cause"),
    "PROVENANCE": ("source_ref", "source_locator", "source_revision", "notes", "legacy_refs"),
    "RELATION": ("relation_type", "from_entity_id", "to_entity_id"),
    "PROMOTION": ("candidate_claim", "reason", "promoted_entity_id", "reviewed_by"),
}

# 明确不索引（理由统一）：entity_digest（完整性字段）/ schema_version（常量）/
# 全部时间戳（created_at、valid_from/to、observed_at、last_verified_at、stale_since、
# decided_at、effective_from/to、reviewed_at、started_at、detected_at、resolved_at、
# captured_at、source_timestamp）/ 结构引用（room_id、parent_room_id、provenance_refs、
# evidence_refs、trigger_refs、related_*、derived_from、source_entity_refs、
# review_refs、cross_project_evidence、target_room_id）/ 枚举与状态常量（status、
# freshness_status、confidence、authority_scope、sensitivity_class、room_type、
# memory_type、severity、source_type、authority_level、claim_domain、
# verification_status、promotion_state、default_detail_search、
# catalog_discoverable、summary_readable）/ extensions（非 core 扩展槽）。

# 每类实体用于结果 metadata 的生命周期状态字段（仅作过滤提示，不做裁决）
LIFECYCLE_STATUS_FIELD = {
    "ROOM": "status",
    "MEMORY": "status",
    "DECISION": "decision_status",
    "INCIDENT": "incident_status",
    "PROVENANCE": "verification_status",
    "RELATION": "status",
    "PROMOTION": "status",
}

# Room scope 归一化：PROVENANCE.room_scope 用字符串 "GLOBAL" 表达全局
GLOBAL_SCOPE_TOKEN = "GLOBAL"

# RELATION 端点递归解析深度上限（防超深嵌套/环）
_MAX_ROOM_RESOLVE_DEPTH = 6


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class FtsDiscoveryError(Exception):
    """FTS Discovery 层错误基类。"""


class FtsReadOnlyError(FtsDiscoveryError):
    """Read-only FTS cannot obtain a safe snapshot or perform writes."""


class FtsUnavailableError(FtsDiscoveryError):
    """FTS5 不可用 / 依赖的 Projection 不健康 -> UNAVAILABLE。"""


class FtsMetadataCorruptError(FtsDiscoveryError):
    """fts_index_metadata 损坏 / 表缺失 -> REBUILD_REQUIRED。"""


class FtsIndexNotReadyError(FtsDiscoveryError):
    """索引处于 UNAVAILABLE / REBUILD_REQUIRED，禁止对外提供搜索。"""


class FtsQueryError(FtsDiscoveryError):
    """查询参数非法（非字符串 / 空 / 未知类型 / 非法 limit）。"""


class FtsSyncError(FtsDiscoveryError):
    """sync/rebuild 失败（事务已回滚，FTS 保持原状态；Projection 不受影响）。"""


@functools.lru_cache(maxsize=1)
def _cached_fts5_capability():
    report = {
        "sqlite_version": None,
        "fts5": False,
        "tokenizers": {TOKENIZER_TRIGRAM: False, TOKENIZER_UNICODE61: False},
        "note": None,
    }
    try:
        conn = sqlite3.connect(":memory:")
        try:
            report["sqlite_version"] = conn.execute("select sqlite_version()").fetchone()[0]
            conn.execute("CREATE VIRTUAL TABLE _probe_f USING fts5(x)")
            report["fts5"] = True
            for tokenizer in report["tokenizers"]:
                try:
                    conn.execute(
                        "CREATE VIRTUAL TABLE _probe_%s USING fts5(x, tokenize='%s')"
                        % (tokenizer, tokenizer))
                    report["tokenizers"][tokenizer] = True
                except sqlite3.OperationalError:
                    report["tokenizers"][tokenizer] = False
        finally:
            conn.close()
    except sqlite3.Error as exc:
        report["note"] = str(exc)
    return report


def probe_fts5_capability():
    """§3 机械探测：真实创建临时 FTS5 table（不只看 compile option）。

    返回：sqlite_version / fts5 是否可建表 / 各 tokenizer 是否可建表。
    """
    return copy.deepcopy(_cached_fts5_capability())


class Fts5DiscoveryIndex:
    """可丢弃、可重建的 FTS5 Discovery Index（SQLite Projection -> FTS 单向派生）。"""

    def __init__(self, data_dir, projection=None, tokenizer=TOKENIZER_TRIGRAM,
                 *, read_only=False, projection_pinned=False):
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, DEFAULT_FTS_FILENAME)
        if tokenizer not in (TOKENIZER_TRIGRAM, TOKENIZER_UNICODE61):
            raise FtsDiscoveryError("不支持的 tokenizer: %r" % (tokenizer,))
        self._tokenizer = tokenizer
        self._read_only = bool(read_only)
        #: 注入的 projection 是否由外层只读会话**持有快照**（IR-C1-F01）。
        #: 这是**显式的所有权声明**，不是从 `in_transaction` 推断出来的：任意调用方
        #: 自己 BEGIN 的事务仍然必须被拒绝（caller transaction is never borrowed）。
        self._projection_pinned = bool(projection_pinned)
        # 复用 SQLiteProjection 已验证的读取器（entities/metadata/state_digest/health），
        # 不复制第二套投影读取逻辑
        self._projection = (projection if projection is not None
                            else SQLiteProjection(data_dir, read_only=read_only))
        self._conn = None
        self._ro_witness_cache = None
        self._ro_health_result = None

    # ======================================================================
    # 生命周期：open / create / close / discard
    # ======================================================================
    def open(self):
        """连接 FTS 文件（不存在则创建空文件）+ PRAGMA 配置。"""
        if self._conn is not None:
            return
        if self._read_only:
            self._open_read_only()
            return
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            conn = sqlite3.connect(self.db_path)
        except sqlite3.Error as exc:
            raise FtsDiscoveryError("FTS 连接失败（UNAVAILABLE）: %s" % exc) from exc
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None
        try:
            cur = conn.execute("PRAGMA journal_mode=WAL")
            cur.fetchall()
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=2000")
        except sqlite3.Error:
            conn.close()
            raise
        self._conn = conn

    def _open_read_only(self):
        """Open an existing FTS snapshot without creating recovery sidecars."""
        database = Path(self.db_path)
        conn = _open_read_only_snapshot(database, FtsReadOnlyError, "FTS")
        try:
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            raise
        self._conn = conn

    def _assert_writable(self, operation):
        if self._read_only:
            raise FtsReadOnlyError("FTS_READ_ONLY: %s is forbidden" % operation)

    def create(self):
        """初始化：projection 就绪检查 -> 建表 -> EMPTY metadata 行。

        FTS5 / 所选 tokenizer 不可用时抛 FtsUnavailableError（如实报告，
        不静默退回弱 tokenizer）。
        """
        self._assert_writable("create")
        self._assert_projection_usable()
        capability = probe_fts5_capability()
        if not capability["fts5"]:
            raise FtsUnavailableError(
                "FTS5 不可用（sqlite %s）-> FTS Discovery UNAVAILABLE"
                % capability["sqlite_version"])
        if not capability["tokenizers"].get(self._tokenizer):
            raise FtsUnavailableError(
                "tokenizer=%r 不可用（可用: %s）-> 不静默降级；请显式选择 fallback 并知悉检索效果"
                % (self._tokenizer,
                   [t for t, ok in capability["tokenizers"].items() if ok]))
        self.open()
        type_check = ", ".join("'%s'" % t for t in ENTITY_TYPES)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS search_documents ("
            "  rowid                INTEGER PRIMARY KEY,"
            "  entity_id            TEXT NOT NULL UNIQUE,"
            "  entity_type          TEXT NOT NULL CHECK (entity_type IN (%s)),"
            "  room_scope           TEXT,"
            "  room_status          TEXT,"
            "  lifecycle_status     TEXT,"
            "  searchable_text      TEXT NOT NULL,"
            "  source_entity_digest TEXT NOT NULL CHECK (length(source_entity_digest) = 64),"
            "  updated_sequence     INTEGER NOT NULL CHECK (updated_sequence >= 0))" % type_check)
        # R2：多 Room membership 派生表（FTS 派生索引，非 Canonical Entity；
        # 不写回 canonical_entities / Journal / Schema v0.1）
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS search_document_rooms ("
            "  entity_id TEXT NOT NULL,"
            "  room_id   TEXT NOT NULL,"
            "  PRIMARY KEY (entity_id, room_id))")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS fts_index_metadata ("
            "  id                           INTEGER PRIMARY KEY CHECK (id = 1),"
            "  fts_schema_version           INTEGER NOT NULL,"
            "  tokenizer                    TEXT NOT NULL,"
            "  last_indexed_sequence        INTEGER NOT NULL,"
            "  source_projection_state_digest TEXT,"
            "  source_checkpoint_digest     TEXT,"
            "  source_canonical_revision    TEXT,"
            "  rebuilt_at                   TEXT,"
            "  updated_at                   TEXT)")
        self._conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS fts5_discovery USING fts5("
            "  entity_id, body, tokenize='%s')" % self._tokenizer)
        if self._conn.execute("SELECT id FROM fts_index_metadata WHERE id = 1").fetchone() is None:
            self._conn.execute(
                "INSERT INTO fts_index_metadata (id, fts_schema_version, tokenizer,"
                " last_indexed_sequence) VALUES (1, ?, ?, 0)",
                (FTS_SCHEMA_VERSION, self._tokenizer))

    def close(self):
        """关闭连接（幂等）。"""
        self._ro_health_result = None
        self._ro_witness_cache = None
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def discard(self):
        """丢弃 FTS 索引：关闭连接并删除 FTS 文件（含 WAL/SHM 残留）。

        FTS 是派生资产——删除后必须能由 SQLite Projection 重建；绝不触碰
        Journal 与 Projection 文件。
        """
        self._assert_writable("discard")
        self.close()
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.db_path + suffix
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    # ======================================================================
    # Projection 依赖检查
    # ======================================================================
    def _assert_projection_usable(self):
        """Projection 自身不健康时 FTS 不得建立/同步/搜索（§10）。"""
        try:
            if self._read_only:
                self._projection.open()
            else:
                self._projection.create()  # 空投影=EMPTY 合法
            health = self._projection.health()
        except Exception as exc:
            raise FtsUnavailableError("Projection 不可用 -> FTS UNAVAILABLE: %s" % exc) from exc
        if health in _UNHEALTHY_PROJECTION_STATES:
            raise FtsUnavailableError(
                "Projection=%s -> FTS 不得对外声称健康（UNAVAILABLE）" % health)

    # ======================================================================
    # 派生文档构造（SEARCH_FIELD_POLICY + Room Scope 归一化）
    # ======================================================================
    @staticmethod
    def _extract_text(field, value):
        """字段 -> 索引文本片段；None/空数组 -> 不贡献文本。"""
        if value is None:
            return None
        if isinstance(value, list):
            return " | ".join(str(x) for x in value) if value else None
        return str(value)

    def _resolve_room_scope(self, entity_type, entity):
        """按实际 schema 归一化 Room Scope（§7；单值展示语义）。

        ROOM            -> 自身 room_id
        MEMORY/DECISION/INCIDENT -> room_id
        PROVENANCE      -> room_scope（"GLOBAL" 解析为 GLOBAL Room 的 room_id；
                           无 GLOBAL Room 实体时保留原字符串）
        PROMOTION       -> source_room_id（候选来自源 Room，发现权随源 Room）
        RELATION        -> from 端（仅作单值展示；检索隔离实际使用 R2 双端点
                           room set，见 _resolve_relation_rooms）
        """
        seen = set()
        depth = 0
        while depth < _MAX_ROOM_RESOLVE_DEPTH:
            depth += 1
            if entity_type == "ROOM":
                return entity["room_id"]
            if entity_type in ("MEMORY", "DECISION", "INCIDENT"):
                return entity["room_id"]
            if entity_type == "PROMOTION":
                return entity["source_room_id"]
            if entity_type == "PROVENANCE":
                raw = entity["room_scope"]
                if raw == GLOBAL_SCOPE_TOKEN:
                    global_id = self._global_room_id()
                    return global_id if global_id is not None else raw
                return raw
            if entity_type == "RELATION":
                from_id = entity["from_entity_id"]
                if from_id in seen:
                    return None
                seen.add(from_id)
                row = self._projection.get_entity(from_id)
                if row is None:
                    return None
                entity_type = row["entity_type"]
                try:
                    entity = json.loads(row["canonical_json"])
                except json.JSONDecodeError:
                    return None
                continue
            return None  # 未知类型防御
        return None

    def _resolve_entity_rooms(self, entity_id, seen=None, depth=0):
        """entity_id -> set(room_ids) | None（UNRESOLVED，fail-closed）。

        Ordinary entity -> {resolved_room_id}。
        RELATION -> rooms(from_entity) ∪ rooms(to_entity)，递归——多层 Relation
        保持完整 transitive Room requirement；环 / 共享子图不误判（seen 沿
        当前解析路径传副本，分支间共享节点不视为环）。

        以下任一情况返回 None（UNRESOLVED -> Relation 不进入 searchable
        candidate set，绝不返回部分 room set）：
          - endpoint missing（投影不存在）
          - endpoint scope 不可解析（JSON 损坏 / 未知类型）
          - Relation cycle（visited entity IDs：REL-A -> REL-B -> REL-A）
          - 超过最大递归深度（_MAX_ROOM_RESOLVE_DEPTH）
        GLOBAL 可包含在集合中（搜索时豁免）。
        """
        if depth > _MAX_ROOM_RESOLVE_DEPTH:
            return None  # maximum recursion exceeded
        if seen is None:
            seen = set()
        if entity_id in seen:
            return None  # cycle：路径上重复访问 -> fail closed
        seen = seen | {entity_id}
        row = self._projection.get_entity(entity_id)
        if row is None:
            return None  # endpoint missing
        entity_type = row["entity_type"]
        try:
            entity = json.loads(row["canonical_json"])
        except json.JSONDecodeError:
            return None
        if entity_type in ("ROOM", "MEMORY", "DECISION", "INCIDENT"):
            return {entity["room_id"]}
        if entity_type == "PROMOTION":
            return {entity["source_room_id"]}
        if entity_type == "PROVENANCE":
            raw = entity["room_scope"]
            if raw == GLOBAL_SCOPE_TOKEN:
                global_id = self._global_room_id()
                return {global_id} if global_id is not None else {raw}
            return {raw}
        if entity_type == "RELATION":
            from_rooms = self._resolve_entity_rooms(
                entity["from_entity_id"], seen, depth + 1)
            if from_rooms is None:
                return None
            to_rooms = self._resolve_entity_rooms(
                entity["to_entity_id"], seen, depth + 1)
            if to_rooms is None:
                return None
            return from_rooms | to_rooms
        return None  # 未知类型防御

    def _room_rows(self):
        conn = getattr(self._projection, "_conn", None)
        if conn is not None:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT entity_id, entity_type, canonical_json, entity_digest, updated_sequence"
                    " FROM canonical_entities WHERE entity_type='ROOM'"
                )
            ]
        return [r for r in self._projection.entities() if r["entity_type"] == "ROOM"]

    def _global_room_id(self):
        for row in self._room_rows():
            entity = json.loads(row["canonical_json"])
            if entity.get("room_type") == "GLOBAL":
                return row["entity_id"]
        return None

    def _room_context(self):
        """room_id -> (status, default_detail_search, room_type)；基于投影 ROOM 实体。"""
        rooms = {}
        for row in self._room_rows():
            entity = json.loads(row["canonical_json"])
            rooms[row["entity_id"]] = (
                entity.get("status"), bool(entity.get("default_detail_search")),
                entity.get("room_type"))
        return rooms

    def _scoped_entity(self, row):
        """Resolve membership from the current projection for indexing and verification."""
        try:
            entity = json.loads(row["canonical_json"])
        except json.JSONDecodeError:
            return None
        entity_type = row["entity_type"]
        if entity_type == "RELATION":
            room_set = self._resolve_entity_rooms(row["entity_id"])
            if room_set is None:
                return None  # R2 fail-closed：任一端点缺失/不可解析/环/超深 -> 不索引
            # 单值展示列（兼容字段）保持 from 端链语义；权限判定一律以完整
            # multi-room derived set（search_document_rooms）为准
            scope = self._resolve_room_scope("RELATION", entity)
            if scope is None:
                scope = sorted(room_set)[0]  # 防御：展示值不得使可索引文档丢失
            room_ids = tuple(sorted(room_set))
        else:
            scope = self._resolve_room_scope(entity_type, entity)
            if scope is None:
                return None  # 无 room 归属 -> 不索引
            room_ids = (scope,)
        return entity, scope, room_ids

    def _document(self, row, rooms):
        scoped = self._scoped_entity(row)
        if scoped is None:
            return None
        entity, scope, room_ids = scoped
        entity_type = row["entity_type"]
        room_status = "UNKNOWN"
        if scope in rooms:
            room_status = rooms[scope][0]
        parts = []
        for field in SEARCH_FIELD_POLICY[entity_type]:
            text = self._extract_text(field, entity.get(field))
            if text:
                parts.append(text)
        status_field = LIFECYCLE_STATUS_FIELD[entity_type]
        return {
            "entity_id": row["entity_id"],
            "entity_type": entity_type,
            "room_scope": scope,
            "room_ids": room_ids,
            "room_status": room_status,
            "lifecycle_status": entity.get(status_field),
            "searchable_text": "\n".join(parts),
            "source_entity_digest": row["entity_digest"],
            "updated_sequence": row["updated_sequence"],
        }

    # ======================================================================
    # 元数据
    # ======================================================================
    def _load_metadata(self, conn=None):
        """读取并校验 fts_index_metadata；损坏抛 FtsMetadataCorruptError。"""
        conn = conn if conn is not None else self._conn
        row = conn.execute("SELECT * FROM fts_index_metadata WHERE id = 1").fetchone()
        meta = None if row is None else dict(row)
        if meta is None:
            raise FtsMetadataCorruptError("fts_index_metadata 行缺失（id=1）")
        if meta["fts_schema_version"] != FTS_SCHEMA_VERSION:
            raise FtsMetadataCorruptError(
                "fts_schema_version=%r 不被支持（当前 %d）"
                % (meta["fts_schema_version"], FTS_SCHEMA_VERSION))
        if meta["tokenizer"] not in (TOKENIZER_TRIGRAM, TOKENIZER_UNICODE61):
            raise FtsMetadataCorruptError("tokenizer 非法: %r" % (meta["tokenizer"],))
        seq = meta["last_indexed_sequence"]
        if (not isinstance(seq, int) or isinstance(seq, bool)
                or not (0 <= seq <= SAFE_INT_MAX)):
            raise FtsMetadataCorruptError("last_indexed_sequence 非法: %r" % (seq,))
        for field in ("source_projection_state_digest", "source_checkpoint_digest"):
            value = meta[field]
            if value is not None and not SHA256_RE.match(value):
                raise FtsMetadataCorruptError("metadata.%s 格式非法" % field)
        value = meta["source_canonical_revision"]
        if value is not None and not (
                value.startswith("journal:") and SHA256_RE.match(value[len("journal:"):])):
            raise FtsMetadataCorruptError("metadata.source_canonical_revision 格式非法")
        return meta

    def metadata(self):
        """返回 FTS 索引 metadata dict（副本）；表不存在返回 None。"""
        self.open()
        if not self._tables_exist():
            return None
        row = self._conn.execute("SELECT * FROM fts_index_metadata WHERE id = 1").fetchone()
        return None if row is None else dict(row)

    def _tables_exist(self):
        try:
            row = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name IN ('search_documents','fts_index_metadata')").fetchall()
        except sqlite3.DatabaseError:
            return False
        return len(row) == 2

    def indexed_entities(self):
        """search_documents 全量行（按 entity_id 排序；测试/诊断用）。

        附带 room_ids（search_document_rooms 聚合，R2 多 Room membership；
        按 room_id 排序保证确定性）。
        """
        self.open()
        rows = self._conn.execute(
            "SELECT rowid, entity_id, entity_type, room_scope, room_status,"
            " lifecycle_status, searchable_text, source_entity_digest, updated_sequence"
            " FROM search_documents ORDER BY entity_id").fetchall()
        room_map = {}
        for r in self._conn.execute(
                "SELECT entity_id, room_id FROM search_document_rooms"
                " ORDER BY entity_id, room_id"):
            room_map.setdefault(r["entity_id"], []).append(r["room_id"])
        out = []
        for r in rows:
            d = dict(r)
            d["room_ids"] = tuple(room_map.get(d["entity_id"], ()))
            out.append(d)
        return out

    # ======================================================================
    # 全量重建（§12）：只读 canonical_entities，绝不读 Journal
    # ======================================================================
    def rebuild(self):
        """DROP-equivalent 全量重建：清空 -> 读 canonical_entities -> 重建文档+FTS。

        插入顺序按 entity_id 排序 -> 确定性 rowid / bm25；单一事务原子。
        """
        self._assert_writable("rebuild")
        self._assert_projection_usable()
        self.create()
        conn = self._conn
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM search_documents")
            conn.execute("DELETE FROM search_document_rooms")
            conn.execute("DELETE FROM fts5_discovery")
            rows = self._projection.entities()
            rooms = self._room_context()
            docs = []
            for row in rows:
                doc = self._document(row, rooms)
                if doc is not None:
                    docs.append(doc)
            docs.sort(key=lambda d: d["entity_id"])  # 确定性顺序
            for doc in docs:
                self._insert_document(conn, doc)
            proj_meta = self._projection.metadata()
            proj_state_digest = self._projection.state_digest()
            conn.execute(
                "UPDATE fts_index_metadata SET last_indexed_sequence=?," 
                " source_projection_state_digest=?, source_checkpoint_digest=?,"
                " source_canonical_revision=?, rebuilt_at=?, updated_at=? WHERE id=1",
                (proj_meta["last_applied_sequence"], proj_state_digest,
                 proj_meta["source_checkpoint_digest"], proj_meta["source_canonical_revision"],
                 _now_iso(), _now_iso()))
            conn.execute("COMMIT")
        except FtsDiscoveryError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except BaseException as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise FtsSyncError("rebuild 失败（事务已回滚，FTS 保持原状态）: %s" % exc) from exc
        return {"rebuilt": True, "documents": len(docs)}

    # ======================================================================
    # 增量同步（§11）：Projection commit 后允许 FTS 落后；失败不影响 Projection
    # ======================================================================
    def sync(self):
        """增量推进：比较 updated_sequence / 防御性 digest 核对 -> 更新文档+metadata。

        单事务；任何失败 -> ROLLBACK，FTS 保持原状态（health 显示 LAGGING /
        REBUILD_REQUIRED），Projection 文件与状态完全不受影响（独立文件）。
        """
        self._assert_writable("sync")
        self.create()  # Includes the current projection and tokenizer checks.
        conn = self._conn
        try:
            conn.execute("BEGIN IMMEDIATE")
            meta = self._load_metadata(conn)
            last_indexed = meta["last_indexed_sequence"]
            existing = {
                r["entity_id"]: dict(r)
                for r in conn.execute(
                    "SELECT rowid, entity_id, source_entity_digest FROM search_documents")
            }
            rooms = self._room_context()
            # 需要重同步的行：先只扫轻量元数据列，仅对发生变更的实体加载 canonical_json
            proj_conn = getattr(self._projection, "_conn", None)
            changed = []
            seen = set()
            if proj_conn is not None:
                proj_ids = set()
                changed_ids = []
                for r in proj_conn.execute(
                        "SELECT entity_id, entity_digest, updated_sequence FROM canonical_entities"):
                    eid = r["entity_id"]
                    proj_ids.add(eid)
                    old = existing.get(eid)
                    if (r["updated_sequence"] > last_indexed
                            or (old is not None and old["source_entity_digest"] != r["entity_digest"])):
                        changed_ids.append(eid)
                        seen.add(eid)
                for eid in changed_ids:
                    full_row = self._projection.get_entity(eid)
                    if full_row is not None:
                        changed.append(full_row)
            else:
                proj_rows = self._projection.entities()
                proj_ids = {r["entity_id"] for r in proj_rows}
                for row in proj_rows:
                    old = existing.get(row["entity_id"])
                    if (row["updated_sequence"] > last_indexed
                            or (old is not None and old["source_entity_digest"] != row["entity_digest"])):
                        changed.append(row)
                        seen.add(row["entity_id"])
            # 孤儿文档防御（投影中已不存在的实体）
            for eid, old in existing.items():
                if eid not in proj_ids:
                    conn.execute("DELETE FROM search_documents WHERE rowid=?", (old["rowid"],))
                    conn.execute("DELETE FROM search_document_rooms WHERE entity_id=?", (eid,))
                    conn.execute("DELETE FROM fts5_discovery WHERE rowid=?", (old["rowid"],))
            for row in changed:
                doc = self._document(row, rooms)
                old = existing.get(row["entity_id"])
                if doc is None:
                    if old is not None:
                        conn.execute("DELETE FROM search_documents WHERE rowid=?", (old["rowid"],))
                        conn.execute("DELETE FROM search_document_rooms WHERE entity_id=?", (row["entity_id"],))
                        conn.execute("DELETE FROM fts5_discovery WHERE rowid=?", (old["rowid"],))
                    continue
                self._upsert_document(conn, doc, old)
            proj_meta = self._projection.metadata()
            proj_state_digest = self._projection.state_digest()
            conn.execute(
                "UPDATE fts_index_metadata SET last_indexed_sequence=?," 
                " source_projection_state_digest=?, source_checkpoint_digest=?,"
                " source_canonical_revision=?, updated_at=? WHERE id=1",
                (proj_meta["last_applied_sequence"], proj_state_digest,
                 proj_meta["source_checkpoint_digest"], proj_meta["source_canonical_revision"],
                 _now_iso()))
            conn.execute("COMMIT")
        except FtsDiscoveryError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except BaseException as exc:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            # §11：FTS sync 失败 -> Projection 保持有效；FTS 由 health 显示 LAGGING /
            # REBUILD_REQUIRED，重建即可
            raise FtsSyncError("sync 失败（事务已回滚，Projection 不受影响）: %s" % exc) from exc
        return {"synced": True, "documents_changed": len(changed)}

    @staticmethod
    def _insert_document(conn, doc):
        cur = conn.execute(
            "INSERT INTO search_documents (entity_id, entity_type, room_scope, room_status,"
            " lifecycle_status, searchable_text, source_entity_digest, updated_sequence)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc["entity_id"], doc["entity_type"], doc["room_scope"], doc["room_status"],
             doc["lifecycle_status"], doc["searchable_text"],
             doc["source_entity_digest"], doc["updated_sequence"]))
        rowid = cur.lastrowid
        conn.execute(
            "INSERT INTO fts5_discovery (rowid, entity_id, body) VALUES (?, ?, ?)",
            (rowid, doc["entity_id"], doc["searchable_text"]))
        Fts5DiscoveryIndex._replace_document_rooms(conn, doc["entity_id"], doc["room_ids"])

    @staticmethod
    def _replace_document_rooms(conn, entity_id, room_ids):
        """R2：机械重写文档的多 Room membership（派生表，非 Canonical Entity）。"""
        conn.execute("DELETE FROM search_document_rooms WHERE entity_id=?", (entity_id,))
        for room_id in room_ids:
            conn.execute(
                "INSERT OR IGNORE INTO search_document_rooms (entity_id, room_id) VALUES (?, ?)",
                (entity_id, room_id))

    @staticmethod
    def _upsert_document(conn, doc, old):
        if old is None:
            Fts5DiscoveryIndex._insert_document(conn, doc)
            return
        rowid = old["rowid"]
        conn.execute(
            "UPDATE search_documents SET entity_type=?, room_scope=?, room_status=?,"
            " lifecycle_status=?, searchable_text=?, source_entity_digest=?, updated_sequence=?"
            " WHERE rowid=?",
            (doc["entity_type"], doc["room_scope"], doc["room_status"],
             doc["lifecycle_status"], doc["searchable_text"],
             doc["source_entity_digest"], doc["updated_sequence"], rowid))
        # FTS5 无 UPDATE：先删后插（rowid 保持稳定 -> bm25 确定性）
        conn.execute("DELETE FROM fts5_discovery WHERE rowid=?", (rowid,))
        conn.execute(
            "INSERT INTO fts5_discovery (rowid, entity_id, body) VALUES (?, ?, ?)",
            (rowid, doc["entity_id"], doc["searchable_text"]))
        Fts5DiscoveryIndex._replace_document_rooms(conn, doc["entity_id"], doc["room_ids"])

    # ======================================================================
    # 一致性校验（§16）
    # ======================================================================
    def verify(self):
        """FTS 与 Projection 的一致性：返回 (ok, errors)。不修改任何数据。

        覆盖：metadata 合法 / 文档行 digest 与 canonical_entities 一致 /
        无孤儿文档 / 无缺失文档（不可索引实体除外）/ index 不领先于 projection。
        """
        errors = []
        try:
            self.open()
            meta = self._load_metadata()
        except FtsMetadataCorruptError as exc:
            return False, ["REBUILD_REQUIRED: %s" % exc]
        except (sqlite3.DatabaseError, FtsDiscoveryError) as exc:
            return False, ["UNAVAILABLE: %s" % exc]
        if not self._tables_exist():
            return False, ["EMPTY: 表尚未创建"]
        proj_meta = self._projection.metadata()
        if proj_meta is None:
            return False, ["projection metadata 不可用（REBUILD_REQUIRED）"]
        if meta["last_indexed_sequence"] > proj_meta["last_applied_sequence"]:
            errors.append("index 领先于 projection（异常）")
        docs = {
            r["entity_id"]: dict(r)
            for r in self._conn.execute(
                "SELECT rowid, entity_id, source_entity_digest, updated_sequence"
                " FROM search_documents")}
        proj_rows = {
            r["entity_id"]: r
            for r in self._projection.entities()}
        # R2：search_document_rooms 派生表一致性（表缺失 / 孤儿行 / room set 过期）
        try:
            sdr_rows = self._conn.execute(
                "SELECT entity_id, room_id FROM search_document_rooms").fetchall()
        except sqlite3.OperationalError:
            sdr_rows = None
        if sdr_rows is None:
            errors.append("missing room scope table: search_document_rooms")
            sdr_map = None
        else:
            sdr_map = {}
            for r in sdr_rows:
                sdr_map.setdefault(r["entity_id"], set()).add(r["room_id"])
            for eid in sdr_map:
                if eid not in docs:
                    errors.append("orphan room scope row: %s" % eid)
        for eid, doc in docs.items():
            row = proj_rows.get(eid)
            if row is None:
                errors.append("orphan doc: %s" % eid)
                continue
            if (doc["source_entity_digest"] != row["entity_digest"]
                    and doc["updated_sequence"] <= meta["last_indexed_sequence"]):
                errors.append("stale doc digest: %s" % eid)
        for eid, row in proj_rows.items():
            scoped = self._scoped_entity(row)
            if scoped is None:
                continue  # 不可索引（如 RELATION 端点不可解析）
            doc = docs.get(eid)
            if doc is None:
                if row["updated_sequence"] <= meta["last_indexed_sequence"]:
                    errors.append("missing doc: %s" % eid)
                continue
            if (doc["source_entity_digest"] != row["entity_digest"]
                    and row["updated_sequence"] <= meta["last_indexed_sequence"]):
                errors.append("stale doc digest: %s" % eid)
            _, _, room_ids = scoped
            if (sdr_map is not None
                    and set(sdr_map.get(eid, ())) != set(room_ids)):
                errors.append("stale room scope: %s" % eid)
        return (not errors), errors

    # ======================================================================
    # 健康状态（§10）
    # ======================================================================
    def _fts_file_witness(self):
        fts_path = Path(self.db_path)
        if not fts_path.is_file():
            return None
        fkind, _ = _unsafe_sidecar_state(fts_path)
        if fkind != "safe":
            return None
        try:
            with open(fts_path, "rb") as stream:
                fts_digest = hashlib.file_digest(stream, "sha256").digest()
            fts_wal = Path(str(fts_path) + "-wal")
            fts_wal_digest = None
            if fts_wal.is_file() and fts_wal.stat().st_size > 0:
                with open(fts_wal, "rb") as stream:
                    fts_wal_digest = hashlib.file_digest(stream, "sha256").digest()
            return (fts_digest, fts_wal_digest)
        except OSError:
            return None

    def health(self):
        """五态：EMPTY / CURRENT_AT_PROJECTION / LAGGING / REBUILD_REQUIRED / UNAVAILABLE。

        Projection 自身不健康 -> UNAVAILABLE；索引内容与投影不一致 -> 
        REBUILD_REQUIRED；内容一致但落后 -> LAGGING。
        """
        fts_witness = None
        if self._read_only and self._projection_pinned:
            if self._ro_health_result is not None:
                return self._ro_health_result
            if self._ro_witness_cache is not None:
                cached_entry = self._ro_witness_cache.get("fts_health", {}).get(self._tokenizer)
                if cached_entry is not None:
                    fts_witness = self._fts_file_witness()
                    if (isinstance(cached_entry, tuple) and len(cached_entry) == 2
                            and fts_witness is not None and cached_entry[0] == fts_witness):
                        self._ro_health_result = cached_entry[1]
                        return cached_entry[1]
        capability = probe_fts5_capability()
        if not capability["fts5"] or not capability["tokenizers"].get(self._tokenizer):
            return FTS_HEALTH_UNAVAILABLE
        try:
            if self._read_only:
                self._projection.open()
            else:
                self._projection.create()
            projection_health = self._projection.health()
        except Exception:
            return FTS_HEALTH_UNAVAILABLE
        if projection_health in _UNHEALTHY_PROJECTION_STATES:
            return FTS_HEALTH_UNAVAILABLE
        try:
            self.open()
        except (sqlite3.DatabaseError, FtsDiscoveryError):
            return FTS_HEALTH_UNAVAILABLE
        if not self._tables_exist():
            return FTS_HEALTH_EMPTY
        try:
            meta = self._load_metadata()
        except FtsMetadataCorruptError:
            return FTS_HEALTH_REBUILD_REQUIRED
        count = self._conn.execute("SELECT COUNT(*) FROM search_documents").fetchone()[0]
        if meta["last_indexed_sequence"] == 0 and count == 0:
            return FTS_HEALTH_EMPTY
        ok, errors = self.verify()
        if not ok:
            return FTS_HEALTH_REBUILD_REQUIRED
        proj_meta = self._projection.metadata()
        if (meta["last_indexed_sequence"] != proj_meta["last_applied_sequence"]
                or meta["source_projection_state_digest"] != self._projection.state_digest()):
            return FTS_HEALTH_LAGGING
        if self._read_only and self._projection_pinned:
            self._ro_health_result = FTS_HEALTH_CURRENT_AT_PROJECTION
            if self._ro_witness_cache is not None:
                if fts_witness is None:
                    fts_witness = self._fts_file_witness()
                if fts_witness is not None:
                    self._ro_witness_cache.setdefault("fts_health", {})[self._tokenizer] = (
                        fts_witness, FTS_HEALTH_CURRENT_AT_PROJECTION)
        return FTS_HEALTH_CURRENT_AT_PROJECTION

    # ======================================================================
    # 搜索 API（§13 / §14 / §15）
    # ======================================================================
    @staticmethod
    def literal_query(query):
        """安全 literal 化：用户输入 -> FTS5 双引号短语（内部引号加倍）。

        引号 / 星号 / 减号 / 括号 / NEAR / OR 等全部退化为字面量字符，
        杜绝 MATCH DSL 注入与 syntax error。
        """
        return '"' + query.replace('"', '""') + '"'

    @staticmethod
    def _eligibility_params(eligible_ids):
        """Freeze the caller's restriction once for the entire discovery operation."""
        if eligible_ids is None:
            return {}
        if not isinstance(eligible_ids, (list, tuple, set, frozenset)):
            raise FtsQueryError("eligible_ids 必须为实体 ID 集合")
        ids = tuple(eligible_ids)
        if any(not isinstance(eid, str) or not eid.strip() or "\x00" in eid for eid in ids):
            raise FtsQueryError("eligible_ids 必须包含有效的非空字符串")
        return {"eligible_ids": json.dumps(ids)}

    def search(self, query, allowed_room_scope=None, entity_types=None, limit=20,
               *, eligible_ids=None):
        """literal discovery search（v1 无 raw MATCH mode）。

        allowed_room_scope=None -> 默认 Detail Search 空间（GLOBAL +
        default_detail_search=true 的 ALWAYS/ACTIVE Room，schema 语义）；
        显式提供 room id 列表 -> 仅这些 Room 的 detail（CLOSED/ARCHIVED 必须
        显式列入才返回）。eligible_ids 在截断前进一步限定候选，None 不限制，
        空集合不返回候选。

        返回 candidates（entity_id / entity_type / rank / score / excerpt /
        room 元数据）+ index_state + scope_applied；绝不包含 current-answer
        资格类结论字段。
        """
        if not isinstance(query, str):
            raise FtsQueryError("query 必须为字符串")
        restriction = self._eligibility_params(eligible_ids)
        health = self.health()
        return self._search_validated(
            query, allowed_room_scope, entity_types, limit, health, **restriction)

    def search_many(self, queries, allowed_room_scope=None, entity_types=None, limit=20,
                    *, eligible_ids=None):
        """One closed discovery operation, with no validation proof escaping it.

        Both SQLite read transactions pin the full artifact contents (including
        metadata, checkpoint bindings, document digests and Room membership),
        not just a revision string. Health and all searches read those snapshots.
        After releasing them, data_version detects commits by other connections;
        file identity detects replacement and total_changes detects local writes.
        Any change rejects the entire result. The next operation always validates
        anew. Public single search retains its independent health check.
        """
        if not isinstance(queries, (list, tuple)) or any(
                not isinstance(query, str) for query in queries):
            raise FtsQueryError("queries 必须为字符串列表")
        queries = tuple(queries)
        restriction = self._eligibility_params(eligible_ids)
        if not queries:
            return []
        if self._read_only:
            self._projection.open()
        else:
            self._projection.create()
        self.open()
        connections = ((self._projection._conn, self._projection.db_path),
                       (self._conn, self.db_path))
        projection_conn = self._projection._conn
        # 外层只读会话 pin 住的快照（IR-C1-F01）：它本来就是这段读取要用的
        # 同一份内容，因此**不再另开**事务，也不再把它当成调用方借来的事务拒绝。
        pinned = self._projection_pinned and projection_conn.in_transaction
        # 其它调用方自己 BEGIN 的事务仍然必须拒绝：既不借用也不回滚（既有语义）。
        if not pinned and projection_conn.in_transaction:
            raise FtsIndexNotReadyError("FTS discovery operation requires independent transactions")
        if self._conn is not None and self._conn.in_transaction and self._conn is not projection_conn:
            # FTS 自身连接上残留的事务同样是"别人的事务"，不得吞掉。
            raise FtsIndexNotReadyError("FTS discovery operation requires independent transactions")
        own_transactions = [self._conn] if self._conn is not projection_conn else []
        before = tuple(self._search_snapshot_identity(conn, path)
                       for conn, path in connections)
        with ExitStack() as stack:
            for conn, _path in connections:
                if conn is projection_conn and pinned:
                    # 快照已由外层 pin；本操作只消费它，不结束它。
                    continue
                query_only = conn.execute("PRAGMA query_only").fetchone()[0]
                stack.callback(conn.execute, "PRAGMA query_only=%d" % query_only)
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                stack.callback(conn.rollback)
                own_transactions.append(conn)
                # BEGIN is deferred: an actual read pins each database snapshot.
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            health = self.health()
            results = [self._search_validated(
                query, allowed_room_scope, entity_types, limit, health, **restriction)
                for query in queries]
        # Check outside the read transactions: inside, data_version is snapshot-bound.
        # 只对**本操作自己开的事务**做这项检查；外层 pin 的快照没有可释放的事务，
        # 对它做同样检查会在"另一连接此刻恰好提交"时误报状态变化，因此用
        # `_assert_borrowed_snapshot_stable()` 以快照自身的绑定性代替。
        after = tuple(self._search_snapshot_identity(conn, path)
                      for conn, path in connections if conn in own_transactions)
        before_owned = tuple(identity for identity, (conn, _path)
                             in zip(before, connections) if conn in own_transactions)
        if before_owned != after:
            raise FtsIndexNotReadyError("FTS discovery state changed during operation")
        if pinned:
            self._assert_borrowed_snapshot_stable(projection_conn, before[0][4])
        return results

    def _assert_borrowed_snapshot_stable(self, conn, total_changes_before):
        """外层 pin 的快照在一次读取操作期间不得被本进程就地改写。

        `total_changes` 是**每连接**的本地写计数；快照被 pin 时不允许读连接写任何
        行，因此它必须保持不变。外部 writer 的新提交不进这段快照（这正是 pin 的
        意义），不构成"状态变化"。
        """
        if conn.total_changes != total_changes_before:
            raise FtsIndexNotReadyError("FTS discovery state changed during operation")

    @staticmethod
    def _search_snapshot_identity(conn, path):
        stat = os.stat(path)
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns,
                conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0])

    def _search_validated(self, query, allowed_room_scope, entity_types, limit, health,
                          *, eligible_ids=None):
        """Caller owns the health check and read scope. eligible_ids is a bound JSON array."""
        if health == FTS_HEALTH_UNAVAILABLE:
            raise FtsIndexNotReadyError("FTS UNAVAILABLE -> 无法搜索")
        if health == FTS_HEALTH_REBUILD_REQUIRED:
            raise FtsIndexNotReadyError("FTS REBUILD_REQUIRED -> 重建后才可搜索")
        if not query.strip():
            return self._empty_result(query, "query_is_blank", health)
        if not (isinstance(limit, int) and not isinstance(limit, bool)
                and 1 <= limit <= 500):
            raise FtsQueryError("limit 必须为 [1, 500] 内整数")
        if entity_types is not None:
            unknown = set(entity_types) - set(ENTITY_TYPES)
            if unknown:
                raise FtsQueryError("未知 entity_type: %s" % sorted(unknown))
        if health == FTS_HEALTH_EMPTY:
            return self._empty_result(query, "index_empty", health)
        rooms = self._room_context()
        if allowed_room_scope is None:
            scope_ids = sorted(
                rid for rid, (status, default_detail, _rtype) in rooms.items()
                if status in ("ALWAYS", "ACTIVE") and default_detail)
            scope_mode = "default"
        else:
            if not isinstance(allowed_room_scope, (list, tuple)):
                raise FtsQueryError("allowed_room_scope 必须为 room id 列表")
            scope_ids = list(dict.fromkeys(allowed_room_scope))
            scope_mode = "explicit"
        literal = self.literal_query(query)
        candidates = []
        if scope_ids:
            # R2：Room scope 过滤——单 Room 实体按 room_scope；RELATION 必须满足
            # required non-GLOBAL room set ⊆ allowed_room_scope（由派生表
            # search_document_rooms 机械判定，不靠逗号字符串）。GLOBAL（Room id 或
            # "GLOBAL" token）豁免 required 检查。
            global_id = self._global_room_id()
            exempt = [x for x in (global_id, GLOBAL_SCOPE_TOKEN) if x is not None]
            sql = (
                "SELECT sd.entity_id, sd.entity_type, sd.room_scope, sd.room_status,"
                " sd.lifecycle_status, bm25(fts5_discovery) AS score,"
                " snippet(fts5_discovery, 1, '<em>', '</em>', '…', 24) AS excerpt"
                " FROM fts5_discovery"
                " JOIN search_documents sd ON sd.rowid = fts5_discovery.rowid"
                " WHERE fts5_discovery MATCH ?")
            params = [literal]
            # Trigram MATCH cannot represent a two-character phrase. Exact
            # substring lookup only within an explicit eligibility set keeps
            # this path scoped; it has no BM25 score or generated snippet.
            if eligible_ids is not None and self._tokenizer == "trigram" and len(query) == 2:
                sql = (
                    "SELECT sd.entity_id, sd.entity_type, sd.room_scope, sd.room_status,"
                    " sd.lifecycle_status, 0.0 AS score, '' AS excerpt"
                    " FROM search_documents sd WHERE instr(sd.searchable_text, ?) > 0")
                params = [query]
            if eligible_ids is not None:
                # One parameter regardless of set size, with no writes to either snapshot.
                sql += " AND sd.entity_id IN (SELECT value FROM json_each(?))"
                params.append(eligible_ids)
            if entity_types is not None:
                sql += " AND sd.entity_type IN (%s)" % ",".join("?" * len(entity_types))
                params += list(entity_types)
            scope_placeholders = ",".join("?" * len(scope_ids))
            sql += (
                " AND ("
                "  (sd.entity_type != 'RELATION' AND sd.room_scope IN (%s))"
                "  OR (sd.entity_type = 'RELATION' AND NOT EXISTS ("
                "    SELECT 1 FROM search_document_rooms sdr"
                "    WHERE sdr.entity_id = sd.entity_id"
                "      AND sdr.room_id NOT IN (%s)"
                "      AND sdr.room_id NOT IN (%s))))"
                % (scope_placeholders, scope_placeholders, ",".join("?" * len(exempt))))
            params += scope_ids + scope_ids + exempt
            sql += " ORDER BY score, sd.entity_id LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            for position, row in enumerate(rows, start=1):
                candidates.append({
                    "entity_id": row["entity_id"],
                    "entity_type": row["entity_type"],
                    "rank": position,
                    "score": row["score"],
                    "excerpt": row["excerpt"] or "",
                    "room_scope": row["room_scope"],
                    "room_status": row["room_status"],
                    "lifecycle_status": row["lifecycle_status"],
                })
        meta = self._load_metadata()
        return {
            "query": query,
            "literal_query": literal,
            "candidates": candidates,
            "scope_applied": {"mode": scope_mode, "rooms": scope_ids},
            "index_state": {
                "health": health,
                "fts_schema_version": meta["fts_schema_version"],
                "tokenizer": meta["tokenizer"],
                "last_indexed_sequence": meta["last_indexed_sequence"],
                "source_projection_state_digest": meta["source_projection_state_digest"],
                "source_checkpoint_digest": meta["source_checkpoint_digest"],
                "source_canonical_revision": meta["source_canonical_revision"],
            },
            "note": "candidate discovery only；current-answer eligibility / authority /"
                    " as_of 必须由调用方读取 canonical entity 后独立裁决",
        }

    def _empty_result(self, query, reason, health):
        meta = None
        if health not in (FTS_HEALTH_EMPTY, FTS_HEALTH_UNAVAILABLE):
            try:
                meta = self._load_metadata()
            except FtsMetadataCorruptError:
                meta = None
        index_state = {
            "health": health,
            "fts_schema_version": FTS_SCHEMA_VERSION,
            "tokenizer": self._tokenizer,
            "last_indexed_sequence": meta["last_indexed_sequence"] if meta else 0,
            "source_projection_state_digest": (
                meta["source_projection_state_digest"] if meta else None),
            "source_checkpoint_digest": meta["source_checkpoint_digest"] if meta else None,
            "source_canonical_revision": meta["source_canonical_revision"] if meta else None,
        }
        return {
            "query": query,
            "literal_query": self.literal_query(query),
            "candidates": [],
            "scope_applied": None,
            "index_state": index_state,
            "note": "candidate discovery only；current-answer eligibility / authority /"
                    " as_of 必须由调用方读取 canonical entity 后独立裁决；reason=%s" % reason,
        }
