"""Incremental read models must agree with a full, detached projection render."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from runtime import readmodel_builder, sqlite_projection
from runtime.engine import JournalEngine
from runtime.readmodel_builder import BuildInvalidError, BuildNotPublishableError
from runtime.readmodel_v2_sharded import ReadModelBuilderV2, shard_bucket_for_entity
from runtime.sqlite_projection import SQLiteProjection
from test_public_storage import append_room


class ReadModelCostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.root / "generated"
        self.enterContext(patch.object(sqlite_projection, "_proj_verified_cache", {}))
        self.enterContext(patch.object(sqlite_projection, "_proj_cache_min_entities", 1))
        self.enterContext(patch.object(readmodel_builder, "_ENTITY_ENTRY_CACHE", {}))
        self.engine = self.enterContext(closing(JournalEngine(self.root)))
        self.engine.open()
        append_room(self.engine)
        self.prov = "PROV-" + "2".zfill(26)
        self.room = "ROOM-" + "1".zfill(26)
        self.append("PROVENANCE", 2, {
            "room_scope": self.room, "claim_domain": "RUNTIME",
            "verification_status": "SYNTHETIC", "authority_level": "SYNTHETIC",
            "captured_at": "2026-01-01T00:00:00Z", "source_type": "SYNTHETIC_FIXTURE",
            "source_ref": "fixture://example", "content_hash": "b" * 64,
        })
        self.first = "MEM-" + "3".zfill(26)
        self.memory(3)
        cp = self.engine.create_checkpoint()
        with closing(SQLiteProjection(self.root)) as db:
            db.rebuild(self.engine.journal.events, cp)
        with closing(SQLiteProjection(self.root, read_only=True)) as reader:
            self.assertTrue(reader.verify(cp)[0])
        self.writer = self.enterContext(closing(SQLiteProjection(self.root)))
        self.writer.open()
        self.assertIsNotNone(self.writer._rw_cached_snap)
        self.builder = ReadModelBuilderV2(self.writer, self.out)
        self.builder.build()

    def append(self, kind, n, fields):
        ulid = str(n).zfill(26)
        eid = ("PROV-" if kind == "PROVENANCE" else "MEM-") + ulid
        return self.engine.append_event(
            event_id="EVT-" + ulid, event_type="ENTITY_CREATED", producer="INGESTOR",
            recorded_at="2026-01-01T00:00:00Z",
            payload={"entity_type": kind, "entity_id": eid, "entity": {
                kind.lower() + "_id": eid, "schema_version": "0.1", "extensions": {}, **fields,
            }},
        )

    def memory(self, n, sensitivity="PUBLIC"):
        return self.append("MEMORY", n, {
            "room_id": self.room, "memory_type": "FACT", "status": "ACTIVE",
            "created_at": "2026-01-01T00:00:00Z", "freshness_status": "UNKNOWN",
            "authority_scope": "ROOM", "promotion_state": "LOCAL", "confidence": "MEDIUM",
            "sensitivity_class": sensitivity, "topics": ["test"], "claim": "Fact %d" % n,
            "provenance_refs": [self.prov],
            "valid_from": None, "valid_to": None, "observed_at": None, "last_verified_at": None,
            "stale_since": None, "summary": None, "derived_from": [], "related_entities": [],
        })

    def assert_full_render(self, result):
        with patch.object(self.writer, "_rw_cached_snap", None), \
                patch.object(readmodel_builder, "_ENTITY_ENTRY_CACHE", {}):
            expected = self.builder.build(commit=False)
        self.assertEqual(result["files"], expected["manifest"]["files"])
        current = json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))
        for key in ("shard_fingerprints", "output_digest", "source_checkpoint_digest",
                    "source_state_digest", "canonical_revision", "sanitization"):
            self.assertEqual(current[key], expected["manifest"][key])
        for name, content in expected["files"].items():
            if name != "manifest.json":
                self.assertEqual((self.out / name).read_bytes(), content.encode("utf-8"))

    def test_only_changed_shards_and_reverse_provenance_are_materialized(self):
        n = next(n for n in range(4, 100)
                 if shard_bucket_for_entity("MEM-" + str(n).zfill(26))
                 != shard_bucket_for_entity(self.first))
        event = self.memory(n)
        cp = self.engine.create_checkpoint()
        self.writer.apply_event(event)
        self.writer.bind_checkpoint(cp)
        before = self.writer.entities_parsed()
        with patch.object(self.writer, "entities_parsed", side_effect=AssertionError("full copy")):
            result = self.builder.build()
        self.assertEqual(result["stats"]["shards_reused"], 1)
        self.assertEqual(result["stats"]["shards_rebuilt"], 2)
        self.assertEqual(self.writer.entities_parsed(), before)
        self.assert_full_render(result)

    def test_entry_cache_cannot_mutate_projection(self):
        entry, _ = next(item for item in readmodel_builder._ENTITY_ENTRY_CACHE.values()
                        if item[0]["entity_id"] == self.first)
        entry["fields"]["topics"].append("isolated")
        self.assertEqual(self.writer._rw_cached_snap["parsed_by_id"][self.first][2]["topics"], ["test"])

    def test_blocked_entities_are_preserved_across_rebuilds(self):
        event = self.memory(4, "CONFIDENTIAL")
        self.writer.apply_event(event)
        self.writer.bind_checkpoint(self.engine.create_checkpoint())
        blocked = self.builder.build()["blocked_entities"]
        self.assertEqual(blocked, [{"entity_id": "MEM-" + "4".zfill(26), "reason": "sensitivity_redacted"}])
        result = self.builder.build()
        self.assertEqual(result["blocked_entities"], blocked)
        self.assert_full_render(result)

    def test_cold_projection_keeps_detached_reader(self):
        with patch.object(self.writer, "_rw_cached_snap", None), \
                patch.object(self.writer, "entities_parsed", wraps=self.writer.entities_parsed) as copied:
            result = self.builder.build()
        copied.assert_called_once_with()
        self.assert_full_render(result)

    def test_changed_after_verification_cannot_use_stale_generation(self):
        original = self.builder._assert_publishable

        def changed():
            original()
            self.writer._conn.execute("UPDATE projection_metadata SET updated_at = updated_at || 'x'")

        with patch.object(self.builder, "_assert_publishable", changed):
            with self.assertRaises(BuildNotPublishableError):
                self.builder.build()

    def test_recheck_after_staging_preserves_old_generation(self):
        old = (self.out / "manifest.json").read_bytes()
        from runtime import readmodel_v2_sharded as module
        sha = module._sha256_file

        def changed(path):
            if ".tmp-" in str(path):
                with closing(sqlite3.connect(self.writer.db_path, isolation_level=None)) as conn:
                    conn.execute("UPDATE projection_metadata SET updated_at = updated_at || 'x'")
            return sha(path)

        with patch.object(module, "_sha256_file", changed):
            with self.assertRaises(BuildNotPublishableError):
                self.builder.build()
        self.assertEqual((self.out / "manifest.json").read_bytes(), old)
        self.assertFalse(list(self.root.glob("generated.tmp-*")))

    def test_untrusted_manifest_or_shard_cannot_supply_new_content(self):
        manifest = self.out / "manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        shard = next(p for p in data["files"] if "/memories/shard-" in p)
        (self.out / shard).write_bytes(b"wrong")
        data["files"][shard] = readmodel_builder._sha256_text("wrong")
        manifest.write_text(json.dumps(data), encoding="utf-8")
        self.assert_full_render(self.builder.build())

    def test_raw_dump_in_dirty_file_detected_even_for_reused_entity(self):
        original = self.builder._frontdoor_readme
        dump = self.writer._rw_cached_snap["parsed_by_id"][self.first][5]
        with patch.object(self.builder, "_frontdoor_readme",
                          side_effect=lambda snapshot: original(snapshot) + dump):
            with self.assertRaisesRegex(BuildInvalidError, "canonical_json dump"):
                self.builder.build()
