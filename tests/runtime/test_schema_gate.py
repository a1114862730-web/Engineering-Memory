"""G1 — Full Canonical Entity Schema Gate 测试（Runtime Gate Closure）。

gate = SchemaGate：加载冻结文件 schema/v0.1/*.schema.json（$ref -> common/enums），
用 jsonschema Draft 2020-12 直接做 FULL JSON Schema validation——结构事实源为
冻结 schema 文件本身，runtime 不复制手写字段 schema。

CREATE 流程（engine.append_event）：
  envelope 校验 -> state.validate_payload（G1 full schema -> runtime invariants
  -> entity_digest verify/compute）-> 全部通过才 append。
  任何 REJECT -> journal_append=0 / sequence_consumed=0 / journal_head_changed=false /
  canonical_state_changed=false（下一条合法事件仍取原本 next sequence）。

Lifecycle resulting-state validation：
  changes whitelist -> transition -> dry-run 应用 -> 确定性重算 entity_digest
  -> FULL resulting schema validation -> 通过才接受（apply 与 dry-run 确定性一致，
  保证每个已接受事件后的 canonical entity 都满足冻结 v0.1 schema）。

测试编号对应任务书 SG1-SG11；另加 7 类 event-sourced 实体合法 CREATE fixture
（数据源 = tests/schema/fixtures/valid/*.json，即 schema 套件自身的合法样例）。
运行：python -m unittest tests.runtime.test_schema_gate
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.ids import new_event_id
from runtime.schema_gate import SchemaGate, SchemaGateError
from runtime.state import StateError
from tests.runtime.test_journal_engine import create_payload, make_memory

SEGMENT = "events.jsonl"
FIXTURE_DIR = Path(__file__).resolve().parents[1] / "schema" / "fixtures" / "valid"

# 7 类 event-sourced 实体，各取一个合法 CREATE fixture（schema 套件数据源）
VALID_FIXTURES = [
    ("ROOM", "valid-room-active.json"),
    ("MEMORY", "valid-memory-fact.json"),
    ("DECISION", "valid-decision-active.json"),
    ("INCIDENT", "valid-incident-open.json"),
    ("PROVENANCE", "valid-provenance-operational.json"),
    ("RELATION", "valid-relation-directional.json"),
    ("PROMOTION", "valid-promotion-candidate.json"),
]


def load_fixture(fname):
    return json.loads((FIXTURE_DIR / fname).read_text(encoding="utf-8"))


class SchemaGateTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.eng = JournalEngine(str(self.data_dir))
        self.eng.open()

    def tearDown(self):
        self.eng.close()
        self._tmp.cleanup()

    def append(self, payload, event_type="ENTITY_CREATED", producer="INGESTOR"):
        return self.eng.append_event(
            event_id=new_event_id(), event_type=event_type, producer=producer, payload=payload)

    def journal_bytes(self):
        p = self.data_dir / SEGMENT
        if not p.exists():
            return b""
        return p.read_bytes()

    def journal_lines(self):
        p = self.data_dir / SEGMENT
        if not p.exists():
            return []
        return p.read_text(encoding="utf-8").splitlines()

    # ---- SG1: 合法 Memory 接受 ----
    def test_SG1_valid_memory_accepted(self):
        mem = make_memory()
        ev = self.append(create_payload(mem))
        self.assertEqual(ev["sequence_number"], 1)
        stored_type, stored = self.eng.state.get(mem["memory_id"])
        self.assertEqual(stored_type, "MEMORY")
        # state 中的实体必须满足冻结 schema（runtime 计算 digest 后同样合规）
        SchemaGate().validate_entity("MEMORY", stored)

    # ---- SG2-SG6: full JSON Schema 各类失败（结构事实源 = 冻结 schema 文件）----
    def test_SG2_memory_missing_required_rejected(self):
        mem = make_memory()
        del mem["claim"]
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))

    def test_SG3_invalid_enum_rejected(self):
        mem = make_memory()
        mem["memory_type"] = "BOGUS"
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))

    def test_SG4_additional_property_rejected(self):
        mem = make_memory()
        mem["bogus_field"] = 1
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))

    def test_SG5_wrong_field_type_rejected(self):
        mem = make_memory()
        mem["claim"] = 123  # 必须是 string
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))

    def test_SG6_malformed_timestamp_rejected(self):
        mem = make_memory()
        mem["created_at"] = "yesterday"  # 不匹配 common.timestamp pattern
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))

    # ---- SG7: 错误 entity_digest 拒绝（值错 -> StateError；格式错 -> gate）----
    def test_SG7_bad_entity_digest_rejected(self):
        mem = make_memory()
        mem["entity_digest"] = "0" * 64  # 格式合法但值错误（runtime integrity 校验）
        with self.assertRaises(StateError):
            self.append(create_payload(mem))
        mem2 = make_memory()
        mem2["entity_digest"] = "not-a-digest"  # 格式非法 -> full schema gate 拒绝
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem2))

    # ---- SG8-SG9: CREATE failure atomicity ----
    def test_SG8_failed_create_consumes_no_sequence(self):
        mem = make_memory()
        del mem["claim"]
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))
        # 下一条合法事件仍取原本 next sequence（= 1）
        ev, _ = self._append_ok()
        self.assertEqual(ev["sequence_number"], 1)

    def test_SG9_failed_create_writes_zero_journal_bytes(self):
        mem = make_memory()
        mem["memory_type"] = "BOGUS"
        with self.assertRaises(SchemaGateError):
            self.append(create_payload(mem))
        self.assertEqual(self.journal_bytes(), b"")  # 零字节
        self.assertEqual(self.journal_lines(), [])
        # head 未变：last_event_sequence 仍为 0
        self.assertEqual(self.eng.head["last_event_sequence"], 0)

    def _append_ok(self, claim="after-reject"):
        mem = make_memory(claim=claim)
        ev = self.append(create_payload(mem))
        return ev, mem

    # ---- SG10-SG11: lifecycle resulting-state validation ----
    def test_SG10_legal_lifecycle_result_remains_schema_valid(self):
        ev, mem = self._append_ok()
        upd = self.append({"entity_type": "MEMORY", "entity_id": mem["memory_id"],
                           "changes": {"status": "SUPERSEDED"}},
                          event_type="ENTITY_LIFECYCLE_UPDATED")
        self.assertEqual(upd["sequence_number"], 2)
        _, stored = self.eng.state.get(mem["memory_id"])
        self.assertEqual(stored["status"], "SUPERSEDED")
        # resulting entity（含重算 digest）满足冻结 schema
        SchemaGate().validate_entity("MEMORY", stored)
        # 时间类 lifecycle 字段的合法结果同样保持 schema-valid
        upd2 = self.append({"entity_type": "MEMORY", "entity_id": mem["memory_id"],
                            "changes": {"valid_to": "2026-12-31"}},
                           event_type="ENTITY_LIFECYCLE_UPDATED")
        self.assertEqual(upd2["sequence_number"], 3)
        _, stored2 = self.eng.state.get(mem["memory_id"])
        SchemaGate().validate_entity("MEMORY", stored2)

    def test_SG11_invalid_resulting_entity_never_commits(self):
        ev, mem = self._append_ok()
        before = self.journal_bytes()
        # changes 通过 whitelist/transition，但 resulting entity 违反冻结 schema
        # （valid_to 必须是 ISO-8601 或 null——"not-a-date" 不匹配）-> REJECT
        with self.assertRaises(SchemaGateError):
            self.append({"entity_type": "MEMORY", "entity_id": mem["memory_id"],
                         "changes": {"valid_to": "not-a-date"}},
                        event_type="ENTITY_LIFECYCLE_UPDATED")
        self.assertEqual(self.journal_bytes(), before)  # 零额外字节
        # canonical state 未变：实体保持原状（ACTIVE / valid_to=None）
        _, stored = self.eng.state.get(mem["memory_id"])
        self.assertEqual(stored["status"], "ACTIVE")
        self.assertIsNone(stored["valid_to"])
        # head 未推进：下一条合法 append 仍是 sequence 2
        ev2 = self.append({"entity_type": "MEMORY", "entity_id": mem["memory_id"],
                           "changes": {"status": "SUPERSEDED"}},
                          event_type="ENTITY_LIFECYCLE_UPDATED")
        self.assertEqual(ev2["sequence_number"], 2)

    # ---- 七类 event-sourced 实体各至少一个合法 CREATE fixture ----
    def test_fixtures_seven_entity_types_create_ok(self):
        gate = SchemaGate()
        created_ids = {}
        for entity_type, fname in VALID_FIXTURES:
            with self.subTest(entity=entity_type, fixture=fname):
                entity = load_fixture(fname)
                if entity_type == "RELATION":
                    # Relation schema fixture 的原始端点属于 world fixture；本测试
                    # 是独立 Journal，故绑定到本测试已先创建的真实端点。仍保留
                    # fixture 的关系类型与其余冻结字段，只补足 create world context。
                    entity["from_entity_type"] = "INCIDENT"
                    entity["from_entity_id"] = created_ids["INCIDENT"]
                    entity["to_entity_type"] = "DECISION"
                    entity["to_entity_id"] = created_ids["DECISION"]
                    entity["provenance_refs"] = [created_ids["PROVENANCE"]]
                id_field = entity_type.lower() + "_id"
                payload = {"entity_type": entity_type,
                           "entity_id": entity[id_field],
                           "entity": entity}
                ev = self.append(payload)
                # 全部实体共享同一 journal -> sequence 严格 +1 递增
                self.assertEqual(ev["sequence_number"], len(self.journal_lines()))
                stored_type, stored = self.eng.state.get(entity[id_field])
                self.assertEqual(stored_type, entity_type)
                # runtime 计算 digest；resulting entity 满足冻结 schema
                gate.validate_entity(entity_type, stored)
                created_ids[entity_type] = entity[id_field]
        self.assertEqual(len(self.journal_lines()), len(VALID_FIXTURES))


if __name__ == "__main__":
    unittest.main(verbosity=2)
