import json
import sys
from pathlib import Path

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from console_runtime.actor_registry import (  # noqa: E402
    ActorRegistry, ActorRegistryError, DISABLED, ENABLED,
)
from console_runtime.actor_project_bindings import (  # noqa: E402
    ActorProjectBindings,
)


def test_register_actor_with_zero_projects_persists_stable_identity(tmp_path):
    registry = ActorRegistry(tmp_path)
    result = registry.register("claude_test", credential="claude-test-token-0001")

    assert result["created"] is True
    assert result["actor"]["actor_id"] == "CLAUDE_TEST"
    assert result["actor"]["onboarding_status"] == ENABLED
    assert result["actor"]["credential_configured"] is True
    assert not any(key in result["actor"] for key in (
        "current_project", "current_room", "task_role", "current_task",
        "current_goal", "current_session", "permanent_rank",
        "permanent_authority_level"))

    restarted = ActorRegistry(tmp_path)
    assert restarted.show("CLAUDE_TEST")["actor_id"] == "CLAUDE_TEST"
    assert restarted.authenticate("claude-test-token-0001")["actor_id"] \
        == "CLAUDE_TEST"
    raw = (tmp_path / "actor-registry.json").read_text(encoding="utf-8")
    assert "claude-test-token-0001" not in raw
    assert json.loads(raw)["registry_version"].endswith("V3")


def test_duplicate_registration_is_idempotent_and_does_not_rotate_credential(
        tmp_path):
    registry = ActorRegistry(tmp_path)
    first = registry.register("CURSOR_TEST", credential="cursor-test-token-0001")
    second = registry.register("CURSOR_TEST", credential="different-token-0002")

    assert first["created"] is True
    assert second["created"] is False
    assert second["credential"] is None
    assert registry.authenticate("cursor-test-token-0001")["actor_id"] \
        == "CURSOR_TEST"
    with pytest.raises(ActorRegistryError) as rejected:
        registry.authenticate("different-token-0002")
    assert rejected.value.code == "ACTOR_CREDENTIAL_INVALID"


def test_disable_enable_controls_authentication_without_changing_identity(tmp_path):
    registry = ActorRegistry(tmp_path)
    registry.register("K3_TEST", credential="k3-test-token-0000001")

    disabled = registry.set_enabled("K3_TEST", False)
    assert disabled["actor_id"] == "K3_TEST"
    assert disabled["onboarding_status"] == DISABLED
    with pytest.raises(ActorRegistryError) as rejected:
        registry.authenticate("k3-test-token-0000001")
    assert rejected.value.code == "ACTOR_DISABLED"

    enabled = registry.set_enabled("K3_TEST", True)
    assert enabled["actor_id"] == "K3_TEST"
    assert registry.authenticate("k3-test-token-0000001")["actor_id"] \
        == "K3_TEST"


def test_rotate_enabled_actor_revokes_old_verifier_and_preserves_identity(
        tmp_path):
    registry = ActorRegistry(tmp_path)
    bindings = ActorProjectBindings(tmp_path)
    registered = registry.register(
        "ROTATE_TEST", credential="rotate-old-token-0001")["actor"]
    binding = bindings.bind("ROTATE_TEST", "project:rotation-test")
    binding_bytes = bindings.path.read_bytes()
    before = json.loads(registry.path.read_text(encoding="utf-8"))
    old_verifier = before["actors"]["ROTATE_TEST"]["credential_verifier"]
    assert registry.authenticate("rotate-old-token-0001")["actor_id"] \
        == "ROTATE_TEST"

    rotated = registry.rotate_credential("ROTATE_TEST")
    new_credential = rotated["credential"]
    after = json.loads(registry.path.read_text(encoding="utf-8"))
    record = after["actors"]["ROTATE_TEST"]

    assert rotated["rotated"] is True
    assert rotated["actor"]["onboarding_status"] == ENABLED
    assert "credential_salt" not in rotated["actor"]
    assert "credential_verifier" not in rotated["actor"]
    assert registry.authenticate(new_credential)["actor_id"] == "ROTATE_TEST"
    with pytest.raises(ActorRegistryError) as rejected:
        registry.authenticate("rotate-old-token-0001")
    assert rejected.value.code == "ACTOR_CREDENTIAL_INVALID"
    assert record["credential_verifier"] != old_verifier
    assert old_verifier not in registry.path.read_text(encoding="utf-8")
    assert new_credential not in registry.path.read_text(encoding="utf-8")
    for field in ("actor_id", "agent_id", "registered_at",
                  "registration_source"):
        assert rotated["actor"][field] == registered[field]
    assert bindings.path.read_bytes() == binding_bytes
    assert bindings.list_for_actor("ROTATE_TEST") == [binding["binding"]]


def test_rotate_disabled_actor_preserves_disabled_state_until_explicit_enable(
        tmp_path):
    registry = ActorRegistry(tmp_path)
    old_credential = "disabled-old-token-0001"
    registry.register("DISABLED_ROTATE_TEST", credential=old_credential)
    registry.set_enabled("DISABLED_ROTATE_TEST", False)

    with pytest.raises(ActorRegistryError) as before_rotation:
        registry.authenticate(old_credential)
    assert before_rotation.value.code == "ACTOR_DISABLED"

    rotated = registry.rotate_credential("DISABLED_ROTATE_TEST")
    new_credential = rotated["credential"]
    assert rotated["actor"]["onboarding_status"] == DISABLED
    with pytest.raises(ActorRegistryError) as old_rejected:
        registry.authenticate(old_credential)
    assert old_rejected.value.code == "ACTOR_CREDENTIAL_INVALID"
    with pytest.raises(ActorRegistryError) as new_disabled:
        registry.authenticate(new_credential)
    assert new_disabled.value.code == "ACTOR_DISABLED"

    registry.set_enabled("DISABLED_ROTATE_TEST", True)
    assert registry.authenticate(new_credential)["actor_id"] \
        == "DISABLED_ROTATE_TEST"
    with pytest.raises(ActorRegistryError) as old_still_rejected:
        registry.authenticate(old_credential)
    assert old_still_rejected.value.code == "ACTOR_CREDENTIAL_INVALID"


def test_rotate_unknown_actor_fails_closed_without_implicit_registration(tmp_path):
    registry = ActorRegistry(tmp_path)

    with pytest.raises(ActorRegistryError) as rejected:
        registry.rotate_credential("UNKNOWN_ROTATE_TEST")

    assert rejected.value.code == "ACTOR_NOT_REGISTERED"
    assert registry.show("UNKNOWN_ROTATE_TEST")["registered"] is False
    assert not registry.path.exists()


def test_unknown_actor_and_plain_actor_name_do_not_authenticate(tmp_path):
    registry = ActorRegistry(tmp_path)
    registry.register("WEB_CHATGPT", credential="web-chatgpt-token-0001")

    assert registry.show("UNKNOWN_TEST")["registered"] is False
    with pytest.raises(ActorRegistryError) as rejected:
        registry.authenticate("WEB_CHATGPT")
    assert rejected.value.code == "ACTOR_CREDENTIAL_INVALID"


def test_owner_cli_exposes_actor_lifecycle_without_role_assignment(
        tmp_path, monkeypatch, capsys):
    from console.emh import main

    monkeypatch.setenv("EMH_RUN_DIR", str(tmp_path))
    assert main(["actor", "register", "CLINE_TEST"]) == 0
    registered = json.loads(capsys.readouterr().out)
    issued = registered["credential"]
    assert registered["actor"]["actor_id"] == "CLINE_TEST"
    assert len(issued) >= 16

    with pytest.raises(SystemExit) as help_exit:
        main(["actor", "rotate-credential", "--help"])
    assert help_exit.value.code == 0
    assert "rotate-credential" in capsys.readouterr().out

    assert main(["actor", "disable", "CLINE_TEST"]) == 0
    assert json.loads(capsys.readouterr().out)["onboarding_status"] == DISABLED
    assert main(["actor", "rotate-credential", "CLINE_TEST"]) == 0
    rotation = json.loads(capsys.readouterr().out)
    replacement = rotation["credential"]
    assert rotation["actor"]["onboarding_status"] == DISABLED
    assert set(rotation) == {"rotated", "credential", "actor"}
    assert "credential_salt" not in rotation["actor"]
    assert "credential_verifier" not in rotation["actor"]
    assert main(["actor", "enable", "CLINE_TEST"]) == 0
    assert json.loads(capsys.readouterr().out)["onboarding_status"] == ENABLED
    assert main(["actor", "show", "CLINE_TEST"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["credential_configured"] is True
    assert "credential" not in shown
    assert "actor_role" not in shown
    assert issued not in (tmp_path / "actor-registry.json").read_text(
        encoding="utf-8")
    assert replacement not in (tmp_path / "actor-registry.json").read_text(
        encoding="utf-8")
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert replacement.encode("utf-8") not in path.read_bytes()
