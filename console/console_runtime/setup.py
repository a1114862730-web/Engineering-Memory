"""Pure read-only Setup root routing and state classification."""
from __future__ import annotations

import json
import os
from pathlib import Path
from datetime import datetime, timezone

from runtime.checkpoint import CheckpointStore
from runtime.engine import JournalEngine
from runtime.ids import new_event_id, ulid
from runtime.journal import JournalStore
from runtime.fts5_discovery import Fts5DiscoveryIndex
from runtime.readmodel_builder import ReadModelBuilder
from runtime.sqlite_projection import SQLiteProjection

from .actor_project_bindings import BINDING_FILENAME, BINDING_REGISTRY_VERSION
from .actor_project_bindings import ActorProjectBindings
from .actor_registry import (
    AGENT_REGISTRY_VERSION, REGISTRY_FILENAME as ACTOR_REGISTRY,
    ActorRegistry, ActorRegistryError, normalize_actor_id,
)
from .paths import ResolvedEmhRoots
from .projects import (
    PROJECT_REGISTRY_VERSION, REGISTRY_FILENAME as PROJECT_REGISTRY,
    ProjectRegistry, ProjectRegistryError,
)
from .transport_principal_bindings import (
    BINDING_FILENAME as TRANSPORT_BINDING_REGISTRY,
    BINDING_STORE_VERSION as TRANSPORT_BINDING_STORE_VERSION,
)


SCHEMA_VERSION = "EMH_SETUP_STATE_CLASSIFICATION_V1"
GENESIS_SCHEMA_VERSION = "EMH_STATE_GENESIS_V1"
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
    if not safe or bootstrap.get("status") != ENGINEERING_CONTEXT_READY:
        raise StateGenesisError(
            "STATE_GENESIS_ACCEPTANCE_NOT_READY",
            "synthetic state health or bootstrap is not ready")
    return {
        "health_safe": True,
        "bootstrap_status": bootstrap["status"],
        "canonical_revision": bootstrap.get("canonical_revision"),
    }


def initialize_setup_state(roots, *, project_id, actor_id, actor_role,
                           credential, _before_step=None, _after_step=None):
    """Build or monotonically resume one explicitly routed empty EMH state."""
    if not isinstance(roots, ResolvedEmhRoots):
        raise TypeError("roots must be ResolvedEmhRoots")
    if not isinstance(project_id, str) or not project_id.startswith("project:"):
        raise StateGenesisError("INVALID_PROJECT_ID", "project_id is required")
    actor_id = normalize_actor_id(actor_id)
    if not isinstance(actor_role, str) or not actor_role.strip() \
            or len(actor_role.strip()) > 64:
        raise StateGenesisError("INVALID_ACTOR_ROLE", "actor_role is required")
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
            "actor_role": actor_role.strip(),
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
    ProjectRegistry(
        roots.config_root,
        lock_root=roots.lock_path("project-registry")).register(project_id)
    completed.append("PROJECT_REGISTRY")
    if _after_step is not None:
        _after_step("project_registry")

    prepare("actor_registry")
    ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry")).provision_owner_credential(
            actor_id, credential)
    completed.append("ACTOR_REGISTRY_VERIFIER")
    if _after_step is not None:
        _after_step("actor_registry")

    prepare("actor_project_binding")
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
        "actor_role": actor_role.strip(),
        "credential_delivery": "COMPLETED_REDACTED",
        "canonical_revision": canonical_revision,
        "changed": True,
        "authority_changed": True,
        "completed_steps": completed,
        **acceptance,
    }
