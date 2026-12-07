"""Best-effort bounded diagnostics after the supported run entry initializes.

Not an authority source. No arbitrary message, argument, environment or local
value is serialized. Failure (including a full directory) preserves run exit.
"""
import json
import os
import re
import sys
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path

SLOTS = 32
MAX_BYTES = 8192
# Closed public reason vocabulary. Unknown product codes are intentionally not
# copied: even an uppercase exception string can contain a secret.
CODES = frozenset((
    "RUNTIME_NOT_SELECTED_OR_FENCED", "RESTART_CONTROLLER_IDENTITY_INVALID",
    "EXACT_RETAINED_RUNTIME_OWNER_REQUIRED", "CONTROLLER_IDENTITY_CHANGED",
    "UPGRADE_EXPLICIT_RESUME_REQUIRED", "UPGRADE_READINESS_TIMEOUT",
    "UPGRADE_RUNTIME_NOT_READY", "UPGRADE_CHILD_EXIT_EXPLICIT_RESUME_REQUIRED",
    "UPGRADE_RESIDUE_CHANGED", "RESTART_UNKNOWN_LISTENER", "RESTART_PID_REUSED",
    "RESTART_RESIDUE_IDENTITY_INVALID", "RESTART_CHILD_STILL_ALIVE",
    "RESTART_OLD_CONTROLLER_ALIVE", "CONTROL_RECORD_INVALID",
    "CONTROL_DIGEST_CONFLICT", "RESTART_POLICY_ABSENT", "PLATFORM_OR_IO_FAILURE",
    "RUNTIME_OWNER_ACTIVE", "CONTROLLER_EXECUTABLE_MISMATCH",
    "CONTROLLER_TASK_IDENTITY_INVALID", "RUNTIME_TASK_IDENTITY_INVALID",
    "CONTROL_RECORD_LOCKED", "CONTROL_RECORD_BUSY",
    "WRITE_INTENT_UNKNOWN", "UNKNOWN_RESIDUE", "RESTART_GENERATION_NOT_READY",
))
FILES = frozenset(("installation.py", "committed_upgrade.py", "upgrade_successor.py",
    "windows_installation.py", "same_selection_recovery.py", "restart_policy.py",
    "artifact_verification.py", "writer_lock.py", "generation_convergence.py"))
TYPES = frozenset(("InstallationError", "WindowsInstallationError", "RecoveryContractError",
    "ArtifactVerificationError", "RuntimeError", "OSError", "ValueError", "TypeError",
    "AttributeError", "WriterAlreadyActiveError", "PermissionError", "FileNotFoundError"))


def binding(args):
    """Only a valid selected installation and its actual private run interpreter.

    A wrong selection argument may be the failure under diagnosis. The trusted
    selection and operation come from the protected record, never that argument.
    Scheduler publication may itself be failing, so its identity is optional.
    """
    from . import installation as i
    root = Path(args.control_root) if args.control_root else i.default_control_root()
    with i.windows.path_guard(root):
        record = i.read_record(root / i.RECORD)
        i.validate_control_record_structure(record)
        if record["owner_sid"] != i.windows.current_sid():
            return None
        selection = (record.get("guard") or {}).get("controller") or record["current"]
        if (not selection or Path(selection["roots"]["install_root"]).resolve()
                != root.resolve() / "artifacts" / selection["artifact"]["archive_sha256"]
                or i.windows.path_key(sys.executable) != i.windows.path_key(
                    Path(selection["roots"]["install_root"]) / "pythonw.exe")):
            return None
        with i.windows.ProcessHandle(os.getpid()) as handle:
            identity = handle.identity()
        if identity["owner_sid"] != record["owner_sid"]:
            return None
        context = {"creation_time": str(identity["creation_time"]),
            "selection_id": selection["selection_id"],
            "task_identity": selection["task_identity"], "task_instance": "UNKNOWN",
            "operation_id": (record.get("pending") or {}).get("id", "UNKNOWN"),
            "control_revision": (record.get("guard") or {}).get("revision"),
            "run_id": uuid.uuid4().hex}
        try:
            task = i.windows.Scheduler().observe(selection["task_name"])
            matches = [x for x in (task or {}).get("instances", []) if x["engine_pid"] == os.getpid()]
            if task and task["identity"] == selection["task_identity"] and len(matches) == 1:
                guid = matches[0]["guid"]
                if isinstance(guid, str) and re.fullmatch(r"\{?[0-9a-fA-F-]{36}\}?", guid):
                    context["task_instance"] = guid
        except Exception:
            pass
        return root / "runtime-owner", context


def _restart_failure(exc):
    """Project the rejected observation without copying any unrecognized value."""
    def mapping(value):
        return value if type(value) is dict else {}

    def public(value, names):
        return value if type(value) is str and value in names else "UNKNOWN"

    intent = public(getattr(exc, "restart_intent", None),
                    ("V2_RESTART_ACCEPT", "V2_RESTART_STABLE_RESET"))
    if intent == "UNKNOWN":
        return {}
    status = mapping(getattr(exc, "generation_status", None))
    carriers = mapping(status.get("carriers"))
    failed = {}
    for role in ("gateway", "console", "tunnel", "local_cli"):
        carrier = mapping(carriers.get(role))
        checks = mapping(carrier.get("checks"))
        names = [key for key in ("successor_present", "task_name", "task_identity", "restart_generation",
                 "resident_generation", "enabled", "running", "restart_contract", "external_dependencies",
                 "selected_generation", "entrypoint", "interpreter", "request_bound_write_policy", "write_policy")
                 if checks.get(key) is False]
        if carrier.get("retirement_proven") is False:
            names.append("retirement_proven")
        if names:
            failed[role] = names
    remote = mapping(status.get("remote_tunnel"))
    return {"restart_generation": {
        "intent": intent, "failed_checks": failed,
        "legacy_lifecycle_disabled": (status["legacy_lifecycle_disabled"]
                                      if type(status.get("legacy_lifecycle_disabled")) is bool else None),
        "reason": public(status.get("reason_code"), ("CROSS_CARRIER_GENERATION_NOT_CONVERGED",
                         "LOCAL_CORE_NOT_READY", "PRODUCTION_GENERATION_CONTRACT_MISSING")),
        "tunnel_state": public(remote.get("state"), ("SELECTED_RUNTIME", "CONFLICT", "OFFLINE", "NOT_ENABLED")),
        "tunnel_reason": public(remote.get("reason_code"), (
            "SELECTED_TUNNEL_PROCESS_MATCH", "TUNNEL_PROCESS_SET_CONFLICT", "TUNNEL_LIVE_PROOF_CONFLICT",
            "TUNNEL_WRAPPER_BINDING_CONFLICT", "TUNNEL_RESIDUE_PRESENT", "TUNNEL_OBSERVATION_UNAVAILABLE",
            "TUNNEL_OBSERVATION_CHANGED", "TUNNEL_INVENTORY_COVERAGE_UNKNOWN", "TUNNEL_TASK_IDENTITY_UNPROVEN",
            "TUNNEL_SCHEDULER_STATE_UNKNOWN", "TUNNEL_TRANSITION_OR_STATE_UNKNOWN", "TUNNEL_STOPPED_CONFIRMED",
            "PRODUCTION_TUNNEL_OBSERVATION_CHANGED"))}}


def exception_fact(exc):
    frames = traceback.extract_tb(exc.__traceback__)[-12:]
    native = {key: getattr(exc, key) for key in ("errno", "winerror", "hresult")
              if type(getattr(exc, key, None)) is int and -(2 ** 31) <= getattr(exc, key) < 2 ** 32}
    return {"error_type": type(exc).__name__ if type(exc).__name__ in TYPES else "Exception",
        **(_restart_failure(exc) if getattr(exc, "code", None) == "RESTART_GENERATION_NOT_READY" else {}),
        "reason_code": getattr(exc, "code", None) if getattr(exc, "code", None) in CODES else "UNKNOWN",
        "native_error": native,
        "frames": [{"file": Path(f.filename).name if Path(f.filename).name in FILES else "EXTERNAL",
                    "line": f.lineno} for f in frames]}


def record(args, exc, result):
    if args.action != "run":
        return
    try:
        from . import installation as i
        bound = binding(args)
        if bound is None:
            return
        directory, context = bound
        event = {"schema": "EMH_NATIVE_RUN_FAILURE_V2", "occurred_at": datetime.now(timezone.utc).isoformat(),
            "pid": os.getpid(), **context, **exception_fact(exc),
            "reason_code": result.get("reason_code") if result.get("reason_code") in CODES else "UNCLASSIFIED",
            "cleanup_outcome": "UNKNOWN", "prior_exception": None}
        previous = exc.__cause__ or exc.__context__
        if previous is not None and previous is not exc:
            event["prior_exception"] = exception_fact(previous)
        raw = (json.dumps(event, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
        if len(raw) > MAX_BYTES:
            return
        # Exclusive creation makes the count bound hold across racing failures.
        # Fixed slots are never overwritten, followed or removed by the logger.
        with i.windows.path_guard(directory):
            for slot in range(SLOTS):
                path = directory / ("startup-failure-v2-%02d.json" % slot)
                try:
                    with path.open("xb") as handle:
                        handle.write(raw)
                    return
                except FileExistsError:
                    continue
    except Exception:
        pass
