"""Independent histories may assign the same relation ID to different endpoints."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runtime import readmodel_builder as rb
from runtime.engine import JournalEngine
from runtime.readmodel_v2_sharded import ReadModelBuilderV2
from runtime.sqlite_projection import SQLiteProjection
from test_public_storage import append_room


class ConflictCache(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(rb, "_ENTITY_ENTRY_CACHE", {}))

    def render(self, partner, *, reverse=False, status="ACTIVE", kind="MEMORY",
               edge_status="ACTIVE", date="2026-01-02"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        now = "2026-01-01T00:00:00Z"
        source = "PROV-" + "2".zfill(26)
        prefix = "MEM-" if kind == "MEMORY" else "DEC-"
        key = prefix + "3".zfill(26)
        other = prefix + str(partner).zfill(26)

        def create(n, entity_type, eid, **fields):
            fields.update({entity_type.lower() + "_id": eid, "schema_version": "0.1", "extensions": {}})
            engine.append_event(event_id="EVT-%026d" % n, event_type="ENTITY_CREATED",
                                producer="INGESTOR", recorded_at=now,
                                payload=dict(entity_type=entity_type, entity_id=eid, entity=fields))

        with closing(JournalEngine(root)) as engine, closing(SQLiteProjection(root)) as db:
            engine.open()
            room = append_room(engine)["payload"]["entity"]["room_id"]
            create(2, "PROVENANCE", source, room_scope=room, claim_domain="RUNTIME",
                   verification_status="SYNTHETIC", authority_level="SYNTHETIC",
                   captured_at=now, source_type="SYNTHETIC_FIXTURE",
                   source_ref="fixture://example", content_hash="b" * 64)
            for n, eid in ((3, key), (partner, other)):
                if kind == "MEMORY":
                    create(n, kind, eid, room_id=room, memory_type="FACT", status=status,
                           created_at=now, freshness_status="FRESH", authority_scope="ROOM",
                           promotion_state="LOCAL", confidence="MEDIUM", sensitivity_class="PUBLIC",
                           topics=["test"], claim="Fact %d" % n, provenance_refs=[source],
                           valid_from=None, valid_to=None, observed_at=None, last_verified_at=now,
                           stale_since=None, summary=None, derived_from=[], related_entities=[])
                else:
                    create(n, kind, eid, room_id=room, decision_status=status, title="Example",
                           decision="Option %d" % n, rationale="Fixture", evidence_refs=[source],
                           effective_from=now, effective_to=None, decided_at=now,
                           authority="USER:fixture", provenance_refs=[source])
            left, right = (other, key) if reverse else (key, other)
            create(6, "RELATION", "REL-" + "6".zfill(26), from_entity_type=kind, from_entity_id=left,
                   to_entity_type=kind, to_entity_id=right, relation_type="CONTRADICTS",
                   status=edge_status, provenance_refs=[source], created_at=now)
            checkpoint = engine.create_checkpoint()
            db.rebuild(engine.journal.events, checkpoint)
            self.assertTrue(db.verify(checkpoint)[0])
            out = root / "generated"
            builder = ReadModelBuilderV2(db, out)
            builder.as_of = date
            published = builder.build()
            self.assertEqual(published["stats"]["shards_reused"], 0)
            with patch.object(rb, "_ENTITY_ENTRY_CACHE", {}):
                reference = builder.build(commit=False)
            paths = [path.relative_to(out).as_posix() for path in out.rglob("shard-*.json")]

            def eligibility(read):
                entry, = (item for path in paths for item in json.loads(read(path))["entries"]
                          if item["entity_id"] == key)
                return entry["eligibility"]

            cold = eligibility(reference["files"].__getitem__)
            current = eligibility(lambda path: (out / path).read_bytes())
            self.assertEqual(cold["as_of"], date)
            if edge_status == "ACTIVE":
                expected = "DISPUTED" if status == "DISPUTED" else "CURRENT_RULING_NOT_COMPUTED"
                self.assertEqual(cold["status"], expected)
                self.assertEqual(cold["conflicting_with"], [other])
            else:
                self.assertEqual(cold["status"], "ELIGIBLE")
                self.assertNotIn("conflicting_with", cold)
            self.assertEqual(current, cold)
            self.assertEqual(published["files"], reference["manifest"]["files"])
            self.assertEqual(published["output_digest"], reference["manifest"]["output_digest"])

    def test_disputed_memory_changed_target(self):
        self.render(4, status="DISPUTED")
        self.render(5, status="DISPUTED")

    def test_fresh_memory_changed_source(self):
        self.render(4, reverse=True)
        self.render(5, reverse=True)

    def test_active_decision_changed_target(self):
        self.render(4, kind="DECISION")
        self.render(5, kind="DECISION")

    def test_inactive_edges_and_calendar_changes_do_not_reuse_old_eligibility(self):
        self.render(4)
        self.render(5, edge_status="SUSPENDED")
        self.render(5, date="2026-01-03")
