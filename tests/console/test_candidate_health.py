from console import emh
from console_runtime.health import (
    STALE_CANDIDATE_AGE_SECONDS,
    candidate_health,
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
