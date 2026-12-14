"""Already rendered derivatives must match the current projection byte for byte."""
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from runtime.jcs import canonical_json, jcs_sha256_hex
import test_public_readmodel_cost as fixtures


class DerivativeReuseTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReadModelCostTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.out = self.f.out
        self.manifest = self.out / "manifest.json"
        self.before = json.loads(self.manifest.read_bytes())
        self.f.builder.as_of = self.before["as_of"]
        room, = json.loads((self.out / "catalog/catalog.json").read_bytes())["rooms"]
        self.memory = room["shard_indexes"]["MEMORY"]
        self.provenance = room["shard_indexes"]["PROVENANCE"]
        self.readme = room["detail_pointer"] + "README.md"
        self.knowledge = "catalog/knowledge-map.jsonl"
        self.lineage = "catalog/lineage-index.md"
        self.paths = {self.memory, self.provenance, self.readme, self.knowledge, self.lineage}

    def build_and_check(self):
        builder = self.f.builder
        with patch.object(builder, "_commit_incremental", wraps=builder._commit_incremental) as commit:
            result = builder.build(commit=True)
        dirty, reused = commit.call_args.args[:2]
        self.assertTrue(set(dirty).isdisjoint(reused))
        self.f.assert_full_render(result)
        current = json.loads(self.manifest.read_bytes())
        self.assertEqual(current["files"], result["files"])
        self.assertEqual(current["output_digest"], result["output_digest"])
        self.assertEqual(current["output_digest"], jcs_sha256_hex({"files": current["files"]}))
        for path in self.paths:
            self.assertEqual(current["files"][path], current["shard_fingerprints"][path])
        return current, self.paths.intersection(reused)

    def check_recovery(self, changed):
        altered = json.loads(self.manifest.read_bytes())
        originals = {}
        for path in changed:
            target = self.out / path
            originals[path] = target.read_bytes()
            if path.endswith("/index.json"):
                doc = json.loads(originals[path])
                doc["entity_count"] += 1
                content = (canonical_json(doc) + "\n").encode()
            elif path == self.knowledge:
                content = b'{"relation_id":"synthetic-extra"}\n'
            else:
                content = originals[path] + b"\nUnexpected synthetic text\n"
            target.write_bytes(content)
            altered["files"][path] = sha256(content).hexdigest()
        # Keep the input fingerprints intact while making the inventory self-consistent.
        altered["output_digest"] = jcs_sha256_hex({"files": altered["files"]})
        self.assertNotEqual(altered["output_digest"], self.before["output_digest"])
        self.manifest.write_bytes((canonical_json(altered) + "\n").encode())

        current, reused = self.build_and_check()
        self.assertTrue(changed.isdisjoint(reused))
        for path, content in originals.items():
            self.assertEqual((self.out / path).read_bytes(), content, path)
        for key, value in self.before.items():
            if key != "generated_at":
                self.assertEqual(current[key], value, key)

    def test_recover_room_index(self):
        self.check_recovery({self.memory})

    def test_recover_room_readme(self):
        self.check_recovery({self.readme})

    def test_recover_empty_knowledge_map(self):
        self.assertEqual((self.out / self.knowledge).read_bytes(), b"")
        self.check_recovery({self.knowledge})

    def test_recover_lineage(self):
        self.check_recovery({self.lineage})

    def test_recover_both_indexes_and_catalog_derivatives_together(self):
        self.check_recovery(self.paths)

    def test_reuse_all_unchanged_derivatives(self):
        current, reused = self.build_and_check()
        self.assertEqual(reused, self.paths)
        self.assertEqual(current["files"], self.before["files"])

    def test_new_memory_updates_both_indexes_and_lineage(self):
        event = self.f.memory(4)
        self.f.writer.apply_event(event)
        self.f.writer.bind_checkpoint(self.f.engine.create_checkpoint())
        current, reused = self.build_and_check()
        self.assertEqual(reused, {self.readme, self.knowledge})
        changed = {path for path in self.paths if current["files"][path] != self.before["files"][path]}
        self.assertEqual(changed, {self.memory, self.provenance, self.lineage})

    def test_rewritten_shard_and_inventory_disagree_with_room_index(self):
        path, = self.out.rglob("memories/shard-*.json")
        key = path.relative_to(self.out).as_posix()
        original = path.read_bytes()
        before = json.loads(self.manifest.read_bytes())
        data = json.loads(original)
        data["entries"][0]["fields"]["claim"] = "synthetic wrong fact"
        updated = (canonical_json(data) + "\n").encode()
        path.write_bytes(updated)
        before["files"][key] = sha256(updated).hexdigest()
        before["output_digest"] = jcs_sha256_hex({"files": before["files"]})
        self.manifest.write_bytes(canonical_json(before).encode())
        self.build_and_check()
        self.assertEqual(path.read_bytes(), original)
