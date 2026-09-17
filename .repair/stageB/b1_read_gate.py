"""Stage B1 driver - CANONICAL_READ_GENERATION_AND_INTEGRITY.

Three worlds, each measured through the REAL read entry points:
  W1 same-generation      : legal write then read  -> must succeed
  W2 downstream failure   : journal advances, projection does not -> must fail closed
  W3 poisoned projection  : journal unchanged, projection content altered
                            -> health says REBUILD_REQUIRED; reads must not serve it silently

Also records the pre-fix behaviour so the change is measurable
(--baseline mode reads the unpatched module set via the frozen source copy).
"""
import argparse
import json
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402
from console_runtime.receipt_schema import RECEIPT_VERSION  # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("--out", required=True)
parser.add_argument("--label", default="fixed")
args = parser.parse_args()

report = {"label": args.label, "worktree": str(WT), "worlds": {}}


def make_world(prefix):
    tmp = Path(tempfile.mkdtemp(prefix=prefix))
    canonical = tmp / "canonical"
    w = build_world(canonical)
    w["eng"].close()
    w["proj"].close()
    f = Fts5DiscoveryIndex(str(canonical))
    f.rebuild()
    f.close()
    run = tmp / "run"
    readmodel = tmp / "readmodel"
    run.mkdir()
    readmodel.mkdir()
    gateway = OrchestratorGateway(
        canonical_root_dir=str(canonical), run_dir_path=str(run),
        readmodel_dir_path=str(readmodel), delegation_mode="CONFIRM_ON_HIGH_IMPACT")
    return tmp, canonical, gateway


def submit(gateway, tag):
    rev = gateway.project_context("project:sandbox-alpha")["canonical_revision"]
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-B1-%s" % tag,
        "task_id": "B1-%s" % tag,
        "actor": "WEB_CHATGPT",
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": rev, "starting_state": {"status": "OPEN"}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
        "facts": [{"fact": "stage B1 world %s" % tag}],
        "decisions": [], "friction": [],
        "verification": [{"test": "b1", "result": "PASS"}],
        "unresolved": [], "next_actions": [{"action": "independent review"}],
        "constraints": [], "evidence": [], "git": {"before": None, "after": None},
    }
    return gateway.submit_engineering_receipt(receipt, transport="CLI")


def read_probe(gateway, canonical):
    """Drive the real read entry point and record what it claims.

    NOTE: gateway.recall()/project_context() convert exceptions into a response
    body via _error(), so the probe must report the BODY status and the reason
    code, not the transport-level outcome.
    """
    out = {}
    try:
        pack = gateway.recall(query="stage B1 world", project_id="project:sandbox-alpha",
                              intent="CURRENT_CONTEXT")
        body_status = pack.get("status")
        reason = ((pack.get("result") or {}).get("error_code")
                  or (pack.get("error") or {}).get("code") or pack.get("reason_code"))
        served_entities = bool((pack.get("included") or {}).get("memories")
                               or (pack.get("result") or {}).get("included"))
        out["recall"] = {
            "status": body_status,
            "reason": reason,
            "canonical_revision": pack.get("canonical_revision"),
            "served_entities": served_entities,
            "failed_closed": body_status != "OK",
        }
    except Exception as exc:  # noqa: BLE001
        out["recall"] = {"status": "RAISED", "failed_closed": True,
                         "exc": "%s: %s" % (type(exc).__name__, str(exc)[:160])}
    try:
        ctx = gateway.project_context("project:sandbox-alpha")
        body_status = ctx.get("status")
        reason = ((ctx.get("result") or {}).get("error_code")
                  or (ctx.get("error") or {}).get("code") or ctx.get("reason_code"))
        out["project_context"] = {"status": body_status, "reason": reason,
                                  "canonical_revision": ctx.get("canonical_revision"),
                                  "failed_closed": body_status != "OK"}
    except Exception as exc:  # noqa: BLE001
        out["project_context"] = {"status": "RAISED", "failed_closed": True,
                                  "exc": "%s: %s" % (type(exc).__name__, str(exc)[:160])}
    # raw gate state, for diagnosis
    try:
        from console_runtime.canonical import CanonicalSession
        with CanonicalSession(str(canonical)) as s:
            state, detail = s.read_gate()
        out["read_gate"] = {"state": state, "detail": detail}
    except Exception as exc:  # noqa: BLE001
        out["read_gate"] = {"state": "UNREADABLE", "exc": str(exc)[:160]}
    return out


# ------------------------------------------------------------------ W1
tmp, canonical, gateway = make_world("emh-b1-w1-")
r = submit(gateway, "SAME-GEN")
report["worlds"]["W1_same_generation"] = {
    "isolation_root": str(tmp),
    "submit": {"status": r.get("ingestion_status"), "reason": r.get("reason_code")},
    "reads": read_probe(gateway, canonical),
}

# ------------------------------------------------------------------ W2
# Inject the failure at the real downstream advance point: the projection
# transaction is what carries the derived state forward after a canonical
# commit, so failing it leaves Journal ahead of the projection (RC-13).
tmp, canonical, gateway = make_world("emh-b1-w2-")
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402

_injected = {}
_failing = None
if hasattr(SQLiteProjection, "_apply_transaction"):
    _failing = "_apply_transaction"
elif hasattr(SQLiteProjection, "apply_events"):
    _failing = "apply_events"
if _failing is not None:
    _original = getattr(SQLiteProjection, _failing)

    def failing(self, *a, **k):
        raise OSError("INJECTED_DOWNSTREAM_FAILURE")

    setattr(SQLiteProjection, _failing, failing)
    try:
        r2 = submit(gateway, "LAGGED")
    finally:
        setattr(SQLiteProjection, _failing, _original)
    _injected["method"] = _failing
else:
    r2 = {"ingestion_status": "NOT_INJECTED"}
report["worlds"]["W2_downstream_failure"] = {
    "isolation_root": str(tmp),
    "injection_point": _injected.get("method"),
    "submit": {"status": r2.get("ingestion_status"), "reason": r2.get("reason_code"),
               "canonical_effect": r2.get("canonical_effect")},
    "reads": read_probe(gateway, canonical),
}

# ------------------------------------------------------------------ W3
# RC-17's real shape: the projection row is edited AND its digest is recomputed
# so that a row-level integrity check is the only thing that can catch it.
tmp, canonical, gateway = make_world("emh-b1-w3-")
import sqlite3  # noqa: E402
from runtime.jcs import jcs_sha256_hex  # noqa: E402

db = canonical / "canonical_projection.sqlite3"
poisoned = 0
conn = sqlite3.connect(str(db))
try:
    rows = conn.execute(
        "SELECT entity_id, canonical_json FROM canonical_entities "
        "WHERE entity_type='MEMORY' ORDER BY entity_id LIMIT 1").fetchall()
    for entity_id, raw in rows:
        body = json.loads(raw)
        if "claim" in body:
            body["claim"] = "POISONED_CLAIM_NOT_IN_JOURNAL"
        elif "summary" in body:
            body["summary"] = "POISONED_SUMMARY_NOT_IN_JOURNAL"
        new_json = json.dumps(body, ensure_ascii=False)
        # recompute the stored digest so only content verification can catch it
        new_digest = jcs_sha256_hex(body)
        conn.execute(
            "UPDATE canonical_entities SET canonical_json=?, entity_digest=? "
            "WHERE entity_id=?", (new_json, new_digest, entity_id))
        poisoned += 1
    conn.commit()
finally:
    conn.close()
report["worlds"]["W3_poisoned_projection"] = {
    "isolation_root": str(tmp),
    "poisoned_rows": poisoned,
    "reads": read_probe(gateway, canonical),
    "health_rebuild_required": None,
}
try:
    h = gateway.health()
    report["worlds"]["W3_poisoned_projection"]["health_rebuild_required"] = json.dumps(
        h, ensure_ascii=False)[:300]
except Exception as exc:  # noqa: BLE001
    report["worlds"]["W3_poisoned_projection"]["health_rebuild_required"] = (
        "RAISED: %s" % str(exc)[:120])

Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
summary = {k: {"gate": v["reads"]["read_gate"]["state"],
               "recall": v["reads"]["recall"]["status"],
               "context": v["reads"]["project_context"]["status"]}
           for k, v in report["worlds"].items()}
print(json.dumps(summary, indent=2, ensure_ascii=False))
