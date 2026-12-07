"""Candidate Operational Store（明确非 Canonical）。

OPERATIONAL_STORE:
  canonical: false
  authority: none
  rebuildable_where_possible: true

- 持久化：console/run/candidates.jsonl（JSONL；旧 snapshot 行 + 链式状态记录）；
- 只存操作层状态：Candidate Queue / Review Status / 审计信息；
- 禁止复制 current_truth / canonical_memory / canonical_decision 作为第二事实源
  （canonical 事实一律经 CanonicalSession 实时读取）；
- 禁止存 secret：DETECTED 阶段不存档 source payload（未过 sensitivity gate）；
  prepare 通过 gate 后才把 envelope 快照写入 candidate（与 ingestion pipeline
  的 save_envelope 时机一致）。

candidate_digest（approval binding 组成之一）：
JCS-SHA256({candidate_id, candidate_type, project_id, room_id, claim,
claim_domain, evidence, evidence_attachments, revision, created_at})——任何内容
变化都会改变 digest；旧记录缺少新增字段时仍保持原 digest 兼容。
"""
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps

from runtime.jcs import canonical_json, jcs_sha256_hex
from runtime.ids import ulid
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .contracts import (
    CANDIDATE_CONTRACT_VERSION,
    CANDIDATE_REQUIRED_FIELDS,
    CANDIDATE_TYPES,
    CANDIDATE_STATUSES,
)
from .paths import candidates_path, ensure_run_dir
from .json_snapshot import detach_json_snapshot

PREFIX = "CAND-"
_UNSET = object()
_LOCK_TIMEOUT_SECONDS = 10.0
_RAW_PAYLOAD_KEYS = frozenset({
    "payload", "exact_source_bytes", "source_bytes", "raw", "raw_text",
    "report", "report_text", "text", "content",
})
_PREPARED_FIELDS = frozenset({
    "envelope", "review_packet", "review_packet_digest", "prepared_digest",
    "sensitivity", "admission", "authority_proposal", "prepare_report",
    "commit_report", "errors", "prepared_at", "approved_at", "rejected_at",
    "reject_reason", "stale_report", "canonical_refs",
})
_IO_METRICS = ContextVar("candidate_store_io_metrics", default=None)
_STORE_RECORD_KEY = "_candidate_store_record"
_STORE_RECORD_VERSION = "EMH_CANDIDATE_STORE_RECORD_V2"
_STORE_RECORD_FIELDS = frozenset({
    "version", "sequence", "previous_record_digest", "record_digest",
})
_EMPTY_RECORD_DIGEST = "0" * 64
_RECORD_DIGEST_PREFIX = b'"record_digest":"'
_CHAINED_RECORD_PREFIX = ('{"%s"' % _STORE_RECORD_KEY).encode("ascii")
_COMPACTION_DELTA_RECORDS = 1024
_COMPACTION_DELTA_BYTES = 64 * 1024 * 1024
_INCREMENTAL_CACHE_MIN_BYTES = 256 * 1024
_CANDIDATE_SNAPSHOT_CACHE_MAX = 4
_PREFIX_BLOCK_BYTES = 256 * 1024
_PREFIX_MAX_READERS = 4
# Concurrent receipts can always verify on their own open handle. At most one
# reader per process fans out, so parallelism never scales with client count.
_parallel_prefix_slot = threading.BoundedSemaphore(1)
_PROJECTION_CANDIDATE_FIELDS = (
    "candidate_id", "candidate_type", "project_id", "room_id", "status",
    "claim", "created_at", "prepared_at", "approved_at", "rejected_at",
    "evidence", "intake_source", "canonical_refs", "normalize_params",
)


def _new_io_metrics():
    return {
        "load_operations": 0,
        "records_loaded": 0,
        "bytes_read": 0,
        "rewrite_operations": 0,
        "append_operations": 0,
        "durable_append_operations": 0,
        "compaction_operations": 0,
        "partial_tail_recoveries": 0,
        "records_written": 0,
        "bytes_written": 0,
        "atomic_replace_operations": 0,
        "get_operations": 0,
        "all_operations": 0,
        "mutation_operations": 0,
        "load_ms": 0.0,
        "rewrite_ms": 0.0,
        "append_ms": 0.0,
        "fsync_ms": 0.0,
        "replace_ms": 0.0,
    }


def _record_io(field, value=1):
    metrics = _IO_METRICS.get()
    if metrics is not None:
        metrics[field] += int(value)


@contextmanager
def _io_duration(field):
    metrics = _IO_METRICS.get()
    started = time.perf_counter() if metrics is not None else None
    try:
        yield
    finally:
        if metrics is not None:
            metrics[field] += (time.perf_counter() - started) * 1000.0


def _timed_io(field):
    def decorate(function):
        @wraps(function)
        def measured(*args, **kwargs):
            with _io_duration(field):
                return function(*args, **kwargs)
        return measured
    return decorate


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def new_candidate_id():
    return PREFIX + ulid()


def candidate_digest(candidate):
    """确定性 candidate digest（binding 用；排除 status/audit 字段）。"""
    preimage = {
        "candidate_id": candidate["candidate_id"],
        "candidate_type": candidate["candidate_type"],
        "project_id": candidate["project_id"],
        "room_id": candidate["room_id"],
        "claim": candidate["claim"],
        "claim_domain": candidate["claim_domain"],
        "evidence": candidate["evidence"],
        "created_at": candidate["created_at"],
    }
    # 兼容 EMH_MEMORY_CANDIDATE_V1 既有记录：仅当新字段真实存在时纳入
    # preimage，避免加载旧 JSONL 后无内容变化却改变 approval binding。
    if "evidence_attachments" in candidate:
        preimage["evidence_attachments"] = candidate["evidence_attachments"]
    if "revision" in candidate:
        preimage["revision"] = candidate["revision"]
    if "synthesis" in candidate:
        preimage["synthesis"] = candidate["synthesis"]
    if "material_set_digest" in candidate:
        preimage["material_set_digest"] = candidate["material_set_digest"]
    return jcs_sha256_hex(preimage)


class CandidateConflictError(ValueError):
    """候选在调用方读取后已被其他 writer 修改（乐观并发冲突）。"""


class CandidateStoreCorruptError(ValueError):
    """Candidate JSONL 不是完整、唯一、可验证的记录集合。"""


class CandidateStoreReadOnlyError(ValueError):
    """Read-only CandidateStore 拒绝任何 mutation surface。"""


def _copy(value):
    return json.loads(canonical_json(value))


def _assert_metadata_only(value, path="evidence"):
    """附加证据只允许 metadata/ref；禁止把未审查原文塞进 candidate store。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in _RAW_PAYLOAD_KEYS:
                raise ValueError("%s.%s 不允许包含 source 原文" % (path, key))
            _assert_metadata_only(item, "%s.%s" % (path, key))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _assert_metadata_only(item, "%s[%d]" % (path, index))
    elif isinstance(value, (bytes, bytearray)):
        raise ValueError("%s 不允许包含 source bytes" % path)


def _store_record_digest(candidate, sequence, previous_record_digest,
                         version=_STORE_RECORD_VERSION):
    stored = _copy(candidate)
    stored[_STORE_RECORD_KEY] = {
        "version": version,
        "sequence": sequence,
        "previous_record_digest": previous_record_digest,
        "record_digest": _EMPTY_RECORD_DIGEST,
    }
    return hashlib.sha256(canonical_json(stored).encode("utf-8")).hexdigest()


def _persisted_record_digest(raw_line, claimed_digest):
    if (not isinstance(claimed_digest, str)
            or len(claimed_digest) != 64
            or any(char not in "0123456789abcdef" for char in claimed_digest)):
        return None
    line = raw_line.strip()
    marker = _RECORD_DIGEST_PREFIX + claimed_digest.encode("ascii") + b'"'
    position = line.find(marker)
    if position < 0:
        return None
    value_start = position + len(_RECORD_DIGEST_PREFIX)
    zeroed = (line[:value_start] + _EMPTY_RECORD_DIGEST.encode("ascii")
              + line[value_start + 64:])
    return hashlib.sha256(zeroed).hexdigest()


def _legacy_record_digest(raw_line, sequence, previous_record_digest):
    prefix = ("EMH_CANDIDATE_STORE_LEGACY_RECORD_V1\n%d\n%s\n"
              % (sequence, previous_record_digest or "")).encode("ascii")
    return hashlib.sha256(prefix + raw_line.strip()).hexdigest()


class _PrefixWitness:
    """Ordered SHA-256 block digests for the exact bytes consumed by the decoder."""

    def __init__(self):
        self.blocks = []
        self.partial = hashlib.sha256()
        self.used = 0
        self.ends_at_newline = False

    def update(self, data):
        if not data:
            return
        self.ends_at_newline = data[-1] == 10
        view = memoryview(data)
        while view:
            take = min(len(view), _PREFIX_BLOCK_BYTES - self.used)
            self.partial.update(view[:take])
            self.used += take
            view = view[take:]
            if self.used == _PREFIX_BLOCK_BYTES:
                self.blocks.append(self.partial.digest())
                self.partial = hashlib.sha256()
                self.used = 0

    def copy(self):
        other = _PrefixWitness()
        other.blocks = self.blocks.copy()
        other.partial = self.partial.copy()
        other.used = self.used
        other.ends_at_newline = self.ends_at_newline
        return other

    def matches(self, handle, st, length):
        expected = self.blocks + ([self.partial.digest()] if self.used else [])
        if length != len(self.blocks) * _PREFIX_BLOCK_BYTES + self.used:
            return False
        readers = min(_PREFIX_MAX_READERS, os.cpu_count() or 1, len(expected) // 4)
        if (readers > 1 and st.st_dev and st.st_ino and stat.S_ISREG(st.st_mode)
                and _parallel_prefix_slot.acquire(blocking=False)):
            try:
                # Each range reads a separate handle to the identical file.
                # Keep the anchor open until all ranges finish. A pathname
                # replacement or failed worker falls back to this anchor.
                identity = st.st_dev, st.st_ino
                results = [(None, 0)] * readers

                def open_regular(path, flags):
                    # A renamed POSIX path may briefly point at a pipe. Check
                    # its identity without waiting for a writer on that pipe.
                    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))

                def read_range(worker):
                    begin = len(expected) * worker // readers
                    end = len(expected) * (worker + 1) // readers
                    try:
                        with open(handle.name, "rb", buffering=0, opener=open_regular) as stream:
                            current = os.fstat(stream.fileno())
                            if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == identity:
                                results[worker] = _verify_prefix_range(stream, length, expected, begin, end)
                    except OSError:
                        pass

                try:
                    with ThreadPoolExecutor(max_workers=readers) as pool:
                        list(pool.map(read_range, range(readers)))
                except (OSError, RuntimeError):
                    # Thread availability is optional. The original descriptor
                    # still supports complete, independent byte verification.
                    pass
                _record_io("bytes_read", sum(count for _, count in results))
                if all(ok is not None for ok, _ in results):
                    return all(ok for ok, _ in results)
            finally:
                _parallel_prefix_slot.release()
        matched, checked = _verify_prefix_range(handle, length, expected, 0, len(expected))
        _record_io("bytes_read", checked)
        return matched


def _verify_prefix_range(stream, length, expected, begin, end):
    buf = memoryview(bytearray(min(_PREFIX_BLOCK_BYTES, length)))
    checked = 0
    try:
        stream.seek(begin * _PREFIX_BLOCK_BYTES)
        for index in range(begin, end):
            need = min(_PREFIX_BLOCK_BYTES, length - index * _PREFIX_BLOCK_BYTES)
            read = 0
            while read < need:
                size = stream.readinto(buf[read:need])
                if not size:
                    return False, checked
                read += size
                checked += size
            if hashlib.sha256(buf[:need]).digest() != expected[index]:
                return False, checked
    except OSError:
        return None, checked
    return True, checked


def _snapshot_cache():
    entries = {}
    lock = threading.RLock()

    def read(store, handle, st, cache_key):
        with lock:
            cached = entries.get(cache_key)
        previous = None
        if cached is not None and cached["identity"] == (st.st_dev, st.st_ino):
            prior = cached["state"]
            if st.st_size >= prior[3]:
                proof = cached["proof"]
                # An append proves nothing about the existing bytes. Only a
                # complete prefix match lets us reuse the decoded records.
                if proof.matches(handle, st, prior[3]):
                    if st.st_size == prior[3]:
                        return prior[:7]
                    if proof.ends_at_newline:
                        handle.seek(prior[3])
                        witness = proof.copy()
                        previous = prior
        if previous is None:
            handle.seek(0)
            witness = _PrefixWitness()
            previous = ({}, 0, None, 0, False, 0, 0, False)
        records, seq, digest, offset, _, delta_records, delta_bytes, chained = previous
        state = store._decode_lines(
            handle, records=dict(records), record_sequence=seq, record_digest=digest,
            last_good_offset=offset, saw_chained_record=chained, delta_records=delta_records,
            delta_bytes=delta_bytes, start_index=seq + 1, witness=witness)
        if not state[4] and state[3] == st.st_size:
            # Published witnesses are private and are only extended by copy.
            entry = {"identity": (st.st_dev, st.st_ino), "state": state, "proof": witness}
            with lock:
                # A reader finishing late must not overwrite a newer reader's
                # snapshot. Its own result still describes its open file.
                if entries.get(cache_key) is cached:
                    if cached is None and len(entries) >= _CANDIDATE_SNAPSHOT_CACHE_MAX:
                        entries.pop(next(iter(entries)))
                    entries[cache_key] = entry
        return state[:7]

    def discard(key):
        with lock:
            entries.pop(key, None)

    return read, discard


_read_large_snapshot, _discard_snapshot = _snapshot_cache()


class CandidateStore:
    """进程安全 JSONL candidate 队列（排他锁 + durable chained append）。"""

    def __init__(self, path=None, *, read_only=False, lock_root=None):
        self._path = os.fspath(path if path is not None else candidates_path())
        self._read_only = bool(read_only)
        self._candidates = {}
        self._record_sequence = 0
        self._record_digest = None
        self._last_good_offset = 0
        self._partial_tail = False
        self._delta_records = 0
        self._delta_bytes = 0
        self._thread_lock = threading.RLock()
        parent = os.path.dirname(os.path.abspath(self._path))
        self._lock_dir = os.fspath(lock_root) if lock_root is not None else \
            os.path.join(parent, ".%s.lock" % os.path.basename(self._path))
        # Construction is observational.  A writer lock is acquired only by a
        # real mutation; read snapshots never create or refresh lock metadata.

    # ---- 持久化 ----
    @contextmanager
    def measure_io(self):
        """Collect request-local actual store I/O without another file scan."""
        metrics = _new_io_metrics()
        token = _IO_METRICS.set(metrics)
        try:
            yield metrics
        finally:
            _IO_METRICS.reset(token)

    def _load(self):
        (records, self._record_sequence, self._record_digest,
         self._last_good_offset, self._partial_tail, self._delta_records,
         self._delta_bytes) = self._read_state(retry_sharing=False)
        # Existing rows are detached individually before a writer changes them.
        self._candidates = dict(records)

    def _candidate_for_update(self, candidate_id):
        previous = self._candidates.get(candidate_id)
        if previous is None:
            raise KeyError("candidate 不存在: %s" % candidate_id)
        candidate = detach_json_snapshot(previous)
        self._candidates[candidate_id] = candidate
        return candidate

    @staticmethod
    def _decode_lines(lines, *, records, record_sequence, record_digest,
                      last_good_offset, saw_chained_record, delta_records,
                      delta_bytes, start_index=1, witness=None):
        partial_tail = False
        for index, raw_line in enumerate(lines, start_index):
            if witness is not None:
                witness.update(raw_line)
            _record_io("bytes_read", len(raw_line))
            line = raw_line.strip()
            if not line:
                last_good_offset += len(raw_line)
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if (not raw_line.endswith(b"\n")
                        and (_CHAINED_RECORD_PREFIX.startswith(line)
                             or line.startswith(_CHAINED_RECORD_PREFIX))):
                    partial_tail = True
                    break
                raise CandidateStoreCorruptError(
                    "CANDIDATE_STORE_CORRUPT: invalid JSONL record at line %d"
                    % index) from exc
            if not isinstance(rec, dict):
                raise CandidateStoreCorruptError(
                    "CANDIDATE_STORE_CORRUPT: record %d is not an object" % index)
            metadata = rec.pop(_STORE_RECORD_KEY, None)
            if metadata is not None and not raw_line.endswith(b"\n"):
                # A chained record is published only as a newline-terminated
                # JSONL entry.  A valid-looking but unterminated final record
                # is therefore still an unpublished crash tail.
                partial_tail = True
                break
            cid = rec.get("candidate_id")
            if not isinstance(cid, str) or not cid:
                raise CandidateStoreCorruptError(
                    "CANDIDATE_STORE_CORRUPT: record %d has no candidate_id"
                    % index)
            next_sequence = record_sequence + 1
            if metadata is None:
                if saw_chained_record:
                    raise CandidateStoreCorruptError(
                        "CANDIDATE_STORE_CORRUPT: legacy record after chained "
                        "record at line %d" % index)
                if cid in records:
                    raise CandidateStoreCorruptError(
                        "CANDIDATE_STORE_CORRUPT: duplicate legacy "
                        "candidate_id %s" % cid)
                next_digest = _legacy_record_digest(
                    raw_line, next_sequence, record_digest)
            else:
                saw_chained_record = True
                if (not isinstance(metadata, dict)
                        or set(metadata) != _STORE_RECORD_FIELDS
                        or metadata.get("version") != _STORE_RECORD_VERSION
                        or not isinstance(metadata.get("sequence"), int)
                        or isinstance(metadata.get("sequence"), bool)
                        or metadata.get("sequence") != next_sequence
                        or metadata.get("previous_record_digest")
                        != record_digest):
                    raise CandidateStoreCorruptError(
                        "CANDIDATE_STORE_CORRUPT: invalid chained record "
                        "metadata at line %d" % index)
                next_digest = _persisted_record_digest(
                    raw_line, metadata.get("record_digest"))
                if metadata.get("record_digest") != next_digest:
                    raise CandidateStoreCorruptError(
                        "CANDIDATE_STORE_CORRUPT: record digest mismatch at "
                        "line %d" % index)
                delta_records += 1
                delta_bytes += len(raw_line)
            records[cid] = rec
            record_sequence = next_sequence
            record_digest = next_digest
            last_good_offset += len(raw_line)
            _record_io("records_loaded")
        return (records, record_sequence, record_digest, last_good_offset,
                partial_tail, delta_records, delta_bytes, saw_chained_record)

    @classmethod
    def _decode_snapshot(cls, lines):
        (records, record_sequence, record_digest, last_good_offset,
         partial_tail, delta_records, delta_bytes, _) = cls._decode_lines(
            lines, records={}, record_sequence=0, record_digest=None,
            last_good_offset=0, saw_chained_record=False,
            delta_records=0, delta_bytes=0, start_index=1)
        return (records, record_sequence, record_digest, last_good_offset,
                partial_tail, delta_records, delta_bytes)

    @_timed_io("load_ms")
    def _read_state(self, *, retry_sharing=True):
        """Read the last complete chained generation without writer metadata.

        Writers serialize reload-and-append under WriterLock.  Complete records
        are digest chained; a final incomplete JSONL record is an unpublished
        crash tail and is ignored by readers.  A later writer truncates only
        that tail while holding WriterLock.  Complete malformed records, chain
        gaps, stale generations and digest mismatches always fail closed.
        """
        _record_io("load_operations")
        cache_key = os.path.abspath(self._path)
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                with open(self._path, "rb") as handle:
                    st = os.fstat(handle.fileno())
                    if st.st_size >= _INCREMENTAL_CACHE_MIN_BYTES:
                        return _read_large_snapshot(self, handle, st, cache_key)
                    return self._decode_snapshot(handle)
            except FileNotFoundError:
                if not os.path.exists(self._path):
                    _discard_snapshot(cache_key)
                    return {}, 0, None, 0, False, 0, 0
            except CandidateStoreCorruptError:
                _discard_snapshot(cache_key)
                raise
            except OSError:
                if not retry_sharing or time.monotonic() >= deadline:
                    raise
            if not retry_sharing or time.monotonic() >= deadline:
                raise CandidateStoreCorruptError(
                    "CANDIDATE_STORE_SNAPSHOT_UNAVAILABLE")
            time.sleep(0.01)

    def _read_snapshot(self, *, retry_sharing=True):
        return self._read_state(retry_sharing=retry_sharing)[0]

    def _truncate_partial_tail(self):
        if not self._partial_tail:
            return
        with open(self._path, "r+b") as handle:
            handle.truncate(self._last_good_offset)
            with _io_duration("fsync_ms"):
                handle.flush()
                os.fsync(handle.fileno())
        self._partial_tail = False
        _discard_snapshot(os.path.abspath(self._path))
        _record_io("partial_tail_recoveries")

    def _write_append(self, payload_bytes):
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(self._path, flags, 0o644)
        try:
            view = memoryview(payload_bytes)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("candidate append made no progress")
                view = view[written:]
            with _io_duration("fsync_ms"):
                os.fsync(fd)
        finally:
            os.close(fd)

    @_timed_io("rewrite_ms")
    def _compact(self):
        """Atomically bound accumulated delta history; never a per-update path."""
        parent = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(parent, exist_ok=True)
        encoded_lines = [
            (canonical_json(self._candidates[cid]) + "\n").encode("utf-8")
            for cid in sorted(self._candidates)
        ]
        payload_bytes = b"".join(encoded_lines)
        _record_io("compaction_operations")
        _record_io("rewrite_operations")
        _record_io("records_written", len(encoded_lines))
        _record_io("bytes_written", len(payload_bytes))
        fd, tmp_path = tempfile.mkstemp(
            dir=parent, prefix=".%s." % os.path.basename(self._path),
            suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload_bytes)
                with _io_duration("fsync_ms"):
                    handle.flush()
                    os.fsync(handle.fileno())
            with _io_duration("replace_ms"):
                deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
                while True:
                    try:
                        os.replace(tmp_path, self._path)
                        break
                    except PermissionError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            _record_io("atomic_replace_operations")
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
            raise

        self._record_sequence = 0
        self._record_digest = None
        for encoded in encoded_lines:
            self._record_sequence += 1
            self._record_digest = _legacy_record_digest(
                encoded, self._record_sequence, self._record_digest)
        self._last_good_offset = len(payload_bytes)
        self._partial_tail = False
        self._delta_records = 0
        self._delta_bytes = 0
        _discard_snapshot(os.path.abspath(self._path))

    def _compact_if_needed(self):
        if (self._delta_records >= _COMPACTION_DELTA_RECORDS
                or self._delta_bytes >= _COMPACTION_DELTA_BYTES):
            self._compact()

    @_timed_io("append_ms")
    def _append(self, candidate_id):
        parent = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(parent, exist_ok=True)
        candidate = self._candidates[candidate_id]
        sequence = self._record_sequence + 1
        stored = dict(candidate)
        stored[_STORE_RECORD_KEY] = {
            "version": _STORE_RECORD_VERSION,
            "sequence": sequence,
            "previous_record_digest": self._record_digest,
            "record_digest": _EMPTY_RECORD_DIGEST,
        }
        zeroed_bytes = canonical_json(stored).encode("utf-8")
        digest = hashlib.sha256(zeroed_bytes).hexdigest()
        placeholder = _RECORD_DIGEST_PREFIX + _EMPTY_RECORD_DIGEST.encode("ascii") + b'"'
        marker_pos = zeroed_bytes.find(placeholder)
        if zeroed_bytes.startswith(_CHAINED_RECORD_PREFIX) and marker_pos >= 0:
            value_start = marker_pos + len(_RECORD_DIGEST_PREFIX)
            payload_bytes = (
                zeroed_bytes[:value_start]
                + digest.encode("ascii")
                + zeroed_bytes[value_start + 64:]
                + b"\n"
            )
        else:
            stored[_STORE_RECORD_KEY]["record_digest"] = digest
            payload_bytes = (canonical_json(stored) + "\n").encode("utf-8")
        _record_io("append_operations")
        _record_io("records_written")
        _record_io("bytes_written", len(payload_bytes))
        self._write_append(payload_bytes)
        self._record_sequence = sequence
        self._record_digest = digest
        self._last_good_offset += len(payload_bytes)
        self._delta_records += 1
        self._delta_bytes += len(payload_bytes)
        _record_io("durable_append_operations")

    def _acquire_process_lock(self):
        lock = WriterLock(self._lock_dir)
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                lock.acquire("candidate-store-pid-%d" % os.getpid())
                return lock
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    @contextmanager
    def _mutation(self):
        """串行化 reload/append；reload 防止 lost update。"""
        if self._read_only:
            raise CandidateStoreReadOnlyError(
                "CANDIDATE_STORE_READ_ONLY: mutation is forbidden")
        with self._thread_lock:
            from .installation import candidate_mutation_context
            context = candidate_mutation_context(self._path)
            caller_lock_dir = self._lock_dir
            if context is not None:
                self._lock_dir = context["lock_root"]
            lock = None
            try:
                lock = self._acquire_process_lock()
                if candidate_mutation_context(self._path) != context:
                    raise CandidateStoreReadOnlyError("PRODUCTION_CONTROL_CHANGED")
                if context is not None:
                    # Physical aliases share both the selected path and lock;
                    # compaction must never replace an alternate hardlink name.
                    self._path = context["path"]
                self._load()
                if context is not None and context.get("setup_write") and self._partial_tail:
                    raise CandidateStoreReadOnlyError("SETUP_WRITE_PARTIAL_CANDIDATE")
                if context is not None and context.get("first_write"):
                    if self._partial_tail:
                        raise CandidateStoreReadOnlyError("FIRST_WRITE_PARTIAL_TAIL_REQUIRES_EXPLICIT_RECOVERY")
                    # Preserve the physical first-write chain until attribution
                    # has been resolved; ordinary compaction remains unchanged.
                    yield
                    return
                self._truncate_partial_tail()
                self._compact_if_needed()
                yield
            finally:
                if lock is not None:
                    lock.release()
                self._lock_dir = caller_lock_dir

    # ---- 查询 ----
    def get(self, candidate_id):
        _record_io("get_operations")
        rec = self._read_snapshot().get(candidate_id)
        return None if rec is None else detach_json_snapshot(rec)

    def all(self, status=None, candidate_type=None, project_id=None):
        _record_io("all_operations")
        records = self._read_snapshot()
        out = [records[cid] for cid in sorted(records)]
        if project_id is not None:
            out = [c for c in out if c.get("project_id") == project_id]
        if status is not None:
            out = [c for c in out if c["status"] == status]
        if candidate_type is not None:
            out = [c for c in out if c["candidate_type"] == candidate_type]
        return [detach_json_snapshot(c) for c in out]

    def recent_for_project(self, project_id, limit=50):
        """Return detached snapshots for up to the last ``limit`` candidates of a project.

        Filters and slices before detaching so large stores do not deep-copy
        records discarded by the wire limit.
        """
        _record_io("all_operations")
        limit = max(1, int(limit))
        records = self._read_snapshot()
        matched_ids = [
            cid for cid in sorted(records)
            if records[cid].get("project_id") == project_id
        ][-limit:]
        return [detach_json_snapshot(records[cid]) for cid in matched_ids]

    def projection_candidates(self, project_id=None):
        """Return lightweight detached candidate slices for context projection and health.

        Skips deep-copying large envelope/review_packet blobs that projection
        and health never read, while preserving exact field semantics and immutability.
        """
        _record_io("all_operations")
        records = self._read_snapshot()
        out = []
        for cid in sorted(records):
            rec = records[cid]
            if project_id is not None and rec.get("project_id") != project_id:
                continue
            slim = {
                key: detach_json_snapshot(rec[key])
                for key in _PROJECTION_CANDIDATE_FIELDS
                if key in rec
            }
            cr = rec.get("commit_report")
            if isinstance(cr, dict) and "approval" in cr:
                slim["commit_report"] = {"approval": detach_json_snapshot(cr["approval"])}
            out.append(slim)
        return out

    def lookup_for_receipt(self, *, project_id, room_id, receipt_id, payload_hash):
        """Find an existing Candidate matching receipt_id or (room_id, payload_hash).

        Avoids deep-copying all non-matching candidates in large stores.
        Returns (matched_candidate_copy_or_None, same_id_conflict, candidates_read).
        """
        _record_io("all_operations")
        records = self._read_snapshot()
        same_id = False
        candidates_read = 0
        for cid in sorted(records):
            candidate = records[cid]
            candidates_read += 1
            if candidate.get("project_id") != project_id:
                continue
            fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
            evidence_hash = (candidate.get("evidence") or {}).get("content_hash")
            if fetch.get("report_id") == receipt_id:
                same_id = True
                if (candidate.get("room_id") == room_id
                        and evidence_hash == payload_hash):
                    return detach_json_snapshot(candidate), False, candidates_read
            elif (candidate.get("room_id") == room_id
                  and evidence_hash == payload_hash):
                return detach_json_snapshot(candidate), False, candidates_read
        return None, same_id, candidates_read

    def by_receipt_id(self, receipt_id):
        """Return exact Candidate bindings for one Receipt identity."""
        out = []
        for candidate in self._read_snapshot().values():
            fetch = (candidate.get("intake_source") or {}).get("fetch") or {}
            if fetch.get("report_id") == receipt_id:
                out.append(candidate)
        return [detach_json_snapshot(candidate) for candidate in sorted(
            out, key=lambda item: item.get("candidate_id") or "")]

    def needs_review(self):
        return self.all(status="READY_FOR_REVIEW")

    def pending_count(self):
        return len([c for c in self._read_snapshot().values()
                    if c["status"] in (
                        "DETECTED", "PREPARED", "READY_FOR_REVIEW")])

    def find_by_material_set_digest(self, digest, *, project_id, room_id):
        """Idempotent lookup scoped to the exact project and Room identity."""
        matches = [item for item in self._read_snapshot().values()
                   if (item.get("material_set_digest") == digest
                       and item.get("project_id") == project_id
                       and item.get("room_id") == room_id)]
        if not matches:
            return None
        matches.sort(key=lambda item: item["candidate_id"])
        return detach_json_snapshot(matches[0])

    # ---- 变更 ----
    def create(self, *, candidate_type, project_id, room_id, claim, claim_domain,
               evidence, created_at=None, envelope=None, normalize_params=None,
               sensitivity_hint=None, intake_source=None, authority_proposal=None,
               extra=None, evidence_attachments=None, synthesis=None,
               material_set_digest=None):
        """intake 创建（DETECTED；envelope 默认不落盘——未过 sensitivity gate）。

        intake_source: 操作层取数元数据（adapter + fetch 参数），prepare 时
        实时重建 envelope（DETECTED 阶段不保存 payload，零 secret bytes）；
        normalize_params: dry_run/approve 复用（claim_text/memory_type/confidence
        /authority_level/claim_domain/verification_status/sensitivity_class）。
        """
        _record_io("mutation_operations")
        if candidate_type not in CANDIDATE_TYPES:
            raise ValueError("未知 candidate_type: %r" % (candidate_type,))
        if not (isinstance(claim, str) and claim.strip()):
            raise ValueError("claim 必须为非空字符串")
        if not isinstance(evidence, dict):
            raise ValueError("evidence 必须为对象")
        _assert_metadata_only(evidence)
        if intake_source is not None:
            _assert_metadata_only(intake_source, "intake_source")
        attachments = list(evidence_attachments or [])
        _assert_metadata_only(attachments, "evidence_attachments")
        if synthesis is not None:
            _assert_metadata_only(synthesis, "synthesis")
        created_at = created_at or now_iso()
        with self._mutation():
            candidate = {
                "candidate_contract_version": CANDIDATE_CONTRACT_VERSION,
                "candidate_id": new_candidate_id(),
                "candidate_type": candidate_type,
                "project_id": project_id,
                "room_id": room_id,
                "claim": claim.strip(),
                "claim_domain": claim_domain,
                "evidence": dict(evidence),
                "evidence_attachments": attachments,
                "revision": 1,
                "revision_history": [],
                "provenance": extra.get("provenance") if extra else None,
                "sensitivity_hint": sensitivity_hint,
                "intake_source": intake_source,
                "normalize_params": dict(normalize_params or {}),
                "authority_proposal": authority_proposal,
                "created_at": created_at,
                "candidate_digest": None,
                "status": "DETECTED",
                "audit": {"intake_method": (extra or {}).get("intake_method", "api")},
            }
            if synthesis is not None:
                candidate["synthesis"] = dict(synthesis)
            if material_set_digest is not None:
                candidate["material_set_digest"] = material_set_digest
            for k in CANDIDATE_REQUIRED_FIELDS:
                if k not in candidate:
                    raise ValueError("candidate 缺字段: %s" % k)
            candidate["candidate_digest"] = candidate_digest(candidate)
            self._candidates[candidate["candidate_id"]] = candidate
            self._append(candidate["candidate_id"])
            return _copy(candidate)

    def update(self, candidate_id, expected_candidate_digest=None, **fields):
        _record_io("mutation_operations")
        with self._mutation():
            rec = self._candidate_for_update(candidate_id)
            if (expected_candidate_digest is not None
                    and rec.get("candidate_digest") != expected_candidate_digest):
                raise CandidateConflictError(
                    "CANDIDATE_CONCURRENT_MODIFICATION: %s" % candidate_id)
            allowed = {"status", "envelope", "normalize_params", "review_packet",
                       "review_packet_digest", "prepared_digest", "sensitivity",
                       "admission", "authority_proposal", "intake_source",
                       "prepare_report", "commit_report", "errors",
                       "prepared_at", "approved_at", "rejected_at", "reject_reason",
                       "stale_report", "canonical_refs", "updated_at"}
            unknown = set(fields) - allowed
            if unknown:
                raise ValueError("不允许更新字段: %s" % sorted(unknown))
            if "status" in fields and fields["status"] not in CANDIDATE_STATUSES:
                raise ValueError("未知 candidate status: %r" % (fields["status"],))
            rec.update(fields)
            rec["updated_at"] = now_iso()
            self._append(candidate_id)
            return _copy(rec)

    @staticmethod
    def _assert_mutable(rec):
        if rec["status"] in ("APPROVED", "REJECTED", "PREPARED"):
            raise ValueError("candidate %s 状态 %s 不允许修改"
                             % (rec["candidate_id"], rec["status"]))

    @staticmethod
    def _start_revision(rec, action, changed_fields):
        stamp = now_iso()
        history = list(rec.get("revision_history") or [])
        history.append({
            "revision": rec.get("revision", 1),
            "candidate_digest": rec.get("candidate_digest"),
            "status": rec.get("status"),
            "action": action,
            "changed_fields": sorted(changed_fields),
            "superseded_at": stamp,
        })
        rec["revision_history"] = history[-64:]
        rec["revision"] = rec.get("revision", 1) + 1
        for field in _PREPARED_FIELDS:
            rec.pop(field, None)
        rec["status"] = "DETECTED"
        rec["updated_at"] = stamp

    def revise(self, candidate_id, *, claim=_UNSET, claim_domain=_UNSET,
               evidence=_UNSET, intake_source=_UNSET,
               normalize_params=_UNSET, sensitivity_hint=_UNSET,
               authority_proposal=_UNSET):
        """版本化修改候选；清除旧 prepare/binding，原 revision 仅留 digest 审计。"""
        _record_io("mutation_operations")
        changes = {
            "claim": claim, "claim_domain": claim_domain, "evidence": evidence,
            "intake_source": intake_source, "normalize_params": normalize_params,
            "sensitivity_hint": sensitivity_hint,
            "authority_proposal": authority_proposal,
        }
        supplied = {key: value for key, value in changes.items()
                    if value is not _UNSET}
        if not supplied:
            raise ValueError("revise 至少需要一个变更字段")
        if "claim" in supplied:
            if not (isinstance(supplied["claim"], str)
                    and supplied["claim"].strip()):
                raise ValueError("claim 必须为非空字符串")
            supplied["claim"] = supplied["claim"].strip()
        if "evidence" in supplied:
            if not isinstance(supplied["evidence"], dict):
                raise ValueError("evidence 必须为对象")
            _assert_metadata_only(supplied["evidence"])
            supplied["evidence"] = dict(supplied["evidence"])
        if "intake_source" in supplied:
            _assert_metadata_only(supplied["intake_source"], "intake_source")
        if "normalize_params" in supplied:
            supplied["normalize_params"] = dict(supplied["normalize_params"] or {})
        with self._mutation():
            rec = self._candidate_for_update(candidate_id)
            self._assert_mutable(rec)
            changed = [key for key, value in supplied.items()
                       if rec.get(key) != value]
            if not changed:
                return _copy(rec)
            self._start_revision(rec, "REVISE", changed)
            rec.update(supplied)
            if "claim" in supplied:
                params = dict(rec.get("normalize_params") or {})
                params["claim_text"] = supplied["claim"]
                rec["normalize_params"] = params
            if "claim_domain" in supplied:
                params = dict(rec.get("normalize_params") or {})
                params["claim_domain"] = supplied["claim_domain"]
                rec["normalize_params"] = params
            rec["candidate_digest"] = candidate_digest(rec)
            self._append(candidate_id)
            return _copy(rec)

    def attach_evidence(self, candidate_id, *, evidence, intake_source,
                        attachment_type="SUPPORTING"):
        """附加 metadata-only evidence；原文必须留在已过 gate 的 source store。"""
        _record_io("mutation_operations")
        if not isinstance(evidence, dict):
            raise ValueError("evidence 必须为对象")
        if not isinstance(intake_source, dict):
            raise ValueError("intake_source 必须为对象")
        _assert_metadata_only(evidence)
        _assert_metadata_only(intake_source, "intake_source")
        attachment = {
            "attachment_type": attachment_type,
            "evidence": dict(evidence),
            "intake_source": dict(intake_source),
            "attached_at": now_iso(),
        }
        with self._mutation():
            rec = self._candidate_for_update(candidate_id)
            self._assert_mutable(rec)
            attachments = list(rec.get("evidence_attachments") or [])
            identity = (evidence.get("source_ref"), evidence.get("source_revision"),
                        evidence.get("content_hash"))
            primary = rec.get("evidence") or {}
            if identity == (primary.get("source_ref"), primary.get("source_revision"),
                            primary.get("content_hash")):
                raise ValueError("attached evidence duplicates primary evidence")
            for existing in attachments:
                meta = existing.get("evidence") or {}
                if identity == (meta.get("source_ref"), meta.get("source_revision"),
                                meta.get("content_hash")):
                    return _copy(rec)
            self._start_revision(rec, "ATTACH_EVIDENCE", ["evidence_attachments"])
            attachments.append(attachment)
            rec["evidence_attachments"] = attachments
            rec["candidate_digest"] = candidate_digest(rec)
            self._append(candidate_id)
            return _copy(rec)


def evidence_from_envelope(envelope, source_filename=None, observation_time=None):
    """ingestion envelope -> candidate evidence 块（机械映射）。"""
    return {
        "source_type": envelope["source_type"],
        "source_ref": envelope["source_ref"],
        "source_revision": envelope.get("source_revision"),
        "content_hash": envelope["source_content_hash"],
        "observation_time": observation_time or envelope["received_at"],
        "source_filename": source_filename
        or envelope.get("payload", {}).get("source_filename"),
    }


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
