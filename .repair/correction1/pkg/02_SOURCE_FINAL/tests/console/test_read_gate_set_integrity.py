"""C1-R1 回归：读门的完整性与权威对照（整行增删 / 等数量替换 / 内容重写）。

背景（本卡与独立复核共同指出）：原读门只做**逐行自洽**证明，于是
  * 删除一条实体 -> 仍然 OK
  * 等数量替换（删一加一） -> 仍然 OK
  * 改内容并重算该行摘要 -> 仍然 OK
因为"派生数据自证自洽"不等于"与权威状态相符"。

本模块把这三个攻击（加插入与热缓存两个变体）固化为产品回归：
证明必须包含**与 Journal 重建出的权威聚合的对照**。

攻击只作用于本模块自建的隔离世界，不接触任何真实 Canonical/SQLite。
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
from runtime.jcs import jcs_sha256_hex  # noqa: E402
from console_runtime.canonical import (  # noqa: E402
    CanonicalSession, CanonicalProjectionStaleError,
    READ_GATE_OK, READ_GATE_INTEGRITY,
)


def _world(prefix):
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    return canonical


def _db(canonical):
    return str(canonical / "canonical_projection.sqlite3")


def _exec(canonical, sql, params=()):
    """Mutate through a FOREIGN connection, so WAL/sidecar semantics are real."""
    conn = sqlite3.connect(_db(canonical))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _first_memory(canonical):
    conn = sqlite3.connect(_db(canonical))
    try:
        return conn.execute(
            "SELECT entity_id, canonical_json FROM canonical_entities "
            "WHERE entity_type='MEMORY' ORDER BY entity_id LIMIT 1").fetchone()
    finally:
        conn.close()


def _row_count(canonical):
    conn = sqlite3.connect(_db(canonical))
    try:
        return conn.execute("SELECT COUNT(*) FROM canonical_entities").fetchone()[0]
    finally:
        conn.close()


def _gate(canonical):
    with CanonicalSession(str(canonical)) as s:
        return s.read_gate(), s


def _warm(canonical):
    """Run one read so any attestation cache is populated before the attack."""
    state, detail = _gate(canonical)[0]
    assert state == READ_GATE_OK, detail


class TestReadGateSetIntegrity(unittest.TestCase):

    def test_healthy_world_is_ok(self):
        canonical = _world("c1r-ok-")
        state, detail = _gate(canonical)[0]
        self.assertEqual(state, READ_GATE_OK, detail)

    def test_deleted_row_is_detected_even_with_warm_cache(self):
        canonical = _world("c1r-del-")
        _warm(canonical)
        target = _first_memory(canonical)
        _exec(canonical, "DELETE FROM canonical_entities WHERE entity_id=?", (target[0],))
        (state, detail), _s = _gate(canonical)
        self.assertEqual(state, READ_GATE_INTEGRITY, detail)
        with self.assertRaises(CanonicalProjectionStaleError):
            with CanonicalSession(str(canonical)) as s:
                s.require_current_projection()

    def test_inserted_row_is_detected(self):
        canonical = _world("c1r-ins-")
        _warm(canonical)
        src = _first_memory(canonical)
        entity = json.loads(src[1])
        new_id = "MEM-C1RINSERTED00000000000000"
        entity["memory_id"] = new_id
        _exec(canonical,
              "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
              " canonical_json, entity_digest, created_sequence, updated_sequence)"
              " VALUES (?,?,?,?,?,?,?)",
              (new_id, "MEMORY", "0.1", json.dumps(entity, ensure_ascii=False),
               jcs_sha256_hex(entity), 1, 1))
        (state, detail), _s = _gate(canonical)
        self.assertEqual(state, READ_GATE_INTEGRITY, detail)

    def test_equal_count_swap_is_detected(self):
        """证明不是只比对行数：删一加一，总数不变。"""
        canonical = _world("c1r-swap-")
        _warm(canonical)
        before_count = _row_count(canonical)
        src = _first_memory(canonical)
        entity = json.loads(src[1])
        new_id = "MEM-C1RSWAP000000000000000000"
        entity["memory_id"] = new_id
        _exec(canonical, "DELETE FROM canonical_entities WHERE entity_id=?", (src[0],))
        _exec(canonical,
              "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
              " canonical_json, entity_digest, created_sequence, updated_sequence)"
              " VALUES (?,?,?,?,?,?,?)",
              (new_id, "MEMORY", "0.1", json.dumps(entity, ensure_ascii=False),
               jcs_sha256_hex(entity), 1, 1))
        self.assertEqual(_row_count(canonical), before_count,
                         "the swap must keep the row count identical")
        (state, detail), _s = _gate(canonical)
        self.assertEqual(state, READ_GATE_INTEGRITY, detail)

    def test_content_rewrite_with_recomputed_digest_is_detected(self):
        """派生数据自洽不足以通过：必须与权威聚合对照。"""
        canonical = _world("c1r-poison-")
        _warm(canonical)
        src = _first_memory(canonical)
        entity = json.loads(src[1])
        entity["claim"] = "POISONED_CLAIM_NOT_IN_JOURNAL"
        _exec(canonical,
              "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
              " WHERE entity_id=?",
              (json.dumps(entity, ensure_ascii=False), jcs_sha256_hex(entity), src[0]))
        (state, detail), _s = _gate(canonical)
        self.assertEqual(state, READ_GATE_INTEGRITY, detail)

    def test_after_legitimate_rebuild_the_gate_recovers(self):
        """旧失败不得永久阻断：合法重建后必须恢复 OK。"""
        canonical = _world("c1r-rebuild-")
        _warm(canonical)
        src = _first_memory(canonical)
        _exec(canonical, "DELETE FROM canonical_entities WHERE entity_id=?", (src[0],))
        state, _detail = _gate(canonical)[0]
        self.assertEqual(state, READ_GATE_INTEGRITY)

        from runtime.engine import JournalEngine
        from runtime.sqlite_projection import SQLiteProjection
        eng = JournalEngine(str(canonical))
        eng.open(read_only=True)
        try:
            proj = SQLiteProjection(str(canonical), read_only=False)
            proj.open()
            try:
                proj.rebuild(eng.journal.events, eng.checkpoints.latest)
            finally:
                proj.close()
        finally:
            eng.close()
        state, detail = _gate(canonical)[0]
        self.assertEqual(state, READ_GATE_OK, detail)


if __name__ == "__main__":
    unittest.main()
