"""Focused W1 source identity and W2 accepted-control authority attacks."""
import contextlib
import copy
import json
import pathlib
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "console"))
from console_runtime import generation_convergence as generations  # noqa: E402
from console_runtime import installation as install  # noqa: E402
from console_runtime.candidate_store import CandidateStore  # noqa: E402
from console_runtime.candidate_store_maintenance import flatten_bytes  # noqa: E402


class StoppedScheduler:
    def observe(self, name):
        return None


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: contextlib.nullcontext())
    monkeypatch.setattr(install.windows, "listener_pids", lambda port: [])
    control = tmp_path / "control"
    control.mkdir()
    data = tmp_path / "data"
    run = data / "console" / "run"
    run.mkdir(parents=True)
    (data / "candidates").mkdir()
    (data / "canonical-main" / "checkpoints").mkdir(parents=True)
    carrier = control / "artifacts" / ("a" * 64)
    carrier.mkdir(parents=True)
    selected = {
        "selection_id": "b" * 32,
        "artifact": {"archive_sha256": "a" * 64,
                     "manifest_sha256": "c" * 64},
        "layout": "legacy",
        "roots": {"install_root": str(carrier), "resource_root": str(carrier),
                  "data_root": str(data), "runtime_root": str(run),
                  "config_root": str(run)},
        "task_name": "ISOLATED-P6-B1", "task_identity": "d" * 64,
        "port": 19191, "delegation_mode": "MANUAL",
        "projection_restore": False, "release_order": 1,
        "locator_path": str(tmp_path / "locator.json")}
    manager = install.Installation(control, scheduler=StoppedScheduler())
    v1 = {"version": install.VERSION, "owner_sid": "synthetic-owner",
          "current": selected, "pending": None, "release_floor": 1}
    with manager.locked():
        manager.save(v1, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    manager.establish_guard()
    path = control / install.RECORD
    opened = manager.migrate_v3_state(
        expected_control_sha256=install.artifacts.digest_bytes(path.read_bytes()))
    manager.recover_v3_migration(
        expected_operation_id=opened["operation_id"],
        expected_control_sha256=install.artifacts.digest_bytes(path.read_bytes()))
    assert install.classify_control_record(manager.read()) == "V3_PRISTINE"
    return manager, path


def proof(manager):
    record = manager.read()
    vector, captured, _ = generations._w1_sources(record["current"], manager.root)
    raw = captured[str(manager.root / install.RECORD)]
    core = dict(record, accepted_baseline=None)
    result = {
        "proof_schema_version": generations.W1_PROOF_VERSION,
        "compatibility": "COMPATIBLE", "reason_code": "READERS_CONFIRMED",
        "observed_state_identity_vector": vector,
        "reader_capability_identity": "e" * 64,
        "control_preimage_raw_sha256": install.artifacts.digest_bytes(raw),
        "control_core_sha256": install.artifacts.digest_bytes(
            install._canonical_record_bytes(core)),
        "selection_id": record["current"]["selection_id"],
        "selected_generation_id": "f" * 64,
        "observation_created_at": "2026-09-23T00:00:00Z",
        "minimum_readable_generation": None,
    }
    result["observation_token"] = generations.w1_proof_token(result)
    generations.validate_w1_proof(result)
    return result


def accept(manager, candidate, **extra):
    return manager.accept_w2_control(
        w1_proof=candidate,
        expected_control_sha256=candidate["control_preimage_raw_sha256"],
        expected_selection_id=candidate["selection_id"],
        expected_generation_id=candidate["selected_generation_id"], **extra)


def refusal(code, fn):
    with pytest.raises(install.InstallationError) as failure:
        fn()
    assert failure.value.code == code


def test_pristine_acceptance_readback_replay_refresh_and_fence(world, monkeypatch):
    manager, path = world
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    first = proof(manager)
    original = manager.read()
    accepted = accept(manager, first)
    assert accepted["status"] == "CURRENTLY_VALID"
    assert install.classify_control_record(manager.read()) == "V3_ACCEPTED_CONTROL"
    assert manager.read()["accepted_baseline"]["accepted_operation_id"] == accepted[
        "accepted_operation_id"]
    assert accepted["control_sha256"] == install.artifacts.digest_bytes(path.read_bytes())
    assert {key: value for key, value in manager.read().items()
            if key != "accepted_baseline"} == {
                key: value for key, value in original.items()
                if key != "accepted_baseline"}
    assert manager.accepted_control_freshness()["status"] == "CURRENTLY_VALID"
    assert accept(manager, first, replay_operation_id=accepted["accepted_operation_id"])[
        "status"] == "IDEMPOTENT_PASS"
    refusal("W2_REPLAY_OPERATION_CONFLICT", lambda: accept(
        manager, first, replay_operation_id="1" * 32))
    refusal(install.V3_ACCEPTED_CONTROL_OPERATION_NOT_ENABLED,
            lambda: install.require_v1_or_v2_control(manager.read()))
    second = proof(manager)
    refreshed = accept(manager, second, refresh=True)
    assert refreshed["status"] == "CURRENTLY_VALID"
    assert refreshed["accepted_operation_id"] != accepted["accepted_operation_id"]
    assert {key: value for key, value in manager.read().items()
            if key != "accepted_baseline"} == {
                key: value for key, value in original.items()
                if key != "accepted_baseline"}


@pytest.mark.parametrize("field", ["contract_version", "accepted_operation_id",
                                   "w1_proof", "generation_state"])
def test_malformed_accepted_baseline_is_invalid(world, monkeypatch, field):
    manager, _ = world
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    accept(manager, proof(manager))
    changed = copy.deepcopy(manager.read())
    if field == "w1_proof":
        changed["accepted_baseline"][field]["observation_token"] = "0" * 64
    elif field == "generation_state":
        changed["accepted_baseline"][field]["active_generation_id"] = "0" * 64
    else:
        changed["accepted_baseline"][field] = "unknown"
    with pytest.raises(install.InstallationError):
        install.validate_accepted_v3_control_record(changed)


def with_layout(selected, layout, parent):
    shape = copy.deepcopy(selected)
    shape["layout"] = layout
    if layout == "split_setup":
        state = parent / "split_state"
        shape["roots"].update(data_root=str(state / "data"),
                              runtime_root=str(state / "run"),
                              config_root=str(state / "config"))
        (state / "run").mkdir(parents=True, exist_ok=True)
        (state / "config").mkdir(parents=True, exist_ok=True)
        (state / "data" / "canonical-main" / "checkpoints").mkdir(
            parents=True, exist_ok=True)
    return shape


def test_stale_unknown_and_caller_mismatch_make_zero_write(world, monkeypatch):
    manager, path = world
    observed = proof(manager)
    original = path.read_bytes()
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: {"compatibility": "UNKNOWN",
                                          "reason_code": "SOURCE_UNAVAILABLE"})
    refusal("W1_UNKNOWN_OR_INCOMPATIBLE", lambda: accept(manager, observed))
    assert path.read_bytes() == original
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    refusal("W1_PROOF_INPUT_CONFLICT", lambda: manager.accept_w2_control(
        w1_proof=observed, expected_control_sha256="0" * 64,
        expected_selection_id=observed["selection_id"],
        expected_generation_id=observed["selected_generation_id"]))
    assert path.read_bytes() == original


@pytest.mark.parametrize("layout", ["legacy", "split_setup"])
def test_candidate_authority_uses_layout_binding_and_mutation_stales(world, layout):
    manager, _ = world
    selected = with_layout(manager.read()["current"], layout, manager.root.parent)
    binding = install.production_binding(selected)
    store = pathlib.Path(binding["path"])
    store.parent.mkdir(parents=True, exist_ok=True)
    first, _, _ = generations._w1_sources(selected, manager.root)
    candidate = next(item for item in first if item["source_kind"] == "CANDIDATE_STORE")
    assert candidate["resolved_authoritative_path"] == binding["path"]
    assert candidate["lock_root"] == binding["lock_root"]
    assert candidate["existence"] == "ABSENT"
    store.write_bytes(b"{}\n")
    second, _, _ = generations._w1_sources(selected, manager.root)
    assert first != second
    old = second
    store.write_bytes(b"{}\n")
    rewritten, _, _ = generations._w1_sources(selected, manager.root)
    assert old != rewritten
    replacement = store.with_suffix(".replacement")
    replacement.write_bytes(store.read_bytes())
    replacement.replace(store)
    replaced, _, _ = generations._w1_sources(selected, manager.root)
    assert rewritten != replaced


def test_layout_transition_changes_routing_even_with_same_bytes(world):
    manager, _ = world
    selected = manager.read()["current"]
    vectors = []
    for layout in ("legacy", "split_setup", "legacy"):
        shape = with_layout(selected, layout, manager.root.parent)
        binding = install.production_binding(shape)
        store = pathlib.Path(binding["path"])
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_bytes(b"{}\n")
        vector, _, _ = generations._w1_sources(shape, manager.root)
        vectors.append(vector)
    assert vectors[0] != vectors[1]
    assert vectors[1] != vectors[2]


def test_canonical_append_stales_and_consumer_rechecks(world, monkeypatch):
    manager, path = world
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    first = proof(manager)
    accept(manager, first)
    journal = pathlib.Path(manager.read()["current"]["roots"]["data_root"])
    journal = journal / "canonical-main" / "events.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"sequence_number": 1,
                                   "event_digest": "a" * 64}) + "\n")
    assert manager.accepted_control_freshness()["status"] == "STALE"
    assert path.exists()


def test_precommit_source_race_refuses_without_write(world, monkeypatch):
    manager, path = world
    old = proof(manager)
    candidate = pathlib.Path(install.production_binding(
        manager.read()["current"])["path"])
    candidate.write_bytes(b"{}\n")
    before = path.read_bytes()
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    refusal("W1_PROOF_STALE", lambda: accept(manager, old))
    assert path.read_bytes() == before


def test_postcommit_source_race_keeps_history_but_no_authority(world, monkeypatch):
    manager, path = world
    initial = proof(manager)
    candidate = pathlib.Path(install.production_binding(
        manager.read()["current"])["path"])
    original_save = manager.save

    def write_then_change(*args, **kwargs):
        result = original_save(*args, **kwargs)
        candidate.write_bytes(b"{}\n")
        return result

    monkeypatch.setattr(manager, "save", write_then_change)
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    outcome = accept(manager, initial)
    assert outcome["status"] == "STALE_AFTER_COMMIT"
    assert install.classify_control_record(manager.read()) == "V3_ACCEPTED_CONTROL"
    assert manager.accepted_control_freshness()["status"] == "STALE"
    assert outcome["control_sha256"] == install.artifacts.digest_bytes(path.read_bytes())


def test_source_race_after_precheck_before_control_commit_is_stale(
        world, monkeypatch):
    manager, _ = world
    initial = proof(manager)
    candidate = pathlib.Path(install.production_binding(
        manager.read()["current"])["path"])
    original_save = manager.save

    def change_then_write(*args, **kwargs):
        candidate.write_bytes(b"{}\n")
        return original_save(*args, **kwargs)

    monkeypatch.setattr(manager, "save", change_then_write)
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    assert accept(manager, initial)["status"] == "STALE_AFTER_COMMIT"
    assert manager.accepted_control_freshness()["status"] == "STALE"


def test_refresh_intent_cannot_change_guard_or_selection(world, monkeypatch):
    manager, path = world
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    accept(manager, proof(manager))
    old = path.read_bytes()
    for changed_field in ("guard", "current"):
        proposed = copy.deepcopy(manager.read())
        proposed["accepted_baseline"]["accepted_operation_id"] = "1" * 32
        if changed_field == "guard":
            proposed["guard"]["mode"] = "V2_WRITABLE"
        else:
            proposed["current"]["selection_id"] = "1" * 32
        with manager.locked(), pytest.raises(install.InstallationError):
            manager.save(proposed,
                         intent=install.WriteIntent.W2_ACCEPTED_CONTROL_REFRESH,
                         expected_control_sha256=install.artifacts.digest_bytes(old))
        assert path.read_bytes() == old


def test_reader_identity_change_stales_proof_and_use(world, monkeypatch):
    manager, path = world
    initial = proof(manager)
    def changed(selected):
        result = proof(selected)
        result["reader_capability_identity"] = "9" * 64
        result["observation_token"] = generations.w1_proof_token(result)
        return result
    monkeypatch.setattr(generations, "observe_w1_compatibility", changed)
    before = path.read_bytes()
    refusal("W1_PROOF_STALE", lambda: accept(manager, initial))
    assert path.read_bytes() == before
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    accept(manager, proof(manager))
    monkeypatch.setattr(generations, "observe_w1_compatibility", changed)
    assert manager.accepted_control_freshness()["status"] == "STALE"


def test_observation_never_uses_static_readability_label(world, monkeypatch):
    manager, _ = world
    monkeypatch.setattr(generations, "_w1_run_reader",
                        lambda selection, captured: (_ for _ in ()).throw(
                            generations.GenerationConvergenceError(
                                "W1_CARRIER_INVALID")))
    observed = generations.observe_w1_compatibility(manager)
    assert observed["compatibility"] == "UNKNOWN"
    assert observed["reason_code"] == "CARRIER_INVALID"


def test_unavailable_source_identity_is_unknown(world, monkeypatch):
    manager, _ = world
    def unavailable(path, *, directory=False):
        raise install.windows.WindowsInstallationError(
            "W1_SOURCE_IDENTITY_UNAVAILABLE")
    monkeypatch.setattr(install.windows, "monotonic_file_identity", unavailable)
    observed = generations.observe_w1_compatibility(manager)
    assert observed["compatibility"] == "UNKNOWN"


def test_isolated_actual_reader_distinguishes_readable_and_corrupt_snapshot(tmp_path):
    snapshot = tmp_path / "snapshot"
    (snapshot / "canonical-main" / "checkpoints").mkdir(parents=True)
    (snapshot / "config").mkdir()
    store = snapshot / "candidates.jsonl"
    CandidateStore(store).create(
        candidate_type="RUNTIME_OBSERVATION", project_id="project:sandbox-alpha",
        room_id="room:sandbox-alpha", claim="W1 physical snapshot",
        claim_domain="INTERPRETATION", evidence={"source": "synthetic"},
        intake_source={"source_store": "INGESTION_ENVELOPE_STORE",
                       "fetch": {"ingestion_id": "ING-W1",
                                 "report_id": "EFR-W1"}})
    def read():
        run = subprocess.run(
            [sys.executable, "-I", "-B", "-c", generations._W1_READER_SCRIPT,
             str(ROOT), str(snapshot)], capture_output=True, text=True,
            timeout=60, check=True)
        return json.loads(run.stdout)
    assert read()["status"] == "READABLE"
    assert read()["candidate_count"] == 1
    store.write_bytes(b"broken candidate bytes\n")
    assert read()["status"] == "UNREADABLE"


def test_candidate_compaction_preserves_logical_state_but_stales_vector(
        world, monkeypatch):
    manager, _ = world
    selected = manager.read()["current"]
    store = pathlib.Path(install.production_binding(selected)["path"])
    monkeypatch.setattr(install, "candidate_mutation_context", lambda path: None)
    CandidateStore(store).create(
        candidate_type="RUNTIME_OBSERVATION", project_id="project:sandbox-alpha",
        room_id="room:sandbox-alpha", claim="W1 compaction",
        claim_domain="INTERPRETATION", evidence={"source": "synthetic"},
        intake_source={"source_store": "INGESTION_ENVELOPE_STORE",
                       "fetch": {"ingestion_id": "ING-W1-COMPACTION",
                                 "report_id": "EFR-W1-COMPACTION"}})
    logical_before = CandidateStore(store, read_only=True).all()
    before, _, _ = generations._w1_sources(selected, manager.root)
    flattened = flatten_bytes(store.read_bytes())
    replacement = store.with_suffix(".compacted")
    replacement.write_bytes(flattened)
    replacement.replace(store)
    assert CandidateStore(store, read_only=True).all() == logical_before
    after, _, _ = generations._w1_sources(selected, manager.root)
    assert before != after


def test_replay_requires_same_exact_preimage_and_product_owned_id(world, monkeypatch):
    manager, path = world
    monkeypatch.setattr(generations, "observe_w1_compatibility",
                        lambda selected: proof(selected))
    first = proof(manager)
    accepted = accept(manager, first)
    durable = path.read_bytes()
    with pytest.raises(TypeError):
        manager.accept_w2_control(
            w1_proof=first, expected_control_sha256=first[
                "control_preimage_raw_sha256"],
            expected_selection_id=first["selection_id"],
            expected_generation_id=first["selected_generation_id"],
            operation_id="1" * 32)
    refusal("W1_PROOF_INPUT_CONFLICT", lambda: manager.accept_w2_control(
        w1_proof=first, expected_control_sha256="0" * 64,
        expected_selection_id=first["selection_id"],
        expected_generation_id=first["selected_generation_id"],
        replay_operation_id=accepted["accepted_operation_id"]))
    assert path.read_bytes() == durable
