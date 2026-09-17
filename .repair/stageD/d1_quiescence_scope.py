"""Stage D driver - QUIESCENCE_SCOPE (RT-01) scope correction.

Reproduces the independent reviewer's counterexample and verifies the corrected
claim:

  1. after block_writes() returns, a subsequent write is STILL refused
     (the reviewer disproved "lock released => writes resume")
  2. the returned claim now states its real scope: Candidate Store admission lock,
     released before return, canonical Journal writer explicitly NOT observed

Reuses the shipped fence-test harness (make_control) rather than inventing a
parallel fixture.
"""
import json
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]
sys.path.insert(0, str(WT / "tests" / "console"))

import pytest  # noqa: E402
from console_runtime import installation as install  # noqa: E402
from console_runtime import candidate_store as module  # noqa: E402
from test_candidate_store_write_fence import (  # type: ignore  # noqa: E402
    make_control, writable, create,
)


report = {"checks": []}


def check(name, ok, detail=""):
    report["checks"].append({"check": name, "ok": bool(ok), "detail": str(detail)[:300]})


tmp_path = Path(tempfile.mkdtemp(prefix="emh-rt01-"))
mp = pytest.MonkeyPatch()
try:
    manager, store_path, _record = make_control(tmp_path, mp)
    # V2 guard record (the fence harness helper); block_writes requires V2.
    writable(manager)
    store = module.CandidateStore(store_path)
    create(store)                       # a real candidate exists
    before = store_path.read_bytes()

    claim = manager.block_writes()

    check("claim_mode_write_blocked", claim.get("mode") == "WRITE_BLOCKED", claim.get("mode"))
    check("legacy_field_preserved", claim.get("admitted_writers_drained") is True)
    check("scope_stated_as_candidate_store",
          claim.get("admitted_writers_drained_scope") == "CANDIDATE_STORE_ADMISSION_LOCK",
          claim.get("admitted_writers_drained_scope"))
    check("lock_release_disclosed",
          claim.get("admitted_writers_drained_released_before_return") is True)
    check("canonical_journal_explicitly_not_observed",
          claim.get("canonical_journal_writer_observed") is False)
    check("scope_note_present", bool(claim.get("scope_note")))
    check("lock_root_is_candidate_store_lock",
          ".candidates.jsonl.lock" in str(claim.get("admitted_writers_drained_lock_root")),
          claim.get("admitted_writers_drained_lock_root"))

    # 1) the barrier must still hold AFTER the claim was returned.
    #    This mirrors test_blocked_modes_deny_before_data_io: the persisted
    #    WRITE_BLOCKED state, not the released lock, is what refuses the write.
    refused = None
    try:
        create(module.CandidateStore(store_path))
    except install.InstallationError as exc:
        refused = "InstallationError: %s" % str(exc)[:140]
    except Exception as exc:  # noqa: BLE001
        refused = "%s: %s" % (type(exc).__name__, str(exc)[:140])
    check("subsequent_write_still_refused_after_return", refused is not None,
          refused or "NOT REFUSED")
    check("refusal_is_production_write_blocked",
          bool(refused) and "PRODUCTION_WRITE_BLOCKED" in str(refused), refused)

    after = store_path.read_bytes()
    check("candidate_store_bytes_unchanged", before == after,
          "before=%s after=%s" % (len(before), len(after)))

    report["claim"] = claim
    report["refusal"] = refused
finally:
    mp.undo()

report["passed"] = all(c["ok"] for c in report["checks"])
report["failed"] = [c for c in report["checks"] if not c["ok"]]
Path(sys.argv[1]).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
print(json.dumps({"passed": report["passed"], "checks": len(report["checks"]),
                  "failed": report["failed"]}, indent=2, ensure_ascii=False))
