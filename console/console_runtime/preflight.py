"""Side-effect-free Zero-to-Ready foundation preflight."""
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3

from .distribution import DistributionMode, is_within

SCHEMA_VERSION = "EMH_PREFLIGHT_CONTRACT_V1"
STATUSES = ("BLOCKED", "DEGRADED", "SATISFIED", "ERROR")
PROFILES = ("CORE_ONLY", "LOCAL_CONSOLE", "GATEWAY_ONLY", "REMOTE_TUNNEL")


def _requirement(identifier, owner, status, blocks, verification, target_profile):
    return {
        "id": identifier,
        "owner": owner,
        "status": status,
        "blocks": list(blocks),
        "blocking": target_profile in blocks,
        "verification": verification,
    }


def _sqlite_read_only_probe(database):
    if not database.is_file():
        return "DEGRADED", "projection_not_present"
    uri = "%s?mode=ro&immutable=1" % database.resolve().as_uri()
    try:
        connection = sqlite3.connect(uri, uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        return "ERROR", type(exc).__name__
    return "SATISFIED", "sqlite_uri_mode_ro_immutable"


def evaluate_preflight(*, roots, mode, deployment_profile,
                       requested_integrations=(), interpreter=None,
                       emh_version="UNKNOWN"):
    """Inspect an explicit target without creating or modifying any path."""
    mode = DistributionMode(mode)
    profile = str(deployment_profile).upper()
    if profile not in PROFILES:
        raise ValueError("unsupported deployment profile: %s" % profile)
    requested = sorted(set(str(item) for item in requested_integrations))
    requirements = []

    install_ok = roots.install_root.is_dir()
    requirements.append(_requirement(
        "INSTALL_ROOT_PRESENT", "EMH",
        "SATISFIED" if install_ok else "BLOCKED", PROFILES,
        "filesystem_directory_presence", profile))

    schema_dir = roots.resource_root / "schema" / "v0.1"
    schema_ok = schema_dir.is_dir()
    requirements.append(_requirement(
        "CANONICAL_SCHEMA_RESOURCE_PRESENT", "EMH",
        "SATISFIED" if schema_ok else "BLOCKED", PROFILES,
        "resource_root/schema/v0.1 directory presence", profile))

    data_status = "SATISFIED" if roots.data_root.is_dir() else "DEGRADED"
    requirements.append(_requirement(
        "DATA_ROOT_AVAILABLE", "USER", data_status, (),
        "presence_only_no_create", profile))
    runtime_status = "SATISFIED" if roots.runtime_root.is_dir() else "DEGRADED"
    requirements.append(_requirement(
        "RUNTIME_ROOT_AVAILABLE", "USER", runtime_status, (),
        "presence_only_no_create", profile))

    if mode is DistributionMode.RELEASE:
        interpreter_ok = bool(interpreter) and Path(interpreter).is_file() \
            and is_within(interpreter, roots.install_root)
        requirements.append(_requirement(
            "PRIVATE_INTERPRETER_IDENTITY", "EMH",
            "SATISFIED" if interpreter_ok else "BLOCKED", PROFILES,
            "explicit_path_inside_install_root", profile))

    projection = roots.data_root / "canonical-main" / "canonical_projection.sqlite3"
    sqlite_status, sqlite_verification = _sqlite_read_only_probe(projection)
    requirements.append(_requirement(
        "SQLITE_PROJECTION_READ_ONLY", "EMH", sqlite_status, (),
        sqlite_verification, profile))

    requirements.append(_requirement(
        "LEGACY_GATEWAY_ONLY_TUNNEL_KEY_COUPLING", "EXTERNAL_PLATFORM",
        "DEGRADED", ("GATEWAY_ONLY",),
        "existing installer checks RuntimeKeyFile before GatewayOnly branch",
        profile))

    if any(item["status"] == "ERROR" for item in requirements):
        status = "ERROR"
    elif any(item["status"] != "SATISFIED" and item["blocking"]
             for item in requirements):
        status = "BLOCKED"
    elif any(item["status"] != "SATISFIED" for item in requirements):
        status = "DEGRADED"
    else:
        status = "SATISFIED"

    decision = {
        "schema_version": SCHEMA_VERSION,
        "distribution": {"mode": mode.value, "emh_version": emh_version},
        "target": {"deployment_profile": profile,
                   "requested_integrations": requested},
        "host_environment": {"os": platform.system().upper(),
                             "arch": platform.machine().upper()},
        "roots": roots.as_dict(),
        "preflight": {
            "status": status,
            "summary": "%d requirements evaluated without mutation" % len(requirements),
            "requirements": requirements,
        },
        "warnings": (["GATEWAY_ONLY_EXISTING_TUNNEL_KEY_COUPLING"]
                     if profile == "GATEWAY_ONLY" else []),
        "unavailable_fields": (["SQLITE_PROJECTION"]
                               if sqlite_status == "DEGRADED" else []),
    }
    encoded = json.dumps(decision, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    decision["evaluation_id"] = "PREFLIGHT-" + hashlib.sha256(encoded).hexdigest()[:24].upper()
    return decision
