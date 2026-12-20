"""Disposable replay acceleration bound to an independently published proof."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import io
from itertools import islice
import json
from json.encoder import encode_basestring
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading

from .atomic_files import replace_synced_file
from .content_witness import block_digest
from .engine import CheckpointMismatchError, EngineError
from .jcs import canonical_json
from .segments import _file_stamp, _matches_path
from .state import CanonicalState
from .state_commitment import (COMMITMENT_EVENT, _Document, _resident_document, _unique_object,
                               restore_proven_snapshot, snapshot, verify_prefix, verify_state)


SNAPSHOT_FILENAME = "replay-snapshot.json"
_FORMAT = "EMH_REPLAY_SNAPSHOT_V1"
_FIELDS = {"format", "checkpoint_digest", "sequence", "state_json"}
_CHUNK_CHARS = 64 * 1024


def snapshot_temporary(path):
    """Only a plain file from an interrupted segmented snapshot replacement."""
    if (not re.fullmatch(r"replay-snapshot\.json\.[a-z0-9_]{8}\.tmp", path.name)
            or not (path.parent / "journal-layout.json").is_file()):
        return False
    try:
        _ordinary_file(path)
    except SnapshotRejected:
        return False
    return True


class SnapshotRejected(ValueError):
    """Only a cache miss. The caller must still replay the authoritative log."""


def _ordinary_file(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise SnapshotRejected("SNAPSHOT_INVALID")
    return info


def _proof(checkpoint, events):
    sequence = checkpoint["last_event_sequence"]
    if (not 1 <= sequence <= len(events) or checkpoint["event_count"] != sequence
            or checkpoint["last_event_id"] != events[sequence - 1]["event_id"]
            or checkpoint["last_event_digest"] != events[sequence - 1]["event_digest"]):
        raise CheckpointMismatchError("CHECKPOINT_JOURNAL_MISMATCH")
    event = events[sequence - 1]
    if event["event_type"] != COMMITMENT_EVENT:
        raise SnapshotRejected("SNAPSHOT_INVALID")
    verify_prefix(event, events)
    if checkpoint["state_digest"] != event["payload"]["state_digest"]:
        raise CheckpointMismatchError("CHECKPOINT_STATE_NOT_JOURNAL_BOUND")
    return event["payload"]


def _full_replay(engine):
    events = engine.journal.events
    cp = engine.checkpoints.latest
    if (not engine._opened or engine._write_mode or engine.partial_tail_detected
            or "projection_restore" in engine._open_stats
            or engine._open_stats.get("events") != len(events)
            or engine._open_stats.get("checkpointed_events") != (cp["event_count"] if cp else 0)):
        raise EngineError("SNAPSHOT_FULL_READ_ONLY_REPLAY_REQUIRED")
    return events, cp


def write_snapshot(engine):
    """Publish only from a full read-only replay ending at a checkpointed proof."""
    events, cp = _full_replay(engine)
    if (not events or cp is None or cp["last_event_sequence"] != len(events)
            or events[-1]["event_type"] != COMMITMENT_EVENT):
        raise EngineError("SNAPSHOT_CHECKPOINTED_PROOF_REQUIRED")
    _publish(engine, events, cp, engine.state)


def rebuild_snapshot(engine):
    """Recreate an omitted derivative after restore, without publishing a new proof."""
    events, cp = _full_replay(engine)
    return _rebuild(engine, events, cp)


def maintain_snapshot(engine, checkpoint):
    """Run under the writer lock after the matching checkpoint is durable."""
    if (not engine._opened or not engine._write_mode or not engine._writer_lock.held
            or not engine._maintain_snapshot or checkpoint != engine.checkpoints.latest
            or checkpoint["last_event_digest"] != engine.head["last_event_digest"]):
        raise EngineError("SNAPSHOT_WRITER_CHECKPOINT_REQUIRED")
    if not _rebuild(engine, engine.journal.events, checkpoint):
        raise SnapshotRejected("SNAPSHOT_PROOF_REQUIRED")


def _rebuild(engine, events, cp):
    limit = len(events)
    seen = set()
    while cp is not None:
        sequence = cp["last_event_sequence"]
        digest = cp["checkpoint_digest"]
        if (digest in seen or sequence > limit or cp["event_count"] != sequence
                or (sequence and (cp["last_event_id"] != events[sequence - 1]["event_id"]
                                  or cp["last_event_digest"] != events[sequence - 1]["event_digest"]))):
            raise CheckpointMismatchError("CHECKPOINT_JOURNAL_MISMATCH")
        if sequence and events[sequence - 1]["event_type"] == COMMITMENT_EVENT:
            state = engine.state
            if sequence < len(events):
                state = CanonicalState(schema_gate=engine._schema_gate)
                state.enable_replay_digest_cache()
                try:
                    for event in events[:sequence]:
                        state.validate_payload(event["event_type"], event["payload"])
                        state.apply_event(event["event_type"], event["payload"])
                finally:
                    state.disable_replay_digest_cache()
            _publish(engine, events, cp, state)
            return True
        seen.add(digest)
        limit = sequence
        cp = engine.checkpoints.get_by_digest(cp.get("previous_checkpoint_digest"))
    return False


def _write_document(stream, digest, sequence, raw):
    """Write the same V1 JCS bytes without another full escaped JSON string."""
    def write(data):
        if stream.write(data) != len(data):
            raise OSError("Incomplete replay snapshot write")

    # state_json sorts last. JSON string escaping is per Unicode scalar.
    header = canonical_json({"checkpoint_digest": digest, "format": _FORMAT, "sequence": sequence})
    write((header[:-1] + ',"state_json":"').encode("utf-8"))
    for start in range(0, len(raw), _CHUNK_CHARS):
        write(encode_basestring(raw[start:start + _CHUNK_CHARS])[1:-1].encode("utf-8"))
    write(b'"}')


def _publish(engine, events, cp, state):
    verify_state(_proof(cp, events), state)
    sequence = cp["last_event_sequence"]
    # The independent publisher has already encoded the freshly replayed
    # proof. Avoid serializing the entire state twice at rollover.
    base = getattr(engine, "_commitment_base", None)
    if engine._write_mode and base is not None and base[0] == sequence:
        raw = base[1]
    else:
        _, raw = snapshot(state, sequence)
    path = Path(engine.data_dir) / SNAPSHOT_FILENAME
    try:
        _ordinary_file(path)
    except FileNotFoundError:
        pass
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            _write_document(stream, cp["checkpoint_digest"], sequence, raw)
            stream.flush()
            os.fsync(stream.fileno())
        replace_synced_file(temp, path)
        if engine._write_mode:
            engine._snapshot_sequence = sequence
            engine._commitment_base = (sequence, raw)
    finally:
        Path(temp).unlink(missing_ok=True)


def _same_file(path, stream, baseline):
    info, opened = baseline
    current = os.fstat(stream.fileno())
    entry = _ordinary_file(path)
    if (_file_stamp(opened) != _file_stamp(current) or _file_stamp(info) != _file_stamp(entry)
            or not _matches_path(opened, info) or not _matches_path(current, entry)):
        raise SnapshotRejected("SNAPSHOT_INVALID")


def _document_digest(stream, size):
    if size >= 16 << 20:
        return block_digest(stream, size, b"EMH-SNAPSHOT-BLOCKS-v1\0",
                            lambda block: hashlib.sha256(block).digest())
    data = stream.read(size + 1)
    if len(data) != size:
        raise OSError("Snapshot length changed")
    return hashlib.sha256(data).digest()


# Only a cold, read-only segmented open can prepare a snapshot. No prepared
# object survives this open unless the current journal and checkpoint agree.
_PREPARE_MIN = 32 << 20
_PREPARE_MAX = 192 << 20
_PREPARE_EVENTS = 32768
_prepare_slot = threading.BoundedSemaphore(1)


def _prepare(path, journal_bytes, committed=None):
    # Discard a failed speculative parse in this thread. Passing its traceback
    # through a Future could retain a full document during the serial retry.
    try:
        return _prepare_index(path, journal_bytes, committed)
    except (OSError, ValueError, TypeError, RuntimeError):
        return None


_PIECE_MIN = 32 << 20
_piece_slots = threading.BoundedSemaphore(3)
_piece_code = ("import sys; sys.path.append(sys.argv[1]); "
               "from runtime.state_commitment import _serve_pieces; _serve_pieces()")


def _cuts(raw):
    # Separators are hints only. Nested objects can contain the same bytes.
    first = raw.find('}],"', len(raw) // 3)
    second = raw.find('}],"', len(raw) * 2 // 3)
    if not 0 < first < second:
        return None
    return 0, first + 2, second + 2, len(raw) - 1


def _piece_count(workers, raw, start, stop):
    from .journal import _request
    if not 0 < stop - start <= 64 << 20:
        return 0
    piece = raw[start:stop]
    data = piece if isinstance(piece, memoryview) else piece.encode("utf-8")
    del piece
    if not 0 < len(data) <= 64 << 20:
        return 0
    answer = _request(workers, _piece_code, data)
    if not answer or len(answer) != 36 or answer[:32] != hashlib.sha256(data).digest():
        return 0
    return int.from_bytes(answer[-4:], "big")


def _parallel_rows(raw, cuts, *, keys=None):
    from . import state_commitment as proof
    from .journal import _ScanWorkers
    if any(not 0 < b - a - 1 <= 64 << 20 for a, b in zip(cuts, cuts[1:])):
        return None
    # Only ASCII guarantees identical character and UTF-8 byte offsets.
    # Send immutable views without three temporary string slices. Keep the
    # original string for the independent outer parse and boundary checks.
    source = raw
    if raw.isascii():
        try:
            source = memoryview(raw.encode("utf-8"))
        except MemoryError:
            pass  # Fall back to individually bounded allocations.
    with _ScanWorkers(_piece_slots) as workers, ThreadPoolExecutor(max_workers=3) as pool:
        counts = [pool.submit(_piece_count, workers, source, left + 1, right)
                  for left, right in zip(cuts, cuts[1:])]
        # Hash the exact UTF-8 buffer, including both outer braces, as soon
        # as a piece thread is free. Keep the serial key for other encodings.
        fingerprint = None
        if keys is not None and isinstance(source, memoryview):
            try:
                fingerprint = pool.submit(hashlib.sha256, source)
            except (RuntimeError, OSError, MemoryError):
                pass  # Recover the key with the bounded serial hasher.
        del source
        # Tentative offsets only. Never publish these rows before the worker
        # H1 checks, exact byte bindings and both outer boundaries agree.
        rows = proof._index_rows(raw, True)
        sizes = [f.result() for f in counts]
        if rows is None or not all(sizes) or sum(sizes) != len(rows):
            return None
        ends = iter(rows.values())
        for size, cut in zip(sizes, cuts[1:]):
            last = next(islice(ends, size - 1, size))
            if last.end != cut:
                return None
    if fingerprint is not None:
        try:
            keys.append((len(raw), fingerprint.result().digest()))
        except (RuntimeError, OSError, MemoryError):
            pass
    return rows


def _prepare_rows(raw, *, keys=None):
    from . import state_commitment as proof
    if (len(raw) >= _PIECE_MIN and sys.getsizeof(raw) <= _PREPARE_MAX
            and (os.cpu_count() or 1) >= 8
            and sys.executable and not getattr(sys, "frozen", False)):
        cuts = _cuts(raw)
        if cuts:
            try:
                rows = _parallel_rows(raw, cuts, keys=keys)
                if rows is not None:
                    return rows
            except (OSError, RuntimeError, ValueError, TypeError, LookupError):
                pass
    return proof._index_rows(raw, False)


def _prepare_index(path, journal_bytes, committed=None):
    from . import state_commitment as proof
    doc = _read(path, journal_bytes, prepare_limit=_PREPARE_MAX)
    raw = doc.state_json
    # ASCII byte length is known before hashing. All other documents need
    # the complete UTF-8 measurement before any index can be allocated.
    keys = []
    if type(raw) is str and raw.isascii() and len(raw) >= _PIECE_MIN:
        size = len(raw)
    else:
        key = proof._snapshot_key(raw)
        if not key:
            return None
        keys.append(key)
        size = key[0]
    if not proof._INDEX_MIN_BYTES <= size <= proof._INDEX_MAX_BYTES:
        return None
    # Each entity needs at least one event. Avoid a counting pass on the
    # common small prefix. The hint never changes the actual index limits.
    if (committed is None or committed > proof._INDEX_MAX_ROWS) and proof._over_row_budget(raw):
        return None
    index = _prepare_rows(raw, keys=keys if not keys else None)
    if index is None:
        return None
    key = keys[0] if keys else proof._snapshot_key(raw)
    if not key:
        return None
    from .state import _snapshot_blocks
    return key, proof._Indexed(index, doc, _snapshot_blocks(index))


@contextmanager
def prepare_while_scanning(root, committed):
    """Overlap pure indexing with the scan. A failed scan must still propagate."""
    pending = pool = None
    acquired = False
    try:
        try:
            if committed and committed >= _PREPARE_EVENTS and (os.cpu_count() or 1) >= 4:
                path = Path(root) / SNAPSHOT_FILENAME
                size = _ordinary_file(path).st_size
                if _PREPARE_MIN <= size <= _PREPARE_MAX and _resident_document(size) is None:
                    from .segments import journal_files
                    limit = sum(p.stat().st_size for p in journal_files(root))
                    if size <= 4 * limit + 4096 and _prepare_slot.acquire(blocking=False):
                        acquired = True
                        pool = ThreadPoolExecutor(max_workers=1)
                        pending = pool.submit(_prepare, path, limit, committed)
        except (OSError, ValueError, RuntimeError):
            pass  # The synchronous reader repeats all required checks.
        yield pending
    finally:
        try:
            if pool is not None:
                pool.shutdown(wait=True)
        finally:
            if acquired:
                _prepare_slot.release()


def _read(path, journal_bytes, candidate=None, *, prepare_limit=None):
    try:
        info = _ordinary_file(path)
        if prepare_limit is not None and info.st_size > prepare_limit:
            raise SnapshotRejected("SNAPSHOT_INVALID")
        # The state contains a subset of Journal fields plus per-entity
        # digests and JSON string escaping. Bound even a sparse, damaged file.
        if info.st_size > 4 * journal_bytes + 4096:
            raise SnapshotRejected("SNAPSHOT_INVALID")
        with path.open("rb") as stream:
            baseline = info, os.fstat(stream.fileno())
            _same_file(path, stream, baseline)
            resident = (candidate if candidate is not None and candidate.size == info.st_size
                        else _resident_document(info.st_size))
            if resident is not None:
                # Hash the complete current file. Never treat the stat tuple
                # as proof. Keep the read bounded even if the file grows.
                digest = _document_digest(stream, info.st_size)
                _same_file(path, stream, baseline)
                if digest == resident.digest:
                    return resident
                stream.seek(0)
            data = stream.read(info.st_size + 1)
            _same_file(path, stream, baseline)
            if len(data) != info.st_size:
                raise SnapshotRejected("SNAPSHOT_INVALID")
            file_digest = _document_digest(io.BytesIO(data), len(data))
            text = data.decode("utf-8")
            del data
            doc = json.loads(text, object_pairs_hook=_unique_object)
        if (not isinstance(doc, dict) or set(doc) != _FIELDS or doc["format"] != _FORMAT
                or type(doc["sequence"]) is not int or doc["sequence"] < 1
                or not isinstance(doc["checkpoint_digest"], str)
                or not isinstance(doc["state_json"], str)):
            raise SnapshotRejected("SNAPSHOT_INVALID")
        return _Document(info.st_size, file_digest, doc["checkpoint_digest"], doc["sequence"],
                         doc["state_json"])
    except FileNotFoundError as exc:
        raise SnapshotRejected("SNAPSHOT_MISSING") from exc
    except (OSError, ValueError, RecursionError) as exc:
        raise SnapshotRejected("SNAPSHOT_INVALID") from exc


def restore_snapshot(engine, events, covers_checkpoint, *, pending=None):
    """The caller has verified the whole Journal and loaded its checkpoint chain."""
    prepared = None
    if pending is not None:
        try:
            prepared = pending.result()
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
    # Re-open and hash the entire current file against the prepared bytes.
    # A changed file takes the ordinary synchronous path, never an old index.
    doc = _read(Path(engine.data_dir) / SNAPSHOT_FILENAME, engine.head["byte_offset"],
                prepared[1].document if prepared else None)
    cp = engine.checkpoints.get_by_digest(doc.checkpoint_digest)
    if (cp is None or doc.sequence != cp["last_event_sequence"]
            or not covers_checkpoint(engine.checkpoints, engine.checkpoints.latest, cp)):
        raise SnapshotRejected("SNAPSHOT_INVALID")
    # Contradictions in real checkpoint and Journal records are never cache misses.
    _proof(cp, events)
    base = (doc.sequence, doc.state_json)
    try:
        state, _ = restore_proven_snapshot(
            base, events, engine._schema_gate, keep_replay_digests=base[0] < len(events),
            _document=doc, _prepared=prepared)
    except (ValueError, TypeError, RecursionError) as exc:
        raise SnapshotRejected("SNAPSHOT_INVALID") from exc
    if engine._write_mode:
        engine._commitment_base = base
        engine._snapshot_sequence = base[0]
    return state, cp
