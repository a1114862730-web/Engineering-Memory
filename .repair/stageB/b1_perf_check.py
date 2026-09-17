"""Stage B1 performance check - cost introduced by the read gate.

Measures, at several world sizes:
  * read_gate() cold (cache miss -> full projection attestation) and warm
  * projection.verify() alone
  * the number of entities touched, so the growth can be attributed

The gate must not turn a read into an unbounded cost.
"""
import json
import sys
import tempfile
import time
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world, make_memory  # noqa: E402
from runtime.engine import JournalEngine  # noqa: E402
from runtime.ids import new_event_id, ulid  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402
from console_runtime.canonical import (  # noqa: E402
    CanonicalSession, _PROJECTION_ATTESTATION_CACHE,
)

SIZES = [int(x) for x in (sys.argv[1:] or [50, 200, 800])]
rows = []

for n in SIZES:
    tmp = Path(tempfile.mkdtemp(prefix="b1perf-"))
    canonical = tmp / "canonical"
    world = build_world(canonical)
    eng, proj = world["eng"], world["proj"]

    # clone an existing entity n/10 times per entity, to grow the projection
    template = None
    for row in proj.entities():
        if row["entity_type"] == "MEMORY":
            template = json.loads(row["canonical_json"])
            break
    added = 0
    for _ in range(n):
        entity = dict(template)
        entity["memory_id"] = "MEM-" + ulid()
        entity.pop("entity_digest", None)
        eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED",
                         producer="INGESTOR",
                         payload={"entity_type": "MEMORY",
                                  "entity_id": entity["memory_id"],
                                  "entity": entity})
        added += 1
    eng.create_checkpoint()
    events = list(eng.journal.events)
    checkpoint = eng.checkpoints.latest
    proj.apply_events([e for e in events
                       if e["sequence_number"] > proj.metadata()["last_applied_sequence"]])
    proj.bind_checkpoint(checkpoint)
    eng.close()
    proj.close()

    p = SQLiteProjection(str(canonical), read_only=True)
    p.open()
    entity_count = len(p.entities())
    t0 = time.perf_counter()
    ok, problems = p.verify()
    verify_ms = (time.perf_counter() - t0) * 1000
    p.close()

    _PROJECTION_ATTESTATION_CACHE.clear()
    with CanonicalSession(str(canonical)) as s:
        t0 = time.perf_counter()
        state, detail = s.read_gate()
        cold_ms = (time.perf_counter() - t0) * 1000
        t0 = time.perf_counter()
        s.read_gate()
        warm_ms = (time.perf_counter() - t0) * 1000
    rows.append({"added_entities": added, "projection_entities": entity_count,
                 "verify_ms": round(verify_ms, 1),
                 "read_gate_cold_ms": round(cold_ms, 1),
                 "read_gate_warm_ms": round(warm_ms, 1),
                 "state": state, "content_verified": detail.get("projection_content_verified")})

doc = {"artifact": "READ_GATE_COST", "rows": rows,
       "note": ("read_gate() cold includes one projection.verify(); warm hits the "
                "cache keyed on the projection file identity + journal sequence.")}
Path(sys.argv[0]).with_suffix(".json").write_text(
    json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
print(json.dumps(doc, indent=2, ensure_ascii=False))
