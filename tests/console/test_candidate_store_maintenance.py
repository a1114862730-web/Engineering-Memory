"""Strict physical oracle, replacement effects, and real pre-V2 public writes."""
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_candidate_store_write_fence import plant_control  # noqa: E402  C2A helper


def test_m7_real_b9c_private_runtime_roundtrip(tmp_path, monkeypatch):
    import shutil
    import uuid
    from contextlib import contextmanager
    from console_runtime import installation as install
    from test_candidate_store_write_fence import (make_control, writable, create,
                                                  plant_control)
    from console_runtime.candidate_store import CandidateStore
    archive = os.environ.get("EMH_M7_B9C_ARCHIVE")
    if not archive:
        pytest.skip("explicit exact b9c archive required for private-runtime integration gate")
    archive = Path(archive)
    assert install.artifacts.digest_file(archive) == "f9292b6c92cd883b983e3f7101ee83771457b35c3ab57fb75ade3d36e5b465fe"
    manifest_digest = "ec47dfd70b0aa41d12dcbf29e8d41844029227292277095830ad81aa61fa0f10"
    real_sid = install.windows.current_sid()
    real_path_guard = install.windows.path_guard
    manager, path, _ = make_control(tmp_path, monkeypatch)
    writable(manager)
    create(CandidateStore(path))
    payload = maintenance.flatten_bytes(path.read_bytes())
    selection = manager.read()["current"]
    # The synthetic control owner is not a Windows SID; OS materialization uses
    # the real test-process SID without changing any host ACL outside the temp.
    monkeypatch.setattr(install.windows, "current_sid", lambda: real_sid)
    monkeypatch.setattr(install.windows, "path_guard", real_path_guard)
    # AppData is intentionally rejected by the production ACL contract. Use an
    # owned disposable user-root directory; never relax that contract for a test.
    @contextmanager
    def protected_temporary_root():
        directory = Path.home() / (".emh-m7-old-test-" + uuid.uuid4().hex)
        # Create protected at birth; inheriting then protecting a child is too late.
        install.windows.protect_new_directory(directory)
        try:
            yield directory
        finally:
            assert directory.parent == Path.home() and directory.name.startswith(".emh-m7-old-test-")
            shutil.rmtree(directory)
    with protected_temporary_root() as parent:
        root = install.artifacts.materialize(archive, archive_sha256=install.artifacts.digest_file(archive),
            manifest_sha256=manifest_digest, destination_parent=parent)
        selection["roots"]["install_root"] = selection["roots"]["resource_root"] = str(root)
        selection["artifact"] = {"archive_sha256": root.name, "manifest_sha256": manifest_digest}
        before = path.read_bytes()
        assert manager._real_old_gate(selection, payload)["status"] == "PASS"
        assert path.read_bytes() == before
        # Loading the current checkout instead of b9c must fail provenance/closure.
        (root / "console" / "console_runtime" / "candidate_store.py").write_bytes(b"# wrong current module")
        with pytest.raises(install.artifacts.ArtifactVerificationError):
            manager._real_old_gate(selection, payload)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))
from console_runtime import candidate_store_maintenance as maintenance
from console_runtime import candidate_store as store_module
from runtime.writer_lock import WriterLock

ROOT = Path(__file__).resolve().parents[2]
LEGACY = "b9c7e7af4f897c4753c4594625639e8a400c33a7"


@pytest.mark.parametrize("raw,expected", [
    (b'', maintenance.PURE_LEGACY),
    (b'{"candidate_id":"A"}\n', maintenance.PURE_LEGACY),
    (b'{"candidate_id":"A"}', maintenance.NONCANONICAL_LEGACY),
    (b'{"candidate_id":"A', maintenance.CORRUPT),
    (b'{"candidate_id":"A","x":{"z":1,"z":2}}\n', maintenance.CORRUPT),
    (b'{"candidate_id":"A","candidate_id":"B"}\n', maintenance.CORRUPT),
    (b'{"candidate_id":"A","x":{"_candidate_store_record":42}}\n', maintenance.PURE_LEGACY),
    (b'{"candidate_id":"A","_candidate_store_record":null}\n', maintenance.CORRUPT),
    (b'{"candidate_id":"A"}\n{"candidate_id":"A"}\n', maintenance.CORRUPT),
    (b'[]\n', maintenance.CORRUPT), (b'\xff', maintenance.CORRUPT),
    (store_module._CHAINED_RECORD_PREFIX, maintenance.PARTIAL_TAIL),
    (store_module._CHAINED_RECORD_PREFIX[:5], maintenance.PARTIAL_TAIL),
    (b' ' + store_module._CHAINED_RECORD_PREFIX, maintenance.CORRUPT),
    (store_module._CHAINED_RECORD_PREFIX + b'\n', maintenance.CORRUPT),
])
def test_physical_closed_classes(raw, expected):
    result = maintenance.scan_bytes(raw)
    assert result["physical_class"] == expected
    assert result["legacy_safe"] == (expected == maintenance.PURE_LEGACY)


@pytest.mark.parametrize("value", ["1.5", "1e999", "NaN", "Infinity", "-Infinity", "9007199254740992", '"\\ud800"',
    '{"nested":[1.5]}', '{"nested":["\\udfff"]}', "9007199254740991", "-9007199254740991",
    "0", '"normal"', '{"nested":[true,null,"正常",1]}'])
def test_scanner_legacy_safe_implies_exact_flatten_jcs_domain(value):
    raw = ('{"candidate_id":"A","value":' + value + '}\n').encode("utf-8")
    candidate = json.loads(raw)
    try:
        expected = (maintenance.canonical_json(candidate) + "\n").encode("utf-8")
    except (ValueError, UnicodeError):
        expected = None
    scan = maintenance.scan_bytes(raw)
    assert scan["legacy_safe"] == (expected is not None)
    if expected is None:
        assert scan["physical_class"] == maintenance.CORRUPT
        assert scan["diagnostic"] == "JCS_DOMAIN_UNSUPPORTED"
        with pytest.raises(ValueError, match="STORE_NOT_FLATTENABLE"):
            maintenance.flatten_bytes(raw)
    else:
        assert maintenance.flatten_bytes(raw) == expected


def test_scanner_flattenability_representative_nested_cross_product():
    from runtime.jcs import SAFE_INT_MIN, SAFE_INT_MAX
    values = [None, False, True, 0, SAFE_INT_MIN, SAFE_INT_MAX, "正常", "\U0001f600",
              1.5, float("inf"), SAFE_INT_MAX + 1, "\ud800"]
    for value in values:
        for payload in (value, [value], {"x": [value]}, {"nested": {"x": value}}):
            raw = (json.dumps({"candidate_id": "A", "value": payload}) + "\n").encode("utf-8")
            scan = maintenance.scan_bytes(raw)
            if scan["legacy_safe"]:
                assert maintenance.scan_bytes(maintenance.flatten_bytes(raw))["legacy_safe"]


def test_flatten_deterministic_and_replacement_binding(tmp_path):
    raw = b'{"candidate_id":"B","x":2}\n{"candidate_id":"A","x":1}\n'
    payload = maintenance.flatten_bytes(raw)
    assert payload == b'{"candidate_id":"A","x":1}\n{"candidate_id":"B","x":2}\n'
    assert maintenance.flatten_bytes(payload) == payload
    path = tmp_path / "candidates.jsonl"
    path.write_bytes(raw)
    before = maintenance.observe_store(path)
    lock = WriterLock(str(tmp_path / ".candidates.jsonl.lock"))
    lock.acquire()
    operation = {"id": "a" * 32, "before": before,
        "expected_after_sha256": hashlib.sha256(payload).hexdigest(),
        "expected_physical_class": maintenance.PURE_LEGACY}
    try:
        with pytest.raises(ValueError, match="DURABLE_OPERATION"):
            maintenance.replace_flattened(path, before=before, payload=payload,
                operation={**operation, "expected_after_sha256": "0" * 64}, retained_lock=lock)
        assert path.read_bytes() == raw
        result = maintenance.replace_flattened(path, before=before, payload=payload,
                                               operation=operation, retained_lock=lock)
    finally:
        lock.release()
    assert maintenance.replacement_effect(before, operation["expected_after_sha256"], result) == "EXPECTED_AFTER"
    assert maintenance.replacement_effect(before, operation["expected_after_sha256"], before) == "UNCHANGED_BEFORE"
    assert maintenance.replacement_effect(before, "0" * 64, result) == "UNKNOWN_EFFECT"
    assert path.read_bytes() == payload


def test_real_old_public_mutation_full_save_round_trip(tmp_path):
    archive = subprocess.run(["git", "archive", LEGACY, "console/console_runtime", "runtime"],
        cwd=ROOT, capture_output=True, check=True).stdout
    old = tmp_path / "legacy"
    old.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as stream:
        stream.extractall(old, filter="data")
    expected = subprocess.run(["git", "show", LEGACY + ":console/console_runtime/candidate_store.py"],
        cwd=ROOT, capture_output=True, check=True).stdout
    assert (old / "console/console_runtime/candidate_store.py").read_bytes() == expected
    path = tmp_path / "copy.jsonl"
    path.write_bytes(maintenance.flatten_bytes(b'{"candidate_id":"seed","claim":"preserve"}\n'))
    program = '''
import json, sys
from pathlib import Path
root, path = Path(sys.argv[1]), Path(sys.argv[2])
sys.path[:0] = [str(root / "console"), str(root)]
from console_runtime import candidate_store as m
import runtime.jcs as j
assert Path(m.__file__).resolve().is_relative_to(root)
assert Path(j.__file__).resolve().is_relative_to(root)
s = m.CandidateStore(path)
before = s.all()
assert len(before) == 1
c = s.create(candidate_type="RUNTIME_OBSERVATION", project_id="project:fixture",
    room_id="room:fixture", claim="old public write", claim_domain="INTERPRETATION",
    evidence={"source":"synthetic"}, intake_source={"source_store":"fixture"})
assert len(s.all()) == 2
print(json.dumps({"created":c["candidate_id"],"origin":str(m.__file__)}))
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", program, str(old), str(path)],
        cwd=tmp_path, capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert Path(report["origin"]).is_relative_to(old)
    assert maintenance.observe_store(path)["legacy_safe"]
    records = store_module.CandidateStore(path, read_only=True).all()
    assert {row["candidate_id"] for row in records} == {"seed", report["created"]}
    assert all(store_module._STORE_RECORD_KEY not in row for row in records)
    from console_runtime.goal_ledger import GoalLedgerStore
    assert GoalLedgerStore._load_candidates(path) == {row["candidate_id"]: row for row in records}
    before_attack = path.read_bytes()
    leaked = program.replace('sys.path[:0] = [str(root / "console"), str(root)]',
        'sys.path[:0] = ' + repr([str(ROOT / "console"), str(ROOT)]))
    rejected = subprocess.run([sys.executable, "-I", "-B", "-c", leaked, str(old), str(path)],
        cwd=tmp_path, capture_output=True, text=True)
    assert rejected.returncode != 0 and "AssertionError" in rejected.stderr
    assert path.read_bytes() == before_attack


@pytest.mark.parametrize("stage,expected", [
    ("before_replace", "UNCHANGED_BEFORE"), ("after_replace", "EXPECTED_AFTER"),
    ("unknown", "UNKNOWN_EFFECT"), ("equal_digest", "EFFECT_ALREADY_SATISFIED")])
def test_durable_flatten_crash_recovery(tmp_path, monkeypatch, stage, expected):
    from types import SimpleNamespace
    from console_runtime import installation as install
    from test_candidate_store_write_fence import make_control
    from test_c2b_write_intent_regressions import _post_bind_flatten_state
    manager, path, _ = make_control(tmp_path, monkeypatch)
    manager.establish_guard()
    raw = b'{"candidate_id":"B"}\n{"candidate_id":"A"}\n'
    path.write_bytes(raw)
    # `flatten_selected` opens with `block_writes()`, whose publish is the FIRST write of the
    # transaction and is lawful only from a non-recovery state -- the frozen table gives
    # V2_WRITER_SUPPRESSION_PUBLISH no source class in V2_RECOVERY.  The fixture therefore
    # performs that real write first, then plants the POST-BIND state on top of it, which is
    # exactly what the product holds at the crash point.
    #
    # C2B note: this suite's subject is the CANDIDATE STORE's durable flatten and its crash
    # recovery, not the write-intent transition that produces the crash point.  Under C2B
    # that transition is DENIED from a bound state (a second bind must fail closed), so the
    # crash-point image is planted at the reader boundary instead of re-driven through
    # `flatten_selected`.  The fact that the REAL bind produces exactly this image is pinned
    # separately, in test_c2b_write_intent_regressions.py.
    manager.block_writes()
    record = manager.read()
    if stage == "equal_digest":
        # The store already holds the flattened payload, so the committed effect is
        # EFFECT_ALREADY_SATISFIED and the crash must be classified as such.
        raw = maintenance.flatten_bytes(raw)
        path.write_bytes(raw)
    pending, binding = _post_bind_flatten_state(manager, path)
    record["pending"] = pending
    record["guard"]["operation"] = binding
    record["guard"]["revision"] += 1
    plant_control(manager, record)
    monkeypatch.setattr(manager, "_retained_owner", lambda *args: None)
    monkeypatch.setattr(manager, "observe_v2", lambda _: {"status": "INSTALLED_STOPPED"})
    if stage in ("after_replace", "unknown"):
        # The crash point is AFTER the store replacement, so the fixture performs the real
        # one -- through the real function, holding the real store lock -- and then either
        # leaves the committed bytes or corrupts them.
        class _Held:
            held = True
            data_dir = str(path.parent / (".%s.lock" % path.name))
        with manager.locked():
            maintenance.replace_flattened(path,
                before=binding["before"], payload=maintenance.flatten_bytes(raw),
                operation=binding, retained_lock=_Held())
        if stage == "unknown":
            path.write_bytes(b'unexpected bytes')
    recovered = install.Installation(manager.root, scheduler=SimpleNamespace(observe=lambda _: {
        "identity": record["current"]["task_identity"], "enabled": False, "instances": [], "state": 3}))
    monkeypatch.setattr(install.windows, "listener_pids", lambda _: [])
    operation = recovered.read()["guard"]["operation"]
    actual = maintenance.observe_store(path)
    assert maintenance.replacement_effect(operation["before"], operation["expected_after_sha256"], actual) == expected
    if stage == "unknown":
        with pytest.raises(install.InstallationError, match="REPLACE_EFFECT_UNKNOWN"):
            recovered.recover_control(expected_operation_id="f" * 32)
        assert recovered.read()["guard"]["mode"] == "RECOVERY_REQUIRED"
        assert recovered.read()["guard"]["operation"] == operation
    else:
        result = recovered.recover_control(expected_operation_id="f" * 32)
        assert result["activation_authorized"] is False
        assert recovered.read()["guard"]["mode"] == "WRITE_BLOCKED"
        assert recovered.read()["guard"]["operation"] is None
    if stage in ("before_replace", "equal_digest"):
        assert path.read_bytes() == raw
