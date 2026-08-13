"""GOAL-EMH-3 Sensitivity 矩阵（S1-S5）。

  S1  机器可验证类型无信号 -> PUBLIC_SAFE
  S2  secret pattern 命中 -> SECRET_BLOCKED（hint 不可覆盖；内容形态优先）
  S3  关键词/hint -> CONFIDENTIAL
  S4  关键词 -> INTERNAL
  S5  空文本 / 其他类型无信号 -> UNKNOWN_REVIEW_REQUIRED
  S6  canonical 映射（PUBLIC_SAFE->PUBLIC / INTERNAL->INTERNAL /
      CONFIDENTIAL->CONFIDENTIAL / UNKNOWN->INTERNAL 保守）

运行：python -m unittest tests.ingestion.test_sensitivity
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from ingestion.sensitivity import (CONFIDENTIAL, INTERNAL, PUBLIC_SAFE,
                                   SECRET_BLOCKED, UNKNOWN_REVIEW_REQUIRED,
                                   SEMANTIC_INVALID_INPUT, SEMANTIC_SAFE,
                                   SEMANTIC_SECRET_BLOCKED,
                                   SensitivityClassifier,
                                   inspect_semantic_content)


class TestSensitivityMatrix(unittest.TestCase):

    def setUp(self):
        self.cls = SensitivityClassifier()

    # ---- S1: PUBLIC_SAFE ----
    def test_s1_machine_verifiable_public_safe(self):
        for stype in ("TEST_RESULT", "RUNTIME_RECEIPT", "POWERSHELL_FACT"):
            klass, reasons = self.cls.classify(
                "all 42 assertions passed", source_type=stype)
            self.assertEqual(klass, PUBLIC_SAFE, stype)
            self.assertIn("machine_verifiable", reasons[0])

    # ---- S2: SECRET_BLOCKED ----
    def test_s2_secret_pattern_blocked(self):
        text = "credential material: api_key = 0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5"
        klass, reasons = self.cls.classify(text, source_type="TEST_RESULT")
        self.assertEqual(klass, SECRET_BLOCKED)
        self.assertTrue(any(r.startswith("secret_pattern_hit") for r in reasons))

    def test_s2_private_key_blocked(self):
        text = "-----BEGIN RSA PRIVATE KEY-----\nMIIB...\n-----END RSA PRIVATE KEY-----"
        klass, _ = self.cls.classify(text, source_type="POWERSHELL_FACT")
        self.assertEqual(klass, SECRET_BLOCKED)

    def test_s2_hint_cannot_override_secret(self):
        text = "token = ghp_1234567890abcdefghijklmnopqrstuv"
        klass, _ = self.cls.classify(text, hint="PUBLIC", source_type="TEST_RESULT")
        self.assertEqual(klass, SECRET_BLOCKED)

    # ---- S3: CONFIDENTIAL ----
    def test_s3_confidential_marker(self):
        klass, _ = self.cls.classify(
            "confidential staffing plan details", source_type="DOCUMENT")
        self.assertEqual(klass, CONFIDENTIAL)

    def test_s3_hint_confidential(self):
        klass, reasons = self.cls.classify(
            "plain text", hint="CONFIDENTIAL", source_type="TEST_RESULT")
        self.assertEqual(klass, CONFIDENTIAL)
        self.assertIn("hint:CONFIDENTIAL", reasons)

    # ---- S4: INTERNAL ----
    def test_s4_internal_marker(self):
        klass, _ = self.cls.classify(
            "internal build pipeline notes", source_type="AGENT_REPORT")
        self.assertEqual(klass, INTERNAL)

    def test_s4_hint_internal(self):
        klass, _ = self.cls.classify("plain", hint="INTERNAL")
        self.assertEqual(klass, INTERNAL)

    # ---- S5: UNKNOWN_REVIEW_REQUIRED ----
    def test_s5_empty_text(self):
        klass, reasons = self.cls.classify("   ")
        self.assertEqual(klass, UNKNOWN_REVIEW_REQUIRED)
        self.assertIn("empty_text", reasons)

    def test_s5_non_verifiable_no_signal(self):
        klass, reasons = self.cls.classify(
            "user noted something", source_type="AGENT_REPORT")
        self.assertEqual(klass, UNKNOWN_REVIEW_REQUIRED)
        self.assertIn("needs_human_review", reasons)

    # ---- S6: canonical 映射 ----
    def test_s6_canonical_mapping(self):
        self.assertEqual(self.cls.canonical_sensitivity(PUBLIC_SAFE), "PUBLIC")
        self.assertEqual(self.cls.canonical_sensitivity(INTERNAL), "INTERNAL")
        self.assertEqual(self.cls.canonical_sensitivity(CONFIDENTIAL), "CONFIDENTIAL")
        # UNKNOWN 裁定前保守 INTERNAL
        self.assertEqual(self.cls.canonical_sensitivity(UNKNOWN_REVIEW_REQUIRED),
                         "INTERNAL")

    def test_semantic_inspection_uses_raw_control_characters(self):
        for separator in ("\n", "\t", "\r", "\n\t\r", "\u2028", "\u2029"):
            canary = "api_key=" + separator + "abcdefghijklmnop"
            self.assertEqual(self.cls.classify(canary)[0], SECRET_BLOCKED)
            result = inspect_semantic_content({"nested": ["ok", canary]})
            self.assertEqual(result["decision"], SEMANTIC_SECRET_BLOCKED)
            self.assertEqual(result["reason_code"], "SECRET_PATTERN_MATCH")

    def test_semantic_inspection_covers_dict_keys_and_all_string_leaves(self):
        canary = "token=\nabcdefghijklmnop"
        attacks = [
            {canary: "benign"},
            {"metadata": {"value": canary}},
            {"evidence_refs": ["safe", canary]},
            {"a": {"b": [{"c": canary}]}},
            {"a": canary, "b": [canary], "c": {canary: canary}},
        ]
        for value in attacks:
            self.assertEqual(
                inspect_semantic_content(value)["decision"],
                SEMANTIC_SECRET_BLOCKED)

    def test_semantic_inspection_type_domain(self):
        safe_values = [None, True, False, 0, 9007199254740991,
                       {"nested": [None, False, 42, "plain"]}]
        for value in safe_values:
            self.assertEqual(
                inspect_semantic_content(value)["decision"], SEMANTIC_SAFE)

        hostile = [
            (1.25, "FLOAT_FORBIDDEN"),
            (float("nan"), "FLOAT_FORBIDDEN"),
            (float("inf"), "FLOAT_FORBIDDEN"),
            (9007199254740992, "INTEGER_OUT_OF_RANGE"),
            ({1: "value"}, "NON_STRING_KEY"),
            (("tuple",), "UNSUPPORTED_TYPE"),
            ({"set": {"value"}}, "UNSUPPORTED_TYPE"),
            ({"surrogate": "\ud800"}, "INVALID_UNICODE"),
        ]
        for value, reason in hostile:
            result = inspect_semantic_content(value)
            self.assertEqual(result["decision"], SEMANTIC_INVALID_INPUT)
            self.assertEqual(result["reason_code"], reason)

    def test_semantic_inspection_cycle_depth_and_classifier_failure_are_total(self):
        cycle = []
        cycle.append(cycle)
        self.assertEqual(
            inspect_semantic_content(cycle)["reason_code"], "CYCLIC_STRUCTURE")

        deep = "leaf"
        for _ in range(70):
            deep = [deep]
        self.assertEqual(
            inspect_semantic_content(deep)["reason_code"], "MAX_DEPTH_EXCEEDED")

        class BrokenClassifier:
            def classify(self, *args, **kwargs):
                raise RuntimeError("attacker-controlled classifier failure")

        result = inspect_semantic_content("plain", classifier=BrokenClassifier())
        self.assertEqual(result["decision"], SEMANTIC_INVALID_INPUT)
        self.assertEqual(result["reason_code"], "INSPECTION_FAILURE")

    def test_literal_json_escape_text_follows_existing_classifier_semantics(self):
        # 两字符 "\\n" 不是 whitespace；不得发明第二套规则把它误判为 secret。
        text = r"api_key=\nabcdefghijklmnop"
        self.assertNotEqual(self.cls.classify(text)[0], SECRET_BLOCKED)
        self.assertEqual(
            inspect_semantic_content(text)["decision"], SEMANTIC_SAFE)


if __name__ == "__main__":
    unittest.main()
