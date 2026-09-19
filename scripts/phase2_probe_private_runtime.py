"""Verify and accept a Windows private Runtime Artifact without source imports."""
from __future__ import annotations

import argparse
from collections import defaultdict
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
    _normalize_name,
    _read_record,
    _validate_record_integrity,
    sha256_bytes,
    sha256_file,
    application_artifacts,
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
_WINDOWS_USER_PATH = re.compile(
    rb"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\", re.IGNORECASE)
_POSIX_USER_PATH = re.compile(
    rb"/(?:Users|home)/[A-Za-z0-9._-]+/", re.IGNORECASE)
_PROJECT_ID_VALUE = re.compile(
    rb"\bproject:[a-z0-9][a-z0-9._-]*", re.IGNORECASE)
_BEARER_VALUE = re.compile(
    rb"\bBearer[ \t]+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)
_AUTHORIZATION_VALUE = re.compile(
    rb"\bAuthorization:[ \t]+(?:Bearer[ \t]+)?"
    rb"[A-Za-z0-9._~+/=-]{16,}\b", re.IGNORECASE)
_JWT_VALUE = re.compile(
    rb"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_NON_PRODUCTION_PROJECT_MARKERS = (
    b"example", b"sandbox", b"synthetic", b"test")
_NATIVE_SUFFIXES = {".pyd", ".dll"}
_MEMBER_PROVENANCE_FIELDS = {
    "dependency", "wheel_filename", "wheel_sha256", "source_member",
    "source_member_sha256", "materialized_member",
    "materialized_member_sha256", "materialization",
}
_EXACT_RELOCATIONS = {
    "pywin32_system32/pywintypes311.dll": "pywintypes311.dll",
    "pywin32_system32/pythoncom311.dll": "pythoncom311.dll",
}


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
                    expected_tree, allow_legacy_application_identity=False) -> dict:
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
        dependencies = manifest.get("dependencies")
        provenance = manifest.get("dependency_provenance") or {}
        member_provenance = manifest.get("dependency_member_provenance")
        record_claim = manifest.get("record_integrity") or {}
        if (not isinstance(dependencies, list)
                or not isinstance(member_provenance, list)
                or provenance != {
                    "exact_path_binding": True,
                    "installer_input_wheels": len(dependencies),
                    "manifest_wheels": len(dependencies),
                    "unexpected_install_source": False,
                    "verified_wheels": len(dependencies),
                }
                or record_claim.get("result") != "PASS"
                or record_claim.get("distributions") != len(dependencies)
                or record_claim.get("stale_entries") != 0):
            raise ArtifactAcceptanceError(
                "DEPENDENCY_PROVENANCE", "DEPENDENCY_PROVENANCE_MISMATCH")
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
        try:
            if ("application_identity" in body) != ("application_identity" in manifest):
                raise application_artifacts.ArtifactVerificationError("APPLICATION_IDENTITY_INCOMPLETE")
            application_check = application_artifacts.verify_application_identity(
                manifest, archive.read, required=not allow_legacy_application_identity)
            if "application_identity" in body:
                application_artifacts.validate_application_identity(body["application_identity"])
                if body["application_identity"] != manifest["application_identity"]:
                    raise application_artifacts.ArtifactVerificationError("APPLICATION_IDENTITY_MISMATCH")
        except application_artifacts.ArtifactVerificationError as exc:
            raise ArtifactAcceptanceError("APPLICATION_IDENTITY", exc.code) from exc
    return {"descriptor": body, "runtime_manifest": manifest,
            "archive_sha256": actual_archive,
            "application_identity_validation": application_check,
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
        encoded = value.encode("utf-8", errors="ignore")
        if (_WINDOWS_USER_PATH.search(encoded)
                or _POSIX_USER_PATH.search(encoded)
                or _BEARER_VALUE.search(encoded)
                or _AUTHORIZATION_VALUE.search(encoded)
                or _JWT_VALUE.search(encoded)):
            findings.append("forbidden_actual_value")
    return findings


def _dependency_member_owners(artifact_root: Path,
                              runtime_manifest: dict) -> dict[str, str]:
    site_packages = artifact_root / "Lib" / "site-packages"
    declared = {
        _normalize_name(item["normalized_name"]): item
        for item in runtime_manifest["dependencies"]
    }
    owners = {}
    for metadata in sorted(site_packages.glob("*.dist-info/METADATA")):
        name = None
        for line in metadata.read_text(
                encoding="utf-8", errors="strict").splitlines():
            if line.startswith("Name:"):
                name = _normalize_name(line.split(":", 1)[1].strip())
                break
        if name not in declared:
            raise ArtifactAcceptanceError(
                "DEPENDENCY_PROVENANCE", "UNDECLARED_DISTRIBUTION")
        record = metadata.parent / "RECORD"
        if not record.is_file():
            raise ArtifactAcceptanceError(
                "DEPENDENCY_PROVENANCE", "RECORD_MISSING")
        for record_path, _digest, _size in _read_record(record):
            path = PurePosixPath(record_path)
            if path.is_absolute() or ".." in path.parts or "\\" in record_path:
                raise ArtifactAcceptanceError(
                    "DEPENDENCY_PROVENANCE", "UNSAFE_RECORD_PATH")
            relative = (Path("Lib/site-packages")
                        .joinpath(*path.parts).as_posix())
            previous = owners.get(relative)
            if previous is not None and previous != name:
                raise ArtifactAcceptanceError(
                    "DEPENDENCY_PROVENANCE", "AMBIGUOUS_MEMBER_OWNER")
            owners[relative] = name
    if len({owner for owner in owners.values()}) != len(declared):
        raise ArtifactAcceptanceError(
            "DEPENDENCY_PROVENANCE", "DISTRIBUTION_OWNER_SET_MISMATCH")
    return owners


def _relative_member(value) -> str | None:
    if not isinstance(value, str) or not value or "\\" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or "." in path.parts or ".." in path.parts:
        return None
    if ":" in path.parts[0]:
        return None
    return path.as_posix()


def _verified_member_provenance(artifact_root: Path, runtime_manifest: dict,
                                owners: dict[str, str]) -> tuple[dict, list[dict]]:
    """Validate every claimed source-to-final dependency member binding."""
    dependencies = {}
    for item in runtime_manifest.get("dependencies") or []:
        if not isinstance(item, dict):
            continue
        name = _normalize_name(str(item.get("normalized_name") or ""))
        if name:
            dependencies[name] = item
    records = runtime_manifest.get("dependency_member_provenance")
    if not isinstance(records, list):
        records = []
    materialized_counts = defaultdict(int)
    for record in records:
        if isinstance(record, dict):
            member = _relative_member(record.get("materialized_member"))
            if member is not None:
                materialized_counts[member.casefold()] += 1

    valid = {}
    failures = []

    def fail(member: str, reason: str) -> None:
        failures.append({"member": member, "reason": reason})

    for record in records:
        if not isinstance(record, dict) or set(record) != _MEMBER_PROVENANCE_FIELDS:
            fail("<invalid>", "MEMBER_PROVENANCE_FIELDS_INVALID")
            continue
        source = _relative_member(record["source_member"])
        materialized = _relative_member(record["materialized_member"])
        if source is None or materialized is None:
            fail("<invalid>", "MEMBER_PROVENANCE_PATH_INVALID")
            continue
        if materialized_counts[materialized.casefold()] != 1:
            fail(materialized, "DUPLICATE_MEMBER_PROVENANCE")
            continue
        dependency = _normalize_name(str(record["dependency"]))
        declared = dependencies.get(dependency)
        if declared is None:
            fail(materialized, "DEPENDENCY_OWNER_UNKNOWN")
            continue
        if (record["wheel_filename"] != declared.get("artifact_filename")
                or record["wheel_sha256"] != declared.get("sha256")):
            fail(materialized, "WHEEL_IDENTITY_MISMATCH")
            continue
        source_sha = record["source_member_sha256"]
        materialized_sha = record["materialized_member_sha256"]
        if (not isinstance(source_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", source_sha)
                or not isinstance(materialized_sha, str)
                or not re.fullmatch(r"[0-9a-f]{64}", materialized_sha)
                or source_sha != materialized_sha):
            fail(materialized, "SOURCE_MATERIALIZED_IDENTITY_MISMATCH")
            continue
        target = artifact_root.joinpath(*PurePosixPath(materialized).parts)
        if not target.is_file() or sha256_file(target) != materialized_sha:
            fail(materialized, "MATERIALIZED_MEMBER_HASH_MISMATCH")
            continue
        source_owner_member = "Lib/site-packages/" + source
        if owners.get(source_owner_member) != dependency:
            fail(materialized, "SOURCE_MEMBER_OWNER_MISMATCH")
            continue
        kind = record["materialization"]
        if kind == "EXACT_BYTES":
            if (materialized.casefold() != source_owner_member.casefold()
                    or owners.get(materialized) != dependency):
                fail(materialized, "EXACT_BYTES_PATH_MISMATCH")
                continue
        elif kind == "RELOCATE_EXACT_BYTES":
            if (_EXACT_RELOCATIONS.get(source) != materialized
                    or "/" in materialized):
                fail(materialized, "RELOCATION_CONTRACT_MISMATCH")
                continue
        else:
            fail(materialized, "MATERIALIZATION_KIND_UNSUPPORTED")
            continue
        valid[materialized] = record

    required = {
        member for member in owners
        if PurePosixPath(member).suffix.casefold() in _NATIVE_SUFFIXES}
    for source, materialized in _EXACT_RELOCATIONS.items():
        if (artifact_root / materialized).is_file():
            required.add(materialized)
    valid_casefold = {member.casefold() for member in valid}
    for member in sorted(required):
        if member.casefold() not in valid_casefold:
            fail(member, "MEMBER_PROVENANCE_MISSING_OR_INVALID")
    order = [
        (record.get("materialized_member"), record.get("dependency"),
         record.get("source_member"))
        for record in records if isinstance(record, dict)]
    if (len(order) == len(records)
            and all(all(isinstance(value, str) for value in item)
                    for item in order)
            and order != sorted(order)):
        fail("<manifest>", "MEMBER_PROVENANCE_ORDER_INVALID")
    failures = [
        {"member": member, "reason": reason}
        for member, reason in sorted({
            (item["member"], item["reason"]) for item in failures})]
    if failures:
        valid = {}
    return valid, failures


def _private_needles(*paths: Path) -> list[bytes]:
    values = set()
    for path in paths:
        if path is None:
            continue
        text = str(Path(path).resolve())
        if len(text) >= 4:
            values.update({text.casefold(), text.replace("\\", "/").casefold()})
    home = str(Path.home().resolve())
    values.update({home.casefold(), home.replace("\\", "/").casefold()})
    for name in ("RUNNER_TEMP", "GITHUB_WORKSPACE"):
        if os.environ.get(name):
            text = os.environ[name]
            values.update({text.casefold(), text.replace("\\", "/").casefold()})
    return [value.encode("utf-8", errors="ignore") for value in sorted(values)]


def _distinct_pattern_matches(payload: bytes, patterns: tuple[re.Pattern, ...]) -> int:
    spans = sorted(
        match.span() for pattern in patterns for match in pattern.finditer(payload))
    distinct: list[tuple[int, int]] = []
    for start, end in spans:
        if distinct and start < distinct[-1][1]:
            previous_start, previous_end = distinct[-1]
            distinct[-1] = (previous_start, max(previous_end, end))
        else:
            distinct.append((start, end))
    return len(distinct)


def _payload_classification(payload: bytes, *, member: str,
                            dependency_owner: str | None,
                            private_needles: list[bytes],
                            member_provenance_verified: bool = False) -> dict:
    lowered = payload.lower()
    first_party_private = 0
    sensitive_matches = _distinct_pattern_matches(
        payload, (_BEARER_VALUE, _AUTHORIZATION_VALUE, _JWT_VALUE))
    production_identities = 0
    for match in _PROJECT_ID_VALUE.finditer(payload):
        value = match.group(0).lower()
        if not any(marker in value for marker in _NON_PRODUCTION_PROJECT_MARKERS):
            production_identities += 1

    native_third_party = (
        dependency_owner is not None
        and member_provenance_verified
        and PurePosixPath(member).suffix.casefold() in _NATIVE_SUFFIXES)
    path_occurrences = (
        len(list(_WINDOWS_USER_PATH.finditer(payload)))
        + len(list(_POSIX_USER_PATH.finditer(payload))))
    exact_private = sum(1 for value in private_needles if value and value in lowered)
    upstream_observations = 0
    package_literal_observations = 0
    if path_occurrences:
        if native_third_party:
            upstream_observations = path_occurrences
        elif dependency_owner is not None and not exact_private:
            package_literal_observations += path_occurrences
        else:
            first_party_private += path_occurrences
    if not (native_third_party and path_occurrences):
        first_party_private += exact_private
    if sensitive_matches and dependency_owner is not None and not exact_private:
        package_literal_observations += sensitive_matches
        sensitive = 0
    else:
        sensitive = sensitive_matches
    return {
        "first_party_private": first_party_private,
        "sensitive": sensitive,
        "production_identities": production_identities,
        "upstream_observations": upstream_observations,
        "package_literal_observations": package_literal_observations,
    }


def scan_artifact_privacy(*, artifact: Path, descriptor: dict,
                          runtime_manifest: dict, artifact_root: Path,
                          evidence_document: dict) -> dict:
    owners = _dependency_member_owners(artifact_root, runtime_manifest)
    member_provenance, provenance_failures = _verified_member_provenance(
        artifact_root, runtime_manifest, owners)
    needles = _private_needles(
        Path(__file__).resolve().parents[1], artifact.parent,
        artifact_root.parent)
    totals = defaultdict(int)
    observations = defaultdict(int)
    package_observations = defaultdict(int)

    def classify(payload: bytes, member: str):
        provenance = member_provenance.get(member)
        dependency_owner = (provenance or {}).get(
            "dependency", owners.get(member))
        result = _payload_classification(
            payload, member=member, dependency_owner=dependency_owner,
            private_needles=needles,
            member_provenance_verified=provenance is not None)
        for key, value in result.items():
            totals[key] += value
        if result["upstream_observations"]:
            observations[(dependency_owner, member)] += result[
                "upstream_observations"]
        if result["package_literal_observations"]:
            package_observations[(dependency_owner, member)] += result[
                "package_literal_observations"]

    with zipfile.ZipFile(artifact) as archive:
        archive_results = {}
        for item in runtime_manifest["files"]:
            member = item["path"]
            payload = archive.read(member)
            result = _payload_classification(
                payload, member=member,
                dependency_owner=(member_provenance.get(member) or {}).get(
                    "dependency", owners.get(member)),
                private_needles=needles,
                member_provenance_verified=member in member_provenance)
            archive_results[member] = result
            classify(payload, member)
        manifest_payload = archive.read(RUNTIME_MANIFEST_NAME)
        classify(manifest_payload, RUNTIME_MANIFEST_NAME)

    extracted_results = {}
    for item in runtime_manifest["files"]:
        member = item["path"]
        payload = artifact_root.joinpath(*PurePosixPath(member).parts).read_bytes()
        extracted_results[member] = _payload_classification(
            payload, member=member,
            dependency_owner=(member_provenance.get(member) or {}).get(
                "dependency", owners.get(member)),
            private_needles=needles,
            member_provenance_verified=member in member_provenance)
    if extracted_results != archive_results:
        raise ArtifactAcceptanceError("PRIVACY", "EXTRACTED_SCAN_MISMATCH")

    for name, document in (("descriptor", descriptor),
                           ("acceptance-evidence", evidence_document)):
        classify(_json_bytes(document), name)

    report = {
        "archive_member_payloads_scanned": True,
        "extracted_member_payloads_scanned": True,
        "materialized_runtime_manifest_scanned": True,
        "descriptor_and_evidence_scanned": True,
        "first_party_private_findings": totals["first_party_private"],
        "sensitive_value_findings": totals["sensitive"],
        "production_identity_findings": totals["production_identities"],
        "dependency_member_provenance": {
            "records_declared": len(
                runtime_manifest.get("dependency_member_provenance") or []),
            "records_verified": len(member_provenance),
            "failures": provenance_failures,
            "result": "PASS" if not provenance_failures else "FAIL",
        },
        "third_party_build_provenance_observations": {
            "count": totals["upstream_observations"],
            "member_provenance_verified": not provenance_failures,
            "members": [
                {"dependency": dependency,
                 "classification": "THIRD_PARTY_UPSTREAM_BUILD_PATH",
                 "member": member, "occurrences": count}
                for (dependency, member), count in sorted(observations.items())
            ],
        },
        "third_party_package_literal_observations": {
            "count": totals["package_literal_observations"],
            "members": [
                {"dependency": dependency,
                 "classification": "THIRD_PARTY_PACKAGE_LITERAL",
                 "member": member, "occurrences": count}
                for (dependency, member), count
                in sorted(package_observations.items())
            ],
        },
    }
    report["result"] = "PASS" if not (
        report["first_party_private_findings"]
        or report["sensitive_value_findings"]
        or report["production_identity_findings"]
        or provenance_failures) else "FAIL"
    return report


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
                    expected_commit, expected_tree, allow_legacy_application_identity=False) -> dict:
    verified = verify_artifact(
        artifact=artifact, descriptor=descriptor, expected_commit=expected_commit,
        expected_tree=expected_tree, allow_legacy_application_identity=allow_legacy_application_identity)
    scratch = Path(scratch_root).resolve()
    if scratch.exists():
        raise ArtifactAcceptanceError("ISOLATION", "SCRATCH_ROOT_EXISTS")
    scratch.mkdir(parents=True)
    artifact_root = scratch / "artifact"
    _extract_safe_zip(Path(artifact), artifact_root)
    try:
        record_integrity = _validate_record_integrity(
            artifact_root / "Lib" / "site-packages",
            len(verified["runtime_manifest"]["dependencies"]))
    except DistributionBuildError as exc:
        raise ArtifactAcceptanceError(
            "DEPENDENCY_PROVENANCE", "RECORD_INTEGRITY_FAILED") from exc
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
        "evidence_version": EVIDENCE_VERSION, "result": "PENDING_PRIVACY",
        "source": {"commit": expected_commit, "tree": expected_tree},
        "artifact": {"archive_sha256": verified["archive_sha256"],
                     "descriptor_sha256": sha256_file(descriptor),
                     "logical_manifest": verified["logical_manifest"]},
        "application_identity_validation": verified["application_identity_validation"],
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
        "dependency_provenance": verified["runtime_manifest"][
            "dependency_provenance"],
        "record_integrity": record_integrity,
        "limitations": verified["descriptor"]["limitations"],
    }
    privacy = scan_artifact_privacy(
        artifact=Path(artifact).resolve(), descriptor=verified["descriptor"],
        runtime_manifest=verified["runtime_manifest"],
        artifact_root=artifact_root, evidence_document=evidence)
    if privacy["result"] != "PASS":
        raise ArtifactAcceptanceError("PRIVACY", "PRIVATE_VALUE_LEAKAGE")
    evidence["privacy"] = privacy
    evidence["result"] = "PASS"
    if privacy_findings(evidence):
        raise ArtifactAcceptanceError("PRIVACY", "EVIDENCE_VALUE_LEAKAGE")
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
    parser.add_argument("--allow-legacy-application-identity", action="store_true",
                        help="Explicit historical verification; wholly absent extensions remain LEGACY, never VERIFIED")
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = accept_artifact(
            artifact=args.artifact, descriptor=args.descriptor,
            scratch_root=args.scratch_root, evidence_output=args.evidence_output,
            expected_commit=args.expected_commit, expected_tree=args.expected_tree,
            allow_legacy_application_identity=args.allow_legacy_application_identity)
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
