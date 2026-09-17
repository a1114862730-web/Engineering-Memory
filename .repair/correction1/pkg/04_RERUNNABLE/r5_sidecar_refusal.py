"""并发读被 READ_SNAPSHOT_UNAVAILABLE 拒绝：是瞬时还是粘滞？

事实：并发写线程存在时，60 次读全部被
  ProjectionReadOnlyError: READ_SNAPSHOT_UNAVAILABLE:
  unsafe SQLite projection recovery sidecar state
拒绝（门因此从未放行）。需要区分两种解释：

  H1 粘滞：一旦出现脏 sidecar，此后**不再有**任何诚实读能通过（需要人工 rebuild）。
  H2 瞬时：写线程停止后，下一次诚实读即可通过。

本驱动先制造并发写入，再停写，然后在**不做任何 rebuild** 的前提下反复诚实读；
若恢复 OK 则 H2 成立（瞬时），若始终拒绝则 H1 成立（粘滞）。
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
from console_runtime.canonical import CanonicalSession  # noqa: E402


def main():
    tmp = Path(tempfile.mkdtemp(prefix="c1r1b-sidecar-"))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    db = str(canonical / "canonical_projection.sqlite3")
    victim = w["ids"]["mem_c"]

    conn = sqlite3.connect(db)
    try:
        src = conn.execute(
            "SELECT canonical_json, entity_digest FROM canonical_entities WHERE entity_id=?",
            (victim,)).fetchone()
    finally:
        conn.close()
    entity = json.loads(src[0])

    out = {"honest_read_before": None, "during_writes": {}, "after_writes": None}

    with CanonicalSession(str(canonical)) as s:
        out["honest_read_before"] = s.read_gate()[0]

    stop = threading.Event()
    writes = {"n": 0, "errors": []}

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            e = dict(entity)
            e["memory_id"] = ("MEM-" + "01M2R1F8FD" + ("%012d" % i))[:30]
            c = sqlite3.connect(db, timeout=5.0)
            try:
                c.execute("UPDATE canonical_entities SET canonical_json=?, entity_digest=?"
                          " WHERE entity_id=?",
                          (json.dumps(e, ensure_ascii=False), jcs_sha256_hex(e), victim))
                c.commit()
                writes["n"] += 1
            except Exception as exc:  # noqa: BLE001
                writes["errors"].append("%s: %s" % (type(exc).__name__, str(exc)[:70]))
            finally:
                c.close()
            time.sleep(0.002)

    t = threading.Thread(target=writer, daemon=True)
    t.start()
    sidecar = list(canonical.glob("*recovery*")) + list(canonical.glob("*sidecar*"))
    during = {}
    for _ in range(12):
        try:
            with CanonicalSession(str(canonical)) as s:
                st = s.read_gate()[0]
        except Exception as exc:  # noqa: BLE001
            st = "%s: %s" % (type(exc).__name__, str(exc)[:80])
        during[st] = during.get(st, 0) + 1
        time.sleep(0.01)
    sidecar_during = [p.name for p in (list(canonical.glob("*recovery*"))
                                       + list(canonical.glob("*sidecar*")))]
    stop.set()
    t.join(timeout=10)
    out["during_writes"] = during
    out["writes"] = writes
    out["sidecar_before"] = [p.name for p in sidecar]
    out["sidecar_during"] = sidecar_during

    # 关键：停写后，**不做 rebuild**，反复诚实读
    after = {}
    for _ in range(12):
        try:
            with CanonicalSession(str(canonical)) as s:
                st = s.read_gate()[0]
        except Exception as exc:  # noqa: BLE001
            st = "%s: %s" % (type(exc).__name__, str(exc)[:80])
        after[st] = after.get(st, 0) + 1
        time.sleep(0.05)
    out["after_writes"] = after
    out["sidecar_after"] = [p.name for p in (list(canonical.glob("*recovery*"))
                                             + list(canonical.glob("*sidecar*")))]

    refused_after = all(k.startswith("ProjectionReadOnlyError") for k in after)
    ok_after = any(k == "OK" for k in after)
    out["verdict"] = ("H1_STICKY" if refused_after else
                      ("H2_TRANSIENT" if ok_after else "MIXED"))
    out["assessment"] = (
        "停写后仍全部被拒 => 一旦出现脏 sidecar，诚实读需人工 rebuild 才能恢复；"
        "这是可用性代价（fail-closed 的代价），并**不**构成读到坏数据的风险。"
        if refused_after else
        "停写后恢复 => 拒绝是瞬时的，随写线程停止自行消失。")

    print(json.dumps(out, ensure_ascii=False, indent=2))
    Path(__file__).resolve().parent.joinpath("C1R1_SIDECAR_REFUSAL.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
