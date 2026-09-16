"""Setup Phase III Package 1: true read-only behavioral gates.

Every fixture is synthetic and lives below pytest's System Temp directory.
The tests deliberately observe both the final filesystem snapshot and files
that exist while a read session is still open: post-close equality alone does
not prove that the reader was non-mutating.
"""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest


WORKSPACE = Path(__file__).resolve().parents[2]
for entry in (WORKSPACE, WORKSPACE / "console", WORKSPACE / "tests" / "runtime"):
    if str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

import emh as emh_cli
import console_runtime.health as health_runtime
import console_runtime.setup as setup_runtime
from console_runtime.bootstrap import (
    ENGINEERING_CONTEXT_NOT_READY,
    restore_engineering_context,
)
from console_runtime.candidate_store import (
    CandidateStore,
    CandidateStoreCorruptError,
    CandidateStoreReadOnlyError,
)
from console_runtime.canonical import CanonicalSession
from console_runtime.health import build_health
from console_runtime.orchestrator import OrchestratorGateway
from console_runtime.paths import ResolvedEmhRoots
from console_runtime.setup import (
    SetupProductError, StateGenesisError, classify_setup_state,
    initialize_setup_state, orchestrate_setup_product,
)
from console_runtime.actor_registry import (
    AGENT_REGISTRY_VERSION, ActorRegistry, ActorRegistryError,
)
from console_runtime.actor_project_bindings import (
    BINDING_REGISTRY_VERSION, ActorProjectBindingError, ActorProjectBindings,
)
from console_runtime.projects import (
    PROJECT_REGISTRY_VERSION, ProjectRegistry, ProjectRegistryError,
)
from console_runtime.transport_auth import REMOTE_OAUTH
from console_runtime.transport_principal_bindings import (
    TransportPrincipalBindings,
)
from runtime.engine import JournalEngine
from runtime.fts5_discovery import Fts5DiscoveryIndex, FtsReadOnlyError
from runtime.sqlite_projection import ProjectionReadOnlyError, SQLiteProjection
from tools import sqlite_restore_lab
from tools.sqlite_restore_lab import freeze_seed, gateway_for, receipt_for


PROJECT = "project:sandbox-alpha"
_AUX_SUFFIXES = ("-wal", "-shm", "-journal")


def _snapshot(root: Path) -> dict[str, dict[str, object]]:
    """Path/type/size/hash/mtime snapshot; access time is intentionally ignored."""
    root = Path(root)
    if not root.exists():
        return {}
    result: dict[str, dict[str, object]] = {}
    paths = [root, *sorted(root.rglob("*"))]
    for path in paths:
        relative = "." if path == root else path.relative_to(root).as_posix()
        stat = path.stat()
        row: dict[str, object] = {
            "type": "dir" if path.is_dir() else "file",
            "mtime_ns": stat.st_mtime_ns,
        }
        if path.is_file():
            content = path.read_bytes()
            row.update(size=len(content), sha256=hashlib.sha256(content).hexdigest())
        result[relative] = row
    return result


def _auxiliary_files(root: Path) -> list[str]:
    root = Path(root)
    if not root.exists():
        return []
    return sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and path.name.endswith(_AUX_SUFFIXES)
    )


def _environment(root: Path) -> dict[str, str]:
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))
    }
    env.update(
        EMH_CANONICAL_ROOT=str(root / "canonical"),
        EMH_RUN_DIR=str(root / "run"),
        EMH_READMODEL_DIR=str(root / "readmodel"),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONIOENCODING="utf-8",
    )
    return env


def _commit_between_immutable_connect_and_snapshot(
        monkeypatch: pytest.MonkeyPatch, database: Path, update_sql: str,
        *, checkpoint_and_close: bool,
) -> tuple[list[sqlite3.Connection], list[str]]:
    """Force the reviewed quiet-classification race at the real connect seam."""
    real_connect = sqlite3.connect
    open_writers: list[sqlite3.Connection] = []
    events: list[str] = []
    fired = False

    def racing_connect(target, *args, **kwargs):
        nonlocal fired
        conn = real_connect(target, *args, **kwargs)
        if "immutable=1" in str(target) and database.name in str(target):
            events.append("immutable_connected")
        if (not fired and "immutable=1" in str(target)
                and database.name in str(target)):
            fired = True
            writer = real_connect(str(database))
            writer.isolation_level = None
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute(update_sql)
            events.append("committed")
            if checkpoint_and_close:
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                writer.close()
            else:
                open_writers.append(writer)
        return conn

    monkeypatch.setattr(sqlite3, "connect", racing_connect)
    return open_writers, events


def _checkpoint_projection_generation(root: Path) -> None:
    """Perform one real writable bind + checkpoint on the isolated fixture."""
    engine = JournalEngine(str(root / "canonical"))
    engine.open()
    writer = SQLiteProjection(str(root / "canonical"))
    try:
        writer.open()
        writer.bind_checkpoint(engine.checkpoints.latest)
        writer._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    finally:
        writer.close()
        engine.close()


def _install_build_health_databaseerror_race(
        monkeypatch: pytest.MonkeyPatch, root: Path,
) -> dict[str, object]:
    """Advance after the first health read, then fail the next SQLite read."""
    original = health_runtime.CanonicalSession
    observed: dict[str, object] = {
        "first_read": False,
        "writer_transition": False,
        "databaseerror_raised": False,
        "after_writer": None,
    }

    class RacingCanonicalSession(original):
        def canonical_revision(self):
            revision = super().canonical_revision()
            if not observed["writer_transition"]:
                observed["first_read"] = True
                _checkpoint_projection_generation(root)
                observed["writer_transition"] = True
                observed["after_writer"] = _snapshot(root)
            return revision

        def rooms(self):
            if not observed["databaseerror_raised"]:
                observed["databaseerror_raised"] = True
                raise sqlite3.DatabaseError(
                    "post-guard generation transition")
            return super().rooms()

    monkeypatch.setattr(
        health_runtime, "CanonicalSession", RacingCanonicalSession)
    return observed


def _run_surface(
        root: Path, surface: str,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, dict[str, object]]]]:
    if surface == "status":
        args = [sys.executable, "-B", str(WORKSPACE / "console" / "emh.py"), "status"]
    elif surface == "bootstrap":
        args = [
            sys.executable, "-B", str(WORKSPACE / "console" / "emh.py"),
            "bootstrap", "--project", PROJECT,
        ]
    elif surface == "health":
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(WORKSPACE / 'console')!r});"
            "from console_runtime.health import build_health;"
            "build_health()"
        )
        args = [sys.executable, "-B", "-c", code]
    else:  # pragma: no cover - parametrization is the closed set
        raise AssertionError(surface)
    observed = []
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout_file, \
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr_file:
        process = subprocess.Popen(
            args, cwd=str(WORKSPACE), env=_environment(root), stdout=stdout_file,
            stderr=stderr_file, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 60
        while process.poll() is None:
            observed.append(_snapshot(root))
            if time.monotonic() >= deadline:
                process.kill()
                raise subprocess.TimeoutExpired(args, 60)
            time.sleep(0.001)
        process.wait(timeout=5)
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout = stdout_file.read()
        stderr = stderr_file.read()
    observed.append(_snapshot(root))
    return subprocess.CompletedProcess(
        args, process.returncode, stdout, stderr), observed


@pytest.mark.parametrize("surface", ["status", "bootstrap", "health"])
@pytest.mark.parametrize("initial", ["absent", "empty"])
def test_absent_and_empty_read_surfaces_have_zero_filesystem_delta(
        tmp_path: Path, surface: str, initial: str) -> None:
    root = tmp_path / f"{initial}-{surface}"
    if initial == "empty":
        root.mkdir()
    before = _snapshot(root)
    _result, observed = _run_surface(root, surface)
    assert all(sample == before for sample in observed)
    assert _snapshot(root) == before
    assert _auxiliary_files(root) == []


def test_recognized_state_reads_have_no_transient_or_final_delta(
        tmp_path: Path) -> None:
    root = tmp_path / "recognized"
    freeze_seed(root)
    before = _snapshot(root)

    for _iteration in range(2):
        with CanonicalSession(str(root / "canonical")) as canonical:
            assert canonical.projection.health(canonical.engine.head) \
                == "CURRENT_AT_CHECKPOINT"
            assert canonical.fts.health() == "CURRENT_AT_PROJECTION"
            assert _auxiliary_files(root) == []

        report = build_health(
            canonical_root_dir=str(root / "canonical"),
            run_dir_path=str(root / "run"),
            readmodel_dir_path=str(root / "readmodel"),
        )
        assert report["sqlite"] == "CURRENT_AT_CHECKPOINT"
        assert report["fts"] == "CURRENT_AT_PROJECTION"
        assert _auxiliary_files(root) == []

        gateway = OrchestratorGateway(
            canonical_root_dir=str(root / "canonical"),
            run_dir_path=str(root / "run"),
            readmodel_dir_path=str(root / "readmodel"),
            read_only=True,
        )
        assert gateway._write_loop is None
        restore_engineering_context(gateway, PROJECT)
        assert gateway._write_loop is None
        assert _auxiliary_files(root) == []

    assert _snapshot(root) == before


@pytest.mark.parametrize("surface", ["status", "bootstrap", "health"])
def test_recognized_state_process_surfaces_are_repeatably_non_mutating(
        tmp_path: Path, surface: str) -> None:
    root = tmp_path / f"recognized-{surface}"
    freeze_seed(root)
    before = _snapshot(root)
    first, first_observed = _run_surface(root, surface)
    middle = _snapshot(root)
    second, second_observed = _run_surface(root, surface)
    assert all(sample == before for sample in first_observed), (
        surface, first.stdout, first.stderr)
    assert all(sample == before for sample in second_observed), (
        surface, second.stdout, second.stderr)
    assert middle == before, (surface, first.stdout, first.stderr)
    assert _snapshot(root) == before, (surface, second.stdout, second.stderr)
    assert _auxiliary_files(root) == []


def test_build_health_databaseerror_race_is_structured_fail_closed(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "build-health-databaseerror"
    freeze_seed(root)
    observed = _install_build_health_databaseerror_race(monkeypatch, root)

    report = build_health(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
    )

    assert observed["first_read"] is True
    assert observed["writer_transition"] is True
    assert observed["databaseerror_raised"] is True
    assert report["canonical"]["health"] == "ERROR"
    assert "DatabaseError" in report["canonical"]["error"]
    assert report["sqlite"]["health"] == "ERROR"
    assert report["fts"]["health"] == "ERROR"
    assert report["sqlite"] != "CURRENT_AT_CHECKPOINT"
    assert report["fts"] != "CURRENT_AT_PROJECTION"
    assert _snapshot(root) == observed["after_writer"]
    assert _auxiliary_files(root) == []


def test_build_health_databaseerror_race_does_not_latch_false_red(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "build-health-recovery"
    freeze_seed(root)
    observed = _install_build_health_databaseerror_race(monkeypatch, root)

    first = build_health(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
    )
    after_first = _snapshot(root)
    second = build_health(
        canonical_root_dir=str(root / "canonical"),
        run_dir_path=str(root / "run"),
        readmodel_dir_path=str(root / "readmodel"),
    )

    assert first["canonical"]["health"] == "ERROR"
    assert second["sqlite"] == "CURRENT_AT_CHECKPOINT"
    assert second["fts"] == "CURRENT_AT_PROJECTION"
    assert second["read_model"]["status"] == "OK"
    assert "health" not in second["canonical"]
    assert after_first == observed["after_writer"]
    assert _snapshot(root) == after_first
    assert _auxiliary_files(root) == []


@pytest.mark.parametrize("surface", ["cli_status", "mcp_health", "bootstrap"])
def test_build_health_databaseerror_surfaces_fail_closed_without_traceback(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str], surface: str) -> None:
    root = tmp_path / surface
    freeze_seed(root)
    observed = _install_build_health_databaseerror_race(monkeypatch, root)

    if surface == "cli_status":
        monkeypatch.setenv("EMH_CANONICAL_ROOT", str(root / "canonical"))
        monkeypatch.setenv("EMH_RUN_DIR", str(root / "run"))
        monkeypatch.setenv("EMH_READMODEL_DIR", str(root / "readmodel"))
        assert emh_cli.cmd_status(None) == 0
        captured = capsys.readouterr()
        assert "Traceback" not in captured.out + captured.err
        assert "sqlite         : ERROR" in captured.out
        assert "fts            : ERROR" in captured.out
    elif surface == "mcp_health":
        body = gateway_for(root).health(PROJECT)
        assert body["status"] == "OK"
        assert body["result"]["canonical"]["health"] == "ERROR"
        assert body["result"]["sqlite"]["health"] == "ERROR"
        assert body["result"]["fts"]["health"] == "ERROR"
    else:
        body = restore_engineering_context(gateway_for(root), PROJECT)
        assert body["status"] == ENGINEERING_CONTEXT_NOT_READY
        assert body["failed_step"] == "emh_inspect"
        assert body["reason"] == "PROJECTION_NOT_READY"

    assert observed["first_read"] is True
    assert observed["writer_transition"] is True
    assert observed["databaseerror_raised"] is True
    assert _snapshot(root) == observed["after_writer"]
    assert _auxiliary_files(root) == []


def test_candidate_reader_never_creates_or_refreshes_writer_lock(
        tmp_path: Path) -> None:
    path = tmp_path / "run" / "candidates.jsonl"
    reader = CandidateStore(path, read_only=True)
    assert reader.all() == []
    assert not path.parent.exists()

    with pytest.raises(CandidateStoreReadOnlyError):
        reader.create(
            candidate_type="EXPLICIT_REMEMBER", project_id=PROJECT,
            room_id="ROOM-SYNTHETIC", claim="must fail closed",
            claim_domain="INTERPRETATION", evidence={"source": "synthetic"},
        )
    assert not path.parent.exists()

    writer = CandidateStore(path)
    created = writer.create(
        candidate_type="EXPLICIT_REMEMBER", project_id=PROJECT,
        room_id="ROOM-SYNTHETIC", claim="writer remains available",
        claim_domain="INTERPRETATION", evidence={"source": "synthetic"},
    )
    lock = path.parent / ".candidates.jsonl.lock" / "writer.lock"
    assert lock.is_file()
    lock_before = _snapshot(lock.parent)
    assert reader.get(created["candidate_id"])["claim"] == "writer remains available"
    assert reader.all()[0]["candidate_id"] == created["candidate_id"]
    assert _snapshot(lock.parent) == lock_before


def test_candidate_reader_fails_closed_on_malformed_tail(tmp_path: Path) -> None:
    path = tmp_path / "run" / "candidates.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"candidate_id":"CAND-VALID"}\n{"candidate_id":')
    with pytest.raises(CandidateStoreCorruptError):
        CandidateStore(path, read_only=True).all()


def test_concurrent_candidate_reader_never_accepts_partial_records(
        tmp_path: Path) -> None:
    path = tmp_path / "run" / "candidates.jsonl"
    writer = CandidateStore(path)
    reader = CandidateStore(path, read_only=True)
    failures: list[BaseException] = []

    def write_records() -> None:
        try:
            for index in range(30):
                writer.create(
                    candidate_type="EXPLICIT_REMEMBER", project_id=PROJECT,
                    room_id="ROOM-SYNTHETIC", claim=f"concurrent {index}",
                    claim_domain="INTERPRETATION",
                    evidence={"source": "synthetic", "index": index},
                )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    thread = threading.Thread(target=write_records)
    thread.start()
    while thread.is_alive():
        rows = reader.all()
        assert all(isinstance(row.get("candidate_id"), str) for row in rows)
    thread.join(timeout=10)
    assert not failures
    assert len(reader.all()) == 30


def test_projection_read_only_live_wal_reads_latest_commit_without_new_sidecar(
        tmp_path: Path) -> None:
    root = tmp_path / "live-wal"
    writer = SQLiteProjection(str(root))
    writer.create()
    try:
        writer._conn.execute("PRAGMA wal_autocheckpoint=0")
        writer._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer._conn.execute(
            "UPDATE projection_metadata SET last_applied_sequence=7 WHERE id=1")
        wal = Path(str(writer.db_path) + "-wal")
        shm = Path(str(writer.db_path) + "-shm")
        assert wal.is_file() and shm.is_file()
        wal_before = hashlib.sha256(wal.read_bytes()).hexdigest()
        shm_identity = (shm.stat().st_ino, shm.stat().st_ctime_ns)

        reader = SQLiteProjection(str(root), read_only=True)
        try:
            assert reader.metadata()["last_applied_sequence"] == 7
        finally:
            reader.close()

        assert hashlib.sha256(wal.read_bytes()).hexdigest() == wal_before
        assert shm.is_file()
        assert (shm.stat().st_ino, shm.stat().st_ctime_ns) == shm_identity
    finally:
        writer.close()


def test_projection_read_only_unsafe_wal_without_shm_fails_closed(
        tmp_path: Path) -> None:
    source = tmp_path / "writer"
    writer = SQLiteProjection(str(source))
    writer.create()
    try:
        writer._conn.execute("PRAGMA wal_autocheckpoint=0")
        writer._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer._conn.execute(
            "UPDATE projection_metadata SET last_applied_sequence=9 WHERE id=1")
        unsafe = tmp_path / "unsafe"
        unsafe.mkdir()
        shutil.copy2(writer.db_path, unsafe / Path(writer.db_path).name)
        shutil.copy2(str(writer.db_path) + "-wal", unsafe / (Path(writer.db_path).name + "-wal"))
        before = _snapshot(unsafe)
        with pytest.raises(ProjectionReadOnlyError, match="READ_SNAPSHOT_UNAVAILABLE"):
            SQLiteProjection(str(unsafe), read_only=True).open()
        assert _snapshot(unsafe) == before
    finally:
        writer.close()


def test_projection_read_only_zero_frame_wal_without_shm_reads_committed(
        tmp_path: Path) -> None:
    """A companion set mid-release is read, not rejected as ambiguous.

    SQLite adds and removes the -wal/-shm pair one file at a time, so a release
    can be observed as a -wal whose companion is already gone.  When that -wal
    carries no frame it holds no committed state that a read could silently
    drop, and the committed sequence lives in the main file, so the read must
    succeed rather than report READ_SNAPSHOT_UNAVAILABLE.  Only a -wal that
    carries frames without its SHM index stays a hard failure (previous test).
    """
    root = tmp_path / "projection-zero-frame-wal"
    writer = SQLiteProjection(str(root))
    writer.create()
    try:
        writer._conn.execute("PRAGMA wal_autocheckpoint=0")
        writer._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer._conn.execute(
            "UPDATE projection_metadata SET last_applied_sequence=17 WHERE id=1")
        database = Path(writer.db_path)
        wal = Path(str(database) + "-wal")
    finally:
        writer.close()

    # The release intermediate: a zero-length -wal whose -shm is already gone.
    wal.write_bytes(b"")
    Path(str(database) + "-shm").unlink(missing_ok=True)
    assert wal.stat().st_size == 0
    assert not Path(str(database) + "-shm").exists()

    reader = SQLiteProjection(str(root), read_only=True)
    try:
        assert reader.metadata()["last_applied_sequence"] == 17
    finally:
        reader.close()
        wal.unlink(missing_ok=True)
        Path(str(database) + "-shm").unlink(missing_ok=True)


def test_projection_quiet_to_live_commit_before_snapshot_never_stale(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "projection-quiet-to-live"
    seed = SQLiteProjection(str(root))
    seed.create()
    seed.close()
    database = Path(seed.db_path)
    assert _auxiliary_files(root) == []

    writers, events = _commit_between_immutable_connect_and_snapshot(
        monkeypatch, database,
        "UPDATE projection_metadata SET last_applied_sequence=11 WHERE id=1",
        checkpoint_and_close=False,
    )
    reader = SQLiteProjection(str(root), read_only=True)
    try:
        assert reader.metadata()["last_applied_sequence"] == 11
        assert events == ["immutable_connected", "committed"]
        assert Path(str(database) + "-wal").is_file()
        assert Path(str(database) + "-shm").is_file()
    finally:
        reader.close()
        for writer in writers:
            writer.close()


def test_projection_quiet_to_checkpoint_disappear_never_stale(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "projection-quiet-checkpoint"
    seed = SQLiteProjection(str(root))
    seed.create()
    seed.close()
    database = Path(seed.db_path)
    assert _auxiliary_files(root) == []

    writers, events = _commit_between_immutable_connect_and_snapshot(
        monkeypatch, database,
        "UPDATE projection_metadata SET last_applied_sequence=12 WHERE id=1",
        checkpoint_and_close=True,
    )
    reader = SQLiteProjection(str(root), read_only=True)
    try:
        assert reader.metadata()["last_applied_sequence"] == 12
        assert events == [
            "immutable_connected", "committed", "immutable_connected"]
        assert _auxiliary_files(root) == []
    finally:
        reader.close()
        for writer in writers:
            writer.close()


def test_fts_quiet_to_live_commit_before_snapshot_never_stale(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "fts-quiet-to-live"
    projection = SQLiteProjection(str(root))
    projection.create()
    seed = Fts5DiscoveryIndex(str(root), projection=projection)
    seed.create()
    seed.close()
    projection.close()
    database = Path(seed.db_path)
    assert _auxiliary_files(root) == []

    writers, events = _commit_between_immutable_connect_and_snapshot(
        monkeypatch, database,
        "UPDATE fts_index_metadata SET last_indexed_sequence=13 WHERE id=1",
        checkpoint_and_close=False,
    )
    reader = Fts5DiscoveryIndex(str(root), read_only=True)
    try:
        assert reader.metadata()["last_indexed_sequence"] == 13
        assert events == ["immutable_connected", "committed"]
        assert Path(str(database) + "-wal").is_file()
        assert Path(str(database) + "-shm").is_file()
    finally:
        reader.close()
        for writer in writers:
            writer.close()


def test_fts_quiet_to_checkpoint_disappear_never_stale(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "fts-quiet-checkpoint"
    projection = SQLiteProjection(str(root))
    projection.create()
    seed = Fts5DiscoveryIndex(str(root), projection=projection)
    seed.create()
    seed.close()
    projection.close()
    database = Path(seed.db_path)
    assert _auxiliary_files(root) == []

    writers, events = _commit_between_immutable_connect_and_snapshot(
        monkeypatch, database,
        "UPDATE fts_index_metadata SET last_indexed_sequence=14 WHERE id=1",
        checkpoint_and_close=True,
    )
    reader = Fts5DiscoveryIndex(str(root), read_only=True)
    try:
        assert reader.metadata()["last_indexed_sequence"] == 14
        assert events == [
            "immutable_connected", "committed", "immutable_connected"]
        assert _auxiliary_files(root) == []
    finally:
        reader.close()
        for writer in writers:
            writer.close()


def test_read_only_projection_and_fts_reject_every_write_surface(
        tmp_path: Path) -> None:
    root = tmp_path / "recognized"
    freeze_seed(root)
    canonical = root / "canonical"

    projection = SQLiteProjection(str(canonical), read_only=True)
    for action in (
        projection.create,
        projection.discard,
        lambda: projection.apply_event({}),
        lambda: projection.apply_events([]),
        lambda: projection.bind_checkpoint({}),
        lambda: projection.rebuild([], {}),
    ):
        with pytest.raises(ProjectionReadOnlyError):
            action()

    fts = Fts5DiscoveryIndex(str(canonical), projection=projection, read_only=True)
    for action in (fts.create, fts.discard, fts.rebuild, fts.sync):
        with pytest.raises(FtsReadOnlyError):
            action()


def test_write_gateway_retains_receipt_candidate_canonical_and_lock_semantics(
        tmp_path: Path) -> None:
    root = tmp_path / "write-regression"
    freeze_seed(root)
    gateway = gateway_for(root)
    assert gateway._write_loop is None
    result = gateway.submit_engineering_receipt(
        receipt_for("TASK-SETUP-PHASE3-WRITE-REGRESSION"), transport="CLI")
    assert result["transport_status"] == "OK"
    assert result["ingestion_status"] == "ACCEPTED"
    assert result["candidate_status"] == "APPROVED"
    assert result["canonical_effect"] == "CANONICAL_COMMITTED"
    assert gateway._write_loop is not None
    assert (root / "run" / ".candidates.jsonl.lock" / "writer.lock").is_file()


def test_fixture_owns_run_root_and_gateway_construction_is_observational(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    product_root = tmp_path / "gateway-construction"
    for read_only in (False, True):
        gateway = OrchestratorGateway(
            canonical_root_dir=str(product_root / "canonical"),
            run_dir_path=str(product_root / "run"),
            readmodel_dir_path=str(product_root / "readmodel"),
            read_only=read_only,
        )
        assert gateway._write_loop is None
        assert not product_root.exists()

    fixture_root = tmp_path / "fixture-owned"
    observed = []

    def observe_gateway(root: Path) -> None:
        observed.append(Path(root))
        assert (Path(root) / "run").is_dir()

    monkeypatch.setattr(sqlite_restore_lab, "gateway_for", observe_gateway)
    sqlite_restore_lab.freeze_seed(fixture_root)
    assert observed == [fixture_root]


# ---------------------------------------------------------------------------
# Package 2: explicit root routing and strict Setup state classification
# ---------------------------------------------------------------------------

def _setup_roots(base: Path, *, state: Path | None = None,
                 install: Path | None = None,
                 resource: Path | None = None,
                 data: Path | None = None, config: Path | None = None,
                 run: Path | None = None) -> ResolvedEmhRoots:
    install = install or base / "product" / "install"
    resource = resource or base / "product" / "resources"
    install.mkdir(parents=True, exist_ok=True)
    resource.mkdir(parents=True, exist_ok=True)
    return ResolvedEmhRoots.resolve(
        state_root=state or base / "state",
        install_root=install,
        resource_root=resource,
        data_root=data,
        config_root=config,
        run_root=run,
    )


def _write_setup_registries(roots: ResolvedEmhRoots, *, conflict=False) -> None:
    roots.config_root.mkdir(parents=True, exist_ok=True)
    projects = {
        PROJECT: {"project_id": PROJECT, "title": "Sandbox Alpha",
                  "directories": [str(roots.install_root)]},
    }
    if conflict:
        projects["project:conflict"] = {
            "project_id": "project:conflict", "title": "Conflict",
            "directories": [str(roots.install_root)],
        }
    actors = {
        "CODEX": {"agent_id": "CODEX", "actor_id": "CODEX",
                  "onboarding_status": "ENABLED",
                  "registration_source": "SYNTHETIC_TEST"},
    }
    (roots.config_root / "project-registry.json").write_text(
        json.dumps({"registry_version": PROJECT_REGISTRY_VERSION,
                    "projects": projects}), encoding="utf-8")
    (roots.config_root / "actor-registry.json").write_text(
        json.dumps({"registry_version": AGENT_REGISTRY_VERSION,
                    "actors": actors}), encoding="utf-8")
    (roots.config_root / "actor-project-bindings.json").write_text(
        json.dumps({"registry_version": BINDING_REGISTRY_VERSION,
                    "bindings": [{"actor_id": "CODEX", "project_id": PROJECT,
                                  "bound_at": "2026-01-01T00:00:00Z"}]}),
        encoding="utf-8")


def _complete_setup_world(base: Path, roots: ResolvedEmhRoots,
                          *, conflict=False) -> None:
    seed = base / "fixture-seed"
    freeze_seed(seed)
    roots.canonical_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(seed / "canonical", roots.canonical_root)
    _write_setup_registries(roots, conflict=conflict)


def _run_setup_status(
        roots: ResolvedEmhRoots, observation_root: Path,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, dict[str, object]]]]:
    args = [
        sys.executable, "-B", str(WORKSPACE / "console" / "emh.py"),
        "setup", "status",
        "--state-root", str(roots.state_root),
        "--install-root", str(roots.install_root),
        "--resource-root", str(roots.resource_root),
        "--data-root", str(roots.data_root),
        "--config-root", str(roots.config_root),
        "--run-root", str(roots.run_root),
    ]
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    foreign = observation_root / "foreign-cwd"
    foreign.mkdir(exist_ok=True)
    before = _snapshot(observation_root)
    observed = []
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stdout_file, \
            tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as stderr_file:
        process = subprocess.Popen(
            args, cwd=str(foreign), env=env, stdout=stdout_file,
            stderr=stderr_file, text=True, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        deadline = time.monotonic() + 60
        while process.poll() is None:
            observed.append(_snapshot(observation_root))
            if time.monotonic() >= deadline:
                process.kill()
                raise subprocess.TimeoutExpired(args, 60)
            time.sleep(0.001)
        process.wait(timeout=5)
        stdout_file.seek(0)
        stderr_file.seek(0)
        stdout, stderr = stdout_file.read(), stderr_file.read()
    observed.append(_snapshot(observation_root))
    assert all(sample == before for sample in observed), (stdout, stderr)
    return subprocess.CompletedProcess(
        args, process.returncode, stdout, stderr), observed


@pytest.mark.parametrize(
    "world, expected_class, expected_reason, setup_allowed, resume_allowed",
    [
        ("absent", "ABSENT", "STATE_ROOT_ABSENT", True, False),
        ("empty", "EMPTY", "STATE_ROOT_EMPTY", True, False),
        ("complete", "RECOGNIZED_COMPLETE_EMH",
         "MINIMUM_AUTHORITY_SET_COMPLETE", False, False),
        ("partial", "RECOGNIZED_PARTIAL_EMH",
         "RECOGNIZED_AUTHORITY_INCOMPLETE", False, True),
        ("unknown", "UNKNOWN_CONTENT", "UNKNOWN_STATE_CONTENT", False, False),
        ("mixed", "MIXED_RUNTIME_AND_STATE",
         "PRODUCT_RUNTIME_IN_STATE_ROOT", False, False),
        ("invalid-json", "INVALID_REGISTRY",
         "REGISTRY_INVALID_JSON", False, False),
        ("invalid-shape", "INVALID_REGISTRY",
         "REGISTRY_WRONG_TOP_LEVEL_SHAPE", False, False),
        ("conflict", "CONFLICTING_CANONICAL_IDENTITY",
         "PROJECT_DIRECTORY_IDENTITY_CONFLICT", False, False),
    ],
)
def test_setup_classifier_matrix_is_exact_and_has_no_transient_or_final_delta(
        tmp_path: Path, world: str, expected_class: str,
        expected_reason: str, setup_allowed: bool, resume_allowed: bool) -> None:
    base = tmp_path / world
    base.mkdir()
    roots = _setup_roots(base)
    if world == "empty":
        roots.state_root.mkdir()
    elif world == "complete":
        _complete_setup_world(base, roots)
    elif world == "partial":
        (roots.data_root / "candidates").mkdir(parents=True)
    elif world == "unknown":
        roots.state_root.mkdir()
        (roots.state_root / "random-user-file.txt").write_text(
            "not EMH", encoding="utf-8")
    elif world == "mixed":
        roots.state_root.mkdir()
        (roots.state_root / "runtime-manifest.json").write_text(
            "{}", encoding="utf-8")
    elif world in ("invalid-json", "invalid-shape"):
        roots.config_root.mkdir(parents=True)
        (roots.config_root / "project-registry.json").write_text(
            "{" if world == "invalid-json" else "[]", encoding="utf-8")
    elif world == "conflict":
        _complete_setup_world(base, roots, conflict=True)

    result, _observed = _run_setup_status(roots, base)
    body = json.loads(result.stdout)
    assert body["state_class"] == expected_class
    assert body["reason_codes"] == [expected_reason]
    assert body["setup_allowed"] is setup_allowed
    assert body["resume_allowed"] is resume_allowed
    assert result.returncode == (0 if body["status"] == "OK" else 2)


def test_setup_classifier_root_overlap_fails_closed_without_mutation(
        tmp_path: Path) -> None:
    base = tmp_path / "overlap"
    base.mkdir()
    install = base / "product"
    state = install / "state"
    roots = _setup_roots(base, state=state, install=install,
                         resource=base / "resources")
    before = _snapshot(base)
    body = classify_setup_state(roots)
    assert body["state_class"] == "MIXED_RUNTIME_AND_STATE"
    assert body["reason_codes"] == ["ROOT_OVERLAP"]
    assert not body["setup_allowed"]
    assert _snapshot(base) == before


def test_setup_classifier_existing_root_alias_fails_closed_without_mutation(
        tmp_path: Path) -> None:
    base = tmp_path / "alias"
    state = base / "state"
    data = state / "data"
    data.mkdir(parents=True)
    alias = state / "config-alias"
    try:
        os.symlink(data, alias, target_is_directory=True)
    except OSError as exc:  # Environment inability is a test failure, not a skip.
        pytest.fail(f"System Temp root alias fixture unavailable: {type(exc).__name__}")
    roots = _setup_roots(
        base, state=state, data=data, config=alias, run=state / "run")
    before = _snapshot(base)
    body = classify_setup_state(roots)
    assert body["state_class"] == "MIXED_RUNTIME_AND_STATE"
    assert body["reason_codes"] == ["ROOT_ALIAS_AMBIGUOUS"]
    assert not body["setup_allowed"]
    assert _snapshot(base) == before


def test_setup_classifier_rejects_legacy_persistent_state_in_run_root(
        tmp_path: Path) -> None:
    base = tmp_path / "legacy-run"
    base.mkdir()
    roots = _setup_roots(base)
    roots.run_root.mkdir(parents=True)
    (roots.run_root / "actor-registry.json").write_text(
        json.dumps({"registry_version": AGENT_REGISTRY_VERSION, "actors": {}}),
        encoding="utf-8")
    before = _snapshot(base)
    body = classify_setup_state(roots)
    assert body["state_class"] == "MIXED_RUNTIME_AND_STATE"
    assert body["reason_codes"] == ["PERSISTENT_STATE_IN_RUN_ROOT"]
    assert _snapshot(base) == before


def test_routed_gateway_owners_separate_persistent_stores_and_run_locks(
        tmp_path: Path) -> None:
    base = tmp_path / "routing"
    base.mkdir()
    roots = _setup_roots(base)
    before = _snapshot(base)
    gateway = OrchestratorGateway(root_routes=roots)
    assert gateway.data_dir == str(roots.canonical_root)
    assert gateway.config_root == roots.config_root
    assert gateway.run_dir == roots.run_root
    assert Path(gateway.readmodel_dir) == roots.readmodel_root
    assert Path(gateway.read_candidate_store()._path) == roots.candidate_store_path
    assert Path(gateway.read_candidate_store()._lock_dir) == roots.lock_path("candidates")
    assert gateway.goal_ledger.path == roots.goal_ledger_path
    assert gateway.goal_ledger._lock.data_dir == str(roots.lock_path("goal-ledger"))
    assert gateway.audit.root == roots.audit_root
    assert gateway.audit.lock_root == roots.lock_path("gateway-audit")
    assert gateway.relations.store_root == roots.relation_root
    assert gateway.relations._lock.data_dir == str(roots.lock_path("relation-work"))
    assert gateway.actors.root == roots.config_root
    assert gateway.actors._lock.data_dir == str(roots.lock_path("actor-registry"))
    assert gateway.actor_project_bindings.root == roots.config_root
    assert gateway.actor_project_bindings._lock.data_dir == str(
        roots.lock_path("actor-project-bindings"))
    receipts = gateway.receipts
    assert receipts.config_root == roots.config_root
    assert receipts.handoffs.root == roots.handoff_root
    assert receipts.handoffs._lock.data_dir == str(roots.lock_path("handoff"))
    assert gateway.write_loop.store._path == str(roots.candidate_store_path)
    assert gateway.write_loop.store._lock_dir == str(roots.lock_path("candidates"))
    assert _snapshot(base) == before


def test_setup_complete_does_not_require_run_or_rebuildable_readmodel(
        tmp_path: Path) -> None:
    base = tmp_path / "minimum-authority"
    base.mkdir()
    roots = _setup_roots(base)
    _complete_setup_world(base, roots)
    assert not roots.run_root.exists()
    assert not roots.readmodel_root.exists()
    before = _snapshot(base)
    first = classify_setup_state(roots)
    second = classify_setup_state(roots)
    assert first == second
    assert first["state_class"] == "RECOGNIZED_COMPLETE_EMH"
    assert first["recommended_action"] == "SAFE_NO_OP_OR_STATUS"
    assert _snapshot(base) == before


def test_routed_gateway_write_chain_uses_data_config_and_run_by_ownership(
        tmp_path: Path) -> None:
    base = tmp_path / "routed-write"
    base.mkdir()
    roots = _setup_roots(base)
    _complete_setup_world(base, roots)
    gateway = OrchestratorGateway(root_routes=roots)
    result = gateway.submit_engineering_receipt(
        receipt_for("TASK-SETUP-PHASE3-ROUTED-WRITE"), transport="CLI")
    assert result["transport_status"] == "OK"
    assert result["ingestion_status"] == "ACCEPTED"
    assert result["canonical_effect"] == "CANONICAL_COMMITTED"
    assert roots.candidate_store_path.is_file()
    assert (roots.audit_root / "receipts.jsonl").is_file()
    assert roots.handoff_root.is_dir()
    assert roots.config_root.joinpath("project-registry.json").is_file()
    assert roots.lock_path("candidates").joinpath("writer.lock").is_file()
    assert roots.lock_path("gateway-audit").joinpath("writer.lock").is_file()
    assert roots.lock_path("handoff").joinpath("writer.lock").is_file()
    assert all(path.name not in {
        "candidates.jsonl", "goal-ledger.jsonl", "actor-registry.json",
        "actor-project-bindings.json", "project-registry.json",
    } for path in roots.run_root.rglob("*"))


# ---------------------------------------------------------------------------
# Package 3: bounded State Genesis
# ---------------------------------------------------------------------------


def _genesis(
        roots: ResolvedEmhRoots, credential: str, *,
        project_id: str = "project:genesis-test",
        actor_id: str = "GENESIS_OWNER", **kwargs):
    return initialize_setup_state(
        roots, project_id=project_id, actor_id=actor_id,
        actor_role="OWNER", credential=credential, **kwargs)


def _authority_files(roots: ResolvedEmhRoots) -> dict[str, str]:
    names = [
        roots.canonical_root / "events.jsonl",
        roots.canonical_root / "checkpoint_head.json",
        roots.config_root / "project-registry.json",
        roots.config_root / "actor-registry.json",
        roots.config_root / "actor-project-bindings.json",
    ]
    return {
        str(path.relative_to(roots.state_root)): hashlib.sha256(
            path.read_bytes()).hexdigest()
        for path in names
    }


def test_genesis_owner_supplied_credential_is_verifier_only_and_revalidates(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    result = _genesis(roots, credential)
    persisted = (roots.config_root / "actor-registry.json").read_text(
        encoding="utf-8")
    assert result["credential_delivery"] == "COMPLETED_REDACTED"
    assert credential not in persisted
    record = json.loads(persisted)["actors"]["GENESIS_OWNER"]
    assert record["credential_salt"]
    assert record["credential_verifier"]
    registry = ActorRegistry(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-registry"))
    assert registry.authenticate(credential)["actor_id"] == "GENESIS_OWNER"
    with pytest.raises(Exception) as rejected:
        registry.authenticate(secrets.token_urlsafe(32))
    assert getattr(rejected.value, "code", None) == "ACTOR_CREDENTIAL_INVALID"
    assert credential not in json.dumps(result)


def test_genesis_complete_rerun_five_times_is_byte_idempotent(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    first = _genesis(roots, credential)
    before = _snapshot(roots.state_root)
    authority = _authority_files(roots)
    for _index in range(5):
        repeated = _genesis(roots, credential)
        assert repeated["status"] == "OK"
        assert repeated["authority_changed"] is False
        assert repeated["canonical_revision"] == first["canonical_revision"]
    assert _snapshot(roots.state_root) == before
    assert _authority_files(roots) == authority


@pytest.mark.parametrize(
    "crash_step",
    ["canonical", "project_registry", "actor_registry", "actor_project_binding"],
)
def test_genesis_crash_after_each_durable_step_resumes_monotonically(
        tmp_path: Path, crash_step: str) -> None:
    roots = _setup_roots(tmp_path / crash_step)
    credential = secrets.token_urlsafe(32)

    def crash(step):
        if step == crash_step:
            raise RuntimeError("INJECTED_CRASH")

    with pytest.raises(RuntimeError, match="INJECTED_CRASH"):
        _genesis(roots, credential, _after_step=crash)
    resumed = _genesis(roots, credential)
    assert resumed["status"] == "OK"
    assert resumed["state_after"] == "RECOGNIZED_COMPLETE_EMH"
    events = (roots.canonical_root / "events.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(events) == 1
    assert _genesis(roots, credential)["authority_changed"] is False


def test_genesis_crash_after_actor_rejects_wrong_owner_credential_without_delta(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)

    def crash(step):
        if step == "actor_registry":
            raise RuntimeError("INJECTED_CRASH")

    with pytest.raises(RuntimeError, match="INJECTED_CRASH"):
        _genesis(roots, credential, _after_step=crash)
    before = _snapshot(roots.state_root)
    with pytest.raises(StateGenesisError) as rejected:
        _genesis(roots, secrets.token_urlsafe(32))
    assert rejected.value.code == "ACTOR_CREDENTIAL_CONFLICT"
    assert _snapshot(roots.state_root) == before


@pytest.mark.parametrize(
    "project_id, actor_id, expected",
    [
        ("project:other", "GENESIS_OWNER", "PROJECT_IDENTITY_CONFLICT"),
        ("project:genesis-test", "OTHER_OWNER", "ACTOR_IDENTITY_CONFLICT"),
    ],
)
def test_genesis_complete_identity_conflicts_are_zero_mutation(
        tmp_path: Path, project_id: str, actor_id: str, expected: str) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    _genesis(roots, credential)
    before = _snapshot(roots.state_root)
    with pytest.raises(StateGenesisError) as rejected:
        _genesis(
            roots, credential, project_id=project_id, actor_id=actor_id)
    assert rejected.value.code == expected
    assert _snapshot(roots.state_root) == before


def test_genesis_admission_toctou_unknown_content_is_preserved(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)

    def insert_unknown(step):
        if step == "canonical":
            roots.state_root.mkdir(parents=True)
            (roots.state_root / "user-file.txt").write_text(
                "owner content", encoding="utf-8")

    with pytest.raises(StateGenesisError) as rejected:
        _genesis(roots, credential, _before_step=insert_unknown)
    assert rejected.value.code == "UNKNOWN_STATE_CONTENT"
    assert (roots.state_root / "user-file.txt").read_text(
        encoding="utf-8") == "owner content"
    assert not roots.canonical_root.exists()


def test_genesis_root_alias_change_before_registry_write_fails_closed(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)

    def alias_config(step):
        if step == "project_registry":
            try:
                os.symlink(
                    roots.data_root, roots.config_root,
                    target_is_directory=True)
            except OSError as exc:
                pytest.fail(
                    "System Temp root alias fixture unavailable: "
                    f"{type(exc).__name__}")

    with pytest.raises(StateGenesisError) as rejected:
        _genesis(roots, credential, _before_step=alias_config)
    assert rejected.value.code == "ROOT_ALIAS_AMBIGUOUS"
    assert not (roots.config_root / "project-registry.json").exists()


def test_genesis_unprovable_partial_requires_instance_binding_contract(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    (roots.data_root / "candidates").mkdir(parents=True)
    before = _snapshot(roots.state_root)
    with pytest.raises(StateGenesisError) as rejected:
        _genesis(roots, secrets.token_urlsafe(32))
    assert rejected.value.code == \
        "STATE_GENESIS_INSTANCE_BINDING_CONTRACT_REQUIRED"
    assert _snapshot(roots.state_root) == before


def test_genesis_run_root_contains_no_persistent_authority_files(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    _genesis(roots, secrets.token_urlsafe(32))
    forbidden = {
        "project-registry.json", "actor-registry.json",
        "actor-project-bindings.json", "transport-principal-bindings.json",
        "candidates.jsonl", "goal-ledger.jsonl",
    }
    assert not any(
        path.name in forbidden for path in roots.run_root.rglob("*")
        if path.is_file())


def test_genesis_cli_stdin_is_redacted_and_noninteractive_requires_flag(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    common = [
        sys.executable, "-B", str(WORKSPACE / "console" / "emh.py"),
        "setup", "init", "--state-root", str(roots.state_root),
        "--install-root", str(roots.install_root),
        "--resource-root", str(roots.resource_root),
        "--project-id", "project:cli-genesis", "--actor-id", "CLI_OWNER",
        "--actor-role", "OWNER",
    ]
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("EMH_", "PYTHON", "GIT_"))}
    environment.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    blocked = subprocess.run(
        common, input="", text=True, encoding="utf-8", env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    assert blocked.returncode == 2
    assert json.loads(blocked.stdout)["reason_code"] == "INTERACTIVE_TTY_REQUIRED"
    completed = subprocess.run(
        [*common, "--credential-stdin"], input=credential + "\n",
        text=True, encoding="utf-8", env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    assert completed.returncode == 0
    assert json.loads(completed.stdout)["credential_delivery"] == \
        "COMPLETED_REDACTED"
    assert credential not in completed.stdout
    assert credential not in completed.stderr


# ---------------------------------------------------------------------------
# Package 4: Setup Product Orchestrator
# ---------------------------------------------------------------------------


def _gateway_ready(_roots: ResolvedEmhRoots) -> dict[str, object]:
    return {
        "startability_verified": True,
        "startable_from_artifact": True,
        "interpreter": "ARTIFACT_OWNED",
        "preflight": "IMPORT_AND_APPLICATION_CONSTRUCTION",
        "resident_lifecycle_managed_by_orchestrator": False,
        "source_checkout_required": False,
        "system_python_required": False,
        "source_commit": "a" * 40,
        "source_tree": "b" * 40,
    }


def _product(
        roots: ResolvedEmhRoots, credential: str, *,
        project_id: str | None = "project:product-setup",
        working_dir: str | None = None, actor_id: str = "PRODUCT_OWNER",
        **kwargs):
    return orchestrate_setup_product(
        roots, project_id=project_id, working_dir=working_dir,
        actor_id=actor_id, actor_role="OWNER", credential=credential,
        _gateway_probe=_gateway_ready, **kwargs)


@pytest.mark.parametrize(
    "actor_id", ["alice-bob", "ALICE-BOB", "ALICE BOB",
                 "alice.bob@example.com", "A"])
def test_product_orchestrator_invalid_actor_is_prewrite_invalid_input(
        tmp_path: Path, actor_id: str) -> None:
    roots = _setup_roots(tmp_path / actor_id.replace("@", "_").replace(" ", "_"))
    before = _snapshot(roots.state_root)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, secrets.token_urlsafe(32), actor_id=actor_id)
    assert blocked.value.failure_class == "INVALID_INPUT"
    assert blocked.value.code == "INVALID_ACTOR_ID"
    assert blocked.value.evidence["durable_write_entered"] is False
    assert blocked.value.evidence["safe_rerun"] is False
    assert _snapshot(roots.state_root) == before


def test_product_orchestrator_valid_actor_reaches_next_stage(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    result = _product(
        roots, secrets.token_urlsafe(32), actor_id="ALICE_BOB")
    assert result["result"] == "EMH_READY"
    assert result["actor_id"] == "ALICE_BOB"


def test_product_orchestrator_short_credential_is_prewrite_invalid_input(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    before = _snapshot(roots.state_root)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, "too-short")
    assert blocked.value.failure_class == "INVALID_INPUT"
    assert blocked.value.code == "INVALID_ACTOR_CREDENTIAL"
    assert blocked.value.evidence["durable_write_entered"] is False
    assert blocked.value.evidence["safe_rerun"] is False
    assert _snapshot(roots.state_root) == before


@pytest.mark.parametrize(
    "error_type, reason_code",
    [
        (ProjectRegistryError, "PROJECT_REGISTRY_UNAVAILABLE"),
        (ActorRegistryError, "ACTOR_REGISTRY_UNAVAILABLE"),
    ],
)
def test_product_orchestrator_prewrite_registry_unavailable_is_not_ambiguity(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        error_type: type[Exception], reason_code: str) -> None:
    roots = _setup_roots(tmp_path)

    def unavailable(*_args, **_kwargs):
        raise error_type(reason_code, "redacted")

    monkeypatch.setattr(setup_runtime, "initialize_setup_state", unavailable)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, secrets.token_urlsafe(32))
    assert blocked.value.failure_class == "INVALID_REGISTRY"
    assert blocked.value.code == reason_code
    assert blocked.value.evidence["durable_write_entered"] is False
    assert blocked.value.evidence["safe_rerun"] is False


def test_product_orchestrator_real_postcommit_failure_is_ambiguous_and_rerunnable(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _setup_roots(tmp_path)
    original = ProjectRegistry._write_locked

    def committed_then_failed(self, projects):
        original(self, projects)
        raise ProjectRegistryError(
            "PROJECT_REGISTRY_POSTCONDITION_FAILED", "redacted")

    monkeypatch.setattr(ProjectRegistry, "_write_locked", committed_then_failed)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, secrets.token_urlsafe(32))
    assert blocked.value.failure_class == "DURABLE_STEP_OUTCOME_AMBIGUOUS"
    assert blocked.value.evidence["cause_reason_code"] == \
        "PROJECT_REGISTRY_POSTCONDITION_FAILED"
    assert blocked.value.evidence["durable_step"] == "project_registry"
    assert blocked.value.evidence["durable_write_entered"] is True
    assert blocked.value.evidence["safe_rerun"] is True


def test_product_orchestrator_bare_oserror_after_writer_entered_is_ambiguous(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _setup_roots(tmp_path)

    def fail_after_entering_writer(*_args, _enter_durable_step=None, **_kwargs):
        _enter_durable_step("project_registry")
        raise OSError("injected post-entry read failure")

    monkeypatch.setattr(
        setup_runtime, "initialize_setup_state", fail_after_entering_writer)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, secrets.token_urlsafe(32))
    assert blocked.value.failure_class == "DURABLE_STEP_OUTCOME_AMBIGUOUS"
    assert blocked.value.evidence["cause_reason_code"] == "SETUP_PRODUCT_FAILED"
    assert blocked.value.evidence["durable_step"] == "project_registry"
    assert blocked.value.evidence["durable_write_entered"] is True
    assert blocked.value.evidence["safe_rerun"] is True


@pytest.mark.parametrize(
    "registry_type, filename, reason_code, durable_step, expected_next_action",
    [
        (ProjectRegistry, "project-registry.json",
         "PROJECT_REGISTRY_UNAVAILABLE", "project_registry", "BOUNDED_RESUME"),
        (ActorRegistry, "actor-registry.json",
         "ACTOR_REGISTRY_UNAVAILABLE", "actor_registry", "BOUNDED_RESUME"),
        (ActorProjectBindings, "actor-project-bindings.json",
         "ACTOR_PROJECT_BINDINGS_UNAVAILABLE", "actor_project_binding",
         "VERIFY_AND_NO_OP"),
    ],
)
def test_product_orchestrator_wrapped_registry_unavailable_after_writer_entered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_type: type,
        filename: str, reason_code: str, durable_step: str,
        expected_next_action: str) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    target = roots.config_root / filename
    original_read_text = Path.read_text
    original_write_locked = registry_type._write_locked
    failure = {"enabled": True, "read_failures": 0, "writes": 0}

    def fail_committed_registry_read(self, *args, **kwargs):
        if failure["enabled"] and self == target and self.exists():
            failure["read_failures"] += 1
            raise OSError("injected committed registry read failure")
        return original_read_text(self, *args, **kwargs)

    def count_write(self, values):
        failure["writes"] += 1
        return original_write_locked(self, values)

    monkeypatch.setattr(Path, "read_text", fail_committed_registry_read)
    monkeypatch.setattr(registry_type, "_write_locked", count_write)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, credential)
    observed = {
        "reason_code": blocked.value.code,
        "failure_class": blocked.value.failure_class,
        "cause_reason_code": blocked.value.evidence.get("cause_reason_code"),
        "durable_step": blocked.value.evidence["durable_step"],
        "durable_write_entered": blocked.value.evidence[
            "durable_write_entered"],
        "safe_rerun": blocked.value.evidence["safe_rerun"],
        "registry_committed_on_disk": target.is_file(),
        "blind_retry_writes": failure["writes"],
        "read_failure_observed": failure["read_failures"] >= 1,
    }

    failure["enabled"] = False
    result = _product(roots, credential)
    observed["next_same_input_action"] = result["action"]
    observed["next_same_input_result"] = result["result"]
    observed["writes_after_reread"] = failure["writes"]
    assert observed == {
        "reason_code": "DURABLE_STEP_OUTCOME_REQUIRES_REREAD",
        "failure_class": "DURABLE_STEP_OUTCOME_AMBIGUOUS",
        "cause_reason_code": reason_code,
        "durable_step": durable_step,
        "durable_write_entered": True,
        "safe_rerun": True,
        "registry_committed_on_disk": True,
        "blind_retry_writes": 1,
        "read_failure_observed": True,
        "next_same_input_action": expected_next_action,
        "next_same_input_result": "EMH_READY",
        "writes_after_reread": 1,
    }


def test_gateway_application_probe_uses_real_constructor_and_artifact_python(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _setup_roots(tmp_path / "state")
    interpreter = tmp_path / "artifact" / "python.exe"
    interpreter.parent.mkdir()
    interpreter.write_bytes(b"synthetic")
    observed = {}

    def run(args, **kwargs):
        observed["args"] = args
        observed["kwargs"] = kwargs
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(setup_runtime.subprocess, "run", run)
    setup_runtime._construct_gateway_with_artifact_python(roots, interpreter)
    assert observed["args"][0] == str(interpreter)
    assert "console_runtime.mcp_server" in observed["args"][4]
    assert "build_mcp_application" in observed["args"][4]
    assert observed["kwargs"]["shell"] is False


def test_gateway_application_probe_failure_is_structured_without_traceback(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _setup_roots(tmp_path / "state")
    interpreter = tmp_path / "artifact" / "python.exe"
    interpreter.parent.mkdir()
    interpreter.write_bytes(b"synthetic")

    def run(args, **_kwargs):
        return subprocess.CompletedProcess(
            args, 1, "", "Traceback: raw internal detail")

    monkeypatch.setattr(setup_runtime.subprocess, "run", run)
    with pytest.raises(SetupProductError) as blocked:
        setup_runtime._construct_gateway_with_artifact_python(
            roots, interpreter)
    assert blocked.value.failure_class == \
        "GATEWAY_START_OR_STARTABILITY_FAILED"
    assert blocked.value.code == "GATEWAY_APPLICATION_CONSTRUCTION_FAILED"
    assert "Traceback" not in json.dumps(blocked.value.evidence)


@pytest.mark.parametrize("world", ["ABSENT", "EMPTY"])
def test_product_orchestrator_absent_and_empty_reach_emh_ready(
        tmp_path: Path, world: str) -> None:
    roots = _setup_roots(tmp_path / world.lower())
    if world == "EMPTY":
        roots.state_root.mkdir(parents=True)
    result = _product(roots, secrets.token_urlsafe(32))
    assert result["setup_status"] == "OK"
    assert result["result"] == "EMH_READY"
    assert result["state_before"] == world
    assert result["action"] == "INITIALIZE"
    assert result["state_class"] == "RECOGNIZED_COMPLETE_EMH"
    assert result["project_ready"] is True
    assert result["actor_ready"] is True
    assert result["actor_project_binding_ready"] is True
    assert result["health"] == "OK"
    assert result["bootstrap"] == "ENGINEERING_CONTEXT_READY"
    assert result["credential_delivery"] == "COMPLETED_REDACTED"
    assert result["auth3_required"] is False
    assert result["trae_integration_started"] is False
    assert result["cross_registry_transactionality_claimed"] is False


def test_product_orchestrator_complete_rerun_is_true_no_op(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    first = _product(roots, credential)
    before = _snapshot(roots.state_root)
    authority = _authority_files(roots)
    repeated = _product(roots, credential)
    assert repeated["result"] == "EMH_READY"
    assert repeated["action"] == "VERIFY_AND_NO_OP"
    assert repeated["authority_changed"] is False
    assert repeated["runtime_materialization_changed"] is False
    assert repeated["credential_delivery"] == "NOT_REISSUED"
    assert repeated["canonical_revision"] == first["canonical_revision"]
    assert _snapshot(roots.state_root) == before
    assert _authority_files(roots) == authority


@pytest.mark.parametrize("completed_step", ["project_registry", "actor_registry"])
def test_product_orchestrator_resumes_only_missing_authority(
        tmp_path: Path, completed_step: str) -> None:
    roots = _setup_roots(tmp_path / completed_step)
    credential = secrets.token_urlsafe(32)

    def interrupt(step):
        if step == completed_step:
            raise RuntimeError("INJECTED_PRODUCT_INTERRUPTION")

    with pytest.raises(RuntimeError, match="INJECTED_PRODUCT_INTERRUPTION"):
        initialize_setup_state(
            roots, project_id="project:product-setup",
            actor_id="PRODUCT_OWNER", actor_role="OWNER",
            credential=credential, _after_step=interrupt)
    authority_paths = [
        roots.canonical_root / "events.jsonl",
        roots.canonical_root / "checkpoint_head.json",
        roots.config_root / "project-registry.json",
        roots.config_root / "actor-registry.json",
        roots.config_root / "actor-project-bindings.json",
    ]
    preserved = {
        str(path.relative_to(roots.state_root)): hashlib.sha256(
            path.read_bytes()).hexdigest()
        for path in authority_paths if path.is_file()
    }
    result = _product(roots, credential)
    assert result["action"] == "BOUNDED_RESUME"
    assert result["state_class"] == "RECOGNIZED_COMPLETE_EMH"
    after = _authority_files(roots)
    assert all(after[name] == digest for name, digest in preserved.items())
    assert len((roots.canonical_root / "events.jsonl").read_text(
        encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize(
    "world, expected_failure",
    [
        ("unknown", "UNKNOWN_STATE"),
        ("invalid_registry", "INVALID_REGISTRY"),
        ("root_conflict", "ROOT_CONFLICT"),
    ],
)
def test_product_orchestrator_fail_closed_worlds_are_zero_mutation(
        tmp_path: Path, world: str, expected_failure: str) -> None:
    base = tmp_path / world
    if world == "root_conflict":
        state = base / "state"
        roots = _setup_roots(base, state=state, data=state)
    else:
        roots = _setup_roots(base)
        roots.config_root.mkdir(parents=True)
        if world == "unknown":
            (roots.state_root / "unknown-authority.json").write_text(
                "{}", encoding="utf-8")
        else:
            (roots.config_root / "project-registry.json").write_text(
                "{broken", encoding="utf-8")
    before = _snapshot(base)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, secrets.token_urlsafe(32))
    assert blocked.value.failure_class == expected_failure
    assert _snapshot(base) == before


def test_product_orchestrator_identity_and_credential_conflicts_are_zero_mutation(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    _product(roots, credential)
    before = _snapshot(roots.state_root)
    with pytest.raises(SetupProductError) as identity:
        _product(roots, credential, project_id="project:different")
    assert identity.value.failure_class == "IDENTITY_CONFLICT"
    assert identity.value.evidence["safe_rerun"] is False
    assert identity.value.evidence["durable_write_entered"] is False
    assert _snapshot(roots.state_root) == before
    with pytest.raises(SetupProductError) as secret:
        _product(roots, secrets.token_urlsafe(32))
    assert secret.value.failure_class == "CREDENTIAL_SETUP_FAILED"
    assert secret.value.evidence["safe_rerun"] is False
    assert secret.value.evidence["durable_write_entered"] is False
    assert _snapshot(roots.state_root) == before


def test_product_orchestrator_registered_working_directory_resolution(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    _product(roots, credential)
    project_dir = tmp_path / "user-project"
    project_dir.mkdir()
    registry_path = roots.config_root / "project-registry.json"
    body = json.loads(registry_path.read_text(encoding="utf-8"))
    body["projects"]["project:product-setup"]["directories"] = [
        str(project_dir)]
    registry_path.write_text(
        json.dumps(body, ensure_ascii=False, sort_keys=True,
                   separators=(",", ":")) + "\n",
        encoding="utf-8")
    before = _snapshot(roots.state_root)
    result = _product(
        roots, credential, project_id=None, working_dir=str(project_dir))
    assert result["project_id"] == "project:product-setup"
    assert result["project_resolution"] == "REGISTERED_WORKING_DIRECTORY"
    assert result["action"] == "VERIFY_AND_NO_OP"
    assert _snapshot(roots.state_root) == before


@pytest.mark.parametrize(
    "hook_kind, step",
    [
        ("after", "project_registry"),
        ("after", "actor_registry"),
        ("before", "actor_project_binding"),
        ("before", "final_readiness"),
    ],
)
def test_product_orchestrator_interrupted_setup_rerun_recovers_monotonically(
        tmp_path: Path, hook_kind: str, step: str) -> None:
    roots = _setup_roots(tmp_path / step)
    credential = secrets.token_urlsafe(32)

    def interrupt(observed):
        if observed == step:
            raise RuntimeError("INJECTED_PRODUCT_INTERRUPTION")

    hook = {"_before_step": interrupt} if hook_kind == "before" else {
        "_after_step": interrupt}
    with pytest.raises(RuntimeError, match="INJECTED_PRODUCT_INTERRUPTION"):
        _product(roots, credential, **hook)
    result = _product(roots, credential)
    assert result["result"] == "EMH_READY"
    assert result["state_class"] == "RECOGNIZED_COMPLETE_EMH"
    assert len((roots.canonical_root / "events.jsonl").read_text(
        encoding="utf-8").splitlines()) == 1
    assert _product(roots, credential)["authority_changed"] is False


def test_product_orchestrator_post_commit_binding_error_rereads_before_continue(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    original = ActorProjectBindings._write_locked
    injected = {"raised": False}

    def committed_then_failed(self, bindings):
        original(self, bindings)
        if not injected["raised"]:
            injected["raised"] = True
            raise ActorProjectBindingError(
                "ACTOR_PROJECT_BINDINGS_POSTCONDITION_FAILED", "redacted")

    monkeypatch.setattr(
        ActorProjectBindings, "_write_locked", committed_then_failed)
    result = _product(roots, credential)
    assert injected["raised"] is True
    assert result["result"] == "EMH_READY"
    assert result["state_class"] == "RECOGNIZED_COMPLETE_EMH"
    assert len(ActorProjectBindings(
        config_root=roots.config_root,
        lock_root=roots.lock_path("actor-project-bindings"))._load()) == 1


def test_product_orchestrator_gateway_failure_is_layered_and_rerunnable(
        tmp_path: Path) -> None:
    roots = _setup_roots(tmp_path)
    credential = secrets.token_urlsafe(32)
    before = _snapshot(roots.state_root)

    def not_startable(_roots):
        raise SetupProductError(
            "GATEWAY_STARTABILITY_NOT_VERIFIED",
            "GATEWAY_START_OR_STARTABILITY_FAILED", exit_code=3)

    with pytest.raises(SetupProductError) as blocked:
        orchestrate_setup_product(
            roots, project_id="project:product-setup", working_dir=None,
            actor_id="PRODUCT_OWNER", actor_role="OWNER",
            credential=credential, _gateway_probe=not_startable)
    assert blocked.value.failure_class == \
        "GATEWAY_START_OR_STARTABILITY_FAILED"
    assert _snapshot(roots.state_root) == before
    assert _product(roots, credential)["result"] == "EMH_READY"


@pytest.mark.parametrize(
    "reason_code, expected_failure",
    [
        ("HEALTH_NOT_READY", "HEALTH_NOT_READY"),
        ("BOOTSTRAP_NOT_READY", "BOOTSTRAP_NOT_READY"),
    ],
)
def test_product_orchestrator_health_and_bootstrap_failures_are_distinct(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        reason_code: str, expected_failure: str) -> None:
    roots = _setup_roots(tmp_path / reason_code.lower())
    credential = secrets.token_urlsafe(32)
    original = setup_runtime._acceptance

    def fail_readiness(_roots, _project_id):
        raise StateGenesisError(reason_code, "redacted")

    monkeypatch.setattr(setup_runtime, "_acceptance", fail_readiness)
    with pytest.raises(SetupProductError) as blocked:
        _product(roots, credential)
    assert blocked.value.failure_class == expected_failure
    monkeypatch.setattr(setup_runtime, "_acceptance", original)
    assert _product(roots, credential)["result"] == "EMH_READY"


def test_product_cli_expected_failure_is_structured_redacted_without_traceback(
        tmp_path: Path) -> None:
    base = tmp_path / "cli-product-failure"
    roots = _setup_roots(base)
    roots.state_root.mkdir(parents=True)
    (roots.state_root / "unknown-authority.json").write_text(
        "{}", encoding="utf-8")
    credential = secrets.token_urlsafe(32)
    completed = subprocess.run(
        [
            sys.executable, "-B", str(WORKSPACE / "console" / "emh.py"),
            "setup", "run", "--state-root", str(roots.state_root),
            "--install-root", str(roots.install_root),
            "--resource-root", str(roots.resource_root),
            "--project-id", "project:cli-product",
            "--actor-id", "CLI_PRODUCT_OWNER", "--credential-stdin",
        ],
        input=credential + "\n", stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", check=False,
    )
    body = json.loads(completed.stdout)
    assert completed.returncode == 2
    assert completed.stderr == ""
    assert body["result"] == "EMH_NOT_READY"
    assert body["failure_class"] == "UNKNOWN_STATE"
    assert body["credential_delivery"] == "NOT_COMPLETED_REDACTED"
    assert "Traceback" not in completed.stdout
    assert credential not in completed.stdout


def _registry_writer_process(operation, config_root, run_root, payload,
                             barrier, queue) -> None:
    """Spawn-safe writer entrypoint; reports no credentials or raw errors."""
    try:
        barrier.wait(timeout=10)
        config = Path(config_root)
        run = Path(run_root)
        if operation == "project":
            result = ProjectRegistry(
                config, lock_root=run / "locks" / "project-registry").register(
                    payload["project_id"], title=payload["title"])
        elif operation == "actor":
            result = ActorRegistry(
                run, config_root=config,
                lock_root=run / "locks" / "actor-registry",
            ).provision_owner_credential(
                payload["actor_id"], payload["credential"])
        elif operation == "actor_project":
            result = ActorProjectBindings(
                run, config_root=config,
                lock_root=run / "locks" / "actor-project-bindings",
            ).bind(payload["actor_id"], payload["project_id"])
        elif operation == "transport":
            actors = ActorRegistry(
                run, config_root=config,
                lock_root=run / "locks" / "actor-registry")
            result = TransportPrincipalBindings(
                run, actor_registry=actors, config_root=config,
                lock_root=run / "locks" / "transport-principal-bindings",
            ).bind(
                transport_profile_id=REMOTE_OAUTH,
                issuer="https://issuer.example",
                subject=payload["subject"],
                client_id_or_azp="client-test",
                actor_id=payload["actor_id"],
            )
        else:  # pragma: no cover - helper input is a closed set
            raise AssertionError("unknown registry operation")
        queue.put({
            "label": payload["label"],
            "pid": os.getpid(),
            "success": True,
            "created": result.get("created"),
        })
    except BaseException as exc:
        queue.put({
            "label": payload["label"],
            "pid": os.getpid(),
            "success": False,
            "error_type": type(exc).__name__,
            "error_code": getattr(exc, "code", None),
        })


def _ordered_actor_project_writer(config_root, run_root, label,
                                  first_inside, contender_started, queue) -> None:
    """Force B to contend while A holds the complete RMW transaction lock."""
    class OrderedBindings(ActorProjectBindings):
        def _acquire_lock(self):
            if label == "b":
                contender_started.set()
            return super()._acquire_lock()

        def _write_locked(self, bindings):
            if label == "a":
                first_inside.set()
                if not contender_started.wait(timeout=10):
                    raise TimeoutError("contending writer did not start")
            return super()._write_locked(bindings)

    try:
        if label == "b" and not first_inside.wait(timeout=10):
            raise TimeoutError("first writer did not enter the transaction")
        result = OrderedBindings(
            run_root, config_root=config_root,
            lock_root=Path(run_root) / "locks" / "actor-project-bindings",
        ).bind("ACTOR_" + label.upper(), "project:" + label)
        queue.put({
            "label": label,
            "pid": os.getpid(),
            "success": True,
            "created": result["created"],
        })
    except BaseException as exc:
        queue.put({
            "label": label,
            "pid": os.getpid(),
            "success": False,
            "error_type": type(exc).__name__,
            "error_code": getattr(exc, "code", None),
        })


def _collect_process_reports(processes, queue):
    for process in processes:
        process.join(timeout=20)
    hanging = [process for process in processes if process.is_alive()]
    for process in hanging:
        process.kill()
        process.join(timeout=5)
    assert hanging == []
    assert [process.exitcode for process in processes] == [0] * len(processes)
    reports = [queue.get(timeout=5) for _ in processes]
    queue.close()
    queue.join_thread()
    return sorted(reports, key=lambda item: item["label"])


def _run_registry_processes(config_root, run_root, operation, payloads):
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(len(payloads))
    queue = context.Queue()
    processes = [
        context.Process(
            target=_registry_writer_process,
            args=(operation, str(config_root), str(run_root), payload,
                  barrier, queue),
        )
        for payload in payloads
    ]
    for process in processes:
        process.start()
    return _collect_process_reports(processes, queue)


def test_registry_rmw_lock_deterministically_prevents_two_process_lost_update(
        tmp_path: Path) -> None:
    config = tmp_path / "config"
    run = tmp_path / "run"
    context = multiprocessing.get_context("spawn")
    first_inside = context.Event()
    contender_started = context.Event()
    queue = context.Queue()
    processes = [
        context.Process(
            target=_ordered_actor_project_writer,
            args=(str(config), str(run), label, first_inside,
                  contender_started, queue),
        )
        for label in ("a", "b")
    ]
    for process in processes:
        process.start()
    reports = _collect_process_reports(processes, queue)

    assert all(report["success"] for report in reports)
    assert all(report["created"] for report in reports)
    assert len({report["pid"] for report in reports}) == 2
    bindings = ActorProjectBindings(
        run, config_root=config,
        lock_root=run / "locks" / "actor-project-bindings")._load()
    assert {(row["actor_id"], row["project_id"]) for row in bindings} == {
        ("ACTOR_A", "project:a"), ("ACTOR_B", "project:b")}


@pytest.mark.parametrize("registry", [
    "actor", "actor_project", "transport",
])
def test_registry_distinct_entries_survive_two_process_writes(
        tmp_path: Path, registry: str) -> None:
    config = tmp_path / registry / "config"
    run = tmp_path / registry / "run"
    if registry == "actor":
        payloads = [
            {"label": label, "actor_id": "ACTOR_" + label.upper(),
             "credential": secrets.token_urlsafe(24)}
            for label in ("a", "b")
        ]
    elif registry == "actor_project":
        payloads = [
            {"label": label, "actor_id": "ACTOR_" + label.upper(),
             "project_id": "project:" + label}
            for label in ("a", "b")
        ]
    else:
        actors = ActorRegistry(
            run, config_root=config,
            lock_root=run / "locks" / "actor-registry")
        for label in ("a", "b"):
            actors.provision_owner_credential(
                "ACTOR_" + label.upper(), secrets.token_urlsafe(24))
        payloads = [
            {"label": label, "actor_id": "ACTOR_" + label.upper(),
             "subject": "subject-" + label}
            for label in ("a", "b")
        ]

    reports = _run_registry_processes(
        config, run, registry, payloads)
    assert all(report["success"] for report in reports)
    assert all(report["created"] for report in reports)
    assert len({report["pid"] for report in reports}) == 2
    if registry == "actor":
        persisted = set(ActorRegistry(
            run, config_root=config,
            lock_root=run / "locks" / "actor-registry")._load())
        assert persisted == {"ACTOR_A", "ACTOR_B"}
    elif registry == "actor_project":
        persisted = ActorProjectBindings(
            run, config_root=config,
            lock_root=run / "locks" / "actor-project-bindings")._load()
        assert {row["project_id"] for row in persisted} == {
            "project:a", "project:b"}
    else:
        persisted = TransportPrincipalBindings(
            run, actor_registry=actors, config_root=config,
            lock_root=run / "locks" / "transport-principal-bindings").list()
        assert {row["subject"] for row in persisted} == {
            "subject-a", "subject-b"}


def test_registry_bounded_six_process_pressure_preserves_every_success(
        tmp_path: Path) -> None:
    config = tmp_path / "config"
    run = tmp_path / "run"
    expected = set()
    for round_index in range(4):
        payloads = []
        for process_index in range(6):
            actor_id = f"PRESSURE_{round_index}_{process_index}"
            project_id = f"project:pressure-{round_index}-{process_index}"
            expected.add((actor_id, project_id))
            payloads.append({
                "label": f"{round_index}-{process_index}",
                "actor_id": actor_id,
                "project_id": project_id,
            })
        reports = _run_registry_processes(
            config, run, "actor_project", payloads)
        assert all(report["success"] for report in reports)
        assert all(report["created"] for report in reports)

    persisted = ActorProjectBindings(
        run, config_root=config,
        lock_root=run / "locks" / "actor-project-bindings")._load()
    assert {(row["actor_id"], row["project_id"]) for row in persisted} \
        == expected


def test_registry_same_key_semantics_remain_idempotent_or_conflict(
        tmp_path: Path) -> None:
    project_config = tmp_path / "project-same" / "config"
    project_run = tmp_path / "project-same" / "run"
    same_project = [
        {"label": label, "project_id": "project:same", "title": "Same"}
        for label in ("a", "b")
    ]
    same_reports = _run_registry_processes(
        project_config, project_run, "project", same_project)
    assert all(report["success"] for report in same_reports)
    assert sorted(report["created"] for report in same_reports) == [False, True]

    conflict_config = tmp_path / "project-conflict" / "config"
    conflict_run = tmp_path / "project-conflict" / "run"
    project_conflicts = [
        {"label": label, "project_id": "project:conflict",
         "title": "Title " + label.upper()}
        for label in ("a", "b")
    ]
    conflict_reports = _run_registry_processes(
        conflict_config, conflict_run, "project", project_conflicts)
    assert sum(report["success"] for report in conflict_reports) == 1
    rejected = next(report for report in conflict_reports
                    if not report["success"])
    assert rejected["error_code"] == "PROJECT_IDENTITY_CONFLICT"
    winner = next(report for report in conflict_reports if report["success"])
    persisted_project = ProjectRegistry(
        conflict_config,
        lock_root=conflict_run / "locks" / "project-registry",
    ).show("project:conflict")
    assert persisted_project["title"] == "Title " + winner["label"].upper()

    actor_config = tmp_path / "actor-conflict" / "config"
    actor_run = tmp_path / "actor-conflict" / "run"
    credentials = {label: secrets.token_urlsafe(24) for label in ("a", "b")}
    actor_conflicts = [
        {"label": label, "actor_id": "ACTOR_CONFLICT",
         "credential": credentials[label]}
        for label in ("a", "b")
    ]
    actor_reports = _run_registry_processes(
        actor_config, actor_run, "actor", actor_conflicts)
    assert sum(report["success"] for report in actor_reports) == 1
    actor_rejected = next(report for report in actor_reports
                          if not report["success"])
    assert actor_rejected["error_code"] == "ACTOR_CREDENTIAL_CONFLICT"
    actor_winner = next(report for report in actor_reports
                        if report["success"])
    actor_store = ActorRegistry(
        actor_run, config_root=actor_config,
        lock_root=actor_run / "locks" / "actor-registry")
    assert actor_store.authenticate(
        credentials[actor_winner["label"]])["actor_id"] == "ACTOR_CONFLICT"
    with pytest.raises(ActorRegistryError) as invalid:
        actor_store.authenticate(credentials[actor_rejected["label"]])
    assert invalid.value.code == "ACTOR_CREDENTIAL_INVALID"

    binding_config = tmp_path / "binding-same" / "config"
    binding_run = tmp_path / "binding-same" / "run"
    same_binding = [
        {"label": label, "actor_id": "ACTOR_SAME",
         "project_id": "project:same"}
        for label in ("a", "b")
    ]
    binding_reports = _run_registry_processes(
        binding_config, binding_run, "actor_project", same_binding)
    assert all(report["success"] for report in binding_reports)
    assert sorted(report["created"] for report in binding_reports) == [False, True]

    transport_config = tmp_path / "transport-same" / "config"
    transport_run = tmp_path / "transport-same" / "run"
    transport_actors = ActorRegistry(
        transport_run, config_root=transport_config,
        lock_root=transport_run / "locks" / "actor-registry")
    transport_actors.provision_owner_credential(
        "ACTOR_SAME", secrets.token_urlsafe(24))
    same_transport = [
        {"label": label, "actor_id": "ACTOR_SAME",
         "subject": "subject-same"}
        for label in ("a", "b")
    ]
    transport_reports = _run_registry_processes(
        transport_config, transport_run, "transport", same_transport)
    assert sum(report["success"] for report in transport_reports) == 1
    transport_rejected = next(report for report in transport_reports
                              if not report["success"])
    assert transport_rejected["error_code"] == \
        "TRANSPORT_BINDING_ALREADY_EXISTS"
    transport_rows = TransportPrincipalBindings(
        transport_run, actor_registry=transport_actors,
        config_root=transport_config,
        lock_root=transport_run / "locks" / "transport-principal-bindings",
    ).list()
    assert len(transport_rows) == 1
    assert transport_rows[0]["actor_id"] == "ACTOR_SAME"


def test_registry_reads_create_no_paths_or_writer_locks(
        tmp_path: Path) -> None:
    state = tmp_path / "read-only-state"
    config = state / "config"
    run = state / "run"
    project_store = ProjectRegistry(
        config, lock_root=run / "locks" / "project-registry")
    actor_store = ActorRegistry(run, config_root=config)
    binding_store = ActorProjectBindings(run, config_root=config)
    transport_store = TransportPrincipalBindings(
        run, actor_registry=actor_store, config_root=config)

    assert project_store.show("project:absent") is None
    assert actor_store.show("ACTOR_ABSENT")["registered"] is False
    assert binding_store.check("ACTOR_ABSENT", "project:absent") is False
    assert binding_store.list_for_actor("ACTOR_ABSENT") == []
    assert binding_store.list_for_project("project:absent") == []
    assert transport_store.list() == []
    assert not state.exists()


def test_registry_files_and_independent_locks_follow_five_root_routing(
        tmp_path: Path) -> None:
    state = tmp_path / "state"
    config = state / "config"
    run = state / "run"
    credential = secrets.token_urlsafe(24)
    project_store = ProjectRegistry(
        config, lock_root=run / "locks" / "project-registry")
    actor_store = ActorRegistry(run, config_root=config)
    binding_store = ActorProjectBindings(run, config_root=config)
    transport_store = TransportPrincipalBindings(
        run, actor_registry=actor_store, config_root=config)

    project_store.register("project:routing", title="Routing")
    actor_store.provision_owner_credential("ACTOR_ROUTING", credential)
    binding_store.bind("ACTOR_ROUTING", "project:routing")
    transport_store.bind(
        transport_profile_id=REMOTE_OAUTH,
        issuer="https://issuer.example",
        subject="routing-subject",
        client_id_or_azp="routing-client",
        actor_id="ACTOR_ROUTING",
    )

    assert {path.name for path in config.glob("*.json")} == {
        "project-registry.json", "actor-registry.json",
        "actor-project-bindings.json", "transport-principal-bindings.json",
    }
    lock_owners = {
        "project-registry", "actor-registry", "actor-project-bindings",
        "transport-principal-bindings",
    }
    assert all(
        (run / "locks" / owner / "writer.lock").is_file()
        for owner in lock_owners)
    assert not list(run.rglob("*.json"))
    assert not list(config.rglob("writer.lock"))
    assert not any(config.joinpath(name).exists() for name in (
        "actor-registry-lock", "actor-project-bindings-lock",
        "transport-principal-bindings-lock",
    ))
    assert all(
        credential.encode("utf-8") not in path.read_bytes()
        for root in (config, run)
        for path in root.rglob("*") if path.is_file())


def test_registry_exception_releases_lock_for_next_writer(
        tmp_path: Path) -> None:
    config = tmp_path / "config"
    run = tmp_path / "run"
    lock_root = run / "locks" / "actor-project-bindings"

    class FailingBindings(ActorProjectBindings):
        def _write_locked(self, bindings):
            raise RuntimeError("controlled persistence failure")

    failing = FailingBindings(
        run, config_root=config, lock_root=lock_root)
    with pytest.raises(RuntimeError, match="controlled persistence failure"):
        failing.bind("ACTOR_FAIL", "project:fail")
    assert failing._lock.held is False

    succeeding = ActorProjectBindings(
        run, config_root=config, lock_root=lock_root)
    assert succeeding.bind(
        "ACTOR_RECOVER", "project:recover")["created"] is True
