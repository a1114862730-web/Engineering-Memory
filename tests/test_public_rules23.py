"""Regression suggested by the CLI review. Reuse must observe the active policy."""
import json
import re
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb
import test_public_readmodel_cost as fixtures


class RuleTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReadModelCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.builder = self.f.builder
        self.builder.as_of = json.loads((self.f.out / "manifest.json").read_bytes())["as_of"]

    def test_tightened_secret_rules_invalidate_reused_shards(self):
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("^Fact 3$")]):
            result = self.builder.build()
            self.assertEqual(result["blocked_entities"],
                             [{"entity_id": self.f.first, "reason": "secret_pattern_hit"}])
            self.f.assert_full_render(result)

    def test_hidden_field_and_keyword_scans_are_not_skipped(self):
        with patch.object(rb, "KEYWORD_ONLY_PATTERNS", [re.compile("^extensions$")]):
            result = self.builder.build()
            self.assertEqual(result["stats"]["shards_reused"], 0)
            self.f.assert_full_render(result)
            self.assertIn("^extensions$", json.loads((self.f.out / "manifest.json").read_bytes())
                          ["sanitization"]["flagged_keyword_only"])

    def test_clean_alternate_policy_does_not_seed_default_reuse(self):
        with patch.object(rb, "HIGH_RISK_SECRET_PATTERNS", [re.compile("NeverPresentInFixture")]):
            alternate = self.builder.build()
            self.f.assert_full_render(alternate)
        restored = self.builder.build()
        self.assertEqual(restored["stats"]["shards_reused"], 0)
        self.f.assert_full_render(restored)
        self.assertEqual(self.builder.build()["stats"]["shards_reused"], 2)

    def test_field_policy_change_invalidates_entry_and_disk_caches(self):
        with patch.dict(rb.READMODEL_FIELD_POLICY["MEMORY"], claim="OMIT"):
            result = self.builder.build()
            self.f.assert_full_render(result)
            path, = self.f.out.rglob("memories/shard-*.json")
            self.assertNotIn("claim", json.loads(path.read_bytes())["entries"][0]["fields"])
        self.f.assert_full_render(self.builder.build())

    def test_sensitivity_policy_change_updates_prior_generation(self):
        with patch.object(rb, "SENSITIVITY_BLOCKED", rb.SENSITIVITY_BLOCKED + ("PUBLIC",)):
            result = self.builder.build()
            self.assertIn(self.f.first, [x["entity_id"] for x in result["blocked_entities"]])
            self.f.assert_full_render(result)
