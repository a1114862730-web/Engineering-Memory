"""Relation guidance must describe the existing evidence and approval gates."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "console"), str(ROOT), *sys.path]):
    from console_runtime import mcp_server, orchestrator
    from console_runtime.policy import PolicyEngine


class RelationGuidanceTests(unittest.TestCase):
    def setUp(self):
        # No workspace, credentials, journal or operation store.
        self.gateway = object.__new__(orchestrator.OrchestratorGateway)
        self.gateway.data_dir = None

    def test_relation_section_reaches_structured_and_text_clients(self):
        body = self.gateway.write_contract("RELATION")
        wire = mcp_server._bounded_write_contract_result(
            body, "RELATION", mcp_server._WRITE_CONTRACT_WIRE_LIMITS["RELATION"],
            mcp_server._write_contract_wire_gap)
        self.assertEqual(wire.structuredContent["status"], "OK")
        self.assertEqual(json.loads(wire.content[0].text), wire.structuredContent)
        result = wire.structuredContent["result"]
        self.assertEqual(result["selected_section"], "RELATION")
        route = result["relation_confirmation_route"]
        full = self.gateway.write_contract("FULL")["result"]
        self.assertEqual(route, full["relation_confirmation_route"])
        self.assertNotIn("RELATES_TO", route["high_impact_relations"])
        self.assertFalse(route["public_confirm_fields_issue_confirmation"])
        for phrase in ("all must be VERIFIED", "UNVERIFIED", "RELATES_TO",
                       "trusted local confirmation", "baseline changed",
                       "do not resubmit or reuse confirmation", "fresh review"):
            self.assertIn(phrase, result["review_guidance"])

    def test_same_project_routine_relation_requires_all_sources_verified(self):
        rows = {
            ref: dict(provenance_id=ref, room_scope="demo-room", verification_status=status)
            for ref, status in (("a", "VERIFIED"), ("b", "UNVERIFIED"))
        }
        with patch.object(orchestrator, "CanonicalSession") as session:
            session.return_value.__enter__.return_value.get_entity.side_effect = rows.get
            for refs, complete in ((["a"], True), (["b"], False), (["a", "b"], False),
                                   (["missing"], False), ([], False)):
                with self.subTest(refs=refs):
                    actual = self.gateway._relation_evidence_complete(refs)
                    self.assertIs(actual, complete)
                    policy = PolicyEngine("DELEGATED").evaluate(
                        "relation.commit", relation_type="RELATES_TO",
                        scope={"authority_scope": "ROOM"}, evidence_complete=actual)
                    expected = "ALLOW" if complete else "REQUIRE_CONFIRMATION"
                    self.assertEqual(policy["decision"], expected)
                    self.assertFalse(policy["confirmation_used"])


if __name__ == "__main__":
    unittest.main()
