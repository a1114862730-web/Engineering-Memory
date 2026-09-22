"""Deterministic production fence attacks against isolated, synthetic stores."""
import copy
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import installation as install
from console_runtime import candidate_store as module
from runtime.writer_lock import WriterLock


def make_control(tmp_path, monkeypatch):
    root = tmp_path / "control"
    root.mkdir()
    data = tmp_path / "product"
    run = data / "console" / "run"
    run.mkdir(parents=True)
    artifact = root / "artifacts" / ("a" * 64)
    artifact.mkdir(parents=True)
    selected = {"selection_id": "b" * 32, "artifact": {"archive_sha256": "a" * 64,
        "manifest_sha256": "c" * 64}, "layout": "legacy",
        "roots": {"install_root": str(artifact), "resource_root": str(artifact),
            "data_root": str(data), "runtime_root": str(run), "config_root": str(run)},
        "task_name": "ISOLATED-TASK", "task_identity": "d" * 64, "port": 19191,
        "delegation_mode": "MANUAL", "projection_restore": False,
        "release_order": 1, "locator_path": str(tmp_path / "locator.json")}
    record = {"version": install.VERSION, "owner_sid": "synthetic-owner", "current": selected,
              "pending": None, "release_floor": 1}
    monkeypatch.setattr(install.windows, "current_sid", lambda: "synthetic-owner")
    monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    monkeypatch.setenv("EMH_CONTROL_ROOT", str(root))
    manager = install.Installation(root, scheduler=object())
    # C2A: the control record is only persisted by its sole sanctioned writer,
    # which asserts that this execution context owns the installation lock.
    with manager.locked():
        manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    return manager, run / "candidates.jsonl", record


def plant_control(manager, record, *, intent=None, **kwargs):
    """Plant a control-record IMAGE for setup.

    C2B note: these suites need control records in states that no single product
    transition produces (an arbitrary guard mode, a frozen revision, a synthetic
    pending).  Routing such a plant through the sanctioned writer is impossible by
    design now that the writer enforces transition authority -- and it was always the
    wrong seam, because these tests then exercise the CANDIDATE STORE, not the writer.

    So the default plants the image directly.  That is not a weakened contract:

    * the C2A capability is untouched -- this helper never obtains, forges or
      monkeypatches it, and `atomic_record` still refuses a direct authoritative write
      (the frozen C2A suite proves it);
    * a caller that DOES want the sanctioned writer passes `intent=...`, and the write
      then goes through `save()` with all of C2B's authority checks intact.

    Writer-level behaviour is covered by the C2A suite, the C2B policy/attack suites and
    the real-CLI migration suite.
    """
    if intent is not None:
        with manager.locked():
            return manager.save(record, intent=intent, **kwargs)
    manager.root.mkdir(parents=True, exist_ok=True)
    body = json.dumps(record, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8") + b"\n"
    (manager.root / install.RECORD).write_bytes(body)
    return record


@pytest.fixture
def control(tmp_path, monkeypatch):
    return make_control(tmp_path, monkeypatch)


def writable(manager):
    """A V2 record in V2_WRITABLE, for suites whose SUBJECT is the Candidate Store.

    C2B: `establish_guard()` is a real product transition and still runs through the
    sanctioned writer; the mode override on top of it is a synthetic setup state that no
    single transition produces, so the resulting image is planted (see plant_control).
    """
    record = manager.establish_guard()
    record["guard"]["mode"] = "V2_WRITABLE"
    plant_control(manager, record)
    return record


def create(store):
    return store.create(candidate_type="RUNTIME_OBSERVATION", project_id="project:fixture",
        room_id="room:fixture", claim="synthetic", claim_domain="INTERPRETATION",
        evidence={"source": "synthetic"}, intake_source={"source_store": "fixture"})


def open_first_write(manager, path, fingerprint="f" * 64):
    record = writable(manager)
    if not path.exists():
        path.write_bytes(b"")
    record["pending"] = {"id": "e" * 32, "kind": "rollout", "stage": "first_write_admission_open",
        "before": copy.deepcopy(record["current"]), "target": copy.deepcopy(record["current"]),
        "retirement": {"first_write": {"rollout_operation_id": "e" * 32,
            "expected_request_fingerprint": fingerprint, "bound_attempt_id": None,
            "receipt_id": None, "before_store_token": install.first_write_token(path)}}}
    # C2B: a synthetic rollout state that no single transition produces -- image plant.
    plant_control(manager, record)
    return record


def test_m7_previous_collision_and_bound_attempt_difference(control, monkeypatch):
    from runtime.jcs import canonical_json
    manager, path, _ = control
    writable(manager)
    monkeypatch.setattr(module, "now_iso", lambda: "2026-09-16T00:00:00.000Z")
    seed = create(module.CandidateStore(path))
    baseline = (canonical_json(seed) + "\n").encode()
    outcomes = []
    for _ in range(2):
        path.write_bytes(baseline)
        module.CandidateStore(path).update(seed["candidate_id"], status="READY_FOR_REVIEW")
        outcomes.append((path.read_bytes(), module.CandidateStore(path).get(seed["candidate_id"])))
    assert outcomes[0] == outcomes[1]  # Frozen pre-repair observation collision.
    path.write_bytes(baseline)
    open_first_write(manager, path)
    with install.gateway_attempt_scope(path, {"audit_id": "AUDIT-A"}, "f" * 64, "EFR-A"):
        module.CandidateStore(path).update(seed["candidate_id"], status="READY_FOR_REVIEW")
        admitted = path.read_bytes()
        context = install._ATTEMPT.get()
        for key, wrong in (("audit_attempt_id", "AUDIT-B"), ("rollout_operation_id", "0" * 32),
                           ("request_fingerprint", "0" * 64)):
            token = install._ATTEMPT.set({**context, key: wrong})
            try:
                with pytest.raises(install.InstallationError, match="PRODUCTION_WRITE_BLOCKED"):
                    module.CandidateStore(path).update(seed["candidate_id"], status="READY_FOR_REVIEW")
            finally:
                install._ATTEMPT.reset(token)
            assert path.read_bytes() == admitted
        errors = []
        def direct():
            try:
                create(module.CandidateStore(path))
            except install.InstallationError as exc:
                errors.append(exc.code)
        thread = threading.Thread(target=direct)
        thread.start(); thread.join(5)
        assert errors == ["PRODUCTION_WRITE_BLOCKED"]
        assert path.read_bytes() == admitted
    assert install._ATTEMPT.get() is None
    assert manager.read()["guard"]["mode"] == "WRITE_BLOCKED"
    with pytest.raises(install.InstallationError, match="ALREADY_BOUND"):
        with install.gateway_attempt_scope(path, {"audit_id": "AUDIT-B"}, "f" * 64, "EFR-A"):
            pytest.fail("second attempt admitted")


def test_m7_unresolved_partial_tail_preserves_bytes(control):
    manager, path, _ = control
    open_first_write(manager, path)
    with install.gateway_attempt_scope(path, {"audit_id": "AUDIT-A"}, "f" * 64, "EFR-A"):
        create(module.CandidateStore(path))
        with path.open("ab") as handle:
            handle.write(b'{"_candidate_store_record":')
        forensic = path.read_bytes()
        with pytest.raises(module.CandidateStoreReadOnlyError, match="EXPLICIT_RECOVERY"):
            create(module.CandidateStore(path))
        assert path.read_bytes() == forensic


def test_m7_identical_attempts_have_single_durable_winner(control):
    from concurrent.futures import ThreadPoolExecutor
    manager, path, _ = control
    open_first_write(manager, path)
    barrier = threading.Barrier(2)
    def submit(identity):
        barrier.wait()
        try:
            with install.gateway_attempt_scope(path, {"audit_id": identity}, "f" * 64, "EFR-A"):
                create(module.CandidateStore(path))
            return "ADMITTED"
        except (install.InstallationError, install.WriterAlreadyActiveError) as exc:
            return getattr(exc, "code", "OPERATION_LOCK_BUSY")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(submit, ["AUDIT-A", "AUDIT-B"]))
    assert outcomes.count("ADMITTED") == 1
    assert len(path.read_bytes().splitlines()) == 1


@pytest.mark.parametrize("effect", ["not-bound", "bound", "physical", "unexpected", "partial"])
def test_m7_crash_effect_classification(control, effect):
    from console_runtime.audit import GatewayAudit
    manager, path, _ = control
    open_first_write(manager, path)
    if effect == "not-bound":
        assert manager.first_write_effect(manager.read()) == "ATTEMPT_NOT_BOUND"
        return
    audit = GatewayAudit(run_dir=path.parent)
    intent = audit.begin(action="receipt.submit", project={}, scope={}, input_reference="receipt:EFR-A",
        policy={}, canonical_before={})
    with install.gateway_attempt_scope(path, intent, "f" * 64, "EFR-A"):
        if effect != "bound":
            module.CandidateStore(path).create(candidate_type="RUNTIME_OBSERVATION",
                project_id="project:fixture", room_id="room:fixture", claim="physical",
                claim_domain="INTERPRETATION", evidence={"content_hash": "f" * 64},
                intake_source={"fetch": {"report_id": "EFR-A" if effect != "unexpected" else "EFR-B"}})
        if effect == "partial":
            with path.open("ab") as handle: handle.write(b'{"_candidate_store_record":')
        # The request may die before its response/outcome audit is published.
    assert manager.first_write_effect(manager.read()) == {
        "bound": "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT", "physical": "ATTEMPT_BOUND_PHYSICAL_EFFECT",
        "unexpected": "UNEXPECTED_COMPETING_EFFECT", "partial": "UNKNOWN_EFFECT"}[effect]


def test_m7_copied_context_cannot_authorize_different_thread_or_task(control):
    import asyncio
    import contextvars
    manager, path, _ = control
    open_first_write(manager, path)
    with install.gateway_attempt_scope(path, {"audit_id": "AUD-A"}, "f" * 64, "EFR-A"):
        errors = []
        def attack():
            try: create(module.CandidateStore(path))
            except install.InstallationError as exc: errors.append(exc.code)
        inherited = contextvars.copy_context()
        thread = threading.Thread(target=lambda: inherited.run(attack))
        thread.start(); thread.join(5)
        async def async_attack(): attack()
        asyncio.run(async_attack())
        assert errors == ["PRODUCTION_WRITE_BLOCKED", "PRODUCTION_WRITE_BLOCKED"]
        assert path.read_bytes() == b""


@pytest.mark.parametrize("write", [False, True])
def test_m7_bound_attempt_survives_real_process_exit(control, write):
    import subprocess
    from console_runtime.audit import GatewayAudit
    manager, path, _ = control
    open_first_write(manager, path)
    intent = GatewayAudit(run_dir=path.parent).begin(action="receipt.submit", project={}, scope={},
        input_reference="receipt:EFR-A", policy={}, canonical_before={})
    script = '''import os,sys
from contextlib import nullcontext
sys.path.insert(0, sys.argv[1])
from console_runtime import installation as install
from console_runtime.candidate_store import CandidateStore
install.windows.current_sid = lambda: "synthetic-owner"
install.windows.path_guard = lambda path: nullcontext()
path, attempt, write = sys.argv[2:]
with install.gateway_attempt_scope(path, {"audit_id":attempt}, "f"*64, "EFR-A"):
    if write == "yes":
        CandidateStore(path).create(candidate_type="RUNTIME_OBSERVATION", project_id="project:fixture", room_id="room:fixture", claim="isolated crash", claim_domain="INTERPRETATION", evidence={"content_hash":"f"*64}, intake_source={"fetch":{"report_id":"EFR-A"}})
    os._exit(73)
'''
    result = subprocess.run([sys.executable, "-B", "-c", script,
        str(Path(__file__).resolve().parents[2] / "console"), str(path), intent["audit_id"], "yes" if write else "no"],
        timeout=15, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    # Process exit bypassed context cleanup; the binding itself prevents reuse.
    record = manager.read()
    assert record["guard"]["mode"] == "V2_WRITABLE"
    assert record["pending"]["stage"] == "first_write_attempt_bound"
    assert manager.first_write_effect(record) == (
        "ATTEMPT_BOUND_PHYSICAL_EFFECT" if write else "ATTEMPT_BOUND_NO_PHYSICAL_EFFECT")
    with pytest.raises(install.InstallationError, match="WRITE_BLOCKED"):
        create(module.CandidateStore(path))
    with pytest.raises(install.InstallationError, match="ALREADY_BOUND"):
        with install.gateway_attempt_scope(path, {"audit_id": "AUD-SECOND"}, "f" * 64, "EFR-A"):
            pytest.fail("crashed attempt was reused")
    manager.block_writes()


def test_stage_a_guard_absent_and_alternate_path(control):
    manager, path, _ = control
    with pytest.raises(install.InstallationError, match="PRODUCTION_GUARD_NOT_ESTABLISHED"):
        create(module.CandidateStore(path))
    assert not path.exists()
    alternate = path.parents[2] / "candidates" / "candidates.jsonl"
    with pytest.raises(install.InstallationError, match="ALTERNATE_PRODUCTION"):
        create(module.CandidateStore(alternate))


def test_minimal_environment_explicit_scratch_routes(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "EMH_CONTROL_ROOT",
                "EMH_INSTALL_ROOT", "EMH_DATA_ROOT", "EMH_RUNTIME_ROOT", "EMH_CONFIG_ROOT"):
        monkeypatch.delenv(key, raising=False)
    for variable, leaf in (("EMH_CANONICAL_ROOT", "canonical"), ("EMH_RUN_DIR", "run"),
                           ("EMH_READMODEL_DIR", "readmodel")):
        route = tmp_path / "scratch" / leaf
        route.mkdir(parents=True)
        monkeypatch.setenv(variable, str(route))
    profile = tmp_path / "synthetic-profile"
    profile.mkdir()
    monkeypatch.setattr(install.windows, "current_profile_directory", lambda: profile)
    path = tmp_path / "scratch" / "run" / "candidates.jsonl"
    assert create(module.CandidateStore(path))["candidate_id"]
    alias = tmp_path / "linked-copy.jsonl"
    os.link(path, alias)
    before = path.read_bytes()
    with pytest.raises(install.InstallationError, match="STORE_PATH_ALIAS_REJECTED"):
        create(module.CandidateStore(path))
    assert path.read_bytes() == alias.read_bytes() == before


@pytest.mark.parametrize("relative", ["product/console/run/candidates.jsonl", "state/data/candidates/candidates.jsonl", "unknown.jsonl"])
def test_minimal_environment_unresolved_role_denies(tmp_path, monkeypatch, relative):
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "EMH_CONTROL_ROOT",
                "EMH_CANONICAL_ROOT", "EMH_RUN_DIR", "EMH_READMODEL_DIR"):
        monkeypatch.delenv(key, raising=False)
    def unavailable():
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr(install.windows, "current_profile_directory", unavailable)
    path = tmp_path / relative
    with pytest.raises(install.InstallationError, match="PRODUCTION_CONTROL_UNAVAILABLE"):
        create(module.CandidateStore(path))
    assert not path.exists()


def test_minimal_environment_explicit_control_consumed_exactly(control, monkeypatch):
    manager, path, _ = control
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(install, "default_control_root", lambda: pytest.fail("explicit root takes priority"))
    writable(manager)
    assert install.candidate_mutation_context(path)["control_root"] == str(manager.root)
    assert create(module.CandidateStore(path))["candidate_id"]


@pytest.mark.parametrize("guard", ["absent", "blocked"])
def test_minimal_environment_known_production_stays_fenced(control, monkeypatch, guard):
    manager, path, _ = control
    for key in ("HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH"):
        monkeypatch.delenv(key, raising=False)
    if guard == "blocked":
        manager.establish_guard()
    expected = "PRODUCTION_GUARD_NOT_ESTABLISHED" if guard == "absent" else "PRODUCTION_WRITE_BLOCKED"
    with pytest.raises(install.InstallationError, match=expected):
        create(module.CandidateStore(path))
    assert not path.exists()


def test_explicit_scratch_routes_do_not_bypass_known_installation(control, monkeypatch):
    manager, path, _ = control
    monkeypatch.delenv("EMH_CONTROL_ROOT")
    monkeypatch.setattr(install, "default_control_root", lambda: manager.root)
    data = path.parents[2]
    for variable, leaf in (("EMH_CANONICAL_ROOT", "canonical"), ("EMH_RUN_DIR", "run"),
                           ("EMH_READMODEL_DIR", "readmodel")):
        (data / leaf).mkdir(exist_ok=True)
        monkeypatch.setenv(variable, str(data / leaf))
    with pytest.raises(install.InstallationError, match="ALTERNATE_PRODUCTION_STORE_DENIED"):
        create(module.CandidateStore(data / "run" / "candidates.jsonl"))


@pytest.mark.parametrize("root", ["", "relative", "missing", "corrupt"])
def test_explicit_invalid_control_denies_scratch(tmp_path, monkeypatch, root):
    value = str(tmp_path / root) if root in ("missing", "corrupt") else root
    if root == "corrupt":
        Path(value).mkdir()
        (Path(value) / install.RECORD).write_bytes(b"{")
        monkeypatch.setattr(install.windows, "path_guard", lambda path: nullcontext())
    monkeypatch.setenv("EMH_CONTROL_ROOT", value)
    with pytest.raises(install.InstallationError):
        create(module.CandidateStore(tmp_path / "scratch.jsonl"))
    assert not (tmp_path / "scratch.jsonl").exists()


def test_production_ignores_caller_lock_and_compaction_file_id(control, tmp_path, monkeypatch):
    manager, path, _ = control
    writable(manager)
    other = tmp_path / "wrong-lock"
    store = module.CandidateStore(path, lock_root=other)
    first = create(store)
    assert not other.exists()
    assert (path.parent / (".%s.lock" % path.name) / "writer.lock").exists()
    before = path.stat().st_ino
    monkeypatch.setattr(store, "_compact_if_needed", store._compact)
    store.update(first["candidate_id"], status="FAILED")
    assert path.stat().st_ino != before
    assert install.candidate_mutation_context(path)["lock_root"] == str(path.parent / ".candidates.jsonl.lock")


@pytest.mark.parametrize("identity", [False, None])
def test_case_collision_identity_or_absence_denies(control, monkeypatch, identity):
    manager, path, _ = control
    writable(manager)
    path.write_bytes(b"")
    alternate = path.with_name("CANDIDATES.jsonl")
    monkeypatch.setattr(install.windows, "same_file_identity", lambda *args: identity)
    monkeypatch.setattr(install.windows, "path_key", lambda value: os.path.abspath(value).lower())
    with pytest.raises(install.InstallationError, match="AMBIGUOUS_PRODUCTION_PATH"):
        install.candidate_mutation_context(alternate)


def test_case_variant_and_relative_alias_use_selected_lock(control, monkeypatch):
    manager, path, _ = control
    writable(manager)
    path.write_bytes(b"")
    monkeypatch.chdir(path.parent)
    relative = Path("candidates.jsonl")
    assert install.candidate_mutation_context(relative)["path"] == str(path)
    variant = path.with_name("CANDIDATES.jsonl")
    if os.name == "nt":
        assert os.path.samefile(path, variant)
        assert install.candidate_mutation_context(variant) == install.candidate_mutation_context(path)


def test_production_hardlink_uses_one_authoritative_path_and_lock(control, tmp_path, monkeypatch):
    manager, path, _ = control
    writable(manager)
    first = create(module.CandidateStore(path))
    alias = tmp_path / "alias.jsonl"
    os.link(path, alias)
    assert install.candidate_mutation_context(alias) == install.candidate_mutation_context(path)
    store = module.CandidateStore(alias, lock_root=tmp_path / "wrong-lock")
    before_alias = alias.read_bytes()
    monkeypatch.setattr(store, "_compact_if_needed", store._compact)
    store.update(first["candidate_id"], status="FAILED")
    assert store._path == str(path)
    assert alias.read_bytes() == before_alias
    assert module.CandidateStore(path).get(first["candidate_id"])["status"] == "FAILED"
    assert not (tmp_path / "wrong-lock").exists()
    assert not (tmp_path / ".alias.jsonl.lock").exists()


def test_file_identity_errors_deny(control, monkeypatch):
    manager, path, _ = control
    writable(manager)
    def unknown(*args):
        raise install.windows.WindowsInstallationError("AMBIGUOUS_PRODUCTION_PATH")
    monkeypatch.setattr(install.windows, "same_file_identity", unknown)
    with pytest.raises(install.windows.WindowsInstallationError, match="AMBIGUOUS_PRODUCTION_PATH"):
        install.candidate_mutation_context(path)


@pytest.mark.skipif(os.name != "nt", reason="Windows directory case-sensitive integration gate")
def test_real_case_sensitive_collision_denied(control):
    import subprocess
    manager, path, _ = control
    writable(manager)
    result = subprocess.run(["fsutil.exe", "file", "setCaseSensitiveInfo", str(path.parent), "enable"],
        capture_output=True, text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        pytest.skip("PLATFORM_CASE_SENSITIVE_INTEGRATION_GATE_UNAVAILABLE: " + result.stdout.strip())
    path.write_bytes(b"")
    alternate = path.with_name("CANDIDATES.jsonl")
    alternate.write_bytes(b"distinct")
    assert not os.path.samefile(path, alternate)
    assert install.windows.same_file_identity(path, alternate) is False
    with pytest.raises(install.InstallationError, match="AMBIGUOUS_PRODUCTION_PATH"):
        install.candidate_mutation_context(alternate)


@pytest.mark.skipif(os.name != "nt", reason="Windows junction refusal")
def test_junction_alias_denied(control, tmp_path):
    import _winapi
    manager, path, _ = control
    writable(manager)
    junction = tmp_path / "junction"
    _winapi.CreateJunction(str(path.parent), str(junction))
    try:
        with pytest.raises(install.InstallationError, match="STORE_PATH_ALIAS_REJECTED"):
            install.candidate_mutation_context(junction / path.name)
    finally:
        junction.rmdir()


@pytest.mark.parametrize("mode", ["WRITE_BLOCKED", "LEGACY_ACTIVE", "RECOVERY_REQUIRED"])
def test_blocked_modes_deny_before_data_io(control, monkeypatch, mode):
    manager, path, _ = control
    record = writable(manager)
    create(module.CandidateStore(path))
    before = path.read_bytes()
    record["guard"]["mode"] = mode
    # C2B: this parametrisation walks the record into three modes, only one of which a single
    # product transition produces from here -- so the fixture plants the image rather than
    # asking the writer to authorize a transition the product does not have.
    plant_control(manager, record)
    store = module.CandidateStore(path)
    monkeypatch.setattr(store, "_load", lambda: pytest.fail("load before precheck"))
    with pytest.raises(install.InstallationError, match="PRODUCTION_WRITE_BLOCKED"):
        create(store)
    assert path.read_bytes() == before


@pytest.mark.parametrize("tail", [False, True])
def test_block_after_precheck_prevents_recovery_compaction_and_business(control, monkeypatch, tail):
    manager, path, _ = control
    writable(manager)
    store = module.CandidateStore(path)
    create(store)
    if tail:
        with path.open("ab") as handle:
            handle.write(module._CHAINED_RECORD_PREFIX)
    else:
        monkeypatch.setattr(module, "_COMPACTION_DELTA_RECORDS", 1)
    store._load()
    assert store._partial_tail if tail else store._delta_records >= module._COMPACTION_DELTA_RECORDS
    before = path.read_bytes()
    entered, proceed = threading.Event(), threading.Event()
    original = store._acquire_process_lock
    def delayed():
        entered.set()
        assert proceed.wait(5)
        return original()
    monkeypatch.setattr(store, "_acquire_process_lock", delayed)
    calls = {"truncate": 0, "compact": 0, "business": 0}
    monkeypatch.setattr(store, "_truncate_partial_tail", lambda: calls.__setitem__("truncate", calls["truncate"] + 1))
    monkeypatch.setattr(store, "_compact_if_needed", lambda: calls.__setitem__("compact", calls["compact"] + 1))
    errors = []
    def writer():
        try:
            with store._mutation():
                calls["business"] += 1
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=writer)
    thread.start()
    assert entered.wait(5)
    record = manager.read()
    record["guard"]["mode"] = "WRITE_BLOCKED"
    record["guard"]["revision"] += 1
    # C2B: fenced-record setup for the concurrency probe -- image plant.
    plant_control(manager, record)
    proceed.set()
    thread.join(5)
    assert not thread.is_alive()
    assert len(errors) == 1 and isinstance(errors[0], install.InstallationError)
    assert calls == {"truncate": 0, "compact": 0, "business": 0}
    assert path.read_bytes() == before


def test_admitted_writer_drains_only_after_same_lock_released(control, monkeypatch):
    manager, path, _ = control
    writable(manager)
    store = module.CandidateStore(path)
    admitted, finish, published, drained = (threading.Event() for _ in range(4))
    errors = []
    old_truncate = store._truncate_partial_tail
    def pause_after_admission():
        admitted.set()
        assert finish.wait(5)
        old_truncate()
    monkeypatch.setattr(store, "_truncate_partial_tail", pause_after_admission)
    save = manager.save
    def publish(record, **kwargs):
        save(record, **kwargs)
        published.set()
    monkeypatch.setattr(manager, "save", publish)
    def writer():
        try:
            create(store)
        except Exception as exc:
            errors.append(exc)
    def block():
        try:
            manager.block_writes()
            drained.set()
        except Exception as exc:
            errors.append(exc)
    thread = threading.Thread(target=writer)
    thread.start()
    assert admitted.wait(5)
    blocker = threading.Thread(target=block)
    blocker.start()
    assert published.wait(5)
    assert not drained.is_set()
    finish.set()
    thread.join(5)
    blocker.join(5)
    assert not errors and drained.is_set()
    assert len(module.CandidateStore(path, read_only=True).all()) == 1
    with pytest.raises(install.InstallationError, match="PRODUCTION_WRITE_BLOCKED"):
        create(store)
