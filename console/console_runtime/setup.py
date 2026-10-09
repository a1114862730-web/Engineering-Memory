"""Pure read-only Setup root routing and state classification."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime, timezone

from runtime.checkpoint import CheckpointStore
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.journal import JournalStore
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.readmodel_builder import ReadModelBuilder
from runtime.sqlite_projection import SQLiteProjection

from .actor_project_bindings import BINDING_FILENAME, BINDING_REGISTRY_VERSION
from .actor_project_bindings import ActorProjectBindingError, ActorProjectBindings
from .actor_registry import (
    AGENT_REGISTRY_VERSION, REGISTRY_FILENAME as ACTOR_REGISTRY,
    ActorRegistry, ActorRegistryError, normalize_actor_id,
)
from .paths import ResolvedEmhRoots
from .projects import (
    PROJECT_REGISTRY_VERSION, REGISTRY_FILENAME as PROJECT_REGISTRY,
    ProjectRegistry, ProjectRegistryError, ProjectResolutionError,
    resolve_project,
)
SCHEMA_VERSION = "EMH_SETUP_STATE_CLASSIFICATION_V1"
GENESIS_SCHEMA_VERSION = "EMH_STATE_GENESIS_V1"
PRODUCT_SCHEMA_VERSION = "EMH_SETUP_PRODUCT_RESULT_V1"
TRANSPORT_BINDING_REGISTRY = "transport-principal-bindings.json"
TRANSPORT_BINDING_STORE_VERSION = "EMH_TRANSPORT_PRINCIPAL_BINDINGS_V1"
STATE_CLASSES = (
    "ABSENT", "EMPTY", "RECOGNIZED_COMPLETE_EMH",
    "RECOGNIZED_PARTIAL_EMH", "UNKNOWN_CONTENT",
    "MIXED_RUNTIME_AND_STATE", "INVALID_REGISTRY",
    "CONFLICTING_CANONICAL_IDENTITY",
)
_MAX_SCAN_ENTRIES = 4096
_DATA_ENTRIES = frozenset({
    "canonical-main", "readmodel", "candidates", "goal-ledger", "audit",
    "relation-work", "handoff",
})
_CONFIG_ENTRIES = frozenset({
    PROJECT_REGISTRY, ACTOR_REGISTRY, BINDING_FILENAME,
    TRANSPORT_BINDING_REGISTRY,
})
_RUN_ENTRIES = frozenset({
    "locks", "console.pid", "console.log", "mcp-gateway.pid",
    "mcp-gateway.log", "resident-state.json", "resident.log",
    "gateway-lifecycle.json", "gateway-lifecycle", "gateway-stop.request",
    "tunnel-generation.json", "tunnel-resident.log",
})
_CANONICAL_ENTRIES = frozenset({
    "events.jsonl", "journal_head.json", "checkpoints",
    "checkpoint_head.json", "canonical_projection.sqlite3",
    "fts5_discovery.sqlite3", "ingestion", "evidence", "writer.lock",
})
_RUNTIME_FINGERPRINTS = frozenset({
    "runtime-manifest.json", "python311._pth", "python311.zip", "python.exe",
})
_PERSISTENT_ROOT_MARKERS = frozenset({
    "canonical-main", "candidates", "goal-ledger", "audit",
    "relation-work", "handoff", PROJECT_REGISTRY, ACTOR_REGISTRY,
    BINDING_FILENAME, TRANSPORT_BINDING_REGISTRY,
    "candidates.jsonl", "goal-ledger.jsonl",
})


class _ClassificationIssue(Exception):
    def __init__(self, state_class, reason_code, evidence=None):
        super().__init__(reason_code)
        self.state_class = state_class
        self.reason_code = reason_code
        self.evidence = evidence or {}


class StateGenesisError(ValueError):
    def __init__(self, code, message, *, evidence=None):
        super().__init__(message)
        self.code = code
        self.evidence = evidence or {}


class SetupProductError(ValueError):
    """Bounded product failure without raw exception or secret payloads."""

    def __init__(self, code, failure_class, *, evidence=None, exit_code=2):
        super().__init__(code)
        self.code = code
        self.failure_class = failure_class
        self.evidence = evidence or {}
        self.exit_code = exit_code


def _key(path):
    return os.path.normcase(str(Path(path).resolve(strict=False)))


def _within(path, root):
    try:
        Path(path).resolve(strict=False).relative_to(Path(root).resolve(strict=False))
        return True
    except ValueError:
        return False


def _same_existing(left, right):
    if not Path(left).exists() or not Path(right).exists():
        return False
    try:
        return os.path.samefile(left, right)
    except OSError as exc:
        raise _ClassificationIssue(
            "MIXED_RUNTIME_AND_STATE", "ROOT_ALIAS_AMBIGUOUS",
            {"error_type": type(exc).__name__}) from exc


def _validate_roots(roots):
    state = roots.state_root
    for name, path in (
            ("data_root", roots.data_root), ("config_root", roots.config_root),
            ("run_root", roots.run_root)):
        if not _within(path, state) or _key(path) == _key(state):
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "ROOT_OVERLAP",
                {"root": name, "relation": "OUTSIDE_OR_EQUAL_STATE_ROOT"})

    derived = (
        ("data_root", roots.data_root), ("config_root", roots.config_root),
        ("run_root", roots.run_root),
    )
    for index, (left_name, left) in enumerate(derived):
        for right_name, right in derived[index + 1:]:
            if (_key(left) == _key(right) or _within(left, right)
                    or _within(right, left) or _same_existing(left, right)):
                raise _ClassificationIssue(
                    "MIXED_RUNTIME_AND_STATE", "ROOT_ALIAS_AMBIGUOUS",
                    {"roots": sorted((left_name, right_name))})

    for product_name, product in (
            ("install_root", roots.install_root),
            ("resource_root", roots.resource_root)):
        if (_key(product) == _key(state) or _within(product, state)
                or _within(state, product) or _same_existing(product, state)):
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "ROOT_OVERLAP",
                {"root": product_name, "relation": "PRODUCT_STATE_OVERLAP"})


def _bounded_tree(root):
    count = 0
    try:
        for current, directories, files in os.walk(root, followlinks=False):
            directories.sort(key=str.casefold)
            files.sort(key=str.casefold)
            for name in (*directories, *files):
                count += 1
                if count > _MAX_SCAN_ENTRIES:
                    raise _ClassificationIssue(
                        "UNKNOWN_CONTENT", "STATE_SCAN_BOUND_EXCEEDED",
                        {"max_entries": _MAX_SCAN_ENTRIES})
                yield Path(current) / name
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc


def _runtime_material_in_state(roots):
    if not roots.state_root.is_dir():
        return None
    for path in _bounded_tree(roots.state_root):
        relative = path.relative_to(roots.state_root).as_posix()
        if (path.name.casefold() in _RUNTIME_FINGERPRINTS
                or relative.casefold() == "console/emh.py"):
            return relative
    return None


def _persistent_material_in_product_root(root):
    root = Path(root)
    if not root.is_dir():
        return None
    try:
        for marker in sorted(_PERSISTENT_ROOT_MARKERS):
            if (root / marker).exists():
                return marker
        legacy = root / "console" / "run"
        if legacy.is_dir():
            for marker in sorted(_PERSISTENT_ROOT_MARKERS):
                if (legacy / marker).exists():
                    return "console/run/%s" % marker
    except OSError as exc:
        raise _ClassificationIssue(
            "MIXED_RUNTIME_AND_STATE", "PRODUCT_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc
    return None


def _read_registry(path, version, collection, *, version_field="registry_version"):
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_INVALID_JSON",
            {"registry": Path(path).name}) from exc
    except OSError as exc:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_UNREADABLE",
            {"registry": Path(path).name, "error_type": type(exc).__name__}) from exc
    if not isinstance(value, dict):
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
            {"registry": Path(path).name})
    if value.get(version_field) != version:
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_UNSUPPORTED_VERSION",
            {"registry": Path(path).name})
    body = value.get(collection)
    expected = list if collection == "bindings" else dict
    if not isinstance(body, expected):
        raise _ClassificationIssue(
            "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
            {"registry": Path(path).name})
    return body


def _validate_registries(config_root):
    required = (
        (PROJECT_REGISTRY, PROJECT_REGISTRY_VERSION, "projects"),
        (ACTOR_REGISTRY, AGENT_REGISTRY_VERSION, "actors"),
        (BINDING_FILENAME, BINDING_REGISTRY_VERSION, "bindings"),
    )
    if not Path(config_root).is_dir():
        return False
    loaded = {}
    for name, version, collection in required:
        path = Path(config_root) / name
        if path.exists():
            loaded[name] = _read_registry(path, version, collection)
    missing = [name for name, _version, _collection in required
               if not (Path(config_root) / name).is_file()]
    if missing:
        return False
    projects = loaded[PROJECT_REGISTRY]
    actors = loaded[ACTOR_REGISTRY]
    bindings = loaded[BINDING_FILENAME]
    transport_path = Path(config_root) / TRANSPORT_BINDING_REGISTRY
    if transport_path.exists():
        _read_registry(
            transport_path, TRANSPORT_BINDING_STORE_VERSION, "bindings",
            version_field="store_version")

    directories = {}
    for project_id, record in projects.items():
        if (not isinstance(project_id, str) or not project_id.startswith("project:")
                or not isinstance(record, dict)):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": PROJECT_REGISTRY})
        if record.get("project_id") not in (None, project_id):
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "PROJECT_IDENTITY_CONFLICT",
                {"registry": PROJECT_REGISTRY})
        project_directories = record.get("directories", [])
        if not isinstance(project_directories, list):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": PROJECT_REGISTRY})
        for directory in project_directories:
            if not isinstance(directory, str) or not directory:
                raise _ClassificationIssue(
                    "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                    {"registry": PROJECT_REGISTRY})
            identity = os.path.normcase(os.path.abspath(directory))
            owner = directories.setdefault(identity, project_id)
            if owner != project_id:
                raise _ClassificationIssue(
                    "CONFLICTING_CANONICAL_IDENTITY",
                    "PROJECT_DIRECTORY_IDENTITY_CONFLICT",
                    {"registry": PROJECT_REGISTRY})

    for actor_id, record in actors.items():
        if not isinstance(actor_id, str) or not isinstance(record, dict):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": ACTOR_REGISTRY})
        if (record.get("actor_id") not in (None, actor_id)
                or record.get("agent_id") not in (None, actor_id)):
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "ACTOR_IDENTITY_CONFLICT",
                {"registry": ACTOR_REGISTRY})

    seen = set()
    for binding in bindings:
        if not isinstance(binding, dict):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": BINDING_FILENAME})
        identity = (binding.get("actor_id"), binding.get("project_id"))
        if not all(isinstance(value, str) and value for value in identity):
            raise _ClassificationIssue(
                "INVALID_REGISTRY", "REGISTRY_WRONG_TOP_LEVEL_SHAPE",
                {"registry": BINDING_FILENAME})
        if identity in seen or identity[0] not in actors or identity[1] not in projects:
            raise _ClassificationIssue(
                "CONFLICTING_CANONICAL_IDENTITY", "BINDING_IDENTITY_CONFLICT",
                {"registry": BINDING_FILENAME})
        seen.add(identity)
    return True


def _canonical_complete(canonical_root):
    root = Path(canonical_root)
    if not root.exists():
        return False
    if not root.is_dir():
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CANONICAL_ROOT_NOT_DIRECTORY")
    try:
        unknown = sorted(path.name for path in root.iterdir()
                         if path.name not in _CANONICAL_ENTRIES)
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "CANONICAL_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc
    if unknown:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "UNKNOWN_CANONICAL_CONTENT",
            {"entries": unknown[:32]})
    try:
        checkpoint = CheckpointStore(str(root)).load(read_only=True)
        committed = None if checkpoint is None else checkpoint.get("event_count")
        events, _head, _stats = JournalStore(str(root)).load(
            committed_event_count=committed, read_only=True)
    except Exception as exc:
        raise _ClassificationIssue(
            "CONFLICTING_CANONICAL_IDENTITY", "CANONICAL_AUTHORITY_INVALID",
            {"error_type": type(exc).__name__}) from exc
    if checkpoint is None or not events:
        return False
    if (checkpoint.get("event_count") != len(events)
            or checkpoint.get("last_event_id") != events[-1].get("event_id")
            or checkpoint.get("last_event_digest") != events[-1].get("event_digest")
            or checkpoint.get("last_event_sequence") != events[-1].get("sequence_number")):
        raise _ClassificationIssue(
            "CONFLICTING_CANONICAL_IDENTITY", "CANONICAL_CHECKPOINT_CONFLICT")
    return True


def _unknown_entries(root, allowed):
    root = Path(root)
    if not root.exists():
        return []
    if not root.is_dir():
        return [root.name]
    try:
        return sorted(path.name for path in root.iterdir()
                      if path.name not in allowed)
    except OSError as exc:
        raise _ClassificationIssue(
            "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
            {"error_type": type(exc).__name__}) from exc


def _decision(roots, state_class, reason_codes, evidence):
    allowed = state_class in ("ABSENT", "EMPTY")
    resume = state_class == "RECOGNIZED_PARTIAL_EMH"
    blocked = state_class in (
        "UNKNOWN_CONTENT", "MIXED_RUNTIME_AND_STATE", "INVALID_REGISTRY",
        "CONFLICTING_CANONICAL_IDENTITY",
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "BLOCKED" if blocked else "OK",
        "state_class": state_class,
        "setup_allowed": allowed,
        "resume_allowed": resume,
        "recommended_action": {
            "ABSENT": "INITIALIZATION_MAY_BE_ALLOWED",
            "EMPTY": "INITIALIZATION_MAY_BE_ALLOWED",
            "RECOGNIZED_COMPLETE_EMH": "SAFE_NO_OP_OR_STATUS",
            "RECOGNIZED_PARTIAL_EMH": "BOUNDED_RESUME_CANDIDATE",
        }.get(state_class, "FAIL_CLOSED"),
        "reason_codes": sorted(set(reason_codes)),
        "state_root": str(roots.state_root),
        "roots": roots.as_dict(),
        "evidence": evidence,
    }


def _validate_lifecycle_content(roots):
    """Recognize owned formats, not merely filenames, without repairing them."""
    from . import gateway_lifecycle as lifecycle
    from .distribution import DistributionRoots
    from .installation import read_record, validate_stop_request, InstallationError
    from . import generation_convergence as generations
    try:
        distribution = DistributionRoots(roots.install_root, roots.resource_root,
            roots.data_root, roots.run_root, roots.config_root)
        tunnel = roots.run_root / "tunnel-generation.json"
        if tunnel.exists():
            from .installation import _attested_child_identity, _attested_ancestry
            if tunnel.is_symlink() or not tunnel.is_file() or tunnel.stat().st_size > 16384:
                raise InstallationError("TUNNEL_ATTESTATION_FORMAT_INVALID")
            value = read_record(tunnel)
            if (not isinstance(value, dict) or set(value) != {"version", "wrapper_pid",
                    "wrapper_creation_time", "child_pid", "child_identity", "child_ancestry",
                    "bundled_cloudflared", "generation_id", "external_dependency_contract_sha256",
                    "external_dependency_root"}
                    or value["version"] != "EMH_TUNNEL_RUNTIME_ATTESTATION_V3"
                    or any(type(value[k]) is not int or value[k] <= 0 for k in
                           ("wrapper_pid", "wrapper_creation_time", "child_pid"))
                    or _attested_child_identity(value["child_identity"]) is None
                    or _attested_ancestry(value["child_ancestry"]) is None
                    or value["child_pid"] != value["child_identity"]["pid"]
                    or value["wrapper_pid"] != value["child_identity"]["parent_pid"]
                    or value["wrapper_pid"] == value["child_pid"]
                    or any(not isinstance(value[k], str) or len(value[k]) != 64
                           or any(c not in "0123456789abcdef" for c in value[k])
                           for k in ("generation_id", "external_dependency_contract_sha256"))):
                raise InstallationError("TUNNEL_ATTESTATION_FORMAT_INVALID")
            generations.validate_bundled_cloudflared(value["bundled_cloudflared"])
            generations.validate_external_dependency_root(value["external_dependency_root"])
            # Recognition only. Installation independently observes live process
            # identities, carrier bytes and dependencies before FULL admission.
        state = roots.run_root / lifecycle.STATE_FILE
        if state.exists():
            if state.is_symlink() or state.stat().st_size > 128 * 1024:
                raise InstallationError("LIFECYCLE_STATE_INVALID")
            lifecycle._read_state(distribution)
        stop = roots.run_root / lifecycle.STOP_FILE
        if stop.exists():
            if stop.is_symlink():
                raise InstallationError("STOP_REQUEST_INVALID")
            validate_stop_request(read_record(stop))
        directory = roots.run_root / lifecycle.CONTROL_DIR
        if directory.exists():
            # Historical lifecycle only owned its OS writer lock in this root.
            # An unknown nested payload is not an installation control record.
            if not directory.is_dir() or directory.is_symlink():
                raise InstallationError("LIFECYCLE_DIRECTORY_INVALID")
            if any(p.name != "writer.lock" or not p.is_file() or p.is_symlink()
                   or p.stat().st_size > 4096 for p in directory.iterdir()):
                raise InstallationError("LIFECYCLE_DIRECTORY_CONTENT_UNKNOWN")
    except (OSError, ValueError, TypeError, KeyError, InstallationError,
            lifecycle.GatewayLifecycleError, generations.GenerationConvergenceError) as exc:
        raise _ClassificationIssue("UNKNOWN_CONTENT", "LIFECYCLE_CONTENT_INVALID",
            {"error_code": getattr(exc, "code", type(exc).__name__)}) from exc


def classify_setup_state(roots):
    """Classify one explicit Setup layout without creating or repairing it."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise TypeError("roots must be ResolvedEmhRoots")
    try:
        _validate_roots(roots)
        for name, root in (
                ("install_root", roots.install_root),
                ("resource_root", roots.resource_root)):
            marker = _persistent_material_in_product_root(root)
            if marker is not None:
                raise _ClassificationIssue(
                    "MIXED_RUNTIME_AND_STATE", "PERSISTENT_STATE_IN_PRODUCT_ROOT",
                    {"root": name, "marker": marker})
        if not roots.state_root.exists():
            return _decision(roots, "ABSENT", ["STATE_ROOT_ABSENT"], [])
        if not roots.state_root.is_dir():
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "STATE_ROOT_NOT_DIRECTORY")
        try:
            top_entries = sorted(roots.state_root.iterdir(), key=lambda item: item.name.casefold())
        except OSError as exc:
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "STATE_ROOT_UNREADABLE",
                {"error_type": type(exc).__name__}) from exc
        if not top_entries:
            return _decision(roots, "EMPTY", ["STATE_ROOT_EMPTY"], [])

        runtime_marker = _runtime_material_in_state(roots)
        if runtime_marker is not None:
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "PRODUCT_RUNTIME_IN_STATE_ROOT",
                {"marker": runtime_marker})
        run_state_marker = _persistent_material_in_product_root(roots.run_root)
        if run_state_marker is not None:
            raise _ClassificationIssue(
                "MIXED_RUNTIME_AND_STATE", "PERSISTENT_STATE_IN_RUN_ROOT",
                {"marker": run_state_marker})
        routed_top = {
            root.relative_to(roots.state_root).parts[0]
            for root in (roots.data_root, roots.config_root, roots.run_root)
        }
        unknown_top = sorted(
            path.name for path in top_entries if path.name not in routed_top)
        unknown_data = _unknown_entries(roots.data_root, _DATA_ENTRIES)
        unknown_config = _unknown_entries(roots.config_root, _CONFIG_ENTRIES)
        unknown_run = _unknown_entries(roots.run_root, _RUN_ENTRIES)
        unknown = unknown_top + unknown_data + unknown_config + unknown_run
        if unknown:
            raise _ClassificationIssue(
                "UNKNOWN_CONTENT", "UNKNOWN_STATE_CONTENT",
                {"entries": unknown[:32]})

        _validate_lifecycle_content(roots)
        registries_complete = _validate_registries(roots.config_root)
        canonical_complete = _canonical_complete(roots.canonical_root)
        if canonical_complete and registries_complete:
            return _decision(
                roots, "RECOGNIZED_COMPLETE_EMH",
                ["MINIMUM_AUTHORITY_SET_COMPLETE"], [])
        return _decision(
            roots, "RECOGNIZED_PARTIAL_EMH",
            ["RECOGNIZED_AUTHORITY_INCOMPLETE"], [])
    except _ClassificationIssue as issue:
        evidence = [issue.evidence] if issue.evidence else []
        return _decision(roots, issue.state_class, [issue.reason_code], evidence)


def observe_setup_write_state(roots, *, project_id, require_genesis=False):
    """Read current integrity, not an assertion that this instance has no history.

    Installation holds Candidate + Canonical writer locks when minting authority.
    Ordinary admission rechecks a stable read; it never repairs partial stores.
    """
    from .candidate_store import CandidateStore
    state = classify_setup_state(roots)
    if state["state_class"] != "RECOGNIZED_COMPLETE_EMH":
        raise StateGenesisError("SETUP_WRITE_STATE_NOT_COMPLETE", "state is not complete")
    head = (roots.canonical_root / "journal_head.json").read_bytes()
    if (roots.canonical_root / "events.jsonl").stat().st_size != json.loads(head).get("byte_offset"):
        raise StateGenesisError("SETUP_WRITE_JOURNAL_TAIL", "uncommitted journal bytes are preserved")
    identity = _load_canonical_identity(roots)
    events = identity["events"]
    active = [r for r in identity["rooms"] if r.get("project_id") == project_id
              and r.get("status") == "ACTIVE" and r.get("default_detail_search") is True]
    if len(active) != 1:
        raise StateGenesisError("SETUP_WRITE_PROJECT_CONFLICT", "project Room is not unique")
    exists = roots.candidate_store_path.exists()
    snapshot = CandidateStore(str(roots.candidate_store_path), read_only=True)._read_state()
    if snapshot[4]:
        raise StateGenesisError("SETUP_WRITE_PARTIAL_CANDIDATE", "partial candidate is preserved")
    genesis = (len(events) == 1 and events[0].get("event_type") == "ENTITY_CREATED"
               and events[0].get("producer") == "SYSTEM"
               and events[0].get("payload", {}).get("entity_type") == "ROOM"
               and events[0]["payload"].get("entity") == active[0])
    if require_genesis and (exists or not genesis):
        raise StateGenesisError("SETUP_WRITE_REQUIRES_CURRENT_GENESIS", "forward initialization refused")
    if not exists and not genesis:
        raise StateGenesisError("SETUP_WRITE_MISSING_CANDIDATES", "business state has no candidate store")
    if not genesis:
        from ingestion.approval import entity_digest
        # The Pipeline commits before WriteLoop publishes APPROVED. Its exact
        # prepared entity identities cover that durable-response-loss interval.
        prepared = {(v.get("entity_id"), v.get("entity_digest"))
                    for c in snapshot[0].values()
                    for v in (c.get("review_packet") or {}).get("candidates", [])
                    if v.get("entity_type") == "MEMORY"}
        memories = {(e["payload"]["entity_id"], entity_digest("MEMORY", e["payload"]["entity"]))
                    for e in events if e.get("event_type") == "ENTITY_CREATED"
                    and e.get("payload", {}).get("entity_type") == "MEMORY"}
        if not memories.issubset(prepared):
            raise StateGenesisError("SETUP_WRITE_CANDIDATE_HISTORY_GAP", "memory lacks candidate binding")
    if head != (roots.canonical_root / "journal_head.json").read_bytes():
        raise StateGenesisError("SETUP_WRITE_STATE_CHANGED", "canonical changed during observation")
    return {"project_id": project_id, "room_id": active[0]["room_id"],
            "canonical_revision": identity["revision"],
            "event_count": len(events), "candidate_present": exists,
            "candidate_count": len(snapshot[0]),
            "genesis_event_digest": events[0]["event_digest"],
            "head_sha256": hashlib.sha256(head).hexdigest()}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(
        timespec="milliseconds").replace("+00:00", "Z")


def _project_room(project_id, room_id):
    return {
        "room_id": room_id,
        "room_type": "PROJECT",
        "title": project_id,
        "status": "ACTIVE",
        "project_id": project_id,
        "parent_room_id": None,
        "description": "State Genesis V1 project room",
        "created_at": _now_iso(),
        "closed_at": None,
        "archived_at": None,
        "default_detail_search": True,
        "catalog_discoverable": True,
        "summary_readable": True,
        "sensitivity_class": "PUBLIC",
        "authority_scope": "ROOM",
        "schema_version": "0.1",
        "extensions": {},
    }


def _load_canonical_identity(roots):
    engine = JournalEngine(str(roots.canonical_root))
    try:
        engine.open(read_only=True)
        events = list(engine.journal.events)
        rooms = []
        for event in events:
            payload = event.get("payload") or {}
            entity = payload.get("entity") or {}
            if (event.get("event_type") == "ENTITY_CREATED"
                    and payload.get("entity_type") == "ROOM"):
                rooms.append(entity)
        return {
            "events": events,
            "rooms": rooms,
            "revision": engine.canonical_revision(),
            "checkpoint": engine.checkpoints.latest,
        }
    finally:
        engine.close()


def _assert_genesis_partial_identity(roots, project_id, actor_id):
    if not _canonical_complete(roots.canonical_root):
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial state lacks a complete canonical genesis identity")
    identity = _load_canonical_identity(roots)
    events = identity["events"]
    if len(events) != 1:
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial state is not the unique initial genesis event")
    event = events[0]
    payload = event.get("payload") or {}
    room = payload.get("entity") or {}
    if (event.get("event_type") != "ENTITY_CREATED"
            or event.get("producer") != "SYSTEM"
            or payload.get("entity_type") != "ROOM"
            or room.get("room_type") != "PROJECT"
            or room.get("status") != "ACTIVE"
            or room.get("default_detail_search") is not True):
        raise StateGenesisError(
            "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED",
            "partial canonical state is not a State Genesis initial room")
    if room.get("project_id") != project_id:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "canonical project identity conflicts with setup input")
    if event.get("actor") != actor_id:
        raise StateGenesisError(
            "ACTOR_IDENTITY_CONFLICT",
            "canonical genesis actor conflicts with setup input")
    return identity


def _assert_complete_identity(roots, project_id, actor_id, credential):
    identity = _load_canonical_identity(roots)
    active = [
        room for room in identity["rooms"]
        if room.get("room_type") == "PROJECT"
        and room.get("status") == "ACTIVE"
        and room.get("default_detail_search") is True
    ]
    if len(active) != 1 or active[0].get("project_id") != project_id:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "canonical project identity conflicts with setup input")
    projects = ProjectRegistry(
        roots.config_root, lock_root=roots.lock_path("project-registry"))
    project_records = projects._load()
    if set(project_records) != {project_id}:
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "project registry conflicts with setup input")
    actors = ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry"))
    actor_records = actors._load()
    if set(actor_records) != {actor_id}:
        raise StateGenesisError(
            "ACTOR_IDENTITY_CONFLICT",
            "actor registry conflicts with setup input")
    if not actors._credential_matches(actor_records[actor_id], credential):
        raise StateGenesisError(
            "ACTOR_CREDENTIAL_CONFLICT",
            "owner credential does not match the existing verifier")
    bindings = ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))
    if not bindings.check(actor_id, project_id):
        raise StateGenesisError(
            "ACTOR_PROJECT_BINDING_CONFLICT",
            "actor-project binding conflicts with setup input")
    return identity


def _assert_partial_registries(roots, project_id, actor_id, credential):
    project_owner = ProjectRegistry(
        roots.config_root, lock_root=roots.lock_path("project-registry"))
    projects = project_owner._load()
    if projects and (set(projects) != {project_id}
                     or projects[project_id].get("project_id") != project_id):
        raise StateGenesisError(
            "PROJECT_IDENTITY_CONFLICT",
            "partial project registry conflicts with setup input")
    actor_owner = ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry"))
    actors = actor_owner._load()
    if actors:
        if set(actors) != {actor_id}:
            raise StateGenesisError(
                "ACTOR_IDENTITY_CONFLICT",
                "partial actor registry conflicts with setup input")
        if not actor_owner._credential_matches(actors[actor_id], credential):
            raise StateGenesisError(
                "ACTOR_CREDENTIAL_CONFLICT",
                "owner credential does not match the existing verifier")
    binding_owner = ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))
    existing = binding_owner._load()
    if existing and not (
            len(existing) == 1
            and existing[0].get("actor_id") == actor_id
            and existing[0].get("project_id") == project_id):
        raise StateGenesisError(
            "ACTOR_PROJECT_BINDING_CONFLICT",
            "partial actor-project binding conflicts with setup input")


def _guard_for_step(roots, project_id, actor_id, credential, allowed):
    result = classify_setup_state(roots)
    if result["state_class"] not in allowed:
        code = (result.get("reason_codes") or ["STATE_GENESIS_ADMISSION_BLOCKED"])[0]
        raise StateGenesisError(code, "state genesis admission re-check failed")
    if result["state_class"] == "RECOGNIZED_PARTIAL_EMH":
        _assert_genesis_partial_identity(roots, project_id, actor_id)
        _assert_partial_registries(roots, project_id, actor_id, credential)
    return result


def _create_canonical_genesis(roots, project_id, actor_id):
    engine = JournalEngine(str(roots.canonical_root))
    try:
        engine.open()
        room = _project_room(project_id, "ROOM-" + ulid())
        event = engine.append_event(
            event_id=new_event_id(), event_type="ENTITY_CREATED",
            producer="SYSTEM", actor=actor_id,
            payload={
                "entity_type": "ROOM",
                "entity_id": room["room_id"],
                "entity": room,
            })
        checkpoint = engine.create_checkpoint()
        return {
            "event_id": event["event_id"],
            "room_id": room["room_id"],
            "checkpoint_id": checkpoint["checkpoint_id"],
            "canonical_revision": "journal:" + checkpoint["checkpoint_digest"],
        }
    finally:
        engine.close()


def _derived_current(roots):
    from .candidate_store import CandidateStore
    from .health import build_health
    health = build_health(
        canonical_root_dir=str(roots.canonical_root),
        run_dir_path=str(roots.run_root),
        readmodel_dir_path=str(roots.readmodel_root),
        store=CandidateStore(
            roots.candidate_store_path, read_only=True,
            lock_root=roots.lock_path("candidates")),
    )
    return (
        health.get("canonical", {}).get("health") != "ERROR"
        and health.get("sqlite") == "CURRENT_AT_CHECKPOINT"
        and health.get("fts") == "CURRENT_AT_PROJECTION"
        and health.get("read_model", {}).get("status") == "OK"
    )


def _ensure_derived(roots):
    if _derived_current(roots):
        return False
    identity = _load_canonical_identity(roots)
    checkpoint = identity["checkpoint"]
    projection = SQLiteProjection(str(roots.canonical_root))
    fts = None
    try:
        projection.rebuild(identity["events"], checkpoint)
        fts = Fts5DiscoveryIndex(
            str(roots.canonical_root), projection=projection)
        fts.rebuild()
        ReadModelBuilder(
            projection, output_dir=str(roots.readmodel_root)).build()
    finally:
        if fts is not None:
            fts.close()
        projection.close()
    return True


def _acceptance(roots, project_id):
    from .bootstrap import ENGINEERING_CONTEXT_READY, restore_engineering_context
    from .candidate_store import CandidateStore
    from .health import build_health
    from .orchestrator import OrchestratorGateway
    health = build_health(
        canonical_root_dir=str(roots.canonical_root),
        run_dir_path=str(roots.run_root),
        readmodel_dir_path=str(roots.readmodel_root),
        store=CandidateStore(
            roots.candidate_store_path, read_only=True,
            lock_root=roots.lock_path("candidates")),
        project_id=project_id,
    )
    bootstrap = restore_engineering_context(
        OrchestratorGateway(root_routes=roots, read_only=True), project_id)
    safe = (
        health.get("canonical", {}).get("health") != "ERROR"
        and health.get("sqlite") == "CURRENT_AT_CHECKPOINT"
        and health.get("fts") == "CURRENT_AT_PROJECTION"
        and health.get("read_model", {}).get("status") == "OK"
    )
    if not safe:
        raise StateGenesisError(
            "HEALTH_NOT_READY", "synthetic state health is not ready")
    if bootstrap.get("status") != ENGINEERING_CONTEXT_READY:
        raise StateGenesisError(
            "BOOTSTRAP_NOT_READY", "synthetic state bootstrap is not ready")
    return {
        "health_safe": True,
        "bootstrap_status": bootstrap["status"],
        "canonical_revision": bootstrap.get("canonical_revision"),
    }


def initialize_setup_state(roots, *, project_id, actor_id, actor_role,
                           credential, _before_step=None, _after_step=None,
                           _enter_durable_step=None):
    """Build or monotonically resume one explicitly routed empty EMH state."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise TypeError("roots must be ResolvedEmhRoots")
    if not isinstance(project_id, str) or not project_id.startswith("project:"):
        raise StateGenesisError("INVALID_PROJECT_ID", "project_id is required")
    actor_id = normalize_actor_id(actor_id)
    actor_role = _normalize_actor_role(actor_role)
    ActorRegistry._validate_credential(credential)
    initial = classify_setup_state(roots)
    state_before = initial["state_class"]
    if initial["status"] == "BLOCKED":
        code = (initial.get("reason_codes") or ["STATE_GENESIS_ADMISSION_BLOCKED"])[0]
        raise StateGenesisError(code, "state genesis admission failed")
    if state_before == "RECOGNIZED_PARTIAL_EMH":
        _assert_genesis_partial_identity(roots, project_id, actor_id)
        _assert_partial_registries(roots, project_id, actor_id, credential)
    elif state_before == "RECOGNIZED_COMPLETE_EMH":
        identity = _assert_complete_identity(
            roots, project_id, actor_id, credential)
        derived_changed = _ensure_derived(roots)
        acceptance = _acceptance(roots, project_id)
        return {
            "schema_version": GENESIS_SCHEMA_VERSION,
            "status": "OK",
            "operation": "STATE_GENESIS",
            "state_before": state_before,
            "state_after": state_before,
            "project_id": project_id,
            "actor_id": actor_id,
            "actor_role": actor_role,
            "credential_delivery": "COMPLETED_REDACTED",
            "canonical_revision": identity["revision"],
            "changed": derived_changed,
            "authority_changed": False,
            "completed_steps": [],
            **acceptance,
        }
    elif state_before not in ("ABSENT", "EMPTY"):
        raise StateGenesisError(
            "STATE_GENESIS_ADMISSION_BLOCKED",
            "state class is not admitted for genesis")

    completed = []
    canonical_revision = None

    if state_before in ("ABSENT", "EMPTY"):
        if _before_step is not None:
            _before_step("canonical")
        _guard_for_step(roots, project_id, actor_id, credential, {"ABSENT", "EMPTY"})
        if _enter_durable_step is not None:
            _enter_durable_step("canonical")
        canonical = _create_canonical_genesis(roots, project_id, actor_id)
        canonical_revision = canonical["canonical_revision"]
        completed.append("CANONICAL_GENESIS")
        if _after_step is not None:
            _after_step("canonical")

    def prepare(step):
        if _before_step is not None:
            _before_step(step)
        result = _guard_for_step(
            roots, project_id, actor_id, credential,
            {"RECOGNIZED_PARTIAL_EMH"})
        return result

    prepare("project_registry")
    if _enter_durable_step is not None:
        _enter_durable_step("project_registry")
    ProjectRegistry(
        roots.config_root,
        lock_root=roots.lock_path("project-registry")).register(project_id)
    completed.append("PROJECT_REGISTRY")
    if _after_step is not None:
        _after_step("project_registry")

    prepare("actor_registry")
    if _enter_durable_step is not None:
        _enter_durable_step("actor_registry")
    ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry")).provision_owner_credential(
            actor_id, credential)
    completed.append("ACTOR_REGISTRY_VERIFIER")
    if _after_step is not None:
        _after_step("actor_registry")

    prepare("actor_project_binding")
    if _enter_durable_step is not None:
        _enter_durable_step("actor_project_binding")
    ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings")).bind(
            actor_id, project_id)
    completed.append("ACTOR_PROJECT_BINDING")
    if _after_step is not None:
        _after_step("actor_project_binding")

    final = classify_setup_state(roots)
    if final["state_class"] != "RECOGNIZED_COMPLETE_EMH":
        raise StateGenesisError(
            "STATE_GENESIS_FINAL_CLASSIFICATION_FAILED",
            "minimum authority set did not classify complete")
    identity = _assert_complete_identity(roots, project_id, actor_id, credential)
    canonical_revision = canonical_revision or identity["revision"]
    if _before_step is not None:
        _before_step("final_readiness")
    _ensure_derived(roots)
    acceptance = _acceptance(roots, project_id)
    return {
        "schema_version": GENESIS_SCHEMA_VERSION,
        "status": "OK",
        "operation": "STATE_GENESIS",
        "state_before": state_before,
        "state_after": final["state_class"],
        "project_id": project_id,
        "actor_id": actor_id,
        "actor_role": actor_role,
        "credential_delivery": "COMPLETED_REDACTED",
        "canonical_revision": canonical_revision,
        "changed": True,
        "authority_changed": True,
        "completed_steps": completed,
        **acceptance,
    }


_PRODUCT_FAILURE_CLASS = {
    "MIXED_RUNTIME_AND_STATE": "ROOT_CONFLICT",
    "ROOT_OVERLAP": "ROOT_CONFLICT",
    "ROOT_ALIAS_AMBIGUOUS": "ROOT_CONFLICT",
    "PERSISTENT_STATE_IN_PRODUCT_ROOT": "ROOT_CONFLICT",
    "PERSISTENT_STATE_IN_RUN_ROOT": "ROOT_CONFLICT",
    "PRODUCT_RUNTIME_IN_STATE_ROOT": "ROOT_CONFLICT",
    "UNKNOWN_CONTENT": "UNKNOWN_STATE",
    "UNKNOWN_STATE_CONTENT": "UNKNOWN_STATE",
    "STATE_ROOT_NOT_DIRECTORY": "UNKNOWN_STATE",
    "INVALID_REGISTRY": "INVALID_REGISTRY",
    "REGISTRY_INVALID_JSON": "INVALID_REGISTRY",
    "REGISTRY_UNREADABLE": "INVALID_REGISTRY",
    "REGISTRY_WRONG_TOP_LEVEL_SHAPE": "INVALID_REGISTRY",
    "REGISTRY_UNSUPPORTED_VERSION": "INVALID_REGISTRY",
    "PROJECT_REGISTRY_UNAVAILABLE": "INVALID_REGISTRY",
    "PROJECT_REGISTRY_INVALID": "INVALID_REGISTRY",
    "ACTOR_REGISTRY_UNAVAILABLE": "INVALID_REGISTRY",
    "ACTOR_REGISTRY_INVALID": "INVALID_REGISTRY",
    "ACTOR_PROJECT_BINDINGS_UNAVAILABLE": "INVALID_REGISTRY",
    "ACTOR_PROJECT_BINDINGS_INVALID": "INVALID_REGISTRY",
    "CONFLICTING_CANONICAL_IDENTITY": "IDENTITY_CONFLICT",
    "PROJECT_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_PROJECT_BINDING_CONFLICT": "IDENTITY_CONFLICT",
    "BINDING_IDENTITY_CONFLICT": "IDENTITY_CONFLICT",
    "ACTOR_CREDENTIAL_CONFLICT": "CREDENTIAL_SETUP_FAILED",
    "ACTOR_CREDENTIAL_INVALID": "CREDENTIAL_SETUP_FAILED",
    "ACTOR_CREDENTIAL_REQUIRED": "CREDENTIAL_SETUP_FAILED",
    "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED": (
        "PARTIAL_STATE_UNSAFE_TO_RESUME"),
    "STATE_GENESIS_ACCEPTANCE_NOT_READY": "HEALTH_NOT_READY",
    "HEALTH_NOT_READY": "HEALTH_NOT_READY",
    "BOOTSTRAP_NOT_READY": "BOOTSTRAP_NOT_READY",
}

_DURABLE_POSTCONDITION_CODES = frozenset({
    "PROJECT_REGISTRY_POSTCONDITION_FAILED",
    "ACTOR_REGISTRY_POSTCONDITION_FAILED",
    "ACTOR_PROJECT_BINDINGS_POSTCONDITION_FAILED",
})

_REGISTRY_UNAVAILABLE_AFTER_DURABLE_WRITER_CODES = frozenset({
    "PROJECT_REGISTRY_UNAVAILABLE",
    "ACTOR_REGISTRY_UNAVAILABLE",
    "ACTOR_PROJECT_BINDINGS_UNAVAILABLE",
})


def _normalize_actor_role(actor_role):
    """Keep State Genesis and the product front door on one role validator."""
    if (not isinstance(actor_role, str) or not actor_role.strip()
            or len(actor_role.strip()) > 64):
        raise StateGenesisError("INVALID_ACTOR_ROLE", "actor_role is required")
    return actor_role.strip()


def _invalid_product_input(exc):
    return SetupProductError(
        getattr(exc, "code", "SETUP_PRODUCT_INPUT_INVALID"),
        "INVALID_INPUT",
        evidence={
            "error_type": type(exc).__name__,
            "durable_write_entered": False,
            "safe_rerun": False,
        })


def _prevalidate_product_actor(*, actor_id, actor_role, credential):
    """Invoke the existing Actor/Genesis authorities before any durable step."""
    try:
        normalized_actor = normalize_actor_id(actor_id)
        normalized_role = _normalize_actor_role(actor_role)
        ActorRegistry._validate_credential(credential)
    except (ActorRegistryError, StateGenesisError, TypeError, ValueError) as exc:
        raise _invalid_product_input(exc) from exc
    return normalized_actor, normalized_role


def _product_failure(code, *, evidence=None, exit_code=2):
    return SetupProductError(
        code, _PRODUCT_FAILURE_CLASS.get(code, "INVALID_INPUT"),
        evidence=evidence, exit_code=exit_code)


def _resolve_product_project(roots, *, project_id, working_dir):
    if (project_id is None) == (working_dir is None):
        raise SetupProductError(
            "EXACTLY_ONE_PROJECT_INPUT_REQUIRED", "INVALID_INPUT",
            evidence={"durable_write_entered": False,
                      "safe_rerun": False})
    if project_id is not None:
        if (not isinstance(project_id, str)
                or not project_id.startswith("project:")
                or project_id != project_id.strip()):
            raise SetupProductError(
                "INVALID_PROJECT_ID", "INVALID_INPUT",
                evidence={"durable_write_entered": False,
                          "safe_rerun": False})
        return project_id, "EXPLICIT_PROJECT_ID"
    try:
        resolved = resolve_project(
            working_dir=str(working_dir),
            run_dir_path=str(roots.config_root))
    except (OSError, ProjectResolutionError, ValueError) as exc:
        raise SetupProductError(
            "WORKING_DIRECTORY_PROJECT_NOT_RESOLVED", "INVALID_INPUT",
            evidence={"error_type": type(exc).__name__,
                      "durable_write_entered": False,
                      "safe_rerun": False}) from exc
    return resolved["project_id"], "REGISTERED_WORKING_DIRECTORY"


def _file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


_GATEWAY_APPLICATION_PROBE = """\
import sys
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.mcp_server import build_mcp_application
roots = ResolvedEmhRoots.resolve(
    state_root=sys.argv[1], install_root=sys.argv[2], resource_root=sys.argv[3],
    data_root=sys.argv[4], config_root=sys.argv[5], run_root=sys.argv[6])
application, gateway, server = build_mcp_application(root_routes=roots)
if application is None or gateway is None or server is None:
    raise SystemExit(4)
"""


def _construct_gateway_with_artifact_python(roots, interpreter):
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))
    }
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    try:
        completed = subprocess.run(
            [str(interpreter), "-I", "-B", "-c", _GATEWAY_APPLICATION_PROBE,
             str(roots.state_root), str(roots.install_root),
             str(roots.resource_root), str(roots.data_root),
             str(roots.config_root), str(roots.run_root)],
            cwd=str(roots.install_root), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=30, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SetupProductError(
            "GATEWAY_APPLICATION_CONSTRUCTION_FAILED",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"error_type": type(exc).__name__,
                      "probe_stage": "IMPORT_AND_APPLICATION_CONSTRUCTION"},
            exit_code=3) from exc
    if completed.returncode != 0:
        raise SetupProductError(
            "GATEWAY_APPLICATION_CONSTRUCTION_FAILED",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"probe_stage": "IMPORT_AND_APPLICATION_CONSTRUCTION",
                      "probe_returncode": completed.returncode},
            exit_code=3)


def _gateway_startability(roots, *, installation_control_root=None):
    """Import and construct the real Gateway with the artifact interpreter."""
    install = roots.install_root.resolve(strict=False)
    resource = roots.resource_root.resolve(strict=False)
    executing_install = Path(__file__).resolve().parents[2]
    if install != executing_install:
        raise SetupProductError(
            "INSTALL_ROOT_NOT_EXECUTING_CARRIER",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
    from .installation import Installation
    try:
        Installation(installation_control_root).verify_setup_target(roots)
    except Exception as exc:
        raise SetupProductError(
            getattr(exc, "code", "SETUP_APPROVED_INSTALLATION_TARGET_REQUIRED"),
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3) from exc
    gateway = install / "console" / "console_runtime" / "mcp_server.py"
    cli = install / "console" / "emh.py"
    schema = resource / "schema" / "v0.1" / "manifest.json"
    required = (gateway, cli, schema)
    if not all(path.is_file() for path in required):
        raise SetupProductError(
            "PRODUCT_CARRIER_INCOMPLETE",
            "GATEWAY_START_OR_STARTABILITY_FAILED",
            evidence={"missing_count": sum(not path.is_file() for path in required)},
            exit_code=3)

    runtime_manifest_path = install / "runtime-manifest.json"
    artifact_bound = runtime_manifest_path.is_file()
    source_commit = None
    source_tree = None
    if artifact_bound:
        interpreter = install / "python.exe"
        if (resource != install or not interpreter.is_file()
                or _key(interpreter) != _key(sys.executable)):
            raise SetupProductError(
                "ARTIFACT_ROOT_BINDING_INVALID",
                "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
        try:
            manifest = json.loads(runtime_manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SetupProductError(
                "ARTIFACT_MANIFEST_INVALID",
                "GATEWAY_START_OR_STARTABILITY_FAILED",
                evidence={"error_type": type(exc).__name__}, exit_code=3) from exc
        source = manifest.get("source") if isinstance(manifest, dict) else None
        source_commit = source.get("commit") if isinstance(source, dict) else None
        source_tree = source.get("tree") if isinstance(source, dict) else None
        files = manifest.get("files") if isinstance(manifest, dict) else None
        indexed = {
            item.get("path"): item for item in files or []
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        critical = (
            "console/emh.py", "console/console_runtime/setup.py",
            "console/console_runtime/mcp_server.py", "python.exe",
        )
        valid_identity = (
            manifest.get("runtime_manifest_version")
            == "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1"
            and isinstance(source_commit, str)
            and re.fullmatch(r"[0-9a-f]{40}", source_commit)
            and isinstance(source_tree, str)
            and re.fullmatch(r"[0-9a-f]{40}", source_tree)
            and all(
                name in indexed
                and indexed[name].get("sha256")
                == _file_sha256(install.joinpath(*name.split("/")))
                for name in critical)
        )
        dependency_names = {
            item.get("normalized_name") for item in manifest.get("dependencies", [])
            if isinstance(item, dict)
        }
        if not valid_identity or not {"mcp", "uvicorn"}.issubset(dependency_names):
            raise SetupProductError(
                "ARTIFACT_IDENTITY_NOT_VERIFIED",
                "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
        _construct_gateway_with_artifact_python(roots, interpreter)
    else:
        raise SetupProductError(
            "ARTIFACT_RUNTIME_REQUIRED",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)
    return {
        "startability_verified": True,
        "startable_from_artifact": True,
        "interpreter": "ARTIFACT_OWNED",
        "preflight": "IMPORT_AND_APPLICATION_CONSTRUCTION",
        "resident_lifecycle_managed_by_orchestrator": False,
        "source_checkout_required": False,
        "system_python_required": False,
        "source_commit": source_commit,
        "source_tree": source_tree,
    }


def _product_error_from_exception(exc, roots, stage):
    code = getattr(exc, "code", "SETUP_PRODUCT_FAILED")
    current = classify_setup_state(roots)
    evidence = {
        "error_type": type(exc).__name__,
        "observed_state_class": current.get("state_class"),
        "durable_step": stage.get("name"),
        "durable_write_entered": stage.get("durable_write_entered", False),
        "safe_rerun": False,
    }
    ambiguous = (
        code in _DURABLE_POSTCONDITION_CODES
        or (
            stage.get("durable_write_entered") is True
            and (
                isinstance(exc, OSError)
                or code in _REGISTRY_UNAVAILABLE_AFTER_DURABLE_WRITER_CODES
            )
        )
    )
    if ambiguous:
        evidence["cause_reason_code"] = code
        evidence["safe_rerun"] = True
        return SetupProductError(
            "DURABLE_STEP_OUTCOME_REQUIRES_REREAD",
            "DURABLE_STEP_OUTCOME_AMBIGUOUS",
            evidence=evidence)
    return _product_failure(code, evidence=evidence)


def orchestrate_setup_product(
        roots, *, project_id=None, working_dir=None, actor_id, actor_role,
        credential, _before_step=None, _after_step=None, _gateway_probe=None,
        installation_control_root=None, write_admission=None):
    """Compose verified Setup primitives into one bounded EMH Ready product path."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise SetupProductError(
            "ROOT_ARGUMENT_INVALID", "INVALID_INPUT",
            evidence={"durable_write_entered": False,
                      "safe_rerun": False})
    actor_id, actor_role = _prevalidate_product_actor(
        actor_id=actor_id, actor_role=actor_role, credential=credential)
    if write_admission is not None:
        from .installation import artifacts, _identifier
        if (not installation_control_root or not isinstance(write_admission, dict)
                or set(write_admission) != {"operation_id", "expected_control_sha256"}
                or not _identifier(write_admission["operation_id"])
                or not artifacts.valid_digest(write_admission["expected_control_sha256"])):
            raise SetupProductError("SETUP_WRITE_OPERATION_BINDING_REQUIRED", "INVALID_INPUT")
    resolved_project, resolution_method = _resolve_product_project(
        roots, project_id=project_id, working_dir=working_dir)
    inspected = classify_setup_state(roots)
    state_before = inspected["state_class"]
    if inspected["status"] != "OK":
        code = (inspected.get("reason_codes") or [state_before])[0]
        raise SetupProductError(
            code, _PRODUCT_FAILURE_CLASS.get(
                state_before, _PRODUCT_FAILURE_CLASS.get(code, "INVALID_INPUT")),
            evidence={"state_class": state_before,
                      "durable_write_entered": False,
                      "safe_rerun": False})
    action = {
        "ABSENT": "INITIALIZE",
        "EMPTY": "INITIALIZE",
        "RECOGNIZED_PARTIAL_EMH": "BOUNDED_RESUME",
        "RECOGNIZED_COMPLETE_EMH": "VERIFY_AND_NO_OP",
    }.get(state_before)
    if action is None:
        raise SetupProductError(
            "SETUP_STATE_ACTION_UNAVAILABLE",
            "PARTIAL_STATE_UNSAFE_TO_RESUME",
            evidence={"state_class": state_before})

    gateway = (_gateway_probe(roots) if _gateway_probe is not None else
               _gateway_startability(roots, installation_control_root=installation_control_root))
    if gateway.get("startability_verified") is not True:
        raise SetupProductError(
            "GATEWAY_STARTABILITY_NOT_VERIFIED",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)

    stage = {"name": "PREWRITE_VALIDATION", "durable_write_entered": False}

    def before_step(name):
        stage.update(name=name, durable_write_entered=False)
        if _before_step is not None:
            _before_step(name)

    def enter_durable_step(name):
        stage.update(name=name, durable_write_entered=True)

    def after_step(name):
        if _after_step is not None:
            _after_step(name)

    try:
        genesis = initialize_setup_state(
            roots, project_id=resolved_project, actor_id=actor_id,
            actor_role=actor_role, credential=credential,
            _before_step=before_step, _after_step=after_step,
            _enter_durable_step=enter_durable_step)
    except (StateGenesisError, ProjectRegistryError, ActorRegistryError,
            ActorProjectBindingError, OSError, TypeError, ValueError) as exc:
        current = classify_setup_state(roots)
        if (isinstance(exc, (ProjectRegistryError, ActorRegistryError,
                            ActorProjectBindingError))
                and current.get("state_class") == "RECOGNIZED_COMPLETE_EMH"):
            try:
                genesis = initialize_setup_state(
                    roots, project_id=resolved_project, actor_id=actor_id,
                    actor_role=actor_role, credential=credential)
            except (StateGenesisError, ProjectRegistryError, ActorRegistryError,
                    ActorProjectBindingError, OSError, TypeError, ValueError) as retry:
                raise _product_error_from_exception(retry, roots, stage) from retry
        else:
            raise _product_error_from_exception(exc, roots, stage) from exc

    final = classify_setup_state(roots)
    if final.get("state_class") != "RECOGNIZED_COMPLETE_EMH":
        raise SetupProductError(
            "FINAL_STATE_NOT_COMPLETE", "PARTIAL_STATE_UNSAFE_TO_RESUME",
            evidence={"state_class": final.get("state_class")})
    if genesis.get("health_safe") is not True:
        raise SetupProductError("HEALTH_NOT_READY", "HEALTH_NOT_READY", exit_code=3)
    if genesis.get("bootstrap_status") != "ENGINEERING_CONTEXT_READY":
        raise SetupProductError(
            "BOOTSTRAP_NOT_READY", "BOOTSTRAP_NOT_READY", exit_code=3)
    write_result = None
    if write_admission is not None:
        from .installation import Installation, InstallationError, _setup_roots
        manager = Installation(installation_control_root, scheduler=object())
        try:
            record = manager.read()
            if not record or not record.get("current") or _setup_roots(record["current"]) != roots:
                raise InstallationError("SETUP_WRITE_ROOT_BINDING_MISMATCH")
            write_result = manager.initialize_setup_writes(
                project_id=resolved_project, **write_admission)
        except InstallationError as exc:
            raise SetupProductError(exc.code, "WRITE_ADMISSION_NOT_ESTABLISHED",
                evidence={"setup_complete": True, "write_effect_requires_readback": True}) from exc
    return {
        **({"write_admission": write_result} if write_result is not None else {}),
        "schema_version": PRODUCT_SCHEMA_VERSION,
        "setup_status": "OK",
        "result": "EMH_READY",
        "state_before": state_before,
        "state_class": final["state_class"],
        "action": action,
        "project_id": resolved_project,
        "project_resolution": resolution_method,
        "actor_id": actor_id,
        "project_ready": True,
        "actor_ready": True,
        "actor_project_binding_ready": True,
        "health": "OK",
        "bootstrap": "ENGINEERING_CONTEXT_READY",
        "gateway": gateway,
        "credential_delivery": (
            "NOT_REISSUED" if state_before == "RECOGNIZED_COMPLETE_EMH"
            else genesis.get("credential_delivery")),
        "authority_changed": genesis.get("authority_changed"),
        "runtime_materialization_changed": bool(
            genesis.get("changed") and not genesis.get("authority_changed")),
        "canonical_revision": genesis.get("canonical_revision"),
        "auth3_required": False,
        "trae_integration_started": False,
        "cross_registry_transactionality_claimed": False,
    }
