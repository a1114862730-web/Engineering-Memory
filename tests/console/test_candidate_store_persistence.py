"""CandidateStore chained-append persistence and failure boundaries."""
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime.candidate_store import (  # noqa: E402
    CandidateStore, CandidateStoreCorruptError, _STORE_RECORD_KEY,
    _store_record_digest,
)
from runtime.jcs import canonical_json  # noqa: E402
import console_runtime.candidate_store as candidate_store_module  # noqa: E402


def _create(store, label, *, report_id=None):
    return store.create(
        candidate_type="RUNTIME_OBSERVATION",
        project_id="project:sandbox-alpha",
        room_id="room:sandbox-alpha",
        claim="candidate %s" % label,
        claim_domain="INTERPRETATION",
        evidence={"source": "synthetic", "label": label},
        intake_source={
            "source_store": "INGESTION_ENVELOPE_STORE",
            "fetch": {
                "ingestion_id": "ING-%s" % label,
                "report_id": report_id or "EFR-%s" % label,
            },
        },
    )


def _rows(path):
    return [json.loads(line) for line in path.read_text(
        encoding="utf-8").splitlines() if line.strip()]


def test_create_update_queries_reopen_without_full_rewrite(tmp_path):
    path = tmp_path / "candidates.jsonl"
    store = CandidateStore(path)

    with store.measure_io() as metrics:
        created = _create(store, "ONE", report_id="EFR-ONE")
        updated = store.update(
            created["candidate_id"],
            expected_candidate_digest=created["candidate_digest"],
            status="FAILED", errors=["controlled failure"],
        )

    assert updated["status"] == "FAILED"
    assert store.get(created["candidate_id"])["errors"] == [
        "controlled failure"]
    assert [item["candidate_id"] for item in store.all()] == [
        created["candidate_id"]]
    assert store.by_receipt_id("EFR-ONE")[0]["candidate_id"] == \
        created["candidate_id"]
    assert CandidateStore(path).get(created["candidate_id"])["status"] == \
        "FAILED"

    assert len(_rows(path)) == 2
    assert metrics["rewrite_operations"] == 0
    assert metrics["atomic_replace_operations"] == 0
    assert metrics["append_operations"] == 2
    assert metrics["durable_append_operations"] == 2
    assert metrics["records_written"] == 2
    assert metrics["bytes_written"] < 2 * path.stat().st_size


def test_legacy_snapshot_is_readable_and_next_write_is_chained(tmp_path):
    seed_path = tmp_path / "seed.jsonl"
    legacy = _create(CandidateStore(seed_path), "LEGACY")
    path = tmp_path / "candidates.jsonl"
    path.write_text(canonical_json(legacy) + "\n", encoding="utf-8")

    store = CandidateStore(path)
    assert store.get(legacy["candidate_id"]) == legacy
    updated = store.update(
        legacy["candidate_id"],
        expected_candidate_digest=legacy["candidate_digest"],
        status="REJECTED", reject_reason="legacy migration test",
    )

    rows = _rows(path)
    assert _STORE_RECORD_KEY not in rows[0]
    assert rows[1][_STORE_RECORD_KEY]["sequence"] == 2
    assert rows[1][_STORE_RECORD_KEY]["previous_record_digest"]
    assert updated["candidate_id"] == legacy["candidate_id"]
    assert CandidateStore(path).get(legacy["candidate_id"])["status"] == \
        "REJECTED"


@pytest.mark.parametrize("tail", [
    b'{', b'{"_', b'{"_candidate_store_record":',
])
def test_unterminated_chained_tail_reads_old_and_writer_recovers(
        tmp_path, tail):
    path = tmp_path / "candidates.jsonl"
    store = CandidateStore(path)
    created = _create(store, "PARTIAL")
    with path.open("ab") as handle:
        handle.write(tail)

    assert CandidateStore(path, read_only=True).get(
        created["candidate_id"])["status"] == "DETECTED"

    writer = CandidateStore(path)
    with writer.measure_io() as metrics:
        writer.update(
            created["candidate_id"],
            expected_candidate_digest=created["candidate_digest"],
            status="FAILED", errors=["after recovery"],
        )
    assert metrics["partial_tail_recoveries"] == 1
    assert path.read_bytes().endswith(b"\n")
    assert CandidateStore(path).get(created["candidate_id"])["status"] == \
        "FAILED"


@pytest.mark.parametrize("mutation", ["candidate", "record_digest"])
def test_complete_record_corruption_fails_closed(tmp_path, mutation):
    path = tmp_path / "candidates.jsonl"
    _create(CandidateStore(path), "CORRUPT")
    rows = _rows(path)
    if mutation == "candidate":
        rows[-1]["claim"] = "tampered claim"
    else:
        rows[-1][_STORE_RECORD_KEY]["record_digest"] = "0" * 64
    path.write_text("\n".join(canonical_json(row) for row in rows) + "\n",
                    encoding="utf-8")

    with pytest.raises(CandidateStoreCorruptError):
        CandidateStore(path, read_only=True).all()


def test_duplicate_and_stale_chained_transitions_fail_closed(tmp_path):
    duplicate_path = tmp_path / "duplicate.jsonl"
    _create(CandidateStore(duplicate_path), "DUPLICATE")
    last_line = duplicate_path.read_bytes().splitlines(keepends=True)[-1]
    with duplicate_path.open("ab") as handle:
        handle.write(last_line)
    with pytest.raises(CandidateStoreCorruptError):
        CandidateStore(duplicate_path).all()

    stale_path = tmp_path / "stale.jsonl"
    _create(CandidateStore(stale_path), "STALE")
    stale = _rows(stale_path)[-1]
    candidate = dict(stale)
    metadata = dict(candidate.pop(_STORE_RECORD_KEY))
    metadata["sequence"] += 1
    metadata["previous_record_digest"] = "0" * 64
    metadata["record_digest"] = _store_record_digest(
        candidate, metadata["sequence"], metadata["previous_record_digest"])
    candidate[_STORE_RECORD_KEY] = metadata
    with stale_path.open("ab") as handle:
        handle.write((canonical_json(candidate) + "\n").encode("utf-8"))
    with pytest.raises(CandidateStoreCorruptError):
        CandidateStore(stale_path).all()


def test_concurrent_writers_preserve_different_and_same_candidate_updates(
        tmp_path):
    path = tmp_path / "candidates.jsonl"
    seed = CandidateStore(path)
    first = _create(seed, "FIRST")
    second = _create(seed, "SECOND")
    barrier = threading.Barrier(3)
    failures = []

    def update(candidate, **fields):
        try:
            barrier.wait()
            CandidateStore(path).update(
                candidate["candidate_id"],
                expected_candidate_digest=candidate["candidate_digest"],
                **fields,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    threads = [
        threading.Thread(target=update, args=(first,), kwargs={
            "status": "FAILED", "errors": ["first"]}),
        threading.Thread(target=update, args=(second,), kwargs={
            "status": "REJECTED", "reject_reason": "second"}),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=10)
    assert not failures
    reopened = CandidateStore(path)
    assert reopened.get(first["candidate_id"])["errors"] == ["first"]
    assert reopened.get(second["candidate_id"])["reject_reason"] == "second"

    same_barrier = threading.Barrier(3)
    failures.clear()

    def update_same(**fields):
        try:
            same_barrier.wait()
            CandidateStore(path).update(
                first["candidate_id"],
                expected_candidate_digest=first["candidate_digest"],
                **fields,
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    same_threads = [
        threading.Thread(target=update_same, kwargs={"errors": ["same"]}),
        threading.Thread(target=update_same, kwargs={
            "reject_reason": "same candidate"}),
    ]
    for thread in same_threads:
        thread.start()
    same_barrier.wait()
    for thread in same_threads:
        thread.join(timeout=10)
    assert not failures
    combined = CandidateStore(path).get(first["candidate_id"])
    assert combined["errors"] == ["same"]
    assert combined["reject_reason"] == "same candidate"


def test_reader_during_partial_append_sees_old_then_new(
        tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    writer = CandidateStore(path)
    created = _create(writer, "PUBLICATION")
    partial_written = threading.Event()
    finish = threading.Event()
    failures = []

    def paused_append(payload):
        split = len(payload) // 2
        flags = os.O_WRONLY | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        fd = os.open(path, flags)
        try:
            os.write(fd, payload[:split])
            partial_written.set()
            assert finish.wait(timeout=10)
            os.write(fd, payload[split:])
            os.fsync(fd)
        finally:
            os.close(fd)

    monkeypatch.setattr(writer, "_write_append", paused_append)

    def mutate():
        try:
            writer.update(
                created["candidate_id"],
                expected_candidate_digest=created["candidate_digest"],
                status="FAILED", errors=["published"],
            )
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    thread = threading.Thread(target=mutate)
    thread.start()
    assert partial_written.wait(timeout=10)
    assert CandidateStore(path, read_only=True).get(
        created["candidate_id"])["status"] == "DETECTED"
    finish.set()
    thread.join(timeout=10)
    assert not failures
    assert CandidateStore(path, read_only=True).get(
        created["candidate_id"])["status"] == "FAILED"


def test_failure_before_append_preserves_old_state(tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    store = CandidateStore(path)
    created = _create(store, "BEFORE")

    def fail_before_write(_payload):
        raise OSError("injected before append")

    monkeypatch.setattr(store, "_write_append", fail_before_write)
    with pytest.raises(OSError, match="injected before append"):
        store.update(
            created["candidate_id"],
            expected_candidate_digest=created["candidate_digest"],
            status="FAILED", errors=["must not publish"],
        )
    assert CandidateStore(path).get(created["candidate_id"])["status"] == \
        "DETECTED"


def test_bounded_delta_compaction_is_atomic_and_preserves_latest_state(
        tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    monkeypatch.setattr(
        candidate_store_module, "_COMPACTION_DELTA_RECORDS", 2)
    store = CandidateStore(path)
    created = _create(store, "COMPACT")
    store.update(created["candidate_id"], errors=["one"])
    store.update(created["candidate_id"], errors=["two"])

    with store.measure_io() as metrics:
        store.update(created["candidate_id"], errors=["three"])

    assert metrics["compaction_operations"] == 1
    assert metrics["rewrite_operations"] == 1
    assert metrics["append_operations"] == 1
    assert metrics["atomic_replace_operations"] == 1
    assert len(_rows(path)) == 2
    assert CandidateStore(path).get(created["candidate_id"])["errors"] == [
        "three"]


def test_compaction_publish_failure_keeps_previous_complete_generation(
        tmp_path, monkeypatch):
    path = tmp_path / "candidates.jsonl"
    monkeypatch.setattr(
        candidate_store_module, "_COMPACTION_DELTA_RECORDS", 1)
    store = CandidateStore(path)
    created = _create(store, "COMPACT-FAIL")
    store.update(created["candidate_id"], errors=["durable before failure"])

    def fail_replace(_source, _target):
        raise OSError("injected compaction publish failure")

    monkeypatch.setattr(candidate_store_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="injected compaction publish failure"):
        store.update(created["candidate_id"], errors=["must not publish"])

    reopened = CandidateStore(path)
    assert reopened.get(created["candidate_id"])["errors"] == [
        "durable before failure"]
    assert not list(path.parent.glob(".%s.*.tmp" % path.name))
