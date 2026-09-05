"""Isolated SQLite restore field trial. Never reads the installed EMH store."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
for entry in (ROOT, ROOT / "console", ROOT / "tests" / "runtime"):
    sys.path.insert(0, str(entry))

from readmodel_fixture_world import build_world
from runtime.engine import JournalEngine
from runtime.jcs import canonical_json


def manifest(root):
    root = Path(root).resolve()
    return {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def clone(seed, destination):
    seed, destination = Path(seed).resolve(), Path(destination).resolve()
    if destination.exists():
        raise ValueError("lab destination must be new")
    shutil.copytree(seed, destination)
    assert manifest(seed) == manifest(destination), "EXACT_SEED_COPY_MISMATCH"
    return destination


def freeze_seed(destination):
    destination = Path(destination)
    if destination.exists():
        raise ValueError("seed must be new")
    world = build_world(destination / "canonical")
    identity = world["ids"]
    world["eng"].close()
    world["proj"].close()
    (destination / "identity.json").write_text(
        json.dumps(identity, sort_keys=True), encoding="utf-8")
    return manifest(destination)


def oracle(engine):
    entities = {key: engine.state.get(key) for key in sorted(engine.state.entity_ids())}
    return {"state_digest": engine.state.aggregate_digest(),
            "entity_ids": sorted(entities), "canonical_json": canonical_json(entities),
            "revision": engine.canonical_revision(), "head": engine.head}


def opened(root, fast=False):
    engine = JournalEngine(str(Path(root) / "canonical"))
    start = time.perf_counter()
    if fast:
        from ingestion.projection_restore import open_canonical
        stats = open_canonical(engine, read_only=True, enabled=True)
    else:
        stats = engine.open(read_only=True)
    elapsed = (time.perf_counter() - start) * 1000
    try:
        return oracle(engine), {"total_ms": elapsed, **stats}
    finally:
        engine.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", required=True, type=Path)
    args = parser.parse_args()
    lab = args.lab.resolve()
    if ROOT.name != "Engineering-Memory-wt-sqlite-restore-fastpath":
        raise SystemExit("ISOLATED_WORKTREE_REQUIRED")
    if not lab.is_relative_to(ROOT / "sandbox") or lab.exists():
        raise SystemExit("NEW_ISOLATED_LAB_DIRECTORY_REQUIRED")
    lab.mkdir(parents=True)
    seed = lab / "seed"
    hashes = freeze_seed(seed)
    a, b = clone(seed, lab / "baseline"), clone(seed, lab / "experiment")
    left, ta = opened(a)
    right, tb = opened(b)
    assert left == right
    assert hashes == manifest(seed)
    result = {"seed_manifest": hashes, "differential": "EXACT",
              "baseline": ta, "experiment": tb, "prototype": False}
    (lab / "report.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps({"differential": "EXACT", "seed_files": len(hashes)}))


if __name__ == "__main__":
    main()
