"""Build-local negative scans may shortcut only equal, plain strings."""
import json
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb


class ScanReuseTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_CACHE", {}))
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_RULES", None))

    @rb._reuse_build_scans
    def test_clean_children_need_no_recursive_call(self):
        sample = {"title": "unchanged", "extra": [None, "unchanged", None], "optional": None}
        self.assertEqual(rb._scan_content(sample), (set(), set()))
        with patch.object(rb, "_scan_value", wraps=rb._scan_value) as calls:
            self.assertEqual(rb._scan_content(sample), (set(), set()))
        self.assertEqual([call.args[0] for call in calls.call_args_list], [sample, sample["extra"]])

    @rb._reuse_build_scans
    def test_cached_strings_do_not_cover_subclasses_or_changed_rules(self):
        class Label(str):
            pass

        sample = {"field": "safe", "items": ["safe", None]}
        self.assertEqual(rb._scan_content(sample), (set(), set()))
        with patch.object(rb, "_scan_text", wraps=rb._scan_text) as scan:
            rb._scan_content({Label("field"): [Label("safe")]})
            self.assertEqual(scan.call_count, 2)
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("field")]), \
                patch.object(rb, "KEYWORD_ONLY_PATTERNS", [re.compile("safe")]):
            for _ in range(2):
                self.assertEqual(rb._scan_content(sample), ({"field"}, {"safe"}))
        self.assertEqual(rb._scan_content(sample), (set(), set()))

    def test_nested_receipts_and_omitted_fields_match_uncached_scan(self):
        receipt = rb.ENGINEERING_RECEIPT_MARKER + '\nresulting_state={"note":"pass\\u0077ord=x"}'
        self.assertTrue(rb._scan_content(receipt)[0])
        base = {"claim": "工程记录", "extensions": {"nested": [None, "unchanged", {"k": None}]}}
        tail = {"extensions": [{"token": [None, receipt]}, {"private_key": "unchanged"}]}
        sample = [base] * 3000 + [tail]
        text = json.dumps(sample)
        self.assertGreaterEqual(len(text), 256 * 1024)
        expected = rb._scan_content(sample)
        self.assertTrue(all(expected))

        @rb._reuse_build_scans
        def compare():
            self.assertEqual(rb._scan_content(base), (set(), set()))
            self.assertEqual(rb._scan_output_content("shard-01.json", text), expected)
            self.assertEqual(rb._scan_content(tail), expected)
            self.assertEqual(rb._scan_content(base), (set(), set()))

        for budget in (0, 8, rb._BUILD_SCAN_MAX_CHARACTERS):
            with self.subTest(budget=budget), patch.object(rb, "_BUILD_SCAN_MAX_CHARACTERS", budget):
                compare()
