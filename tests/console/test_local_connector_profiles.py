import json
from pathlib import Path
import sys

import anyio
import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime import stdio_connector  # noqa: E402
from console_runtime.local_connector_profiles import (  # noqa: E402
    LocalConnectorProfileError, LocalConnectorProfileStore, PROFILE_VERSION,
    credential_target, validate_profile,
)
from console_runtime.mcp_server import build_discovery_locator  # noqa: E402
from console_runtime.windows_credentials import (  # noqa: E402
    WindowsCredentialError, WindowsCredentialManager,
)
from console import emh  # noqa: E402


class FakeCredentialApi:
    def __init__(self):
        self.values = {}
        self.last_write_snapshot = None

    def read(self, target):
        return self.values.get(target)

    def write(self, target, raw):
        self.last_write_snapshot = bytes(raw)
        self.values[target] = bytes(raw)

    def delete(self, target):
        return self.values.pop(target, None) is not None


def _profile(store, profile_id="local-test"):
    return store.provision(
        profile_id=profile_id,
        expected_instance_id="EMH_LOCAL_USER_DEFAULT",
        expected_actor_id="SYNTHETIC_ACTOR",
        expected_project_id="project:synthetic")


def _locator(tmp_path):
    path = tmp_path / "locator.json"
    path.write_text(json.dumps(build_discovery_locator(
        host="127.0.0.1", port=18790,
        cli_entry=tmp_path / "emh.py")), encoding="utf-8")
    return path


def test_profile_is_closed_secret_free_and_target_is_derived(tmp_path):
    store = LocalConnectorProfileStore(tmp_path / "config")
    result = _profile(store)
    profile = store.load("local-test")
    persisted = json.loads(store.path_for("local-test").read_text("utf-8"))

    assert result["created"] is True
    assert persisted == {
        "version": PROFILE_VERSION,
        "profile_id": "local-test",
        "expected_instance_id": "EMH_LOCAL_USER_DEFAULT",
        "expected_actor_id": "SYNTHETIC_ACTOR",
        "expected_project_id": "project:synthetic",
    }
    assert "credential" not in json.dumps(persisted).casefold()
    assert "gateway" not in json.dumps(persisted).casefold()
    assert credential_target(profile).startswith("EMH/LOCAL_CONNECTOR/")
    assert len(credential_target(profile).rsplit("/", 1)[1]) == 32


def test_profile_provision_is_idempotent_but_conflict_fails_closed(tmp_path):
    store = LocalConnectorProfileStore(tmp_path)
    _profile(store)
    assert _profile(store)["created"] is False
    with pytest.raises(LocalConnectorProfileError, match="PROFILE_CONFLICT"):
        store.provision(
            profile_id="local-test",
            expected_instance_id="EMH_LOCAL_USER_DEFAULT",
            expected_actor_id="OTHER_ACTOR",
            expected_project_id="project:synthetic")


@pytest.mark.parametrize("body", [
    {},
    {"version": PROFILE_VERSION, "profile_id": "../escape",
     "expected_instance_id": "EMH_LOCAL_USER_DEFAULT",
     "expected_actor_id": "SYNTHETIC_ACTOR",
     "expected_project_id": "project:synthetic"},
    {"version": PROFILE_VERSION, "profile_id": "local-test",
     "expected_instance_id": "EMH_LOCAL_USER_DEFAULT",
     "expected_actor_id": "SYNTHETIC_ACTOR",
     "expected_project_id": "project:synthetic",
     "gateway": "http://127.0.0.1:18790/mcp"},
])
def test_malformed_profile_fails_closed(body):
    with pytest.raises(LocalConnectorProfileError, match="PROFILE_INVALID"):
        validate_profile(body)


def test_missing_and_corrupt_credential_fail_without_plaintext(capsys):
    api = FakeCredentialApi()
    manager = WindowsCredentialManager(api=api)
    target = "EMH/LOCAL_CONNECTOR/" + "A" * 32
    synthetic = "SYNTHETIC_VALUE_MUST_NOT_ESCAPE"

    with pytest.raises(WindowsCredentialError, match="CREDENTIAL_UNAVAILABLE"):
        manager.read(target)
    api.values[target] = b"\xff"
    with pytest.raises(WindowsCredentialError) as caught:
        manager.read(target)
    assert caught.value.code == "CREDENTIAL_UNAVAILABLE"
    assert synthetic not in str(caught.value)
    assert synthetic not in capsys.readouterr().out
    assert synthetic not in capsys.readouterr().err


def test_set_replace_delete_are_explicit_and_secret_free():
    api = FakeCredentialApi()
    manager = WindowsCredentialManager(api=api)
    target = "EMH/LOCAL_CONNECTOR/" + "B" * 32
    value = "SYNTHETIC_OPAQUE_VALUE"

    assert manager.write(target, value) == {"stored": True, "replaced": False}
    assert manager.read(target) == value
    with pytest.raises(WindowsCredentialError,
                       match="CREDENTIAL_ALREADY_EXISTS"):
        manager.write(target, "OTHER")
    assert manager.write(target, "ROTATED", replace=True) == {
        "stored": True, "replaced": True}
    assert manager.read(target) == "ROTATED"
    assert manager.delete(target) == {"removed": True}
    assert manager.delete(target) == {"removed": False}
    assert value not in repr(manager.__dict__)


def test_instance_mismatch_never_persists_credential(tmp_path):
    store = LocalConnectorProfileStore(tmp_path / "config")
    store.provision(
        profile_id="local-test", expected_instance_id="OTHER_INSTANCE",
        expected_actor_id="SYNTHETIC_ACTOR",
        expected_project_id="project:synthetic")
    api = FakeCredentialApi()
    manager = WindowsCredentialManager(api=api)

    with pytest.raises(stdio_connector.LocalConnectorError,
                       match="INSTANCE_MISMATCH"):
        anyio.run(
            lambda: stdio_connector.validate_and_store_credential(
                "local-test", "SYNTHETIC_OPAQUE_VALUE",
                profile_store=store, credential_manager=manager,
                locator_path=_locator(tmp_path)))
    assert api.values == {}


@pytest.mark.parametrize("failure", [
    "ACTOR_CREDENTIAL_INVALID", "ACTOR_DISABLED", "PROFILE_ACTOR_MISMATCH",
    "PROJECT_ACCESS_DENIED",
])
def test_identity_failure_never_persists_credential(
        tmp_path, monkeypatch, failure):
    store = LocalConnectorProfileStore(tmp_path / "config")
    _profile(store)
    api = FakeCredentialApi()
    manager = WindowsCredentialManager(api=api)

    class RejectingProxy:
        def __init__(self, **_kwargs):
            pass

        async def validate_identity(self):
            raise stdio_connector.LocalConnectorError(failure)

    monkeypatch.setattr(stdio_connector, "GatewayProxy", RejectingProxy)
    with pytest.raises(stdio_connector.LocalConnectorError, match=failure):
        anyio.run(
            lambda: stdio_connector.validate_and_store_credential(
                "local-test", "SYNTHETIC_OPAQUE_VALUE",
                profile_store=store, credential_manager=manager,
                locator_path=_locator(tmp_path)))
    assert api.values == {}


def test_successful_identity_validation_happens_before_persistence(
        tmp_path, monkeypatch):
    events = []
    store = LocalConnectorProfileStore(tmp_path / "config")
    _profile(store)

    class OrderedManager:
        def write(self, _target, _value, *, replace=False):
            events.append(("write", replace))
            return {"stored": True, "replaced": replace}

    class AcceptingProxy:
        def __init__(self, **_kwargs):
            pass

        async def validate_identity(self):
            events.append(("validate", False))

    monkeypatch.setattr(stdio_connector, "GatewayProxy", AcceptingProxy)
    result = anyio.run(
        lambda: stdio_connector.validate_and_store_credential(
            "local-test", "SYNTHETIC_OPAQUE_VALUE",
            profile_store=store, credential_manager=OrderedManager(),
            locator_path=_locator(tmp_path)))

    assert events == [("validate", False), ("write", False)]
    assert result == {"stored": True, "replaced": False}


def test_owner_cli_provisions_profile_and_renders_secret_free_config(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    assert emh.main([
        "local-connector", "profile", "provision",
        "--profile-id", "local-test",
        "--expected-instance-id", "EMH_LOCAL_USER_DEFAULT",
        "--expected-actor-id", "SYNTHETIC_ACTOR",
        "--expected-project-id", "project:synthetic",
    ]) == 0
    provisioned = json.loads(capsys.readouterr().out)
    assert provisioned["status"] == "OK"

    assert emh.main([
        "local-connector", "client-config", "render",
        "--profile-id", "local-test",
        "--interpreter", str(WORKSPACE / "python.exe"),
    ]) == 0
    rendered = json.loads(capsys.readouterr().out)
    server = rendered["config"]["mcpServers"]["engineering-memory"]
    assert Path(server["command"]).name.casefold() == "pythonw.exe"
    assert server["args"][-2:] == ["--profile-id", "local-test"]
    serialized = json.dumps(rendered).casefold()
    assert "authorization" not in serialized
    assert "bearer" not in serialized


def test_owner_cli_requires_credential_stdin_without_echo(
        tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    store = LocalConnectorProfileStore(
        tmp_path / "user-config" / "emh")
    _profile(store)
    synthetic = "SYNTHETIC_VALUE_MUST_NOT_ESCAPE"

    assert emh.main([
        "local-connector", "credential", "set",
        "--profile-id", "local-test",
    ]) == 2
    output = capsys.readouterr()
    assert "CREDENTIAL_STDIN_REQUIRED" in output.out
    assert synthetic not in output.out
    assert synthetic not in output.err
