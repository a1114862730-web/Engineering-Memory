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


def _write_complete_readmodel(output, revision):
    """写一个**真的完备**的派生制品（不是空壳）。

    RC-26 修复后，`build_status=READY` 是自报值，不足以让制品判为就绪：
    还必须满足文件清单齐备、非空、逐文件 SHA-256 一致、manifest 自绑定。
    本用例关心的是 revision 收敛，所以夹具必须给出一个本来健康的制品，
    否则测的就不是收敛语义了。

    IR-C1-F03（Correction #2）：只证明"清单里列出的文件都对"仍不足以判就绪——
    还必须具备消费方实际读取的**载体**（README 锚点 + 四个 catalog 载体）与
    可解析的 catalog 指针。空房间列表时四个 catalog 载体即最小合法集合。
    """
    import hashlib

    from runtime.jcs import jcs_sha256_hex

    (output / "catalog").mkdir(parents=True, exist_ok=True)
    catalog = json.dumps({"rooms": []}, ensure_ascii=False)
    registry = json.dumps({"rooms": []}, ensure_ascii=False)
    files = {
        "catalog/catalog.json": catalog.encode(),
        "catalog/room-registry.json": registry.encode(),
        "catalog/knowledge-map.jsonl": b"",
        "catalog/lineage-index.md": b"# Lineage\n",
        "README.md": b"# Read Model\n\nEMH_FRONTDOOR_V1\n",
    }
    hashes = {}
    for rel, payload in files.items():
        target = output / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        hashes[rel] = hashlib.sha256(payload).hexdigest()
    manifest_body = {
        "build_status": "READY",
        "canonical_revision": revision,
        "file_count": len(hashes),
        "files": hashes,
        "output_digest": jcs_sha256_hex({"files": hashes}),
    }
    (output / "manifest.json").write_text(
        json.dumps(manifest_body), encoding="utf-8")


def test_readmodel_health_requires_manifest_revision_convergence(tmp_path):
    expected = "journal:" + "a" * 64
    stale = "journal:" + "b" * 64
    missing = tmp_path / "missing"
    assert readmodel_health(
        missing, expected_canonical_revision=expected)["status"] == "MISSING"

    output = tmp_path / "readmodel"
    _write_complete_readmodel(output, expected)

    matching = readmodel_health(
        output, expected_canonical_revision=expected)
    assert matching["status"] == "OK"
    assert matching["canonical_revision"] == expected

    _write_complete_readmodel(output, stale)
    divergent = readmodel_health(
        output, expected_canonical_revision=expected)
    assert divergent["status"] == "STALE"
    assert divergent["canonical_revision"] == stale
    assert divergent["expected_canonical_revision"] == expected
