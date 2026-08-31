"""Controlled binary EvidenceStore intake tests."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingestion.adapters.binary_file import BinaryEvidenceFileIntake
from ingestion.evidence_store import EvidenceStore


OBSERVED_AT = "2026-08-31T13:26:42.4065927Z"


def _sha256(raw):
    return hashlib.sha256(raw).hexdigest()


class TestBinaryEvidenceFileIntake(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sources = self.root / "sources"
        self.sources.mkdir()
        self.store_root = self.root / "canonical-main" / "ingestion"
        self.store = EvidenceStore(str(self.store_root))
        self.intake = BinaryEvidenceFileIntake(self.store)

    def tearDown(self):
        self._tmp.cleanup()

    def _ingest(self, source, raw, *, media_type="application/octet-stream",
                logical_name=None, classification="SANITIZED_TEST_EVIDENCE",
                source_locator_sanitized=None,
                support_attachment_eligible=True, expected_sha256=None):
        return self.intake.ingest(
            source,
            expected_sha256=expected_sha256 or _sha256(raw),
            media_type=media_type,
            logical_name=logical_name or source.name,
            classification=classification,
            source_locator_sanitized=(source_locator_sanitized or
                                      "<OS_TEMP>/auth3/%s" % source.name),
            observed_at=OBSERVED_AT,
            support_attachment_eligible=support_attachment_eligible,
        )

    def _object_dir(self, digest):
        return self.store_root / "evidence" / digest

    def test_jpeg_non_utf8_bytes_are_preserved_without_decode_or_reencode(self):
        raw = b"\xff\xd8\xff\xe0JFIF\x00\xff\xfephoto-bytes\xff\xd9"
        source = self.sources / "host-error.jpg"
        source.write_bytes(raw)
        digest = _sha256(raw)

        with mock.patch.object(
                Path, "read_bytes",
                side_effect=AssertionError("binary intake must stream")):
            record = self._ingest(
                source, raw, media_type="image/jpeg",
                logical_name="host-error.jpg",
                classification="HOST_VISIBLE_ERROR_SCREENSHOT",
                expected_sha256=digest.upper())

        self.assertEqual(record["content_hash"], digest)
        self.assertEqual(record["bytes"], len(raw))
        self.assertEqual(record["media_type"], "image/jpeg")
        self.assertTrue(record["support_attachment_eligible"])
        self.assertEqual(self.store.load(digest), raw)
        self.assertTrue(source.is_file())
        with open(source, "rb") as fh:
            self.assertEqual(fh.read(), raw)

    def test_pe_binary_is_internal_only_and_source_remains(self):
        raw = b"MZ\x00\x00\xff\xfePE\x00\x00observer-v2"
        source = self.sources / "observer-v2.exe"
        source.write_bytes(raw)
        digest = _sha256(raw)

        record = self._ingest(
            source, raw,
            media_type="application/vnd.microsoft.portable-executable",
            logical_name="tunnel-client-auth3-observer-v2.exe",
            classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
            support_attachment_eligible=False)

        self.assertEqual(record["content_hash"], digest)
        self.assertFalse(record["support_attachment_eligible"])
        self.assertEqual(self.store.load(digest), raw)
        self.assertTrue(source.is_file())

    def test_executable_cannot_be_marked_support_attachment_eligible(self):
        raw = b"MZ\x00\x00PE\x00\x00internal"
        source = self.sources / "internal.exe"
        source.write_bytes(raw)
        digest = _sha256(raw)

        with self.assertRaises(ValueError):
            self._ingest(
                source, raw,
                media_type="application/vnd.microsoft.portable-executable",
                classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
                support_attachment_eligible=True)

        self.assertFalse(self._object_dir(digest).exists())
        self.assertTrue(source.is_file())

    def test_mz_bytes_cannot_bypass_attachment_gate_with_wrong_media_type(self):
        raw = b"MZ\x00\x00PE\x00\x00mislabelled-internal"
        source = self.sources / "mislabelled.bin"
        source.write_bytes(raw)
        digest = _sha256(raw)

        with self.assertRaises(ValueError):
            self._ingest(
                source, raw,
                media_type="application/octet-stream",
                classification="INTERNAL_REPRODUCIBILITY_PROVENANCE",
                support_attachment_eligible=True)

        self.assertFalse(self._object_dir(digest).exists())
        self.assertTrue(source.is_file())

    def test_expected_hash_mismatch_creates_no_object_and_keeps_source(self):
        raw = b"sanitized liveness bytes\x00"
        source = self.sources / "liveness.jsonl"
        source.write_bytes(raw)
        observed = _sha256(raw)
        expected = _sha256(b"different expected content")

        with self.assertRaises(ValueError):
            self._ingest(
                source, raw, media_type="application/x-ndjson",
                expected_sha256=expected)

        self.assertFalse(self._object_dir(expected).exists())
        self.assertFalse(self._object_dir(observed).exists())
        self.assertTrue(source.is_file())

    def test_intake_delegates_once_to_store_file_not_store_bytes(self):
        raw = b"single-open delegated intake\x00\xff"
        source = self.sources / "delegated.bin"
        source.write_bytes(raw)

        with mock.patch.object(
                self.store, "store_file",
                wraps=self.store.store_file) as store_file_spy, \
             mock.patch.object(
                 self.store, "store_bytes",
                 wraps=self.store.store_bytes) as store_bytes_spy, \
             mock.patch.object(
                 Path, "read_bytes",
                 side_effect=AssertionError("adapter must not call read_bytes")):
            record = self._ingest(source, raw)

        store_file_spy.assert_called_once()
        store_bytes_spy.assert_not_called()
        self.assertEqual(record["content_hash"], _sha256(raw))

    def test_reingest_is_idempotent_and_does_not_duplicate_raw_bytes(self):
        raw = b"same binary evidence bytes"
        source = self.sources / "same.bin"
        source.write_bytes(raw)
        digest = _sha256(raw)

        first = self._ingest(source, raw)
        meta_path = self._object_dir(digest) / "meta.json"
        before_meta = meta_path.read_bytes()
        second = self._ingest(source, raw)

        self.assertEqual(first["content_hash"], second["content_hash"])
        self.assertEqual(meta_path.read_bytes(), before_meta)
        objects = [p for p in (self.store_root / "evidence").iterdir()
                   if p.is_dir() and len(p.name) == 64]
        self.assertEqual([p.name for p in objects], [digest])
        self.assertFalse((self.store_root / "raw").exists())
        self.assertFalse((self.store_root / "support-bundle").exists())
        self.assertFalse((self.store_root / "attachments").exists())

    def test_persisted_metadata_is_sanitized_and_closed_to_local_path(self):
        raw = b"trace\n"
        source = self.sources / "trace.jsonl"
        source.write_bytes(raw)
        digest = _sha256(raw)
        record = self._ingest(
            source, raw, media_type="application/x-ndjson",
            classification="SANITIZED_CONTROL_PLANE_TRACE",
            source_locator_sanitized="<OS_TEMP>/auth3/trace.jsonl")

        meta_path = self._object_dir(digest) / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["source_locator_sanitized"],
                         "<OS_TEMP>/auth3/trace.jsonl")
        self.assertEqual(record["logical_name"], "trace.jsonl")
        serialized = meta_path.read_text(encoding="utf-8")
        self.assertNotIn(str(source.resolve()), serialized)
        self.assertNotIn("Administrator", serialized)

    def test_absolute_user_locator_is_rejected_before_store(self):
        raw = b"safe bytes"
        source = self.sources / "safe.bin"
        source.write_bytes(raw)
        digest = _sha256(raw)

        with self.assertRaises(ValueError):
            self._ingest(
                source, raw,
                source_locator_sanitized=(
                    "C:\\Users\\Administrator\\AppData\\Local\\Temp\\safe.bin"))

        self.assertFalse(self._object_dir(digest).exists())

    def test_portable_locator_cannot_embed_second_root_or_invalid_content_ref(self):
        raw = b"safe bytes"
        for index, locator in enumerate((
                "<OS_TEMP>/C:/Users/Administrator/safe.bin",
                "<OS_TEMP>/Users/Administrator/safe.bin",
                "content-ref:sha256:not-a-hash",
                "content-ref:sha256:C:/Users/Administrator/safe.bin",
                "urn:emh:C:/Users/Administrator/safe.bin")):
            with self.subTest(locator=locator):
                source = self.sources / ("safe-%d.bin" % index)
                source.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self._ingest(
                        source, raw,
                        source_locator_sanitized=locator)
        self.assertFalse(self._object_dir(_sha256(raw)).exists())

    def test_privacy_gate_rejects_encoded_paths_and_credential_carriers(self):
        cases = (
            ("<OS_TEMP>/%43%3A/%55sers/%41dministrator/trace.jsonl",
             "safe.bin"),
            ("<OS_TEMP>/%2543%253A/%2555sers/%2541dministrator/trace.jsonl",
             "safe.bin"),
            ("<OS_TEMP>/auth3/safe.bin",
             "local_username=Administrator"),
            ("<OS_TEMP>/auth3/safe.bin",
             "Windows Credential Manager target"),
            ("<OS_TEMP>/auth3/safe.bin",
             "EMH/WEB_CHATGPT"),
            ("<OS_TEMP>/auth3/safe.bin",
             "Authorization%3DBearer%20abcdefghijklmnop"),
            ("<OS_TEMP>/auth3/safe.bin",
             "Authorization%0A%3DBearer%20abcdefghijklmnop"),
            ("<OS_TEMP>/auth3/safe.bin",
             "Ａｕｔｈｏｒｉｚａｔｉｏｎ：Bearer abcdefghijklmnop"),
        )
        for index, (locator, logical_name) in enumerate(cases):
            with self.subTest(locator=locator, logical_name=logical_name):
                raw = ("privacy-case-%d" % index).encode("ascii")
                source = self.sources / ("privacy-%d.bin" % index)
                source.write_bytes(raw)
                with self.assertRaises(ValueError) as raised:
                    self._ingest(
                        source, raw,
                        logical_name=logical_name,
                        source_locator_sanitized=locator)
                diagnostic = str(raised.exception)
                self.assertNotIn("Administrator", diagnostic)
                self.assertNotIn("abcdefghijklmnop", diagnostic)
                self.assertFalse(self._object_dir(_sha256(raw)).exists())

    def test_oauth_prose_is_allowed_but_sensitive_assignment_is_rejected(self):
        allowed = (
            "State: stable",
            "system state healthy",
            "nonce handling reviewed",
            "code challenge handling reviewed",
        )
        for index, logical_name in enumerate(allowed):
            with self.subTest(allowed=logical_name):
                raw = ("allowed-prose-%d" % index).encode("ascii")
                source = self.sources / ("allowed-%d.bin" % index)
                source.write_bytes(raw)
                record = self._ingest(
                    source, raw, logical_name=logical_name,
                    support_attachment_eligible=False)
                self.assertEqual(record["content_hash"], _sha256(raw))

        blocked = (
            "state=abcdefghijklmnop",
            "state=x",
            "nonce=abc",
            "code_challenge=z",
            "NONCE: abcdefghijklmnop",
            "code_challenge=abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG",
        )
        for index, logical_name in enumerate(blocked):
            with self.subTest(blocked=logical_name):
                raw = ("blocked-assignment-%d" % index).encode("ascii")
                source = self.sources / ("blocked-%d.bin" % index)
                source.write_bytes(raw)
                with self.assertRaises(ValueError):
                    self._ingest(
                        source, raw, logical_name=logical_name,
                        support_attachment_eligible=False)
                self.assertFalse(self._object_dir(_sha256(raw)).exists())

    def test_required_metadata_fields_are_fail_closed(self):
        cases = (
            ("media_type", {"media_type": ""}),
            ("logical_name", {"logical_name": ""}),
            ("classification", {"classification": ""}),
            ("source_locator_sanitized",
             {"source_locator_sanitized": ""}),
            ("observed_at", {"observed_at": "not-a-timestamp"}),
            ("support_attachment_eligible",
             {"support_attachment_eligible": "yes"}),
        )
        for index, (label, override) in enumerate(cases):
            with self.subTest(field=label):
                raw = ("metadata-case-%d" % index).encode("ascii")
                source = self.sources / ("metadata-%d.bin" % index)
                source.write_bytes(raw)
                kwargs = {
                    "expected_sha256": _sha256(raw),
                    "media_type": "application/octet-stream",
                    "logical_name": source.name,
                    "classification": "SANITIZED_TEST_EVIDENCE",
                    "source_locator_sanitized": (
                        "<OS_TEMP>/auth3/%s" % source.name),
                    "observed_at": OBSERVED_AT,
                    "support_attachment_eligible": True,
                }
                kwargs.update(override)
                with self.assertRaises(ValueError):
                    self.intake.ingest(source, **kwargs)
                self.assertFalse(self._object_dir(_sha256(raw)).exists())

    def test_store_failure_diagnostic_does_not_echo_source_or_hash(self):
        raw = b"owner-verified bytes"
        source = self.sources / "local-user-sensitive-name.bin"
        source.write_bytes(b"different bytes")
        expected = _sha256(raw)

        with self.assertRaises(ValueError) as raised:
            self._ingest(source, raw, expected_sha256=expected)

        diagnostic = str(raised.exception)
        self.assertEqual(diagnostic, "BINARY_EVIDENCE_STORE_REJECTED")
        self.assertNotIn(source.name, diagnostic)
        self.assertNotIn(expected, diagnostic)

    def test_directory_and_symlink_sources_are_rejected(self):
        directory = self.sources / "not-a-file"
        directory.mkdir()
        with self.assertRaises(ValueError):
            self.intake.ingest(
                directory,
                expected_sha256=_sha256(b""),
                media_type="application/octet-stream",
                logical_name="not-a-file",
                classification="SANITIZED_TEST_EVIDENCE",
                source_locator_sanitized="<OS_TEMP>/auth3/not-a-file",
                observed_at=OBSERVED_AT,
                support_attachment_eligible=True)

        raw = b"symlinked bytes"
        target = self.sources / "target.bin"
        target.write_bytes(raw)
        link = self.sources / "link.bin"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError) as exc:
            self.skipTest("file symlink creation unavailable: %s" % exc)

        with self.assertRaises(ValueError):
            self._ingest(link, raw)
        self.assertFalse(self._object_dir(_sha256(raw)).exists())


if __name__ == "__main__":
    unittest.main()
