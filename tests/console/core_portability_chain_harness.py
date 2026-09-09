"""Hosted, isolated Core Portability chain harness.

The writer builds one synthetic EMH world, submits one real Producer input
through the Receipt Gateway, then a fresh Python process reopens the durable
state through Bootstrap, Recall, and Exact Lookup.  No installed EMH state or
credential is read or written.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import sys
import tempfile
from tempfile import NamedTemporaryFile


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
for _entry in (
        REPOSITORY_ROOT,
        REPOSITORY_ROOT / "console",
        REPOSITORY_ROOT / "tests" / "runtime"):
    if str(_entry) not in sys.path:
        sys.path.insert(0, str(_entry))

from console_runtime.actor_project_bindings import ActorProjectBindings
from console_runtime.actor_registry import ActorRegistry
from console_runtime.bootstrap import restore_engineering_context
from console_runtime.receipt_producer import (
    PRODUCER_INPUT_VERSION,
    submit_receipt_input,
)
from tools.sqlite_restore_lab import freeze_seed, gateway_for


EVIDENCE_VERSION = "EMH_CORE_PORTABILITY_EVIDENCE_V1"
QUALIFICATION_STAGE = "CORE_PORTABILITY"
PROJECT_ID = "project:sandbox-alpha"
GOAL_ID = "GOAL-EMH-CORE-PORTABILITY-SYNTHETIC-1"
TASK_ID = "TASK-EMH-CORE-PORTABILITY-SYNTHETIC-1"
ACTOR_ID = "CORE_CHAIN_TEST"
FACT = "Synthetic portability fact A"
HARNESS_NAME = "tests/console/core_portability_chain_harness.py"
ATTACKS = {
    "repeated_state_root": "STATE_ROOT",
    "existing_target": "EVIDENCE_OUTPUT",
    "no_git": "GIT_VERIFICATION",
    "wrong_actor": "RECEIPT_PRODUCER",
    "actor_unbound": "ACTOR_BINDING",
    "closed_field": "RECEIPT_PRODUCER",
    "child_roots_missing": "BOOTSTRAP",
    "child_pid_unchanged": "RESTART_IDENTITY",
    "recall_missing": "RECALL",
    "exact_receipt_mismatch": "EXACT_RECEIPT",
    "exact_task_mismatch": "EXACT_TASK",
    "evidence_output_unwritable": "EVIDENCE_OUTPUT",
}


class HarnessFailure(RuntimeError):
    def __init__(self, stage: str, error_class: str,
                 bounded_message: str | None = None):
        self.stage = stage
        self.error_class = error_class
        self.bounded_message = (
            bounded_message or "%s failed closed" % stage)[:240]
        super().__init__(self.bounded_message)


def _git(cwd: Path, *arguments: str) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *arguments],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HarnessFailure(
            "GIT_COMMAND", type(exc).__name__, "Git command unavailable") from exc
    if completed.returncode != 0:
        raise HarnessFailure(
            "GIT_COMMAND", "GIT_EXIT_%d" % completed.returncode,
            "Git command returned non-zero")
    return completed.stdout.strip()


def _source_identity(expected_sha: str | None) -> dict:
    git_sha = _git(REPOSITORY_ROOT, "rev-parse", "HEAD")
    if expected_sha is not None and git_sha.lower() != expected_sha.lower():
        raise HarnessFailure(
            "SOURCE_BINDING", "PR_HEAD_SHA_MISMATCH",
            "Checked-out source does not match the expected PR head SHA")
    harness_digest = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return {
        "repository": "Engineering-Memory",
        "git_sha": git_sha,
        "harness_identity": "sha256:" + harness_digest,
    }


def _platform_identity(runner_label: str | None) -> dict:
    image_os = os.environ.get("ImageOS")
    image_version = os.environ.get("ImageVersion")
    runner_image = None
    if image_os and image_version:
        runner_image = "%s-%s" % (image_os, image_version)
    return {
        "os": platform.system().lower(),
        "architecture": platform.machine().lower(),
        "runner_label": runner_label or "local-windows",
        "runner_image": runner_image,
    }


def _base_evidence(source: dict, platform_identity: dict,
                   state_scope: str) -> dict:
    return {
        "evidence_version": EVIDENCE_VERSION,
        "qualification_stage": QUALIFICATION_STAGE,
        "result": "FAIL",
        "source": source,
        "platform": platform_identity,
        "isolation": {
            "production_state_touched": False,
            "production_credential_used": False,
            "resident_gateway_touched": False,
            "tunnel_touched": False,
            "synthetic_project": PROJECT_ID,
            "synthetic_actor": ACTOR_ID,
            "state_scope": state_scope,
        },
        "receipt": {
            "receipt_id": None,
            "ingestion_status": None,
            "git_verification": None,
        },
        "candidate": {"candidate_id": None, "status": None},
        "canonical": {
            "memory_id": None,
            "checkpoint_id": None,
            "before_revision": None,
            "committed_revision": None,
        },
        "restart": {
            "writer_pid": os.getpid(),
            "recovery_pid": None,
            "distinct_process": False,
            "recovered_revision": None,
            "revision_match": False,
        },
        "recovery": {
            "bootstrap_status": None,
            "recall_status": None,
            "expected_fact_found": False,
            "exact_receipt_status": None,
            "exact_task_status": None,
        },
        "verification": {
            "all_required_assertions_passed": False,
            "privacy_scan": None,
        },
        "limitations": [
            "Candidate evidence only; independent review is still required.",
            "This does not establish Linux or macOS product support.",
            "Distribution, setup, clean-machine, and user-trial gates are excluded.",
        ],
    }


def _allowed_temp_roots() -> list[Path]:
    roots = [Path(tempfile.gettempdir()).resolve()]
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        roots.append(Path(runner_temp).resolve())
    return roots


def _inside_allowed_temp(path: Path) -> bool:
    resolved = path.resolve()
    return any(resolved == root or resolved.is_relative_to(root)
               for root in _allowed_temp_roots())


def _validate_new_paths(state_root: Path, evidence_output: Path) -> None:
    if state_root.exists():
        raise HarnessFailure(
            "STATE_ROOT", "STATE_ROOT_ALREADY_EXISTS",
            "State root must be new for every run")
    if not _inside_allowed_temp(state_root):
        raise HarnessFailure(
            "STATE_ROOT", "STATE_ROOT_OUTSIDE_SYSTEM_TEMP",
            "State root must be below the runner or system temporary directory")
    if evidence_output.exists():
        raise HarnessFailure(
            "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_ALREADY_EXISTS",
            "Evidence output will not replace an existing target")
    if not evidence_output.parent.is_dir():
        raise HarnessFailure(
            "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_PARENT_UNAVAILABLE",
            "Evidence output parent must be an existing directory")
    if not _inside_allowed_temp(evidence_output):
        raise HarnessFailure(
            "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_OUTSIDE_SYSTEM_TEMP",
            "Evidence output must be below the runner or system temporary directory")


def _safe_environment(world_root: Path) -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))
    }
    environment.update({
        "EMH_CANONICAL_ROOT": str(world_root / "canonical"),
        "EMH_RUN_DIR": str(world_root / "run"),
        "EMH_READMODEL_DIR": str(world_root / "readmodel"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    return environment


def _initialize_synthetic_git(repo: Path, *, enabled: bool) -> None:
    repo.mkdir(parents=True)
    if not enabled:
        return
    _git(repo, "init", "-q")
    _git(repo, "config", "--local", "user.name", "EMH Core Chain Test")
    _git(repo, "config", "--local", "user.email", "core-chain@example.invalid")
    (repo / "synthetic-evidence.txt").write_text(
        FACT + "\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "--", "synthetic-evidence.txt")
    _git(repo, "commit", "-q", "-m", "synthetic core portability seed")
    if _git(repo, "remote"):
        raise HarnessFailure(
            "SYNTHETIC_GIT", "SYNTHETIC_REMOTE_PRESENT",
            "Synthetic repository must not have a remote")


def _write_project_registry(world_root: Path, repo: Path) -> None:
    run_dir = world_root / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    registry = {
        "registry_version": "EMH_PROJECT_REGISTRY_V1",
        "projects": {
            PROJECT_ID: {
                "title": "Synthetic Sandbox Alpha",
                "directories": [str(repo.resolve())],
            }
        },
    }
    (run_dir / "project-registry.json").write_text(
        json.dumps(registry, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _producer_input(repo: Path, *, actor: str = ACTOR_ID,
                    closed_field: bool = False) -> dict:
    value = {
        "producer_input_version": PRODUCER_INPUT_VERSION,
        "project_id": PROJECT_ID,
        "goal_id": GOAL_ID,
        "task_id": TASK_ID,
        "executor": {"actor": actor, "actor_role": "CONSTRUCTOR"},
        "receipt_type": "CONSTRUCTION",
        "outcome": {
            "result": "PASS",
            "resulting_state": {"status": "SYNTHETIC_CORE_CHAIN_COMMITTED"},
        },
        "facts": [{"fact": FACT}],
        "decisions": [],
        "friction": [],
        "verification": [{"check": "core_portability_chain", "result": "PASS"}],
        "unresolved": [],
        "next_actions": [{"action": "VERIFY_FRESH_PROCESS_RECOVERY"}],
        "constraints": [{"constraint": "ISOLATED_SYNTHETIC_WORLD_ONLY"}],
        "evidence": [],
        "git_evidence_mode": "CURRENT_PROJECT_STATE",
        "working_dir": str(repo.resolve()),
    }
    if closed_field:
        value["unsupported_harness_field"] = True
    return value


def _included_entities(recall: dict) -> list[dict]:
    included = (recall.get("result") or {}).get("included") or {}
    return [item for bucket in included.values() for item in (bucket or [])
            if isinstance(item, dict)]


def _recover(world_root: Path, receipt_id: str, task_id: str,
             memory_id: str, committed_revision: str, expected_fact: str,
             writer_pid: int) -> dict:
    recovery_pid = os.getpid()
    if recovery_pid == writer_pid:
        raise HarnessFailure(
            "RESTART_IDENTITY", "WRITER_RECOVERY_PID_EQUAL",
            "Recovery must execute in a distinct Python process")
    try:
        gateway = gateway_for(world_root)
        bootstrap = restore_engineering_context(gateway, PROJECT_ID)
    except Exception as exc:
        raise HarnessFailure(
            "FRESH_PROCESS_RECOVERY", type(exc).__name__,
            "Fresh process could not reopen the isolated persistent roots") from exc
    if bootstrap.get("status") != "ENGINEERING_CONTEXT_READY":
        raise HarnessFailure(
            "BOOTSTRAP", str(bootstrap.get("status") or "BOOTSTRAP_NOT_READY"),
            "Fresh-process Bootstrap did not reach ENGINEERING_CONTEXT_READY")
    recovered_revision = bootstrap.get("canonical_revision")
    if recovered_revision != committed_revision:
        raise HarnessFailure(
            "CANONICAL_REVISION", "RECOVERED_REVISION_MISMATCH",
            "Fresh process did not recover the exact committed revision")

    recall = gateway.recall(
        query=expected_fact,
        project_id=PROJECT_ID,
        intent="EVIDENCE",
        budget=24000,
    )
    fact_found = memory_id in {
        item.get("entity_id") for item in _included_entities(recall)}
    if recall.get("status") != "OK" or not fact_found:
        raise HarnessFailure(
            "RECALL", str(recall.get("status") or "EXPECTED_FACT_NOT_FOUND"),
            "Recall did not return the expected Canonical memory identity")

    exact_receipt = gateway.inspect(
        kind="exact_lookup", identifier=receipt_id, project_id=PROJECT_ID)
    receipt_target = (exact_receipt.get("result") or {}).get("target") or {}
    if (exact_receipt.get("status") != "OK"
            or (exact_receipt.get("result") or {}).get("match_status") != "FOUND"
            or receipt_target.get("receipt_id") != receipt_id):
        raise HarnessFailure(
            "EXACT_RECEIPT", "EXPECTED_RECEIPT_NOT_FOUND",
            "Exact Receipt lookup did not return the expected identity")

    exact_task = gateway.inspect(
        kind="exact_lookup", identifier=task_id, project_id=PROJECT_ID)
    task_target = (exact_task.get("result") or {}).get("target") or {}
    if (exact_task.get("status") != "OK"
            or (exact_task.get("result") or {}).get("match_status") != "FOUND"
            or task_target.get("receipt_id") != receipt_id):
        raise HarnessFailure(
            "EXACT_TASK", "EXPECTED_TASK_NOT_FOUND",
            "Exact Task lookup did not return the expected Receipt binding")

    return {
        "writer_pid": writer_pid,
        "recovery_pid": recovery_pid,
        "distinct_process": True,
        "recovered_revision": recovered_revision,
        "revision_match": True,
        "bootstrap_status": bootstrap["status"],
        "recall_status": "PASS",
        "expected_fact_found": True,
        "exact_receipt_status": "FOUND",
        "exact_task_status": "FOUND",
    }


def _fresh_recover(world_root: Path, receipt_id: str, task_id: str,
                   memory_id: str, committed_revision: str,
                   expected_fact: str, writer_pid: int,
                   *, missing_roots: bool = False) -> dict:
    selected_root = world_root / "missing-root" if missing_roots else world_root
    command = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve()),
        "--recovery-mode",
        "--state-root", str(selected_root),
        "--receipt-id", receipt_id,
        "--task-id", task_id,
        "--memory-id", memory_id,
        "--committed-revision", committed_revision,
        "--expected-fact", expected_fact,
        "--writer-pid", str(writer_pid),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=str(REPOSITORY_ROOT),
            env=_safe_environment(world_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HarnessFailure(
            "FRESH_PROCESS_RECOVERY", type(exc).__name__,
            "Fresh recovery process could not be executed") from exc
    try:
        body = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise HarnessFailure(
            "FRESH_PROCESS_RECOVERY", "RECOVERY_OUTPUT_INVALID",
            "Fresh recovery process did not return bounded JSON") from exc
    if completed.returncode != 0:
        failure = body.get("failure") or {}
        raise HarnessFailure(
            str(failure.get("stage") or "FRESH_PROCESS_RECOVERY"),
            str(failure.get("error_class") or
                "RECOVERY_PROCESS_NONZERO_EXIT"),
            str(failure.get("bounded_message") or
                "Fresh recovery process returned non-zero"),
        )
    if body.get("result") != "PASS":
        raise HarnessFailure(
            "FRESH_PROCESS_RECOVERY", "RECOVERY_RESULT_NOT_PASS",
            "Fresh recovery process did not return PASS")
    return body["recovery"]


def _run_chain(state_root: Path, evidence: dict,
               attack: str | None) -> None:
    state_root.mkdir(parents=False)
    world_root = state_root / "emh-state"
    synthetic_repo = state_root / "synthetic-project"

    _initialize_synthetic_git(synthetic_repo, enabled=attack != "no_git")
    try:
        freeze_seed(world_root)
    except Exception as exc:
        raise HarnessFailure(
            "SYNTHETIC_WORLD", type(exc).__name__,
            "Synthetic EMH world construction failed") from exc
    _write_project_registry(world_root, synthetic_repo)

    gateway = gateway_for(world_root)
    credential_result = ActorRegistry(world_root / "run").register(
        ACTOR_ID, credential=secrets.token_urlsafe(32))
    credential_result.pop("credential", None)
    del credential_result
    if attack != "actor_unbound":
        ActorProjectBindings(world_root / "run").bind(ACTOR_ID, PROJECT_ID)

    before = gateway.project_context(PROJECT_ID)
    if before.get("status") != "OK":
        raise HarnessFailure(
            "PROJECT_CONTEXT", str(before.get("status") or "PROJECT_CONTEXT_FAILED"),
            "Synthetic Project Context was not available")
    evidence["canonical"]["before_revision"] = before["canonical_revision"]

    producer_actor = "UNREGISTERED_CORE_CHAIN_ACTOR" \
        if attack == "wrong_actor" else ACTOR_ID
    producer_input = _producer_input(
        synthetic_repo,
        actor=producer_actor,
        closed_field=attack == "closed_field",
    )
    result = submit_receipt_input(
        gateway,
        producer_input,
        transport="MCP",
        transport_actor=ACTOR_ID,
    )
    evidence["receipt"].update({
        "receipt_id": result.get("receipt_id"),
        "ingestion_status": result.get("ingestion_status"),
        "git_verification": (result.get("git_verification") or {}).get("status"),
    })
    evidence["candidate"].update({
        "candidate_id": result.get("candidate_id"),
        "status": result.get("candidate_status"),
    })
    reason_code = str(result.get("reason_code") or "SUBMISSION_NOT_ACCEPTED")
    if result.get("ingestion_status") != "ACCEPTED":
        if result.get("producer_status") == "PRODUCER_REJECTED":
            stage = ("GIT_VERIFICATION" if reason_code in {
                "PROJECT_GIT_ROOT_UNAVAILABLE", "PROJECT_WORKTREE_INVALID",
                "GIT_FACT_UNAVAILABLE"} else "RECEIPT_PRODUCER")
        elif reason_code == "ACTOR_NOT_BOUND":
            stage = "ACTOR_BINDING"
        else:
            stage = "RECEIPT_SUBMISSION"
        raise HarnessFailure(stage, reason_code,
                             "Receipt chain rejected before Canonical commit")
    required_submission = {
        "canonical_effect": "CANONICAL_COMMITTED",
        "candidate_status": "APPROVED",
    }
    for field, expected in required_submission.items():
        if result.get(field) != expected:
            raise HarnessFailure(
                "RECEIPT_SUBMISSION", "%s_NOT_%s" % (field.upper(), expected),
                "Receipt chain did not complete the machine contract")
    if (result.get("git_verification") or {}).get("status") != "VERIFIED":
        raise HarnessFailure(
            "GIT_VERIFICATION", "GIT_NOT_VERIFIED",
            "Synthetic project Git evidence was not machine verified")

    candidate = gateway.write_loop.store.get(result["candidate_id"])
    refs = candidate.get("canonical_refs") or {}
    required_refs = ("memory_id", "checkpoint_id", "canonical_revision")
    if any(not refs.get(field) for field in required_refs):
        raise HarnessFailure(
            "CANONICAL_COMMIT", "CANONICAL_REFS_INCOMPLETE",
            "Committed Candidate did not expose required Canonical identities")
    evidence["canonical"].update({
        "memory_id": refs["memory_id"],
        "checkpoint_id": refs["checkpoint_id"],
        "committed_revision": refs["canonical_revision"],
    })

    receipt_id = result["receipt_id"]
    committed_revision = refs["canonical_revision"]
    writer_pid = os.getpid()
    del candidate, result, gateway
    gc.collect()

    recovery_receipt = (
        "EFR-00000000000000000000000000000000"
        if attack == "exact_receipt_mismatch" else receipt_id)
    recovery_task = (
        "TASK-EMH-CORE-PORTABILITY-MISSING"
        if attack == "exact_task_mismatch" else TASK_ID)
    recovery_fact = (
        "Synthetic portability missing fact"
        if attack == "recall_missing" else FACT)
    if attack == "child_pid_unchanged":
        recovery = _recover(
            world_root, recovery_receipt, recovery_task, refs["memory_id"],
            committed_revision, recovery_fact, writer_pid)
    else:
        recovery = _fresh_recover(
            world_root, recovery_receipt, recovery_task, refs["memory_id"],
            committed_revision, recovery_fact, writer_pid,
            missing_roots=attack == "child_roots_missing")

    evidence["restart"].update({
        "writer_pid": recovery["writer_pid"],
        "recovery_pid": recovery["recovery_pid"],
        "distinct_process": recovery["distinct_process"],
        "recovered_revision": recovery["recovered_revision"],
        "revision_match": recovery["revision_match"],
    })
    evidence["recovery"].update({
        "bootstrap_status": recovery["bootstrap_status"],
        "recall_status": recovery["recall_status"],
        "expected_fact_found": recovery["expected_fact_found"],
        "exact_receipt_status": recovery["exact_receipt_status"],
        "exact_task_status": recovery["exact_task_status"],
    })
    evidence["result"] = "PASS"
    evidence["verification"]["all_required_assertions_passed"] = True


def _privacy_scan(evidence: dict, state_root: Path,
                  evidence_output: Path) -> None:
    serialized = json.dumps(evidence, ensure_ascii=True, sort_keys=True)
    forbidden = {
        str(Path.home()),
        str(state_root.resolve()),
        str(evidence_output.resolve()),
        str(evidence_output.parent.resolve()),
        "C:\\Users\\",
        "/Users/",
        "/home/",
        "Authorization:",
        "Bearer ",
    }
    hits = [value for value in forbidden if value and value in serialized]
    if hits:
        raise HarnessFailure(
            "PRIVACY", "RAW_PATH_OR_CREDENTIAL_CARRIER_DETECTED",
            "Evidence privacy scan found a forbidden serialized value")
    evidence["verification"]["privacy_scan"] = "PASS"


def _write_json_new(path: Path, body: dict) -> None:
    if path.exists():
        raise HarnessFailure(
            "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_ALREADY_EXISTS",
            "Evidence output will not replace an existing target")
    temporary = None
    try:
        with NamedTemporaryFile(
                mode="w", encoding="utf-8", newline="", delete=False,
                dir=str(path.parent), prefix=".core-portability-evidence-",
                suffix=".tmp") as handle:
            temporary = Path(handle.name)
            json.dump(body, handle, ensure_ascii=True, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            raise HarnessFailure(
                "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_RACE",
                "Evidence target appeared during the run")
        os.replace(temporary, path)
        temporary = None
    except HarnessFailure:
        raise
    except OSError as exc:
        raise HarnessFailure(
            "EVIDENCE_OUTPUT", type(exc).__name__,
            "Bounded evidence could not be written") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _failure_body(error: HarnessFailure) -> dict:
    return {
        "result": "FAIL",
        "failure": {
            "stage": error.stage,
            "error_class": error.error_class[:120],
            "bounded_message": error.bounded_message[:240],
        },
    }


def _run_self_attacks(args: argparse.Namespace, source: dict,
                      platform_identity: dict) -> int:
    suite_root = args.state_root.resolve()
    output = args.evidence_output.resolve()
    _validate_new_paths(suite_root, output)
    suite_root.mkdir()
    results = []
    for index, (attack, expected_stage) in enumerate(ATTACKS.items(), start=1):
        attack_root = suite_root / ("attack-%02d" % index)
        attack_output = suite_root / ("attack-%02d.json" % index)
        command = [
            sys.executable, "-B", str(Path(__file__).resolve()),
            "--state-root", str(attack_root),
            "--evidence-output", str(attack_output),
            "--state-scope", args.state_scope,
            "--runner-label", args.runner_label,
            "--attack", attack,
        ]
        if args.expected_source_sha:
            command.extend(["--expected-source-sha", args.expected_source_sha])

        if attack == "repeated_state_root":
            attack_root.mkdir()
        elif attack == "existing_target":
            attack_output.write_text("reserved\n", encoding="utf-8")
        elif attack == "evidence_output_unwritable":
            blocked_parent = suite_root / "not-a-directory"
            blocked_parent.write_text("blocked\n", encoding="utf-8")
            command[command.index(str(attack_output))] = str(blocked_parent / "evidence.json")

        completed = subprocess.run(
            command,
            cwd=str(REPOSITORY_ROOT),
            env=_safe_environment(suite_root / ("attack-env-%02d" % index)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=900,
        )
        observed_stage = None
        if attack_output.is_file() and attack != "existing_target":
            try:
                observed = json.loads(attack_output.read_text(encoding="utf-8"))
                observed_stage = (observed.get("failure") or {}).get("stage")
            except (OSError, json.JSONDecodeError):
                observed_stage = None
        if observed_stage is None:
            try:
                observed_stage = (
                    json.loads(completed.stdout).get("failure") or {}).get("stage")
            except json.JSONDecodeError:
                observed_stage = None
        passed = completed.returncode != 0 and observed_stage == expected_stage
        results.append({
            "case": attack,
            "expected_nonzero": True,
            "observed_nonzero": completed.returncode != 0,
            "expected_stage": expected_stage,
            "observed_stage": observed_stage,
            "result": "PASS" if passed else "FAIL",
        })
        if not passed:
            break

    suite = {
        "evidence_version": EVIDENCE_VERSION,
        "qualification_stage": QUALIFICATION_STAGE,
        "result": "PASS" if len(results) == len(ATTACKS)
        and all(item["result"] == "PASS" for item in results) else "FAIL",
        "source": source,
        "platform": platform_identity,
        "isolation": {
            "production_state_touched": False,
            "production_credential_used": False,
            "resident_gateway_touched": False,
            "tunnel_touched": False,
            "synthetic_project": PROJECT_ID,
            "synthetic_actor": ACTOR_ID,
            "state_scope": args.state_scope,
        },
        "self_attack": {"cases": results},
        "verification": {
            "all_required_assertions_passed": len(results) == len(ATTACKS)
            and all(item["result"] == "PASS" for item in results),
            "privacy_scan": None,
        },
        "limitations": ["Self-attack evidence; not hosted product acceptance."],
    }
    try:
        _privacy_scan(suite, suite_root, output)
        _write_json_new(output, suite)
    except HarnessFailure as exc:
        print(json.dumps(_failure_body(exc), sort_keys=True))
        return 1
    print(json.dumps({"result": suite["result"], "cases": len(results)},
                     sort_keys=True))
    return 0 if suite["result"] == "PASS" else 1


def _normal(args: argparse.Namespace) -> int:
    source = _source_identity(args.expected_source_sha)
    platform_identity = _platform_identity(args.runner_label)
    if args.run_self_attacks:
        return _run_self_attacks(args, source, platform_identity)

    evidence = _base_evidence(source, platform_identity, args.state_scope)
    output = args.evidence_output.resolve()
    state_root = args.state_root.resolve()
    try:
        _validate_new_paths(state_root, output)
        _run_chain(state_root, evidence, args.attack)
        _privacy_scan(evidence, state_root, output)
        _write_json_new(output, evidence)
    except HarnessFailure as exc:
        failure = _failure_body(exc)
        evidence.update(failure)
        evidence["verification"]["all_required_assertions_passed"] = False
        try:
            _privacy_scan(evidence, state_root, output)
            _write_json_new(output, evidence)
        except HarnessFailure:
            pass
        print(json.dumps(failure, sort_keys=True))
        return 1
    except Exception as exc:
        error = HarnessFailure(
            "HARNESS", type(exc).__name__,
            "Harness encountered an unexpected fail-closed condition")
        failure = _failure_body(error)
        evidence.update(failure)
        try:
            _privacy_scan(evidence, state_root, output)
            _write_json_new(output, evidence)
        except HarnessFailure:
            pass
        print(json.dumps(failure, sort_keys=True))
        return 1
    print(json.dumps({
        "result": "PASS",
        "receipt_id": evidence["receipt"]["receipt_id"],
        "candidate_id": evidence["candidate"]["candidate_id"],
        "canonical_revision": evidence["canonical"]["committed_revision"],
        "fresh_process": evidence["restart"]["distinct_process"],
    }, sort_keys=True))
    return 0


def _recovery(args: argparse.Namespace) -> int:
    try:
        recovery = _recover(
            args.state_root.resolve(), args.receipt_id, args.task_id,
            args.memory_id, args.committed_revision, args.expected_fact,
            args.writer_pid)
    except HarnessFailure as exc:
        print(json.dumps(_failure_body(exc), sort_keys=True))
        return 1
    print(json.dumps({"result": "PASS", "recovery": recovery},
                     sort_keys=True))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the isolated EMH Core Portability chain")
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--evidence-output", type=Path)
    parser.add_argument("--state-scope", default="SYSTEM_TEMP",
                        choices=("SYSTEM_TEMP", "RUNNER_TEMP"))
    parser.add_argument("--runner-label", default="local-windows")
    parser.add_argument("--expected-source-sha")
    parser.add_argument("--run-self-attacks", action="store_true")
    parser.add_argument("--attack", choices=tuple(ATTACKS))
    parser.add_argument("--recovery-mode", action="store_true")
    parser.add_argument("--receipt-id")
    parser.add_argument("--task-id")
    parser.add_argument("--memory-id")
    parser.add_argument("--committed-revision")
    parser.add_argument("--expected-fact")
    parser.add_argument("--writer-pid", type=int)
    return parser


def main() -> int:
    args = _parser().parse_args()
    if args.recovery_mode:
        required = (
            args.receipt_id, args.task_id, args.memory_id,
            args.committed_revision, args.expected_fact, args.writer_pid)
        if any(value is None for value in required):
            print(json.dumps(_failure_body(HarnessFailure(
                "RECOVERY_ARGUMENTS", "RECOVERY_ARGUMENT_REQUIRED",
                "Recovery mode requires explicit persistent identities")),
                sort_keys=True))
            return 2
        return _recovery(args)
    if args.evidence_output is None:
        print(json.dumps(_failure_body(HarnessFailure(
            "EVIDENCE_OUTPUT", "EVIDENCE_OUTPUT_REQUIRED",
            "Normal mode requires --evidence-output")), sort_keys=True))
        return 2
    return _normal(args)


if __name__ == "__main__":
    raise SystemExit(main())
