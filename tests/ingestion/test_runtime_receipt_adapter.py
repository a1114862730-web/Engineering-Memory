"""GOAL-EMH-4 RuntimeReceiptAdapter 矩阵（R1-R7）。

  R1  receipt_kind 映射：TEST_RESULT / RUNTIME_RECEIPT / POWERSHELL_FACT
      -> frozen source_type（envelope 层 SOURCE_TYPES 白名单成员）
  R2  非 receipt 形态拒绝：USER_RULING（frozen 但非 runtime receipt）
      / 自定义 kind -> INVALID_SOURCE_REF；不得新增 canonical enum
  R3  bytes / file 两种输入形态（exact bytes + hash 三自洽）
  R4  source_revision 保留；adapter 不解析内容语义（receipt 内时间戳/
      PASS 只是 source claim，不进入 metadata 判定）
  R5  只读 Evidence Adapter：不执行命令——不存在文件 -> SOURCE_NOT_FOUND
      （绝无 shell/测试/部署启动）
  R6  oversize -> OVERSIZE_SOURCE（零 envelope）
  R7  binary receipt -> UNSUPPORTED_SOURCE_ENCODING（UTF-8 strict gate）

运行：python -m unittest tests.ingestion.test_runtime_receipt_adapter
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.adapters.contract import (AdapterError, ERR_INVALID_SOURCE_REF,
                                         ERR_OVERSIZE_SOURCE, ERR_SOURCE_NOT_FOUND,
                                         ERR_UNSUPPORTED_SOURCE_ENCODING)
from ingestion.adapters.runtime_receipt import RuntimeReceiptAdapter
from ingestion.envelope import SOURCE_TYPES, source_bytes_sha256

ROOM = "ROOM-01KZPRXG6SBSN1VPW88AQGFMBB"

RECEIPT_TEST = ("TEST_RESULT\n"
                "tests: 20 passed, 0 failed\n"
                "duration: 4.2s").encode("utf-8")

RECEIPT_PS = ("POWERSHELL_FACT\n"
              "Command: Get-Service -Name x\n"
              "Status: Running").encode("utf-8")


class TestRuntimeReceiptAdapter(unittest.TestCase):

    def setUp(self):
        self.adapter = RuntimeReceiptAdapter()

    # ---- R1: receipt_kind -> frozen source_type 映射 ----
    def test_r1_kinds_map_to_frozen_source_types(self):
        for kind in ("TEST_RESULT", "RUNTIME_RECEIPT", "POWERSHELL_FACT"):
            self.assertIn(kind, SOURCE_TYPES,
                          "%s 不是 frozen provenanceSourceType 枚举成员" % kind)
            result = self.adapter.read_source(
                RECEIPT_TEST, receipt_kind=kind,
                requested_room_id=ROOM)
            self.assertEqual(result.source_type, kind)

    # ---- R2: 非 receipt 形态拒绝 ----
    def test_r2_user_ruling_not_a_receipt_form(self):
        # USER_RULING 是 frozen 枚举成员但不在 receipt 形态白名单——拒绝
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                RECEIPT_TEST, receipt_kind="USER_RULING",
                requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_INVALID_SOURCE_REF)
        self.assertIn("frozen", str(ctx.exception))

    def test_r2_custom_kind_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                RECEIPT_TEST, receipt_kind="MY_CUSTOM_KIND",
                requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_INVALID_SOURCE_REF)

    # ---- R3: bytes / file 双形态 ----
    def test_r3_bytes_form(self):
        result = self.adapter.read_source(
            RECEIPT_TEST, receipt_kind="TEST_RESULT",
            requested_room_id=ROOM)
        self.assertEqual(result.exact_source_bytes, RECEIPT_TEST)
        self.assertEqual(result.source_content_hash,
                         source_bytes_sha256(RECEIPT_TEST))
        self.assertEqual(result.source_metadata["source_form"], "exact_bytes")

    def test_r3_file_form(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "ps-receipt.txt"
            p.write_bytes(RECEIPT_PS)
            result = self.adapter.read_source(
                p, receipt_kind="POWERSHELL_FACT",
                requested_room_id=ROOM)
            self.assertEqual(result.exact_source_bytes, RECEIPT_PS)
            self.assertEqual(result.source_content_hash,
                             source_bytes_sha256(RECEIPT_PS))
            self.assertEqual(result.source_metadata["source_form"], "file")

    # ---- R4: source_revision 保留 + 内容只是 source claim ----
    def test_r4_source_revision_kept(self):
        result = self.adapter.read_source(
            RECEIPT_TEST, receipt_kind="RUNTIME_RECEIPT",
            source_revision="2026-08-11T01:02:03Z",
            requested_room_id=ROOM)
        self.assertEqual(result.source_revision, "2026-08-11T01:02:03Z")

    def test_r4_content_claims_not_interpreted(self):
        # 内容含 "Status: Running"——adapter 不得解析语义；exact bytes 原样
        result = self.adapter.read_source(
            RECEIPT_PS, receipt_kind="POWERSHELL_FACT",
            requested_room_id=ROOM)
        self.assertEqual(result.exact_source_bytes, RECEIPT_PS)
        self.assertEqual(result.source_metadata, {"receipt_kind": "POWERSHELL_FACT",
                                                  "source_form": "exact_bytes"})
        # authority/claim-domain 均未由 adapter 判定（None 而非自动推导）
        self.assertIsNone(result.authority_hint)
        self.assertIsNone(result.claim_domain_hint)

    # ---- R5: 只读 Evidence Adapter（无命令执行） ----
    def test_r5_missing_file_rejected_not_executed(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(AdapterError) as ctx:
                self.adapter.read_source(
                    Path(td) / "no-such-receipt.txt",
                    receipt_kind="TEST_RESULT", requested_room_id=ROOM)
            self.assertEqual(ctx.exception.code, ERR_SOURCE_NOT_FOUND)

    def test_r5_directory_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(AdapterError) as ctx:
                self.adapter.read_source(
                    Path(td), receipt_kind="TEST_RESULT",
                    requested_room_id=ROOM)
            self.assertEqual(ctx.exception.code, ERR_SOURCE_NOT_FOUND)

    # ---- R6: oversize 显式拒绝 ----
    def test_r6_oversize_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                b"y" * 200, receipt_kind="TEST_RESULT",
                requested_room_id=ROOM, max_source_bytes=64)
        self.assertEqual(ctx.exception.code, ERR_OVERSIZE_SOURCE)
        self.assertIn("truncate", str(ctx.exception))

    # ---- R7: binary 显式拒绝 ----
    def test_r7_binary_receipt_rejected(self):
        with self.assertRaises(AdapterError) as ctx:
            self.adapter.read_source(
                b"\x00\x01\x02\xff binary", receipt_kind="RUNTIME_RECEIPT",
                requested_room_id=ROOM)
        self.assertEqual(ctx.exception.code, ERR_UNSUPPORTED_SOURCE_ENCODING)

    # ---- 统一契约入口 ingest() ----
    def test_ingest_entry_point(self):
        result = self.adapter.ingest(
            RECEIPT_TEST, receipt_kind="TEST_RESULT",
            requested_room_id=ROOM)
        self.assertEqual(result.adapter_id, "runtime-receipt-adapter-v1")
        self.assertEqual(result.source_type, "TEST_RESULT")


if __name__ == "__main__":
    unittest.main()
