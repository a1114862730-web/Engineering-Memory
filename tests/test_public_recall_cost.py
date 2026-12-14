"""Candidate selection must preserve visibility, ranking, and evidence."""
from contextlib import closing
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import test_public_typed_reads as typed
from runtime import sqlite_projection as projection
from runtime.fts5_discovery import Fts5DiscoveryIndex

if sys.flags.isolated:
    from console_runtime import recall
    from console_runtime.orchestrator import OrchestratorGateway
else:
    with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "console"), *sys.path]):
        from console_runtime import recall
        from console_runtime.orchestrator import OrchestratorGateway


class FullScan:
    """Keep the public read interface used by in-memory graph adapters."""

    def __init__(self):
        base = dict(room_id="A", sensitivity_class="PUBLIC", status="ACTIVE", claim_domain="POLICY")
        self.rows = {
            "MEMORY": [
                dict(base, memory_id="m0", memory_type="POLICY", authority_scope="GLOBAL",
                     provenance_refs=["p999"]),
                dict(base, memory_id="m1", memory_type="POLICY", freshness_status="STALE",
                     provenance_refs=["p4", "p3"]),
                dict(base, memory_id="m2", status="ARCHIVED", provenance_refs=["p4"]),
                dict(base, memory_id="m3", status="SUPERSEDED"),
                dict(base, memory_id="m4", freshness_status="STALE"),
                dict(base, memory_id="m5", room_id="B", memory_type="POLICY", status="ARCHIVED"),
                dict(base, memory_id="m6", claim="ENGINEERING_FACT_RECEIPT_V1\nobservation_target=demo"),
                dict(base, memory_id="m7", room_id="B", memory_type="POLICY"),
                dict(base, memory_id="m8"),
            ],
            "PROVENANCE": [
                dict(provenance_id="p999", authority_level="AUTHORITATIVE_RULING", claim_domain="POLICY",
                     source_ref="agent-report://ACTOR/report", source_type="AGENT_REPORT",
                     verification_status="VERIFIED", room_scope="A"),
                dict(provenance_id="p002", room_scope="B", source_ref="target"),
                dict(provenance_id="p001", room_scope="A", notes="TARGET", source_revision="v1"),
                *[dict(provenance_id="p%03d" % i, room_scope="A") for i in range(500, 2, -1)],
            ],
            "RELATION": [
                dict(relation_id="r", status="ACTIVE", relation_type="SUPERSEDES",
                     from_entity_id="m6", to_entity_id="m4", provenance_refs=["p4"]),
                dict(relation_id="s", status="ACTIVE", relation_type="SUPERSEDES",
                     from_entity_id="m6", to_entity_id="m8"),
                dict(relation_id="other", status="ACTIVE", relation_type="RELATES_TO",
                     from_entity_id="m5", to_entity_id="m1"),
            ],
        }

    def get_entity(self, eid):
        return next((v for rows in self.rows.values() for v in rows
                     if recall.RecallEngine._entity_id_of(v) == eid), None)

    def entities_by_type(self, kind):
        return self.rows.get(kind, [])


class Narrow(FullScan):
    def entities_by_type(self, kind):
        if kind in ("MEMORY", "PROVENANCE"):
            raise AssertionError("unexpected full typed copy: " + kind)
        return super().entities_by_type(kind)

    def memory_candidates(self, *, policy=False, statuses=(), superseded_ids=()):
        if policy:
            return [m for m in self.rows["MEMORY"] if m.get("memory_type") == "POLICY"]
        return [m for m in self.rows["MEMORY"] if m["status"] in statuses
                or m.get("freshness_status") == "STALE" or m["memory_id"] in superseded_ids]

    def iter_fields(self, kind, fields):
        return ({k: v[k] for k in fields if k in v} for v in self.rows[kind])


class PublicRecallCost(unittest.TestCase):
    def test_policy_stale_superseded_and_room_boundaries(self):
        engine = recall.RecallEngine(".")
        def select(canon):
            old = engine._superseded_ids(canon)
            bootstrap = engine._l1_bootstrap(canon, "project:x", ["A"], old)
            history = engine._l3_history(canon, ["A"], bootstrap, {}, old)
            return bootstrap, history
        bootstrap, history = select(Narrow())
        self.assertEqual((bootstrap, history), select(FullScan()))
        self.assertEqual([m["memory_id"] for m in bootstrap["hard_invariants"]], ["m0"])
        self.assertEqual([m["memory_id"] for m in history["stale"]], ["m1"])
        self.assertEqual([m["memory_id"] for m in history["superseded"]], ["m2", "m3", "m4", "m8"])
        self.assertEqual([r["relation_id"] for r in history["relations"]], ["r", "s"])
        self.assertEqual(history["provenance_ids"], ["p3", "p4"])

    def test_filtered_history_and_catalog_only_read_headers(self):
        self.assertEqual(recall._history_ids(Narrow(), ["A"], {"target": "demo"}), {"m6"})
        catalog = OrchestratorGateway._history_catalog
        self.assertEqual(catalog(None, Narrow(), ["A"]), catalog(None, FullScan(), ["A"]))

    def test_provenance_priority_order_and_budget(self):
        engine = recall.RecallEngine(".")
        pack = {"included": {"memories": [{"entity_id": "m0"}]}}
        with patch.object(engine, "_render_provenance_item", wraps=engine._render_provenance_item) as render:
            items = engine._provenance_search(Narrow(), {"query": "target", "budget": 1500}, ["A"], pack)
            self.assertLessEqual(render.call_count, len(items) + 1)
        self.assertEqual([p["provenance_id"] for p in items[:4]], ["p999", "p001", "p003", "p004"])
        self.assertEqual(items[0]["submitter"], "ACTOR")
        self.assertEqual(items[1]["why_recalled"], "query_match")
        size = len(str(items[0]))
        for budget in (size-1, size, 1500):
            expected = items[:1] if budget == size else (items if budget == 1500 else [])
            for canon in (FullScan(), Narrow()):
                self.assertEqual(engine._provenance_search(
                    canon, {"query": "target", "budget": budget}, ["A"], pack), expected)

    def test_real_pinned_projection_answers_without_whole_memory_copy(self):
        fixture = typed.PublicTypedReads()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with closing(projection.SQLiteProjection(fixture.root)) as db, \
                closing(Fts5DiscoveryIndex(fixture.root, db)) as index:
            index.rebuild()
        engine = recall.RecallEngine(fixture.root)
        self.enterContext(patch.object(recall, "now_iso", return_value="2026-01-01T00:00:00Z"))

        def packs():
            return [engine.recall(dict(project_id="project:sample", query="typed read",
                                       intent=intent, include_provenance=True))
                    for intent in ("CURRENT_CONTEXT", "HISTORY", "WHY", "PROVENANCE")]

        with patch.object(recall.CanonicalSession, "memory_candidates", None), \
                patch.object(recall.CanonicalSession, "iter_fields", None):
            expected = packs()
        self.assertTrue(expected[0]["included"]["memories"])
        self.assertEqual(expected[-1]["provenance"][0]["source_ref"], "fixture://read")
        original = recall.CanonicalSession.entities_by_type

        def restricted(session, kind):
            self.assertNotIn(kind, ("MEMORY", "PROVENANCE"))
            return original(session, kind)

        with patch.object(projection, "_proj_cache_min_entities", 1), \
                patch.object(projection, "_proj_verified_cache", {}), \
                patch.object(recall.CanonicalSession, "entities_by_type", restricted):
            self.assertEqual(packs(), expected)
            with recall.CanonicalSession(fixture.root) as canon:
                canon.require_current_projection()
                rooms = [r["room_id"] for r in canon.rooms() if r["project_id"] == "project:sample"]
                self.assertEqual(len(recall._history_ids(canon, rooms, {})), 1)
