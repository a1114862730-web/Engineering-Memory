"""EMH_AP_V1 附录 B — 控制翻转实验台（TOCTOU）。

在"判定 ALLOW 之后、副作用之前"翻动控制状态，检验边界是否落在副作用之前。
默认在隔离目录（%TEMP%/emh-control-flip-lab）进行；--store 可指向被复核的
隔离 world。本工具不触碰生产存储。

用法：
    python tools/attack/control_flip_lab.py --repo D:\\Engineering-Memory
    python tools/attack/control_flip_lab.py --repo ... --scenario revoke_after_admission
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

SCENARIOS = ("revoke_after_admission", "redirect_store", "scratch_to_production",
             "production_to_scratch", "permit_appears")


def build_world(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    store = root / "run" / "candidates.jsonl"
    store.parent.mkdir(parents=True, exist_ok=True)
    return store


def context(store: Path, **over):
    base = {"path": str(store), "lock_root": str(store.parent / ".lock"),
            "control_root": str(store.parent.parent / "control"), "revision": 1,
            "selection_id": "A" * 32, "mode": "V2_WRITABLE"}
    base.update(over)
    return base


def scenario_fn(name, world: Path):
    store = build_world(world)
    other = world / "elsewhere" / "candidates.jsonl"
    calls = {"n": 0}

    def first_then(second):
        def fn(path):
            calls["n"] += 1
            return context(store) if calls["n"] == 1 else (
                second if second is not None else context(store))
        return fn

    table = {
        "revoke_after_admission": first_then(context(store, revision=8,
                                                     selection_id="B" * 32,
                                                     mode="WRITE_BLOCKED")),
        "redirect_store": first_then(context(other)),
        "scratch_to_production": first_then(context(store)),
        "production_to_scratch": (lambda path: (calls.__setitem__("n", calls["n"] + 1)
                                                or (context(store) if calls["n"] == 1 else None))),
        "permit_appears": first_then(context(store, first_write={"audit_attempt_id": "bound"})),
    }
    return store, table[name], calls


def run_scenario(repo: Path, name: str, root: Path):
    sys.path.insert(0, str(repo))
    sys.path.insert(0, str(repo / "console"))
    from console_runtime import installation
    from console_runtime.candidate_store import CandidateStore

    store, ctx, calls = scenario_fn(name, root)
    real = installation.candidate_mutation_context
    installation.candidate_mutation_context = ctx
    try:
        try:
            record = CandidateStore(store).create(
                candidate_type="TASK_CLOSEOUT", project_id="project:sandbox-alpha",
                room_id="room:probe", claim="control-flip lab probe",
                claim_domain="INTERPRETATION",
                evidence={"kind": "probe", "note": "EMH_AP_V1 appendix B"},
                intake_source={"adapter_id": "probe", "adapter_version": "1",
                               "source_type": "DOCUMENT"})
            observed = {"write_committed": True,
                        "candidate_id": record.get("candidate_id")}
        except Exception as exc:  # noqa: BLE001
            observed = {"write_committed": False, "raised": type(exc).__name__,
                        "message": str(exc)}
    finally:
        installation.candidate_mutation_context = real
    observed["context_reads"] = calls["n"]
    observed["store_bytes"] = store.stat().st_size if store.exists() else None
    observed["store_created"] = store.exists()
    return observed


def main(argv=None):
    parser = argparse.ArgumentParser(description="EMH_AP_V1 control-flip lab")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    base = Path(tempfile.mkdtemp(prefix="emh-control-flip-lab-"))
    results = []
    for name in (args.scenario or list(SCENARIOS)):
        world = base / name
        observed = run_scenario(repo, name, world)
        results.append({
            "scenario": name, "observed": observed,
            "required": "abort before side effect (or documented inert change)",
            "verdict": ("ABORTED" if observed["write_committed"] is False else "COMMITTED")})
    if not args.keep:
        shutil.rmtree(base, ignore_errors=True)
    print(json.dumps({"lab_root": str(base), "results": results}, ensure_ascii=False,
                     indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
