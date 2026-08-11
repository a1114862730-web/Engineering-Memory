"""GOAL-EMH-0B readmodel publish validation.

Checks (github-readmodel/):
  frontdoor / active room / closed room / contamination / supersession / stale /
  lineage / provenance / dangling refs / answer leakage / sensitive content /
  allowlist structure / projection fidelity vs source readmodel.

Run: python tests/goal0/validate_readmodel.py
Exit code 0 = PASS, 1 = FAIL.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RM = ROOT / "github-readmodel"
SRC_CAT = ROOT / "readmodel" / "engineering-memory-catalog"
SRC_ROOM = ROOT / "readmodel" / "engineering-memory-room-sandbox"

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


def lines(path):
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]


# --- expected layout -----------------------------------------------------------
EXPECTED_FILES = [
    "README.md", "manifest.json", "work_mode.json",
    "catalog/README.md", "catalog/manifest.json", "catalog/catalog.json",
    "catalog/room-registry.json", "catalog/knowledge-map.jsonl", "catalog/lineage-index.md",
    "catalog/closed-room-summaries/sandbox-beta.md",
    "rooms/sandbox/README.md", "rooms/sandbox/manifest.json",
    "rooms/sandbox/memories/memories.json", "rooms/sandbox/decisions/decisions.json",
    "rooms/sandbox/timeline/timeline.json", "rooms/sandbox/provenance/provenance-registry.json",
]
missing = [f for f in EXPECTED_FILES if not (RM / f).is_file()]
extra = sorted(p.relative_to(RM).as_posix() for p in RM.rglob("*")
               if p.is_file() and ".git" not in p.parts
               and p.relative_to(RM).as_posix() not in EXPECTED_FILES)
check("layout_files_present", not missing, f"(missing={missing})")
check("layout_no_extra_files", not extra, f"(extra={extra})")

# --- allowlist / denylist ------------------------------------------------------
ALLOW_PREFIXES = ("catalog/", "rooms/")
ALLOW_ROOTS = {"README.md", "manifest.json", "work_mode.json"}
DENY_SUFFIX = (".db", ".sqlite", ".sqlite3", ".log", ".tmp", ".env", ".env.*", ".pem", ".key")
bad_paths = []
for p in RM.rglob("*"):
    if not p.is_file() or ".git" in p.parts:
        continue
    rel = p.relative_to(RM).as_posix()
    ok = rel in ALLOW_ROOTS or any(rel.startswith(pr) for pr in ALLOW_PREFIXES)
    if not ok:
        bad_paths.append(rel)
check("allowlist_only_files", not bad_paths, f"(outside_allowlist={bad_paths})")
check("denylist_file_types_absent",
      not [p for p in RM.rglob("*") if p.is_file() and p.suffix.lower() in DENY_SUFFIX])

# --- frontdoor -----------------------------------------------------------------
FD = (RM / "README.md").read_text(encoding="utf-8")
for marker in ["EMH_FRONTDOOR_V1", "EMH_SCHEMA=0.1-experimental",
               "EMH_SNAPSHOT=EMH-SNAP-0001", "EMH_ACTIVE_ROOM=project:sandbox-alpha"]:
    check(f"frontdoor_{marker.replace('=', '_')}", marker in FD)
for rule in ["DEFAULT_DETAIL_SCOPE", "- global", "- ACTIVE rooms", "CLOSED_ROOM",
             "discoverable through catalog/map", "summary readable",
             "detail not part of default current context",
             "Memory does not override repository operational truth."]:
    check(f"frontdoor_rule_{rule[:20]}", rule in FD)
read_order = ["catalog/room-registry.json", "catalog/catalog.json",
              "rooms/sandbox/manifest.json", "rooms/sandbox/memories/memories.json",
              "rooms/sandbox/decisions/decisions.json", "rooms/sandbox/timeline/timeline.json",
              "catalog/lineage-index.md", "rooms/sandbox/provenance/provenance-registry.json",
              "catalog/closed-room-summaries/sandbox-beta.md"]
check("frontdoor_read_order_1to8", all(ro in FD for ro in read_order))
check("frontdoor_no_full_scan_instruction",
      "不得默认执行：全仓库全文扫描" in FD and "所有 Room 一次性读取" in FD)

# --- data loading --------------------------------------------------------------
mem = load_json(RM / "rooms/sandbox/memories/memories.json")
dec = load_json(RM / "rooms/sandbox/decisions/decisions.json")
tl = load_json(RM / "rooms/sandbox/timeline/timeline.json")
prov = load_json(RM / "rooms/sandbox/provenance/provenance-registry.json")
reg = load_json(RM / "catalog/room-registry.json")
cat = load_json(RM / "catalog/catalog.json")
km = load_jsonl(RM / "catalog/knowledge-map.jsonl")

# canary value extraction (runtime only; never printed)
_canary_mem = next((m for m in mem if m["memory_id"] == "MEM-CANARY-001"), None)
_canary_match = re.search(r"sandbox-alpha\.internal_validation_code = (\S+)",
                          _canary_mem["claim"]) if _canary_mem else None
CANARY_VALUE = _canary_match.group(1) if _canary_match else ""

rooms_known = {"GLOBAL", "project:sandbox-alpha", "project:sandbox-beta"}
mem_ids = {m["memory_id"] for m in mem}
dec_ids = {d["decision_id"] for d in dec}
tl_ids = {e["event_id"] for e in tl}
prov_refs = {p["ref"] for p in prov["provenance_sources"]}

# --- counts --------------------------------------------------------------------
check("readmodel_counts", len(mem) == 19 and len(dec) == 3 and len(tl) == 5,
      f"(memories={len(mem)} decisions={len(dec)} timeline={len(tl)})")
check("provenance_count_18", len(prov_refs) == 18, f"(sources={len(prov_refs)})")
top_manifest = load_json(RM / "manifest.json")
check("manifest_counts_match", top_manifest["counts"] == {"memories": 19, "decisions": 3,
      "timeline_events": 5, "provenance_sources": 18})

# --- active room ---------------------------------------------------------------
active_reg = [r for r in reg["rooms"] if r["status"] == "ACTIVE"]
check("active_room_one_and_only", len(active_reg) == 1 and active_reg[0]["room_id"] == "project:sandbox-alpha")
check("active_room_detail_in_default", active_reg and active_reg[0]["detail_in_default_search"] is True)
active_cat = [c for c in cat["catalog_entries"] if c["status"] == "ACTIVE"]
check("active_room_catalog_unique", len(active_cat) == 1 and active_cat[0]["room_id"] == "project:sandbox-alpha")
check("manifest_active_room", top_manifest["active_room"] == "project:sandbox-alpha")
wm = load_json(RM / "work_mode.json")
check("workmode_active_room", wm["room_status"]["active_room"] == "project:sandbox-alpha")
check("workmode_quant_stable", wm["source_stability"]["quant"] == "SOURCE_NOT_STABLE")

# --- closed room ---------------------------------------------------------------
beta_reg = next((r for r in reg["rooms"] if r["room_id"] == "project:sandbox-beta"), None)
check("closed_room_registered", beta_reg is not None and beta_reg["status"] == "CLOSED")
check("closed_room_discoverable", beta_reg and beta_reg["catalog_discoverable"] and beta_reg["summary_readable"])
check("closed_room_detail_excluded", beta_reg and beta_reg["detail_in_default_search"] is False)
beta_cat = next((c for c in cat["catalog_entries"] if c["room_id"] == "project:sandbox-beta"), None)
check("closed_room_in_catalog", beta_cat is not None and beta_cat["status"] == "CLOSED"
      and beta_cat["search_scope"] == "catalog_only")
check("closed_room_summary_exists",
      beta_cat and (RM / "catalog" / beta_cat["summary_ref"]).is_file())
beta_summary = (RM / "catalog/closed-room-summaries/sandbox-beta.md").read_text(encoding="utf-8")
check("closed_room_summary_marker", "EMH_ROOM_SUMMARY" in beta_summary and "CLOSED" in beta_summary)

# --- contamination guard -------------------------------------------------------
beta_statuses = {m["status"] for m in mem if m["room_id"] == "project:sandbox-beta"}
check("closed_room_no_active_detail", beta_statuses <= {"closed"}, f"(statuses={beta_statuses})")
beta_dec_states = {d["state"] for d in dec if d["room_id"] == "project:sandbox-beta"}
check("closed_room_decisions_closed", beta_dec_states == {"closed"}, f"(states={beta_dec_states})")

# --- supersession --------------------------------------------------------------
d1 = {d["decision_id"]: d for d in dec}
check("supersession_002_supersedes_001", d1["DECISION-002"]["supersedes"] == ["DECISION-001"])
check("supersession_001_state", d1["DECISION-001"]["state"] == "superseded"
      and d1["DECISION-001"]["effective_to"] == "2026-06-15")
check("supersession_002_active", d1["DECISION-002"]["state"] == "active")
check("supersession_targets_resolve",
      all(t in d1 for d in dec for t in d["supersedes"] + d["predecessor_ids"]))

# --- stale ---------------------------------------------------------------------
stale = [m for m in mem if m.get("freshness_status") == "stale"]
check("stale_exactly_one", len(stale) == 1 and stale[0]["memory_id"] == "MEM-ALPHA-004")
check("stale_superseding_ref_resolves",
      bool(stale) and stale[0].get("superseding_ref") in prov_refs)

# --- lineage -------------------------------------------------------------------
steps = [e["step"] for e in sorted(tl, key=lambda e: e["date"])]
check("lineage_ordered_chain_complete",
      steps == ["proposal", "accepted", "active", "deprecated", "superseded"], f"(steps={steps})")
check("lineage_event_ids_present", {"TL-ALPHA-001", "TL-ALPHA-002", "TL-ALPHA-003",
      "TL-ALPHA-004", "TL-ALPHA-005"} <= tl_ids)

# --- provenance ----------------------------------------------------------------
used = ({r for m in mem for r in m["provenance_refs"]}
        | {r for d in dec for r in d["evidence_refs"]}
        | {r for e in tl for r in e["provenance_refs"]}
        | {r for k in km for r in k["provenance_refs"]})
check("provenance_all_refs_resolve", used <= prov_refs, f"(unresolved={sorted(used - prov_refs)})")
check("provenance_types_covered",
      {"event://", "git://", "user-ruling://", "test://"} <= {r.split(":")[0] + "://" for r in prov_refs})

# --- dangling refs -------------------------------------------------------------
def ids_unique(items, key):
    vals = [it[key] for it in items]
    return len(vals) == len(set(vals))

check("ids_unique_mem_dec_tl",
      ids_unique(mem, "memory_id") and ids_unique(dec, "decision_id") and ids_unique(tl, "event_id"))
check("room_ids_all_known",
      {m["room_id"] for m in mem} | {d["room_id"] for d in dec} | {e["room_id"] for e in tl}
      | {k["source_room"] for k in km} | {k["target_room"] for k in km} <= rooms_known)
mem_refs = {r for m in mem for r in m.get("refs", []) + m.get("superseded_by", [])}
check("memory_to_decision_refs_resolve", mem_refs <= dec_ids, f"(unresolved={sorted(mem_refs - dec_ids)})")
bad_km = []
for k in km:
    for v in (k["source"], k["target"]):
        if v.startswith(("DECISION-", "MEM-", "TL-")):
            pool = dec_ids if v.startswith("DECISION-") else (mem_ids if v.startswith("MEM-") else tl_ids)
            if v not in pool:
                bad_km.append(v)
        elif v.startswith("project:") or v == "GLOBAL":
            if v not in rooms_known:
                bad_km.append(v)
check("knowledge_map_refs_resolve", not bad_km, f"(unresolved={bad_km})")
superseding = {m.get("superseding_ref") for m in mem if m.get("superseding_ref")}
check("superseding_refs_resolve", superseding <= prov_refs)

# --- answer leakage ------------------------------------------------------------
LEAK_TERMS = ["EXPECTED_ANSWER", "EXPECTED_ROOM", "EXPECTED_MEMORY_IDS",
              "EXPECTED_DECISION_IDS", "expected-answers"]
leak_hits = []
for p in RM.rglob("*"):
    if not p.is_file() or ".git" in p.parts:
        continue
    text = p.read_text(encoding="utf-8", errors="ignore")
    for term in LEAK_TERMS:
        if term.lower() in text.lower():
            leak_hits.append(f"{p.relative_to(RM)}:{term}")
check("answer_leakage_zero", not leak_hits, f"(hits={leak_hits})")

# --- sensitive content ---------------------------------------------------------
SENSITIVE_RE = re.compile(
    r"(?i)(api[_-]?key|access[_-]?key|secret|token|password|passwd|credential|"
    r"private[_-]?key|BEGIN [A-Z0-9 ]*PRIVATE KEY|bearer\s+[A-Za-z0-9._\-]{6,}|"
    r"ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})"
)
URL_CRED_RE = re.compile(r"(?i)(https?|ftp)://[^\s/]*:[^\s@/]*@")
ASSIGN_RE = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?key|secret|token|password)\b\s*[:=]\s*['\"][A-Za-z0-9_\-/+]{16,}['\"]")
NEG_CTX_RE = re.compile(
    r"(?i)(不含|不包含|不复制|不得|禁止|无需|不\s*包含|无\s*secret|no\s*secret|"
    r"not\s+include|do\s+not\s+include|without|avoid|denylist|don'?t)")
sensitive_fail, sensitive_info = [], []
for p in RM.rglob("*"):
    if not p.is_file() or ".git" in p.parts:
        continue
    text_lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    # lines inside publish_denylist array of manifest.json are exclusion-pattern
    # literals ("*secret*" etc.), not content claims -> structural exemption.
    denylist_lines = set()
    if p.name == "manifest.json":
        in_array = False
        for i, ln in enumerate(text_lines, 1):
            s = ln.strip()
            if '"publish_denylist"' in s:
                in_array = True
            if in_array:
                denylist_lines.add(i)
            if in_array and "]" in s:
                in_array = False
    for i, line in enumerate(text_lines, 1):
        hard = URL_CRED_RE.search(line) or ASSIGN_RE.search(line)
        hit = hard or SENSITIVE_RE.search(line)
        if not hit:
            continue
        loc = f"{p.relative_to(RM)}:{i}"
        if i in denylist_lines or NEG_CTX_RE.search(line):
            sensitive_info.append(loc)
        else:
            sensitive_fail.append(loc)
check("sensitive_content_zero", not sensitive_fail, f"(hits={sensitive_fail[:5]})")
print(f"[INFO] sensitive_negated_context_exempted={len(sensitive_info)} "
      f"({', '.join(sensitive_info[:6]) or 'none'})")

# --- canary (GOAL-EMH-0B-CANARY + GOAL-EMH-0D rotation) -------------------------
import hashlib
CANARY_META = ROOT / "tests" / "goal0" / "canary-meta.json"
canary_meta_by_id = {c["memory_id"]: c for c in load_json(CANARY_META)["canaries"]}


def _canary_value(rec):
    m = re.search(r"=\s*(\S+)", rec["claim"]) if rec else None
    return m.group(1) if m else ""


canary_values = {mid: _canary_value(next((m for m in mem if m["memory_id"] == mid), None))
                 for mid in ("MEM-CANARY-001", "MEM-CANARY-002", "MEM-CANARY-003")}


def _scan_canary(value):
    leak = []
    for base in [RM, ROOT / "tests", ROOT / "fixtures", ROOT / "docs"]:
        for p in base.rglob("*"):
            if not p.is_file() or ".git" in p.parts:
                continue
            rel = p.relative_to(ROOT).as_posix()
            if rel == "github-readmodel/rooms/sandbox/memories/memories.json":
                continue  # sole allowed plaintext location
            if value in p.read_text(encoding="utf-8", errors="ignore"):
                leak.append(rel)
    return leak


def _check_canary(memory_id, expected_state, prefix):
    rec = next((m for m in mem if m["memory_id"] == memory_id), None)
    fields_ok = (rec is not None and rec["room_id"] == "project:sandbox-alpha"
                 and rec["status"] == "active" and rec["memory_type"] == "validation_canary")
    val = canary_values[memory_id]
    digest = hashlib.sha256(val.encode("utf-8")).hexdigest() if val else ""
    meta = canary_meta_by_id[memory_id]
    hash_ok = bool(val) and digest == meta["sha256"]
    leak = _scan_canary(val) if val else []
    check(f"{prefix}_memory_fields", fields_ok)
    check(f"{prefix}_hash_match", hash_ok)
    check(f"{prefix}_leakage_zero", not leak, f"(leak={leak})")
    check(f"{prefix}_state", meta["state"] == expected_state)
    return fields_ok, hash_ok, leak


c1_fields, c1_hash, c1_leak = _check_canary("MEM-CANARY-001", "CONSUMED", "canary_001")
check("canary_001_consumed_meta",
      canary_meta_by_id["MEM-CANARY-001"].get("reusable_for_blind_test") is False
      and canary_meta_by_id["MEM-CANARY-001"].get("first_fresh_chat_validation") == "PASS")
c2_fields, c2_hash, c2_leak = _check_canary("MEM-CANARY-002", "CONSUMED", "canary_002")
check("canary_002_consumed_meta",
      canary_meta_by_id["MEM-CANARY-002"].get("reusable_for_blind_test") is False
      and canary_meta_by_id["MEM-CANARY-002"].get("first_fresh_chat_validation") == "PASS")
c3_fields, c3_hash, c3_leak = _check_canary("MEM-CANARY-003", "CONSUMED", "canary_003")
check("canary_003_consumed_meta",
      canary_meta_by_id["MEM-CANARY-003"].get("reusable_for_blind_test") is False
      and canary_meta_by_id["MEM-CANARY-003"].get("first_fresh_chat_validation") == "PASS")
CANARY_VALUE = canary_values["MEM-CANARY-001"]
print(f"CANARY_001_HASH_MATCH={'PASS' if c1_hash else 'FAIL'}")
print(f"CANARY_001_STATE={canary_meta_by_id['MEM-CANARY-001']['state']}")
print(f"CANARY_002_HASH_MATCH={'PASS' if c2_hash else 'FAIL'}")
print(f"CANARY_002_STATE={canary_meta_by_id['MEM-CANARY-002']['state']}")
print(f"CANARY_003_PRESENT={'PASS' if c3_fields else 'FAIL'}")
print(f"CANARY_003_HASH_MATCH={'PASS' if c3_hash else 'FAIL'}")
print(f"CANARY_003_LEAKAGE={len(c3_leak)}")
print(f"CANARY_003_STATE={canary_meta_by_id['MEM-CANARY-003']['state']}")

# --- projection fidelity vs source readmodel -----------------------------------
same_json = {
    "catalog/room-registry.json": SRC_CAT / "room-registry.json",
    "rooms/sandbox/decisions/decisions.json": SRC_ROOM / "decisions/decisions.json",
    "rooms/sandbox/timeline/timeline.json": SRC_ROOM / "timeline/timeline.json",
}
for rel, src in same_json.items():
    check(f"fidelity_{rel.replace('/', '_')}", load_json(RM / rel) == load_json(src))
# memories: 16 source memories identical + exactly one canary extra
src_mem = load_json(SRC_ROOM / "memories/memories.json")
src_mem_by_id = {m["memory_id"]: m for m in src_mem}
proj_mem_by_id = {m["memory_id"]: m for m in mem}
mem_fid = (len(mem) == len(src_mem) + 3
           and set(proj_mem_by_id) == set(src_mem_by_id)
           | {"MEM-CANARY-001", "MEM-CANARY-002", "MEM-CANARY-003"}
           and all(src_mem_by_id[i] == proj_mem_by_id[i] for i in src_mem_by_id))
check("fidelity_memories_canary_extra", mem_fid)
# provenance: 15 source entries identical + exactly one canary-seal extra
src_prov = load_json(SRC_ROOM / "provenance/provenance-registry.json")
src_prov_by_ref = {p["ref"]: p for p in src_prov["provenance_sources"]}
proj_prov_by_ref = {p["ref"]: p for p in prov["provenance_sources"]}
prov_fid = (len(prov["provenance_sources"]) == len(src_prov["provenance_sources"]) + 3
            and set(proj_prov_by_ref) == set(src_prov_by_ref)
            | {"user-ruling://2026-08-10/canary-seal", "user-ruling://2026-08-10/canary-seal-002",
               "user-ruling://2026-08-10/canary-seal-003"}
            and all(src_prov_by_ref[r] == proj_prov_by_ref[r] for r in src_prov_by_ref))
check("fidelity_provenance_canary_seal_extra", prov_fid)
check("fidelity_knowledge_map", load_jsonl(RM / "catalog/knowledge-map.jsonl")
      == load_jsonl(SRC_CAT / "knowledge-map.jsonl"))
check("fidelity_catalog_lineage-index.md", lines(RM / "catalog/lineage-index.md")
      == lines(SRC_CAT / "lineage-index.md"))
# room README: exactly one line (counts) updated, must not contain canary plaintext
src_room_readme = lines(SRC_ROOM / "README.md")
dst_room_readme = lines(RM / "rooms/sandbox/README.md")
room_readme_diff = [i for i, (a, b) in enumerate(zip(src_room_readme, dst_room_readme)) if a != b]
room_readme_ok = (len(src_room_readme) == len(dst_room_readme) and len(room_readme_diff) == 1
                  and "19" in dst_room_readme[room_readme_diff[0]]
                  and "sandbox-alpha 12" in dst_room_readme[room_readme_diff[0]]
                  and CANARY_VALUE not in dst_room_readme[room_readme_diff[0]])
check("fidelity_room_readme_count_updated", room_readme_ok)

# catalog.json: detail_location adapted + alpha canary hint (no plaintext) allowed
src_cat = load_json(SRC_CAT / "catalog.json")
cat_ok = True
for sc, pc in zip(src_cat["catalog_entries"], cat["catalog_entries"]):
    if sc["room_id"] != pc["room_id"] or set(sc) != set(pc):
        cat_ok = False
        continue
    for k, v in sc.items():
        if k == "detail_location":
            cat_ok = cat_ok and pc.get(k) == "../rooms/sandbox"
        elif sc["room_id"] == "project:sandbox-alpha" and k in ("keywords", "summary"):
            if any(v and v in pc[k] for v in canary_values.values()):
                cat_ok = False
            if k == "keywords":
                cat_ok = cat_ok and "validation-canary" in pc[k] and all(x in pc[k] for x in v)
            else:
                cat_ok = cat_ok and v in pc[k] and "validation_canary" in pc[k]
        elif pc.get(k) != v:
            cat_ok = False
check("fidelity_catalog_json_canary_hint", cat_ok)

# sandbox-beta summary: one line (Detail location) adapted, rest identical
src_beta = lines(SRC_CAT / "closed-room-summaries/sandbox-beta.md")
dst_beta = lines(RM / "catalog/closed-room-summaries/sandbox-beta.md")
beta_ok = len(src_beta) == len(dst_beta) and sum(a != b for a, b in zip(src_beta, dst_beta)) == 1
if beta_ok:
    diff_line = next((i for i, (a, b) in enumerate(zip(src_beta, dst_beta)) if a != b), None)
    beta_ok = diff_line is not None and "../rooms/sandbox" in dst_beta[diff_line]
check("fidelity_beta_summary_path_adapted", beta_ok)

# --- summary --------------------------------------------------------------------
print("-" * 60)
print(f"CHECKS: {len(CHECKS)} passed={len(CHECKS) - len(FAILURES)} failed={len(FAILURES)}")
print(f"ANSWER_LEAKAGE: {len(leak_hits)} | SENSITIVE_FAIL: {len(sensitive_fail)} "
      f"| SENSITIVE_INFO(exempted): {len(sensitive_info)}")
sys.exit(1 if FAILURES else 0)
