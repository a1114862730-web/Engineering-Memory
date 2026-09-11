"""Artifact-only probe for the read-only Setup state classifier."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time


def _snapshot(root: Path) -> dict[str, dict[str, object]]:
    if not root.exists():
        return {}
    result = {}
    for path in [root, *sorted(root.rglob("*"))]:
        relative = "." if path == root else path.relative_to(root).as_posix()
        stat = path.stat()
        row = {"type": "dir" if path.is_dir() else "file",
               "mtime_ns": stat.st_mtime_ns}
        if path.is_file():
            content = path.read_bytes()
            row.update(size=len(content),
                       sha256=hashlib.sha256(content).hexdigest())
        result[relative] = row
    return result


def _run(python: Path, cli: Path, artifact_root: Path, foreign: Path,
         state_root: Path, observation_root: Path,
         expected_snapshot: dict) -> dict:
    args = [
        str(python), "-B", str(cli), "setup", "status",
        "--state-root", str(state_root),
        "--install-root", str(artifact_root),
        "--resource-root", str(artifact_root),
    ]
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    process = subprocess.Popen(
        args, cwd=str(foreign), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
        encoding="utf-8", shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    observed = 0
    deadline = time.monotonic() + 60
    while process.poll() is None:
        observed += 1
        if _snapshot(observation_root) != expected_snapshot:
            process.kill()
            raise RuntimeError("ARTIFACT_SETUP_STATUS_TRANSIENT_MUTATION")
        if time.monotonic() >= deadline:
            process.kill()
            raise subprocess.TimeoutExpired(args, 60)
        time.sleep(0.001)
    stdout, stderr = process.communicate(timeout=5)
    try:
        body = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ARTIFACT_SETUP_STATUS_NOT_JSON") from exc
    return {"returncode": process.returncode, "body": body,
            "stderr_type": "EMPTY" if not stderr else "NONEMPTY",
            "transient_samples": observed}


def _clean_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    return env


def _run_init(python: Path, cli: Path, artifact_root: Path, foreign: Path,
              state_root: Path, credential: str) -> dict:
    args = [
        str(python), "-B", str(cli), "setup", "init",
        "--state-root", str(state_root),
        "--install-root", str(artifact_root),
        "--resource-root", str(artifact_root),
        "--project-id", "project:artifact-genesis",
        "--actor-id", "ARTIFACT_OWNER",
        "--actor-role", "OWNER",
        "--credential-stdin",
    ]
    completed = subprocess.run(
        args, cwd=str(foreign), env=_clean_env(),
        input=credential + "\n", stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=120, check=False)
    if credential in completed.stdout or credential in completed.stderr:
        raise RuntimeError("ARTIFACT_GENESIS_CREDENTIAL_DISCLOSURE")
    try:
        body = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ARTIFACT_GENESIS_NOT_JSON") from exc
    return {
        "returncode": completed.returncode,
        "body": body,
        "stderr_type": "EMPTY" if not completed.stderr else "NONEMPTY",
    }


def _run_product(python: Path, cli: Path, artifact_root: Path, foreign: Path,
                 state_root: Path, credential: str, *, project_id: str,
                 actor_id: str) -> dict:
    args = [
        str(python), "-B", str(cli), "setup", "run",
        "--state-root", str(state_root),
        "--project-id", project_id,
        "--actor-id", actor_id,
        "--credential-stdin",
    ]
    env = _clean_env()
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    env["PATH"] = os.pathsep.join(
        (str(artifact_root), str(Path(system_root) / "System32")))
    completed = subprocess.run(
        args, cwd=str(foreign), env=env, input=credential + "\n",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=120, check=False)
    if credential in completed.stdout or credential in completed.stderr:
        raise RuntimeError("ARTIFACT_PRODUCT_CREDENTIAL_DISCLOSURE")
    try:
        body = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ARTIFACT_PRODUCT_RESULT_NOT_JSON") from exc
    return {
        "returncode": completed.returncode,
        "body": body,
        "stderr_type": "EMPTY" if not completed.stderr else "NONEMPTY",
    }


def _run_bootstrap(python: Path, cli: Path, foreign: Path,
                   state_root: Path,
                   project_id: str = "project:artifact-genesis") -> dict:
    env = _clean_env()
    env.update(
        EMH_DATA_ROOT=str(state_root / "data"),
        EMH_CONFIG_ROOT=str(state_root / "config"),
        EMH_RUNTIME_ROOT=str(state_root / "run"),
        EMH_RUN_DIR=str(state_root / "run"),
        EMH_CANONICAL_ROOT=str(state_root / "data" / "canonical-main"),
        EMH_READMODEL_DIR=str(
            state_root / "data" / "readmodel" / "generated-v0.1"),
    )
    completed = subprocess.run(
        [str(python), "-B", str(cli), "bootstrap",
         "--project", project_id],
        cwd=str(foreign), env=env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=120, check=False)
    try:
        body = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ARTIFACT_BOOTSTRAP_NOT_JSON") from exc
    return {
        "returncode": completed.returncode,
        "status": body.get("status"),
        "project_id": (body.get("project") or {}).get("project_id"),
        "stderr_type": "EMPTY" if not completed.stderr else "NONEMPTY",
    }


def probe(artifact_root: Path, scratch_root: Path) -> dict:
    artifact_root = artifact_root.resolve()
    scratch_root = scratch_root.resolve()
    if scratch_root.exists():
        raise ValueError("scratch root must not exist")
    python = artifact_root / "python.exe"
    cli = artifact_root / "console" / "emh.py"
    if not python.is_file() or not cli.is_file():
        raise ValueError("extracted private Runtime Artifact is required")
    scratch_root.mkdir(parents=True)
    foreign = scratch_root / "foreign-cwd"
    foreign.mkdir()

    worlds = {
        "ABSENT": scratch_root / "absent" / "state",
        "EMPTY": scratch_root / "empty" / "state",
        "UNKNOWN_CONTENT": scratch_root / "unknown" / "state",
        "RECOGNIZED_PARTIAL_EMH": scratch_root / "recognized" / "state",
    }
    worlds["EMPTY"].mkdir(parents=True)
    worlds["UNKNOWN_CONTENT"].mkdir(parents=True)
    worlds["UNKNOWN_CONTENT"].joinpath("random-user-file.txt").write_text(
        "not EMH\n", encoding="utf-8")
    worlds["RECOGNIZED_PARTIAL_EMH"].joinpath(
        "data", "candidates").mkdir(parents=True)

    before = _snapshot(scratch_root)
    results = {}
    for expected, state_root in worlds.items():
        first = _run(
            python, cli, artifact_root, foreign, state_root,
            scratch_root, before)
        second = _run(
            python, cli, artifact_root, foreign, state_root,
            scratch_root, before)
        if (first["body"] != second["body"]
                or first["returncode"] != second["returncode"]
                or first["stderr_type"] != second["stderr_type"]
                or first["body"].get("state_class") != expected
                or first["body"].get("status") not in ("OK", "BLOCKED")):
            raise RuntimeError("ARTIFACT_SETUP_CLASSIFICATION_MISMATCH")
        results[expected] = first
    after = _snapshot(scratch_root)
    if after != before:
        raise RuntimeError("ARTIFACT_SETUP_STATUS_MUTATED_FILESYSTEM")

    genesis_root = scratch_root / "genesis" / "state"
    credential = secrets.token_urlsafe(32)
    genesis = _run_init(
        python, cli, artifact_root, foreign, genesis_root, credential)
    if (genesis["returncode"] != 0
            or genesis["stderr_type"] != "EMPTY"
            or genesis["body"].get("status") != "OK"
            or genesis["body"].get("state_after")
            != "RECOGNIZED_COMPLETE_EMH"
            or genesis["body"].get("credential_delivery")
            != "COMPLETED_REDACTED"):
        raise RuntimeError("ARTIFACT_GENESIS_FAILED")
    complete_snapshot = _snapshot(genesis_root)
    reruns = []
    for _index in range(5):
        repeated = _run_init(
            python, cli, artifact_root, foreign, genesis_root, credential)
        if (repeated["returncode"] != 0
                or repeated["body"].get("authority_changed") is not False
                or _snapshot(genesis_root) != complete_snapshot):
            raise RuntimeError("ARTIFACT_GENESIS_NOT_IDEMPOTENT")
        reruns.append({
            "status": repeated["body"].get("status"),
            "authority_changed": repeated["body"].get("authority_changed"),
        })
    status_after = _run(
        python, cli, artifact_root, foreign, genesis_root,
        scratch_root, _snapshot(scratch_root))
    if status_after["body"].get("state_class") != "RECOGNIZED_COMPLETE_EMH":
        raise RuntimeError("ARTIFACT_GENESIS_STATUS_NOT_COMPLETE")
    bootstrap = _run_bootstrap(
        python, cli, foreign, genesis_root)
    if (bootstrap["returncode"] != 0
            or bootstrap["status"] != "ENGINEERING_CONTEXT_READY"
            or bootstrap["project_id"] != "project:artifact-genesis"
            or bootstrap["stderr_type"] != "EMPTY"):
        raise RuntimeError("ARTIFACT_GENESIS_BOOTSTRAP_NOT_READY")

    product_worlds = {
        "ABSENT": scratch_root / "product-absent" / "state",
        "EMPTY": scratch_root / "product-empty" / "state",
        "PARTIAL": scratch_root / "product-partial" / "state",
    }
    product_worlds["EMPTY"].mkdir(parents=True)
    product_results = {}
    credentials = {
        name: secrets.token_urlsafe(32) for name in product_worlds
    }
    for name in ("ABSENT", "EMPTY", "PARTIAL"):
        first = _run_product(
            python, cli, artifact_root, foreign, product_worlds[name],
            credentials[name], project_id="project:artifact-product-" + name.lower(),
            actor_id="ARTIFACT_PRODUCT_" + name)
        if (first["returncode"] != 0
                or first["stderr_type"] != "EMPTY"
                or first["body"].get("result") != "EMH_READY"
                or first["body"].get("state_class")
                != "RECOGNIZED_COMPLETE_EMH"
                or first["body"].get("gateway", {}).get(
                    "startable_from_artifact") is not True):
            raise RuntimeError("ARTIFACT_PRODUCT_INITIALIZATION_FAILED")
        product_results[name] = first["body"]

    complete_root = product_worlds["ABSENT"]
    complete_before = _snapshot(complete_root)
    complete_rerun = _run_product(
        python, cli, artifact_root, foreign, complete_root,
        credentials["ABSENT"], project_id="project:artifact-product-absent",
        actor_id="ARTIFACT_PRODUCT_ABSENT")
    if (complete_rerun["returncode"] != 0
            or complete_rerun["body"].get("action") != "VERIFY_AND_NO_OP"
            or complete_rerun["body"].get("authority_changed") is not False
            or complete_rerun["body"].get("credential_delivery") != "NOT_REISSUED"
            or _snapshot(complete_root) != complete_before):
        raise RuntimeError("ARTIFACT_PRODUCT_COMPLETE_RERUN_MUTATED")

    partial_root = product_worlds["PARTIAL"]
    binding_path = partial_root / "config" / "actor-project-bindings.json"
    binding_path.unlink()
    preserved = {
        path.relative_to(partial_root).as_posix(): hashlib.sha256(
            path.read_bytes()).hexdigest()
        for path in (
            partial_root / "data" / "canonical-main" / "events.jsonl",
            partial_root / "data" / "canonical-main" / "checkpoint_head.json",
            partial_root / "config" / "project-registry.json",
            partial_root / "config" / "actor-registry.json",
        )
    }
    partial_resume = _run_product(
        python, cli, artifact_root, foreign, partial_root,
        credentials["PARTIAL"], project_id="project:artifact-product-partial",
        actor_id="ARTIFACT_PRODUCT_PARTIAL")
    preserved_after = {
        path.relative_to(partial_root).as_posix(): hashlib.sha256(
            path.read_bytes()).hexdigest()
        for path in (
            partial_root / "data" / "canonical-main" / "events.jsonl",
            partial_root / "data" / "canonical-main" / "checkpoint_head.json",
            partial_root / "config" / "project-registry.json",
            partial_root / "config" / "actor-registry.json",
        )
    }
    if (partial_resume["returncode"] != 0
            or partial_resume["body"].get("action") != "BOUNDED_RESUME"
            or partial_resume["body"].get("result") != "EMH_READY"
            or preserved_after != preserved):
        raise RuntimeError("ARTIFACT_PRODUCT_PARTIAL_RESUME_FAILED")

    conflict_before = _snapshot(complete_root)
    conflict = _run_product(
        python, cli, artifact_root, foreign, complete_root,
        credentials["ABSENT"], project_id="project:artifact-conflict",
        actor_id="ARTIFACT_PRODUCT_ABSENT")
    if (conflict["returncode"] == 0
            or conflict["body"].get("result") != "EMH_NOT_READY"
            or conflict["body"].get("failure_class") != "IDENTITY_CONFLICT"
            or _snapshot(complete_root) != conflict_before):
        raise RuntimeError("ARTIFACT_PRODUCT_CONFLICT_NOT_FAIL_CLOSED")
    product_bootstrap = _run_bootstrap(
        python, cli, foreign, complete_root,
        project_id="project:artifact-product-absent")
    if (product_bootstrap["returncode"] != 0
            or product_bootstrap["status"] != "ENGINEERING_CONTEXT_READY"):
        raise RuntimeError("ARTIFACT_PRODUCT_BOOTSTRAP_NOT_READY")
    return {
        "schema_version": "EMH_ARTIFACT_SETUP_PROBE_V1",
        "status": "PASS",
        "artifact_root": str(artifact_root),
        "source_checkout_required": False,
        "repository_venv_required": False,
        "foreign_cwd": str(foreign),
        "filesystem_transient_delta": 0,
        "filesystem_final_delta": 0,
        "classifications": results,
        "genesis": {
            "status": genesis["body"].get("status"),
            "state_after": genesis["body"].get("state_after"),
            "credential_delivery": genesis["body"].get(
                "credential_delivery"),
            "source_checkout_required": False,
            "repository_venv_required": False,
            "five_reruns": reruns,
            "bootstrap": bootstrap,
        },
        "product_orchestrator": {
            "ABSENT_setup": "PASS",
            "EMPTY_setup": "PASS",
            "COMPLETE_rerun": "PASS",
            "PARTIAL_resume": "PASS",
            "conflict_fail_closed": "PASS",
            "bootstrap_READY_after_success": "PASS",
            "source_checkout_required": False,
            "repository_venv_required": False,
            "git_required": False,
            "system_python_required": False,
            "results": product_results,
            "complete_rerun": complete_rerun["body"],
            "partial_resume": partial_resume["body"],
            "conflict_failure_class": conflict["body"].get("failure_class"),
        },
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="phase3-probe-setup")
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--scratch-root", required=True)
    args = parser.parse_args(argv)
    try:
        result = probe(Path(args.artifact_root), Path(args.scratch_root))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(json.dumps({"schema_version": "EMH_ARTIFACT_SETUP_PROBE_V1",
                          "status": "FAIL",
                          "error_type": type(exc).__name__},
                         indent=2, sort_keys=True))
        return 2
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
