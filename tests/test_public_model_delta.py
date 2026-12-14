"""The sharded renderer must agree with exhaustive scans of the original rules."""
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb


class ReadModelDeltaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_CACHE", {}))
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_RULES", None))

    def check_scan(self, text):
        expected = tuple([p.pattern for p in rules if p.search(text)]
                         for rules in (rb.HIGH_RISK_SECRET_PATTERNS, rb.KEYWORD_ONLY_PATTERNS))
        self.assertEqual(rb._scan_text(text), expected)
        return expected[0]

    def test_lineage_and_fixture_punctuation_do_not_force_all_rules(self):
        for example in ("## Room: ROOM-00000000000000000000000000 (ACTIVE)\n"
                        + "- MEM-00000000000000000000000000\n" * 1200,
                        "fixture://sample/123", "Synthetic verification 1: phase=complete"):
            self.assertFalse(self.check_scan(example))
            self.assertIsNone(rb._HIGH_RISK_PREFILTER.search(example))

    def test_every_builtin_rule_and_unicode_boundaries_agree_with_full_scan(self):
        # Synthetic nonfunctional strings. Exercise every rule, including overlaps.
        chars = "X" * 40
        samples = [
            "sk-" + chars, "AKIA" + chars[:16], "-----BEGIN TEST PRIVATE KEY-----",
            "BEARER\t" + chars, "ftp://u:example@", "token=" + chars, r"Z:\Example",
            r"\\example\share", "github_pat_" + chars, "ghp_" + chars,
            "xoxb-" + chars + "-" + chars, "glpat-" + chars, "sk_live_" + chars,
            "AIza" + chars[:35], "npm_" + chars[:36],
            "eyJ" + chars + ".eyJ" + chars + "." + chars,
            "scheme://u:example@", "AWS_SECRET_ACCESS_KEY=" + chars, "api-key='x'",
            "passw ord", "ACCESS_KEY: " + chars, "CLIENT-SECRET: 'x'",
            "ſecret_key='x'", "authorization\n" + chars, "İ", "x=1", "token: null",
        ]
        hits = set()
        for value in samples:
            for left in ("", " ", "\n", '"', ",", "[", "{", "\u2002", "字", "a_"):
                hits.update(self.check_scan(left + value))
        self.assertEqual(hits, {p.pattern for p in rb.HIGH_RISK_SECRET_PATTERNS})

    def test_custom_rules_invalidate_cached_negative_and_skip_prefilter(self):
        value = "fixture://sample/123"
        self.assertFalse(self.check_scan(value))
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("fixture")]):
            self.assertTrue(self.check_scan(value))
        self.assertFalse(self.check_scan(value))

    def test_large_lineage_with_trailing_sensitive_marker_is_still_rejected(self):
        body = "## Room: ROOM-00000000000000000000000000\n" + "- MEM-0000\n" * 4096
        text = body + 'password="x"'
        expected = self.check_scan(text)
        self.assertTrue(expected)
        high, _ = rb._scan_output_content("catalog/lineage-index.md", text)
        self.assertEqual(high, expected)
