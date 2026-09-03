"""GOAL 0 validation: schema, room isolation, supersession, provenance, stale, contamination, secrets.

Run: python tests/goal0/validate.py
Exit code 0 = PASS, 1 = FAIL.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FAILURES = []
CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append(name)
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name} {detail}")
    if not ok:
        FAILURES.append(name)


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --- 1. unified fixture file ------------------------------------------------
FIX = ROOT / "fixtures" / "goal0" / "fixtures.jsonl"
FIXTURES = load_jsonl(FIX)
check("fixtures_count_20_30", 20 <= len(FIXTURES) <= 30, f"(count={len(FIXTURES)})")
check("fixtures_unique_ids", len({f.get("memory_id") or f.get("decision_id") or f.get("event_id") for f in FIXTURES}) == len(FIXTURES))

# --- 2. tracked fixture partition ------------------------------------------
mem = [item for item in FIXTURES if item.get("fixture_type") == "memory"]
dec = [item for item in FIXTURES if item.get("fixture_type") == "decision"]
tl = [item for item in FIXTURES if item.get("fixture_type") == "timeline"]
check("fixture_type_counts", len(mem) == 16 and len(dec) == 3 and len(tl) == 5,
      f"(memories={len(mem)} decisions={len(dec)} timeline={len(tl)})")
all_ids = {m["memory_id"] for m in mem} | {d["decision_id"] for d in dec} | {e["event_id"] for e in tl}
fixture_ids = {f.get("memory_id") or f.get("decision_id") or f.get("event_id") for f in FIXTURES}
check("fixture_partition_is_complete", all_ids == fixture_ids)

# --- 3. memory schema (minimal fields) --------------------------------------
MEM_REQUIRED = ["memory_id", "room_id", "memory_type", "claim", "topics", "status",
                "provenance_refs", "authority_scope", "confidence", "supersedes",
                "observed_at", "valid_from", "valid_to", "created_at", "schema_version"]
missing = [(m["memory_id"], k) for m in mem for k in MEM_REQUIRED if k not in m]
check("memory_schema_min_fields", not missing, f"(missing={missing[:3]})")

DEC_REQUIRED = ["decision_id", "topic_id", "room_id", "state", "decision", "rationale",
                "predecessor_ids", "supersedes", "evidence_refs", "effective_from", "effective_to"]
missing = [(d["decision_id"], k) for d in dec for k in DEC_REQUIRED if k not in d]
check("decision_schema_min_fields", not missing, f"(missing={missing[:3]})")

# --- 4. room isolation -------------------------------------------------------
rooms = {m["room_id"] for m in mem}
check("rooms_present", {"GLOBAL", "project:sandbox-alpha", "project:sandbox-beta"} <= rooms)
active_ids = {m["memory_id"] for m in mem if m["room_id"] == "project:sandbox-alpha" and m["status"] == "active"}
closed_room_ids = {m["memory_id"] for m in mem if m["room_id"] == "project:sandbox-beta"}
check("active_room_nonempty", len(active_ids) > 0)
check("closed_room_exists", len(closed_room_ids) > 0, f"(closed memories={len(closed_room_ids)})")
check("closed_room_status_all_closed", all(m["status"] == "closed" for m in mem if m["room_id"] == "project:sandbox-beta"))

# --- 5. supersession ---------------------------------------------------------
d1 = {d["decision_id"]: d for d in dec}
check("decision002_supersedes_001", d1["DECISION-002"]["supersedes"] == ["DECISION-001"])
check("decision001_state_superseded", d1["DECISION-001"]["state"] == "superseded")
check("decision002_state_active", d1["DECISION-002"]["state"] == "active")
check("supersede_target_exists", all(t in d1 for d in dec for t in d["supersedes"]))

# --- 6. provenance -----------------------------------------------------------
def collect_provenance_refs(value):
    refs = set()
    if isinstance(value, dict):
        for nested in value.values():
            refs.update(collect_provenance_refs(nested))
    elif isinstance(value, list):
        for nested in value:
            refs.update(collect_provenance_refs(nested))
    elif isinstance(value, str) and re.match(
            r"^(event|git|user-ruling|test)://", value):
        refs.add(value)
    return refs


prov_refs = collect_provenance_refs(FIXTURES)
used = {r for m in mem for r in m["provenance_refs"]} | {r for d in dec for r in d["evidence_refs"]} | {r for e in tl for r in e["provenance_refs"]}
check("all_provenance_registered", used <= prov_refs, f"(unregistered={sorted(used - prov_refs)})")
check("provenance_types", {"event://", "git://", "user-ruling://", "test://"} <= {r.split(":")[0] + "://" for r in prov_refs})

# --- 7. stale -----------------------------------------------------------------
stale = [m for m in mem if m.get("freshness_status") == "stale"]
check("exactly_one_stale", len(stale) == 1 and stale[0]["memory_id"] == "MEM-ALPHA-004")
check("stale_has_superseding_ref", bool(stale and stale[0].get("superseding_ref")))

# --- 8. contamination guard ---------------------------------------------------
guard = {m["room_id"]: m["claim"] for m in mem if "execution-guard" in m["topics"] and "破坏性命令" in m["claim"]}
check("execution_guard_conflicting", "project:sandbox-alpha" in guard and "project:sandbox-beta" in guard
      and guard["project:sandbox-alpha"] != guard["project:sandbox-beta"])
check("closed_guard_not_active", "active" not in {m["status"] for m in mem if m["room_id"] == "project:sandbox-beta"})

# --- 9. lineage ----------------------------------------------------------------
steps = [e["step"] for e in sorted(tl, key=lambda e: e["date"])]
check("lineage_full_chain", steps == ["proposal", "accepted", "active", "deprecated", "superseded"], f"(steps={steps})")

# --- 10. expected answers reference integrity ----------------------------------
EXP = load_json(ROOT / "fixtures" / "goal0" / "expected-answers.json")
q = {item["qid"]: item for item in EXP["questions"]}
check("ten_questions", len(q) == 10)
bad_refs = []
for item in q.values():
    for mid in item["expected_memory_ids"]:
        if mid not in all_ids:
            bad_refs.append((item["qid"], mid))
    for did in item["expected_decision_ids"]:
        if did not in all_ids:
            bad_refs.append((item["qid"], did))
    for pr in item["expected_provenance"]:
        if pr not in prov_refs:
            bad_refs.append((item["qid"], pr))
check("expected_answers_refs_resolve", not bad_refs, f"(bad={bad_refs})")

# --- 11. historical identity and current frontdoor boundary ------------------
root_readme = ROOT.joinpath("README.md").read_text(encoding="utf-8")
check("historical_goal_identity", EXP["goal"] == "GOAL-EMH-0")
check("historical_snapshot_identity", EXP["snapshot_id"] == "EMH-SNAP-0001")
check("historical_frontdoor_not_current_root",
      "EMH_ACTIVE_ROOM=project:sandbox-alpha" not in root_readme)
check("post_hoc_mainline_in_root_readme",
      "Material Intake（取料）" in root_readme
      and "Memory Synthesis（炒菜）" in root_readme
      and "Memory Publishing（上菜）" in root_readme)

# --- 12. secrets scan (tracked Goal0 inputs only) -----------------------------
SENSITIVE = re.compile(
    r"(?i)(api[_-]?key|secret|token|password|passwd|credential|private[_-]?key|BEGIN .*PRIVATE KEY|bearer )"
)
hits = []
for path in [FIX, ROOT / "fixtures" / "goal0" / "expected-answers.json"]:
    if not path.is_file():
        continue
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if SENSITIVE.search(line) and not re.search(r"(不含|不包含|不复制|不得|禁止|无 secret|no secret|without)", line, re.I):
            hits.append(f"{path.name}:{i}")
check("no_secret_patterns", not hits, f"(hits={hits[:5]})")

# --- summary ---------------------------------------------------------------------
print("-" * 60)
print(f"CHECKS: {len(CHECKS)} passed={len(CHECKS) - len(FAILURES)} failed={len(FAILURES)}")
print(f"FIXTURES: {len(FIXTURES)} total | memories={len(mem)} decisions={len(dec)} timeline={len(tl)}")
sys.exit(1 if FAILURES else 0)
