"""Opt-in, single-writer segmented JSONL. No in-place conversion or tail repair.

The legacy events.jsonl slot becomes a directory so an old writer cannot open
it as an empty log. An external marker commits the ordered physical bytes.
Never infer a new layout by globbing after an interrupted publication.
"""
import hashlib
import io
import json
import os
import stat
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from .atomic_files import replace_synced_file, sync_directory


class SegmentError(ValueError):
    """A layout is incomplete, inconsistent or unsuitable for conversion."""


LAYOUT_FILENAME = "journal-layout.json"
_FORMAT = "EMH_SEGMENTED_JOURNAL_V1"
_WINDOWS_FILE_TIMES = os.name == "nt" and hasattr(os.stat_result, "st_birthtime_ns")


def _limit(value):
    if type(value) is not int or not 4096 <= value <= 1 << 30:
        raise SegmentError("segment_bytes must be an integer from 4096 through 1073741824")
    return value


def _path(root, number):
    return root / "events.jsonl" / ("%016d.jsonl" % number)


def _is_plain(info, *, directory=False):
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _plain(path, *, directory=False):
    info = path.lstat()
    if not _is_plain(info, directory=directory):
        raise SegmentError("Linked or unexpected journal entry: %s" % path.name)
    return info


def _directory_stamp(directory):
    info = _plain(directory, directory=True)
    return info.st_dev, info.st_ino, info.st_mtime_ns


def _file_stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _matches_path(handle, entry):
    """Compare a handle with a plain path without mixing Windows clock domains."""
    if not _is_plain(handle) or not _is_plain(entry):
        return False
    if not _WINDOWS_FILE_TIMES:
        return _file_stamp(handle) == _file_stamp(entry)
    # Windows Python 3.12 can report creation time for lstat().st_ctime_ns
    # and ChangeTime for fstat().st_ctime_ns. Keep full ctime in all stored
    # stamps. Use the explicit creation time only across the two APIs.
    return (_file_stamp(handle)[:4] == _file_stamp(entry)[:4]
            and handle.st_birthtime_ns == entry.st_birthtime_ns)


def _file_identity(path):
    """Return a stamp source comparable with the segment's original handle."""
    before = _plain(path)
    if not _WINDOWS_FILE_TIMES:
        return before
    with open(path, "rb") as stream:
        handle = os.fstat(stream.fileno())
        after = _plain(path)
        if (_file_stamp(before) != _file_stamp(after)
                or not _matches_path(handle, before) or not _matches_path(handle, after)):
            raise SegmentError("Journal segment changed during identity check")
        return handle


def _encode(obj):
    return (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def _metadata(limit, count, size, digest):
    body = dict(format=_FORMAT, segment_bytes=limit, segment_count=count,
                byte_count=size, segments_sha256=digest)
    body["checksum"] = hashlib.sha256(_encode(body)).hexdigest()
    return _encode(body)


def _inspect(root):
    marker = root / LAYOUT_FILENAME
    directory = root / "events.jsonl"
    if not os.path.lexists(marker):
        if directory.is_dir():
            raise SegmentError("Missing journal layout marker")
        return None
    _plain(root, directory=True)
    _plain(directory, directory=True)
    if _plain(marker).st_size > 1024:
        raise SegmentError("Oversized journal layout marker")
    raw = marker.read_bytes()
    try:
        data = json.loads(raw)
        limit = _limit(data["segment_bytes"])
        count = data["segment_count"]
        size = data["byte_count"]
        digest = data["segments_sha256"]
        if (type(count) is not int or count < 1 or type(size) is not int or size < 0
                or not isinstance(digest, str) or len(bytes.fromhex(digest)) != 32
                or _metadata(limit, count, size, digest) != raw):
            raise SegmentError("Invalid journal layout")
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise SegmentError("Invalid journal layout marker") from exc
    files = sorted(directory.iterdir(), key=lambda p: p.name)
    if len(files) != count:
        raise SegmentError("Missing or unexpected journal segments")
    total = 0
    for number, path in enumerate(files, 1):
        if path.name != _path(root, number).name:
            raise SegmentError("Non-contiguous journal segments")
        length = _plain(path).st_size
        if not length and count > 1:
            raise SegmentError("Unexpected empty journal segment")
        total += length
    if total != size:
        raise SegmentError("Journal length differs from layout")
    return files, limit, raw


def journal_files(canonical_root):
    """Physical paths in concatenation order. JournalStore verifies their bytes."""
    root = Path(canonical_root)
    layout = _inspect(root)
    return layout[0] if layout else [root / "events.jsonl"]


def _sync(stream):
    stream.flush()
    os.fsync(stream.fileno())


def _write(stream, data):
    if stream.write(data) != len(data):
        raise OSError("Incomplete segment write")


def _marker(limit, count, size, sealed, active):
    # Hash fixed-width per-segment digests in order. Keep only two mutable
    # hash states, so each append need only hash its own bytes.
    combined = sealed.copy()
    combined.update(active.digest())
    return _metadata(limit, count, size, combined.hexdigest())


def create_layout(canonical_root, original_file_path, segment_bytes):
    """Split a verified source into a new staging root, preserving every byte."""
    root = Path(canonical_root)
    source = Path(original_file_path)
    limit = _limit(segment_bytes)
    _plain(root, directory=True)
    _plain(source)
    directory = root / "events.jsonl"
    marker = root / LAYOUT_FILENAME
    if os.path.lexists(marker) or os.path.lexists(directory):
        raise SegmentError("Journal destination already exists")
    directory.mkdir()
    sync_directory(root)
    sealed = hashlib.sha256()
    size = 0
    files = []
    with source.open("rb") as original:
        line = original.readline()
        while line or not files:
            path = _path(root, len(files) + 1)
            active = hashlib.sha256()
            with path.open("xb") as out:
                while line and (not out.tell() or out.tell() + len(line) <= limit):
                    _write(out, line)
                    size += len(line)
                    active.update(line)
                    line = original.readline()
                _sync(out)
            files.append(path)
            if line:
                sealed.update(active.digest())
    sync_directory(directory)
    with marker.open("xb") as out:
        _write(out, _marker(limit, len(files), size, sealed, active))
        _sync(out)
    sync_directory(root)
    return files


class _HashedReader:
    """Hash the very bytes decoded by JournalStore, without a second file pass."""
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.last = b""

    def read(self, size):
        data = self.stream.read(size)
        self.digest.update(data)
        self.last = data[-1:]
        return data

    def readline(self, size):
        line = self.stream.readline(size)
        self.digest.update(line)
        self.last = line[-1:]
        return line


_PARALLEL_MIN_BYTES = 1 << 20  # Minimum average, avoid thread overhead on tiny files.
_COLD_MIN_BYTES = 4 << 20
_ACTIVE_MIN_BYTES = 4 << 20


class _CheckedBytes(io.BytesIO):
    """An open-private segment, with the SHA-256 of precisely these bytes."""
    def __init__(self, data, reader):
        super().__init__(data)
        self.digest = reader.digest
        self.last = reader.last


def _read_sealed(path, expected, check):
    if not 0 < expected <= 32 << 20:
        return None
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_size != expected:
            return None  # Reopen with the ordinary bounded streaming rules.
        reader = _HashedReader(stream)
        data = reader.read(expected)
        if len(data) != expected:
            raise SegmentError("Short sealed segment read")
    result = _CheckedBytes(data, reader)
    if check is not None and _COLD_MIN_BYTES <= expected <= 16 << 20:
        result.candidate = check(data, reader.digest.digest())
    return result, info


def _active_candidate(path, expected, check):
    # The active file can change. Return no handle, stamp or authoritative
    # bytes from this early read. Only a complete LF-delimited run is useful.
    try:
        with path.open("rb") as stream:
            data = stream.read(expected)
            if stream.read(1):
                return None
        if len(data) == expected and data.endswith(b"\n"):
            return check(data, hashlib.sha256(data).digest())
    except OSError:
        pass  # The ordinary open below will still observe any read error.
    return None


def _ordinary_reader(path, candidate=None):
    with path.open("rb") as stream:
        reader = _HashedReader(stream)
        reader.candidate = candidate
        yield path, reader, os.fstat(stream.fileno())


def _ordered_readers(files, sizes, check):
    # Sizes are only scheduling hints from the previous index. Every open
    # reads each file again. Only the caller can verify identities and chain
    # links, in order, against this open's actual layout and file bytes.
    probe = check is not None and len(files) >= 5
    cold = probe and not sizes
    if probe:
        # Sample only for the scheduling decision. Size subsequent sealed
        # segments as they enter the same bounded three-reader window.
        sizes = [p.stat().st_size for p in files[:min(16, len(files) - 1)]]
    n = min(len(files) - 1, len(sizes))
    if n < 2 or sum(sizes[:n]) < n * _PARALLEL_MIN_BYTES:
        n = 0
    elif probe:
        n = len(files) - 1
    if n:
        try:
            pool = ThreadPoolExecutor(max_workers=3)
        except (RuntimeError, OSError):
            n = 0
    if n:
        with pool:
            queue = deque()
            submitting = True
            tail = None
            for i, path in enumerate(files[:n]):
                while submitting and len(queue) < min(3, n - i):
                    j = i + len(queue)
                    try:
                        size = sizes[j] if j < len(sizes) else files[j].stat().st_size
                        future = pool.submit(_read_sealed, files[j], size, check)
                    except (RuntimeError, OSError):
                        # Drain previously submitted reads in order. Errors
                        # from those tasks still propagate to the caller.
                        submitting = False
                    else:
                        queue.append(future)
                if cold and submitting and len(queue) < 3:
                    # Fill only a spare slot in the last window. Do not
                    # enlarge the queue or compete with sealed segments.
                    cold = False
                    try:
                        size = files[-1].stat().st_size
                        if _ACTIVE_MIN_BYTES <= size <= 16 << 20:
                            tail = pool.submit(_active_candidate, files[-1], size, check)
                    except (RuntimeError, OSError, MemoryError):
                        pass
                item = queue.popleft().result() if queue else None
                if item is None:
                    yield from _ordinary_reader(path)
                else:
                    yield path, *item
        if tail is not None:
            # consume() requires the fresh read's length and SHA-256,
            # predecessor, uniqueness and all commitment proofs to match.
            try:
                candidate = tail.result()
            except (RuntimeError, OSError, MemoryError):
                candidate = None
            yield from _ordinary_reader(files[-1], candidate)
            return
    for path in files[n:]:
        yield from _ordinary_reader(path)


class SegmentedJournal:
    def __init__(self, root, files, limit):
        self.root = root
        self.files = files
        self.directory_stamp = _directory_stamp(files[-1].parent)
        self.limit = limit
        self.size = 0
        self.sealed = hashlib.sha256()
        self.sealed_stamps = {}
        # Captured from the same handles as the decoded records. Never
        # extend this list on append; only a successful scan can attest it.
        self.scanned_sealed = []

    def _marker(self):
        return _marker(self.limit, len(self.files), self.size, self.sealed, self.active)

    @classmethod
    def load(cls, canonical_root, scan, events, *, consume=None, sealed_sizes=(), cold_check=None):
        root = Path(canonical_root)
        layout = _inspect(root)
        if layout is None:
            return None
        files, limit, raw = layout
        result = cls(root, files, limit)
        with closing(_ordered_readers(files, sealed_sizes, cold_check)) as readers:
            for path, reader, info in readers:
                length = info.st_size
                if consume is None:
                    batch, result.size, partial = scan(reader, length, result.size)
                    events.extend(batch)
                    count = len(batch)
                else:
                    count, result.size, partial = consume(reader, length, result.size)
                if partial is not None or (path != files[-1] and reader.last != b"\n"):
                    raise SegmentError("Incomplete record in segmented journal")
                if _file_stamp(info) != _file_stamp(_file_identity(path)):
                    raise SegmentError("Journal segment changed during verification")
                if path != files[-1]:
                    result.sealed.update(reader.digest.digest())
                    result.scanned_sealed.append((reader.digest.digest(), count))
                    result.sealed_stamps[path] = _file_stamp(info)
                else:
                    result.active = reader.digest
                    result.active_size = length
                    result.separator = b"\n" if length and reader.last != b"\n" else b""
                    result.identity = info
        if result._marker() != raw:
            raise SegmentError("Journal digest differs from layout")
        return result

    def verify_sealed_segments(self):
        # Metadata is a drift detector under WriterLock, not proof of content.
        # Every open rehashes all bytes before any chain evidence can be reused.
        marker = self.root / LAYOUT_FILENAME
        current = self.files[-1]
        try:
            _plain(self.root, directory=True)
            if (_plain(marker).st_size > 1024 or marker.read_bytes() != self._marker()
                    or (_directory_stamp(current.parent) != self.directory_stamp
                        and _inspect(self.root) != (self.files, self.limit, self._marker()))):
                raise SegmentError("Journal layout changed under writer")
            if _file_stamp(_file_identity(current)) != _file_stamp(self.identity):
                raise SegmentError("Active journal changed under writer")
            for path, stamp in self.sealed_stamps.items():
                if _file_stamp(_file_identity(path)) != stamp:
                    raise SegmentError("Sealed journal segment changed under writer")
        except OSError as exc:
            raise SegmentError("Journal layout unavailable under writer") from exc

    def append(self, line):
        """Call only under WriterLock. On any publication failure, require reopen."""
        self.verify_sealed_segments()
        marker = self.root / LAYOUT_FILENAME
        current = self.files[-1]
        roll = self.active_size and self.active_size + len(self.separator) + len(line) > self.limit
        data = self.separator if roll else self.separator + line
        flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(current, flags), "ab") as out:
            info = os.fstat(out.fileno())
            if (_file_stamp(self.identity) != _file_stamp(info)
                    or out.seek(0, os.SEEK_END) != self.active_size):
                raise SegmentError("Active journal changed under writer")
            if data:
                _write(out, data)
                _sync(out)
                self.active.update(data)
                self.active_size += len(data)
                self.size += len(data)
        if roll:
            # The old active file may have just received an LF separator.
            self.sealed_stamps[current] = _file_stamp(_file_identity(current) if data else self.identity)
            current = _path(self.root, len(self.files) + 1)
            with current.open("xb") as out:
                _write(out, line)
                _sync(out)
            sync_directory(current.parent)
            self.sealed.update(self.active.digest())
            self.files.append(current)
            self.active = hashlib.sha256(line)
            self.active_size = len(line)
            self.size += len(line)
        self.separator = b""
        self.identity = _file_identity(current)
        self.directory_stamp = _directory_stamp(current.parent)
        # A torn append, extra file or stale marker after interruption is
        # rejected on reopen. Never trim or guess which bytes were accepted.
        with tempfile.NamedTemporaryFile(dir=self.root, prefix=".layout-", delete=False) as tmp:
            _write(tmp, self._marker())
            _sync(tmp)
        replace_synced_file(tmp.name, marker)
