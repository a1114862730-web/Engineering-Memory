"""GOAL-EMH-3 Envelope 矩阵（E1-E4）。

  E1  hash 自洽：source_content_hash == SHA-256(payload 原始字节)，构造自动计算
  E2  字节 identity：相同 bytes -> 相同 hash；不同 bytes -> 不同 hash
  E3  malformed envelope REJECT（缺字段 / 坏时间戳 / 坏 ingestion_id / 坏 base64 /
      字节数与 payload 不一致）
  E4  unsupported adapter REJECT；未知 producer / source_type REJECT

运行：python -m unittest tests.ingestion.test_envelope
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.envelope import (EnvelopeError, build_envelope, payload_from_bytes,
                                payload_to_bytes, source_bytes_sha256,
                                validate_envelope)
from ingestion.ids import new_ingestion_id


def _base_env(**kw):
    env = {
        "ingestion_id": new_ingestion_id(),
        "ingestion_schema_version": "0.1",
        "received_at": "2026-08-11T00:00:00Z",
        "source_type": "TEST_RESULT",
        "source_ref": "file:///t/source.txt",
        "source_revision": "rev-1",
        "source_content_hash": None,  # 占位；构造时重算
        "requested_room_id": "ROOM-01KZPRXG6SBSN1VPW88AQGFMBB",
        "producer": "INGESTOR",
        "adapter_id": "local-file-adapter-v1",
        "adapter_version": "0.1.0",
        "payload": payload_from_bytes(b"abc", "source.txt"),
    }
    env["source_content_hash"] = source_bytes_sha256(b"abc")
    env.update(kw)
    return env


class TestEnvelopeMatrix(unittest.TestCase):

    # ---- E1: hash 自洽 ----
    def test_e1_hash_self_consistent(self):
        env = build_envelope(b"hello source bytes", "file:///t/s.txt", "TEST_RESULT",
                             "ROOM-X", "INGESTOR", "local-file-adapter-v1", "0.1.0",
                             "s.txt")
        self.assertEqual(env["source_content_hash"],
                         source_bytes_sha256(b"hello source bytes"))
        # 校验重算一致
        self.assertEqual(validate_envelope(env)["source_content_hash"],
                         env["source_content_hash"])
        # payload 解码 == 原始字节
        self.assertEqual(payload_to_bytes(env["payload"]), b"hello source bytes")

    def test_e1_tampered_hash_rejected(self):
        env = _base_env()
        env["source_content_hash"] = "0" * 64  # 伪造 hash
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    # ---- E2: 字节 identity ----
    def test_e2_same_bytes_same_hash(self):
        e1 = build_envelope(b"x", "f1", "TEST_RESULT", "R1", "INGESTOR", "local-file-adapter-v1", "1", "a")
        e2 = build_envelope(b"x", "f2", "TEST_RESULT", "R1", "INGESTOR", "local-file-adapter-v1", "1", "a")
        self.assertEqual(e1["source_content_hash"], e2["source_content_hash"])

    def test_e2_diff_bytes_diff_hash(self):
        e1 = build_envelope(b"x", "f1", "TEST_RESULT", "R1", "INGESTOR", "local-file-adapter-v1", "1", "a")
        e2 = build_envelope(b"y", "f1", "TEST_RESULT", "R1", "INGESTOR", "local-file-adapter-v1", "1", "a")
        self.assertNotEqual(e1["source_content_hash"], e2["source_content_hash"])

    # ---- E3: malformed REJECT ----
    def test_e3_missing_required_field(self):
        env = _base_env()
        del env["source_ref"]
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e3_bad_timestamp(self):
        env = _base_env(received_at="not-a-timestamp")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e3_bad_ingestion_id(self):
        env = _base_env(ingestion_id="NOT-AN-ID")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e3_bad_base64(self):
        env = _base_env()
        env["payload"] = dict(env["payload"], source_bytes_b64="@@@not-base64@@@")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e3_byte_count_mismatch(self):
        env = _base_env()
        env["payload"] = dict(env["payload"], source_byte_count=999)
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e3_extra_field_rejected(self):
        env = _base_env(fake_field="x")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    # ---- E4: adapter / producer / source_type 注册表 ----
    def test_e4_unsupported_adapter(self):
        env = _base_env(adapter_id="unknown-adapter-v9")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e4_unknown_producer(self):
        env = _base_env(producer="SPACEMAN")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e4_unknown_source_type(self):
        env = _base_env(source_type="MYSTERY_EVIDENCE")
        with self.assertRaises(EnvelopeError):
            validate_envelope(env)

    def test_e4_registered_adapter_ok(self):
        env = _base_env()
        self.assertEqual(validate_envelope(env)["adapter_id"], "local-file-adapter-v1")


if __name__ == "__main__":
    unittest.main()
