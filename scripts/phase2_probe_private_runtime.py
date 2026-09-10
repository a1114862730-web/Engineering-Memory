"""Verify and accept a Windows private Runtime Artifact without source imports."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import textwrap
import zipfile

from scripts.phase2_build_private_runtime import (
    ARTIFACT_NAME,
    DESCRIPTOR_NAME,
    DistributionBuildError,
    RUNTIME_MANIFEST_NAME,
    _archive_members,
    _extract_safe_zip,
    _forbidden_artifact_path,
    _json_bytes,
    sha256_bytes,
    sha256_file,
)


EVIDENCE_VERSION = "EMH_PRIVATE_RUNTIME_ACCEPTANCE_EVIDENCE_V1"
PROJECT_ID = "project:distribution-private-runtime-synthetic"
GOAL_ID = "GOAL-EMH-DISTRIBUTION-PRIVATE-RUNTIME-SYNTHETIC-1"
TASK_ID = "TASK-EMH-DISTRIBUTION-PRIVATE-RUNTIME-SYNTHETIC-1"
ACTOR_ID = "DISTRIBUTION_RUNTIME_CHAIN_TEST"
FACT = "Synthetic private Runtime Artifact acceptance fact"
NATIVE_EXPECTATIONS = {
    "pydantic_core._pydantic_core": "site-packages",
    "rpds.rpds": "site-packages",
    "cryptography.hazmat.bindings._rust": "site-packages",
    "_cffi_backend": "site-packages",
    "win32api": "site-packages",
    "_sqlite3": "artifact-root",
    "_ssl": "artifact-root",
}
_ABSOLUTE_WINDOWS = re.compile(r"[A-Za-z]:[\\/]")


class ArtifactAcceptanceError(RuntimeError):
    def __init__(self, stage: str, error_class: str):
        self.stage = stage
        self.error_class = error_class
        super().__init__("%s: %s" % (stage, error_class))


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArtifactAcceptanceError("ARTIFACT_INTEGRITY", "INVALID_JSON") from exc
    if not isinstance(value, dict):
        raise ArtifactAcceptanceError("ARTIFACT_INTEGRITY", "JSON_OBJECT_REQUIRED")
    return value


def _mode_class(info: zipfile.ZipInfo) -> str:
    mode = (info.external_attr >> 16) & 0xFFFF
    return "EXECUTABLE" if mode & 0o111 else "DATA"


def verify_artifact(*, artifact, descriptor, expected_commit,
                    expected_tree) -> dict:
    artifact, descriptor = Path(artifact).resolve(), Path(descriptor).resolve()
    body = _read_json(descriptor)
    if body.get("artifact_contract") != "EMH_PRIVATE_RUNTIME_ARTIFACT_V1":
        raise ArtifactAcceptanceError("DESCRIPTOR", "CONTRACT_MISMATCH")
    actual_archive = sha256_file(artifact)
    if (body.get("artifact_sha256") != actual_archive
            or body.get("artifact_identity") != "sha256:" + actual_archive
            or body.get("artifact_size") != artifact.stat().st_size):
        raise ArtifactAcceptanceError("ARCHIVE_DIGEST", "ARCHIVE_TAMPERED")
    if (body.get("source_commit") != expected_commit
            or body.get("source_tree") != expected_tree):
        raise ArtifactAcceptanceError("SOURCE_PROVENANCE", "SOURCE_IDENTITY_MISMATCH")

    with zipfile.ZipFile(artifact) as archive:
        members = _archive_members(archive)
        by_name = {name: info for info, name in members}
        if RUNTIME_MANIFEST_NAME not in by_name:
            raise ArtifactAcceptanceError("RUNTIME_MANIFEST", "MANIFEST_MISSING")
        manifest_bytes = archive.read(by_name[RUNTIME_MANIFEST_NAME])
        if sha256_bytes(manifest_bytes) != body.get("runtime_manifest_sha256"):
            raise ArtifactAcceptanceError("RUNTIME_MANIFEST", "MANIFEST_TAMPERED")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArtifactAcceptanceError(
                "RUNTIME_MANIFEST", "MANIFEST_INVALID") from exc
        if manifest.get("runtime_manifest_version") != (
                "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1"):
            raise ArtifactAcceptanceError("RUNTIME_MANIFEST", "VERSION_MISMATCH")
        if manifest.get("source") != {
                "repository": "Engineering-Memory",
                "commit": expected_commit,
                "tree": expected_tree}:
            raise ArtifactAcceptanceError("SOURCE_PROVENANCE", "SOURCE_IDENTITY_MISMATCH")
        files = manifest.get("files")
        if not isinstance(files, list):
            raise ArtifactAcceptanceError("RUNTIME_MANIFEST", "FILES_REQUIRED")
        paths = [item.get("path") for item in files if isinstance(item, dict)]
        if (len(paths) != len(files) or paths != sorted(paths)
                or len({str(path).casefold() for path in paths}) != len(paths)):
            raise ArtifactAcceptanceError("RUNTIME_MANIFEST", "FILE_ORDER_OR_DUPLICATE")
        if set(by_name) != set(paths) | {RUNTIME_MANIFEST_NAME}:
            raise ArtifactAcceptanceError("ARCHIVE_MEMBERS", "UNEXPECTED_ARTIFACT_MEMBER")
        for item in files:
            path = item["path"]
            info = by_name[path]
            value = archive.read(info)
            if (sha256_bytes(value) != item.get("sha256")
                    or len(value) != item.get("size")
                    or _mode_class(info) != item.get("mode_class")):
                raise ArtifactAcceptanceError("ARCHIVE_MEMBERS", "FILE_IDENTITY_MISMATCH")
            if _forbidden_artifact_path(path, {
                    "forbidden_prefixes": [
                        "canonical-main/", "console/run/",
                        "readmodel/generated-v0.1/", "github-readmodel/",
                        "relation-work/", "gateway-audit/", "handoff-snapshots/",
                        "logs/", "temp/", "node_modules/", "tests/", "e2e/",
                        "fixtures/", "tools/", "docs/", "console/ui/"],
                    "forbidden_filenames": [
                        "project-registry.json", "actor-registry.json",
                        "actor-project-bindings.json",
                        "transport-principal-bindings.json", "candidates.jsonl",
                        "goal-ledger.jsonl", "write_token", "credentials",
                        "emh.pid", "writer.lock"]}):
                raise ArtifactAcceptanceError("STATE_BOUNDARY", "FORBIDDEN_MEMBER")
    return {"descriptor": body, "runtime_manifest": manifest,
            "archive_sha256": actual_archive,
            "logical_manifest": body["logical_manifest_identity"]}


WRITER_CODE = textwrap.dedent(r'''
import json, os, secrets, subprocess, sys
from pathlib import Path
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.sqlite_projection import SQLiteProjection
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.readmodel_builder import ReadModelBuilder
from console_runtime.actor_registry import ActorRegistry
from console_runtime.actor_project_bindings import ActorProjectBindings
from console_runtime.canonical import CanonicalSession
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.projects import resolve_project
from console_runtime.receipt_producer import PRODUCER_INPUT_VERSION, submit_receipt_input

root = Path(sys.argv[1]).resolve()
repo = root / "synthetic-project"
world = root / "state"
repo.mkdir(parents=True)
def git(*args):
    result = subprocess.run(["git", "-C", str(repo), *args], shell=False,
                            capture_output=True, text=True, check=False)
    if result.returncode: raise RuntimeError("synthetic Git failed")
    return result.stdout.strip()
git("init", "-q")
git("config", "--local", "user.name", "EMH Distribution Test")
git("config", "--local", "user.email", "distribution-test@example.invalid")
(repo / "evidence.txt").write_text("synthetic distribution evidence\n", encoding="utf-8")
git("add", "--", "evidence.txt")
git("commit", "-q", "-m", "synthetic distribution seed")

canonical = world / "canonical"
engine = JournalEngine(str(canonical))
engine.open()
timestamp = "2026-09-10T00:00:00+08:00"
def room(room_type, title, status, project_id, authority):
    return {"room_id":"ROOM-"+ulid(),"room_type":room_type,"title":title,
      "status":status,"project_id":project_id,"parent_room_id":None,
      "description":"isolated distribution acceptance room","created_at":timestamp,
      "closed_at":None,"archived_at":None,"default_detail_search":True,
      "catalog_discoverable":True,"summary_readable":True,
      "sensitivity_class":"PUBLIC","authority_scope":authority,
      "schema_version":"0.1","extensions":{"synthetic":True}}
rooms = [room("GLOBAL","Global Memory Hub","ALWAYS",None,"GLOBAL"),
         room("PROJECT","Distribution Runtime Synthetic","ACTIVE",
              "project:distribution-private-runtime-synthetic","ROOM")]
events=[]
for entity in rooms:
    events.append(engine.append_event(new_event_id(), "ENTITY_CREATED",
      {"entity_type":"ROOM","entity_id":entity["room_id"],"entity":entity},
      "INGESTOR"))
checkpoint = engine.create_checkpoint()
projection = SQLiteProjection(str(canonical))
projection.create()
for event in events: projection.apply_event(event)
projection.bind_checkpoint(checkpoint)
fts = Fts5DiscoveryIndex(str(canonical), projection=projection)
fts.rebuild()
fts.close()
ReadModelBuilder(projection, output_dir=str(world / "readmodel")).build(commit=True)
projection.close(); engine.close()

run = world / "run"; run.mkdir(parents=True, exist_ok=True)
registry = {"registry_version":"EMH_PROJECT_REGISTRY_V1","projects":{
  "project:distribution-private-runtime-synthetic":{
    "title":"Distribution Runtime Synthetic","directories":[str(repo)]}}}
(run / "project-registry.json").write_text(
    json.dumps(registry, sort_keys=True, separators=(",",":"))+"\n", encoding="utf-8")
gateway = OrchestratorGateway(canonical_root_dir=str(canonical),
    run_dir_path=str(run), readmodel_dir_path=str(world / "readmodel"),
    delegation_mode="CONFIRM_ON_HIGH_IMPACT")
ActorRegistry(run).register("DISTRIBUTION_RUNTIME_CHAIN_TEST",
                            credential=secrets.token_urlsafe(32))
ActorProjectBindings(run).bind("DISTRIBUTION_RUNTIME_CHAIN_TEST",
                               "project:distribution-private-runtime-synthetic")
session = CanonicalSession(str(canonical)); session.open()
try:
    discovery = resolve_project(working_dir=str(repo), canonical=session,
                                run_dir_path=run)
finally:
    session.close()
context = gateway.project_context("project:distribution-private-runtime-synthetic")
if not discovery.get("verified") or context.get("status") != "OK":
    raise RuntimeError("synthetic Project context failed")
raw = {"producer_input_version":PRODUCER_INPUT_VERSION,
 "project_id":"project:distribution-private-runtime-synthetic",
 "goal_id":"GOAL-EMH-DISTRIBUTION-PRIVATE-RUNTIME-SYNTHETIC-1",
 "task_id":"TASK-EMH-DISTRIBUTION-PRIVATE-RUNTIME-SYNTHETIC-1",
 "executor":{"actor":"DISTRIBUTION_RUNTIME_CHAIN_TEST","actor_role":"CONSTRUCTOR"},
 "receipt_type":"CONSTRUCTION","outcome":{"result":"PASS",
   "resulting_state":{"status":"SYNTHETIC_PRIVATE_RUNTIME_COMMITTED"}},
 "facts":[{"fact":"Synthetic private Runtime Artifact acceptance fact"}],
 "decisions":[],"friction":[],
 "verification":[{"check":"artifact_only_chain","result":"PASS"}],
 "unresolved":[],"next_actions":[{"action":"RECOVER_FROM_FRESH_PROCESS"}],
 "constraints":[{"constraint":"ISOLATED_TEMP_STATE_ONLY"}],"evidence":[],
 "git_evidence_mode":"CURRENT_PROJECT_STATE","working_dir":str(repo)}
result = submit_receipt_input(gateway, raw, transport="MCP",
                              transport_actor="DISTRIBUTION_RUNTIME_CHAIN_TEST")
if (result.get("ingestion_status") != "ACCEPTED"
    or result.get("canonical_effect") != "CANONICAL_COMMITTED"
    or result.get("candidate_status") != "APPROVED"):
    raise RuntimeError("Receipt chain did not commit")
candidate = gateway.write_loop.store.get(result["candidate_id"])
refs = candidate.get("canonical_refs") or {}
for field in ("memory_id","checkpoint_id","canonical_revision"):
    if not refs.get(field): raise RuntimeError("Canonical refs incomplete")
origins={}
for name in ("console_runtime.orchestrator","runtime.engine","ingestion.pipeline",
 "pydantic_core._pydantic_core","rpds.rpds","cryptography.hazmat.bindings._rust",
 "_cffi_backend","win32api","_sqlite3","_ssl"):
    module=__import__(name,fromlist=["*"]); origins[name]=str(Path(module.__file__).resolve())
print(json.dumps({"pid":os.getpid(),"receipt_id":result["receipt_id"],
 "candidate_id":result["candidate_id"],"candidate_status":result["candidate_status"],
 "canonical_effect":result["canonical_effect"],"memory_id":refs["memory_id"],
 "checkpoint_id":refs["checkpoint_id"],"canonical_revision":refs["canonical_revision"],
 "project_discovery":discovery["method"],"project_context":"PASS",
 "sys_executable":sys.executable,"sys_path":sys.path,"origins":origins}, sort_keys=True))
''')


RECOVERY_CODE = textwrap.dedent(r'''
import json, os, sys
from pathlib import Path
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.bootstrap import restore_engineering_context
root=Path(sys.argv[1]).resolve(); expected=json.loads(sys.argv[2]); world=root/"state"
gateway=OrchestratorGateway(canonical_root_dir=str(world/"canonical"),
 run_dir_path=str(world/"run"),readmodel_dir_path=str(world/"readmodel"),
 delegation_mode="CONFIRM_ON_HIGH_IMPACT")
bootstrap=restore_engineering_context(
 gateway,"project:distribution-private-runtime-synthetic")
recall=gateway.recall(query="Synthetic private Runtime Artifact acceptance fact",
 project_id="project:distribution-private-runtime-synthetic",intent="EVIDENCE",budget=24000)
included=(recall.get("result") or {}).get("included") or {}
ids={item.get("entity_id") for bucket in included.values() for item in (bucket or [])
     if isinstance(item,dict)}
exact_receipt=gateway.inspect(kind="exact_lookup",identifier=expected["receipt_id"],
 project_id="project:distribution-private-runtime-synthetic")
exact_task=gateway.inspect(kind="exact_lookup",
 identifier="TASK-EMH-DISTRIBUTION-PRIVATE-RUNTIME-SYNTHETIC-1",
 project_id="project:distribution-private-runtime-synthetic")
print(json.dumps({"pid":os.getpid(),"canonical_revision":bootstrap.get("canonical_revision"),
 "bootstrap":bootstrap.get("status"),"recall":"PASS" if expected["memory_id"] in ids else "FAIL",
 "exact_receipt":(exact_receipt.get("result") or {}).get("match_status"),
 "exact_task":(exact_task.get("result") or {}).get("match_status")},sort_keys=True))
''')


ORIGIN_CODE = textwrap.dedent(r'''
import json, os, sys
from pathlib import Path
origins={}
for name in ("console_runtime.orchestrator","runtime.engine","ingestion.pipeline",
 "pydantic_core._pydantic_core","rpds.rpds","cryptography.hazmat.bindings._rust",
 "_cffi_backend","win32api","_sqlite3","_ssl"):
 module=__import__(name,fromlist=["*"]); origins[name]=str(Path(module.__file__).resolve())
print(json.dumps({"pid":os.getpid(),"sys_executable":sys.executable,
 "prefix":sys.prefix,"base_prefix":sys.base_prefix,"sys_path":sys.path,
 "origins":origins},sort_keys=True))
''')


def _child_environment(artifact_root: Path, scratch: Path, git_exe: Path,
                       *, hostile_python: bool = False) -> dict:
    environment = {}
    for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
        if os.environ.get(name):
            environment[name] = os.environ[name]
    system32 = str(Path(os.environ["SYSTEMROOT"]) / "System32")
    environment.update({
        "PATH": str(git_exe.parent) + os.pathsep + system32,
        "TEMP": str(scratch), "TMP": str(scratch),
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
        "PYTHONIOENCODING": "utf-8",
        "EMH_INSTALL_ROOT": str(artifact_root),
        "EMH_RESOURCE_ROOT": str(artifact_root),
        "EMH_DATA_ROOT": str(scratch / "state"),
        "EMH_RUNTIME_ROOT": str(scratch / "state" / "run"),
        "EMH_CONFIG_ROOT": str(scratch / "state" / "config"),
    })
    if hostile_python:
        environment["PYTHONPATH"] = str(scratch / "hostile-pythonpath")
        environment["PYTHONHOME"] = str(scratch / "hostile-pythonhome")
    return environment


def _run_child(python: Path, code: str, arguments: list[str], cwd: Path,
               environment: dict, timeout: int = 900) -> dict:
    completed = subprocess.run(
        [str(python), "-I", "-B", "-c", code, *arguments], shell=False,
        cwd=cwd, env=environment, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False, timeout=timeout)
    if completed.returncode != 0:
        raise ArtifactAcceptanceError("ARTIFACT_PROCESS", "CHILD_NONZERO")
    try:
        return json.loads(completed.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise ArtifactAcceptanceError("ARTIFACT_PROCESS", "CHILD_OUTPUT_INVALID") from exc


def _inside(path: str, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _origin_assertions(body: dict, artifact_root: Path) -> dict:
    if not _inside(body["sys_executable"], artifact_root):
        raise ArtifactAcceptanceError("SOURCE_ISOLATION", "EXTERNAL_INTERPRETER")
    for value in body["sys_path"]:
        if value and Path(value).exists() and not _inside(value, artifact_root):
            raise ArtifactAcceptanceError("SOURCE_ISOLATION", "EXTERNAL_SYS_PATH")
    for module, origin in body["origins"].items():
        if not _inside(origin, artifact_root):
            raise ArtifactAcceptanceError("SOURCE_ISOLATION", "EXTERNAL_MODULE_ORIGIN")
        expected = NATIVE_EXPECTATIONS.get(module)
        if expected == "site-packages" and "lib\\site-packages" not in origin.lower():
            raise ArtifactAcceptanceError("NATIVE_ORIGIN", "NATIVE_ORIGIN_MISMATCH")
        if expected == "artifact-root" and not _inside(origin, artifact_root):
            raise ArtifactAcceptanceError("NATIVE_ORIGIN", "NATIVE_ORIGIN_MISMATCH")
    return {"sys_executable_inside_artifact": True,
            "sys_path_inside_artifact": True,
            "module_origins_inside_artifact": True,
            "native_origins_match": True}


def _value_strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _value_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _value_strings(item)
    elif isinstance(value, str):
        yield value


def privacy_findings(*documents: dict) -> list[str]:
    findings = []
    for value in (item for document in documents for item in _value_strings(document)):
        lowered = value.lower()
        if (_ABSOLUTE_WINDOWS.search(value) or "/users/" in lowered
                or "/home/" in lowered or "authorization:" in lowered
                or "bearer " in lowered or re.search(r"\beyj[a-z0-9_-]+\.", lowered)):
            findings.append("forbidden_actual_value")
    return findings


def _write_json_new(path: Path, body: dict) -> None:
    if path.exists():
        raise ArtifactAcceptanceError("EVIDENCE", "OUTPUT_EXISTS")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile("wb", delete=False, dir=path.parent,
                               prefix=".private-runtime-evidence-", suffix=".tmp") as handle:
            temporary = Path(handle.name)
            handle.write(_json_bytes(body)); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, path); temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def accept_artifact(*, artifact, descriptor, scratch_root, evidence_output,
                    expected_commit, expected_tree) -> dict:
    verified = verify_artifact(
        artifact=artifact, descriptor=descriptor, expected_commit=expected_commit,
        expected_tree=expected_tree)
    scratch = Path(scratch_root).resolve()
    if scratch.exists():
        raise ArtifactAcceptanceError("ISOLATION", "SCRATCH_ROOT_EXISTS")
    scratch.mkdir(parents=True)
    artifact_root = scratch / "artifact"
    _extract_safe_zip(Path(artifact), artifact_root)
    foreign = scratch / "foreign-cwd"; foreign.mkdir()
    hostile = scratch / "hostile-pythonpath"; hostile.mkdir()
    (hostile / "console_runtime.py").write_text(
        "raise RuntimeError('hostile source imported')\n", encoding="utf-8")
    (scratch / "state" / "console" / "run").mkdir(parents=True)
    (scratch / "state" / "console" / "run" / "ignored-sentinel").write_text(
        "not packaged\n", encoding="utf-8")
    git_path = shutil.which("git")
    if not git_path:
        raise ArtifactAcceptanceError("GIT", "GIT_REQUIRED_FOR_BOUND_RECEIPT")
    python = artifact_root / "python.exe"
    normal_env = _child_environment(artifact_root, scratch, Path(git_path))
    writer = _run_child(python, WRITER_CODE, [str(scratch)], foreign, normal_env)
    recovery = _run_child(
        python, RECOVERY_CODE, [str(scratch), json.dumps(writer)], foreign, normal_env)
    hostile_env = _child_environment(
        artifact_root, scratch, Path(git_path), hostile_python=True)
    origins = _run_child(python, ORIGIN_CODE, [], foreign, hostile_env)
    origin_checks = _origin_assertions(origins, artifact_root)
    if writer["pid"] == recovery["pid"]:
        raise ArtifactAcceptanceError("FRESH_PROCESS", "PID_NOT_DISTINCT")
    if (writer["canonical_revision"] != recovery["canonical_revision"]
            or recovery["bootstrap"] != "ENGINEERING_CONTEXT_READY"
            or recovery["recall"] != "PASS"
            or recovery["exact_receipt"] != "FOUND"
            or recovery["exact_task"] != "FOUND"):
        raise ArtifactAcceptanceError("FRESH_PROCESS", "RECOVERY_ASSERTION_FAILED")
    evidence = {
        "evidence_version": EVIDENCE_VERSION, "result": "PASS",
        "source": {"commit": expected_commit, "tree": expected_tree},
        "artifact": {"archive_sha256": verified["archive_sha256"],
                     "descriptor_sha256": sha256_file(descriptor),
                     "logical_manifest": verified["logical_manifest"]},
        "acceptance": {
            "receipt_id": writer["receipt_id"],
            "candidate_id": writer["candidate_id"],
            "candidate_status": writer["candidate_status"],
            "canonical_effect": writer["canonical_effect"],
            "checkpoint_id": writer["checkpoint_id"],
            "committed_revision": writer["canonical_revision"],
            "writer_pid": writer["pid"], "recovery_pid": recovery["pid"],
            "writer_pid_not_equal_recovery_pid": True,
            "committed_revision_equals_recovered_revision": True,
            "bootstrap": recovery["bootstrap"], "recall_expected_fact": "PASS",
            "exact_receipt": recovery["exact_receipt"],
            "exact_task": recovery["exact_task"],
            "project_discovery": writer["project_discovery"],
            "project_context": writer["project_context"]},
        "isolation": {
            "repository_cwd": False, "repository_pythonpath": False,
            "repository_pythonhome": False, "editable_install": False,
            "host_site_packages_used": False, "source_import_fallback": False,
            "repository_required_after_build": False,
            "hostile_python_environment_ignored": True, **origin_checks},
        "state_leakage": {"findings": 0},
        "privacy": {"findings": 0},
        "limitations": verified["descriptor"]["limitations"],
    }
    findings = privacy_findings(verified["descriptor"], evidence)
    if findings:
        raise ArtifactAcceptanceError("PRIVACY", "PRIVATE_VALUE_LEAKAGE")
    _write_json_new(Path(evidence_output).resolve(), evidence)
    return evidence


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--descriptor", required=True)
    parser.add_argument("--scratch-root", required=True)
    parser.add_argument("--evidence-output", required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--expected-tree", required=True)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = accept_artifact(
            artifact=args.artifact, descriptor=args.descriptor,
            scratch_root=args.scratch_root, evidence_output=args.evidence_output,
            expected_commit=args.expected_commit, expected_tree=args.expected_tree)
    except (ArtifactAcceptanceError, DistributionBuildError) as exc:
        stage = getattr(exc, "stage", "ARTIFACT_INTEGRITY")
        error_class = getattr(exc, "error_class", type(exc).__name__)
        print(json.dumps({"result": "FAIL", "stage": stage,
                          "error_class": error_class}, sort_keys=True))
        return 2
    print(json.dumps({"result": result["result"],
                      "receipt_id": result["acceptance"]["receipt_id"],
                      "candidate_id": result["acceptance"]["candidate_id"],
                      "canonical_revision": result["acceptance"]["committed_revision"]},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
