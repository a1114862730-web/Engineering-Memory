"""G2 — JCS Safe Integer Domain 测试（Runtime Gate Closure）。

JCS_NUMERIC_DOMAIN:
  floating_point: FORBIDDEN
  arbitrary_precision_integer: FORBIDDEN
  safe_integer:
    min: -9007199254740991
    max: 9007199254740991

Runtime counters（自 safe integer 域按字段收窄）：
  sequence_number:       [1, 9007199254740991]
  event_count:           [0, 9007199254740991]
  last_event_sequence:   [0, 9007199254740991]

任何 float / NaN / Infinity / 超范围整数 -> REJECT BEFORE JCS DIGEST：
不产出 canonical 字符串、不计算 digest（不依赖 Python arbitrary precision 行为）。

测试编号对应任务书 N1-N10；N11/N12/N13 为嵌套与 bool/int 边界补充。
运行：python -m unittest tests.runtime.test_jcs_safe_integer
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.envelope import EnvelopeError, build_envelope, compute_event_digest
from runtime.ids import new_event_id, ulid
from runtime.jcs import JcsNumberDomainError, SAFE_INT_MAX, SAFE_INT_MIN, canonical_json

MAX = 9007199254740991  # 2^53 - 1


def _payload():
    eid = "MEM-" + ulid()
    return {"entity_type": "MEMORY", "entity_id": eid, "entity": {"memory_id": eid, "x": 1}}


class JcsSafeIntegerTest(unittest.TestCase):
    # ---- N1-N3: 通用 JCS 值域内整数 canonical 形式 ----
    def test_N1_zero_canonical(self):
        self.assertEqual(canonical_json(0), "0")
        self.assertEqual(canonical_json({"n": 0}), '{"n":0}')

    def test_N2_one_canonical(self):
        self.assertEqual(canonical_json(1), "1")

    def test_N3_minus_one_canonical(self):
        self.assertEqual(canonical_json(-1), "-1")

    # ---- N4-N5: safe integer 边界接受 ----
    def test_N4_plus_max_safe_accepted(self):
        self.assertEqual(canonical_json(MAX), str(MAX))
        self.assertEqual(canonical_json({"n": MAX}), '{"n":%d}' % MAX)
        self.assertEqual(SAFE_INT_MAX, MAX)

    def test_N5_minus_max_safe_accepted(self):
        self.assertEqual(canonical_json(-MAX), str(-MAX))
        self.assertEqual(SAFE_INT_MIN, -MAX)

    # ---- N6-N7: 超范围整数 REJECT BEFORE JCS DIGEST ----
    def test_N6_plus_max_plus_one_rejected(self):
        with self.assertRaises(JcsNumberDomainError):
            canonical_json(MAX + 1)

    def test_N7_minus_max_minus_one_rejected(self):
        with self.assertRaises(JcsNumberDomainError):
            canonical_json(-MAX - 1)

    # ---- N8: float / NaN / Infinity REJECT ----
    def test_N8_float_rejected(self):
        for bad in (0.0, 0.1, -1.5, 2e3, 1e100, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(JcsNumberDomainError):
                canonical_json(bad)

    # ---- N9-N10: runtime counter 边界（Event 契约字段）----
    def test_N9_runtime_sequence_zero_rejected(self):
        # sequence_number min=1：0 必须 REJECT（envelope 层，先于任何 digest）
        with self.assertRaises(EnvelopeError):
            build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                           sequence_number=0, payload=_payload(), producer="INGESTOR",
                           previous_event_digest=None, recorded_at="2026-08-11T00:00:00Z")
        # 负数同样拒绝
        with self.assertRaises(EnvelopeError):
            build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                           sequence_number=-1, payload=_payload(), producer="INGESTOR",
                           previous_event_digest=None, recorded_at="2026-08-11T00:00:00Z")

    def test_N10_runtime_sequence_max_accepted(self):
        # sequence_number max=9007199254740991 接受，且 event digest 可在域内正常计算
        env = build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                             sequence_number=MAX, payload=_payload(), producer="INGESTOR",
                             previous_event_digest=None, recorded_at="2026-08-11T00:00:00Z")
        env["event_digest"] = compute_event_digest(env)
        self.assertRegex(env["event_digest"], r"^[a-f0-9]{64}$")
        # 超 max 拒绝
        with self.assertRaises(EnvelopeError):
            build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                           sequence_number=MAX + 1, payload=_payload(), producer="INGESTOR",
                           previous_event_digest=None, recorded_at="2026-08-11T00:00:00Z")

    # ---- 补充：嵌套值同样域内检查（REJECT BEFORE DIGEST 对任意嵌套深度生效）----
    def test_N11_nested_out_of_range_rejected(self):
        for bad in ({"a": [{"b": MAX + 1}]},
                    {"a": {"b": [MAX - 1, {"c": -MAX - 1}]}},
                    [[[MAX + 1]]]):
            with self.assertRaises(JcsNumberDomainError):
                canonical_json(bad)

    def test_N12_nested_float_rejected(self):
        with self.assertRaises(JcsNumberDomainError):
            canonical_json({"a": [1, 2.0]})

    # ---- 补充：bool 不是 int（域检查不吞 bool）----
    def test_N13_bool_not_int(self):
        self.assertEqual(canonical_json(True), "true")
        self.assertEqual(canonical_json(False), "false")
        self.assertEqual(canonical_json({"t": True, "i": 1}), '{"i":1,"t":true}')
        # runtime counter 显式拒绝 bool（Python bool 是 int 子类）
        with self.assertRaises(EnvelopeError):
            build_envelope(event_id=new_event_id(), event_type="ENTITY_CREATED",
                           sequence_number=True, payload=_payload(), producer="INGESTOR",
                           previous_event_digest=None, recorded_at="2026-08-11T00:00:00Z")


if __name__ == "__main__":
    unittest.main(verbosity=2)
