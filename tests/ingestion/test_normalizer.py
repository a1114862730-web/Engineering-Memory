"""GOAL-EMH-3 Provenance 矩阵（P1-P5）+ Normalizer 确定性。

  P1  provenance candidate 9 required 字段完整（schema required 全在）
  P2  来源字段与 envelope 机械一致（source_type/source_ref/source_revision/
      content_hash/captured_at）
  P3  room_scope == 准入 room_id
  P4  authority 四元组显式且枚举合法（缺省映射 used_default=True；显式覆盖
      used_default=False）
  P5  确定性：同一 envelope 两次 normalize 得到相同 ID；不同 hash 不同 ID

运行：python -m unittest tests.ingestion.test_normalizer
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.normalizer import (Normalizer, NormalizerError,
                                  provenance_candidate_id, memory_candidate_id)
from ingestion.provenance_check import (PROVENANCE_REQUIRED_FIELDS,
                                        ProvenanceCheckError,
                                        check_provenance_entity)
from tests.ingestion.test_helpers import build_ingestion_world, make_envelope


def _room_entity(world):
    """从 canonical state 取 sandbox-alpha room 实体。"""
    from runtime.engine import JournalEngine
    eng = JournalEngine(str(world["root"]))
    eng.open(read_only=True)
    try:
        entry = eng.state.get(world["ids"]["active_room"])
        return entry[1]
    finally:
        eng.close()


class TestProvenanceMatrix(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.world = build_ingestion_world(Path(self._tmp.name))
        self.room = _room_entity(self.world)
        self.normalizer = Normalizer()

    def tearDown(self):
        self._tmp.cleanup()

    def _normalize(self, source_bytes=b"test result: 12 passed, 0 failed\n",
                   **kw):
        env = make_envelope(self.world, source_bytes)
        return self.normalizer.normalize(
            env, self.room, claim_text="run of 2026-08-11 passed 12 assertions", **kw)

    # ---- P1: 9 required 字段 ----
    def test_p1_required_fields_present(self):
        result = self._normalize()
        for field in PROVENANCE_REQUIRED_FIELDS:
            self.assertIn(field, result.provenance, field)
        # schema 语义：schema_version=0.1
        self.assertEqual(result.provenance["schema_version"], "0.1")

    def test_p1_check_passes(self):
        env = make_envelope(self.world, b"test result: 12 passed, 0 failed\n")
        result = self.normalizer.normalize(
            env, self.room, claim_text="run of 2026-08-11 passed 12 assertions")
        self.assertIs(check_provenance_entity(result.provenance, env,
                                              self.room["room_id"]),
                      result.provenance)

    # ---- P2: 来源字段与 envelope 机械一致 ----
    def test_p2_source_fields_match_envelope(self):
        env = make_envelope(self.world, b"bytes-1",
                            source_ref="file:///t/special.txt",
                            source_revision="rev-9")
        result = self.normalizer.normalize(
            env, self.room, claim_text="claim x")
        self.assertEqual(result.provenance["source_type"], env["source_type"])
        self.assertEqual(result.provenance["source_ref"], "file:///t/special.txt")
        self.assertEqual(result.provenance["source_revision"], "rev-9")
        self.assertEqual(result.provenance["content_hash"],
                         env["source_content_hash"])
        self.assertEqual(result.provenance["captured_at"], env["received_at"])

    def test_p2_tampered_provenance_rejected(self):
        result = self._normalize()
        env = make_envelope(self.world, b"test result: 12 passed, 0 failed\n")
        prov = dict(result.provenance, source_ref="file:///t/forged.txt")
        with self.assertRaises(ProvenanceCheckError):
            check_provenance_entity(prov, env, self.room["room_id"])

    # ---- P3: room_scope == 准入 room ----
    def test_p3_room_scope_matches(self):
        result = self._normalize()
        self.assertEqual(result.provenance["room_scope"], self.room["room_id"])
        self.assertEqual(result.memory["room_id"], self.room["room_id"])

    def test_p3_wrong_room_scope_rejected(self):
        result = self._normalize()
        env = make_envelope(self.world, b"test result: 12 passed, 0 failed\n")
        prov = dict(result.provenance, room_scope="ROOM-OTHER")
        with self.assertRaises(ProvenanceCheckError):
            check_provenance_entity(prov, env, self.room["room_id"])

    # ---- P4: authority 四元组 ----
    def test_p4_defaults_explicit_mapping(self):
        result = self._normalize()  # TEST_RESULT
        self.assertEqual(result.provenance["authority_level"], "OPERATIONAL_PRIMARY")
        self.assertEqual(result.provenance["claim_domain"], "RUNTIME")
        self.assertEqual(result.provenance["verification_status"], "VERIFIED")
        self.assertTrue(all(v[1] for v in result.authority_decided.values()),
                        "默认映射应标记 used_default=True")

    def test_p4_explicit_override(self):
        result = self._normalize(authority_level="OPERATIONAL_SECONDARY",
                                 claim_domain="INTERPRETATION",
                                 verification_status="PARTIAL")
        self.assertEqual(result.provenance["authority_level"],
                         "OPERATIONAL_SECONDARY")
        self.assertEqual(result.provenance["claim_domain"], "INTERPRETATION")
        self.assertEqual(result.provenance["verification_status"], "PARTIAL")
        self.assertFalse(result.authority_decided["authority_level"][1])

    def test_p4_bad_enum_rejected(self):
        env = make_envelope(self.world, b"test result: 12 passed, 0 failed\n")
        # normalize 内嵌 P4 机械检查：非法枚举在 candidate 装配阶段即 REJECT
        with self.assertRaises(ProvenanceCheckError):
            self.normalizer.normalize(
                env, self.room, claim_text="c", authority_level="SUPER_AUTHORITY")

    # ---- P5: 确定性 ----
    def test_p5_deterministic_ids(self):
        r1 = self._normalize(b"same bytes")
        r2 = self._normalize(b"same bytes")
        self.assertEqual(r1.provenance["provenance_id"],
                         r2.provenance["provenance_id"])
        self.assertEqual(r1.memory["memory_id"], r2.memory["memory_id"])
        # 模块级确定性函数与 normalize 一致
        env = make_envelope(self.world, b"same bytes")
        self.assertEqual(provenance_candidate_id(env),
                         r1.provenance["provenance_id"])
        self.assertEqual(memory_candidate_id(env), r1.memory["memory_id"])

    def test_p5_diff_hash_diff_ids(self):
        r1 = self._normalize(b"bytes A")
        r2 = self._normalize(b"bytes B")
        self.assertNotEqual(r1.provenance["provenance_id"],
                            r2.provenance["provenance_id"])
        self.assertNotEqual(r1.memory["memory_id"], r2.memory["memory_id"])
        # 不同 hash 同 claim：ID 不碰撞
        self.assertNotEqual(
            r1.provenance["provenance_id"],
            self.normalizer.normalize(
                make_envelope(self.world, b"bytes B"), self.room,
                claim_text="run of 2026-08-11 passed 12 assertions",
            ).provenance["provenance_id"])

    # ---- 附加：memory candidate 语义 ----
    def test_memory_candidate_locality(self):
        result = self._normalize()
        self.assertEqual(result.memory["promotion_state"], "LOCAL")
        self.assertEqual(result.memory["status"], "ACTIVE")
        self.assertEqual(result.memory["provenance_refs"],
                         [result.provenance["provenance_id"]])
        self.assertEqual(result.memory["sensitivity_class"], "PUBLIC")  # TEST_RESULT -> PUBLIC_SAFE

    def test_memory_claim_required(self):
        env = make_envelope(self.world, b"test result: 12 passed, 0 failed\n")
        with self.assertRaises(NormalizerError):
            self.normalizer.normalize(env, self.room, claim_text="  ")

    def test_unclassified_claim_secret_is_still_blocked(self):
        env = make_envelope(self.world, b"safe source bytes")
        with self.assertRaisesRegex(NormalizerError, "SECRET_BLOCKED"):
            self.normalizer.normalize(
                env, self.room, claim_text=r"\\server\share")

    def test_upstream_sensitivity_decision_avoids_derived_raw_rescan(self):
        env = make_envelope(self.world, b"safe structured source semantics")
        derived_claim = (
            'verification:\n- {"command":'
            '".\\\\.venv\\\\Scripts\\\\python.exe"}')

        with self.assertRaisesRegex(NormalizerError, "SECRET_BLOCKED"):
            self.normalizer.normalize(
                env, self.room, claim_text=derived_claim)

        result = self.normalizer.normalize(
            env, self.room, claim_text=derived_claim,
            sensitivity_class="INTERNAL")
        self.assertEqual(result.memory["sensitivity_class"], "INTERNAL")


if __name__ == "__main__":
    unittest.main()
