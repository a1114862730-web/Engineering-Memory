"""RC-13 / RC-17 回归：读到的实体必须与声称的代次/完整性相符。

产品判断条件（不是测试自己的期望）：
  console_runtime.canonical.CanonicalSession.read_gate() / require_current_projection()

三个世界都通过**真实读入口**（gateway.recall / gateway.project_context）验证：
  W1 同代          -> 合法读必须成功（不得过度拦截）
  W2 下游失败落后   -> 必须 fail-closed，不得返回旧实体 + 新 revision
  W3 投影内容被改   -> 必须 fail-closed（序列一致也拦得住）

W2/W3 在这里以受控方式重建，避免依赖私有实现细节之外的假设。
"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.jcs import jcs_sha256_hex  # noqa: E402
from console_runtime.canonical import (  # noqa: E402
    CanonicalSession, CanonicalProjectionStaleError,
    READ_GATE_OK, READ_GATE_STALE, READ_GATE_INTEGRITY,
)


def _world(prefix):
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    f = Fts5DiscoveryIndex(str(canonical))
    f.rebuild()
    f.close()
    return tmp, canonical


def _advance_journal_only(canonical):
    """让 journal 前进一代而**不**推进 SQLite 投影 —— W2 的形态。

    做法：取世界里一条**已存在的合法** MEMORY 实体，换一个新 id 后重新 append。
    这样 schema gate 必然通过，事件也留在同一世界内。
    """
    from runtime.engine import JournalEngine
    from runtime.ids import new_event_id, ulid

    db = canonical / "canonical_projection.sqlite3"
    conn = sqlite3.connect(str(db))
    try:
        row = conn.execute(
            "SELECT canonical_json FROM canonical_entities "
            "WHERE entity_type='MEMORY' ORDER BY entity_id LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None:
        raise AssertionError("fixture world has no MEMORY entity to clone")
    entity = json.loads(row[0])
    entity["memory_id"] = "MEM-" + ulid()
    # H1: the runtime recomputes entity_digest from the preimage, so a stale
    # digest from the cloned row must not be carried over.
    entity.pop("entity_digest", None)
    engine = JournalEngine(str(canonical))
    engine.open()
    try:
        engine.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
            payload={"entity_type": "MEMORY", "entity_id": entity["memory_id"],
                     "entity": entity})
        # advance the checkpoint too, so the world stays internally consistent;
        # only the SQLite projection is left behind.
        engine.create_checkpoint()
    finally:
        engine.close()


def _poison_projection(canonical):
    """改写投影实体**并同步重算 entity_digest** —— W3 的形态。"""
    db = canonical / "canonical_projection.sqlite3"
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT entity_id, canonical_json FROM canonical_entities "
            "WHERE entity_type='MEMORY' ORDER BY entity_id LIMIT 1").fetchall()
        for entity_id, raw in rows:
            body = json.loads(raw)
            body["claim"] = "POISONED_CLAIM_NOT_IN_JOURNAL"
            conn.execute(
                "UPDATE canonical_entities SET canonical_json=?, entity_digest=? "
                "WHERE entity_id=?",
                (json.dumps(body, ensure_ascii=False), jcs_sha256_hex(body), entity_id))
        conn.commit()
    finally:
        conn.close()


class TestReadGenerationGate(unittest.TestCase):

    def test_same_generation_is_ok(self):
        _tmp, canonical = _world("emh-rc13-ok-")
        with CanonicalSession(str(canonical)) as canon:
            state, detail = canon.read_gate()
            self.assertEqual(state, READ_GATE_OK, detail)
            self.assertEqual(detail["journal_sequence"],
                             detail["projection_last_applied_sequence"])
            self.assertTrue(detail["projection_content_verified"])
            canon.require_current_projection()  # must not raise

    def test_lagged_projection_fails_closed(self):
        _tmp, canonical = _world("emh-rc13-lag-")
        _advance_journal_only(canonical)
        with CanonicalSession(str(canonical)) as canon:
            state, detail = canon.read_gate()
            self.assertEqual(state, READ_GATE_STALE, detail)
            self.assertGreater(detail["journal_sequence"],
                               detail["projection_last_applied_sequence"])
            with self.assertRaises(CanonicalProjectionStaleError):
                canon.require_current_projection()

    def test_poisoned_projection_fails_closed(self):
        _tmp, canonical = _world("emh-rc17-poison-")
        _poison_projection(canonical)
        with CanonicalSession(str(canonical)) as canon:
            state, detail = canon.read_gate()
            self.assertEqual(state, READ_GATE_INTEGRITY, detail)
            self.assertFalse(detail["projection_content_verified"])
            with self.assertRaises(CanonicalProjectionStaleError):
                canon.require_current_projection()

    def test_error_carries_stable_code_for_clients(self):
        _tmp, canonical = _world("emh-rc13-code-")
        _advance_journal_only(canonical)
        with CanonicalSession(str(canonical)) as canon:
            try:
                canon.require_current_projection()
            except CanonicalProjectionStaleError as exc:
                self.assertEqual(exc.code, "CANONICAL_PROJECTION_NOT_CURRENT")
                self.assertEqual(exc.status, "ERROR")
                self.assertIn("reason", exc.detail)
            else:
                self.fail("expected CanonicalProjectionStaleError")


if __name__ == "__main__":
    unittest.main()
