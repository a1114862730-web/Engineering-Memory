"""A self-consistent output directory does not prove who rendered its shards."""
from collections import OrderedDict
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from runtime import readmodel_v2_sharded as v2
from runtime.jcs import canonical_json, jcs_sha256_hex
import test_public_readmodel_cost as fixtures


def _write_document(path, document):
    data = (canonical_json(document) + "\n").encode("utf-8")
    path.write_bytes(data)
    return sha256(data).hexdigest()


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReadModelCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.builder = self.f.builder
        self.out = self.f.out
        self.manifest = self.out / "manifest.json"
        self.before = json.loads(self.manifest.read_bytes())
        self.builder.as_of = self.before["as_of"]
        self.memory, = (p for p in self.before["files"] if "/memories/shard-" in p)

    def test_rewritten_shard_index_and_manifest_cannot_supply_a_claim(self):
        index, = (p for p in self.before["files"] if p.endswith("/memories/index.json"))
        original = {p: (self.out / p).read_bytes() for p in (self.memory, index)}
        altered = json.loads(self.manifest.read_bytes())
        shard = json.loads(original[self.memory])
        shard["entries"][0]["fields"]["claim"] = "Fact 9"
        digest = _write_document(self.out / self.memory, shard)
        self.assertNotEqual(digest, self.before["files"][self.memory])
        altered["files"][self.memory] = digest
        inventory = json.loads(original[index])
        item, = inventory["shards"]
        self.assertEqual(item["path"], self.memory)
        item["sha256"] = digest
        altered["files"][index] = _write_document(self.out / index, inventory)
        altered["shard_fingerprints"][index] = altered["files"][index]
        altered["output_digest"] = jcs_sha256_hex({"files": altered["files"]})
        self.assertEqual(altered["shard_fingerprints"][self.memory],
                         self.before["shard_fingerprints"][self.memory])
        _write_document(self.manifest, altered)

        with patch.object(self.builder, "_shard_text", wraps=self.builder._shard_text) as render:
            result = self.builder.build(commit=True)
        self.assertIn("MEMORY", [call.args[1] for call in render.call_args_list])
        for path, data in original.items():
            self.assertEqual((self.out / path).read_bytes(), data, path)
        self.assertEqual(result["output_digest"], self.before["output_digest"])
        self.f.assert_full_render(result)

    def test_erasing_only_the_audit_cannot_hide_a_blocked_entity(self):
        self.f.writer.apply_event(self.f.memory(4, "CONFIDENTIAL"))
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        expected = self.builder.build()
        self.assertEqual(expected["blocked_entities"],
                         [{"entity_id": "MEM-" + "4".zfill(26), "reason": "sensitivity_redacted"}])
        altered = json.loads(self.manifest.read_bytes())
        altered["sanitization"]["blocked_entities"] = []
        _write_document(self.manifest, altered)
        result = self.builder.build()
        self.assertEqual(result["output_digest"], expected["output_digest"])
        self.assertEqual(result["blocked_entities"], expected["blocked_entities"])
        self.f.assert_full_render(result)

    def test_relabelled_input_cannot_keep_obsolete_reverse_references(self):
        self.f.writer.apply_event(self.f.memory(4))
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        current = self.builder.build(commit=False)["manifest"]
        path, = (p for p in self.before["files"] if "/provenance/shard-" in p)
        altered = json.loads(self.manifest.read_bytes())
        self.assertNotEqual(altered["shard_fingerprints"][path], current["shard_fingerprints"][path])
        # The old output bytes and output_digest remain valid as an inventory.
        altered["shard_fingerprints"][path] = current["shard_fingerprints"][path]
        _write_document(self.manifest, altered)
        result = self.builder.build()
        self.assertEqual(result["files"][path], current["files"][path])
        self.f.assert_full_render(result)

    def assert_cold_then_warm(self):
        cold = self.builder.build(commit=True)
        self.assertEqual(cold["stats"]["shards_rebuilt"], 2)
        self.assertEqual(cold["stats"]["shards_reused"], 0)
        self.f.assert_full_render(cold)
        warm = self.builder.build(commit=True)
        self.assertEqual(warm["stats"]["shards_reused"], 2)
        self.assertEqual(warm["stats"]["shards_rebuilt"], 0)
        self.f.assert_full_render(warm)

    def test_missing_publication_requires_a_fresh_render_once(self):
        with patch.object(v2, "_PUBLICATIONS", OrderedDict(), create=True):
            self.assert_cold_then_warm()

    def test_preview_cannot_authorize_the_matching_directory(self):
        with patch.object(v2, "_PUBLICATIONS", OrderedDict(), create=True) as publications, \
                patch.object(v2, "_now_iso", return_value=self.before["generated_at"]):
            preview = self.builder.build(commit=False)
            self.assertEqual(preview["manifest"], self.before)
            self.assertFalse(publications)
            self.assert_cold_then_warm()

    def test_failed_swap_cannot_authorize_the_rolled_back_directory(self):
        original = self.manifest.read_bytes()
        rename = self.builder._rename_directory

        def fail_install(source, target):
            if ".tmp-" in str(source):
                raise OSError("synthetic install failure")
            rename(source, target)

        with patch.object(v2, "_PUBLICATIONS", OrderedDict(), create=True) as publications, \
                patch.object(v2, "_now_iso", return_value=self.before["generated_at"]):
            with patch.object(self.builder, "_rename_directory", side_effect=fail_install):
                with self.assertRaisesRegex(OSError, "synthetic install failure"):
                    self.builder.build()
            self.assertEqual(self.manifest.read_bytes(), original)
            self.assertFalse(publications)
            self.assert_cold_then_warm()

    def test_returned_inventory_and_audit_cannot_change_the_publication(self):
        result = self.builder.build()
        result["files"][self.memory] = "0" * 64
        result["blocked_entities"].append({"entity_id": self.f.first, "reason": "fixture"})
        again = self.builder.build()
        self.assertEqual(again["stats"]["shards_reused"], 2)
        self.assertEqual(again["files"], self.before["files"])
        self.assertEqual(again["blocked_entities"], [])
        self.f.assert_full_render(again)
