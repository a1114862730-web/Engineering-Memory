"""Opt-in Package 4 benchmark/oracle on an isolated, frozen real-data copy.

Primary Python runs this file; --source-repo selects baseline or candidate code.
Only --lab is written. --prepare copies an explicit non-credential input set,
then doubles MEMORY history via the existing isolated Journal/Projection APIs.
One warmup and five measured calls per case; all metrics are integer units.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from unittest.mock import patch

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--source-repo", type=Path, required=True)
parser.add_argument("--primary", type=Path)
parser.add_argument("--lab", type=Path, required=True)
parser.add_argument("--prepare", action="store_true")
parser.add_argument("--label", default="before")
args = parser.parse_args()
sys.path[:0] = [str(args.source_repo), str(args.source_repo / "console")]
from console_runtime.canonical import CanonicalSession
from console_runtime.recall import RecallEngine
from console_runtime.health import build_health
from runtime.engine import JournalEngine
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.ids import new_event_id, ulid
from runtime.readmodel_builder import ReadModelBuilder
from runtime.sqlite_projection import SQLiteProjection

PROJECT = "project:engineering-memory"
QUERIES = ("canonical", "emh", "engineering memory", "工程记忆", "工程记忆库")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=True, indent=2), encoding="utf-8")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode()).hexdigest()


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prepare():
    args.lab.mkdir(parents=True, exist_ok=False)
    root = args.lab / "real"
    source = args.primary / "canonical-main"
    names = ("events.jsonl", "journal_head.json", "checkpoint_head.json",
             "canonical_projection.sqlite3", "fts5_discovery.sqlite3")
    pairs = [(source / n, root / "canonical" / n) for n in names]
    for name in ("checkpoints", "ingestion"):
        pairs += [(p, root / "canonical" / p.relative_to(source))
                  for p in (source / name).rglob("*") if p.is_file()]
    rm = args.primary / "readmodel" / "generated-v0.1"
    pairs += [(p, root / "readmodel" / p.relative_to(rm))
              for p in rm.rglob("*") if p.is_file()]
    run = args.primary / "console" / "run"
    pairs += [(run / n, root / "run" / n) for n in
              ("candidates.jsonl", "goal-ledger.jsonl", "project-registry.json")]
    # Raw copies require quiescent/checkpointed SQLite files. Never checkpoint source.
    for name in names[-2:]:
        wal = source / (name + "-wal")
        assert not wal.exists() or wal.stat().st_size == 0, "SOURCE_WAL_NOT_EMPTY"
    rows = []
    for src, dst in pairs:
        before = file_hash(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        assert before == file_hash(dst) == file_hash(src), "SNAPSHOT_DRIFT"
        rows.append({"source": str(src), "target": str(dst.relative_to(root)),
                     "sha256": before, "bytes": dst.stat().st_size})
    assert all(file_hash(Path(r["source"])) == r["sha256"] for r in rows), "SNAPSHOT_DRIFT"
    save(args.lab / "source-manifest.json", rows)
    scaled = args.lab / "scale2"
    shutil.copytree(root, scaled)
    data = str(scaled / "canonical")
    eng, proj = JournalEngine(data), SQLiteProjection(data)
    eng.open()
    proj.create()
    fts = Fts5DiscoveryIndex(data, projection=proj)
    try:
        memories = [json.loads(r["canonical_json"]) for r in proj.entities()
                    if r["entity_type"] == "MEMORY"]
        for entity in memories:
            entity["memory_id"] = "MEM-" + ulid()
            entity.pop("entity_digest", None)  # existing writer computes the new identity's digest
            event = eng.append_event(event_id=new_event_id(), event_type="ENTITY_CREATED",
                producer="INGESTOR", payload={"entity_type": "MEMORY",
                "entity_id": entity["memory_id"], "entity": entity})
            proj.apply_event(event)
        print(json.dumps({"scale2_memories_appended": len(memories)}), flush=True)
        proj.bind_checkpoint(eng.create_checkpoint())
        fts.rebuild()
        ReadModelBuilder(proj, output_dir=str(scaled / "readmodel")).build()
    finally:
        fts.close()
        proj.close()
        eng.close()
    print(json.dumps({"snapshot_files": len(rows), "snapshot_bytes": sum(r["bytes"] for r in rows),
                      "scale2_added_memories": len(memories)}), flush=True)


def normalize(case, value):
    value = json.loads(json.dumps(value))
    if case.startswith("RECALL"):
        value.pop("generated_at")  # recall.py explicitly declares its sole nonsemantic timestamp.
    if case == "READMODEL_BUILD_OR_OPEN":
        value["manifest"].pop("generated_at")
        manifest = json.loads(value["files"]["manifest.json"])
        manifest.pop("generated_at")
        value["files"]["manifest.json"] = manifest
    return value


def run():
    summary = {}
    for scale in ("real", "scale2"):
        root = args.lab / scale
        data = str(root / "canonical")
        engine = RecallEngine(data)
        with CanonicalSession(data) as canon:
            facts = {"canonical_revision": canon.canonical_revision(),
                     "checkpoint_identity": canon.projection.metadata(),
                    "fts_identity": canon.fts.metadata(),
                     "entities": len(canon.projection.entities()), "events": canon.sequence(),
                     "bytes": sum(p.stat().st_size for p in (root / "canonical").rglob("*") if p.is_file())}
            actions = {
                "RECALL_NORMAL_QUERY": lambda: engine.recall({"query": "canonical", "project_id": PROJECT}),
                "RECALL_QUERY_WITH_ALIAS_PATHS": lambda: engine.recall({"query": "恢复当前工程状态", "project_id": PROJECT}),
                "FTS_SINGLE_SEARCH": lambda: canon.fts.search(QUERIES[0]),
                "FTS_FIVE_SEARCH_SEQUENCE": lambda: (canon.fts.search_many(list(QUERIES))
                    if hasattr(canon.fts, "search_many") else [canon.fts.search(q) for q in QUERIES]),
                "READMODEL_BUILD_OR_OPEN": lambda: ReadModelBuilder(canon.projection).build(commit=False),
                "HEALTH": lambda: build_health(canonical_root_dir=root / "canonical",
                    run_dir_path=root / "run", readmodel_dir_path=root / "readmodel", project_id=PROJECT,
                    now="2026-09-08T00:00:00Z"),
            }
            for case, action in actions.items():
                oracle = action()  # warmup also freezes the semantic oracle before measured calls
                samples = []
                traces = []
                for n in range(5):
                    trace = []
                    def timed(cls, method):
                        original = getattr(cls, method)
                        def wrapper(obj, *a, **kw):
                            start = time.perf_counter_ns()
                            try:
                                return original(obj, *a, **kw)
                            finally:
                                item = {"call": cls.__name__ + "." + method,
                                    "ms": round((time.perf_counter_ns() - start) / 1000000)}
                                if cls is Fts5DiscoveryIndex and method == "health":
                                    item["projection_identity"] = obj._projection.metadata()
                                    item["fts_identity"] = obj.metadata()
                                trace.append(item)
                        return wrapper
                    with ExitStack() as stack:
                        methods = [(Fts5DiscoveryIndex, "health"),
                                            (Fts5DiscoveryIndex, "verify"),
                                            (Fts5DiscoveryIndex, "search"),
                                            (SQLiteProjection, "health"),
                                            (SQLiteProjection, "verify")]
                        if hasattr(Fts5DiscoveryIndex, "_search_validated"):
                            methods.append((Fts5DiscoveryIndex, "_search_validated"))
                        for cls, method in methods:
                            stack.enter_context(patch.object(cls, method, timed(cls, method)))
                        start = time.perf_counter_ns()
                        result = action()
                        samples.append(round((time.perf_counter_ns() - start) / 1000000))
                    assert normalize(case, result) == normalize(case, oracle), "NONDETERMINISTIC_ORACLE:" + case
                    traces.append(trace)
                    print(json.dumps({"label": args.label, "scale": scale, "case": case,
                                      "run": n + 1, "ms": samples[-1]}), flush=True)
                stripped = (["/generated_at"] if case.startswith("RECALL") else
                    ["/manifest/generated_at", "/files/manifest.json/generated_at"]
                    if case == "READMODEL_BUILD_OR_OPEN" else [])
                record = {"case": case, "scale": scale, "warmup_runs": 1, "measured_runs": 5,
                    "samples_ms": samples, "median_ms": int(statistics.median(samples)),
                    "min_ms": min(samples), "max_ms": max(samples), "traces": traces,
                    "data_size": facts, "raw_hash": digest(oracle),
                    "normalized_hash": digest(normalize(case, oracle)), "stripped_fields": stripped,
                    "strip_justification": "Only production-declared wall-clock generation timestamps; manifest file hashes/output_digest exclude manifest.json; no timing, status, ranking, budget or freshness fields removed."}
                key = scale + "-" + case
                save(args.lab / (args.label + "-" + key + "-oracle.json"), normalize(case, oracle))
                save(args.lab / (args.label + "-" + key + ".json"), record)
                summary[key] = record
    save(args.lab / (args.label + "-summary.json"), summary)


if __name__ == "__main__":
    if args.prepare:
        prepare()
    else:
        run()
