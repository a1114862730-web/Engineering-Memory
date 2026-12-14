"""A global provenance lookup may be shared only inside one verification."""
from contextlib import closing
import tempfile
import unittest
from unittest.mock import patch

from ingestion.envelope import build_envelope
from ingestion.normalizer import Normalizer
from runtime.engine import JournalEngine
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.sqlite_projection import SQLiteProjection
from test_public_storage import append_room


class GlobalMembership(unittest.TestCase):
    def test_global_scope_lookup_once_per_pinned_scan_even_without_global_room(self):
        for present in (False, True):
            with self.subTest(present=present):
                self.check_scope(present)

    def check_scope(self, present):
        root = self.enterContext(tempfile.TemporaryDirectory())
        db = self.enterContext(closing(SQLiteProjection(root)))
        with closing(JournalEngine(root)) as engine:
            engine.open()
            room = append_room(engine, 1, "project:sample")["payload"]["entity"]
            expected = "GLOBAL"
            if present:
                expected = "ROOM-" + "2"*26
                other = dict(room, room_id=expected, room_type="GLOBAL")
                del other["project_id"]
                engine.append_event(event_id="EVT-"+"2"*26, event_type="ENTITY_CREATED",
                                    producer="INGESTOR", payload=dict(entity_type="ROOM",
                                    entity_id=expected, entity=other))
            for i in range(3, 10):
                env = build_envelope(f"sample {i}".encode(), f"fixture://test/{i}", "TEST_RESULT",
                                     room["room_id"], "INGESTOR", "local-file-adapter-v1", "1", "r.txt")
                result = Normalizer().normalize(env, room, claim_text="test", sensitivity_class="PUBLIC")
                prov, = [e for kind, e in result.candidates if kind == "PROVENANCE"]
                prov["room_scope"] = "GLOBAL"
                prov.pop("entity_digest", None)
                key = prov["provenance_id"]
                engine.append_event(event_id="EVT-%026d" % i, event_type="ENTITY_CREATED",
                                    producer="INGESTOR", payload=dict(entity_type="PROVENANCE",
                                    entity_id=key, entity=prov))
            db.rebuild(engine.journal.events, engine.create_checkpoint())
        index = self.enterContext(closing(Fts5DiscoveryIndex(root, db)))
        index.rebuild()
        self.assertEqual(index._conn.execute("SELECT room_scope FROM search_documents WHERE entity_id=?",
                                             (key,)).fetchone()[0], expected)
        with patch.object(index, "_global_room_id", wraps=index._global_room_id) as lookups:
            self.assertEqual(index.verify(), (True, []))
            self.assertEqual(lookups.call_count, 1)
            index._conn.execute("UPDATE search_document_rooms SET room_id=? WHERE entity_id=?",
                                (room["room_id"], key))
            self.assertFalse(index.verify()[0])
            self.assertEqual(lookups.call_count, 2)
