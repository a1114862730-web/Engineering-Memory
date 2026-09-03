import json

from console import emh
from console_runtime.health import (
    STALE_CANDIDATE_AGE_SECONDS,
    candidate_health,
    readmodel_health,
)


def test_candidate_health_reports_oldest_age_and_stale_count():
    candidates = [
        {"candidate_id": "CAND-OLD", "status": "READY_FOR_REVIEW",
         "created_at": "2026-08-01T00:00:00Z"},
        {"candidate_id": "CAND-BOUNDARY", "status": "DETECTED",
         "created_at": "2026-08-08T00:00:00Z"},
        {"candidate_id": "CAND-RECENT", "status": "PREPARED",
         "created_at": "2026-08-14T00:00:00Z"},
        {"candidate_id": "CAND-DONE", "status": "APPROVED",
         "created_at": "2026-07-01T00:00:00Z"},
    ]

    result = candidate_health(candidates, now="2026-08-15T00:00:00Z")

    assert STALE_CANDIDATE_AGE_SECONDS == 604800
    assert result == {
        "total_pending": 3,
        "oldest_pending": "CAND-OLD",
        "oldest_pending_age": 14 * 24 * 60 * 60,
        "stale_candidates": 2,
    }


def test_candidate_health_is_observational_for_bad_or_future_timestamps():
    candidates = [
        {"candidate_id": "CAND-BAD", "status": "READY_FOR_REVIEW",
         "created_at": "not-a-time"},
        {"candidate_id": "CAND-FUTURE", "status": "DETECTED",
         "created_at": "2026-08-16T00:00:00Z"},
    ]

    result = candidate_health(candidates, now="2026-08-15T00:00:00Z")

    assert result == {
        "total_pending": 2,
        "oldest_pending": "CAND-FUTURE",
        "oldest_pending_age": 0,
        "stale_candidates": 0,
    }
    assert [candidate["status"] for candidate in candidates] == [
        "READY_FOR_REVIEW", "DETECTED"]


def test_emh_status_displays_candidate_health(monkeypatch, capsys):
    monkeypatch.setattr(emh, "build_health", lambda: {
        "canonical_root": "D:/canonical",
        "canonical": {"revision": "journal:test", "sequence": 1,
                      "state_digest": "a" * 64},
        "sqlite": {"health": "CURRENT_AT_CHECKPOINT"},
        "fts": {"health": "CURRENT_AT_PROJECTION"},
        "read_model": {"status": "OK"},
        "candidates": {"total": 3, "needs_review": 1, "pending": 2},
        "candidate_health": {
            "total_pending": 2,
            "oldest_pending": "CAND-OLD",
            "oldest_pending_age": 604801,
            "stale_candidates": 1,
        },
        "rejected_attempts": {},
        "latest_failure": None,
    })

    assert emh.cmd_status(None) == 0
    output = capsys.readouterr().out
    assert "candidate_health: total_pending=2 stale_candidates=1" in output
    assert "oldest_pending : CAND-OLD age_seconds=604801" in output


def test_readmodel_health_requires_manifest_revision_convergence(tmp_path):
    expected = "journal:" + "a" * 64
    stale = "journal:" + "b" * 64
    missing = tmp_path / "missing"
    assert readmodel_health(
        missing, expected_canonical_revision=expected)["status"] == "MISSING"

    output = tmp_path / "readmodel"
    (output / "catalog").mkdir(parents=True)
    (output / "catalog" / "catalog.json").write_text(
        json.dumps({"rooms": []}), encoding="utf-8")
    manifest = output / "manifest.json"
    manifest.write_text(json.dumps({
        "build_status": "READY",
        "canonical_revision": expected,
    }), encoding="utf-8")

    matching = readmodel_health(
        output, expected_canonical_revision=expected)
    assert matching["status"] == "OK"
    assert matching["canonical_revision"] == expected

    manifest.write_text(json.dumps({
        "build_status": "READY",
        "canonical_revision": stale,
    }), encoding="utf-8")
    divergent = readmodel_health(
        output, expected_canonical_revision=expected)
    assert divergent["status"] == "STALE"
    assert divergent["canonical_revision"] == stale
    assert divergent["expected_canonical_revision"] == expected
