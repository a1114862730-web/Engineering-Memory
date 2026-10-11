"""Content-addressed immutable evidence retention.

EvidenceStore is the single raw-byte layer. Both the historical envelope
snapshot path and explicitly authorized binary evidence paths publish:

    evidence/<lowercase sha256>/source.bin
    evidence/<lowercase sha256>/meta.json

Both files are prepared in a sibling staging directory and the complete
directory is published in one rename. A pre-existing object is never
overwritten; it is mechanically revalidated before being returned.

The Receipt Pipeline still owns its sensitivity/secret gate. The bytes-native
methods do not replace that gate: direct callers must be narrow, explicitly
authorized contracts (for example BinaryEvidenceFileIntake and
EMH_EVIDENCE_SET_V1).
"""
from datetime import datetime, timezone
from contextlib import ExitStack
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile

from runtime.jcs import canonical_json

from .envelope import payload_to_bytes, source_bytes_sha256

EVIDENCE_SCHEMA_VERSION = "0.1"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_BYTES = 1024 * 1024
_MAX_PREFIX_BYTES = 64 * 1024
_CORE_META_FIELDS = frozenset({
    "evidence_schema_version", "content_hash", "bytes", "immutable",
    "stored_at",
})
_RUNTIME_META_FIELDS = frozenset({"path"})


class EvidenceError(ValueError):
    """Evidence publication or verification failed closed."""


def _evidence_dir(root):
    return os.path.join(root, "evidence")


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
        "+00:00", "Z")


def _normalize_sha256(value, *, field="content_hash", allow_upper=False):
    if not isinstance(value, str):
        raise EvidenceError("%s must be a 64-character SHA-256 hex" % field)
    normalized = value.lower() if allow_upper else value
    if not _SHA256_RE.fullmatch(normalized):
        raise EvidenceError("%s must be lowercase SHA-256 hex" % field)
    return normalized


def _normalize_metadata(metadata):
    if metadata is None:
        return {}
    if type(metadata) is not dict:
        raise EvidenceError("evidence metadata must be a JSON object")
    if any(type(key) is not str for key in metadata):
        raise EvidenceError("evidence metadata keys must be strings")
    forbidden = set(metadata) & (_CORE_META_FIELDS | _RUNTIME_META_FIELDS)
    if forbidden:
        raise EvidenceError(
            "evidence metadata cannot replace store fields: %s"
            % ", ".join(sorted(forbidden)))
    try:
        # JCS validates the durable JSON domain; the round trip detaches
        # caller-owned mutable containers before publication/comparison.
        return json.loads(canonical_json(metadata))
    except (TypeError, ValueError, UnicodeError) as exc:
        raise EvidenceError("unsupported evidence metadata: %s" % exc) from exc


def _is_reparse_point(file_stat):
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(file_stat, "st_file_attributes", 0) & flag)


def _same_source_state(left, right):
    if left.st_size != right.st_size:
        return False
    if getattr(left, "st_mtime_ns", None) != getattr(right, "st_mtime_ns", None):
        return False
    left_identity = (getattr(left, "st_dev", None), getattr(left, "st_ino", None))
    right_identity = (getattr(right, "st_dev", None), getattr(right, "st_ino", None))
    if not all(value not in (None, 0) for value in left_identity + right_identity):
        return False
    return left_identity == right_identity


def _lstat_path(path, *, kind, missing_ok=False):
    """Return a non-reparse path stat without following links."""
    try:
        value = os.lstat(path)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise EvidenceError("%s is missing" % kind)
    except OSError as exc:
        raise EvidenceError("%s is unreadable" % kind) from exc
    expected = stat.S_ISDIR if kind == "evidence object directory" else stat.S_ISREG
    if (stat.S_ISLNK(value.st_mode)
            or _is_reparse_point(value)
            or not expected(value.st_mode)):
        raise EvidenceError("%s must not be a symlink or reparse point" % kind)
    return value


def _open_source_for_ingest(path):
    """Hold a Windows read handle that excludes writers and path replacement.

    The Windows reference runtime must prove that the source cannot change
    between the handle identity check and publication. Python's ordinary
    ``open`` shares write access, so metadata checks alone cannot make
    that claim for a same-size write with an unchanged timestamp.
    """
    if os.name != "nt":
        # Other platforms have not passed the native product capability gate.
        # Retain their existing behavior without claiming a mandatory lease.
        return open(path, "rb")

    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE)
    create_file.restype = wintypes.HANDLE
    handle = create_file(os.fsdecode(path), 0x80000000, 0x00000001,
                         None, 3, 0, None)  # GENERIC_READ, SHARE_READ, OPEN_EXISTING
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel32.CloseHandle(wintypes.HANDLE(handle))
        raise
    try:
        return os.fdopen(fd, "rb", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _read_stable_regular_file(path, *, kind, collect=False,
                              prefix_length=None):
    """Read one regular file through one handle and prove stable path identity."""
    before_path = _lstat_path(path, kind=kind)
    digest = hashlib.sha256()
    size = 0
    chunks = [] if collect else None
    prefix = bytearray() if prefix_length is not None else None
    try:
        with open(path, "rb") as fh:
            opened = os.fstat(fh.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or _is_reparse_point(opened)
                    or not _same_source_state(before_path, opened)):
                raise EvidenceError("%s changed before open" % kind)
            while True:
                chunk = fh.read(_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                size += len(chunk)
                if collect:
                    chunks.append(chunk)
                if prefix is not None and len(prefix) < prefix_length:
                    prefix.extend(chunk[:prefix_length - len(prefix)])
            after_handle = os.fstat(fh.fileno())
    except EvidenceError:
        raise
    except OSError as exc:
        raise EvidenceError("%s read failed" % kind) from exc

    after_path = _lstat_path(path, kind=kind)
    if (not _same_source_state(opened, after_handle)
            or not _same_source_state(before_path, after_path)
            or size != opened.st_size):
        raise EvidenceError("%s changed during read" % kind)
    if collect:
        raw = b"".join(chunks)
    elif prefix is not None:
        raw = bytes(prefix)
    else:
        raw = None
    return digest.hexdigest(), size, raw


def _json_object_without_duplicate_keys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _reject_json_constant(_value):
    raise ValueError("non-finite JSON number")


def _parse_canonical_meta(raw, content_hash):
    """Parse canonical meta while preserving the frozen legacy CRLF seam."""
    try:
        text = raw.decode("utf-8")
        meta = json.loads(
            text,
            object_pairs_hook=_json_object_without_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
        if type(meta) is not dict:
            raise ValueError("meta must be an object")
        canonical_body = canonical_json(meta).encode("utf-8")
    except (UnicodeError, ValueError, TypeError, RecursionError,
            OverflowError) as exc:
        raise EvidenceError(
            "EVIDENCE_OBJECT_META_INVALID: %s" % content_hash) from exc
    allowed = [canonical_body + b"\n"]
    # The frozen v0.1 store contains historical envelope objects written as
    # exact JCS+CRLF. New contract objects identify themselves with
    # object_origin and must use the one current JCS+LF representation.
    if "object_origin" not in meta:
        allowed.append(canonical_body + b"\r\n")
    if raw not in allowed:
        raise EvidenceError(
            "EVIDENCE_OBJECT_META_NONCANONICAL: %s" % content_hash)
    return meta


class EvidenceStore:
    """Content-addressed immutable evidence store (one root instance)."""

    def __init__(self, root):
        self.root = os.fspath(root)
        self.dir = _evidence_dir(self.root)

    # ---- historical envelope snapshot ----
    def snapshot(self, envelope):
        """Store an envelope payload without changing legacy semantics."""
        content_hash = envelope["source_content_hash"]
        raw = payload_to_bytes(envelope["payload"])
        if source_bytes_sha256(raw) != content_hash:
            raise EvidenceError(
                "payload SHA-256 differs from envelope.source_content_hash: %s"
                % content_hash)
        metadata = {
            "ingestion_id": envelope["ingestion_id"],
            "source_type": envelope["source_type"],
            "source_ref": envelope["source_ref"],
            "source_revision": envelope.get("source_revision"),
            "source_filename": envelope["payload"].get("source_filename"),
        }
        # Historical content-addressed intake preserves first-write
        # provenance when identical bytes arrive in a later envelope.
        return self.store_bytes(
            raw,
            expected_sha256=content_hash,
            metadata=metadata,
            stored_at=envelope["received_at"],
            strict_metadata=False,
        )

    # ---- bytes-native publication ----
    def store_bytes(self, raw, *, expected_sha256=None, metadata=None,
                    stored_at=None, strict_metadata=True):
        """Publish exact in-memory bytes as one immutable evidence object.

        ``expected_sha256`` may use uppercase at this guard boundary. Durable
        identity and paths are always lowercase.
        """
        if not isinstance(raw, (bytes, bytearray, memoryview)):
            raise EvidenceError("source must be bytes-like")
        raw = bytes(raw)
        content_hash = hashlib.sha256(raw).hexdigest()
        self._guard_expected_hash(content_hash, expected_sha256)
        normalized_metadata = _normalize_metadata(metadata)
        existing = self._existing_record(
            content_hash,
            expected_size=len(raw),
            incoming_metadata=normalized_metadata,
            strict_metadata=strict_metadata,
            missing_ok=True,
        )
        if existing is not None:
            return existing

        stage = self._new_stage()
        try:
            source_path = os.path.join(stage, "source.bin")
            with open(source_path, "xb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            meta = self._build_meta(
                content_hash, len(raw), normalized_metadata, stored_at)
            self._write_meta(stage, meta)
            return self._publish_stage(
                stage, content_hash, len(raw), normalized_metadata,
                strict_metadata)
        finally:
            if os.path.isdir(stage):
                shutil.rmtree(stage)

    def store_file(self, path, *, expected_sha256=None, metadata=None,
                   stored_at=None, strict_metadata=True,
                   pre_publish_validator=None):
        """Stream one regular file into EvidenceStore without reopening it.

        Hashing and the staged ``source.bin`` copy consume the same bytes from
        the same handle. Symlinks/reparse points and mutation/replacement
        during ingest are rejected. The source is never deleted.
        """
        source_path = os.fspath(path)
        normalized_metadata = _normalize_metadata(metadata)
        if (pre_publish_validator is not None
                and not callable(pre_publish_validator)):
            raise EvidenceError("pre_publish_validator must be callable")
        expected = (None if expected_sha256 is None else
                    _normalize_sha256(expected_sha256,
                                      field="expected_sha256",
                                      allow_upper=True))
        try:
            before_path = _lstat_path(source_path, kind="source file")
        except EvidenceError as exc:
            raise EvidenceError(
                "source must be a non-symlink regular file") from exc

        stage = self._new_stage()
        source_guard = ExitStack()
        size = 0
        digest = hashlib.sha256()
        try:
            staged_source = os.path.join(stage, "source.bin")
            try:
                source_fh = source_guard.enter_context(
                    _open_source_for_ingest(source_path))
                opened = os.fstat(source_fh.fileno())
                if (not stat.S_ISREG(opened.st_mode)
                        or _is_reparse_point(opened)
                        or not _same_source_state(before_path, opened)):
                    raise EvidenceError("SOURCE_CHANGED_DURING_INGEST")
                with open(staged_source, "xb") as target_fh:
                    while True:
                        chunk = source_fh.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        digest.update(chunk)
                        target_fh.write(chunk)
                        size += len(chunk)
                    target_fh.flush()
                    os.fsync(target_fh.fileno())
                # A second read catches changes that reached this handle on
                # platforms without mandatory sharing exclusion.
                # The source guard stays held through final publication.
                source_fh.seek(0)
                reread_hash = hashlib.sha256()
                reread_size = 0
                while True:
                    chunk = source_fh.read(_CHUNK_BYTES)
                    if not chunk:
                        break
                    reread_hash.update(chunk)
                    reread_size += len(chunk)
                if (reread_size != size
                        or reread_hash.digest() != digest.digest()):
                    raise EvidenceError("SOURCE_CHANGED_DURING_INGEST")
                after_handle = os.fstat(source_fh.fileno())
            except EvidenceError:
                raise
            except OSError as exc:
                raise EvidenceError("SOURCE_CHANGED_DURING_INGEST") from exc

            try:
                after_path = _lstat_path(source_path, kind="source file")
            except EvidenceError as exc:
                raise EvidenceError("SOURCE_CHANGED_DURING_INGEST") from exc
            if (not _same_source_state(opened, after_handle)
                    or not _same_source_state(before_path, after_path)
                    or size != opened.st_size):
                raise EvidenceError("SOURCE_CHANGED_DURING_INGEST")

            content_hash = digest.hexdigest()
            if expected is not None and content_hash != expected:
                raise EvidenceError(
                    "EXPECTED_SHA256_MISMATCH: expected=%s observed=%s"
                    % (expected, content_hash))
            if pre_publish_validator is not None:
                try:
                    pre_publish_validator(
                        staged_source, content_hash, size,
                        normalized_metadata)
                except EvidenceError:
                    raise
                except Exception as exc:
                    raise EvidenceError(
                        "PRE_PUBLISH_VALIDATION_FAILED") from exc
            # The validator receives a path so it can inspect the exact staged
            # bytes. Treat it as an untrusted read-only boundary: prove that
            # neither it nor another process changed those bytes before any
            # final object becomes visible.
            staged_hash, staged_size, _unused = _read_stable_regular_file(
                staged_source, kind="staged evidence source")
            if staged_hash != content_hash or staged_size != size:
                raise EvidenceError("STAGED_SOURCE_CHANGED_AFTER_VALIDATION")
            meta = self._build_meta(
                content_hash, size, normalized_metadata, stored_at)
            self._write_meta(stage, meta)
            return self._publish_stage(
                stage, content_hash, size, normalized_metadata,
                strict_metadata)
        finally:
            try:
                source_guard.close()
            finally:
                if os.path.isdir(stage):
                    shutil.rmtree(stage)

    # ---- strict object verification ----
    def verify_object(self, content_hash, *, expected_size=None):
        """Return a verified record or raise ``EvidenceError``."""
        content_hash = _normalize_sha256(content_hash)
        if expected_size is not None:
            if type(expected_size) is not int or expected_size < 0:
                raise EvidenceError("expected_size must be a non-negative integer")
        return self._existing_record(
            content_hash,
            expected_size=expected_size,
            incoming_metadata=None,
            strict_metadata=False,
            missing_ok=False,
        )

    def verify(self, content_hash):
        """Compatibility boolean verification API."""
        try:
            self.verify_object(content_hash)
        except EvidenceError:
            return False
        return True

    def read_prefix(self, content_hash, length):
        """Return a bounded prefix after reparse-safe full object verification.

        The complete source is streamed to prove hash and size, but only the
        requested prefix is retained in memory. This is the safe inspection
        seam for signatures such as PE/MZ; callers must not reopen ``path``.
        """
        content_hash = _normalize_sha256(content_hash)
        if (type(length) is not int
                or not (0 <= length <= _MAX_PREFIX_BYTES)):
            raise EvidenceError(
                "prefix length must be between 0 and %d bytes"
                % _MAX_PREFIX_BYTES)
        record = self.verify_object(content_hash)
        observed_hash, actual_size, prefix = _read_stable_regular_file(
            record["path"], kind="evidence source.bin",
            prefix_length=length)
        if observed_hash != content_hash:
            raise EvidenceError(
                "EVIDENCE_OBJECT_HASH_MISMATCH: %s" % content_hash)
        if actual_size != record["bytes"]:
            raise EvidenceError(
                "EVIDENCE_OBJECT_SIZE_MISMATCH: %s" % content_hash)
        return prefix

    def load(self, content_hash):
        """Read exact stored bytes; return ``None`` only when absent."""
        content_hash = _normalize_sha256(content_hash)
        target = os.path.join(self.dir, content_hash)
        try:
            target_state = _lstat_path(
                target, kind="evidence object directory", missing_ok=True)
        except EvidenceError as exc:
            raise EvidenceError(
                "EVIDENCE_OBJECT_PATH_INVALID: %s" % content_hash) from exc
        if target_state is None:
            return None
        record = self.verify_object(content_hash)
        bin_path = os.path.join(self.dir, content_hash, "source.bin")
        observed_hash, actual_size, raw = _read_stable_regular_file(
            bin_path, kind="evidence source.bin", collect=True)
        if observed_hash != content_hash:
            raise EvidenceError(
                "EVIDENCE_OBJECT_HASH_MISMATCH: %s" % content_hash)
        if actual_size != record["bytes"]:
            raise EvidenceError(
                "EVIDENCE_OBJECT_SIZE_MISMATCH: %s" % content_hash)
        return raw

    def has(self, content_hash):
        content_hash = _normalize_sha256(content_hash)
        target = os.path.join(self.dir, content_hash)
        try:
            target_state = _lstat_path(
                target, kind="evidence object directory", missing_ok=True)
            if target_state is None:
                return False
            _lstat_path(
                os.path.join(target, "source.bin"),
                kind="evidence source.bin")
            _lstat_path(
                os.path.join(target, "meta.json"),
                kind="evidence meta.json")
        except EvidenceError:
            return False
        return True

    def entries(self):
        """All mechanically valid evidence records, sorted by hash."""
        if not os.path.isdir(self.dir):
            return []
        out = []
        for name in sorted(os.listdir(self.dir)):
            if not _SHA256_RE.fullmatch(name):
                continue
            try:
                out.append(self.verify_object(name))
            except EvidenceError:
                # Discovery is tolerant; every consuming/ingest path uses the
                # strict API and fails closed on a named corrupt object.
                continue
        return out

    def total_bytes(self):
        return sum(record.get("bytes") or 0 for record in self.entries())

    # ---- internal object protocol ----
    def _new_stage(self):
        os.makedirs(self.dir, exist_ok=True)
        return tempfile.mkdtemp(dir=self.dir, prefix=".tmp-evidence-")

    def _guard_expected_hash(self, observed, expected):
        if expected is None:
            return
        normalized = _normalize_sha256(
            expected, field="expected_sha256", allow_upper=True)
        if observed != normalized:
            raise EvidenceError(
                "EXPECTED_SHA256_MISMATCH: expected=%s observed=%s"
                % (normalized, observed))

    def _build_meta(self, content_hash, size, metadata, stored_at):
        if stored_at is None:
            stored_at = _now_iso()
        if not isinstance(stored_at, str) or not stored_at:
            raise EvidenceError("stored_at must be a non-empty string")
        meta = {
            "evidence_schema_version": EVIDENCE_SCHEMA_VERSION,
            "content_hash": content_hash,
            "bytes": size,
            "immutable": True,
            "stored_at": stored_at,
        }
        meta.update(metadata)
        return meta

    def _write_meta(self, stage, meta):
        meta_path = os.path.join(stage, "meta.json")
        try:
            encoded = (canonical_json(meta) + "\n").encode("utf-8")
            with open(meta_path, "xb") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
        except (OSError, TypeError, ValueError, UnicodeError) as exc:
            raise EvidenceError("evidence meta write failed: %s" % exc) from exc

    def _publish_stage(self, stage, content_hash, size, metadata,
                       strict_metadata):
        target = os.path.join(self.dir, content_hash)
        # Refuse any pre-existing path before rename. A complete matching
        # object is an idempotent hit; incomplete, linked, reparse-backed, or
        # conflicting objects fail closed and are never replaced.
        existing = self._existing_record(
            content_hash,
            expected_size=size,
            incoming_metadata=metadata,
            strict_metadata=strict_metadata,
            missing_ok=True,
        )
        if existing is not None:
            return existing
        try:
            os.replace(stage, target)
        except OSError as exc:
            # A racing writer may have published the same object first.
            collision = self._existing_record(
                content_hash,
                expected_size=size,
                incoming_metadata=metadata,
                strict_metadata=strict_metadata,
                missing_ok=True,
            )
            if collision is not None:
                return collision
            raise EvidenceError("evidence object atomic publish failed: %s" % exc) from exc
        return self._existing_record(
            content_hash,
            expected_size=size,
            incoming_metadata=metadata,
            strict_metadata=strict_metadata,
            missing_ok=False,
        )

    def _existing_record(self, content_hash, *, expected_size,
                         incoming_metadata, strict_metadata, missing_ok):
        target = os.path.join(self.dir, content_hash)
        try:
            target_before = _lstat_path(
                target, kind="evidence object directory", missing_ok=True)
        except EvidenceError as exc:
            raise EvidenceError(
                "EVIDENCE_OBJECT_PATH_INVALID: %s" % content_hash) from exc
        if target_before is None:
            if missing_ok:
                return None
            raise EvidenceError("MISSING_EVIDENCE_OBJECT: %s" % content_hash)
        bin_path = os.path.join(target, "source.bin")
        meta_path = os.path.join(target, "meta.json")
        try:
            observed_hash, actual_size, _unused = _read_stable_regular_file(
                bin_path, kind="evidence source.bin")
            _meta_hash, _meta_size, meta_raw = _read_stable_regular_file(
                meta_path, kind="evidence meta.json", collect=True)
            target_after = _lstat_path(
                target, kind="evidence object directory")
        except EvidenceError as exc:
            raise EvidenceError(
                "EVIDENCE_OBJECT_UNREADABLE: %s: %s" % (content_hash, exc)) from exc
        if not _same_source_state(target_before, target_after):
            raise EvidenceError(
                "EVIDENCE_OBJECT_CHANGED_DURING_READ: %s" % content_hash)
        meta = _parse_canonical_meta(meta_raw, content_hash)
        if observed_hash != content_hash:
            raise EvidenceError("EVIDENCE_OBJECT_HASH_MISMATCH: %s" % content_hash)
        if expected_size is not None and actual_size != expected_size:
            raise EvidenceError("EVIDENCE_OBJECT_SIZE_MISMATCH: %s" % content_hash)
        if (meta.get("evidence_schema_version") != EVIDENCE_SCHEMA_VERSION
                or meta.get("content_hash") != content_hash
                or type(meta.get("bytes")) is not int
                or meta.get("bytes") != actual_size
                or meta.get("immutable") is not True
                or not isinstance(meta.get("stored_at"), str)
                or not meta.get("stored_at")
                or "path" in meta):
            raise EvidenceError("EVIDENCE_OBJECT_META_INVALID: %s" % content_hash)

        if strict_metadata and incoming_metadata is not None:
            existing_metadata = {
                key: value for key, value in meta.items()
                if key not in _CORE_META_FIELDS
            }
            if existing_metadata != incoming_metadata:
                differing = sorted(
                    set(existing_metadata) ^ set(incoming_metadata)
                    | {key for key in set(existing_metadata) & set(incoming_metadata)
                       if existing_metadata[key] != incoming_metadata[key]})
                raise EvidenceError(
                    "EVIDENCE_OBJECT_METADATA_CONFLICT: %s fields=%s"
                    % (content_hash, ",".join(differing)))

        record = dict(meta)
        record["path"] = bin_path
        return record
