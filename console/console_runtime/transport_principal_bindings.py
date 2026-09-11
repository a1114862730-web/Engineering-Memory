"""Owner-managed external transport-principal to existing Actor bindings."""
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import time
from tempfile import NamedTemporaryFile
from threading import Lock

from runtime.ids import ulid
from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .actor_registry import ActorRegistry, ENABLED, normalize_actor_id
from .candidate_store import now_iso
from .paths import run_dir
from .transport_auth import (REMOTE_OAUTH, VerifiedTransportPrincipal,
                             normalize_external_issuer)


BINDING_STORE_VERSION = "EMH_TRANSPORT_PRINCIPAL_BINDINGS_V1"
BINDING_FILENAME = "transport-principal-bindings.json"
BINDING_ENABLED = "ENABLED"
BINDING_DISABLED = "DISABLED"
_LOCK_TIMEOUT_SECONDS = 10.0
_BINDING_ID = re.compile(r"^TPB-[A-Z0-9]{26}$")
_FIELDS = frozenset((
    "binding_id", "transport_profile_id", "normalized_issuer", "subject",
    "client_id_or_azp", "actor_id", "status", "created_at", "updated_at",
))


class TransportPrincipalBindingError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _bounded(value, field):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > 512 or any(ord(char) < 32 for char in value)):
        raise TransportPrincipalBindingError(
            "INVALID_TRANSPORT_BINDING", "%s is invalid" % field)
    return value


def _profile(value):
    if value != REMOTE_OAUTH:
        raise TransportPrincipalBindingError(
            "INVALID_TRANSPORT_BINDING", "transport profile is invalid")
    return value


def _key(profile_id, issuer, subject, client_id):
    return (_profile(profile_id), normalize_external_issuer(issuer),
            _bounded(subject, "subject"), _bounded(client_id, "client identity"))


def _validate_record(value):
    if not isinstance(value, dict) or set(value) != _FIELDS:
        raise TransportPrincipalBindingError(
            "TRANSPORT_BINDING_STORE_INVALID", "binding record is invalid")
    if not _BINDING_ID.fullmatch(str(value.get("binding_id") or "")):
        raise TransportPrincipalBindingError(
            "TRANSPORT_BINDING_STORE_INVALID", "binding id is invalid")
    profile_id, issuer, subject, client_id = _key(
        value["transport_profile_id"], value["normalized_issuer"],
        value["subject"], value["client_id_or_azp"])
    if issuer != value["normalized_issuer"]:
        raise TransportPrincipalBindingError(
            "TRANSPORT_BINDING_STORE_INVALID",
            "stored issuer is not canonical")
    if value["status"] not in (BINDING_ENABLED, BINDING_DISABLED):
        raise TransportPrincipalBindingError(
            "TRANSPORT_BINDING_STORE_INVALID", "binding status is invalid")
    actor_id = normalize_actor_id(value["actor_id"])
    created_at = _bounded(value["created_at"], "created_at")
    updated_at = _bounded(value["updated_at"], "updated_at")
    return {
        "binding_id": value["binding_id"],
        "transport_profile_id": profile_id,
        "normalized_issuer": issuer,
        "subject": subject,
        "client_id_or_azp": client_id,
        "actor_id": actor_id,
        "status": value["status"],
        "created_at": created_at,
        "updated_at": updated_at,
    }


class TransportPrincipalBindings:
    """Atomic runtime store; never contains tokens, roles, or memberships."""

    def __init__(self, run_dir_path=None, actor_registry=None, *,
                 config_root=None, lock_root=None):
        runtime = Path(run_dir_path or run_dir())
        self.root = Path(config_root if config_root is not None else
                         runtime)
        self.path = self.root / BINDING_FILENAME
        self.actors = actor_registry or ActorRegistry(
            runtime, config_root=self.root)
        self._lock = WriterLock(str(
            Path(lock_root) if lock_root is not None else
            runtime / "locks" / "transport-principal-bindings"))
        self._thread_lock = Lock()

    def _load(self):
        if not self.path.exists():
            return []
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_STORE_UNAVAILABLE",
                "transport binding store cannot be read") from exc
        rows = value.get("bindings") if isinstance(value, dict) else None
        if (not isinstance(value, dict)
                or value.get("store_version") != BINDING_STORE_VERSION
                or not isinstance(rows, list)):
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_STORE_INVALID",
                "transport binding store has an unsupported structure")
        records = [_validate_record(row) for row in rows]
        ids = [row["binding_id"] for row in records]
        if len(ids) != len(set(ids)):
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_STORE_INVALID", "binding ids are not unique")
        return records

    def _write_locked(self, bindings):
        records = [_validate_record(row) for row in bindings]
        self.root.mkdir(parents=True, exist_ok=True)
        body = {
            "store_version": BINDING_STORE_VERSION,
            "bindings": sorted(records, key=lambda row: row["binding_id"]),
        }
        temporary = None
        try:
            with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", delete=False,
                    dir=str(self.root), prefix=".transport-principal-bindings-",
                    suffix=".tmp") as handle:
                temporary = Path(handle.name)
                json.dump(body, handle, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if self._load() != body["bindings"]:
                raise TransportPrincipalBindingError(
                    "TRANSPORT_BINDING_POSTCONDITION_FAILED",
                    "transport binding persistence postcondition failed")
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def _acquire_lock(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                self._lock.acquire(
                    writer_id="transport-principal-bindings-%d" % os.getpid())
                return
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def _write_transaction(self, operation):
        with self._thread_lock:
            self._acquire_lock()
            try:
                bindings = self._load()
                result = operation(bindings)
                self._write_locked(bindings)
                return deepcopy(result)
            finally:
                self._lock.release()

    def list(self):
        return [deepcopy(row) for row in self._load()]

    def inspect(self, binding_id):
        binding_id = _bounded(binding_id, "binding id")
        matches = [row for row in self._load()
                   if row["binding_id"] == binding_id]
        if not matches:
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_NOT_FOUND", "transport binding was not found")
        return deepcopy(matches[0])

    def bind(self, *, transport_profile_id, issuer, subject,
             client_id_or_azp, actor_id):
        lookup = _key(transport_profile_id, issuer, subject, client_id_or_azp)
        actor_id = normalize_actor_id(actor_id)
        actor = self.actors.show(actor_id)
        if not actor["registered"]:
            raise TransportPrincipalBindingError(
                "ACTOR_NOT_REGISTERED", "actor is not registered")
        def operation(bindings):
            if any(self._record_key(row) == lookup for row in bindings):
                raise TransportPrincipalBindingError(
                    "TRANSPORT_BINDING_ALREADY_EXISTS",
                    "transport principal already has a binding")
            now = now_iso()
            record = {
                "binding_id": "TPB-" + ulid(),
                "transport_profile_id": lookup[0],
                "normalized_issuer": lookup[1],
                "subject": lookup[2],
                "client_id_or_azp": lookup[3],
                "actor_id": actor_id,
                "status": BINDING_ENABLED,
                "created_at": now,
                "updated_at": now,
            }
            bindings.append(record)
            return {"created": True, "binding": record}

        return self._write_transaction(operation)

    def set_enabled(self, binding_id, enabled):
        binding_id = _bounded(binding_id, "binding id")

        def operation(bindings):
            found = None
            for row in bindings:
                if row["binding_id"] == binding_id:
                    row["status"] = (BINDING_ENABLED if enabled
                                     else BINDING_DISABLED)
                    row["updated_at"] = now_iso()
                    found = row
            if found is None:
                raise TransportPrincipalBindingError(
                    "TRANSPORT_BINDING_NOT_FOUND",
                    "transport binding was not found")
            return found

        return self._write_transaction(operation)

    def unbind(self, binding_id):
        binding_id = _bounded(binding_id, "binding id")

        def operation(bindings):
            index = next((index for index, row in enumerate(bindings)
                          if row["binding_id"] == binding_id), None)
            if index is None:
                raise TransportPrincipalBindingError(
                    "TRANSPORT_BINDING_NOT_FOUND",
                    "transport binding was not found")
            bindings.pop(index)
            return {"removed": True, "binding_id": binding_id}

        return self._write_transaction(operation)

    def resolve(self, principal):
        if not isinstance(principal, VerifiedTransportPrincipal):
            raise TransportPrincipalBindingError(
                "INVALID_VERIFIED_PRINCIPAL", "verified principal is required")
        lookup = _key(
            principal.transport_profile_id, principal.issuer,
            principal.subject, principal.client_id_or_azp)
        matches = [row for row in self._load()
                   if self._record_key(row) == lookup]
        if not matches:
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_NOT_FOUND", "transport binding was not found")
        if len(matches) != 1:
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_AMBIGUOUS", "transport binding is ambiguous")
        binding = matches[0]
        if binding["status"] != BINDING_ENABLED:
            raise TransportPrincipalBindingError(
                "TRANSPORT_BINDING_DISABLED", "transport binding is disabled")
        actor = self.actors.show(binding["actor_id"])
        if not actor["registered"]:
            raise TransportPrincipalBindingError(
                "ACTOR_NOT_REGISTERED", "actor is not registered")
        if actor["onboarding_status"] != ENABLED:
            raise TransportPrincipalBindingError(
                "ACTOR_DISABLED", "actor is disabled")
        return {"actor_id": actor["actor_id"],
                "binding_id": binding["binding_id"]}

    @staticmethod
    def _record_key(row):
        return (row["transport_profile_id"], row["normalized_issuer"],
                row["subject"], row["client_id_or_azp"])
