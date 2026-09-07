"""Three-source experiment runner; child imports the exact selected source tree."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tarfile
import time

ROOT = Path(__file__).resolve().parents[1]
PARENT = "d74593b7821552735a177a8c14f1bb36f80bd837"


def sample(args):
    sys.path.insert(0, str(args.source))
    from tools.sqlite_restore_lab import opened, workload
    if args.kind == "kernel":
        state, result = opened(args.world, args.mode != "baseline")
        if args.mode != "baseline":
            assert state == opened(args.world, False)[0]
        result["oracle"] = "EXACT_AGAINST_OWN_FULL_JOURNAL"
    else:
        # Harness wait budget only; the selected source and measured work are
        # unchanged. Large baseline worlds need time for the full oracle too.
        import multiprocessing.process
        original_join = multiprocessing.process.BaseProcess.join
        def bounded_join(process, timeout=None):
            return original_join(process, 600 if timeout == 180 else timeout)
        multiprocessing.process.BaseProcess.join = bounded_join
        result = workload(args.world, args.mode != "baseline", args.width)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")


def benchmark(args):
    if ROOT.name != "Engineering-Memory-wt-sqlite-restore-fastpath":
        raise ValueError("EXPERIMENT_SOURCE_REQUIRED")
    lab = args.lab.resolve()
    if not lab.is_relative_to(ROOT / "sandbox") or lab.exists():
        raise ValueError("NEW_ISOLATED_LAB_REQUIRED")
    lab.mkdir(parents=True)
    archive = lab / "parent.tar"
    subprocess.run(["git", "archive", "--format=tar", "--output", str(archive), PARENT], cwd=ROOT, check=True)
    parent_source = lab / "parent-source"
    parent_source.mkdir()
    with tarfile.open(archive) as stream:
        for member in stream.getmembers():
            if not (parent_source / member.name).resolve().is_relative_to(parent_source):
                raise ValueError("ARCHIVE_PATH_OUTSIDE_SOURCE")
        stream.extractall(parent_source)
    sys.path.insert(0, str(ROOT))
    from tools.sqlite_restore_lab import freeze_seed, clone, grow_seed, bind_seed_commitment, prepare_world, manifest
    from tools.state_commitment_lab import buggy_writer, publication_trial, PUBLICATION_CUTS
    report = {"parent": PARENT, "workloads": [], "kernels": [], "growth_receipts": [],
              "seeds": {}, "attacks": [], "publication_crashes": []}
    def save():
        (lab / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    freeze_seed(lab / "small-legacy", commitment=False)
    clone(lab / "small-legacy", lab / "small-bound")
    bind_seed_commitment(lab / "small-bound")
    for variant in ("A", "B", "C"):
        report["attacks"].append(buggy_writer(clone(lab / "small-bound", lab / ("attack-" + variant)), variant))
    for cut in PUBLICATION_CUTS:
        report["publication_crashes"].append(publication_trial(clone(lab / "small-legacy", lab / ("crash-" + cut)), cut))
    save()
    print("AUTHORITY_AND_PUBLICATION_GATES_PASS", flush=True)
    for scale in (1, 5, 10):
        legacy = clone(lab / "small-legacy", lab / ("legacy-%dx" % scale))
        grow_seed(legacy, 828 * scale)
        bound = clone(legacy, lab / ("bound-%dx" % scale))
        start = time.perf_counter()
        bind_seed_commitment(bound)
        proof_ms = (time.perf_counter() - start) * 1000
        prepare_world(bound)
        report["seeds"][str(scale)] = {"domain_events": 828 * scale,
            "first_proof_bootstrap_ms": proof_ms, "legacy": manifest(legacy), "bound": manifest(bound)}
        save()
        print(json.dumps({"seed_scale": scale, "proof_bootstrap_ms": proof_ms}), flush=True)
    def run(kind, mode, scale, index, width=1):
        label = "%s-%s-%dx-W%d-%d" % (kind, mode, scale, width, index)
        seed = lab / (("bound" if mode == "authority" else "legacy") + "-%dx" % scale)
        world = clone(seed, lab / label)
        output = lab / (label + ".json")
        source = parent_source if mode in ("parent", "baseline") else ROOT
        process = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
            "--source", str(source), "--world", str(world), "--kind", kind,
            "--mode", mode, "--width", str(width), "--output", str(output)],
            cwd=source, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=900)
        if process.returncode:
            (lab / (label + ".failure.txt")).write_text(process.stdout + process.stderr, encoding="utf-8")
            raise RuntimeError("SAMPLE_FAILED: " + label)
        result = json.loads(output.read_text(encoding="utf-8"))
        item = {"mode": mode, "scale": scale, "run": index, "width": width, "result": result}
        print(json.dumps({"complete": label, "ms": result.get("wall_ms", result.get("total_ms"))}), flush=True)
        return item
    # Rotate order to reduce fixed-order thermal/cache bias; each sample clones a frozen seed.
    orders = (("baseline", "parent", "authority"), ("authority", "baseline", "parent"),
              ("parent", "authority", "baseline"))
    for width in (1, 2, 4):
        for index, order in enumerate(orders):
            for mode in order:
                report["workloads"].append(run("receipt", mode, 1, index, width))
                save()
    for scale in (1, 5, 10):
        for index, order in enumerate(orders):
            for mode in order:
                report["kernels"].append(run("kernel", mode, scale, index))
                save()
        if scale > 1:
            for mode in orders[0]:
                report["growth_receipts"].append(run("receipt", mode, scale, 0))
                save()
    for scale in (1, 5, 10):
        for name in ("legacy", "bound"):
            assert manifest(lab / (name + "-%dx" % scale)) == report["seeds"][str(scale)][name]
    report["seed_immutability"] = "PASS"
    report["summary"] = {}
    for width in (1, 2, 4):
        report["summary"]["W%d" % width] = {mode: statistics.median(
            item["result"]["wall_ms"] for item in report["workloads"]
            if item["mode"] == mode and item["width"] == width) for mode in orders[0]}
    for scale in (1, 5, 10):
        report["summary"]["kernel_%dx" % scale] = {mode: statistics.median(
            item["result"]["total_ms"] for item in report["kernels"]
            if item["mode"] == mode and item["scale"] == scale) for mode in orders[0]}
    save()
    print(json.dumps(report["summary"]), flush=True)


def resume(args):
    """One bounded continuation; preserve completed observations and failed stores."""
    lab = args.lab.resolve()
    if (ROOT.name != "Engineering-Memory-wt-sqlite-restore-fastpath"
            or not lab.is_relative_to(ROOT / "sandbox")):
        raise ValueError("ISOLATED_EXPERIMENT_REQUIRED")
    report = json.loads((lab / "report.json").read_text(encoding="utf-8"))
    if report["parent"] != PARENT or report.get("resumed"):
        raise ValueError("EXACT_PARENT_AND_SINGLE_RESUME_REQUIRED")
    sys.path.insert(0, str(ROOT))
    from tools.sqlite_restore_lab import clone, manifest
    for scale in (1, 5, 10):
        for name in ("legacy", "bound"):
            assert manifest(lab / (name + "-%dx" % scale)) == report["seeds"][str(scale)][name]
    report["resumed"] = True
    report["harness_friction"] = {"class": "EXECUTOR_SELF_ERROR",
        "failure": "GROWTH_BASELINE_POST_VALIDATION_EXCEEDED_240_SECONDS",
        "disposition": "ORIGINAL_STORE_PRESERVED_FRESH_CLONE_SINGLE_CONTINUATION",
        "outer_wait_seconds": 900, "worker_join_seconds": 600}
    def save():
        (lab / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    save()
    orders = (("baseline", "parent", "authority"), ("authority", "baseline", "parent"),
              ("parent", "authority", "baseline"))
    planned = [("workloads", "receipt", mode, 1, index, width)
               for width in (1, 2, 4) for index, order in enumerate(orders) for mode in order]
    for scale in (1, 5, 10):
        planned.extend(("kernels", "kernel", mode, scale, index, 1)
                       for index, order in enumerate(orders) for mode in order)
        if scale > 1:
            planned.extend(("growth_receipts", "receipt", mode, scale, 0, 1) for mode in orders[0])
    for group, kind, mode, scale, index, width in planned:
        matches = [item for item in report[group] if (item["mode"], item["scale"], item["run"], item["width"])
                   == (mode, scale, index, width)]
        assert len(matches) <= 1
        if matches:
            continue
        label = "%s-%s-%dx-W%d-%d" % (kind, mode, scale, width, index)
        if (lab / label).exists():
            label += "-retry1"
        world = clone(lab / (("bound" if mode == "authority" else "legacy") + "-%dx" % scale), lab / label)
        output = lab / (label + ".json")
        source = ROOT if mode == "authority" else lab / "parent-source"
        process = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
            "--source", str(source), "--world", str(world), "--kind", kind,
            "--mode", mode, "--width", str(width), "--output", str(output)],
            cwd=source, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, timeout=900)
        if process.returncode:
            (lab / (label + ".failure.txt")).write_text(process.stdout + process.stderr, encoding="utf-8")
            raise RuntimeError("CONTINUATION_SAMPLE_FAILED: " + label)
        result = json.loads(output.read_text(encoding="utf-8"))
        report[group].append({"mode": mode, "scale": scale, "run": index, "width": width, "result": result})
        save()
        print(json.dumps({"complete": label, "ms": result.get("wall_ms", result.get("total_ms"))}), flush=True)
    for scale in (1, 5, 10):
        for name in ("legacy", "bound"):
            assert manifest(lab / (name + "-%dx" % scale)) == report["seeds"][str(scale)][name]
    report["seed_immutability"] = "PASS"
    report["summary"] = {}
    for width in (1, 2, 4):
        report["summary"]["W%d" % width] = {mode: statistics.median(
            item["result"]["wall_ms"] for item in report["workloads"]
            if item["mode"] == mode and item["width"] == width) for mode in orders[0]}
    for scale in (1, 5, 10):
        report["summary"]["kernel_%dx" % scale] = {mode: statistics.median(
            item["result"]["total_ms"] for item in report["kernels"]
            if item["mode"] == mode and item["scale"] == scale) for mode in orders[0]}
    save()
    print(json.dumps(report["summary"]), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lab", type=Path)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--world", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--kind", choices=("kernel", "receipt"))
    parser.add_argument("--mode", choices=("baseline", "parent", "authority"))
    parser.add_argument("--width", type=int, default=1)
    args = parser.parse_args()
    if args.lab:
        resume(args) if args.resume else benchmark(args)
    else:
        sample(args)


if __name__ == "__main__":
    main()
