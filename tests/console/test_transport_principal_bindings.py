from concurrent.futures import ThreadPoolExecutor
import json
import sys
from pathlib import Path
from threading import Barrier

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import emh as emh_cli  # noqa: E402
from console_runtime.actor_registry import ActorRegistry  # noqa: E402
from console_runtime.transport_auth import (  # noqa: E402
    REMOTE_OAUTH, VerifiedTransportPrincipal,
)
from console_runtime.transport_principal_bindings import (  # noqa: E402
    BINDING_DISABLED, BINDING_ENABLED, BINDING_STORE_VERSION,
    TransportPrincipalBindingError, TransportPrincipalBindings,
)


ISSUER = "https://issuer.example.test/tenant"
RESOURCE = "https://emh.example.test/mcp"


def principal(*, issuer=ISSUER, subject="subject-001", client="client-001"):
    return VerifiedTransportPrincipal(
        transport_profile_id=REMOTE_OAUTH,
        issuer=issuer,
        subject=subject,
        client_id_or_azp=client,
        scopes=("emh:mcp",),
        expires_at=4102444800,
        resource=RESOURCE,
    )


def world(tmp_path, actor_id="ACTOR_TEST"):
    actors = ActorRegistry(tmp_path)
    actors.register(actor_id, credential="actor-binding-test-token-0001")
    return actors, TransportPrincipalBindings(tmp_path, actor_registry=actors)


def bind(store, actor_id="ACTOR_TEST", **overrides):
    values = {
        "transport_profile_id": REMOTE_OAUTH,
        "issuer": ISSUER,
        "subject": "subject-001",
        "client_id_or_azp": "client-001",
        "actor_id": actor_id,
    }
    values.update(overrides)
    return store.bind(**values)["binding"]


def test_binding_lifecycle_is_exact_atomic_and_membership_free(tmp_path):
    actors, store = world(tmp_path)
    created = bind(store)

    assert store.list() == [created]
    assert store.inspect(created["binding_id"]) == created
    assert store.resolve(principal())["actor_id"] == "ACTOR_TEST"
    assert created["status"] == BINDING_ENABLED
    assert not (tmp_path / "actor-project-bindings.json").exists()
    serialized = store.path.read_text(encoding="utf-8").casefold()
    for forbidden in (
            "authorization", "access_token", "refresh_token", "jti",
            "signature", "private_key", "client_secret", "project_id",
            "actor_role", "canonical"):
        assert forbidden not in serialized
    assert not list(tmp_path.glob(".transport-principal-bindings-*.tmp"))

    disabled = store.set_enabled(created["binding_id"], False)
    assert disabled["status"] == BINDING_DISABLED
    with pytest.raises(TransportPrincipalBindingError) as stopped:
        store.resolve(principal())
    assert stopped.value.code == "TRANSPORT_BINDING_DISABLED"

    enabled = store.set_enabled(created["binding_id"], True)
    assert enabled["status"] == BINDING_ENABLED
    assert store.resolve(principal())["actor_id"] == "ACTOR_TEST"
    assert store.unbind(created["binding_id"]) == {
        "removed": True, "binding_id": created["binding_id"]}
    assert store.list() == []
    assert actors.show("ACTOR_TEST")["registered"] is True


def test_duplicate_and_changed_principal_components_require_explicit_bindings(
        tmp_path):
    _actors, store = world(tmp_path)
    with pytest.raises(TransportPrincipalBindingError) as unknown_profile:
        bind(store, transport_profile_id="CLIENT_SPECIFIC")
    assert unknown_profile.value.code == "INVALID_TRANSPORT_BINDING"
    bind(store)
    with pytest.raises(TransportPrincipalBindingError) as duplicate:
        bind(store)
    assert duplicate.value.code == "TRANSPORT_BINDING_ALREADY_EXISTS"

    for changed in (
            {"issuer": "https://issuer.example.test/other"},
            {"subject": "subject-002"},
            {"client_id_or_azp": "client-002"}):
        candidate = principal(
            issuer=changed.get("issuer", ISSUER),
            subject=changed.get("subject", "subject-001"),
            client=changed.get("client_id_or_azp", "client-001"))
        with pytest.raises(TransportPrincipalBindingError) as missing:
            store.resolve(candidate)
        assert missing.value.code == "TRANSPORT_BINDING_NOT_FOUND"
        bind(store, **changed)
        assert store.resolve(candidate)["actor_id"] == "ACTOR_TEST"

    rotated_material_same_principal = principal()
    assert store.resolve(rotated_material_same_principal)["actor_id"] \
        == "ACTOR_TEST"


def test_malformed_and_ambiguous_store_fail_closed_without_overwrite(tmp_path):
    actors, store = world(tmp_path)
    store.path.write_text("{broken", encoding="utf-8")
    before = store.path.read_bytes()
    for operation in (
            lambda: bind(store),
            lambda: store.set_enabled(
                "TPB-01M18XGSHST55DMFH5JDZ1GVG7", False),
            lambda: store.unbind("TPB-01M18XGSHST55DMFH5JDZ1GVG7")):
        with pytest.raises(TransportPrincipalBindingError) as malformed:
            operation()
        assert malformed.value.code == "TRANSPORT_BINDING_STORE_UNAVAILABLE"
        assert store.path.read_bytes() == before

    now = "2026-08-30T00:00:00Z"
    base = {
        "transport_profile_id": REMOTE_OAUTH,
        "normalized_issuer": ISSUER,
        "subject": "subject-001",
        "client_id_or_azp": "client-001",
        "actor_id": "ACTOR_TEST",
        "status": BINDING_ENABLED,
        "created_at": now,
        "updated_at": now,
    }
    body = {"store_version": BINDING_STORE_VERSION, "bindings": [
        {"binding_id": "TPB-01M18XGSHST55DMFH5JDZ1GVG7", **base},
        {"binding_id": "TPB-01M18XGSHST55DMFH5JDZ1GVG8", **base},
    ]}
    store.path.write_text(json.dumps(body), encoding="utf-8")
    with pytest.raises(TransportPrincipalBindingError) as ambiguous:
        store.resolve(principal())
    assert ambiguous.value.code == "TRANSPORT_BINDING_AMBIGUOUS"
    assert actors.show("ACTOR_TEST")["registered"] is True


def test_noncanonical_stored_issuer_is_rejected_without_rewrite(tmp_path):
    _actors, store = world(tmp_path)
    bind(store)
    canonical = json.loads(store.path.read_text(encoding="utf-8"))
    noncanonical = json.loads(json.dumps(canonical))
    noncanonical["bindings"][0]["normalized_issuer"] = \
        "https://ISSUER.EXAMPLE.TEST/tenant"
    store.path.write_text(json.dumps(noncanonical), encoding="utf-8")
    before = store.path.read_bytes()

    with pytest.raises(TransportPrincipalBindingError) as rejected:
        store.list()
    assert rejected.value.code == "TRANSPORT_BINDING_STORE_INVALID"
    assert store.path.read_bytes() == before

    store.path.write_text(json.dumps(canonical), encoding="utf-8")
    assert store.list()[0]["normalized_issuer"] == ISSUER
    slash = bind(store, issuer=ISSUER + "/")
    assert slash["normalized_issuer"] == ISSUER + "/"
    assert {row["normalized_issuer"] for row in store.list()} == {
        ISSUER, ISSUER + "/"}


def test_concurrent_write_transactions_do_not_lose_updates(tmp_path):
    _actors, store = world(tmp_path)
    start = Barrier(2)

    def create(subject):
        start.wait()
        return bind(store, subject=subject)

    with ThreadPoolExecutor(max_workers=2) as pool:
        created = [
            pool.submit(create, "subject-a"),
            pool.submit(create, "subject-b"),
        ]
        records = [future.result() for future in created]
    assert {row["subject"] for row in store.list()} == {
        "subject-a", "subject-b"}

    binding_id = records[0]["binding_id"]
    start = Barrier(2)

    def toggle(enabled):
        start.wait()
        return store.set_enabled(binding_id, enabled)

    with ThreadPoolExecutor(max_workers=2) as pool:
        toggles = [pool.submit(toggle, False), pool.submit(toggle, True)]
        assert {future.result()["status"] for future in toggles} \
            <= {BINDING_ENABLED, BINDING_DISABLED}
    assert store.inspect(binding_id)["status"] in {
        BINDING_ENABLED, BINDING_DISABLED}

    start = Barrier(2)

    def add_during_disable():
        start.wait()
        return bind(store, subject="subject-d")

    def disable_first():
        start.wait()
        return store.set_enabled(binding_id, False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        added_during_disable = pool.submit(add_during_disable)
        disabled = pool.submit(disable_first)
        assert added_during_disable.result()["subject"] == "subject-d"
        assert disabled.result()["status"] == BINDING_DISABLED
    assert store.inspect(binding_id)["status"] == BINDING_DISABLED

    start = Barrier(2)

    def add_third():
        start.wait()
        return bind(store, subject="subject-c")

    def remove_first():
        start.wait()
        return store.unbind(binding_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        added = pool.submit(add_third)
        removed = pool.submit(remove_first)
        assert added.result()["subject"] == "subject-c"
        assert removed.result()["removed"] is True
    assert {row["subject"] for row in store.list()} == {
        "subject-b", "subject-c", "subject-d"}


def test_actor_gate_rechecks_disabled_and_missing_actor_without_auto_creation(
        tmp_path):
    actors, store = world(tmp_path)
    bind(store)
    actors.set_enabled("ACTOR_TEST", False)
    with pytest.raises(TransportPrincipalBindingError) as disabled:
        store.resolve(principal())
    assert disabled.value.code == "ACTOR_DISABLED"

    missing_store = TransportPrincipalBindings(
        tmp_path / "missing", actor_registry=ActorRegistry(tmp_path / "missing"))
    with pytest.raises(TransportPrincipalBindingError) as unknown:
        bind(missing_store, actor_id="UNKNOWN_ACTOR")
    assert unknown.value.code == "ACTOR_NOT_REGISTERED"
    assert missing_store.actors.show("UNKNOWN_ACTOR")["registered"] is False
    assert not missing_store.path.exists()


def test_owner_cli_is_machine_readable_and_uses_exact_binding_id(
        tmp_path, monkeypatch, capsys):
    actors, store = world(tmp_path)
    monkeypatch.setattr(emh_cli, "_transport_bindings", lambda: store)

    assert emh_cli.main([
        "transport-principal", "bind",
        "--profile-id", REMOTE_OAUTH,
        "--issuer", ISSUER,
        "--subject", "subject-001",
        "--client-id", "client-001",
        "--actor-id", "ACTOR_TEST",
    ]) == 0
    created = json.loads(capsys.readouterr().out)["binding"]
    binding_id = created["binding_id"]

    for action in ("list",):
        assert emh_cli.main(["transport-principal", action]) == 0
        assert json.loads(capsys.readouterr().out)["bindings"]
    assert emh_cli.main([
        "transport-principal", "inspect", binding_id]) == 0
    assert json.loads(capsys.readouterr().out)["binding"]["binding_id"] \
        == binding_id
    assert emh_cli.main([
        "transport-principal", "disable", binding_id]) == 0
    assert json.loads(capsys.readouterr().out)["binding"]["status"] \
        == BINDING_DISABLED
    assert emh_cli.main([
        "transport-principal", "enable", binding_id]) == 0
    assert json.loads(capsys.readouterr().out)["binding"]["status"] \
        == BINDING_ENABLED
    assert emh_cli.main([
        "transport-principal", "unbind", binding_id]) == 0
    assert json.loads(capsys.readouterr().out)["removed"] is True
    assert actors.show("ACTOR_TEST")["registered"] is True
