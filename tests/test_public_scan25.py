"""Compare decoded input and serialized shards against the complete rule lists."""
import json
import re
import unittest
from unittest.mock import patch

from runtime import jcs, readmodel_builder as rb


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from value
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)


def exhaustive(value):
    texts = list(strings(value))
    return tuple({p.pattern for p in group if any(p.search(s) for s in texts)}
                 for group in (rb.HIGH_RISK_SECRET_PATTERNS, rb.KEYWORD_ONLY_PATTERNS))


def shard(value):
    # Reach the streaming decoder even for a scalar root.
    return rb._scan_output_content("shard-03.json", " " * (256 * 1024) + json.dumps(value))


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_CACHE", {}))
        self.enterContext(patch.object(rb, "_PERSISTENT_SCAN_RULES", None))

    @rb._reuse_build_scans
    def test_identifier_lookalikes_and_unicode_boundaries(self):
        for base in ("a" * 64, "MEM-" + "0" * 26, "PROV-" + "A" * 26, "fixture://sample/7"):
            for suffix in ("", "\ntoken", "，ſecret", "  api-key='x'", r" Z:\example",
                           "-AKIA" + "X" * 16, ': "password=x"', "😀authorization\t" + "X" * 16):
                text = base + suffix
                with self.subTest(text=text):
                    expected = exhaustive(text)
                    self.assertEqual(rb._scan_content(text), expected)
                    self.assertEqual(shard(text), expected)

    @rb._reuse_build_scans
    def test_nested_keys_and_last_batch_survive_small_budgets(self):
        values = [{"k": "value-%d" % i} for i in range(4100)]
        values += [{"extensions": [{"private_key": None, "api-key='x'": False}]},
                   {"tail": [[None, True, 1, r"\\example\share"]]}]
        expected = exhaustive(values)
        self.assertTrue(all(expected))
        with patch.object(rb, "_BUILD_SCAN_MAX_ENTRIES", 2), \
                patch.object(rb, "_BUILD_SCAN_MAX_CHARACTERS", 8):
            self.assertEqual(shard(values), expected)
            self.assertEqual(rb._scan_content(values), expected)

    @rb._reuse_build_scans
    def test_rule_flags_change_between_documents(self):
        digest = "a" * 64
        value = {"outer": [{digest: ["x", "x"]}]}
        self.assertEqual(shard(value), (set(), set()))
        for flags in (0, re.IGNORECASE, 0):
            with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("^A{64}$", flags)]), \
                    patch.object(rb, "KEYWORD_ONLY_PATTERNS", [re.compile("^X$", flags)]):
                for _ in range(2):
                    self.assertEqual(shard(value), exhaustive(value))
                    self.assertEqual(rb._scan_content(value), exhaustive(value))
        self.assertEqual(shard(value), (set(), set()))

    @rb._reuse_build_scans
    def test_decoded_receipt_and_malformed_fragment_have_distinct_scans(self):
        marker = rb.ENGINEERING_RECEIPT_MARKER
        inner = marker + '\n- {"note":"pass\\u0077ord=x"}'
        outer = marker + "\nresulting_state=" + json.dumps({"deep": [inner, "token"]})
        malformed = marker + '\n- {"note":"Z:\\bad'
        for text, decoded in ((outer, ["password=x", "token"]), (malformed, malformed.splitlines()[1])):
            expected = exhaustive(decoded)
            self.assertTrue(expected[0])
            self.assertEqual(rb._scan_content(text), expected)
            self.assertEqual(shard({"claim": [text, text]}), expected)

    @rb._reuse_build_scans
    def test_unhashable_string_subclass_after_equal_plain_text(self):
        class Label(str):
            __hash__ = None

        value = ["credential", "api-key='x'", "中文"]
        expected = exhaustive(value)
        self.assertEqual(rb._scan_content(value), expected)
        self.assertEqual(rb._scan_content(list(map(Label, value))), expected)

    def test_uncached_output_requires_complete_valid_json(self):
        value = {"嵌套": [{"token": ["a\nb", "表格\t", "api-key='x'"]}]}
        self.assertEqual(shard(value), exhaustive(value))
        malformed = " " * (256 * 1024) + json.dumps(value) + "{"
        with self.assertRaises(rb.BuildInvalidError):
            rb._scan_output_content("shard-03.json", malformed)

    @rb._reuse_build_scans
    def test_oversize_documents_still_scan_late_values_and_keys(self):
        wide = {str(i): None for i in range(257)}
        wide["private_key"] = True
        payload = [wide, {"value": "x" * 65536 + " password='x'"}]
        expected = exhaustive(payload)
        self.assertTrue(all(expected))
        for limit in (0, 1024 * 1024):
            with patch.object(rb, "_OUTPUT_BATCH_MAX_CHARS", limit):
                self.assertEqual(shard(payload), expected)


class CanonicalTests(unittest.TestCase):
    def test_nested_text_and_utf16_key_order_round_trip(self):
        for row in ({"x": ["😀", "\n\t\\\"", None, True, False, -(2**53 - 1), 2**53 - 1]},
                    {"\ue000": [""], "\U00010000": ["中", None]}):
            obj = [{"rows": [row] * 32}]
            encoded = jcs.canonical_json(obj)
            self.assertEqual(encoded, jcs._dump_value(obj))
            self.assertEqual(json.loads(encoded), obj)
        self.assertLess(encoded.index("\U00010000"), encoded.index("\ue000"))

    def test_numbers_are_checked_even_after_many_plain_strings(self):
        for bad in (2**53, -(2**53), 1.0, float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(jcs.JcsNumberDomainError):
                jcs.canonical_json([{"fields": ["plain", None] * 80 + [{"last": bad}]}])
