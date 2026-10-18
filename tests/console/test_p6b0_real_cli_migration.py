"""P6-B0: REAL-ACL + REAL-CLI end-to-end migration regression.

The bounded correction's last mile.  Unlike every other P6-B0 test, this module
monkeypatches NOTHING in the product: it drives the real CLI verb against a
synthetic control root whose ancestry genuinely satisfies the real
windows.path_guard / assert_acl contract, so the real WriterLock, the real
raw-byte CAS, the real MoveFileEx atomic replace and the real read-back all run.

The test SKIPS (never silently passes) when no ACL-qualified location exists on
the host, because fabricating one would defeat the point.
"""
import copy
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "console"))

from console_runtime import installation as install  # noqa: E402

#: Only locations proven to satisfy the real ACL contract are ever used.
QUALIFICATION_BASE = Path.home() / ".emh-qualification"
REAL_CLI_TEST_ROOT = "real-cli-p6b0"

_MINIMAL_SELECTION = {
    "selection_id": "b" * 32,
    "artifact": {"archive_sha256": "a" * 64, "manifest_sha256": "c" * 64},
    "layout": "legacy",
    "task_name": "ISOLATED-P6B0-REALCLI",
    "task_identity": "d" * 64,
    "port": 19191,
    "delegation_mode": "MANUAL",
    "projection_restore": False,
    "release_order": 1,
}

def save_control(manager, record, *, create=False):
    """C2A: persist the control record through its sole sanctioned writer.

    `Installation.save()` asserts that the calling execution context owns the
    installation write lock, so this helper establishes a real lock ownership
    region instead of weakening the product contract.  It deliberately does NOT
    inspect any product-private marker: a test that branched on the product's own
    ownership flag would be re-implementing the guard it is supposed to exercise.
    Callers that already hold `manager.locked()` must call `manager.save()`
    directly, because `WriterLock` is not reentrant.
    """
    with manager.locked(create=create):
        manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
    return record



def _acl_qualified_base():
    """Return a base directory that passes the REAL guard, or None."""
    explicit = os.environ.get("MCA_TEST_ROOT")
    # The runner owns this new root. Never fall back to the actual user's
    # profile merely because a relocated source test lacks a qualified base.
    candidates = [Path(explicit)] if explicit else [QUALIFICATION_BASE]
    for candidate in candidates:
        if candidate.exists():
            try:
                with install.windows.path_guard(candidate):
                    pass
                install.windows.assert_acl(candidate)
                return candidate
            except Exception:  # noqa: BLE001
                continue
    return None


@pytest.fixture
def real_cli_world():
    base = _acl_qualified_base()
    if base is None:
        pytest.skip("NO_ACL_QUALIFIED_ROOT: real path_guard/assert_acl found no usable "
                    "ancestry on this host; a synthetic stand-in would not be REAL")
    root = base / ("p" + uuid.uuid4().hex[:4])
    if root.exists():
        raise RuntimeError("OWNED_REAL_CLI_ROOT_COLLISION")
    created = []
    try:
        # real protected-directory creation: CreateDirectory with an explicit SD.
        # protect_new_directory refuses a non-existent parent, so build level by level.
        install.windows.protect_new_directory(root)
        created.append(root)
        control = root / "control"
        data = root / "data"
        run = data / "console" / "run"
        install.windows.protect_new_directory(control)
        created.append(control)
        install.windows.protect_new_directory(data)
        created.append(data)
        install.windows.protect_new_directory(data / "console")
        created.append(data / "console")
        install.windows.protect_new_directory(run)
        created.append(run)
        artifact = control / "artifacts" / ("a" * 64)
        install.windows.protect_new_directory(control / "artifacts")
        created.append(control / "artifacts")
        install.windows.protect_new_directory(artifact)
        created.append(artifact)
        selection = dict(_MINIMAL_SELECTION)
        selection["roots"] = {
            "install_root": str(artifact), "resource_root": str(artifact),
            "data_root": str(data), "runtime_root": str(run), "config_root": str(run)}
        selection["locator_path"] = str(root / "locator.json")
        # C4_FINAL_AUTHORITY_DRIFT_CLOSURE_OVERLAY (F4): an ABSENT control root is bootstrapped as
        # V1 ONLY, so the fixture reaches its V2 pre-state through the sanctioned V1 -> V2 guard
        # edge instead of the bootstrap token.  Manufacturing a V2 record with the creation token
        # was the F4 drift; no production path ever does it (the intent has no save call site).
        record = {"version": install.VERSION, "owner_sid": install.windows.current_sid(),
                  "current": selection, "pending": None, "release_floor": 1}
        # C2A: the fixture builds its pre-state through the sanctioned writer (real lock owner)
        # rather than a raw atomic_record, and every step is a real lifecycle edge.
        manager = install.Installation(control, scheduler=object())
        with manager.locked(create=True):
            manager.save(record, intent=install.WriteIntent.CONTROL_RECORD_INITIAL_ESTABLISH)
        record = manager.establish_guard()
        assert record["version"] == install.VERSION_V2
        install.validate_guard(record)
        assert install.Installation(control, scheduler=object()).read()["version"] == install.VERSION_V2
        initial_bytes = (control / install.RECORD).read_bytes()
        def restore_v2_prestate():
            """Re-establish the fixture's V2 pre-state for a test that changed it.

            C2B note: a module-scoped fixture cannot be rolled forward by a real
            writer -- migrating it to V3 is a one-way edge and no intent may walk it
            back.  So the REBUILD is done at the image level by the TEST, which is the
            same reader-boundary fixture technique the plant() helper uses, while the
            production writer stays strictly monotone.
            """
            control_record.write_bytes(initial_bytes)
        control_record = control / install.RECORD
        yield {"root": root, "control": control, "record": control_record,
               "restore_v2_prestate": restore_v2_prestate}
    finally:
        for path in reversed(created):
            if not path.resolve().is_relative_to(base.resolve()) or path.resolve() == base.resolve():
                raise RuntimeError("REAL_CLI_CLEANUP_OUTSIDE_OWNED_ROOT")
            shutil.rmtree(path, ignore_errors=True)


def _cli(control, *args, action="migrate-v3-state"):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT), str(ROOT / "console")])
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("EMH_CONTROL_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "console_runtime.installation",
         action, "--control-root", str(control), *args],
        capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=300)


def _digest(path):
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_real_cli_name_is_absent_from_the_baseline_module():
    """Control flip: the verb is genuinely new, not present in the baseline."""
    proc = subprocess.run(
        ["git", "show", "6c901edb382d00139e453f751f27c2731787858a:"
         "console/console_runtime/installation.py"],
        cwd=str(ROOT), capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "migrate-v3-state" not in proc.stdout
    assert "migrate_v3_state" not in proc.stdout


def test_real_cli_stale_digest_is_refused_with_zero_writes(real_cli_world):
    record_path = real_cli_world["record"]
    stale = _digest(record_path)
    # Reader-boundary attack: the parsed V2 value is unchanged while its raw
    # image differs.  The product must compare bytes and refuse to open intent.
    record_path.write_bytes(record_path.read_bytes() + b"\n")
    assert _digest(record_path) != stale
    before = record_path.read_bytes()
    proc = _cli(real_cli_world["control"], "--expected-control-sha256", stale)
    assert proc.returncode == 2, proc.stdout
    assert "CONTROL_DIGEST_CONFLICT" in proc.stdout
    assert record_path.read_bytes() == before, "stale CAS must write nothing"
    proc = _cli(real_cli_world["control"], "--expected-control-sha256", stale)
    assert proc.returncode == 2, proc.stdout
    assert "CONTROL_DIGEST_CONFLICT" in proc.stdout
    assert record_path.read_bytes() == before, "stale CAS must write nothing"
    assert install.Installation(real_cli_world["control"], scheduler=object()).read()["version"] == install.VERSION_V2


def test_real_cli_requires_exact_control_binding(real_cli_world):
    record_path = real_cli_world["record"]
    before = record_path.read_bytes()
    proc = _cli(real_cli_world["control"])          # no --expected-control-sha256
    assert proc.returncode == 2, proc.stdout
    assert "EXACT_CONTROL_BINDING_REQUIRED" in proc.stdout
    assert record_path.read_bytes() == before


def test_real_cli_migrates_blocked_v2_to_pristine_v3(real_cli_world):
    """Real ACL + CLI + CAS across both durable migration edges."""
    record_path = real_cli_world["record"]
    manager = install.Installation(real_cli_world["control"], scheduler=object())
    pre = manager.read()
    assert pre["version"] == install.VERSION_V2
    assert pre["guard"]["mode"] == "WRITE_BLOCKED"
    digest = _digest(record_path)
    proc = _cli(real_cli_world["control"],
                "--expected-control-sha256", digest)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    opened = json.loads(proc.stdout)
    assert opened["status"] == "MIGRATION_INTENT_PERSISTED"
    intent_record = json.loads(record_path.read_text(encoding="utf-8"))
    assert intent_record["migration"]["operation_id"] == opened["operation_id"]
    assert opened["control_sha256"] == _digest(record_path)
    status_proc = _cli(real_cli_world["control"], action="status")
    assert status_proc.returncode == 0, status_proc.stdout + status_proc.stderr
    status = json.loads(status_proc.stdout)
    assert status["status"] == "RECOVERY_REQUIRED"
    assert status["operation_id"] == opened["operation_id"]
    intent_bytes = record_path.read_bytes()
    wrong = _cli(real_cli_world["control"],
                 "--expected-control-sha256", _digest(record_path),
                 "--operation-id", uuid.uuid4().hex, action="recover-v3-migration")
    assert wrong.returncode == 2, wrong.stdout
    assert "MIGRATION_OPERATION_IDENTITY_CONFLICT" in wrong.stdout
    assert record_path.read_bytes() == intent_bytes
    proc = _cli(real_cli_world["control"],
                "--expected-control-sha256", _digest(record_path),
                "--operation-id", opened["operation_id"], action="recover-v3-migration")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    envelope = json.loads(proc.stdout)
    assert envelope["status"] == "V3_PERSISTED_VALID"
    assert envelope["written"] is True
    assert envelope["rollback_enabled"] is False
    assert envelope["generation_facts_created"] is False
    # readback: the digest the CLI returned is the digest actually on disk
    assert envelope["control_sha256"] == _digest(record_path)

    persisted = json.loads(record_path.read_text(encoding="utf-8"))
    assert persisted["version"] == install.VERSION_V3
    assert persisted["current_generation"] == {"installed_generation_id": None,
                                               "active_generation_id": None}
    assert persisted["accepted_baseline"] is None
    assert persisted["rollback_target"] is None
    assert persisted["pending"] is None
    assert persisted["guard"]["generation"] is None
    assert persisted["guard"]["operation"] is None
    assert persisted["guard"]["mode"] == "WRITE_BLOCKED"     # mode NOT changed
    # authority preserved by value
    assert persisted["owner_sid"] == pre["owner_sid"]
    assert persisted["release_floor"] == pre["release_floor"]
    assert persisted["current"] == pre["current"]
    assert persisted["guard"]["revision"] == pre["guard"]["revision"] + 1
    assert "migration" not in persisted
    # the real reader accepts it, and it grants nothing
    reread = install.Installation(real_cli_world["control"], scheduler=object()).read()
    assert reread["version"] == install.VERSION_V3
    assert reread["version"] != install.VERSION_V2           # production admission denies

    # idempotent re-run: no second write
    settled = record_path.read_bytes()
    proc2 = _cli(real_cli_world["control"], "--expected-control-sha256", _digest(record_path),
                 "--operation-id", opened["operation_id"], action="recover-v3-migration")
    assert proc2.returncode == 0, proc2.stdout
    assert json.loads(proc2.stdout)["status"] == "V3_ALREADY_PERSISTED"
    assert json.loads(proc2.stdout)["written"] is False
    assert record_path.read_bytes() == settled
