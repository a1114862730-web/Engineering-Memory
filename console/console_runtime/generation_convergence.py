"""Fail-closed production carrier generation convergence contracts.

The artifact contract binds first-party carrier code.  The installation host
contract additionally binds restart Tasks and the independently installed
Tunnel dependencies.  External STDIO clients keep their own lifecycle; their
only authority is an exact, request-scoped runtime-manifest attestation.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


ARTIFACT_CONTRACT_VERSION_V1 = "EMH_PRODUCTION_GENERATION_CONVERGENCE_V1"
ARTIFACT_CONTRACT_VERSION = "EMH_PRODUCTION_GENERATION_CONVERGENCE_V2"
HOST_CONTRACT_VERSION = "EMH_PRODUCTION_CARRIER_HOST_CONTRACT_V1"
RECOVERY_PROTOCOL_VERSION = "EMH_GENERATION_RECOVERY_PROTOCOL_V1"
RECOVERY_TARGET_MODE = "GENERATION_TO_GENERATION"
CONTROLLER_RECOVERY_CAPABILITY = "OPERATION_BOUND_CONTROLLER_RECONSTRUCTION"
CROSS_CARRIER_RESTORE_CAPABILITY = "FULL_CROSS_CARRIER_RESTORE"
STATE_COMPATIBILITY_VERSION = "EMH_GENERATION_STATE_COMPATIBILITY_V1"
DEFAULT_STATE_COMPATIBILITY = {
    "contract_version": STATE_COMPATIBILITY_VERSION,
    "canonical_journal_format": "EMH_CANONICAL_JOURNAL_V1",
    "candidate_store_format": "EMH_CANDIDATE_STORE_JSONL_V1",
    "config_registry_format": "EMH_CONFIG_REGISTRY_JSON_V1",
    "projection_rebuild_contract": "REBUILD_FROM_CANONICAL_JOURNAL",
    "minimum_readable_generation": "GENESIS",
}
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

RUNTIME_MANIFEST_FILE = "runtime-manifest.json"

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
# The only externally executed Tunnel dependency.  Cloudflared is a component
# bundled INSIDE tunnel-client (mechanically reported by
# `tunnel-client cloudflared version`), so a standalone cloudflared.exe is not
# an execution dependency and carries no production execution authority.
_DEPENDENCY_NAMES = frozenset(("tunnel-client",))
_DEPENDENCY_FILES = {
    "tunnel-client": "tunnel-client.exe",
}
_PROVENANCE_PREFIX = {
    "tunnel-client": "OPENAI_TUNNEL_CLIENT_RELEASE:",
}
BUNDLED_CLOUDFLARED_MODULE = "github.com/cloudflare/cloudflared"
BUNDLED_CLOUDFLARED_RELEASE_PREFIX = "CLOUDFLARE_BUNDLED_RELEASE:"
BUNDLED_CLOUDFLARED_INSPECTION_SOURCE = "tunnel-client cloudflared version"
_BUNDLED_FIELD = re.compile(r"^([^:]+): (.+)\Z")
_BUNDLED_VERSION = re.compile(r"^bundled cloudflared (\S+)\Z")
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


def contract_sha256(value) -> str:
    """Digest a closed JSON contract using the generation canonicalization."""
    if not isinstance(value, dict):
        raise GenerationConvergenceError("GENERATION_CONTRACT_REQUIRED")
    return digest_bytes(_json_bytes(value))


def recovery_protocol_contract():
    return {
        "version": RECOVERY_PROTOCOL_VERSION,
        "supported_target_mode": RECOVERY_TARGET_MODE,
        "controller_recovery_capability": CONTROLLER_RECOVERY_CAPABILITY,
        "cross_carrier_restore_capability": CROSS_CARRIER_RESTORE_CAPABILITY,
    }


def validate_recovery_protocol(value):
    if value != recovery_protocol_contract():
        raise GenerationConvergenceError("GENERATION_RECOVERY_CAPABILITY_INVALID")
    return value


def validate_state_compatibility(value):
    required = {
        "contract_version", "canonical_journal_format", "candidate_store_format",
        "config_registry_format", "projection_rebuild_contract",
        "minimum_readable_generation",
    }
    if (not isinstance(value, dict) or set(value) != required
            or value["contract_version"] != STATE_COMPATIBILITY_VERSION
            or any(not isinstance(value[key], str) or not value[key]
                   or value[key].upper() == "UNKNOWN"
                   for key in required - {"minimum_readable_generation"})
            or (value["minimum_readable_generation"] != "GENESIS"
                and not _valid_digest(value["minimum_readable_generation"]))):
        raise GenerationConvergenceError("GENERATION_STATE_COMPATIBILITY_INVALID")
    return value


def build_artifact_contract(*, source, files, application_identity,
                            state_compatibility=None):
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
    compatibility = dict(DEFAULT_STATE_COMPATIBILITY if state_compatibility is None
                         else state_compatibility)
    validate_state_compatibility(compatibility)
    recovery = recovery_protocol_contract()
    material = {
        "source": source,
        "application_identity_sha256": _application_identity_digest(
            application_identity),
        "carriers": carriers,
        "recovery_protocol": recovery,
        "state_compatibility": compatibility,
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
    legacy_required = {
        "contract_version", "generation_id", "source",
        "application_identity_sha256", "carriers", "external_ingress",
        "rollback_policy",
    }
    version = value.get("contract_version") if isinstance(value, dict) else None
    required = set(legacy_required)
    if version == ARTIFACT_CONTRACT_VERSION:
        required.update(("recovery_protocol", "state_compatibility"))
    elif version != ARTIFACT_CONTRACT_VERSION_V1:
        raise GenerationConvergenceError("GENERATION_ARTIFACT_CONTRACT_INVALID")
    if (not isinstance(value, dict) or set(value) != required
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
    material_keys = [
        "source", "application_identity_sha256", "carriers", "external_ingress"]
    if version == ARTIFACT_CONTRACT_VERSION:
        validate_recovery_protocol(value["recovery_protocol"])
        validate_state_compatibility(value["state_compatibility"])
        material_keys[3:3] = ["recovery_protocol", "state_compatibility"]
    material = {key: value[key] for key in material_keys}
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


def require_runtime_carrier_members(runtime_root, *, manifest_sha256):
    """Prove the actual materialized carrier bytes, not only their metadata.

    A reviewed runtime manifest, a correct generation id and a matching manifest
    digest say nothing about the bytes currently sitting on disk.  This
    re-verifies the selected runtime closure with the project's authoritative
    artifact verifier (manifest digest, complete directory closure, per-member
    size and SHA-256) and then re-checks every first-party carrier member named
    by the manifest's own artifact contract.

    Returns the verified artifact contract.  Every failure raises
    GenerationConvergenceError so no caller can launch the Tunnel child after a
    partial verification.
    """
    from . import artifact_verification as artifacts
    from . import windows_installation as windows
    root = Path(runtime_root)
    try:
        raw = (root / RUNTIME_MANIFEST_FILE).read_bytes()
    except FileNotFoundError as exc:
        raise GenerationConvergenceError("TUNNEL_CARRIER_MANIFEST_MISSING") from exc
    except OSError as exc:
        raise GenerationConvergenceError("TUNNEL_CARRIER_MANIFEST_UNREADABLE") from exc
    try:
        manifest, _files = artifacts.parse_manifest(raw, manifest_sha256)
    except artifacts.ArtifactVerificationError as exc:
        raise GenerationConvergenceError(
            "TUNNEL_CARRIER_MANIFEST_INVALID") from exc
    contract = manifest.get("production_generation_contract")
    try:
        validate_artifact_contract(contract)
    except GenerationConvergenceError as exc:
        raise GenerationConvergenceError("TUNNEL_CARRIER_CONTRACT_INVALID") from exc
    # Authoritative full-closure verification: reparse/ACL, exact directory
    # membership, and per-member size plus digest.
    try:
        artifacts.verify_directory(root, manifest_sha256=manifest_sha256)
    except artifacts.ArtifactVerificationError as exc:
        raise GenerationConvergenceError("TUNNEL_CARRIER_CLOSURE_MISMATCH") from exc
    except (OSError, windows.WindowsInstallationError) as exc:
        raise GenerationConvergenceError("TUNNEL_CARRIER_PATH_UNSAFE") from exc
    for role, carrier in sorted(contract["carriers"].items()):
        for member in carrier["members"]:
            # Member names are already closed by parse_manifest and by
            # validate_artifact_contract; only bytes are re-proved here.
            target = root / member["path"]
            try:
                windows.assert_regular(target)
            except (OSError, windows.WindowsInstallationError) as exc:
                raise GenerationConvergenceError(
                    "TUNNEL_CARRIER_MEMBER_UNSAFE") from exc
            if not target.is_file():
                raise GenerationConvergenceError(
                    "TUNNEL_CARRIER_MEMBER_MISSING")
            if target.stat().st_size != member["size"]:
                raise GenerationConvergenceError("TUNNEL_CARRIER_MEMBER_SIZE_MISMATCH")
            if digest_file(target) != member["sha256"]:
                raise GenerationConvergenceError("TUNNEL_CARRIER_MEMBER_DIGEST_MISMATCH")
    return contract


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
                or item.get("name") not in _DEPENDENCY_NAMES
                or item["name"] in names or not _valid_digest(item["sha256"])
                or not isinstance(item["locator"], str) or not item["locator"]
                or not isinstance(item["version"], str) or not item["version"]
                or not isinstance(item["provenance"], str)
                or item["provenance"] != _PROVENANCE_PREFIX[item["name"]]
                    + item["version"]):
            raise GenerationConvergenceError("TUNNEL_DEPENDENCY_CONTRACT_INVALID")
        path = Path(item["locator"])
        if (not path.is_absolute() or ".." in path.parts
                or path.name.lower() != _DEPENDENCY_FILES[item["name"]]):
            raise GenerationConvergenceError("TUNNEL_DEPENDENCY_LOCATOR_INVALID")
        names.add(item["name"])
        normalized.append(dict(item))
    if names != _DEPENDENCY_NAMES:
        raise GenerationConvergenceError("INCOMPLETE_DEPENDENCY_CLOSURE")
    return sorted(normalized, key=lambda item: item["name"])


def validate_external_dependency_root(value):
    if not isinstance(value, str) or not value:
        raise GenerationConvergenceError("TUNNEL_DEPENDENCY_ROOT_REQUIRED")
    root = Path(value)
    if not root.is_absolute() or ".." in root.parts:
        raise GenerationConvergenceError("TUNNEL_DEPENDENCY_ROOT_INVALID")
    return str(root)


def external_dependency_contract_sha256(value):
    return digest_bytes(_json_bytes(validate_external_dependencies(value)))


def _dependency_is_within_root(path, root):
    try:
        return os.path.normcase(os.path.commonpath((
            os.path.abspath(path), os.path.abspath(root)))) == \
            os.path.normcase(os.path.abspath(root))
    except (OSError, TypeError, ValueError):
        return False


def _assert_protected_dependency_path(path, dependency_root):
    from . import windows_installation as windows
    root = Path(dependency_root)
    path = Path(path)
    if (not root.is_dir() or not _dependency_is_within_root(path, root)
            or windows.path_key(path.parent) !=
                windows.path_key(root / path.stem)):
        raise GenerationConvergenceError("TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED")
    try:
        windows.assert_regular(path)
        for item in windows.path_chain(path):
            windows.assert_acl(item, ancestor=item != path)
    except (OSError, windows.WindowsInstallationError) as exc:
        raise GenerationConvergenceError(
            "TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED") from exc


def _observe_dependency_version(item):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [item["locator"], "--version"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=flags, timeout=10, check=False)
        output = result.stdout.decode("utf-8", "strict").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if result.returncode != 0:
        return None
    return output.splitlines()[0].strip() if output else None


def parse_bundled_cloudflared(output):
    """Parse `tunnel-client cloudflared version` into a stable identity.

    Only mechanically reported fields are accepted; a missing or malformed
    field yields None so no caller can fall back to a weaker claim.
    """
    if isinstance(output, bytes):
        try:
            output = output.decode("utf-8", "strict")
        except UnicodeError:
            return None
    if not isinstance(output, str):
        return None
    fields = {}
    version = None
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        version_line = _BUNDLED_VERSION.match(line)
        if version_line:
            version = version_line.group(1)
            continue
        match = _BUNDLED_FIELD.match(line)
        if match:
            fields[match.group(1)] = match.group(2).strip()
    module = fields.get("module")
    release_commit = fields.get("release commit")
    if (not version or "@" not in (module or "")
            or not _valid_git_oid(release_commit)):
        return None
    if module.rsplit("@", 1)[0] != BUNDLED_CLOUDFLARED_MODULE:
        return None
    if fields.get("security patch owner") != "tunnel-client maintainers":
        return None
    return {
        "name": "cloudflared",
        "bundling": "BUNDLED_IN_TUNNEL_CLIENT",
        "version": version,
        "module": module,
        "release_commit": release_commit,
        "inspection_source": BUNDLED_CLOUDFLARED_INSPECTION_SOURCE,
        "provenance": BUNDLED_CLOUDFLARED_RELEASE_PREFIX + version,
    }


def observe_bundled_cloudflared(executable):
    """Mechanically observe the Cloudflared bundled inside tunnel-client."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        result = subprocess.run(
            [str(executable), "cloudflared", "version"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=flags, timeout=15,
            check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return parse_bundled_cloudflared(result.stdout)


def validate_bundled_cloudflared(value):
    required = {"name", "bundling", "version", "module", "release_commit",
                "inspection_source", "provenance"}
    if (not isinstance(value, dict) or set(value) != required
            or value["name"] != "cloudflared"
            or value["bundling"] != "BUNDLED_IN_TUNNEL_CLIENT"
            or not isinstance(value["version"], str) or not value["version"]
            or not isinstance(value["module"], str)
            or not value["module"].startswith(BUNDLED_CLOUDFLARED_MODULE + "@")
            or not _valid_git_oid(value["release_commit"])
            or value["inspection_source"] != BUNDLED_CLOUDFLARED_INSPECTION_SOURCE
            or value["provenance"] !=
                BUNDLED_CLOUDFLARED_RELEASE_PREFIX + value["version"]):
        raise GenerationConvergenceError("TUNNEL_BUNDLED_CLOUDFLARED_INVALID")
    return dict(value)


def require_bundled_cloudflared(executable, expected):
    """The executed binary must report exactly the reviewed bundled identity."""
    contract = validate_bundled_cloudflared(expected)
    observed = observe_bundled_cloudflared(executable)
    if observed is None:
        raise GenerationConvergenceError(
            "TUNNEL_BUNDLED_CLOUDFLARED_UNOBSERVED")
    if observed != contract:
        raise GenerationConvergenceError(
            "TUNNEL_BUNDLED_CLOUDFLARED_IDENTITY_MISMATCH")
    return observed


def observe_external_dependencies(value, *, dependency_root):
    expected = validate_external_dependencies(value)
    root = validate_external_dependency_root(dependency_root)
    observed = []
    for item in expected:
        path = Path(item["locator"])
        status = "MATCH"
        try:
            _assert_protected_dependency_path(path, root)
            if not path.is_file() or path.is_symlink():
                status = "UNKNOWN"
            elif digest_file(path) != item["sha256"]:
                status = "MISMATCH"
            elif _observe_dependency_version(item) != item["version"]:
                status = "MISMATCH"
        except GenerationConvergenceError:
            status = "UNKNOWN"
        except OSError:
            status = "UNKNOWN"
        observed.append({**item, "status": status})
    return observed


@contextmanager
def guarded_external_dependencies(value, *, dependency_root):
    expected = validate_external_dependencies(value)
    root = validate_external_dependency_root(dependency_root)
    try:
        from . import windows_installation as windows
        with ExitStack() as stack:
            for item in expected:
                path = Path(item["locator"])
                if not _dependency_is_within_root(path, root):
                    raise GenerationConvergenceError(
                        "TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED")
                stack.enter_context(windows.dependency_file_guard(path))
            observed = observe_external_dependencies(
                expected, dependency_root=root)
            if any(item["status"] != "MATCH" for item in observed):
                raise GenerationConvergenceError(
                    "TUNNEL_DEPENDENCY_IDENTITY_MISMATCH")
            yield observed
    except GenerationConvergenceError:
        raise
    except (OSError, windows.WindowsInstallationError) as exc:
        raise GenerationConvergenceError(
            "TUNNEL_DEPENDENCY_PATH_NOT_PROTECTED") from exc


def require_external_dependencies(value, *, dependency_root):
    with guarded_external_dependencies(
            value, dependency_root=dependency_root) as observed:
        return observed


def _validate_tunnel_restart(value, *, generation_id, tasks,
                             tunnel_dependencies, dependency_root,
                             bundled_cloudflared):
    required = {"interpreter", "wrapper_module", "selected_runtime_root",
                "generation_id", "external_dependency_contract_sha256",
                "external_dependency_root", "runtime_attestation_locator",
                "task_identity", "task_name", "tunnel_dependencies",
                "bundled_cloudflared"}
    expected_digest = external_dependency_contract_sha256(tunnel_dependencies)
    if (not isinstance(value, dict) or set(value) != required
            or value["interpreter"] != "pythonw.exe"
            or value["wrapper_module"] != "console_runtime.tunnel_resident"
            or not isinstance(value["selected_runtime_root"], str)
            or not Path(value["selected_runtime_root"]).is_absolute()
            or value["generation_id"] != generation_id
            or value["external_dependency_contract_sha256"] != expected_digest
            or value["external_dependency_root"] != dependency_root
            or (validate_external_dependencies(value["tunnel_dependencies"])
                != tunnel_dependencies)
            or (validate_bundled_cloudflared(value["bundled_cloudflared"])
                != bundled_cloudflared)
            or not isinstance(value["runtime_attestation_locator"], str)
            or not Path(value["runtime_attestation_locator"]).is_absolute()
            or value["task_identity"] != tasks["tunnel"]["identity"]
            or value["task_name"] != tasks["tunnel"]["name"]):
        raise GenerationConvergenceError("TUNNEL_RESTART_CONTRACT_INVALID")
    return dict(value)


def build_host_contract(*, artifact_contract, selected_manifest_sha256,
                        controller_artifact, tasks, tunnel_dependencies,
                        tunnel_dependency_root, tunnel_restart, legacy_tasks,
                        bundled_cloudflared=None):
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
    dependencies = validate_external_dependencies(tunnel_dependencies)
    bundled = validate_bundled_cloudflared(bundled_cloudflared)
    dependency_root = validate_external_dependency_root(
        tunnel_dependency_root)
    restart = _validate_tunnel_restart(
        tunnel_restart, generation_id=contract["generation_id"],
        tasks=normalized_tasks, tunnel_dependencies=dependencies,
        dependency_root=dependency_root, bundled_cloudflared=bundled)
    return {
        "contract_version": HOST_CONTRACT_VERSION,
        "generation_id": contract["generation_id"],
        "selected_manifest_sha256": selected_manifest_sha256,
        "controller_artifact": dict(controller_artifact),
        "artifact_contract": contract,
        "tasks": normalized_tasks,
        "legacy_tasks": dict(legacy_tasks),
        "tunnel_dependencies": dependencies,
        "tunnel_dependency_root": dependency_root,
        # Cloudflared is not an executed external dependency: this is the
        # identity of the component bundled inside the executed tunnel-client.
        "bundled_cloudflared": bundled,
        "tunnel_restart": restart,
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
                "tunnel_dependency_root", "bundled_cloudflared", "tunnel_restart",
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
        tunnel_dependency_root=value["tunnel_dependency_root"],
        tunnel_restart=value["tunnel_restart"],
        bundled_cloudflared=value["bundled_cloudflared"],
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
            checks["restart_contract"] = (
                actual.get("restart_contract") == expected["tunnel_restart"])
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
