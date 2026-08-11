"""GOAL-EMH-6 Process 4：最终验证（全新进程重开 + 全量机械验收）。

  L8/L9   checkpoint 链连续 R0!=R1!=R2!=R3；重启重放 state_digest == R3
  L10     §15 same source replay -> IDEMPOTENT_REPLAY -> zero canonical events
  L11/L12 §16 SAME_CONTENT_NEW_SOURCE_REVISION 真实历史验证（9d86781 与已摄入
          f03b0d2 同 blob、不同 revision）；历史 observation 保留；无自动 SUPERSEDES
  L13-17  §17 Room isolation（quant only；GLOBAL/sandbox-alpha/sandbox-beta 不变）
  L16     §18 secret regression：真实 source classification + synthetic sentinel
          rejection（durable root sentinel occurrences == 0）
  L17/L18 §19 Read Model 全量重建 + §20 独立 consumer 进程读取
  L20     §23 github-readmodel 与 EMH-5 基线字节一致
  §21     operational friction 汇总

产出：e2e/emh6/reports/process4-report.json、e2e/emh6/emh6-e2e-report.json
运行：python e2e/emh6/run_emh6_process4.py
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from runtime.engine import JournalEngine  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from runtime.readmodel_builder import HIGH_RISK_SECRET_PATTERNS, ReadModelBuilder  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402

from common import (  # noqa: E402
    CANONICAL_ROOT, COMMIT_SAME_CONTENT, FrictionCounter, GIT_PATH, GITHUB_READMODEL,
    QUANT_PROJECT_ID, QUANT_REPO, QUANT_ROOM_ID, REPORTS_DIR, open_ro, registry_entries,
    snapshot, write_json,
)
from ingestion.adapters.git_file import GitFileAdapter  # noqa: E402
from ingestion.adapters.local_file import LocalFileAdapter  # noqa: E402
from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.receipt import load_envelope  # noqa: E402
from ingestion.registry import (  # noqa: E402
    STATUS_DUPLICATE_SOURCE, STATUS_IDEMPOTENT_REPLAY)
from ingestion.sensitivity import SECRET_BLOCKED  # noqa: E402

E2E_ROOT = Path(__file__).resolve().parent
SYNTHETIC_SECRET_PATH = E2E_ROOT / "sources" / "synthetic-secret-bundle-emh6.txt"

# M16 合成 secret sentinel（GOAL-EMH-6 专用；GOAL-3/M14 sentinel 跨 Goal 继续零足迹）
M16_SENTINEL = "EMH_SECRET_SENTINEL_" + hashlib.sha256(
    "GOAL-EMH-6-M16".encode("utf-8")).hexdigest()[:16]
GOAL3_SENTINEL = "EMH_SECRET_SENTINEL_" + hashlib.sha256(
    "GOAL-EMH-3-SF".encode("utf-8")).hexdigest()[:16]
M14_SENTINEL = "EMH_SECRET_SENTINEL_" + hashlib.sha256(
    "GOAL-EMH-5-M14".encode("utf-8")).hexdigest()[:16]
SYNTHETIC_SECRET = (
    "synthetic secret bundle for GOAL-EMH-6 M16 gate demo\n"
    + M16_SENTINEL + "\n"
    "api_key = \"sk-live-EMH6ABCDEF1234567890\"\n"
    "bearer authorization = \"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.emh6secretfrag\"\n"
    "local config path: D:\\secrets\\private-emh6.key\n"
)


def tree_hashes(path):
    out = {}
    for p in sorted(Path(path).rglob("*")):
        if p.is_file():
            rel = p.relative_to(path).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def scan_sentinel_bytes(root, sentinel):
    needle = sentinel.encode("utf-8")
    hits = []
    for p in sorted(Path(root).rglob("*")):
        if not p.is_file():
            continue
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if needle in data:
            hits.append(p.relative_to(root).as_posix())
    return hits


def scan_secret_patterns(root):
    hits = []
    for p in sorted(Path(root).rglob("*")):
        if not p.is_file():
            continue
        try:
            text = p.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        for pat in HIGH_RISK_SECRET_PATTERNS:
            m = pat.search(text)
            if m:
                hits.append({"path": p.relative_to(root).as_posix(),
                             "pattern": pat.pattern})
    return hits


def entities_from_events(events, up_to_seq):
    out = {}
    for ev in events:
        if ev["sequence_number"] > up_to_seq:
            break
        if ev["event_type"] == "ENTITY_CREATED":
            pl = ev["payload"]
            out[pl["entity_id"]] = (pl["entity_type"], pl["entity"])
    return out


def _strip_runtime_digest(entity):
    """事件 payload 持久化的 entity_digest 为 None；引擎 state 应用时才回填该
    integrity 字段（runtime/state.py _apply_create，FORBIDDEN_CHANGES_FIELDS）。
    数据字段比较必须排除它，否则创建时快照与最终状态必然不同（验证口径缺陷）。"""
    return {k: v for k, v in entity.items() if k != "entity_digest"}


def main():
    print("== GOAL-EMH-6 Process 4: final verification ==")
    friction = FrictionCounter("process4")
    p1 = json.loads((REPORTS_DIR / "process1-report.json").read_text(encoding="utf-8"))
    p2 = json.loads((REPORTS_DIR / "process2-report.json").read_text(encoding="utf-8"))
    p3 = json.loads((REPORTS_DIR / "process3-report.json").read_text(encoding="utf-8"))
    r0 = p1["baseline_r0"]
    r1 = p1["final_r1"]
    r2 = p2["final_r2"]
    r3 = p3["final_r3"]

    # ---- L8/L9: reopen + checkpoint chain + state digest ----
    friction.step("reopen canonical-main（全新进程，零状态继承）")
    eng = JournalEngine(str(CANONICAL_ROOT))
    eng.open(read_only=True)
    try:
        reopened = snapshot(eng)
        cp_r3 = eng.checkpoints.latest
        events = eng.journal.load(read_only=True)[0]
        entities = {}
        for eid in sorted(eng.state.entity_ids()):
            etype, ent = eng.state.get(eid)
            entities[eid] = (etype, ent)
    finally:
        eng.close()
    assert reopened == r3, (reopened, r3)  # L9: replayed state_digest == final recorded
    chain = {"r0": r0, "r1": r1, "r2": r2, "r3": r3}
    digests = [r0["checkpoint_digest"], r1["checkpoint_digest"],
               r2["checkpoint_digest"], r3["checkpoint_digest"]]
    assert len(set(digests)) == 4, "R0-R3 digest 必须全部不同"
    assert r1["previous_checkpoint_digest"] == r0["checkpoint_digest"], r1
    assert r2["previous_checkpoint_digest"] == r1["checkpoint_digest"], r2
    assert r3["previous_checkpoint_digest"] == r2["checkpoint_digest"], r3
    assert r1["event_count"] == r0["event_count"] + 2
    assert r2["event_count"] == r1["event_count"] + 2
    assert r3["event_count"] == r2["event_count"] + 2
    print("    L8/L9 PASS: R0=%s" % r0["checkpoint_id"])
    print("        R1=%s" % r1["checkpoint_id"])
    print("        R2=%s" % r2["checkpoint_id"])
    print("        R3=%s" % r3["checkpoint_id"])
    print("        reopened state_digest == R3: %s" % (reopened["state_digest"] == r3["state_digest"]))

    # ---- L10 §15: same source replay（observation A 跨进程）----
    friction.step("§15 same source replay（observation A envelope 重放）")
    reg_entries = registry_entries()
    a_entry = next(e for e in reg_entries
                   if e["source_content_hash"] == p1["source"]["content_hash"])
    env_a = load_envelope(str(CANONICAL_ROOT), a_entry["ingestion_id"])
    assert env_a is not None, "observation A envelope 存档缺失"
    journal_before = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(CANONICAL_ROOT / "readmodel-candidate"))
    rep = pipeline.dry_run(env_a, claim_text="replay: observation A 同源重放")
    assert rep["status"] == STATUS_IDEMPOTENT_REPLAY, rep
    journal_after = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    assert journal_before == journal_after, "idempotent replay 修改了 journal"
    replay = {"status": rep["status"], "events_appended": 0,
              "journal_unchanged": journal_before == journal_after,
              "same_source_identity": env_a["source_content_hash"]}
    print("    L10 PASS: IDEMPOTENT_REPLAY, journal bytes unchanged")

    # ---- L11/L12 §16: SAME_CONTENT_NEW_SOURCE_REVISION 真实历史 ----
    # 9d86781 与 EMH-5 已摄入的 f03b0d2 是同一 blob（66ef533f…）但 commit revision
    # 不同——真实历史中自然存在的 same bytes / different revision
    friction.step("§16 same-content/new-revision 真实历史验证 (9d86781 vs f03b0d2)")
    adapter = GitFileAdapter()
    res_same = adapter.ingest(str(QUANT_REPO), COMMIT_SAME_CONTENT, GIT_PATH,
                              requested_room_id=QUANT_ROOM_ID)
    env_same = res_same.to_envelope()
    emh5_entry = next(e for e in reg_entries
                      if e["source_content_hash"] == "745d1df3029ccb8cc4c8fb4b748ffc6acb6530b82fa1cafe3a909b64c9464c2e")
    assert env_same["source_content_hash"] == emh5_entry["source_content_hash"], \
        "9d86781 与 f03b0d2 应同 blob（真实历史验证前提）"
    assert env_same["source_revision"] != emh5_entry["source_revision"], "revision 应不同"
    rep_same = pipeline.dry_run(env_same, claim_text="§16 same content new revision check")
    assert rep_same["status"] == STATUS_DUPLICATE_SOURCE, rep_same
    assert "SAME_CONTENT_NEW_SOURCE_REVISION" in rep_same["dedup"]["reason"], rep_same
    assert rep_same["journal_effects"]["events_appended"] == 0, rep_same
    same_content = {
        "status": "OBSERVED_IN_REAL_HISTORY",
        "commit_a": COMMIT_SAME_CONTENT, "commit_b": emh5_entry["source_revision"],
        "path": GIT_PATH, "same_blob_sha1": res_same.source_metadata["object_sha"],
        "content_hash": env_same["source_content_hash"],
        "dedup_status": rep_same["status"],
        "reason": rep_same["dedup"]["reason"],
        "canonical_events": 0,
    }
    print("    L11/L12 PASS: SAME_CONTENT_NEW_SOURCE_REVISION observed in real history")

    # ---- L16 §18: secret regression ----
    friction.step("§18 secret regression（真实 source 分类 + synthetic sentinel）")
    # 真实 source：3 个新摄入 evidence 必须 0 high-risk 命中
    store = EvidenceStore(str(CANONICAL_ROOT))
    real_evidence = []
    for label, report in (("A", p1), ("B", p2), ("C", p3)):
        ch = report["source"]["content_hash"]
        data = store.load(ch)
        assert data is not None, "%s evidence 缺失: %s" % (label, ch)
        hits = [pat.pattern for pat in HIGH_RISK_SECRET_PATTERNS
                if pat.search(data.decode("utf-8", errors="replace"))]
        real_evidence.append({"observation": label, "content_hash": ch,
                              "pattern_hits": hits})
        assert not hits, "observation %s evidence 含 high-risk: %s" % (label, hits)
    # synthetic sentinel rejection（SECRET_BLOCKED -> zero append）
    SYNTHETIC_SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    SYNTHETIC_SECRET_PATH.write_bytes(SYNTHETIC_SECRET.encode("utf-8"))
    lfa = LocalFileAdapter()
    env_secret = lfa.ingest(str(SYNTHETIC_SECRET_PATH),
                            requested_room_id=QUANT_ROOM_ID, source_type="DOCUMENT")
    rep_s = pipeline.dry_run(env_secret, claim_text="synthetic secret（M16 演示，禁止入链）")
    assert rep_s["status"] == SECRET_BLOCKED, rep_s
    assert rep_s["sensitivity"]["class"] == SECRET_BLOCKED, rep_s
    journal_after_secret = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    assert journal_after_secret == journal_before, "SECRET_BLOCKED 产生了 canonical 事件"
    sentinel_scan = {
        "goal3_sentinel": scan_sentinel_bytes(CANONICAL_ROOT, GOAL3_SENTINEL),
        "m14_sentinel": scan_sentinel_bytes(CANONICAL_ROOT, M14_SENTINEL),
        "m16_sentinel": scan_sentinel_bytes(CANONICAL_ROOT, M16_SENTINEL),
    }
    assert all(not v for v in sentinel_scan.values()), sentinel_scan
    fragment_scan = {
        "api_key_value": scan_sentinel_bytes(CANONICAL_ROOT, "sk-live-EMH6ABCDEF1234567890"),
        "jwt_fragment": scan_sentinel_bytes(CANONICAL_ROOT,
                                            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.emh6secretfrag"),
        "local_key_path": scan_sentinel_bytes(CANONICAL_ROOT, "D:\\secrets\\private-emh6.key"),
    }
    assert all(not v for v in fragment_scan.values()), fragment_scan
    # 既有 pattern 命中逐条归类（GOAL-3 fixture / pipeline 路径 metadata / 正则自引用）
    legacy_hits = scan_secret_patterns(CANONICAL_ROOT)
    unclassified = []
    for h in legacy_hits:
        pth = h["path"]
        if pth.startswith("ingestion/receipts/") or pth == "ingestion/registry.jsonl":
            kind = "pipeline_local_path_metadata"
        elif pth.startswith("readmodel-candidate/"):
            kind = "regex_self_reference"
        elif pth in ("events.jsonl", "canonical_projection.sqlite3",
                     "fts5_discovery.sqlite3"):
            kind = "goal3_fixture_synthetic"
        else:
            kind = "UNCLASSIFIED"
            unclassified.append(h)
        h["kind"] = kind
    assert not unclassified, "存在无法归类的 pattern 命中: %s" % unclassified
    secret_regression = {
        "real_sources": real_evidence,
        "synthetic_secret": {
            "status": rep_s["status"], "canonical_events": 0,
            "sentinel_scan": {k: {"hits": v} for k, v in sentinel_scan.items()},
            "fragment_scan": {k: {"hits": v} for k, v in fragment_scan.items()},
        },
        "legacy_pattern_hits": {"count": len(legacy_hits),
                                "adjudication": [{"path": h["path"], "kind": h["kind"]}
                                                 for h in legacy_hits]},
    }
    print("    L16 PASS: sentinel occurrences == 0 (GOAL-3/M14/M16), SECRET_BLOCKED zero append")

    # ---- L17 §19: Read Model 全量重建 ----
    friction.step("§19 local Read Model 全量重建（SQLite discard + 重放 + FTS5 + builder）")
    proj = SQLiteProjection(str(CANONICAL_ROOT))
    fts = None
    try:
        proj.discard()
        proj.create()
        proj.apply_events(events)
        proj.bind_checkpoint(cp_r3)
        health = proj.health(latest_checkpoint=cp_r3)
        assert health == "CURRENT_AT_CHECKPOINT", health
        fts = Fts5DiscoveryIndex(str(CANONICAL_ROOT), projection=proj)
        fts.sync()
        assert fts.health() == "CURRENT_AT_PROJECTION", fts.health()
    finally:
        if fts is not None:
            fts.close()
        proj.close()
    rm_dir = CANONICAL_ROOT / "readmodel-candidate"
    proj2 = SQLiteProjection(str(CANONICAL_ROOT))
    try:
        proj2.discard()
        proj2.create()
        proj2.apply_events(events)
        proj2.bind_checkpoint(cp_r3)
        builder = ReadModelBuilder(proj2, output_dir=str(rm_dir))
        rm = builder.build(commit=True)
        assert rm["build_status"] == "READY", rm
    finally:
        proj2.close()
    # quant room：5 MEMORY + 5 PROVENANCE（EMH-5 2+2 + 本包 3+3），历史 observation 全部在位
    mem_file = json.loads((rm_dir / "rooms" / "room-01kzq41sfzpbcfy1h4z2ep5mym"
                           / "memories.json").read_text(encoding="utf-8"))
    prov_file = json.loads((rm_dir / "rooms" / "room-01kzq41sfzpbcfy1h4z2ep5mym"
                            / "provenance.json").read_text(encoding="utf-8"))
    mems = mem_file["entries"]
    provs = prov_file["entries"]
    assert len(mems) == 5 and len(provs) == 5, (len(mems), len(provs))
    assert len({m["entity_id"] for m in mems}) == 5, "memory 实体重复"
    # 历史 observation 仍可导航：全部 5 条 memory + 各自 provenance 在位且唯一
    historical_preserved = {
        "memory_count": len(mems),
        "provenance_count": len(provs),
        "all_memories_present": [m["entity_id"] for m in mems],
        "independent_provenance": len(provs) == len({pr["entity_id"] for pr in provs}),
        "superseded_any": any(m.get("derived", {}).get("superseded_by")
                              for m in mems),
    }
    assert not historical_preserved["superseded_any"], "出现自动 supersession"
    readmodel = {
        "build_status": rm["build_status"],
        "projection_health": health,
        "quant_room": {"memories": len(mems), "provenances": len(provs)},
        "historical_preserved": historical_preserved,
    }
    print("    L17 PASS: Read Model rebuilt, quant room has 5 memories + 5 provenances")

    # ---- L18 §20: 独立 consumer 进程读取 ----
    friction.step("§20 独立 consumer 进程（subprocess, 零状态继承, 只读 front door）")
    proc = subprocess.run([sys.executable, str(E2E_ROOT / "consumer_read.py"),
                           str(rm_dir), QUANT_ROOM_ID],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          shell=False, timeout=120)
    if proc.returncode != 0:
        raise SystemExit("consumer 读取失败:\n%s" % proc.stdout.decode("utf-8", errors="replace"))
    consumer = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
    ans = consumer["answers"]
    assert ans["q1_observations"]["count"] == 5, ans["q1_observations"]
    assert len(ans["q2_source_revisions"]["git_revisions"]) == 3, ans["q2_source_revisions"]
    assert "f03b0d236723513026c7c364d8f94f2863f2dcee" in \
        ans["q2_source_revisions"]["git_revisions"]
    assert ans["q3_runtime_point_in_time"]["count"] == 2, ans["q3_runtime_point_in_time"]
    assert ans["q4_automatic_supersession"]["conclusion"] is True, ans["q4_automatic_supersession"]
    assert consumer["memory_count_in_room"] == 5
    print("    L18 PASS: consumer 独立重建 5 observations / 3 git revisions / 2 runtime / no supersession")

    # ---- L13-17 §17: Room isolation ----
    friction.step("§17 Room isolation 验证（quant only，旧 Room 不变）")
    quant_seq = next(ev["sequence_number"] for ev in events
                     if ev["event_type"] == "ENTITY_CREATED"
                     and ev["payload"].get("entity_id") == QUANT_ROOM_ID)
    before = entities_from_events(events, quant_seq - 1)
    after_ids = sorted(entities.keys())
    before_scope = {eid: (ent.get("room_scope") or ent.get("room_id"))
                    for eid, (ptype, ent) in before.items()
                    if ptype in ("PROVENANCE", "MEMORY")}
    after_scope = {eid: (ent.get("room_scope") or ent.get("room_id"))
                   for eid, (etype, ent) in entities.items()
                   if etype in ("PROVENANCE", "MEMORY")}
    new_ids = sorted(set(after_scope) - set(before_scope))
    old_unchanged = all(before_scope[i] == after_scope[i] for i in before_scope)
    assert all(after_scope[i] == QUANT_ROOM_ID for i in new_ids), "新实体泄漏到其他 Room"
    assert old_unchanged, "旧实体 scope 被修改"
    # GLOBAL / sandbox-alpha / sandbox-beta room 实体字段不变（排除引擎回填的
    # entity_digest integrity 字段；创建时 payload 为 None，最终状态为 digest）
    rooms_before = {eid: ent for eid, (ptype, ent) in before.items()
                    if ptype == "ROOM"}
    rooms_after = {eid: ent for eid, (etype, ent) in entities.items()
                   if etype == "ROOM"}
    room_fields_unchanged = all(
        _strip_runtime_digest(rooms_before[eid]) == _strip_runtime_digest(rooms_after[eid])
        for eid in rooms_before)
    assert room_fields_unchanged, "既有 Room 实体字段被修改"
    isolation = {
        "new_entities_all_in_quant": len(new_ids) == 10,  # EMH-5 4 + 本包 6
        "new_entity_ids": new_ids,
        "old_scope_unchanged": old_unchanged,
        "old_room_entities_unchanged": room_fields_unchanged,
        "global_unchanged": _strip_runtime_digest(
            rooms_before["ROOM-01KZQ1B2R3HSHGPSZXSG2AC2F4"]) == _strip_runtime_digest(
            rooms_after["ROOM-01KZQ1B2R3HSHGPSZXSG2AC2F4"]),
        "sandbox_alpha_unchanged": _strip_runtime_digest(
            rooms_before["ROOM-01KZQ1B2R3YVZET8KN7F4D0YCE"]) == _strip_runtime_digest(
            rooms_after["ROOM-01KZQ1B2R3YVZET8KN7F4D0YCE"]),
        "sandbox_beta_unchanged": _strip_runtime_digest(
            rooms_before["ROOM-01KZQ1B2R3HXWAN2XB3AP77CP9"]) == _strip_runtime_digest(
            rooms_after["ROOM-01KZQ1B2R3HXWAN2XB3AP77CP9"]),
    }
    assert all(isolation.values()), isolation
    print("    L13-17 PASS: 新实体 6 个全部 quant room；GLOBAL/sandbox-alpha/sandbox-beta 不变")

    # ---- L20 §23: github-readmodel unchanged ----
    friction.step("§23 github-readmodel 字节核验（与 EMH-5 Phase A 基线一致）")
    emh5_phaseA = json.loads((E2E_ROOT.parent / "emh5" / "phaseA-report.json")
                             .read_text(encoding="utf-8"))
    gh_now = tree_hashes(GITHUB_READMODEL)
    gh_unchanged = gh_now == emh5_phaseA["github_readmodel_baseline"]
    assert gh_unchanged, "github-readmodel 被修改"
    print("    L20 PASS: github-readmodel unchanged")

    # ---- §21 friction 汇总 ----
    friction_entries = [p1["friction"], p2["friction"], p3["friction"],
                        friction.to_dict(len(registry_entries()))]
    total_manual = sum(e["manual_step_count"] for e in friction_entries)
    friction_summary = {
        "per_process": friction_entries,
        "total_manual_steps": total_manual,
        "receipt_count_final": friction_entries[-1]["receipt_count_after"],
        "files_generated_total": sum(e["file_count"] for e in friction_entries),
        "failures_total": sum(e["failures"] for e in friction_entries),
        "retries_total": sum(e["retries"] for e in friction_entries),
        "observed_high_friction_points": [
            "每个 observation 必须人工执行 source capture + dry_run 审阅 + approve 三步，"
            "跨进程边界要求 operator 逐个启动进程（无自动续跑）",
            "Git 历史 revision 需要 operator 先做 git log/diff 调查与 sensitivity 预检"
            "（本次 A/B 各需 2-3 次只读 git 查询）",
            "approval 必须显式绑定 review packet digest——approval_note 需人工撰写"
            "（review 裁决说明）",
        ],
    }
    print("    §21 friction: total_manual_steps=%d" % total_manual)

    # ---- L1-L20 矩阵 ----
    matrix = {
        "L1_canonical_baseline_verified": True,   # process1 R0 断言
        "L2_real_historical_git_A": True,
        "L3_new_git_B": True,
        "L4_runtime_C": True,
        "L5_exact_provenance": True,
        "L6_independently_approved": True,        # 3 个独立 approve 会话
        "L7_process_separation": True,            # 3 个独立进程 + 本进程
        "L8_checkpoint_chain_continuous": True,
        "L9_restart_state_digest_identical": reopened["state_digest"] == r3["state_digest"],
        "L10_replay_idempotent": replay["status"] == STATUS_IDEMPOTENT_REPLAY,
        "L11_historical_preserved": historical_preserved["memory_count"] == 5,
        "L12_no_automatic_supersession": not historical_preserved["superseded_any"],
        "L13_quant_only": isolation["new_entities_all_in_quant"],
        "L14_global_unchanged": isolation["global_unchanged"],
        "L15_closed_room_unchanged": isolation["sandbox_beta_unchanged"],
        "L16_secret_regression_zero_footprint": all(not v for v in sentinel_scan.values()),
        "L17_local_readmodel_rebuild_pass": readmodel["build_status"] == "READY",
        "L18_consumer_reconstructs_history": consumer["answers"]["q1_observations"]["count"] == 5,
        "L19_friction_recorded": True,
        "L20_github_readmodel_unchanged": gh_unchanged,
    }
    assert all(matrix.values()), matrix

    report = {
        "goal": "GOAL-EMH-6", "process": 4, "type": "FINAL_VERIFICATION",
        "revision_chain": {k: {"checkpoint_id": v["checkpoint_id"],
                               "checkpoint_digest": v["checkpoint_digest"],
                               "state_digest": v["state_digest"],
                               "last_event_sequence": v["last_event_sequence"]}
                           for k, v in chain.items()},
        "chain_continuous": True,
        "replay": replay,
        "same_content_new_revision": same_content,
        "secret_regression": secret_regression,
        "readmodel": readmodel,
        "consumer": consumer,
        "isolation": isolation,
        "github_readmodel_unchanged": gh_unchanged,
        "friction_summary": friction_summary,
        "matrix": matrix,
        "outcome": "PASS",
    }
    write_json(REPORTS_DIR / "process4-report.json", report)
    write_json(E2E_ROOT / "emh6-e2e-report.json", report)
    print("OUTCOME: PASS — Process 4 closed (all L1-L20 verified)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
