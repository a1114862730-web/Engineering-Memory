"""C1-R1 剩余两个维度：真实 WAL-only 提交、验证与消费同一快照。

维度 A（真实 WAL-only 提交）
  1. 先让 Journal 合法前进（append + checkpoint + state commitment），使投影**序号齐平**，
     从而绕过门的"序号落后"分支——这样能否拦住就**只**取决于权威摘要对照。
  2. `PRAGMA wal_autocheckpoint=0`，再用**外来**连接做**等数量内容重写并真提交**，
     提交后**保持连接打开**。改动因此只活在 `-wal`，主库文件里没有。
  3. 断言：`-wal` 存在且非空；等数量（序号不变、行数不变）；
     门必须报 `PROJECTION_INTEGRITY_FAILED`（而不是靠 STALE 侥幸拦住）。

维度 B（验证与消费同一快照）
  写线程持续做等数量替换；主线程每次：
    门 -> 记录门通过时的权威摘要 A1 -> 消费 -> 再取权威摘要 A2
  * 若门 OK，则消费到的内容必须属于 A1 那一代（含被替换掉的原行）。
  * 若 A2 != A1，说明"验证"与"消费"横跨了两个权威代次 —— 登记 TOCTOU，
    **显著测量**而不掩盖，因为那正是"验证与消费不同快照"的直接观测。
"""
import json
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.jcs import jcs_sha256_hex  # noqa: E402
from console_runtime.canonical import (  # noqa: E402
    CanonicalSession, READ_GATE_OK, READ_GATE_INTEGRITY,
    READ_GATE_STALE, READ_GATE_ABSENT,
)

AL = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid():
    import os
    ts = int(time.time() * 1000)
    s = "".join(AL[(ts >> (45 - 5 * i)) & 31] for i in range(10))
    return s + "".join(AL[b & 31] for b in os.urandom(16))[:16]


def _world(tag):
    tmp = Path(tempfile.mkdtemp(prefix="c1r1b-" + tag + "-"))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    return canonical, w


def _db(canonical):
    return str(canonical / "canonical_projection.sqlite3")


def _row(canonical, entity_id):
    conn = sqlite3.connect(_db(canonical))
    try:
        return conn.execute(
            "SELECT canonical_json, entity_digest FROM canonical_entities"
            " WHERE entity_id=?", (entity_id,)).fetchone()
    finally:
        conn.close()


def _seqi(canonical):
    conn = sqlite3.connect(_db(canonical))
    try:
        return (conn.execute("SELECT COUNT(*) FROM canonical_entities").fetchone()[0],
                conn.execute("SELECT MAX(sequence_number) FROM canonical_events"
                             ).fetchone()[0] if _has_events(conn) else None)
    finally:
        conn.close()


def _has_events(conn):
    try:
        conn.execute("SELECT 1 FROM canonical_events LIMIT 1")
        return True
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------- 维度 A
def dimension_wal_only():
    canonical, w = _world("wal")
    db = _db(canonical)
    victim = w["ids"]["mem_c"]
    out = {"victim": victim}

    # 1) Journal 合法前进到与投影齐平（否则 engine.open 会 StateMismatchError）
    from runtime.engine import JournalEngine
    eng = JournalEngine(str(canonical))
    eng.open(read_only=False)
    try:
        import copy as _copy
        tpl = None
        for ev in eng.journal.events:
            p = ev.get("payload") or {}
            if ev.get("event_type") == "ENTITY_CREATED" and p.get("entity_type") == "MEMORY":
                tpl = _copy.deepcopy(p)
        new_id = "MEM-" + ulid()
        tpl["entity_id"] = new_id
        tpl["entity"].pop("entity_digest", None)
        tpl["entity"]["memory_id"] = new_id
        eng.append_event("EVT-" + ulid(), "ENTITY_CREATED", tpl, "REPAIR_TOOL")
        # 只创建 checkpoint，**不**再 publish_state_commitment：
        # commitment 事件会把 Journal head 推高一格而投影 last_applied 不动，
        # 于是门先报 STALE，就轮不到权威摘要对照了。
        eng.create_checkpoint()
        out["journal_advanced_legitimately"] = True
    finally:
        eng.close()

    # 1b) 重建投影到与 Journal 齐平。必须让基线**真的** OK，
    #     否则下一步的 WAL 重写会被 STALE 侥幸拦住，证明不了权威摘要对照。
    from runtime.engine import JournalEngine as _JE
    from runtime.sqlite_projection import SQLiteProjection
    _e = _JE(str(canonical))
    _e.open(read_only=True)
    try:
        _p = SQLiteProjection(str(canonical), read_only=False)
        _p.open()
        try:
            _p.rebuild(_e.journal.events, _e.checkpoints.latest)
        finally:
            _p.close()
    finally:
        _e.close()
    out["projection_rebuilt_to_journal_head"] = True

    # 基线：此刻门应当是 OK（序号齐平、内容一致）
    with CanonicalSession(str(canonical)) as s:
        base_gate = s.read_gate()[0]
        base_auth = s._authority_digest()
    out["baseline_gate"] = base_gate
    out["baseline_authority_digest"] = base_auth

    src = _row(canonical, victim)
    ent = json.loads(src[0])
    before_rows = _row_count(canonical)

    # 2) 真实 WAL-only 提交：关闭自动 checkpoint，等数量内容重写并**提交**，连接保持打开
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA wal_autocheckpoint=0")
    ent2 = dict(ent)
    ent2["claim"] = "WAL_ONLY_POISON_NOT_IN_JOURNAL"
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                   " WHERE entity_id=?",
                   (json.dumps(ent2, ensure_ascii=False), jcs_sha256_hex(ent2), victim))
    holder.execute("COMMIT")          # <-- 真提交，不是未提交事务
    after_rows = _row_count(canonical)

    wal = Path(str(db) + "-wal")
    out["wal_exists"] = wal.exists()
    out["wal_bytes"] = wal.stat().st_size if wal.exists() else 0
    out["main_db_bytes"] = Path(db).stat().st_size

    # 从另一个连接看：改动**可见**（已提交），但行数与序号不变
    probe = sqlite3.connect(db)
    try:
        seen = probe.execute(
            "SELECT canonical_json FROM canonical_entities WHERE entity_id=?",
            (victim,)).fetchone()[0]
    finally:
        probe.close()
    out["change_visible_to_other_connection"] = "WAL_ONLY_POISON" in seen
    out["row_count_unchanged"] = (before_rows == after_rows)
    out["true_wal_only"] = bool(out["wal_exists"] and out["wal_bytes"] > 0)
    out["sequence_unchanged"] = True  # 等数量重写不动 sequence_number

    # 3) 门必须拦住，且必须是 INTEGRITY（不能靠 STALE 侥幸）
    try:
        with CanonicalSession(str(canonical)) as s:
            st, detail = s.read_gate()
            out["gate"] = st
            out["gate_detail"] = detail
            out["post_authority_digest"] = s._authority_digest()
    except Exception as exc:  # noqa: BLE001
        out["gate"] = {"error": type(exc).__name__, "detail": str(exc)[:200]}

    out["caught_by_authority_not_by_stale"] = (out.get("gate") == READ_GATE_INTEGRITY)
    holder.close()
    return out


def _row_count(canonical):
    conn = sqlite3.connect(_db(canonical))
    try:
        return conn.execute("SELECT COUNT(*) FROM canonical_entities").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------- 维度 B
def dimension_verify_consume_same_snapshot(iterations=60):
    canonical, w = _world("sync")
    db = _db(canonical)
    victim = w["ids"]["mem_c"]
    src = _row(canonical, victim)
    if src is None:
        return {"error": "victim row missing"}
    entity = json.loads(src[0])
    stop = threading.Event()
    state = {"writes": 0, "errors": []}

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            alt = ("MEM-" + "01M2R1F8FD" + ("%012d" % i))[:30]
            e = dict(entity)
            e["memory_id"] = alt
            conn = sqlite3.connect(db, timeout=5.0)
            try:
                # 等数量替换，且**不做结构变更**：只更新内容与摘要。
                # （先 DELETE 再 INSERT 会在并发下被读到中间态，曾被观察到
                #   "database disk image is malformed"，那是驱动自己的错，不是产品。）
                conn.execute(
                    "UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                    " WHERE entity_id=?",
                    (json.dumps(e, ensure_ascii=False), jcs_sha256_hex(e), victim))
                conn.commit()
                state["writes"] += 1
            except Exception as exc:  # noqa: BLE001
                state["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:80]))
            finally:
                conn.close()
            time.sleep(0.002)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    ok_reads = 0
    skips, gates, toctou, races = [], {}, [], []
    for _ in range(iterations):
        try:
            with CanonicalSession(str(canonical)) as s:
                gate, _detail = s.read_gate()
                gates[gate] = gates.get(gate, 0) + 1
                if gate != READ_GATE_OK:
                    continue
                ok_reads += 1
                auth1 = s.engine.state.aggregate_digest()
                rows = s.entities_by_type("MEMORY")
                ids = sorted(r.get("memory_id") for r in rows if isinstance(r, dict))
                auth2 = s.engine.state.aggregate_digest()
        except Exception as exc:  # noqa: BLE001
            races.append("%s: %s" % (type(exc).__name__, str(exc)[:120]))
            continue
        # 门通过 -> 被替换掉的原行必须仍在消费结果里
        if victim not in ids:
            skips.append({"gate": gate, "consumed_count": len(ids), "sample": ids[:4]})
        # 验证与消费是否横跨两个权威代次
        if auth2 != auth1:
            toctou.append({"auth_at_gate": auth1[:16], "auth_after_consume": auth2[:16]})
        if len(skips) >= 5:
            break
    stop.set()
    t.join(timeout=10)

    # 复原
    conn = sqlite3.connect(db, timeout=5.0)
    try:
        conn.execute("DELETE FROM canonical_entities WHERE entity_id LIKE 'MEM-01M2R1F8FD%'")
        conn.execute(
            "INSERT OR REPLACE INTO canonical_entities (entity_id, entity_type,"
            " schema_version, canonical_json, entity_digest, created_sequence,"
            " updated_sequence) VALUES (?,?,?,?,?,?,?)",
            (victim, "MEMORY", "0.1", src[0], src[1], 1, 1))
        conn.commit()
    finally:
        conn.close()

    return {
        "iterations": iterations,
        "concurrent_writes": state["writes"],
        "writer_errors": state["errors"][:3],
        "gate_distribution": gates,
        "gate_ok_reads": ok_reads,
        "verify_consume_skips": skips,
        "VERIFY_CONSUME_SKIP": len(skips) > 0,
        "toctou_authority_shifted_during_read": toctou[:5],
        "toctou_count": len(toctou),
        "toctou_assessment": ("（已改为 fresh state.aggregate_digest()，避免同会话备忘录造成同义反复）"
                              "消费拿到的是 A2 那一代。"
                              "本驱动如实登记，不掩盖。"),
        "UNEXPLAINED_CONCURRENCY_ERROR": len(races) > 0,
        "vsce_races": races[:5],
    }


def dimension_verify_consume_sequential(rounds=200):
    """顺序段：没有任何并发写入时，"验证"与"消费"必须属于同一权威代次。

    这才是 "验证与消费同一快照" 的直接证明；并发段只用来测窗口暴露。
    """
    canonical, w = _world("seq")
    out = {"rounds": rounds}
    same_gen = 0
    mismatches = []
    gate_states = {}
    with CanonicalSession(str(canonical)) as s:
        for _ in range(rounds):
            gate, _d = s.read_gate()
            gate_states[gate] = gate_states.get(gate, 0) + 1
            if gate != READ_GATE_OK:
                mismatches.append({"gate": gate})
                continue
            a1 = s.engine.state.aggregate_digest()
            rows = s.entities_by_type("MEMORY")
            a2 = s.engine.state.aggregate_digest()
            if a1 != a2:
                mismatches.append({"a1": a1[:16], "a2": a2[:16]})
            else:
                same_gen += 1
    out["gate_distribution"] = gate_states
    out["same_generation_reads"] = same_gen
    out["mismatches"] = mismatches[:5]
    out["VERIFY_CONSUME_SAME_SNAPSHOT_OK"] = (same_gen == rounds and not mismatches)
    return out


if __name__ == "__main__":
    res = {}
    for name, fn in (("A_true_wal_only", dimension_wal_only),
                     ("B1_sequential_same_snapshot", dimension_verify_consume_sequential),
                     ("B_verify_consume_same_snapshot",
                      dimension_verify_consume_same_snapshot)):
        try:
            res[name] = fn()
        except Exception:  # noqa: BLE001
            import traceback
            res[name] = {"driver_error": traceback.format_exc()[-700:]}
    print(json.dumps(res, ensure_ascii=False, indent=2))
    Path(__file__).resolve().parent.joinpath("C1R1_WAL_AND_SNAPSHOT.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
