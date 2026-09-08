"""Opt-in isolated real-history benchmark; never writes the source workspace.

Run with the Primary Python and --help. Results contain hashes/metrics only.
Every timed case uses a fresh process, one warmup, and five measured calls.
The oracle strips no fields: read surfaces here have no dynamic output fields.
2x/4x scale Candidate and Goal Ledger history, retaining exact Receipt bytes
and the fixed Canonical snapshot; they do not simulate new Canonical commits.
"""
import argparse
import ctypes
import gc
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from contextlib import ExitStack
from unittest.mock import patch

source_parser = argparse.ArgumentParser(add_help=False)
source_parser.add_argument("--source-repo", type=Path, default=Path(__file__).resolve().parents[2])
source_args, _ = source_parser.parse_known_args()
REPO = source_args.source_repo.resolve()
sys.path[:0] = [str(REPO), str(REPO / "console")]
from console_runtime.bootstrap import restore_engineering_context
from console_runtime.candidate_store import CandidateStore, candidate_digest
from console_runtime.canonical import CanonicalSession
from console_runtime.goal_ledger import GoalLedgerStore, _new_event_id, calculate_event_digest
from console_runtime.orchestrator import OrchestratorGateway

PROJECT = "project:engineering-memory"
GOAL = "GOAL-EMH-PRODUCT-CONSOLIDATION-AND-SELF-SERVICE-READINESS-1"
CASES = ("BOOTSTRAP", "GOAL_EVIDENCE", "EXACT_GOAL_LOOKUP",
         "PROJECTION_INPUT_BUILD_ONLY", "CANDIDATE_STORE_ALL")


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=True, indent=2), encoding="utf-8")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode()).hexdigest()


def manifest(root):
    return {str(p.relative_to(root)).replace("\\", "/"): {
        "bytes": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
        for p in sorted(root.rglob("*")) if p.is_file()}


def prepare(primary, lab):
    lab.mkdir(parents=True, exist_ok=False)
    snapshot = lab / "real"
    canonical = snapshot / "canonical"
    run = snapshot / "run"
    canonical.mkdir(parents=True)
    run.mkdir()
    sources = []
    for name in ("checkpoints", "ingestion", "readmodel-candidate"):
        source = primary / "canonical-main" / name
        if source.is_dir():
            sources.extend((p, canonical / name / p.relative_to(source))
                           for p in source.rglob("*") if p.is_file())
    for name in ("events.jsonl", "journal_head.json", "checkpoint_head.json",
                 "canonical_projection.sqlite3", "fts5_discovery.sqlite3"):
        sources.append((primary / "canonical-main" / name, canonical / name))
    for name in ("candidates.jsonl", "goal-ledger.jsonl", "project-registry.json"):
        sources.append((primary / "console" / "run" / name, run / name))
    source = primary / "readmodel" / "generated-v0.1"
    sources.extend((p, snapshot / "readmodel" / p.relative_to(source))
                   for p in source.rglob("*") if p.is_file())
    evidence = []
    for source, target in sources:
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        after = hashlib.sha256(source.read_bytes()).hexdigest()
        assert before == after == hashlib.sha256(target.read_bytes()).hexdigest(), "SNAPSHOT_DRIFT"
        evidence.append({"source": str(source), "target": str(target.relative_to(snapshot)),
                         "sha256": before, "bytes": target.stat().st_size})
    # Verify the whole captured set again, catching cross-file changes mid-copy.
    assert all(hashlib.sha256(Path(row["source"]).read_bytes()).hexdigest()
               == row["sha256"] for row in evidence), "SNAPSHOT_DRIFT"
    save(lab / "snapshot-manifest.json", evidence)
    original_candidates = [json.loads(s) for s in (run / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if s.strip()]
    original_events = [json.loads(s) for s in (run / "goal-ledger.jsonl").read_text(encoding="utf-8").splitlines() if s.strip()]
    for factor in (2, 4):
        scaled = lab / ("scale%d" % factor)
        scaled.mkdir()
        rows, events = [], []
        for n in range(factor):
            for source in original_candidates:
                row = json.loads(json.dumps(source))
                if n:
                    row["candidate_id"] += "-SCALE%d" % n
                    row["candidate_digest"] = candidate_digest(row)
                rows.append(row)
            for source in original_events:
                row = dict(source)
                if n:
                    if "candidate_ref" not in row:
                        continue  # Receipt identity stays exact; don't duplicate its event.
                    row["candidate_ref"] += "-SCALE%d" % n
                    row["event_id"] = _new_event_id(row)
                    row["digest"] = calculate_event_digest(row)
                events.append(row)
        for name, data in (("candidates.jsonl", rows), ("goal-ledger.jsonl", events)):
            (scaled / name).write_text("\n".join(json.dumps(x, ensure_ascii=True) for x in data) + "\n", encoding="utf-8")
        shutil.copyfile(run / "project-registry.json", scaled / "project-registry.json")
    print(json.dumps({"snapshot_files": len(evidence), "snapshot_bytes": sum(x["bytes"] for x in evidence),
                      "candidates": len(original_candidates), "ledger_events": len(original_events)}), flush=True)


def gateway_for(lab, scale):
    root = lab / "real"
    run = root / "run" if scale == 1 else lab / ("scale%d" % scale)
    return OrchestratorGateway(canonical_root_dir=root / "canonical",
                               run_dir_path=run, readmodel_dir_path=root / "readmodel")


def peak_memory():
    if os.name != "nt":
        return None
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong)] + [
            (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
             "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
             "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.PeakWorkingSetSize


def actions(gateway):
    return {
        "BOOTSTRAP": lambda: restore_engineering_context(gateway, PROJECT),
        "GOAL_EVIDENCE": lambda: gateway.inspect(kind="goal_evidence", project_id=PROJECT, identifier=GOAL),
        "EXACT_GOAL_LOOKUP": lambda: gateway.inspect(kind="exact_lookup", project_id=PROJECT, identifier=GOAL),
        "PROJECTION_INPUT_BUILD_ONLY": lambda: gateway.goal_ledger.projection_inputs(PROJECT),
        "CANDIDATE_STORE_ALL": gateway.write_loop.store.all,
    }


def counts(gateway):
    candidates = GoalLedgerStore._load_candidates(gateway.goal_ledger.candidates_path)
    with CanonicalSession(gateway.data_dir) as canon:
        return {"candidates": len(candidates),
                "source_reports": len({((c.get("intake_source") or {}).get("fetch") or {}).get("report_id")
                                       for c in candidates.values()} - {None}),
                "receipts": len({((c.get("intake_source") or {}).get("fetch") or {}).get("report_id")
                                 for c in candidates.values()
                                 if str(((c.get("intake_source") or {}).get("fetch") or {}).get("report_id")).startswith("EFR-")}),
                "ledger_events": len(list(gateway.goal_ledger.iter_events())),
                "journal_events": canon.sequence(), "entities": len(canon.projection.entities()),
                "canonical_revision": canon.canonical_revision()}


def measure(args):
    gateway = gateway_for(args.lab, args.scale)
    action = actions(gateway)[args.case]
    action()
    samples = []
    for n in range(5):
        gc.collect()
        start = time.perf_counter_ns()
        result = action()
        samples.append(round((time.perf_counter_ns() - start) / 1000000))
        if args.case == "BOOTSTRAP":
            assert result["status"] == "ENGINEERING_CONTEXT_READY", result.get("reason")
        elif args.case in ("GOAL_EVIDENCE", "EXACT_GOAL_LOOKUP"):
            assert result["status"] == "OK", result.get("status")
        del result
        print(json.dumps({"case": args.case, "run": n + 1, "ms": samples[-1]}), flush=True)
    peak = peak_memory()
    save(args.output, {"case": args.case, "scale": args.scale, "warmup_runs": 1,
         "measured_runs": 5, "samples_ms": samples, "median_ms": int(statistics.median(samples)),
         "min_ms": min(samples), "max_ms": max(samples), "peak_working_set_bytes": peak,
         "input_counts": counts(gateway), "python": sys.version, "executable": sys.executable,
         "source_repo": str(REPO), "projection_restore_enabled": False,
         "source_hashes": {name: hashlib.sha256((REPO / "console" / "console_runtime" / name).read_bytes()).hexdigest()
                           for name in ("candidate_store.py", "goal_ledger.py")},
         "head": subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"], text=True).strip()})


def oracle(args):
    gateway = gateway_for(args.lab, args.scale)
    outputs = {name: fn() for name, fn in actions(gateway).items()}
    outputs["CURRENT_CONTEXT"] = outputs["BOOTSTRAP"]["current_context"]["projection"]
    outputs["GOAL_CURRENT"] = gateway.inspect(kind="goal_current", project_id=PROJECT)
    outputs["GOAL_HISTORY"] = gateway.inspect(kind="goal_history", project_id=PROJECT, identifier=GOAL)
    outputs["MISSING_GOAL"] = gateway.inspect(kind="goal_evidence", project_id=PROJECT, identifier="GOAL-ABSENT-PACKAGE3")
    outputs["MISSING_EXACT"] = gateway.inspect(kind="exact_lookup", project_id=PROJECT, identifier="GOAL-ABSENT-PACKAGE3")
    refs = outputs["GOAL_EVIDENCE"]["result"]
    save(args.output, {"stripped_dynamic_fields": [], "input_counts": counts(gateway),
         "normalized_output_hashes": {name: digest(value) for name, value in outputs.items()},
         "ordered_identity_lists": {key: value for key, value in refs.items() if key.endswith("refs") or key == "canonical_revisions"},
         "source_selection": outputs["CURRENT_CONTEXT"],
         "bootstrap_status": outputs["BOOTSTRAP"]["status"],
         "error_evidence_gap_behavior": {name: outputs[name] for name in ("MISSING_GOAL", "MISSING_EXACT")}})
    print(json.dumps({"oracle": str(args.output), "bootstrap_status": outputs["BOOTSTRAP"]["status"]}), flush=True)


def profile(args):
    """Separate instrumentation pass; nested durations must not be added."""
    from console_runtime import candidate_store, goal_ledger, receipt_schema
    gateway = gateway_for(args.lab, args.scale)
    metrics = {}
    def wrap(name, original):
        def measured(*pos, **kw):
            started = time.perf_counter_ns()
            value = original(*pos, **kw)
            row = metrics.setdefault(name, {"calls": 0, "inclusive_ns": 0,
                                           "serialized_bytes": 0})
            row["calls"] += 1
            row["inclusive_ns"] += time.perf_counter_ns() - started
            if isinstance(value, str):
                row["serialized_bytes"] += len(value.encode("utf-8"))
            return value
        return measured
    with ExitStack() as stack:
        targets = [
                (candidate_store, "canonical_json", "candidate_copy_serialization"),
                (goal_ledger, "canonical_json", "ledger_serialization"),
                (receipt_schema, "canonical_json", "receipt_normalization_serialization"),
                (CandidateStore, "all", "CandidateStore.all"),
                (CandidateStore, "_load", "CandidateStore._load"),
                (GoalLedgerStore, "projection_inputs", "projection_inputs"),
                (GoalLedgerStore, "_resolve_receipt", "resolve_receipt")]
        copy_module = sys.modules.get("console_runtime.json_snapshot")
        if copy_module is not None:
            targets.append((copy_module, "canonical_json", "snapshot_key_scalar_serialization"))
        for module, attr, name in targets:
            stack.enter_context(patch.object(module, attr, wrap(name, getattr(module, attr))))
        with gateway.write_loop.store.measure_io() as io:
            started = time.perf_counter_ns()
            result = actions(gateway)[args.case]()
            elapsed = round((time.perf_counter_ns() - started) / 1000000)
    summary = {}
    for name, row in metrics.items():
        summary[name] = {"calls": row["calls"], "inclusive_ms": round(row["inclusive_ns"] / 1000000),
                         "serialized_bytes": row["serialized_bytes"]}
    if args.case == "PROJECTION_INPUT_BUILD_ONLY":
        summary["materialized_records"] = len(result)
        summary["full_candidate_occurrences"] = sum(row["candidate"] is not None for row in result)
        summary["full_receipt_occurrences"] = sum(row["receipt"] is not None for row in result)
        summary["json_visible_bytes"] = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
    save(args.output, {"case": args.case, "elapsed_ms": elapsed, "inclusive_do_not_sum": summary,
                       "store_io": {key: round(value) for key, value in io.items()}})
    print(json.dumps({"profile": str(args.output), "elapsed_ms": elapsed}), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "measure", "oracle", "profile", "run"))
    parser.add_argument("--lab", type=Path, required=True)
    parser.add_argument("--primary", type=Path)
    parser.add_argument("--scale", type=int, choices=(1, 2, 4), default=1)
    parser.add_argument("--case", choices=CASES)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--label", default="baseline")
    parser.add_argument("--source-repo", type=Path, default=REPO)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.mode == "prepare":
        prepare(args.primary, args.lab)
    elif args.mode == "measure":
        measure(args)
    elif args.mode == "oracle":
        oracle(args)
    elif args.mode == "profile":
        profile(args)
    else:
        for scale in (1, 2, 4):
            cases = CASES if scale == 1 else ("GOAL_EVIDENCE", "EXACT_GOAL_LOOKUP", "PROJECTION_INPUT_BUILD_ONLY")
            for case in cases:
                output = args.lab / ("%s-%dx-%s.json" % (args.label, scale, case))
                if args.resume and output.is_file():
                    saved = json.loads(output.read_text(encoding="utf-8"))
                    assert saved["case"] == case and saved["scale"] == scale and saved["measured_runs"] == 5
                    continue
                subprocess.run([sys.executable, "-B", str(Path(__file__)), "measure", "--lab", str(args.lab),
                    "--scale", str(scale), "--case", case, "--output", str(output), "--source-repo", str(REPO)], check=True)
            output = args.lab / ("%s-%dx-oracle.json" % (args.label, scale))
            if args.resume and output.is_file():
                continue
            subprocess.run([sys.executable, "-B", str(Path(__file__)), "oracle", "--lab", str(args.lab),
                "--scale", str(scale), "--output", str(output), "--source-repo", str(REPO)], check=True)


if __name__ == "__main__":
    main()
