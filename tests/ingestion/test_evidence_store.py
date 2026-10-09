"""Binary-safe EvidenceStore contract tests.

These tests exercise the byte layer directly.  They intentionally do not use
the text-oriented IngestionPipeline or an envelope so arbitrary evidence bytes
cannot be decoded, normalized, or base64-expanded before storage.
"""

import hashlib
import json
import mmap
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingestion.evidence_store import EvidenceError, EvidenceStore


STORED_AT = "2026-08-31T13:30:00.000Z"
OBSERVED_AT = "2026-08-31T13:26:42.4065927Z"


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def _metadata(logical_name="artifact.bin", **overrides):
    value = {
        "media_type": "application/octet-stream",
        "logical_name": logical_name,
        "classification": "SANITIZED_TEST_EVIDENCE",
        "source_locator_sanitized": "<OS_TEMP>/auth3/%s" % logical_name,
        "observed_at": OBSERVED_AT,
        "support_attachment_eligible": True,
    }
    value.update(overrides)
    return value


class _StatWithReparseFlag:
    """Proxy a real stat result while mechanically marking it reparse-backed."""

    def __init__(self, value):
        self._value = value
        self.st_file_attributes = (
            getattr(value, "st_file_attributes", 0) | 0x400)

    def __getattr__(self, name):
        return getattr(self._value, name)


class _StatWithoutIdentity:
    """Proxy a stat result whose platform identity cannot be proven."""

    def __init__(self, value):
        self._value = value
        self.st_dev = 0
        self.st_ino = 0

    def __getattr__(self, name):
        return getattr(self._value, name)


class _MutatingReadHandle:
    """Mutate a file after the first successful read."""

    def __init__(self, handle, mutate):
        self._handle = handle
        self._mutate = mutate
        self._mutated = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self._handle.close()
        return False

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def read(self, size=-1):
        value = self._handle.read(size)
        if value and not self._mutated:
            self._mutated = True
            self._mutate()
        return value


class TestEvidenceStoreBinaryBytes(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = EvidenceStore(str(self.root))

    def tearDown(self):
        self._tmp.cleanup()

    def _object_dir(self, digest):
        return self.root / "evidence" / digest

    def _assert_no_temporary_objects(self):
        evidence_dir = self.root / "evidence"
        if not evidence_dir.exists():
            return
        leftovers = [p.name for p in evidence_dir.iterdir()
                     if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [], "temporary evidence objects leaked")

    def test_arbitrary_non_utf8_nul_jpeg_and_pe_bytes_round_trip(self):
        cases = (
            ("non-utf8.bin", b"\xff\xfe\x80\x81binary"),
            ("nul.bin", b"prefix\x00middle\x00suffix"),
            ("error.jpg", b"\xff\xd8\xff\xe0JFIF\x00\xff\xfe\xff\xd9"),
            ("observer.exe", b"MZ\x00\x00\xff\xfePE\x00\x00binary"),
        )
        for logical_name, raw in cases:
            with self.subTest(logical_name=logical_name):
                digest = _sha256(raw)
                record = self.store.store_bytes(
                    raw,
                    expected_sha256=digest.upper(),
                    metadata=_metadata(logical_name),
                    stored_at=STORED_AT,
                )
                self.assertEqual(record["content_hash"], digest)
                self.assertEqual(record["bytes"], len(raw))
                self.assertEqual(self.store.load(digest), raw)
                verified = self.store.verify_object(
                    digest, expected_size=len(raw))
                self.assertEqual(verified["content_hash"], digest)
                self.assertEqual(verified["bytes"], len(raw))

    def test_expected_hash_mismatch_fails_before_final_object_write(self):
        raw = b"actual evidence bytes\x00\xff"
        observed = _sha256(raw)
        expected = _sha256(b"different expected bytes")

        with self.assertRaises(ValueError):
            self.store.store_bytes(
                raw,
                expected_sha256=expected,
                metadata=_metadata(),
                stored_at=STORED_AT,
            )

        self.assertFalse(self._object_dir(expected).exists())
        self.assertFalse(self._object_dir(observed).exists())
        self._assert_no_temporary_objects()

    def test_invalid_expected_hash_is_rejected_without_write(self):
        with self.assertRaises(ValueError):
            self.store.store_bytes(
                b"bytes",
                expected_sha256="not-a-sha256",
                metadata=_metadata(),
                stored_at=STORED_AT,
            )
        self.assertFalse((self.root / "evidence").exists())

    def test_idempotent_reingest_keeps_one_object_and_does_not_rewrite(self):
        raw = b"idempotent exact bytes\x00\xff"
        digest = _sha256(raw)
        metadata = _metadata("idempotent.bin")
        first = self.store.store_bytes(
            raw, expected_sha256=digest, metadata=metadata,
            stored_at=STORED_AT)
        bin_path = Path(first["path"])
        meta_path = bin_path.with_name("meta.json")
        first_bin_stat = bin_path.stat()
        first_meta_bytes = meta_path.read_bytes()

        second = self.store.store_bytes(
            raw, expected_sha256=digest, metadata=dict(metadata),
            stored_at=STORED_AT)

        self.assertEqual(second["content_hash"], digest)
        self.assertEqual(second["path"], first["path"])
        self.assertEqual(bin_path.stat().st_mtime_ns,
                         first_bin_stat.st_mtime_ns)
        self.assertEqual(meta_path.read_bytes(), first_meta_bytes)
        object_dirs = [p for p in (self.root / "evidence").iterdir()
                       if p.is_dir() and len(p.name) == 64]
        self.assertEqual([p.name for p in object_dirs], [digest])
        self._assert_no_temporary_objects()

    def test_strict_metadata_conflict_rejected_without_overwrite(self):
        raw = b"same object bytes"
        digest = _sha256(raw)
        original = _metadata("original.bin")
        self.store.store_bytes(
            raw, expected_sha256=digest, metadata=original,
            stored_at=STORED_AT)
        meta_path = self._object_dir(digest) / "meta.json"
        before = meta_path.read_bytes()

        conflicting = dict(original, logical_name="renamed.bin")
        with self.assertRaises(EvidenceError):
            self.store.store_bytes(
                raw, expected_sha256=digest, metadata=conflicting,
                stored_at=STORED_AT, strict_metadata=True)

        self.assertEqual(meta_path.read_bytes(), before)
        self.assertEqual(self.store.load(digest), raw)
        self.assertEqual(self.store.verify_object(digest)["content_hash"],
                         digest)

    def test_corrupt_meta_is_explicit_and_is_not_silently_repaired(self):
        raw = b"object with later-corrupted metadata"
        digest = _sha256(raw)
        metadata = _metadata("corrupt-meta.bin")
        self.store.store_bytes(
            raw, expected_sha256=digest, metadata=metadata,
            stored_at=STORED_AT)
        meta_path = self._object_dir(digest) / "meta.json"
        meta_path.write_bytes(b"{not valid json")

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)
        self.assertTrue(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.store_bytes(
                raw, expected_sha256=digest, metadata=metadata,
                stored_at=STORED_AT)

        self.assertEqual(meta_path.read_bytes(), b"{not valid json")
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_valid_meta_with_wrong_hash_or_size_is_rejected(self):
        raw = b"object whose metadata is tampered"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("tampered-meta.bin"),
            stored_at=STORED_AT)
        meta_path = self._object_dir(digest) / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["bytes"] = len(raw) + 1
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)
        self.assertTrue(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_tampered_source_bytes_are_detected(self):
        raw = b"immutable source bytes"
        digest = _sha256(raw)
        record = self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("tampered-source.bin"),
            stored_at=STORED_AT)
        Path(record["path"]).write_bytes(b"tampered")

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest, expected_size=len(raw))
        self.assertTrue(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_atomic_publication_failure_leaves_no_partial_object(self):
        raw = b"must never become a partial evidence object"
        digest = _sha256(raw)

        with mock.patch("ingestion.evidence_store.os.replace",
                        side_effect=OSError("simulated atomic publish failure")):
            with self.assertRaises((OSError, EvidenceError)):
                self.store.store_bytes(
                    raw,
                    expected_sha256=digest,
                    metadata=_metadata("atomic-failure.bin"),
                    stored_at=STORED_AT,
                )

        self.assertFalse(self._object_dir(digest).exists())
        self._assert_no_temporary_objects()

    def test_existing_source_symlink_is_rejected_even_when_bytes_match(self):
        raw = b"symlink-backed source bytes"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("source-link.bin"), stored_at=STORED_AT)
        object_dir = self._object_dir(digest)
        source_path = object_dir / "source.bin"
        backing = self.root / "outside-source.bin"
        backing.write_bytes(raw)
        source_path.unlink()
        try:
            os.symlink(backing, source_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("file symlink creation unavailable: %s" % exc)

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)
        self.assertFalse(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_existing_meta_symlink_is_rejected_even_when_bytes_match(self):
        raw = b"symlink-backed meta bytes"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("meta-link.bin"), stored_at=STORED_AT)
        object_dir = self._object_dir(digest)
        meta_path = object_dir / "meta.json"
        backing = self.root / "outside-meta.json"
        backing.write_bytes(meta_path.read_bytes())
        meta_path.unlink()
        try:
            os.symlink(backing, meta_path)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("file symlink creation unavailable: %s" % exc)

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)
        self.assertFalse(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_existing_object_directory_symlink_is_rejected(self):
        raw = b"directory-link object"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("directory-link.bin"), stored_at=STORED_AT)
        object_dir = self._object_dir(digest)
        backing = self.root / "outside-object"
        object_dir.rename(backing)
        try:
            os.symlink(backing, object_dir, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("directory symlink creation unavailable: %s" % exc)

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)
        self.assertFalse(self.store.has(digest))
        with self.assertRaises(EvidenceError):
            self.store.load(digest)

    def test_existing_object_directory_reparse_flag_is_rejected(self):
        raw = b"mocked reparse object"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("reparse.bin"), stored_at=STORED_AT)
        object_dir = self._object_dir(digest)
        real_lstat = os.lstat

        def marked_lstat(path):
            value = real_lstat(path)
            if os.path.normcase(os.fspath(path)) == os.path.normcase(str(object_dir)):
                return _StatWithReparseFlag(value)
            return value

        with mock.patch("ingestion.evidence_store.os.lstat",
                        side_effect=marked_lstat):
            with self.assertRaises(EvidenceError):
                self.store.verify_object(digest)

    def test_missing_file_identity_fails_closed(self):
        raw = b"identity-required object"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("identity.bin"), stored_at=STORED_AT)
        real_fstat = os.fstat

        def identityless_fstat(file_descriptor):
            return _StatWithoutIdentity(real_fstat(file_descriptor))

        with mock.patch("ingestion.evidence_store.os.fstat",
                        side_effect=identityless_fstat):
            with self.assertRaises(EvidenceError):
                self.store.verify_object(digest)

    def test_publish_collision_reparse_target_is_not_overwritten(self):
        raw = b"incoming collision bytes"
        digest = _sha256(raw)
        object_dir = self._object_dir(digest)
        real_lstat = os.lstat

        def marked_lstat(path):
            value = real_lstat(path)
            if os.path.normcase(os.fspath(path)) == os.path.normcase(str(object_dir)):
                return _StatWithReparseFlag(value)
            return value

        def collision(_source, target):
            Path(target).mkdir()
            raise OSError("simulated reparse collision")

        with mock.patch("ingestion.evidence_store.os.lstat",
                        side_effect=marked_lstat), \
             mock.patch("ingestion.evidence_store.os.replace",
                        side_effect=collision):
            with self.assertRaises(EvidenceError):
                self.store.store_bytes(
                    raw, expected_sha256=digest,
                    metadata=_metadata("collision.bin"), stored_at=STORED_AT)

        self.assertTrue(object_dir.is_dir())
        self.assertFalse((object_dir / "source.bin").exists())
        self.assertFalse((object_dir / "meta.json").exists())
        self._assert_no_temporary_objects()

    def test_noncanonical_and_non_jcs_meta_are_rejected(self):
        cases = ("whitespace", "duplicate-key", "nan")
        for index, case in enumerate(cases):
            with self.subTest(case=case):
                raw = ("meta-domain-%d" % index).encode("ascii")
                digest = _sha256(raw)
                self.store.store_bytes(
                    raw, expected_sha256=digest,
                    metadata=_metadata("meta-domain-%d.bin" % index),
                    stored_at=STORED_AT)
                meta_path = self._object_dir(digest) / "meta.json"
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if case == "whitespace":
                    replacement = json.dumps(meta, indent=2).encode("utf-8")
                elif case == "duplicate-key":
                    replacement = (
                        '{"bytes":%d,"bytes":%d,"content_hash":"%s",'
                        '"evidence_schema_version":"0.1","immutable":true,'
                        '"stored_at":"%s"}\n'
                        % (len(raw), len(raw), digest, STORED_AT)).encode("utf-8")
                else:
                    replacement = (
                        json.dumps(meta, separators=(",", ":"))[:-1]
                        + ',"non_finite":NaN}\n').encode("utf-8")
                meta_path.write_bytes(replacement)

                with self.assertRaises(EvidenceError):
                    self.store.verify_object(digest)

    def test_frozen_legacy_crlf_meta_is_accepted_without_rewrite(self):
        raw = b"legacy CRLF metadata object"
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("legacy-crlf.bin"), stored_at=STORED_AT)
        meta_path = self._object_dir(digest) / "meta.json"
        original = meta_path.read_bytes()
        self.assertTrue(original.endswith(b"\n"))
        legacy = original[:-1] + b"\r\n"
        meta_path.write_bytes(legacy)

        record = self.store.verify_object(digest)

        self.assertEqual(record["content_hash"], digest)
        self.assertEqual(meta_path.read_bytes(), legacy)

    def test_new_object_origin_meta_rejects_crlf(self):
        raw = b"new contract metadata object"
        digest = _sha256(raw)
        metadata = _metadata(
            "new-contract.bin", object_origin="BINARY_FILE_INTAKE")
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=metadata, stored_at=STORED_AT)
        meta_path = self._object_dir(digest) / "meta.json"
        original = meta_path.read_bytes()
        meta_path.write_bytes(original[:-1] + b"\r\n")

        with self.assertRaises(EvidenceError):
            self.store.verify_object(digest)

    def test_existing_source_mutation_during_read_is_rejected(self):
        raw = b"0123456789abcdef"
        digest = _sha256(raw)
        record = self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("during-read.bin"), stored_at=STORED_AT)
        source_path = Path(record["path"])
        real_open = open
        wrapped = {"done": False}

        def mutate_unread_tail():
            with real_open(source_path, "r+b") as fh:
                fh.seek(-1, os.SEEK_END)
                fh.write(b"Z")
                fh.flush()
                os.fsync(fh.fileno())

        def controlled_open(path, mode="r", *args, **kwargs):
            handle = real_open(path, mode, *args, **kwargs)
            if (not wrapped["done"] and mode == "rb"
                    and os.path.normcase(os.fspath(path))
                    == os.path.normcase(str(source_path))):
                wrapped["done"] = True
                return _MutatingReadHandle(handle, mutate_unread_tail)
            return handle

        with mock.patch("ingestion.evidence_store._CHUNK_BYTES", 4), \
             mock.patch("ingestion.evidence_store.open",
                        side_effect=controlled_open, create=True):
            with self.assertRaises(EvidenceError):
                self.store.verify_object(digest)

    def test_read_prefix_is_bounded_and_revalidates_complete_object(self):
        raw = b"MZ" + (b"binary-body" * 4096)
        digest = _sha256(raw)
        self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("prefix.bin"), stored_at=STORED_AT)

        with mock.patch.object(
                self.store, "load",
                side_effect=AssertionError("read_prefix must not load all bytes")):
            self.assertEqual(self.store.read_prefix(digest, 2), b"MZ")
            self.assertEqual(self.store.read_prefix(digest, 0), b"")
        for invalid in (-1, 65537, True, "2"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(EvidenceError):
                    self.store.read_prefix(digest, invalid)

    def test_read_prefix_rejects_replacement_after_initial_verify(self):
        raw = b"MZoriginal-prefix-object"
        digest = _sha256(raw)
        record = self.store.store_bytes(
            raw, expected_sha256=digest,
            metadata=_metadata("prefix-race.bin"), stored_at=STORED_AT)
        original_verify = self.store.verify_object
        replaced = {"done": False}

        def verify_then_replace(content_hash):
            verified = original_verify(content_hash)
            if not replaced["done"]:
                replaced["done"] = True
                Path(record["path"]).write_bytes(b"MZreplaced-after-verify")
            return verified

        with mock.patch.object(
                self.store, "verify_object",
                side_effect=verify_then_replace):
            with self.assertRaises(EvidenceError):
                self.store.read_prefix(digest, 2)


class TestEvidenceStoreFileIntake(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sources = self.root / "sources"
        self.sources.mkdir()
        self.store = EvidenceStore(str(self.root / "store"))

    def tearDown(self):
        self._tmp.cleanup()

    def _object_dir(self, digest):
        return self.root / "store" / "evidence" / digest

    def _assert_no_temporary_objects(self):
        evidence_dir = self.root / "store" / "evidence"
        if not evidence_dir.exists():
            return
        leftovers = [p.name for p in evidence_dir.iterdir()
                     if p.name.startswith(".tmp-")]
        self.assertEqual(leftovers, [], "temporary evidence objects leaked")

    def test_store_file_streams_without_path_read_bytes_and_preserves_source(self):
        raw = ((b"\x00\xffMZbinary-chunk" * 131072) + b"tail")
        source = self.sources / "large-observer.exe"
        source.write_bytes(raw)
        digest = _sha256(raw)

        with mock.patch.object(
                Path, "read_bytes",
                side_effect=AssertionError("Path.read_bytes is forbidden")):
            record = self.store.store_file(
                source,
                expected_sha256=digest,
                metadata=_metadata(
                    "large-observer.exe",
                    media_type="application/vnd.microsoft.portable-executable",
                    support_attachment_eligible=False),
                stored_at=STORED_AT,
            )

        self.assertTrue(source.is_file())
        with open(source, "rb") as fh:
            self.assertEqual(fh.read(), raw)
        self.assertEqual(record["content_hash"], digest)
        self.assertEqual(record["bytes"], len(raw))
        self.assertEqual(self.store.load(digest), raw)

    def test_source_replaced_after_owner_hash_is_rejected_without_object(self):
        source = self.sources / "replaceable.bin"
        original = b"owner-verified version A"
        replacement = b"replacement version B"
        source.write_bytes(original)
        expected = _sha256(original)
        source.write_bytes(replacement)

        with self.assertRaises(ValueError):
            self.store.store_file(
                source,
                expected_sha256=expected,
                metadata=_metadata("replaceable.bin"),
                stored_at=STORED_AT,
            )

        self.assertTrue(source.is_file())
        self.assertFalse((self.root / "store" / "evidence" /
                          expected).exists())
        self.assertFalse((self.root / "store" / "evidence" /
                          _sha256(replacement)).exists())

    def test_validator_mutation_or_truncation_fails_before_publish(self):
        for index, replacement in enumerate((b"same-size-mutated", b"")):
            with self.subTest(replacement_length=len(replacement)):
                raw = b"same-size-original"
                source = self.sources / ("validator-%d.bin" % index)
                source.write_bytes(raw)
                digest = _sha256(raw)

                def mutating_validator(staged_source, _digest, _size, _metadata):
                    Path(staged_source).write_bytes(replacement)

                with self.assertRaises(EvidenceError):
                    self.store.store_file(
                        source,
                        expected_sha256=digest,
                        metadata=_metadata("validator-%d.bin" % index),
                        stored_at=STORED_AT,
                        pre_publish_validator=mutating_validator,
                    )

                self.assertFalse(self._object_dir(digest).exists())
                self._assert_no_temporary_objects()

    def test_source_mutations_at_read_boundary_are_rejected_without_object(self):
        # The injected handle deliberately omits the Windows share guard. The
        # writer runs synchronously after the first read, without sleeps or a
        # scheduler race, so the byte/path recheck is independently tested.
        raw = b"0123456789abcdef"
        mutations = {
            # Change the already-read prefix so the second pass must differ,
            # even when the physical metadata is restored below.
            "same-size": lambda source: source.write_bytes(b"Z123456789abcdef"),
            "truncate-rewrite": lambda source: source.write_bytes(b"short"),
            "replace-by-rename": lambda source: os.replace(
                self._replacement_file(source), source),
            "delete-recreate": self._delete_and_recreate_source,
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                source = self.sources / (label + ".bin")
                source.write_bytes(raw)
                digest = _sha256(raw)
                before = source.stat()
                reached = {"read": False, "write_attempted": False,
                           "mutated": False}

                def at_first_read(path):
                    handle = open(path, "rb", buffering=0)
                    reached["read"] = True
                    def run_writer():
                        reached["write_attempted"] = True
                        mutate(source)
                        if label == "same-size":
                            os.utime(source, ns=(before.st_atime_ns,
                                                 before.st_mtime_ns))
                        reached["mutated"] = True
                    return _MutatingReadHandle(handle, run_writer)

                with mock.patch("ingestion.evidence_store._CHUNK_BYTES", 4), \
                     mock.patch("ingestion.evidence_store._open_source_for_ingest",
                                side_effect=at_first_read, create=True), \
                     mock.patch.object(self.store, "_publish_stage",
                                       wraps=self.store._publish_stage) as publish:
                    with self.assertRaises(EvidenceError) as rejected:
                        self.store.store_file(
                            source, expected_sha256=digest,
                            metadata=_metadata(label + ".bin"),
                            stored_at=STORED_AT)

                self.assertEqual(str(rejected.exception),
                                 "SOURCE_CHANGED_DURING_INGEST")
                publish.assert_not_called()
                self.assertTrue(reached["read"])
                self.assertTrue(reached["write_attempted"])
                if label in ("same-size", "truncate-rewrite") or os.name != "nt":
                    self.assertTrue(reached["mutated"])
                else:
                    # Windows denies rename/unlink against the still-open
                    # handle; refusal is required even when the attack fails.
                    self.assertFalse(reached["mutated"])
                if label == "same-size":
                    after = source.stat()
                    for field in ("st_size", "st_mtime_ns", "st_dev", "st_ino"):
                        self.assertEqual(getattr(after, field),
                                         getattr(before, field), field)
                    self.assertEqual(source.read_bytes(), b"Z123456789abcdef")
                self.assertFalse(self._object_dir(digest).exists())
                changed = {"same-size": b"Z123456789abcdef",
                           "truncate-rewrite": b"short",
                           "replace-by-rename": b"replacement object",
                           "delete-recreate": b"new object"}[label]
                self.assertFalse(self._object_dir(_sha256(changed)).exists())
                self._assert_no_temporary_objects()

    def test_unread_tail_with_same_metadata_rejects_exact_digest_without_publish(self):
        # As in the read-boundary test, bypass only the Windows sharing guard.
        # Both passes see the changed, previously unread tail; preserve actual
        # metadata with os.utime so only the expected content digest rejects it.
        raw = b"0123456789abcdef"
        changed = b"0123456789abcdeZ"
        source = self.sources / "unread-stable.bin"
        source.write_bytes(raw)
        before = source.stat()
        expected = _sha256(raw)
        observed = _sha256(changed)
        reached = {"mutated": False}

        def at_first_read(path):
            handle = open(path, "rb", buffering=0)

            def mutate():
                source.write_bytes(changed)
                os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
                reached["mutated"] = True

            return _MutatingReadHandle(handle, mutate)

        with mock.patch("ingestion.evidence_store._CHUNK_BYTES", 4), \
             mock.patch("ingestion.evidence_store._open_source_for_ingest",
                        side_effect=at_first_read), \
             mock.patch.object(self.store, "_publish_stage",
                               wraps=self.store._publish_stage) as publish:
            with self.assertRaises(EvidenceError) as rejected:
                self.store.store_file(
                    source, expected_sha256=expected,
                    metadata=_metadata("unread-stable.bin"), stored_at=STORED_AT)

        self.assertTrue(reached["mutated"])
        after = source.stat()
        for field in ("st_size", "st_mtime_ns", "st_dev", "st_ino"):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertEqual(source.read_bytes(), changed)
        self.assertEqual(str(rejected.exception),
                         "EXPECTED_SHA256_MISMATCH: expected=%s observed=%s" %
                         (expected, observed))
        publish.assert_not_called()
        self.assertFalse(self._object_dir(expected).exists())
        self.assertFalse(self._object_dir(observed).exists())
        self._assert_no_temporary_objects()

    def _replacement_file(self, source):
        replacement = source.with_suffix(".replacement")
        replacement.write_bytes(b"replacement object")
        return replacement

    @staticmethod
    def _delete_and_recreate_source(source):
        source.unlink()
        source.write_bytes(b"new object")

    def test_path_rebinding_before_open_is_rejected(self):
        for label in ("replace-by-rename", "delete-recreate"):
            with self.subTest(label=label):
                source = self.sources / ("before-open-" + label + ".bin")
                raw = b"source version A"
                source.write_bytes(raw)
                digest = _sha256(raw)
                from ingestion import evidence_store
                real_open_source = evidence_store._open_source_for_ingest
                called = {"done": False}

                def rebind_then_open(path):
                    called["done"] = True
                    if label == "replace-by-rename":
                        os.replace(self._replacement_file(source), source)
                    else:
                        self._delete_and_recreate_source(source)
                    return real_open_source(path)

                with mock.patch("ingestion.evidence_store._open_source_for_ingest",
                                side_effect=rebind_then_open):
                    with self.assertRaisesRegex(
                            EvidenceError, "SOURCE_CHANGED_DURING_INGEST"):
                        self.store.store_file(
                            source, expected_sha256=digest,
                            metadata=_metadata(source.name), stored_at=STORED_AT)
                self.assertTrue(called["done"])
                self.assertFalse(self._object_dir(digest).exists())
                self._assert_no_temporary_objects()

    @unittest.skipUnless(os.name == "nt", "Windows mandatory sharing contract")
    def test_existing_writer_blocks_source_admission(self):
        source = self.sources / "held-writer.bin"
        raw = b"stable bytes"
        source.write_bytes(raw)
        digest = _sha256(raw)
        with open(source, "r+b"):
            with self.assertRaises(EvidenceError):
                self.store.store_file(
                    source, expected_sha256=digest,
                    metadata=_metadata("held-writer.bin"),
                    stored_at=STORED_AT)
        self.assertFalse(self._object_dir(digest).exists())
        self._assert_no_temporary_objects()

    @unittest.skipUnless(os.name == "nt", "Windows mandatory sharing contract")
    def test_existing_writable_mapping_blocks_source_admission(self):
        source = self.sources / "held-mapping.bin"
        raw = b"mapping source bytes"
        source.write_bytes(raw)
        digest = _sha256(raw)
        with open(source, "r+b") as writer:
            view = mmap.mmap(writer.fileno(), 0, access=mmap.ACCESS_WRITE)
        try:
            with self.assertRaises(EvidenceError):
                self.store.store_file(
                    source, expected_sha256=digest,
                    metadata=_metadata("held-mapping.bin"),
                    stored_at=STORED_AT)
        finally:
            view.close()
        self.assertFalse(self._object_dir(digest).exists())
        self._assert_no_temporary_objects()

    def test_store_file_requires_regular_non_symlink_source(self):
        directory = self.sources / "directory"
        directory.mkdir()
        with self.assertRaises(ValueError):
            self.store.store_file(
                directory,
                expected_sha256=_sha256(b""),
                metadata=_metadata("directory"),
                stored_at=STORED_AT,
            )

        target = self.sources / "target.bin"
        target.write_bytes(b"symlink target")
        link = self.sources / "link.bin"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("file symlink creation unavailable: %s" % exc)
        with self.assertRaises(ValueError):
            self.store.store_file(
                link,
                expected_sha256=_sha256(b"symlink target"),
                metadata=_metadata("link.bin"),
                stored_at=STORED_AT,
            )


if __name__ == "__main__":
    unittest.main()
