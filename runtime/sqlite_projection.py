"""SQLite Deterministic Projection v0.1（GOAL-EMH-2）。

最高原则（冻结架构 OPTION D）：
  Event Journal = Canonical Truth
  SQLite        = Derived Projection
  Journal -> SQLite 是唯一方向；SQLite 永不反向成为事实生成机制。
  SQLite 内容是丢弃资产：可以删除、可以重建、不能成为 canonical_revision authority。

投影语义：
- canonical_entities 表物化当前 canonical state：canonical_json 保存当前完整
  canonical entity（JCS 序列化）。领域结构事实源仍是冻结 JSON Schema
  （schema/v0.1/*.schema.json），SQLite 不重新定义 Memory/Decision/... 字段。
- projection_metadata 单行（id=1）记录投影自身运行状态：projection_schema_version
  （SQLite 表结构版本，独立于 canonical_schema_version）/ last_applied_sequence /
  last_event_id / last_event_digest / source_checkpoint_digest /
  source_canonical_revision / state_digest / rebuilt_at / updated_at。
- 每个事件 = 一个 SQLite 事务（entity upsert + state_digest 重算 + metadata 推进
  原子；COMMIT 前崩溃 = not applied，§16 Crash Consistency）。
- 严格增量：next_sequence == last_applied_sequence + 1，否则
  PROJECTION_SEQUENCE_MISMATCH -> STOP / REBUILD_REQUIRED（不用 INSERT OR IGNORE
  掩盖事件顺序问题）。
- state_digest 每次从事务内的 SQLite 实体集读回计算（§10），与
  checkpoint.state_digest 必须机械相等，否则 PROJECTION_STATE_MISMATCH。
- 事件域过渡逻辑与 FULL frozen schema validation 复用 CanonicalState
  （runtime/state.py 与 runtime/schema_gate.py），不复制第二套领域逻辑。

SQLite WAL 只是 SQLite 自身的事务实现细节，与 Canonical Event Journal 完全无关。
"""
import hashlib
import json
import os
import sqlite3
import struct
import threading
from functools import lru_cache
import time
from datetime import datetime, timezone
from pathlib import Path

from .envelope import (
    ENTITY_TYPES,
    EVENT_SCHEMA_VERSION,
    EVENT_TYPES,
    ID_FIELD_BY_TYPE,
    REQUIRED_ENVELOPE_FIELDS,
    RUNTIME_COUNTER_MAX,
)
from .ids import SHA256_RE
from .jcs import canonical_json, jcs_sha256_hex
from .journal import JournalStore
from .schema_gate import SchemaGate
from .state import CanonicalState, aggregate_digest_of, entity_digest_of
from .envelope import event_version
from .state_commitment import COMMITMENT_EVENT

DEFAULT_DB_FILENAME = "canonical_projection.sqlite3"

# Pure-function memoization: exact immutable canonical_json string -> raw 32-byte
# entity_digest_of(json.loads(s)). Any single-character tamper produces a new key
# and recomputes fresh, preserving 100% of tamper-detection coverage.
@lru_cache(maxsize=8192)
def _entity_digest_from_canonical_json(raw_json):
    """Pure deterministic SHA-256 H1 digest of an exact canonical_json string."""
    entity = json.loads(raw_json)
    if not isinstance(entity, dict):
        raise ValueError("canonical_json is not an object")
    return entity_digest_of(entity)

# projection_schema_version 描述 SQLite 自己的表结构版本（与 canonical 0.1 完全独立）
PROJECTION_SCHEMA_VERSION = 1
CANONICAL_SCHEMA_VERSION = "0.1"
_READ_SNAPSHOT_ATTEMPTS = 2
# SQLite adds and removes the -wal/-shm companion pair one file at a time, so a
# concurrent open or release can briefly leave the set unclassifiable.  That is
# an in-flight state, not an ambiguous one, so a read waits a bounded interval
# for it to settle.  The budget bounds the added latency; a set that is still
# unclassifiable when it expires keeps the original fail-closed result.
_READ_SIDECAR_SETTLE_SECONDS = 2.0
_READ_SIDECAR_POLL_SECONDS = 0.002
# Hard ceiling on classification/read attempts so a continuously mutating
# database fails closed instead of spinning for the whole settle budget.
_READ_SNAPSHOT_ATTEMPT_CAP = 512

# §13 Projection Health State（G1 七态，不用模糊 bool）
HEALTH_EMPTY = "EMPTY"
HEALTH_CURRENT_AT_CHECKPOINT = "CURRENT_AT_CHECKPOINT"
HEALTH_CURRENT_UNCHECKPOINTED = "CURRENT_UNCHECKPOINTED"
HEALTH_LAGGING = "LAGGING"
HEALTH_REBUILD_REQUIRED = "REBUILD_REQUIRED"
HEALTH_CORRUPTED = "CORRUPTED"
HEALTH_UNSUPPORTED_SCHEMA = "UNSUPPORTED_SCHEMA"


class ProjectionError(Exception):
    """SQLite Projection 层错误基类。"""


class ProjectionReadOnlyError(ProjectionError):
    """Read-only projection cannot obtain a safe snapshot or perform writes."""


class ProjectionSequenceMismatchError(ProjectionError):
    """PROJECTION_SEQUENCE_MISMATCH：期望 last_applied_sequence + 1 但收到其他值。"""


class ProjectionPreviousDigestMismatchError(ProjectionError):
    """事件 previous_event_digest 与投影记录的前驱 digest 不一致。"""


class ProjectionStateMismatchError(ProjectionError):
    """PROJECTION_STATE_MISMATCH：投影 state_digest 与 checkpoint.state_digest 不一致。"""


class CheckpointBindingError(ProjectionError):
    """checkpoint 绑定条件不满足（sequence / last_event_digest 不一致）。"""


class ProjectionMetadataCorruptError(ProjectionError):
    """projection metadata 损坏（字段非法）-> REBUILD_REQUIRED。"""


class ProjectionUnsupportedSchemaError(ProjectionError):
    """projection_schema_version / canonical_schema_version 不被本 runtime 支持。"""


class ProjectionEventRejectedError(ProjectionError):
    """事件被投影拒绝（envelope 非法 / digest 自校验失败 / 域逻辑拒绝）。"""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _file_generation(path):
    """Exact main-file generation around one complete content read."""
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        digest_hex = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())

    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size,
                st.st_mtime_ns, st.st_ctime_ns)

    return identity(before), identity(after), digest_hex


def _copy_decoded_json(value):
    """Detach mutable containers from decoded JSON trees; leaves are immutable."""
    if type(value) is dict:
        return {k: _copy_decoded_json(v) for k, v in value.items()}
    if type(value) is list:
        return [_copy_decoded_json(v) for v in value]
    return value


def _stat_id(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _pre_snapshot_marker(db_path):
    """Capture pre-BEGIN main-file stat and full WAL SHA-256 (returns None if indeterminate)."""
    try:
        if os.path.exists(db_path + "-journal"):
            return None
        db_id = _stat_id(os.stat(db_path))
    except OSError:
        return None
    wal_path = db_path + "-wal"
    try:
        with open(wal_path, "rb") as wf:
            wb = _stat_id(os.fstat(wf.fileno()))
            if wb[2] == 0:
                wal_sha = None
            else:
                wal_sha = hashlib.file_digest(wf, "sha256").hexdigest()
            wa = _stat_id(os.fstat(wf.fileno()))
            if wb != wa:
                return None
            wal_id = wb
    except FileNotFoundError:
        wal_id = None
        wal_sha = None
    except OSError:
        return None
    return (db_id, wal_id, wal_sha)


def _full_db_wal_signature(db_path):
    """Full cryptographic SHA-256 over EVERY byte of main DB and WAL sidecar.

    Zero head/tail sampling and zero metadata-only trust: any 1-byte tamper
    anywhere in canonical_projection.sqlite3 or its -wal produces a new key.
    """
    norm = os.path.normcase(os.path.abspath(db_path))
    try:
        if os.path.exists(db_path + "-journal"):
            return None
        with open(db_path, "rb") as df:
            db_before = _stat_id(os.fstat(df.fileno()))
            db_sha = hashlib.file_digest(df, "sha256").hexdigest()
            db_after = _stat_id(os.fstat(df.fileno()))
            if db_before != db_after:
                return None
    except OSError:
        return None
    wal_path = db_path + "-wal"
    try:
        with open(wal_path, "rb") as wf:
            wb = _stat_id(os.fstat(wf.fileno()))
            if wb[2] == 0:
                wal_sha = None
            else:
                wal_sha = hashlib.file_digest(wf, "sha256").hexdigest()
            wa = _stat_id(os.fstat(wf.fileno()))
            if wb != wa:
                return None
            wal_id = wb
    except FileNotFoundError:
        wal_id = None
        wal_sha = None
    except OSError:
        return None
    return (norm, db_sha, wal_sha, db_before, wal_id)


_proj_cache_lock = threading.Lock()
_proj_verified_cache = {}  # (norm_db_path, db_sha, wal_sha) -> verified snapshot entry
_proj_cache_max = 4
_proj_cache_min_entities = 50


def _proj_cache_put(norm_db_path, db_sha, wal_sha, entry):
    key = (norm_db_path, db_sha, wal_sha)
    with _proj_cache_lock:
        if len(_proj_verified_cache) >= _proj_cache_max and key not in _proj_verified_cache:
            _proj_verified_cache.pop(next(iter(_proj_verified_cache)))
        _proj_verified_cache[key] = entry


def _proj_cache_get(norm_db_path, db_sha, wal_sha):
    with _proj_cache_lock:
        return _proj_verified_cache.get((norm_db_path, db_sha, wal_sha))


def _proj_cache_evict_path(db_path):
    norm = os.path.normcase(os.path.abspath(db_path))
    with _proj_cache_lock:
        for k in [k for k in _proj_verified_cache if k[0] == norm]:
            _proj_verified_cache.pop(k, None)


def _sidecar_paths(database):
    return (Path(str(database) + "-wal"),
            Path(str(database) + "-shm"),
            Path(str(database) + "-journal"))


def _wal_size(wal):
    """Size of the WAL companion; 0 when absent, None when it cannot be read.

    An absent WAL and a zero-length WAL are equivalent for read safety: neither
    carries a committed frame, so neither can be silently ignored.  This mirrors
    the rule already used for read-view generation in
    console/console_runtime/canonical.py ("Empty and absent both contain no new
    committed frames").
    """
    try:
        return wal.stat().st_size
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _unsafe_sidecar_state(database):
    """Classify the companion set as a hazard, as indeterminate, or as safe.

    The outcomes are mechanically different, and only the first is a hazard a
    read can never absorb:

    - a rollback journal: read-only recovery would have to write the main file;
    - a WAL that carries frames while its SHM companion is missing: those frames
      are the only copy of committed state and their reader index is gone;
    - an unreadable WAL companion: the set cannot be classified right now, which
      is what a concurrent add/remove of the pair looks like;
    - anything else -- no WAL, a zero-length WAL, or a WAL paired with its SHM --
      is a set SQLite reads without creating recovery state.  Measured directly:
      every one of those shapes returns the committed rows under mode=ro.

    Returns (kind, reason) with kind in {"hazard", "indeterminate", "safe"}.
    """
    wal, shm, rollback = _sidecar_paths(database)
    if rollback.exists():
        return "hazard", "unsafe rollback journal recovery sidecar state"
    if shm.exists():
        return "safe", None
    size = _wal_size(wal)
    if size is None:
        return "indeterminate", "unreadable WAL recovery sidecar state"
    if size > 0:
        return "hazard", "unsafe lone WAL recovery sidecar state"
    return "safe", None


def _raise_read_snapshot(error_type, label, reason):
    raise error_type(
        "READ_SNAPSHOT_UNAVAILABLE: unsafe %s recovery sidecar state (%s)"
        % (label, reason))


def _sidecar_mode(database, error_type, label):
    """Read-safe classification of the companion set, or fail closed.

    "live" means a WAL companion exists and may carry committed frames, so the
    WAL-aware read-only path is required.  "quiet" means no committed frame can
    exist outside the main file, so the main file alone is read.
    """
    _wal, shm, _rollback = _sidecar_paths(database)
    kind, reason = _unsafe_sidecar_state(database)
    if kind != "safe":
        _raise_read_snapshot(error_type, label, reason)
    return "live" if shm.exists() else "quiet"


def _open_read_only_snapshot(database, error_type, label):
    """Open and pin a snapshot whose quiet classification is generation-bound.

    The returned connection owns an active read transaction.  Its first SELECT
    has established the SQLite snapshot.  A caller may perform its initial
    reads in that transaction and must then ROLLBACK it (``close()`` does).

    MUST NOT COMMIT: committing ends the pinned read transaction and every
    later SELECT on that connection re-establishes a **new** snapshot, so a
    verified-then-consumed read would mix generations (IR-C1-F01).

    A companion set that cannot be classified yet -- which is what a concurrent
    add or remove of the -wal/-shm pair looks like -- is waited out rather than
    rejected, and a quiet snapshot invalidated by a concurrent change is retried
    rather than reported as a terminal failure.  Both waits are bound to the
    companion set and the main-file generation, so they follow real machine
    conditions.  A set that is genuinely hazardous (a rollback journal, or a WAL
    carrying committed frames with no SHM companion) still fails closed on the
    first attempt.
    """
    if not database.is_file():
        raise error_type(
            "DERIVED_STORE_UNAVAILABLE: %s database does not exist" % label)

    deadline = time.monotonic() + _READ_SIDECAR_SETTLE_SECONDS
    attempts = 0
    quiet_attempts = 0
    while True:
        attempts += 1
        if attempts > _READ_SNAPSHOT_ATTEMPT_CAP:
            raise error_type(
                "READ_SNAPSHOT_UNAVAILABLE: %s did not settle into a readable"
                " snapshot" % label)
        kind, reason = _unsafe_sidecar_state(database)
        if kind == "indeterminate":
            # The pair is being added or removed one file at a time.  Wait for
            # it to settle; the deadline bounds how long an ambiguous set may
            # delay the read.
            if time.monotonic() >= deadline:
                _raise_read_snapshot(error_type, label, reason)
            time.sleep(_READ_SIDECAR_POLL_SECONDS)
            continue
        if kind == "hazard":
            # No waiting can make this set readable.
            _raise_read_snapshot(error_type, label, reason)
        mode = _sidecar_mode(database, error_type, label)
        before = _file_generation(database) if mode == "quiet" else None
        if mode == "quiet":
            quiet_attempts += 1
        query = "?mode=ro" if mode == "live" else "?mode=ro&immutable=1"
        try:
            conn = sqlite3.connect(database.resolve().as_uri() + query, uri=True)
        except sqlite3.Error as exc:
            if mode == "quiet":
                try:
                    changed = (_sidecar_mode(database, error_type, label) != "quiet"
                               or _file_generation(database) != before)
                except (OSError, error_type):
                    changed = False
                if changed and quiet_attempts < _READ_SNAPSHOT_ATTEMPTS:
                    continue
            raise error_type(
                "READ_SNAPSHOT_UNAVAILABLE: %s read-only open failed: %s"
                % (label, exc)) from exc
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None
        try:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA busy_timeout=2000")
            conn.execute("BEGIN")
            # BEGIN is deferred.  This read, not connect(), establishes the
            # snapshot whose generation is checked below.
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            if mode == "quiet":
                try:
                    settled = (_sidecar_mode(database, error_type, label) == "quiet"
                               and _file_generation(database) == before)
                except error_type:
                    # The set moved to the WAL-aware shape while the quiet
                    # snapshot was pinned.  That snapshot cannot be shown to
                    # include those frames, so it is not returned.
                    settled = False
                if not settled:
                    conn.execute("ROLLBACK")
                    conn.close()
                    # A concurrent change invalidated a quiet snapshot.  Re-read
                    # in whatever shape the database now has.  The attempt cap
                    # above keeps a continuously mutating database bounded, so a
                    # genuinely busy writer still fails closed instead of
                    # spinning.
                    if (quiet_attempts >= _READ_SNAPSHOT_ATTEMPTS
                            or time.monotonic() >= deadline):
                        raise error_type(
                            "READ_SNAPSHOT_UNAVAILABLE: %s changed before the"
                            " read snapshot" % label)
                    continue
            return conn
        except BaseException:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            finally:
                conn.close()
            raise


class SQLiteProjection:
    """可丢弃、可重建的 SQLite 物化投影（Journal -> SQLite 单向派生）。"""

    def __init__(self, data_dir, journal_mode="WAL", *, read_only=False):
        self.data_dir = data_dir
        self.db_path = os.path.join(data_dir, DEFAULT_DB_FILENAME)
        if journal_mode not in ("WAL", "DELETE"):
            raise ProjectionError("不支持的 SQLite journal_mode: %r（仅 WAL / DELETE）" % journal_mode)
        self._journal_mode = journal_mode
        self._read_only = bool(read_only)
        self._conn = None
        self._schema_gate = SchemaGate()
        self._state = CanonicalState(schema_gate=self._schema_gate)
        # Pinned read-only snapshot caches: populated lazily during an open
        # read-only transaction (MVCC snapshot is immutable until ROLLBACK)
        # and cleared unconditionally on close(). Never used in write mode.
        self._ro_entities_rows = None
        self._ro_entities_by_id = None
        self._ro_parsed_entities = None
        self._ro_verified_entry = None
        self._ro_pre_marker = None
        self._ro_metadata = None
        self._ro_metadata_loaded = False
        self._ro_witness_cache = None
        self._ro_verify_result = None
        self._ro_state_digest = None
        self._rw_verified_dv = None
        self._rw_verified_result = None
        self._rw_state_digest_dv = None
        self._rw_state_digest = None
        self._rw_cached_snap = None

    def _invalidate_write_caches(self):
        self._rw_verified_dv = None
        self._rw_verified_result = None
        self._rw_state_digest_dv = None
        self._rw_state_digest = None
        self._rw_state_token = None
        self._rw_cached_snap = None

    def _try_attach_verified_ro_cache(self, pre_marker):
        """Attach a full-file-SHA-256 verified snapshot to this pinned RO transaction."""
        self._ro_pre_marker = pre_marker
        if pre_marker is None or self._conn is None or not self._read_only:
            return None
        try:
            meta = self._load_metadata(self._conn)
        except Exception:
            return None
        sig = _full_db_wal_signature(self.db_path)
        if sig is None:
            return None
        norm, db_sha, wal_sha, db_id, wal_id = sig
        if (db_id, wal_id, wal_sha) != pre_marker:
            return None
        entry = _proj_cache_get(norm, db_sha, wal_sha)
        if entry is None or entry["meta"] != meta:
            return None
        self._ro_verified_entry = entry
        self._ro_metadata = entry["meta"].copy()
        self._ro_metadata_loaded = True
        self._ro_entities_rows = entry["rows_dicts"]
        self._ro_entities_by_id = entry["rows_by_id"]
        self._ro_parsed_entities = entry["parsed_entities"]
        self._ro_verify_result = (True, ())
        self._ro_state_digest = entry["state_digest"]
        return entry

    def _try_load_verified_rw_cache(self):
        """Fast-path state restore for RW open using full-file SHA-256 verification."""
        if self._conn is None or self._read_only:
            return False
        pre_marker = _pre_snapshot_marker(self.db_path)
        if pre_marker is None:
            return False
        try:
            meta = self._load_metadata(self._conn)
        except Exception:
            return False
        sig = _full_db_wal_signature(self.db_path)
        if sig is None:
            return False
        norm, db_sha, wal_sha, db_id, wal_id = sig
        if (db_id, wal_id, wal_sha) != pre_marker:
            return False
        entry = _proj_cache_get(norm, db_sha, wal_sha)
        if entry is None or entry["meta"] != meta:
            return False
        state = CanonicalState(schema_gate=self._schema_gate)
        detached_items = [
            (eid, etype, _copy_decoded_json(ent), cjson, raw_dig)
            for eid, etype, ent, _edig, raw_dig, cjson in entry["parsed_entities"]
        ]
        state.restore_bulk(detached_items)
        self._state = state
        tok = self._rw_mutation_token()
        self._rw_state_token = tok
        self._rw_verified_dv = tok
        self._rw_verified_result = (True, ())
        self._rw_state_digest_dv = tok
        self._rw_state_digest = entry["state_digest"]
        self._rw_cached_snap = {
            "token": tok,
            "meta": entry["meta"].copy(),
            "rows_by_id": dict(entry["rows_by_id"]),
            "parsed_by_id": {item[0]: item for item in entry["parsed_entities"]},
            "state_digest": entry["state_digest"],
            "embedded_digests_ok": entry["embedded_digests_ok"],
        }
        return True

    # ======================================================================
    # 生命周期：open / create / close / discard
    # ======================================================================
    def open(self, *, _skip_ro_state_restore=False):
        """连接 SQLite 文件（不存在则创建空文件）+ PRAGMA 配置 + 从表恢复内存状态。

        PRAGMA：journal_mode（WAL/DELETE）、synchronous=FULL、foreign_keys=ON。
        SQLite WAL 只是 SQLite 自身事务实现细节，≠ Canonical Event Journal。
        """
        if self._conn is not None:
            return
        if self._read_only:
            self._open_read_only(_skip_state_restore=_skip_ro_state_restore)
            return
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            conn = sqlite3.connect(self.db_path)
        except sqlite3.Error as exc:
            raise ProjectionError("SQLite 连接失败（CORRUPTED）: %s" % exc) from exc
        conn.row_factory = sqlite3.Row
        conn.isolation_level = None  # 手动管理事务（BEGIN IMMEDIATE / COMMIT / ROLLBACK）
        try:
            cur = conn.execute("PRAGMA journal_mode=%s" % self._journal_mode)
            cur.fetchall()
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=2000")  # 锁竞争：明确等待语义而非默认 5s
        except sqlite3.Error:
            # 文件格式损坏等 DatabaseError 原样传播（health -> CORRUPTED）
            conn.close()
            raise
        self._conn = conn
        if not self._try_load_verified_rw_cache():
            self._rw_state_token = self._rw_mutation_token()
            self._restore_state()

    def _open_read_only(self, *, _skip_state_restore=False):
        """Open an existing consistent SQLite snapshot without creating state.

        A database with no WAL companion is opened as an immutable read-only
        main-file snapshot with no journal-mode PRAGMA: no committed frame can
        exist outside the main file, so nothing can be silently ignored.  A
        zero-length WAL companion is treated the same way -- it carries no
        frame.  For a WAL that may carry frames, the reader coordinates through
        the existing SHM and sees committed WAL frames.

        Only two companion shapes stay terminal: a rollback journal, and a WAL
        that carries frames while its SHM index is missing.  immutable=1 is
        never used when WAL frames exist because it can silently ignore them.
        A pair that is merely mid-release is waited out, not rejected; see
        _open_read_only_snapshot.

        **The pinned read transaction is held for the whole read-only
        lifetime** (IR-C1-F01).  A verified read must consume exactly the
        snapshot that was verified; releasing it after the restore would let a
        concurrent writer commit between verification and consumption and the
        reader would then serve unverified rows under the old authority label.
        The transaction is ended by ROLLBACK in ``close()``.
        """
        database = Path(self.db_path)
        pre_marker = _pre_snapshot_marker(self.db_path)
        conn = _open_read_only_snapshot(
            database, ProjectionReadOnlyError, "SQLite projection")
        try:
            self._conn = conn
            attached = self._try_attach_verified_ro_cache(pre_marker)
            if not _skip_state_restore:
                if attached is not None:
                    state = CanonicalState(schema_gate=self._schema_gate)
                    state.restore_bulk([
                        (eid, etype, _copy_decoded_json(ent), cjson, raw_dig)
                        for eid, etype, ent, _edig, raw_dig, cjson in attached["parsed_entities"]
                    ])
                    self._state = state
                else:
                    self._restore_state()
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            self._conn = None
            raise

    def _restore_state(self, conn=None):
        """从 canonical_entities 表恢复 in-memory 域状态（行已通过 gate/digest 验证）。

        conn 参数供 BEGIN IMMEDIATE 之后的事务内重建（G2：apply 前基于最新
        已提交状态重建，杜绝实例持有的 stale 内存）。
        """
        conn = conn if conn is not None else self._conn
        state = CanonicalState(schema_gate=self._schema_gate)
        try:
            rows = conn.execute(
                "SELECT entity_id, entity_type, canonical_json FROM canonical_entities").fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            if self._read_only:
                raise ProjectionReadOnlyError(
                    "DERIVED_STORE_UNAVAILABLE: projection schema does not exist") from exc
            rows = []  # 表尚未创建（全新文件）
        for row in rows:
            try:
                entity = json.loads(row["canonical_json"])
            except json.JSONDecodeError as exc:
                raise ProjectionError(
                    "投影行 %s canonical_json 损坏 -> REBUILD_REQUIRED" % row["entity_id"]) from exc
            state.restore_entity(row["entity_id"], row["entity_type"], entity, _already_cloned=True)
        self._state = state

    def create(self):
        """初始化投影：连接 -> create tables -> projection metadata = EMPTY。

        幂等：表已存在则不动；metadata 行缺失则创建 EMPTY 行。绝不生成
        Canonical Event（初始化 SQLite 本身不是 engineering memory event）。
        """
        self._assert_writable("create")
        self.open()
        type_check = ", ".join("'%s'" % t for t in ENTITY_TYPES)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS canonical_entities ("
            "  entity_id        TEXT PRIMARY KEY,"
            "  entity_type      TEXT NOT NULL CHECK (entity_type IN (%s)),"
            "  schema_version   TEXT NOT NULL,"
            "  canonical_json   TEXT NOT NULL,"
            "  entity_digest    TEXT NOT NULL CHECK (length(entity_digest) = 64),"
            "  created_sequence INTEGER NOT NULL CHECK (created_sequence >= 0),"
            "  updated_sequence INTEGER NOT NULL CHECK (updated_sequence >= 0))" % type_check)
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS projection_metadata ("
            "  id                        INTEGER PRIMARY KEY CHECK (id = 1),"
            "  projection_schema_version INTEGER NOT NULL,"
            "  canonical_schema_version  TEXT NOT NULL,"
            "  last_applied_sequence     INTEGER NOT NULL,"
            "  last_event_id             TEXT,"
            "  last_event_digest         TEXT,"
            "  source_checkpoint_digest  TEXT,"
            "  source_canonical_revision TEXT,"
            "  state_digest              TEXT,"
            "  rebuilt_at                TEXT,"
            "  updated_at                TEXT)")
        self._ensure_metadata_row()

    def _ensure_metadata_row(self):
        """EMPTY metadata：id=1 / projection_schema_version / canonical_schema_version / seq=0。"""
        if self._conn.execute("SELECT id FROM projection_metadata WHERE id = 1").fetchone() is None:
            self._conn.execute(
                "INSERT INTO projection_metadata (id, projection_schema_version,"
                " canonical_schema_version, last_applied_sequence)"
                " VALUES (1, ?, ?, 0)",
                (PROJECTION_SCHEMA_VERSION, CANONICAL_SCHEMA_VERSION))

    def close(self):
        """关闭连接（幂等）。

        只读连接持有为整段读取而 pin 住的读事务（IR-C1-F01）；关闭前显式
        ROLLBACK，使"验证的快照"与"消费的内容"在同一段事务内结束。ROLLBACK
        只是结束读事务，不写 canonical、不改投影字节。
        """
        post_close_snap = None
        if (not self._read_only and self._conn is not None
                and self._rw_cached_snap is not None
                and self._rw_cached_snap.get("bound_checkpoint")
                and len(self._rw_cached_snap["rows_by_id"]) >= _proj_cache_min_entities):
            try:
                if (not self._conn.in_transaction
                        and self._rw_cached_snap["token"] == self._rw_mutation_token()):
                    post_close_snap = self._rw_cached_snap
            except sqlite3.Error:
                post_close_snap = None
        self._ro_entities_rows = None
        self._ro_entities_by_id = None
        self._ro_parsed_entities = None
        self._ro_verified_entry = None
        self._ro_pre_marker = None
        self._ro_metadata = None
        self._ro_metadata_loaded = False
        self._ro_witness_cache = None
        self._ro_verify_result = None
        self._ro_state_digest = None
        self._invalidate_write_caches()
        if self._conn is not None:
            conn = self._conn
            self._conn = None
            if self._read_only and conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # 结束读事务失败不影响句柄释放；连接随后的 close 会兜底
            conn.close()
        if post_close_snap is not None:
            # Closing the last WAL connection checkpoints -wal into the main DB
            # file; publish the settled on-disk (db_sha, wal_sha) so subsequent
            # read-only consumers hit immediately.
            pre_m = _pre_snapshot_marker(self.db_path)
            if pre_m is not None and pre_m != post_close_snap.get("published_marker"):
                sig = _full_db_wal_signature(self.db_path)
                if sig is not None:
                    norm, db_sha, wal_sha, db_id, wal_id = sig
                    if (db_id, wal_id, wal_sha) == pre_m:
                        ordered_ids = sorted(post_close_snap["rows_by_id"])
                        rows_dicts = tuple(post_close_snap["rows_by_id"][eid] for eid in ordered_ids)
                        parsed_entities = tuple(post_close_snap["parsed_by_id"][eid] for eid in ordered_ids)
                        _proj_cache_put(norm, db_sha, wal_sha, {
                            "meta": post_close_snap["meta"].copy(),
                            "rows_dicts": rows_dicts,
                            "rows_by_id": dict(post_close_snap["rows_by_id"]),
                            "parsed_entities": parsed_entities,
                            "state_digest": post_close_snap["state_digest"],
                            "embedded_digests_ok": post_close_snap["embedded_digests_ok"],
                        })

    def discard(self):
        """丢弃投影：关闭连接并删除 SQLite 文件（含 WAL/SHM/journal 残留）。

        SQLite 不是 canonical asset——删除后必须能由 Journal 重建。
        """
        self._assert_writable("discard")
        self.close()
        _proj_cache_evict_path(self.db_path)
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.db_path + suffix
            try:
                os.remove(path)
            except FileNotFoundError:
                pass

    # ======================================================================
    # 查询
    # ======================================================================
    def metadata(self):
        """返回投影 metadata dict（副本）；行缺失返回 None。"""
        self.open()
        if self._read_only and self._ro_metadata_loaded:
            return None if self._ro_metadata is None else self._ro_metadata.copy()
        row = self._conn.execute("SELECT * FROM projection_metadata WHERE id = 1").fetchone()
        meta = None if row is None else dict(row)
        if self._read_only:
            self._ro_metadata = meta
            self._ro_metadata_loaded = True
            return None if meta is None else meta.copy()
        return meta

    def entities_parsed(self):
        """Return detached entities from this connection's current read."""
        self.open()
        if self._read_only and self._ro_parsed_entities is not None:
            return [
                (eid, etype, _copy_decoded_json(ent), edig)
                for eid, etype, ent, edig, _raw_dig, _cjson in self._ro_parsed_entities
            ]
        if (not self._read_only and self._rw_cached_snap is not None
                and not self._conn.in_transaction
                and self._rw_cached_snap["token"] == self._rw_mutation_token()):
            snap = self._rw_cached_snap
            return [
                (eid, etype, _copy_decoded_json(ent), edig)
                for eid in sorted(snap["parsed_by_id"])
                for (_e, etype, ent, edig, _raw_dig, _cjson) in (snap["parsed_by_id"][eid],)
            ]
        rows = self.entities()
        try:
            return [
                (row["entity_id"], row["entity_type"], json.loads(row["canonical_json"]),
                 row["entity_digest"])
                for row in rows
            ]
        except json.JSONDecodeError:
            # The ReadModel builder reports the identity of the malformed row.
            return None

    def entities(self):
        """canonical_entities 全量行（按 entity_id 排序；投影逻辑状态物化）。"""
        self.open()
        if self._read_only and self._ro_entities_rows is not None:
            return [r.copy() for r in self._ro_entities_rows]
        if (not self._read_only and self._rw_cached_snap is not None
                and not self._conn.in_transaction
                and self._rw_cached_snap["token"] == self._rw_mutation_token()):
            snap = self._rw_cached_snap
            return [snap["rows_by_id"][eid].copy() for eid in sorted(snap["rows_by_id"])]
        rows = self._conn.execute(
            "SELECT entity_id, entity_type, schema_version, canonical_json, entity_digest,"
            " created_sequence, updated_sequence FROM canonical_entities"
            " ORDER BY entity_id").fetchall()
        materialized = [dict(r) for r in rows]
        if self._read_only:
            self._ro_entities_rows = tuple(materialized)
            self._ro_entities_by_id = {r["entity_id"]: r for r in self._ro_entities_rows}
            return [r.copy() for r in self._ro_entities_rows]
        return materialized

    def get_entity(self, entity_id):
        if self._read_only and self._ro_entities_by_id is not None:
            found = self._ro_entities_by_id.get(entity_id)
            return None if found is None else found.copy()
        row = self._conn.execute(
            "SELECT entity_id, entity_type, schema_version, canonical_json, entity_digest,"
            " created_sequence, updated_sequence FROM canonical_entities WHERE entity_id = ?",
            (entity_id,)).fetchone()
        return None if row is None else dict(row)

    def state_digest(self):
        """§10：从 SQLite canonical_entities 读回 -> H4 aggregate state_digest。"""
        if self._read_only and self._conn is not None:
            if self._ro_state_digest is not None:
                return self._ro_state_digest
            rows = self._conn.execute(
                "SELECT entity_id, entity_type, canonical_json FROM canonical_entities").fetchall()
            digest = self._h4_from_rows(rows)
            self._ro_state_digest = digest
            return digest
        self.open()
        token = None if self._conn.in_transaction else self._rw_mutation_token()
        if token is not None and self._rw_state_digest is not None and token == self._rw_state_digest_dv:
            return self._rw_state_digest
        rows = self._conn.execute(
            "SELECT entity_id, entity_type, canonical_json FROM canonical_entities").fetchall()
        digest = self._h4_from_rows(rows)
        if token is not None:
            self._rw_state_digest_dv = token
            self._rw_state_digest = digest
        return digest

    def lag(self, journal_head):
        """projection_lag = journal head 与投影已应用序列的差值（≥0）。"""
        meta = self.metadata()
        return max(0, journal_head["last_event_sequence"] - meta["last_applied_sequence"])

    def journal_mode(self):
        self.open()
        return self._conn.execute("PRAGMA journal_mode").fetchone()[0]

    def data_version(self):
        """`PRAGMA data_version`：**失效见证**，不是完整性权威。

        真实作用域（本机实测 + SQLite 官方文档）：同一连接在不同时点可比；
        **其他连接**提交后该值改变；**本连接自身**的提交不改变它。
        投影读连接的用途是"内容是否被外部改动过"，因此可作失效见证；
        权威性仍必须来自与 Journal 的聚合对照。
        """
        self.open()
        row = self._conn.execute("PRAGMA data_version").fetchone()
        return None if row is None else row[0]

    def _rw_mutation_token(self):
        return (self.data_version(), self._conn.total_changes if self._conn is not None else -1)

    def _assert_writable(self, operation):
        if self._read_only:
            raise ProjectionReadOnlyError(
                "PROJECTION_READ_ONLY: %s is forbidden" % operation)

    # ======================================================================
    # Journal -> Projection Apply（§8 流程）
    # ======================================================================
    def apply_event(self, event):
        """严格增量应用一个 validated canonical event（单 SQLite 事务原子）。

        G2 强制顺序（防 TOCTOU）：BEGIN IMMEDIATE -> 事务内读 metadata ->
        verify expected next sequence -> verify previous digest -> 域逻辑 apply
        -> upsert -> 读回算 H4 -> 更新 metadata -> COMMIT。禁止 BEGIN 之前
        读取 metadata 校验后再进事务。信封校验（_validate_event）在 BEGIN 前
        纯校验事件自身（不依赖投影状态、不占用写锁）。
        """
        self._assert_writable("apply_event")
        self.open()
        self._validate_event(event)
        try:
            self._apply_transaction(event)
        except ProjectionError:
            raise  # 语义性拒绝：保持具体类型（mismatch / rejected / ...）
        except Exception as exc:
            raise ProjectionError("SQLite apply 失败（事务已回滚）: %s" % exc) from exc
        return dict(event)

    def apply_events(self, events):
        """批量严格增量应用；任一事件失败即停止并抛错（前面已提交的事件保留，
        §9 语义：失败后 STOP / REBUILD_REQUIRED，不静默继续）。"""
        self._assert_writable("apply_events")
        for event in events:
            self.apply_event(event)

    def _apply_transaction(self, event):
        self._rw_verified_dv = None
        self._rw_verified_result = None
        self._rw_state_digest_dv = None
        self._rw_state_digest = None
        """单 SQLite 事务执行完整 Apply 流程（§16 原子 + G2 串行化）。

        强制顺序：
          BEGIN IMMEDIATE
          -> load current metadata INSIDE transaction
          -> verify expected next sequence（严格 last+1）
          -> verify previous digest
          -> 事务内重建内存 state（基于最新已提交实体集，杜绝 stale 内存）
          -> 域逻辑 apply（FULL frozen schema gate + entity digest）
          -> upsert entity
          -> 从 SQLite 读回算 state_digest（§10）
          -> 更新 metadata（推进 last_*；apply beyond bound checkpoint 时清除
             binding，G1：旧 revision 不得再表示当前 SQLite state）
          -> COMMIT

        BEGIN IMMEDIATE 由 SQLite 串行化并发写者：第二个 applier 获得写锁后
        从事务内读到第一个 applier 已提交的 metadata，基于最新值重新校验，
        绝不依赖 BEGIN 前读取的 stale 值（无 TOCTOU）。任何失败 -> ROLLBACK
        + 内存 state 回滚到已提交状态（事件 = not applied）。
        """
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. 事务内读 metadata（禁止 BEGIN 前读取 -> TOCTOU）
            meta = self._load_metadata(conn)
            # 2. verify expected next sequence（§9 严格 last+1，禁止跳过/重复）
            expected = meta["last_applied_sequence"] + 1
            if event["sequence_number"] != expected:
                raise ProjectionSequenceMismatchError(
                    "PROJECTION_SEQUENCE_MISMATCH: 期望 sequence=%d 实际 %d"
                    " -> STOP / REBUILD_REQUIRED" % (expected, event["sequence_number"]))
            # 3. verify previous event digest（genesis 与 EMPTY 的 None 统一匹配）
            if event["previous_event_digest"] != meta["last_event_digest"]:
                raise ProjectionPreviousDigestMismatchError(
                    "previous_event_digest 不一致：事件 %r != 投影 %r"
                    % (event["previous_event_digest"], meta["last_event_digest"]))
            # 4. 事务内确保内存 state 与最新已提交实体集一致：仅当外部连接或本连接
            #    自上次同步后发生过变更时才全量重建（避免同一 writer 批量 apply 3 个
            #    事件时重复反序列化全部实体 3 次，同时保持零 TOCTOU 并发安全）。
            cur_tok = self._rw_mutation_token()
            if getattr(self, "_rw_state_token", None) != cur_tok:
                self._restore_state(conn)
                self._rw_state_token = cur_tok
            snap = self._rw_cached_snap
            if snap is not None and (snap["token"] != cur_tok or snap["meta"] != meta):
                snap = None
                self._rw_cached_snap = None
            # 5. 域逻辑 apply（in-memory/domain transition + FULL frozen schema
            #    validation + entity digest verification；失败即拒绝且不落库）
            try:
                if event["event_type"] == COMMITMENT_EVENT:
                    # STATE_COMMITMENT 不修改实体表；若当前投影 state_digest 已与 payload 一致，
                    # 复用已计算值加速，同时仍执行完整的 scope_digest 与 proof 校验。
                    from .state_commitment import verify_state
                    verify_state(
                        event["payload"], self._state,
                        computed_state_digest=meta.get("state_digest"),
                    )
                else:
                    self._state.validate_payload(event["event_type"], event["payload"])
                self._state.apply_event(event["event_type"], event["payload"])
            except ValueError as exc:
                raise ProjectionEventRejectedError("事件被域逻辑拒绝（未应用）: %s" % exc) from exc
            payload = event["payload"]
            seq = event["sequence_number"]
            upserted_cjson = None
            upserted_entity = None
            # 6. upsert（同一实体行演进）
            if event["event_type"] != COMMITMENT_EVENT:
                _, entity = self._state.get(payload["entity_id"])
                upserted_entity = entity
                upserted_cjson = canonical_json(entity)
                conn.execute(
                    "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
                    " canonical_json, entity_digest, created_sequence, updated_sequence)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)"
                    " ON CONFLICT(entity_id) DO UPDATE SET"
                    " entity_type=excluded.entity_type, schema_version=excluded.schema_version,"
                    " canonical_json=excluded.canonical_json,"
                    " entity_digest=excluded.entity_digest,"
                    " updated_sequence=excluded.updated_sequence",
                    (payload["entity_id"], payload["entity_type"], CANONICAL_SCHEMA_VERSION,
                     upserted_cjson, entity["entity_digest"], seq, seq))
            # 7. §10：state_digest 从 SQLite 实体集读回计算（不以内存状态为准）
            if event["event_type"] == COMMITMENT_EVENT and meta.get("state_digest"):
                state_digest = meta["state_digest"]
            else:
                rows = conn.execute(
                    "SELECT entity_id, entity_type, canonical_json FROM canonical_entities").fetchall()
                state_digest = self._h4_from_rows(rows)
            # 8. metadata 推进 + binding 清除（G1：状态已突变，旧 revision 失效）
            now_ts = _now_iso()
            conn.execute(
                "UPDATE projection_metadata SET last_applied_sequence=?, last_event_id=?,"
                " last_event_digest=?, state_digest=?,"
                " source_checkpoint_digest=NULL, source_canonical_revision=NULL, updated_at=?"
                " WHERE id=1",
                (seq, event["event_id"], event["event_digest"], state_digest, now_ts))
            token = self._rw_mutation_token()
            conn.execute("COMMIT")
            self._rw_state_token = token
            if snap is not None:
                snap["meta"].update({
                    "last_applied_sequence": seq,
                    "last_event_id": event["event_id"],
                    "last_event_digest": event["event_digest"],
                    "state_digest": state_digest,
                    "source_checkpoint_digest": None,
                    "source_canonical_revision": None,
                    "updated_at": now_ts,
                })
                snap["state_digest"] = state_digest
                if upserted_entity is not None:
                    eid = payload["entity_id"]
                    etype = payload["entity_type"]
                    edig = upserted_entity["entity_digest"]
                    raw_dig = _entity_digest_from_canonical_json(upserted_cjson)
                    prev_row = snap["rows_by_id"].get(eid)
                    created_seq = prev_row["created_sequence"] if prev_row is not None else seq
                    new_row = {
                        "entity_id": eid,
                        "entity_type": etype,
                        "schema_version": CANONICAL_SCHEMA_VERSION,
                        "canonical_json": upserted_cjson,
                        "entity_digest": edig,
                        "created_sequence": created_seq,
                        "updated_sequence": seq,
                    }
                    snap["rows_by_id"][eid] = new_row
                    snap["parsed_by_id"][eid] = (
                        eid, etype, _copy_decoded_json(upserted_entity), edig, raw_dig, upserted_cjson
                    )
                    if raw_dig.hex() != edig:
                        snap["embedded_digests_ok"] = False
                snap["token"] = token
                self._rw_cached_snap = snap
        except BaseException:
            self._rw_cached_snap = None
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # BEGIN 未成功时无活动事务（锁竞争等场景）
            # 内存 state 回滚到已提交 SQLite 状态（事务失败 = 事件 not applied；
            # 同一实例后续 apply 不会基于脏内存拒绝/重复）
            try:
                self._rw_state_token = self._rw_mutation_token()
                self._restore_state()
            except Exception:
                self._rw_state_token = None
                pass
            raise

    @staticmethod
    def _h4_from_rows(rows):
        entries = []
        for row in rows:
            eid = row["entity_id"]
            etype = row["entity_type"]
            raw_digest = _entity_digest_from_canonical_json(row["canonical_json"])
            entries.append((eid.encode("utf-8"), etype.encode("utf-8"), raw_digest))
        entries.sort(key=lambda item: item[0])
        hasher = hashlib.sha256()
        for eid_b, etype_b, raw_digest in entries:
            hasher.update(struct.pack(">I", len(etype_b)))
            hasher.update(etype_b)
            hasher.update(struct.pack(">I", len(eid_b)))
            hasher.update(eid_b)
            hasher.update(raw_digest)
        return hasher.hexdigest()

    def _validate_event(self, event):
        """单事件防御性校验：envelope 字段 / digest 自洽 / sequence 域（§8 唯一合法输入）。"""
        if not isinstance(event, dict):
            raise ProjectionEventRejectedError("事件必须为对象")
        for field in REQUIRED_ENVELOPE_FIELDS:
            if field not in event:
                raise ProjectionEventRejectedError("事件缺字段: %s" % field)
        if event["event_type"] not in EVENT_TYPES:
            raise ProjectionEventRejectedError("未知 event_type: %r" % event["event_type"])
        if event["event_schema_version"] != event_version(event["event_type"]):
            raise ProjectionEventRejectedError(
                "不支持的 event_schema_version: %r" % event["event_schema_version"])
        seq = event["sequence_number"]
        if (not isinstance(seq, int) or isinstance(seq, bool)
                or not (1 <= seq <= RUNTIME_COUNTER_MAX)):
            raise ProjectionEventRejectedError("sequence_number 非法: %r" % (seq,))
        if not SHA256_RE.match(event["event_digest"]):
            raise ProjectionEventRejectedError("event_digest 格式非法")
        prev = event["previous_event_digest"]
        if prev is not None and not SHA256_RE.match(prev):
            raise ProjectionEventRejectedError("previous_event_digest 格式非法")
        preimage = {k: v for k, v in event.items() if k != "event_digest"}
        if jcs_sha256_hex(preimage) != event["event_digest"]:
            raise ProjectionEventRejectedError("event_digest 自校验失败（内容被篡改）")

    # ======================================================================
    # Projection metadata 读取与校验
    # ======================================================================
    def _load_metadata(self, conn=None):
        """读取并校验 metadata；非法（schema 不支持 / 字段损坏）抛对应错误。

        conn 参数供 BEGIN IMMEDIATE 之后的事务内读取（G2：metadata 必须在
        事务内重新读取，禁止基于事务前快照做决定）。
        """
        conn = conn if conn is not None else self._conn
        row = conn.execute("SELECT * FROM projection_metadata WHERE id = 1").fetchone()
        meta = None if row is None else dict(row)
        if meta is None:
            raise ProjectionMetadataCorruptError("projection metadata 行缺失（id=1）")
        if meta["projection_schema_version"] != PROJECTION_SCHEMA_VERSION:
            raise ProjectionUnsupportedSchemaError(
                "projection_schema_version=%r 不被支持（当前 %d）"
                % (meta["projection_schema_version"], PROJECTION_SCHEMA_VERSION))
        if meta["canonical_schema_version"] != CANONICAL_SCHEMA_VERSION:
            raise ProjectionUnsupportedSchemaError(
                "canonical_schema_version=%r 不被支持（当前 %r）"
                % (meta["canonical_schema_version"], CANONICAL_SCHEMA_VERSION))
        seq = meta["last_applied_sequence"]
        if (not isinstance(seq, int) or isinstance(seq, bool)
                or not (0 <= seq <= RUNTIME_COUNTER_MAX)):
            raise ProjectionMetadataCorruptError(
                "metadata.last_applied_sequence 非法: %r" % (seq,))
        if seq == 0:
            if meta["last_event_id"] is not None or meta["last_event_digest"] is not None:
                raise ProjectionMetadataCorruptError(
                    "metadata 损坏：EMPTY 投影不应有 last_event 记录")
        else:
            if not meta["last_event_id"] or not SHA256_RE.match(meta["last_event_digest"]):
                raise ProjectionMetadataCorruptError(
                    "metadata 损坏：seq=%d 但 last_event 记录缺失/非法" % seq)
        for field in ("state_digest", "source_checkpoint_digest"):
            value = meta[field]
            if value is not None and not SHA256_RE.match(value):
                raise ProjectionMetadataCorruptError("metadata.%s 格式非法: %r" % (field, value))
        if meta["source_canonical_revision"] is not None and not (
                meta["source_canonical_revision"].startswith("journal:")
                and SHA256_RE.match(meta["source_canonical_revision"][len("journal:"):])):
            raise ProjectionMetadataCorruptError(
                "metadata.source_canonical_revision 格式非法: %r"
                % meta["source_canonical_revision"])
        return meta

    # ======================================================================
    # Checkpoint Binding（§11）
    # ======================================================================
    def bind_checkpoint(self, checkpoint):
        """声明投影代表 canonical revision X；三个机械条件全部成立才允许绑定。

        source_canonical_revision = "journal:" + checkpoint_digest（纯派生）。
        """
        self._assert_writable("bind_checkpoint")
        snap = self._rw_cached_snap
        self._invalidate_write_caches()
        self.open()
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            # G2 顺序：metadata 在事务内读取，不在 BEGIN 前基于事务外快照做决定
            meta = self._load_metadata(conn)
            cur_tok = self._rw_mutation_token()
            if snap is not None and (snap["token"] != cur_tok or snap["meta"] != meta):
                snap = None
            if meta["last_applied_sequence"] != checkpoint["last_event_sequence"]:
                raise CheckpointBindingError(
                    "绑定失败：投影 seq=%d 但 checkpoint seq=%d"
                    % (meta["last_applied_sequence"], checkpoint["last_event_sequence"]))
            if meta["last_event_digest"] != checkpoint["last_event_digest"]:
                raise CheckpointBindingError("绑定失败：last_event_digest 不一致")
            if meta["state_digest"] != checkpoint["state_digest"]:
                raise ProjectionStateMismatchError(
                    "PROJECTION_STATE_MISMATCH: 投影 %s != checkpoint %s"
                    " -> SQLite projection invalid -> discard/rebuild"
                    % (meta["state_digest"], checkpoint["state_digest"]))
            revision = "journal:" + checkpoint["checkpoint_digest"]
            now_ts = _now_iso()
            conn.execute(
                "UPDATE projection_metadata SET source_checkpoint_digest=?, "
                "source_canonical_revision=?, updated_at=? WHERE id=1",
                (checkpoint["checkpoint_digest"], revision, now_ts))
            new_tok = self._rw_mutation_token()
            conn.execute("COMMIT")
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # BEGIN 未成功时无活动事务
            raise
        if snap is not None and len(snap["rows_by_id"]) >= _proj_cache_min_entities:
            snap["meta"].update({
                "source_checkpoint_digest": checkpoint["checkpoint_digest"],
                "source_canonical_revision": revision,
                "updated_at": now_ts,
            })
            snap["token"] = new_tok
            snap["bound_checkpoint"] = True
            self._rw_cached_snap = snap
            self._rw_verified_dv = new_tok
            self._rw_verified_result = (True, ())
            self._rw_state_digest_dv = new_tok
            self._rw_state_digest = snap["state_digest"]
            sig = _full_db_wal_signature(self.db_path)
            if sig is not None:
                norm, db_sha, wal_sha, db_id, wal_id = sig
                snap["published_marker"] = (db_id, wal_id, wal_sha)
                ordered_ids = sorted(snap["rows_by_id"])
                rows_dicts = tuple(snap["rows_by_id"][eid] for eid in ordered_ids)
                parsed_entities = tuple(snap["parsed_by_id"][eid] for eid in ordered_ids)
                entry = {
                    "meta": snap["meta"].copy(),
                    "rows_dicts": rows_dicts,
                    "rows_by_id": dict(snap["rows_by_id"]),
                    "parsed_entities": parsed_entities,
                    "state_digest": snap["state_digest"],
                    "embedded_digests_ok": snap["embedded_digests_ok"],
                }
                _proj_cache_put(norm, db_sha, wal_sha, entry)
        return {"source_checkpoint_digest": checkpoint["checkpoint_digest"],
                "source_canonical_revision": revision}

    # ======================================================================
    # Integrity Verification
    # ======================================================================
    def verify_rows(self):
        """**逐行**内容证明：返回 (ok, errors)。不修改任何数据。

        与 `verify()` 的差别：这里**不做** `_h4_from_rows` 全表聚合比较，因此
        成本只与行数成线性且常数很小（实测 828 行约 10 ms，而完整 verify 约
        112 ms）。它抓得住"某行 canonical_json 被改写／id 与内容不一致／
        updated_sequence 越界"，抓不住"整行缺失或多余"——后者由聚合
        state_digest 比较负责，调用方在需要时仍应调用 `verify()`。

        读路径按行证明 + 低频聚合证明组合使用：热路径必须便宜，聚合证明作为
        追加保证（见 console_runtime.canonical 的读门）。
        """
        errors = []
        try:
            meta = self._load_metadata()
        except ProjectionUnsupportedSchemaError as exc:
            return False, ["UNSUPPORTED_SCHEMA: %s" % exc]
        except ProjectionMetadataCorruptError as exc:
            return False, ["REBUILD_REQUIRED: %s" % exc]
        rows = self._conn.execute(
            "SELECT entity_id, entity_type, canonical_json, entity_digest,"
            " updated_sequence FROM canonical_entities").fetchall()
        for row in rows:
            raw_json = row["canonical_json"]
            try:
                entity = json.loads(raw_json)
            except json.JSONDecodeError:
                errors.append("行 %s canonical_json 不是合法 JSON" % row["entity_id"])
                continue
            if not isinstance(entity, dict):
                errors.append("行 %s canonical_json 不是对象" % row["entity_id"])
                continue
            if _entity_digest_from_canonical_json(raw_json).hex() != row["entity_digest"]:
                errors.append("行 %s entity_digest 与 canonical_json 内容不一致" % row["entity_id"])
            id_field = ID_FIELD_BY_TYPE.get(row["entity_type"])
            if id_field is None or entity.get(id_field) != row["entity_id"]:
                errors.append("行 %s entity_id 与实体内部 id 字段不一致" % row["entity_id"])
            if row["updated_sequence"] > meta["last_applied_sequence"]:
                errors.append("行 %s updated_sequence 超出投影 head" % row["entity_id"])
        return (not errors), errors

    def verify(self, checkpoint=None):
        """投影完整性验证：返回 (ok, errors)。不修改任何数据。

        覆盖：metadata 合法性 / canonical_json 可解析 / entity_digest 与内容一致 /
        entity_id 与实体内部 id 一致 / updated_sequence 边界 / state_digest == H4；
        checkpoint 提供时追加绑定三条件核对。
        """
        self.open()
        if self._conn.in_transaction:
            return self._verify_snapshot(checkpoint)
        # Pin metadata and all rows to one SQLite snapshot. A later external
        # commit must never lend its data_version to a result from this read.
        self._conn.execute("BEGIN")
        try:
            return self._verify_snapshot(checkpoint, cache_committed=True)
        finally:
            self._conn.execute("ROLLBACK")

    def _verify_snapshot(self, checkpoint, *, visit_row=None, cache_committed=False):
        """Visit decoded rows from this transaction while checking their identities and H4."""
        errors = []
        try:
            meta = self._load_metadata()
        except ProjectionUnsupportedSchemaError as exc:
            return False, ["UNSUPPORTED_SCHEMA: %s" % exc]
        except ProjectionMetadataCorruptError as exc:
            return False, ["REBUILD_REQUIRED: %s" % exc]
        cached_base = None
        if self._read_only and self._conn is not None:
            cached_base = self._ro_verify_result
        elif cache_committed and self._rw_verified_result is not None:
            if self._rw_mutation_token() == self._rw_verified_dv:
                cached_base = self._rw_verified_result
        if cached_base is not None and visit_row is None:
            base_ok, base_errors = cached_base
            errors = list(base_errors)
            if checkpoint is not None:
                if meta["last_applied_sequence"] != checkpoint["last_event_sequence"]:
                    errors.append("checkpoint 绑定：sequence 不一致")
                if meta["last_event_digest"] != checkpoint["last_event_digest"]:
                    errors.append("checkpoint 绑定：last_event_digest 不一致")
                if meta["state_digest"] != checkpoint["state_digest"]:
                    errors.append("checkpoint 绑定：state_digest 不一致")
            return (not errors), errors
        rows = self._conn.execute(
            "SELECT entity_id, entity_type, schema_version, canonical_json, entity_digest,"
            " created_sequence, updated_sequence FROM canonical_entities ORDER BY entity_id")
        h4_entries = []
        compute_h4 = meta["last_applied_sequence"] > 0
        collect_cache = (
            self._read_only and self._conn is not None
            and self._ro_verified_entry is None and self._ro_pre_marker is not None
        )
        cache_rows = [] if collect_cache else None
        cache_parsed = [] if collect_cache else None
        embedded_digests_ok = True
        for row in rows:
            raw_json = row["canonical_json"]
            try:
                entity = json.loads(raw_json)
            except json.JSONDecodeError:
                errors.append("行 %s canonical_json 不是合法 JSON" % row["entity_id"])
                continue
            if not isinstance(entity, dict):
                errors.append("行 %s canonical_json 不是对象" % row["entity_id"])
                continue
            raw_digest = _entity_digest_from_canonical_json(raw_json)
            if raw_digest.hex() != row["entity_digest"]:
                errors.append("行 %s entity_digest 与 canonical_json 内容不一致" % row["entity_id"])
            id_field = ID_FIELD_BY_TYPE.get(row["entity_type"])
            if id_field is None or entity.get(id_field) != row["entity_id"]:
                errors.append("行 %s entity_id 与实体内部 id 字段不一致" % row["entity_id"])
            if row["updated_sequence"] > meta["last_applied_sequence"]:
                errors.append("行 %s updated_sequence 超出投影 head" % row["entity_id"])
            if collect_cache:
                if entity.get("entity_digest") != row["entity_digest"]:
                    embedded_digests_ok = False
                row_dict = dict(row)
                cache_rows.append(row_dict)
                cache_parsed.append((
                    row["entity_id"], row["entity_type"],
                    _copy_decoded_json(entity) if visit_row is not None else entity,
                    row["entity_digest"], raw_digest, raw_json,
                ))
            if visit_row is not None:
                visit_row(row, entity, raw_digest)
            if compute_h4:
                h4_entries.append((
                    row["entity_id"].encode("utf-8"),
                    row["entity_type"].encode("utf-8"),
                    raw_digest,
                ))
        computed_state_digest = None
        if compute_h4 and not errors:
            h4_entries.sort(key=lambda item: item[0])
            hasher = hashlib.sha256()
            for eid_b, etype_b, raw_digest in h4_entries:
                hasher.update(struct.pack(">I", len(etype_b)))
                hasher.update(etype_b)
                hasher.update(struct.pack(">I", len(eid_b)))
                hasher.update(eid_b)
                hasher.update(raw_digest)
            computed_state_digest = hasher.hexdigest()
            if computed_state_digest != meta["state_digest"]:
                errors.append(
                    "state_digest 与实体集不一致（缺失/多余/篡改行）: 计算=%s metadata=%s"
                    % (computed_state_digest, meta["state_digest"]))
        base_ok = not errors
        if self._read_only and self._conn is not None:
            self._ro_verify_result = (base_ok, tuple(errors))
            if base_ok and computed_state_digest is not None:
                self._ro_state_digest = computed_state_digest
                if collect_cache and len(cache_rows) >= _proj_cache_min_entities:
                    sig = _full_db_wal_signature(self.db_path)
                    if sig is not None:
                        norm, db_sha, wal_sha, db_id, wal_id = sig
                        if (db_id, wal_id, wal_sha) == self._ro_pre_marker:
                            rows_tuple = tuple(cache_rows)
                            rows_by_id = {r["entity_id"]: r for r in rows_tuple}
                            entry = {
                                "meta": meta.copy(),
                                "rows_dicts": rows_tuple,
                                "rows_by_id": rows_by_id,
                                "parsed_entities": tuple(cache_parsed),
                                "state_digest": computed_state_digest,
                                "embedded_digests_ok": embedded_digests_ok,
                            }
                            _proj_cache_put(norm, db_sha, wal_sha, entry)
                            self._ro_verified_entry = entry
                            self._ro_entities_rows = rows_tuple
                            self._ro_entities_by_id = rows_by_id
                            self._ro_parsed_entities = entry["parsed_entities"]
        elif cache_committed and base_ok:
            dv = self._rw_mutation_token()
            self._rw_verified_dv = dv
            self._rw_verified_result = (True, ())
            if computed_state_digest is not None:
                self._rw_state_digest_dv = dv
                self._rw_state_digest = computed_state_digest
        if checkpoint is not None:
            if meta["last_applied_sequence"] != checkpoint["last_event_sequence"]:
                errors.append("checkpoint 绑定：sequence 不一致")
            if meta["last_event_digest"] != checkpoint["last_event_digest"]:
                errors.append("checkpoint 绑定：last_event_digest 不一致")
            if meta["state_digest"] != checkpoint["state_digest"]:
                errors.append("checkpoint 绑定：state_digest 不一致")
        return (not errors), errors

    # ======================================================================
    # Health State（§13）
    # ======================================================================
    def health(self, journal_head=None, latest_checkpoint=None):
        """判定投影健康状态（G1 七态语义）；journal_head 提供时启用 lag 检测。

        EMPTY / CURRENT_AT_CHECKPOINT / CURRENT_UNCHECKPOINTED / LAGGING /
        REBUILD_REQUIRED / CORRUPTED / UNSUPPORTED_SCHEMA。

        CURRENT_AT_CHECKPOINT 仅当 binding 存在（source_checkpoint_digest 与
        source_canonical_revision 均非空）且（latest_checkpoint 提供并可核对时）
        三条件（sequence / last_event_digest / state_digest）全部成立才返回；
        投影与 Journal 同步但从未绑定（或 binding 已被 apply 清除）-> 必须返回
        CURRENT_UNCHECKPOINTED，不得伪装 CURRENT_AT_CHECKPOINT。
        """
        try:
            self.open()
            meta = self._load_metadata()
        except sqlite3.DatabaseError:
            return HEALTH_CORRUPTED
        except ProjectionUnsupportedSchemaError:
            return HEALTH_UNSUPPORTED_SCHEMA
        except ProjectionMetadataCorruptError:
            return HEALTH_REBUILD_REQUIRED
        except ProjectionError:
            return HEALTH_REBUILD_REQUIRED
        ok, errors = self.verify()
        if not ok:
            return HEALTH_REBUILD_REQUIRED
        if meta is None or meta["last_applied_sequence"] == 0:
            return HEALTH_EMPTY
        bound = (meta["source_checkpoint_digest"] is not None
                 and meta["source_canonical_revision"] is not None)
        # binding 防御核对：绑定的 checkpoint 与提供的 latest 一致时三条件必须成立
        if (bound and latest_checkpoint is not None
                and meta["source_checkpoint_digest"] == latest_checkpoint["checkpoint_digest"]):
            if (meta["last_applied_sequence"] != latest_checkpoint["last_event_sequence"]
                    or meta["last_event_digest"] != latest_checkpoint["last_event_digest"]
                    or meta["state_digest"] != latest_checkpoint["state_digest"]):
                return HEALTH_REBUILD_REQUIRED
        if journal_head is not None:
            if journal_head["last_event_sequence"] > meta["last_applied_sequence"]:
                return HEALTH_LAGGING
        if bound:
            return HEALTH_CURRENT_AT_CHECKPOINT
        # G1：与 Journal 同步但未绑定（或 binding 已因后续 apply 失效）
        return HEALTH_CURRENT_UNCHECKPOINTED

    # ======================================================================
    # Full Rebuild（§14）
    # ======================================================================
    def rebuild(self, events, checkpoint):
        """全量重建：validate canonical chain -> discard -> fresh create -> 严格重放
        1..checkpoint.last_event_sequence -> bind checkpoint（state_digest 验证）。

        只验证逻辑 Projection State（canonical_json / entity_digest / state_digest），
        不要求 SQLite 二进制文件 hash 一致。绝不触碰 Journal 文件。
        """
        self._assert_writable("rebuild")
        if checkpoint["last_event_sequence"] > len(events):
            raise ProjectionError(
                "rebuild 失败：checkpoint seq=%d 但事件流仅 %d 个事件"
                % (checkpoint["last_event_sequence"], len(events)))
        # 完整 canonical chain 校验（sequence 严格 +1 / digest 自洽 / 链连续性 / 重复检测）
        JournalStore.validate_chain(events)
        self.discard()
        self.create()
        target_seq = checkpoint["last_event_sequence"]
        subset = events[:target_seq]
        try:
            if subset:
                state = CanonicalState(schema_gate=self._schema_gate)
                state.enable_replay_digest_cache()
                created_seq = {}
                updated_seq = {}
                try:
                    for event in subset:
                        self._validate_event(event)
                        etype = event["event_type"]
                        payload = event["payload"]
                        seq = event["sequence_number"]
                        try:
                            state.validate_payload(etype, payload)
                            state.apply_event(etype, payload)
                        except ValueError as exc:
                            raise ProjectionEventRejectedError("事件被域逻辑拒绝（未应用）: %s" % exc) from exc
                        if etype != COMMITMENT_EVENT:
                            eid = payload["entity_id"]
                            if eid not in created_seq:
                                created_seq[eid] = seq
                            updated_seq[eid] = seq
                finally:
                    state.disable_replay_digest_cache()
                conn = self._conn
                conn.execute("BEGIN IMMEDIATE")
                try:
                    batch = []
                    for eid, (entity_type, entity) in state._entities.items():
                        batch.append((
                            eid, entity_type, CANONICAL_SCHEMA_VERSION,
                            canonical_json(entity), entity["entity_digest"],
                            created_seq[eid], updated_seq[eid],
                        ))
                    conn.executemany(
                        "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
                        " canonical_json, entity_digest, created_sequence, updated_sequence)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    rows = conn.execute(
                        "SELECT entity_id, entity_type, canonical_json FROM canonical_entities").fetchall()
                    state_digest = self._h4_from_rows(rows)
                    last_ev = subset[-1]
                    now_ts = _now_iso()
                    conn.execute(
                        "UPDATE projection_metadata SET last_applied_sequence=?, last_event_id=?,"
                        " last_event_digest=?, state_digest=?,"
                        " source_checkpoint_digest=NULL, source_canonical_revision=NULL,"
                        " rebuilt_at=?, updated_at=? WHERE id=1",
                        (last_ev["sequence_number"], last_ev["event_id"], last_ev["event_digest"],
                         state_digest, now_ts, now_ts))
                    token = self._rw_mutation_token()
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                self._state = state
                self._rw_state_token = token
            self.bind_checkpoint(checkpoint)
            if not subset:
                self._conn.execute("BEGIN IMMEDIATE")
                self._conn.execute("UPDATE projection_metadata SET rebuilt_at=? WHERE id=1",
                                   (_now_iso(),))
                self._conn.execute("COMMIT")
        except BaseException:
            self.discard()
            raise
        return {"rebuilt": True, "events_applied": target_seq}
