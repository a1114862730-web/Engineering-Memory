"""Verify PRAGMA data_version semantics in THIS project before relying on it.

The card explicitly warns about its scope (same connection, different times; the
connection's own commits do not bump it). So measure it in the exact shape the
read gate would use:

  a fresh writer connection commits projection mutations
      -> does a long-lived READER connection observe data_version change?

Also confirm:
  * it can be read while a read transaction is open (the projection pins one),
  * it is cheap,
  * the reader's OWN commits do not bump it (documented caveat, must not matter
    here because the projection reader never commits).
"""
import json
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="dv-"))
canonical = tmp / "canonical"
w = build_world(canonical)
w["eng"].close()
w["proj"].close()
f = Fts5DiscoveryIndex(str(canonical))
f.rebuild()
f.close()
db = canonical / "canonical_projection.sqlite3"

out = {}

# project-style reader: read_only projection with its own connection
proj = SQLiteProjection(str(canonical), read_only=True)
proj.open()

def reader_dv():
    conn = proj._conn
    t0 = time.perf_counter()
    val = conn.execute("PRAGMA data_version").fetchone()[0]
    return val, (time.perf_counter() - t0) * 1000

dv0, ms0 = reader_dv()
out["reader_open"] = {"data_version": dv0, "read_ms": round(ms0, 3)}
out["journal_mode"] = proj.journal_mode()

# external writer connection mutates (DELETE -> typically main-file write)
conn = sqlite3.connect(str(db))
try:
    conn.execute("DELETE FROM canonical_entities WHERE entity_id = "
                 "(SELECT entity_id FROM canonical_entities ORDER BY entity_id LIMIT 1)")
    conn.commit()
finally:
    conn.close()
out["main_file_bytes"] = db.stat().st_size
dv1, ms1 = reader_dv()
out["after_external_delete"] = {"data_version": dv1, "read_ms": round(ms1, 3),
                                "changed": dv1 != dv0}

# external INSERT as well
conn = sqlite3.connect(str(db))
try:
    row = conn.execute("SELECT entity_type, schema_version, canonical_json, entity_digest "
                       "FROM canonical_entities LIMIT 1").fetchone()
    conn.execute("INSERT INTO canonical_entities (entity_id, entity_type, schema_version,"
                 " canonical_json, entity_digest, created_sequence, updated_sequence)"
                 " VALUES (?,?,?,?,?,?,?)",
                 ("MEM-DVPROBE000000000000000000", row[0], row[1], row[2], row[3], 1, 1))
    conn.commit()
finally:
    conn.close()
dv2, ms2 = reader_dv()
out["after_external_insert"] = {"data_version": dv2, "read_ms": round(ms2, 3),
                                "changed": dv2 != dv1}

# can it be read inside an explicit read transaction (snapshot pinned)?
try:
    conn = proj._conn
    conn.execute("BEGIN")
    conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
    inside = conn.execute("PRAGMA data_version").fetchone()[0]
    conn.execute("ROLLBACK")
    out["readable_inside_read_txn"] = {"value": inside, "ok": True}
except sqlite3.Error as exc:
    out["readable_inside_read_txn"] = {"ok": False, "error": str(exc)[:160]}

# WAL sidecar present?
for suffix in ("", "-wal", "-shm"):
    p = Path(str(db) + suffix)
    out.setdefault("files", {})[p.name] = p.stat().st_size if p.is_file() else None

proj.close()
print(json.dumps(out, indent=2, ensure_ascii=False))
