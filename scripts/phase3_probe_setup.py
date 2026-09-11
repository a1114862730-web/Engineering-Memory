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


def _run_bootstrap(python: Path, cli: Path, foreign: Path,
                   state_root: Path) -> dict:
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
         "--project", "project:artifact-genesis"],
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
