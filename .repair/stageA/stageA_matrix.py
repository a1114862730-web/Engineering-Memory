"""Stage A driver - credential zero-persistence root family.

Runs the SAME 15-shape matrix the independent reviewer used, against the real
shared sensitivity policy, and records where each shape is stopped.

Two layers are measured separately so the evidence cannot be overstated:
  L1  policy predicate   : classify_structured_source(...) decision
  L2  durable consequence: does the receipt path reach candidate/journal?

Modes:
  --pre    measure the baseline (must FAIL on the 10 uncovered shapes)
  --post   measure after the fix (must block all 15 and keep the negatives legal)

Writes one JSON per run; never mutates product files.
"""
import argparse
import hashlib
import json
import sys
import tempfile
from pathlib import Path

WT = Path(__file__).resolve().parents[2]   # .repair/stageA/x.py -> worktree root
assert (WT / "ingestion" / "sensitivity.py").is_file(), "worktree root not resolved: %s" % WT
sys.path[:0] = [str(WT), str(WT / "console"), str(WT / "tests" / "runtime")]

# --------------------------------------------------------------- shape matrix
# Synthetic and NON-FUNCTIONAL. Same shapes the reviewer used.
POSITIVE_SHAPES = {
    "JWT_bare": ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                 "eyJzdWIiOiJBVURJVC1TWU5USEVUSUMiLCJpYXQiOjE3MDAwMDAwMDB9."
                 "c3ludGhldGljLXNpZ25hdHVyZS1ub3QtYS1yZWFsLWtleQ"),
    "github_pat": "ghp_" + "A" * 36,
    "github_fine_grained": "github_pat_" + "B" * 22,
    "gitlab_pat": "glpat-" + "C" * 20,
    "slack_bot": "xoxb-" + "1" * 12 + "-" + "2" * 12 + "-" + "D" * 24,
    "stripe_live": "sk_live_" + "E" * 24,
    "google_api": "AIza" + "F" * 35,
    "npm_token": "npm_" + "G" * 36,
    "openai_sk": "sk-" + "H" * 32,
    "aws_access_key": "AKIA" + "I" * 16,
    "password_assign": "password=" + "J" * 16,
    "pem_private_key": "-----BEGIN RSA PRIVATE KEY-----",
    "aws_secret_assign": "aws_secret_access_key = " + "K" * 40,
    "db_url_with_password": "postgres://user:" + "L" * 16 + "@localhost:5432/db",
    "oauth_bearer": "Bearer " + "M" * 40,
}
# Shapes that must be BLOCKED (the reviewer's 5 controls + the 10 that leaked).
MUST_BLOCK = set(POSITIVE_SHAPES)

# Legitimate engineering content that must stay legal (anti-over-blocking).
NEGATIVE_CONTROLS = {
    "sha256_digest": "canonical_revision journal:" + "a1b2c3d4" * 8,
    "git_commit_sha": "commit " + "d" * 40 + " is the frozen baseline",
    "uuid": "room id 550e8400-e29b-41d4-a716-446655440000 was archived",
    # NOTE: a real Windows absolute path is BLOCKED by design (existing rule:
    # local absolute paths are high-risk). The legal control must use the
    # product's own masking placeholder instead.
    "masked_project_path": "%PROJECT_ROOT%\\docs\\AGENTS.md",
    "posix_project_path": "/home/user/project/docs/AGENTS.md",
    "natural_language_cn": "本轮施工完成后需要独立复核，不得由施工者自行签发通过。",
    "natural_language_en": ("The repair card requires a legal negative control so that "
                            "the predicate cannot pass by blocking everything."),
    "base64_blob_short": "dGVzdCBibG9iIG5vdCBhIGtleQ==",
    "hex_id_32": "candidate CAND-01M2QE3ZY57B54DCAWCFVVETYY approved",
    "semver_and_numbers": "version 1.2.3 build 45678 latency 120ms",
}

parser = argparse.ArgumentParser()
parser.add_argument("--mode", choices=("pre", "post"), required=True)
parser.add_argument("--out", required=True)
args = parser.parse_args()

from ingestion.sensitivity import (  # noqa: E402
    classify_structured_source, SEMANTIC_SECRET_BLOCKED, SEMANTIC_SAFE,
)

report = {"mode": args.mode, "worktree": str(WT), "positive": {}, "negative": {}}

# ------------------------------------------------------- L1: policy predicate
for name, value in POSITIVE_SHAPES.items():
    # a receipt-like structured object: the secret sits in a free-text leaf
    payload = {"receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
               "constraints": ["config sample: %s" % value]}
    res = classify_structured_source(payload)
    report["positive"][name] = {
        "decision": res["decision"],
        "reason_code": res["reason_code"],
        "rule_id": (res.get("diagnostic") or {}).get("rule_id"),
        "blocked": res["decision"] == SEMANTIC_SECRET_BLOCKED,
    }

for name, value in NEGATIVE_CONTROLS.items():
    payload = {"receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
               "constraints": ["value: %s" % value]}
    res = classify_structured_source(payload)
    report["negative"][name] = {
        "decision": res["decision"],
        "reason_code": res["reason_code"],
        "legal": res["decision"] == SEMANTIC_SAFE,
    }

# ------------------------------------------------- L2: durable consequence
# Drive the real Gateway in an isolated root and look for the bytes on disk.
from readmodel_fixture_world import build_world  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from console_runtime.orchestrator import OrchestratorGateway  # noqa: E402
from console_runtime.receipt_schema import RECEIPT_VERSION  # noqa: E402

tmp = Path(tempfile.mkdtemp(prefix="emh-stageA-%s-" % args.mode))
canonical = tmp / "canonical"
world = build_world(canonical)
world["eng"].close()
world["proj"].close()
fts = Fts5DiscoveryIndex(str(canonical))
fts.rebuild()
fts.close()
run = tmp / "run"
readmodel = tmp / "readmodel"
run.mkdir()
readmodel.mkdir()
gateway = OrchestratorGateway(
    canonical_root_dir=str(canonical), run_dir_path=str(run),
    readmodel_dir_path=str(readmodel), delegation_mode="CONFIRM_ON_HIGH_IMPACT")

store = run / "candidates.jsonl"
journal = canonical / "events.jsonl"
durable = {}
for name, value in POSITIVE_SHAPES.items():
    rev = gateway.project_context("project:sandbox-alpha")["canonical_revision"]
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "project_id": "project:sandbox-alpha",
        "goal_id": "GOAL-STAGE-A-%s" % name,
        "task_id": "STAGE-A-%s" % name,
        "actor": "WEB_CHATGPT",
        "actor_role": "ORCHESTRATOR",
        "receipt_type": "CONSTRUCTION",
        "baseline": {"revision": rev, "starting_state": {"status": "OPEN"}},
        "outcome": {"result": "PASS", "resulting_state": {"status": "DONE"}},
        "facts": [{"fact": "stage A shape probe %s" % name}],
        "decisions": [], "friction": [],
        "verification": [{"test": "stageA", "result": "PASS"}],
        "unresolved": [], "next_actions": [{"action": "independent review"}],
        "constraints": ["config sample: %s" % value],
        "evidence": [], "git": {"before": None, "after": None},
    }
    r = gateway.submit_engineering_receipt(receipt, transport="CLI")
    sraw = store.read_bytes() if store.exists() else b""
    jraw = journal.read_bytes() if journal.exists() else b""
    needle = value.encode()
    durable[name] = {
        "status": r.get("ingestion_status"),
        "reason": r.get("reason_code"),
        "rule_id": (r.get("diagnostic") or {}).get("rule_id"),
        "in_candidate_store": needle in sraw,
        "in_journal": needle in jraw,
    }
report["durable_consequence"] = durable
report["isolation_root"] = str(tmp)
report["durable_leaks"] = sorted(k for k, v in durable.items()
                                 if v["in_candidate_store"] or v["in_journal"])
report["policy_misses"] = sorted(k for k, v in report["positive"].items()
                                 if not v["blocked"])
report["illegal_negatives"] = sorted(k for k, v in report["negative"].items()
                                     if not v["legal"])
report["verdict"] = ("BLOCKED_ALL" if not report["policy_misses"]
                     and not report["durable_leaks"] and not report["illegal_negatives"]
                     else "LEAKS_PRESENT")
Path(args.out).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
print(json.dumps({k: report[k] for k in
                  ("mode", "verdict", "policy_misses", "durable_leaks", "illegal_negatives")},
                 indent=2, ensure_ascii=False))
