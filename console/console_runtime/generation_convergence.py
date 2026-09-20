"""Fail-closed production carrier generation convergence contracts.

The artifact contract binds first-party carrier code.  The installation host
contract additionally binds restart Tasks and the independently installed
Tunnel dependencies.  External STDIO clients keep their own lifecycle; their
only authority is an exact, request-scoped runtime-manifest attestation.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re


ARTIFACT_CONTRACT_VERSION = "EMH_PRODUCTION_GENERATION_CONVERGENCE_V1"
HOST_CONTRACT_VERSION = "EMH_PRODUCTION_CARRIER_HOST_CONTRACT_V1"
INGRESS_PROTOCOL = "EMH_EXTERNAL_INGRESS_ATTESTATION_V1"
WRITE_POLICY = "EXACT_SELECTED_RUNTIME_MANIFEST"
LOCAL_CLI_WRITE_POLICY = "EXACT_SELECTED_RUNTIME_REQUEST_BOUND"
LOCAL_CLI_ENTRYPOINT = "console/emh.py"
LOCAL_CLI_INTERPRETER = "python.exe"
LOCAL_CLI_MODULES = (
    "console/console_runtime/generation_convergence.py",
    "console/console_runtime/installation.py",
    "console/console_runtime/orchestrator.py",
    "console/console_runtime/receipt_gateway.py",
    "console/console_runtime/receipt_producer.py",
)

HEADER_GENERATION = "x-emh-carrier-generation"
HEADER_PROTOCOL = "x-emh-ingress-contract"
HEADER_MANIFEST = "x-emh-runtime-manifest-sha256"
HEADER_COMMIT = "x-emh-source-commit"
HEADER_TREE = "x-emh-source-tree"
HEADER_APPLICATION = "x-emh-application-identity-sha256"
ATTESTATION_HEADERS = (
    HEADER_GENERATION, HEADER_PROTOCOL, HEADER_MANIFEST, HEADER_COMMIT,
    HEADER_TREE, HEADER_APPLICATION,
)

_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_GIT_OID = re.compile(r"[0-9a-f]{40}\Z")
_ROLE_PATHS = {
    "gateway": ("console/console_runtime/installation.py",),
    "console": (
        "console/console_runtime/server.py",
        "console/console_runtime/resident.py",
    ),
    "tunnel": ("console/console_runtime/tunnel_resident.py",),
}


class GenerationConvergenceError(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=True, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def digest_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def digest_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_digest(value) -> bool:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _valid_git_oid(value) -> bool:
    return isinstance(value, str) and bool(_GIT_OID.fullmatch(value))


def _application_identity_digest(value) -> str:
    if not isinstance(value, dict):
        raise GenerationConvergenceError("APPLICATION_IDENTITY_REQUIRED")
    return digest_bytes(_json_bytes(value))


def build_artifact_contract(*, source, files, application_identity):
    """Build the self-contained first-party carrier contract for a manifest."""
    if (not isinstance(source, dict) or set(source) != {"repository", "commit", "tree"}
            or source["repository"] != "Engineering-Memory"
            or not _valid_git_oid(source["commit"])
            or not _valid_git_oid(source["tree"])):
        raise GenerationConvergenceError("GENERATION_SOURCE_IDENTITY_INVALID")
    by_path = {item.get("path"): item for item in files if isinstance(item, dict)}
    carriers = {}
    for role, paths in _ROLE_PATHS.items():
        members = []
        for path in paths:
            row = by_path.get(path)
            if (not isinstance(row, dict) or not _valid_digest(row.get("sha256"))
                    or type(row.get("size")) is not int or row["size"] < 0):
                raise GenerationConvergenceError(
                    "GENERATION_CARRIER_MEMBER_MISSING")
            members.append({"path": path, "sha256": row["sha256"],
                            "size": row["size"]})
        carriers[role] = {"members": members}
    material = {
        "source": source,
        "application_identity_sha256": _application_identity_digest(
            application_identity),
        "carriers": carriers,
        "external_ingress": {
            "protocol": INGRESS_PROTOCOL,
            "write_policy": WRITE_POLICY,
        },
    }
    return {
        "contract_version": ARTIFACT_CONTRACT_VERSION,
        "generation_id": digest_bytes(_json_bytes(material)),
        **material,
        "rollback_policy": "FULL_CROSS_CARRIER_CLOSURE_REQUIRED",
    }


def validate_artifact_contract(value):
    required = {
        "contract_version", "generation_id", "source",
        "application_identity_sha256", "carriers", "external_ingress",
        "rollback_policy",
    }
    if (not isinstance(value, dict) or set(value) != required
            or value["contract_version"] != ARTIFACT_CONTRACT_VERSION
            or not _valid_digest(value["generation_id"])
            or not _valid_digest(value["application_identity_sha256"])
            or value["rollback_policy"] != "FULL_CROSS_CARRIER_CLOSURE_REQUIRED"
            or value["external_ingress"] != {
                "protocol": INGRESS_PROTOCOL, "write_policy": WRITE_POLICY}):
        raise GenerationConvergenceError("GENERATION_ARTIFACT_CONTRACT_INVALID")
    source = value["source"]
    if (not isinstance(source, dict) or set(source) != {"repository", "commit", "tree"}
            or source["repository"] != "Engineering-Memory"
            or not _valid_git_oid(source["commit"])
            or not _valid_git_oid(source["tree"])):
        raise GenerationConvergenceError("GENERATION_ARTIFACT_CONTRACT_INVALID")
    if set(value["carriers"]) != set(_ROLE_PATHS):
        raise GenerationConvergenceError("GENERATION_ARTIFACT_CONTRACT_INVALID")
    for role, paths in _ROLE_PATHS.items():
        carrier = value["carriers"].get(role)
        members = carrier.get("members") if isinstance(carrier, dict) else None
        if (not isinstance(members, list) or len(members) != len(paths)
                or [item.get("path") for item in members] != list(paths)
                or any(not isinstance(item, dict)
                       or set(item) != {"path", "sha256", "size"}
                       or not _valid_digest(item["sha256"])
                       or type(item["size"]) is not int or item["size"] < 0
                       for item in members)):
            raise GenerationConvergenceError("GENERATION_ARTIFACT_CONTRACT_INVALID")
    material = {key: value[key] for key in (
        "source", "application_identity_sha256", "carriers", "external_ingress")}
    if digest_bytes(_json_bytes(material)) != value["generation_id"]:
        raise GenerationConvergenceError("GENERATION_IDENTITY_MISMATCH")
    return value


def runtime_manifest_attestation(runtime_root=None):
    """Attest the complete materialized manifest, never one connector module."""
    root = (Path(runtime_root) if runtime_root is not None
            else Path(__file__).resolve().parents[2])
    path = root / "runtime-manifest.json"
    try:
        raw = path.read_bytes()
        manifest = json.loads(raw.decode("utf-8"))
        contract = validate_artifact_contract(
            manifest["production_generation_contract"])
    except FileNotFoundError:
        return {"status": "UNATTESTED", "reason_code": "RUNTIME_MANIFEST_MISSING"}
    except (OSError, UnicodeError, ValueError, KeyError,
            GenerationConvergenceError):
        return {"status": "UNKNOWN", "reason_code": "RUNTIME_MANIFEST_INVALID"}
    if (manifest.get("source") != contract["source"]
            or _application_identity_digest(manifest.get("application_identity"))
            != contract["application_identity_sha256"]):
        return {"status": "UNKNOWN", "reason_code": "RUNTIME_MANIFEST_IDENTITY_MISMATCH"}
    return {
        "status": "ATTESTED",
        "protocol": INGRESS_PROTOCOL,
        "carrier_generation": contract["generation_id"],
        "runtime_manifest_sha256": digest_bytes(raw),
        "source_commit": contract["source"]["commit"],
        "source_tree": contract["source"]["tree"],
        "application_identity_sha256": contract["application_identity_sha256"],
    }


def runtime_contract(runtime_root=None):
    """Return the artifact contract only for a valid materialized runtime."""
    root = (Path(runtime_root) if runtime_root is not None
            else Path(__file__).resolve().parents[2])
    path = root / "runtime-manifest.json"
    try:
        raw = path.read_bytes()
        manifest = json.loads(raw.decode("utf-8"))
        contract = validate_artifact_contract(
            manifest["production_generation_contract"])
        attestation = runtime_manifest_attestation(root)
    except (FileNotFoundError, OSError, UnicodeError, ValueError, KeyError,
            GenerationConvergenceError):
        return None
    if attestation.get("status") != "ATTESTED":
        return None
    return {"artifact_contract": contract,
            "runtime_manifest_sha256": digest_bytes(raw)}


def attestation_headers(attestation):
    if not isinstance(attestation, dict) or attestation.get("status") != "ATTESTED":
        return {}
    return {
        HEADER_GENERATION: attestation["carrier_generation"],
        HEADER_PROTOCOL: attestation["protocol"],
        HEADER_MANIFEST: attestation["runtime_manifest_sha256"],
        HEADER_COMMIT: attestation["source_commit"],
        HEADER_TREE: attestation["source_tree"],
        HEADER_APPLICATION: attestation["application_identity_sha256"],
    }


def attestation_from_headers(headers):
    values = {name: headers.get(name, "") for name in ATTESTATION_HEADERS}
    if not any(values.values()):
        return {"status": "UNATTESTED", "reason_code": "CARRIER_ATTESTATION_MISSING"}
    if (not all(values.values()) or values[HEADER_PROTOCOL] != INGRESS_PROTOCOL
            or any(not _valid_digest(values[name]) for name in (
                HEADER_GENERATION, HEADER_MANIFEST, HEADER_APPLICATION))
            or not _valid_git_oid(values[HEADER_COMMIT])
            or not _valid_git_oid(values[HEADER_TREE])):
        return {"status": "UNKNOWN", "reason_code": "CARRIER_ATTESTATION_INVALID"}
    return {
        "status": "ATTESTED",
        "protocol": values[HEADER_PROTOCOL],
        "carrier_generation": values[HEADER_GENERATION],
        "runtime_manifest_sha256": values[HEADER_MANIFEST],
        "source_commit": values[HEADER_COMMIT],
        "source_tree": values[HEADER_TREE],
        "application_identity_sha256": values[HEADER_APPLICATION],
    }


def classify_external_ingress(*, artifact_contract, selected_manifest_sha256,
                              attestation):
    """Classify an independent carrier; UNKNOWN/MISMATCH never gains writes."""
    try:
        contract = validate_artifact_contract(artifact_contract)
    except GenerationConvergenceError:
        return {"compatible": "unknown", "production_write_ingress_allowed": False,
                "reason_code": "SELECTED_GENERATION_CONTRACT_INVALID"}
    if not isinstance(attestation, dict) or attestation.get("status") != "ATTESTED":
        return {"compatible": "unknown", "production_write_ingress_allowed": False,
                "reason_code": (attestation or {}).get(
                    "reason_code", "CARRIER_ATTESTATION_MISSING")}
    expected = {
        "protocol": INGRESS_PROTOCOL,
        "carrier_generation": contract["generation_id"],
        "runtime_manifest_sha256": selected_manifest_sha256,
        "source_commit": contract["source"]["commit"],
        "source_tree": contract["source"]["tree"],
        "application_identity_sha256": contract["application_identity_sha256"],
    }
    if not _valid_digest(selected_manifest_sha256):
        return {"compatible": "unknown", "production_write_ingress_allowed": False,
                "reason_code": "SELECTED_MANIFEST_IDENTITY_INVALID"}
    mismatches = sorted(key for key, value in expected.items()
                        if attestation.get(key) != value)
    return {
        "compatible": not mismatches,
        "production_write_ingress_allowed": not mismatches,
        "reason_code": None if not mismatches else "CARRIER_GENERATION_MISMATCH",
        "mismatched_fields": mismatches,
        "carrier_generation": attestation.get("carrier_generation"),
        "protocol_or_contract_generation": attestation.get("protocol"),
    }


def validate_external_dependencies(value):
    if not isinstance(value, list) or not value:
        raise GenerationConvergenceError("TUNNEL_DEPENDENCY_CONTRACT_REQUIRED")
    names = set()
    normalized = []
    for item in value:
        if (not isinstance(item, dict) or set(item) != {
                "name", "locator", "sha256", "version", "provenance"}
                or not isinstance(item["name"], str) or not item["name"]
                or item["name"] in names or not _valid_digest(item["sha256"])
                or not isinstance(item["locator"], str) or not item["locator"]
                or not isinstance(item["version"], str) or not item["version"]
                or not isinstance(item["provenance"], str) or not item["provenance"]):
            raise GenerationConvergenceError("TUNNEL_DEPENDENCY_CONTRACT_INVALID")
        path = Path(item["locator"])
        if not path.is_absolute():
            raise GenerationConvergenceError("TUNNEL_DEPENDENCY_LOCATOR_INVALID")
        names.add(item["name"])
        normalized.append(dict(item))
    if "tunnel-client" not in names:
        raise GenerationConvergenceError("TUNNEL_CLIENT_CONTRACT_REQUIRED")
    return sorted(normalized, key=lambda item: item["name"])


def observe_external_dependencies(value):
    expected = validate_external_dependencies(value)
    observed = []
    for item in expected:
        path = Path(item["locator"])
        status = "MATCH"
        try:
            if not path.is_file() or path.is_symlink():
                status = "UNKNOWN"
            elif digest_file(path) != item["sha256"]:
                status = "MISMATCH"
        except OSError:
            status = "UNKNOWN"
        observed.append({**item, "status": status})
    return observed


def require_external_dependencies(value):
    observed = observe_external_dependencies(value)
    if any(item["status"] != "MATCH" for item in observed):
        raise GenerationConvergenceError("TUNNEL_DEPENDENCY_IDENTITY_MISMATCH")
    return observed


def build_host_contract(*, artifact_contract, selected_manifest_sha256,
                        controller_artifact, tasks, tunnel_dependencies,
                        legacy_tasks):
    contract = validate_artifact_contract(artifact_contract)
    if (not _valid_digest(selected_manifest_sha256)
            or not isinstance(controller_artifact, dict)
            or set(controller_artifact) != {"archive_sha256", "manifest_sha256"}
            or any(not _valid_digest(item)
                   for item in controller_artifact.values())
            or not isinstance(tasks, dict) or set(tasks) != set(_ROLE_PATHS)):
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    normalized_tasks = {}
    for role, task in tasks.items():
        if (not isinstance(task, dict) or set(task) != {"name", "identity"}
                or not isinstance(task["name"], str) or not task["name"]
                or not _valid_digest(task["identity"])):
            raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
        normalized_tasks[role] = dict(task)
    if (not isinstance(legacy_tasks, dict)
            or set(legacy_tasks) != {
                "EMH-Console-Watchdog", "EMH-Console-Autostart",
                "EMH-MCP-Tunnel"}
            or any(identity is not None and not _valid_digest(identity)
                   for identity in legacy_tasks.values())):
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    return {
        "contract_version": HOST_CONTRACT_VERSION,
        "generation_id": contract["generation_id"],
        "selected_manifest_sha256": selected_manifest_sha256,
        "controller_artifact": dict(controller_artifact),
        "artifact_contract": contract,
        "tasks": normalized_tasks,
        "legacy_tasks": dict(legacy_tasks),
        "tunnel_dependencies": validate_external_dependencies(
            tunnel_dependencies),
        "external_ingress": {
            "protocol": INGRESS_PROTOCOL,
            "write_policy": WRITE_POLICY,
            "accepted_runtime_manifest_sha256": selected_manifest_sha256,
        },
        "local_cli": {
            "entrypoint": LOCAL_CLI_ENTRYPOINT,
            "interpreter": LOCAL_CLI_INTERPRETER,
            "write_policy": LOCAL_CLI_WRITE_POLICY,
        },
        "rollback_policy": "FULL_CROSS_CARRIER_CLOSURE_REQUIRED",
    }


def validate_host_contract(value):
    required = {"contract_version", "generation_id", "selected_manifest_sha256",
                "artifact_contract", "controller_artifact", "tasks", "legacy_tasks", "tunnel_dependencies",
                "external_ingress", "local_cli", "rollback_policy"}
    if (not isinstance(value, dict) or set(value) != required
            or value["contract_version"] != HOST_CONTRACT_VERSION
            or value["rollback_policy"] != "FULL_CROSS_CARRIER_CLOSURE_REQUIRED"):
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    rebuilt = build_host_contract(
        artifact_contract=value["artifact_contract"],
        selected_manifest_sha256=value["selected_manifest_sha256"],
        controller_artifact=value["controller_artifact"],
        tasks=value["tasks"], tunnel_dependencies=value["tunnel_dependencies"],
        legacy_tasks=value["legacy_tasks"])
    if rebuilt != value or value["generation_id"] != rebuilt["generation_id"]:
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    return value


def _path_key(path):
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except (TypeError, ValueError, OSError):
        return None


def classify_local_cli_ingress(*, host_contract, selected_manifest_sha256,
                               convergence_status, selected_install_root,
                               runtime_contract_value, carrier_root, executable,
                               launcher, module_origins,
                               require_cli_launcher=True):
    """Bind a first-party local CLI request to the exact selected runtime.

    This is deliberately not the external six-header attestation.  The local
    process must execute the selected private interpreter, selected entrypoint,
    and selected module origins while the host contract is freshly converged.
    """
    try:
        contract = validate_host_contract(host_contract)
    except GenerationConvergenceError as exc:
        return {"production_write_ingress_allowed": False,
                "reason_code": exc.code,
                "generation_status": "NOT_READY"}
    if (not _valid_digest(selected_manifest_sha256)
            or selected_manifest_sha256 != contract["selected_manifest_sha256"]):
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_SELECTED_MANIFEST_MISMATCH",
                "generation_status": "NOT_READY"}
    status = convergence_status if isinstance(convergence_status, dict) else {}
    if status.get("status") != "CONVERGED":
        return {"production_write_ingress_allowed": False,
                "reason_code": status.get("reason_code") or
                    "CLI_PRODUCTION_GENERATION_NOT_CONVERGED",
                "generation_status": status.get("status") or "NOT_READY"}
    active = runtime_contract_value if isinstance(runtime_contract_value, dict) else {}
    if (active.get("artifact_contract") != contract["artifact_contract"]
            or active.get("runtime_manifest_sha256") != selected_manifest_sha256):
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_RUNTIME_GENERATION_MISMATCH",
                "generation_status": "NOT_READY"}
    install_key = _path_key(selected_install_root)
    carrier_key = _path_key(carrier_root)
    if install_key is None or carrier_key != install_key:
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_RUNTIME_ROOT_MISMATCH",
                "generation_status": "NOT_READY"}
    expected_executable = _path_key(
        Path(selected_install_root) / contract["local_cli"]["interpreter"])
    if _path_key(executable) != expected_executable:
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_EXECUTABLE_IDENTITY_MISMATCH",
                "generation_status": "NOT_READY"}
    expected_launcher = _path_key(
        Path(selected_install_root) / contract["local_cli"]["entrypoint"])
    if require_cli_launcher and _path_key(launcher) != expected_launcher:
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_LAUNCHER_IDENTITY_MISMATCH",
                "generation_status": "NOT_READY"}
    if (not isinstance(module_origins, dict)
            or set(module_origins) != set(LOCAL_CLI_MODULES)):
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_MODULE_ORIGIN_UNKNOWN",
                "generation_status": "NOT_READY"}
    mismatched = sorted(path for path in LOCAL_CLI_MODULES
                        if _path_key(module_origins[path]) != _path_key(
                            Path(selected_install_root) / path))
    if mismatched:
        return {"production_write_ingress_allowed": False,
                "reason_code": "CLI_MODULE_ORIGIN_MISMATCH",
                "generation_status": "NOT_READY",
                "mismatched_modules": mismatched}
    return {
        "production_write_ingress_allowed": True,
        "reason_code": None,
        "generation_status": "CONVERGED",
        "selected_generation": contract["generation_id"],
        "write_policy": contract["local_cli"]["write_policy"],
    }


def evaluate_convergence(host_contract, observations):
    """Mechanical status: disk/selection alone can never produce CONVERGED."""
    try:
        expected = validate_host_contract(host_contract)
    except GenerationConvergenceError as exc:
        return {"status": "NOT_READY", "reason_code": exc.code,
                "selected_generation": None, "carriers": {}}
    if not isinstance(observations, dict):
        observations = {}
    generation = expected["generation_id"]
    carriers = {}
    blockers = []
    for role in ("gateway", "console", "tunnel"):
        actual = observations.get(role) if isinstance(
            observations.get(role), dict) else {}
        task = expected["tasks"][role]
        checks = {
            "successor_present": actual.get("successor_present") is True,
            "task_name": actual.get("task_name") == task["name"],
            "task_identity": actual.get("task_identity") == task["identity"],
            "restart_generation": actual.get("restart_generation") == generation,
            "resident_generation": actual.get("resident_generation") == generation,
            "enabled": actual.get("enabled") is True,
            "running": actual.get("running") is True,
        }
        if role == "tunnel":
            checks["external_dependencies"] = (
                actual.get("external_dependencies") == [
                    {**item, "status": "MATCH"}
                    for item in expected["tunnel_dependencies"]])
        status = "MATCH" if all(checks.values()) else "NOT_READY"
        carriers[role] = {"status": status, "checks": checks}
        if status != "MATCH":
            blockers.append(role.upper() + "_GENERATION_NOT_READY")
    actual_cli = observations.get("local_cli") if isinstance(
        observations.get("local_cli"), dict) else {}
    cli_contract = expected["local_cli"]
    cli_checks = {
        "selected_generation":
            actual_cli.get("selected_generation") == generation,
        "entrypoint": actual_cli.get("entrypoint") == cli_contract["entrypoint"],
        "interpreter":
            actual_cli.get("interpreter") == cli_contract["interpreter"],
        "request_bound_write_policy":
            actual_cli.get("write_policy") == cli_contract["write_policy"],
    }
    cli_status = "MATCH" if all(cli_checks.values()) else "NOT_READY"
    carriers["local_cli"] = {"status": cli_status, "checks": cli_checks}
    if cli_status != "MATCH":
        blockers.append("LOCAL_CLI_GENERATION_NOT_READY")
    legacy_disabled = observations.get("legacy_lifecycle_disabled") is True
    if not legacy_disabled:
        blockers.append("LEGACY_LIFECYCLE_RESIDUE")
    selected = {
        "gateway": generation,
        "console": generation,
        "tunnel": generation,
        "local_cli": generation,
        "external_ingress_contracts": [expected["external_ingress"]],
    }
    return {
        "status": "CONVERGED" if not blockers else "NOT_READY",
        "reason_code": None if not blockers else "CROSS_CARRIER_GENERATION_NOT_CONVERGED",
        "selected_generation": selected,
        "carriers": carriers,
        "legacy_lifecycle_disabled": legacy_disabled,
        "blockers": blockers,
    }
