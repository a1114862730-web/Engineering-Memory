"""External isolated acceptance carrier, also executed by the packaged Python.

OS generation/boot/task facts are explicitly synthetic. All business writes,
approvals, Canonical replay, scope cleanup and control saves are real product.
No production location may be supplied. This file is not packaged product code.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
from contextlib import nullcontext


def check(value, message):
    if not value:
        raise RuntimeError(message)


def main():
    card = json.loads(Path(sys.argv[1]).read_text())
    if card.get("source_root"):
        source = Path(card["source_root"])
        sys.path[:0] = [str(source), str(source / "console")]
    from console_runtime import installation as i
    from console_runtime import receipt_gateway as rg
    from console_runtime import rollout_finalization as rf
    from console_runtime.orchestrator import OrchestratorGateway
    from console_runtime.canonical import CanonicalSession
    from console_runtime.receipt_schema import normalize_receipt
    from runtime.jcs import canonical_json
    root = Path(card["control_root"]).resolve()
    check(root.is_relative_to(Path(tempfile.gettempdir()).resolve()), "ISOLATED_ROOT_REQUIRED")
    os.environ["EMH_CONTROL_ROOT"] = str(root)
    i.windows.current_sid = lambda: "synthetic-owner"
    i.windows.path_guard = lambda path: nullcontext()
    i.windows.boot_identity = lambda: "boot-before"
    # This carrier's SID/path/boot facts are already synthetic. The new cache
    # qualification shares that OS boundary; business writes and guards stay real.
    cache_calls = []
    def synthetic_cache_context(**kwargs):
        cache_calls.append(dict(kwargs))
        return {"qualification": "SYNTHETIC_OS_ONLY"}
    i.windows.ensure_cache_context = synthetic_cache_context
    manager = i.Installation(root, scheduler=object())
    record = manager.read()
    for value in record["current"]["roots"].values():
        check(Path(value).resolve().is_relative_to(root.parent), "FIXTURE_ROOT_ESCAPE")
    manager._carrier = lambda selection: None
    manager.observe_v2 = lambda record: {"status": "RUNNING"}
    manager.production_generation_status = lambda record=None: {"status": "CONVERGED"}
    i.Installation.production_generation_status = lambda self, record=None: {"status": "CONVERGED"}
    i.generations.runtime_contract = lambda root: {}
    i.generations.classify_local_cli_ingress = lambda **kw: {"production_write_ingress_allowed": True}
    roots = i._roots(record["current"])
    canonical = roots.data_root / "canonical-main"
    gateway = OrchestratorGateway(canonical_root_dir=str(canonical),
        run_dir_path=str(roots.runtime_root), readmodel_dir_path=card["readmodel"],
        delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    def receipt(task):
        result = dict(card["receipt"])
        result["task_id"] = task
        result["facts"] = [{"fact": "isolated distinct operation " + task}]
        result["baseline"] = {"revision": gateway.project_context(result["project_id"])["canonical_revision"],
                              "starting_state": {"status": "OPEN"}}
        return result
    def exact(result):
        check(result.get("ingestion_status") == "ACCEPTED", str(result.get("reason_code")))
        candidate = gateway.write_loop.store.get(result["candidate_id"])
        check(candidate["status"] == "APPROVED", "CANDIDATE_NOT_APPROVED")
        refs = candidate["canonical_refs"]
        with CanonicalSession(str(canonical)) as session:
            check(session.get_entity(refs["memory_id"]) is not None, "CANONICAL_ENTITY_MISSING")
            check(any("journal:" + cp["checkpoint_digest"] == refs["canonical_revision"]
                for cp in session.engine.checkpoints.all_checkpoints), "CHECKPOINT_MISSING")
        return {"receipt": result["receipt_id"], "candidate": result["candidate_id"],
                "revision": refs["canonical_revision"],
                "attempt_id": result["audit_receipt"]["attempt_audit_id"]}
    if card["mode"] in ("restart", "recover"):
        recovered = None
        if card["mode"] == "recover":
            recovered = manager.finalize_rollout(**json.loads((root.parent / "completion-resume.json").read_text()))
        result = gateway.submit_engineering_receipt(receipt("AFTER-PROCESS-RESTART"), transport="CLI")
        output = {"restart_write": exact(result)}
        if recovered is not None:
            output["completion"] = recovered
    else:
        first = gateway.submit_engineering_receipt(card["receipt"], transport="CLI")
        first_ref = exact(first)
        record = manager.read()
        check(record["guard"]["mode"] == "WRITE_BLOCKED", "FIRST_FINALLY_NOT_BLOCKED")
        denied = gateway.submit_engineering_receipt(receipt("BEFORE-COMPLETION"), transport="CLI")
        check(denied["ingestion_status"] == "REJECTED", "PREMATURE_NORMAL_WRITE")
        args = dict(operation_id=record["pending"]["id"], expected_revision=record["guard"]["revision"],
                    expected_control_sha256=i.artifacts.digest_file(root / i.RECORD))
        if card["mode"].startswith("crash-"):
            (root.parent / "completion-resume.json").write_text(json.dumps(args), encoding="utf-8")
            original = manager.save
            def die(*a, **kw):
                if kw.get("intent") != i.WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE:
                    return original(*a, **kw)
                if card["mode"] == "crash-after":
                    original(*a, **kw)
                os._exit(97)
            manager.save = die
        result = manager.finalize_rollout(**args)
        check(result["status"] == "ROLLOUT_FINALIZED", "FINALIZATION_FAILED")
        normal = [exact(gateway.submit_engineering_receipt(receipt("NORMAL-%d" % n), transport="CLI")) for n in range(2)]
        check(len({r["receipt"] for r in normal}) == 2, "NOT_DISTINCT")
        check(normal[0]["attempt_id"] != normal[1]["attempt_id"], "OPERATION_NOT_DISTINCT")
        output = {"first": first_ref, "first_fence_closed": True, "pre_completion_denied": True,
                  "completion": result, "normal": normal}
    output.update(pid=os.getpid(), product_module=str(Path(rf.__file__).resolve()),
                  product_module_sha256=i.artifacts.digest_file(rf.__file__),
                  cache_qualification="SYNTHETIC_OS_ONLY",
                  cache_qualification_calls=len(cache_calls),
                  isolation="SYNTHETIC_OS_REAL_PRODUCT_WRITES")
    print(json.dumps(output))


if __name__ == "__main__":
    main()
