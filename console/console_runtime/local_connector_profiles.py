"""Secret-free fixed profiles for the generic local STDIO connector."""
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from .distribution import standard_discovery_locator_path


PROFILE_VERSION = "EMH_LOCAL_CONNECTOR_PROFILE_V1"
PROFILE_DIRECTORY = "local-connector-profiles"
_PROFILE_FIELDS = frozenset({
    "version", "profile_id", "expected_instance_id", "expected_actor_id",
    "expected_project_id",
})
_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ACTOR = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class LocalConnectorProfileError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class LocalConnectorProfile:
    version: str
    profile_id: str
    expected_instance_id: str
    expected_actor_id: str
    expected_project_id: str

    def as_dict(self):
        return asdict(self)


def validate_profile(value):
    if (not isinstance(value, dict) or set(value) != _PROFILE_FIELDS
            or value.get("version") != PROFILE_VERSION
            or not _IDENTIFIER.fullmatch(value.get("profile_id", ""))
            or not _IDENTIFIER.fullmatch(
                value.get("expected_instance_id", ""))
            or not _ACTOR.fullmatch(value.get("expected_actor_id", ""))
            or not isinstance(value.get("expected_project_id"), str)
            or not value["expected_project_id"].startswith("project:")
            or value["expected_project_id"] !=
            value["expected_project_id"].strip()
            or len(value["expected_project_id"]) > 128):
        raise LocalConnectorProfileError("PROFILE_INVALID")
    return LocalConnectorProfile(**value)


def credential_target(profile):
    profile = (profile if isinstance(profile, LocalConnectorProfile)
               else validate_profile(profile))
    identity = "\0".join((
        profile.version, profile.expected_instance_id, profile.profile_id,
    )).encode("utf-8")
    suffix = hashlib.sha256(identity).hexdigest()[:32].upper()
    return "EMH/LOCAL_CONNECTOR/%s" % suffix


class LocalConnectorProfileStore:
    def __init__(self, root=None):
        self.root = Path(
            root if root is not None
            else standard_discovery_locator_path().parent)
        self.directory = self.root / PROFILE_DIRECTORY

    def path_for(self, profile_id):
        if not isinstance(profile_id, str) or not _IDENTIFIER.fullmatch(profile_id):
            raise LocalConnectorProfileError("PROFILE_ID_INVALID")
        return self.directory / (profile_id + ".json")

    def load(self, profile_id):
        path = self.path_for(profile_id)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise LocalConnectorProfileError("PROFILE_NOT_FOUND") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise LocalConnectorProfileError("PROFILE_INVALID") from exc
        profile = validate_profile(value)
        if profile.profile_id != profile_id:
            raise LocalConnectorProfileError("PROFILE_INVALID")
        return profile

    def provision(self, *, profile_id, expected_instance_id,
                  expected_actor_id, expected_project_id):
        profile = validate_profile({
            "version": PROFILE_VERSION,
            "profile_id": profile_id,
            "expected_instance_id": expected_instance_id,
            "expected_actor_id": expected_actor_id,
            "expected_project_id": expected_project_id,
        })
        path = self.path_for(profile.profile_id)
        if path.exists():
            existing = self.load(profile.profile_id)
            if existing == profile:
                return {"created": False, "profile": profile.as_dict()}
            raise LocalConnectorProfileError("PROFILE_CONFLICT")
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(
                    mode="w", encoding="utf-8", newline="", delete=False,
                    dir=str(self.directory), prefix=".profile-",
                    suffix=".tmp") as handle:
                temporary = Path(handle.name)
                json.dump(profile.as_dict(), handle, ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError as exc:
                raise LocalConnectorProfileError("PROFILE_CONFLICT") from exc
            temporary.unlink()
            temporary = None
            if self.load(profile.profile_id) != profile:
                raise LocalConnectorProfileError("PROFILE_POSTCONDITION_FAILED")
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        return {"created": True, "profile": profile.as_dict()}
