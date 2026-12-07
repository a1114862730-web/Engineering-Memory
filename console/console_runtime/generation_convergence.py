"""Fail-closed production carrier generation convergence contracts.

The artifact contract binds first-party carrier code.  The installation host
contract additionally binds restart Tasks and the independently installed
Tunnel dependencies.  External STDIO clients keep their own lifecycle; their
only authority is an exact, request-scoped runtime-manifest attestation.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading


ARTIFACT_CONTRACT_VERSION_V1 = "EMH_PRODUCTION_GENERATION_CONVERGENCE_V1"
ARTIFACT_CONTRACT_VERSION = "EMH_PRODUCTION_GENERATION_CONVERGENCE_V2"
HOST_CONTRACT_VERSION = "EMH_PRODUCTION_CARRIER_HOST_CONTRACT_V1"
LOCAL_HOST_CONTRACT_VERSION = "EMH_PRODUCTION_CARRIER_HOST_CONTRACT_V2"
LOCAL_CORE = "LOCAL_CORE"
RECOVERY_PROTOCOL_VERSION = "EMH_GENERATION_RECOVERY_PROTOCOL_V1"
RECOVERY_TARGET_MODE = "GENERATION_TO_GENERATION"
CONTROLLER_RECOVERY_CAPABILITY = "OPERATION_BOUND_CONTROLLER_RECONSTRUCTION"
CROSS_CARRIER_RESTORE_CAPABILITY = "FULL_CROSS_CARRIER_RESTORE"
STATE_COMPATIBILITY_VERSION_V1 = "EMH_GENERATION_STATE_COMPATIBILITY_V1"
STATE_COMPATIBILITY_VERSION = "EMH_GENERATION_STATE_COMPATIBILITY_V2"
W1_PROOF_VERSION = "EMH_P6_B1_W1_PROOF_V1"
W1_REASONS = frozenset((
    "READERS_CONFIRMED", "FORMAT_UNSUPPORTED", "EMPTY_STATE_NO_EVIDENCE",
    "MIXED_FORMAT_UNREADABLE", "SOURCE_UNAVAILABLE", "SNAPSHOT_CHANGED",
    "READER_IDENTITY_CHANGED", "CARRIER_INVALID"))
DEFAULT_STATE_COMPATIBILITY = {
    "contract_version": STATE_COMPATIBILITY_VERSION,
    "canonical_journal_format": "EMH_CANONICAL_JOURNAL_V1",
    "candidate_store_format": "EMH_CANDIDATE_STORE_JSONL_V1",
    "config_registry_format": "EMH_CONFIG_REGISTRY_JSON_V1",
    "projection_rebuild_contract": "REBUILD_FROM_CANONICAL_JOURNAL",
    "minimum_readable_generation": None,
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
            or value["contract_version"] not in (
                STATE_COMPATIBILITY_VERSION_V1, STATE_COMPATIBILITY_VERSION)
            or any(not isinstance(value[key], str) or not value[key]
                   or value[key].upper() == "UNKNOWN"
                   for key in required - {"minimum_readable_generation"})
            or (value["contract_version"] == STATE_COMPATIBILITY_VERSION_V1
                and value["minimum_readable_generation"] != "GENESIS"
                and not _valid_digest(value["minimum_readable_generation"]))
            or (value["contract_version"] == STATE_COMPATIBILITY_VERSION
                and value["minimum_readable_generation"] is not None
                and not _valid_digest(value["minimum_readable_generation"]))):
        raise GenerationConvergenceError("GENERATION_STATE_COMPATIBILITY_INVALID")
    return value


def w1_proof_token(value):
    """Commit one complete W1 observation; the token grants no authority alone."""
    material = {key: item for key, item in value.items()
                if key != "observation_token"}
    return digest_bytes(b"EMH_P6_B1_W1_PROOF_V1\0" + _json_bytes(material))


def validate_w1_proof(value):
    required = {"proof_schema_version", "compatibility", "reason_code",
                "observed_state_identity_vector", "reader_capability_identity",
                "control_preimage_raw_sha256", "control_core_sha256",
                "selection_id", "selected_generation_id",
                "observation_created_at", "minimum_readable_generation",
                "observation_token"}
    if (not isinstance(value, dict) or set(value) != required
            or value.get("proof_schema_version") != W1_PROOF_VERSION
            or value.get("compatibility") not in (
                "COMPATIBLE", "INCOMPATIBLE", "UNKNOWN")
            or value.get("reason_code") not in W1_REASONS
            or (value.get("compatibility") == "COMPATIBLE"
                and value.get("reason_code") != "READERS_CONFIRMED")
            or not isinstance(value.get("observed_state_identity_vector"), list)
            or not value["observed_state_identity_vector"]
            or not _valid_digest(value.get("reader_capability_identity"))
            or not _valid_digest(value.get("control_preimage_raw_sha256"))
            or not _valid_digest(value.get("control_core_sha256"))
            or not isinstance(value.get("selection_id"), str)
            or not re.fullmatch(r"[0-9a-f]{32}", value["selection_id"])
            or not _valid_digest(value.get("selected_generation_id"))
            or not isinstance(value.get("observation_created_at"), str)
            or not value["observation_created_at"].endswith("Z")
            or value.get("minimum_readable_generation") is not None
            and not _valid_digest(value["minimum_readable_generation"])
            or not _valid_digest(value.get("observation_token"))
            or value["observation_token"] != w1_proof_token(value)):
        raise GenerationConvergenceError("W1_PROOF_INVALID")
    for entry in value["observed_state_identity_vector"]:
        required_entry = {"source_kind", "resolved_source_identity", "existence",
                          "physical_file_identity", "raw_sha256", "byte_length",
                          "source_native_tip", "mutation_epoch"}
        if not isinstance(entry, dict) or not required_entry <= set(entry):
            raise GenerationConvergenceError("W1_PROOF_INVALID")
        if entry["source_kind"] == "CANDIDATE_STORE" and set(entry) != (
                required_entry | {"layout", "resolved_authoritative_path",
                                  "lock_root", "selected_roots_identity"}):
            raise GenerationConvergenceError("W1_PROOF_INVALID")
        if entry["source_kind"] != "CANDIDATE_STORE" and set(entry) != required_entry:
            raise GenerationConvergenceError("W1_PROOF_INVALID")
    return value


def _w1_file(path, kind):
    """Capture exact bytes and a non-reversible source epoch, or refuse proof."""
    from . import installation
    from . import windows_installation as windows
    path = Path(path)
    resolved = installation._plain_path(path)
    try:
        if not path.exists():
            parent_before = windows.monotonic_file_identity(
                path.parent, directory=True)
            if path.exists():
                raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
            parent_after = windows.monotonic_file_identity(
                path.parent, directory=True)
            if parent_before != parent_after or path.exists():
                raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
            return ({"source_kind": kind, "resolved_source_identity": resolved,
                     "existence": "ABSENT", "physical_file_identity": None,
                     "raw_sha256": None, "byte_length": 0,
                     "source_native_tip": None,
                     "mutation_epoch": parent_after}, None)
        before = windows.monotonic_file_identity(path)
        with path.open("rb") as handle:
            start = os.fstat(handle.fileno())
            raw = handle.read()
            end = os.fstat(handle.fileno())
        after = windows.monotonic_file_identity(path)
        current = path.stat()
        if (before != after or not os.path.samestat(start, end)
                or not os.path.samestat(end, current)
                or end.st_size != len(raw)):
            raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
        return ({"source_kind": kind, "resolved_source_identity": resolved,
                 "existence": "PRESENT", "physical_file_identity": after,
                 "raw_sha256": digest_bytes(raw), "byte_length": len(raw),
                 "source_native_tip": None,
                 "mutation_epoch": after["usn"]}, raw)
    except GenerationConvergenceError:
        raise
    except (OSError, ValueError, windows.WindowsInstallationError,
            installation.InstallationError) as exc:
        raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE") from exc


def _w1_directory(path, kind):
    from . import installation
    from . import windows_installation as windows
    path = Path(path)
    resolved = installation._plain_path(path)
    try:
        if not path.exists():
            entry, _ = _w1_file(path, kind)
            return entry, []
        before = windows.monotonic_file_identity(path, directory=True)
        names = sorted(item.name for item in path.iterdir())
        after = windows.monotonic_file_identity(path, directory=True)
        if before != after or names != sorted(item.name for item in path.iterdir()):
            raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
        return ({"source_kind": kind, "resolved_source_identity": resolved,
                 "existence": "PRESENT", "physical_file_identity": after,
                 "raw_sha256": digest_bytes(_json_bytes(names)),
                 "byte_length": len(names), "source_native_tip": names,
                 "mutation_epoch": after["usn"]}, names)
    except GenerationConvergenceError:
        raise
    except (OSError, ValueError, windows.WindowsInstallationError,
            installation.InstallationError) as exc:
        raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE") from exc


def _w1_sources(selection, control_root):
    """Resolve the selected physical sources anew on every observation."""
    import io
    from . import candidate_store
    from . import candidate_store_maintenance
    from . import installation
    roots = installation._roots(selection)
    binding = installation.production_binding(selection)
    source_paths = [(Path(control_root) / installation.RECORD, "CONTROL"),
                    (Path(binding["path"]), "CANDIDATE_STORE"),
                    (roots.data_root / "canonical-main" / "events.jsonl",
                     "CANONICAL_JOURNAL")]
    for name in ("actor-registry.json", "project-registry.json",
                 "actor-project-bindings.json", "transport-principal-bindings.json"):
        source_paths.append((roots.config_root / name, "CONFIG_REGISTRY"))
    vector, captured = [], {}
    roots_identity = digest_bytes(_json_bytes({
        "selection_id": selection["selection_id"], "layout": selection["layout"],
        "roots": selection["roots"]}))
    for path, kind in source_paths:
        entry, raw = _w1_file(path, kind)
        if kind == "CANDIDATE_STORE":
            entry.update(layout=selection["layout"],
                         resolved_authoritative_path=binding["path"],
                         lock_root=binding["lock_root"],
                         selected_roots_identity=roots_identity)
            if raw is not None:
                physical = candidate_store_maintenance.scan_bytes(raw)
                tip = {"physical_class": physical["physical_class"],
                       "record_sequence": None, "record_digest": None}
                if physical["physical_class"] not in (
                        candidate_store_maintenance.CORRUPT,
                        candidate_store_maintenance.PARTIAL_TAIL):
                    decoded = candidate_store.CandidateStore._decode_snapshot(
                        io.BytesIO(raw))
                    tip.update(record_sequence=decoded[1], record_digest=decoded[2])
                entry["source_native_tip"] = tip
        elif kind == "CANONICAL_JOURNAL" and raw:
            try:
                last = json.loads(raw.splitlines()[-1])
                entry["source_native_tip"] = {
                    "sequence": last["sequence_number"],
                    "digest": last["event_digest"]}
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE") from exc
        elif kind == "CONFIG_REGISTRY" and raw:
            try:
                parsed = json.loads(raw)
                entry["source_native_tip"] = (parsed.get("registry_version")
                                              or parsed.get("store_version"))
            except (ValueError, TypeError) as exc:
                raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE") from exc
        vector.append(entry)
        captured[str(path)] = raw
    checkpoint_dir = roots.data_root / "canonical-main" / "checkpoints"
    directory, names = _w1_directory(checkpoint_dir, "CHECKPOINT_DIRECTORY")
    vector.append(directory)
    if names:
        for name in names:
            if ".tmp" in name:
                continue
            if not name.endswith(".json"):
                raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE")
            path = checkpoint_dir / name
            entry, raw = _w1_file(path, "CHECKPOINT_FILE")
            vector.append(entry)
            captured[str(path)] = raw
    return vector, captured, binding


_W1_READER_SCRIPT = r'''import hashlib,json,pathlib,sys
root=pathlib.Path(sys.argv[1]).resolve()
snapshot=pathlib.Path(sys.argv[2]).resolve()
sys.path.insert(0,str(root))
sys.path.insert(0,str(root/'console'))
from console_runtime import candidate_store, actor_registry, projects
from console_runtime import actor_project_bindings, transport_principal_bindings
from runtime import engine, journal, checkpoint, sqlite_projection
def origins_now():
    origins={}
    for name,module in sorted(sys.modules.items()):
        if not (name=='console_runtime' or name.startswith('console_runtime.')
                or name=='runtime' or name.startswith('runtime.')):
            continue
        member=getattr(module,'__file__',None)
        if member is None:
            continue
        path=pathlib.Path(member).resolve()
        if not path.is_relative_to(root):
            raise RuntimeError('FIRST_PARTY_ORIGIN_INVALID')
        origins[name]={'path':path.relative_to(root).as_posix(),
                       'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    return origins
try:
    candidate=candidate_store.CandidateStore(snapshot/'candidates.jsonl',read_only=True).all()
    session=engine.JournalEngine(str(snapshot/'canonical-main'))
    session.open(read_only=True)
    state_digest=session.state.aggregate_digest()
    journal_tip=session.last_event
    checkpoint_tip=session.checkpoints.latest
    events=session.journal.events
    session.close()
    projection=sqlite_projection.SQLiteProjection(
        str(snapshot/'projection'),journal_mode='DELETE')
    projection.create()
    projection.apply_events(events)
    projection_digest=projection.state_digest()
    projection.close()
    if projection_digest!=state_digest:
        raise ValueError('ISOLATED_PROJECTION_STATE_MISMATCH')
    config=snapshot/'config'
    actor_registry.ActorRegistry(config_root=config,run_dir_path=config)._load()
    projects.ProjectRegistry(config,lock_root=config/'locks'/'projects')._load()
    actor_project_bindings.ActorProjectBindings(config_root=config,run_dir_path=config)._load()
    transport_principal_bindings.TransportPrincipalBindings(config_root=config,run_dir_path=config)._load()
    journal_file=snapshot/'canonical-main'/'events.jsonl'
    journal_partial=(journal_file.exists() and
                     journal_file.read_bytes()[-1:] not in (b'',b'\n'))
    print(json.dumps({'status':'READABLE','origins':origins_now(),
        'interpreter':str(pathlib.Path(sys.executable).resolve()),
        'candidate_count':len(candidate),'state_digest':state_digest,
        'journal_partial':journal_partial,
        'journal_tip':None if journal_tip is None else
            [journal_tip['sequence_number'],journal_tip['event_digest']],
        'checkpoint_tip':None if checkpoint_tip is None else
            [checkpoint_tip['checkpoint_id'],checkpoint_tip['checkpoint_digest']]}))
except Exception as exc:
    print(json.dumps({'status':'UNREADABLE','origins':origins_now(),
        'interpreter':str(pathlib.Path(sys.executable).resolve()),
        'error_type':type(exc).__name__}))
'''


def _w1_run_reader(selection, captured):
    """Execute the verified selected carrier on isolated captured state."""
    from . import artifact_verification as artifacts
    from . import installation
    from . import windows_installation as windows
    roots = installation._roots(selection)
    with windows.path_guard(roots.install_root):
        manifest = artifacts.verify_directory(
            roots.install_root,
            manifest_sha256=selection["artifact"]["manifest_sha256"],
            require_application_identity=True)
        contract = artifacts.verify_generation_contract(
            manifest, lambda name: (roots.install_root / name).read_bytes(),
            require_v2=True)
    compatibility = contract["state_compatibility"]
    if compatibility["contract_version"] != STATE_COMPATIBILITY_VERSION:
        raise GenerationConvergenceError("W1_CARRIER_INVALID")
    with tempfile.TemporaryDirectory(prefix="emh-w1-reader-") as directory:
        snapshot = Path(directory)
        (snapshot / "canonical-main" / "checkpoints").mkdir(parents=True)
        (snapshot / "config").mkdir()
        binding = installation.production_binding(selection)
        roots = installation._roots(selection)
        mapping = {str(Path(binding["path"])): snapshot / "candidates.jsonl",
                   str(roots.data_root / "canonical-main" / "events.jsonl"):
                       snapshot / "canonical-main" / "events.jsonl"}
        for name in ("actor-registry.json", "project-registry.json",
                     "actor-project-bindings.json",
                     "transport-principal-bindings.json"):
            mapping[str(roots.config_root / name)] = snapshot / "config" / name
        checkpoint_dir = roots.data_root / "canonical-main" / "checkpoints"
        for path in captured:
            if Path(path).parent == checkpoint_dir:
                mapping[path] = snapshot / "canonical-main" / "checkpoints" / Path(path).name
        for original, target in mapping.items():
            raw = captured.get(original)
            if raw is not None:
                target.write_bytes(raw)
        result = subprocess.run(
            [str(roots.install_root / "python.exe"), "-I", "-B", "-c",
             _W1_READER_SCRIPT, str(roots.install_root), str(snapshot)],
            cwd=directory, capture_output=True, text=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode != 0:
        raise GenerationConvergenceError("W1_READER_UNAVAILABLE")
    try:
        outcome = json.loads(result.stdout)
        if (outcome.get("status") not in ("READABLE", "UNREADABLE")
                or windows.path_key(outcome["interpreter"])
                != windows.path_key(roots.install_root / "python.exe")):
            raise GenerationConvergenceError("W1_READER_IDENTITY_CHANGED")
        members = {item["path"]: item for item in manifest["files"]}
        for identity in outcome["origins"].values():
            if members[identity["path"]]["sha256"] != identity["sha256"]:
                raise GenerationConvergenceError("W1_READER_IDENTITY_CHANGED")
    except (KeyError, TypeError, ValueError) as exc:
        raise GenerationConvergenceError("W1_READER_IDENTITY_CHANGED") from exc
    with windows.path_guard(roots.install_root):
        artifacts.verify_directory(
            roots.install_root,
            manifest_sha256=selection["artifact"]["manifest_sha256"],
            require_application_identity=True)
    reader_files = {"python.exe"}
    reader_files.update(item["path"] for item in outcome["origins"].values())
    try:
        outcome["physical_reader_identities"] = {
            name: windows.monotonic_file_identity(roots.install_root / name)
            for name in sorted(reader_files)}
        outcome["manifest_physical_identity"] = windows.monotonic_file_identity(
            roots.install_root / "runtime-manifest.json")
    except (OSError, windows.WindowsInstallationError) as exc:
        raise GenerationConvergenceError("W1_READER_UNAVAILABLE") from exc
    return contract, outcome


def observe_w1_compatibility(manager):
    """Real selected-reader/physical-state observation; no acceptance write."""
    from . import artifact_verification as artifacts
    from . import installation
    from . import windows_installation as windows
    try:
        record = manager.read()
        if record is None or record.get("version") != installation.VERSION_V3:
            raise GenerationConvergenceError("W1_SOURCE_UNAVAILABLE")
        selection = record["current"]
        vector, captured, _ = _w1_sources(selection, manager.root)
        raw = captured[str(manager.root / installation.RECORD)]
        if (raw is None or json.loads(raw) != record
                or vector[0]["raw_sha256"] != digest_bytes(raw)):
            raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
        contract, reader = _w1_run_reader(selection, captured)
        again, _, _ = _w1_sources(selection, manager.root)
        if vector != again or manager.read() != record:
            raise GenerationConvergenceError("W1_SNAPSHOT_CHANGED")
        core = dict(record, accepted_baseline=None)
        core_sha = digest_bytes(installation._canonical_record_bytes(core))
        identity = digest_bytes(_json_bytes({
            "selection_id": selection["selection_id"],
            "generation_id": contract["generation_id"],
            "manifest_sha256": selection["artifact"]["manifest_sha256"],
            "interpreter": reader["interpreter"],
            "origins": reader["origins"],
            "physical_reader_identities": reader["physical_reader_identities"],
            "manifest_physical_identity": reader["manifest_physical_identity"],
            "reader_result": reader["status"],
            "state_digest": reader.get("state_digest"),
            "journal_tip": reader.get("journal_tip"),
            "checkpoint_tip": reader.get("checkpoint_tip"),
            "candidate_count": reader.get("candidate_count")}))
        empty = (reader["status"] == "READABLE"
                 and reader.get("candidate_count") == 0
                 and reader.get("journal_tip") is None)
        candidate_physical = next(entry["source_native_tip"] for entry in vector
                                  if entry["source_kind"] == "CANDIDATE_STORE")
        invalid_physical = (isinstance(candidate_physical, dict)
                            and candidate_physical["physical_class"] in (
                                "CORRUPT", "PARTIAL_TAIL"))
        if reader["status"] != "READABLE" or invalid_physical:
            compatibility, reason = "INCOMPATIBLE", "FORMAT_UNSUPPORTED"
        elif reader.get("journal_partial"):
            compatibility, reason = "UNKNOWN", "SOURCE_UNAVAILABLE"
        elif empty:
            compatibility, reason = "UNKNOWN", "EMPTY_STATE_NO_EVIDENCE"
        else:
            compatibility, reason = "COMPATIBLE", "READERS_CONFIRMED"
        proof = {
            "proof_schema_version": W1_PROOF_VERSION,
            "compatibility": compatibility, "reason_code": reason,
            "observed_state_identity_vector": vector,
            "reader_capability_identity": identity,
            "control_preimage_raw_sha256": digest_bytes(raw),
            "control_core_sha256": core_sha,
            "selection_id": selection["selection_id"],
            "selected_generation_id": contract["generation_id"],
            "observation_created_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds").replace("+00:00", "Z"),
            "minimum_readable_generation": None,
        }
        proof["observation_token"] = w1_proof_token(proof)
        validate_w1_proof(proof)
        return proof
    except (GenerationConvergenceError, installation.InstallationError,
            artifacts.ArtifactVerificationError,
            windows.WindowsInstallationError,
            OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        return {"proof_schema_version": W1_PROOF_VERSION,
                "compatibility": "UNKNOWN",
                "reason_code": "READER_IDENTITY_CHANGED" if (
                    isinstance(exc, GenerationConvergenceError)
                    and exc.code == "W1_READER_IDENTITY_CHANGED") else
                    "SNAPSHOT_CHANGED" if (isinstance(exc, GenerationConvergenceError)
                    and exc.code == "W1_SNAPSHOT_CHANGED") else
                    "CARRIER_INVALID" if (isinstance(exc, GenerationConvergenceError)
                    and exc.code == "W1_CARRIER_INVALID") else
                    "SOURCE_UNAVAILABLE"}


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


_observe_dependency_version_impl = _observe_dependency_version
_digest_file_impl = digest_file
_subprocess_run_impl = subprocess.run
_EXT_DEP_WATCHER_MIN_BYTES = 1_000_000
_EXT_DEP_WATCHER_MAX = 8
_ext_dep_watcher_lock = threading.RLock()
_ext_dep_watchers = {}  # (norm_root, norm_path, sha256, version) -> dict
_ext_dep_releaser_registered = False


def _release_ext_dep_watchers(norm_root=None):
    from . import artifact_verification as av
    with _ext_dep_watcher_lock:
        for key in list(_ext_dep_watchers):
            if norm_root is None or key[0] == norm_root or key[0].startswith(norm_root + os.sep):
                entry = _ext_dep_watchers.pop(key, None)
                if entry is not None:
                    av._close_watcher_handle(entry.get("handle"))


def _ext_dep_stat(path):
    info = path.lstat()
    if info.st_size < _EXT_DEP_WATCHER_MIN_BYTES or (getattr(info, "st_file_attributes", 0) & 0x400):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            getattr(info, "st_file_attributes", 0))


def observe_external_dependencies(value, *, dependency_root):
    global _ext_dep_releaser_registered
    from . import artifact_verification as av
    from . import windows_installation as windows
    expected = validate_external_dependencies(value)
    root = validate_external_dependency_root(dependency_root)
    root_path = Path(root)
    norm_root = os.path.normcase(os.path.abspath(root))
    unpatched = (
        os.name == "nt"
        and windows.assert_regular is getattr(windows, "_assert_regular_impl", None)
        and windows.assert_acl is getattr(windows, "_assert_acl_impl", None)
        and _observe_dependency_version is _observe_dependency_version_impl
        and digest_file is _digest_file_impl
        and subprocess.run is _subprocess_run_impl
    )
    if unpatched and not _ext_dep_releaser_registered:
        with _ext_dep_watcher_lock:
            if not _ext_dep_releaser_registered:
                av._extra_watcher_releasers.append(_release_ext_dep_watchers)
                _ext_dep_releaser_registered = True
    observed = []
    for item in expected:
        path = Path(item["locator"])
        w_key = (norm_root, os.path.normcase(os.path.abspath(path)), item["sha256"], item["version"])
        if unpatched:
            k = av._kernel32()
            if k is not None:
                hit_entry = None
                with _ext_dep_watcher_lock:
                    entry = _ext_dep_watchers.get(w_key)
                    if entry is not None:
                        try:
                            signaled = k.WaitForSingleObject(entry["handle"], 0)
                        except Exception:
                            signaled = -1
                        if signaled == av._WAIT_TIMEOUT:
                            hit_entry = entry
                        else:
                            if _ext_dep_watchers.get(w_key) is entry:
                                _ext_dep_watchers.pop(w_key, None)
                                av._close_watcher_handle(entry.get("handle"))
                if hit_entry is not None:
                    matched = False
                    try:
                        rstat = root_path.lstat()
                        rid = (rstat.st_dev, rstat.st_ino)
                        fstat = _ext_dep_stat(path)
                        if rid == hit_entry["root_id"] and fstat == hit_entry["file_stat"]:
                            windows.assert_regular(root_path)
                            for ancestor in windows.path_chain(root_path):
                                windows.assert_acl(ancestor, ancestor=ancestor != root_path)
                            with _ext_dep_watcher_lock:
                                if _ext_dep_watchers.get(w_key) is hit_entry:
                                    try:
                                        matched = k.WaitForSingleObject(hit_entry["handle"], 0) == av._WAIT_TIMEOUT
                                    except Exception:
                                        matched = False
                                    if not matched:
                                        _ext_dep_watchers.pop(w_key, None)
                                        av._close_watcher_handle(hit_entry.get("handle"))
                    except (OSError, windows.WindowsInstallationError):
                        matched = False
                    if matched:
                        observed.append({**item, "status": "MATCH"})
                        continue
                    with _ext_dep_watcher_lock:
                        if _ext_dep_watchers.get(w_key) is hit_entry:
                            _ext_dep_watchers.pop(w_key, None)
                            av._close_watcher_handle(hit_entry.get("handle"))
        new_h = None
        rid_before = None
        fstat_before = None
        if unpatched:
            k = av._kernel32()
            if k is not None:
                try:
                    rstat = root_path.lstat()
                    if not (getattr(rstat, "st_file_attributes", 0) & 0x400):
                        fstat_before = _ext_dep_stat(path)
                        if fstat_before is not None:
                            rid_before = (rstat.st_dev, rstat.st_ino)
                            new_h = av._watch_directory(root_path)
                except OSError:
                    new_h = None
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
        if new_h is not None:
            k = av._kernel32()
            if status == "MATCH" and k is not None:
                with _ext_dep_watcher_lock:
                    if k.WaitForSingleObject(new_h, 0) == av._WAIT_TIMEOUT:
                        if w_key not in _ext_dep_watchers and len(_ext_dep_watchers) >= _EXT_DEP_WATCHER_MAX:
                            old_k = next(iter(_ext_dep_watchers))
                            old_e = _ext_dep_watchers.pop(old_k, None)
                            if old_e is not None:
                                av._close_watcher_handle(old_e.get("handle"))
                        prev_e = _ext_dep_watchers.pop(w_key, None)
                        if prev_e is not None:
                            av._close_watcher_handle(prev_e.get("handle"))
                        _ext_dep_watchers[w_key] = {
                            "handle": new_h,
                            "root_id": rid_before,
                            "file_stat": fstat_before,
                        }
                        new_h = None
            if new_h is not None:
                av._close_watcher_handle(new_h)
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
                        bundled_cloudflared=None, deployment_profile=None,
                        inactive_tasks=None):
    if deployment_profile is not None:
        return _build_local_host_contract(
            artifact_contract=artifact_contract,
            selected_manifest_sha256=selected_manifest_sha256,
            controller_artifact=controller_artifact, tasks=tasks,
            tunnel_dependencies=tunnel_dependencies,
            tunnel_dependency_root=tunnel_dependency_root,
            tunnel_restart=tunnel_restart, legacy_tasks=legacy_tasks,
            bundled_cloudflared=bundled_cloudflared,
            deployment_profile=deployment_profile, inactive_tasks=inactive_tasks)
    if inactive_tasks is not None:
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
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


def _build_local_host_contract(*, artifact_contract, selected_manifest_sha256,
        controller_artifact, tasks, tunnel_dependencies, tunnel_dependency_root,
        tunnel_restart, legacy_tasks, bundled_cloudflared, deployment_profile,
        inactive_tasks):
    contract = validate_artifact_contract(artifact_contract)
    if (deployment_profile != LOCAL_CORE
            or not _valid_digest(selected_manifest_sha256)
            or not isinstance(controller_artifact, dict)
            or set(controller_artifact) != {"archive_sha256", "manifest_sha256"}
            or any(not _valid_digest(v) for v in controller_artifact.values())
            or not isinstance(tasks, dict) or set(tasks) != {"gateway"}
            or not isinstance(inactive_tasks, dict)
            or set(inactive_tasks) != {"console", "tunnel"}
            or tunnel_dependencies is not None or tunnel_dependency_root is not None
            or tunnel_restart is not None or bundled_cloudflared is not None
            or not isinstance(legacy_tasks, dict) or set(legacy_tasks) != {
                "EMH-Console-Watchdog", "EMH-Console-Autostart", "EMH-MCP-Tunnel"}
            or any(v is not None and not _valid_digest(v) for v in legacy_tasks.values())):
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    for role, task in {**tasks, **inactive_tasks}.items():
        if (not isinstance(task, dict) or set(task) != {"name", "identity"}
                or not isinstance(task["name"], str) or not task["name"]
                or (task["identity"] is None and role == "gateway")
                or task["identity"] is not None and not _valid_digest(task["identity"])):
            raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    if len({t["name"] for t in [*tasks.values(), *inactive_tasks.values()]}) != 3:
        raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
    return {
        "contract_version": LOCAL_HOST_CONTRACT_VERSION,
        "deployment_profile": LOCAL_CORE,
        "generation_id": contract["generation_id"],
        "selected_manifest_sha256": selected_manifest_sha256,
        "controller_artifact": dict(controller_artifact),
        "artifact_contract": contract,
        "tasks": {k: dict(v) for k, v in tasks.items()},
        "inactive_tasks": {k: dict(v) for k, v in inactive_tasks.items()},
        "legacy_tasks": dict(legacy_tasks),
        "tunnel_dependencies": None, "tunnel_dependency_root": None,
        "bundled_cloudflared": None, "tunnel_restart": None,
        "external_ingress": {"protocol": INGRESS_PROTOCOL,
            "write_policy": "NOT_ENABLED",
            "accepted_runtime_manifest_sha256": selected_manifest_sha256},
        "local_cli": {"entrypoint": LOCAL_CLI_ENTRYPOINT,
            "interpreter": LOCAL_CLI_INTERPRETER,
            "write_policy": LOCAL_CLI_WRITE_POLICY},
        "rollback_policy": "FULL_CROSS_CARRIER_CLOSURE_REQUIRED",
    }


def deployment_profile(host_contract):
    value = validate_host_contract(host_contract)
    return value.get("deployment_profile", "FULL")


def validate_host_contract(value):
    if isinstance(value, dict) and value.get("contract_version") == LOCAL_HOST_CONTRACT_VERSION:
        try:
            rebuilt = _build_local_host_contract(**{k: value[k] for k in (
                "artifact_contract", "selected_manifest_sha256", "controller_artifact",
                "tasks", "tunnel_dependencies", "tunnel_dependency_root", "tunnel_restart",
                "legacy_tasks", "bundled_cloudflared", "deployment_profile", "inactive_tasks")})
        except (KeyError, TypeError) as exc:
            raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID") from exc
        if value != rebuilt:
            raise GenerationConvergenceError("GENERATION_HOST_CONTRACT_INVALID")
        return value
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
                               require_cli_launcher=True, resident_process_proven=False):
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
    if not ordinary_generation_allowed(contract, status):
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
    # The installation boundary separately proves the current PID is the
    # selected controller-owned resident. This fact is never a request field.
    interpreter = ("pythonw.exe" if resident_process_proven is True and not require_cli_launcher
                   else contract["local_cli"]["interpreter"])
    expected_executable = _path_key(Path(selected_install_root) / interpreter)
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
        "generation_status": status["status"],
        "selected_generation": contract["generation_id"],
        "write_policy": contract["local_cli"]["write_policy"],
    }


def last_successful_tunnel_poll(raw):
    """Extract one unambiguous Prometheus gauge; no metric labels are returned."""
    import math
    name = b"commands_poll_last_successful_timestamp_seconds"
    values = []
    for line in raw.splitlines():
        if line.startswith(name + b" ") or line.startswith(name + b"{"):
            try:
                value = float(line.rsplit(None, 1)[1])
            except (IndexError, ValueError):
                return None
            if not math.isfinite(value) or not 0 < value <= datetime.now(timezone.utc).timestamp():
                return None
            values.append(value)
    if len(values) == 1:
        return datetime.fromtimestamp(values[0], timezone.utc).isoformat(timespec="seconds")
    return None


def remote_tunnel_report(state, reason):
    return {"state": state, "reason_code": reason,
            "reachability": "OFFLINE" if state == "OFFLINE" else "UNKNOWN",
            "last_successful_poll_at": None,
            "observed_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}


_daily_observation = ContextVar("emh_daily_tunnel_observation", default=False)
_poll_diagnostics = ContextVar("emh_tunnel_poll_diagnostics", default=False)


@contextmanager
def remote_poll_diagnostics():
    token = _poll_diagnostics.set(True)
    try:
        yield
    finally:
        _poll_diagnostics.reset(token)


def wants_poll_diagnostics():
    return _poll_diagnostics.get() is True


def observing_daily_tunnel():
    return _daily_observation.get() is True


@contextmanager
def daily_tunnel_observation():
    # This switch requests more observation and confers no permission.
    token = _daily_observation.set(True)
    try:
        yield
    finally:
        _daily_observation.reset(token)


def evaluate_convergence(host_contract, observations):
    """Mechanical status: disk/selection alone can never produce CONVERGED."""
    try:
        expected = validate_host_contract(host_contract)
    except GenerationConvergenceError as exc:
        return {"status": "NOT_READY", "reason_code": exc.code,
                "selected_generation": None, "carriers": {}}
    if not isinstance(observations, dict):
        observations = {}
    if expected["contract_version"] == LOCAL_HOST_CONTRACT_VERSION:
        return _evaluate_local_convergence(expected, observations)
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


def _evaluate_local_convergence(expected, observations):
    """Observe only persisted required roles; omitted roles still need retirement proof."""
    generation = expected["generation_id"]
    def observed(value):
        return value if isinstance(value, dict) else {}
    gateway = observed(observations.get("gateway"))
    task = expected["tasks"]["gateway"]
    checks = {"successor_present": gateway.get("successor_present") is True,
        "task_name": gateway.get("task_name") == task["name"],
        "task_identity": gateway.get("task_identity") == task["identity"],
        "restart_generation": gateway.get("restart_generation") == generation,
        "resident_generation": gateway.get("resident_generation") == generation,
        "enabled": gateway.get("enabled") is True, "running": gateway.get("running") is True}
    cli = observed(observations.get("local_cli"))
    cli_checks = {"selected_generation": cli.get("selected_generation") == generation,
        **{k: cli.get(k) == expected["local_cli"][k]
           for k in ("entrypoint", "interpreter", "write_policy")}}
    blockers = []
    carriers = {"gateway": {"status": "MATCH" if all(checks.values()) else "NOT_READY", "checks": checks},
        "local_cli": {"status": "MATCH" if all(cli_checks.values()) else "NOT_READY", "checks": cli_checks}}
    for role in ("gateway", "local_cli"):
        if carriers[role]["status"] != "MATCH":
            blockers.append(role.upper() + "_GENERATION_NOT_READY")
    for role in ("console", "tunnel"):
        value = observed(observed(observations.get("inactive_tasks")).get(role))
        safe = value.get("retired") is True
        carriers[role] = {"status": "NOT_ENABLED", "retirement_proven": safe}
        if not safe:
            blockers.append(role.upper() + "_RETIREMENT_NOT_PROVEN")
    legacy_disabled = observations.get("legacy_lifecycle_disabled") is True
    if not legacy_disabled:
        blockers.append("LEGACY_LIFECYCLE_RESIDUE")
    if observations.get("snapshot_consistent") is not True:
        blockers.append("GENERATION_OBSERVATION_CHANGED")
    ready = not blockers
    return {"status": "CONVERGED" if ready else "NOT_READY",
        "reason_code": None if ready else "LOCAL_CORE_NOT_READY",
        "deployment_profile": LOCAL_CORE, "required_roles": ["gateway", "local_cli"],
        "readiness": {"local": "READY" if ready else "NOT_READY",
                      "remote": "NOT_ENABLED", "full": "NOT_ENABLED"},
        "selected_generation": {"gateway": generation, "local_cli": generation,
                                "external_ingress_contracts": []},
        "carriers": carriers, "legacy_lifecycle_disabled": legacy_disabled,
        "blockers": blockers}


@contextmanager
def local_connector_request(*, host_contract, selected_root, owner_sid,
                            request, attestation):
    """Pin the OS-owned socket process to the selected private STDIO carrier.

    This adds transport provenance, never Actor/Owner authority. Callers must
    retain the existing Actor verifier, project membership and store admission.
    No caller-provided mode, PID or proxy header participates in this proof.
    """
    from . import windows_installation as windows
    expected = validate_host_contract(host_contract)
    if deployment_profile(expected) != LOCAL_CORE:
        raise GenerationConvergenceError("LOCAL_CONNECTOR_PROFILE_REQUIRED")
    with _selected_connector_peer(expected, selected_root, owner_sid, request, attestation) as (admission, identity, check):
        check()
        yield {**admission, "ingress_scope": "LOCAL_CONNECTOR", "transport_process_identity": identity}


@contextmanager
def _selected_connector_peer(expected, selected_root, owner_sid, request, attestation):
    from . import windows_installation as windows
    admission = classify_external_ingress(
        artifact_contract=expected["artifact_contract"],
        selected_manifest_sha256=expected["selected_manifest_sha256"],
        attestation=attestation)
    if not admission["production_write_ingress_allowed"]:
        raise GenerationConvergenceError(admission["reason_code"])
    stage = "scope"
    with ExitStack() as stack:
        try:
            scope = request.scope
            client, server = scope["client"], scope["server"]
            stage = "socket_owner"
            pid = windows.loopback_connection_owner(client, server)
            stage = "process_handle"
            process = stack.enter_context(windows.ProcessHandle(pid))
            stage = "identity"
            identity = process.identity()
            # distribution.resolve_carrier(STDIO_CONNECTOR) selects pythonw.
            executable = Path(selected_root) / "pythonw.exe"
            if (identity["owner_sid"] != owner_sid
                    or windows.path_key(identity["executable"]) != windows.path_key(executable)):
                raise GenerationConvergenceError("LOCAL_CONNECTOR_PROCESS_MISMATCH")
            stage = "process_details"
            argv = windows.process_details(pid)["argv"]
            stage = "argv_match"
            if (len(argv) != 7 or windows.path_key(argv[0]) != windows.path_key(executable)
                    or argv[1:6] != ["-I", "-B", "-m", "console_runtime.stdio_connector", "--profile-id"]
                    or not isinstance(argv[6], str) or not argv[6]
                    or process.exited()
                    or windows.loopback_connection_owner(client, server) != pid):
                raise GenerationConvergenceError("LOCAL_CONNECTOR_PROCESS_MISMATCH")
        except GenerationConvergenceError:
            raise
        except Exception as exc:
            import logging
            logging.getLogger("emh.gateway.provenance").warning(
                "LOCAL_CONNECTOR_PROVENANCE_UNAVAILABLE stage=%s exc_type=%s code=%s winerror=%s",
                stage, type(exc).__name__, getattr(exc, "code", None), getattr(exc, "winerror", None))
            raise GenerationConvergenceError("LOCAL_CONNECTOR_PROVENANCE_UNAVAILABLE") from exc
        def check():
            recheck_stage = "recheck_exited"
            try:
                if process.exited():
                    raise GenerationConvergenceError("LOCAL_CONNECTOR_PROCESS_MISMATCH")
                recheck_stage = "recheck_identity"
                if process.identity() != identity:
                    raise GenerationConvergenceError("LOCAL_CONNECTOR_PROCESS_MISMATCH")
                recheck_stage = "recheck_socket_owner"
                if windows.loopback_connection_owner(client, server) != pid:
                    raise GenerationConvergenceError("LOCAL_CONNECTOR_PROCESS_MISMATCH")
            except GenerationConvergenceError:
                raise
            except Exception as exc:
                import logging
                logging.getLogger("emh.gateway.provenance").warning(
                    "LOCAL_CONNECTOR_PROVENANCE_UNAVAILABLE stage=%s exc_type=%s code=%s winerror=%s",
                    recheck_stage, type(exc).__name__, getattr(exc, "code", None), getattr(exc, "winerror", None))
                raise GenerationConvergenceError("LOCAL_CONNECTOR_PROVENANCE_UNAVAILABLE") from exc
        yield admission, identity, check


def _daily_receipt_observer():
    # Only the registered Gateway binds an authenticated transport request.
    # Retain a process handle, never a verdict. Every use checks live evidence.
    bound = ContextVar("daily_selected_receipt_observer", default=None)

    @contextmanager
    def scope(manager, original, request, attestation):
        from . import installation as i
        contract = original["guard"]["generation"]
        image = _json_bytes(original)
        execution = i._execution_identity()
        with ExitStack() as pins, daily_tunnel_observation():
            peer = None
            def allows(host_contract, status):
                nonlocal peer
                full = status.get("status") == "CONVERGED"
                remote = status.get("remote_tunnel")
                if (not isinstance(remote, dict) or host_contract != contract
                        or execution != i._execution_identity() or status.get("observation_errors") != []):
                    return False
                if full:
                    return remote.get("state") == "SELECTED_RUNTIME"
                if (remote.get("state") != "OFFLINE" or
                        status.get("blockers") != ["TUNNEL_GENERATION_NOT_READY"] or
                        status.get("legacy_lifecycle_disabled") is not True):
                    return False
                carriers = status.get("carriers") or {}
                if any((carriers.get(role) or {}).get("status") != "MATCH"
                       for role in ("console", "gateway", "local_cli")):
                    return False
                checks = (carriers.get("tunnel") or {}).get("checks") or {}
                if not all(checks.get(name) is True for name in (
                        "successor_present", "task_name", "task_identity", "restart_generation",
                        "restart_contract", "external_dependencies")):
                    return False
                if _json_bytes(manager.read()) != image:
                    return False
                try:
                    if peer is None:
                        _, _, peer = pins.enter_context(_selected_connector_peer(
                            contract, original["current"]["roots"]["install_root"], original["owner_sid"],
                            request, attestation))
                    peer()
                except GenerationConvergenceError:
                    return False
                return True
            token = bound.set(allows)
            try:
                yield
            finally:
                bound.reset(token)

    def allowed(host_contract, status):
        check = bound.get()
        return status.get("status") == "CONVERGED" if check is None else check(host_contract, status)
    return scope, allowed


ordinary_receipt_origin, ordinary_generation_allowed = _daily_receipt_observer()
