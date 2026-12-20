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
from bisect import bisect_left
from collections.abc import Mapping
import hashlib
import json
import os
import sqlite3
import struct
import threading

from dataclasses import dataclass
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
from .content_witness import block_digest
from .ids import SHA256_RE
from .jcs import canonical_json, jcs_sha256_hex
from .journal import JournalStore
from .schema_gate import SchemaGate
from .state import CanonicalState, _SnapshotEntities, aggregate_digest_of, entity_digest_of
from .state import _SnapshotRow, entity_digest_frame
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


def _block_sha256(view):
    return hashlib.sha256(view).digest()


def _db_fingerprint(stream, size):
    """Volatile equality key only. Never persisted as a file or asset digest.

    One handle, one ordered pass. The domain, exact length and every fixed
    1 MiB block are committed. Do not recycle a buffer before its hash finishes.
    Disk formats, WAL digests and all canonical proof algorithms are unchanged.
    """
    if size < 16 << 20:
        return hashlib.file_digest(stream, "sha256").hexdigest()
    return "blocks-v1:" + block_digest(stream, size, b"EMH-DB-BLOCKS-v1\0", _block_sha256).hex()


def _file_generation(path):
    """Exact main-file generation around one complete content read."""
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        digest_hex = _db_fingerprint(stream, before.st_size)
        after = os.fstat(stream.fileno())

    def identity(st):
        return (st.st_dev, st.st_ino, st.st_size,
                st.st_mtime_ns, st.st_ctime_ns)

    return identity(before), identity(after), digest_hex


@dataclass(frozen=True, slots=True, repr=False, eq=False)
class _DeferredEntity:
    """Internal only. The snapshot already parsed and authenticated this exact text."""

    raw: str
    key: str
    digest: str
    source: _SnapshotRow

    def __getitem__(self, key):
        if key == "entity_digest":
            return self.digest
        fields = self.source.summary
        if self.source.kind == "MEMORY":
            if key == "memory_id":
                return self.key
            if key == "room_id":
                return fields[0]
            if key == "memory_type":
                return fields[1]
            if key == "status":
                return fields[2]
            if key == "freshness_status":
                return fields[3]
        else:
            if key == "provenance_id":
                return self.key
            if key == "room_scope":
                return fields[0]
        if key in ("provenance_refs", "evidence_refs"):
            refs = fields[4 if key == "provenance_refs" else 5]
            if refs is None:
                raise KeyError(key)
            return list(refs)
        return json.loads(self.raw)[key]

    def get(self, key, default=None):
        if key in ("provenance_refs", "evidence_refs"):
            refs = self.source.summary[4 if key == "provenance_refs" else 5]
            return default if refs is None else list(refs)
        try:
            return self[key]
        except KeyError:
            return default


class _VerifiedRows:
    """Sorted SQL rows plus immutable snapshot sources or ordinary parsed tuples.

    Cold reads need every ID and frame, but usually only a few decoded objects.
    Keep sources from the *verified scan*, never a link to mutable replay state.
    """
    __slots__ = ("rows", "values", "kinds")

    def __init__(self, rows, values):
        self.rows = rows
        self.values = values
        # Negative lookups depend exclusively on this verified generation.
        # No caller-supplied names enter the shared index.
        self.kinds = frozenset(row["entity_type"] for row in rows)

    @staticmethod
    def parsed(row, value):
        if type(value) is not _SnapshotRow:
            return value
        key = row["entity_id"]
        raw, column = row["canonical_json"], row["entity_digest"]
        return (key, row["entity_type"], _DeferredEntity(raw, key, column, value),
                column, value.frame[-32:], raw)

    def __iter__(self):
        for row in self.rows:
            yield self.parsed(row, self.values[row["entity_id"]])

    def filtered_memories(self, policy, statuses, superseded_ids):
        for row in self.rows:
            if row["entity_type"] != "MEMORY":
                continue
            key = row["entity_id"]
            value = self.values[key]
            if type(value) is _SnapshotRow:
                _, category, status, freshness, _, _ = value.summary
                memory_id = key
            else:
                entity = value[2]
                category, status = entity.get("memory_type"), entity.get("status")
                freshness, memory_id = entity.get("freshness_status"), entity.get("memory_id")
            matches = (category == "POLICY" if policy else
                       status in statuses or freshness == "STALE" or memory_id in superseded_ids)
            if matches:
                if type(value) is _SnapshotRow:
                    yield _DeferredEntity(row["canonical_json"], key, row["entity_digest"], value)
                else:
                    yield entity

    def entities_of_type(self, kind):
        for row in self.rows:
            if row["entity_type"] == kind:
                key = row["entity_id"]
                value = self.values[key]
                if type(value) is _SnapshotRow:
                    yield _DeferredEntity(row["canonical_json"], key, row["entity_digest"], value)
                else:
                    yield value[2]


class _WriterRows(Mapping):
    """Private, replace-on-upsert view. Never update the reader's cache in place."""
    def __init__(self, rows_by_id, verified):
        self.rows = rows_by_id
        self.sources = verified.values.copy()
        # The SQL scan can be unordered. The writer already maintains H4
        # order as it inserts keys, so reuse that private list for iteration.
        self.ordered_ids = [r["entity_id"] for r in verified.rows]

    def __iter__(self):
        return iter(self.ordered_ids)

    def __len__(self):
        return len(self.sources)

    def __getitem__(self, key):
        return _VerifiedRows.parsed(self.rows[key], self.sources[key])

    def __setitem__(self, key, value):
        self.sources[key] = value

    def summary_or_entity(self, key):
        value = self.sources[key]
        return value if type(value) is _SnapshotRow else value[2]


def _copy_decoded_json(value):
    """Detach mutable containers from decoded JSON trees; leaves are immutable."""
    if type(value) is dict:
        copied = value.copy()
        for key, item in value.items():
            if type(item) is list or type(item) is dict:
                copied[key] = _copy_decoded_json(item)
        return copied
    if type(value) is list:
        return [_copy_decoded_json(v) for v in value]
    if type(value) is _DeferredEntity:
        return json.loads(value.raw)
    return value


def _stat_id(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


_WINDOWS_HANDLE_TIMES = os.name == "nt"


def _pre_snapshot_marker(db_path):
    """Capture pre-BEGIN main-file stat and full WAL SHA-256 (returns None if indeterminate)."""
    try:
        if os.path.exists(db_path + "-journal"):
            return None
        if _WINDOWS_HANDLE_TIMES:
            # Compare handle ChangeTime with the later handle-based signatures.
            # On Windows, stat(path) can report creation time in the same field.
            with open(db_path, "rb") as df:
                db_id = _stat_id(os.fstat(df.fileno()))
        else:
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
    """SHA-256 fingerprints covering EVERY byte of main DB and WAL sidecar.

    Zero head/tail sampling and zero metadata-only trust: any 1-byte tamper
    anywhere in canonical_projection.sqlite3 or its -wal produces a new key.
    """
    norm = os.path.normcase(os.path.abspath(db_path))
    try:
        if os.path.exists(db_path + "-journal"):
            return None
        with open(db_path, "rb") as df:
            db_before = _stat_id(os.fstat(df.fileno()))
            db_sha = _db_fingerprint(df, db_before[2])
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
_PREVERIFY_MIN_BYTES = 8 << 20


def _proj_cache_put(norm_db_path, db_sha, wal_sha, entry):
    key = (norm_db_path, db_sha, wal_sha)
    with _proj_cache_lock:
        # Pinned readers own their entries. Keep only one generation per path.
        for previous in tuple(_proj_verified_cache):
            if previous[0] == norm_db_path and previous != key:
                del _proj_verified_cache[previous]
        # A new generation retires the old one even if it is not cacheable.
        if entry.get("embedded_digests_ok") is not True:
            _proj_verified_cache.pop(key, None)
            return
        if len(_proj_verified_cache) >= _proj_cache_max and key not in _proj_verified_cache:
            _proj_verified_cache.pop(next(iter(_proj_verified_cache)))
        _proj_verified_cache[key] = entry


def _proj_cache_get(norm_db_path, db_sha, wal_sha):
    with _proj_cache_lock:
        entry = _proj_verified_cache.get((norm_db_path, db_sha, wal_sha))
        return entry if entry and entry.get("embedded_digests_ok") is True else None


def _previous_projection(db_path):
    """Candidates for exact JSON comparisons only, never a snapshot identity."""
    norm = os.path.normcase(os.path.abspath(db_path))
    with _proj_cache_lock:
        return next((entry for key, entry in _proj_verified_cache.items()
                     if key[0] == norm and entry.get("embedded_digests_ok") is True), None)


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


def _open_read_only_snapshot(database, error_type, label, *, initial_signature=None,
                             quiet_proof=None, check_search_pin=None):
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
        before = None
        if mode == "quiet":
            quiet_attempts += 1
            # A caller may already have read the entire main DB immediately
            # before opening it. Reuse that witness only on the first attempt.
            if (attempts == 1 and initial_signature is not None
                    and initial_signature[0] == os.path.normcase(os.path.abspath(database))
                    and initial_signature[4] is None):
                before = (initial_signature[3], initial_signature[3], initial_signature[1])
            else:
                before = _file_generation(database)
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
                    quiet = _sidecar_mode(database, error_type, label) == "quiet"
                    deferred = (
                        quiet and attempts == 1 and check_search_pin is not None
                        and initial_signature is not None and initial_signature[4] is None
                        and before == (initial_signature[3], initial_signature[3],
                                       initial_signature[1]))
                    settled = quiet and (deferred or _file_generation(database) == before)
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
                if deferred:
                    # Check the full file and WAL after projection health. A
                    # failed search pin is terminal, never a sidecar retry.
                    if not check_search_pin(conn):
                        raise error_type("search bytes changed during pin")
                    return conn
                if (quiet_proof is not None and before[0] == before[1]
                        and _pre_snapshot_marker(str(database)) == (before[0], None, None)):
                    # The same SHA-256 brackets the SELECT that pinned the
                    # transaction. A WAL or transition uses the ordinary path.
                    quiet_proof.append((os.path.normcase(os.path.abspath(database)),
                                        before[2], None, before[0], None))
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
        self._ro_by_type = None
        self._ro_rooms = None
        self._replay_state = None
        self._ro_verified_entry = None
        self._ro_pre_marker = None
        self._ro_pin_signature = None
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

    def _try_attach_verified_ro_cache(self, pre_marker, pin_signature=None):
        """Attach a full-file-SHA-256 verified snapshot to this pinned RO transaction."""
        self._ro_pre_marker = pre_marker
        if pre_marker is None or self._conn is None or not self._read_only:
            return None
        try:
            meta = self._load_metadata(self._conn)
        except Exception:
            return None
        sig = pin_signature or _full_db_wal_signature(self.db_path)
        if sig is None:
            return None
        norm, db_sha, wal_sha, db_id, wal_id = sig
        if (db_id, wal_id, wal_sha) != pre_marker:
            return None
        self._ro_pin_signature = sig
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
        # Bracket signature lookup and detachment on this same live connection.
        # Never stamp a copy from before an external commit with its new token.
        tok = self._rw_mutation_token()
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
        detached_meta = _copy_decoded_json(entry["meta"])
        parsed = entry["parsed_entities"]
        rows_by_id = dict(entry["rows_by_id"])
        if isinstance(parsed, _VerifiedRows):
            state._restore_verified_projection(parsed.rows, frames=entry["frames"])
            parsed_by_id = _WriterRows(rows_by_id, parsed)
            ordered_ids = parsed_by_id.ordered_ids
        else:
            state._restore_verified_projection(parsed)
            parsed_by_id = {item[0]: item for item in parsed}
            ordered_ids = list(parsed_by_id)
        if tok != self._rw_mutation_token():
            return False
        self._state = state
        self._rw_state_token = tok
        self._rw_verified_dv = tok
        self._rw_verified_result = (True, ())
        self._rw_state_digest_dv = tok
        self._rw_state_digest = entry["state_digest"]
        self._rw_cached_snap = {
            "token": tok,
            "meta": detached_meta,
            "rows_by_id": rows_by_id,
            "parsed_by_id": parsed_by_id,
            "frames": entry["frames"].copy(),
            # Private lists in verified H4 order. Only the current upsert can
            # change a position; a rollback discards the entire private copy.
            "ordered_ids": ordered_ids,
            "ordered_frames": list(map(entry["frames"].__getitem__, ordered_ids)),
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
        proof = []
        conn = _open_read_only_snapshot(
            database, ProjectionReadOnlyError, "SQLite projection", quiet_proof=proof)
        try:
            self._conn = conn
            attached = self._try_attach_verified_ro_cache(pre_marker, proof[0] if proof else None)
            if not _skip_state_restore and attached is None:
                # Large bound sessions will attest the entire projection. Do
                # that in one sequential read, including the JSON gate. Keep
                # the original diagnostics and open behavior on failure.
                if (self._replay_state is not None and self._ro_pin_signature is not None
                        and self._ro_pin_signature[3][2] >= _PREVERIFY_MIN_BYTES):
                    try:
                        valid, _ = self._verify_snapshot(None, sequential=True)
                    except sqlite3.OperationalError:
                        valid = False
                    if valid:
                        return
                self._restore_state()
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()
            self._conn = None
            raise

    def _verified_snapshot_h1(self, eid, kind, raw):
        if self._read_only and kind in ID_FIELD_BY_TYPE:
            entities = getattr(self._replay_state, "_entities", None)
            if isinstance(entities, _SnapshotEntities):
                return entities.matching_digest(eid, kind, raw)
        return None

    def _restore_state(self, conn=None):
        """从 canonical_entities 表恢复 in-memory 域状态（行已通过 gate/digest 验证）。

        conn 参数供 BEGIN IMMEDIATE 之后的事务内重建（G2：apply 前基于最新
        已提交状态重建，杜绝实例持有的 stale 内存）。
        """
        conn = conn if conn is not None else self._conn
        state = CanonicalState(schema_gate=self._schema_gate)
        try:
            rows = conn.execute(
                "SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            if self._read_only:
                raise ProjectionReadOnlyError(
                    "DERIVED_STORE_UNAVAILABLE: projection schema does not exist") from exc
            rows = []  # 表尚未创建（全新文件）
        previous = _previous_projection(self.db_path) if self._read_only else None
        known = previous["rows_by_id"] if previous else {}
        rooms = []
        for row in rows:
            if self._read_only and row["entity_type"] == "ROOM":
                rooms.append((row["entity_id"], row["canonical_json"]))
            # A previously parsed identical string still parses. Do not skip
            # changed JSON, even if the changed row is outside the requested type.
            old = known.get(row["entity_id"])
            if old is not None and old["canonical_json"] == row["canonical_json"]:
                continue
            if self._verified_snapshot_h1(row["entity_id"], row["entity_type"],
                                          row["canonical_json"]) is not None:
                continue
            try:
                entity = json.loads(row["canonical_json"])
            except json.JSONDecodeError as exc:
                raise ProjectionError(
                    "投影行 %s canonical_json 损坏 -> REBUILD_REQUIRED" % row["entity_id"]) from exc
            if not self._read_only:
                state.restore_entity(row["entity_id"], row["entity_type"], entity, _already_cloned=True)
        self._state = state
        if self._read_only:
            self._ro_rooms = sorted(rooms)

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
        # Closing the last WAL connection can change the file signature.
        # After close there is no live token to bind new bytes to this view.
        # A reader seeing different bytes must verify them itself.
        self._ro_entities_rows = None
        self._ro_entities_by_id = None
        self._ro_parsed_entities = None
        self._ro_by_type = None
        self._ro_rooms = None
        self._replay_state = None
        self._ro_verified_entry = None
        self._ro_pre_marker = None
        self._ro_pin_signature = None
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

    def entities_by_type(self, entity_type):
        """Return detached values in entity ID order."""
        return [_copy_decoded_json(e) for e in self._typed_values(entity_type)]

    def memory_candidates(self, *, policy=False, statuses=(), superseded_ids=()):
        """Filter inside the pinned view. Never lend a cached record to callers."""
        self.open()
        # Two fixed posting lists per verified DB generation. Request-specific
        # supersession and access decisions never enter this shared index.
        entry = self._ro_verified_entry
        common = statuses == ("SUPERSEDED", "ARCHIVED") and not superseded_ids
        key = "policy_rows" if policy else "historical_rows"
        if entry is not None and (policy or common) and key in entry:
            matches = entry[key]
        else:
            if isinstance(self._ro_parsed_entities, _VerifiedRows):
                matches = tuple(self._ro_parsed_entities.filtered_memories(
                    policy, statuses, superseded_ids))
            elif policy:
                matches = tuple(e for e in self._typed_values("MEMORY") if e.get("memory_type") == "POLICY")
            else:
                matches = tuple(e for e in self._typed_values("MEMORY")
                                if e.get("status") in statuses or e.get("freshness_status") == "STALE"
                                or e.get("memory_id") in superseded_ids)
            if entry is not None and (policy or common):
                entry.setdefault(key, matches)
        return [_copy_decoded_json(e) for e in matches]

    def iter_fields(self, entity_type, fields):
        keys = tuple(fields)
        for entity in self._typed_values(entity_type):
            if type(entity) is _DeferredEntity:
                # A field scan can request arbitrary values, including nested
                # JSON. Decode once, and never retain what the caller receives.
                record = json.loads(entity.raw)
                yield {k: record[k] for k in keys if k in record}
                continue
            yield {k: _copy_decoded_json(entity[k]) for k in keys if k in entity}

    def _typed_values(self, entity_type):
        """Internal borrowed records. Callers must detach any exported fields."""
        self.open()
        if not isinstance(entity_type, str):
            return []
        if self._read_only and self._ro_parsed_entities is not None:
            if isinstance(self._ro_parsed_entities, _VerifiedRows):
                if entity_type not in self._ro_parsed_entities.kinds:
                    return ()
                groups = self._ro_verified_entry.setdefault("by_type", {})
                if entity_type not in groups:
                    values = tuple(self._ro_parsed_entities.entities_of_type(entity_type))
                    if not values:
                        return ()
                    groups.setdefault(entity_type, values)
                return groups[entity_type]
            if self._ro_by_type is None:
                entry = self._ro_verified_entry
                groups = entry.get("by_type") if entry is not None else None
                if groups is None:
                    buckets = {}
                    for _, kind, entity, _, _, _ in self._ro_parsed_entities:
                        buckets.setdefault(kind, []).append(entity)
                    groups = {kind: tuple(items) for kind, items in buckets.items()}
                    if entry is not None:
                        groups = entry.setdefault("by_type", groups)
                self._ro_by_type = groups
            return self._ro_by_type.get(entity_type, ())
        if self._read_only and self._ro_entities_rows is not None:
            return (json.loads(row["canonical_json"]) for row in self._ro_entities_rows
                    if row["entity_type"] == entity_type)
        if self._read_only and entity_type == "ROOM" and self._ro_rooms is not None:
            return (json.loads(raw) for _, raw in self._ro_rooms)
        rows = self._conn.execute(
            "SELECT canonical_json FROM canonical_entities WHERE entity_type = ? ORDER BY entity_id",
            (entity_type,))
        return (json.loads(row["canonical_json"]) for row in rows)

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
                "SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
            digest = self._h4_from_rows(rows)
            self._ro_state_digest = digest
            return digest
        self.open()
        token = None if self._conn.in_transaction else self._rw_mutation_token()
        if token is not None and self._rw_state_digest is not None and token == self._rw_state_digest_dv:
            return self._rw_state_digest
        rows = self._conn.execute(
            "SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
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
                kind, entity = self._state.get(payload["entity_id"])
                id_field = ID_FIELD_BY_TYPE.get(kind)
                if (kind != payload["entity_type"] or id_field is None
                        or entity.get(id_field) != payload["entity_id"]):
                    raise ProjectionEventRejectedError("projection entity_id or type mismatch")
                upserted_entity = entity
                upserted_cjson = canonical_json(entity)
                upsert = conn.execute(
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
                # total_changes alone cannot distinguish an ignored statement
                # from a compensating write inside a BEFORE trigger.
                if upsert.rowcount != 1:
                    raise ProjectionError("projection upsert did not affect exactly one row")
            # 7. §10：state_digest 从 SQLite 实体集读回计算（不以内存状态为准）
            if event["event_type"] == COMMITMENT_EVENT and meta.get("state_digest"):
                state_digest = meta["state_digest"]
            else:
                rows = conn.execute(
                    "SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
                if snap is not None and upserted_entity is not None:
                    eid, etype = payload["entity_id"], payload["entity_type"]
                    raw_dig = _entity_digest_from_canonical_json(upserted_cjson)
                    frame = entity_digest_frame(etype, eid, raw_dig)
                    state_digest = self._upsert_h4(rows, snap, eid, etype, upserted_cjson, frame)
                else:
                    state_digest = self._transaction_h4(rows, snap)
            # 8. metadata 推进 + binding 清除（G1：状态已突变，旧 revision 失效）
            now_ts = _now_iso()
            advance = conn.execute(
                "UPDATE projection_metadata SET last_applied_sequence=?, last_event_id=?,"
                " last_event_digest=?, state_digest=?,"
                " source_checkpoint_digest=NULL, source_canonical_revision=NULL, updated_at=?"
                " WHERE id=1",
                (seq, event["event_id"], event["event_digest"], state_digest, now_ts))
            if advance.rowcount != 1:
                raise ProjectionError("projection metadata did not advance exactly one row")
            token = self._rw_mutation_token()
            # Exactly one metadata update and, for a domain event, one upsert.
            # A trigger can otherwise silently change a non-H4 column and let
            # a later binding publish stale rows under a fresh DB signature.
            if token[1] != cur_tok[1] + 1 + int(upserted_entity is not None):
                raise ProjectionError("unexpected SQLite change count during apply")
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
                        eid, etype, json.loads(upserted_cjson), edig, raw_dig, upserted_cjson
                    )
                    snap["frames"][eid] = frame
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
    def _upsert_h4(rows, snap, eid, kind, raw, frame):
        """Prove the complete post-upsert table, then rehash every sorted frame.

        Pop each expected identity exactly once. SQL order may differ from H4
        order; missing, duplicate or unrelated changed rows abort the write.
        """
        remaining = snap["rows_by_id"].copy()
        remaining[eid] = {"entity_type": kind, "canonical_json": raw}
        rows.row_factory = None
        for key, live_kind, live_raw in rows:
            expected = remaining.pop(key, None)
            if (expected is None or expected["entity_type"] != live_kind
                    or expected["canonical_json"] != live_raw):
                raise ProjectionError("unexpected projection row during upsert")
        if remaining:
            raise ProjectionError("missing projection row during upsert")
        ids, frames = snap["ordered_ids"], snap["ordered_frames"]
        index = bisect_left(ids, eid)
        if index < len(ids) and ids[index] == eid:
            frames[index] = frame
        else:
            ids.insert(index, eid)
            frames.insert(index, frame)
        hasher = hashlib.sha256()
        for current in frames:
            hasher.update(current)
        return hasher.hexdigest()

    @staticmethod
    def _transaction_h4(rows, snap):
        """Rehash the entire live membership, reusing only exact immutable H4 frames."""
        if snap is None:
            return SQLiteProjection._h4_from_rows(rows)
        known = snap["rows_by_id"]
        frames = snap["frames"]
        current = {}
        rows.row_factory = None
        for eid, kind, raw in rows:
            old = known.get(eid)
            if eid in current:
                raise ProjectionError("duplicate entity_id %s" % eid)
            if old is not None and old["entity_type"] == kind and old["canonical_json"] == raw:
                current[eid] = frames[eid]
            else:
                digest = _entity_digest_from_canonical_json(raw)
                current[eid] = entity_digest_frame(kind, eid, digest)
        # SQL TEXT decodes to Unicode. Code point order matches UTF-8 byte order.
        hasher = hashlib.sha256()
        for eid in sorted(current):
            hasher.update(current[eid])
        return hasher.hexdigest()

    @staticmethod
    def _h4_from_rows(rows, parsed_by_id=None):
        # Recompute membership, ID and type from the live SQL cursor. Only H1
        # is reusable, and its complete input must be byte-for-byte identical.
        entries = []
        for row in rows:
            eid = row["entity_id"]
            etype = row["entity_type"]
            raw = row["canonical_json"]
            old = parsed_by_id.get(eid) if parsed_by_id is not None else None
            raw_digest = (old[4] if old is not None and old[5] == raw
                          else _entity_digest_from_canonical_json(raw))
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
        state_token = getattr(self, "_rw_state_token", None)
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
            binding = conn.execute(
                "UPDATE projection_metadata SET source_checkpoint_digest=?, "
                "source_canonical_revision=?, updated_at=? WHERE id=1",
                (checkpoint["checkpoint_digest"], revision, now_ts))
            if binding.rowcount != 1:
                raise ProjectionError("checkpoint binding did not affect exactly one row")
            new_tok = self._rw_mutation_token()
            if new_tok[1] != cur_tok[1] + 1:
                raise ProjectionError("unexpected SQLite change count during checkpoint binding")
            conn.execute("COMMIT")
        except BaseException:
            try:
                self._conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # BEGIN 未成功时无活动事务
            raise
        if (snap is not None and snap["embedded_digests_ok"]
                and len(snap["rows_by_id"]) >= _proj_cache_min_entities):
            snap["meta"].update({
                "source_checkpoint_digest": checkpoint["checkpoint_digest"],
                "source_canonical_revision": revision,
                "updated_at": now_ts,
            })
            snap["token"] = new_tok
            self._rw_cached_snap = snap
            # Binding only advanced metadata. The next BEGIN IMMEDIATE still
            # compares against the live connection token before using state.
            if state_token == cur_tok:
                self._rw_state_token = new_tok
            self._rw_verified_dv = new_tok
            self._rw_verified_result = (True, ())
            self._rw_state_digest_dv = new_tok
            self._rw_state_digest = snap["state_digest"]
            sig = _full_db_wal_signature(self.db_path)
            if sig is not None and new_tok == self._rw_mutation_token():
                norm, db_sha, wal_sha, _, _ = sig
                ordered_ids = snap["ordered_ids"]
                rows_dicts = tuple(map(snap["rows_by_id"].__getitem__, ordered_ids))
                parsed = snap["parsed_by_id"]
                if isinstance(parsed, _WriterRows):
                    parsed_entities = _VerifiedRows(rows_dicts, parsed.sources.copy())
                else:
                    parsed_entities = tuple(map(parsed.__getitem__, ordered_ids))
                entry = {
                    "meta": snap["meta"].copy(),
                    "rows_dicts": rows_dicts,
                    "rows_by_id": dict(snap["rows_by_id"]),
                    "parsed_entities": parsed_entities,
                    "frames": snap["frames"].copy(),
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
            " updated_sequence FROM canonical_entities")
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
            if entity_digest_of(entity).hex() != row["entity_digest"]:
                errors.append("行 %s entity_digest 与 canonical_json 内容不一致" % row["entity_id"])
            if entity.get("entity_digest") != row["entity_digest"]:
                errors.append("EMBEDDED_ENTITY_DIGEST_MISMATCH: %s" % row["entity_id"])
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

    def _snapshot_rows(self, rows, known, *, collect=None):
        """Bounded JSON batches only for exact, independently parsed snapshot objects.

        Adjacent arbitrary SQL strings could mask each other's parse errors.
        A matching snapshot H1 also proves the row is a complete JSON object.
        Preserve row order and decode every unmatched string independently.
        """
        batch = []
        size = 0
        max_chars = 128 * 1024
        entities = getattr(self._replay_state, "_entities", None)
        match = entities.matching_row if self._read_only and isinstance(entities, _SnapshotEntities) else None

        def flush():
            payload = "[" + ",".join(r[3] for r, _ in batch) + "]"
            try:
                decoded = json.loads(payload)
            except RecursionError:
                # A single legal object can sit exactly at the decoder depth limit.
                # Retry the same strings individually in the caller's original frame.
                for row, _ in batch:
                    yield row, None, None, None
                return
            for (row, digest), entity in zip(batch, decoded, strict=True):
                yield row, None, digest, entity

        if collect is not None:
            cache_rows, parsed, frames, last_sequence = collect
            rows.row_factory = None
        for row in rows:
            key, kind, schema, raw, column, created, updated = row
            old = known.get(key) if known else None
            source = (match(key, kind, raw)
                      if match is not None and old is None and kind in ID_FIELD_BY_TYPE else None)
            digest = source.frame[-32:] if source is not None else None
            # Only untouched byte-identical rows may lend their verified
            # internal ID, digest, immutable scalar fields and H4 frame.
            defer = (digest is not None and source.summary is not None
                     and kind in ("MEMORY", "PROVENANCE") and source.kind == kind
                     and column == digest.hex())
            if batch and (defer or digest is None or len(batch) >= 128 or size + len(raw) > max_chars):
                yield from flush()
                batch.clear()
                size = 0
            if defer:
                # Summary creation checked the embedded identity and H1 against
                # the frame. matching_digest proved exact current SQL text, and
                # the SQL digest column matched above. Reading the same fields
                # back from _DeferredEntity only repeats those comparisons.
                if collect is not None and updated <= last_sequence and key not in cache_rows:
                    # Keep the matched immutable kind and the one shared schema
                    # literal. Never intern arbitrary values from a database.
                    if schema == CANONICAL_SCHEMA_VERSION:
                        schema = CANONICAL_SCHEMA_VERSION
                    if type(created) is int and type(updated) is int and created == updated:
                        updated = created
                    frames[key] = source.frame
                    cache_rows[key] = {"entity_id": key, "entity_type": source.kind,
                                       "schema_version": schema,
                                       "canonical_json": raw, "entity_digest": column,
                                       "created_sequence": created, "updated_sequence": updated}
                    parsed[key] = source
                    continue
                yield row, None, digest, _DeferredEntity(raw, key, column, source)
            elif digest is None or len(raw) > max_chars:
                yield row, old, None, None
            else:
                batch.append((row, digest))
                size += len(raw)
        if batch:
            yield from flush()

    @staticmethod
    def _same_live_table(rows, previous, last_sequence):
        """Prove every row and membership from the current pinned transaction."""
        remaining = previous["rows_by_id"].copy()
        rows.row_factory = None
        for eid, kind, schema, raw, digest, created, updated in rows:
            old = remaining.pop(eid, None)
            if (old is None or old["entity_type"] != kind or old["schema_version"] != schema
                    or old["canonical_json"] != raw or old["entity_digest"] != digest
                    or old["created_sequence"] != created or old["updated_sequence"] != updated
                    or updated > last_sequence):
                return False
        if remaining:
            return False
        # The writer can also publish a cache. Check its parsed identities
        # and H1 results again before using the order for this new generation.
        parsed = previous["parsed_entities"]
        if isinstance(parsed, _VerifiedRows):
            for row in parsed.rows:
                key = row["entity_id"]
                value = parsed.values[key]
                if type(value) is _SnapshotRow:
                    # Verified exact snapshot bytes already established the
                    # internal ID. Recheck frame binding and H1 against SQL.
                    h1 = value.frame[-32:]
                    if (value.frame != entity_digest_frame(row["entity_type"], key, h1)
                            or h1.hex() != row["entity_digest"]):
                        return False
                elif (value[2].get(ID_FIELD_BY_TYPE[value[1]]) != key
                      or value[4].hex() != row["entity_digest"]):
                    return False
            return True
        return all(entity.get(ID_FIELD_BY_TYPE[kind]) == eid and h1.hex() == digest
                   for eid, kind, entity, digest, h1, _ in parsed)

    def _verify_snapshot(self, checkpoint, *, visit_row=None, cache_committed=False,
                         sequential=False):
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
        query = (
            "SELECT entity_id, entity_type, schema_version, canonical_json, entity_digest,"
            " created_sequence, updated_sequence FROM canonical_entities"
            + (" NOT INDEXED" if sequential else " ORDER BY entity_id"))
        rows = self._conn.execute(query)
        h4_entries = []
        compute_h4 = meta["last_applied_sequence"] > 0
        collect_cache = (
            self._read_only and self._conn is not None
            and self._ro_verified_entry is None and self._ro_pre_marker is not None
        )
        cache_rows = {} if collect_cache else None
        cache_parsed = [] if collect_cache else None
        frames = {} if collect_cache else None
        embedded_digests_ok = True
        # WAL checkpointing often changes file bytes without touching a row.
        # Reuse the order only after an exact table comparison, and always
        # recompute H4. On a mismatch restart in this same pinned transaction.
        previous = _previous_projection(self.db_path) if collect_cache else None
        compact = (sequential and collect_cache and visit_row is None and not previous
                   and isinstance(getattr(self._replay_state, "_entities", None), _SnapshotEntities))
        if compact:
            compact_values = {}
        same_table = False
        if (sequential and visit_row is None and previous and compute_h4
                and previous["state_digest"] == meta["state_digest"]):
            same_table = self._same_live_table(rows, previous, meta["last_applied_sequence"])
            if not same_table:
                rows = self._conn.execute(query)
        if same_table:
            cache_rows = previous["rows_by_id"]
            cache_parsed = previous["parsed_entities"]
            frames = previous["frames"]
            embedded_digests_ok = previous["embedded_digests_ok"]
            scan = ()
        else:
            known = {p[0]: p for p in previous["parsed_entities"]} if previous else {}
            # Only a callback-free sequential scan may collect verified rows
            # directly. Every collected frame participates in the same H4 and
            # the cache remains private until the pinned DB/WAL recheck.
            collect = None
            if compact:
                collect = cache_rows, compact_values, frames, meta["last_applied_sequence"]
            scan = (self._snapshot_rows(rows, known, collect=collect) if sequential else
                    ((r, known.get(r[0]), None, None) for r in rows))
        for row, old, raw_digest, entity in scan:
            eid, kind, schema, raw_json, digest, created, updated = row
            if old is not None and old[1] == kind and old[5] == raw_json:
                entity, raw_digest, raw_json = old[2], old[4], old[5]
            elif raw_digest is None:
                try:
                    entity = json.loads(raw_json)
                except json.JSONDecodeError:
                    errors.append("行 %s canonical_json 不是合法 JSON" % eid)
                    continue
            if not isinstance(entity, (dict, _DeferredEntity)):
                errors.append("行 %s canonical_json 不是对象" % eid)
                continue
            if raw_digest is None:
                raw_digest = self._verified_snapshot_h1(eid, kind, raw_json) or entity_digest_of(entity)
            if raw_digest.hex() != digest:
                errors.append("行 %s entity_digest 与 canonical_json 内容不一致" % eid)
            # The journal may omit an input digest. Its materialized state
            # always carries one, and H1 deliberately excludes this field.
            if entity.get("entity_digest") != digest:
                errors.append("EMBEDDED_ENTITY_DIGEST_MISMATCH: %s" % eid)
                embedded_digests_ok = False
            id_field = ID_FIELD_BY_TYPE.get(kind)
            if id_field is None or entity.get(id_field) != eid:
                errors.append("行 %s entity_id 与实体内部 id 字段不一致" % eid)
            if updated > meta["last_applied_sequence"]:
                errors.append("行 %s updated_sequence 超出投影 head" % eid)
            if collect_cache:
                if eid in cache_rows:
                    errors.append("duplicate entity_id %s" % eid)
                if old is not None and old[1] == kind and old[5] == raw_json:
                    frames[eid] = previous["frames"][eid]
                elif type(entity) is _DeferredEntity:
                    frames[eid] = entity.source.frame
                else:
                    frames[eid] = entity_digest_frame(kind, eid, raw_digest)
                row_dict = {"entity_id": eid, "entity_type": kind, "schema_version": schema,
                            "canonical_json": raw_json, "entity_digest": digest,
                            "created_sequence": created, "updated_sequence": updated}
                # Retaining an unchanged row also avoids constructing a second
                # generation of long-lived objects while an old reader is pinned.
                if old is not None and previous["rows_by_id"][eid] == row_dict:
                    cache_rows[eid] = previous["rows_by_id"][eid]
                    cache_parsed.append(old)
                else:
                    cache_rows[eid] = row_dict
                    parsed_row = (eid, kind, entity, digest, raw_digest, raw_json)
                    if compact:
                        compact_values[eid] = parsed_row
                    else:
                        cache_parsed.append(parsed_row)
            if visit_row is not None:
                detached = collect_cache or type(entity) is _DeferredEntity
                visit_row(row, _copy_decoded_json(entity) if detached else entity, raw_digest)
            if compute_h4 and not collect_cache:
                h4_entries.append((eid.encode("utf-8"), kind.encode("utf-8"), raw_digest))
        computed_state_digest = None
        if compute_h4 and not errors:
            hasher = hashlib.sha256()
            if collect_cache:
                # One sorted view serves H4, parsed rows and raw row publication.
                # SQLite TEXT is decoded Unicode, whose order matches UTF-8 bytes.
                if same_table:
                    for row in previous["rows_dicts"]:
                        hasher.update(frames[row["entity_id"]])
                elif compact:
                    ordered = sorted(cache_rows)
                    for key in ordered:
                        hasher.update(frames[key])
                else:
                    cache_parsed.sort(key=lambda item: item[0])
                    for item in cache_parsed:
                        hasher.update(frames[item[0]])
            else:
                h4_entries.sort(key=lambda item: item[0])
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
                        # Never certify new, same-stat bytes using old pinned rows.
                        if sig == self._ro_pin_signature:
                            rows_by_id = cache_rows
                            if compact:
                                rows_tuple = tuple(map(rows_by_id.__getitem__, ordered))
                                parsed_rows = _VerifiedRows(rows_tuple, compact_values)
                            elif same_table:
                                rows_tuple = previous["rows_dicts"]
                                parsed_rows = cache_parsed
                            else:
                                rows_tuple = tuple(rows_by_id[item[0]] for item in cache_parsed)
                                parsed_rows = tuple(cache_parsed)
                            entry = {
                                "meta": meta.copy(),
                                "rows_dicts": rows_tuple,
                                "rows_by_id": rows_by_id,
                                "parsed_entities": parsed_rows,
                                "frames": frames,
                                "state_digest": computed_state_digest,
                                "embedded_digests_ok": embedded_digests_ok,
                            }
                            # WAL checkpointing can change physical pages without
                            # changing the data. Carry only the index witness,
                            # after the entire pinned table, H4 and metadata
                            # match. Readers still fingerprint the index anew.
                            if same_table and previous["meta"] == meta:
                                entry["fts_health"] = previous.get("fts_health", {}).copy()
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
                        "SELECT entity_id, entity_type, canonical_json FROM canonical_entities")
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
