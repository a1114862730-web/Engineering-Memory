"""Fail-closed authorization check for migration-marked batch manifests.

The check only interprets an authorization record.  It does not approve,
ingest, create a Candidate, or grant Canonical authority.
"""
import json
from pathlib import Path


INTAKE_NOT_AUTHORIZED = "INTAKE_NOT_AUTHORIZED"
INTAKE_AUTHORIZED = "INTAKE_AUTHORIZED"
NOT_APPLICABLE = "NOT_APPLICABLE"
_MIGRATION_MARKERS = frozenset({
    "INTAKE_AUTHORIZATION",
    "authorization_record_version",
    "migration_manifest_version",
    "authorized_material_scope",
    "workflow_state",
})


def _decision(status, reason_code, **details):
    value = {"status": status, "reason_code": reason_code}
    value.update(details)
    return value


def check_manifest_intake_authorization(manifest_path):
    """Check embedded INTAKE_AUTHORIZATION before a migration-marked batch.

    Ordinary material manifests remain on the existing bounded batch path.
    Migration-marked manifests fail closed unless the authorization is in the
    exact INTAKE_ALLOWED state and binds a non-empty material scope and stop.
    """
    try:
        data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _decision(NOT_APPLICABLE, "MANIFEST_VALIDATION_DEFERRED")

    if not isinstance(data, dict) or not (_MIGRATION_MARKERS & set(data)):
        return _decision(NOT_APPLICABLE, "ORDINARY_MATERIAL_MANIFEST")

    authorization = data.get("INTAKE_AUTHORIZATION")
    if not isinstance(authorization, dict):
        return _decision(INTAKE_NOT_AUTHORIZED, "INTAKE_AUTHORIZATION_REQUIRED")

    missing = [field for field in ("workflow_state", "material_scope", "stop_at")
               if field not in authorization]
    if missing:
        return _decision(
            INTAKE_NOT_AUTHORIZED,
            "INTAKE_AUTHORIZATION_FIELDS_REQUIRED",
            missing_fields=missing,
        )

    if authorization["workflow_state"] != "INTAKE_ALLOWED":
        return _decision(
            INTAKE_NOT_AUTHORIZED,
            "INTAKE_WORKFLOW_STATE_NOT_ALLOWED",
            workflow_state=authorization["workflow_state"],
        )

    material_scope = authorization["material_scope"]
    if not isinstance(material_scope, dict):
        return _decision(INTAKE_NOT_AUTHORIZED, "MATERIAL_SCOPE_INVALID")
    material_ids = material_scope.get("material_ids")
    if (not isinstance(material_ids, list) or not material_ids
            or any(not isinstance(item, str) or not item.strip()
                   for item in material_ids)
            or len(set(material_ids)) != len(material_ids)):
        return _decision(INTAKE_NOT_AUTHORIZED, "MATERIAL_SCOPE_INVALID")

    stop_at = authorization["stop_at"]
    if not isinstance(stop_at, str) or not stop_at.strip():
        return _decision(INTAKE_NOT_AUTHORIZED, "STOP_AT_INVALID")

    items = data.get("items")
    if isinstance(items, list):
        requested_ids = [item.get("material_id") if isinstance(item, dict) else None
                         for item in items]
        if (any(not isinstance(item, str) or not item.strip()
                for item in requested_ids)
                or set(requested_ids) != set(material_ids)):
            return _decision(INTAKE_NOT_AUTHORIZED, "MATERIAL_SCOPE_MISMATCH")

    return _decision(
        INTAKE_AUTHORIZED,
        "INTAKE_AUTHORIZATION_VALID",
        workflow_state="INTAKE_ALLOWED",
        material_scope={"material_ids": list(material_ids)},
        stop_at=stop_at.strip(),
    )
