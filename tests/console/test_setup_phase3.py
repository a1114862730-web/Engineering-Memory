"""Setup Phase III Package 1: true read-only behavioral gates.

Every fixture is synthetic and lives below pytest's System Temp directory.
The tests deliberately observe both the final filesystem snapshot and files
that exist while a read session is still open: post-close equality alone does
not prove that the reader was non-mutating.
"""
from __future__ import annotations

import hashlib
import json
import os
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

from console_runtime.bootstrap import restore_engineering_context
from console_runtime.candidate_store import (
    CandidateStore,
    CandidateStoreCorruptError,
    CandidateStoreReadOnlyError,
)
from console_runtime.canonical import CanonicalSession
from console_runtime.health import build_health
from console_runtime.orchestrator import OrchestratorGateway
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
