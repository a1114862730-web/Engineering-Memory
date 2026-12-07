"""One per-user installation selection and recoverable ownership transfer.

This is an on-demand Setup/Distribution control plane, not a resident or business
registry. Its record owns desired configuration and pending intent only. Task,
process and listener observations are never committed as a second RUNNING truth.
"""
from contextlib import contextmanager, ExitStack, nullcontext
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache, wraps
import argparse
import ast
import copy
import errno
import hashlib
import json
import os
import math
from pathlib import Path
import sys
import tempfile
import time
import uuid
import threading

from runtime.writer_lock import WriterLock, WriterAlreadyActiveError
from . import artifact_verification as artifacts
from . import generation_convergence as generations
from . import projects
from . import selected_artifact_recovery as recovery
from . import rollout_finalization as finalization
from . import rollout_handoff as handoff
from . import restart_policy as restart
from . import committed_upgrade as upgrade
from . import upgrade_successor as successor
from . import unbound_first_request as correction
from . import windows_installation as windows
from . import writer_cohort as writers
from .distribution import DistributionRoots, standard_discovery_locator_path


VERSION = "EMH_INSTALLATION_SELECTION_V1"
VERSION_V2 = "EMH_INSTALLATION_SELECTION_V2"
ROOT_RELOCATION_DRAIN_WRITER_VERSION = "EMH_ROOT_RELOCATION_DRAIN_V1"
VERSION_V3 = "EMH_INSTALLATION_SELECTION_V3"
SELECTED_ARTIFACT_RECOVERY_KIND = "SELECTED_ARTIFACT_EXTRA_CLOSURE_RECOVERY_V1"
GENERAL_GENERATION_ROLLBACK_LIFECYCLE_NOT_ENABLED = \
    "GENERAL_GENERATION_ROLLBACK_LIFECYCLE_NOT_ENABLED"
V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED = \
    "V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED"
W2_ACCEPTED_CONTROL_VERSION = "EMH_P6_B1_ACCEPTED_CONTROL_V1"
ACCEPTED_ROLLBACK_RETENTION_ROLE = "ACCEPTED_ROLLBACK_TARGET"
V3_GUARD_MODES = frozenset(("WRITE_BLOCKED", "RECOVERY_REQUIRED", "V3_WRITABLE"))
WRITE_MODES = frozenset(("V2_WRITABLE", "WRITE_BLOCKED", "LEGACY_ACTIVE", "RECOVERY_REQUIRED"))
RECORD = "selection.json"
#: Module-private capability: possession of THIS exact object is the only thing
#: that authorizes persisting the authoritative control record.  Compared with
#: `is`, never `==`.
_CONTROL_RECORD_WRITE_CAPABILITY = object()
#: Execution-context marker holding the LOCK OBJECT this context owns, or None.
#: `Installation.locked()` sets it on entry and clears it on exit, so `save()`
#: can require a still-held lock bound to the exact control root.
#:
#: A boolean would be an activity proxy, not ownership -- it would keep saying
#: "yes" after the lease expired (a replayed `contextvars.copy_context()`) and it
#: would say "yes" for a lock taken on a DIFFERENT root.  Binding the object and
#: re-checking `lock.held` plus the root path key closes both.
_CONTROL_LOCK_OWNED = ContextVar("emh_control_lock_owned", default=None)
_CONTROL_ROOT_LOCKS = ContextVar("emh_control_root_locks", default=())
_RESIDENT_CONTROL_ROOT = ContextVar("emh_resident_control_root", default=None)
_STANDALONE_WRITE_LEASE = ContextVar("emh_standalone_write_lease", default=None)
_daily_reader_slot = threading.BoundedSemaphore(1)


class _StandaloneWriteLease:
    """Mutable per-request lease shared across any copied ContextVar snapshots.

    Revoking `active` on scope exit invalidates every `contextvars.copy_context()`
    copy simultaneously, mirroring `_CONTROL_LOCK_OWNED`'s `lock.held` invariant.
    """
    __slots__ = ("roots", "authority", "candidate_store_path", "runtime_root", "active")

    def __init__(self, roots, authority, *, runtime_root=None):
        self.roots = roots
        self.authority = authority
        self.candidate_store_path = os.path.abspath(roots.candidate_store_path)
        self.runtime_root = runtime_root
        self.active = True

    def close(self):
        self.active = False


@contextmanager
def standalone_candidate_write_scope(roots, authority, *, runtime_root=None):
    """Narrow process-local lease for one verified standalone local receipt write.

    Never relaxes managed production guards: `_candidate_role_context` re-verifies
    live Owner authority, directory identities, owner ACLs, and disjointness from
    any managed production root before admitting the exact candidate_store_path.
    """
    lease = _StandaloneWriteLease(roots, authority, runtime_root=runtime_root)
    token = _STANDALONE_WRITE_LEASE.set(lease)
    try:
        yield
    finally:
        lease.close()
        _STANDALONE_WRITE_LEASE.reset(token)


@contextmanager
def resident_control_root(root):
    """Carry a managed call's root locator; this grants no write capability."""
    token = _RESIDENT_CONTROL_ROOT.set(root)
    try:
        yield
    finally:
        _RESIDENT_CONTROL_ROOT.reset(token)


def _explicit_control_root():
    bound = _RESIDENT_CONTROL_ROOT.get()
    return bound if bound is not None else os.environ.get("EMH_CONTROL_ROOT")


_SELECTED_CLI_MIGRATION_READ_ONLY = ContextVar(
    "emh_selected_cli_migration_read_only", default=False)
RUNTIME_RECORD = "incarnation.json"
TASK = "EMH-MCP-Gateway"
CONSOLE_TASK = "EMH-Console-Selected"
TUNNEL_TASK = "EMH-MCP-Tunnel-Selected"
RETIRED_ABSENCE_ALLOWED_LEGACY_TASKS = frozenset(("EMH-MCP-Tunnel",))
TUNNEL_RUNTIME_ATTESTATION = "tunnel-generation.json"
RUNTIME_RECORD_V2 = "controller-child.json"
LAUNCH_INTENT = "launch-intent.json"
ROLLOUT_STAGES = frozenset(("guard_prepared", "writers_suppressed", "writer_suppression_pending", "cold_pending_reboot",
    "cold_recovered", "controller_task_migrated", "activation_pending", "waiting_g3",
    "first_write_admission_open", "first_write_attempt_bound", "first_write_resolved",
    "containment", "rollback_pre_write", "rollback_post_write", "rollback_prepared",
    "legacy_ready"))
MIGRATION_INTENT_SCHEMA = "V2_TO_V3_MIGRATION_INTENT_V1"
MIGRATION_INTENT_KEYS = frozenset((
    "schema", "operation_id", "source_control_sha256", "source_format", "target_format",
    "selection_identity", "installation_identity"))
MIGRATION_SELECTION_KEYS = frozenset((
    "current_selection_id", "controller_selection_id", "current_artifact_sha256",
    "controller_artifact_sha256"))
MIGRATION_INSTALLATION_KEYS = frozenset(("control_root", "owner_sid"))
# The only pre-V2 carrier whose public writer the rollback gate must reproduce.
EXACT_LEGACY_COMMIT = "b9c7e7af4f897c4753c4594625639e8a400c33a7"
# Owner ruling (Model D): OLD_B is NOT a production rollback target.  This is a
# structural product fact, not a missing-evidence state: OLD_B carries none of
# the seven current generation capabilities and its rollback gate is a
# fail-closed placeholder.  The semantic state below is therefore terminal for
# OLD_B and MUST NOT be restated as "not yet proven".
OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET = "OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET"
_OLD_B_RETAINED_ROLES = ("forensic reference", "historical compatibility evidence",
                         "isolated diagnostic target where explicitly safe")
OLD_B_ROLLBACK_POLICY = {
    "OLD_B": {
        "commit": EXACT_LEGACY_COMMIT,
        "production_target": False,
        "reason": OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET,
        "retained_roles": list(_OLD_B_RETAINED_ROLES),
        "forbidden_role": "production rollback generation",
    },
}
# The identity check and the stated policy must never drift apart: a rollback
# request is denied by binding this exact commit, so the policy statement has to
# name that same commit.
if OLD_B_ROLLBACK_POLICY["OLD_B"]["commit"] != EXACT_LEGACY_COMMIT:  # pragma: no cover
    raise RuntimeError("OLD_B_ROLLBACK_POLICY_IDENTITY_DRIFT")
_ATTEMPT = ContextVar("emh_gateway_first_write_attempt", default=None)
_GATEWAY_REQUEST_IDENTITY = ContextVar("emh_gateway_request_identity", default=None)
# Request provenance only; this marker cannot supply a native lifetime lease.
_GATEWAY_LIFETIME_ORIGIN = ContextVar("emh_gateway_lifetime_origin", default=None)


def old_b_rollback_policy():
    """Product-level statement of what OLD_B may and may not be used for."""
    return copy.deepcopy(OLD_B_ROLLBACK_POLICY)


def _validate_generation_artifact_binding(value, code):
    if (not isinstance(value, dict) or set(value) != {
            "archive_sha256", "manifest_sha256", "generation_id",
            "retained_archive_locator", "materialized_install_root"}
            or any(not artifacts.valid_digest(value[key]) for key in (
                "archive_sha256", "manifest_sha256", "generation_id"))
            or not isinstance(value["retained_archive_locator"], str)
            or not Path(value["retained_archive_locator"]).is_absolute()
            or not isinstance(value["materialized_install_root"], str)
            or not Path(value["materialized_install_root"]).is_absolute()):
        raise InstallationError(code)


def accepted_baseline_sha256(value):
    """Seal an accepted-baseline record without consulting checkout state."""
    try:
        return generations.contract_sha256(value)
    except generations.GenerationConvergenceError as exc:
        raise InstallationError(exc.code) from exc


def validate_accepted_baseline(value):
    required = {
        "generation_id", "source", "artifact", "controller_artifact",
        "application_artifact", "host_contract", "host_contract_sha256",
        "selection_id", "accepted_operation_id", "accepted_control_revision",
        "accepted_control_sha256", "state_compatibility",
        "restart_acceptance", "retention",
    }
    if (not isinstance(value, dict) or set(value) != required
            or not artifacts.valid_digest(value.get("generation_id"))
            or not _identifier(value.get("selection_id"))
            or not _identifier(value.get("accepted_operation_id"))
            or type(value.get("accepted_control_revision")) is not int
            or value["accepted_control_revision"] < 1
            or not artifacts.valid_digest(value.get("accepted_control_sha256"))
            or not artifacts.valid_digest(value.get("host_contract_sha256"))
            or value.get("restart_acceptance") != "PASS"):
        raise InstallationError("ACCEPTED_BASELINE_INVALID")
    source = value["source"]
    artifact = value["artifact"]
    retention = value["retention"]
    if (not isinstance(source, dict) or set(source) != {
            "repository", "commit", "tree"}
            or source["repository"] != "Engineering-Memory"
            or not isinstance(source["commit"], str) or len(source["commit"]) != 40
            or not isinstance(source["tree"], str) or len(source["tree"]) != 40
            or not isinstance(artifact, dict) or set(artifact) != {
                "archive_sha256", "manifest_sha256", "retained_archive_locator",
                "materialized_install_root"}
            or not artifacts.valid_digest(artifact.get("archive_sha256"))
            or not artifacts.valid_digest(artifact.get("manifest_sha256"))
            or not isinstance(artifact.get("retained_archive_locator"), str)
            or not Path(artifact["retained_archive_locator"]).is_absolute()
            or not isinstance(artifact.get("materialized_install_root"), str)
            or not Path(artifact["materialized_install_root"]).is_absolute()
            or not isinstance(retention, dict) or set(retention) != {
                "lease_id", "role", "deletion_forbidden"}
            or not _identifier(retention.get("lease_id"))
            or retention.get("role") != ACCEPTED_ROLLBACK_RETENTION_ROLE
            or retention.get("deletion_forbidden") is not True):
        raise InstallationError("ACCEPTED_BASELINE_INVALID")
    _validate_generation_artifact_binding(
        value["controller_artifact"], "CONTROLLER_GENERATION_BINDING_INVALID")
    _validate_generation_artifact_binding(
        value["application_artifact"], "APPLICATION_GENERATION_BINDING_INVALID")
    if (value["controller_artifact"]["generation_id"] != value["generation_id"]
            or value["application_artifact"]["generation_id"] != value["generation_id"]):
        raise InstallationError("CONTROLLER_APPLICATION_GENERATION_MISMATCH")
    if (value["application_artifact"]["archive_sha256"] != artifact["archive_sha256"]
            or value["application_artifact"]["manifest_sha256"] != artifact["manifest_sha256"]
            or value["application_artifact"]["retained_archive_locator"]
            != artifact["retained_archive_locator"]
            or value["application_artifact"]["materialized_install_root"]
            != artifact["materialized_install_root"]):
        raise InstallationError("APPLICATION_ARTIFACT_BINDING_MISMATCH")
    try:
        host = generations.validate_host_contract(value["host_contract"])
        generations.validate_state_compatibility(value["state_compatibility"])
    except generations.GenerationConvergenceError as exc:
        raise InstallationError(exc.code) from exc
    host_artifact = host["artifact_contract"]
    if (generations.contract_sha256(host) != value["host_contract_sha256"]
            or host["generation_id"] != value["generation_id"]
            or host["selected_manifest_sha256"] != artifact["manifest_sha256"]
            or host["controller_artifact"] != {
                key: value["controller_artifact"][key]
                for key in ("archive_sha256", "manifest_sha256")}
            or host_artifact["contract_version"] != generations.ARTIFACT_CONTRACT_VERSION
            or host_artifact["source"] != source
            or host_artifact["state_compatibility"] != value["state_compatibility"]):
        raise InstallationError("ACCEPTED_BASELINE_BINDING_MISMATCH")
    return value


def validate_generation_state_v3(record):
    """Validate the side-effect-free generation lifecycle state foundation."""
    required = {"version", "current_generation", "accepted_baseline",
                "rollback_target", "pending", "guard"}
    if (not isinstance(record, dict) or set(record) != required
            or record.get("version") != VERSION_V3):
        raise InstallationError("GENERATION_BASELINE_V3_REQUIRED")
    current = record["current_generation"]
    if (not isinstance(current, dict) or set(current) != {
            "installed_generation_id", "active_generation_id"}
            or any(value is not None and not artifacts.valid_digest(value)
                   for value in current.values())):
        raise InstallationError("CURRENT_GENERATION_INVALID")
    baseline = record["accepted_baseline"]
    target = record["rollback_target"]
    if baseline is None or target is None:
        raise InstallationError("ACCEPTED_BASELINE_REQUIRED")
    validate_accepted_baseline(baseline)
    if (not isinstance(target, dict) or set(target) != {
            "accepted_baseline_sha256", "generation_id"}
            or not artifacts.valid_digest(target.get("accepted_baseline_sha256"))
            or target.get("generation_id") != baseline["generation_id"]
            or target["accepted_baseline_sha256"] != accepted_baseline_sha256(baseline)):
        raise InstallationError("ROLLBACK_TARGET_BINDING_INVALID")
    pending = record["pending"]
    if pending is not None and (
            not isinstance(pending, dict) or set(pending) != {
                "operation_id", "from_generation_id", "to_generation_id",
                "rollback_target_generation_id", "prepared_binding_sha256",
                "current_stage"}
            or not _identifier(pending.get("operation_id"))
            or any(not artifacts.valid_digest(pending.get(key)) for key in (
                "from_generation_id", "to_generation_id",
                "rollback_target_generation_id", "prepared_binding_sha256"))
            or pending.get("rollback_target_generation_id") != baseline["generation_id"]
            or not isinstance(pending.get("current_stage"), str)
            or not pending["current_stage"]):
        raise InstallationError("GENERATION_PENDING_INVALID")
    guard = record["guard"]
    if (not isinstance(guard, dict) or set(guard) != {
            "mode", "revision", "generation", "operation"}
            or guard.get("mode") not in V3_GUARD_MODES
            or type(guard.get("revision")) is not int or guard["revision"] < 1
            or guard.get("generation") != current["active_generation_id"]
            or (guard.get("operation") is not None
                and not _identifier(guard["operation"]))
            or (pending is None) != (guard.get("operation") is None)
            or pending is not None
            and guard["operation"] != pending["operation_id"]):
        raise InstallationError("GENERATION_GUARD_INVALID")
    return record


def resolve_generation_rollback_target(record, *, expected_generation_id=None):
    """Resolve only the sealed accepted target; caller labels carry no authority."""
    validate_generation_state_v3(record)
    baseline = record["accepted_baseline"]
    if baseline["source"]["commit"] == EXACT_LEGACY_COMMIT:
        raise InstallationError(OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET)
    if (expected_generation_id is not None
            and expected_generation_id != baseline["generation_id"]):
        raise InstallationError("CALLER_GENERATION_OVERRIDE_DENIED")
    return copy.deepcopy(baseline)


def validate_static_rollback_target(record, *, expected_generation_id=None):
    """Pure read verifier. It never authorizes or performs lifecycle mutation."""
    baseline = resolve_generation_rollback_target(
        record, expected_generation_id=expected_generation_id)
    expected_contract = baseline["host_contract"]["artifact_contract"]
    for role in ("controller_artifact", "application_artifact"):
        binding = baseline[role]
        archive = Path(binding["retained_archive_locator"])
        root = Path(binding["materialized_install_root"])
        try:
            archive_manifest = artifacts.verify_archive(
                archive, archive_sha256=binding["archive_sha256"],
                manifest_sha256=binding["manifest_sha256"],
                require_application_identity=True)
            directory_manifest = artifacts.verify_directory(
                root, manifest_sha256=binding["manifest_sha256"],
                require_application_identity=True)
            contract = artifacts.verify_generation_contract(
                directory_manifest, lambda name: (root / name).read_bytes(),
                require_v2=True)
        except artifacts.ArtifactVerificationError as exc:
            raise InstallationError(exc.code) from exc
        except OSError as exc:
            raise InstallationError("RETAINED_ARTIFACT_UNAVAILABLE") from exc
        if archive_manifest != directory_manifest:
            raise InstallationError("ARCHIVE_MATERIALIZED_MANIFEST_MISMATCH")
        if (contract != expected_contract
                or contract["generation_id"] != baseline["generation_id"]
                or contract["source"] != baseline["source"]
                or contract["state_compatibility"] != baseline["state_compatibility"]):
            raise InstallationError("STATIC_ROLLBACK_GENERATION_MISMATCH")
    return {
        "status": "STATIC_ROLLBACK_TARGET_VALID",
        "generation_id": baseline["generation_id"],
        "accepted_baseline_sha256": record["rollback_target"][
            "accepted_baseline_sha256"],
        "production_lifecycle_enabled": False,
    }


def _execution_identity():
    import asyncio
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return (os.getpid(), threading.get_ident(), id(task) if task else None)


def bounded_timeout(env_name, default, *, minimum, maximum):
    """Parse an optional bounded timeout override from the environment.

    Invalid, non-finite, or empty values fall back to `default`; numeric values
    are strictly clamped into `[minimum, maximum]` so misconfiguration can never
    disable a deadline or create an unbounded hang.
    """
    raw = os.environ.get(env_name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        value = float(str(raw).strip())
    except ValueError:
        return float(default)
    if not math.isfinite(value):
        return float(default)
    return float(min(max(value, float(minimum)), float(maximum)))


def progressive_poll_sleep(started, deadline, *, fast_step=0.1, medium_step=0.25, slow_step=0.5):
    """Sleep with progressive backoff bounded by `deadline`.

    Keeps short waits and fast readiness transitions responsive (`0.1s` ticks
    for the first 2 seconds) while reducing CPU/COM/file-lock contention during
    multi-second process startup windows.
    """
    now = time.monotonic()
    remaining = deadline - now
    if remaining <= 0:
        return
    elapsed = now - started
    if elapsed < 2.0:
        step = fast_step
    elif elapsed < 10.0:
        step = medium_step
    else:
        step = slow_step
    time.sleep(min(step, remaining))


def gateway_request_boundary(function):
    """A fresh request cannot inherit a permit, including nested submits."""
    @wraps(function)
    def bounded(*args, **kwargs):
        token = _ATTEMPT.set(None)
        request_token = _GATEWAY_REQUEST_IDENTITY.set(None)
        lifetime_token = _GATEWAY_LIFETIME_ORIGIN.set((_execution_identity(), None, None))
        try:
            # Observation only: the original schema still owns rejection and
            # the Gateway audit/attempt scope still owns every write grant.
            from .receipt_schema import normalize_receipt
            from runtime.jcs import canonical_json
            try:
                receipt, _ = normalize_receipt(args[1] if len(args) > 1 else kwargs.get("raw_receipt"))
                _GATEWAY_REQUEST_IDENTITY.set((_execution_identity(), receipt["receipt_id"],
                    hashlib.sha256(canonical_json(receipt).encode("utf-8")).hexdigest()))
            except (TypeError, ValueError):
                pass
            return function(*args, **kwargs)
        finally:
            try:
                _GATEWAY_LIFETIME_ORIGIN.reset(lifetime_token)
            finally:
                _GATEWAY_REQUEST_IDENTITY.reset(request_token)
                _ATTEMPT.reset(token)
    return bounded


def store_token(path):
    """Exact physical store token bound by durable permits and prepared bindings.

    The first-write permit and the rollback prepared binding bind this same shape,
    so both are checked by one closed validator (`_validate_store_token`).
    """
    from .candidate_store_maintenance import observe_store
    observed = observe_store(path, include_position=True)
    second_digest = artifacts.digest_file(path)
    current = os.stat(path)
    if (second_digest != observed["sha256"]
            or [current.st_dev, current.st_ino] != observed["file_identity"]
            or current.st_size != observed["size"] or current.st_mtime_ns != observed["mtime_ns"]):
        raise InstallationError("STORE_OBSERVATION_CHANGED")
    if observed["physical_class"] in ("CORRUPT", "PARTIAL_TAIL", "LEGACY_NONCANONICAL_FINAL_ROW"):
        raise InstallationError("FIRST_WRITE_STORE_NOT_VALID")
    return {"store_file_identity": observed["file_identity"], "sha256": observed["sha256"],
        "bytes": observed["size"], "rows": observed["rows"], "physical_class": observed["physical_class"],
        "last_sequence": observed["last_sequence"], "last_record_digest": observed["last_record_digest"]}


first_write_token = store_token


def _validate_store_token(value, code):
    if (not isinstance(value, dict)
            or set(value) != {"store_file_identity", "sha256", "bytes", "rows", "physical_class",
                              "last_sequence", "last_record_digest"}
            or not artifacts.valid_digest(value["sha256"])
            or not isinstance(value["store_file_identity"], list) or len(value["store_file_identity"]) != 2
            or any(type(value[key]) is not int or value[key] < 0
                   for key in ("bytes", "rows", "last_sequence"))
            or value["physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
            or value["last_record_digest"] is not None and not artifacts.valid_digest(value["last_record_digest"])):
        raise InstallationError(code)


def validate_rollback_prepared(value, pending):
    """Prepared-only rollback binding: the exact logical/legacy store the gate PASSed.

    Presence of this binding is what separates "flatten verified, old binary NOT
    started" from "apply bound, effect unknown". Activation revalidates it.
    """
    if (not isinstance(value, dict)
            or set(value) != {"operation_id", "store_token", "flatten_source_sha256", "real_old_gate"}
            or value["operation_id"] != pending["id"]
            or value["real_old_gate"] != "PASS"
            or not artifacts.valid_digest(value["flatten_source_sha256"])):
        raise InstallationError("ROLLBACK_PREPARED_BINDING_INVALID")
    _validate_store_token(value["store_token"], "ROLLBACK_PREPARED_TOKEN_INVALID")


def first_write_request_gate(path):
    """Reject a later Gateway request before its replay path can do any work."""
    root = Path(_explicit_control_root() or default_control_root())
    if not root.exists():
        return
    with windows.path_guard(root):
        record = Installation(root, scheduler=object()).read()
    if record and ("migration" in record or "root_relocation" in record):
        selected_path = record["guard"]["production"]["path"]
        if (windows.path_key(path) == windows.path_key(selected_path)
                or windows.same_file_identity(path, selected_path) is True):
            require_no_migration_intent(record)
    if (not record or record["version"] != VERSION_V2
            or windows.path_key(path) != windows.path_key(record["guard"]["production"]["path"])):
        return
    pending = record["pending"]
    if pending and pending["kind"] == SETUP_FORWARD_KIND:
        raise InstallationError("PRODUCTION_WRITE_BLOCKED")
    if upgrade.own_pending(record):
        upgrade.request_gate(record)
        if (record.get("root_relocation") or {}).get("state") == "ACTIVE":
            identity = _GATEWAY_REQUEST_IDENTITY.get()
            expected = record["upgrade"]["card"]["first_request"]
            if (identity is None or identity[0] != _execution_identity()
                    or {"receipt_id": identity[1], "request_fingerprint": identity[2]} != expected):
                raise InstallationError("UPGRADE_FIRST_REQUEST_CHANGED")
        return
    if pending and pending["kind"] == "rollout":
        permit = pending["retirement"].get("first_write")
        if permit and permit["bound_attempt_id"]:
            raise InstallationError("FIRST_WRITE_ATTEMPT_ALREADY_BOUND")
        if pending["stage"] != "first_write_admission_open":
            raise InstallationError("PRODUCTION_WRITE_BLOCKED")


def validate_rollout(pending):
    if (set(pending) != {"id", "kind", "stage", "before", "target", "retirement"}
            or not _identifier(pending["id"]) or pending["stage"] not in ROLLOUT_STAGES):
        raise InstallationError("CONTROL_ROLLOUT_INVALID")
    validate_selection(pending["before"])
    validate_selection(pending["target"])
    details = pending["retirement"]
    if not isinstance(details, dict) or set(details) - {
            "boot_before", "boot_after", "source_root", "task_before", "task_target",
            "suppressed", "first_write", "legacy_runtime", "execution_card", "old_artifact",
            "rollback_prepared", "writer_cohort", "tunnel"}:
        raise InstallationError("CONTROL_ROLLOUT_INVALID")
    if "writer_cohort" in details:
        try:
            state = details["writer_cohort"]
            writers.validate_state(state, state.get("binding"))
            if pending["stage"] in {"guard_prepared", "writer_suppression_pending", "cold_pending_reboot"}:
                if state["binding"]["rollout"] != _writer_binding(pending):
                    raise ValueError("WRITER_OPERATION_BINDING_CHANGED")
            if state["binding"]["rollout"]["operation_id"] != pending["id"]:
                raise ValueError("WRITER_OPERATION_BINDING_CHANGED")
        except (ValueError, KeyError, TypeError) as exc:
            raise InstallationError(str(exc)) from exc
    if pending["stage"] == "writer_suppression_pending" and "writer_cohort" not in details:
        raise InstallationError("WRITER_INTENT_REQUIRED")
    if "tunnel" in details:
        tunnel = details["tunnel"]
        if (not isinstance(tunnel, dict) or set(tunnel) != {
                "profile", "runtime_key_file", "actor_credential_target",
                "run_dir", "external_dependency_root", "expected_generation",
                "external_dependencies", "bundled_cloudflared"}
                or any(not isinstance(tunnel[key], str) or not tunnel[key]
                        for key in ("profile", "runtime_key_file",
                                    "actor_credential_target", "run_dir",
                                    "external_dependency_root",
                                    "expected_generation"))
                or any(not Path(tunnel[key]).is_absolute()
                        for key in ("runtime_key_file", "run_dir",
                                    "external_dependency_root"))):
            raise InstallationError("TUNNEL_GENERATION_CONTRACT_INVALID")
        try:
            generations.validate_external_dependencies(
                tunnel["external_dependencies"])
            generations.validate_bundled_cloudflared(
                tunnel["bundled_cloudflared"])
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(exc.code) from exc
    permit = details.get("first_write")
    if permit is not None:
        if (not isinstance(permit, dict) or set(permit) != {"rollout_operation_id",
                "expected_request_fingerprint", "bound_attempt_id", "receipt_id", "before_store_token"}
                or permit["rollout_operation_id"] != pending["id"]
                or not artifacts.valid_digest(permit["expected_request_fingerprint"])
                or not isinstance(permit["before_store_token"], dict)
                or permit["bound_attempt_id"] is not None and not isinstance(permit["bound_attempt_id"], str)):
            raise InstallationError("FIRST_WRITE_PERMIT_INVALID")
        _validate_store_token(permit["before_store_token"], "FIRST_WRITE_BEFORE_TOKEN_INVALID")
    if pending["stage"].startswith("first_write_") and permit is None:
        raise InstallationError("FIRST_WRITE_PERMIT_REQUIRED")
    if pending["stage"] == "first_write_attempt_bound" and not permit["bound_attempt_id"]:
        raise InstallationError("FIRST_WRITE_ATTEMPT_REQUIRED")
    prepared = details.get("rollback_prepared")
    if prepared is not None:
        validate_rollback_prepared(prepared, pending)
    if pending["stage"] == "rollback_prepared" and prepared is None:
        # The prepared stage never exists without the binding it advertises.
        raise InstallationError("ROLLBACK_PREPARED_BINDING_REQUIRED")


def _capture_gateway_lifetime(manager):
    """Record this request's entered scope, never create or grant a lease."""
    origin = _GATEWAY_LIFETIME_ORIGIN.get()
    if origin is None or origin[0] != _execution_identity():
        raise InstallationError("ROLLOUT_COMPLETION_SCOPE_REQUIRED")
    finalization.require_lease(manager)
    lease = finalization._LEASE.get()
    _GATEWAY_LIFETIME_ORIGIN.set(
        (_execution_identity(), windows.path_key(manager.root), lease[0]))


def _require_gateway_mutation_lifetime(root, record):
    """A later selected mutation cannot borrow another request's native lease."""
    origin = _GATEWAY_LIFETIME_ORIGIN.get()
    if origin is None:
        return  # Keep non-Gateway mutation admission unchanged.
    from . import root_relocation
    if not root_relocation.requires_lifetime(record):
        return
    if (origin[0] != _execution_identity() or origin[1] != windows.path_key(root)
            or origin[2] is None):
        raise InstallationError("ROLLOUT_COMPLETION_SCOPE_REQUIRED")
    manager = Installation(root, scheduler=object())
    finalization.require_lease(manager)
    if finalization._LEASE.get()[0] is not origin[2]:
        raise InstallationError("ROLLOUT_COMPLETION_SCOPE_REQUIRED")


@contextmanager
def _ordinary_receipt_control_fence(manager, admitted):
    """Order ordinary selected-store effects with every sanctioned control transition.

    Take the physical control mutex without publishing control-write authority to
    the receipt pipeline. Upgrade and first-write flows retain their own writers.
    The caller already owns the selected installation's request lifetime.
    """
    marker = admitted.get("root_relocation") or {}
    if ((marker.get("role"), marker.get("state")) != ("TARGET", "ACTIVE")
            or admitted.get("pending") is not None
            or admitted["guard"]["mode"] != "V2_WRITABLE"):
        yield
        return
    finalization.require_lease(manager)
    with windows.path_guard(manager.root):
        exclusion = WriterLock(str(manager.root))
        try:
            exclusion.acquire()
        except WriterAlreadyActiveError as exc:
            raise InstallationError("PRODUCTION_CONTROL_BUSY") from exc
        except BaseException:
            if exclusion.held:
                exclusion.release()
            raise
        try:
            from . import root_relocation
            fresh = manager.read()
            if fresh != admitted:
                raise InstallationError("PRODUCTION_CONTROL_CHANGED")
            root_relocation.require_original_ingress(manager, fresh)
            yield fresh
        finally:
            exclusion.release()


@contextmanager
def gateway_attempt_scope(path, attempt, fingerprint, receipt_id):
    lifetime_token = _GATEWAY_LIFETIME_ORIGIN.set((_execution_identity(), None, None))
    try:
        root = Path(_explicit_control_root() or default_control_root())
        if root.exists():
            manager = Installation(root, scheduler=object())
            with windows.path_guard(root):
                record = manager.read()
            from . import root_relocation
            if root_relocation.requires_lifetime(record):
                selected_path = production_binding(record["current"])["path"]
                if (windows.path_key(path) == windows.path_key(selected_path)
                        or windows.same_file_identity(path, selected_path) is True):
                    with root_relocation.business_scope(manager, mutation_record=record):
                        _capture_gateway_lifetime(manager)
                        first_write_request_gate(path)
                        with _gateway_attempt_scope(path, attempt, fingerprint, receipt_id) as context:
                            yield context
                    return
            pending = record and record.get("pending")
            if ((pending and (pending.get("kind") in ("rollout", SETUP_FORWARD_KIND) or upgrade.own_pending(record))
                    or record and "local_write" in record.get("guard", {}))
                    and (windows.path_key(path) == windows.path_key(record["guard"]["production"]["path"])
                         or windows.same_file_identity(path, record["guard"]["production"]["path"]) is True)):
                with finalization.lifetime(manager):
                    _capture_gateway_lifetime(manager)
                    # Preserve the legacy rollout's revoked-request precedence.
                    # Setup needs a fresh gate after acquiring the shared lifetime.
                    if not pending or pending.get("kind") != "rollout":
                        first_write_request_gate(path)
                    with _gateway_attempt_scope(path, attempt, fingerprint, receipt_id) as context:
                        yield context
                return
        with _gateway_attempt_scope(path, attempt, fingerprint, receipt_id) as context:
            yield context
    finally:
        _GATEWAY_LIFETIME_ORIGIN.reset(lifetime_token)


@contextmanager
def _gateway_attempt_scope(path, attempt, fingerprint, receipt_id):
    """Bind the existing Gateway audit intent exactly once, before business writes.

    No public Receipt field or environment variable supplies the attempt. The
    request boundary owns this scope; children in another task/thread fail closed.
    """
    root = Path(_explicit_control_root() or default_control_root())
    manager = None
    context = None
    if root.exists():
        manager = Installation(root, scheduler=object())
        with windows.path_guard(root):
            record = manager.read()
        if record and ("migration" in record or "root_relocation" in record):
            selected_path = record["guard"]["production"]["path"]
            if (windows.path_key(path) == windows.path_key(selected_path)
                    or windows.same_file_identity(path, selected_path) is True):
                require_no_migration_intent(record)
        if record and record["version"] == VERSION_V2 and (
                windows.path_key(path) == windows.path_key(record["guard"]["production"]["path"])
                or windows.same_file_identity(path, record["guard"]["production"]["path"]) is True):
            # Re-reading the selected binding must not turn an unrelated
            # request into a formal write without the original native lease.
            from . import root_relocation
            if root_relocation.requires_lifetime(record):
                finalization.require_lease(manager)
            successor.reject_revoked_request(record, fingerprint, receipt_id)
            correction.reject_revoked_request(record, fingerprint, receipt_id)
            pending = record["pending"]
            revoked = record.get("rollout_handoff")
            if revoked and (fingerprint == revoked["proof"]["request_fingerprint"]
                            or receipt_id == revoked["proof"]["receipt_id"]):
                raise InstallationError("HANDOFF_OLD_REQUEST_REVOKED")
            if revoked and revoked.get("predecessor") and fingerprint == revoked["predecessor"]["new_request_fingerprint"]:
                raise InstallationError("HANDOFF_OLD_REQUEST_REVOKED")
            if upgrade.own_pending(record):
                context = upgrade.bind_request(manager, path, attempt, fingerprint, receipt_id)
            if pending and pending["kind"] == "rollout":
                finalization.require_lease(manager)
                with manager.locked(timeout=10):
                    record = manager.read()
                    pending = record["pending"]
                    permit = pending["retirement"].get("first_write")
                    if permit and permit["bound_attempt_id"] is not None:
                        raise InstallationError("FIRST_WRITE_ATTEMPT_ALREADY_BOUND")
                    if (record["guard"]["mode"] != "V2_WRITABLE"
                            or pending["stage"] != "first_write_admission_open" or not permit
                            or permit["expected_request_fingerprint"] != fingerprint):
                        raise InstallationError("PRODUCTION_WRITE_BLOCKED")
                    with manager.store_exclusive(record, first_write=True):
                        if first_write_token(path) != permit["before_store_token"]:
                            raise InstallationError("FIRST_WRITE_BEFORE_CHANGED")
                        if not isinstance(attempt.get("audit_id"), str) or not attempt["audit_id"]:
                            raise InstallationError("GATEWAY_AUDIT_ATTEMPT_REQUIRED")
                        permit["bound_attempt_id"] = attempt["audit_id"]
                        permit["receipt_id"] = receipt_id
                        pending["stage"] = "first_write_attempt_bound"
                        record["guard"]["revision"] += 1
                        manager.save(record, intent=WriteIntent.V2_FIRST_WRITE_ATTEMPT_BIND)
                        context = {"audit_attempt_id": attempt["audit_id"],
                            "rollout_operation_id": pending["id"], "request_fingerprint": fingerprint,
                            "receipt_identity": receipt_id, "execution": _execution_identity()}
    token = _ATTEMPT.set(context)
    try:
        yield context
    finally:
        _ATTEMPT.reset(token)
        if context is not None:
            # Publication closes admission before drain. A crashed request leaves
            # its one-shot binding durable; another attempt cannot take it over.
            manager.block_writes(lock_timeout=10,
                expected_rollout_operation_id=context["rollout_operation_id"])


class InstallationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _writer_binding(pending):
    return {"operation_id": pending["id"], "before": pending["before"],
            "target": pending["target"], "source_root": pending["retirement"]["source_root"]}


def _win32_component(name):
    """Normalize one path component the way Win32 resolved it for the caller.

    Win32 discards trailing dots and spaces and compares case-insensitively, so
    `SELECTION.JSON`, `Selection.Json`, `selection.json.` and `selection.json `
    all name the same file.  The answer must NOT depend on filesystem state,
    because the record may not exist yet.
    """
    return name.rstrip(". ").casefold()


def _short_name_family(name):
    """The Win32 8.3 aliases that can resolve to `name`, or an empty set.

    A long name gets a mangled alias of the form ``AAAAAA~n.EXT``; a name that
    already fits 8.3 has none.  `selection.json` therefore yields
    ``SELECT~1.JSO`` .. ``SELECT~9.JSO``.  Spelling, not identity, on purpose:
    when the record does not exist there is no identity to compare against and
    `same_file_identity` answers None -- which must never mean "not the record".
    """
    stem, dot, extension = name.rpartition(".")
    if not dot:
        stem, extension = name, ""
    if len(stem) <= 8 and len(extension) <= 3:
        return frozenset()
    prefix = stem.upper()[:6]
    suffix = extension.upper()[:3]
    tail = "." + suffix if suffix else ""
    return frozenset("%s~%d%s" % (prefix, index, tail) for index in range(1, 10))


def _without_extended_prefix(path):
    """Strip a Win32 ``\\\\?\\`` / ``\\\\?\\UNC\\`` prefix so it cannot be used to
    spell the same file in a way the normalized path key misses."""
    value = os.fspath(path)
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    if value.startswith("\\\\?\\"):
        return Path(value[4:])
    return Path(value)


#: Spellings of the record that must be refused WITHOUT consulting the filesystem.
_RECORD_COMPONENT = _win32_component(RECORD)
_RECORD_SHORT_NAMES = frozenset(name.casefold() for name in _short_name_family(RECORD))


def _owned_control_lock(root):
    """The lock THIS execution context currently owns for `root`, else None.

    Ownership is decided by a real, still-held lock object bound to the exact
    control root -- never by a boolean that would only prove "some locked()
    region was entered".  Two failure modes that a boolean cannot see:

    * a spent lease: a context copied with `contextvars.copy_context()` inside
      `locked()` and replayed after release still carries the marker, but the
      lock object it carries reports `held == False`;
    * a foreign root: holding root A's lock says nothing about root B.
    """
    for lock in (_CONTROL_LOCK_OWNED.get(), *_CONTROL_ROOT_LOCKS.get()):
        if (lock is not None and lock.held
                and windows.path_key(lock.data_dir) == windows.path_key(root)):
            return lock
    return None


def _same_directory(candidate, root):
    """True when `candidate` IS `root`, by normalized key or by real identity.

    The key comparison is what makes a relative spelling (`Path(".")` with the
    process CWD inside the record root) resolve to the same directory; the
    identity comparison is what catches a junction or symlink alias of the root.
    An unprovable answer DENIES.
    """
    if windows.path_key(candidate) == windows.path_key(root):
        return True
    try:
        return windows.same_file_identity(candidate, root) is True
    except (OSError, windows.WindowsInstallationError):
        return True


def _is_control_record_path(path, record_root=None):
    """True when `path` names the authoritative control record of `record_root`.

    The anchor is the RECORD of a root -- never "whatever sibling happens to sit
    next to the path under test".  `record_root` defaults to the path's own
    parent, which IS the installation root for the sanctioned writer.

    Two state-INDEPENDENT spelling rules, then identity:

    1. the component normalizes to `<RECORD>` and the directory IS the root;
    2. the component is in the Win32 8.3 alias family of `<RECORD>` and the
       directory IS the root -- needed because an absent record has no identity
       to compare, and "identity unprovable" must never mean "not the record";
    3. real file identity against `<root>/<RECORD>`, which catches an alias whose
       own name is arbitrary (a hard link, or a differently-spelled link) while
       the record exists.

    The spelling rules are confined to the record's own root on purpose: an
    unrelated directory's `SELECT~1.JSO` is that directory's own short name and
    must stay an ordinary write.

    Identity that cannot be proven DENIES.  Identity that proves the path is a
    DIFFERENT existing file means it is not the record.
    """
    path = Path(path)
    root = Path(record_root) if record_root is not None else path.parent
    canonical = root / RECORD
    bare = _without_extended_prefix(path)
    component = _win32_component(bare.name)

    if component == _RECORD_COMPONENT and _same_directory(bare.parent, root):
        return True
    if component in _RECORD_SHORT_NAMES and _same_directory(bare.parent, root):
        return True
    try:
        identity = windows.same_file_identity(path, canonical)
    except (OSError, windows.WindowsInstallationError):
        return True
    if identity is None:
        # Neither object could be stat'ed.  A record-shaped spelling in the
        # record's own root was already decided above without the filesystem, so
        # this is an ordinary file.
        return False
    return identity


MAX_CONTROL_RECORD_BYTES = 2 * 1024 * 1024
_MAX_LEGACY_RECORD_RAW_BYTES = 1024 * 1024
_MAX_SETUP_SOURCE_RAW_BYTES = 1024 * 1024
_MAX_SETUP_SOURCE_PROOF_BYTES = 2 * _MAX_SETUP_SOURCE_RAW_BYTES + 4096


def control_record_limit(value):
    """Finite format-specific capacity; history remains in its existing record."""
    if isinstance(value, dict) and value.get("version") == VERSION_V2:
        state = value.get("upgrade")
        version = state.get("version") if isinstance(state, dict) else None
        card = state.get("card") if isinstance(state, dict) else None
        source = card.get("source_record") if isinstance(card, dict) else None
        previous = source.get("upgrade") if isinstance(source, dict) else None
        if (version == upgrade.VERSION and isinstance(previous, dict)
                and previous.get("stage") == "COMPLETE"):
            return MAX_CONTROL_RECORD_BYTES
        if version in (upgrade.NORMAL_VERSION, successor.VERSION, correction.VERSION,
                       correction.READ_READY_VERSION, restart_blocked.VERSION):
            return MAX_CONTROL_RECORD_BYTES
    return 128 * 1024


def _record_replacement_token(path):
    """Read-only identity and exact-byte proof for a bounded replacement retry."""
    try:
        before = Path(path).stat()
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_CONTROL_RECORD_BYTES + 1)
        after = Path(path).stat()
    except FileNotFoundError:
        return None
    identity = lambda info: (info.st_dev, info.st_ino, info.st_size)
    if len(raw) > MAX_CONTROL_RECORD_BYTES:
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    if identity(before) != identity(after) or len(raw) != before.st_size:
        raise InstallationError("CONTROL_REPLACEMENT_OBSERVATION_CHANGED")
    return (*identity(before), hashlib.sha256(raw).hexdigest())


def atomic_record(path, body, *, control_write_capability=None, record_root=None,
                  deadline=None, expected_absent=False):
    """Serialize one record atomically.

    The authoritative control record may be persisted ONLY by the sanctioned
    writer, and only while this execution context owns the installation write
    lock for that record's root.  Both are required:

    * the module-private capability, compared with `is` so that no
      equal-but-distinct object can satisfy it;
    * an owned, still-held lock whose root matches the record root -- so
      possessing the capability without the lock writes nothing.

    The record is recognized by anchored spelling plus file identity: never by a
    case-sensitive basename compare, and never by filesystem state alone.

    All other record files are unaffected: their names are disjoint from RECORD
    (incarnation.json / controller-child.json / launch-intent.json /
    tunnel-generation.json / gateway-stop.request).

    Threat model: this stops an ordinary future writer from bypassing the
    control-record authority boundary.  It is not a boundary against an author
    who can edit this source and delete the check.
    """
    path = Path(path)
    control_record = _is_control_record_path(path, record_root)
    if (not control_record and os.name == "nt"
            and path.name in _LIFECYCLE_METADATA_NAMES):
        raw = (json.dumps(body, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")) + "\n").encode("utf-8")
        return windows.publish_lifecycle_metadata(path, raw, deadline=deadline)
    if control_record:
        if control_write_capability is not _CONTROL_RECORD_WRITE_CAPABILITY:
            raise InstallationError("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED")
        root = Path(record_root) if record_root is not None else path.parent
        if _owned_control_lock(root) is None:
            raise InstallationError("CONTROL_RECORD_WRITE_WITHOUT_LOCK")
    if expected_absent and (not control_record or os.path.lexists(path)):
        raise InstallationError("CONTROL_DIGEST_CONFLICT")
    previous = (_record_replacement_token(path)
                if control_record and os.name == "nt" else None)
    temporary = path.with_name(".%s.%s.tmp" % (path.name, uuid.uuid4().hex))
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(body, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "nt":
            import pywintypes
            import win32file
            # REPLACE_EXISTING | WRITE_THROUGH. Never report a durable intent
            # merely because a userspace buffer or rename call completed.
            proposed = _record_replacement_token(temporary) if control_record else None
            if control_record and proposed is None:
                raise InstallationError("CONTROL_REPLACEMENT_OBSERVATION_CHANGED")
            retry_deadline = time.monotonic() + 1.0
            while True:
                if deadline is not None and time.monotonic() >= deadline:
                    raise InstallationError("CONTROL_WRITE_DEADLINE_EXCEEDED")
                try:
                    win32file.MoveFileEx(str(temporary), str(path), 8 if expected_absent else 1 | 8)
                    break
                except pywintypes.error as exc:
                    if (not control_record or exc.winerror not in (5, 32, 33)
                            or time.monotonic() >= retry_deadline):
                        raise
                    if deadline is not None and time.monotonic() >= deadline:
                        raise InstallationError("CONTROL_WRITE_DEADLINE_EXCEEDED") from exc
                    # A reader can transiently deny replacement on Windows.
                    # Retry only after proving both objects still unchanged;
                    # a lost response, disappearance or foreign change is UNKNOWN.
                    if _owned_control_lock(root) is None:
                        raise InstallationError("CONTROL_RECORD_WRITE_WITHOUT_LOCK") from exc
                    try:
                        no_effect = (_record_replacement_token(temporary) == proposed
                                     and _record_replacement_token(path) == previous)
                    except (OSError, InstallationError):
                        no_effect = False
                    if not no_effect:
                        raise
                    time.sleep(.01)
        else:
            if deadline is not None and time.monotonic() >= deadline:
                raise InstallationError("CONTROL_WRITE_DEADLINE_EXCEEDED")
            if expected_absent:
                os.link(temporary, path)
                temporary.unlink()
            else:
                os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _open_record_for_read(path, *, lifecycle_metadata=False):
    """Repeat only a bounded read-open denied by Windows file sharing.

    The CRT reports sharing/deletion races as EACCES without a Win32 code.
    Persistent denial remains an error; no permission or state is changed.
    A successful open owns one snapshot, even if a later publisher replaces it.
    """
    path = Path(path).absolute()
    first = None
    deadline = None
    for attempt in range(9):
        if first is not None and time.monotonic() >= deadline:
            raise first
        try:
            if lifecycle_metadata and os.name == 'nt':
                return windows.open_lifecycle_metadata(path)
            return path.open('rb')
        except PermissionError as exc:
            native = getattr(exc, 'winerror', None)
            retryable = (native in (5, 32, 33) if native is not None
                         else exc.errno == errno.EACCES)
            if os.name != 'nt' or not retryable:
                raise
            if first is None:
                first, deadline = exc, time.monotonic() + 1.0
            remaining = deadline - time.monotonic()
            if attempt == 8 or remaining <= 0:
                raise first
            time.sleep(min(.025 * (2 ** attempt), .2, remaining))
    raise first


def _record_read_limit(path):
    return MAX_CONTROL_RECORD_BYTES if Path(path).name == RECORD else _MAX_LEGACY_RECORD_RAW_BYTES


def _control_snapshot_digest(root):
    """Observe the raw selection bytes through the same bounded open as read_record."""
    with _open_record_for_read(Path(root) / RECORD) as handle:
        raw = handle.read(MAX_CONTROL_RECORD_BYTES + 1)
    if len(raw) > MAX_CONTROL_RECORD_BYTES:
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    return hashlib.sha256(raw).hexdigest()


def read_record(path):
    try:
        with _open_record_for_read(path) as handle:
            raw = handle.read(_record_read_limit(path) + 1)
    except FileNotFoundError:
        return None
    return _decode_record_snapshot(raw, path)


_read_record_impl = read_record


_LIFECYCLE_METADATA_NAMES = frozenset((
    RUNTIME_RECORD, RUNTIME_RECORD_V2, LAUNCH_INTENT,
    TUNNEL_RUNTIME_ATTESTATION, "gateway-stop.request"))


def read_lifecycle_record(path, *, expected_sha256=None):
    """Read a declared atomic lifecycle publication, never a control alias.

    The caller selects this interface explicitly. A closed name set and the
    original anchored/file-identity control detector both constrain dispatch.
    One open owns the snapshot; a replacement is observed only by a later open.
    """
    path = Path(path)
    if path.name not in _LIFECYCLE_METADATA_NAMES or _is_control_record_path(path):
        raise InstallationError("LIFECYCLE_METADATA_PATH_INVALID")
    try:
        with _open_record_for_read(path, lifecycle_metadata=True) as handle:
            # Recheck aliases after open as well. No control authorization or
            # publication capability is granted by either reader interface.
            if _is_control_record_path(path):
                raise InstallationError("LIFECYCLE_METADATA_PATH_INVALID")
            raw = handle.read(_MAX_LEGACY_RECORD_RAW_BYTES + 1)
    except FileNotFoundError:
        return None
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise InstallationError("PRODUCTION_LIFECYCLE_OBSERVATION_CHANGED")
    return _decode_record_snapshot(raw, path)


def lifecycle_record_digest(path):
    """Hash one bounded RAW metadata snapshot, without granting JSON validity."""
    path = Path(path)
    if path.name not in _LIFECYCLE_METADATA_NAMES or _is_control_record_path(path):
        raise InstallationError("LIFECYCLE_METADATA_PATH_INVALID")
    try:
        with _open_record_for_read(path, lifecycle_metadata=True) as handle:
            if _is_control_record_path(path):
                raise InstallationError("LIFECYCLE_METADATA_PATH_INVALID")
            raw = handle.read(128 * 1024 + 1)
    except FileNotFoundError:
        return None
    if len(raw) > 128 * 1024:
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    return hashlib.sha256(raw).hexdigest()


def _decode_record_snapshot(raw, path):
    if len(raw) > _record_read_limit(path):
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    try:
        def unique_fields(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate control field')
                result[key] = value
            return result
        value = json.loads(raw, object_pairs_hook=unique_fields)
    except (UnicodeError, ValueError) as exc:
        raise InstallationError("CONTROL_RECORD_CORRUPT") from exc
    if not isinstance(value, dict):
        raise InstallationError("CONTROL_RECORD_CORRUPT")
    limit = control_record_limit(value) if Path(path).name == RECORD else 128 * 1024
    if len(raw) > limit:
        raise InstallationError("CONTROL_RECORD_TOO_LARGE")
    return value


def _attested_child_identity(value):
    """Closed shape of one OS-observed child process incarnation."""
    required = {"pid", "creation_time", "executable", "parent_pid", "owner_sid"}
    if (not isinstance(value, dict) or set(value) != required
            or type(value["pid"]) is not int or value["pid"] <= 0
            or type(value["creation_time"]) is not int
            or not isinstance(value["executable"], str) or not value["executable"]
            or type(value["parent_pid"]) is not int or value["parent_pid"] <= 0
            or not isinstance(value["owner_sid"], str) or not value["owner_sid"]):
        return None
    return value


def _attested_ancestry(value):
    """Audit-only containment witness: bounded, ordered, positive pids."""
    if (not isinstance(value, list) or len(value) > 32
            or any(type(pid) is not int or pid <= 0 for pid in value)):
        return None
    return list(value)


def _live_child_identity(pid, *, expected_executable, expected_parent_pid=None):
    """Re-observe one live process incarnation; never trust the attestation.

    A matching pid with a different creation time, image or owner is a
    different incarnation and must not be accepted as the attested child.  The
    parent is compared through the OS-reported parent pid of the live process,
    never through a walked ancestry chain: that chain contains short-lived
    intermediates and is not a stable acceptance criterion.
    """
    try:
        with windows.ProcessHandle(int(pid)) as handle:
            if handle.exited(0):
                return None
            identity = handle.identity()
    except (windows.ProcessNotRunning, windows.WindowsInstallationError, OSError):
        return None
    if windows.path_key(identity["executable"]) != windows.path_key(
            expected_executable):
        return None
    try:
        parent_pid = windows.process_details(int(pid))["parent_pid"]
    except (windows.WindowsInstallationError, OSError):
        return None
    if not isinstance(parent_pid, int) or parent_pid <= 0:
        return None
    if expected_parent_pid is not None and parent_pid != int(expected_parent_pid):
        return None
    identity["parent_pid"] = parent_pid
    return identity


def tunnel_runtime_attestation_matches(restart, instances, *,
                                       manifest_sha256=None, runtime_root=None, expected_raw=None):
    """Bind the running wrapper, its child incarnation and the bundled Cloudflared.

    The attestation file is never trusted on its own: the wrapper and the
    tunnel-client child are re-observed live, and a matching pid alone is never
    sufficient.  Cloudflared is not a separate process to find: it is the
    component bundled inside the executed tunnel-client, so the recorded
    identity must be the reviewed one.
    """
    required = {"version", "wrapper_pid", "wrapper_creation_time", "child_pid",
                "child_identity", "child_ancestry", "bundled_cloudflared",
                "generation_id", "external_dependency_contract_sha256",
                "external_dependency_root"}
    try:
        path = Path(restart["runtime_attestation_locator"])
        with path.open("rb") as stream:
            raw = stream.read(16385)
        if len(raw) > 16384 or (expected_raw is not None and raw != expected_raw):
            return False
        value = json.loads(raw.decode("utf-8"))
        if (not isinstance(value, dict) or set(value) != required
                or value["version"] != "EMH_TUNNEL_RUNTIME_ATTESTATION_V3"
                or value["generation_id"] != restart["generation_id"]
                or value["external_dependency_contract_sha256"] !=
                    restart["external_dependency_contract_sha256"]
                or windows.path_key(value["external_dependency_root"]) !=
                    windows.path_key(restart["external_dependency_root"])
                or type(value["wrapper_pid"]) is not int
                or type(value["wrapper_creation_time"]) is not int
                or type(value["child_pid"]) is not int
                or value["wrapper_pid"] not in {
                    item.get("engine_pid") for item in instances}):
            return False
        try:
            attested_bundled = generations.validate_bundled_cloudflared(
                value["bundled_cloudflared"])
            expected_bundled = generations.validate_bundled_cloudflared(
                restart["bundled_cloudflared"])
        except generations.GenerationConvergenceError:
            return False
        if attested_bundled != expected_bundled:
            return False
        child_identity = _attested_child_identity(value["child_identity"])
        if _attested_ancestry(value["child_ancestry"]) is None:
            return False
        if (child_identity is None
                or child_identity["pid"] != value["child_pid"]
                or child_identity["pid"] == value["wrapper_pid"]
                or child_identity["parent_pid"] != value["wrapper_pid"]):
            return False
        with windows.ProcessHandle(value["wrapper_pid"]) as wrapper:
            if (wrapper.identity().get("creation_time") !=
                    value["wrapper_creation_time"] or wrapper.exited(0)):
                return False
        client_locator = restart_client_locator(restart)
        if client_locator is None:
            return False
        # The tunnel-client child is spawned by this wrapper: its OS-reported
        # parent must be the wrapper, and its incarnation must be unchanged.
        live_child = _live_child_identity(
            child_identity["pid"], expected_executable=client_locator,
            expected_parent_pid=value["wrapper_pid"])
        if live_child is None or live_child != child_identity:
            return False
        if manifest_sha256 is not None and runtime_root is not None:
            generations.require_runtime_carrier_members(
                runtime_root, manifest_sha256=manifest_sha256)
        return True
    except (FileNotFoundError, OSError, UnicodeError, ValueError, TypeError,
            KeyError, generations.GenerationConvergenceError,
            windows.ProcessNotRunning, windows.WindowsInstallationError):
        return False


def _selected_last_tunnel_poll(evidence, restart):
    """Read only the selected child's unique loopback metrics listener, without credentials."""
    import http.client
    identity = _attested_child_identity(evidence["child_identity"])
    if not identity:
        return None
    pid = identity["pid"]
    try:
        with windows.ProcessHandle(pid) as child:
            native = child.identity()
            if (child.exited() or native["creation_time"] != identity["creation_time"]
                    or native["owner_sid"] != windows.current_sid()
                    or windows.path_key(native["executable"]) != windows.path_key(restart_client_locator(restart))):
                return None
            ports = windows.selected_loopback_listeners(pid)
            if len(ports) != 1 or windows.listener_pids(ports[0]) != [pid]:
                return None
            deadline = time.monotonic() + 0.75
            client = http.client.HTTPConnection("127.0.0.1", ports[0], timeout=0.75)
            try:
                client.request("GET", "/metrics", headers={"Accept": "text/plain"})
                response = client.getresponse()
                if response.status != 200 or response.getheader("Content-Encoding"):
                    return None
                raw = bytearray()
                while len(raw) <= 512 * 1024:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    if client.sock is not None:
                        client.sock.settimeout(remaining)
                    part = response.read1(16384)
                    if not part:
                        break
                    raw.extend(part)
                if len(raw) > 512 * 1024:
                    return None
            finally:
                client.close()
            if child.exited() or child.identity() != native or windows.listener_pids(ports[0]) != [pid]:
                return None
            return generations.last_successful_tunnel_poll(raw)
    except Exception:
        return None


def _tunnel_process_difference(wrappers, clients, expected_wrappers, expected_clients):
    """Describe the census that made the decision without exporting process identities."""
    return {"missing_wrapper": len(expected_wrappers - wrappers),
            "missing_client": len(expected_clients - clients),
            "extra_wrappers": len(wrappers - expected_wrappers),
            "extra_clients": len(clients - expected_clients)}


def _remote_tunnel_observation(manager, contract, task, selected_match, *, include_poll=False):
    """Fresh local carrier evidence. Platform reachability is a separate fact."""
    restart = contract["tunnel_restart"]
    expected = contract["tasks"]["tunnel"]
    def report(state, reason):
        return generations.remote_tunnel_report(state, reason)
    if not task or task.get("identity") != expected["identity"]:
        return report("UNKNOWN", "TUNNEL_TASK_IDENTITY_UNPROVEN")
    instances = task.get("instances")
    if type(instances) is not list or type(task.get("enabled")) is not bool or type(task.get("state")) is not int:
        return report("UNKNOWN", "TUNNEL_SCHEDULER_STATE_UNKNOWN")
    try:
        locator = restart_client_locator(restart)
        if not locator or Path(locator).name.casefold() != "tunnel-client.exe":
            return report("UNKNOWN", "TUNNEL_INVENTORY_COVERAGE_UNKNOWN")
        path = Path(restart["runtime_attestation_locator"])
        def marker():
            with windows.path_guard(path.parent):
                try:
                    path.lstat()
                except FileNotFoundError:
                    return None
                with windows.dependency_file_guard(path), path.open("rb") as stream:
                    raw = stream.read(16385)
                if len(raw) > 16384:
                    raise ValueError("TUNNEL_ATTESTATION_TOO_LARGE")
                return raw
        before = marker()
        wrappers, clients = windows.tunnel_process_inventory()
        closing_task = manager.scheduler.observe(expected["name"])
        if (closing_task is None or any(closing_task.get(k) != task.get(k)
                for k in ("identity", "state", "enabled", "instances")) or before != marker()):
            return report("UNKNOWN", "TUNNEL_OBSERVATION_CHANGED")
        if not instances:
            if wrappers or clients or before is not None:
                return {**report("CONFLICT", "TUNNEL_RESIDUE_PRESENT"),
                        "process_inventory": _tunnel_process_difference(wrappers, clients, set(), set())}
            if (task["enabled"], task["state"]) in ((False, 1), (False, 3), (True, 3)):
                return report("OFFLINE", "TUNNEL_STOPPED_CONFIRMED")
            return report("UNKNOWN", "TUNNEL_TRANSITION_OR_STATE_UNKNOWN")
        if not selected_match or len(instances) != 1 or not before:
            return report("CONFLICT", "TUNNEL_LIVE_PROOF_CONFLICT")
        if not tunnel_runtime_attestation_matches(restart, instances, expected_raw=before,
                manifest_sha256=contract["selected_manifest_sha256"], runtime_root=Path(restart["selected_runtime_root"])):
            return report("CONFLICT", "TUNNEL_LIVE_PROOF_CONFLICT")
        evidence = json.loads(before)
        wrapper = instances[0].get("engine_pid")
        if (type(wrapper) is not int or wrapper != evidence["wrapper_pid"]
                or wrappers != {wrapper} or clients != {evidence["child_pid"]}):
            return {**report("CONFLICT", "TUNNEL_PROCESS_SET_CONFLICT"),
                    "process_inventory": _tunnel_process_difference(
                        wrappers, clients, {evidence["wrapper_pid"]}, {evidence["child_pid"]})}
        actions = task.get("actions") or []
        with windows.ProcessHandle(wrapper) as process:
            identity = process.identity()
            interpreter = Path(restart["selected_runtime_root"]) / restart["interpreter"]
            if (process.exited() or identity["creation_time"] != evidence["wrapper_creation_time"]
                    or windows.path_key(identity["executable"]) != windows.path_key(interpreter)
                    or identity["owner_sid"] != windows.current_sid() or len(actions) != 1
                    or windows.path_key(actions[0]["path"]) != windows.path_key(interpreter)
                    or not _argv_matches(windows.process_details(wrapper)["argv"],
                        [actions[0]["path"], *actions[0]["arguments"]])):
                return report("CONFLICT", "TUNNEL_WRAPPER_BINDING_CONFLICT")
        result = report("SELECTED_RUNTIME", "SELECTED_TUNNEL_PROCESS_MATCH")
        if include_poll:
            result["last_successful_poll_at"] = _selected_last_tunnel_poll(evidence, restart)
            if result["last_successful_poll_at"] is not None:
                result["reachability"] = "LAST_SUCCESSFUL_POLL_OBSERVED"
        return result
    except Exception:
        # Diagnostics disclose neither WMI arguments nor any attestation data.
        return report("UNKNOWN", "TUNNEL_OBSERVATION_UNAVAILABLE")


def restart_client_locator(restart):
    """The exact executed external dependency for one restart contract."""
    try:
        dependencies = generations.validate_external_dependencies(
            restart["tunnel_dependencies"])
    except (KeyError, generations.GenerationConvergenceError):
        return None
    names = {item["name"] for item in dependencies}
    if names != {"tunnel-client"}:
        return None
    return next(item["locator"] for item in dependencies
                if item["name"] == "tunnel-client")


def default_control_root():
    # Not AppData: its ancestry may grant application capabilities write access.
    try:
        home = Path.home()
    except RuntimeError:
        # Minimal supported Windows CLI environments need not carry HOME or
        # USERPROFILE. The current logon token supplies the existing OS locator.
        # Failure to obtain it is not permission to classify a store as scratch.
        if os.name != "nt":
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        try:
            home = windows.current_profile_directory()
        except Exception as exc:
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE") from exc
    return home / ".emh-installation"


def production_binding(selection):
    roots = _roots(selection)
    path = (roots.runtime_root / "candidates.jsonl" if selection["layout"] == "legacy"
            else roots.data_root / "candidates" / "candidates.jsonl")
    return {"path": str(path), "lock_root": str(path.parent / (".%s.lock" % path.name))}


def _plain_path(path):
    """Reject unresolved aliases before assigning a storage role."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise InstallationError("STORE_PATH_UNRESOLVED")
    for part in (path, *path.parents):
        if part.exists():
            info = part.lstat()
            if part.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
                raise InstallationError("STORE_PATH_ALIAS_REJECTED")
    return windows.path_key(path)


def candidate_mutation_context(path):
    """Fresh production admission. An explicit invalid root never falls back."""
    with _candidate_role_context(path) as (context, root, record):
        if context is not None:
            _require_gateway_mutation_lifetime(root, record)
        return context


def _observe_cli_business_targets(targets):
    """Read physical/control facts; consumers still apply their own write rules."""
    targets = tuple(Path(value) for value in targets)
    if not targets:
        raise InstallationError("CLI_BUSINESS_TARGET_REQUIRED")
    for target in targets:
        _plain_path(target)
        if target.is_file() and target.stat().st_nlink != 1:
            raise InstallationError("STORE_PATH_ALIAS_REJECTED")
    explicit = _explicit_control_root()
    root = Path(explicit) if explicit is not None else default_control_root()
    if explicit is not None and (not explicit or str(explicit).strip() != str(explicit)
                                 or not root.is_absolute() or not root.is_dir()):
        raise InstallationError("CONTROL_ROOT_INVALID")
    scratch = Path(tempfile.gettempdir()).resolve()
    isolated = [target.is_relative_to(scratch) for target in targets]
    if not root.exists():
        return {"root": root, "control_absent": True,
                "related": [False for _ in targets], "temporary": isolated}
    with windows.path_guard(root):
        record = Installation(root, scheduler=object()).read()
        if not record or not record.get("current"):
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        selected = _roots(record["current"])
        production = (selected.data_root, selected.runtime_root, selected.config_root, root)
        for directory in production:
            _plain_path(directory)
        locator_path = record["current"].get("locator_path")
        locator_profiles = None
        if isinstance(locator_path, str) and locator_path:
            locator_profiles = Path(locator_path).parent / "local-connector-profiles"
            _plain_path(locator_profiles)
        related = []
        for target in targets:
            matches = False
            for ancestor in (target, *target.parents):
                if not ancestor.exists():
                    continue
                for directory in production:
                    same = windows.same_file_identity(ancestor, directory)
                    if same is False and windows.path_key(ancestor) == windows.path_key(directory):
                        raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
                    matches = matches or same is True
                if locator_profiles is not None and locator_profiles.exists():
                    same = windows.same_file_identity(ancestor, locator_profiles)
                    if same is False and windows.path_key(ancestor) == windows.path_key(locator_profiles):
                        raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
                    matches = matches or same is True
            if (not matches and locator_profiles is not None
                    and not locator_profiles.exists() and locator_profiles.parent.exists()):
                for candidate in (target, *target.parents):
                    if windows.path_key(candidate) == windows.path_key(locator_profiles):
                        if candidate.parent.exists() and windows.same_file_identity(
                                candidate.parent, locator_profiles.parent) is True:
                            matches = True
                        break
            related.append(matches)
        return {"root": root, "control_absent": False,
                "related": related, "temporary": isolated}


def cli_business_control_root(targets):
    """Locate a business-store lifetime; ordinary output is not a store permit."""
    facts = _observe_cli_business_targets(targets)
    if facts["control_absent"]:
        if all(facts["temporary"]):
            return None
        raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
    if all(facts["related"]):
        return facts["root"]
    if not any(facts["related"]) and all(facts["temporary"]):
        return None
    raise InstallationError("CLI_BUSINESS_TARGET_SCOPE_UNRESOLVED")


def _cli_receipt_output_control_root(outputs):
    """Classify an explicit Receipt file, never Candidate/Canonical mutation."""
    facts = _observe_cli_business_targets(outputs)
    if facts["control_absent"] or not any(facts["related"]):
        return None
    if all(facts["related"]):
        return facts["root"]
    raise InstallationError("CLI_BUSINESS_TARGET_SCOPE_UNRESOLVED")


@contextmanager
def cli_business_scope(targets, *, directories=(), local_outputs=()):
    """Pin target locations across dispatch; retain the original formal lifetime."""
    from contextlib import ExitStack
    import win32file
    from . import root_relocation
    targets = tuple(Path(value) for value in targets)
    local_outputs = tuple(Path(value) for value in local_outputs)
    if not targets and not local_outputs:
        raise InstallationError("CLI_BUSINESS_TARGET_REQUIRED")
    directories = {Path(value) for value in directories}

    @contextmanager
    def pin(directory):
        # Location stability only. This never replaces a mutation's ACL, role,
        # generation or writer-lock checks, including isolated temporary stores.
        handles = []
        try:
            for part in windows.path_chain(directory):
                handle = win32file.CreateFile(str(part), 0x81, 3, None, 3,
                    0x02000000 | 0x00200000, None)
                handles.append(handle)
                windows.assert_regular(part)
            yield
        finally:
            for handle in reversed(handles):
                handle.Close()

    with ExitStack() as stack:
        parents = {target if target in directories else target.parent for target in (*targets, *local_outputs)}
        for parent in parents:
            _plain_path(parent)
            existing = parent
            while not existing.exists():
                existing = existing.parent
            stack.enter_context(pin(existing))
        root = cli_business_control_root(targets) if targets else None
        output_root = _cli_receipt_output_control_root(local_outputs) if local_outputs else None
        if root is not None and output_root is not None and output_root != root:
            raise InstallationError("CLI_BUSINESS_TARGET_SCOPE_UNRESOLVED")
        lifetime_root = root if root is not None else output_root
        for parent in parents:
            missing = []
            existing = parent
            while not existing.exists():
                missing.append(existing)
                existing = existing.parent
            output_only_parent = (parent in {path.parent for path in local_outputs}
                                  and parent not in {path if path in directories else path.parent for path in targets})
            parent_control = ((_cli_receipt_output_control_root((parent,)) if output_only_parent
                               else cli_business_control_root((parent,))) if missing else None)
            if missing and parent_control is not None:
                raise InstallationError("CLI_BUSINESS_TARGET_PARENT_MISSING")
            for directory in reversed(missing):
                windows.protect_new_directory(directory)
            stack.enter_context(pin(parent))
        # Fresh physical facts after all locations are held; None is not a permit.
        if targets and cli_business_control_root(targets) != root:
            raise InstallationError("CLI_BUSINESS_TARGET_CHANGED")
        if local_outputs and _cli_receipt_output_control_root(local_outputs) != output_root:
            raise InstallationError("CLI_BUSINESS_TARGET_CHANGED")
        if lifetime_root is None:
            yield
        else:
            with root_relocation.business_scope(Installation(lifetime_root, scheduler=object())):
                yield


def _observe_first_write_context(path):
    """Read entry facts only; this result is never a mutation permission."""
    with _candidate_role_context(path) as (context, _root, _record):
        return {"first_write": bool(context.get("first_write"))} if context else None


def _observe_cli_generation_context(path):
    """Project ingress facts only; never provide a Candidate mutation scope."""
    with _candidate_role_context(path) as (context, _root, _record):
        if context is None:
            return None
        facts = {key: context[key] for key in ("control_root", "selection_id", "revision")}
        if context.get("setup_write"):
            facts.update(setup_write=True, control_sha256=context["control_sha256"])
        return facts


# One fresh role/control reader; its native path guard spans either caller.
@contextmanager
def _candidate_role_context(path):
    """Fresh production admission. An explicit invalid root never falls back."""
    target = Path(os.path.abspath(path))
    target_key = _plain_path(target)
    explicit = _explicit_control_root()
    lease = _STANDALONE_WRITE_LEASE.get()
    if (lease is not None
            and getattr(lease, "active", False) is True
            and explicit is None
            and os.path.abspath(target) == lease.candidate_store_path):
        from . import setup as _setup
        try:
            _setup.verify_standalone_write_authority(
                lease.roots,
                tool_name="emh_submit_engineering_receipt",
                runtime_root=lease.runtime_root,
            )
        except _setup.StateGenesisError as exc:
            raise InstallationError(exc.code) from exc
        if not lease.active:
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        if target.is_file() and (target.is_symlink() or target.stat().st_nlink != 1):
            raise InstallationError("STORE_PATH_ALIAS_REJECTED")
        yield (None, None, None)
        return
    try:
        root = Path(explicit) if explicit is not None else default_control_root()
    except RuntimeError as exc:
        raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE") from exc
    if explicit is not None and (not explicit or not root.is_absolute() or not root.is_dir()):
        raise InstallationError("CONTROL_ROOT_INVALID")
    if not root.exists():
        # Only a provably isolated temp path can operate without an Installation.
        # This is a path role, never an opt-out flag on production callers.
        scratch = Path(tempfile.gettempdir()).resolve()
        if target.is_relative_to(scratch) and explicit is None:
            if target.is_file() and target.stat().st_nlink != 1:
                raise InstallationError("STORE_PATH_ALIAS_REJECTED")
            yield (None, None, None)
            return
        raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
    with windows.path_guard(root):
        record = Installation(root, scheduler=object()).read()
        if not record or not record["current"]:
            raise InstallationError("PRODUCTION_CONTROL_UNAVAILABLE")
        selected = record["current"]
        binding = production_binding(selected)
        production_key = _plain_path(binding["path"])
        same_object = windows.same_file_identity(target, binding["path"])
        if target_key == production_key and same_object is False:
            raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
        # A missing exact selected name can be created under the authoritative
        # lock. A different spelling needs physical identity, even if normcase
        # collapses it (Windows directories can be case sensitive).
        exact_name = os.path.abspath(target) == os.path.abspath(binding["path"])
        if same_object is not True and not exact_name:
            if target_key == production_key:
                raise InstallationError("AMBIGUOUS_PRODUCTION_PATH")
            roots = _roots(selected)
            if any(target.is_relative_to(value) for value in (roots.data_root, roots.runtime_root,
                                                              roots.install_root, roots.config_root)):
                raise InstallationError("ALTERNATE_PRODUCTION_STORE_DENIED")
            if target.is_relative_to(Path(tempfile.gettempdir()).resolve()):
                if target.is_file() and target.stat().st_nlink != 1:
                    raise InstallationError("STORE_PATH_ALIAS_REJECTED")
                yield (None, None, None)
                return
            raise InstallationError("STORE_ROLE_UNRESOLVED")
        require_no_migration_intent(record)
        if record["version"] != VERSION_V2:
            raise InstallationError("PRODUCTION_GUARD_NOT_ESTABLISHED")
        guard = record["guard"]
        pending = record["pending"]
        if "local_write" in guard:
            _require_setup_write_current(Installation(root, scheduler=object()), record)
            yield ({**binding, "control_root": str(root), "revision": guard["revision"],
                    "selection_id": selected["selection_id"], "mode": guard["mode"],
                    "setup_write": True,
                    "control_sha256": artifacts.digest_file(root / RECORD)}, root, record)
            return
        first_write = None
        if pending and (pending["kind"] == "rollout" and pending["stage"] == "first_write_attempt_bound" or upgrade.own_pending(record) and pending["stage"] == "ATTEMPT_BOUND"):
            permit = pending["retirement"]["first_write"]
            attempt = _ATTEMPT.get()
            if (attempt is not None and attempt["execution"] == _execution_identity()
                    and attempt["audit_attempt_id"] == permit["bound_attempt_id"]
                    and attempt["rollout_operation_id"] == pending["id"] == permit["rollout_operation_id"]
                    and attempt["request_fingerprint"] == permit["expected_request_fingerprint"]
                    and attempt["receipt_identity"] == permit["receipt_id"]):
                first_write = dict(attempt)
        if guard["mode"] != "V2_WRITABLE" or pending is not None and first_write is None:
            raise InstallationError("PRODUCTION_WRITE_BLOCKED")
        yield ({**binding, "control_root": str(root), "revision": guard["revision"],
                "selection_id": selected["selection_id"], "mode": guard["mode"],
                **({"first_write": first_write} if first_write is not None else {})}, root, record)
        return


def validate_migration_intent(record, *, control_root=None):
    """Validate the one operation-bearing V2 subtype before it is classified."""
    if (not isinstance(record, dict) or record.get("version") != VERSION_V2
            or set(record) != {"version", "owner_sid", "current", "pending",
                               "release_floor", "guard", "migration"}
            or record.get("pending") is not None or not isinstance(record.get("current"), dict)
            or not isinstance(record.get("guard"), dict)):
        raise InstallationError("CONTROL_RECORD_INVALID")
    guard = record["guard"]
    if guard.get("mode") != "WRITE_BLOCKED" or guard.get("operation") is not None:
        raise InstallationError("CONTROL_RECORD_INVALID")
    migration = record["migration"]
    if not isinstance(migration, dict) or set(migration) != MIGRATION_INTENT_KEYS:
        raise InstallationError("CONTROL_RECORD_INVALID")
    selection = migration["selection_identity"]
    installation = migration["installation_identity"]
    operation_id = migration["operation_id"]
    try:
        operation_v4 = (_identifier(operation_id)
                        and uuid.UUID(hex=operation_id).version == 4)
        expected_selection = {
            "current_selection_id": record["current"]["selection_id"],
            "controller_selection_id": guard["controller"]["selection_id"],
            "current_artifact_sha256": record["current"]["artifact"]["archive_sha256"],
            "controller_artifact_sha256": guard["controller"]["artifact"]["archive_sha256"],
        }
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InstallationError("CONTROL_RECORD_INVALID") from exc
    if (migration["schema"] != MIGRATION_INTENT_SCHEMA or not operation_v4
            or not artifacts.valid_digest(migration["source_control_sha256"])
            or type(migration["source_format"]) is not int or migration["source_format"] != 2
            or type(migration["target_format"]) is not int or migration["target_format"] != 3
            or not isinstance(selection, dict) or set(selection) != MIGRATION_SELECTION_KEYS
            or selection != expected_selection
            or not isinstance(installation, dict)
            or set(installation) != MIGRATION_INSTALLATION_KEYS
            or installation["owner_sid"] != record.get("owner_sid")
            or not isinstance(installation["control_root"], str)
            or not Path(installation["control_root"]).is_absolute()):
        raise InstallationError("CONTROL_RECORD_INVALID")
    if (control_root is not None and windows.path_key(installation["control_root"])
            != windows.path_key(control_root)):
        raise InstallationError("CONTROL_RECORD_INVALID")
    validate_selection(record["current"])
    validate_guard(record)
    return record


_prevalidated_upgrade = ContextVar("emh_prevalidated_upgrade_record", default=None)


@contextmanager
def _validated_upgrade_scope(record):
    token = _prevalidated_upgrade.set(record)
    try:
        yield
    finally:
        _prevalidated_upgrade.reset(token)


def validate_control_record_structure(record):
    """The STRUCTURAL invariants of a legal control record, shared by reader and writer.

    Every rule here is drawn from `Installation.read()`; nothing here is stricter than the reader,
    so a record this accepts may still be refused by read() for a rule that needs the artifact
    layout.  It is a necessary-condition gate, not a second reader.

    Applied by `Installation.save()` -- the single persistence path -- to the record it is about to
    commit and to the authoritative pre-state it re-read under its own lock.  It is deliberately NOT
    applied inside `authorize_control_write`: that function is a pure AUTHORIZATION decision over the
    branch table, and the C4 policy suites exercise it with policy-shaped fixtures.  Authorization
    answers "may this actor, under this intent and this exact branch, make this change?"; this
    primitive answers "is the result a record the product may hold at all?".  Reason codes are the
    reader's own, so a refusal names the same defect on both sides.
    """
    from . import readiness_validation as _rv
    with _rv.relocation_validation_scope():
        return _validate_control_record_structure(record)


_validate_control_record_structure_impl = validate_control_record_structure
_upgrade_validate_card_impl = upgrade.validate_card
_control_read_cache_lock = threading.Lock()
_control_read_cache = {}


def _control_read_cache_eligible(record):
    if (not isinstance(record, dict)
            or record.get("version") != VERSION_V2
            or record.get("pending") is not None
            or any(k in record for k in ("migration", "root_relocation_drain", "setup_full_completion"))
            or not isinstance(record.get("guard"), dict)
            or "local_write" in record["guard"]):
        return False
    reloc = record.get("root_relocation")
    if reloc is not None:
        if (not isinstance(reloc, dict)
                or (reloc.get("role"), reloc.get("state")) != ("TARGET", "ACTIVE")):
            return False
    current = record
    while isinstance(current, dict) and isinstance(current.get("upgrade"), dict):
        card = current["upgrade"].get("card")
        if not isinstance(card, dict):
            return False
        source = card.get("source_record")
        if not isinstance(source, dict):
            return False
        if any(k in source for k in ("migration", "root_relocation_drain")):
            return False
        sreloc = source.get("root_relocation")
        if sreloc is not None:
            if (not isinstance(sreloc, dict)
                    or (sreloc.get("role"), sreloc.get("state")) not in (("TARGET", "ACTIVE"), ("SOURCE", "ABORTED"))):
                return False
        current = source
    return True


def _control_read_live_dynamic_checks(record, control_root):
    if record.get("owner_sid") != windows.current_sid():
        raise InstallationError("CONTROL_RECORD_INVALID")
    if "restart_policy" in record:
        restart.validate(record["restart_policy"])
    upgrade.readiness_validation._physical(record)
    has_reloc = "root_relocation" in record
    if not has_reloc:
        cur = record
        while isinstance(cur, dict) and isinstance(cur.get("upgrade"), dict):
            cur = cur["upgrade"]["card"]["source_record"]
            if isinstance(cur, dict) and "root_relocation" in cur:
                has_reloc = True
                break
    if has_reloc:
        from . import root_relocation
        seen_reloc = set()
        with upgrade.readiness_validation.relocation_validation_scope():
            if "root_relocation" in record:
                marker = root_relocation.validate(record["root_relocation"])
                root_relocation.check_control_location(record, control_root)
                if (marker["role"], marker["state"]) == ("TARGET", "ACTIVE"):
                    root_relocation.validate_active_binding(record, materialize=False)
                seen_reloc.add((root_relocation.encoded(marker), windows.path_key(control_root)))
            cur = record
            while isinstance(cur, dict) and isinstance(cur.get("upgrade"), dict):
                card = cur["upgrade"]["card"]
                source = card["source_record"]
                if isinstance(source, dict) and "root_relocation" in source:
                    marker = root_relocation.validate(source["root_relocation"])
                    node_root = Path(card.get("control_root") or marker["target"]["path"])
                    reloc_key = (root_relocation.encoded(marker), windows.path_key(node_root))
                    if reloc_key not in seen_reloc:
                        root_relocation.check_control_location(source, node_root)
                        if (marker["role"], marker["state"]) == ("TARGET", "ACTIVE"):
                            root_relocation.validate_active_binding(source, materialize=False)
                        seen_reloc.add(reloc_key)
                cur = source


def _validate_control_record_structure(record):
    if record.get("version") not in (VERSION, VERSION_V2, VERSION_V3):
        raise InstallationError("UNSUPPORTED_CONTROL_RECORD_VERSION")
    required = {"version", "owner_sid", "current", "pending", "release_floor"}
    if record["version"] == VERSION_V2:
        required.add("guard")
        if "migration" in record:
            required.add("migration")
    if record["version"] == VERSION_V3:
        required.update(("guard", "current_generation", "accepted_baseline", "rollback_target"))
    if "rollout_completion" in record and record["version"] == VERSION_V2:
        required.add("rollout_completion")
        finalization.validate(record["rollout_completion"])
    if "rollout_handoff" in record and record["version"] == VERSION_V2:
        required.add("rollout_handoff")
        handoff.validate(record["rollout_handoff"])
    if "setup_full_completion" in record:
        required.add("setup_full_completion")
        validate_setup_completion(record)
    if "upgrade" in record and record["version"] == VERSION_V2:
        required.add("upgrade")
        if _prevalidated_upgrade.get() is not record:
            upgrade.validate(record)
    if "retired_history_anchor" in record:
        from . import selection_compaction
        if record["version"] != VERSION_V2:
            raise InstallationError("CONTROL_RECORD_INVALID")
        required.add("retired_history_anchor")
        selection_compaction.validate_anchor(record["retired_history_anchor"], record)
    if "restart_policy" in record and record["version"] == VERSION_V2:
        required.add("restart_policy")
        restart.validate(record["restart_policy"])
    if "root_relocation" in record:
        from . import root_relocation
        if record["version"] != VERSION_V2:
            raise InstallationError("ROOT_RELOCATION_REQUIRES_V2")
        required.add("root_relocation")
        root_relocation.validate(record["root_relocation"])
    if "root_relocation_drain" in record:
        from . import root_relocation
        required.add(root_relocation.DRAIN_KEY)
        root_relocation.validate_drain_record(record)
    if set(record) != required:
        raise InstallationError("CONTROL_RECORD_INVALID")
    if "migration" in record:
        validate_migration_intent(record)
    if type(record["release_floor"]) is not int or record["release_floor"] < 0:
        raise InstallationError("CONTROL_RECORD_INVALID")
    if record["current"] is not None and not isinstance(record["current"], dict):
        raise InstallationError("CONTROL_RECORD_INVALID")
    pending = record["pending"]
    if isinstance(pending, dict) and pending.get("kind") == "upgrade":
        upgrade.validate(record)
    elif isinstance(pending, dict) and pending.get("kind") == "rollout":
        if record["version"] != VERSION_V2:
            raise InstallationError("CONTROL_ROLLOUT_REQUIRES_V2")
        if (set(pending) != {"id", "kind", "stage", "before", "target", "retirement"}
                or not _identifier(pending["id"])
                or pending["stage"] not in ROLLOUT_STAGES
                or not isinstance(pending["retirement"], dict)):
            raise InstallationError("CONTROL_ROLLOUT_INVALID")
    elif isinstance(pending, dict) and pending.get("kind") == SELECTED_ARTIFACT_RECOVERY_KIND:
        try:
            recovery.validate_pending(pending, record)
        except recovery.RecoveryContractError as exc:
            raise InstallationError(exc.code) from exc
    elif isinstance(pending, dict) and pending.get("kind") == SETUP_FORWARD_KIND:
        validate_setup_forward(record)
    elif pending is not None:
        if (not isinstance(pending, dict) or set(pending) != {
                "id", "kind", "before", "target", "retirement", "stage"}
                or pending["kind"] not in ("transfer", "start", "stop", "uninstall")
                or pending["stage"] not in ("intent", "selected")
                or not _identifier(pending["id"])):
            raise InstallationError("CONTROL_PENDING_INVALID")
        if not isinstance(pending["retirement"], dict):
            raise InstallationError("CONTROL_PENDING_INVALID")
        if pending["stage"] == "selected" and record["current"] != pending["target"]:
            raise InstallationError("CONTROL_SELECTION_CONFLICT")
        if pending["stage"] == "intent" and record["current"] != pending["before"]:
            raise InstallationError("CONTROL_SELECTION_CONFLICT")
        if pending["kind"] != "transfer" and (
                pending["before"] is None or pending["before"] != pending["target"]
                or pending["stage"] != "intent"):
            raise InstallationError("CONTROL_PENDING_INVALID")
    return record


SETUP_WRITE_SCHEMA = "EMH_SETUP_WRITE_AUTHORITY_V1"
SETUP_FORWARD_KIND = "setup_full"
_SETUP_WRITE_LOCKS = ContextVar("setup_write_locks", default=None)


def validate_setup_write_authority(record):
    if (not isinstance(record, dict) or not isinstance(record.get("guard"), dict)
            or not {"mode", "operation", "controller"}.issubset(record["guard"])
            or not {"version", "pending", "current"}.issubset(record)):
        raise InstallationError("SETUP_WRITE_AUTHORITY_INVALID")
    guard = record["guard"]
    value = guard.get("local_write")
    keys = {"schema", "operation_id", "source_control_sha256", "selection_sha256",
            "root_identities", "initial_state"}
    if (record["version"] != VERSION_V2 or record["pending"] is not None
            or guard["mode"] != "V2_WRITABLE" or guard["operation"] is not None
            or "generation" in guard or guard["controller"] != record["current"]
            or not isinstance(value, dict) or set(value) != keys
            or value["schema"] != SETUP_WRITE_SCHEMA
            or not _identifier(value["operation_id"])
            or not artifacts.valid_digest(value["source_control_sha256"])
            or value["selection_sha256"] != artifacts.digest_bytes(
                _canonical_record_bytes(record["current"]))
            or not isinstance(value["root_identities"], dict)
            or set(value["root_identities"]) != {"control", "install_root",
                "resource_root", "data_root", "runtime_root", "config_root"}
            or any(not isinstance(v, list) or len(v) != 2
                   or any(type(n) is not int or n < 0 for n in v) or v[1] == 0
                   for v in value["root_identities"].values())
            or not isinstance(value["initial_state"], dict)
            or set(value["initial_state"]) != {"project_id", "room_id",
                "canonical_revision", "event_count", "candidate_present",
                "candidate_count", "head_sha256", "genesis_event_digest"}
            or value["initial_state"]["event_count"] != 1
            or value["initial_state"]["candidate_present"] is not False
            or value["initial_state"]["candidate_count"] != 0
            or not artifacts.valid_digest(value["initial_state"]["head_sha256"])
            or not artifacts.valid_digest(value["initial_state"]["genesis_event_digest"])):
        raise InstallationError("SETUP_WRITE_AUTHORITY_INVALID")


def _setup_roots(selection):
    from .paths import ResolvedEmhRoots
    if selection["layout"] != "split_setup":
        raise InstallationError("SETUP_WRITE_LAYOUT_REQUIRED")
    roots = _roots(selection)
    return ResolvedEmhRoots.resolve(state_root=roots.runtime_root.parent,
        install_root=roots.install_root, resource_root=roots.resource_root,
        data_root=roots.data_root, config_root=roots.config_root,
        run_root=roots.runtime_root)


def _setup_root_identities(control, selection):
    result = {}
    for name, path in {"control": str(control), **selection["roots"]}.items():
        _plain_path(path)
        with windows.path_guard(path):
            info = Path(path).stat()
            if not Path(path).is_dir() or not info.st_ino:
                raise InstallationError("SETUP_WRITE_ROOT_IDENTITY_UNKNOWN")
            result[name] = [info.st_dev, info.st_ino]
    return result


def _setup_state(selection, project_id, *, require_genesis=False,
                 console_lifecycle_context=None):
    from .setup import observe_setup_write_state, StateGenesisError
    from .candidate_store import CandidateStoreCorruptError
    try:
        roots = _setup_roots(selection)
        for path in (roots.candidate_store_path, roots.canonical_root / "events.jsonl",
                     roots.canonical_root / "journal_head.json",
                     roots.canonical_root / "checkpoint_head.json",
                     roots.canonical_root / "checkpoints"):
            _plain_path(path)
            if path.is_file() and path.stat().st_nlink != 1:
                raise InstallationError("SETUP_WRITE_FILE_ALIAS_REJECTED")
        return observe_setup_write_state(
            roots, project_id=project_id, require_genesis=require_genesis,
            console_lifecycle_context=console_lifecycle_context)
    except (StateGenesisError, CandidateStoreCorruptError, OSError, ValueError) as exc:
        raise InstallationError(getattr(exc, "code", "SETUP_WRITE_STATE_INVALID")) from exc


def _require_setup_write_current(manager, record):
    validate_setup_write_authority(record)
    authority = record["guard"]["local_write"]
    manager._carrier(record["current"])
    if _setup_root_identities(manager.root, record["current"]) != authority["root_identities"]:
        raise InstallationError("SETUP_WRITE_ROOT_IDENTITY_CHANGED")
    current = _setup_state(record["current"], authority["initial_state"]["project_id"])
    if any(current[key] != authority["initial_state"][key]
           for key in ("room_id", "genesis_event_digest")):
        raise InstallationError("SETUP_WRITE_GENESIS_BINDING_CHANGED")
    return authority


def _setup_lifecycle_source(record, *, control_root=None):
    """Read an existing authority, never mint it from a new caller assertion.

    The old reader accepts only its original pending/retirement shape. The
    operation ID commits to an immutable RAW source proof outside that record;
    this evidence is not another selected-state authority or control writer.
    """
    if not isinstance(record, dict):
        return None
    guard = record.get("guard") or {}
    if "local_write" in guard:
        validate_setup_write_authority(record)
        return record
    if record.get("version") != VERSION_V2:
        return None
    pending = record.get("pending")
    if (control_root is None or not isinstance(pending, dict)
            or pending.get("kind") not in ("start", "stop")):
        return None
    if not _identifier(pending.get("id")):
        raise InstallationError("SETUP_LIFECYCLE_OPERATION_INVALID")
    directory = Path(control_root) / "setup-lifecycle-operations" / pending["id"]
    if not directory.exists():
        # Missing evidence is not evidence for the old controller lifecycle.
        # A generation or a distinct retained controller proves that route;
        # the same-selection local subtype cannot acquire it by losing its
        # entire proof parent (including after a process restart).
        if ("generation" not in guard and guard.get("controller") == record.get("current")
                and (record.get("current") or {}).get("layout") == "split_setup"):
            raise InstallationError("SETUP_LIFECYCLE_SOURCE_PROOF_MISSING")
        return None
    path = directory / "source.json"
    _plain_path(path)
    with windows.path_guard(path):
        if not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > _MAX_SETUP_SOURCE_PROOF_BYTES:
            raise InstallationError("SETUP_LIFECYCLE_SOURCE_PROOF_MISSING")
        try:
            proof = json.loads(path.read_bytes())
            if (set(proof) != {"proof_version", "nonce", "kind", "control_root", "source_raw"}
                    or proof["proof_version"] != "EMH_SETUP_LIFECYCLE_SOURCE_V1"
                    or not _identifier(proof["nonce"]) or proof["kind"] != pending["kind"]
                    or proof["control_root"] != _setup_control_identity(control_root)
                    or artifacts.digest_bytes(_canonical_record_bytes(proof))[:32] != pending["id"]):
                raise ValueError("unbound proof")
            source_raw = bytes.fromhex(proof["source_raw"])
            if len(source_raw) > _MAX_SETUP_SOURCE_RAW_BYTES:
                raise ValueError("source raw exceeds setup limit")
            source = json.loads(source_raw)
        except (ValueError, KeyError, TypeError, UnicodeError) as exc:
            raise InstallationError("SETUP_LIFECYCLE_SOURCE_PROOF_INVALID") from exc
    validate_setup_write_authority(source)
    expected = copy.deepcopy(source)
    expected["pending"] = copy.deepcopy(pending)
    del expected["guard"]["local_write"]
    expected["guard"].update(mode="WRITE_BLOCKED", revision=source["guard"]["revision"] + 1)
    if (record != expected or pending["stage"] != "intent"
            or pending["before"] != source["current"] or pending["target"] != source["current"]):
        raise InstallationError("SETUP_LIFECYCLE_SOURCE_PROOF_INVALID")
    return source


def _setup_control_identity(root):
    with windows.path_guard(root):
        info = Path(root).stat()
        return {"path": str(Path(root)), "device": info.st_dev, "inode": info.st_ino}


def _setup_lifecycle_transition(intent, before, after):
    pending, proposed = before["pending"], after["pending"]
    expected = copy.deepcopy(before)
    if intent == WriteIntent.V2_TRANSFER_REQUEST:
        if (_setup_lifecycle_source(before) is None or pending is not None
                or proposed is None or proposed["kind"] not in ("start", "stop")
                or proposed["before"] != before["current"] or proposed["target"] != before["current"]
                or proposed["stage"] != "intent"):
            raise InstallationError("SETUP_LIFECYCLE_OPERATION_INVALID")
        expected["pending"] = copy.deepcopy(proposed)
        del expected["guard"]["local_write"]
        expected["guard"]["mode"] = "WRITE_BLOCKED"
    elif (pending is not None and proposed is None
          and ((intent == WriteIntent.V2_TRANSFER_STOP and pending["kind"] == "stop")
               or (intent == WriteIntent.V2_TRANSFER_RESUME and pending["kind"] == "start"))):
        validate_setup_write_authority(after)
        expected["pending"] = None
        expected["guard"].update(mode="V2_WRITABLE", local_write=copy.deepcopy(after["guard"]["local_write"]))
    else:
        raise InstallationError("SETUP_LIFECYCLE_OPERATION_INVALID")
    expected["guard"]["revision"] = before["guard"]["revision"] + 1
    if expected != after:
        raise InstallationError("SETUP_LIFECYCLE_AUTHORITY_CHANGED")


def _setup_forward_source(record):
    """Reconstruct only the bound source for the unchanged steady validator."""
    source = copy.deepcopy(record)
    pending = source["pending"]
    source["pending"] = None
    source["guard"].pop("generation", None)
    source["guard"].update(mode="V2_WRITABLE", revision=pending["source_revision"],
                           local_write=copy.deepcopy(pending["source_authority"]))
    return source


def validate_setup_forward(record):
    p = record.get("pending")
    if (record.get("version") != VERSION_V2 or not isinstance(p, dict)
            or set(p) != {"id", "kind", "stage", "target", "source_authority",
                "source_revision", "source_control_sha256", "proof", "tunnel",
                "plans", "effects", "boot"}
            or p["kind"] != SETUP_FORWARD_KIND or not _identifier(p["id"])
            or p["stage"] not in ("prepared", "effects", "ready")
            or type(p["source_revision"]) is not int or p["source_revision"] < 1
            or not artifacts.valid_digest(p["source_control_sha256"])
            or p["target"] != record["current"]
            or record["guard"].get("mode") != "WRITE_BLOCKED"
            or record["guard"].get("operation") is not None
            or "local_write" in record["guard"]
            or not isinstance(p["plans"], dict)
            or set(p["plans"]) != {"gateway", "console", "tunnel"}
            or not isinstance(p["effects"], list) or len(p["effects"]) != 9):
        raise InstallationError("SETUP_FORWARD_INVALID")
    validate_setup_write_authority(_setup_forward_source(record))
    if artifacts.digest_bytes(_canonical_record_bytes(_setup_forward_source(record))) != p["source_control_sha256"]:
        raise InstallationError("SETUP_FORWARD_SOURCE_CONFLICT")
    states = []
    for effect, (action, role) in zip(p["effects"],
            ((a, r) for a in ("register", "enable", "start")
             for r in ("gateway", "console", "tunnel"))):
        if (not isinstance(effect, dict) or set(effect) != {"action", "role", "state", "before"}
                or effect["action"] != action or effect["role"] != role
                or effect["state"] not in ("planned", "intent", "observed")):
            raise InstallationError("SETUP_FORWARD_EFFECT_INVALID")
        states.append(effect["state"])
    # A single ordered operation: one in-flight effect, no skipped predecessors.
    remaining = states[states.count("observed"):]
    if (states[:states.count("observed")] != ["observed"] * states.count("observed")
            or remaining not in (["planned"] * len(remaining),
                ["intent"] + ["planned"] * (len(remaining) - 1))
            or (p["stage"] == "ready") != (not remaining)
            or p["stage"] == "prepared" and any(s != "planned" for s in states)):
        raise InstallationError("SETUP_FORWARD_EFFECT_ORDER_INVALID")


def validate_setup_completion(record):
    value = record["setup_full_completion"]
    if (record.get("version") != VERSION_V2 or not isinstance(value, dict)
            or set(value) != {"operation_id", "source_control_sha256", "source_authority_sha256",
                "source_revision", "proof_sha256", "generation_sha256", "effects_sha256"}
            or not _identifier(value["operation_id"])
            or type(value["source_revision"]) is not int or value["source_revision"] < 1
            or any(not artifacts.valid_digest(value[k]) for k in value
                   if k not in ("operation_id", "source_revision"))):
        raise InstallationError("SETUP_FORWARD_COMPLETION_INVALID")



def validate_guard(record):
    guard = record["guard"]
    if (not isinstance(guard, dict) or set(guard) not in ({
            "controller", "production", "mode", "revision", "operation"}, {
            "controller", "production", "mode", "revision", "operation", "generation"}, {
            "controller", "production", "mode", "revision", "operation", "local_write"})
            or guard["mode"] not in WRITE_MODES or type(guard["revision"]) is not int
            or guard["revision"] < 1 or record["current"] is None):
        raise InstallationError("CONTROL_GUARD_INVALID")
    if "local_write" in guard:
        validate_setup_write_authority(record)
    if "generation" in guard:
        try:
            generations.validate_host_contract(guard["generation"])
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(exc.code) from exc
        pending = record.get("pending")
        bound = (pending["target"] if isinstance(pending, dict)
                 and pending.get("kind") == "rollout" else record["current"])
        gateway_identity = (pending["retirement"].get("task_target")
            if isinstance(pending, dict) and pending.get("kind") == "rollout"
            else guard["controller"]["task_identity"])
        if guard["mode"] != "LEGACY_ACTIVE" and (
                guard["generation"]["selected_manifest_sha256"]
                != bound["artifact"]["manifest_sha256"]
                or guard["generation"]["controller_artifact"]
                != guard["controller"]["artifact"]
                or guard["generation"]["tasks"]["gateway"] != {
                    "name": guard["controller"]["task_name"],
                    "identity": gateway_identity}):
            raise InstallationError("PRODUCTION_GENERATION_BINDING_CONFLICT")
    validate_selection(guard["controller"])
    if guard["production"] != production_binding(record["current"]):
        raise InstallationError("PRODUCTION_BINDING_CONFLICT")
    controller, application = guard["controller"], record["current"]
    if (controller["task_name"] != application["task_name"]
            or controller["task_identity"] != application["task_identity"]):
        raise InstallationError("CONTROLLER_TASK_CONFLICT")
    operation = guard["operation"]
    if operation is not None:
        if (not isinstance(operation, dict) or set(operation) != {
                "id", "before", "expected_after_sha256", "expected_physical_class"}
                or not _identifier(operation["id"])
                or not artifacts.valid_digest(operation["expected_after_sha256"])
                or operation["expected_physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT"
                or not isinstance(operation["before"], dict)):
            raise InstallationError("CONTROL_GUARD_OPERATION_INVALID")
        pending = record.get("pending")
        if pending and pending.get("kind") == "rollout" and operation["id"] != pending["id"]:
            raise InstallationError("ROLLOUT_OPERATION_IDENTITY_CONFLICT")


def v3_pristine(record):
    """True only when control schema is V3 but NO generation fact is established.

    Every generation-bearing slot must be absent at once.  A partial-generation
    shape (e.g. active set while installed is null) is NOT pristine.
    """
    current = record.get("current_generation")
    guard = record.get("guard")
    return (record.get("version") == VERSION_V3
            and isinstance(current, dict)
            and current.get("installed_generation_id") is None
            and current.get("active_generation_id") is None
            and record.get("accepted_baseline") is None
            and record.get("rollback_target") is None
            and record.get("pending") is None
            and isinstance(guard, dict)
            and guard.get("generation") is None
            and guard.get("operation") is None)


#: V3 control guard key set.  Frozen at six keys for the pristine schema.
V3_CONTROL_GUARD_KEYS = frozenset((
    "controller", "production", "mode", "revision", "generation", "operation"))


def validate_pristine_v3_control_record(record):
    """Validate the COMPLETE persisted pristine V3 control record.

    P6-B0 scope boundary: the production reader accepts a V3 control record ONLY
    while it carries no generation authority.  "Pristine" is not merely the
    absence of generation facts -- it is a closed, fully validated control shape:

    * the legacy authority fields (owner_sid / release_floor / current) are
      mandatory and validated exactly as for V1/V2;
    * every generation-bearing slot is null;
    * ``guard.mode`` is exactly WRITE_BLOCKED -- the first V3 exists to carry
      schema, never to grant writability, so V3_WRITABLE and RECOVERY_REQUIRED
      are both refused until W3 wires a lifecycle that may produce them.

    The generation/accepted-baseline/rollback-target contract is expressed by
    the separate P6-A validator ``validate_generation_state_v3``, which remains
    reserved for the future W1/W2/W3 consumers.  P6-B0 never routes an
    authority-bearing V3 through this function.
    """
    if record.get("version") != VERSION_V3 or not v3_pristine(record):
        raise InstallationError("V3_GENERATION_AUTHORITY_NOT_ENABLED")
    guard = record["guard"]
    if (set(guard) != V3_CONTROL_GUARD_KEYS
            or guard.get("mode") != "WRITE_BLOCKED"
            or type(guard.get("revision")) is not int or guard["revision"] < 1
            or guard.get("generation") is not None
            or guard.get("operation") is not None
            or record.get("current") is None):
        raise InstallationError("V3_GENERATION_AUTHORITY_NOT_ENABLED")
    validate_selection(guard["controller"])
    if guard["production"] != production_binding(record["current"]):
        raise InstallationError("PRODUCTION_BINDING_CONFLICT")
    controller, application = guard["controller"], record["current"]
    if (controller["task_name"] != application["task_name"]
            or controller["task_identity"] != application["task_identity"]):
        raise InstallationError("CONTROLLER_TASK_CONFLICT")
    return record


def require_v1_or_v2_control(record, code="V3_NOT_SUPPORTED_BY_V2_GUARD_LIFECYCLE"):
    """Refuse a V3 record at a V1/V2-only lifecycle entry point.

    Extending the reader to recognise V3 gave every legacy mutating consumer a
    previously unreachable input.  Each such consumer must therefore reject V3
    explicitly BEFORE it mutates anything, rather than relying on the reader.
    """
    require_no_migration_intent(record)
    if record is not None and record.get("version") == VERSION_V3:
        if classify_control_record(record) == "V3_ACCEPTED_CONTROL":
            raise InstallationError(V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED)
        raise InstallationError(code)
    return record


def validate_accepted_v3_control_record(record):
    """Validate W2 history without granting generation or effect authority."""
    baseline = record.get("accepted_baseline")
    required = {"contract_version", "accepted_operation_id",
                "source_control_raw_sha256", "source_control_file_identity",
                "control_root_identity", "control_core_sha256", "selection_id",
                "selected_generation_id", "generation_state",
                "accepted_control_revision", "w1_proof"}
    if (record.get("version") != VERSION_V3 or not isinstance(baseline, dict)
            or set(baseline) != required
            or baseline.get("contract_version") != W2_ACCEPTED_CONTROL_VERSION
            or not _identifier(baseline.get("accepted_operation_id"))
            or not artifacts.valid_digest(baseline.get("source_control_raw_sha256"))
            or not artifacts.valid_digest(baseline.get("control_core_sha256"))
            or not artifacts.valid_digest(baseline.get("selected_generation_id"))
            or not isinstance(baseline.get("source_control_file_identity"), dict)
            or set(baseline["source_control_file_identity"]) != {
                "volume", "file_index", "usn"}
            or not isinstance(baseline.get("control_root_identity"), dict)
            or set(baseline["control_root_identity"]) != {
                "volume", "file_index", "owner_sid"}
            or baseline["control_root_identity"]["owner_sid"] != record.get("owner_sid")
            or baseline.get("selection_id") != (record.get("current") or {}).get("selection_id")
            or type(baseline.get("accepted_control_revision")) is not int
            or baseline["accepted_control_revision"] < 1
            or baseline.get("generation_state") != {
                "installed_generation_id": None, "active_generation_id": None,
                "guard_generation": None}):
        raise InstallationError("V3_ACCEPTED_CONTROL_INVALID")
    core = copy.deepcopy(record)
    core["accepted_baseline"] = None
    validate_pristine_v3_control_record(core)
    if hashlib.sha256(_canonical_record_bytes(core)).hexdigest() != baseline["control_core_sha256"]:
        raise InstallationError("V3_ACCEPTED_CONTROL_CORE_MISMATCH")
    try:
        generations.validate_w1_proof(baseline["w1_proof"])
    except generations.GenerationConvergenceError as exc:
        raise InstallationError(exc.code) from exc
    proof = baseline["w1_proof"]
    if (proof["compatibility"] != "COMPATIBLE"
            or proof["selection_id"] != baseline["selection_id"]
            or proof["selected_generation_id"] != baseline["selected_generation_id"]
            or proof["control_preimage_raw_sha256"] != baseline["source_control_raw_sha256"]
            or proof["control_core_sha256"] != baseline["control_core_sha256"]):
        raise InstallationError("V3_ACCEPTED_CONTROL_PROOF_MISMATCH")
    return record


def require_no_migration_intent(record):
    """Fence ordinary effects from the dedicated transitional control subtype."""
    from . import root_relocation
    root_relocation.require_writable(record)
    if record is not None and "migration" in record:
        validate_migration_intent(record)
        raise InstallationError("MIGRATION_OPERATION_ACTIVE")
    return record


def require_no_migration_claim_on_disk(control_root):
    """Narrow artifact fence: inspect the raw record only for migration authority.

    Materialization historically did not require a valid installation record.
    An unrelated, parseable legacy/unsupported shape therefore remains outside
    this fence.  A record claiming migration must pass its exact validator before
    we refuse it; unreadable/corrupt bytes cannot safely exclude a claim.
    """
    record = read_record(Path(control_root) / RECORD)
    if isinstance(record, dict) and "root_relocation" in record:
        from .root_relocation import require_writable, check_control_location
        check_control_location(record, control_root)
        require_writable(record)
    if record is not None and "migration" in record:
        validate_migration_intent(record, control_root=control_root)
        raise InstallationError("MIGRATION_OPERATION_ACTIVE")


def recovery_decision(record, facts):
    """Pure decision over validated pending plus fresh, bounded observations.

    A report is not executable authority. Both plan and resume call this model;
    resume never accepts a caller-supplied report or an observation cache.
    Steps after a mutation remain conditional on fresh full-identity/readiness
    gates. Unknown observations have no mutation plan.
    """
    pending = record and record['pending']
    if pending and pending.get('kind') not in ('start', 'stop', 'uninstall', 'transfer'):
        raise InstallationError('RECOVERY_PENDING_ACTIVE' if pending.get('kind')
                                == SELECTED_ARTIFACT_RECOVERY_KIND
                                else 'CONTROL_PENDING_INVALID')
    target = pending and pending['target']
    result = {'status': 'BLOCKED', 'reason_code': None,
        'operation_id': pending and pending['id'],
        'selection_id': target and target['selection_id'],
        'stage': pending and pending['stage'],
        'current_state': copy.deepcopy(facts), 'recognized_pending': bool(pending),
        'expected_target': copy.deepcopy(target), 'preconditions': [],
        'blockers': [], 'required_mutations': [], 'steps': [],
        'forbidden_mutations': ['CREATE_NEW_OPERATION', 'CREATE_NEW_SELECTION',
            'REWRITE_TARGET', 'MOVE_PERSISTENT_ROOTS', 'CHANGE_CREDENTIAL', 'OPERATE_TUNNEL'],
        'plan_is_authorization': False, 'subsequent_gates_recomputed': True,
        'security_side_effect_on_execution_conflict': 'POSSIBLE_OR_OBSERVED',
        'automatic_restore_descriptor': False}
    def block(reason):
        result.update(reason_code=reason, blockers=[reason], recovery_class='BLOCKED')
        return result
    if facts.get('error'):
        return block(facts['error'])
    if not pending:
        result.update(status='NO_PENDING_OPERATION', recovery_class='NO_PENDING_OPERATION')
        return result
    kind, stage = pending['kind'], pending['stage']
    task = facts['task']
    target_present = bool(task and (task['identity'] == target['task_identity']
        or task.get('definition_identity') == target['task_identity']))
    exact = bool(task and task['identity'] == target['task_identity'])
    old = pending['before'] or pending['retirement'].get('legacy')
    old_present = bool(task and old and task['identity'] == old['task_identity'])
    if kind in ('start', 'transfer') and facts['planned_identity'] != target['task_identity']:
        return block('TASK_SECURITY_PLAN_CONFLICT')
    if stage == 'selected' or kind == 'start':
        if not target_present:
            return block('OWNERSHIP_CONFLICT')
    elif not target_present and not old_present and not (task is None and (old is None or kind == 'uninstall')):
        return block('OWNERSHIP_CONFLICT')
    if (target_present and kind == 'transfer') or task is None:
        if facts['old_process'] != 'ABSENT':
            return block('UNREGISTERED_LIVE_PROCESS')
    if old_present and not target_present and facts['old_process'] == 'OTHER_INCARNATION':
        return block('RETIREMENT_INCARNATION_CONFLICT')
    active = bool(task and (task['instances'] or task['state'] in (2, 4)))
    if exact and facts['runtime_status'] not in ('RUNNING', 'INSTALLED_STOPPED'):
        return block('TASK_PROCESS_LISTENER_CORRELATION')
    if active and facts['runtime_status'] != 'RUNNING':
        return block('TASK_PROCESS_LISTENER_CORRELATION')
    if old_present and active and kind != 'start' and not facts['retirement_correlated']:
        return block('RETIREMENT_INCARNATION_CONFLICT')
    if facts['listeners'] and facts['runtime_status'] != 'RUNNING':
        return block('LISTENER_OWNERSHIP_CONFLICT')
    if not active and facts['runtime_owner_active']:
        return block('RUNTIME_OWNER_STILL_ACTIVE')
    if not exact and target_present:
        if kind != 'transfer' or not facts['security_recovery_approved']:
            return block('TASK_SECURITY_RECOVERY_NOT_AUTHORIZED')
    steps = []
    if stage == 'intent' and kind != 'start':
        if old_present and (kind != 'transfer' or not target_present):
            steps.append('RETIRE_PREDECESSOR')
        if kind == 'uninstall':
            if task is not None:
                steps.append('DELETE_TARGET_TASK')
            steps += ['REMOVE_MATCHING_LOCATOR', 'COMMIT_UNINSTALL']
        elif kind == 'stop':
            steps.append('COMMIT_STOP')
        else:
            if not target_present:
                steps.append('REGISTER_TARGET_DEFINITION')
            if target_present and not exact:
                steps.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
            steps += ['VERIFY_FULL_TARGET_IDENTITY', 'PERSIST_SELECTED']
    if kind in ('start', 'transfer'):
        if stage == 'selected' and not exact:
            steps.append('APPLY_PLANNED_SECURITY_DESCRIPTOR')
        steps.append('VERIFY_FULL_TARGET_IDENTITY')
        if not task or not task['enabled']:
            steps.append('ENABLE_TARGET')
        if not active:
            steps.append('START_TARGET')
        steps += ['VERIFY_READINESS', 'COMMIT_OPERATION']
    result.update(status='RECOVERY_PLAN', recovery_class=(
        'SECURITY_RECONCILIATION_REQUIRED' if 'APPLY_PLANNED_SECURITY_DESCRIPTOR' in steps
        else 'PENDING_RECOVERY'), steps=steps,
        required_mutations=[step for step in steps if not step.startswith('VERIFY_')],
        preconditions=['VALIDATED_PENDING', 'FRESH_TASK_OBSERVATION',
            'PROCESS_LISTENER_CORRELATION', 'PROTECTED_ARTIFACT_AND_ROOTS'],
        target={'definition': 'EXACT_PENDING_TARGET' if target_present else 'PREDECESSOR_OR_ABSENT',
            'security': 'EXACT' if exact else ('RECONCILIATION_REQUIRED' if target_present else 'REGISTRATION_REQUIRED'),
            'enabled': task and task['enabled'], 'running_instances': len(task['instances']) if task else 0},
        retirement={'old_process_present': facts['old_process'] != 'ABSENT',
            'legacy_retired': bool(pending['retirement'].get('legacy') and facts['old_process'] == 'ABSENT')})
    result['explicitly_not_required'] = result['forbidden_mutations'] + [
        name for name in ('REGISTER_TARGET_DEFINITION', 'RETIRE_PREDECESSOR') if name not in steps]
    result['conditional_steps'] = (['REOBSERVE_REGISTERED_TARGET',
        'APPLY_PLANNED_SECURITY_DESCRIPTOR_IF_APPROVED_MISMATCH']
        if 'REGISTER_TARGET_DEFINITION' in steps else [])
    return result


@contextmanager
def selected_cli_migration_mode(read_only):
    """Pass parsed CLI intent internally without changing the route callback's call shape."""
    token = _SELECTED_CLI_MIGRATION_READ_ONLY.set(read_only is True)
    try:
        yield
    finally:
        _SELECTED_CLI_MIGRATION_READ_ONLY.reset(token)


def selected_cli_routes(carrier_root, *, control_root=None, migration_read_only=None):
    """Read-only route selection for installed CLI; source checkout stays source.

    An unselected artifact must not silently initialize stores next to its code.
    Setup/preflight/installation commands pass their own explicit roots instead.
    """
    carrier = Path(carrier_root)
    if not (carrier / "runtime-manifest.json").is_file():
        return None
    if control_root is None:
        # When an installed carrier lives under <control_root>/artifacts/<sha256>
        # and the default user control root has no committed selection record
        # (e.g. relocated G:\ installation), resolve its owning control root.
        default_root = default_control_root()
        if not (default_root / RECORD).is_file():
            resolved_carrier = carrier.resolve()
            if (resolved_carrier.parent.name.lower() == "artifacts"
                    and (resolved_carrier.parent.parent / RECORD).is_file()):
                control_root = resolved_carrier.parent.parent
            elif not default_root.is_dir():
                raise InstallationError("CONTROL_ROOT_NOT_FOUND")
    if control_root is not None:
        if not Path(control_root).is_dir():
            raise InstallationError("CONTROL_ROOT_NOT_FOUND")
        # Validate the existing Owner-bound record without constructing the
        # default Scheduler, then use its original private COM cache API.
        probe = Installation(control_root, scheduler=object())
        record = probe.read()
        read_only = (_SELECTED_CLI_MIGRATION_READ_ONLY.get()
                     if migration_read_only is None else migration_read_only)
        if not read_only:
            require_no_migration_intent(record)
        selection = record and record["current"]
        if (not selection or windows.path_key(selection["roots"]["install_root"])
                != windows.path_key(carrier) or record["pending"] is not None):
            raise InstallationError("CLI_INSTALLATION_NOT_COMMITTED")
        windows.ensure_cache_context(control_root=probe.root)
    installation = Installation(control_root)
    if not installation.root.is_dir():
        raise InstallationError("CONTROL_ROOT_NOT_FOUND")
    with windows.path_guard(installation.root):
        record = installation.read()
        if migration_read_only is None:
            migration_read_only = _SELECTED_CLI_MIGRATION_READ_ONLY.get()
        if not migration_read_only:
            require_no_migration_intent(record)
        selection = record and record["current"]
        if (not selection or windows.path_key(selection["roots"]["install_root"])
                != windows.path_key(carrier) or record["pending"] is not None):
            raise InstallationError("CLI_INSTALLATION_NOT_COMMITTED")
        installation._verify(selection)
        roots = _roots(selection)
        from .paths import ResolvedEmhRoots
        for key, value in roots.release_environment().items():
            os.environ[key] = value
        if selection["layout"] == "legacy":
            return None
        return ResolvedEmhRoots.resolve(state_root=roots.runtime_root.parent,
            install_root=roots.install_root, resource_root=roots.resource_root,
            data_root=roots.data_root, run_root=roots.runtime_root, config_root=roots.config_root)


def _daily_runtime_epoch(root, contract):
    # Control and lifecycle records are independently mutable. Read raw content,
    # including absence, at both boundaries. No timestamp is a proof.
    paths = [root / name for name in (RUNTIME_RECORD_V2, RUNTIME_RECORD, LAUNCH_INTENT)]
    paths.append(Path(contract["tunnel_restart"]["runtime_attestation_locator"]))
    return (_control_snapshot_digest(root), *(lifecycle_record_digest(path) for path in paths))


# Only the measured gateway worker installs a numeric phase recorder.
_gateway_phases = ContextVar("emh_gateway_phases", default=lambda name: None)


def _daily_native_gateway(root, record):
    mark = _gateway_phases.get()
    mark("com_open")
    import pythoncom
    pythoncom.CoInitialize()
    try:
        # No apartment-bound scheduler, callback, lease, or context is shared.
        mark("manager_init")
        manager = Installation(root)
        try:
            mark("other")
            return manager.observe_v2(record)
        finally:
            mark("com_close")
            del manager
    finally:
        mark("com_close")
        pythoncom.CoUninitialize()


def _receipt_gateway_observers():
    """Reuse the resident's immutable launch binding within one registered request."""
    bound = ContextVar("emh_receipt_controller_observation", default=None)

    @contextmanager
    def scope(root):
        owner = _execution_identity()
        live = True
        prior = None

        def observe(native_root, record):
            nonlocal prior
            if native_root != root or not live:
                return _daily_native_gateway(native_root, record)
            mark = _gateway_phases.get()
            contract = record["guard"]["generation"]
            mark("epoch_open")
            epoch = _daily_runtime_epoch(root, contract)
            mark("com_open")
            import pythoncom
            manager = None
            pythoncom.CoInitialize()
            try:
                mark("manager_init")
                manager = Installation(root)
                mark("prior_check")
                if prior is not None and prior[0] == epoch and manager.read() == record:
                    status = prior[1]
                    mark("task_query")
                    task = manager.scheduler.observe(record["guard"]["controller"]["task_name"])
                    mark("prior_check")
                    if (_daily_gateway_still_selected(manager, record, status, task)
                            and _daily_runtime_epoch(root, contract) == epoch and manager.read() == record):
                        # The caller independently verifies the complete current application and
                        # controller directories during this very observation. The identical
                        # anchored manifest therefore still selects the same launch template.
                        return copy.deepcopy(status)
                mark("other")
                observed = manager.observe_v2(record)
                mark("epoch_close")
                prior = ((epoch, copy.deepcopy(observed)) if observed.get("status") == "RUNNING"
                         and _daily_runtime_epoch(root, contract) == epoch else None)
                return observed
            finally:
                mark("com_close")
                del manager
                pythoncom.CoUninitialize()

        token = bound.set((owner, observe))
        try:
            yield
        finally:
            live = False
            prior = None
            bound.reset(token)

    def reader():
        current = bound.get()
        if current is not None and current[0] == _execution_identity():
            return current[1]
        return _daily_native_gateway
    return scope, reader


receipt_controller_observation, _receipt_gateway_reader = _receipt_gateway_observers()


def _receipt_phase(name):
    if os.environ.get("EMH_PIPELINE_TELEMETRY") != "1":
        return nullcontext()
    from .bootstrap import _generation_phase
    return _generation_phase(name)


def _receipt_generation_scopes():
    current = ContextVar("emh_registered_receipt_generation", default=None)

    def for_gateway():
        # One gateway instance retains one fully observed, selected generation.
        # The native reader semaphore serializes access to this private baseline.
        baseline = None

        def changed(reason, *, tunnel=False, conflict=False, census=None):
            remote = generations.remote_tunnel_report("CONFLICT" if conflict else "UNKNOWN", reason)
            if census:
                remote["process_inventory"] = census
            return {"status": "NOT_READY", "reason_code": reason, "selected_generation": None,
                    "blockers": [reason], "carriers": {}, "legacy_lifecycle_disabled": False,
                    "observation_errors": [{"role": "tunnel" if tunnel else "receipt", "code": reason}],
                    "remote_tunnel": remote}

        def reobserve(manager, record, verify_resident, readers):
            contract = record["guard"]["generation"]
            expected_tasks = baseline["tasks"]
            runtime = baseline["runtime"]
            try:
                tasks = manager.scheduler.observe_many(expected_tasks)
                if tasks != expected_tasks:
                    # An already changed deployment needs the original classifier
                    # (including the established local-only offline allowance).
                    return None
                # Only independent read-only evidence leaves the Owner thread.
                from .bootstrap import _submit_receipt_reader
                disk = _submit_receipt_reader(readers, "release", _receipt_release_matches, manager, record)
                tunnel_task = tasks[contract["tasks"]["tunnel"]["name"]]
                census = {}
                roles = _submit_receipt_reader(readers, "roles", _receipt_running_roles_match,
                    manager.root, record, runtime, tunnel_task, baseline["epoch"], census.update)
                for name, identity in contract["legacy_tasks"].items():
                    if identity is not None and tasks[name] is None:
                        if name not in RETIRED_ABSENCE_ALLOWED_LEGACY_TASKS or not manager.scheduler.observe_retired_absence(name):
                            return changed("PRODUCTION_RETIRED_TASK_OBSERVATION_CHANGED")
                if manager.read() != record:
                    return changed("PRODUCTION_CONTROL_CHANGED")
                if not disk.result():
                    return changed("PRODUCTION_DEPENDENCY_OBSERVATION_CHANGED", tunnel=True)
                mismatch = roles.result()
                if mismatch is not None:
                    tunnel = mismatch.startswith("TUNNEL_")
                    return changed(mismatch, tunnel=tunnel, conflict=tunnel and mismatch.endswith("CONFLICT"), census=census)
                if verify_resident is not None:
                    verify_resident(copy.deepcopy(runtime))
                if manager.scheduler.observe_many(expected_tasks) != tasks:
                    return changed("PRODUCTION_TASK_OBSERVATION_CHANGED")
                remote = generations.remote_tunnel_report("SELECTED_RUNTIME", "SELECTED_TUNNEL_PROCESS_MATCH")
                if not _daily_tunnel_inventory_matches(contract, remote, census.update):
                    return changed("PRODUCTION_TUNNEL_OBSERVATION_CHANGED", tunnel=True, census=census)
                if (windows.listener_pids(record["current"]["port"]) != [runtime["process"]["pid"]]
                        or _daily_runtime_epoch(manager.root, contract) != baseline["epoch"]):
                    return changed("PRODUCTION_CONTROL_CHANGED")
                status = generations.evaluate_convergence(contract, copy.deepcopy(baseline["carriers"]))
                return {**status, "observation_errors": [], "remote_tunnel": remote}
            except InstallationError:
                raise
            except Exception:
                return changed("PRODUCTION_RECEIPT_OBSERVATION_UNAVAILABLE")

        def observe(manager, record, verify_resident, readers):
            nonlocal baseline
            contract = record["guard"]["generation"]
            if (baseline is not None and manager.root == baseline["root"] and record == baseline["record"]
                    and not generations.wants_poll_diagnostics()):
                try:
                    opened = _daily_runtime_epoch(manager.root, contract)
                except (OSError, InstallationError, windows.WindowsInstallationError):
                    baseline = None
                    return changed("PRODUCTION_RECEIPT_OBSERVATION_UNAVAILABLE")
                if opened == baseline["epoch"]:
                    with _receipt_phase("reobserve"):
                        ready = reobserve(manager, record, verify_resident, readers)
                    if ready is not None:
                        if ready["status"] != "CONVERGED":
                            baseline = None
                        return ready
            baseline = None
            witnesses = []
            with _receipt_phase("full"):
                result = manager._observe_generation(record, verify_resident, readers, capture=witnesses.append)
            if witnesses:
                baseline = witnesses[0]
            return result

        @contextmanager
        def scope(root):
            owner = _execution_identity()
            active = True
            def reader(manager, record, verify_resident, readers):
                if (active and root == manager.root and owner == _execution_identity()
                        and type(manager) is Installation and type(manager.scheduler) is windows.Scheduler
                        and getattr(manager._observe_generation, "__func__", None) is Installation._observe_generation):
                    return observe(manager, record, verify_resident, readers)
                with _receipt_phase("full"):
                    return manager._observe_generation(record, verify_resident, readers)
            token = current.set(reader)
            try:
                with receipt_controller_observation(root):
                    yield
            finally:
                active = False
                current.reset(token)
        return scope

    def dispatch(manager, record, verify_resident):
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="emh-observe") as readers:
            observer = current.get()
            if observer is None:
                with _receipt_phase("full"):
                    return manager._observe_generation(record, verify_resident, readers)
            return observer(manager, record, verify_resident, readers)

    return for_gateway, dispatch


gateway_receipt_observations, _observe_registered_receipt = _receipt_generation_scopes()


def _receipt_release_matches(manager, record):
    # The first full observation also verified the carrier-member mapping and
    # the launch template. The anchored manifest and entire file set are
    # authenticated again here; only those pure derivations are reused.
    selection = record["current"]
    manager._verify(selection)
    path = _roots(selection).install_root / "console/console_runtime/installation.py"
    windows.assert_no_alternate_streams(path)
    contract = record["guard"]["generation"]
    expected = contract["tunnel_dependencies"]
    return generations.observe_external_dependencies(
        expected, dependency_root=contract["tunnel_dependency_root"]) == [dict(item, status="MATCH") for item in expected]


def _receipt_running_roles_match(root, record, runtime, tunnel_task, epoch, report_difference=None):
    """Read the four selected processes in one native observation without exporting their arguments."""
    import pythoncom
    pythoncom.CoInitialize()
    try:
        contract = record["guard"]["generation"]
        restart = contract["tunnel_restart"]
        marker = Path(restart["runtime_attestation_locator"])
        with windows.dependency_file_guard(marker):
            evidence = read_lifecycle_record(marker, expected_sha256=epoch[-1])
        intent = read_lifecycle_record(root / LAUNCH_INTENT, expected_sha256=epoch[-2])
        if not isinstance(evidence, dict) or not isinstance(intent, dict):
            return "PRODUCTION_RUNTIME_EVIDENCE_UNAVAILABLE"
        controller, gateway = runtime["controller"], runtime["process"]
        wrapper_pid, client_pid = evidence["wrapper_pid"], evidence["child_pid"]
        expected_client = _attested_child_identity(evidence["child_identity"])
        if (expected_client is None or expected_client["pid"] != client_pid
                or expected_client["parent_pid"] != wrapper_pid
                or [instance["engine_pid"] for instance in tunnel_task["instances"]] != [wrapper_pid]):
            return "TUNNEL_LIVE_PROOF_CONFLICT"
        ids = (controller["pid"], gateway["pid"], wrapper_pid, client_pid)
        if len(set(ids)) != len(ids):
            return "PRODUCTION_PROCESS_IDENTITY_CONFLICT"
        with ExitStack() as pins:
            handles = {pid: pins.enter_context(windows.ProcessHandle(pid)) for pid in ids}
            if any(proc.exited() for proc in handles.values()):
                return "PRODUCTION_RESIDENT_PROCESS_EXITED"
            wrapper = handles[wrapper_pid].identity()
            child = handles[client_pid].identity()
            if handles[controller["pid"]].identity() != controller or handles[gateway["pid"]].identity() != gateway:
                return "PRODUCTION_GATEWAY_IDENTITY_CONFLICT"
            if (wrapper["creation_time"] != evidence["wrapper_creation_time"]
                    or wrapper["owner_sid"] != windows.current_sid()
                    or windows.path_key(wrapper["executable"]) != windows.path_key(
                        Path(restart["selected_runtime_root"]) / restart["interpreter"])
                    or any(child[k] != expected_client[k] for k in ("pid", "creation_time", "owner_sid", "executable"))):
                return "TUNNEL_LIVE_PROOF_CONFLICT"
            wrappers, clients = windows.tunnel_process_inventory()
            if wrappers != {wrapper_pid} or clients != {client_pid}:
                if report_difference is not None:
                    report_difference(_tunnel_process_difference(wrappers, clients, {wrapper_pid}, {client_pid}))
                return "TUNNEL_PROCESS_SET_CONFLICT"
            rows = windows.selected_process_details(ids)
            actions = tunnel_task["actions"]
            if (len(actions) != 1 or not _argv_matches(rows[wrapper_pid]["argv"], [actions[0]["path"], *actions[0]["arguments"]])
                    or rows[client_pid]["parent_pid"] != wrapper_pid):
                return "TUNNEL_WRAPPER_BINDING_CONFLICT"
            if (rows[gateway["pid"]]["parent_pid"] != controller["pid"]
                    or not _argv_matches(rows[controller["pid"]]["argv"], controller_launch_spec(record["guard"]["controller"], root))
                    or not _argv_matches(rows[gateway["pid"]]["argv"], intent["expected_child_spec"])
                    or windows.listener_pids(record["current"]["port"]) != [gateway["pid"]]
                    or any(proc.exited() for proc in handles.values())):
                return "PRODUCTION_GATEWAY_OBSERVATION_CHANGED"
            return None
    finally:
        pythoncom.CoUninitialize()


def _daily_tunnel_inventory_matches(contract, remote, report_difference=None):
    if not isinstance(remote, dict) or remote.get("state") not in ("OFFLINE", "SELECTED_RUNTIME"):
        return False
    wrappers, clients = windows.tunnel_process_inventory()
    metadata = read_lifecycle_record(Path(contract["tunnel_restart"]["runtime_attestation_locator"]))
    if remote["state"] == "OFFLINE":
        if (wrappers or clients) and report_difference is not None:
            report_difference(_tunnel_process_difference(wrappers, clients, set(), set()))
        return metadata is None and not wrappers and not clients
    if (not isinstance(metadata, dict) or type(metadata.get("wrapper_pid")) is not int
            or type(metadata.get("child_pid")) is not int):
        return False
    if wrappers != {metadata["wrapper_pid"]} or clients != {metadata["child_pid"]}:
        if report_difference is not None:
            report_difference(_tunnel_process_difference(wrappers, clients, {metadata["wrapper_pid"]}, {metadata["child_pid"]}))
        return False
    with windows.ProcessHandle(metadata["wrapper_pid"]) as outer, windows.ProcessHandle(metadata["child_pid"]) as child:
        child_expected = _attested_child_identity(metadata["child_identity"])
        live_child = child.identity()
        return (not outer.exited() and not child.exited() and child_expected is not None
                and outer.identity()["creation_time"] == metadata["wrapper_creation_time"]
                and all(live_child[key] == child_expected[key]
                        for key in ("pid", "creation_time", "owner_sid", "executable")))


def _daily_gateway_still_selected(manager, record, observed, closing_task):
    if observed.get("status") != "RUNNING":
        return False
    controller, child = observed["controller"], observed["process"]
    with windows.ProcessHandle(controller["pid"]) as first, windows.ProcessHandle(child["pid"]) as second:
        intent = read_lifecycle_record(manager.root / LAUNCH_INTENT)
        if (not isinstance(intent, dict) or not intent.get("expected_child_spec")
                or first.exited() or second.exited()
                or first.identity() != controller or second.identity() != child):
            return False
        expected_parent = controller_launch_spec(record["guard"]["controller"], manager.root)
        current_parent = windows.process_details(first.pid)
        current_child = windows.process_details(second.pid)
        return (current_child["parent_pid"] == first.pid
                and _argv_matches(current_parent["argv"], expected_parent)
                and _argv_matches(current_child["argv"], intent["expected_child_spec"])
                and windows.listener_pids(record["current"]["port"]) == [child["pid"]]
                and closing_task == observed["task"]
                and not first.exited() and not second.exited())


def _require_resident_process_binding(manager, record, executable):
    # observe_v2 proves the complete task/controller/child/launch-intent and
    # incarnation binding. A transport label or an interpreter name is not proof.
    observed = manager.observe_v2(record)
    _check_observed_resident(manager, record, executable, observed)


def _check_observed_resident(manager, record, executable, observed):
    with windows.ProcessHandle(os.getpid()) as process:
        identity = process.identity()
        if (process.exited() or observed.get("status") != "RUNNING"
                or observed.get("process") != identity
                or windows.path_key(identity["executable"]) != windows.path_key(executable)
                or manager.read() != record):
            raise InstallationError("RESIDENT_PROCESS_BINDING_MISMATCH")


def require_local_cli_write_generation(path, *, carrier_root, executable,
                                       launcher, module_origins,
                                       require_cli_launcher=True, request_preflight=False):
    """Require exact selected-generation binding for a production CLI write.

    Isolated TEMP stores remain outside the production Selection contract.  A
    real production Candidate path must first pass the existing writable guard,
    then the same live convergence contract used by resident production writes.
    """
    context = None
    # Receipt ingress precedes binding its first attempt. At this point perform
    # generation verification only; no Candidate mutation capability is issued.
    # The exact request fingerprint is still checked by gateway_attempt_scope.
    if request_preflight:
        root = Path(_explicit_control_root() or default_control_root())
        if root.exists():
            with windows.path_guard(root):
                observed = Installation(root, scheduler=object()).read()
            pending = observed and observed.get("pending")
            if (observed and observed.get("version") == VERSION_V2
                    and pending and (pending.get("kind") == "rollout" and pending.get("stage") == "first_write_admission_open" or upgrade.own_pending(observed) and pending.get("stage") == "ADMISSION_OPEN")
                    and observed["guard"]["mode"] == "V2_WRITABLE"
                    and not pending["retirement"]["first_write"]["bound_attempt_id"]
                    and windows.path_key(path) == windows.path_key(observed["guard"]["production"]["path"])):
                context = {"control_root": str(root),
                    "selection_id": observed["current"]["selection_id"],
                    "revision": observed["guard"]["revision"]}
    if context is None:
        context = (_observe_cli_generation_context(path) if request_preflight
                   else candidate_mutation_context(path))
    if context is None:
        return {"production_write_ingress_allowed": True,
                "scope": "NON_PRODUCTION_STORE", "reason_code": None}
    manager = (Installation(context["control_root"], scheduler=object())
               if context.get("setup_write") else Installation(context["control_root"]))
    with windows.path_guard(manager.root):
        record = manager.read()
        if context.get("setup_write"):
            _require_setup_write_current(manager, record)
            manager._require_setup_ingress(record, carrier_root=carrier_root,
                executable=executable, launcher=launcher, module_origins=module_origins,
                require_cli_launcher=require_cli_launcher)
            if artifacts.digest_file(manager.root / RECORD) != context["control_sha256"]:
                raise InstallationError("PRODUCTION_CONTROL_CHANGED")
            return {"production_write_ingress_allowed": True,
                    "scope": "SELECTED_SETUP_WRITES", "reason_code": None,
                    "selection_id": context["selection_id"],
                    "control_revision": context["revision"]}
        if (not record or record.get("version") != VERSION_V2
                or not isinstance(record.get("guard"), dict)
                or record["guard"].get("generation") is None
                or not isinstance(record.get("current"), dict)):
            raise InstallationError("CLI_GENERATION_CONTRACT_UNAVAILABLE")
        selected = record["current"]
        selected_manifest = selected["artifact"]["manifest_sha256"]
        resident = (not require_cli_launcher and windows.path_key(executable)
                    == windows.path_key(_roots(selected).install_root / "pythonw.exe"))
        if resident and hasattr(manager, "resident_write_generation"):
            status = manager.resident_write_generation(record, executable)
        else:
            status = manager.production_generation_status(record)
            if resident:
                _require_resident_process_binding(manager, record, executable)
        active = generations.runtime_contract(carrier_root)
        admission = generations.classify_local_cli_ingress(
            host_contract=record["guard"]["generation"],
            selected_manifest_sha256=selected_manifest,
            convergence_status=status,
            selected_install_root=_roots(selected).install_root,
            runtime_contract_value=active,
            carrier_root=carrier_root,
            executable=executable,
            launcher=launcher,
            module_origins=module_origins,
            require_cli_launcher=require_cli_launcher, resident_process_proven=resident)
    if not admission["production_write_ingress_allowed"]:
        raise InstallationError(admission["reason_code"])
    return {**admission, "scope": "SELECTED_PRODUCTION_STORE",
            "selection_id": context["selection_id"],
            "control_revision": context["revision"]}


def _roots(selection):
    values = selection["roots"]
    if not isinstance(values, dict) or set(values) != {"install_root", "resource_root", "data_root", "runtime_root", "config_root"}:
        raise InstallationError("STORAGE_ROUTE_INVALID")
    if any(not isinstance(value, str) or not Path(value).is_absolute()
           or ".." in Path(value).parts for value in values.values()):
        raise InstallationError("STORAGE_ROUTE_INVALID")
    roots = DistributionRoots(**{key: Path(value) for key, value in values.items()})
    if selection["layout"] == "legacy":
        if (roots.config_root != roots.runtime_root
                or roots.runtime_root != roots.data_root / "console" / "run"):
            raise InstallationError("LEGACY_LAYOUT_MISMATCH")
    elif selection["layout"] == "split_setup":
        state = roots.runtime_root.parent
        if (roots.data_root != state / "data" or roots.config_root != state / "config"
                or roots.runtime_root != state / "run"):
            raise InstallationError("SPLIT_LAYOUT_MISMATCH")
    else:
        raise InstallationError("UNKNOWN_STORAGE_LAYOUT")
    return roots


def _identifier(value):
    return isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value)


def validate_process(value):
    if (not isinstance(value, dict) or set(value) != {"pid", "creation_time", "executable", "owner_sid"}
            or type(value["pid"]) is not int or value["pid"] <= 0
            or type(value["creation_time"]) is not int or value["creation_time"] <= 0
            or not isinstance(value["executable"], str) or not Path(value["executable"]).is_absolute()
            or not isinstance(value["owner_sid"], str) or not value["owner_sid"]):
        raise InstallationError("PROCESS_IDENTITY_INVALID")


def validate_runtime(value):
    if (not isinstance(value, dict) or set(value) != {"version", "selection_id", "incarnation", "process"}
            or value["version"] != VERSION or not _identifier(value["selection_id"])
            or not _identifier(value["incarnation"])):
        raise InstallationError("RUNTIME_RECORD_INVALID")
    validate_process(value["process"])


def validate_stop_request(value):
    if (not isinstance(value, dict) or set(value) != {
            "version", "operation_id", "selection_id", "incarnation", "process", "request"}
            or not _identifier(value["operation_id"]) or value["request"] != "GRACEFUL_STOP"):
        raise InstallationError("STOP_REQUEST_INVALID")
    validate_runtime({key: value[key] for key in ("version", "selection_id", "incarnation", "process")})


def validate_selection(value):
    required = {"selection_id", "artifact", "layout", "roots", "task_name",
                "task_identity", "port", "delegation_mode", "projection_restore", "release_order", "locator_path"}
    if (not isinstance(value, dict) or set(value) != required
            or not _identifier(value["selection_id"])
            or not isinstance(value["task_name"], str) or not value["task_name"]
            or any(c in value["task_name"] for c in "\\/\x00")
            or not artifacts.valid_digest(value["task_identity"])
            or type(value["port"]) is not int or not 1 <= value["port"] <= 65535
            or value["delegation_mode"] not in ("MANUAL", "DELEGATED", "CONFIRM_ON_HIGH_IMPACT")
            or type(value["projection_restore"]) is not bool
            or not isinstance(value["locator_path"], str) or not Path(value["locator_path"]).is_absolute()
            or type(value["release_order"]) is not int or value["release_order"] < 1
            or not isinstance(value["artifact"], dict)
            or set(value["artifact"]) != {"archive_sha256", "manifest_sha256"}
            or not all(artifacts.valid_digest(item) for item in value["artifact"].values())):
        raise InstallationError("CONTROL_SELECTION_INVALID")
    _roots(value)


# =============================================================================
# C2B: the closed WriteIntent set, the state classifier and the transition policy
# =============================================================================
# C2A made "who may write" mechanically checkable.  C2B answers the next question:
# a writer that owns the lock and holds the capability is still only allowed to
# perform the mutation its intent names, against the state the record is actually
# in.  Everything below is deny-by-default; nothing here consults a caller name,
# a stack frame or a caller-held snapshot.
#
# Frozen authority: docs/reviews/P6_B0_C2B_WRITE_INTENT_DESIGN_CORRECTION_3.md.
# The matrix this policy implements is produced by that dossier's embedded
# generator (lockfile sha256 3C169D83...), and
# tests/console/test_c2b_write_intent_transition_policy.py asserts this
# implementation reproduces that matrix cell for cell.


class _SealedWriteIntentMeta(type):
    """Makes `WriteIntent` a CLOSED runtime type rather than a string holder.

    After the class body has been sealed, constructing any new member raises, and a
    bare string can never be a member: `intent="V2_TRANSFER_RESUME"` fails P0 with
    the closed unknown-intent reason instead of being silently accepted because its
    TEXT happens to match.  `__eq__` compares by name but never against a plain
    string, so `WriteIntent.X == "X"` is False by construction.
    """

    def __call__(cls, *args, **kwargs):
        raise TypeError("WriteIntent is closed: construct members with WriteIntent.define()")

    def __setattr__(cls, name, value):
        raise TypeError("WriteIntent is closed: %s cannot be rebound" % name)


class WriteIntent(object, metaclass=_SealedWriteIntentMeta):
    """Closed set of authorized control-record mutations.  Not free strings.

    Membership is explicit rather than derived, so a typo is an AttributeError at the
    call site and an unknown value is refused by the policy rather than silently
    accepted.  Each member is a unique instance carrying its own name.
    """

    __slots__ = ("_name",)
    _sealed = False
    _members = {}

    def __init__(self, name):
        raise TypeError("WriteIntent is closed: construct members with WriteIntent.define()")

    @classmethod
    def define(cls, name):
        if cls._sealed:
            raise TypeError("WriteIntent is closed: cannot add %s" % name)
        member = object.__new__(cls)
        object.__setattr__(member, "_name", name)
        cls._members[name] = member
        # Bypass the sealing metaclass deliberately: this is the one sanctioned binding,
        # and it is only reachable while the class is unsealed.
        type.__setattr__(cls, name, member)
        return member

    @classmethod
    def seal(cls):
        """Close the class: no further member may be added or rebound."""
        type.__setattr__(cls, "_sealed", True)

    @property
    def name(self):
        return self._name

    def __repr__(self):
        return "WriteIntent.%s" % self._name

    def __str__(self):
        return self._name

    def __eq__(self, other):
        # Identity, not text: a bare string never compares equal to a member.
        return self is other

    def __ne__(self, other):
        return self is not other

    def __hash__(self):
        return hash((WriteIntent, self._name))

    # --- version establishment / migration -------------------------------
    CONTROL_RECORD_INITIAL_ESTABLISH = None
    V1_TO_V2_GUARD_ESTABLISH = None
    V2_MIGRATION_INTENT_OPEN = None
    V2_MIGRATION_INTENT_COMMIT_TO_V3 = None
    W2_ACCEPTED_CONTROL_ESTABLISH = None
    W2_ACCEPTED_CONTROL_REFRESH = None

    # --- rollout ----------------------------------------------------------
    V2_ROLLOUT_PREPARE = None
    V2_ROLLOUT_WRITER_SUPPRESSION = None
    V2_WRITER_CHECKPOINT = None
    V2_ROLLOUT_COLD_RECOVERED = None
    V2_ROLLOUT_TASK_MIGRATED = None
    V2_ROLLOUT_ACTIVATE = None
    V2_ROLLOUT_FIRST_WRITE_ADMISSION = None
    V2_FIRST_WRITE_ATTEMPT_BIND = None
    V2_ROLLOUT_SUCCESS_FINALIZE = None
    V2_NO_EFFECT_HANDOFF_FENCE = None
    V2_NO_EFFECT_HANDOFF_PREPARE = None
    V2_FENCED_HANDOFF_SUCCESSOR = None
    V2_ROLLOUT_CONTAIN = None
    V2_CONTROL_RECOVERY = None
    V2_ROLLOUT_LAUNCH_READY = None
    V2_LEGACY_MODE_PUBLISH = None
    V2_CONTROL_RECOVERY_REQUIRED = None
    # C4: run_controller's persistent store-flatten binding (baseline 4049).  It is
    # NOT V2_ROLLOUT_ACTIVATE (whose persistence anchor is continue_v2_rollout:activate)
    # and NOT V2_TASK_FLATTEN_BIND (whose anchor is flatten_selected).
    V2_CONTROLLER_STORE_FLATTEN_BIND = None
    # C4: the reachable non-rollout launch completion at run_controller 4108.
    V2_NONROLLOUT_LAUNCH_COMPLETE = None

    # --- maintenance ------------------------------------------------------
    V2_WRITER_SUPPRESSION_PUBLISH = None
    V2_TASK_FLATTEN_BIND = None
    V2_TASK_FLATTEN_RELEASE = None
    V2_TASK_FLATTEN_RECOVERY = None
    V2_GUARD_MODE_UPDATE = None

    # --- legacy transfer --------------------------------------------------
    V2_TRANSFER_REQUEST = None
    V2_TRANSFER_SELECT = None
    V2_TRANSFER_RESUME = None
    V2_TRANSFER_ABORT = None
    V2_TRANSFER_UNINSTALL = None
    V2_TRANSFER_STOP = None

    # --- application ------------------------------------------------------
    V2_APPLICATION_SELECT = None

    # Selected-artifact extra-closure recovery.  These three members are the
    # entire forward authority delta; legacy transfer intents cannot serve it.
    V1_SELECTED_ARTIFACT_RECOVERY_OPEN = None
    V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE = None
    V1_SELECTED_ARTIFACT_RECOVERY_CLEAR = None
    V1_SETUP_WRITE_ESTABLISH = None
    V2_SETUP_WRITE_PROMOTE_FULL = None
    V2_SETUP_FORWARD_PREPARE = None
    V2_SETUP_FORWARD_ADVANCE = None
    V2_NORMAL_UPGRADE_RESERVE = None
    V2_NORMAL_UPGRADE_BIND = None

    # --- reserved-denied: present so the frozen rollback writers are
    #     explicitly annotated, but the policy ALWAYS denies them.  C2B does
    #     not enable the rollback lifecycle.
    V2_ROLLBACK_PREPARE = None
    V2_ROLLBACK_EXECUTE = None


#: The final runtime taxonomy, in declaration order.  `V2_ROLLOUT_TASK_SELECT` is
#: REMOVED by C4 (its 4149 write is the V2 arm of V2_TRANSFER_RESUME and its 4249
#: carrier write is V2_ROLLOUT_LAUNCH_READY); `V2_CONTROLLER_STORE_FLATTEN_BIND` and
#: `V2_NONROLLOUT_LAUNCH_COMPLETE` are ADDED.
_WRITE_INTENT_DECLARATION = (
    "CONTROL_RECORD_INITIAL_ESTABLISH",
    "V1_TO_V2_GUARD_ESTABLISH",
    "V2_MIGRATION_INTENT_OPEN",
    "V2_MIGRATION_INTENT_COMMIT_TO_V3",
    "W2_ACCEPTED_CONTROL_ESTABLISH",
    "W2_ACCEPTED_CONTROL_REFRESH",
    "V2_ROLLOUT_PREPARE",
    "V2_ROLLOUT_WRITER_SUPPRESSION",
    "V2_WRITER_CHECKPOINT",
    "V2_ROLLOUT_COLD_RECOVERED",
    "V2_ROLLOUT_TASK_MIGRATED",
    "V2_ROLLOUT_ACTIVATE",
    "V2_ROLLOUT_FIRST_WRITE_ADMISSION",
    "V2_FIRST_WRITE_ATTEMPT_BIND",
    "V2_ROLLOUT_CONTAIN",
    "V2_CONTROL_RECOVERY",
    "V2_ROLLOUT_LAUNCH_READY",
    "V2_LEGACY_MODE_PUBLISH",
    "V2_CONTROL_RECOVERY_REQUIRED",
    "V2_CONTROLLER_STORE_FLATTEN_BIND",
    "V2_NONROLLOUT_LAUNCH_COMPLETE",
    "V2_WRITER_SUPPRESSION_PUBLISH",
    "V2_TASK_FLATTEN_BIND",
    "V2_TASK_FLATTEN_RELEASE",
    "V2_TASK_FLATTEN_RECOVERY",
    "V2_GUARD_MODE_UPDATE",
    "V2_TRANSFER_REQUEST",
    "V2_TRANSFER_SELECT",
    "V2_TRANSFER_RESUME",
    "V2_TRANSFER_ABORT",
    "V2_TRANSFER_UNINSTALL",
    "V2_TRANSFER_STOP",
    "V2_APPLICATION_SELECT",
    "V1_SELECTED_ARTIFACT_RECOVERY_OPEN",
    "V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE",
    "V1_SELECTED_ARTIFACT_RECOVERY_CLEAR",
    "V2_ROLLOUT_SUCCESS_FINALIZE",
    "V2_NO_EFFECT_HANDOFF_FENCE",
    "V2_NO_EFFECT_HANDOFF_PREPARE",
    "V2_FENCED_HANDOFF_SUCCESSOR",
    "V2_ROLLBACK_PREPARE",
    "V2_ROLLBACK_EXECUTE",
    "V2_RESTART_POLICY_ENROL",
    "V2_RESTART_POLICY_REVOKE",
    "V2_RESTART_BEGIN",
    "V2_RESTART_ADVANCE",
    "V2_RESTART_ACCEPT",
    "V2_RESTART_FAIL",
    "V2_RESTART_STABLE_RESET",
    "V2_UPGRADE_RESERVE",
    "V2_UPGRADE_BIND",
    "V2_UPGRADE_TASKS_READY",
    "V2_UPGRADE_SPAWN",
    "V2_UPGRADE_READ_READY",
    "V2_UPGRADE_ADMIT",
    "V2_UPGRADE_ATTEMPT_BIND",
    "V2_UPGRADE_CLOSE",
    "V2_UPGRADE_FINALIZE",
    "V2_UPGRADE_INTERRUPT",
    "V2_UPGRADE_REVOKE",
    "V2_UPGRADE_RESUME_BOUND",
    "V2_UPGRADE_RESUME_COMPLETE",
    "V2_UPGRADE_RESET_NO_EFFECT",
    "V2_UPGRADE_SUCCESSOR_RESERVE",
    "V2_UPGRADE_SUCCESSOR_BIND",
    "V2_UNBOUND_REQUEST_FENCE",
    "V2_UNBOUND_REQUEST_BIND",
    "V1_SETUP_WRITE_ESTABLISH",
    "V2_SETUP_WRITE_PROMOTE_FULL",
    "V2_SETUP_FORWARD_PREPARE",
    "V2_SETUP_FORWARD_ADVANCE",
    "V2_NORMAL_UPGRADE_RESERVE",
    "V2_NORMAL_UPGRADE_BIND",
)
# Separate extension; the historical 73-intent taxonomy remains identifiable.
from . import normal_target_handoff as normal_compat
from . import restart_blocked_upgrade as restart_blocked
_HISTORICAL_WRITE_INTENT_DECLARATION = _WRITE_INTENT_DECLARATION
_WRITE_INTENT_DECLARATION += normal_compat.INTENTS[:1]
for _name in _WRITE_INTENT_DECLARATION:
    WriteIntent.define(_name)
WriteIntent.seal()
del _name

#: Runtime enum members, by class.  The generator-only anti-intent
#: (V2_TRANSFER_UNINSTALL_V2_REFUSED) is deliberately NOT a member: it is a
#: design-time negative witness with no production writer and no policy consumer.
RUNTIME_WRITE_INTENTS = tuple(getattr(WriteIntent, name) for name in _WRITE_INTENT_DECLARATION)
WRITE_INTENT_CLASSES = {
    "RUNTIME_PRODUCTION_INTENT": frozenset(
        member for member in RUNTIME_WRITE_INTENTS
        if member.name not in ("CONTROL_RECORD_INITIAL_ESTABLISH",
                               "V2_ROLLBACK_PREPARE", "V2_ROLLBACK_EXECUTE")),
    "RUNTIME_BOOTSTRAP_INTENT": frozenset((WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH,)),
    "RUNTIME_RESERVED_DENIED_INTENT": frozenset(
        (WriteIntent.V2_ROLLBACK_PREPARE, WriteIntent.V2_ROLLBACK_EXECUTE)),
}
#: W2 adds two closed, accepted-baseline-only production intents.
RUNTIME_TAXONOMY_TARGET = {
    "production": 71,
    "bootstrap": 1,
    "reserved_denied": 2,
    "enum_members": 74,
    "anti_intent_runtime_members": 0,
}
if (len(RUNTIME_WRITE_INTENTS) != RUNTIME_TAXONOMY_TARGET["enum_members"]
        or len(WRITE_INTENT_CLASSES["RUNTIME_PRODUCTION_INTENT"])
        != RUNTIME_TAXONOMY_TARGET["production"]
        or len(WRITE_INTENT_CLASSES["RUNTIME_BOOTSTRAP_INTENT"])
        != RUNTIME_TAXONOMY_TARGET["bootstrap"]
        or len(WRITE_INTENT_CLASSES["RUNTIME_RESERVED_DENIED_INTENT"])
        != RUNTIME_TAXONOMY_TARGET["reserved_denied"]):
    raise AssertionError("WRITE_INTENT_TAXONOMY_TARGET_UNMET")
if any(not isinstance(member, WriteIntent) for member in RUNTIME_WRITE_INTENTS):
    raise AssertionError("WRITE_INTENT_TAXONOMY_NOT_CLOSED")
#: Never a runtime member; asserted absent by the taxonomy detector.
GENERATOR_ONLY_ANTI_INTENTS = ("V2_TRANSFER_UNINSTALL_V2_REFUSED",)

#: One intent, one source class, one projection.  `sources` are state classes the
#: authoritative record may be in; `projection` is the set of record paths this
#: intent may touch (a trailing "/" prefix means "this subtree"); `target` is the
#: mandatory resulting state class when the mutation is legal.
#: C4 branch-level policy.  The decision unit is the EXACT BRANCH, never the intent
#: name: field authority belongs to (intent, exact branch) and a union over the
#: branches of one intent is forbidden.  Every entry is a list of branches; a write is
#: authorized only when it matches exactly one branch of its intent.
#:
#: Each branch declares:
#:   site        the C4 baseline save line it models (NEGATIVE_ONLY for unreachable rows)
#:   fields      the EXACT changed-leaf signature this branch may produce
#:   sources     authoritative state classes it accepts
#:   targets     resulting state classes it may produce
#:   modes / pending_kinds / pending_stages / operation
#:               authoritative pre-state pins, taken from the frozen C4 rows
#:   projection  authorized leaf paths (defaults to `fields`)
#:   relationship / whole_record / target_from_source / supersedes
#:               extra frozen constraints
_WRITE_INTENT_POLICY = {
    WriteIntent.V1_SETUP_WRITE_ESTABLISH: [{
        "sources": ("V1",), "target": "V2_SETUP_WRITABLE",
        "projection": ("version", "guard"), "pending_kinds": (None,),
    }],
    WriteIntent.V2_SETUP_WRITE_PROMOTE_FULL: [{
        "sources": ("V2_SETUP_FORWARD",), "target": "V2_COMMITTED",
        "projection": ("pending", "guard/mode", "guard/revision", "setup_full_completion"),
        "pending_kinds": (SETUP_FORWARD_KIND,), "modes": ("WRITE_BLOCKED",),
    }],
    WriteIntent.V2_SETUP_FORWARD_PREPARE: [{
        "sources": ("V2_SETUP_WRITABLE",), "target": "V2_SETUP_FORWARD",
        "projection": ("pending", "guard/local_write", "guard/generation", "guard/mode", "guard/revision"),
        "pending_kinds": (None,), "modes": ("V2_WRITABLE",),
    }],
    WriteIntent.V2_SETUP_FORWARD_ADVANCE: [{
        "sources": ("V2_SETUP_FORWARD",), "target": "V2_SETUP_FORWARD",
        "projection": ("pending", "guard/revision"),
        "pending_kinds": (SETUP_FORWARD_KIND,), "modes": ("WRITE_BLOCKED",),
    }],
    WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH: [{

            # Fixture/bootstrap creation.  This is the only sanctioned way NON-PRODUCTION
            # code can bring a control record into existence, so it must be able to create
            # the fixtures the suites need -- BOTH legacy schema versions, because the C2A
            # and Candidate-Store suites legitimately need a V2 control record with a guard.
            # What it may NOT create is any record carrying generation authority: that is the
            # shape the P6-B0 reader boundary exists to refuse, and a fixture token must never
            # be able to mint it.  The write itself is still gated by the C2A capability and
            # the same-root lock, so this is not a bypass of the writer boundary.
            "sources": ("ABSENT", "V1", "V2_BLOCKED", "V2_COMMITTED"), "target": None,
            "projection": ("version", "owner_sid", "current", "pending", "release_floor",
                           "guard"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V1_TO_V2_GUARD_ESTABLISH: [{

            "sources": ("V1",), "target": "V2_BLOCKED",
            "projection": ("version", "guard", "current/task_identity"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLOUT_PREPARE: [{

            "sources": ("V1",), "target": "V2_ROLLOUT",
            "projection": ("version", "guard", "pending", "current/task_identity"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TRANSFER_SELECT: [{

            # `select()` is ALSO the record-creation path: on a fresh control root it
            # establishes the first (V1) record while queueing the transfer pending.  The
            # frozen policy row lists it as a V1 -> V1 intent because that is how the
            # generator modelled it; in the product the same write is what brings the
            # record into existence, so ABSENT is a legal source here (and nowhere else
            # beyond the bootstrap intent).  The resulting class depends on WHICH write it
            # is: an initial installation writes current=None and lands in V1_UNINSTALLED,
            # while an upgrade keeps the existing selection and lands in V1.
            "sources": ("ABSENT", "V1"), "target": ("V1", "V1_UNINSTALLED"),
            "projection": ("pending",),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TRANSFER_ABORT: [{

            "sources": ("V1",), "target": ("V1", "V1_UNINSTALLED"),
            "projection": ("pending",),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TRANSFER_REQUEST: [{

            "sources": ("V1", "V2_COMMITTED", "V2_LEGACY_ACTIVE"), "target": None,
            "projection": ("pending", "guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TRANSFER_STOP: [{

            # reached from the V1 branch of resume as well as the V2 one; a V1 record simply
            # clears its pending and stays V1.
            "sources": ("V2_LEGACY_PENDING", "V1"), "target": ("V2_BLOCKED", "V1"),
            "projection": ("pending",),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TRANSFER_UNINSTALL: [{

            "sources": ("V1",), "target": "V1_UNINSTALLED",
            "projection": ("current", "pending"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_APPLICATION_SELECT: [{

            "sources": ("V2_COMMITTED",), "target": "V2_LEGACY_PENDING",
            "projection": ("guard/mode", "guard/revision", "pending"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_MIGRATION_INTENT_OPEN: [{
        "sources": ("V2_BLOCKED",), "target": "V2_MIGRATION_INTENT",
        "fields": ("/migration", "/guard/revision"),
        "projection": ("migration", "guard/revision"),
        "site": None, "modes": ("WRITE_BLOCKED",), "pending_kinds": (None,),
        "pending_stages": (None,), "operation": ("none",)},
    ],
    WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3: [{
        "sources": ("V2_MIGRATION_INTENT",), "target": "V3_PRISTINE",
        "fields": ("/version", "/migration", "/current_generation",
                   "/accepted_baseline", "/rollback_target"),
        "projection": ("version", "migration", "current_generation",
                       "accepted_baseline", "rollback_target"),
        "site": None, "modes": ("WRITE_BLOCKED",), "pending_kinds": (None,),
        "pending_stages": (None,), "operation": ("none",)},
        {
        "sources": ("V2_MIGRATION_INTENT",), "target": "V3_PRISTINE",
        "fields": ("/version", "/migration", "/guard/generation",
                   "/current_generation", "/accepted_baseline", "/rollback_target"),
        "projection": ("version", "migration", "guard/generation",
                       "current_generation", "accepted_baseline", "rollback_target"),
        "site": None, "modes": ("WRITE_BLOCKED",), "pending_kinds": (None,),
        "pending_stages": (None,), "operation": ("none",)},
    ],
    WriteIntent.W2_ACCEPTED_CONTROL_ESTABLISH: [{
        "sources": ("V3_PRISTINE",), "target": "V3_ACCEPTED_CONTROL",
        "fields": ("/accepted_baseline",),
        "projection": ("accepted_baseline",),
        "site": None, "modes": ("WRITE_BLOCKED",),
        "pending_kinds": (None,), "pending_stages": (None,),
        "operation": ("none",)},
    ],
    WriteIntent.W2_ACCEPTED_CONTROL_REFRESH: [{
        "sources": ("V3_ACCEPTED_CONTROL",), "target": "V3_ACCEPTED_CONTROL",
        "fields": ("/accepted_baseline",),
        "projection": ("accepted_baseline",),
        "site": None, "modes": ("WRITE_BLOCKED",),
        "pending_kinds": (None,), "pending_stages": (None,),
        "operation": ("none",)},
    ],
    WriteIntent.V2_ROLLOUT_WRITER_SUPPRESSION: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_WRITER_CHECKPOINT: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLOUT_COLD_RECOVERED: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLOUT_TASK_MIGRATED: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending", "guard/revision", "guard/controller/task_identity",
                           "current/task_identity"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLOUT_ACTIVATE: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("current", "pending", "guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLOUT_FIRST_WRITE_ADMISSION: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_FIRST_WRITE_ATTEMPT_BIND: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending/retirement/first_write", "pending/stage", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE: [{
        "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
        "projection": ("pending/stage", "guard/mode", "guard/revision", "rollout_handoff"),
        "site": "no-effect-rollout-handoff", "fields": None, "modes": ("V2_WRITABLE",),
        "pending_kinds": ("rollout",), "pending_stages": ("first_write_admission_open",),
        "operation": ("none",),
    }],
    WriteIntent.V2_FENCED_HANDOFF_SUCCESSOR: [{
        "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
        "projection": ("guard/revision", "rollout_handoff"),
        "site": "no-effect-rollout-handoff", "fields": None, "modes": ("WRITE_BLOCKED",),
        "pending_kinds": ("rollout",), "pending_stages": ("containment",),
        "operation": ("none",),
    }],
    WriteIntent.V2_NO_EFFECT_HANDOFF_PREPARE: [{
        "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
        "projection": ("pending", "guard/controller", "guard/generation", "guard/revision", "rollout_handoff/status"),
        "site": "no-effect-rollout-handoff", "fields": None, "modes": ("WRITE_BLOCKED",),
        "pending_kinds": ("rollout",), "pending_stages": ("containment",),
        "operation": ("none",),
    }],
    WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE: [{
        "sources": ("V2_ROLLOUT",), "target": "V2_COMMITTED",
        "projection": ("pending", "guard/mode", "guard/revision", "rollout_completion"),
        "site": "finalize-rollout", "fields": None, "modes": ("WRITE_BLOCKED",),
        "pending_kinds": ("rollout",), "pending_stages": ("first_write_attempt_bound",),
        "proposed_pending_kinds": (None,), "operation": ("none",),
    }],
    WriteIntent.V2_ROLLOUT_CONTAIN: [{

            "sources": ("V2_ROLLOUT",), "target": "V2_ROLLOUT",
            "projection": ("pending/stage", "guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH: [{

            # _publish_writer_suppression only requires a V2 record; it is deliberately
            # state-agnostic, so a record carrying a non-rollout pending is a legal source
            # (block_writes is called from the legacy transfer paths as well).
            "sources": ("V2_ROLLOUT", "V2_COMMITTED", "V2_BLOCKED", "V2_LEGACY_PENDING"),
            "target": None,
            "projection": ("guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TASK_FLATTEN_BIND: [{

            # The frozen lockfile authorizes exactly ONE source class for this intent:
            # V2_BLOCKED (`flatten_sequence.path == ["V2_BLOCKED", "V2_RECOVERY",
            # "V2_BLOCKED"]`).  C2B initially declared V2_LEGACY_PENDING here on the
            # reasoning that `block_writes()` leaves a non-rollout pending resident; the
            # frozen table DENIES that cell, and re-reading the product shows why it is
            # right: `V2_LEGACY_PENDING` is `mode == "WRITE_BLOCKED"` with a pending
            # operation, and a resident pending means an operation is already mid-flight,
            # which fail-closes ahead of the bind.  The declaration was therefore reverted
            # to the frozen cell rather than kept, and the release target below is the only
            # remaining declared delta.
            "sources": ("V2_BLOCKED",), "target": "V2_RECOVERY",
            "projection": ("guard/operation", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TASK_FLATTEN_RELEASE: [{

            # Frozen cell: release is authorized from V2_RECOVERY into V2_BLOCKED, which is the
            # only outcome the frozen `flatten_sequence` path produces.
            #
            # C2B audit trail.  This target was briefly widened to
            # ("V2_BLOCKED", "V2_LEGACY_PENDING") on the reasoning that the release clears only
            # `guard.operation` and leaves `pending` alone, so a transaction bound while a legacy
            # pending was resident would land in V2_LEGACY_PENDING and find its precondition
            # unsatisfiable.  That reasoning was WRONG and the widening was withdrawn: the frozen
            # table DENIES `V2_TASK_FLATTEN_BIND` from V2_LEGACY_PENDING, so this transaction can
            # never legally START with a legacy pending resident, and the release can never land
            # in V2_LEGACY_PENDING.  The reachable path is exactly the frozen one.  Pinned by
            # test_flatten_bind_is_refused_while_a_legacy_pending_is_resident.
            "sources": ("V2_RECOVERY",), "target": "V2_BLOCKED",
            "projection": ("guard/operation", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_TASK_FLATTEN_RECOVERY: [{

            "sources": ("V2_RECOVERY",), "target": "V2_RECOVERY",
            "projection": ("guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_GUARD_MODE_UPDATE: [{

            "sources": ("V2_BLOCKED",), "target": None,
            "projection": ("guard/mode", "guard/revision"),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLBACK_PREPARE: [{

            "sources": (), "target": None, "projection": (),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_ROLLBACK_EXECUTE: [{

            "sources": (), "target": None, "projection": (),
     "site": None, "fields": None, "modes": None, "pending_kinds": None,
     "pending_stages": None, "operation": None},
    ],
    WriteIntent.V2_CONTROL_RECOVERY: [
            {"site": 3012, "fields": ['/guard/mode', '/guard/revision'],
             # UNKNOWN or KNOWN replacement effect under a BOUND operation and WRITE_BLOCKED:
             # publish RECOVERY_REQUIRED.  Operation and pending are preserved.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_RECOVERY', 'V2_ROLLOUT'],
             "target": ['V2_RECOVERY', 'V2_ROLLOUT'],
             "targets": ['V2_RECOVERY', 'V2_ROLLOUT'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['stop', 'uninstall', 'start', 'transfer', 'rollout'],
             "pending_stages": ['intent', 'selected', 'activation_pending', 'rollback_pre_write',
                                'rollback_post_write', 'containment', 'rollback_prepared',
                                'cold_recovered', 'controller_task_migrated',
                                'first_write_admission_open', 'first_write_attempt_bound',
                                'first_write_resolved', 'writer_suppression_pending',
                                'legacy_ready', 'waiting_g3'],
             "operation": ['bound']},
            {"site": 3023, "fields": ['/guard/mode', '/guard/operation', '/guard/revision'],
             # COMPLETED EFFECT, NON-ROLLOUT: clear the operation, publish WRITE_BLOCKED, keep
             # the pending (so the class becomes V2_LEGACY_PENDING).
             "projection": ('guard/mode', 'guard/operation', 'guard/revision'),
             "sources": ['V2_RECOVERY'], "target": ['V2_LEGACY_PENDING'],
             "targets": ['V2_LEGACY_PENDING'],
             "modes": ['WRITE_BLOCKED', 'RECOVERY_REQUIRED'],
             "pending_kinds": ['stop', 'uninstall', 'start', 'transfer'],
             "pending_stages": ['intent', 'selected', 'containment'],
             "operation": ['bound']},
            {"site": 3023, "fields": ['/guard/mode', '/guard/revision', '/pending/stage'],
             # COMPLETED EFFECT, ROLLOUT: publish WRITE_BLOCKED and advance the stage; the
             # operation is preserved for a rollout pending.
             "projection": ('guard/mode', 'guard/revision', 'pending/stage'),
             "sources": ['V2_ROLLOUT'], "target": ['V2_ROLLOUT'],
             "targets": ['V2_ROLLOUT'],
             "modes": ['WRITE_BLOCKED', 'RECOVERY_REQUIRED'],
             "pending_kinds": ['rollout'],
             "pending_stages": ['activation_pending', 'rollback_pre_write', 'rollback_post_write'],
             "operation": ['bound']},
            {"site": 3023, "fields": ['/guard/operation', '/guard/revision'],
             # COMPLETED EFFECT with the MODE ALREADY WRITE_BLOCKED: 3019 re-assigns the mode it
             # already holds, so only the operation and the revision move and `pending` stays.
             "projection": ('guard/operation', 'guard/revision'),
             "sources": ['V2_RECOVERY'], "target": ['V2_LEGACY_PENDING', 'V2_BLOCKED'],
             "targets": ['V2_LEGACY_PENDING', 'V2_BLOCKED'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['stop', 'uninstall', 'start', 'transfer'],
             "pending_stages": ['intent', 'selected', 'containment'],
             "operation": ['bound']},
            {"site": 3023, "fields": ['/guard/revision'],
             # COMPLETED EFFECT MAKING NO OTHER CHANGE: the mode is already WRITE_BLOCKED and no
             # operation is bound, so both 3019's mode assignment and the 3015 operation clear
             # are no-ops and only the revision advances.  This is the containment write of a
             # rollout whose operation was already released.
             "projection": ('guard/revision',),
             "sources": ['V2_ROLLOUT', 'V2_BLOCKED', 'V2_LEGACY_PENDING'],
             "target": ['V2_ROLLOUT', 'V2_BLOCKED', 'V2_LEGACY_PENDING'],
             "targets": ['V2_ROLLOUT', 'V2_BLOCKED', 'V2_LEGACY_PENDING'],
             "target_from_source": True,
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['rollout', 'stop', 'uninstall', 'start', 'transfer'],
             "pending_stages": ['containment', 'intent', 'selected'],
             "operation": ['none']},
    ],
    WriteIntent.V2_CONTROL_RECOVERY_REQUIRED: [
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # ROLLOUT WINDOW: publish RECOVERY_REQUIRED, advance the revision, and leave
             # `pending` and `guard.operation` exactly as the handler read them.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_ROLLOUT'], "target": ['V2_ROLLOUT'], "targets": ['V2_ROLLOUT'],
             "pending_kinds": ['rollout']},
            {"site": 4156, "fields": ['/guard/revision'],
             # ROLLOUT WINDOW ALREADY IN RECOVERY: the same ALLOW cell realized, with the mode
             # assignment a no-op, so only the revision moves.  Refusing this shape would refuse
             # a save the authority allows.
             "projection": ('guard/revision',),
             "sources": ['V2_ROLLOUT'], "target": ['V2_ROLLOUT'], "targets": ['V2_ROLLOUT'],
             "modes": ['RECOVERY_REQUIRED'],
             "pending_kinds": ['rollout']},
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # LEGACY PENDING WINDOW: a WRITE_BLOCKED record still carrying a non-rollout
             # pending, with no durable operation bound.  The resulting class is V2_RECOVERY.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_LEGACY_PENDING'], "target": ['V2_RECOVERY'], "targets": ['V2_RECOVERY'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['start', 'transfer', 'stop', 'uninstall'],
             "operation": ['none']},
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # COMMITTED WINDOW: the published V2_WRITABLE record with no operation bound.
             # The resulting class is V2_RECOVERY.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_COMMITTED'], "target": ['V2_RECOVERY'], "targets": ['V2_RECOVERY'],
             "modes": ['V2_WRITABLE'],
             "operation": ['none']},
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # OPERATION-BOUND NON-ROLLOUT WINDOW (4156 errata overlay
             # NONROLLOUT_OPERATION_BOUND).  The 4049-equivalent bind at run_controller 5307 is
             # durable and the store replacement at 5310 fails before the 4057-equivalent mode
             # publish at 5315, so the handler re-reads WRITE_BLOCKED + a BOUND operation + a
             # start/transfer pending: class V2_RECOVERY.  It publishes RECOVERY_REQUIRED and
             # PRESERVES the operation, so the write is V2_RECOVERY -> V2_RECOVERY.  The pins are
             # exact: only the WRITE_BLOCKED arm binds an operation, only the kinds the loop head
             # admits reach it, and `operation: bound` keeps this branch off the
             # already-RECOVERY_REQUIRED realization, which this card does not grant.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_RECOVERY'], "target": ['V2_RECOVERY'], "targets": ['V2_RECOVERY'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['start', 'transfer'],
             "operation": ['bound']},
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # LEGACY_ACTIVE NON-ROLLOUT WINDOW (4156 errata overlay NONROLLOUT_LEGACY_ACTIVE).
             # After the 4057-equivalent publish at 5315 the durable record is LEGACY_ACTIVE with
             # the operation cleared and the pending still resident; any later failure in the
             # same try region (launch checkpoint, spawn, readiness, exit accounting, graceful
             # stop) reaches the handler, which publishes RECOVERY_REQUIRED: the write is
             # V2_LEGACY_ACTIVE -> V2_RECOVERY.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_LEGACY_ACTIVE'], "target": ['V2_RECOVERY'],
             "targets": ['V2_RECOVERY'],
             "modes": ['LEGACY_ACTIVE'],
             "pending_kinds": ['start', 'transfer'],
             "operation": ['none']},
            {"site": 4156, "fields": ['/guard/revision'],
             # ALREADY-RECOVERY_REQUIRED REVISION-ONLY WINDOW (final closure overlay
             # ALREADY_RECOVERY_REQUIRED_NONROLLOUT, operator-approved).  `run_selected` gates a
             # V2 record only on the controller selection_id, so the controller can be
             # re-invoked while the durable mode is already RECOVERY_REQUIRED; the loop-head
             # refusal at 5280 is raised from INSIDE the try and the handler's mode assignment is
             # then a no-op, so the realized write is exactly revision + 1.  The changed set is
             # EXACTLY {/guard/revision}: a subset test would let a union in.  No pending.kind or
             # operation pin is needed -- class V2_RECOVERY together with the RECOVERY_REQUIRED
             # mode pin already separates this window from the WRITE_BLOCKED bound-operation one,
             # and a rollout pending classifies as V2_ROLLOUT.
             "projection": ('guard/revision',),
             "sources": ['V2_RECOVERY'], "target": ['V2_RECOVERY'], "targets": ['V2_RECOVERY'],
             "modes": ['RECOVERY_REQUIRED']},
            {"site": 4156, "fields": ['/guard/mode', '/guard/revision'],
             # LEGACY_ACTIVE NO-PENDING WINDOW (final closure overlay LEGACY_ACTIVE_NO_PENDING,
             # reachability EXECUTED).  The non-rollout launch-completion write at 5374 clears the
             # pending, and the post-completion child observation then raises
             # UNEXPECTED_CHILD_EXIT_NO_RESTART inside the same try, so the handler re-reads
             # LEGACY_ACTIVE with pending and guard.operation both null: class V2_LEGACY_ACTIVE,
             # and it publishes RECOVERY_REQUIRED.
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_LEGACY_ACTIVE'], "target": ['V2_RECOVERY'],
             "targets": ['V2_RECOVERY'],
             "modes": ['LEGACY_ACTIVE'],
             "pending_kinds": [None],
             "operation": ['none']},
    ],
    WriteIntent.V2_LEGACY_MODE_PUBLISH: [
            {"site": 4057, "fields": ['/guard/mode', '/guard/operation', '/guard/revision'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('guard/mode', 'guard/operation', 'guard/revision'),
             "sources": ['V2_RECOVERY', 'V2_ROLLOUT'], "target": ['V2_LEGACY_ACTIVE', 'V2_ROLLOUT'], "targets": ['V2_LEGACY_ACTIVE', 'V2_ROLLOUT'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['rollout', 'start', 'transfer'], "pending_stages": ['activation_pending', 'intent', 'rollback_post_write', 'rollback_pre_write', 'selected'],
             "operation": ['bound']
},
            {"site": 4057, "fields": ['/guard/mode', '/guard/revision'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('guard/mode', 'guard/revision'),
             "sources": ['V2_LEGACY_PENDING', 'V2_ROLLOUT'], "target": ['V2_COMMITTED', 'V2_ROLLOUT'], "targets": ['V2_COMMITTED', 'V2_ROLLOUT'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['rollout', 'start', 'transfer'], "pending_stages": ['activation_pending', 'intent', 'rollback_post_write', 'rollback_pre_write', 'selected'],
             "operation": ['none']
},
    ],
    WriteIntent.V2_ROLLOUT_LAUNCH_READY: [
            {"site": 4108, "fields": ['/guard/revision', '/pending/stage'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('guard/revision', 'pending/stage'),
             "sources": ['V2_ROLLOUT'], "target": ['V2_ROLLOUT'], "targets": ['V2_ROLLOUT'],
             "modes": ['LEGACY_ACTIVE', 'V2_WRITABLE'],
             "pending_kinds": ['rollout'], "pending_stages": ['activation_pending', 'rollback_post_write', 'rollback_pre_write'],
             "operation": ['none']
},
    ],
    WriteIntent.V2_TRANSFER_RESUME: [
            {"site": 3691, "fields": ['/current', '/pending/stage'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('current', 'pending/stage'),
             "sources": ['V1'], "target": ['V1'], "targets": ['V1'],
             "modes": [None],
             "pending_kinds": ['transfer'], "pending_stages": ['intent', 'selected'],
             "operation": ['none']
},
            {"site": 3712, "fields": ['/pending', '/release_floor'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('pending', 'release_floor'),
             "sources": ['V1'], "target": ['V1'], "targets": ['V1'],
             "modes": [None],
             "pending_kinds": ['transfer'], "pending_stages": ['intent', 'selected'],
             "operation": ['none']
             , "relationship": "release_floor_from_authoritative_target"},
            {"site": 4149, "fields": ['/current', '/guard/revision', '/pending/stage'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('current', 'guard/revision', 'pending/stage'),
             "sources": ['V2_LEGACY_PENDING'], "target": ['V2_LEGACY_PENDING'], "targets": ['V2_LEGACY_PENDING'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['transfer'], "pending_stages": ['intent', 'selected'],
             "operation": ['none']
},
            {"site": 3712, "fields": ['/pending'],
             # V1 completion of a stop/uninstall pending: clear it, keep the
             # current selection and leave the floor alone.
             "projection": ('pending',),
             "sources": ['V1'], "target": ['V1'], "targets": ['V1'],
             "modes": [None],
             "pending_kinds": ['start', 'stop', 'uninstall'],
             "pending_stages": ['intent', 'selected', 'containment'],
             "operation": ['none']},
    ],
    WriteIntent.V2_CONTROLLER_STORE_FLATTEN_BIND: [
            {"site": 4049, "fields": ['/guard/operation'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('guard/operation',),
             "sources": ['V2_LEGACY_PENDING', 'V2_ROLLOUT'], "target": ['V2_RECOVERY', 'V2_ROLLOUT'], "targets": ['V2_RECOVERY', 'V2_ROLLOUT'],
             "modes": ['WRITE_BLOCKED'],
             "pending_kinds": ['rollout', 'start', 'transfer'], "pending_stages": ['activation_pending', 'intent', 'rollback_post_write', 'rollback_pre_write', 'selected'],
             "operation": ['none']
},
    ],
    WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE: [
            {"site": 4108, "fields": ['/pending'],
             # a C4 branch authorizes exactly the leaves its field signature
             # names, so its projection IS that signature (leading slash stripped)
             "projection": ('pending',),
             "sources": ['V2_COMMITTED', 'V2_LEGACY_ACTIVE', 'V2_LEGACY_PENDING'], "target": ['V2_BLOCKED', 'V2_COMMITTED', 'V2_LEGACY_ACTIVE'], "targets": ['V2_BLOCKED', 'V2_COMMITTED', 'V2_LEGACY_ACTIVE'],
             "modes": ['LEGACY_ACTIVE', 'V2_WRITABLE'],
             "pending_kinds": ['start', 'transfer'], "pending_stages": ['intent', 'selected'],
             "operation": ['none']
},
    ],
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN: [{
        "site": "selected_artifact_recovery.open", "fields": ["/pending"],
        "projection": ("pending",), "sources": ("V1",), "target": ("V1",),
        "pending_kinds": (None,),
        "proposed_pending_kinds": (SELECTED_ARTIFACT_RECOVERY_KIND,),
    }],
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE: [{
        "site": "selected_artifact_recovery.advance", "fields": ["/pending"],
        "projection": ("pending",), "sources": ("V1",), "target": ("V1",),
        "pending_kinds": (SELECTED_ARTIFACT_RECOVERY_KIND,),
        "proposed_pending_kinds": (SELECTED_ARTIFACT_RECOVERY_KIND,),
    }],
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_CLEAR: [{
        "site": "selected_artifact_recovery.clear", "fields": ["/pending"],
        "projection": ("pending",), "sources": ("V1",), "target": ("V1",),
        "pending_kinds": (SELECTED_ARTIFACT_RECOVERY_KIND,),
        "proposed_pending_kinds": (None,),
    }],
}

RECOVERY_WRITE_INTENTS = frozenset((
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN,
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE,
    WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_CLEAR,
))
HANDOFF_WRITE_INTENTS = frozenset((WriteIntent.V2_NO_EFFECT_HANDOFF_FENCE,
                                 WriteIntent.V2_NO_EFFECT_HANDOFF_PREPARE,
                                 WriteIntent.V2_FENCED_HANDOFF_SUCCESSOR))
_LEGACY_PENDING_KINDS = (None, "transfer", "start", "stop", "uninstall", "rollout")
# Frozen C4 branch identities: this forward amendment narrows, never rewrites,
# each historical branch able to project /pending or a child of it.
_LEGACY_PENDING_BRANCHES = frozenset((
    ("CONTROL_RECORD_INITIAL_ESTABLISH", 0), ("V2_ROLLOUT_PREPARE", 0),
    ("V2_TRANSFER_SELECT", 0), ("V2_TRANSFER_ABORT", 0),
    ("V2_TRANSFER_REQUEST", 0), ("V2_TRANSFER_STOP", 0),
    ("V2_TRANSFER_UNINSTALL", 0), ("V2_APPLICATION_SELECT", 0),
    ("V2_ROLLOUT_WRITER_SUPPRESSION", 0), ("V2_WRITER_CHECKPOINT", 0),
    ("V2_ROLLOUT_COLD_RECOVERED", 0), ("V2_ROLLOUT_TASK_MIGRATED", 0),
    ("V2_ROLLOUT_ACTIVATE", 0), ("V2_ROLLOUT_FIRST_WRITE_ADMISSION", 0),
    ("V2_FIRST_WRITE_ATTEMPT_BIND", 0), ("V2_ROLLOUT_CONTAIN", 0),
    ("V2_CONTROL_RECOVERY", 2), ("V2_ROLLOUT_LAUNCH_READY", 0),
    ("V2_TRANSFER_RESUME", 0), ("V2_TRANSFER_RESUME", 1),
    ("V2_TRANSFER_RESUME", 2), ("V2_TRANSFER_RESUME", 3),
    ("V2_NONROLLOUT_LAUNCH_COMPLETE", 0),
))
_observed_pending_branches = frozenset(
    (intent.name, index)
    for intent, branches in _WRITE_INTENT_POLICY.items()
    if intent not in RECOVERY_WRITE_INTENTS | HANDOFF_WRITE_INTENTS | {
        WriteIntent.V2_SETUP_FORWARD_PREPARE, WriteIntent.V2_SETUP_FORWARD_ADVANCE,
        WriteIntent.V2_SETUP_WRITE_PROMOTE_FULL, WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE}
    for index, branch in enumerate(branches)
    if any(path.lstrip("/") == "pending" or path.lstrip("/").startswith("pending/")
           for path in (branch.get("projection") or branch.get("fields") or ())))
if _observed_pending_branches != _LEGACY_PENDING_BRANCHES:
    raise AssertionError("RECOVERY_LEGACY_PENDING_BRANCH_CENSUS_DRIFT")
for _intent, _branches in _WRITE_INTENT_POLICY.items():
    if _intent in RECOVERY_WRITE_INTENTS:
        continue
    for _index, _branch in enumerate(_branches):
        if (_intent.name, _index) in _LEGACY_PENDING_BRANCHES:
            if _branch.get("pending_kinds") is None:
                _branch["pending_kinds"] = _LEGACY_PENDING_KINDS
            _branch["proposed_pending_kinds"] = _LEGACY_PENDING_KINDS
del _intent, _branches, _index, _branch

# Narrow local lifecycle amendment; historical C4 branches and intent prefix
# remain unchanged. The relationship is an exact reconstruction, not a union
# of the older transfer projections or a new control writer.
_setup_lifecycle_fields = ("/pending", "/guard", "/guard/mode", "/guard/revision")
_SETUP_LIFECYCLE_POLICY = {}
for _intent, _sources, _target, _kinds in (
        (WriteIntent.V2_TRANSFER_REQUEST, ("V2_SETUP_WRITABLE",), "V2_LEGACY_PENDING", (None,)),
        (WriteIntent.V2_TRANSFER_STOP, ("V2_LEGACY_PENDING",), "V2_SETUP_WRITABLE", ("stop",)),
        (WriteIntent.V2_TRANSFER_RESUME, ("V2_LEGACY_PENDING",), "V2_SETUP_WRITABLE", ("start",))):
    _SETUP_LIFECYCLE_POLICY[_intent] = [{
        "sources": _sources, "target": _target,
        "projection": ("pending", "guard/local_write", "guard/mode", "guard/revision"),
        "fields": _setup_lifecycle_fields, "pending_kinds": _kinds,
        "operation": ("none",), "relationship": "SETUP_LOCAL_LIFECYCLE"}]
del _intent, _sources, _target, _kinds, _setup_lifecycle_fields

#: `continue_v2_rollout` reaches one save site from several writing phases, so the
#: intent is resolved from the phase the caller declared -- never from the guard
#: mode, which a rollout's own stage machine may legitimately have moved.
_ROLLOUT_PHASE_INTENTS = {
    # The suppression phase itself returns through `_suppress_writers`, whose FIRST
    # checkpoint call (the one that publishes `pending.stage = "writer_suppression_pending"`)
    # carries V2_ROLLOUT_WRITER_SUPPRESSION explicitly; the later generic checkpoints of that
    # same phase -- and every checkpoint not driven by a declared writing phase -- carry
    # V2_WRITER_CHECKPOINT.  Neither intent is broadened: this mapping only names the entry
    # for a caller that declares no other phase.
    "suppress-writers": WriteIntent.V2_ROLLOUT_WRITER_SUPPRESSION,
    "recover-cold": WriteIntent.V2_ROLLOUT_COLD_RECOVERED,
    "migrate-controller-task": WriteIntent.V2_ROLLOUT_TASK_MIGRATED,
    "activate": WriteIntent.V2_ROLLOUT_ACTIVATE,
    "admit-first-write": WriteIntent.V2_ROLLOUT_FIRST_WRITE_ADMISSION,
    "contain": WriteIntent.V2_ROLLOUT_CONTAIN,
}


def _rollout_intent(phase):
    """The intent for one writing phase of `continue_v2_rollout`."""
    try:
        return _ROLLOUT_PHASE_INTENTS[phase]
    except KeyError as exc:
        raise InstallationError("ROLLOUT_PHASE_INTENT_UNKNOWN") from exc


def classify_control_record(record):
    """State class of an authoritative control record (or None when absent).

    Ordering is load-bearing and frozen by the design authority:

    * a `rollout` pending IS its own stage machine and is classified before the
      ordinary V2 mode test, so a mode change cannot move a rollout's class;
    * a bound ``guard.operation`` is the recovery classification, whatever the
      mode says, which is exactly what makes the flatten two-write transaction
      legible: BIND lands in V2_RECOVERY and RELEASE is judged from there;
    * pristine V3 is decided from the generation MEMBERS, never from the
      ``current_generation`` container, which is present-with-nulls when pristine.
    """
    if record is None:
        return "ABSENT"
    # The transitional subtype must be validated BEFORE the legacy V2 mode
    # branches; WRITE_BLOCKED alone would otherwise misclassify it as V2_BLOCKED.
    if "migration" in record:
        validate_control_record_structure(record)
        return "V2_MIGRATION_INTENT"
    if "upgrade" in record:
        upgrade.validate(record)
        return "V2_UPGRADE"
    version = record.get("version")
    if version == VERSION_V3:
        current = record.get("current_generation")
        guard = record.get("guard") or {}
        baseline = record.get("accepted_baseline")
        if (isinstance(baseline, dict)
                and baseline.get("contract_version") == W2_ACCEPTED_CONTROL_VERSION
                and isinstance(current, dict)
                and current.get("installed_generation_id") is None
                and current.get("active_generation_id") is None
                and record.get("rollback_target") is None
                and record.get("pending") is None
                and guard.get("mode") == "WRITE_BLOCKED"
                and guard.get("generation") is None
                and guard.get("operation") is None):
            return "V3_ACCEPTED_CONTROL"
        authority_bearing = (
            not isinstance(current, dict)
            or current.get("installed_generation_id") is not None
            or current.get("active_generation_id") is not None
            or record.get("accepted_baseline") is not None
            or record.get("rollback_target") is not None
            or record.get("pending") is not None
            or guard.get("mode") in ("V2_WRITABLE", "RECOVERY_REQUIRED", "V3_WRITABLE")
            or guard.get("generation") is not None
            or guard.get("operation") is not None)
        return "V3_AUTHORITY_BEARING" if authority_bearing else "V3_PRISTINE"
    if version == VERSION:
        return "V1" if record.get("current") is not None else "V1_UNINSTALLED"
    if version != VERSION_V2:
        return "V2_UNREACHABLE_GUARD"
    guard = record.get("guard") or {}
    if "local_write" in guard:
        validate_setup_write_authority(record)
        return "V2_SETUP_WRITABLE"
    if (record.get("pending") or {}).get("kind") == SETUP_FORWARD_KIND:
        validate_setup_forward(record)
        return "V2_SETUP_FORWARD"
    mode = guard.get("mode")
    pending = record.get("pending")
    kind = pending.get("kind") if isinstance(pending, dict) else None
    if kind == "rollout":
        return "V2_ROLLOUT"
    if mode == "RECOVERY_REQUIRED" or guard.get("operation") is not None:
        return "V2_RECOVERY"
    if mode == "WRITE_BLOCKED":
        return "V2_LEGACY_PENDING" if pending is not None else "V2_BLOCKED"
    if mode == "V2_WRITABLE":
        return "V2_UNINSTALLED" if record.get("current") is None else "V2_COMMITTED"
    if mode == "LEGACY_ACTIVE":
        return "V2_LEGACY_ACTIVE"
    return "V2_UNREACHABLE_GUARD"


def _canonical_record_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"


class _AbsentLeaf(object):
    __slots__ = ()

    def __repr__(self):
        return "<absent>"


#: Sentinel for "this path does not exist in that record".  It must be bound before the
#: diff helpers below run, so it is defined here rather than next to them.
_ABSENT_LEAF = _AbsentLeaf()

#: The FROZEN field vocabulary of the C4 branch rules: every mutation_steps atom the frozen
#: rows declare.  Branch SELECTION speaks exactly these atoms, so a path outside the vocabulary
#: can never select a branch.
_C4_FIELD_ATOMS = frozenset((
    "owner_sid", "version", "current", "pending", "release_floor", "/migration",
    "/guard/mode", "/guard/revision", "/guard/operation", "/guard/generation",
    "/guard/production", "/guard/controller",
    "/pending/stage", "/pending/kind", "/pending/target", "/pending/retirement",
))
#: Atomic containers: reported ONCE when their content changes, which is what makes a
#: whole-subtree replacement (current re-pointed, pending.target swapped) and an array
#: length change single fields rather than a list of leaves.
_C4_CONTAINER_ATOMS = frozenset((
    "current", "release_floor", "/migration",
    "/guard/operation", "/guard/generation", "/guard/production", "/guard/controller",
    "/pending/target", "/pending/retirement",
))
#: Pass-through containers: the container itself is a field when it appears or disappears
#: (pending cleared), AND its changed children are named independently (pending/stage),
#: because the frozen rows use both atoms.
_C4_PASSTHROUGH_ATOMS = frozenset(("pending", "guard"))


def _same_value(before, after):
    """TYPED value equality for the delta layer.  Never Python's bare `==`.

    `1 == True` and `1 == 1.0` are True in Python, but the serializer writes different bytes for
    them (`1` vs `true` vs `1.0`), so a type-only change is a REAL mutation of the persisted
    record.  Comparing with `==` made the policy see "no change", authorize the write, and hand the
    reader a record it refuses.

    Scalars must match in both TYPE and value.  Containers are compared recursively, so a type-only
    change nested inside a dict or an array element is still a mutation -- an important detail,
    because the field-granularity layer compares whole sub-containers at once.
    """
    if before is after:
        return True
    if isinstance(before, bool) != isinstance(after, bool):
        return False
    if isinstance(before, dict) and isinstance(after, dict):
        if set(before) != set(after):
            return False
        return all(_same_value(before[key], after[key]) for key in before)
    if isinstance(before, list) and isinstance(after, list):
        return len(before) == len(after) and all(
            _same_value(left, right) for left, right in zip(before, after))
    if type(before) is not type(after):
        return False
    if type(before) is float:
        # `-0.0 == 0.0` is True in Python, but the serializer writes `-0.0` and `0.0`: the sign of
        # zero is a REAL mutation of the persisted record, exactly like a type change.  NaN stays
        # the deliberate one-sided case -- `nan == nan` is False, so it is reported as a mutation,
        # and a reported mutation can only refuse a write.
        return before == after and str(before) == str(after)
    return before == after


def _record_leaves(value, prefix=""):
    """Flatten a record to {path: leaf} so a mutation can be diffed path by path.

    Containers are recursed; every non-container is a leaf.  A LIST records each element
    under its own index (`/...[]/0`, `/...[]/1`, ...) and records the list itself as a leaf
    only when it is EMPTY, so a length change is expressed as a change of the list node while
    an equal-length change is expressed per element.  Collapsing every element into one `[]`
    key would make a change to element 0 and a change to element 1 indistinguishable, and
    would hide a pure length change completely.
    """
    leaves = {}
    if isinstance(value, dict) and value:
        for key in value:
            leaves.update(_record_leaves(value[key], "%s/%s" % (prefix, key)))
    elif isinstance(value, list) and value:
        for index, item in enumerate(value):
            leaves.update(_record_leaves(item, "%s[]/%d" % (prefix, index)))
    else:
        leaves[prefix or "/"] = value
    return leaves


def _changed_paths(current, proposed):
    """LEAF paths whose value differs between two control records.

    This is the finest granularity and is what the projection check consumes, so a branch can
    only authorize the exact leaves it names.  The walk is structural:

      * a container is compared per child;
      * an equal-length LIST is compared ELEMENT-WISE, so a change to element 0 and a change to
        element 1 are different paths (/x[]/0 vs /x[]/1);
      * a LENGTH change is a change of the list NODE itself (/x), so it can never be confused
        with an element change and can never hide behind one.

    Collapsing every element into a single [] key -- the pre-C4 behaviour -- made the first
    and second indistinguishable and hid the third completely.
    """
    changed = set()

    def walk(before, after, path):
        if isinstance(before, dict) and isinstance(after, dict):
            for key in set(before) | set(after):
                walk(before.get(key, _ABSENT_LEAF), after.get(key, _ABSENT_LEAF),
                     "%s/%s" % (path, key))
            return
        if isinstance(before, list) and isinstance(after, list):
            if len(before) != len(after):
                changed.add(path or "/")
                return
            for index, (left, right) in enumerate(zip(before, after)):
                walk(left, right, "%s[]/%d" % (path, index))
            return
        if not _same_value(before, after):
            changed.add(path or "/")

    walk(current, proposed, "")
    return changed


def _changed_fields(current, proposed):
    """Changed paths at the FROZEN C4 FIELD GRANULARITY.

    The frozen rows declare each branch's mutation set in this vocabulary, so branch SELECTION
    must speak it too.  Three rules produce it:

      * a pass-through container (`pending`, `guard`) that appears or disappears is reported by
        its own name, and its changed children are reported independently (`pending/stage`);
      * an atomic container (`current`, `release_floor`, `guard.operation`, `pending.target`)
        is reported ONCE when its content changes;
      * anything else is reported by its own name.

    Projections stay at leaf granularity, which is strictly narrower, so this never widens what
    a branch may write.
    """
    current = current or {}
    proposed = proposed or {}
    changed = set()
    for key in set(current) | set(proposed):
        before = current.get(key, _ABSENT_LEAF)
        after = proposed.get(key, _ABSENT_LEAF)
        if _same_value(before, after):
            continue
        if not (isinstance(before, dict) and isinstance(after, dict)):
            changed.add("/" + key)
            continue
        if key in _C4_PASSTHROUGH_ATOMS:
            if before is _ABSENT_LEAF or after is _ABSENT_LEAF:
                changed.add("/" + key)
            for sub in set(before) | set(after):
                left = before.get(sub, _ABSENT_LEAF)
                right = after.get(sub, _ABSENT_LEAF)
                if _same_value(left, right):
                    continue
                atom = "/%s/%s" % (key, sub)
                changed.add(atom if atom in _C4_FIELD_ATOMS else "/" + key)
        else:
            # every other container (atomic, or outside the vocabulary) is one field
            changed.add("/" + key)
    return changed


def _branch_projection(branch):
    """The leaf paths this branch may write, whichever shape it declares them in.

    A carried-over branch declares a `projection`; a C4 branch declares a `fields` signature
    (with a leading slash) that IS its projection.  A branch declaring neither projects
    nothing, so the projection check refuses every change rather than waving it through.
    """
    projection = branch.get("projection")
    if projection is not None:
        return projection
    return tuple(str(path).lstrip("/") for path in (branch.get("fields") or ()))


def _path_is_authorized(path, projection):
    """True when `path` lies inside one of the branch's authorized projections.

    A projection naming an array element path (`.../cohort[]`) also authorizes the bare
    subtree, because a length change is reported at the list node.
    """
    for allowed in projection:
        if path == "/" + allowed or path.startswith("/" + allowed + "/"):
            return True
        if allowed.endswith("[]") and path.startswith("/" + allowed[:-2]):
            return True
    return False


#: A version family and its "no current selection" sibling are the SAME authority
#: shape with respect to write permission: `V1_UNINSTALLED` is simply a V1 record whose
#: `current` is null, which is exactly what a first installation leaves behind.  An
#: intent that names one therefore accepts both, and never a different version.
_SOURCE_FAMILY = {
    # ONLY the V1 family is merged: an absent or uninstalled V1 record and an installed V1 record
    # are the same authority shape with respect to write permission.  The V2 entries that used to
    # live here merged V2_LEGACY_PENDING with the write-barren V2_UNINSTALLED exit state and were
    # removed by C4_FINAL_AUTHORITY_DRIFT_CLOSURE_OVERLAY: a branch naming V2_LEGACY_PENDING now
    # serves only V2_LEGACY_PENDING unless it names another source explicitly.
    "V1": ("V1", "V1_UNINSTALLED"),
    "V1_UNINSTALLED": ("V1", "V1_UNINSTALLED"),
}


def _source_classes(sources):
    expanded = []
    for name in sources:
        for member in _SOURCE_FAMILY.get(name, (name,)):
            if member not in expanded:
                expanded.append(member)
    return tuple(expanded)






















# Forward entries are inspectable in the same closed taxonomy. Exact authority is
# reconstructed by restart.transition, not inferred from this projection metadata.
_RESTART_CLASSES = {
    "V2_RESTART_POLICY_ENROL": (("V2_COMMITTED",), ("V2_COMMITTED",)),
    "V2_RESTART_POLICY_REVOKE": (("V2_COMMITTED", "V2_LEGACY_PENDING", "V2_BLOCKED"),
                                 ("V2_BLOCKED", "V2_LEGACY_PENDING")),
    "V2_RESTART_BEGIN": (("V2_COMMITTED", "V2_BLOCKED"), ("V2_LEGACY_PENDING",)),
    "V2_RESTART_ADVANCE": (("V2_LEGACY_PENDING",), ("V2_LEGACY_PENDING",)),
    "V2_RESTART_ACCEPT": (("V2_LEGACY_PENDING",), ("V2_COMMITTED",)),
    "V2_RESTART_FAIL": (("V2_LEGACY_PENDING", "V2_COMMITTED"), ("V2_BLOCKED",)),
    "V2_RESTART_STABLE_RESET": (("V2_COMMITTED",), ("V2_COMMITTED",)),
}
for _restart_name in restart.INTENTS:
    _WRITE_INTENT_POLICY[getattr(WriteIntent, _restart_name)] = [{
        # A retained upgrade terminal has its own classifier even while B4-A
        # runs. restart.transition still reconstructs every permitted substate.
        "sources": _RESTART_CLASSES[_restart_name][0] + ("V2_UPGRADE",),
        "target": _RESTART_CLASSES[_restart_name][1] + ("V2_UPGRADE",),
        "projection": ("restart_policy", "pending", "guard/mode", "guard/revision"),
        "relationship": "B4A_EXACT_RECONSTRUCTED_TRANSITION",
    }]
del _restart_name


for _upgrade_name in upgrade.INTENTS:
    _WRITE_INTENT_POLICY[getattr(WriteIntent, _upgrade_name)] = [{
        "sources": (("V2_COMMITTED", "V2_UPGRADE") if _upgrade_name == upgrade.INTENTS[0] else
                    ("V2_LEGACY_PENDING", "V2_UPGRADE") if _upgrade_name == upgrade.INTENTS[1] else ("V2_UPGRADE",)),
        "target": ("V2_LEGACY_PENDING", "V2_UPGRADE") if _upgrade_name == upgrade.INTENTS[0] else "V2_UPGRADE",
        "projection": upgrade.PROJECTIONS[_upgrade_name],
        "relationship": "COMMITTED_UPGRADE_EXACT_RECONSTRUCTION",
    }]
del _upgrade_name

_WRITE_INTENT_POLICY[WriteIntent.V2_NORMAL_COMPAT_BIND] = [{
    "sources": ("V2_LEGACY_PENDING",), "target": "V2_ROLLOUT",
    "projection": ("pending", "current", "guard/controller", "guard/generation",
                   "guard/production", "guard/revision"),
    "relationship": "EXACT_PRIVATE_LAB_NORMAL_TARGET_HANDOFF",
}]

for _normal_name in upgrade.NORMAL_INTENTS:
    _WRITE_INTENT_POLICY[getattr(WriteIntent, _normal_name)] = [{
        "sources": ("V2_SETUP_WRITABLE",) if _normal_name == upgrade.NORMAL_INTENTS[0] else ("V2_LEGACY_PENDING",),
        "target": "V2_LEGACY_PENDING" if _normal_name == upgrade.NORMAL_INTENTS[0] else "V2_UPGRADE",
        "projection": ("pending", "guard/local_write", "guard/mode", "guard/revision")
            if _normal_name == upgrade.NORMAL_INTENTS[0] else upgrade.PROJECTIONS[upgrade.INTENTS[1]],
        "relationship": "NORMAL_UPGRADE_EXACT_RECONSTRUCTION",
    }]
del _normal_name

for _successor_name in successor.INTENTS:
    _WRITE_INTENT_POLICY[getattr(WriteIntent, _successor_name)] = [{
        "sources": ("V2_UPGRADE",), "target": "V2_UPGRADE",
        "projection": successor.PROJECTIONS[_successor_name],
        "relationship": "TASKS_READY_SUCCESSOR_EXACT_RECONSTRUCTION",
    }]
del _successor_name

for _correction_name in correction.INTENTS:
    _WRITE_INTENT_POLICY[getattr(WriteIntent, _correction_name)] = [{
        "sources": ("V2_UPGRADE",), "target": "V2_UPGRADE",
        "projection": correction.PROJECTIONS[_correction_name],
        "relationship": "UNBOUND_REQUEST_EXACT_RECONSTRUCTION",
    }]
del _correction_name


def authorize_control_write(intent, authoritative_record, proposed_record):
    from . import root_relocation, selection_compaction
    if isinstance(intent, root_relocation.DrainIntent):
        return root_relocation.drain_transition(intent, authoritative_record, proposed_record)
    if isinstance(intent, root_relocation.Intent):
        return root_relocation.transition(intent, authoritative_record, proposed_record)
    if any(root_relocation.DRAIN_KEY in (r or {}) for r in (authoritative_record, proposed_record)):
        raise InstallationError("ROOT_RELOCATION_DRAIN_LEGACY_MUTATION_DENIED")
    restart_blocked_intent = isinstance(intent, restart_blocked.Intent)
    restore_intent = isinstance(intent, selection_compaction.RestoreIntent)
    if not restart_blocked_intent and not restore_intent and (not isinstance(intent, WriteIntent) or intent not in RUNTIME_WRITE_INTENTS):
        raise InstallationError("WRITE_INTENT_UNKNOWN")
    if (proposed_record.get("root_relocation")
            != (authoritative_record or {}).get("root_relocation")):
        raise InstallationError("ROOT_RELOCATION_LEGACY_MUTATION_DENIED")
    if authoritative_record and "root_relocation" in authoritative_record:
        root_relocation.require_writable(authoritative_record)
        if proposed_record.get("root_relocation") != authoritative_record["root_relocation"]:
            raise InstallationError("ROOT_RELOCATION_LEGACY_MUTATION_DENIED")
    if restart_blocked_intent:
        return restart_blocked.transition(intent, authoritative_record, proposed_record)
    if restore_intent:
        return selection_compaction.restore_transition(intent, authoritative_record, proposed_record)
    if not isinstance(intent, WriteIntent) or intent not in RUNTIME_WRITE_INTENTS:
        raise InstallationError("WRITE_INTENT_UNKNOWN")
    if intent.name in normal_compat.INTENTS:
        return normal_compat.transition(intent.name, authoritative_record, proposed_record)
    if intent.name in upgrade.NORMAL_INTENTS:
        return upgrade.normal_transition(intent.name, authoritative_record, proposed_record)
    if intent.name in correction.INTENTS:
        return correction.transition(intent.name, authoritative_record, proposed_record)
    if intent.name in successor.INTENTS:
        return successor.transition(intent.name, authoritative_record, proposed_record)
    if intent.name in upgrade.INTENTS:
        return upgrade.transition(intent.name, authoritative_record, proposed_record)
    if intent.name in restart.INTENTS:
        return restart.transition(intent.name, authoritative_record, proposed_record)
    before, after = restart.legacy_projection(authoritative_record, proposed_record)
    if (before or {}).get("upgrade") is not None:
        if upgrade.own_pending(before):
            raise InstallationError("UPGRADE_OPERATION_REQUIRES_OWN_INTENT")
        if after.get("upgrade") != before["upgrade"]:
            raise InstallationError("UPGRADE_HISTORY_CHANGED")
        before, after = copy.deepcopy(before), copy.deepcopy(after)
        del before["upgrade"]
        del after["upgrade"]
    return _authorize_legacy_control_write(intent, before, after)


def _authorize_legacy_control_write(intent, authoritative_record, proposed_record):
    """The central C2B transition policy.  Pure: no I/O, deny by default.

    Returns None when the write is authorized and raises InstallationError with a closed
    reason code otherwise.  The authoritative record is the one the caller read INSIDE the
    sanctioned write path under its own lock; a caller-held snapshot is never accepted as
    authority.

    The decision unit is the EXACT BRANCH, not the intent: `_WRITE_INTENT_POLICY[intent]` is a
    list of branches, each with its own changed-field signature, projection and authoritative
    pins.  Field authority therefore belongs to (intent, exact branch), and the union of a
    multi-branch intent's projections is never an authority.
    """
    # P0 -- the intent must be a member of the CLOSED runtime type.  A bare string is not
    # a member even when its text matches: WriteIntent.__eq__ compares by identity, so
    # `intent="V2_TRANSFER_RESUME"` reaches this branch and is refused with the closed
    # unknown-intent reason instead of being accepted because the text looked right.
    if not isinstance(intent, WriteIntent) or intent not in RUNTIME_WRITE_INTENTS:
        raise InstallationError("WRITE_INTENT_UNKNOWN")
    # The local subtype uses the same central authorizer and closed intent,
    # without reinterpreting the frozen historical C4 branch/site census.
    local_lifecycle = intent in _SETUP_LIFECYCLE_POLICY and any(
        isinstance(record, dict) and isinstance(record.get("guard"), dict)
        and "local_write" in record["guard"]
        for record in (authoritative_record, proposed_record))
    branches = (_SETUP_LIFECYCLE_POLICY[intent] if local_lifecycle
                else _WRITE_INTENT_POLICY[intent])
    if not branches or not branches[0]["sources"]:
        # reserved-denied: present in the enum so the frozen rollback writers are
        # annotated, but C2B never authorizes the rollback lifecycle.
        raise InstallationError("WRITE_INTENT_RESERVED_DENIED")

    # Forward authority fence, deliberately before classification and proposal
    # validation.  Old transfer branches once accepted null -> recovery here.
    before_pending = (authoritative_record or {}).get("pending")
    after_pending = (proposed_record or {}).get("pending")
    before_kind = before_pending.get("kind") if isinstance(before_pending, dict) else None
    after_kind = after_pending.get("kind") if isinstance(after_pending, dict) else None
    if after_kind not in _LEGACY_PENDING_KINDS + (SELECTED_ARTIFACT_RECOVERY_KIND, SETUP_FORWARD_KIND):
        raise InstallationError("WRITE_INTENT_PENDING_KIND_UNKNOWN")
    if (SETUP_FORWARD_KIND in (before_kind, after_kind) and intent not in (
            WriteIntent.V2_SETUP_FORWARD_PREPARE, WriteIntent.V2_SETUP_FORWARD_ADVANCE,
            WriteIntent.V2_SETUP_WRITE_PROMOTE_FULL)):
        raise InstallationError("WRITE_INTENT_SETUP_FORWARD_REQUIRED")
    if intent not in RECOVERY_WRITE_INTENTS and (
            before_kind == SELECTED_ARTIFACT_RECOVERY_KIND
            or after_kind == SELECTED_ARTIFACT_RECOVERY_KIND):
        raise InstallationError("WRITE_INTENT_RECOVERY_KIND_REQUIRES_RECOVERY_INTENT")

    current_class = classify_control_record(authoritative_record)
    next_class = classify_control_record(proposed_record)

    # P1/P2 -- the AUTHORITATIVE control version is decided first.  No C2B intent serves a V3
    # record, and the old authority gave that refusal its own closed reason code, so it must
    # be reached BEFORE the proposal validators: otherwise a V3-shaped proposal is refused as
    # an invalid record and the version reason is lost.
    if current_class == "V3_ACCEPTED_CONTROL" and intent not in (
            WriteIntent.W2_ACCEPTED_CONTROL_ESTABLISH,
            WriteIntent.W2_ACCEPTED_CONTROL_REFRESH):
        raise InstallationError(V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED)
    if current_class in ("V3_PRISTINE", "V3_ACCEPTED_CONTROL",
                         "V3_AUTHORITY_BEARING") and \
            not any("V3_PRISTINE" in branch["sources"]
                    or "V3_ACCEPTED_CONTROL" in branch["sources"]
                    or "V3_AUTHORITY_BEARING" in branch["sources"]
                    for branch in branches):
        raise InstallationError("WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION")

    # P3 -- the proposal must pass the version-specific reader validator.  This runs before
    # branch selection so an invalid proposal is refused as an invalid proposal, never as a
    # policy denial that happens to be caused by its broken shape.
    next_version = proposed_record.get("version")
    if next_version == VERSION_V2:
        if "guard" in proposed_record:
            validate_guard(proposed_record)
        pending = proposed_record.get("pending")
        if isinstance(pending, dict) and pending.get("kind") == "rollout":
            validate_rollout(pending)
    elif next_version == VERSION_V3:
        if next_class == "V3_ACCEPTED_CONTROL":
            validate_accepted_v3_control_record(proposed_record)
        else:
            validate_pristine_v3_control_record(proposed_record)
    elif next_version != VERSION:
        raise InstallationError("WRITE_INTENT_NEXT_RECORD_INVALID")

    # P3b -- the AUTHORITATIVE record is validated with the same pure validators.  It was
    # written by a previous sanctioned write, so a record that fails here is a corrupt or
    # unknown-shape control record: refuse rather than reason about it.
    if authoritative_record is not None:
        current_version = authoritative_record.get("version")
        if current_version == VERSION_V2:
            if "guard" in authoritative_record:
                validate_guard(authoritative_record)
            current_pending = authoritative_record.get("pending")
            if isinstance(current_pending, dict) and current_pending.get("kind") == "rollout":
                validate_rollout(current_pending)
        elif current_version == VERSION_V3:
            if current_class == "V3_ACCEPTED_CONTROL":
                validate_accepted_v3_control_record(authoritative_record)
            else:
                validate_pristine_v3_control_record(authoritative_record)
        elif current_version != VERSION:
            raise InstallationError("WRITE_INTENT_AUTHORITATIVE_RECORD_INVALID")

    changed = _changed_paths(authoritative_record, proposed_record)
    changed_fields = _changed_fields(authoritative_record, proposed_record)

    # P6 -- exact branch selection.  A branch matches when the authoritative class is one it
    # serves, the proposal lands on a class it declares, EVERY authoritative discriminator pin
    # holds, and the changed-leaf signature is exactly the branch's.  Exactly one branch of the
    # intent must match: field authority belongs to (intent, exact branch), so the union of a
    # multi-branch intent's projections is never an authority and two matching branches are a
    # policy defect, not a permission.
    matched = [branch for branch in branches
               if _branch_matches(branch, authoritative_record, proposed_record,
                                  current_class, next_class, changed_fields)]
    if not matched:
        # A V3 record is refused as a VERSION problem, not as an unsatisfied precondition: no
        # C2B intent serves the V3 control version, and the old authority gave that reason its
        # own code.  Consumers match these codes exactly, so the distinction is preserved.
        if current_class == "V3_ACCEPTED_CONTROL" and intent not in (
                WriteIntent.W2_ACCEPTED_CONTROL_ESTABLISH,
                WriteIntent.W2_ACCEPTED_CONTROL_REFRESH):
            raise InstallationError(V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED)
        if current_class in ("V3_PRISTINE", "V3_ACCEPTED_CONTROL",
                             "V3_AUTHORITY_BEARING"):
            raise InstallationError("WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION")
        raise InstallationError("WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED")
    if len(matched) > 1:
        raise InstallationError("WRITE_INTENT_BRANCH_AMBIGUOUS")
    branch = matched[0]

    if branch.get("relationship") == "SETUP_LOCAL_LIFECYCLE":
        _setup_lifecycle_transition(intent, authoritative_record, proposed_record)

    if intent in RECOVERY_WRITE_INTENTS:
        try:
            if authoritative_record is not None:
                validate_control_record_structure(authoritative_record)
            validate_control_record_structure(proposed_record)
            recovery.validate_transition(intent.name, before_pending, after_pending)
        except recovery.RecoveryContractError as exc:
            raise InstallationError(exc.code) from exc

    if intent == WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE:
        finalization.transition(authoritative_record, proposed_record)
    if intent in HANDOFF_WRITE_INTENTS:
        handoff.transition(intent.name, authoritative_record, proposed_record)

    # P4/P5 -- the target version is DERIVED from the branch table, never read out of a
    # caller-chosen proposal, and only declared migration edges may move it.
    current_version = authoritative_record.get("version") if authoritative_record else None
    if "ABSENT" in branch["sources"]:
        # F4: an ABSENT control root may only be bootstrapped as V1.  F9's generation fuse below
        # is a SEPARATE rule and stays independent: it refuses minting generation AUTHORITY, while
        # this refuses creating a V2 record at all -- even one that carries no generation fields,
        # which is exactly the shape the bootstrap token used to smuggle through.  Bootstrap fuse
        # (a), which forbids any change over an EXISTING record, does not run when the
        # authoritative record is absent, so this check is what governs that case.
        if current_class == "ABSENT" and next_version != VERSION:
            raise InstallationError("WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION")
        if next_version not in (VERSION, VERSION_V2):
            raise InstallationError("WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION")
    elif intent in (WriteIntent.V1_TO_V2_GUARD_ESTABLISH, WriteIntent.V2_ROLLOUT_PREPARE,
                    WriteIntent.V1_SETUP_WRITE_ESTABLISH):
        if next_version != VERSION_V2 or current_version != VERSION:
            raise InstallationError("WRITE_INTENT_ILLEGAL_VERSION_EDGE")
    elif intent == WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3:
        if next_version != VERSION_V3 or current_version != VERSION_V2:
            raise InstallationError("WRITE_INTENT_ILLEGAL_VERSION_EDGE")
    else:
        if next_version != current_version:
            raise InstallationError("WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION")
        if next_version == VERSION_V3 and intent not in (
                WriteIntent.W2_ACCEPTED_CONTROL_ESTABLISH,
                WriteIntent.W2_ACCEPTED_CONTROL_REFRESH):
            raise InstallationError("WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION")

    # Bootstrap generation fuse (b): the creation token may create a RECORD, never a
    # GENERATION.  Hoisted out of the `current_class != "ABSENT"` block on purpose: on a fresh
    # root the authoritative record is None, so a fuse that lives inside that block cannot
    # hold exactly where it matters most.
    if intent == WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH:
        proposed_guard = proposed_record.get("guard")
        generated = (proposed_record.get("version") == VERSION_V3
                     or (isinstance(proposed_guard, dict)
                         and proposed_guard.get("generation") is not None)
                     or proposed_record.get("current_generation") is not None
                     or proposed_record.get("accepted_baseline") is not None
                     or proposed_record.get("rollback_target") is not None)
        if generated:
            raise InstallationError("WRITE_INTENT_NOT_PERMITTED_FOR_CONTROL_VERSION")

    if current_class != "ABSENT":
        if proposed_record.get("owner_sid") != authoritative_record.get("owner_sid"):
            raise InstallationError("WRITE_INTENT_FIELD_FROZEN")
        current_guard = authoritative_record.get("guard")
        if isinstance(current_guard, dict):
            next_guard = proposed_record.get("guard")
            if not isinstance(next_guard, dict) or \
                    next_guard.get("production") != current_guard.get("production"):
                raise InstallationError("WRITE_INTENT_FIELD_FROZEN")

        # The release floor is FROZEN for every branch that does not name it; the ONE branch
        # that may move it (V2_TRANSFER_RESUME V1 completion) is then checked against the
        # AUTHORITATIVE pending target -- never against the proposal's own `current`, which a
        # caller controls.  A branch names the field in `fields` (C4 shape) or in `projection`
        # (carried-over shape), so both spellings are honoured and a branch naming neither
        # keeps the blanket freeze.
        before_floor = authoritative_record.get("release_floor")
        after_floor = proposed_record.get("release_floor")
        if branch.get("relationship") == "release_floor_from_authoritative_target":
            _check_release_floor_relationship(
                authoritative_record, proposed_record, current_class)
        elif after_floor != before_floor:
            raise InstallationError("WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY")

        before_revision = (current_guard or {}).get("revision")
        after_revision = (proposed_record.get("guard") or {}).get("revision")
        if before_revision != after_revision:
            if before_revision is None and type(after_revision) is int:
                # The guard APPEARED (V1 -> V2 guard establishment): the schema migration
                # itself, not a revision bump.
                pass
            elif (type(before_revision) is not int or type(after_revision) is not int
                    or after_revision != before_revision + 1):
                raise InstallationError("WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY")

        # Bootstrap fuse (a): over an EXISTING record the creation token may only reproduce
        # the authoritative bytes verbatim, so it can never become a general mutation
        # authority.  Fuse (b) is hoisted above because it must also hold with no predecessor.
        if intent == WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH and changed:
            raise InstallationError("WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY")

        for path in sorted(changed):
            if not _path_is_authorized(path, _branch_projection(branch)):
                # The offending path rides a SEPARATE closed reason code so a denial names
                # the field it refused without changing the general code consumers match.
                raise InstallationError(
                    "WRITE_INTENT_MUTATION_OUTSIDE_AUTHORITY_FIELD:%s" % path.lstrip("/"))

    # P7 (cont.) -- the resulting state class must be exactly the class this branch declares.
    allowed_targets = _branch_targets(branch)
    if allowed_targets and next_class not in allowed_targets:
        raise InstallationError("WRITE_INTENT_STATE_PRECONDITION_UNSATISFIED")


def _branch_targets(branch):
    """The outcome classes this branch declares, as a tuple of names (empty = unconstrained).

    A C4 branch spells its outcome SET as 	arget/	argets -- a LIST; a carried-over branch
    spells one outcome, possibly a tuple or None.  One canonical reader keeps branch selection
    and the post-match outcome check from disagreeing about the same branch.
    """
    raw = branch.get("target")
    if raw is None:
        raw = branch.get("targets")
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        return tuple(raw)
    return (raw,)


def _branch_matches(branch, authoritative_record, proposed_record, current_class, next_class,
                    changed):
    """True when a write matches this exact branch.  Pure; no I/O, no caller state."""
    if current_class not in _source_classes(branch["sources"]):
        return False
    if branch.get("target_from_source"):
        target = (current_class,)
    else:
        target = _branch_targets(branch)
    if target:
        if next_class not in target:
            return False
    if branch.get("whole_record"):
        if current_class != "ABSENT" and changed:
            return False
    if branch.get("fields") is not None and set(changed) != set(branch["fields"]):
        return False
    guard = (authoritative_record or {}).get("guard") or {}
    pending = (authoritative_record or {}).get("pending")
    kind = pending.get("kind") if isinstance(pending, dict) else None
    stage = pending.get("stage") if isinstance(pending, dict) else None
    if branch.get("modes") is not None and guard.get("mode") not in branch["modes"]:
        return False
    if branch.get("pending_kinds") is not None and kind not in branch["pending_kinds"]:
        return False
    proposed_pending = (proposed_record or {}).get("pending")
    proposed_kind = (proposed_pending.get("kind")
                     if isinstance(proposed_pending, dict) else None)
    if (branch.get("proposed_pending_kinds") is not None
            and proposed_kind not in branch["proposed_pending_kinds"]):
        return False
    if branch.get("pending_stages") is not None and stage not in branch["pending_stages"]:
        return False
    if branch.get("operation") is not None:
        bound = "bound" if guard.get("operation") is not None else "none"
        if bound not in branch["operation"]:
            return False
    relationship = branch.get("relationship")
    if relationship == "release_floor_from_authoritative_target":
        return _release_floor_relationship_ok(authoritative_record, proposed_record,
                                              current_class)
    return True


def _branch_may_touch(branch, path):
    """True when the branch names `path` as a field it may write.

    A C4 branch declares its field signature in `fields` (leading slash) and repeats it as the
    leaf `projection`; a carried-over branch declares only a `projection`.  Both shapes are
    accepted here so the caller never has to guess which one is present.
    """
    fields = branch.get("fields")
    if fields and ("/" + path) in fields:
        return True
    return path in (branch.get("projection") or ())


def _authoritative_pending_target(authoritative_record):
    """The target selection of the AUTHORITATIVE pending transfer, or None."""
    pending = (authoritative_record or {}).get("pending")
    if not isinstance(pending, dict):
        return None
    if pending.get("kind") != "transfer" or pending.get("stage") != "selected":
        return None
    target = pending.get("target")
    return target if isinstance(target, dict) else None


def _release_floor_relationship_ok(authoritative_record, proposed_record, current_class):
    """The exact release-floor contract: target > before, and the floor lands ON the target.

    `proposed.release_floor == authoritative.pending.target.release_order` is MANDATORY; what
    is refused is a target that does not advance the floor, a proposed floor that is not the
    authoritative target's release order, any non-int (a bool is an int subclass and is
    refused explicitly), and any proposal that does not commit the authoritative target.
    """
    target = _authoritative_pending_target(authoritative_record)
    if target is None:
        return False
    before = (authoritative_record or {}).get("release_floor")
    after = proposed_record.get("release_floor")
    order = target.get("release_order")
    for value in (before, after, order):
        if type(value) is not int:
            return False
    if order <= before:
        return False
    if after != order:
        return False
    if proposed_record.get("current") != target:
        return False
    if proposed_record.get("pending") is not None:
        return False
    if current_class not in ("V1", "V1_UNINSTALLED"):
        return False
    return True


def _check_release_floor_relationship(authoritative_record, proposed_record, current_class):
    if not _release_floor_relationship_ok(authoritative_record, proposed_record, current_class):
        raise InstallationError("WRITE_INTENT_RELEASE_FLOOR_CONTRACT")

class Installation:
    def __init__(self, control_root=None, *, scheduler=None):
        self.root = Path(control_root or default_control_root())
        if not self.root.is_absolute():
            raise InstallationError("ABSOLUTE_CONTROL_ROOT_REQUIRED")
        self.scheduler = scheduler if scheduler is not None else windows.Scheduler()

    @property
    def external_dependency_root(self):
        """Externally provisioned payload root; product code never populates it."""
        return self.root / "external-dependencies"

    def _rollout(self, operation_id, expected_revision=None):
        record = require_no_migration_intent(self.read())
        if (not record or record["version"] != VERSION_V2 or not record["pending"]
                or record["pending"]["kind"] != "rollout" or record["pending"]["id"] != operation_id):
            raise InstallationError("ROLLOUT_OPERATION_IDENTITY_CONFLICT")
        if expected_revision is not None and record["guard"]["revision"] != expected_revision:
            raise InstallationError("CONTROL_REVISION_CONFLICT")
        return record

    def _carrier(self, controller):
        root = _roots(controller).install_root
        if (Path(__file__).resolve() != root / "console" / "console_runtime" / "installation.py"
                or Path(sys.executable).resolve() not in (root / "python.exe", root / "pythonw.exe")):
            raise InstallationError("PROTECTED_CONTROLLER_CARRIER_REQUIRED")
        self._verify(controller)

    def materialize_reviewed_artifact(self, *, archive, archive_sha256, manifest_sha256,
                                      operation_id, execution_card):
        import subprocess
        card = execution_card
        if (not _identifier(operation_id) or not isinstance(card, dict)
                or set(card) != {"operation_id", "action", "source_root", "commit", "tree"}
                or card["operation_id"] != operation_id
                or card["action"] != "materialize-reviewed-artifact"):
            raise InstallationError("MATERIALIZATION_CARRIER_BINDING_REQUIRED")
        source = Path(card["source_root"])
        if (Path(__file__).resolve() != source / "console" / "console_runtime" / "installation.py"
                or Path(sys.executable).resolve() != source / ".venv" / "Scripts" / "python.exe"):
            raise InstallationError("REVIEWED_SOURCE_CARRIER_MISMATCH")
        def git(*args):
            return subprocess.run(["git", "-C", str(source), *args], check=True,
                capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        if (git("rev-parse", "HEAD") != card["commit"] or git("rev-parse", "HEAD^{tree}") != card["tree"]
                or git("status", "--porcelain=v1", "--untracked-files=all")):
            raise InstallationError("REVIEWED_SOURCE_CARRIER_DIRTY_OR_CHANGED")
        record = self.read()
        current = record.get("current") if isinstance(record, dict) else None
        roots = current.get("roots") if isinstance(current, dict) else None
        registry_root = roots.get("config_root") if isinstance(roots, dict) else None
        if not registry_root:
            raise InstallationError("REVIEWED_SOURCE_PROJECT_IDENTITY_UNBOUND")
        matches = []
        for project_id in sorted(project_id for project_id in projects.load_registry(registry_root)
                                 if isinstance(project_id, str) and project_id.startswith("project:")):
            try:
                binding = projects.validate_project_worktree(
                    project_id, working_dir=str(source), run_dir_path=registry_root)
            except projects.ProjectResolutionError:
                continue
            if binding["root"] == source.resolve():
                matches.append(project_id)
        if len(matches) != 1:
            raise InstallationError("REVIEWED_SOURCE_PROJECT_IDENTITY_UNBOUND")
        manifest = artifacts.verify_archive(archive, archive_sha256=archive_sha256, manifest_sha256=manifest_sha256)
        if (manifest.get("source", {}).get("commit") != card["commit"]
                or manifest.get("source", {}).get("tree") != card["tree"]):
            raise InstallationError("REVIEWED_ARTIFACT_SOURCE_MISMATCH")
        with self.locked(create=True):
            require_no_migration_claim_on_disk(self.root)
            parent = self.root / "artifacts"
            if not parent.exists():
                windows.protect_new_directory(parent)
            target = artifacts.materialize(archive, archive_sha256=archive_sha256,
                manifest_sha256=manifest_sha256, destination_parent=parent)
        return {"status": "MATERIALIZED", "path": str(target), "closure": "PASS",
            "selection_mutated": False, "task_mutated": False, "application_started": False}

    def prune_unreferenced_artifacts(self, *, execute=False, keep_latest_extra=0):
        """Fail-closed garbage collection for obsolete materialized artifacts.

        Protects every artifact referenced anywhere in selection.json,
        runtime-v2.json, launch-intent.json, or the current Python executable,
        and refuses to run while any pending lifecycle or migration exists.
        """
        if not isinstance(keep_latest_extra, int) or isinstance(keep_latest_extra, bool) or keep_latest_extra < 0:
            raise InstallationError("INVALID_KEEP_EXTRA")
        import shutil
        artifacts_dir = self.root / "artifacts"

        def _collect_digests(obj, out):
            if isinstance(obj, str):
                if artifacts.valid_digest(obj):
                    out.add(obj)
                else:
                    parts = Path(obj).parts
                    for idx, part in enumerate(parts):
                        if part.lower() == "artifacts" and idx + 1 < len(parts):
                            cand = parts[idx + 1]
                            if artifacts.valid_digest(cand):
                                out.add(cand)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _collect_digests(v, out)
            elif isinstance(obj, (list, tuple)):
                for item in obj:
                    _collect_digests(item, out)

        def _dir_usage(path):
            total_bytes = 0
            total_files = 0
            stack = [str(path)]
            while stack:
                cur = stack.pop()
                try:
                    with os.scandir(cur) as it:
                        for entry in it:
                            try:
                                if entry.is_symlink():
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    stack.append(entry.path)
                                elif entry.is_file(follow_symlinks=False):
                                    total_bytes += entry.stat(follow_symlinks=False).st_size
                                    total_files += 1
                            except OSError:
                                pass
                except OSError:
                    pass
            return total_bytes, total_files

        def _plan():
            require_no_migration_claim_on_disk(self.root)
            record = require_no_migration_intent(self.read())
            if not isinstance(record, dict) or not record.get("current"):
                raise InstallationError("ARTIFACT_GC_SELECTION_MISSING")
            if record.get("pending") is not None:
                raise InstallationError("ARTIFACT_GC_BLOCKED_PENDING_OPERATION")
            protected = set()
            for active_key in (
                "current", "rollback", "previous", "pending", "guard",
                "root_relocation", "current_generation", "accepted_baseline",
                "rollback_target",
            ):
                if active_key in record:
                    _collect_digests(record[active_key], protected)
            upg = record.get("upgrade")
            if isinstance(upg, dict):
                _collect_digests(upg.get("target"), protected)
                _collect_digests(upg.get("generation"), protected)
                card = upg.get("card")
                if isinstance(card, dict):
                    _collect_digests(card.get("carrier"), protected)
                    src_rec = card.get("source_record")
                    if isinstance(src_rec, dict):
                        # Protect the immediate previous (rollback) release only,
                        # not recursively nested historical source_record chains.
                        _collect_digests(src_rec.get("current"), protected)
            for aux_name in (RUNTIME_RECORD_V2, LAUNCH_INTENT):
                aux_path = self.root / aux_name
                if aux_path.is_file():
                    try:
                        _collect_digests(json.loads(aux_path.read_text(encoding="utf-8")), protected)
                    except (OSError, json.JSONDecodeError):
                        raise InstallationError("ARTIFACT_GC_AUX_STATE_UNREADABLE")
            try:
                exe_resolved = Path(sys.executable).resolve()
                _collect_digests(str(exe_resolved), protected)
            except OSError:
                pass
            present = []
            if artifacts_dir.is_dir():
                for entry in sorted(os.scandir(artifacts_dir), key=lambda e: e.name):
                    if entry.is_dir(follow_symlinks=False) and artifacts.valid_digest(entry.name):
                        try:
                            mtime_ns = entry.stat(follow_symlinks=False).st_mtime_ns
                        except OSError:
                            mtime_ns = 0
                        present.append((entry.name, Path(entry.path), mtime_ns))
            unreferenced = [item for item in present if item[0] not in protected]
            unreferenced.sort(key=lambda item: item[2], reverse=True)
            extra_kept = [item[0] for item in unreferenced[:keep_latest_extra]]
            protected.update(extra_kept)
            prunable = unreferenced[keep_latest_extra:]
            return record, sorted(protected & {item[0] for item in present}), prunable

        if not execute:
            _record, protected_present, prunable = _plan()
            candidates = []
            total_b = 0
            total_f = 0
            for digest, path, _mtime in prunable:
                b, f = _dir_usage(path)
                total_b += b
                total_f += f
                candidates.append({"archive_sha256": digest, "bytes": b, "files": f})
            return {
                "status": "DRY_RUN",
                "executed": False,
                "protected": protected_present,
                "candidates": candidates,
                "reclaimable_bytes": total_b,
                "reclaimable_files": total_f,
                "removed": [],
                "skipped_locked": [],
            }

        with self.locked(create=False):
            _record, protected_present, prunable = _plan()
            removed = []
            skipped_locked = []
            reclaimed_bytes = 0
            reclaimed_files = 0

            def _handle_readonly(func, path, _exc_info):
                try:
                    os.chmod(path, 0o700)
                    func(path)
                except OSError:
                    pass

            for digest, path, _mtime in prunable:
                b, f = _dir_usage(path)
                try:
                    shutil.rmtree(path, onerror=_handle_readonly)
                    if path.exists():
                        skipped_locked.append({"archive_sha256": digest, "reason": "RESIDUAL_LOCKED"})
                    else:
                        removed.append({"archive_sha256": digest, "bytes": b, "files": f})
                        reclaimed_bytes += b
                        reclaimed_files += f
                except OSError as exc:
                    skipped_locked.append({"archive_sha256": digest, "reason": type(exc).__name__})
        return {
            "status": "PRUNED" if removed else "NO_OP",
            "executed": True,
            "protected": protected_present,
            "removed": removed,
            "skipped_locked": skipped_locked,
            "reclaimed_bytes": reclaimed_bytes,
            "reclaimed_files": reclaimed_files,
        }

    def prepare_v2_rollout(self, *, operation_id, expected_v1_sha256, expected_selection_id,
                           old_artifact, controller_artifact, application_artifact,
                           production, source_root, execution_card, tunnel):
        if not _identifier(operation_id):
            raise InstallationError("ROLLOUT_OPERATION_IDENTITY_REQUIRED")
        with self.locked():  # Deliberately no runtime-owner: old V1 may still own it.
            record = require_v1_or_v2_control(self.read())
            if (not record or record["version"] != VERSION or record["pending"]
                    or record["current"]["selection_id"] != expected_selection_id
                    or artifacts.digest_file(self.root / RECORD) != expected_v1_sha256
                    or record["current"]["artifact"] != old_artifact):
                raise InstallationError("EXPECTED_V1_BINDING_CONFLICT")
            before = copy.deepcopy(record["current"])
            if production != {"role": "production", **production_binding(before)}:
                raise InstallationError("PRODUCTION_BINDING_CONFLICT")
            if not Path(source_root).is_absolute() or not isinstance(execution_card, str) or not execution_card:
                raise InstallationError("EXECUTION_CARD_BINDING_REQUIRED")
            def target(identity):
                value = copy.deepcopy(before)
                value["artifact"] = identity
                value["selection_id"] = uuid.uuid4().hex
                for key in ("install_root", "resource_root"):
                    value["roots"][key] = str(self.root / "artifacts" / identity["archive_sha256"])
                validate_selection(value)
                self._verify(value)
                return value
            controller, application = target(controller_artifact), target(application_artifact)
            self._carrier(controller)
            if application_write_mode(application) != "V2_WRITABLE":
                raise InstallationError("V2_APPLICATION_REQUIRED")
            xml = self._xml(controller)
            target_identity = self.scheduler.plan(xml)["identity"]
            console_identity = self.scheduler.plan(self._console_xml(application))["identity"]
            tunnel_identity = self.scheduler.plan(
                self._tunnel_xml(application, tunnel))["identity"]
            legacy_tasks = {name: (self.scheduler.observe(name) or {}).get("identity")
                for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart",
                             "EMH-MCP-Tunnel")}
            try:
                generation = self._generation_contract(application,
                    controller_artifact=controller["artifact"], tasks={
                        "gateway": {"name": application["task_name"],
                                    "identity": target_identity},
                        "console": {"name": CONSOLE_TASK,
                                    "identity": console_identity},
                        "tunnel": {"name": TUNNEL_TASK,
                                   "identity": tunnel_identity},
                    }, tunnel=tunnel, legacy_tasks=legacy_tasks)
            except generations.GenerationConvergenceError as exc:
                raise InstallationError(exc.code) from exc
            record["version"] = VERSION_V2
            record["guard"] = {"controller": controller, "production": production_binding(before),
                "mode": "WRITE_BLOCKED", "revision": 1, "operation": None,
                "generation": generation}
            record["pending"] = {"id": operation_id, "kind": "rollout", "stage": "guard_prepared",
                "before": before, "target": application, "retirement": {
                    "boot_before": windows.boot_identity(), "source_root": source_root,
                    "task_before": before["task_identity"], "task_target": target_identity,
                    "suppressed": {}, "legacy_runtime": read_lifecycle_record(self.root / RUNTIME_RECORD),
                    "execution_card": execution_card, "old_artifact": old_artifact,
                    "tunnel": copy.deepcopy(tunnel)}}
            validate_rollout(record["pending"])
            validate_guard(record)
            self.save(record, intent=WriteIntent.V2_ROLLOUT_PREPARE)
        return {"status": "GUARD_PREPARED", "operation_id": operation_id,
            "application_start": False, "task_mutation": False}

    def _rollout_health(self, record):
        # Health is read-only, over the same authority roots as the owned child.
        from .health import build_projection_health
        roots = _roots(record["current"])
        health = build_projection_health(str(roots.data_root / "canonical-main"),
            str(roots.data_root / "readmodel" / "generated-v0.1"))
        if (health.get("sqlite") != "CURRENT_AT_CHECKPOINT"
                or health.get("fts") != "CURRENT_AT_PROJECTION"
                or (health.get("read_model") or {}).get("status") != "OK"):
            raise InstallationError("ROLLOUT_HEALTH_NOT_PROVEN")
        return health

    def rollout_report(self, record):
        from .candidate_store_maintenance import observe_store
        pending, guard = record["pending"], record["guard"]
        stage = pending["stage"]
        action = {"guard_prepared": "suppress-writers", "writer_suppression_pending": "suppress-writers",
            "cold_pending_reboot": "recover-cold",
            "cold_recovered": "migrate-controller-task", "controller_task_migrated": "activate",
            "waiting_g3": "admit-first-write", "first_write_admission_open": "contain",
            "first_write_attempt_bound": "contain", "containment": "rollback",
            "rollback_prepared": "rollback", "rollback_post_write": "rollback"}.get(stage)
        gate = {"cold_pending_reboot": "G2", "waiting_g3": "G3"}.get(stage)
        effect = "WAITING_HUMAN_GATE" if gate else "BEFORE_MATCH"
        # Model D: a stage whose only resolvable target is the legacy OLD_B
        # carrier never advertises an executable rollback action.  The store is
        # still classified below, so the report keeps its existing vocabulary.
        legacy_rollback_stage = action == "rollback"
        if stage == "cold_recovered":
            details = pending["retirement"]
            effect = windows.task_migration_effect(self.scheduler.observe(record["current"]["task_name"]),
                details["task_before"], details["task_target"])
            if effect == "UNKNOWN_EFFECT":
                effect, action = "BLOCKED_BY_IDENTITY", None
        if guard["operation"] is not None:
            from .candidate_store_maintenance import observe_store, replacement_effect
            operation = guard["operation"]
            classified = replacement_effect(operation["before"], operation["expected_after_sha256"],
                observe_store(guard["production"]["path"]))
            effect = {"UNCHANGED_BEFORE": "BEFORE_MATCH", "EXPECTED_AFTER": "TARGET_MATCH",
                "EFFECT_ALREADY_SATISFIED": "TARGET_MATCH", "UNKNOWN_EFFECT": "UNKNOWN_EFFECT"}[classified]
            if effect == "UNKNOWN_EFFECT":
                action = None
        if stage == "containment" and any(read_lifecycle_record(self.root / name) is not None
                for name in (RUNTIME_RECORD, RUNTIME_RECORD_V2, LAUNCH_INTENT)):
            action = "recover-control"
        if action in ("activate", "admit-first-write", "rollback"):
            from .candidate_store_maintenance import observe_store
            physical = observe_store(guard["production"]["path"])["physical_class"]
            if physical in ("PARTIAL_TAIL", "CORRUPT", "LEGACY_NONCANONICAL_FINAL_ROW"):
                effect, action = "BLOCKED_BY_PHYSICAL_STORE", None
        if action is not None and legacy_rollback_stage:
            action = None
        runtime, health = None, None
        convergence = self.production_generation_status(record)
        ready_g3 = False
        if stage == "waiting_g3":
            runtime = self.observe_v2(record)
            if (runtime["status"] == "RUNNING" and guard["mode"] == "V2_WRITABLE"
                    and convergence["status"] == "CONVERGED"):
                try:
                    health = self._rollout_health(record)
                    ready_g3 = action == "admit-first-write" and self.read() == record
                except (InstallationError, OSError, ValueError):
                    health = {"status": "NOT_PROVEN"}
            if not ready_g3:
                effect, action, gate = "BLOCKED_BY_IDENTITY", "contain", None
        return {"status": "READY_WAITING_G3" if ready_g3 else "ROLLOUT_PENDING",
            "operation_id": pending["id"], "rollout_kind": "rollout", "stage": stage,
            "write_mode": guard["mode"], "control_revision": guard["revision"],
            "control_sha256": artifacts.digest_file(self.root / RECORD),
            "before_effect": pending["before"]["artifact"], "target_effect": pending["target"]["artifact"],
            "effect_classification": effect, "allowed_next_action": action,
            "rollback_policy": old_b_rollback_policy(),
            "physical_store": observe_store(guard["production"]["path"]),
            "runtime": runtime, "health": health,
            "production_generation": convergence,
            "candidate_writes": "REQUEST_BOUND_ONLY" if stage == "first_write_attempt_bound"
                and guard["mode"] == "V2_WRITABLE" else "DENIED",
            "task_definition": {"before": pending["retirement"].get("task_before"),
                                "target": pending["retirement"].get("task_target")},
            "forbidden_actions": ["select-v1", "abort-to-v1", "automatic-restart", "automatic-resubmit"],
            "human_gate": gate, "first_write_effect": self.first_write_effect(record)}

    def first_write_effect(self, record):
        try:
            return self._first_write_effect(record)
        except (OSError, ValueError, KeyError, TypeError, InstallationError):
            return "UNKNOWN_EFFECT"

    def _first_write_effect(self, record):
        from .candidate_store import CandidateStore
        from .candidate_store_maintenance import observe_store
        pending = record["pending"]
        permit = pending["retirement"].get("first_write")
        if not permit:
            return "ATTEMPT_NOT_BOUND"
        path = Path(record["guard"]["production"]["path"])
        actual = observe_store(path)
        before = permit["before_store_token"]
        if not permit["bound_attempt_id"]:
            return "ATTEMPT_NOT_BOUND" if actual["sha256"] == before["sha256"] else "UNEXPECTED_COMPETING_EFFECT"
        roots = _roots(record["current"])
        audit_path = ((roots.runtime_root / "gateway-audit") if record["current"]["layout"] == "legacy"
                      else roots.data_root / "audit") / "receipts.jsonl"
        from runtime.jcs import jcs_sha256_hex
        intents = []
        with audit_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                if row.get("audit_id") == permit["bound_attempt_id"]:
                    digest = row.pop("receipt_digest", None)
                    if (digest != jcs_sha256_hex(row) or row.get("action") != "receipt.submit"
                            or row.get("metadata", {}).get("audit_phase") != "INTENT"
                            or row.get("input_reference") != "receipt:" + permit["receipt_id"]):
                        return "UNKNOWN_EFFECT"
                    intents.append(row)
        if len(intents) != 1:
            return "UNKNOWN_EFFECT"
        if actual["sha256"] == before["sha256"]:
            return "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT"
        if actual["physical_class"] != "V2_OR_MIXED_VALID_CHAIN":
            return "UNKNOWN_EFFECT"
        raw = path.read_bytes()
        if (artifacts.digest_bytes(raw[:before["bytes"]]) != before["sha256"]
                or actual["sha256"] != artifacts.digest_bytes(raw)):
            return "UNEXPECTED_COMPETING_EFFECT"
        rows = [json.loads(line) for line in raw[before["bytes"]:].splitlines()]
        matches = CandidateStore(path, read_only=True).by_receipt_id(permit["receipt_id"])
        if (len(matches) != 1 or not rows
                or matches[0].get("evidence", {}).get("content_hash") != permit["expected_request_fingerprint"]
                or any(row.get("candidate_id") != matches[0]["candidate_id"]
                       or ((row.get("intake_source") or {}).get("fetch") or {}).get("report_id") != permit["receipt_id"]
                       for row in rows)):
            return "UNEXPECTED_COMPETING_EFFECT"
        # Product effect needs an exact canonical lookup; a status field alone
        # is deliberately insufficient to claim Canonical acceptance.
        if matches[0].get("canonical_refs"):
            from .canonical import CanonicalSession
            from ingestion.receipt import load_receipt
            roots = _roots(record["current"])
            refs = matches[0]["canonical_refs"]
            ingestion = load_receipt(str(roots.data_root / "canonical-main" / "ingestion"), refs["ingestion_id"])
            if (not ingestion or ingestion.get("envelope", {}).get("source_content_hash")
                    != permit["expected_request_fingerprint"]):
                return "UNKNOWN_EFFECT"
            with CanonicalSession(str(roots.data_root / "canonical-main")) as canonical:
                entity_id = refs.get("memory_id")
                if entity_id and canonical.get_entity(entity_id):
                    return "ATTEMPT_BOUND_PRODUCT_EFFECT"
        return "ATTEMPT_BOUND_PHYSICAL_EFFECT"

    def _real_old_gate(self, selection, payload):
        """The exact old artifact writes ONLY a byte-exact private scratch copy."""
        import subprocess
        from .candidate_store_maintenance import scan_bytes
        from .candidate_store import CandidateStore
        root = _roots(selection).install_root
        with windows.path_guard(root):
            manifest = artifacts.verify_directory(root, manifest_sha256=selection["artifact"]["manifest_sha256"])
            if manifest.get("source", {}).get("commit") != EXACT_LEGACY_COMMIT:
                raise InstallationError("EXACT_B9C_ARTIFACT_REQUIRED")
            expected = root / "console" / "console_runtime" / "candidate_store.py"
            # A public create in b9c invokes its old full-save implementation.
            script = """import hashlib,json,pathlib,sys
import console_runtime.candidate_store as module
root, name, digest = sys.argv[1:]
assert pathlib.Path(module.__file__).resolve() == pathlib.Path(root)/'console'/'console_runtime'/'candidate_store.py'
path = pathlib.Path(name)
assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
store = module.CandidateStore(str(path))
before = store.all()
saves = []
original = store._save
def save():
    saves.append(True)
    return original()
store._save = save
result = store.create(candidate_type='RUNTIME_OBSERVATION', project_id='project:m7-synthetic', room_id='room:m7-isolated', claim='isolated old writer compatibility probe', claim_domain='INTERPRETATION', evidence={'source':'isolated'})
assert len(saves) == 1
assert len(store.all()) == len(before) + 1
print(json.dumps({'module':str(pathlib.Path(module.__file__).resolve()),'candidate_id':result['candidate_id'],'full_saves':len(saves)}))
"""
            with tempfile.TemporaryDirectory(prefix="emh-m7-real-old-") as directory:
                probe = Path(directory) / "candidates.jsonl"
                probe.write_bytes(payload)
                before_records = CandidateStore(probe, read_only=True).all()
                result = subprocess.run([str(root / "python.exe"), "-I", "-B", "-c", script,
                    str(root), str(probe), artifacts.digest_bytes(payload)], cwd=directory,
                    capture_output=True, text=True, timeout=60,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if result.returncode != 0:
                    raise InstallationError("REAL_OLD_MUTATION_GATE_FAILED")
                evidence = json.loads(result.stdout)
                if windows.path_key(evidence.get("module", "")) != windows.path_key(expected):
                    raise InstallationError("REAL_OLD_MODULE_PROVENANCE_FAILED")
                if not scan_bytes(probe.read_bytes())["legacy_safe"]:
                    raise InstallationError("REAL_OLD_FULL_SAVE_NOT_LEGACY_SAFE")
                reopened = CandidateStore(probe, read_only=True).all()
                preserved = [item for item in reopened if item["candidate_id"] != evidence["candidate_id"]]
                if preserved != before_records or len(reopened) != len(before_records) + 1:
                    raise InstallationError("REAL_OLD_LOGICAL_ROUNDTRIP_FAILED")
        return {"status": "PASS", "input_sha256": artifacts.digest_bytes(payload), "full_saves": 1}

    def _legacy_rollback_target(self, pending, guard):
        """The exact pre-V2 carrier the old binary is restored from, or nothing.

        Shared by rollback preparation and rollback activation so both bind the
        same verified selection: verified artifact bytes plus the frozen commit.

        Owner ruling (Model D) makes this resolver the single denial point: the
        exact OLD_B carrier is resolved for forensic inspection only and can
        never be handed back as a production rollback target.
        """
        old = copy.deepcopy(pending["before"])
        old["task_identity"] = guard["controller"]["task_identity"]
        self._verify(old)
        old_manifest = artifacts.verify_directory(_roots(old).install_root,
            manifest_sha256=old["artifact"]["manifest_sha256"])
        if old_manifest.get("source", {}).get("commit") != EXACT_LEGACY_COMMIT:
            raise InstallationError("EXACT_B9C_ARTIFACT_REQUIRED")
        self._deny_old_b_production_rollback(old)
        return old

    def _deny_old_b_production_rollback(self, selection):
        """Model D: the exact OLD_B carrier may never be a production rollback target.

        The denial is bound to the artifact's own source commit, never to a
        codename, a supplied contract or a manifest claim: a fabricated but
        syntactically valid generation contract for OLD_B is still denied here.
        A hypothetical, separately reviewed future rollback generation is not
        affected, because it cannot present OLD_B's exact commit identity.
        """
        try:
            manifest = artifacts.verify_directory(_roots(selection).install_root,
                manifest_sha256=selection["artifact"]["manifest_sha256"])
        except (KeyError, TypeError, OSError, ValueError):
            manifest = None
        if (manifest or {}).get("source", {}).get("commit") != EXACT_LEGACY_COMMIT:
            return
        raise InstallationError(OLD_B_NOT_A_PRODUCTION_ROLLBACK_TARGET)

    def _require_rollback_generation_closure(self, old):
        """Production lifecycle gate; P6-A validation never authorizes mutation.

        A V2 artifact contract is necessary but deliberately insufficient here.
        The V3 accepted-baseline resolver and static verifier are read-only
        foundation surfaces; P6-B must supply the operation-bound lifecycle before
        this production path can ever proceed.
        """
        manifest = artifacts.verify_directory(_roots(old).install_root,
            manifest_sha256=old["artifact"]["manifest_sha256"])
        try:
            contract = generations.validate_artifact_contract(
                manifest.get("production_generation_contract"))
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(
                "ROLLBACK_CROSS_CARRIER_CLOSURE_NOT_PROVEN") from exc
        if contract["contract_version"] != generations.ARTIFACT_CONTRACT_VERSION:
            raise InstallationError("ROLLBACK_CROSS_CARRIER_CLOSURE_NOT_PROVEN")
        raise InstallationError(GENERAL_GENERATION_ROLLBACK_LIFECYCLE_NOT_ENABLED)

    def _rollback_rollout(self, record):
        from . import candidate_store_maintenance as maintenance
        pending, guard = record["pending"], record["guard"]
        # Model D denies the exact OLD_B target before any observation, lock,
        # flatten, replacement, scheduler call or control-record write.
        self._deny_old_b_production_rollback(pending["before"])
        if (guard["mode"] not in ("WRITE_BLOCKED", "RECOVERY_REQUIRED")
                or self.observe_v2(record)["status"] != "INSTALLED_STOPPED"):
            raise InstallationError("ROLLBACK_REQUIRES_STOPPED_BLOCKED")
        self._assert_no_runtime_owner()
        old = self._legacy_rollback_target(pending, guard)
        self._require_rollback_generation_closure(old)
        # A proven rollback must publish its own cross-carrier contract.  The
        # selected target contract can never be retained as a false legacy
        # claim.  OLD_B already failed closed above; this window stays closed.
        guard.pop("generation", None)
        path = Path(guard["production"]["path"])
        try:
            if guard["mode"] == "RECOVERY_REQUIRED" and pending["stage"] != "rollback_prepared":
                if not guard["operation"] or pending["stage"] != "rollback_post_write":
                    raise InstallationError("ROLLBACK_RECOVERY_BINDING_REQUIRED")
                guard["mode"] = "WRITE_BLOCKED"
                guard["revision"] += 1
                self.save(record, intent=WriteIntent.V2_ROLLBACK_EXECUTE)
            with self.store_exclusive(record) as lock:
                prepared_window = pending["stage"] == "rollback_prepared"
                try:
                    before = maintenance.observe_store(path)
                except (OSError, ValueError) as exc:
                    if prepared_window:
                        raise InstallationError("ROLLBACK_PREPARED_STORE_CHANGED") from exc
                    raise
                recovering = guard["operation"]
                if prepared_window:
                    # Separate activation invocation: the store must still be the
                    # exact bytes the preparation gate PASSed, and that gate runs
                    # again in full before anything becomes LEGACY_ACTIVE.
                    prepared = pending["retirement"].get("rollback_prepared")
                    if prepared is None or recovering is not None:
                        raise InstallationError("ROLLBACK_PREPARED_BINDING_REQUIRED")
                    token = prepared["store_token"]
                    if (before["physical_class"] != token["physical_class"]
                            or before["sha256"] != token["sha256"]
                            or before["size"] != token["bytes"] or not before["legacy_safe"]):
                        raise InstallationError("ROLLBACK_PREPARED_STORE_CHANGED")
                    self._real_old_gate(old, path.read_bytes())
                    if maintenance.observe_store(path) != before:
                        raise InstallationError("PRODUCTION_CHANGED_DURING_OLD_PROBE")
                elif recovering is not None:
                    effect = maintenance.replacement_effect(recovering["before"], recovering["expected_after_sha256"], before)
                    if recovering["id"] != pending["id"] or effect == "UNKNOWN_EFFECT":
                        raise InstallationError("ROLLBACK_REPLACE_EFFECT_UNKNOWN")
                    if before["physical_class"] == maintenance.PURE_LEGACY:
                        payload = path.read_bytes()
                        self._real_old_gate(old, payload)
                        if maintenance.observe_store(path) != before:
                            raise InstallationError("PRODUCTION_CHANGED_DURING_OLD_PROBE")
                        guard["operation"] = None
                if before["physical_class"] == maintenance.PURE_LEGACY and recovering is None:
                    pending["stage"] = "rollback_pre_write"
                elif before["physical_class"] == maintenance.VALID_CHAIN:
                    pending["stage"] = "rollback_post_write"
                    payload = maintenance.flatten_bytes(path.read_bytes())
                    if recovering and artifacts.digest_bytes(payload) != recovering["expected_after_sha256"]:
                        raise InstallationError("ROLLBACK_EXPECTED_AFTER_CONFLICT")
                    operation = {"id": pending["id"], "before": before,
                        "expected_after_sha256": artifacts.digest_bytes(payload), "expected_physical_class": maintenance.PURE_LEGACY}
                    guard["operation"] = operation
                    guard["revision"] += 1
                    self.save(record, intent=WriteIntent.V2_ROLLBACK_EXECUTE)
                    maintenance.replace_flattened(path, before=before, payload=payload, operation=operation, retained_lock=lock)
                    flattened = maintenance.observe_store(path)
                    self._real_old_gate(old, payload)
                    if maintenance.observe_store(path) != flattened or path.read_bytes() != payload:
                        raise InstallationError("PRODUCTION_CHANGED_DURING_OLD_PROBE")
                    guard["operation"] = None
                elif before["physical_class"] != maintenance.PURE_LEGACY:
                    raise InstallationError("ROLLBACK_INPUT_" + before["physical_class"])
                if not maintenance.observe_store(path)["legacy_safe"]:
                    raise InstallationError("LEGACY_ACTIVE_REQUIRES_PURE_LEGACY")
                pending["target"] = old
                record["current"] = copy.deepcopy(old)
                guard["mode"] = "LEGACY_ACTIVE"
                guard["revision"] += 1
                self.save(record, intent=WriteIntent.V2_ROLLBACK_EXECUTE)
        except Exception:
            guard["mode"] = "RECOVERY_REQUIRED"
            guard["revision"] += 1
            self.save(record, intent=WriteIntent.V2_ROLLBACK_EXECUTE)
            raise
        controller = guard["controller"]
        self.scheduler.enable(controller["task_name"], controller["task_identity"], True)
        self.scheduler.start(controller["task_name"], controller["task_identity"])
        return {"status": "LEGACY_START_PENDING", "operation_id": pending["id"], "stage": pending["stage"]}

    def _prepare_rollback_rollout(self, record):
        """Operator-triggerable rollback PREPARATION that never activates the old binary.

        One invocation performs, under one retained Candidate Store admission lock:
        block writes -> drain admitted writers -> observe -> flatten -> durable
        operation binding -> replace -> observe -> exact real-old compatibility
        gate -> durable prepared binding, then stops in `rollback_prepared`.

        `LEGACY_ACTIVE`, scheduler enable and scheduler start are deliberately
        outside this method. They belong to a separate operator invocation
        (`--phase rollback`) that revalidates the prepared binding first.

        Owner ruling (Model D) denies the exact OLD_B target at the first line:
        preparation itself flattens the production store and therefore is a
        production mutation, so even the prepare-only surface fails closed.
        """
        from . import candidate_store_maintenance as maintenance
        pending, guard = record["pending"], record["guard"]
        self._deny_old_b_production_rollback(pending["before"])
        if (guard["mode"] not in ("WRITE_BLOCKED", "RECOVERY_REQUIRED")
                or self.observe_v2(record)["status"] != "INSTALLED_STOPPED"):
            raise InstallationError("ROLLBACK_REQUIRES_STOPPED_BLOCKED")
        self._assert_no_runtime_owner()
        if guard["operation"] is not None:
            # An in-flight flatten binding belongs to the existing rollback
            # recovery path; preparation never overwrites it or flattens twice.
            raise InstallationError("ROLLBACK_PREPARE_REQUIRES_UNBOUND_STORE")
        old = self._legacy_rollback_target(pending, guard)
        path = Path(guard["production"]["path"])
        # block_writes, then KEEP the Candidate Store admission lock for the whole
        # sequence: publication denies new admission, the retained lock proves the
        # admitted writers drained (store_exclusive waits, then holds).
        record = self._publish_writer_suppression()
        pending, guard = record["pending"], record["guard"]
        try:
            with self.store_exclusive(record) as lock:
                before = maintenance.observe_store(path)
                if before["physical_class"] not in (maintenance.PURE_LEGACY, maintenance.VALID_CHAIN):
                    raise InstallationError("ROLLBACK_INPUT_" + before["physical_class"])
                raw = path.read_bytes()
                payload = (raw if before["physical_class"] == maintenance.PURE_LEGACY
                           else maintenance.flatten_bytes(raw))
                expected = artifacts.digest_bytes(payload)
                operation = {"id": pending["id"], "before": before,
                    "expected_after_sha256": expected,
                    "expected_physical_class": maintenance.PURE_LEGACY}
                # reuse the existing crash-resumable stage: a failure below leaves
                # rollback_post_write + the bound operation durable for recovery.
                pending["stage"] = "rollback_post_write"
                guard["operation"] = operation
                guard["revision"] += 1
                self.save(record, intent=WriteIntent.V2_ROLLBACK_PREPARE)
                if self.read()["guard"]["operation"] != operation:
                    raise InstallationError("DURABLE_OPERATION_BINDING_REQUIRED")
                if before["sha256"] != expected:
                    maintenance.replace_flattened(path, before=before, payload=payload,
                        operation=operation, retained_lock=lock)
                flattened = maintenance.observe_store(path)
                if (flattened["sha256"] != expected
                        or flattened["physical_class"] != maintenance.PURE_LEGACY
                        or not flattened["legacy_safe"]):
                    raise InstallationError("ROLLBACK_FLATTENED_STORE_NOT_PROVEN")
                self._real_old_gate(old, payload)
                if maintenance.observe_store(path) != flattened or path.read_bytes() != payload:
                    raise InstallationError("PRODUCTION_CHANGED_DURING_OLD_PROBE")
                guard["operation"] = None
                token = store_token(path)
                if (token["sha256"] != expected
                        or token["physical_class"] != maintenance.PURE_LEGACY):
                    raise InstallationError("ROLLBACK_PREPARED_TOKEN_MISMATCH")
                pending["retirement"]["rollback_prepared"] = {"operation_id": pending["id"],
                    "store_token": token, "flatten_source_sha256": before["sha256"],
                    "real_old_gate": "PASS"}
                pending["stage"] = "rollback_prepared"
                guard["mode"] = "WRITE_BLOCKED"
                guard["revision"] += 1
                self.save(record, intent=WriteIntent.V2_ROLLBACK_PREPARE)
                if self.read() != record:
                    raise InstallationError("ROLLBACK_PREPARED_STATE_NOT_DURABLE")
        except Exception:
            # Fail closed. The binding stays durable and RECOVERY_REQUIRED keeps
            # denying every later Candidate Store mutation.
            guard["mode"] = "RECOVERY_REQUIRED"
            guard["revision"] += 1
            self.save(record, intent=WriteIntent.V2_ROLLBACK_PREPARE)
            raise
        return self._rollback_prepared_report(record)

    def _rollback_prepared_report(self, record):
        """Report the DURABLE prepared binding, never a fresh unbound re-observation.

        Unreachable for the exact OLD_B carrier, which Model D denies in
        `_prepare_rollback_rollout` before this binding can ever be written.  The
        report still refuses to advertise a rollback activation action, so an
        independently fabricated durable binding cannot be read as a go-ahead.
        """
        pending, guard = record["pending"], record["guard"]
        prepared = pending["retirement"]["rollback_prepared"]
        token = prepared["store_token"]
        return {"status": "ROLLBACK_PREPARED", "operation_id": pending["id"],
            "rollout_kind": "rollout", "stage": pending["stage"],
            "guard_mode": guard["mode"], "write_mode": guard["mode"],
            "control_revision": guard["revision"],
            "control_sha256": artifacts.digest_file(self.root / RECORD),
            "allowed_next_action": None,
            "rollback_policy": old_b_rollback_policy(),
            "physical_store": {"sha256": token["sha256"], "size": token["bytes"],
                "physical_class": token["physical_class"], "legacy_safe": True,
                "file_identity": token["store_file_identity"]},
            "store_legacy_safe": True,
            "flatten_effect": ("ALREADY_LEGACY_SAFE" if prepared["flatten_source_sha256"] == token["sha256"]
                               else "FLATTENED_REPLACED"),
            "real_old_gate_passed": prepared["real_old_gate"] == "PASS",
            "prepared_store_token": token,
            "candidate_writes": "DENIED",
            "old_binary_started": False,
            "scheduler_enabled_for_old_binary": False,
            "scheduler_started_old_binary": False,
            "legacy_active_transition": False,
            "durable_resume_binding_present": True,
            "application_start": False, "task_mutation": False,
            "forbidden_actions": ["automatic-restart", "automatic-activation",
                                  "automatic-resubmit"]}

    def _writer_tasks(self, record):
        return {name: self.scheduler.observe(name) for name in
            ("EMH-Console-Watchdog", "EMH-Console-Autostart", record["pending"]["before"]["task_name"])}

    def _writer_cohort(self, record, tasks=None):
        details = record["pending"]["retirement"]
        # Formal entry checks the protected external carrier. Its identity is
        # not a writer candidate source and cannot exempt a writer-bound PID.
        observations = dict(tasks if tasks is not None else self._writer_tasks(record))
        validate_rollout(record["pending"])
        bound_members = [item["declaration"]["identity"] for item in
            details.get("writer_cohort", {}).get("members", [])]
        snapshot = windows.rollout_writer_snapshot(tasks=observations,
            source_root=details["source_root"], before=record["pending"]["before"],
            legacy=details["legacy_runtime"], carrier=None, bound_members=bound_members)
        try:
            return writers.cohort(snapshot)
        except ValueError as exc:
            raise InstallationError(str(exc)) from exc

    def _writer_checkpoint(self, record, *, intent=None):
        """One durable writer-cohort checkpoint.

        The intent is supplied by the caller when the checkpoint IS the persistence point of
        a declared writing phase, and defaults to the generic V2_WRITER_CHECKPOINT otherwise.
        The suppression phase's FIRST checkpoint -- the one publishing
        `pending.stage = "writer_suppression_pending"` -- therefore carries
        V2_ROLLOUT_WRITER_SUPPRESSION, while its later checkpoints and every other checkpoint
        stay generic.  No default widening: the parameter only ever names the exact mutation
        this call performs.
        """
        record["guard"]["revision"] += 1
        validate_rollout(record["pending"])
        self.save(record, intent=intent or WriteIntent.V2_WRITER_CHECKPOINT)

    def _writer_exit_observed(self, declaration):
        expected = declaration["identity"]
        try:
            with windows.ProcessHandle(expected["pid"]) as handle:
                if not writers.same_identity(expected, handle.identity()):
                    raise InstallationError("WRITER_INCARNATION_CHANGED")
                return handle.exited()
        except windows.ProcessNotRunning:
            return True  # Fresh OS absence; no claim about who caused the exit.

    def _suppress_writers(self, record):
        pending, guard = record["pending"], record["guard"]
        details = pending["retirement"]
        if guard["mode"] != "WRITE_BLOCKED" or guard["operation"] is not None:
            raise InstallationError("WRITER_GUARD_NOT_BLOCKED")
        tasks = self._writer_tasks(record)
        legacy = details["legacy_runtime"]
        if ((legacy and legacy.get("process", {}).get("pid") == os.getpid())
                or any(instance["engine_pid"] == os.getpid() for task in tasks.values() if task
                       for instance in task["instances"])):
            raise InstallationError("EXTERNAL_WRITER_CONTROLLER_REQUIRED")
        initial = self._writer_cohort(record, tasks)
        if any(member.role == "UNKNOWN" for member in initial):
            raise InstallationError("WRITER_COHORT_UNEXPLAINED")
        if any(member.stoppable and member.pid == os.getpid() for member in initial):
            raise InstallationError("EXTERNAL_WRITER_CONTROLLER_REQUIRED")
        state = details.get("writer_cohort")
        if state is None:
            declarations = [member.declaration() for member in initial if member.stoppable]
            declarations.sort(key=lambda item: (item["role"] == "GATEWAY", item["identity"]["pid"]))
            details["writer_cohort"] = state = {"binding": {"rollout": copy.deepcopy(_writer_binding(pending)),
                "controller": copy.deepcopy(guard["controller"])},
                "signature": writers.signature(declarations),
                "members": [{"declaration": declaration, "outcome": "PLANNED"} for declaration in declarations]}
            pending["stage"] = "writer_suppression_pending"
            # The FIRST checkpoint of the suppression phase is this phase's authoritative
            # persistence point: it is the write that publishes the suppression stage and the
            # freshly planned writer cohort.  Later checkpoints in this method are generic.
            self._writer_checkpoint(record, intent=WriteIntent.V2_ROLLOUT_WRITER_SUPPRESSION)
        else:
            writers.validate_state(state, {"rollout": _writer_binding(pending), "controller": guard["controller"]})

        def scan():
            fresh = self._writer_cohort(record)
            expected = [item["declaration"] for item in state["members"]]
            if any(member.role == "UNKNOWN" or member.stoppable and member.declaration() not in expected
                   for member in fresh):
                raise InstallationError("WRITER_COHORT_CHANGED_OR_UNKNOWN")
            return fresh

        scan()
        for name, actual in tasks.items():
            identity = actual and actual["identity"]
            if name in details["suppressed"] and details["suppressed"][name] != identity:
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            if name not in details["suppressed"]:
                details["suppressed"][name] = identity
                self._writer_checkpoint(record)  # Durable disable intent.
            if actual and actual["enabled"]:
                self.scheduler.enable(name, identity, False)
            fresh = self.scheduler.observe(name)
            if (fresh and (fresh["identity"] != identity or fresh["enabled"])
                    or bool(fresh) != bool(actual)):
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")

        # Tunnel is an ingress carrier rather than a Candidate writer.  It is
        # nevertheless part of the generation boundary and must be quiesced
        # under an exact Task identity before a successor can be admitted.
        name = "EMH-MCP-Tunnel"
        try:
            tunnel_task = self.scheduler.observe(name)
        except Exception as exc:
            raise InstallationError("TUNNEL_OBSERVATION_UNAVAILABLE") from exc
        tunnel_identity = tunnel_task and tunnel_task.get("identity")
        if tunnel_task and not artifacts.valid_digest(tunnel_identity):
            raise InstallationError("TUNNEL_TASK_IDENTITY_UNKNOWN")
        if (name in details["suppressed"]
                and details["suppressed"][name] != tunnel_identity):
            raise InstallationError("TUNNEL_TASK_OWNERSHIP_CONFLICT")
        if name not in details["suppressed"]:
            details["suppressed"][name] = tunnel_identity
            self._writer_checkpoint(record)
        if tunnel_task and tunnel_task["enabled"]:
            self.scheduler.enable(name, tunnel_identity, False)
        for instance in (tunnel_task or {}).get("instances", []):
            self.scheduler.stop_instance(name, tunnel_identity, instance["guid"])
        if not _wait(lambda: not (self.scheduler.observe(name) or {}).get(
                "instances"), 5):
            raise InstallationError("TUNNEL_EXIT_NOT_CONFIRMED_NO_FORCE_FALLBACK")
        tunnel_after = self.scheduler.observe(name)
        if (tunnel_after and (tunnel_after["identity"] != tunnel_identity
                or tunnel_after["enabled"] or tunnel_after["instances"]
                or tunnel_after["state"] in (2, 4))
                or bool(tunnel_after) != bool(tunnel_task)):
            raise InstallationError("TUNNEL_TASK_OWNERSHIP_CONFLICT")

        for item in state["members"]:
            declaration = item["declaration"]
            fresh = scan()
            if self._writer_exit_observed(declaration):
                item["outcome"] = "EXIT_OBSERVED"
                self._writer_checkpoint(record)
                continue
            # A prior intent is ambiguous across process failure. Reobserve, but
            # do not silently repeat a Scheduler stop whose effect is unknown.
            if item["outcome"] != "PLANNED":
                raise InstallationError("WRITER_STOP_OUTCOME_PENDING")
            if not any(member.stoppable and member.declaration() == declaration for member in fresh):
                raise InstallationError("WRITER_PRESTOP_NOT_PROVEN")
            with windows.ProcessHandle(declaration["identity"]["pid"]) as handle:
                if not writers.same_identity(handle.identity(), declaration["identity"]):
                    raise InstallationError("WRITER_INCARNATION_CHANGED")
                item["outcome"] = "STOP_INTENT"
                self._writer_checkpoint(record)
                # Recheck after persistence, while retaining the exact OS handle.
                if not any(member.stoppable and member.declaration() == declaration for member in scan()):
                    raise InstallationError("WRITER_PRESTOP_NOT_PROVEN")
                binding = declaration["binding"]
                if declaration["role"] == "GATEWAY":
                    atomic_record(_roots(pending["before"]).runtime_root / "gateway-stop.request", {
                        "version": VERSION, "operation_id": pending["id"],
                        "selection_id": pending["before"]["selection_id"],
                        "incarnation": binding["incarnation"], "process": declaration["identity"],
                        "request": "GRACEFUL_STOP"})
                else:
                    self.scheduler.stop_instance(binding["task"], binding["task_identity"], binding["instance"])
                if not handle.exited(5000):
                    raise InstallationError("WRITER_EXIT_NOT_CONFIRMED_NO_FORCE_FALLBACK")
            item["outcome"] = "EXIT_OBSERVED"
            self._writer_checkpoint(record)
        # No saved outcome (even EXIT_OBSERVED) replaces these fresh checks.
        if any(member.blocking for member in scan()):
            raise InstallationError("WRITER_FINAL_RESIDUE")
        for item in state["members"]:
            if not self._writer_exit_observed(item["declaration"]):
                raise InstallationError("WRITER_FINAL_EXIT_NOT_PROVEN")
        for name, task in self._writer_tasks(record).items():
            identity = details["suppressed"].get(name)
            if ((task is None) != (identity is None) or task and
                    (task["identity"] != identity or task["enabled"] or task["instances"] or task["state"] in (2, 4))):
                raise InstallationError("WRITER_TASK_INSTANCE_RESIDUE")
        pending["stage"] = "cold_pending_reboot"
        self._writer_checkpoint(record)
        return {"status": "WRITER_COHORT_EXIT_OBSERVED", "human_gate": "G2",
            "ingress": windows.rollout_ingress_observation(self.scheduler),
            "old_writer_gone": True, "cold_boundary_complete": False, "reboot_executed": False,
            "journal_quiescence_proven": False, "control_revision": guard["revision"],
            "control_sha256": artifacts.digest_file(self.root / RECORD)}

    def _cold_proof(self, record):
        details = record["pending"]["retirement"]
        boot = windows.boot_identity()
        if boot == details["boot_before"]:
            raise InstallationError("NEW_BOOT_REQUIRED")
        for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart",
                     "EMH-MCP-Tunnel", record["current"]["task_name"]):
            actual = self.scheduler.observe(name)
            captured = details["suppressed"].get(name)
            if captured is None and actual is not None or captured is not None and (
                    actual is None or actual["identity"] != captured or actual["enabled"]
                    or actual["instances"] or actual["state"] in (2, 4)):
                raise InstallationError("COLD_TASK_RESIDUE")
        if any(windows.cold_listener_pids(port) for port in {8787, 8790, record["current"]["port"]}):
            raise InstallationError("COLD_LISTENER_RESIDUE")
        if any(member.blocking for member in self._writer_cohort(record)):
            raise InstallationError("COLD_SOURCE_WRITER_RESIDUE")
        legacy = read_lifecycle_record(self.root / RUNTIME_RECORD)
        if legacy is not None:
            if legacy != details["legacy_runtime"]:
                raise InstallationError("LEGACY_RUNTIME_IDENTITY_CONFLICT")
            validate_runtime(legacy)
            try:
                with windows.ProcessHandle(legacy["process"]["pid"]) as handle:
                    if not handle.exited():
                        raise InstallationError("OLD_INCARNATION_PROCESS_PRESENT")
            except windows.ProcessNotRunning:
                pass
        if (read_lifecycle_record(self.root / RUNTIME_RECORD_V2) is not None
                or read_lifecycle_record(self.root / LAUNCH_INTENT) is not None):
            raise InstallationError("UNKNOWN_RESIDUE")
        return boot, legacy

    def finalize_rollout(self, *, operation_id, expected_revision, expected_control_sha256):
        return finalization.finalize(self, operation_id, expected_revision, expected_control_sha256)

    def continue_v2_rollout(self, *, operation_id, phase, expected_revision,
                            expected_control_sha256, request_fingerprint=None):
        phases = {"suppress-writers", "recover-cold", "recover-control", "migrate-controller-task", "activate",
                  "admit-first-write", "contain", "rollback", "rollback-prepare"}
        if phase not in phases:
            raise InstallationError("ROLLOUT_PHASE_INVALID")
        require_v1_or_v2_control(self.read())
        with self.locked():
            record = self._rollout(operation_id, expected_revision)
            self._carrier(record["guard"]["controller"])
            if artifacts.digest_file(self.root / RECORD) != expected_control_sha256:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            pending, guard = record["pending"], record["guard"]
            stage, details = pending["stage"], pending["retirement"]
            allowed = {"suppress-writers": {"guard_prepared", "writer_suppression_pending"},
                "recover-cold": {"cold_pending_reboot"}, "migrate-controller-task": {"cold_recovered"},
                "activate": {"controller_task_migrated"}, "admit-first-write": {"waiting_g3"},
                "contain": {"waiting_g3", "first_write_admission_open", "first_write_attempt_bound", "activation_pending",
                            "rollback_pre_write", "rollback_post_write", "rollback_prepared", "legacy_ready"},
                "recover-control": {"containment", "activation_pending", "first_write_attempt_bound",
                                    "rollback_pre_write", "rollback_post_write"},
                "rollback": {"containment", "controller_task_migrated", "rollback_post_write",
                             "rollback_prepared"},
                "rollback-prepare": {"containment", "controller_task_migrated", "rollback_pre_write",
                                     "rollback_prepared"}}
            if stage not in allowed[phase]:
                raise InstallationError("ROLLOUT_TRANSITION_REJECTED")
            if phase == "suppress-writers":
                return self._suppress_writers(record)
            if phase == "recover-cold":
                owner = WriterLock(str(self.root / "runtime-owner"))
                try:
                    owner.acquire()
                except WriterAlreadyActiveError as exc:
                    raise InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
                try:
                    boot, legacy = self._cold_proof(record)
                    with self.store_exclusive(record):
                        token = first_write_token(guard["production"]["path"])
                        if token["physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT":
                            raise InstallationError("COLD_STORE_NOT_PURE_LEGACY")
                        if legacy is not None and not windows.remove_matching_json(
                                self.root / RUNTIME_RECORD, lambda value: value == legacy):
                            raise InstallationError("LEGACY_RUNTIME_CHANGED")
                        details["boot_after"] = boot
                        pending["stage"] = "cold_recovered"
                        guard["revision"] += 1
                        self.save(record, intent=_rollout_intent(phase))
                finally:
                    owner.release()
                return {"status": "COLD_RECOVERED", "application_start": False, "store": token}
            if phase == "migrate-controller-task":
                self._assert_no_runtime_owner()
                actual = self.scheduler.observe(record["current"]["task_name"])
                effect = windows.task_migration_effect(actual, details["task_before"], details["task_target"])
                if effect == "UNKNOWN_EFFECT" or actual["instances"] or actual["state"] in (2, 4):
                    raise InstallationError("TASK_OWNERSHIP_CONFLICT")
                xml = self._xml(guard["controller"])
                if self.scheduler.plan(xml)["identity"] != details["task_target"]:
                    raise InstallationError("TASK_TARGET_CHANGED")
                if effect == "BEFORE_MATCH":
                    self.scheduler.register(record["current"]["task_name"], xml, expected_identity=details["task_before"])
                after = self.scheduler.observe(record["current"]["task_name"])
                if windows.task_migration_effect(after, details["task_before"], details["task_target"]) != "TARGET_MATCH":
                    raise InstallationError("TASK_OWNERSHIP_CONFLICT")
                successor_xml = {
                    CONSOLE_TASK: self._console_xml(pending["target"]),
                    TUNNEL_TASK: self._tunnel_xml(
                        pending["target"], details["tunnel"]),
                }
                successor_roles = {CONSOLE_TASK: "console", TUNNEL_TASK: "tunnel"}
                for name, target_xml in successor_xml.items():
                    expected = guard["generation"]["tasks"][
                        successor_roles[name]]["identity"]
                    if self.scheduler.plan(target_xml)["identity"] != expected:
                        raise InstallationError("GENERATION_TASK_TARGET_CHANGED")
                    existing = self.scheduler.observe(name)
                    handoff_state = record.get("rollout_handoff")
                    predecessor = ((handoff_state or {}).get("old_guard", {}).get("generation", {})
                                   .get("tasks", {}).get(successor_roles[name], {}))
                    if (existing and existing["identity"] != expected
                            and handoff_state and handoff_state["status"] == "PREPARED"
                            and handoff_state["new_operation_id"] == pending["id"]
                            and existing["identity"] == predecessor.get("identity")
                            and not existing["enabled"] and not existing["instances"]
                            and existing["state"] not in (2, 4)):
                        self.scheduler.register(name, target_xml,
                                                expected_identity=predecessor["identity"])
                        existing = self.scheduler.observe(name)
                    if existing is None:
                        self.scheduler.register(name, target_xml,
                                                expected_identity=None)
                    elif (existing["identity"] != expected or existing["enabled"]
                          or existing["instances"] or existing["state"] in (2, 4)):
                        raise InstallationError("GENERATION_TASK_OWNERSHIP_CONFLICT")
                    installed = self.scheduler.observe(name)
                    if (not installed or installed["identity"] != expected
                            or installed["enabled"] or installed["instances"]
                            or installed["state"] in (2, 4)):
                        raise InstallationError("GENERATION_TASK_OWNERSHIP_CONFLICT")
                for selection in (guard["controller"], record["current"], pending["target"]):
                    selection["task_identity"] = details["task_target"]
                pending["stage"] = "controller_task_migrated"
                guard["revision"] += 1
                self.save(record, intent=_rollout_intent(phase))
                return {"status": "CONTROLLER_TASK_MIGRATED", "effect_classification": effect, "enabled": False}
            if phase == "activate":
                self._assert_no_runtime_owner()
                if windows.boot_identity() != details.get("boot_after"):
                    raise InstallationError("COLD_BOOT_BINDING_CHANGED")
                for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart",
                             "EMH-MCP-Tunnel", record["current"]["task_name"]):
                    task = self.scheduler.observe(name)
                    identity = (details["task_target"] if name == record["current"]["task_name"]
                                else details["suppressed"].get(name))
                    if identity is None and task is not None or identity is not None and (
                            not task or task["identity"] != identity or task["enabled"]
                             or task["instances"] or task["state"] in (2, 4)):
                        raise InstallationError("ACTIVATION_TASK_BINDING_CHANGED")
                for role in ("console", "tunnel"):
                    expected = guard["generation"]["tasks"][role]
                    task = self.scheduler.observe(expected["name"])
                    if (not task or task["identity"] != expected["identity"]
                            or task["enabled"] or task["instances"]
                            or task["state"] in (2, 4)):
                        raise InstallationError("ACTIVATION_SUCCESSOR_NOT_READY")
                if (any(windows.cold_listener_pids(port) for port in {8787, 8790, record["current"]["port"]})
                        or any(member.blocking for member in self._writer_cohort(record))):
                    raise InstallationError("ACTIVATION_WRITER_RESIDUE")
                with self.store_exclusive(record):
                    self._verify(pending["target"])
                    self._verify_stores(pending["target"])
                    if first_write_token(guard["production"]["path"])["physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT":
                        raise InstallationError("ACTIVATION_STORE_NOT_PURE_LEGACY")
                    record["current"] = copy.deepcopy(pending["target"])
                    guard["mode"] = "V2_WRITABLE"
                    pending["stage"] = "activation_pending"
                    guard["revision"] += 1
                    self.save(record, intent=_rollout_intent(phase))
            elif phase == "admit-first-write":
                handoff_state = record.get("rollout_handoff")
                if (handoff_state and handoff_state["new_operation_id"] == operation_id
                        and handoff_state["new_request_fingerprint"] != request_fingerprint):
                    raise InstallationError("HANDOFF_NEW_REQUEST_BINDING_CHANGED")
                if (not artifacts.valid_digest(request_fingerprint)
                        or self.observe_v2(record)["status"] != "RUNNING"
                        or self.production_generation_status(record)["status"]
                        != "CONVERGED"):
                    raise InstallationError("FIRST_WRITE_READINESS_REQUIRED")
                self._rollout_health(record)
                with self.store_exclusive(record, first_write=True):
                    token = first_write_token(guard["production"]["path"])
                    if token["physical_class"] != "PURE_LEGACY_UNIQUE_CANDIDATE_SNAPSHOT":
                        raise InstallationError("FIRST_WRITE_BEFORE_NOT_PURE_LEGACY")
                    details["first_write"] = {"rollout_operation_id": operation_id,
                        "expected_request_fingerprint": request_fingerprint, "bound_attempt_id": None,
                        "receipt_id": None, "before_store_token": token}
                    pending["stage"] = "first_write_admission_open"
                    guard["revision"] += 1
                    self.save(record, intent=_rollout_intent(phase))
                return {"status": "FIRST_WRITE_ADMISSION_OPEN", "receipt_submitted": False, "before_store_token": token}
            elif phase == "contain":
                guard["mode"] = "WRITE_BLOCKED"
                pending["stage"] = "containment"
                guard["revision"] += 1
                self.save(record, intent=_rollout_intent(phase))
                self._quiesce_successor_carriers(record)
                controller = guard["controller"]
                self.scheduler.enable(controller["task_name"], controller["task_identity"], False)
                observed = self.scheduler.observe(controller["task_name"])
                if not observed or observed["identity"] != controller["task_identity"] or observed["enabled"]:
                    raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            elif phase == "rollback":
                return self._rollback_rollout(record)
            elif phase == "rollback-prepare":
                return self._prepare_rollback_rollout(record)
        if phase == "activate":
            controller = record["guard"]["controller"]
            self.scheduler.enable(controller["task_name"], controller["task_identity"], True)
            self.scheduler.start(controller["task_name"], controller["task_identity"])
            for role in ("console", "tunnel"):
                task = record["guard"]["generation"]["tasks"][role]
                self.scheduler.enable(task["name"], task["identity"], True)
                self.scheduler.start(task["name"], task["identity"])
            if not _wait(lambda: self._rollout(operation_id)["pending"]["stage"] == "waiting_g3", 30):
                raise InstallationError("G3_READINESS_NOT_PROVEN")
            if not _wait(lambda: self.production_generation_status(
                    self._rollout(operation_id))["status"] == "CONVERGED", 30):
                raise InstallationError("PRODUCTION_GENERATION_NOT_CONVERGED")
            return self.rollout_report(self._rollout(operation_id))
        if phase == "contain":
            with self.store_exclusive(record):
                pass
            if not _wait(lambda: self.observe_v2(self.read())["status"] == "INSTALLED_STOPPED", 30):
                raise InstallationError("CONTAINMENT_CHILD_EXIT_NOT_PROVEN")
            return self.rollout_report(self.read())
        if phase == "recover-control":
            return self.recover_control(expected_operation_id=operation_id,
                expected_revision=expected_revision, expected_control_sha256=expected_control_sha256)

    @upgrade.readiness_validation.control_read
    def read(self):
        use_cache = (
            read_record is _read_record_impl
            and validate_control_record_structure is _validate_control_record_structure_impl
            and upgrade.validate_card is _upgrade_validate_card_impl
        )
        raw = None
        raw_sha = None
        deps_before = None
        record_path = self.root / RECORD
        if use_cache:
            try:
                with _open_record_for_read(record_path) as handle:
                    raw = handle.read(_record_read_limit(record_path) + 1)
            except FileNotFoundError:
                upgrade.readiness_validation.bind_control_read(None)
                return None
            if len(raw) >= 16384:
                raw_sha = hashlib.sha256(raw).hexdigest()
                cache_key = (windows.path_key(self.root), raw_sha)
                with _control_read_cache_lock:
                    cached = _control_read_cache.get(cache_key)
                deps_before = upgrade.readiness_validation._dependencies()
                if cached is not None and cached["deps"] == deps_before:
                    record = _decode_record_snapshot(raw, record_path)
                    upgrade.readiness_validation.bind_control_read(record)
                    _control_read_live_dynamic_checks(record, self.root)
                    if upgrade.readiness_validation._dependencies() != deps_before:
                        raise InstallationError("UPGRADE_VALIDATION_CONTEXT_CHANGED")
                    return record
            record = _decode_record_snapshot(raw, record_path)
        else:
            record = read_record(record_path)
        upgrade.readiness_validation.bind_control_read(record)
        if record is None:
            return None
        if record.get("version") not in (VERSION, VERSION_V2, VERSION_V3):
            raise InstallationError("UNSUPPORTED_CONTROL_RECORD_VERSION")
        required = {"version", "owner_sid", "current", "pending", "release_floor"}
        if record["version"] == VERSION_V2:
            required.add("guard")
            if "migration" in record:
                required.add("migration")
        if record["version"] == VERSION_V3:
            # V3 is a superset of the V2 authority shape: the legacy control
            # fields stay authoritative and the generation band is additive.
            required.update(("guard", "current_generation", "accepted_baseline",
                             "rollback_target"))
        if "rollout_completion" in record and record["version"] == VERSION_V2:
            required.add("rollout_completion")
            finalization.validate(record["rollout_completion"])
        if "rollout_handoff" in record and record["version"] == VERSION_V2:
            required.add("rollout_handoff")
            handoff.validate(record["rollout_handoff"])
        if "setup_full_completion" in record:
            required.add("setup_full_completion")
            validate_setup_completion(record)
        if "upgrade" in record and record["version"] == VERSION_V2:
            required.add("upgrade")
            upgrade.validate(record)
        if "restart_policy" in record and record["version"] == VERSION_V2:
            required.add("restart_policy")
            restart.validate(record["restart_policy"])
        if "root_relocation" in record:
            from . import root_relocation
            if record["version"] != VERSION_V2:
                raise InstallationError("ROOT_RELOCATION_REQUIRES_V2")
            required.add("root_relocation")
            root_relocation.validate(record["root_relocation"])
            root_relocation.check_control_location(record, self.root)
        if "root_relocation_drain" in record:
            from . import root_relocation
            required.add(root_relocation.DRAIN_KEY)
            root_relocation.validate_drain_record(record)
            if not record.get("root_relocation") and root_relocation.native_root(str(self.root)) != record[root_relocation.DRAIN_KEY]["source"]:
                raise InstallationError("ROOT_RELOCATION_DRAIN_OWNER_OR_ROOT_CHANGED")
        if (set(record) != required
                or record["owner_sid"] != windows.current_sid()
                or type(record["release_floor"]) is not int or record["release_floor"] < 0):
            raise InstallationError("CONTROL_RECORD_INVALID")
        if record["current"] is not None:
            validate_selection(record["current"])
        pending = record["pending"]
        if isinstance(pending, dict) and pending.get("kind") == "upgrade":
            upgrade.validate(record)
        elif isinstance(pending, dict) and pending.get("kind") == "rollout":
            if record["version"] != VERSION_V2:
                raise InstallationError("CONTROL_ROLLOUT_REQUIRES_V2")
            validate_rollout(pending)
        elif isinstance(pending, dict) and pending.get("kind") == SELECTED_ARTIFACT_RECOVERY_KIND:
            try:
                recovery.validate_pending(pending, record)
            except recovery.RecoveryContractError as exc:
                raise InstallationError(exc.code) from exc
        elif isinstance(pending, dict) and pending.get("kind") == SETUP_FORWARD_KIND:
            validate_setup_forward(record)
        elif pending is not None:
            if (not isinstance(pending, dict) or set(pending) != {
                    "id", "kind", "before", "target", "retirement", "stage"}
                    or pending["kind"] not in ("transfer", "start", "stop", "uninstall")
                    or pending["stage"] not in ("intent", "selected")
                    or not _identifier(pending["id"])):
                raise InstallationError("CONTROL_PENDING_INVALID")
            validate_selection(pending["target"])
            if pending["before"] is not None:
                validate_selection(pending["before"])
            if not isinstance(pending["retirement"], dict):
                raise InstallationError("CONTROL_PENDING_INVALID")
            if pending["stage"] == "selected" and record["current"] != pending["target"]:
                raise InstallationError("CONTROL_SELECTION_CONFLICT")
            if pending["stage"] == "intent" and record["current"] != pending["before"]:
                raise InstallationError("CONTROL_SELECTION_CONFLICT")
            if pending["kind"] != "transfer" and (
                    pending["before"] is None or pending["before"] != pending["target"]
                    or pending["stage"] != "intent"):
                raise InstallationError("CONTROL_PENDING_INVALID")
            if pending["kind"] == "transfer":
                if record["version"] == VERSION and pending["target"]["release_order"] <= record["release_floor"]:
                    raise InstallationError("CONTROL_DOWNGRADE_REJECTED")
                before = pending["before"]
                if before and (before["selection_id"] == pending["target"]["selection_id"]
                        or before["layout"] != pending["target"]["layout"]
                        or before["task_name"] != pending["target"]["task_name"]
                        or before["locator_path"] != pending["target"]["locator_path"]
                        or any(before["roots"][key] != pending["target"]["roots"][key]
                               for key in ("data_root", "config_root", "runtime_root"))):
                    raise InstallationError("CONTROL_SELECTION_CONFLICT")
            retirement = pending["retirement"]
            if retirement:
                if set(retirement) == {"process", "incarnation"}:
                    validate_process(retirement["process"])
                    if pending["before"] is None or not _identifier(retirement["incarnation"]):
                        raise InstallationError("CONTROL_RETIREMENT_INVALID")
                elif set(retirement) == {"legacy", "authorization_ref"}:
                    legacy = retirement["legacy"]
                    if (pending["kind"] != "transfer" or pending["before"] is not None
                            or pending["target"]["layout"] != "legacy"
                            or not isinstance(retirement["authorization_ref"], str)
                            or not retirement["authorization_ref"]
                            or not isinstance(legacy, dict) or set(legacy) != {
                                "task_name", "task_identity", "process", "instance_guid", "port", "data_root", "executable_sha256"}
                            or legacy["task_name"] != pending["target"]["task_name"]
                            or legacy["data_root"] != pending["target"]["roots"]["data_root"]
                            or legacy["port"] != pending["target"]["port"]
                            or not artifacts.valid_digest(legacy["task_identity"])
                            or not artifacts.valid_digest(legacy["executable_sha256"])
                            or not isinstance(legacy["instance_guid"], str) or not legacy["instance_guid"]):
                        raise InstallationError("CONTROL_RETIREMENT_INVALID")
                    validate_process(legacy["process"])
                else:
                    raise InstallationError("CONTROL_RETIREMENT_INVALID")
        # the shared structural rule set -- the writer applies exactly this before it persists
        validate_control_record_structure(record)
        if "migration" in record:
            validate_migration_intent(record, control_root=self.root)
        if (record["version"] == VERSION and record["current"] is not None and pending is None
                and record["release_floor"] != record["current"]["release_order"]):
            raise InstallationError("CONTROL_RELEASE_FLOOR_CONFLICT")
        legacy_pending = (pending if isinstance(pending, dict) and pending.get("kind")
                          in ("transfer", "start", "stop", "uninstall", "rollout") else None)
        artifact_reference_root = self.root
        relocation = record.get("root_relocation") or {}
        if (relocation.get("role"), relocation.get("state")) == ("TARGET", "PREPARED"):
            # This is the frozen, inactive historical source image. Its exact
            # plan-bound reference is readable, while every live-use gate still
            # refuses PREPARED. Keep the real manager root and target identity.
            from .root_relocation import prepared_reference_root
            artifact_reference_root = prepared_reference_root(record, self.root)
        for selection in (record["current"], legacy_pending and legacy_pending["target"],
                          legacy_pending and legacy_pending["before"]):
            if selection is not None and windows.path_key(selection["roots"]["install_root"]) != windows.path_key(
                    artifact_reference_root / "artifacts" / selection["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
        if record["version"] == VERSION_V2:
            validate_guard(record)
            controller = record["guard"]["controller"]
            if windows.path_key(controller["roots"]["install_root"]) != windows.path_key(
                    artifact_reference_root / "artifacts" / controller["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
        elif record["version"] == VERSION_V3:
            # W2 accepts a strictly versioned accepted-control history subtype.
            # Dynamic freshness is separately required at every authority use.
            if classify_control_record(record) == "V3_ACCEPTED_CONTROL":
                validate_accepted_v3_control_record(record)
            else:
                validate_pristine_v3_control_record(record)
            controller = record["guard"]["controller"]
            if windows.path_key(controller["roots"]["install_root"]) != windows.path_key(
                    self.root / "artifacts" / controller["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
        if (use_cache and raw is not None and raw_sha is not None and deps_before is not None
                and _control_read_cache_eligible(record)
                and upgrade.readiness_validation._dependencies() == deps_before):
            cache_key = (windows.path_key(self.root), raw_sha)
            with _control_read_cache_lock:
                if len(_control_read_cache) >= 8:
                    _control_read_cache.pop(next(iter(_control_read_cache)), None)
                _control_read_cache[cache_key] = {"deps": deps_before}
        return record

    @contextmanager
    def locked(self, *, create=False, timeout=0, deadline=None):
        if _owned_control_lock(self.root) is not None:
            raise WriterAlreadyActiveError("CONTROL_LOCK_NOT_REENTRANT")
        if create and not self.root.exists():
            windows.protect_new_directory(self.root)
        with windows.path_guard(self.root):
            lock = WriterLock(str(self.root))
            absolute_deadline = deadline
            deadline = time.monotonic() + timeout if deadline is None else deadline
            while True:
                try:
                    lock.acquire()
                    break
                except WriterAlreadyActiveError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.01)
            if absolute_deadline is not None and time.monotonic() >= absolute_deadline:
                lock.release()
                raise InstallationError("CONTROL_LOCK_DEADLINE_EXCEEDED")
            try:
                token = _CONTROL_LOCK_OWNED.set(lock)
                roots_token = _CONTROL_ROOT_LOCKS.set((*_CONTROL_ROOT_LOCKS.get(), lock))
            except BaseException:
                # `.set()` cannot fail for a well-formed ContextVar; if it ever
                # does, the physical lock must not be stranded.
                lock.release()
                raise
            try:
                yield
            finally:
                try:
                    _CONTROL_ROOT_LOCKS.reset(roots_token)
                except ValueError:
                    pass
                try:
                    _CONTROL_LOCK_OWNED.reset(token)
                except ValueError:
                    # The region was finalised from a DIFFERENT execution context,
                    # so the token cannot be reset there.  That is contextvar
                    # bookkeeping, not a failure of the caller's cleanup: it must
                    # neither surface as a spurious exception nor delay the
                    # physical release, which is what actually must not be skipped.
                    pass
                finally:
                    lock.release()

    def save(self, value, *, intent, expected_control_sha256=None,
             deadline=None, late_effect_code="COMMITTED_AFTER_DEADLINE"):
        """The SOLE sanctioned writer of the authoritative control record.

        Asserts, rather than assumes, that this execution context owns the
        installation write lock FOR THIS ROOT: a still-held lock object bound to
        `self.root`.  A merely-active lock is not ownership, a lock on another
        root is not ownership, and a replayed context whose lease already ended
        is not ownership.  This writer never re-acquires the lock (WriterLock is
        not reentrant, so re-acquiring here would deadlock).

        When `expected_control_sha256` is supplied the write is a compare-and-swap
        on the RAW BYTES of the on-disk record: two distinct byte images can share
        one guard.revision, so revision equality must never authorize a write.
        `guard.revision` is not a content commitment; the digest is.

        `intent` is a MANDATORY keyword naming the exact mutation being performed.
        The check order is frozen by the C2B design authority and must not be
        rearranged -- each step has its own reviewed reason code:

            LOCK -> CAS -> POLICY -> VALIDATE -> WRITE -> READBACK

        The policy is evaluated against the AUTHORITATIVE record re-read here,
        under this context's own lock.  A caller-held snapshot is never authority:
        a writer is free to build `value` from a stale read, and the policy will
        judge the difference against what is actually on disk.

        VALIDATE is the TARGET-SIDE gate and a separate decision from authorization:
        the structural rule set the reader applies (`validate_control_record_structure`)
        is applied to the exact record this call is about to commit, and to the
        authoritative pre-state.  A sanctioned writer must never persist a record the
        reader refuses on the very next read, and must never silently launder a
        pre-state the reader refuses into a legal one by clearing its defect.
        """
        if _owned_control_lock(self.root) is None:
            raise InstallationError("CONTROL_RECORD_WRITE_WITHOUT_LOCK")
        from . import root_relocation, selection_compaction
        relocation_intent = isinstance(intent, root_relocation.Intent)
        drain_intent = isinstance(intent, root_relocation.DrainIntent)
        restore_intent = isinstance(intent, selection_compaction.RestoreIntent)
        if drain_intent and not artifacts.valid_digest(expected_control_sha256):
            raise InstallationError("CONTROL_DIGEST_CONFLICT")
        absent = expected_control_sha256 is root_relocation.ABSENT
        if relocation_intent:
            if ((intent == root_relocation.Intent.TARGET_PREPARE) != absent
                    or not absent and not artifacts.valid_digest(expected_control_sha256)):
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
        elif absent:
            raise InstallationError("CONTROL_DIGEST_CONFLICT")
        if (intent in RECOVERY_WRITE_INTENTS | HANDOFF_WRITE_INTENTS or intent == WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE or isinstance(intent, restart_blocked.Intent) or restore_intent or isinstance(intent, WriteIntent) and intent.name in upgrade.INTENTS + upgrade.NORMAL_INTENTS + successor.INTENTS + correction.INTENTS + normal_compat.INTENTS) and expected_control_sha256 is None:
            raise InstallationError("CONTROL_DIGEST_CONFLICT")
        if intent == WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN:
            pending = value.get("pending")
            if (not isinstance(pending, dict) or not isinstance(pending.get("plan"), dict)
                    or pending["plan"].get("control_sha256") != expected_control_sha256):
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
        path = self.root / RECORD
        if absent:
            if os.path.lexists(path):
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
        elif expected_control_sha256 is not None:
            try:
                current = artifacts.digest_file(path)
            except FileNotFoundError as exc:
                raise InstallationError("CONTROL_DIGEST_CONFLICT") from exc
            if not artifacts.valid_digest(expected_control_sha256) \
                    or current != expected_control_sha256:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
        # Authoritative pre-state: read the record from disk, not from the caller.
        authoritative = read_record(path)
        if intent in (WriteIntent.V2_TRANSFER_REQUEST, WriteIntent.V2_TRANSFER_STOP,
                      WriteIntent.V2_TRANSFER_RESUME) and any(
                "local_write" in (r or {}).get("guard", {})
                for r in (authoritative, value)):
            if expected_control_sha256 is None:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            self._prove_setup_lifecycle_write(authoritative, value, intent)
        if intent in (WriteIntent.V1_SETUP_WRITE_ESTABLISH,
                      WriteIntent.V2_SETUP_WRITE_PROMOTE_FULL,
                      WriteIntent.V2_SETUP_FORWARD_PREPARE,
                      WriteIntent.V2_SETUP_FORWARD_ADVANCE):
            if expected_control_sha256 is None or authoritative is None:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            self._require_setup_locks(authoritative)
            self._carrier(authoritative["current"])
            if intent == WriteIntent.V1_SETUP_WRITE_ESTABLISH:
                authority = value.get("guard", {}).get("local_write", {})
                if (authority.get("source_control_sha256") != expected_control_sha256
                        or authority.get("root_identities") != _setup_root_identities(
                            self.root, authoritative["current"])
                        or authority.get("initial_state") != _setup_state(
                            authoritative["current"],
                            authority.get("initial_state", {}).get("project_id"),
                            require_genesis=True)):
                    raise InstallationError("SETUP_WRITE_PROOF_CHANGED")
            else:
                self._prove_setup_forward_write(authoritative, value, intent)
        if intent == WriteIntent.V2_MIGRATION_INTENT_OPEN:
            proposed_migration = value.get("migration")
            if (not isinstance(proposed_migration, dict)
                    or proposed_migration.get("source_control_sha256")
                    != artifacts.digest_file(path)):
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
        if (authoritative and authoritative.get("restart_policy") is not None
                and not relocation_intent
                and not isinstance(intent, restart_blocked.Intent)
                and isinstance(intent, WriteIntent) and intent.name not in restart.INTENTS
                and intent.name != upgrade.INTENTS[1]):
            # Existing exact transition plus deterministic revocation in one write.
            value["restart_policy"] = restart.revoked(authoritative, "LEGACY_CONTROL_TRANSITION")
        from . import readiness_validation as _rv
        with (nullcontext() if relocation_intent or drain_intent
              else _rv.relocation_validation_scope()):
            authorize_control_write(intent, authoritative, value)
            if relocation_intent:
                root_relocation.writer_proof(self, authoritative, value, intent)
            if drain_intent:
                root_relocation.drain_writer_proof(self, authoritative, value, intent)
            if isinstance(intent, WriteIntent) and intent.name in restart.INTENTS:
                if expected_control_sha256 is None:
                    raise InstallationError("CONTROL_DIGEST_CONFLICT")
                restart.writer_proof(self, authoritative, value, intent.name)
            if isinstance(intent, WriteIntent) and intent.name in normal_compat.INTENTS:
                normal_compat.writer_proof(self, authoritative, value, intent.name)
            if isinstance(intent, WriteIntent) and intent.name in upgrade.INTENTS + upgrade.NORMAL_INTENTS:
                upgrade.writer_proof(self, authoritative, value, intent.name)
            if isinstance(intent, WriteIntent) and intent.name in successor.INTENTS:
                successor.writer_proof(self, authoritative, value, intent.name)
            if isinstance(intent, WriteIntent) and intent.name in correction.INTENTS:
                correction.writer_proof(self, authoritative, value, intent.name)
            if isinstance(intent, restart_blocked.Intent):
                restart_blocked.writer_proof(self, authoritative, value, intent)
            if intent in HANDOFF_WRITE_INTENTS:
                handoff.writer_proof(self, authoritative, value, intent)
            if intent == WriteIntent.V2_ROLLOUT_SUCCESS_FINALIZE:
                proof = finalization.prove(self, authoritative, expected_control_sha256)
                if value.get("rollout_completion") != proof:
                    raise InstallationError("ROLLOUT_COMPLETION_PROOF_CHANGED")
            # VALIDATE -- target-side, after authorization and before the durable commit.
            if authoritative is not None:
                validate_control_record_structure(authoritative)
                if "migration" in authoritative:
                    validate_migration_intent(authoritative, control_root=self.root)
            validate_control_record_structure(value)
        if ((value.get("upgrade") or {}).get("version") in (
                successor.VERSION, correction.VERSION, correction.READ_READY_VERSION, restart_blocked.VERSION)
                and len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":")).encode("utf-8")) + 1 > control_record_limit(value)):
            raise InstallationError("SUCCESSOR_RECORD_TOO_LARGE")
        if "migration" in value:
            validate_migration_intent(value, control_root=self.root)
        if intent in RECOVERY_WRITE_INTENTS:
            # The policy atom is /pending, but a forged audit or copied HIGH
            # Candidate must never turn that atom into deletion/clear authority.
            before_pending = (authoritative or {}).get("pending")
            after_pending = value.get("pending")
            if intent == WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_OPEN:
                approved = recovery.approved_candidate(
                    self, authoritative["current"],
                    after_pending["approval"]["candidate_id"],
                    after_pending["plan"], for_new_operation=True)
                if approved != after_pending["approval"]:
                    raise InstallationError("RECOVERY_APPROVAL_BINDING_CHANGED")
            elif intent == WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_ADVANCE:
                if before_pending.get("audit") != after_pending.get("audit"):
                    proven = recovery.verified_audit_receipt(
                        self, authoritative["current"], before_pending,
                        after_pending["audit"]["receipt"])
                    if proven != after_pending["audit"]:
                        raise InstallationError("RECOVERY_AUDIT_BINDING_CHANGED")
                if (before_pending.get("closure") is None
                        and after_pending.get("closure") is not None):
                    root = recovery.selected_root(self, authoritative["current"])
                    with windows.path_guard(root):
                        artifacts.verify_directory(
                            root, manifest_sha256=before_pending["plan"]["selected"]["manifest_sha256"],
                            require_application_identity=recovery.scan_application_identity_required(
                                root, before_pending["plan"]["selected"]["manifest_sha256"]))
            elif intent == WriteIntent.V1_SELECTED_ARTIFACT_RECOVERY_CLEAR:
                proven = recovery.verified_audit_receipt(
                    self, authoritative["current"], before_pending,
                    before_pending["audit"]["receipt"])
                if proven != before_pending["audit"]:
                    raise InstallationError("RECOVERY_AUDIT_BINDING_CHANGED")
                root = recovery.selected_root(self, authoritative["current"])
                with windows.path_guard(root):
                    artifacts.verify_directory(
                        root, manifest_sha256=before_pending["plan"]["selected"]["manifest_sha256"],
                        require_application_identity=recovery.scan_application_identity_required(
                            root, before_pending["plan"]["selected"]["manifest_sha256"]))
        # Exact bytes this write must produce: the same recipe atomic_record uses.
        intended = json.dumps(value, ensure_ascii=False, sort_keys=True,
                              separators=(",", ":")).encode("utf-8") + b"\n"
        limit = control_record_limit(value)
        if len(intended) > limit:
            raise InstallationError("CONTROL_RECORD_TOO_LARGE")
        intended_sha = artifacts.digest_bytes(intended)
        handoff.verify_execution_images()
        normal_compat.prepare_owner_control_commit(self, intent, expected_control_sha256, intended)
        if deadline is not None and time.monotonic() >= deadline:
            raise InstallationError("CONTROL_WRITE_DEADLINE_EXCEEDED")
        if relocation_intent and intent == root_relocation.Intent.FORWARD_RECOVERY:
            written = path.read_bytes()
            if written != intended:
                raise InstallationError("CONTROL_RECORD_READBACK_MISMATCH")
            return written
        with root_relocation.drain_final_guard(self, authoritative, value, intent):
            atomic_record(path, value, record_root=self.root,
                          control_write_capability=_CONTROL_RECORD_WRITE_CAPABILITY,
                          deadline=deadline, expected_absent=absent)
            written = path.read_bytes()
            if written != intended or artifacts.digest_bytes(written) != intended_sha:
                raise InstallationError("CONTROL_RECORD_READBACK_MISMATCH")
            if deadline is not None and time.monotonic() >= deadline:
                error = InstallationError(late_effect_code)
                error.durable_effect = {"control_sha256": intended_sha,
                                        "pending": value.get("pending"),
                                        "release_floor": value.get("release_floor")}
                raise error
            return written

    def save_binding(self, value, *, intent, expected_control_sha256):
        """Compare-and-swap write.  Delegates to `save()` so the control record
        has exactly ONE persistence path; it no longer persists directly, and it
        carries its own mandatory intent rather than inheriting one."""
        return self.save(value, intent=intent, expected_control_sha256=expected_control_sha256)

    @staticmethod
    def _same_w1_external(expected, observed):
        if (observed.get("compatibility") != "COMPATIBLE"
                or expected["reader_capability_identity"]
                != observed.get("reader_capability_identity")
                or expected["selection_id"] != observed.get("selection_id")
                or expected["selected_generation_id"]
                != observed.get("selected_generation_id")
                or expected["control_core_sha256"]
                != observed.get("control_core_sha256")):
            return False
        old = [entry for entry in expected["observed_state_identity_vector"]
               if entry["source_kind"] != "CONTROL"]
        new = [entry for entry in observed["observed_state_identity_vector"]
               if entry["source_kind"] != "CONTROL"]
        return old == new

    def accepted_control_freshness(self):
        """Revalidate an accepted history at this use boundary, without effects."""
        record = self.read()
        if classify_control_record(record) != "V3_ACCEPTED_CONTROL":
            raise InstallationError(V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED)
        baseline = record["accepted_baseline"]
        root = windows.monotonic_file_identity(self.root, directory=True)
        if {"volume": root["volume"], "file_index": root["file_index"],
                "owner_sid": record["owner_sid"]} != baseline["control_root_identity"]:
            return {"status": "STALE"}
        before_identity = windows.monotonic_file_identity(self.root / RECORD)
        before = (self.root / RECORD).read_bytes()
        observation = generations.observe_w1_compatibility(self)
        after = (self.root / RECORD).read_bytes()
        after_identity = windows.monotonic_file_identity(self.root / RECORD)
        if (before != after or before_identity != after_identity
                or self.read() != record):
            return {"status": "STALE"}
        if observation["compatibility"] != "COMPATIBLE":
            return {"status": "UNKNOWN", "reason_code": observation["reason_code"]}
        if not self._same_w1_external(baseline["w1_proof"], observation):
            return {"status": "STALE"}
        return {"status": "CURRENTLY_VALID",
                "accepted_operation_id": baseline["accepted_operation_id"],
                "control_sha256": artifacts.digest_bytes(after)}

    def accept_w2_control(self, *, w1_proof, expected_control_sha256,
                          expected_selection_id, expected_generation_id,
                          refresh=False, replay_operation_id=None):
        """Exactly one pristine/refresh accepted-baseline write under raw CAS."""
        if (not artifacts.valid_digest(expected_control_sha256)
                or not _identifier(expected_selection_id)
                or not artifacts.valid_digest(expected_generation_id)
                or type(refresh) is not bool):
            raise InstallationError("W2_EXACT_INPUT_REQUIRED")
        generations.validate_w1_proof(w1_proof)
        if w1_proof["compatibility"] != "COMPATIBLE":
            raise InstallationError("W1_COMPATIBLE_PROOF_REQUIRED")
        if (w1_proof["selection_id"] != expected_selection_id
                or w1_proof["selected_generation_id"] != expected_generation_id
                or w1_proof["control_preimage_raw_sha256"]
                != expected_control_sha256):
            raise InstallationError("W1_PROOF_INPUT_CONFLICT")
        if replay_operation_id is not None and not _identifier(replay_operation_id):
            raise InstallationError("W2_REPLAY_OPERATION_INVALID")
        with self.locked():
            path = self.root / RECORD
            raw = path.read_bytes()
            record = self.read()
            state = classify_control_record(record)
            if replay_operation_id is not None:
                baseline = (record["accepted_baseline"]
                            if state == "V3_ACCEPTED_CONTROL" else None)
                if (state != "V3_ACCEPTED_CONTROL"
                        or baseline["accepted_operation_id"] != replay_operation_id
                        or baseline["source_control_raw_sha256"]
                        != expected_control_sha256
                        or baseline["selection_id"] != expected_selection_id
                        or baseline["selected_generation_id"]
                        != expected_generation_id
                        or baseline["w1_proof"] != w1_proof):
                    raise InstallationError("W2_REPLAY_OPERATION_CONFLICT")
                return {"status": "IDEMPOTENT_PASS",
                        "historical_operation_id": replay_operation_id,
                        "freshness": self.accepted_control_freshness()["status"]}
            if ((not refresh and state != "V3_PRISTINE")
                    or (refresh and state != "V3_ACCEPTED_CONTROL")):
                raise InstallationError("W2_STATE_PRECONDITION_UNSATISFIED")
            if (artifacts.digest_bytes(raw) != expected_control_sha256
                    or record["current"]["selection_id"] != expected_selection_id):
                raise InstallationError("W2_CONTROL_PRESTATE_STALE")
            fresh = generations.observe_w1_compatibility(self)
            if fresh["compatibility"] != "COMPATIBLE":
                raise InstallationError("W1_UNKNOWN_OR_INCOMPATIBLE")
            if (fresh["control_preimage_raw_sha256"] != expected_control_sha256
                    or fresh["selection_id"] != expected_selection_id
                    or fresh["selected_generation_id"] != expected_generation_id
                    or fresh["observed_state_identity_vector"]
                    != w1_proof["observed_state_identity_vector"]
                    or fresh["reader_capability_identity"]
                    != w1_proof["reader_capability_identity"]
                    or fresh["control_core_sha256"] != w1_proof["control_core_sha256"]):
                raise InstallationError("W1_PROOF_STALE")
            root = windows.monotonic_file_identity(self.root, directory=True)
            target = copy.deepcopy(record)
            target["accepted_baseline"] = {
                "contract_version": W2_ACCEPTED_CONTROL_VERSION,
                "accepted_operation_id": uuid.uuid4().hex,
                "source_control_raw_sha256": expected_control_sha256,
                "source_control_file_identity":
                    fresh["observed_state_identity_vector"][0]["physical_file_identity"],
                "control_root_identity": {
                    "volume": root["volume"], "file_index": root["file_index"],
                    "owner_sid": record["owner_sid"]},
                "control_core_sha256": fresh["control_core_sha256"],
                "selection_id": expected_selection_id,
                "selected_generation_id": expected_generation_id,
                "generation_state": {
                    "installed_generation_id": None,
                    "active_generation_id": None, "guard_generation": None},
                "accepted_control_revision": record["guard"]["revision"],
                "w1_proof": w1_proof,
            }
            intent = (WriteIntent.W2_ACCEPTED_CONTROL_REFRESH if refresh else
                      WriteIntent.W2_ACCEPTED_CONTROL_ESTABLISH)
            written = self.save(target, intent=intent,
                                expected_control_sha256=expected_control_sha256)
            if written != _canonical_record_bytes(target) or self.read() != target:
                raise InstallationError("W2_CONTROL_READBACK_MISMATCH")
            post = generations.observe_w1_compatibility(self)
            status = ("CURRENTLY_VALID" if self._same_w1_external(w1_proof, post)
                      else "STALE_AFTER_COMMIT")
            return {"status": status,
                    "accepted_operation_id": target["accepted_baseline"][
                        "accepted_operation_id"],
                    "control_sha256": artifacts.digest_bytes(written)}

    def _migration_application_stopped(self, record):
        """Observe the selected task, owner and listener before either migration edge."""
        task = self.scheduler.observe(record["current"]["task_name"])
        if task and task.get("identity") != record["current"]["task_identity"]:
            raise InstallationError("MIGRATION_TASK_IDENTITY_CONFLICT")
        if (task and (task.get("instances") or task.get("state") in (2, 4))
                or windows.listener_pids(record["current"]["port"])):
            raise InstallationError("MIGRATION_APPLICATION_RUNNING")
        self._assert_no_runtime_owner()
        for name in (LAUNCH_INTENT, RUNTIME_RECORD, RUNTIME_RECORD_V2):
            if read_lifecycle_record(self.root / name) is not None:
                raise InstallationError("MIGRATION_RUNTIME_RESIDUE")

    def migrate_v3_state(self, *, expected_control_sha256, operation_id=None):
        """Publish exactly one durable V2 migration intent; never write V3 here."""
        if not artifacts.valid_digest(expected_control_sha256):
            raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
        with self.locked():
            path = self.root / RECORD
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise InstallationError("MIGRATION_CONTROL_STORAGE_UNAVAILABLE") from exc
            record = self.read()
            if record is None:
                raise InstallationError("MIGRATION_CONTROL_STORAGE_UNAVAILABLE")
            if record["version"] == VERSION_V3:
                return {"status": "V3_ALREADY_PERSISTED", "control_sha256": artifacts.digest_bytes(raw),
                        "version": VERSION_V3, "written": False, "rollback_enabled": False}
            if operation_id is not None:
                raise InstallationError("MIGRATION_CALLER_OPERATION_ID_FORBIDDEN")
            if "migration" in record:
                raise InstallationError("MIGRATION_OPERATION_ALREADY_ACTIVE")
            if artifacts.digest_bytes(raw) != expected_control_sha256:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            if record["version"] != VERSION_V2:
                raise InstallationError("MIGRATE_TO_V2_FIRST_REQUIRED")
            if record["pending"] is not None:
                raise InstallationError("MIGRATION_REQUIRES_NO_PENDING_OPERATION")
            if record["current"] is None:
                raise InstallationError("MIGRATION_REQUIRES_COMMITTED_SELECTION")
            guard = record["guard"]
            if guard["operation"] is not None or guard["mode"] != "WRITE_BLOCKED":
                raise InstallationError("MIGRATION_REQUIRES_WRITE_BLOCKED")
            self._migration_application_stopped(record)
            with self.store_exclusive(record):
                # The installation -> Candidate admission order drains an earlier
                # admitted writer before intent publication and readback.
                if path.read_bytes() != raw:
                    raise InstallationError("CONTROL_DIGEST_CONFLICT")
                intent = copy.deepcopy(record)
                intent["guard"]["revision"] += 1
                intent["migration"] = {
                    "schema": MIGRATION_INTENT_SCHEMA,
                    "operation_id": uuid.uuid4().hex,
                    "source_control_sha256": artifacts.digest_bytes(raw),
                    "source_format": 2, "target_format": 3,
                    "selection_identity": {
                        "current_selection_id": record["current"]["selection_id"],
                        "controller_selection_id": guard["controller"]["selection_id"],
                        "current_artifact_sha256": record["current"]["artifact"]["archive_sha256"],
                        "controller_artifact_sha256": guard["controller"]["artifact"]["archive_sha256"],
                    },
                    "installation_identity": {"control_root": str(self.root),
                                              "owner_sid": record["owner_sid"]},
                }
                validate_migration_intent(intent, control_root=self.root)
                written = self.save_binding(intent, intent=WriteIntent.V2_MIGRATION_INTENT_OPEN,
                                            expected_control_sha256=expected_control_sha256)
                if path.read_bytes() != written or self.read() != intent:
                    raise InstallationError("MIGRATION_INTENT_READBACK_INVALID")
                return {"status": "MIGRATION_INTENT_PERSISTED", "version": VERSION_V2,
                        "operation_id": intent["migration"]["operation_id"],
                        "control_sha256": artifacts.digest_bytes(written),
                        "source_control_sha256": intent["migration"]["source_control_sha256"],
                        "recovery_required": True, "written": True}

    def recover_v3_migration(self, *, expected_operation_id, expected_control_sha256):
        """Commit the one durable operation, comparing caller ID without accepting it as authority."""
        if not artifacts.valid_digest(expected_control_sha256):
            raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
        with self.locked():
            path = self.root / RECORD
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise InstallationError("MIGRATION_CONTROL_STORAGE_UNAVAILABLE") from exc
            record = self.read()
            if record is None:
                raise InstallationError("MIGRATION_CONTROL_STORAGE_UNAVAILABLE")
            if record["version"] == VERSION_V3:
                return {"status": "V3_ALREADY_PERSISTED", "control_sha256": artifacts.digest_bytes(raw),
                        "version": VERSION_V3, "written": False, "rollback_enabled": False}
            if "migration" not in record:
                raise InstallationError("MIGRATION_INTENT_REQUIRED")
            validate_migration_intent(record, control_root=self.root)
            if (not _identifier(expected_operation_id)
                    or record["migration"]["operation_id"] != expected_operation_id):
                raise InstallationError("MIGRATION_OPERATION_IDENTITY_CONFLICT")
            if artifacts.digest_bytes(raw) != expected_control_sha256:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            self._migration_application_stopped(record)
            migrated = {key: copy.deepcopy(value) for key, value in record.items()
                        if key not in ("guard", "migration")}
            migrated["version"] = VERSION_V3
            migrated["current_generation"] = {"installed_generation_id": None,
                                              "active_generation_id": None}
            migrated["accepted_baseline"] = None
            migrated["rollback_target"] = None
            migrated_guard = copy.deepcopy(record["guard"])
            migrated_guard["generation"] = None
            migrated_guard["operation"] = None
            migrated["guard"] = migrated_guard
            validate_pristine_v3_control_record(migrated)
            written = self.save_binding(
                migrated, intent=WriteIntent.V2_MIGRATION_INTENT_COMMIT_TO_V3,
                expected_control_sha256=expected_control_sha256)
            if path.read_bytes() != written or self.read() != migrated:
                raise InstallationError("MIGRATION_READBACK_INVALID")
            return {"status": "V3_PERSISTED_VALID", "previous_version": VERSION_V2,
                    "control_sha256": artifacts.digest_bytes(written), "version": VERSION_V3,
                    "written": True, "rollback_enabled": False,
                    "generation_facts_created": False}

    def _require_setup_ingress(self, record, *, carrier_root, executable,
                               launcher, module_origins, require_cli_launcher):
        selected_root = _roots(record["current"]).install_root
        if (windows.path_key(carrier_root) != windows.path_key(selected_root)
                or windows.path_key(executable) not in {
                    windows.path_key(selected_root / "python.exe"),
                    windows.path_key(selected_root / "pythonw.exe")}
                or not isinstance(module_origins, dict)
                or set(module_origins) != set(generations.LOCAL_CLI_MODULES)
                or any(windows.path_key(origin) != windows.path_key(selected_root / name)
                       for name, origin in module_origins.items())
                or require_cli_launcher and windows.path_key(launcher) != windows.path_key(
                    selected_root / generations.LOCAL_CLI_ENTRYPOINT)):
            raise InstallationError("SETUP_WRITE_CARRIER_MISMATCH")

    @contextmanager
    def _setup_write_exclusive(self, record):
        """Nonblocking Installation -> Candidate -> Canonical writer locks."""
        paths = (production_binding(record["current"])["lock_root"],
                 _setup_roots(record["current"]).canonical_root)
        locks, token = [], None
        try:
            for path in paths:
                lock = WriterLock(str(path))
                lock.acquire()
                locks.append(lock)
            token = _SETUP_WRITE_LOCKS.set((str(self.root), tuple(locks)))
            yield
        finally:
            if token is not None:
                _SETUP_WRITE_LOCKS.reset(token)
            for lock in reversed(locks):
                lock.release()

    def _require_setup_locks(self, record):
        held = _SETUP_WRITE_LOCKS.get()
        paths = (production_binding(record["current"])["lock_root"],
                 _setup_roots(record["current"]).canonical_root)
        if (held is None or held[0] != str(self.root) or len(held[1]) != 2
                or any(not lock.held or windows.path_key(lock.data_dir) != windows.path_key(path)
                       for lock, path in zip(held[1], paths))):
            raise InstallationError("SETUP_WRITE_LOCKS_REQUIRED")

    def initialize_setup_writes(self, *, project_id, operation_id, expected_control_sha256):
        """One CAS publication; no Candidate fabrication or Task effects."""
        if not _identifier(operation_id) or not artifacts.valid_digest(expected_control_sha256):
            raise InstallationError("SETUP_WRITE_OPERATION_BINDING_REQUIRED")
        with self.locked():
            record = require_no_migration_intent(self.read())
            if record and "local_write" in record.get("guard", {}):
                authority = _require_setup_write_current(self, record)
                if (authority["operation_id"] != operation_id
                        or authority["source_control_sha256"] != expected_control_sha256
                        or authority["initial_state"]["project_id"] != project_id):
                    raise InstallationError("SETUP_WRITE_OPERATION_CONFLICT")
                return {"status": "SETUP_WRITES_READY", "written": False,
                        "operation_id": operation_id,
                        "control_sha256": artifacts.digest_file(self.root / RECORD)}
            if (not record or record["version"] != VERSION
                    or record["current"] is None or record["pending"] is not None):
                raise InstallationError("SETUP_WRITE_REQUIRES_COMMITTED_V1")
            self._carrier(record["current"])
            with self._setup_write_exclusive(record):
                proof = _setup_state(record["current"], project_id, require_genesis=True)
                proposal = copy.deepcopy(record)
                proposal["version"] = VERSION_V2
                proposal["guard"] = {
                    "controller": copy.deepcopy(record["current"]),
                    "production": production_binding(record["current"]),
                    "mode": "V2_WRITABLE", "revision": 1, "operation": None,
                    "local_write": {
                        "schema": SETUP_WRITE_SCHEMA, "operation_id": operation_id,
                        "source_control_sha256": expected_control_sha256,
                        "selection_sha256": artifacts.digest_bytes(
                            _canonical_record_bytes(record["current"])),
                        "root_identities": _setup_root_identities(self.root, record["current"]),
                        "initial_state": proof}}
                raw = self.save(proposal, intent=WriteIntent.V1_SETUP_WRITE_ESTABLISH,
                                expected_control_sha256=expected_control_sha256)
                return {"status": "SETUP_WRITES_READY", "written": True,
                        "operation_id": operation_id, "control_sha256": artifacts.digest_bytes(raw)}

    def _setup_forward_proof(self, source):
        """Modern chain evidence, deliberately separate from legacy first-write tokens."""
        authority = _require_setup_write_current(self, source)
        roots = _setup_roots(source["current"])
        state = _setup_state(source["current"], authority["initial_state"]["project_id"])
        if not state["candidate_present"] or not state["candidate_count"]:
            raise InstallationError("SETUP_FORWARD_BUSINESS_CHAIN_REQUIRED")
        token = store_token(roots.candidate_store_path)
        if token["physical_class"] != "V2_OR_MIXED_VALID_CHAIN":
            raise InstallationError("SETUP_FORWARD_V2_CHAIN_REQUIRED")
        from .candidate_store import CandidateStore
        candidates = CandidateStore(roots.candidate_store_path, read_only=True).all()
        sources = set()
        from runtime.engine import JournalEngine
        from ingestion.receipt import load_receipt
        engine = JournalEngine(str(roots.canonical_root))
        try:
            engine.open(read_only=True)
            for candidate in candidates:
                refs = candidate.get("canonical_refs") or {}
                if candidate.get("status") != "APPROVED" or not refs.get("memory_id"):
                    raise InstallationError("SETUP_FORWARD_UNFINISHED_CANDIDATE")
                memory = engine.state.get(refs["memory_id"])
                report = load_receipt(str(roots.canonical_root / "ingestion"), refs.get("ingestion_id", ""))
                checkpoint = (report or {}).get("checkpoint") or {}
                if (not memory or memory[1].get("claim") != candidate.get("claim")
                        or (report or {}).get("status") != "COMMITTED_CHECKPOINTED"
                        or checkpoint.get("checkpoint_id") != refs.get("checkpoint_id")
                        or checkpoint.get("canonical_revision") != refs.get("canonical_revision")):
                    raise InstallationError("SETUP_FORWARD_CANONICAL_BINDING_CONFLICT")
        finally:
            engine.close()
        for candidate in candidates:
            if candidate.get("status") != "APPROVED" or not candidate.get("canonical_refs"):
                raise InstallationError("SETUP_FORWARD_UNFINISHED_CANDIDATE")
            digest = (candidate.get("review_packet") or {}).get("source_content_hash")
            if digest is not None:
                if not artifacts.valid_digest(digest):
                    raise InstallationError("SETUP_FORWARD_SOURCE_INVALID")
                path = roots.canonical_root / "ingestion" / "evidence" / digest / "source.bin"
                if artifacts.digest_file(path) != digest:
                    raise InstallationError("SETUP_FORWARD_SOURCE_CHANGED")
                sources.add(path)
        paths = {roots.canonical_root / name for name in
                 ("events.jsonl", "journal_head.json", "checkpoint_head.json")}
        paths.update(p for p in (roots.canonical_root / "checkpoints").rglob("*") if p.is_file())
        paths.update(sources)
        files = {}
        for path in sorted(paths):
            _plain_path(path)
            info = path.stat()
            if not path.is_file() or info.st_nlink != 1:
                raise InstallationError("SETUP_FORWARD_FILE_IDENTITY_INVALID")
            files[path.relative_to(roots.canonical_root).as_posix()] = {
                "identity": [info.st_dev, info.st_ino], "bytes": info.st_size,
                "sha256": artifacts.digest_file(path)}
        return {"state": state, "candidate": token,
                "canonical_files_sha256": artifacts.digest_bytes(_canonical_record_bytes(files)),
                "canonical_file_count": len(files),
                "roots": _setup_root_identities(self.root, source["current"])}

    def _setup_forward_plans(self, record, tunnel):
        selected = record["current"]
        self._carrier(selected)
        self._verify(selected)
        if application_write_mode(selected) != "V2_WRITABLE":
            raise InstallationError("V2_APPLICATION_REQUIRED")
        plans = {}
        for role, name, xml in (
                ("gateway", selected["task_name"], self._xml(selected)),
                ("console", CONSOLE_TASK, self._console_xml(selected)),
                ("tunnel", TUNNEL_TASK, self._tunnel_xml(selected, tunnel))):
            plans[role] = {"name": name, "identity": self.scheduler.plan(xml)["identity"], "xml": xml}
        if plans["gateway"]["identity"] != selected["task_identity"]:
            raise InstallationError("SETUP_FORWARD_TASK_PLAN_CONFLICT")
        legacy = {}
        for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart", "EMH-MCP-Tunnel"):
            task = self.scheduler.observe(name)
            if task and (task.get("enabled") is not False or task.get("instances")
                         or task.get("state") in (2, 4)):
                raise InstallationError("LEGACY_WRITER_RETIREMENT_REQUIRED")
            legacy[name] = task["identity"] if task else None
        generation = self._generation_contract(selected, controller_artifact=selected["artifact"],
            tasks={r: {k: p[k] for k in ("name", "identity")} for r, p in plans.items()},
            tunnel=tunnel, legacy_tasks=legacy)
        return plans, generation

    def _setup_task_snapshot(self, plan):
        task = self.scheduler.observe(plan["name"])
        if task is None:
            return None
        if (task.get("identity") != plan["identity"] or type(task.get("enabled")) is not bool
                or type(task.get("state")) is not int or not isinstance(task.get("instances"), list)):
            raise InstallationError("SETUP_FORWARD_TASK_IDENTITY_UNKNOWN")
        return {k: copy.deepcopy(task[k]) for k in ("identity", "enabled", "state", "instances")}

    def _setup_forward_current(self, record, operation_id):
        validate_setup_forward(record)
        pending = record["pending"]
        if pending["id"] != operation_id:
            raise InstallationError("SETUP_FORWARD_OPERATION_CONFLICT")
        self._carrier(record["current"])
        if windows.boot_identity() != pending["boot"]:
            raise InstallationError("SETUP_FORWARD_BOOT_CHANGED")
        if self._setup_forward_proof(_setup_forward_source(record)) != pending["proof"]:
            raise InstallationError("SETUP_FORWARD_DATA_CHANGED")
        plans, generation = self._setup_forward_plans(record, pending["tunnel"])
        if plans != pending["plans"] or generation != record["guard"]["generation"]:
            raise InstallationError("SETUP_FORWARD_PLAN_CHANGED")
        return pending

    def _setup_forward_effect(self, record, index):
        effect = record["pending"]["effects"][index]
        current = self._setup_task_snapshot(record["pending"]["plans"][effect["role"]])
        action = effect["action"]
        if current:
            stopped = not current["instances"] and current["state"] not in (2, 4)
            if action == "register" and not current["enabled"] and stopped:
                return "COMMITTED", current
            if action == "enable" and current["enabled"] and stopped:
                return "COMMITTED", current
            if action == "start" and current["enabled"] and current["state"] == 4 and len(current["instances"]) == 1:
                if effect["role"] == "gateway" and self.observe_v2(record).get("status") != "RUNNING":
                    return "UNKNOWN", current
                return "COMMITTED", current
        if current == effect["before"]:
            # A start may have run and exited; a stopped Task is never proof of NO_EFFECT.
            return ("UNKNOWN" if action == "start" and effect["state"] == "intent"
                    else "NO_EFFECT"), current
        return "UNKNOWN", current

    def _setup_forward_completion(self, record):
        pending = self._setup_forward_current(record, record["pending"]["id"])
        if pending["stage"] != "ready":
            raise InstallationError("SETUP_FORWARD_EFFECTS_INCOMPLETE")
        if self.production_generation_status(record).get("status") != "CONVERGED":
            raise InstallationError("PRODUCTION_GENERATION_NOT_CONVERGED")
        digest = lambda value: artifacts.digest_bytes(_canonical_record_bytes(value))
        return {"operation_id": pending["id"], "source_control_sha256": pending["source_control_sha256"],
                "source_revision": pending["source_revision"],
                "source_authority_sha256": digest(pending["source_authority"]),
                "proof_sha256": digest(pending["proof"]),
                "generation_sha256": digest(record["guard"]["generation"]),
                "effects_sha256": digest(pending["effects"])}

    def _prove_setup_forward_write(self, before, after, intent):
        """Writer-side evidence, not a caller-supplied completion or convergence flag."""
        finalization.require_lease(self)
        if after["guard"]["revision"] != before["guard"]["revision"] + 1:
            raise InstallationError("SETUP_FORWARD_REVISION_CONFLICT")
        if intent == WriteIntent.V2_SETUP_FORWARD_PREPARE:
            _require_setup_write_current(self, before)
            validate_setup_forward(after)
            p = after["pending"]
            if (_setup_forward_source(after) != before or p["stage"] != "prepared"
                    or p["source_control_sha256"] != artifacts.digest_file(self.root / RECORD)
                    or any(e["before"] is not None for e in p["effects"])):
                raise InstallationError("SETUP_FORWARD_SOURCE_CONFLICT")
            self._setup_forward_current(after, p["id"])
            self._setup_forward_stopped(before, p["plans"])
        elif intent == WriteIntent.V2_SETUP_FORWARD_ADVANCE:
            p = self._setup_forward_current(before, before["pending"]["id"])
            validate_setup_forward(after)
            expected = copy.deepcopy(before)
            i = next((i for i, e in enumerate(p["effects"]) if e["state"] != "observed"), None)
            if i is None:
                raise InstallationError("SETUP_FORWARD_EFFECTS_COMPLETE")
            effect = expected["pending"]["effects"][i]
            if effect["state"] == "planned":
                effect["before"] = self._setup_task_snapshot(p["plans"][effect["role"]])
                self._require_setup_effect_before(effect)
                effect["state"] = "intent"
            else:
                if self._setup_forward_effect(before, i)[0] != "COMMITTED":
                    raise InstallationError("SETUP_FORWARD_EFFECT_UNKNOWN")
                effect["state"] = "observed"
            expected["pending"]["stage"] = ("ready" if all(e["state"] == "observed"
                for e in expected["pending"]["effects"]) else "effects")
            expected["guard"]["revision"] += 1
            if expected != after:
                raise InstallationError("SETUP_FORWARD_TRANSITION_INVALID")
        else:
            expected = copy.deepcopy(before)
            expected["setup_full_completion"] = self._setup_forward_completion(before)
            expected["pending"] = None
            expected["guard"]["mode"] = "V2_WRITABLE"
            expected["guard"]["revision"] += 1
            if expected != after:
                raise InstallationError("SETUP_FORWARD_COMPLETION_CONFLICT")

    def _setup_forward_stopped(self, record, plans):
        # No legacy/runtime owner may survive the source. No boot/flatten is needed:
        # all source writes already use V2 admission and both writer locks are held.
        for name in (RUNTIME_RECORD, RUNTIME_RECORD_V2, LAUNCH_INTENT):
            if read_lifecycle_record(self.root / name) is not None:
                raise InstallationError("SETUP_FORWARD_RUNTIME_RETIREMENT_REQUIRED")
        owner = WriterLock(str(self.root / "runtime-owner"))
        owner.acquire()
        try:
            if windows.listener_pids(record["current"]["port"]):
                raise InstallationError("SETUP_FORWARD_RUNTIME_RETIREMENT_REQUIRED")
            for plan in plans.values():
                task = self._setup_task_snapshot(plan)
                if task and (task["enabled"] or task["instances"] or task["state"] in (2, 4)):
                    raise InstallationError("SETUP_FORWARD_RUNTIME_RETIREMENT_REQUIRED")
        finally:
            owner.release()

    @staticmethod
    def _require_setup_effect_before(effect):
        before = effect["before"]
        if effect["action"] == "register" and before is None:
            return
        if (before is None or before["instances"] or before["state"] in (2, 4)
                or before["enabled"] is not (effect["action"] == "start")):
            raise InstallationError("SETUP_FORWARD_EFFECT_PRECONDITION")

    def prepare_setup_full(self, *, operation_id, expected_control_sha256, expected_revision, tunnel):
        if not _identifier(operation_id):
            raise InstallationError("SETUP_FORWARD_OPERATION_REQUIRED")
        with finalization.lifetime(self), self.locked():
            record = self.read()
            if (record.get("pending") or {}).get("kind") == SETUP_FORWARD_KIND:
                p = self._setup_forward_current(record, operation_id)
                if (p["source_control_sha256"] != expected_control_sha256
                        or p["source_revision"] != expected_revision or p["tunnel"] != tunnel):
                    raise InstallationError("SETUP_FORWARD_OPERATION_CONFLICT")
                return self.setup_full_status(operation_id=operation_id)
            _require_setup_write_current(self, record)
            if record["guard"]["revision"] != expected_revision:
                raise InstallationError("SETUP_FORWARD_REVISION_CONFLICT")
            with self._setup_write_exclusive(record):
                proof = self._setup_forward_proof(record)
                plans, generation = self._setup_forward_plans(record, tunnel)
                self._setup_forward_stopped(record, plans)
                proposal = copy.deepcopy(record)
                proposal["pending"] = {"kind": SETUP_FORWARD_KIND, "id": operation_id,
                    "stage": "prepared", "target": copy.deepcopy(record["current"]),
                    "source_authority": proposal["guard"].pop("local_write"),
                    "source_revision": expected_revision, "source_control_sha256": expected_control_sha256,
                    "proof": proof, "tunnel": copy.deepcopy(tunnel), "plans": plans,
                    "boot": windows.boot_identity(), "effects": [{"action": action, "role": role,
                        "state": "planned", "before": None} for action in ("register", "enable", "start")
                        for role in ("gateway", "console", "tunnel")]}
                proposal["guard"].update(mode="WRITE_BLOCKED", generation=generation,
                                          revision=expected_revision + 1)
                self.save(proposal, intent=WriteIntent.V2_SETUP_FORWARD_PREPARE,
                          expected_control_sha256=expected_control_sha256)
            return self.setup_full_status(operation_id=operation_id)

    def setup_full_status(self, *, operation_id):
        record = self.read()
        completed = record.get("setup_full_completion")
        if completed and completed["operation_id"] == operation_id:
            return {"status": "COMMITTED", "completion": completed,
                    "control_sha256": artifacts.digest_file(self.root / RECORD)}
        p = self._setup_forward_current(record, operation_id)
        i = next((i for i, e in enumerate(p["effects"]) if e["state"] != "observed"), None)
        return {"status": "READY" if i is None else (self._setup_forward_effect(record, i)[0]
                if p["effects"][i]["state"] == "intent" else "NO_EFFECT"),
                "operation_id": operation_id, "stage": p["stage"], "next_effect": i,
                "revision": record["guard"]["revision"],
                "control_sha256": artifacts.digest_file(self.root / RECORD)}

    def advance_setup_full(self, *, operation_id, expected_control_sha256, expected_revision):
        lock_deadline = time.monotonic() + 5
        with finalization.lifetime(self), self.locked(deadline=lock_deadline):
            record = self.read()
            if (artifacts.digest_file(self.root / RECORD) != expected_control_sha256
                    or record["guard"]["revision"] != expected_revision):
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            with self._setup_write_exclusive(record):
                p = self._setup_forward_current(record, operation_id)
                i = next((i for i, e in enumerate(p["effects"]) if e["state"] != "observed"), None)
                if i is None:
                    return self.setup_full_status(operation_id=operation_id)
                effect = p["effects"][i]
                fresh_intent = effect["state"] == "planned"
                if fresh_intent:
                    effect["before"] = self._setup_task_snapshot(p["plans"][effect["role"]])
                    self._require_setup_effect_before(effect)
                    effect["state"] = "intent"
                    p["stage"] = "effects"
                    record["guard"]["revision"] += 1
                    self.save(record, intent=WriteIntent.V2_SETUP_FORWARD_ADVANCE,
                              expected_control_sha256=expected_control_sha256)
                result, observed = self._setup_forward_effect(record, i)
                if (result == "NO_EFFECT" or fresh_intent and effect["action"] == "start"
                        and observed == effect["before"]):
                    plan = p["plans"][effect["role"]]
                    # Durable intent precedes each external call. Exceptions leave it
                    # available to the same-operation observer, never auto-replayed.
                    launch_checkpoint("SETUP_FORWARD_BEFORE_" + effect["action"].upper())
                    if effect["action"] == "register":
                        self.scheduler.register(plan["name"], plan["xml"], expected_identity=None)
                    elif effect["action"] == "enable":
                        self.scheduler.enable(plan["name"], plan["identity"], True)
                    else:
                        self.scheduler.start(plan["name"], plan["identity"])
                    launch_checkpoint("SETUP_FORWARD_AFTER_" + effect["action"].upper())
                    result, _ = self._setup_forward_effect(record, i)
                if result == "COMMITTED":
                    digest = artifacts.digest_file(self.root / RECORD)
                    effect["state"] = "observed"
                    p["stage"] = "ready" if all(e["state"] == "observed" for e in p["effects"]) else "effects"
                    record["guard"]["revision"] += 1
                    self.save(record, intent=WriteIntent.V2_SETUP_FORWARD_ADVANCE,
                              expected_control_sha256=digest)
            return self.setup_full_status(operation_id=operation_id)

    def promote_setup_writes(self, *, expected_control_sha256, operation_id=None,
                             expected_revision=None, host_contract=None):
        """Commit the issued forward operation; caller convergence is never authority."""
        with finalization.lifetime(self), self.locked():
            record = self.read()
            completed = record.get("setup_full_completion")
            if completed and completed["operation_id"] == operation_id:
                return self.setup_full_status(operation_id=operation_id)
            if (record.get("pending") or {}).get("kind") != SETUP_FORWARD_KIND:
                raise InstallationError("SETUP_FORWARD_OPERATION_REQUIRED")
            if record["guard"]["revision"] != expected_revision:
                raise InstallationError("SETUP_FORWARD_REVISION_CONFLICT")
            if host_contract is not None and host_contract != record["guard"]["generation"]:
                raise InstallationError("SETUP_FORWARD_PLAN_CHANGED")
            with self._setup_write_exclusive(record):
                self._setup_forward_current(record, operation_id)
                proposal = copy.deepcopy(record)
                proposal["setup_full_completion"] = self._setup_forward_completion(record)
                proposal["pending"] = None
                proposal["guard"]["mode"] = "V2_WRITABLE"
                proposal["guard"]["revision"] += 1
                raw = self.save(proposal, intent=WriteIntent.V2_SETUP_WRITE_PROMOTE_FULL,
                                expected_control_sha256=expected_control_sha256)
                return {"status": "FULL_GENERATION_ADMITTED",
                        "operation_id": operation_id, "control_sha256": artifacts.digest_bytes(raw)}


    def establish_guard(self):
        """V1 migration publishes a blocked V2 record under the operation lock."""
        with self.locked():
            record = require_no_migration_intent(self.read())
            if not record or not record["current"] or record["pending"]:
                raise InstallationError("GUARD_REQUIRES_COMMITTED_SELECTION")
            if record["version"] == VERSION_V2:
                return record
            if record["version"] != VERSION:
                # Explicit version gate.  This V2-guard lifecycle must never
                # rewrite a V3 control record: doing so would relabel it V2 while
                # the generation band remained, producing an unreadable hybrid.
                # Fail closed with zero writes; V3 lifecycle work owns V3.
                raise InstallationError("V3_NOT_SUPPORTED_BY_V2_GUARD_LIFECYCLE")
            record["version"] = VERSION_V2
            record["guard"] = {"controller": copy.deepcopy(record["current"]),
                "production": production_binding(record["current"]), "mode": "WRITE_BLOCKED",
                "revision": 1, "operation": None}
            validate_guard(record)
            self.save(record, intent=WriteIntent.V1_TO_V2_GUARD_ESTABLISH)
            return self.read()

    def _retained_owner(self, lock, acquired_identity):
        if (lock is not getattr(self, "_runtime_owner", None) or not lock.held
                or windows.path_key(lock.data_dir) != windows.path_key(self.root / "runtime-owner")
                or acquired_identity != getattr(self, "_controller_identity", None)):
            raise InstallationError("EXACT_RETAINED_RUNTIME_OWNER_REQUIRED")
        with windows.ProcessHandle(os.getpid()) as process:
            if process.exited() or process.identity() != acquired_identity:
                raise InstallationError("CONTROLLER_IDENTITY_CHANGED")

    @contextmanager
    def store_exclusive(self, record, *, first_write=False):
        """Short-lived data lock, distinct from controller lifetime ownership."""
        validate_guard(record)
        lock = WriterLock(record["guard"]["production"]["lock_root"])
        deadline = time.monotonic() + 30
        while True:
            try:
                lock.acquire()
                break
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise InstallationError("ADMITTED_WRITER_DRAIN_TIMEOUT")
                time.sleep(.01)
        try:
            fresh = self.read()
            if (fresh["guard"]["production"] != record["guard"]["production"]
                    or fresh["guard"]["mode"] not in ("WRITE_BLOCKED", "RECOVERY_REQUIRED")
                    and not (first_write and fresh == record and fresh["pending"]
                             and (fresh["pending"]["kind"] == "rollout" or upgrade.own_pending(fresh)))):
                raise InstallationError("MAINTENANCE_CONTROL_CHANGED")
            yield lock
        finally:
            lock.release()

    def _publish_writer_suppression(self, *, durable_begin=None):
        """Publish the durable WRITE_BLOCKED refusal; caller owns the control lock."""
        record = require_no_migration_intent(self.read())
        if not record or record["version"] != VERSION_V2:
            raise InstallationError("PRODUCTION_GUARD_NOT_ESTABLISHED")
        if upgrade.own_pending(record):
            proposed = upgrade.revoke_proposal(record)
            return upgrade.commit(self, proposed, upgrade.INTENTS[10])
        if restart.own_pending(record):
            if durable_begin is not None:
                durable_begin()
            proposed = restart.revoke_proposal(record, "LEGACY_CONTROL_TRANSITION")
            return restart.commit(self, record, proposed, "V2_RESTART_POLICY_REVOKE")
        record["guard"]["mode"] = "WRITE_BLOCKED"
        record["guard"]["revision"] += 1
        if durable_begin is not None:
            durable_begin()
        self.save(record, intent=WriteIntent.V2_WRITER_SUPPRESSION_PUBLISH)
        return record

    def block_writes(self, *, lock_timeout=0, durable_begin=None, expected_rollout_operation_id=None):
        with self.locked(timeout=lock_timeout):
            if expected_rollout_operation_id is not None:
                observed = self.read()
                pending = (observed or {}).get("pending") or {}
                if (observed or {}).get("upgrade", {}).get("stage") in ("COMPLETE", "REVOKED"):
                    return {"status": "STALE_REQUEST_SCOPE", "mutation_performed": False}
                if pending.get("id") != expected_rollout_operation_id:
                    return {"status": "STALE_REQUEST_SCOPE", "mutation_performed": False}
            if expected_rollout_operation_id is not None and upgrade.own_pending(observed):
                return upgrade.close_request(self, observed)
            record = self._publish_writer_suppression(durable_begin=durable_begin)
        # Publication alone does not prove drain; admission owns this same lock.
        #
        # RT-01 作用域修正（独立复核裁决）：`store_exclusive` 取的锁来自
        # `production_binding()`，其 `lock_root` 是 **Candidate Store** 的 admission
        # 锁（<data_root>/candidates/.candidates.jsonl.lock），**不是** canonical
        # Journal 的 writer lock（后者在 runtime/engine.py 里对 journal root 取锁，
        # 是另一条路径、另一把锁）。
        #
        # 因此原来的 `admitted_writers_drained: True` 是**范围过宽**的措辞：它能
        # 证明的只是"Candidate Store 的准入写入者当时已排空"，而且锁在本函数返回
        # 前就已释放。它**不能**证明 canonical Journal 没有写入者。
        #
        # 这里不改行为（不改锁、不改持久化的 WRITE_BLOCKED，实测该持久态会继续
        # 拒绝后续写入），只把**声称的范围说准确**：保留旧字段以免破坏既有消费者，
        # 同时给出带范围信息的字段与显式否定项。
        with self.store_exclusive(record):
            lock_root = record["guard"]["production"]["lock_root"]
            return {
                "mode": "WRITE_BLOCKED",
                # 保留：既有消费者语义不变
                "admitted_writers_drained": True,
                # 新增：把范围说清楚，供下游门判断它是否够用
                "admitted_writers_drained_scope": "CANDIDATE_STORE_ADMISSION_LOCK",
                "admitted_writers_drained_lock_root": str(lock_root),
                "admitted_writers_drained_released_before_return": True,
                "canonical_journal_writer_observed": False,
                "scope_note": (
                    "Candidate Store admission writers were drained under this lock. "
                    "The canonical Journal writer lock is a different lock and is NOT "
                    "observed here; a quiescence claim covering all writers must "
                    "additionally check the journal root writer lock."
                ),
            }

    def suppress_task(self, name):
        observed = self.scheduler.observe(name)
        if observed is None:
            return {"task": name, "absent": True}
        captured = observed["identity"]
        self.scheduler.enable(name, captured, False)
        after = self.scheduler.observe(name)
        if not after or after["identity"] != captured or after["enabled"]:
            raise InstallationError("TASK_OWNERSHIP_CONFLICT")
        return after

    def flatten_selected(self, *, runtime_owner, controller_identity):
        self._retained_owner(runtime_owner, controller_identity)
        self.block_writes()
        with self.locked():
            record = require_v1_or_v2_control(self.read())
            if self.observe_v2(record)["status"] != "INSTALLED_STOPPED":
                raise InstallationError("CHILD_RETIREMENT_REQUIRED")
            from . import candidate_store_maintenance as maintenance
            path = Path(record["guard"]["production"]["path"])
            with self.store_exclusive(record) as lock:
                before = maintenance.observe_store(path)
                payload = maintenance.flatten_bytes(path.read_bytes())
                operation = {"id": uuid.uuid4().hex, "before": before,
                    "expected_after_sha256": artifacts.digest_bytes(payload),
                    "expected_physical_class": maintenance.PURE_LEGACY}
                record["guard"]["operation"] = operation
                record["guard"]["revision"] += 1
                self.save(record, intent=WriteIntent.V2_TASK_FLATTEN_BIND)
                # Reread durable intent before replace; never trust a caller token.
                if self.read()["guard"]["operation"] != operation:
                    raise InstallationError("DURABLE_OPERATION_BINDING_REQUIRED")
                try:
                    result = maintenance.replace_flattened(path, before=before,
                        payload=payload, operation=operation, retained_lock=lock)
                except Exception:
                    record["guard"]["mode"] = "RECOVERY_REQUIRED"
                    record["guard"]["revision"] += 1
                    self.save(record, intent=WriteIntent.V2_TASK_FLATTEN_RECOVERY)
                    raise
                record["guard"]["operation"] = None
                record["guard"]["revision"] += 1
                self.save(record, intent=WriteIntent.V2_TASK_FLATTEN_RELEASE)
                return result

    def publish_write_mode(self, mode, *, runtime_owner, controller_identity):
        if mode not in ("V2_WRITABLE", "LEGACY_ACTIVE"):
            raise InstallationError("WRITE_MODE_INVALID")
        self._retained_owner(runtime_owner, controller_identity)
        with self.locked():
            record = require_v1_or_v2_control(self.read())
            if record["pending"] or record["guard"]["operation"]:
                raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
            with self.store_exclusive(record):
                if self.observe_v2(record)["status"] != "INSTALLED_STOPPED":
                    raise InstallationError("CHILD_RETIREMENT_REQUIRED")
                if mode == "LEGACY_ACTIVE":
                    from .candidate_store_maintenance import observe_store
                    if not observe_store(record["guard"]["production"]["path"])["legacy_safe"]:
                        raise InstallationError("LEGACY_ACTIVE_REQUIRES_PURE_LEGACY")
                record["guard"]["mode"] = mode
                record["guard"]["revision"] += 1
                self.save(record, intent=WriteIntent.V2_GUARD_MODE_UPDATE)
                return self.read()

    def select_application(self, target):
        """Queue one verified child switch; the retained controller executes it."""
        with self.locked():
            record = require_v1_or_v2_control(self.read())
            if not record or record["version"] != VERSION_V2 or record["pending"]:
                raise InstallationError("COMMITTED_V2_SELECTION_REQUIRED")
            validate_selection(target)
            if (target["selection_id"] == record["current"]["selection_id"]
                    or production_binding(target) != record["guard"]["production"]
                    or target["task_identity"] != record["guard"]["controller"]["task_identity"]
                    or target["task_name"] != record["current"]["task_name"]
                    or target["locator_path"] != record["current"]["locator_path"]
                    or any(target["roots"][key] != record["current"]["roots"][key]
                           for key in ("data_root", "runtime_root", "config_root"))):
                raise InstallationError("APPLICATION_SELECTION_CONFLICT")
            self._verify(target)
            application_write_mode(target)
            if windows.path_key(target["roots"]["install_root"]) != windows.path_key(
                    self.root / "artifacts" / target["artifact"]["archive_sha256"]):
                raise InstallationError("ARTIFACT_OUTSIDE_PROTECTED_INSTALLATION")
            observed = self.observe_v2(record)
            if observed["status"] != "RUNNING":
                raise InstallationError("EXACT_LIVE_CONTROLLER_REQUIRED")
            record["guard"]["mode"] = "WRITE_BLOCKED"
            record["guard"]["revision"] += 1
            record["pending"] = {"id": uuid.uuid4().hex, "kind": "transfer",
                "before": copy.deepcopy(record["current"]), "target": copy.deepcopy(target),
                "retirement": {"process": observed["process"], "incarnation": observed["incarnation"]},
                "stage": "intent"}
            self.save(record, intent=WriteIntent.V2_APPLICATION_SELECT)
            return {"status": "PENDING_TRANSFER", "operation_id": record["pending"]["id"]}

    def observe_v2(self, record, *, launch_readiness=False):
        if launch_readiness:
            self._retained_owner(self._runtime_owner, self._controller_identity)
        return observe_controller_child(self, record, launch_readiness=launch_readiness)

    def remote_tunnel_diagnostic(self):
        """Observe this role for a read-only presentation; it issues no write rights."""
        try:
            record = self.read()
            contract = generations.validate_host_contract(record["guard"]["generation"])
            if generations.deployment_profile(contract) == generations.LOCAL_CORE:
                return generations.remote_tunnel_report("NOT_ENABLED", "DEPLOYMENT_LOCAL_CORE")
            expected = contract["tasks"]["tunnel"]
            task = self.scheduler.observe(expected["name"])
            live = bool(task and task.get("identity") == expected["identity"] and
                        task.get("enabled") is True and task.get("state") == 4 and task.get("instances"))
            selected = False
            if live:
                with artifacts.verification_scope():
                    self._verify(record["current"])
                    selected = (record["current"]["artifact"]["manifest_sha256"] == contract["selected_manifest_sha256"]
                        and all(row["status"] == "MATCH" for row in generations.observe_external_dependencies(
                            contract["tunnel_dependencies"], dependency_root=contract["tunnel_dependency_root"])))
            result = _remote_tunnel_observation(self, contract, task, selected, include_poll=True)
            if self.read() != record:
                return generations.remote_tunnel_report("UNKNOWN", "TUNNEL_OBSERVATION_CHANGED")
            return result
        except Exception:
            return generations.remote_tunnel_report("UNKNOWN", "TUNNEL_OBSERVATION_UNAVAILABLE")


    def production_generation_status(self, record=None):
        """Fresh resident and restart-target proof for every production carrier."""
        with artifacts.verification_scope():
            return self._production_generation_status(record=record)

    _native_generation = production_generation_status
    _native_observe_v2 = observe_v2

    def resident_write_generation(self, record, executable):
        # Custom observation providers may only implement the separate public
        # checks. Both must pass when there is no joint native observation.
        if (getattr(self.production_generation_status, "__func__", None)
                is not getattr(self._native_generation, "__func__", None)):
            status = self.production_generation_status(record)
            _require_resident_process_binding(self, record, executable)
            return status
        observed_self = False
        def verify(observation):
            nonlocal observed_self
            _check_observed_resident(self, record, executable, observation)
            observed_self = True
        with artifacts.verification_scope():
            result = self._production_generation_status(record, verify_resident=verify)
        if not observed_self:
            _require_resident_process_binding(self, record, executable)
        return result

    def _production_generation_status(self, record=None, *, verify_resident=None):
        record = self.read() if record is None else record
        marker = (record or {}).get("root_relocation") or {}
        if (generations.observing_daily_tunnel() and type(self) is Installation
                and type(self.scheduler) is windows.Scheduler
                and getattr(self.observe_v2, "__func__", None) is Installation._native_observe_v2
                and not any(name in vars(self.scheduler) for name in (
                    "observe", "observe_many", "instances", "task", "_observe_task"))
                and marker.get("role") == "TARGET" and marker.get("state") == "ACTIVE"
                and record.get("pending") is None and record.get("guard", {}).get("mode") == "V2_WRITABLE"
                and (record["guard"].get("generation") or {}).get("contract_version")
                    == generations.HOST_CONTRACT_VERSION and _daily_reader_slot.acquire(blocking=False)):
            # Workers obtain read-only host evidence in fresh execution contexts.
            # The caller retains the only drain, control and business authority.
            try:
                return _observe_registered_receipt(self, record, verify_resident)
            finally:
                _daily_reader_slot.release()
        with _receipt_phase("full"):
            return self._observe_generation(record, verify_resident, None)

    def _observe_generation(self, record, verify_resident, readers, *, capture=None):
        guard = record and record.get("guard")
        contract = guard and guard.get("generation")
        if contract is None:
            return {"status": "NOT_READY",
                    "reason_code": "PRODUCTION_GENERATION_CONTRACT_MISSING",
                    "selected_generation": None, "carriers": {}}
        try:
            generations.validate_host_contract(contract)
        except generations.GenerationConvergenceError as exc:
            return {"status": "NOT_READY", "reason_code": exc.code,
                    "selected_generation": None, "carriers": {}}
        local_core = generations.deployment_profile(contract) == generations.LOCAL_CORE
        before_raw = _control_snapshot_digest(self.root) if local_core else None
        def runtime_snapshot():
            return {name: lifecycle_record_digest(self.root / name)
                    for name in (RUNTIME_RECORD_V2, LAUNCH_INTENT)}
        before_runtime = runtime_snapshot() if local_core else None
        generation = contract["generation_id"]
        def observe_artifacts():
            application_on_disk = controller_on_disk = False
            application_root = None
            try:
                application = record["current"]
                controller = guard["controller"]
                self._verify(application)
                if controller != application:
                    self._verify(controller)
                application_root = _roots(application).install_root
                application_on_disk = (
                    application["artifact"]["manifest_sha256"]
                    == contract["selected_manifest_sha256"])
                controller_on_disk = (
                    controller["artifact"] == contract["controller_artifact"])
            except (InstallationError, KeyError, OSError, ValueError, TypeError):
                pass
            return application_on_disk, controller_on_disk, application_root
        if readers is not None:
            try:
                opening = _daily_runtime_epoch(self.root, contract)
            except Exception:
                # An optional observation cannot pre-empt the serial error policy.
                return self._observe_generation(record, verify_resident, None)
            from .bootstrap import _submit_receipt_reader
            disk_proof = _submit_receipt_reader(readers, "artifacts", observe_artifacts)
            runtime_proof = _submit_receipt_reader(readers, "gateway", _receipt_gateway_reader(),
                                                   self.root, record, gateway_phases=_gateway_phases)
        else:
            application_on_disk, controller_on_disk, application_root = observe_artifacts()
            runtime_proof = None
        observations = {}
        observation_errors = []
        def observation_error(role, exc):
            observation_errors.append({"role": role, "exception_type": type(exc).__name__,
                "code": getattr(exc, "code", None), "hresult": getattr(exc, "hresult", None)})
        tunnel_task = None
        scheduled = None
        batch_error = None
        observe_many = getattr(self.scheduler, "observe_many", None)
        if callable(observe_many):
            names = [value["name"] for value in contract["tasks"].values()]
            if local_core:
                names.extend(value["name"] for value in contract["inactive_tasks"].values())
            names.extend(contract["legacy_tasks"])
            try:
                scheduled = observe_many(names)
            except Exception as exc:
                batch_error = exc

        def task_observation(name):
            if batch_error is not None:
                raise batch_error
            return self.scheduler.observe(name) if scheduled is None else scheduled[name]

        if readers is not None:
            application_on_disk, controller_on_disk, application_root = disk_proof.result()
        for role in contract["tasks"]:
            expected = contract["tasks"][role]
            try:
                task = task_observation(expected["name"])
            except Exception as exc:
                observation_error(role, exc)
                task = None
            if role == "tunnel":
                tunnel_task = task
            exact = bool(task and task.get("identity") == expected["identity"])
            disk_exact = (application_on_disk and
                          (role != "gateway" or controller_on_disk))
            running = bool(exact and task.get("enabled") is True
                           and task.get("state") == 4 and task.get("instances")
                           and disk_exact)
            observations[role] = {
                "successor_present": task is not None,
                "task_name": expected["name"] if exact else None,
                "task_identity": task.get("identity") if task else None,
                "restart_generation": generation if exact and disk_exact else None,
                "restart_contract": (contract["tunnel_restart"]
                                     if role == "tunnel" and exact and disk_exact
                                     else None),
                "resident_generation": (generation if running and role != "tunnel"
                                        else None),
                "enabled": bool(task and task.get("enabled")),
                "running": running,
                "instances": copy.deepcopy((task or {}).get("instances", [])),
            }
        def observe_gateway():
            try:
                runtime = (runtime_proof.result() if runtime_proof is not None else self.observe_v2(record))
                gateway_running = runtime["status"] == "RUNNING"
            except Exception as exc:
                observation_error("gateway_process", exc)
                runtime, gateway_running = {}, False
            if not gateway_running:
                observations["gateway"].update(resident_generation=None, running=False)
            return runtime

        if (verify_resident is None or local_core) and runtime_proof is None:
            observe_gateway()
        if local_core:
            observations["inactive_tasks"] = {}
            for role, expected in contract["inactive_tasks"].items():
                try:
                    task = task_observation(expected["name"])
                    retired = ((task is None and expected["identity"] is None) or
                        task is not None and task.get("identity") == expected["identity"]
                        and task.get("enabled") is False and task.get("instances") == []
                        and type(task.get("state")) is int and task["state"] not in (2, 4))
                except Exception as exc:
                    observation_error(role, exc)
                    retired = False
                observations["inactive_tasks"][role] = {"retired": bool(retired)}
        else:
            remote = self._observe_tunnel_generation(record, contract, observations, generation, task=tunnel_task)
        for role in contract["tasks"]:
            observations[role].pop("instances", None)
        local_cli = contract["local_cli"]
        observations["local_cli"] = {
            "selected_generation": generation if application_on_disk else None,
            "entrypoint": (local_cli["entrypoint"] if application_root is not None
                           and (application_root / local_cli["entrypoint"]).is_file() else None),
            "interpreter": (local_cli["interpreter"] if application_root is not None
                            and (application_root / local_cli["interpreter"]).is_file() else None),
            "write_policy": local_cli["write_policy"] if application_on_disk else None,
        }
        legacy_disabled = True
        for name, identity in contract["legacy_tasks"].items():
            try:
                task = task_observation(name)
            except Exception as exc:
                observation_error("legacy:" + name, exc)
                legacy_disabled = False
                continue
            if identity is None:
                if task is not None:
                    legacy_disabled = False
                continue
            if task is not None:
                if (task.get("identity") != identity
                        or task.get("enabled") or task.get("instances")
                        or task.get("state") in (2, 4)):
                    legacy_disabled = False
                continue
            if name not in RETIRED_ABSENCE_ALLOWED_LEGACY_TASKS:
                legacy_disabled = False
                continue
            observe_retired_absence = getattr(
                self.scheduler, "observe_retired_absence", None)
            if not callable(observe_retired_absence):
                legacy_disabled = False
                continue
            try:
                if observe_retired_absence(name) is not True:
                    legacy_disabled = False
            except Exception as exc:
                observation_error("legacy_absence:" + name, exc)
                legacy_disabled = False
        observations["legacy_lifecycle_disabled"] = legacy_disabled
        if local_core:
            last_runtime = {}
            try:
                last_runtime = self.observe_v2(record)
                observations["snapshot_consistent"] = (
                    before_raw == _control_snapshot_digest(self.root)
                    and before_runtime == runtime_snapshot()
                    and self.read() == record
                    and last_runtime.get("status") == "RUNNING")
            except Exception as exc:
                observation_error("snapshot", exc)
                observations["snapshot_consistent"] = False
        if runtime_proof is not None:
            observed = observe_gateway()
            try:
                controller_task = record["guard"]["controller"].get("task_name")
                if scheduled is not None:
                    closing = observe_many(names)
                    if closing != scheduled:
                        raise InstallationError("PRODUCTION_TASK_OBSERVATION_CHANGED")
                    closing_census = {}
                    if not _daily_tunnel_inventory_matches(contract, remote, closing_census.update):
                        if closing_census:
                            remote = {**generations.remote_tunnel_report("UNKNOWN", "PRODUCTION_TUNNEL_OBSERVATION_CHANGED"),
                                      "process_inventory": closing_census}
                        raise InstallationError("PRODUCTION_TUNNEL_OBSERVATION_CHANGED")
                    closing_task = closing.get(controller_task)
                else:
                    closing_task = self.scheduler.observe(controller_task)
                if not _daily_gateway_still_selected(self, record, observed, closing_task):
                    observations["gateway"].update(resident_generation=None, running=False)
            except Exception as exc:
                observation_error("gateway_closing", exc)
                observations["gateway"].update(resident_generation=None, running=False)
            if verify_resident is not None:
                verify_resident(copy.deepcopy(observed) if capture is not None else observed)
            try:
                if opening != _daily_runtime_epoch(self.root, contract):
                    raise InstallationError("PRODUCTION_CONTROL_CHANGED")
            except Exception as exc:
                observation_error("snapshot", exc)
                observations["gateway"].update(resident_generation=None, running=False)
        elif verify_resident is not None:
            verify_resident(last_runtime if local_core else observe_gateway())
        result = {**generations.evaluate_convergence(contract, observations),
                  "observation_errors": observation_errors}
        if local_core:
            result["remote_tunnel"] = generations.remote_tunnel_report("NOT_ENABLED", "DEPLOYMENT_LOCAL_CORE")
        elif remote is not None:
            result["remote_tunnel"] = remote
        if (capture is not None and readers is not None and runtime_proof is not None and not local_core
                and result["status"] == "CONVERGED" and not observation_errors
                and remote is not None and remote["state"] == "SELECTED_RUNTIME"
                and scheduled is not None and record["current"] == guard["controller"]
                and windows.path_key(contract["tunnel_restart"]["selected_runtime_root"])
                    == windows.path_key(_roots(record["current"]).install_root)):
            capture({"root": self.root, "record": copy.deepcopy(record), "epoch": opening,
                     "tasks": copy.deepcopy(scheduled), "runtime": copy.deepcopy(observed),
                     "carriers": copy.deepcopy(observations)})
        return result

    def _observe_tunnel_generation(self, record, contract, observations, generation, *, task=None):
        tunnel = observations["tunnel"]
        expected = contract["tunnel_dependencies"]
        dependencies = generations.observe_external_dependencies(
            expected, dependency_root=contract["tunnel_dependency_root"])
        tunnel["external_dependencies"] = dependencies
        instances = tunnel.pop("instances")
        remote = None
        if callable(getattr(self.scheduler, "tunnel_inventory", None)) or generations.observing_daily_tunnel():
            configured = tunnel["running"] and dependencies == [{**item, "status": "MATCH"} for item in expected]
            remote = _remote_tunnel_observation(self, contract, task, configured,
                include_poll=generations.wants_poll_diagnostics())
            running = remote["state"] == "SELECTED_RUNTIME"
        else:
            running = tunnel["running"] and tunnel_runtime_attestation_matches(
                contract["tunnel_restart"], instances, manifest_sha256=contract["selected_manifest_sha256"],
                runtime_root=_roots(record["current"]).install_root)
        tunnel.update(running=running, resident_generation=generation if running else None)
        return remote

    def _quiesce_successor_carriers(self, record):
        contract = record["guard"].get("generation")
        if contract is None:
            return
        for role in ("console", "tunnel"):
            if role not in contract["tasks"]:
                continue
            expected = contract["tasks"][role]
            task = self.scheduler.observe(expected["name"])
            if task is None:
                continue
            if task.get("identity") != expected["identity"]:
                raise InstallationError("GENERATION_TASK_OWNERSHIP_CONFLICT")
            if task.get("enabled"):
                self.scheduler.enable(expected["name"], expected["identity"], False)
            for instance in task.get("instances", []):
                self.scheduler.stop_instance(
                    expected["name"], expected["identity"], instance["guid"])
            if not _wait(lambda name=expected["name"]: not (
                    self.scheduler.observe(name) or {}).get("instances"), 5):
                raise InstallationError(
                    "GENERATION_CARRIER_EXIT_NOT_CONFIRMED_NO_FORCE_FALLBACK")

    def recover_control(self, *, expected_operation_id, expected_revision=None, expected_control_sha256=None):
        """Control-only recovery cannot borrow another controller's ownership."""
        with self.locked():
            record = require_no_migration_intent(self.read())
            pending = record and record["pending"]
            if pending and pending["kind"] == SETUP_FORWARD_KIND:
                raise InstallationError("USE_ADVANCE_SETUP_FULL")
            if (not record or record["version"] != VERSION_V2 or not pending
                    or pending["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            if ((expected_revision is not None and record["guard"]["revision"] != expected_revision)
                    or (expected_control_sha256 is not None
                        and artifacts.digest_file(self.root / RECORD) != expected_control_sha256)):
                raise InstallationError("CONTROL_REVISION_CONFLICT")
            owner = WriterLock(str(self.root / "runtime-owner"))
            try:
                owner.acquire()
            except WriterAlreadyActiveError as exc:
                raise InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
            try:
                controller = record["guard"]["controller"]
                task = self.scheduler.observe(controller["task_name"])
                if (not task or task["identity"] != controller["task_identity"] or task["enabled"]
                        or task["instances"] or task["state"] in (2, 4)
                        or windows.listener_pids(record["current"]["port"])):
                    raise InstallationError("UNKNOWN_RESIDUE")
                if pending["kind"] == "rollout":
                    details = pending["retirement"]
                    for name in ("EMH-Console-Watchdog", "EMH-Console-Autostart",
                                 "EMH-MCP-Tunnel", *([CONSOLE_TASK] if record.get("rollout_handoff") else [])):
                        observed = self.scheduler.observe(name)
                        expected = details["suppressed"].get(name)
                        if record.get("rollout_handoff"):
                            old_tasks = record["rollout_handoff"]["old_guard"]["generation"]["tasks"]
                            matching = [item["identity"] for item in old_tasks.values() if item["name"] == name]
                            if matching:
                                expected = matching[0]
                            expected = handoff.task_compat.stable_expected(self, record, name, expected)
                        if ((expected is None and observed is not None) or expected is not None and (
                                not observed or observed["identity"] != expected or observed["enabled"]
                                or observed["instances"] or observed["state"] in (2, 4))):
                            raise InstallationError("COLD_TASK_RESIDUE")
                    if (any(windows.cold_listener_pids(port) for port in (8787, 8790))
                            or any(member.blocking for member in self._writer_cohort(record))):
                        raise InstallationError("UNKNOWN_RESIDUE")
                runtime = read_lifecycle_record(self.root / RUNTIME_RECORD_V2)
                legacy = read_lifecycle_record(self.root / RUNTIME_RECORD)
                intent = read_lifecycle_record(self.root / LAUNCH_INTENT)
                retired_boot = handoff.cross_boot_retirement_proven(self, record)
                if not retired_boot and intent is not None and (runtime is None or not launch_matches(intent, runtime, record, self.root)):
                    raise InstallationError("UNKNOWN_RESIDUE")
                if runtime:
                    if (runtime.get("selection_id") != record["current"]["selection_id"]
                            or runtime.get("controller_artifact") != controller["artifact"]
                            or runtime.get("application_artifact") != record["current"]["artifact"]):
                        raise InstallationError("RUNTIME_RECORD_INVALID")
                    for identity in (runtime["controller"], runtime["application"]):
                        validate_process(identity)
                        if retired_boot:
                            # FENCE binds these exact records to processes created
                            # in an ended boot. Never inspect/retire a reused PID.
                            continue
                        try:
                            with windows.ProcessHandle(identity["pid"]) as process:
                                if process.identity() != identity or not process.exited():
                                    raise InstallationError("UNKNOWN_RESIDUE")
                        except windows.ProcessNotRunning:
                            pass
                    if legacy and legacy != {"version": VERSION, "selection_id": runtime["selection_id"],
                            "incarnation": runtime["incarnation"], "process": runtime["application"]}:
                        raise InstallationError("RUNTIME_RECORD_INVALID")
                elif legacy and not retired_boot:
                    raise InstallationError("LEGACY_RUNTIME_RETIREMENT_REQUIRED")
                if record["guard"]["operation"] is not None:
                    from .candidate_store_maintenance import observe_store, replacement_effect
                    with self.store_exclusive(record):
                        operation = record["guard"]["operation"]
                        actual = observe_store(record["guard"]["production"]["path"])
                        if replacement_effect(operation["before"], operation["expected_after_sha256"], actual) == "UNKNOWN_EFFECT":
                            record["guard"]["mode"] = "RECOVERY_REQUIRED"
                            record["guard"]["revision"] += 1
                            self.save(record, intent=WriteIntent.V2_CONTROL_RECOVERY)
                            raise InstallationError("REPLACE_EFFECT_UNKNOWN")
                        if pending["kind"] != "rollout":
                            record["guard"]["operation"] = None
                for name, value in ((RUNTIME_RECORD, legacy), (RUNTIME_RECORD_V2, runtime), (LAUNCH_INTENT, intent)):
                    if value is not None and not windows.remove_matching_json(self.root / name, lambda actual: actual == value):
                        raise InstallationError("RUNTIME_RECORD_CHANGED")
                record["guard"]["mode"] = "WRITE_BLOCKED"
                if pending["kind"] == "rollout":
                    pending["stage"] = "rollback_post_write" if record["guard"]["operation"] else "containment"
                record["guard"]["revision"] += 1
                self.save(record, intent=WriteIntent.V2_CONTROL_RECOVERY)
                return {"status": "WRITE_BLOCKED", "operation_id": pending["id"], "activation_authorized": False}
            finally:
                owner.release()

    def _xml(self, selection):
        from .gateway_lifecycle import _task_xml
        roots = _roots(selection)
        return _task_xml(user=windows.current_sid(),
            pythonw=roots.install_root / "pythonw.exe",
            working_directory=roots.install_root, enabled=False,
            arguments=["-I", "-B", "-m", "console_runtime.installation", "run",
                       "--control-root", str(self.root),
                       "--selection-id", selection["selection_id"]])

    def _console_xml(self, selection):
        from .gateway_lifecycle import _task_xml
        roots = _roots(selection)
        return _task_xml(user=windows.current_sid(),
            pythonw=roots.install_root / "pythonw.exe",
            working_directory=roots.install_root, enabled=False,
            arguments=["-I", "-B", "-m", "console_runtime.server",
                "--host", "127.0.0.1", "--port", "8787",
                "--canonical-root", str(roots.data_root / "canonical-main"),
                "--run-dir", str(roots.runtime_root),
                "--readmodel-dir", str(
                    roots.data_root / "readmodel" / "generated-v0.1"),
                "--no-static", "--installation-control-root", str(self.root)])

    def _tunnel_xml(self, selection, tunnel):
        from .gateway_lifecycle import _task_xml
        if not isinstance(tunnel, dict):
            raise InstallationError("TUNNEL_GENERATION_CONTRACT_INVALID")
        try:
            dependencies = generations.validate_external_dependencies(
                tunnel.get("external_dependencies"))
            dependency_root = generations.validate_external_dependency_root(
                tunnel.get("external_dependency_root"))
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(exc.code) from exc
        required = {"profile", "runtime_key_file", "actor_credential_target",
                    "run_dir", "external_dependency_root",
                    "expected_generation", "external_dependencies",
                    "bundled_cloudflared"}
        if (set(tunnel) != required
                or any(not isinstance(tunnel[key], str) or not tunnel[key]
                       for key in required - {"external_dependencies",
                                              "bundled_cloudflared"})):
            raise InstallationError("TUNNEL_GENERATION_CONTRACT_INVALID")
        try:
            generations.validate_bundled_cloudflared(
                tunnel["bundled_cloudflared"])
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(exc.code) from exc
        roots = _roots(selection)
        if (windows.path_key(dependency_root) !=
                windows.path_key(self.external_dependency_root)
                or windows.path_key(tunnel["run_dir"]) !=
                windows.path_key(roots.runtime_root)):
            raise InstallationError("TUNNEL_GENERATION_CONTRACT_INVALID")
        try:
            generations.require_external_dependencies(
                dependencies, dependency_root=dependency_root)
        except generations.GenerationConvergenceError as exc:
            raise InstallationError(exc.code) from exc
        client = next(item for item in dependencies
                      if item["name"] == "tunnel-client")
        arguments = ["-I", "-B", "-m", "console_runtime.tunnel_resident",
            "--control-root", str(self.root),
            "--installation-control-root", str(self.root),
            "--tunnel-client", client["locator"], "--profile", tunnel["profile"],
            "--runtime-key-file", tunnel["runtime_key_file"],
            "--actor-credential-target", tunnel["actor_credential_target"],
            "--run-dir", tunnel["run_dir"],
            "--selected-runtime-root", str(roots.install_root),
            "--expected-generation", tunnel["expected_generation"],
            # The wrapper re-proves the selected carrier bytes before it spawns
            # anything; the accepted manifest digest is part of the restart
            # contract, not a runtime guess.
            "--carrier-manifest-sha256",
            selection["artifact"]["manifest_sha256"],
            # Cloudflared is bundled inside the executed tunnel-client; the
            # wrapper re-observes that bundled identity before it spawns.
            "--bundled-cloudflared", json.dumps(
                tunnel["bundled_cloudflared"], ensure_ascii=True, sort_keys=True,
                separators=(",", ":")),
            "--external-dependency-root", dependency_root]
        for dependency in dependencies:
            arguments.extend(["--external-dependency", json.dumps(
                dependency, ensure_ascii=True, sort_keys=True,
                separators=(",", ":"))])
        return _task_xml(user=windows.current_sid(),
            pythonw=roots.install_root / "pythonw.exe",
            working_directory=roots.install_root, enabled=False,
            arguments=arguments)

    def _verify(self, selection):
        roots = _roots(selection)
        with windows.path_guard(roots.install_root):
            manifest = artifacts.verify_directory(roots.install_root,
                manifest_sha256=selection["artifact"]["manifest_sha256"])
            self._verify_protocol(manifest)
        if roots.resource_root != roots.install_root:
            raise InstallationError("UNVERIFIED_RESOURCE_ROOT")

    def _generation_contract(self, selection, *, controller_artifact, tasks,
                             tunnel, legacy_tasks, deployment_profile=None,
                             inactive_tasks=None):
        manifest = artifacts.verify_directory(
            _roots(selection).install_root,
            manifest_sha256=selection["artifact"]["manifest_sha256"])
        roots = _roots(selection)
        if deployment_profile == generations.LOCAL_CORE:
            if tunnel is not None:
                raise InstallationError("LOCAL_CORE_REMOTE_CONFIGURATION_CONFLICT")
            return generations.build_host_contract(
                artifact_contract=manifest.get("production_generation_contract"),
                selected_manifest_sha256=selection["artifact"]["manifest_sha256"],
                controller_artifact=controller_artifact, tasks=tasks,
                tunnel_dependencies=None, tunnel_dependency_root=None,
                tunnel_restart=None, bundled_cloudflared=None,
                legacy_tasks=legacy_tasks, deployment_profile=deployment_profile,
                inactive_tasks=inactive_tasks)
        if deployment_profile is not None:
            raise InstallationError("DEPLOYMENT_PROFILE_INVALID")
        dependencies = tunnel.get("external_dependencies")
        dependency_root = tunnel.get("external_dependency_root")
        restart = {
            "interpreter": "pythonw.exe",
            "wrapper_module": "console_runtime.tunnel_resident",
            "selected_runtime_root": str(roots.install_root),
            "generation_id": tunnel.get("expected_generation"),
            "external_dependency_contract_sha256":
                generations.external_dependency_contract_sha256(dependencies),
            "external_dependency_root": dependency_root,
            "runtime_attestation_locator": str(
                roots.runtime_root / TUNNEL_RUNTIME_ATTESTATION),
            "task_identity": tasks["tunnel"]["identity"],
            "task_name": tasks["tunnel"]["name"],
            "tunnel_dependencies": dependencies,
            "bundled_cloudflared": tunnel.get("bundled_cloudflared"),
        }
        return generations.build_host_contract(
            artifact_contract=manifest.get("production_generation_contract"),
            selected_manifest_sha256=selection["artifact"]["manifest_sha256"],
            controller_artifact=controller_artifact,
            tasks=tasks,
            tunnel_dependencies=dependencies,
            tunnel_dependency_root=dependency_root,
            bundled_cloudflared=tunnel.get("bundled_cloudflared"),
            tunnel_restart=restart,
            legacy_tasks=legacy_tasks)

    @staticmethod
    def _verify_protocol(manifest):
        files = {item["path"] for item in manifest["files"]}
        if ("console/console_runtime/installation.py" not in files or
                manifest.get("installation_contract") != {
                    "protocol": VERSION, "storage_layouts": ["legacy", "split_setup"],
                    "locator": "EMH_DISCOVERY_LOCATOR_V1"}):
            raise InstallationError("ARTIFACT_INSTALLATION_PROTOCOL_UNSUPPORTED")

    def _verify_stores(self, selection):
        roots = _roots(selection)
        # No initialization fallback during runtime transfer. Both layouts must
        # already have their authority stores. Only Setup may create fresh state.
        required = [roots.data_root / "canonical-main" / "events.jsonl",
                    roots.config_root / "actor-registry.json",
                    roots.config_root / "project-registry.json",
                    roots.config_root / "actor-project-bindings.json"]
        if not all(path.is_file() for path in required):
            raise InstallationError("SETUP_AUTHORITY_STORES_REQUIRED")

    def verify_setup_target(self, roots):
        with windows.path_guard(self.root):
            record = require_no_migration_intent(self.read())
            pending = record and record["pending"]
            selection = (pending["target"] if pending and pending["kind"] == "transfer"
                         else record and record["current"])
            if not selection:
                raise InstallationError("SETUP_APPROVED_INSTALLATION_TARGET_REQUIRED")
            expected = _roots(selection)
            if (selection["layout"] != "split_setup" or expected.install_root != roots.install_root
                    or expected.resource_root != roots.resource_root or expected.data_root != roots.data_root
                    or expected.config_root != roots.config_root or expected.runtime_root != roots.run_root):
                raise InstallationError("SETUP_INSTALLATION_ROUTE_CONFLICT")
            self._verify(selection)

    def observe(self, selection):
        record = self.read()
        local = _setup_lifecycle_source(record, control_root=self.root)
        if record and record["version"] == VERSION_V2 and local is None:
            return self.observe_v2(record)
        if local is not None and (
                selection != record["current"]
                or read_lifecycle_record(self.root / RUNTIME_RECORD_V2) is not None
                or read_lifecycle_record(self.root / LAUNCH_INTENT) is not None):
            return {"status": "OWNERSHIP_CONFLICT", "reason": "SETUP_RUNTIME_FORMAT_CONFLICT"}
        if local is not None:
            self._verify(selection)
        if selection is None:
            return {"status": "NOT_INSTALLED"}
        validate_selection(selection)
        task = self.scheduler.observe(selection["task_name"])
        if task is None or task["identity"] != selection["task_identity"]:
            return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_IDENTITY"}
        listeners = windows.listener_pids(selection["port"])
        runtime = read_lifecycle_record(self.root / RUNTIME_RECORD)
        if runtime is not None:
            validate_runtime(runtime)
        if not task["instances"] and task["state"] not in (2, 4) and not listeners:
            if runtime:
                try:
                    with windows.ProcessHandle(runtime["process"]["pid"]) as handle:
                        if not handle.exited() and handle.identity() == runtime["process"]:
                            return {"status": "OWNERSHIP_CONFLICT", "reason": "UNREGISTERED_LIVE_PROCESS"}
                except windows.ProcessNotRunning:
                    pass
            return {"status": "INSTALLED_STOPPED", "task": task}
        if not runtime or runtime.get("selection_id") != selection["selection_id"]:
            return {"status": "OWNERSHIP_CONFLICT", "reason": "INCARNATION_MISSING"}
        try:
            with windows.ProcessHandle(runtime["process"]["pid"]) as handle:
                details = windows.process_details(handle.pid)
                action = task["actions"]
                matched = (
                    handle.identity() == runtime["process"] and not handle.exited()
                    and handle.sid == windows.current_sid()
                    and (local is None or windows.path_key(handle.executable) == windows.path_key(
                        _roots(selection).install_root / "pythonw.exe"))
                    and len(action) == 1 and action[0]["path"] == handle.executable
                    and details["argv"][1:] == action[0]["arguments"]
                    and len(task["instances"]) == 1
                    and task["instances"][0]["engine_pid"] == handle.pid
                    and listeners == [handle.pid])
                if matched:
                    from .mcp_server import read_discovery_locator
                    try:
                        locator = read_discovery_locator(locator_path=Path(selection["locator_path"]))
                    except (OSError, ValueError):
                        if local is not None:
                            return {"status": "OWNERSHIP_CONFLICT", "reason": "LOCATOR_NOT_READY"}
                        raise
                    if (locator.get("gateway") != "http://127.0.0.1:%d/mcp" % selection["port"]
                            or windows.path_key(locator.get("cli_entry", "")) != windows.path_key(
                                Path(selection["roots"]["install_root"]) / "console" / "emh.py")):
                        return {"status": "OWNERSHIP_CONFLICT", "reason": "LOCATOR_OWNER_MISMATCH"}
                    return {"status": "RUNNING", "process": handle.identity(),
                            "incarnation": runtime["incarnation"], "task": task}
        except windows.ProcessNotRunning:
            pass
        return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_PROCESS_LISTENER_CORRELATION"}

    def status(self):
        if not self.root.exists():
            return {"status": "UNMANAGED_OWNER" if self.scheduler.observe(TASK) else "NOT_INSTALLED",
                    "pending": None, "rollback_policy": old_b_rollback_policy()}
        with windows.path_guard(self.root):
            record = self.read()
            if record is not None and "migration" in record:
                return {"status": "RECOVERY_REQUIRED", "recovery": "V2_MIGRATION_INTENT",
                        "operation_id": record["migration"]["operation_id"],
                        "pending": None, "rollback_policy": old_b_rollback_policy()}
            if record is None:
                return {"status": "UNMANAGED_OWNER" if self.scheduler.observe(TASK) else "NOT_INSTALLED",
                        "pending": None, "rollback_policy": old_b_rollback_policy()}
            if record["pending"] and record["pending"]["kind"] == "rollout":
                return self.rollout_report(record)
            if (record.get("pending") or {}).get("kind") == SETUP_FORWARD_KIND:
                return self.setup_full_status(operation_id=record["pending"]["id"])
            if (isinstance(record["pending"], dict)
                    and record["pending"].get("kind") == SELECTED_ARTIFACT_RECOVERY_KIND):
                pending = record["pending"]
                return {"status": "SELECTED_ARTIFACT_RECOVERY_PENDING",
                        "operation_id": pending["id"], "recovery_state": pending["state"],
                        "completed_entries": sum(row["state"] == "DELETED"
                                                 for row in pending["progress"]),
                        "total_entries": len(pending["progress"]),
                        "gateway_status": self.observe(record["current"])["status"],
                        "artifact_closure": "NOT_YET_PROVEN",
                        "rollback_policy": old_b_rollback_policy()}
            if record["current"]:
                self._verify(record["current"])
            result = self.observe(record["current"])
            result["pending"] = copy.deepcopy(record["pending"])
            # Model D: the product must state the truthful rollback policy on its
            # authoritative status surface, never imply OLD_B will become a valid
            # production rollback target once enough closure evidence appears.
            result["rollback_policy"] = old_b_rollback_policy()
            return result

    def _transfer_eligibility(self, *, archive, archive_sha256, manifest_sha256, layout,
               data_root, run_root, config_root, release_order, replaces=None,
               port=8790, task_name=TASK, projection_restore=False,
               legacy_maintenance=None, locator_path=None, expected_current=None):
        """Shared observational qualification, never a stored operation or capability.

        Select calls this inside its operation lock, before materialization. The
        optional source fingerprint is only a compare-and-reject condition.
        """
        original = require_no_migration_intent(self.read())
        if original and original.get("version") == VERSION_V2:
            raise InstallationError("V2_APPLICATION_SELECTION_REQUIRED")
        record = original or {"version": VERSION, "owner_sid": windows.current_sid(),
                                     "current": None, "pending": None, "release_floor": 0}
        if record["pending"] is not None:
            raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
        current = record["current"]
        same = bool(current and archive_sha256 == current["artifact"]["archive_sha256"])
        if (type(release_order) is not int or release_order < 1
                or not same and release_order <= record["release_floor"]
                or current and replaces != current["artifact"]["archive_sha256"]):
            raise InstallationError("DOWNGRADE_OR_UNAPPROVED_TRANSITION")
        # External approval binds release order AND predecessor to exact
        # artifact bytes. Neither order nor approval is inferred from Git dates.
        if current and any(str(value) != current["roots"][key] for key, value in (
                    ("data_root", data_root), ("runtime_root", run_root), ("config_root", config_root))):
            raise InstallationError("BUSINESS_DATA_MOVE_FORBIDDEN")
        if current and (layout != current["layout"] or task_name != current["task_name"]):
            raise InstallationError("INSTALLATION_IDENTITY_CHANGE_FORBIDDEN")
        locator_path = str(locator_path or standard_discovery_locator_path())
        if current and locator_path != current["locator_path"]:
            raise InstallationError("LOCATOR_LOCATION_CHANGE_FORBIDDEN")
        if current and (port != current['port'] or projection_restore != current['projection_restore']
                        or current['delegation_mode'] != 'CONFIRM_ON_HIGH_IMPACT'):
            raise InstallationError('RUNTIME_CONTRACT_CHANGE_FORBIDDEN')
        if current and legacy_maintenance is not None:
            raise InstallationError('LEGACY_RETIREMENT_FOR_NORMAL_TRANSFER_FORBIDDEN')
        manifest = artifacts.verify_archive(archive, archive_sha256=archive_sha256,
                                            manifest_sha256=manifest_sha256)
        self._verify_protocol(manifest)
        target_root = self.root / 'artifacts' / archive_sha256
        # Placeholder validates the existing shape in memory only. It is neither
        # an allocated selection identity nor a recoverable pending operation.
        target = {"selection_id": '0' * 32,
            "artifact": {"archive_sha256": archive_sha256, "manifest_sha256": manifest_sha256},
            "layout": layout, "roots": {"install_root": str(target_root),
                "resource_root": str(target_root), "data_root": str(data_root),
                "runtime_root": str(run_root), "config_root": str(config_root)},
            "task_name": task_name, "task_identity": "0" * 64, "port": port,
            "delegation_mode": "CONFIRM_ON_HIGH_IMPACT", "locator_path": locator_path,
            "projection_restore": projection_restore, "release_order": release_order}
        validate_selection(target)
        self.scheduler.assert_folder_boundary()
        if current:
            self._verify(current)
            self._verify_stores(current)
        legacy = None
        if not current and self.scheduler.observe(task_name) is not None:
            if layout != "legacy" or not legacy_maintenance:
                raise InstallationError("LEGACY_MAINTENANCE_AUTHORIZATION_REQUIRED")
            legacy = self.recognize_legacy(task_name=task_name, data_root=data_root, port=port)
            if legacy_maintenance.get("observed_owner") != legacy or not legacy_maintenance.get("authorization_ref"):
                raise InstallationError("LEGACY_MAINTENANCE_AUTHORIZATION_MISMATCH")
        before_observed = self.observe(current)
        if before_observed['status'] not in ('NOT_INSTALLED', 'RUNNING', 'INSTALLED_STOPPED'):
            raise InstallationError('OWNERSHIP_CONFLICT')
        if not current and not legacy and windows.listener_pids(port):
            raise InstallationError('LISTENER_OWNERSHIP_CONFLICT')
        binding = artifacts.digest_bytes(json.dumps(
            {'record': record, 'observation': before_observed}, sort_keys=True,
            separators=(',', ':')).encode())
        if expected_current is not None and expected_current != binding:
            raise InstallationError('PROPOSED_SOURCE_CHANGED')
        if self.read() != original or self.observe(current) != before_observed:
            raise InstallationError('TRANSFER_OBSERVATION_CHANGED')
        if same and (manifest_sha256 != current['artifact']['manifest_sha256']):
            raise InstallationError('CURRENT_ARTIFACT_ANCHOR_CONFLICT')
        return record, target, before_observed, legacy, manifest, binding, same

    def plan_transfer(self, **proposal):
        """Explicit proposed-target read path; recovery plan remains separate."""
        try:
            guard_root = self.root
            while not guard_root.exists():
                guard_root = guard_root.parent
            with windows.path_guard(guard_root):
                if windows.writer_lock_active(self.root / 'writer.lock'):
                    raise InstallationError('INSTALLATION_OPERATION_ACTIVE')
                if proposal.get('legacy_maintenance') is not None:
                    raise InstallationError('LEGACY_RETIREMENT_NOT_A_PROPOSED_TRANSFER')
                record, target, observed, _legacy, manifest, binding, same = self._transfer_eligibility(**proposal)
                return {'status': 'NO_CHANGE' if same else 'PROPOSED_TRANSFER_PLAN',
                    'transfer_class': 'NORMAL_ARTIFACT_TO_ARTIFACT' if record['current'] else 'INITIAL_INSTALLATION',
                    'source': copy.deepcopy(record['current']),
                    'proposed_target': {key: value for key, value in target.items()
                                        if key not in ('selection_id', 'task_identity')},
                    'target_source': manifest.get('source'), 'expected_current': binding,
                    'operation_id': None, 'target_selection_id': None,
                    'checked_now': ['SOURCE_IDENTITY_AND_PERSISTENT_ROUTES', 'EXTERNAL_ARCHIVE_AND_MANIFEST_DIGESTS',
                        'ARCHIVE_MEMBER_CLOSURE', 'INSTALLATION_PROTOCOL_COMPATIBLE', 'RELEASE_AND_PREDECESSOR',
                        'SCHEDULER_FOLDER_BOUNDARY'],
                    'source_state': observed['status'],
                    'execution_preconditions': ['OWNER_AUTHORIZATION', 'CLIENT_QUIESCENCE_AND_ENTRY_PAUSE',
                        'DRAIN_IN_FLIGHT_REQUESTS', 'OPERATION_LOCK_AND_FRESH_ELIGIBILITY'],
                    'planned_changes': [] if same else ['MATERIALIZE_PROTECTED_TARGET', 'PERSIST_NEW_TRANSFER_INTENT',
                        *(['GRACEFUL_STOP_SOURCE'] if record['current'] else []),
                        'REGISTER_TARGET_TASK', 'RECONCILE_SECURITY_IF_EXISTING_PROTOCOL_PERMITS',
                        'PERSIST_SELECTED', 'ENABLE_AND_START_TARGET', 'COMMIT_AFTER_READINESS'],
                    'later_verification_gates': [] if same else ['MATERIALIZED_CLOSURE_AND_ACL',
                        'SOURCE_EXIT_AND_RUNTIME_OWNER_RELEASE', 'EXACT_TARGET_TASK_SECURITY',
                        'TARGET_INCARNATION_PROCESS_LISTENER_LOCATOR', 'GATEWAY_READINESS',
                        'BUSINESS_FACT_READBACK'],
                    'prohibited_changes': ['MOVE_PERSISTENT_ROOTS', 'CHANGE_CREDENTIAL', 'CHANGE_BUSINESS_AUTHORITY',
                        'LEGACY_MAINTENANCE_RETIREMENT', 'FORCE_TERMINATE_SOURCE'],
                    'plan_is_authorization': False, 'installation_mutation': False}
        except (InstallationError, windows.WindowsInstallationError, artifacts.ArtifactVerificationError) as exc:
            return {'status': 'BLOCKED', 'reason_code': exc.code, 'plan_is_authorization': False,
                    'planned_changes': [], 'installation_mutation': False}
        except (OSError, ValueError, KeyError, TypeError):
            return {'status': 'BLOCKED', 'reason_code': 'PROPOSED_TARGET_OR_OBSERVATION_UNKNOWN',
                    'planned_changes': [], 'plan_is_authorization': False, 'installation_mutation': False}

    def select(self, **proposal):
        with self.locked(create=True):
            existing = require_v1_or_v2_control(self.read())
            if existing and existing["version"] == VERSION_V2:
                raise InstallationError("V2_APPLICATION_SELECTION_REQUIRED")
            record, target, before_observed, legacy, _manifest, _binding, same = self._transfer_eligibility(**proposal)
            if same:
                return {'status': 'NO_CHANGE', 'operation_id': None}
            current = record['current']
            before_record = self.read()
            parent = self.root / "artifacts"
            if not parent.exists():
                windows.protect_new_directory(parent)
            target_root = artifacts.materialize(proposal['archive'],
                archive_sha256=target['artifact']['archive_sha256'], manifest_sha256=target['artifact']['manifest_sha256'],
                destination_parent=parent)
            if str(target_root) != target['roots']['install_root']:
                raise InstallationError('MATERIALIZATION_TARGET_CHANGED')
            target['selection_id'] = uuid.uuid4().hex
            validate_selection(target)
            target["task_identity"] = self.scheduler.plan(self._xml(target))["identity"]
            self._verify(target)
            if (self.read() != before_record
                    or self.observe(current) != before_observed):
                raise InstallationError('TRANSFER_OBSERVATION_CHANGED_AFTER_MATERIALIZATION')
            record["pending"] = {"id": uuid.uuid4().hex, "kind": "transfer",
                "before": current, "target": target, "stage": "intent",
                "retirement": {key: before_observed[key] for key in ("process", "incarnation")
                               if key in before_observed}}
            if legacy:
                record["pending"]["retirement"] = {"legacy": legacy,
                    "authorization_ref": proposal['legacy_maintenance']["authorization_ref"]}
            self.save(record, intent=WriteIntent.V2_TRANSFER_SELECT)
            return {"status": "PENDING_TRANSFER", "operation_id": record["pending"]["id"]}

    def recognize_legacy(self, *, task_name, data_root, port):
        """Read-only recognition of the ONE supported historical launch shape."""
        task = self.scheduler.observe(task_name)
        root = Path(data_root)
        if (not task or task["principal"] != windows.current_sid()
                or task["logon_type"] != 3 or task["run_level"] != 0
                or task["settings"]["MultipleInstances"] != 2
                or len(task["actions"]) != 1 or len(task["instances"]) != 1):
            raise InstallationError("LEGACY_OWNER_NOT_RECOGNIZED")
        action = task["actions"][0]
        arguments = action["arguments"]
        expected = ["-m", "console_runtime.mcp_server", "--runtime-site-packages",
                    str(root / ".venv" / "Lib" / "site-packages"),
                    "--host", "127.0.0.1", "--port", str(port),
                    "--delegation-mode", "CONFIRM_ON_HIGH_IMPACT", "--projection-restore"]
        if (arguments != expected or action["cwd"] != windows.path_key(root / "console")
                or Path(action["path"]).name not in ("python.exe", "pythonw.exe")):
            raise InstallationError("LEGACY_LAUNCH_SHAPE_UNKNOWN")
        pid = task["instances"][0]["engine_pid"]
        with windows.ProcessHandle(pid) as process:
            details = windows.process_details(pid)
            if (process.executable != windows.path_key(Path(action["path"]).resolve())
                    or details["argv"][1:] != expected
                    or process.sid != windows.current_sid() or process.exited()
                    or windows.listener_pids(port) != [pid]):
                raise InstallationError("LEGACY_OWNER_CORRELATION_FAILED")
            return {"task_name": task_name, "task_identity": task["identity"],
                    "process": process.identity(), "instance_guid": task["instances"][0]["guid"],
                    "port": port, "data_root": str(root),
                    "executable_sha256": artifacts.digest_file(process.executable)}

    def _retire_legacy(self, legacy, timeout):
        task = self.scheduler.observe(legacy["task_name"])
        if not task or task["identity"] != legacy["task_identity"]:
            raise InstallationError("LEGACY_TASK_OWNERSHIP_CONFLICT")
        self.scheduler.enable(legacy["task_name"], legacy["task_identity"], False)
        try:
            process = windows.ProcessHandle(legacy["process"]["pid"], allow_maintenance=True)
        except windows.ProcessNotRunning:
            process = None
        if process is not None:
            with process:
                if process.identity() != legacy["process"]:
                    # PID reuse does not authorize terminating the new process.
                    raise InstallationError("LEGACY_PROCESS_INCARNATION_CONFLICT")
                if not process.exited():
                    instances = self.scheduler.observe(legacy["task_name"])["instances"]
                    if (len(instances) != 1 or instances[0]["guid"] != legacy["instance_guid"]
                            or instances[0]["engine_pid"] != process.pid):
                        raise InstallationError("LEGACY_RUNNING_INSTANCE_CONFLICT")
                    process.retire_maintenance(legacy["process"])
                if not process.exited(int(timeout * 1000)):
                    raise InstallationError("LEGACY_MAINTENANCE_RETIREMENT_TIMEOUT")
        if not _wait(lambda: not self.scheduler.observe(legacy["task_name"])["instances"]
                     and self.scheduler.observe(legacy["task_name"])["state"] not in (2, 4)
                     and not windows.listener_pids(legacy["port"]), timeout):
            raise InstallationError("LEGACY_RETIREMENT_NOT_CONFIRMED")

    def request(self, kind):
        if kind not in ("start", "stop", "uninstall"):
            raise InstallationError("ACTION_INVALID")
        if _setup_lifecycle_source(self.read(), control_root=self.root) is not None:
            return self._request_setup_lifecycle(kind)
        revoked_upgrade = None
        if kind == "stop":
            with self.locked():
                observed = self.read()
                if observed and upgrade.own_pending(observed):
                    record = upgrade.commit(self, upgrade.revoke_proposal(observed), upgrade.INTENTS[10])
                    revoked_upgrade = record["pending"]["id"]
            if revoked_upgrade:
                return self._resume_v2(timeout=40, expected_operation_id=revoked_upgrade)
        with self.locked():
            record = require_v1_or_v2_control(self.read())
            if not record or not record["current"]:
                raise InstallationError("NOT_INSTALLED")
            if kind in ("stop", "uninstall") and restart.own_pending(record):
                proposed = restart.revoke_proposal(record, kind.upper())
                restart.commit(self, record, proposed, "V2_RESTART_POLICY_REVOKE")
                return {"status": "RESTART_REVOKED", "mutation_performed": True,
                        "child_retirement": "OWNING_CONTROLLER_JOB", "uninstall_completed": False}
            if record["pending"]:
                raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
            observed = self.observe(record["current"])
            if observed["status"] not in ("RUNNING", "INSTALLED_STOPPED"):
                raise InstallationError("OWNERSHIP_CONFLICT")
            retirement = {key: observed[key] for key in ("process", "incarnation") if key in observed}
            from . import root_relocation
            drain = root_relocation.drain_request_marker(self, record, retirement)
            if drain is not None and kind != "stop":
                raise InstallationError("ROOT_RELOCATION_DRAIN_ACTION_INVALID")
            record["pending"] = {"id": drain["operation_id"] if drain is not None else uuid.uuid4().hex, "kind": kind,
                "before": record["current"], "target": record["current"], "stage": "intent",
                "retirement": retirement}
            if record["version"] == VERSION_V2:
                record["guard"]["mode"] = "WRITE_BLOCKED"
                record["guard"]["revision"] += 1
            if drain is not None:
                record[root_relocation.DRAIN_KEY] = drain
            self.save(record,
                intent=(root_relocation.DrainIntent.REQUEST if drain is not None
                    else WriteIntent.V2_TRANSFER_REQUEST),
                **({"expected_control_sha256": drain["source_control_sha256"]}
                    if drain is not None else {}))
        return self.resume(expected_operation_id=record["pending"]["id"])

    def _prove_setup_lifecycle_write(self, before, after, intent):
        finalization.require_lease(self)
        self._require_setup_locks(before)
        _setup_lifecycle_transition(intent, before, after)
        source = _setup_lifecycle_source(before, control_root=self.root)
        if source is None:
            raise InstallationError("SETUP_LIFECYCLE_AUTHORITY_REQUIRED")
        # Management start/stop already uses the Owner-bound Installation
        # interface. Verify selected bytes and retained data; do not pretend a
        # successor management interpreter is the old selected interpreter.
        self._verify(source["current"])
        authority = source["guard"]["local_write"]
        if _setup_root_identities(self.root, source["current"]) != authority["root_identities"]:
            raise InstallationError("SETUP_WRITE_ROOT_IDENTITY_CHANGED")
        state = _setup_state(source["current"], authority["initial_state"]["project_id"])
        if any(state[k] != authority["initial_state"][k] for k in ("room_id", "genesis_event_digest")):
            raise InstallationError("SETUP_WRITE_GENESIS_BINDING_CHANGED")
        observed = self.observe(source["current"])
        if intent == WriteIntent.V2_TRANSFER_REQUEST:
            proved = _setup_lifecycle_source(after, control_root=self.root)
            if proved != before:
                raise InstallationError("SETUP_LIFECYCLE_SOURCE_PROOF_INVALID")
            if observed["status"] not in ("RUNNING", "INSTALLED_STOPPED"):
                raise InstallationError("OWNERSHIP_CONFLICT")
            expected = {k: observed[k] for k in ("process", "incarnation") if k in observed}
            actual = after["pending"]["retirement"]
            if expected != actual:
                raise InstallationError("RETIREMENT_INCARNATION_CONFLICT")
        elif before["pending"]["kind"] == "stop":
            if observed["status"] != "INSTALLED_STOPPED":
                raise InstallationError("RETIREMENT_NOT_CONFIRMED")
            self._assert_no_runtime_owner()
        elif observed["status"] != "RUNNING":
            raise InstallationError("TARGET_NOT_VERIFIED_MAINTENANCE_FORWARD_REPAIR")
        if intent != WriteIntent.V2_TRANSFER_REQUEST:
            restored = copy.deepcopy(source)
            restored["guard"]["revision"] = before["guard"]["revision"] + 1
            if restored != after:
                raise InstallationError("SETUP_LIFECYCLE_AUTHORITY_CHANGED")

    def _persist_setup_lifecycle_source(self, kind):
        """Immutable operation evidence, committed by its 128-bit operation ID."""
        if _owned_control_lock(self.root) is None:
            raise InstallationError("CONTROL_RECORD_WRITE_WITHOUT_LOCK")
        finalization.require_lease(self)
        with _open_record_for_read(self.root / RECORD) as handle:
            raw = handle.read(_MAX_SETUP_SOURCE_RAW_BYTES + 1)
        if len(raw) > _MAX_SETUP_SOURCE_RAW_BYTES:
            raise InstallationError("CONTROL_RECORD_TOO_LARGE")
        source = json.loads(raw)
        validate_setup_write_authority(source)
        self._require_setup_locks(source)
        proof = {"proof_version": "EMH_SETUP_LIFECYCLE_SOURCE_V1", "nonce": uuid.uuid4().hex,
            "kind": kind, "control_root": _setup_control_identity(self.root), "source_raw": raw.hex()}
        payload = _canonical_record_bytes(proof)
        operation_id = artifacts.digest_bytes(payload)[:32]
        directory = self.root / "setup-lifecycle-operations" / operation_id
        with windows.path_guard(self.root):
            if not directory.parent.exists():
                directory.parent.mkdir()
            with windows.path_guard(directory.parent):
                directory.mkdir()
                with windows.path_guard(directory):
                    with (directory / "source.json").open("xb") as handle:
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
        return operation_id

    def _request_setup_lifecycle(self, kind):
        if kind not in ("start", "stop"):
            raise InstallationError("SETUP_LIFECYCLE_ACTION_NOT_SUPPORTED")
        with finalization.lifetime(self), self.locked():
            record = self.read()
            if record["pending"] is not None:
                raise InstallationError("PENDING_OPERATION_REQUIRES_RESUME")
            observed = self.observe(record["current"])
            if observed["status"] not in ("RUNNING", "INSTALLED_STOPPED"):
                raise InstallationError("OWNERSHIP_CONFLICT")
            if kind == "start" and observed["status"] == "RUNNING":
                return observed
            raw = artifacts.digest_file(self.root / RECORD)
            proposal = copy.deepcopy(record)
            retirement = {k: observed[k] for k in ("process", "incarnation") if k in observed}
            del proposal["guard"]["local_write"]
            proposal["pending"] = {"id": None, "kind": kind,
                "before": copy.deepcopy(record["current"]), "target": copy.deepcopy(record["current"]),
                "stage": "intent", "retirement": retirement}
            proposal["guard"].update(mode="WRITE_BLOCKED", revision=record["guard"]["revision"] + 1)
            with self._setup_write_exclusive(record):
                proposal["pending"]["id"] = self._persist_setup_lifecycle_source(kind)
                self.save(proposal, intent=WriteIntent.V2_TRANSFER_REQUEST, expected_control_sha256=raw)
            if kind == "start":
                # The durable pending is the dispatch intent. Only this first
                # request may dispatch; resume never repeats an unobserved start.
                self._assert_no_runtime_owner()
                self._verify_stores(record["current"])
                self.scheduler.enable(record["current"]["task_name"], record["current"]["task_identity"], True)
                self.scheduler.start(record["current"]["task_name"], record["current"]["task_identity"])
        return self.resume(expected_operation_id=proposal["pending"]["id"])

    def _resume_setup_lifecycle(self, *, timeout, expected_operation_id):
        deadline = time.monotonic() + 30 + timeout + 5
        with finalization.lifetime(self):
            with self.locked(deadline=deadline):
                record = self.read()
                if _setup_lifecycle_source(record, control_root=self.root) is None:
                    raise InstallationError("SETUP_LIFECYCLE_AUTHORITY_REQUIRED")
                pending = record["pending"]
                if expected_operation_id is not None and (
                        not pending or pending["id"] != expected_operation_id):
                    raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
                if not pending:
                    return self.observe(record["current"])
                if pending["kind"] == "stop":
                    decision = self._decide_recovery(record, expected_operation_id=expected_operation_id)
                    if decision["status"] == "BLOCKED":
                        raise InstallationError(decision["reason_code"])
                    self._retire(pending, max(0, min(timeout, deadline - time.monotonic())))
                    self._assert_no_runtime_owner()
                    fresh = self.read()
                    if fresh != record:
                        raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
                    proposal = _setup_lifecycle_source(fresh, control_root=self.root)
                    proposal["guard"]["revision"] = fresh["guard"]["revision"] + 1
                    with self._setup_write_exclusive(fresh):
                        self.save(proposal, intent=WriteIntent.V2_TRANSFER_STOP,
                            expected_control_sha256=artifacts.digest_file(self.root / RECORD), deadline=deadline)
                    return self.observe(proposal["current"])
                task = self.scheduler.observe(record["current"]["task_name"])
                if not task or task["identity"] != record["current"]["task_identity"]:
                    raise InstallationError("TASK_OWNERSHIP_CONFLICT")
                handoff_sha = artifacts.digest_file(self.root / RECORD)
            if not _wait_before(lambda: self.observe(record["current"])["status"] == "RUNNING",
                                min(deadline, time.monotonic() + timeout)):
                raise InstallationError("SETUP_START_EFFECT_UNKNOWN_NO_REPLAY")
            with self.locked(deadline=deadline):
                fresh = self.read()
                if fresh != record or artifacts.digest_file(self.root / RECORD) != handoff_sha:
                    raise InstallationError("CONTROL_DIGEST_CONFLICT")
                proposal = _setup_lifecycle_source(fresh, control_root=self.root)
                proposal["guard"]["revision"] = fresh["guard"]["revision"] + 1
                with self._setup_write_exclusive(fresh):
                    self.save(proposal, intent=WriteIntent.V2_TRANSFER_RESUME,
                              expected_control_sha256=handoff_sha, deadline=deadline)
                return self.observe(proposal["current"])

    def abort(self):
        with self.locked():
            record = require_v1_or_v2_control(self.read())
            if record and record["version"] == VERSION_V2:
                raise InstallationError("V2_CONTROL_RECOVERY_REQUIRED")
            pending = record and record["pending"]
            if not pending:
                return {"status": "NO_PENDING_OPERATION"}
            if pending["kind"] != "transfer" or pending["stage"] != "intent":
                raise InstallationError("ABORT_BOUNDARY_PASSED_FORWARD_REPAIR_REQUIRED")
            actual = self.scheduler.observe(pending["target"]["task_name"])
            before = pending["before"] or pending["retirement"].get("legacy")
            if (before is None and actual is not None or before is not None and
                    (actual is None or not actual["enabled"]
                     or actual["identity"] != before["task_identity"])):
                raise InstallationError("ABORT_BOUNDARY_PASSED_FORWARD_REPAIR_REQUIRED")
            record["pending"] = None
            self.save(record, intent=WriteIntent.V2_TRANSFER_ABORT)
            return {"status": "ABORTED_BEFORE_RETIREMENT", "software_rollback": False}

    def _retire(self, pending, timeout):
        if pending.get("kind") not in ("transfer", "start", "stop", "uninstall"):
            raise InstallationError("RECOVERY_PENDING_ACTIVE")
        before = pending["before"]
        if before is None:
            if pending["retirement"].get("legacy"):
                self._retire_legacy(pending["retirement"]["legacy"], timeout)
            return
        task = self.scheduler.observe(before["task_name"])
        if not task or task["identity"] != before["task_identity"]:
            raise InstallationError("OWNERSHIP_CONFLICT")
        self.scheduler.enable(before["task_name"], before["task_identity"], False)
        observed = self.observe(before)
        if observed["status"] == "INSTALLED_STOPPED":
            return
        retirement = pending["retirement"]
        if (observed["status"] != "RUNNING" or observed.get("process") != retirement.get("process")
                or observed.get("incarnation") != retirement.get("incarnation")):
            raise InstallationError("RETIREMENT_INCARNATION_CONFLICT")
        roots = _roots(before)
        with windows.ProcessHandle(observed["process"]["pid"]) as handle:
            if handle.identity() != observed["process"]:
                raise InstallationError("RETIREMENT_INCARNATION_CONFLICT")
            atomic_record(roots.runtime_root / "gateway-stop.request", {
                "version": VERSION, "operation_id": pending["id"],
                "selection_id": before["selection_id"], "incarnation": observed["incarnation"],
                "process": observed["process"], "request": "GRACEFUL_STOP"})
            if not handle.exited(int(timeout * 1000)):
                raise InstallationError("GRACEFUL_STOP_TIMEOUT_NO_FORCE_FALLBACK")
        if not _wait(lambda: self.observe(before)["status"] == "INSTALLED_STOPPED", timeout):
            raise InstallationError("RETIREMENT_NOT_CONFIRMED")

    def _assert_no_runtime_owner(self):
        # Pending intent already fences future logon entries. Acquiring the same
        # OS lock proves no earlier entry is between its check and publication.
        # Release before starting the target; never wait for a child while holding
        # its lifetime lock, and never use lock metadata as runtime truth.
        lock = WriterLock(str(self.root / "runtime-owner"))
        try:
            lock.acquire()
        except WriterAlreadyActiveError as exc:
            raise InstallationError("RUNTIME_OWNER_STILL_ACTIVE") from exc
        finally:
            lock.release()

    def _recovery_observation(self, record, *, expected_operation_id=None):
        """Read-only inputs for BOTH paths; no lock acquisition or lazy stores."""
        pending = record and record['pending']
        if expected_operation_id is not None and (not pending or pending['id'] != expected_operation_id):
            raise InstallationError('PENDING_OPERATION_IDENTITY_CONFLICT')
        if not pending:
            return {}
        if pending.get("kind") not in ("transfer", "start", "stop", "uninstall"):
            raise InstallationError("RECOVERY_PENDING_ACTIVE")
        target = pending['target']
        self._verify(target)
        if pending['kind'] in ('start', 'transfer'):
            self._verify_stores(target)
        self.scheduler.assert_folder_boundary()
        task = self.scheduler.observe(target['task_name'])
        xml = self._xml(target)
        planned = self.scheduler.plan(xml)['identity']
        old = pending['retirement'].get('process') or pending['retirement'].get('legacy', {}).get('process')
        old_process = 'ABSENT'
        if old:
            try:
                with windows.ProcessHandle(old['pid']) as handle:
                    if not handle.exited():
                        old_process = 'EXACT_LIVE' if handle.identity() == old else 'OTHER_INCARNATION'
            except windows.ProcessNotRunning:
                pass
        security_approved = False
        if task and task['identity'] != target['task_identity'] and task.get('definition_identity') == target['task_identity']:
            self.scheduler.inspect_security_recovery(target['task_name'], xml, target['task_identity'],
                allow_inherited_registration=bool(pending['kind'] == 'transfer' and
                    (pending['before'] or pending['retirement'].get('legacy'))))
            security_approved = True
        runtime_status = 'INSTALLED_STOPPED'
        runtime_observation = {}
        if task and task['identity'] == target['task_identity']:
            runtime_observation = self.observe(target)
            runtime_status = runtime_observation['status']
        elif task and (task['instances'] or task['state'] in (2, 4)):
            if pending['before'] and task['identity'] == pending['before']['task_identity']:
                runtime_observation = self.observe(pending['before'])
                runtime_status = runtime_observation['status']
            elif pending['retirement'].get('legacy'):
                legacy = pending['retirement']['legacy']
                observed = self.recognize_legacy(task_name=target['task_name'],
                    data_root=legacy['data_root'], port=legacy['port'])
                if observed == legacy:
                    runtime_status = 'RUNNING'
                else:
                    runtime_status = 'OWNERSHIP_CONFLICT'
        listeners = windows.listener_pids(target['port'])
        owner_active = windows.writer_lock_active(self.root / 'runtime-owner' / 'writer.lock')
        if self.read() != record or self.scheduler.observe(target['task_name']) != task:
            raise InstallationError('RECOVERY_OBSERVATION_CHANGED')
        return {'task': task, 'planned_identity': planned, 'old_process': old_process,
            'listeners': listeners, 'runtime_owner_active': owner_active,
            'runtime_status': runtime_status, 'security_recovery_approved': security_approved,
            'retirement_correlated': (not pending['before'] or all(
                runtime_observation.get(key) == pending['retirement'].get(key)
                for key in ('process', 'incarnation')))}

    def _decide_recovery(self, record, *, expected_operation_id=None):
        return recovery_decision(record, self._recovery_observation(record,
            expected_operation_id=expected_operation_id))

    def plan(self, *, expected_operation_id=None):
        """A non-authorizing snapshot. Does not acquire WriterLock or initialize."""
        record = None
        try:
            with windows.path_guard(self.root):
                if windows.writer_lock_active(self.root / 'writer.lock'):
                    raise InstallationError('INSTALLATION_OPERATION_ACTIVE')
                record = self.read()
                if record is not None and "migration" in record:
                    if (expected_operation_id is not None and
                            expected_operation_id != record["migration"]["operation_id"]):
                        raise InstallationError("MIGRATION_OPERATION_IDENTITY_CONFLICT")
                    return {"status": "RECOVERY_REQUIRED", "recovery": "V2_MIGRATION_INTENT",
                            "operation_id": record["migration"]["operation_id"],
                            "steps": ["RECOVER_V3_MIGRATION"]}
                if record and record["pending"] and record["pending"]["kind"] == "rollout":
                    if expected_operation_id is not None and record["pending"]["id"] != expected_operation_id:
                        raise InstallationError("ROLLOUT_OPERATION_IDENTITY_CONFLICT")
                    return self.rollout_report(record)
                if (record and record["pending"] and record["pending"]["kind"]
                        == SELECTED_ARTIFACT_RECOVERY_KIND):
                    return {"status": "RECOVERY_PENDING_ACTIVE",
                            "operation_id": record["pending"]["id"],
                            "next_action": "recovery-status",
                            "plan_is_authorization": False}
                return self._decide_recovery(record, expected_operation_id=expected_operation_id)
        except (InstallationError, windows.WindowsInstallationError, artifacts.ArtifactVerificationError) as exc:
            return recovery_decision(record, {'error': exc.code})
        except Exception:
            return recovery_decision(record, {'error': 'RECOVERY_OBSERVATION_UNKNOWN'})

    def resume(self, *, timeout=30, expected_operation_id=None):
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout < 0:
            raise InstallationError("RESUME_TIMEOUT_INVALID")
        entered = time.monotonic()
        prepare_deadline = entered + 30
        total_deadline = prepare_deadline + timeout + 5
        def preparing(*, mutated=False):
            if time.monotonic() >= prepare_deadline:
                raise InstallationError("PREPARATION_MUTATION_AFTER_DEADLINE" if mutated
                                        else "PREPARATION_DEADLINE_EXCEEDED")
        def preparation_effect(action):
            preparing()
            result = action()
            preparing(mutated=True)
            return result
        initial = require_v1_or_v2_control(self.read())
        from . import root_relocation
        root_relocation.drain_resume_gate(self, initial, expected_operation_id)
        if expected_operation_id is not None and (
                not initial or not initial.get("pending")
                or initial["pending"]["id"] != expected_operation_id):
            raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
        if _setup_lifecycle_source(initial, control_root=self.root) is not None:
            return self._resume_setup_lifecycle(timeout=timeout, expected_operation_id=expected_operation_id)
        if (initial and initial["pending"] and initial["pending"]["kind"]
                == SELECTED_ARTIFACT_RECOVERY_KIND):
            raise InstallationError("USE_DEDICATED_SELECTED_ARTIFACT_RECOVERY")
        if initial and initial["pending"] and initial["pending"]["kind"] == "rollout":
            raise InstallationError("USE_CONTINUE_V2_ROLLOUT")
        if initial and (initial.get("pending") or {}).get("kind") == SETUP_FORWARD_KIND:
            raise InstallationError("USE_ADVANCE_SETUP_FULL")
        if initial and initial["version"] == VERSION_V2:
            return self._resume_v2(timeout=timeout, expected_operation_id=expected_operation_id)
        with self.locked(deadline=prepare_deadline):
            record = require_v1_or_v2_control(self.read())
            if expected_operation_id is not None and (
                    not record or not record["pending"] or record["pending"]["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            if not record or not record["pending"]:
                return self.status()
            decision = self._decide_recovery(record, expected_operation_id=expected_operation_id)
            if decision['status'] == 'BLOCKED':
                raise InstallationError(decision['reason_code'])
            steps = decision['steps']
            pending = record["pending"]
            target = pending["target"]
            if pending["kind"] in ("start", "transfer"):
                self._verify_stores(target)
            if pending["kind"] != "start" and pending["stage"] == "intent":
                # The intent precedes every OS mutation. If task registration
                # completed but the selection write did not, recover from exact
                # target identity, never by assuming the old task still exists.
                actual = self.scheduler.observe(target["task_name"])
                if 'RETIRE_PREDECESSOR' in steps:
                    preparation_effect(lambda: self._retire(pending,
                        max(0, min(timeout, prepare_deadline - time.monotonic()))))
                self._assert_no_runtime_owner()
                if pending["kind"] == "uninstall":
                    before = pending["before"]
                    preparation_effect(lambda: self.scheduler.delete(
                        before["task_name"], before["task_identity"]))
                    preparing()
                    self._cleanup_locator(before)
                    record.update(current=None, pending=None)
                    self.save(record, intent=WriteIntent.V2_TRANSFER_UNINSTALL,
                              deadline=prepare_deadline,
                              late_effect_code="PREPARATION_MUTATION_AFTER_DEADLINE")
                    return {"status": "UNINSTALLED", "data_preserved": True}
                if pending["kind"] == "stop":
                    record["pending"] = None
                    self.save(record, intent=WriteIntent.V2_TRANSFER_STOP,
                              deadline=prepare_deadline,
                              late_effect_code="PREPARATION_MUTATION_AFTER_DEADLINE")
                    return self.observe(record["current"])
                self._verify(target)
                if 'REGISTER_TARGET_DEFINITION' in steps:
                    preparation_effect(lambda: self.scheduler.register(target["task_name"], self._xml(target),
                        expected_identity=((pending["before"] or {}).get("task_identity")
                            or pending["retirement"].get("legacy", {}).get("task_identity"))))
                preparation_effect(lambda: self._reconcile_pending_security(record))
                pending["stage"] = "selected"
                record["current"] = target
                self.save(record, intent=WriteIntent.V2_TRANSFER_RESUME,
                          deadline=prepare_deadline,
                          late_effect_code="PREPARATION_MUTATION_AFTER_DEADLINE")
            self._verify(target)
            if pending["kind"] == "transfer":
                preparation_effect(lambda: self._reconcile_pending_security(record))
            decision = self._decide_recovery(record, expected_operation_id=expected_operation_id)
            if decision['status'] == 'BLOCKED':
                raise InstallationError(decision['reason_code'])
            steps = decision['steps']
            actual = self.scheduler.observe(target["task_name"])
            if actual is None or actual["identity"] != target["task_identity"]:
                raise InstallationError("OWNERSHIP_CONFLICT")
            if 'ENABLE_TARGET' in steps:
                preparation_effect(lambda: self.scheduler.enable(
                    target["task_name"], target["task_identity"], True))
            if 'START_TARGET' in steps:
                if windows.listener_pids(target["port"]):
                    raise InstallationError("LISTENER_OWNERSHIP_CONFLICT")
                preparation_effect(lambda: self.scheduler.start(target["task_name"], target["task_identity"]))
            preparing()
            handoff_sha = artifacts.digest_file(self.root / RECORD)
        # The lock's finally has physically released and revoked the write lease.
        preparing(mutated=True)
        ready_deadline = min(time.monotonic() + timeout, total_deadline)
        if not _wait_before(lambda: self.observe(target)["status"] == "RUNNING", ready_deadline):
            raise InstallationError("TARGET_NOT_VERIFIED_MAINTENANCE_FORWARD_REPAIR")
        commit_deadline = min(time.monotonic() + 5, total_deadline)
        with self.locked(deadline=commit_deadline):
            if artifacts.digest_file(self.root / RECORD) != handoff_sha:
                raise InstallationError("CONTROL_DIGEST_CONFLICT")
            record = require_v1_or_v2_control(self.read())
            if record.get("migration") or record.get("pending") != pending or record.get("current") != target:
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            self._verify(target)
            observed = self.observe(target)
            if time.monotonic() >= commit_deadline:
                raise InstallationError("CONTROL_WRITE_DEADLINE_EXCEEDED")
            if observed["status"] != "RUNNING":
                raise InstallationError("TARGET_NOT_VERIFIED_MAINTENANCE_FORWARD_REPAIR")
            # C2B invariant (not a free assignment): the release floor is monotone and may
            # only ever advance to the release the operation is COMMITTING.  Enforced here
            # so the property is a checked precondition of the write below, and so an
            # out-of-range or non-advancing commit is a hard error instead of a silent
            # floor movement.  A commit that does not advance the floor leaves it
            # untouched, which keeps the field out of the write's changed-path set.
            committed_release = int(target["release_order"])
            current_floor = int(record["release_floor"])
            if committed_release < current_floor or committed_release < 1:
                raise InstallationError("RELEASE_FLOOR_INVARIANT_VIOLATION")
            if committed_release > current_floor:
                record["release_floor"] = committed_release
            record["pending"] = None
            self.save(record, intent=WriteIntent.V2_TRANSFER_RESUME,
                      expected_control_sha256=handoff_sha, deadline=commit_deadline)
            return observed

    def _resume_v2(self, *, timeout, expected_operation_id):
        with self.locked():
            record = require_no_migration_intent(self.read())
            from . import root_relocation
            root_relocation.drain_resume_gate(self, record, expected_operation_id)
            pending = record["pending"]
            # Recheck under the writer lock, including direct internal calls.
            # A missing proof must not dispatch through this older controller
            # path, even if control changed after public resume's first read.
            if _setup_lifecycle_source(record, control_root=self.root) is not None:
                raise InstallationError("SETUP_LIFECYCLE_REQUIRES_OWN_RESUME")
            if pending and pending["kind"] == SETUP_FORWARD_KIND:
                raise InstallationError("USE_ADVANCE_SETUP_FULL")
            if expected_operation_id is not None and (not pending or pending["id"] != expected_operation_id):
                raise InstallationError("PENDING_OPERATION_IDENTITY_CONFLICT")
            if not pending:
                return self.observe_v2(record)
            controller = record["guard"]["controller"]
            task = self.scheduler.observe(controller["task_name"])
            if not task or task["identity"] != controller["task_identity"]:
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            active = bool(task["instances"] or task["state"] in (2, 4))
            if not active:
                self._assert_no_runtime_owner()
                if (read_lifecycle_record(self.root / LAUNCH_INTENT) is not None
                        or read_lifecycle_record(self.root / RUNTIME_RECORD_V2) is not None
                        or read_lifecycle_record(self.root / RUNTIME_RECORD) is not None
                        or windows.listener_pids(record["current"]["port"])):
                    raise InstallationError("UNKNOWN_RESIDUE")
                if pending["kind"] == "start":
                    self.scheduler.enable(controller["task_name"], task["identity"], True)
                    self.scheduler.start(controller["task_name"], task["identity"])
                elif pending["kind"] == "transfer":
                    raise InstallationError("EXACT_LIVE_CONTROLLER_REQUIRED")
            if pending["kind"] in ("stop", "uninstall"):
                self.suppress_task(controller["task_name"])
        # Never hold the operation lock while the retained controller needs it.
        if pending["kind"] in ("start", "transfer"):
            if not _wait(lambda: self.read()["pending"] is None
                         and self.observe_v2(self.read())["status"] == "RUNNING", timeout):
                raise InstallationError("CHILD_READINESS_NOT_PROVEN")
            return self.status()
        def stopped():
            current_task = self.scheduler.observe(controller["task_name"])
            return bool(current_task and current_task["identity"] == controller["task_identity"]
                and not current_task["instances"] and current_task["state"] not in (2, 4)
                and not windows.listener_pids(record["current"]["port"])
                and read_lifecycle_record(self.root / LAUNCH_INTENT) is None
                and read_lifecycle_record(self.root / RUNTIME_RECORD_V2) is None
                and read_lifecycle_record(self.root / RUNTIME_RECORD) is None)
        if not _wait(stopped, timeout):
            raise InstallationError("GRACEFUL_STOP_TIMEOUT_NO_FORCE_FALLBACK")
        with self.locked():
            fresh = self.read()
            if fresh["pending"] != pending or not stopped():
                raise InstallationError("RETIREMENT_NOT_CONFIRMED")
            self._assert_no_runtime_owner()
            if pending["kind"] == "uninstall":
                # V2 control/guard must survive; removing its authority is a separate operation.
                raise InstallationError("V2_CONTROL_UNINSTALL_NOT_AUTHORIZED")
            from . import root_relocation
            if root_relocation.DRAIN_KEY in fresh:
                marker = dict(fresh[root_relocation.DRAIN_KEY], stage="STOPPED")
                root_relocation._drain_commit(self, fresh, marker, root_relocation.DrainIntent.STOPPED)
            else:
                fresh["pending"] = None
                self.save(fresh, intent=WriteIntent.V2_TRANSFER_STOP)
            return {"status": "INSTALLED_STOPPED"}

    def _reconcile_pending_security(self, record):
        """Caller holds the same installation lock as select/request/abort.

        V1 stays byte/schema compatible: no new operation, target rewrite, or
        inferred progress flag. Exact live security identifies a completed write
        after a crash. Unknown outcomes retain pending and forbid activation.
        """
        pending = record["pending"]
        target = pending["target"]
        decision = self._decide_recovery(record, expected_operation_id=pending['id'])
        if decision['status'] == 'BLOCKED':
            raise InstallationError(decision['reason_code'])
        if 'APPLY_PLANNED_SECURITY_DESCRIPTOR' not in decision['steps']:
            return
        self._assert_no_runtime_owner()
        self.scheduler.reconcile_security(target["task_name"], self._xml(target), target["task_identity"],
            allow_inherited_registration=bool(pending["before"] or pending["retirement"].get("legacy")))

    def _cleanup_locator(self, selection):
        from .gateway_lifecycle import _remove_matching_locator
        _remove_matching_locator({"endpoint": "http://127.0.0.1:%d/mcp" % selection["port"],
                                  "roots": selection["roots"]}, locator_path=Path(selection["locator_path"]))


def _wait_before(predicate, deadline):
    """One absolute observation window; late synchronous success is rejected."""
    while time.monotonic() < deadline:
        result = predicate()
        if time.monotonic() >= deadline:
            return False
        if result:
            return True
        time.sleep(min(.2, max(0, deadline - time.monotonic())))
    return False


def _wait(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(.2)
    return predicate()


def matching_stop_request(path, runtime):
    try:
        request = (read_lifecycle_record(path)
                   if Path(path).name == "gateway-stop.request" else read_record(path))
        record = read_record(Path(runtime["control_root"]) / RECORD)
        pending = record and record.get("pending")
        return bool(request and pending and request.get("version") == VERSION
            and request.get("request") == "GRACEFUL_STOP"
            and request.get("operation_id") == pending.get("id")
            and (pending.get("kind") in ("transfer", "stop", "uninstall")
                 or pending.get("kind") == "rollout" and pending.get("stage") == "containment")
            and all(request.get(key) == runtime[key]
                    for key in ("selection_id", "incarnation", "process")))
    except (OSError, InstallationError, KeyError, TypeError):
        return False


def child_environment(selection, control_root, base=None):
    environment = dict(os.environ if base is None else base)
    environment.update(_roots(selection).release_environment())
    environment["EMH_CONTROL_ROOT"] = str(control_root)
    return environment


# A fixed application adapter. No module/function/expression is selected by input.
# It is executed by the selected private interpreter and imports only its artifact.
CHILD_ENTRY = r'''
import json, os, sys
from pathlib import Path
from console_runtime import mcp_server, installation, candidate_store
from console_runtime.paths import ResolvedEmhRoots
p = json.loads(sys.argv[1])
root = Path(p["roots"]["install_root"])
for module in (mcp_server, installation, candidate_store):
    if not Path(module.__file__).resolve().is_relative_to(root.resolve()):
        raise RuntimeError("APPLICATION_MODULE_ORIGIN_MISMATCH")
runtime = installation.read_lifecycle_record(Path(p["control_root"]) / "incarnation.json")
if not runtime or runtime["selection_id"] != p["selection_id"] or runtime["incarnation"] != p["incarnation"]:
    raise RuntimeError("STOP_IDENTITY_UNAVAILABLE")
with installation.windows.ProcessHandle(os.getpid()) as handle:
    if runtime["process"] != handle.identity():
        raise RuntimeError("STOP_IDENTITY_UNAVAILABLE")
identity = dict(runtime, control_root=p["control_root"])
routes = None
if p["layout"] == "split_setup":
    r = p["roots"]
    routes = ResolvedEmhRoots.resolve(state_root=Path(r["runtime_root"]).parent,
        install_root=r["install_root"], resource_root=r["resource_root"],
        data_root=r["data_root"], config_root=r["config_root"], run_root=r["runtime_root"])
mcp_server.main(p["arguments"], root_routes=routes, stop_identity=identity,
                locator_path=Path(p["locator_path"]))
'''


def _child_launch_spec(selection, control_root, incarnation, entry):
    validate_selection(selection)
    if not _identifier(incarnation):
        raise InstallationError("STOP_IDENTITY_UNAVAILABLE")
    roots = _roots(selection)
    arguments = ["--host", "127.0.0.1", "--port", str(selection["port"]),
                 "--stop-file", str(roots.runtime_root / "gateway-stop.request"),
                 "--delegation-mode", selection["delegation_mode"]]
    if selection["projection_restore"]:
        arguments.append("--projection-restore")
    if selection["layout"] == "legacy":
        arguments += ["--canonical-root", str(roots.data_root / "canonical-main"),
                      "--run-dir", str(roots.runtime_root),
                      "--readmodel-dir", str(roots.data_root / "readmodel" / "generated-v0.1")]
    payload = {"selection_id": selection["selection_id"], "incarnation": incarnation,
        "control_root": str(control_root), "roots": selection["roots"],
        "layout": selection["layout"], "arguments": arguments, "locator_path": selection["locator_path"]}
    return [str(roots.install_root / "pythonw.exe"), "-I", "-B", "-c", entry,
            json.dumps(payload, sort_keys=True, separators=(",", ":"))]


def child_launch_spec(selection, control_root, incarnation):
    return _child_launch_spec(selection, control_root, incarnation, CHILD_ENTRY)


@lru_cache(maxsize=2)
def _parse_child_entry(raw, parse):
    """Extract an immutable template from exact source bytes already read by the verifier."""
    try:
        tree = parse(raw)
    except (SyntaxError, UnicodeError, ValueError, RecursionError) as exc:
        raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_UNPROVEN") from exc
    definitions = [node for node in tree.body if isinstance(node, ast.Assign)
        and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == "CHILD_ENTRY"]
    bindings = [node for node in ast.walk(tree) if
        isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))
        and node.id == "CHILD_ENTRY" or
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.name == "CHILD_ENTRY" or
        isinstance(node, ast.alias) and (node.asname or node.name.split(".")[0]) == "CHILD_ENTRY"]
    if (len(definitions) != 1 or len(bindings) != 1
            or not isinstance(definitions[0].value, ast.Constant)
            or not isinstance(definitions[0].value.value, str)):
        raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_UNPROVEN")
    entry = definitions[0].value.value
    try:
        size = len(entry.encode("utf-8"))
    except UnicodeError as exc:
        raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_UNPROVEN") from exc
    if not 0 < size <= 16 * 1024:
        raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_UNPROVEN")
    return entry


def _controller_child_entry(controller):
    """Read fixed template DATA from the proven producer, never execute its code."""
    mark = _gateway_phases.get()
    mark("launch_template")
    validate_selection(controller)
    root = _roots(controller).install_root
    member = "console/console_runtime/installation.py"
    source = root / member
    mark("controller_directory")
    with windows.path_guard(root):
        manifest = artifacts.verify_directory(root,
            manifest_sha256=controller["artifact"]["manifest_sha256"],
            require_application_identity=True)
        mark("launch_template")
        rows = [row for row in manifest["files"] if row["path"] == member]
        if (len(rows) != 1 or member not in manifest["application_paths"]
                or not 0 < rows[0]["size"] <= 2 * 1024 * 1024):
            raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_UNPROVEN")
        windows.assert_no_alternate_streams(source)
        with windows.dependency_file_guard(source):
            raw = source.read_bytes()
            if len(raw) != rows[0]["size"] or artifacts.digest_bytes(raw) != rows[0]["sha256"]:
                raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_CHANGED")
            entry = _parse_child_entry(raw, ast.parse)
            if (artifacts.digest_file(source) != rows[0]["sha256"]
                    or artifacts.digest_file(root / "runtime-manifest.json")
                    != controller["artifact"]["manifest_sha256"]):
                raise InstallationError("LAUNCH_PRODUCER_TEMPLATE_CHANGED")
            return entry


def _observed_child_launch_spec(record, root, incarnation):
    entry = _controller_child_entry(record["guard"]["controller"])
    return _child_launch_spec(record["current"], root, incarnation, entry)


def controller_launch_spec(selection, control_root):
    return [str(_roots(selection).install_root / "pythonw.exe"), "-I", "-B", "-m",
            "console_runtime.installation", "run", "--control-root", str(control_root),
            "--selection-id", selection["selection_id"]]


def _argv_matches(actual, expected):
    return bool(actual and expected and windows.path_key(actual[0]) == windows.path_key(expected[0])
                and actual[1:] == expected[1:])


def _launch_metadata_matches(intent, runtime, record):
    required = {"operation_id", "selection_id", "application_artifact", "launch_incarnation",
                "expected_child_spec", "controller_identity", "control_revision", "status"}
    return bool(isinstance(intent, dict) and set(intent) == required
        and _identifier(intent["operation_id"])
        and intent["status"] in ("LAUNCH_PENDING", "LAUNCH_COMPLETE")
        and intent["selection_id"] == runtime.get("selection_id") == record["current"]["selection_id"]
        and intent["application_artifact"] == runtime.get("application_artifact") == record["current"]["artifact"]
        and intent["launch_incarnation"] == runtime.get("incarnation")
        and intent["controller_identity"] == runtime.get("controller")
        and intent["control_revision"] == runtime.get("launch_control_revision")
        and (intent["status"] == "LAUNCH_COMPLETE" or
             record["pending"] is not None and record["pending"]["id"] == intent["operation_id"]))


def launch_matches(intent, runtime, record, root):
    return (_launch_metadata_matches(intent, runtime, record) and
            intent["expected_child_spec"] == _observed_child_launch_spec(record, root, runtime["incarnation"]))


def launch_checkpoint(stage):
    """Deterministic crash boundary; production execution has no callback."""


def observe_controller_child(manager, record, *, launch_readiness=False):
    with artifacts.verification_scope():
        return _observe_controller_child(manager, record, launch_readiness=launch_readiness)


def _observe_controller_child(manager, record, *, launch_readiness=False):
    mark = _gateway_phases.get()
    mark("control_open")
    validate_guard(record)
    blocked = {"status": "OWNERSHIP_CONFLICT", "reason": "UNKNOWN_RESIDUE"}
    before_control = _control_snapshot_digest(manager.root)
    if manager.read() != record:
        return blocked
    controller = record["guard"]["controller"]
    application = record["current"]
    mark("task_query")
    task = manager.scheduler.observe(controller["task_name"])
    if not task or task["identity"] != controller["task_identity"]:
        return {"status": "OWNERSHIP_CONFLICT", "reason": "TASK_IDENTITY"}
    mark("listener_query")
    listeners = windows.listener_pids(application["port"])
    mark("lifecycle_read")
    runtime = read_lifecycle_record(manager.root / RUNTIME_RECORD_V2)
    intent = read_lifecycle_record(manager.root / LAUNCH_INTENT)
    if intent is not None:
        if runtime is None or not _launch_metadata_matches(intent, runtime, record):
            return blocked
        if intent["status"] != "LAUNCH_COMPLETE" and not launch_readiness:
            return blocked
    elif runtime is not None:
        return blocked
    if runtime is None:
        if task["instances"] or task["state"] in (2, 4) or listeners:
            return blocked
        return {"status": "INSTALLED_STOPPED", "task": task}
    required = {"version", "controller", "application", "incarnation", "control_root",
                "selection_id", "launch_control_revision", "controller_artifact", "application_artifact"}
    if (set(runtime) != required or runtime["version"] != VERSION_V2
            or runtime["selection_id"] != application["selection_id"]
            or runtime["control_root"] != str(manager.root)
            or runtime["controller_artifact"] != controller["artifact"]
            or runtime["application_artifact"] != application["artifact"]
            or not _identifier(runtime["incarnation"])):
        return blocked
    validate_process(runtime["controller"])
    validate_process(runtime["application"])

    def stopped_child():
        # A stopped result also needs its persisted launch template. Blocked
        # observations issue no proof and do not need to parse a template.
        if listeners or not launch_matches(intent, runtime, record, manager.root):
            return blocked
        return {"status": "INSTALLED_STOPPED", "task": task}

    try:
        mark("process_identity")
        with windows.ProcessHandle(runtime["controller"]["pid"]) as owner:
            if owner.exited() or owner.identity() != runtime["controller"]:
                return blocked
            controller_spec = controller_launch_spec(controller, manager.root)
            actions = task["actions"]
            if (len(task["instances"]) != 1
                    or task["instances"][0]["engine_pid"] != owner.pid
                    or len(actions) != 1 or windows.path_key(actions[0]["path"]) != windows.path_key(controller_spec[0])
                    or actions[0]["arguments"] != controller_spec[1:]
                    or windows.path_key(owner.identity()["executable"]) != windows.path_key(controller_spec[0])
                    or owner.identity()["owner_sid"] != windows.current_sid()
                    or not _argv_matches(windows.process_details(owner.pid)["argv"], controller_spec)):
                return blocked
            try:
                with windows.ProcessHandle(runtime["application"]["pid"]) as child:
                    if child.exited():
                        return stopped_child()
                    details = windows.process_details(child.pid)
                    mark("launch_template")
                    child_spec = _observed_child_launch_spec(record, manager.root, runtime["incarnation"])
                    mark("process_identity")
                    # Compare the persisted intent and the live child's argv to
                    # the exact same freshly authenticated template.
                    if (intent["expected_child_spec"] != child_spec
                            or child.identity() != runtime["application"] or child.sid != owner.sid
                            or windows.path_key(child.identity()["executable"]) != windows.path_key(child_spec[0])
                            or details["parent_pid"] != owner.pid
                            or not _argv_matches(details["argv"], child_spec)
                            or listeners != [child.pid]):
                        return blocked
                    mark("lifecycle_read")
                    legacy = read_lifecycle_record(manager.root / RUNTIME_RECORD)
                    expected = {"version": VERSION, "selection_id": runtime["selection_id"],
                                "incarnation": runtime["incarnation"], "process": child.identity()}
                    if legacy != expected:
                        return blocked
                    mark("control_close")
                    if (_control_snapshot_digest(manager.root) != before_control
                            or manager.read() != record):
                        return blocked
                    mark("process_identity")
                    return {"status": "RUNNING", "controller": owner.identity(),
                            "process": child.identity(), "incarnation": runtime["incarnation"], "task": task}
            except windows.ProcessNotRunning:
                return stopped_child()
    except windows.ProcessNotRunning:
        # Parent PID after controller death never establishes a new owner.
        return blocked


def application_write_mode(selection):
    manifest = artifacts.verify_directory(_roots(selection).install_root,
        manifest_sha256=selection["artifact"]["manifest_sha256"])
    paths = {row["path"] for row in manifest["files"]}
    if "console/console_runtime/candidate_store_maintenance.py" in paths:
        return "V2_WRITABLE"
    if selection["layout"] != "legacy":
        raise InstallationError("LEGACY_SPLIT_LOCK_NOT_COMPATIBLE")
    return "LEGACY_ACTIVE"


def run_controller(manager, record):
    """Retain one controller and at most one child; switches require exact intent."""
    require_no_migration_intent(record)
    controller = record["guard"]["controller"]
    manager._retained_owner(manager._runtime_owner, manager._controller_identity)
    if windows.path_key(sys.executable) != windows.path_key(_roots(controller).install_root / "pythonw.exe"):
        raise InstallationError("PRIVATE_RUNTIME_EXECUTABLE_MISMATCH")
    manager._verify(controller)
    task = manager.scheduler.observe(controller["task_name"])
    spec = controller_launch_spec(controller, manager.root)
    if (not task or task["identity"] != controller["task_identity"]
            or len(task["instances"]) != 1 or task["instances"][0]["engine_pid"] != os.getpid()
            or len(task["actions"]) != 1 or windows.path_key(task["actions"][0]["path"]) != windows.path_key(spec[0])
            or task["actions"][0]["arguments"] != spec[1:]):
        raise InstallationError("RUNTIME_NOT_OWNED_BY_SELECTED_TASK")
    if upgrade.own_pending(record):
        return upgrade.run_controller(manager, record)
    if record.get("restart_policy") is not None and (
            record.get("pending") is None or restart.own_pending(record)):
        from .same_selection_recovery import run as run_restart
        return run_restart(manager, record)
    if record.get("rollout_completion") and record.get("pending") is None:
        raise InstallationError("RESTART_POLICY_ABSENT")
    if (read_lifecycle_record(manager.root / LAUNCH_INTENT) is not None
            or read_lifecycle_record(manager.root / RUNTIME_RECORD_V2) is not None):
        raise InstallationError("UNKNOWN_RESIDUE")
    if read_lifecycle_record(manager.root / RUNTIME_RECORD) is not None:
        raise InstallationError("LEGACY_RUNTIME_RETIREMENT_REQUIRED")
    child, job = None, None
    # RECOVERY DOMAIN PHASE.  A recovery state is only meaningful once the CURRENT operation has
    # begun a durable mutation -- or the record is already in the recovery lifecycle.  Every refusal
    # raised before the operation's first durable write (the artifact /
    # application-mode admission check, the store-lock admission, the legacy-suppression
    # observation, the store-flatten preparation, the launch-intent precondition) leaves no durable
    # trace to recover from, so it propagates unchanged instead of labelling a healthy control
    # record.  The flag is set BEFORE each durable write on purpose: `save` may already have landed
    # bytes when its own readback step refuses, and "a durable mutation may have begun" is the
    # correct semantics for a recovery domain.
    committed = False
    operation_id = None
    setup_forward = False
    delegated_restart = False

    def mark_durable_begin():
        nonlocal committed
        committed = True

    try:
        while True:
            record = require_v1_or_v2_control(manager.read())
            pending = record["pending"]
            observed_operation_id = pending["id"] if pending else None
            if observed_operation_id != operation_id:
                # A transfer/continuation keeps its ID across iterations; a newly requested
                # operation must not inherit the previous one's durable stage.
                operation_id = observed_operation_id
                committed = False
            application = record["current"]
            manager._verify(application)
            manager._verify_stores(application)
            if windows.listener_pids(application["port"]):
                raise InstallationError("UNKNOWN_RESIDUE")
            mode = application_write_mode(application)
            setup_forward = bool(pending and pending["kind"] == SETUP_FORWARD_KIND)
            setup_control_sha = artifacts.digest_file(manager.root / RECORD) if setup_forward else None
            if setup_forward:
                manager._setup_forward_current(record, pending["id"])
                if (pending["effects"][6]["state"] not in ("intent", "observed")
                        or mode != "V2_WRITABLE"):
                    raise InstallationError("SETUP_FORWARD_LAUNCH_NOT_ISSUED")
            if (record["guard"]["mode"] == "RECOVERY_REQUIRED"
                    or pending and pending["kind"] not in ("start", "transfer", "rollout", SETUP_FORWARD_KIND)
                    or pending and pending["kind"] == "rollout" and pending["stage"] not in (
                        "activation_pending", "rollback_pre_write", "rollback_post_write")):
                raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
            if record["guard"]["mode"] == "WRITE_BLOCKED" and not setup_forward:
                if not pending:
                    raise InstallationError("EXPLICIT_START_OPERATION_REQUIRED")
                # Suppress the fixed legacy restart surfaces, capture identities once.
                for name in ("EMH-Console-Autostart", "EMH-Console-Watchdog"):
                    observation = manager.suppress_task(name)
                    if observation.get("instances") or observation.get("state") in (2, 4):
                        raise InstallationError("LEGACY_WRITER_RETIREMENT_REQUIRED")
                with manager.locked():
                    fresh = manager.read()
                    if fresh != record:
                        raise InstallationError("CONTROL_CHANGED_BEFORE_CHILD_LAUNCH")
                    with manager.store_exclusive(record) as store_lock:
                        if mode == "LEGACY_ACTIVE":
                            from . import candidate_store_maintenance as maintenance
                            path = Path(record["guard"]["production"]["path"])
                            before = maintenance.observe_store(path)
                            payload = maintenance.flatten_bytes(path.read_bytes())
                            operation = {"id": pending["id"], "before": before,
                                "expected_after_sha256": artifacts.digest_bytes(payload),
                                "expected_physical_class": maintenance.PURE_LEGACY}
                            record["guard"]["operation"] = operation
                            committed = True
                            manager.save(record, intent=WriteIntent.V2_CONTROLLER_STORE_FLATTEN_BIND)
                            if manager.read()["guard"]["operation"] != operation:
                                raise InstallationError("DURABLE_OPERATION_BINDING_REQUIRED")
                            maintenance.replace_flattened(path, before=before, payload=payload,
                                operation=operation, retained_lock=store_lock)
                            record["guard"]["operation"] = None
                        record["guard"]["mode"] = mode
                        record["guard"]["revision"] += 1
                        committed = True
                        manager.save(record, intent=WriteIntent.V2_LEGACY_MODE_PUBLISH)
            if record["guard"]["mode"] != mode and not setup_forward:
                raise InstallationError("APPLICATION_WRITE_MODE_CONFLICT")
            incarnation = uuid.uuid4().hex
            argv = child_launch_spec(application, manager.root, incarnation)
            # A same-operation advance may still hold the installation lock.
            # Only the Setup forward composition gains this bounded wait.
            with (manager.locked(deadline=time.monotonic() + 5) if setup_forward
                  else manager.locked()):
                if (manager.read() != record or (setup_forward and
                        artifacts.digest_file(manager.root / RECORD) != setup_control_sha) or not pending
                        or pending["kind"] not in ("start", "transfer", "rollout", SETUP_FORWARD_KIND)
                        or pending["target"] != application
                        or read_lifecycle_record(manager.root / LAUNCH_INTENT) is not None):
                    raise InstallationError("EXACT_LAUNCH_OPERATION_REQUIRED")
                if setup_forward:
                    manager._setup_forward_current(record, pending["id"])
                intent = {"operation_id": pending["id"], "selection_id": application["selection_id"],
                    "application_artifact": application["artifact"], "launch_incarnation": incarnation,
                    "expected_child_spec": argv, "controller_identity": manager._controller_identity,
                    "control_revision": record["guard"]["revision"], "status": "LAUNCH_PENDING"}
                committed = True
                atomic_record(manager.root / LAUNCH_INTENT, intent)
                if read_lifecycle_record(manager.root / LAUNCH_INTENT) != intent:
                    raise InstallationError("DURABLE_LAUNCH_INTENT_REQUIRED")
            launch_checkpoint("CRASH_BEFORE_SPAWN")
            job = windows.ChildJob()
            child = windows.SuspendedApplicationChild(argv, child_environment(application, manager.root),
                                                       _roots(application).install_root, job=job)
            launch_checkpoint("CRASH_AFTER_SPAWN_BEFORE_RUNTIME_RECORD")
            identity = {"version": VERSION, "selection_id": application["selection_id"],
                        "incarnation": incarnation, "process": child.observer.identity()}
            validate_runtime(identity)
            runtime = {"version": VERSION_V2, "controller": manager._controller_identity,
                "application": identity["process"], "incarnation": incarnation,
                "selection_id": application["selection_id"], "control_root": str(manager.root),
                "launch_control_revision": record["guard"]["revision"],
                "controller_artifact": controller["artifact"], "application_artifact": application["artifact"]}
            atomic_record(manager.root / RUNTIME_RECORD, identity)
            atomic_record(manager.root / RUNTIME_RECORD_V2, runtime)
            launch_checkpoint("CRASH_AFTER_RUNTIME_RECORD_BEFORE_RESUME")
            if manager.read() != record:
                raise InstallationError("CONTROL_CHANGED_BEFORE_CHILD_LAUNCH")
            child.resume(identity)
            launch_checkpoint("CRASH_AFTER_RESUME_BEFORE_READY")
            if not _wait(lambda: manager.observe_v2(manager.read(), launch_readiness=True)["status"] == "RUNNING", 30):
                raise InstallationError("CHILD_READINESS_NOT_PROVEN")
            with (manager.locked(deadline=time.monotonic() + 5) if setup_forward
                  else manager.locked()):
                if (manager.read() != record or (setup_forward and
                        artifacts.digest_file(manager.root / RECORD) != setup_control_sha)):
                    raise InstallationError("CONTROL_CHANGED_AT_READINESS")
                if setup_forward:
                    manager._setup_forward_current(record, pending["id"])
                    # Readiness is runtime evidence, not permission to unblock writes.
                    # Only promote_setup_writes may commit this operation.
                    completion_intent = None
                elif pending["kind"] == "rollout":
                    manager._rollout_health(record)
                    record["pending"]["stage"] = "waiting_g3" if mode == "V2_WRITABLE" else "legacy_ready"
                    record["guard"]["revision"] += 1
                    completion_intent = WriteIntent.V2_ROLLOUT_LAUNCH_READY
                else:
                    record["pending"] = None
                    # C4 split: clearing a completed NON-rollout launch is a different
                    # mutation with a different target than publishing rollout readiness, so
                    # the two arms carry different exact intents.  The WRITE_BLOCKED arm of
                    # this non-rollout branch is unreachable (4055 publishes the mode, 4058
                    # requires it to match), so no branch authorizes it: those three evidence
                    # rows stay NEGATIVE_ONLY.
                    completion_intent = WriteIntent.V2_NONROLLOUT_LAUNCH_COMPLETE
                intent["status"] = "LAUNCH_COMPLETE"
                atomic_record(manager.root / LAUNCH_INTENT, intent)
                if completion_intent is not None:
                    manager.save(record, intent=completion_intent)
            native_poll_read = (
                type(manager) is Installation
                and getattr(manager.read, "__func__", None) is Installation.read
            )
            record_path = manager.root / RECORD
            last_poll_sig = None
            last_full_poll_at = 0.0
            while not child.observer.exited(100):
                if (native_poll_read and last_poll_sig is not None
                        and (time.monotonic() - last_full_poll_at) < 10.0):
                    try:
                        raw_poll = record_path.read_bytes()
                        if (len(raw_poll), hashlib.sha256(raw_poll).digest()) == last_poll_sig:
                            continue
                    except OSError:
                        pass
                pre_poll = None
                if native_poll_read:
                    try:
                        pre_poll = record_path.read_bytes()
                    except OSError:
                        pre_poll = None
                fresh = manager.read()
                pending = fresh["pending"]
                if (pending is None and fresh.get("restart_policy") is not None
                        and not fresh["restart_policy"]["enabled"]):
                    return 0  # Retire only this invocation's Job; preserve fence.
                if pending and pending["kind"] != SETUP_FORWARD_KIND and not (pending["kind"] == "rollout" and pending["stage"] in (
                        "waiting_g3", "first_write_admission_open", "first_write_attempt_bound",
                        "first_write_resolved", "legacy_ready")):
                    break
                if native_poll_read and pre_poll is not None:
                    try:
                        post_poll = record_path.read_bytes()
                        if post_poll == pre_poll:
                            last_poll_sig = (len(post_poll), hashlib.sha256(post_poll).digest())
                            last_full_poll_at = time.monotonic()
                        else:
                            last_poll_sig = None
                    except OSError:
                        last_poll_sig = None
            else:
                fresh = manager.read()
                if fresh.get("restart_policy") is not None and fresh["pending"] is None:
                    # Enrol may have occurred while this original rollout
                    # controller was already monitoring its retained child.
                    delegated_restart = True
                    restart.require_policy(fresh, manager.root)
                    from .same_selection_recovery import run as run_restart
                    child.close()
                    child = None
                    job.close()
                    job = None
                    return run_restart(manager, fresh, cause="SAME_SELECTION_PROCESS_EXIT")
                raise InstallationError("UNEXPECTED_CHILD_EXIT_NO_RESTART")
            if pending["id"] != operation_id:
                # The child just observed a separate request while this controller invocation
                # was waiting.  No controller-side write for that request has begun yet.
                operation_id = pending["id"]
                committed = False
            if (pending["kind"] not in ("stop", "uninstall", "transfer")
                    and not (pending["kind"] == "rollout" and pending["stage"] == "containment")):
                raise InstallationError("CONTROLLER_OPERATION_CONFLICT")
            manager._retained_owner(manager._runtime_owner, manager._controller_identity)
            if manager.observe_v2(fresh)["status"] != "RUNNING":
                raise InstallationError("CHILD_OWNERSHIP_NOT_PROVEN")
            # request/resume may still hold the control lock after publishing this
            # exact stop. Wait boundedly for its normal release; never break it.
            manager.block_writes(lock_timeout=5, durable_begin=mark_durable_begin)
            request = {**identity, "operation_id": pending["id"], "request": "GRACEFUL_STOP"}
            validate_stop_request(request)
            atomic_record(_roots(application).runtime_root / "gateway-stop.request", request)
            if not child.observer.exited(30000):
                raise InstallationError("GRACEFUL_STOP_TIMEOUT_ABORT_REQUIRED")
            if manager.observe_v2(manager.read())["status"] != "INSTALLED_STOPPED":
                raise InstallationError("CHILD_EXIT_NOT_CONFIRMED")
            child.close()
            child = None
            job.close()
            job = None
            windows.remove_matching_json(manager.root / RUNTIME_RECORD, lambda value: value == identity)
            windows.remove_matching_json(manager.root / RUNTIME_RECORD_V2, lambda value: value == runtime)
            if not windows.remove_matching_json(manager.root / LAUNCH_INTENT, lambda value: value == intent):
                raise InstallationError("LAUNCH_INTENT_CHANGED")
            if pending["kind"] != "transfer":
                return 0
            with manager.locked():
                fresh = manager.read()
                if fresh["pending"] != pending:
                    raise InstallationError("CONTROL_CHANGED_DURING_RETIREMENT")
                fresh["current"] = copy.deepcopy(pending["target"])
                fresh["pending"]["stage"] = "selected"
                fresh["guard"]["revision"] += 1
                # C4: this is the V2 arm of transfer RESUME -- the controller-side selection
                # step.  It does NOT clear the pending; the non-rollout launch-completion
                # write above performs the completion.
                manager.save(fresh, intent=WriteIntent.V2_TRANSFER_RESUME)
            # Exactly one next child for this explicit operation, never failure restart.
    except Exception as exc:
        if delegated_restart:
            raise  # The new runner owns its narrow failure fence and budget.
        # RECOVERY DOMAIN -- the pre-states this handler may lawfully publish recovery for are the
        # ones the FROZEN 4156 table actually serves.  The recovery intent is not a universal
        # cleanup: each branch carries its own class, mode, pending and operation pins, and a
        # pre-state outside them is refused by the very authorizer the writer calls.  Asking that
        # SAME pure authorizer ONCE, before the write, turns the refusal into a DOMAIN BOUNDARY
        # decided with zero writes, instead of a secondary policy failure raised from inside the
        # handler in place of the failure that actually stopped the controller.
        #
        # The probe grants nothing -- `save()` re-authorizes against the record it re-reads under
        # this same lock -- and it widens nothing: every window the table grants still publishes
        # recovery exactly as before, including the revision-only realization of a record that is
        # ALREADY RECOVERY_REQUIRED (its grant changes no mode at all).  A refusal is the domain
        # boundary; any OTHER exception out of the probe is a defect and is deliberately not hidden.
        #
        # A record that cannot even carry a guard (V1) or is gone has nothing to recover in the V2
        # recovery lifecycle either, so it is outside the domain by the same rule rather than by a
        # second, hand-written policy.
        with ExitStack() as recovery_lock:
            try:
                recovery_lock.enter_context(manager.locked())
            except Exception as lock_error:
                if setup_forward:
                    # A failed recovery observation must not replace the actual
                    # launch/readiness failure; neither error authorizes a write.
                    raise exc from lock_error
                raise
            # The domain question itself must not be able to replace the original failure either.  A
            # pre-state the READER refuses -- or a record that is gone -- is outside the domain for
            # the same reason a pre-state with no branch is: the recovery lifecycle may not act on a
            # record the product cannot lawfully hold, and the original failure then propagates
            # through the `raise` at the end of this handler.
            try:
                failed = manager.read()
            except InstallationError:
                failed = None
            # ... and the PHASE condition: this operation must have begun a durable mutation, or
            # the record must already be in the recovery lifecycle.  A preflight/admission refusal
            # publishes nothing and the original failure propagates through the `raise` below.
            recoverable = (isinstance(failed, dict) and "migration" not in failed
                           and "guard" in failed
                           and (failed["guard"]["mode"] == "RECOVERY_REQUIRED"
                                or committed and (failed["pending"] is None
                                                  or failed["pending"]["id"] == operation_id)))
            if recoverable:
                candidate = copy.deepcopy(failed)
                candidate["guard"]["mode"] = "RECOVERY_REQUIRED"
                candidate["guard"]["revision"] += 1
                try:
                    authorize_control_write(WriteIntent.V2_CONTROL_RECOVERY_REQUIRED,
                                            failed, candidate)
                except InstallationError:
                    recoverable = False
            if recoverable:
                failed["guard"]["mode"] = "RECOVERY_REQUIRED"
                failed["guard"]["revision"] += 1
                manager.save(failed, intent=WriteIntent.V2_CONTROL_RECOVERY_REQUIRED)
                if manager.read() != failed:
                    raise InstallationError("DURABLE_RECOVERY_STATE_NOT_PROVEN") from exc
        if isinstance(exc, InstallationError) and exc.code == "GRACEFUL_STOP_TIMEOUT_ABORT_REQUIRED":
            job.close()
            job = None
            try:
                terminated = child.observer.exited(5000)
            except Exception:
                terminated = False
            outcome = "TERMINATED_BY_ABORT_CLEANUP" if terminated else "STILL_ALIVE_OR_UNKNOWN"
            raise InstallationError("GRACEFUL_STOP_TIMEOUT_" + outcome) from exc
        raise
    finally:
        if job is not None:
            job.close()
        if child is not None:
            child.close()


def run_selected(control_root, selection_id):
    startup_deadline = time.monotonic() + bounded_timeout(
        "EMH_STARTUP_DEADLINE_SECONDS", 60.0, minimum=30.0, maximum=180.0
    )
    def starting():
        if time.monotonic() >= startup_deadline:
            raise InstallationError("STARTUP_DEADLINE_EXCEEDED")
    # Early fence precedes cache effects. The post-owner locked recheck remains.
    root = Path(control_root)
    if not root.is_absolute():
        raise InstallationError("ABSOLUTE_CONTROL_ROOT_REQUIRED")
    with windows.path_guard(root):
        require_no_migration_intent(read_record(root / RECORD))
    starting()
    windows.ensure_cache_context(control_root=control_root)
    starting()
    installation = Installation(control_root)
    starting()
    with windows.path_guard(installation.root):
        require_no_migration_intent(installation.read())
        lock = WriterLock(str(installation.root / "runtime-owner"))
        lock.acquire()
        try:
            # A migration opener holds the installation lock through intent
            # publication.  The post-owner recheck must share that lock or it
            # could observe old V2 between the opener's owner probe and write.
            with installation.locked(deadline=startup_deadline):
                record = require_no_migration_intent(installation.read())
            starting()
            selection = record and record["current"]
            pending = record and record["pending"]
            local_source = _setup_lifecycle_source(record, control_root=installation.root)
            if record and record["version"] == VERSION_V2 and local_source is None:
                controller = record["guard"]["controller"]
                if controller["selection_id"] != selection_id:
                    raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
                installation._runtime_owner = lock
                with windows.ProcessHandle(os.getpid()) as process:
                    installation._controller_identity = process.identity()
                starting()
                return run_controller(installation, record)
            if (not selection or selection["selection_id"] != selection_id
                    or pending and not (pending["kind"] == "transfer"
                                        and pending["stage"] == "selected")
                    and not (local_source is not None and pending["kind"] == "start")):
                raise InstallationError("RUNTIME_NOT_SELECTED_OR_FENCED")
            roots = _roots(selection)
            if windows.path_key(sys.executable) != windows.path_key(roots.install_root / "pythonw.exe"):
                raise InstallationError("PRIVATE_RUNTIME_EXECUTABLE_MISMATCH")
            task = installation.scheduler.observe(selection["task_name"])
            starting()
            if not task or task["identity"] != selection["task_identity"] or not task["enabled"]:
                raise InstallationError("TASK_OWNERSHIP_CONFLICT")
            def own_task_instance():
                starting()
                observed = installation.scheduler.observe(selection["task_name"])
                starting()
                return bool(observed and observed["identity"] == selection["task_identity"]
                    and observed["enabled"] and len(observed["instances"]) == 1
                    and observed["instances"][0]["engine_pid"] == os.getpid())
            if not _wait_before(own_task_instance,
                                min(time.monotonic() + 5, startup_deadline)):
                raise InstallationError("RUNTIME_NOT_OWNED_BY_SELECTED_TASK")
            with windows.path_guard(roots.install_root):
                installation._verify(selection)
                starting()
                installation._verify_stores(selection)
                starting()
                with windows.ProcessHandle(os.getpid()) as process:
                    runtime = {"version": VERSION, "selection_id": selection_id,
                               "incarnation": uuid.uuid4().hex, "process": process.identity()}
                starting()
                atomic_record(installation.root / RUNTIME_RECORD, runtime)
                if time.monotonic() >= startup_deadline:
                    error = InstallationError("INCARNATION_WRITTEN_STARTUP_DEADLINE_EXCEEDED")
                    error.durable_effect = {"incarnation": runtime["incarnation"],
                                            "selection_id": selection_id}
                    raise error
                from .gateway_lifecycle import run
                starting()
                return run(roots=roots, port=selection["port"], storage_layout=selection["layout"],
                           delegation_mode=selection["delegation_mode"],
                           control_root=installation.root,
                           stop_identity={**runtime, "control_root": str(installation.root)},
                           projection_restore=selection["projection_restore"],
                           locator_path=Path(selection["locator_path"]))
        finally:
            lock.release()


def doctor_report(control_root=None, *, include_canonical=True, scheduler=None):
    """Read-only, secret-free operational summary and recommended next action."""
    resolved_root = Path(control_root) if control_root is not None else Path(
        _explicit_control_root() or default_control_root())
    manager = Installation(resolved_root, scheduler=scheduler)
    with windows.path_guard(resolved_root):
        record = manager.read()
    if not record:
        return {
            "schema_version": "EMH_DOCTOR_REPORT_V1",
            "status": "NOT_INSTALLED",
            "overall_status": "ATTENTION_REQUIRED",
            "recommended_next_action": "RUN_INSTALLATION_SETUP",
            "control_root": str(resolved_root),
            "control": None,
            "generation": None,
            "restart_policy": None,
            "canonical": {"checked": False, "reachable": False},
        }
    guard = record.get("guard") or {}
    current = record.get("current") or {}
    pending = record.get("pending")
    upg = record.get("upgrade") or {}
    rp = record.get("restart_policy")
    reloc = record.get("root_relocation")
    with generations.remote_poll_diagnostics():
        gen_status = manager.production_generation_status(record)
    canonical_info = {"checked": False, "reachable": False}
    if include_canonical and current.get("roots"):
        canonical_info["checked"] = True
        canonical_dir = _roots(current).data_root / "canonical-main"
        try:
            from ingestion.projection_restore import restore_mode
            from .canonical import CanonicalSession
            with restore_mode(True), CanonicalSession(str(canonical_dir)) as sess:
                sess.require_current_projection()
                latest_cp = sess.engine.checkpoints.latest
                canonical_info.update(
                    reachable=True,
                    canonical_revision=sess.canonical_revision(),
                    checkpoint_id=(latest_cp["checkpoint_id"] if latest_cp else None),
                    entity_count=sess.engine.state.entity_count(),
                    projection_current=True,
                )
        except Exception as exc:
            canonical_info.update(
                reachable=False,
                error_type=type(exc).__name__,
                error_code=getattr(exc, "code", None),
            )
    rp_summary = {
        "enrolled": rp is not None,
        "enabled": bool(rp.get("enabled")) if rp else False,
        "epoch": rp.get("epoch") if rp else None,
        "used_attempts": rp.get("used_attempts") if rp else None,
        "max_attempts": rp.get("max_attempts") if rp else None,
        "attempt_stage": ((rp.get("attempt") or {}).get("stage") if rp else None),
        "revocation_reason": rp.get("revocation_reason") if rp else None,
    }
    mode = guard.get("mode")
    upg_stage = upg.get("stage") if upg else None
    converged = gen_status.get("status") == "CONVERGED"
    rp_blocked = bool(
        rp and (
            (not rp.get("enabled") and rp.get("revocation_reason") in ("OWNER_REVOKED", "STOP"))
            or (rp.get("enabled") and rp.get("used_attempts", 0) >= rp.get("max_attempts", 0)
                and (rp.get("attempt") or {}).get("stage") == "FAILED")
        )
    )
    if mode == "WRITE_BLOCKED" and rp_blocked and pending is None:
        overall, next_action = "BLOCKED", "RUN_UPGRADE_RESTART_BLOCKED_PLAN"
    elif pending is not None and pending.get("kind") == "upgrade":
        if upg_stage in ("TARGET_BOUND", "TASKS_READY", "READ_READY", "INTERRUPTED"):
            overall, next_action = "ATTENTION_REQUIRED", "RUN_UPGRADE_RESUME"
        elif upg_stage == "ADMISSION_OPEN":
            overall, next_action = "ATTENTION_REQUIRED", "SUBMIT_FIRST_BOUND_RECEIPT"
        elif upg_stage == "ATTEMPT_BOUND":
            overall, next_action = "ATTENTION_REQUIRED", "RUN_UPGRADE_FINALIZE"
        else:
            overall, next_action = "ATTENTION_REQUIRED", "INSPECT_UPGRADE_STATUS"
    elif not converged:
        overall, next_action = "ATTENTION_REQUIRED", "INSPECT_CARRIER_CONVERGENCE"
    elif mode != "V2_WRITABLE":
        overall, next_action = "BLOCKED", "INSPECT_WRITE_MODE"
    elif include_canonical and not canonical_info.get("reachable"):
        overall, next_action = "BLOCKED", "INSPECT_CANONICAL_PROJECTION"
    elif not rp_summary["enrolled"]:
        overall, next_action = "ATTENTION_REQUIRED", "RUN_RESTART_POLICY_ENROL"
    elif not rp_summary["enabled"]:
        overall, next_action = "ATTENTION_REQUIRED", "INSPECT_RESTART_POLICY"
    else:
        overall, next_action = "HEALTHY", "NONE"
    carriers_summary = {}
    for name, info in (gen_status.get("carriers") or {}).items():
        if isinstance(info, dict):
            carriers_summary[name] = {
                k: info[k] for k in ("status", "running", "enabled", "resident_generation", "restart_generation")
                if k in info
            }
    return {
        "schema_version": "EMH_DOCTOR_REPORT_V1",
        "status": overall,
        "overall_status": overall,
        "recommended_next_action": next_action,
        "control_root": str(resolved_root),
        "control": {
            "version": record.get("version"),
            "revision": guard.get("revision"),
            "release_order": current.get("release_order"),
            "release_floor": record.get("release_floor"),
            "selection_id": current.get("selection_id"),
            "write_mode": mode,
            "pending": ({"id": pending.get("id"), "kind": pending.get("kind"), "stage": pending.get("stage")}
                        if isinstance(pending, dict) else None),
            "upgrade_stage": upg_stage,
            "relocation": ({"active": reloc.get("state") == "ACTIVE", "role": reloc.get("role"),
                            "state": reloc.get("state"), "operation_id": reloc.get("operation_id")}
                           if isinstance(reloc, dict) else None),
        },
        "generation": {
            "status": gen_status.get("status"),
            "generation_id": (guard.get("generation") or {}).get("generation_id"),
            "reason_code": gen_status.get("reason_code"),
            "carriers": carriers_summary,
            "remote_tunnel": gen_status.get("remote_tunnel") or generations.remote_tunnel_report(
                "UNKNOWN", "TUNNEL_OBSERVATION_UNAVAILABLE"),
            "observation_errors": gen_status.get("observation_errors", []),
        },
        "restart_policy": rp_summary,
        "canonical": canonical_info,
    }


def _record_run_failure(args, exc, result):
    from .native_startup_diagnostics import record
    record(args, exc, result)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="emh-installation")
    parser.add_argument("action", choices=("status", "plan", "plan-transfer", "select", "resume", "abort", "start", "stop", "uninstall", "run", "recognize-legacy",
        "materialize-reviewed-artifact", "prepare-v2-rollout", "continue-v2-rollout", "finalize-rollout", "migrate-v3-state", "recover-v3-migration",
        "launch-rollout-handoff", "no-effect-rollout-handoff",
        "launch-rollout-handoff-preflight", "no-effect-rollout-handoff-preflight",
        "launch-selected-artifact-recovery", "recovery-plan", "recovery-approve",
        "recovery-execute", "recovery-resume", "recovery-status",
        "initialize-setup-writes", "initialize-console-credential",
        "promote-setup-writes", "prepare-setup-full",
        "advance-setup-full", "setup-full-status",
        "upgrade-plan", "upgrade-preflight", "upgrade-apply", "upgrade-resume", "upgrade-status", "upgrade-finalize", "upgrade-verify",
        "upgrade-successor-plan", "upgrade-successor-preflight", "upgrade-successor-apply", "upgrade-successor-resume", "upgrade-successor-status",
        "upgrade-unbound-plan", "upgrade-unbound-preflight", "upgrade-unbound-apply", "upgrade-unbound-resume", "upgrade-unbound-status",
        "upgrade-read-ready-plan", "upgrade-read-ready-preflight", "upgrade-read-ready-apply", "upgrade-read-ready-resume", "upgrade-read-ready-status",
        "upgrade-restart-blocked-plan", "upgrade-restart-blocked-preflight", "upgrade-restart-blocked-apply", "upgrade-restart-blocked-resume", "upgrade-restart-blocked-status",
        "owner-policy-init", "owner-task-approve", "owner-task-continue", "owner-task-inspect", "owner-task-revoke", "owner-task-forward",
        "restart-policy-status", "restart-policy-enrol", "restart-policy-revoke",
        "artifact-gc",
        "doctor"))
    parser.add_argument("--skip-canonical", action="store_true",
                        help="Skip read-only CanonicalSession verification in doctor")
    parser.add_argument("--execute", action="store_true",
                        help="Execute destructive cleanup for artifact-gc (default is dry-run)")
    parser.add_argument("--keep-extra", type=int, default=0,
                        help="Keep N newest unreferenced artifacts in artifact-gc")
    parser.add_argument("--project-id")
    parser.add_argument("--host-contract", help="Existing FULL host contract JSON; live proof still required")
    parser.add_argument("--setup-tunnel-plan", help="Public tunnel references and dependency identities; no secret values")
    parser.add_argument("--control-root", default=None)
    parser.add_argument("--selection-id")
    parser.add_argument("--operation-id", help="Expected existing operation; never creates migration authority")
    parser.add_argument("--execution-card", help="External identity binding JSON; never a self-approval flag")
    parser.add_argument("--card-sha256", help="Source-launch pinned exact card bytes")
    parser.add_argument("--recovery-action", choices=("recovery-plan", "recovery-approve",
        "recovery-execute", "recovery-resume", "recovery-status"))
    parser.add_argument("--plan-file", help="Exact canonical plan bytes; operational input only")
    parser.add_argument("--candidate-id", help="Existing HIGH Decision Candidate to verify")
    parser.add_argument("--audit-receipt-id", help="Existing canonical engineering audit to verify")
    parser.add_argument("--phase", choices=("suppress-writers", "recover-cold", "recover-control", "migrate-controller-task",
        "activate", "admit-first-write", "contain", "rollback", "rollback-prepare"))
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--expected-control-sha256")
    parser.add_argument("--request-fingerprint")
    parser.add_argument("--expected-current", help="Optional proposed source fingerprint; compare only, never authorization")
    parser.add_argument("--archive")
    parser.add_argument("--archive-sha256")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--replaces")
    parser.add_argument("--release-order", type=int)
    parser.add_argument("--layout", choices=("legacy", "split_setup"))
    parser.add_argument("--data-root")
    parser.add_argument("--run-root")
    parser.add_argument("--config-root")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--projection-restore", action="store_true")
    parser.add_argument("--legacy-maintenance-approval", help="Explicit observed-owner and authorization_ref JSON; never graceful")
    parser.add_argument("--owner-mode", choices=("PERSONAL_LOCAL", "ENTERPRISE"))
    parser.add_argument("--owner-task-id")
    parser.add_argument("--owner-effect", action="append", choices=("RESERVE_SOURCE", "BIND_TARGET"))
    parser.add_argument("--owner-phase", choices=("RESERVE_SOURCE", "BIND_TARGET"), default="RESERVE_SOURCE")
    parser.add_argument("--first-use-seconds", type=int, default=3600)
    parser.add_argument("--allow-no-effect-forward", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.action == "doctor":
            result = doctor_report(
                control_root=args.control_root,
                include_canonical=not args.skip_canonical,
            )
            print(json.dumps(result, ensure_ascii=True))
            return 0 if result["overall_status"] == "HEALTHY" else 2
        if args.action == "artifact-gc":
            result = Installation(args.control_root, scheduler=object()).prune_unreferenced_artifacts(
                execute=bool(args.execute),
                keep_latest_extra=int(args.keep_extra),
            )
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action.startswith("owner-"):
            from . import normal_owner_authority as personal
            if args.action != "owner-policy-init" and args.owner_mode is not None:
                raise InstallationError("OWNER_MODE_IS_INSTALLATION_POLICY")
            result = personal.cli(args)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action == "run":
            run_selected(args.control_root, args.selection_id)
            return 0
        if args.control_root is not None and args.action in ("start", "stop", "resume", "plan", "status"):
            probe = Installation(args.control_root, scheduler=object())
            record = probe.read()
            if _setup_lifecycle_source(record, control_root=probe.root) is not None:
                windows.ensure_cache_context(control_root=probe.root)
        installation = (Installation(args.control_root, scheduler=object())
                        if args.action == "initialize-setup-writes" else Installation(args.control_root))
        if args.action == "initialize-setup-writes":
            result = installation.initialize_setup_writes(project_id=args.project_id,
                operation_id=args.operation_id, expected_control_sha256=args.expected_control_sha256)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.action == "initialize-console-credential":
            from . import console_credential_authority as console_cred
            if not args.execution_card:
                raise InstallationError("CONSOLE_FIRST_ENABLE_CARD_REQUIRED")
            if not args.card_sha256:
                return console_cred.launch(installation, args.execution_card)
            result = console_cred.child_action(
                installation, args.execution_card, args.card_sha256)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action == "promote-setup-writes":
            result = installation.promote_setup_writes(
                host_contract=(json.loads(Path(args.host_contract).read_text(encoding="utf-8"))
                               if args.host_contract else None), operation_id=args.operation_id,
                expected_revision=args.expected_revision,
                expected_control_sha256=args.expected_control_sha256)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.action in ("prepare-setup-full", "advance-setup-full", "setup-full-status"):
            if args.action == "setup-full-status":
                result = installation.setup_full_status(operation_id=args.operation_id)
            elif args.action == "prepare-setup-full":
                if not args.setup_tunnel_plan:
                    raise InstallationError("TUNNEL_GENERATION_CONTRACT_INVALID")
                result = installation.prepare_setup_full(operation_id=args.operation_id,
                    expected_revision=args.expected_revision,
                    expected_control_sha256=args.expected_control_sha256,
                    tunnel=json.loads(Path(args.setup_tunnel_plan).read_text(encoding="utf-8")))
            else:
                result = installation.advance_setup_full(operation_id=args.operation_id,
                    expected_revision=args.expected_revision,
                    expected_control_sha256=args.expected_control_sha256)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        if args.action.startswith("upgrade-"):
            if not args.execution_card:
                raise InstallationError("UPGRADE_CARD_REQUIRED")
            if not args.card_sha256:
                return upgrade.launch(installation, args.execution_card, args.action)
            result = upgrade.child_action(installation, args.execution_card, args.card_sha256, args.action)
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action in ("launch-rollout-handoff", "launch-rollout-handoff-preflight"):
            if not args.execution_card:
                raise InstallationError("HANDOFF_CARD_REQUIRED")
            return handoff.launch(installation, args.execution_card,
                                  preflight=args.action.endswith("-preflight"))
        if args.action in ("no-effect-rollout-handoff", "no-effect-rollout-handoff-preflight"):
            if not args.execution_card or not artifacts.valid_digest(args.card_sha256):
                raise InstallationError("HANDOFF_CARD_REQUIRED")
            result = handoff.child_action(installation, args.execution_card, args.card_sha256,
                                         preflight=args.action.endswith("-preflight"))
            print(json.dumps(result, ensure_ascii=True))
            return 0
        if args.action == "launch-selected-artifact-recovery":
            if not args.execution_card or not args.recovery_action:
                raise InstallationError("RECOVERY_LAUNCH_BINDING_REQUIRED")
            return recovery.launch_from_source(
                installation, args.execution_card, args.recovery_action,
                plan_file=args.plan_file, candidate_id=args.candidate_id,
                operation_id=args.operation_id, audit_receipt_id=args.audit_receipt_id)
        if args.action in ("recovery-plan", "recovery-approve", "recovery-execute",
                           "recovery-resume", "recovery-status"):
            if not args.execution_card or not args.card_sha256:
                raise InstallationError("RECOVERY_CARRIER_CARD_REQUIRED")
            result = recovery.child_action(
                installation, args.execution_card, args.card_sha256, args.action,
                plan_file=args.plan_file, candidate_id=args.candidate_id,
                operation_id=args.operation_id, audit_receipt_id=args.audit_receipt_id)
            if isinstance(result, bytes):
                sys.stdout.buffer.write(result)
                return 0
            print(json.dumps(result, ensure_ascii=True))
            return 0 if result["status"] != "BLOCKED" else 2
        if args.action.startswith("restart-policy-"):
            result = restart.configure(installation, args.action.removeprefix("restart-policy-"),
                args.expected_control_sha256)
        elif args.action == "materialize-reviewed-artifact":
            result = installation.materialize_reviewed_artifact(archive=args.archive,
                archive_sha256=args.archive_sha256, manifest_sha256=args.manifest_sha256,
                operation_id=args.operation_id, execution_card=read_record(args.execution_card))
        elif args.action == "prepare-v2-rollout":
            bindings = read_record(args.execution_card)
            if not isinstance(bindings, dict) or "operation_id" in bindings:
                raise InstallationError("ROLLOUT_BINDINGS_INVALID")
            result = installation.prepare_v2_rollout(operation_id=args.operation_id, **bindings)
        elif args.action == "finalize-rollout":
            if args.expected_revision is None or not artifacts.valid_digest(args.expected_control_sha256):
                raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
            result = installation.finalize_rollout(operation_id=args.operation_id,
                expected_revision=args.expected_revision, expected_control_sha256=args.expected_control_sha256)
        elif args.action == "continue-v2-rollout":
            if args.expected_revision is None or not artifacts.valid_digest(args.expected_control_sha256):
                raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
            result = installation.continue_v2_rollout(operation_id=args.operation_id, phase=args.phase,
                expected_revision=args.expected_revision, expected_control_sha256=args.expected_control_sha256,
                request_fingerprint=args.request_fingerprint)
        elif args.action == "migrate-v3-state":
            if not artifacts.valid_digest(args.expected_control_sha256):
                raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
            result = installation.migrate_v3_state(
                expected_control_sha256=args.expected_control_sha256,
                operation_id=args.operation_id)
        elif args.action == "recover-v3-migration":
            if not artifacts.valid_digest(args.expected_control_sha256):
                raise InstallationError("EXACT_CONTROL_BINDING_REQUIRED")
            result = installation.recover_v3_migration(
                expected_operation_id=args.operation_id,
                expected_control_sha256=args.expected_control_sha256)
        elif args.action in ("select", "plan-transfer"):
            if args.operation_id or args.selection_id:
                raise InstallationError('PROPOSED_AND_EXISTING_OPERATION_INPUT_CONFLICT')
            entry = installation.select if args.action == 'select' else installation.plan_transfer
            result = entry(archive=args.archive, archive_sha256=args.archive_sha256,
                manifest_sha256=args.manifest_sha256, replaces=args.replaces,
                release_order=args.release_order, layout=args.layout, data_root=args.data_root,
                run_root=args.run_root, config_root=args.config_root, port=args.port,
                projection_restore=args.projection_restore,
                expected_current=args.expected_current,
                legacy_maintenance=(read_record(args.legacy_maintenance_approval)
                    if args.legacy_maintenance_approval else None))
        elif args.action == "recognize-legacy":
            result = {"status": "LEGACY_OWNER_OBSERVED_NOT_AUTHORIZED",
                "observed_owner": installation.recognize_legacy(task_name=TASK,
                    data_root=args.data_root, port=args.port)}
        elif args.action in ("start", "stop", "uninstall"):
            result = installation.request(args.action)
        elif args.action == "resume":
            result = installation.resume(expected_operation_id=args.operation_id)
        elif args.action == 'plan':
            if any(value is not None for value in (args.archive, args.archive_sha256,
                    args.manifest_sha256, args.replaces, args.release_order, args.expected_current)):
                raise InstallationError('USE_PLAN_TRANSFER_FOR_PROPOSED_TARGET')
            result = installation.plan(expected_operation_id=args.operation_id)
        else:
            actions = {"status": installation.status, "abort": installation.abort}
            if args.action not in actions:
                raise InstallationError("INSTALLATION_ACTION_INVALID")
            result = actions[args.action]()
        print(json.dumps(result, ensure_ascii=True))
        return 0 if result["status"] not in ("OWNERSHIP_CONFLICT", "BLOCKED") else 2
    except (InstallationError, recovery.RecoveryContractError,
            artifacts.ArtifactVerificationError,
            windows.WindowsInstallationError) as exc:
        result = {"status": "BLOCKED", "reason_code": exc.code}
        if getattr(exc, "management_diagnostics", None) is not None:
            result["management_diagnostics"] = exc.management_diagnostics
        if getattr(exc, "durable_effect", None) is not None:
            result["durable_effect"] = exc.durable_effect
        if getattr(exc, "security_side_effect", None):
            result.update(activation_allowed=False, security_side_effect=exc.security_side_effect,
                          automatic_restore_descriptor=False)
        if not args.action.startswith("owner-"):
            _record_run_failure(args, exc, result)
        print(json.dumps(result))
        return 2
    except Exception as exc:
        result = {"status": "BLOCKED", "reason_code": "PLATFORM_OR_IO_FAILURE",
                  "error_type": type(exc).__name__}
        if getattr(exc, "management_diagnostics", None) is not None:
            result["management_diagnostics"] = exc.management_diagnostics
        if not args.action.startswith("owner-"):
            _record_run_failure(args, exc, result)
        print(json.dumps(result))
        return 2


if __name__ == "__main__":
    # The Scheduler invokes this module with -m. Cross-module lifecycle helpers
    # import console_runtime.installation; execute that same module's main so
    # WriteIntent, private capabilities and ContextVars have one identity.
    from .installation import main as package_main
    raise SystemExit(package_main())
