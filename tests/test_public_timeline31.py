"""Timeline contract over disposable receipts with simulated pre-existing relations."""
import asyncio
from contextlib import closing
import json
import sys
import unittest
from unittest.mock import patch

import test_public_journey as journey
import test_public_receipt_reconciliation as fixture
from runtime.engine import JournalEngine
from runtime.sqlite_projection import SQLiteProjection
from runtime.fts5_discovery import Fts5DiscoveryIndex


TARGET = "海棠仓同步"
NOTES = [
    "旧默认按文件名去重，适用于全部柜台。",
    "同名附件被误合并，试点改用内容摘要。",
    "重复凭单会共用相同内容，改用站号与凭单号。",
    "旧站重装会重用凭单号，增加批次号才可导入。",
    "发现批次号可能缺失，暂缺的记录暂停交人工。",
    "离线站例外提议，缺批次时允许以导出日期替代。",
    "跨时区复验 H7 否决日期替代。缺批次改用人工复核。",
    "仅北岸沙箱可试验纸质批号，正式站仍须人工复核。",
    "南站的试验单声称日期替代可行，未给出时区条件。",
    "H8 撤销南站试验单的依据，发现它重复使用同一时区。",
    "海棠仓同步演示培训使用文件名去重，不能用于生产。",
]


def observation(base, n):
    return dict(base, task_id=f"TASK-H{n}", submission_key=f"timeline-record-{n}",
                facts=[{"fact": "合成复核"}], decisions=[{"decision": NOTES[n]}],
                evidence=[{"source": f"H-{n}"}],
                extensions={"observation": {
                    "target": TARGET if n != 10 else TARGET + "培训",
                    "observed_at": f"2026-04-{n+1:02d}T07:30:00Z", "target_revision": None}})


async def seed(client, base):
    refs = {}
    for n in (6, 2, 1, 0, 7, 8, 9, 4, 5, 3, 10):
        saved = await journey.call(client, journey.SUBMIT, receipt=observation(base, n))
        assert saved.get("canonical_effect") == "CANONICAL_COMMITTED"
        body = await journey.call(client, "emh_inspect", kind="exact_lookup",
                                  identifier=saved["receipt_id"])
        refs[n] = body["result"]["target"]["canonical_refs"]
    return refs


def fixture_relations(root, refs):
    """Populate only a test journal while offline. Standalone MCP cannot approve relations."""
    links = [("SUPERSEDES", i, i-1) for i in range(1, 7)]
    links.extend([("SUPERSEDES", 7, 4), ("CONTRADICTS", 8, 6), ("INVALIDATES", 9, 8)])
    with closing(JournalEngine(root)) as engine, closing(SQLiteProjection(root)) as db:
        engine.open()
        for i, (kind, left, right) in enumerate(links, 1):
            rid = "REL-%026d" % (700+i)
            row = dict(relation_id=rid, relation_type=kind, status="ACTIVE",
                       from_entity_id=refs[left]["memory_id"], to_entity_id=refs[right]["memory_id"],
                       from_entity_type="MEMORY", to_entity_type="MEMORY",
                       provenance_refs=[refs[left]["provenance_id"]], schema_version="0.1",
                       created_at="2026-04-20T00:00:00Z", extensions={})
            engine.append_event(event_id="EVT-%026d" % (700+i), actor="fixture:relations",
                                event_type="ENTITY_CREATED", producer="INGESTOR",
                                payload=dict(entity_type="RELATION", entity_id=rid, entity=row))
        checkpoint = engine.create_checkpoint()
        db.rebuild(engine.journal.events, checkpoint)
        assert db.verify(checkpoint)[0]
        with closing(Fts5DiscoveryIndex(root, db)) as fts:
            fts.rebuild()


async def timeline(client, **kw):
    return await journey.call(client, "emh_inspect", kind="epistemic", section="timeline", **kw)


class Timeline(unittest.TestCase):
    setUp = fixture.ReceiptReconciliationTests.setUp
    app = fixture.ReceiptReconciliationTests.app

    def test_chain(self):
        async def exercise():
            async with fixture.client_for(self.app(), self.token) as client:
                refs = await seed(client, self.receipt)
            fixture_relations(self.roots.canonical_root, refs)
            async with fixture.client_for(self.app(), self.token) as client:
                old = await journey.call(client, "emh_inspect", kind="epistemic",
                                         history_filter={"target": TARGET})
                compact = old["result"]["decision_history"]
                print("Legacy", len(compact["notes"]), compact["gaps"], flush=True)
                self.assertIn("MORE_MATCHES", compact["gaps"])
                result = await timeline(client, history_filter={"target": TARGET})
                self.assertEqual(result["status"], "EVIDENCE_GAP", result["result"].get("error_code"))
                seen, links = [], []
                first = result["result"]
                cursor = first["next_cursor"]
                self.assertTrue(cursor)
                for _ in range(6):
                    page = result["result"]
                    self.assertEqual(result["status"], "EVIDENCE_GAP")
                    self.assertEqual(page["offset"], len(seen) + len(links))
                    self.assertEqual(page["matched_count"], 10)
                    self.assertFalse(page["auto_winner_selected"])
                    self.assertEqual(page["action_permission"], "NONE")
                    self.assertIn("CONFLICT_OR_INVALIDATION", page["gaps"])
                    self.assertIn("BRANCH", page["gaps"])
                    self.assertNotIn(refs[10]["memory_id"], str(page))
                    seen.extend(m["memory_id"] for m in page["memories"])
                    links.extend(page["relations"])
                    if page["page_set_complete"]:
                        self.assertIsNone(page["next_cursor"])
                        break
                    result = await timeline(client, history_filter={"target": TARGET},
                                            cursor=page["next_cursor"])
                self.assertEqual(seen, [refs[i]["memory_id"] for i in range(10)])
                self.assertEqual(len(set(e["relation_id"] for e in links)), 9)
                self.assertEqual(len(links), 9)
                self.assertFalse(any(e["relation_provenance_verified"] for e in links))
                self.assertEqual([(e["relation_type"], e["from_entity_id"], e["to_entity_id"])
                                  for e in links[-2:]],
                                 [("CONTRADICTS", seen[8], seen[6]), ("INVALIDATES", seen[9], seen[8])])
                self.assertEqual(links[0]["from_entity_id"], seen[1])
                self.assertEqual(links[0]["to_entity_id"], seen[0])
                anchor = await timeline(client, identifier=seen[0])
                self.assertEqual(anchor["result"]["memory_count"], 10)
                self.assertEqual(anchor["result"]["matched_count"], 1)
                timed = await timeline(client, history_filter={
                    "target": TARGET, "after": "2026-04-09T15:30:00+08:00",
                    "before": "2026-04-10T07:30:00Z"})
                self.assertEqual([m["memory_id"] for m in timed["result"]["memories"] if m["matched"]],
                                 [seen[8]])
                for change in (dict(cursor=cursor, identifier=seen[0]),
                               dict(history_filter={"target": TARGET}, cursor=cursor + "9"),
                               dict(history_filter={"target": TARGET}, limit=2, cursor=cursor),
                               dict(history_query=TARGET),
                               dict(history_filter={"target": TARGET}, identifier=seen[0]),
                               dict(history_filter={"target": "absent"}),
                               dict(identifier="MEM-" + "0" * 26),
                               dict(history_filter={"target": TARGET}, project_id="project:other")):
                    denied = await timeline(client, **change)
                    self.assertNotEqual(denied["status"], "OK")
                    self.assertNotIn("memories", denied["result"])
                fresh = dict(observation(self.receipt, 0), task_id="TASK-NEW", submission_key="new-generation")
                write = await journey.call(client, journey.SUBMIT, receipt=fresh)
                self.assertEqual(write.get("canonical_effect"), "CANONICAL_COMMITTED")
                changed = await timeline(client, history_filter={"target": TARGET}, cursor=cursor)
                self.assertEqual(changed["result"]["error_code"], "TIMELINE_RESTART_REQUIRED")
        asyncio.run(exercise())


class Graph:
    """Read adapter for extreme, cyclic or out-of-scope histories."""

    def __init__(self, count):
        self.ids = ["MEM-%026d" % i for i in range(count)]
        self.entities = {mid: dict(memory_id=mid, sensitivity_class="PUBLIC",
                                   status="ACTIVE", claim="legacy", room_id="G") for mid in self.ids}
        self.entities["prov"] = dict(room_scope="G", verification_status="UNVERIFIED")
        self.edges = []

    def add(self, new, old, kind="SUPERSEDES"):
        self.edges.append(dict(relation_type=kind, relation_id="REL-%026d" % len(self.edges),
                               status="ACTIVE", from_entity_id=self.ids[new], to_entity_id=self.ids[old],
                               provenance_refs=["prov"]))

    def get_entity(self, key):
        return self.entities.get(key)

    def entities_by_type(self, kind):
        if kind == "MEMORY":
            return [self.entities[k] for k in self.ids]
        return self.edges if kind == "RELATION" else []

    def canonical_revision(self):
        return "journal:" + "7" * 64

    def page(self, cursor=None, actor="actor"):
        from console_runtime.history_timeline import timeline
        return timeline(self, "project:demo", "G", actor, identifier=self.ids[0],
                        filters=None, cursor=cursor, limit=12)


class VisibleRelations(unittest.TestCase):
    def recall(self, graph):
        from console_runtime.recall import RecallEngine
        from console_runtime.epistemic import EpistemicIndex
        engine = RecallEngine(".")
        hits = [dict(candidates=[dict(entity_id=graph.ids[0], entity_type="MEMORY",
                                      rank=1, score=1, excerpt="old")])]
        req = dict(intent="CURRENT_CONTEXT", project_id="project:demo", query="old")
        index = EpistemicIndex(graph, allowed_rooms={"G", "B"})
        with patch.object(engine, "_fts_searches", return_value=hits):
            candidates = engine._l2_relevant(graph, req, ["B", "G"], index)["candidates"]
        return set(index.superseded_by_entity), set(candidates)

    def test_other_project_cannot_replace_visible_global_memory(self):
        graph = Graph(3)
        prior = graph.page()
        graph.add(1, 0)
        graph.add(2, 1)
        graph.entities[graph.ids[1]]["room_id"] = "A"
        self.assertEqual(self.recall(graph), (set(), {graph.ids[0]}))
        page = graph.page()
        self.assertEqual(page, prior)
        self.assertEqual(page["memory_count"], 1)
        self.assertNotIn(graph.ids[1], str(page))
        self.assertNotIn(graph.ids[2], str(page))

    def test_private_counterpart_and_other_room_provenance(self):
        graph = Graph(2)
        graph.add(1, 0)
        graph.entities[graph.ids[1]]["sensitivity_class"] = "CONFIDENTIAL"
        self.assertEqual(self.recall(graph), (set(), {graph.ids[0]}))
        graph.entities[graph.ids[1]]["sensitivity_class"] = "PUBLIC"
        graph.entities["prov"]["room_scope"] = "A"
        self.assertEqual(self.recall(graph), (set(), {graph.ids[0]}))
        self.assertEqual(graph.page()["relation_count"], 0)
        graph.edges[0]["provenance_refs"] = []
        self.assertEqual(self.recall(graph), (set(), {graph.ids[0]}))

    def test_dated_relation_and_suspended_edge(self):
        graph = Graph(3)
        graph.add(1, 0)
        graph.add(2, 1)
        graph.edges[0]["valid_to"] = "2025-03-01T12:00:00Z"
        graph.edges[1]["status"] = "SUSPENDED"
        page = graph.page()
        self.assertEqual(page["relations"][0]["valid_to"], graph.edges[0]["valid_to"])
        self.assertEqual(page["memory_count"], 2)
        self.assertNotIn(graph.ids[2], str(page))
        self.assertEqual(page["present_applicability"], "NEEDS_REVERIFY")

    def test_timeline_has_no_implicit_current_winner(self):
        graph = Graph(2)
        graph.add(1, 0, "INVALIDATES")
        for i, key in enumerate(graph.ids):
            graph.entities[key]["claim"] = (
                "ENGINEERING_FACT_RECEIPT_V1\nobservation_observed_at=2026-01-01T00:00:00Z")
        page = graph.page()
        self.assertEqual(page["relations"][0]["to_entity_id"], graph.ids[0])
        self.assertIn("CONFLICT_OR_INVALIDATION", page["gaps"])
        self.assertFalse(page["auto_winner_selected"])
        self.assertEqual(page["action_permission"], "NONE")

    def test_long_chain_and_cycle(self):
        graph = Graph(25)
        for i in range(1, 25):
            graph.add(i, i-1)
        old, candidates = self.recall(graph)
        self.assertEqual(candidates-old, {graph.ids[-1]})
        graph.add(0, 24)
        self.assertIn("CYCLE", graph.page()["gaps"])
        self.assertIn("UNDATED", graph.page()["gaps"])
        old, candidates = self.recall(graph)
        self.assertEqual(candidates-old, set())

    def test_more_than_256_contradictions_and_actor_bound_cursor(self):
        from console_runtime.gateway_contracts import GatewayError
        graph = Graph(258)
        for i in range(1, 258):
            graph.add(i, 0, "CONTRADICTS")
        page = graph.page()
        with self.assertRaises(GatewayError):
            graph.page(page["next_cursor"], actor="another")
        ids, links = [], []
        for _ in range(44):
            ids.extend(m["memory_id"] for m in page["memories"])
            links.extend(e["relation_id"] for e in page["relations"])
            if page["page_set_complete"]:
                break
            page = graph.page(page["next_cursor"])
        self.assertEqual(ids, graph.ids)
        self.assertEqual(links, [e["relation_id"] for e in graph.edges])
        self.assertFalse(page["auto_winner_selected"])

    def test_time_precision_no_fallback_to_creation(self):
        from console_runtime.history_timeline import _time_key
        dates = ["2026-04-01T00:00:00.0000002Z", None, "2026-04-01T08:00:00.0000001+08:00"]
        rows = [dict(observed_at=stamp, created_at="2026-03-01T00:00:00Z", memory_id=n)
                for n, stamp in enumerate(dates)]
        ordered = sorted(rows, key=lambda row: _time_key(row, "observed"))
        self.assertEqual([r["memory_id"] for r in ordered], [2, 0, 1])

    def test_history_catalog_does_not_print_other_room_reference(self):
        from console_runtime.orchestrator import OrchestratorGateway
        graph = Graph(2)
        graph.entities[graph.ids[1]]["room_id"] = "A"
        graph.entities[graph.ids[0]]["claim"] = (
            "ENGINEERING_FACT_RECEIPT_V1\nobservation_target=alias " + graph.ids[1])
        out = OrchestratorGateway._history_catalog(None, graph, ["G"])
        self.assertNotIn(graph.ids[1], str(out))


if __name__ == "__main__":
    if "--installed" in sys.argv:
        journey.USE_INSTALLED = True
        sys.argv.remove("--installed")
    unittest.main()
