"""C1-R1 reproduction driver - attack the CURRENT read gate on the correction baseline.

Runs the card's required experiments against a real isolated world and records the
actual consequence for each, BEFORE any fix is written. Attacks target the state
the real query path consumes (the live SQLite projection), not a decoy.

Card experiments (§2.1):
  1 same-generation, undamaged        -> query must succeed (proving refusal is not enough)
  2 journal advances, projection lags -> must not be labelled current
  3 delete an entity, metadata untouched
  4 insert an entity not in authority
  5 delete one + insert one (same count)
  6 rewrite content and recompute the row digest
  7 repeat 3-6 after cache warm-up
  8 same-process request switch / cross-connection commit / reopen
  9 normal rebuild -> query recovers
"""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.jcs import jcs_sha256_hex  # noqa: E402
from console_runtime.canonical import (  # noqa: E402
    CanonicalSession, _PROJECTION_ATTESTATION_CACHE,
    READ_GATE_OK, READ_GATE_STALE, READ_GATE_INTEGRITY, READ_GATE_ABSENT,
)

STATE_NAMES = {READ_GATE_OK: "OK", READ_GATE_STALE: "STALE_PROJECTION",
               READ_GATE_INTEGRITY: "PROJECTION_INTEGRITY_FAILED",
               READ_GATE_ABSENT: "NO_PROJECTION"}

report = {"cases": {}}


def snapshot_files(root):
    """Identity witnesses for every projection-related file (main, -wal, -shm)."""
    out = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(root / "canonical_projection.sqlite3") + suffix)
        if p.is_file():
            st = p.stat()
            out[p.name] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
        else:
            out[Path(str(root / "canonical_projection.sqlite3") + suffix).name] = None
    return out


def gate(root):
    with CanonicalSession(str(root)) as s:
        state, detail = s.read_gate()
    return STATE_NAMES.get(state, state), detail


def world(prefix):
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    f = Fts5DiscoveryIndex(str(canonical))
    f.rebuild()
    f.close()
    return tmp, canonical


def mutate(canonical, sql, params=()):
    """Mutate through a fresh writer connection so WAL semantics are real."""
    conn = sqlite3.connect(str(canonical / "canonical_projection.sqlite3"))
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def first_memory(canonical):
    conn = sqlite3.connect(str(canonical / "canonical_projection.sqlite3"))
    try:
        row = conn.execute(
            "SELECT entity_id, canonical_json, entity_digest FROM canonical_entities "
            "WHERE entity_type='MEMORY' ORDER BY entity_id LIMIT 1").fetchone()
    finally:
        conn.close()
    return row


# ---------------------------------------------------------------- case 1
_t, canonical = world("c1-ok-")
before = snapshot_files(canonical)
state, detail = gate(canonical)
report["cases"]["1_same_generation_undamaged"] = {
    "gate": state, "expected": "OK", "correct": state == "OK",
    "journal_seq": detail.get("journal_sequence"),
    "projection_seq": detail.get("projection_last_applied_sequence"),
    "files": before,
}

# ---------------------------------------------------------------- case 3
_t, canonical = world("c1-del-")
gate(canonical)                                   # warm the attestation cache
cache_before = len(_PROJECTION_ATTESTATION_CACHE)
target = first_memory(canonical)
before = snapshot_files(canonical)
mutate(canonical, "DELETE FROM canonical_entities WHERE entity_id=?", (target[0],))
after = snapshot_files(canonical)
state, detail = gate(canonical)
report["cases"]["3_delete_entity_metadata_untouched"] = {
    "deleted": target[0],
    "gate": state, "expected": "NOT OK (row set incomplete)",
    "correct": state != "OK",
    "main_file_identity_unchanged": before["canonical_projection.sqlite3"] == after["canonical_projection.sqlite3"],
    "wal_changed": before["canonical_projection.sqlite3-wal"] != after["canonical_projection.sqlite3-wal"],
    "files_before": before, "files_after": after,
    "cache_size_before": cache_before,
}

# ---------------------------------------------------------------- case 4
_t, canonical = world("c1-ins-")
gate(canonical)
src = first_memory(canonical)
before = snapshot_files(canonical)
entity = json.loads(src[1])
new_id = "MEM-INJECTED000000000000000000"
entity["memory_id"] = new_id
blob = json.dumps(entity, ensure_ascii=False)
mutate(canonical,
       "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
       " canonical_json, entity_digest, created_sequence, updated_sequence)"
       " VALUES (?,?,?,?,?,?,?)",
       (new_id, "MEMORY", "0.1", blob, jcs_sha256_hex(entity), 1, 1))
after = snapshot_files(canonical)
state, detail = gate(canonical)
report["cases"]["4_insert_unauthorised_entity"] = {
    "inserted": new_id, "gate": state, "expected": "NOT OK",
    "correct": state != "OK",
    "main_file_identity_unchanged": before["canonical_projection.sqlite3"] == after["canonical_projection.sqlite3"],
}

# ---------------------------------------------------------------- case 5
_t, canonical = world("c1-swap-")
gate(canonical)
rows = None
conn = sqlite3.connect(str(canonical / "canonical_projection.sqlite3"))
try:
    rows = conn.execute("SELECT COUNT(*) FROM canonical_entities").fetchone()[0]
finally:
    conn.close()
src = first_memory(canonical)
before = snapshot_files(canonical)
mutate(canonical, "DELETE FROM canonical_entities WHERE entity_id=?", (src[0],))
entity = json.loads(src[1])
new_id = "MEM-SWAP0000000000000000000000"
entity["memory_id"] = new_id
mutate(canonical,
       "INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
       " canonical_json, entity_digest, created_sequence, updated_sequence)"
       " VALUES (?,?,?,?,?,?,?)",
       (new_id, "MEMORY", "0.1", json.dumps(entity, ensure_ascii=False),
        jcs_sha256_hex(entity), 1, 1))
conn = sqlite3.connect(str(canonical / "canonical_projection.sqlite3"))
try:
    rows_after = conn.execute("SELECT COUNT(*) FROM canonical_entities").fetchone()[0]
finally:
    conn.close()
after = snapshot_files(canonical)
state, detail = gate(canonical)
report["cases"]["5_equal_count_swap"] = {
    "rows_before": rows, "rows_after": rows_after,
    "count_unchanged": rows == rows_after,
    "gate": state, "expected": "NOT OK", "correct": state != "OK",
    "main_file_identity_unchanged": before["canonical_projection.sqlite3"] == after["canonical_projection.sqlite3"],
}

# ---------------------------------------------------------------- case 6
_t, canonical = world("c1-poison-")
gate(canonical)
src = first_memory(canonical)
entity = json.loads(src[1])
entity["claim"] = "POISONED_CLAIM_NOT_IN_JOURNAL"
mutate(canonical,
       "UPDATE canonical_entities SET canonical_json=?, entity_digest=? WHERE entity_id=?",
       (json.dumps(entity, ensure_ascii=False), jcs_sha256_hex(entity), src[0]))
state, detail = gate(canonical)
report["cases"]["6_rewrite_content_and_recompute_digest"] = {
    "gate": state, "expected": "NOT OK (authority comparison, not self-consistency)",
    "correct": state != "OK",
}

# ---------------------------------------------------------------- case 2
_t, canonical = world("c1-lag-")
from runtime.engine import JournalEngine  # noqa: E402
from runtime.ids import new_event_id, ulid  # noqa: E402
gate(canonical)                                   # heat the content cache first
eng = JournalEngine(str(canonical))
eng.open()
try:
    template = None
    for ev in eng.journal.events:
        if ev["event_type"] == "ENTITY_CREATED" and ev["payload"]["entity_type"] == "MEMORY":
            template = ev["payload"]["entity"]
            break
    e = dict(template)
    e["memory_id"] = "MEM-" + ulid()
    e.pop("entity_digest", None)
    eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED", producer="INGESTOR",
                     payload={"entity_type": "MEMORY", "entity_id": e["memory_id"], "entity": e})
    eng.create_checkpoint()
finally:
    eng.close()
state, detail = gate(canonical)
report["cases"]["2_journal_ahead_projection_lag_with_warm_cache"] = {
    "gate": state, "expected": "STALE_PROJECTION", "correct": state == "STALE_PROJECTION",
    "journal_seq": detail.get("journal_sequence"),
    "projection_seq": detail.get("projection_last_applied_sequence"),
}

_path = Path(sys.argv[1])
_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
summary = {k: {"gate": v["gate"], "expected": v["expected"], "correct": v["correct"]}
           for k, v in report["cases"].items()}
print(json.dumps(summary, indent=2, ensure_ascii=False))
