"""C1-R2：豁免 `require_current=False` 的调用点是否会把坏投影当权威使用。

事实（orchestrator.py 代码事实）：
  * `_context(..., require_current=False)` 只有 3 个调用点：
      490  health(project_id)      —— 其**职责就是报告**落后，不应因落后而抛错
      994  memory_work(...)        —— 写路径，正要修复落后投影
      1175 relation_work(...)      —— 写路径，relation commit 的 checkpoint 续跑
  * `_context` 在 require_current=False 下**仍然**从 CanonicalSession 读取
      resolve_project / active_project_room / rooms / canonical_revision / sequence。
  * 读侧（recall / context / inspect / discover / API）保持默认 True。

需要机器证明的只有一件事：豁免 **不等于** 把坏投影当权威用。
本驱动同时证明两侧：
  (1) 落后/被破坏的投影不阻断写路径（允许修复）；
  (2) 写路径的 scope 解析在投影缺失时**fail-closed**，不得凭坏投影继续。
"""
import json
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))
sys.path.insert(0, str(ROOT / "tests" / "runtime"))

from readmodel_fixture_world import build_world  # noqa: E402
from console_runtime.canonical import CanonicalSession  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402

OUT = {}


def _mutate(db, sql, params=()):
    conn = sqlite3.connect(db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def main():
    tmp = Path(tempfile.mkdtemp(prefix="c1r2-"))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    db = str(canonical / "canonical_projection.sqlite3")

    room_id = w["ids"]["active_room"]
    orch = OrchestratorGateway(canonical_root_dir=str(canonical))
    with sqlite3.connect(db) as c:
        row = c.execute(
            "SELECT canonical_json FROM canonical_entities WHERE entity_id=?",
            (room_id,)).fetchone()
    project_id = json.loads(row[0])["project_id"]
    OUT["project_id"] = project_id
    OUT["room_id"] = room_id

    # --- 武器化 1：抹掉 room 表内容（投影不再能解析 ACTIVE room）---
    _mutate(db, "DELETE FROM canonical_entities WHERE entity_type='ROOM'")
    try:
        ctx = orch._context(project_id, require_current=False)
        OUT["weapon1_exempt_context"] = {
            "returned": True,
            "room_ids": ctx[1].get("room_ids"),
            "note": "exempt path returned a scope even though the projection "
                    "no longer contains any room",
        }
    except Exception as exc:  # noqa: BLE001
        OUT["weapon1_exempt_context"] = {
            "returned": False,
            "fail_closed": True,
            "error": type(exc).__name__,
            "message": str(exc)[:200],
        }

    # 读侧必须同样拒绝（或更严）
    try:
        with CanonicalSession(str(canonical)) as s:
            s.require_current_projection()
            OUT["weapon1_read_side"] = {"blocked": False}
    except Exception as exc:  # noqa: BLE001
        OUT["weapon1_read_side"] = {
            "blocked": True, "error": type(exc).__name__, "code": getattr(exc, "code", None)}

    # --- 武器化 2：删一条实体（集合级损伤），写路径是否仍可继续 ---
    with sqlite3.connect(db) as c:
        victim = c.execute(
            "SELECT entity_id FROM canonical_entities WHERE entity_type='MEMORY'"
            " ORDER BY entity_id LIMIT 1").fetchone()
    if victim:
        _mutate(db, "DELETE FROM canonical_entities WHERE entity_id=?", (victim[0],))
        OUT["weapon2_victim"] = victim[0]
        try:
            ctx = orch._context(project_id, require_current=False)
            OUT["weapon2_exempt_context_continues"] = bool(ctx[1].get("room_ids"))
        except Exception as exc:  # noqa: BLE001
            OUT["weapon2_exempt_context_continues"] = {
                "error": type(exc).__name__, "message": str(exc)[:200]}
        with sqlite3.connect(db) as c:
            OUT["weapon2_row_gone"] = c.execute(
                "SELECT COUNT(*) FROM canonical_entities WHERE entity_id=?",
                (victim[0],)).fetchone()[0] == 0

    # --- 武器化 3：读侧是否仍被门拦住（不得因写侧豁免而漏）---
    try:
        with CanonicalSession(str(canonical)) as s:
            gate = s.read_gate()
            OUT["weapon3_read_gate"] = gate[0]
    except Exception as exc:  # noqa: BLE001
        OUT["weapon3_read_gate"] = {"error": type(exc).__name__,
                                    "detail": str(exc)[:200]}

    # --- 武器化 4：投影**仅落后**（Journal 前进，投影没重建）---
    # 这才是写侧豁免真正允许的场景：写路径正要修复落后投影。
    from runtime.engine import JournalEngine
    eng = JournalEngine(str(canonical))
    eng.open(read_only=False)
    try:
        # 复制一条真实 ENTITY_CREATED 事件的 payload 作为模板，保证 envelope 合法
        import copy as _copy
        tpl = None
        for ev in eng.journal.events:
            p = ev.get("payload") or {}
            if (ev.get("event_type") == "ENTITY_CREATED"
                    and p.get("entity_type") == "MEMORY"):
                tpl = _copy.deepcopy(p)
        if tpl is None:
            raise SystemExit("no ENTITY_CREATED template event in journal")
        import os as _os, time as _time
        _AL = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
        _ts = int(_time.time() * 1000)
        _ulid = "".join(_AL[(_ts >> (45 - 5 * _i)) & 31] for _i in range(10))
        _ulid += "".join(_AL[b & 31] for b in _os.urandom(16))[:16]
        new_id = "MEM-" + _ulid
        tpl["entity_id"] = new_id
        _evt_ulid = _ulid
        ent = tpl["entity"]
        ent.pop("entity_digest", None)
        ent["memory_id"] = new_id
        eng.append_event("EVT-" + _evt_ulid, "ENTITY_CREATED",
                         tpl, "REPAIR_TOOL")
    finally:
        eng.close()
    try:
        ctx = orch._context(project_id, require_current=False)
        OUT["weapon4_exempt_context_resolves"] = {
            "returned": True, "room_ids": ctx[1].get("room_ids"),
            "note": "write path may proceed to repair the lagging projection"},
    except Exception as exc:  # noqa: BLE001
        OUT["weapon4_exempt_context_resolves"] = {
            "returned": False, "error": type(exc).__name__,
            "message": str(exc)[:200]}
    with CanonicalSession(str(canonical)) as s:
        OUT["weapon4_read_gate_on_lagging_projection"] = s.read_gate()[0]
    try:
        with CanonicalSession(str(canonical)) as s:
            s.require_current_projection()
            OUT["weapon4_read_side_blocked"] = False
    except Exception as exc:  # noqa: BLE001
        OUT["weapon4_read_side_blocked"] = {
            "blocked": True, "code": getattr(exc, "code", None)}

    OUT["write_path_trusts_bad_projection"] = bool(
        OUT.get("weapon1_exempt_context", {}).get("returned"))
    print(json.dumps(OUT, ensure_ascii=False, indent=2))
    (Path(__file__).resolve().parent / "C1R2_EXEMPTION_AUDIT.json").write_text(
        json.dumps(OUT, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        raise SystemExit(2)

