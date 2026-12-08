"""Stable local AI identities and opaque MCP credential verification.

This registry owns identity registration only. Project membership lives in
``actor_project_bindings`` and task roles remain Receipt facts. Built-in
actors preserve compatibility, while owner-created records in the runtime
directory make the registry lifecycle-capable without an account database.
"""
from copy import deepcopy
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from tempfile import NamedTemporaryFile

from runtime.writer_lock import WriterAlreadyActiveError, WriterLock

from .candidate_store import now_iso
from .paths import run_dir


AGENT_REGISTRY_VERSION = "EMH_AI_PARTNER_IDENTITY_REGISTRY_V3"
REGISTRY_FILENAME = "actor-registry.json"
_LOCK_TIMEOUT_SECONDS = 10.0
ENABLED = "ENABLED"
DISABLED = "DISABLED"
PENDING_AUTHORIZATION = "PENDING_AUTHORIZATION"
_ACTOR_ID = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

_PARTNERS = {
    "WEB_CHATGPT": {
        "agent_id": "WEB_CHATGPT",
        "actor_id": "WEB_CHATGPT",
        "onboarding_status": ENABLED,
        "registration_source": "BUILTIN_COMPATIBILITY",
    },
    "CODEX": {
        "agent_id": "CODEX",
        "actor_id": "CODEX",
        "onboarding_status": ENABLED,
        "registration_source": "BUILTIN_COMPATIBILITY",
    },
    "DEEPSEEK": {
        "agent_id": "DEEPSEEK",
        "actor_id": "DEEPSEEK",
        "onboarding_status": ENABLED,
        "registration_source": "BUILTIN_COMPATIBILITY",
    },
}


class ActorRegistryError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def normalize_actor_id(actor_id):
    normalized = str(actor_id or "").strip().upper()
    if not _ACTOR_ID.fullmatch(normalized):
        raise ActorRegistryError(
            "INVALID_ACTOR_ID",
            "actor_id must match [A-Z][A-Z0-9_]{1,63}")
    return normalized


def _pending_agent(agent_id):
    return {
        "agent_id": agent_id,
        "actor_id": agent_id,
        "onboarding_status": PENDING_AUTHORIZATION,
    }


def _public(record, *, registered):
    body = {key: deepcopy(value) for key, value in record.items()
            if key not in ("credential_salt", "credential_verifier")}
    body["registered"] = bool(registered)
    body["credential_configured"] = bool(record.get("credential_verifier"))
    body["registry_version"] = AGENT_REGISTRY_VERSION
    body["registry_semantics"] = "IDENTITY_REGISTRATION_ONLY"
    return body


class ActorRegistry:
    """Runtime-local Actor lifecycle with verifier-only credential storage."""

    def __init__(self, run_dir_path=None, *, config_root=None, lock_root=None):
        runtime = Path(run_dir_path or run_dir())
        self.root = Path(config_root if config_root is not None else
                         runtime)
        self.path = self.root / REGISTRY_FILENAME
        self._lock = WriterLock(str(
            Path(lock_root) if lock_root is not None else
            runtime / "locks" / "actor-registry"))

    def _load(self):
        if not self.path.exists():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ActorRegistryError(
                "ACTOR_REGISTRY_UNAVAILABLE",
                "actor registry cannot be read") from exc
        if (not isinstance(value, dict)
                or value.get("registry_version") != AGENT_REGISTRY_VERSION
                or not isinstance(value.get("actors"), dict)):
            raise ActorRegistryError(
                "ACTOR_REGISTRY_INVALID",
                "actor registry has an unsupported structure")
        return value["actors"]

    def _acquire_lock(self):
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                self._lock.acquire(
                    writer_id="actor-registry-%d" % os.getpid())
                return
            except WriterAlreadyActiveError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def _write_locked(self, actors):
        self.root.mkdir(parents=True, exist_ok=True)
        body = {
            "registry_version": AGENT_REGISTRY_VERSION,
            "actors": {key: actors[key] for key in sorted(actors)},
        }
        temporary = None
        try:
            with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", delete=False,
                    dir=str(self.root), prefix=".actor-registry-",
                    suffix=".tmp") as handle:
                temporary = Path(handle.name)
                json.dump(body, handle, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            if self._load() != actors:
                raise ActorRegistryError(
                    "ACTOR_REGISTRY_POSTCONDITION_FAILED",
                    "actor registry persistence postcondition failed")
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def _write_transaction(self, operation):
        self._acquire_lock()
        try:
            actors = self._load()
            result, changed = operation(actors)
            if changed:
                self._write_locked(actors)
            return result
        finally:
            self._lock.release()

    @staticmethod
    def _validate_credential(credential):
        if not isinstance(credential, str) or len(credential) < 16:
            raise ActorRegistryError(
                "INVALID_ACTOR_CREDENTIAL",
                "actor credential must contain at least 16 characters")

    @classmethod
    def _credential_record(cls, actors, actor_id, credential):
        cls._validate_credential(credential)
        cls._require_available(actors, actor_id, credential)
        salt = secrets.token_bytes(16)
        verifier = hashlib.sha256(salt + credential.encode("utf-8")).hexdigest()
        return salt.hex(), verifier

    @classmethod
    def _credential_matches(cls, record, credential):
        cls._validate_credential(credential)
        return cls._matches_verifier(record, credential.encode("utf-8"))

    @staticmethod
    def _matches_verifier(record, encoded):
        if not isinstance(record, dict):
            raise ActorRegistryError("ACTOR_REGISTRY_INVALID", "invalid actor record")
        salt = record.get("credential_salt")
        verifier = record.get("credential_verifier")
        if not isinstance(salt, str) or not isinstance(verifier, str) or not verifier.isascii():
            return False
        try:
            expected = hashlib.sha256(bytes.fromhex(salt) + encoded).hexdigest()
        except ValueError:
            return False
        return hmac.compare_digest(expected, verifier)

    @classmethod
    def _require_available(cls, actors, actor_id, credential):
        encoded = credential.encode("utf-8")
        if any(other_id != actor_id and cls._matches_verifier(record, encoded)
               for other_id, record in actors.items()):
            raise ActorRegistryError(
                "ACTOR_CREDENTIAL_CONFLICT", "credential is assigned to another actor")

    def provision_owner_credential(self, actor_id, credential):
        """Create or revalidate one owner-supplied credential without returning it."""
        actor_id = normalize_actor_id(actor_id)
        self._validate_credential(credential)
        def operation(actors):
            existing = actors.get(actor_id)
            if existing is not None:
                if not self._credential_matches(existing, credential):
                    raise ActorRegistryError(
                        "ACTOR_CREDENTIAL_CONFLICT",
                        "owner credential does not match the existing verifier")
                self._require_available(actors, actor_id, credential)
                return {
                    "created": False,
                    "credential_verified": True,
                    "actor": _public(existing, registered=True),
                }, False
            salt, verifier = self._credential_record(actors, actor_id, credential)
            now = now_iso()
            record = {
                "agent_id": actor_id,
                "actor_id": actor_id,
                "onboarding_status": ENABLED,
                "registration_source": "LOCAL_OWNER",
                "registered_at": now,
                "updated_at": now,
                "credential_salt": salt,
                "credential_verifier": verifier,
            }
            actors[actor_id] = record
            return {
                "created": True,
                "credential_verified": True,
                "actor": _public(record, registered=True),
            }, True

        return self._write_transaction(operation)

    def register(self, actor_id, *, credential=None):
        actor_id = normalize_actor_id(actor_id)
        def operation(actors):
            if actor_id in actors:
                record = actors[actor_id]
                if record.get("credential_verifier"):
                    return {"created": False, "credential": None,
                            "actor": _public(record, registered=True)}, False
                issued = (credential if credential is not None
                          else secrets.token_urlsafe(32))
                salt, verifier = self._credential_record(actors, actor_id, issued)
                record["credential_salt"] = salt
                record["credential_verifier"] = verifier
                record["updated_at"] = now_iso()
                actors[actor_id] = record
                return {"created": False, "credential_issued": True,
                        "credential": issued,
                        "actor": _public(record, registered=True)}, True
            issued = (credential if credential is not None
                      else secrets.token_urlsafe(32))
            salt, verifier = self._credential_record(actors, actor_id, issued)
            now = now_iso()
            record = {
                "agent_id": actor_id,
                "actor_id": actor_id,
                "onboarding_status": ENABLED,
                "registration_source": "LOCAL_OWNER",
                "registered_at": now,
                "updated_at": now,
                "credential_salt": salt,
                "credential_verifier": verifier,
            }
            actors[actor_id] = record
            return {"created": True, "credential": issued,
                    "actor": _public(record, registered=True)}, True

        return self._write_transaction(operation)

    def rotate_credential(self, actor_id):
        actor_id = normalize_actor_id(actor_id)
        def operation(actors):
            record = actors.get(actor_id)
            if record is None:
                raise ActorRegistryError(
                    "ACTOR_NOT_REGISTERED", "actor is not registered")
            issued = secrets.token_urlsafe(32)
            salt, verifier = self._credential_record(actors, actor_id, issued)
            record["credential_salt"] = salt
            record["credential_verifier"] = verifier
            record["updated_at"] = now_iso()
            actors[actor_id] = record
            return {"rotated": True, "credential": issued,
                    "actor": _public(record, registered=True)}, True

        return self._write_transaction(operation)

    def show(self, actor_id):
        try:
            normalized = normalize_actor_id(actor_id)
        except ActorRegistryError:
            normalized = str(actor_id or "").strip().upper() or None
        dynamic = self._load().get(normalized)
        if dynamic is not None:
            return _public(dynamic, registered=True)
        builtin = _PARTNERS.get(normalized)
        if builtin is not None:
            return _public(builtin, registered=True)
        return _public(_pending_agent(normalized), registered=False)

    def list(self):
        merged = {key: deepcopy(value) for key, value in _PARTNERS.items()}
        merged.update(self._load())
        return [_public(merged[key], registered=True) for key in sorted(merged)]

    def set_enabled(self, actor_id, enabled):
        actor_id = normalize_actor_id(actor_id)
        def operation(actors):
            record = actors.get(actor_id)
            if record is None:
                builtin = _PARTNERS.get(actor_id)
                if builtin is None:
                    raise ActorRegistryError(
                        "ACTOR_NOT_REGISTERED", "actor is not registered")
                record = deepcopy(builtin)
                record.update({
                    "registered_at": now_iso(),
                    "credential_salt": None,
                    "credential_verifier": None,
                })
            record["onboarding_status"] = ENABLED if enabled else DISABLED
            record["updated_at"] = now_iso()
            actors[actor_id] = record
            return _public(record, registered=True), True

        return self._write_transaction(operation)

    def authenticate(self, credential):
        if not isinstance(credential, str) or not credential:
            raise ActorRegistryError(
                "ACTOR_CREDENTIAL_REQUIRED", "actor credential is required")
        encoded = credential.encode("utf-8")
        matches = [record for record in self._load().values()
                   if self._matches_verifier(record, encoded)]
        if len(matches) != 1:
            raise ActorRegistryError(
                "ACTOR_CREDENTIAL_INVALID", "actor credential does not identify one actor")
        if matches[0].get("onboarding_status") != ENABLED:
            raise ActorRegistryError(
                "ACTOR_DISABLED", "authenticated actor is disabled")
        return _public(matches[0], registered=True)


def interpret_actor(actor_id, run_dir_path=None):
    """Return detached registration facts; unknown identities fail closed."""
    return ActorRegistry(run_dir_path).show(actor_id)
