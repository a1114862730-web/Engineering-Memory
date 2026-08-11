"""H3 — ENTITY_CREATED Validation Confirmation 测试。

确认创建事件进入 canonical state 前执行：
  1. canonical entity schema/type validation（envelope.validate_payload：
     entity_type 白名单 / entity_id 前缀+ULID / entity 非空对象 /
     entity.id_field 与 payload.entity_id 一致性）
  2. entity_digest integrity validation（state._validate_create：
     提供则强校验 SHA-256(JCS(preimage)) 重算比对；缺失则 runtime 计算）

真实策略（明确记录）：runtime 默认由自己计算 create 的 entity_digest；
producer 若提供则必须自洽，否则 REJECT——producer 不能注入错误 integrity field。

失败创建的原子性：校验全部发生在任何 journal 写入之前 ->
REJECT 后无 append、无 sequence 消耗（下一次合法 append 仍从当前 head 继续）。

运行：python -m unittest tests.runtime.test_entity_create_validation
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.engine import JournalEngine
from runtime.envelope import EnvelopeError
from runtime.ids import new_event_id, ulid
from runtime.state import StateError, entity_digest_of
from tests.runtime.test_journal_engine import create_payload, make_memory

SEGMENT = "events.jsonl"


def make_relation(from_entity_type, from_entity_id, relation_type,
                  to_entity_type, to_entity_id, *, status="ACTIVE"):
    return {
        "relation_id": "REL-" + ulid(),
        "from_entity_type": from_entity_type,
        "from_entity_id": from_entity_id,
        "relation_type": relation_type,
        "to_entity_type": to_entity_type,
        "to_entity_id": to_entity_id,
        "status": status,
        "valid_from": "2026-08-11",
        "valid_to": None,
        "provenance_refs": ["PROV-" + ulid()],
        "created_at": "2026-08-11T00:00:00+08:00",
        "schema_version": "0.1",
    }


def relation_payload(relation):
    return {
        "entity_type": "RELATION",
        "entity_id": relation["relation_id"],
        "entity": relation,
    }


class EntityCreateValidationTest(unittest.TestCase):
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

    def journal_lines(self):
        p = self.data_dir / SEGMENT
        if not p.exists():
            return []
        return p.read_text(encoding="utf-8").splitlines()

    def memory_pair(self):
        old = make_memory(claim="old canonical fact")
        new = make_memory(claim="new canonical fact")
        self.append(create_payload(old))
        self.append(create_payload(new))
        return new, old

    def assert_relation_rejected_atomic(self, relation, message_pattern):
        before_lines = self.journal_lines()
        before_sequence = self.eng.head["last_event_sequence"]
        with self.assertRaisesRegex(StateError, message_pattern):
            self.append(relation_payload(relation))
        self.assertEqual(self.journal_lines(), before_lines)
        self.assertEqual(self.eng.head["last_event_sequence"], before_sequence)
        self.assertFalse(self.eng.state.has(relation["relation_id"]))

    # ---- 1. valid entity -> accepted ----
    def test_H3_valid_entity_accepted(self):
        mem = make_memory()
        ev = self.append(create_payload(mem))
        self.assertEqual(ev["sequence_number"], 1)
        stored_type, stored = self.eng.state.get(mem["memory_id"])
        self.assertEqual(stored_type, "MEMORY")
        self.assertRegex(stored["entity_digest"], r"^[a-f0-9]{64}$")
        self.assertEqual(stored["entity_digest"], entity_digest_of(stored).hex())
        self.assertEqual(len(self.journal_lines()), 1)

    # ---- 2. wrong entity_digest -> REJECT（无 append / 无 sequence 消耗）----
    def test_H3_wrong_entity_digest_rejected_atomic(self):
        mem = make_memory()
        mem["entity_digest"] = "0" * 64  # 注入错误 integrity field
        with self.assertRaises(StateError):
            self.append(create_payload(mem))
        self.assertEqual(self.journal_lines(), [])  # 无 append
        # 未消耗 sequence：下一次合法 append 仍是 seq 1
        ev, _ = self._append_ok()
        self.assertEqual(ev["sequence_number"], 1)

    def _append_ok(self, claim="after-reject"):
        mem = make_memory(claim=claim)
        ev = self.append(create_payload(mem))
        return ev, mem

    # ---- 3. malformed canonical entity -> REJECT ----
    def test_H3_malformed_entity_type_rejected(self):
        mem = make_memory()
        payload = create_payload(mem)
        payload["entity_type"] = "UNKNOWN"
        with self.assertRaises(EnvelopeError):
            self.append(payload)
        self.assertEqual(self.journal_lines(), [])

    def test_H3_malformed_entity_id_prefix_rejected(self):
        mem = make_memory()
        payload = create_payload(mem)
        payload["entity_id"] = "DEC-" + payload["entity_id"][4:]  # MEM- -> DEC-
        with self.assertRaises(EnvelopeError):
            self.append(payload)
        self.assertEqual(self.journal_lines(), [])

    def test_H3_malformed_entity_not_object_rejected(self):
        mem = make_memory()
        payload = create_payload(mem)
        payload["entity"] = "not-an-object"
        with self.assertRaises(EnvelopeError):
            self.append(payload)
        self.assertEqual(self.journal_lines(), [])

    def test_H3_malformed_entity_empty_rejected(self):
        mem = make_memory()
        payload = create_payload(mem)
        payload["entity"] = {}
        with self.assertRaises(EnvelopeError):
            self.append(payload)
        self.assertEqual(self.journal_lines(), [])

    def test_H3_malformed_entity_id_mismatch_rejected(self):
        mem = make_memory()
        payload = create_payload(mem)
        payload["entity"] = make_memory()  # entity.memory_id != payload.entity_id
        with self.assertRaises(EnvelopeError):
            self.append(payload)
        self.assertEqual(self.journal_lines(), [])

    # ---- 4. producer 提供正确 digest -> 接受（强校验而非盲信）----
    def test_H3_provided_correct_digest_accepted(self):
        mem = make_memory()
        mem["entity_digest"] = entity_digest_of(mem).hex()
        ev = self.append(create_payload(mem))
        stored_type, stored = self.eng.state.get(mem["memory_id"])
        self.assertEqual(stored["entity_digest"], mem["entity_digest"])
        self.assertEqual(ev["sequence_number"], 1)

    # ---- 5. producer 不能注入错误 integrity field（真实策略记录）----
    def test_H3_producer_cannot_inject_wrong_integrity(self):
        # 带错误 digest -> REJECT
        mem_bad = make_memory()
        mem_bad["entity_digest"] = "f" * 64
        with self.assertRaises(StateError):
            self.append(create_payload(mem_bad))
        # 不带 digest -> runtime 计算（真实策略：digest 由 runtime 确定性计算，
        # producer 提供时强校验，两者都无法注入错误 integrity field）
        mem_ok = make_memory()
        ev = self.append(create_payload(mem_ok))
        self.assertNotIn("entity_digest", ev["payload"]["entity"])  # 事件 payload 不含 digest
        stored_type, stored = self.eng.state.get(mem_ok["memory_id"])
        self.assertEqual(stored["entity_digest"], entity_digest_of(stored).hex())  # state 中已计算
        self.assertEqual(len(self.journal_lines()), 1)

    # ---- 6. relation world invariants 在 writer-lock create gate 原子拒绝 ----
    def test_relation_dangling_endpoint_rejected_atomic(self):
        new, old = self.memory_pair()
        relation = make_relation(
            "MEMORY", new["memory_id"], "DERIVED_FROM",
            "MEMORY", "MEM-" + ulid(),
        )
        self.assert_relation_rejected_atomic(relation, r"\[I5\].*不存在")

    def test_relation_declared_endpoint_type_mismatch_rejected_atomic(self):
        new, old = self.memory_pair()
        relation = make_relation(
            "DECISION", new["memory_id"], "DERIVED_FROM",
            "MEMORY", old["memory_id"],
        )
        self.assert_relation_rejected_atomic(relation, r"\[L12\].*实际类型")

    def test_relation_self_reference_rejected_atomic(self):
        new, old = self.memory_pair()
        relation = make_relation(
            "MEMORY", new["memory_id"], "RELATES_TO",
            "MEMORY", new["memory_id"],
        )
        self.assert_relation_rejected_atomic(relation, r"\[I1\].*self-reference")

    def test_relation_same_active_duplicate_rejected_atomic(self):
        new, old = self.memory_pair()
        relation = make_relation(
            "MEMORY", new["memory_id"], "DERIVED_FROM",
            "MEMORY", old["memory_id"],
        )
        self.append(relation_payload(relation))
        duplicate = make_relation(
            "MEMORY", new["memory_id"], "DERIVED_FROM",
            "MEMORY", old["memory_id"],
        )
        self.assert_relation_rejected_atomic(duplicate, r"active relation .* 重复")

    def test_relation_symmetric_reverse_duplicate_rejected_atomic(self):
        new, old = self.memory_pair()
        relation = make_relation(
            "MEMORY", new["memory_id"], "CONTRADICTS",
            "MEMORY", old["memory_id"],
        )
        self.append(relation_payload(relation))
        reverse = make_relation(
            "MEMORY", old["memory_id"], "CONTRADICTS",
            "MEMORY", new["memory_id"],
        )
        self.assert_relation_rejected_atomic(reverse, r"\[L10\].*反向重复")

    def test_relation_supersedes_new_to_old_and_reverse_rejected_atomic(self):
        new, old = self.memory_pair()
        forward = make_relation(
            "MEMORY", new["memory_id"], "SUPERSEDES",
            "MEMORY", old["memory_id"],
        )
        event = self.append(relation_payload(forward))
        self.assertEqual(event["sequence_number"], 3)

        reverse = make_relation(
            "MEMORY", old["memory_id"], "SUPERSEDES",
            "MEMORY", new["memory_id"],
        )
        self.assert_relation_rejected_atomic(
            reverse, r"\[S6\].*from=new -> to=old.*反向矛盾"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
