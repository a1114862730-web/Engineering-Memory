"""GOAL-EMH-5 Phase B：全新进程跨进程验证（零内存态继承）。

重开 canonical-main（§19 durable restart）：
  1. Journal 链 + checkpoint + state_digest 重建比对（engine read-only open）
  2. Quant Room / Memory / Provenance 在位（§16 provenance trace 十问）
  3. SQLite Projection + FTS5 重建健康
  4. Read Model Candidate 重建 + Front Door 验证（M15/M16/M17）
  5. Idempotent replay：同一 Git envelope 再次 dry_run -> IDEMPOTENT_REPLAY
     （M12：零新事件 + journal bytes 不变）
  6. SAME_CONTENT_NEW_SOURCE_REVISION（M13）：git fixture 两 commit 同 blob
     -> DUPLICATE_SOURCE，revision 差异显式标注（不静默吞掉）
  7. Secret 零足迹（M14）：合成 secret source dry_run -> SECRET_BLOCKED
     （zero canonical append）+ canonical-main 递归字节扫描 secret sentinel
     == 0（GOAL-3 SF2 冻结语义）+ 合成 secret 原始片段扫描 == 0；既有
     HIGH_RISK pattern 命中（GOAL-3 fixture 合成材料 / pipeline 本地路径
     metadata / 正则自引用）逐条分类裁决，非本包新引入
  8. M18：github-readmodel 与 Phase A 基线字节一致（本包未写）

stdout 最后一行 = canonical JSON 报告（供驱动脚本解析）。
运行：python e2e/emh5/emh5_phase2.py
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.engine import JournalEngine  # noqa: E402
from runtime.fts5_discovery import Fts5DiscoveryIndex  # noqa: E402
from runtime.jcs import canonical_json  # noqa: E402
from runtime.readmodel_builder import HIGH_RISK_SECRET_PATTERNS  # noqa: E402
from runtime.sqlite_projection import SQLiteProjection  # noqa: E402

from ingestion.adapters.git_file import GitFileAdapter  # noqa: E402
from ingestion.evidence_store import EvidenceStore  # noqa: E402
from ingestion.pipeline import IngestionPipeline  # noqa: E402
from ingestion.registry import (  # noqa: E402
    STATUS_DUPLICATE_SOURCE, STATUS_IDEMPOTENT_REPLAY, STATUS_NOT_COMMITTED)
from ingestion.sensitivity import SECRET_BLOCKED  # noqa: E402

CANONICAL_ROOT = REPO_ROOT / "canonical-main"
E2E_ROOT = Path(__file__).resolve().parent
GITHUB_READMODEL = REPO_ROOT / "github-readmodel"
FIXTURE_DIR = E2E_ROOT / "tmp" / "git-fixture"
PHASEA_REPORT = E2E_ROOT / "phaseA-report.json"

# M14 合成 secret sentinel：确定性唯一值（GOAL-3 SF2 冻结语义——"递归扫描
# durable root 全部文件字节：sentinel == 0"；sentinel 真实存在于 secret source
# 字节中，SECRET_BLOCKED 阻断后不得出现在任何 durable 文件内）
M14_SENTINEL = "EMH_SECRET_SENTINEL_" + hashlib.sha256(
    "GOAL-EMH-5-M14".encode("utf-8")).hexdigest()[:16]
# GOAL-3 历史不变量：上一 Goal 的 sentinel 跨 Goal 继续保持零足迹
GOAL3_SENTINEL = "EMH_SECRET_SENTINEL_" + hashlib.sha256(
    "GOAL-EMH-3-SF".encode("utf-8")).hexdigest()[:16]

# 合成 secret source（仅用于 SECRET_BLOCKED 演示；不得进入 durable root）
SYNTHETIC_SECRET = (
    "synthetic secret bundle for GOAL-EMH-5 M14 gate demo\n"
    + M14_SENTINEL + "\n"
    "api_key = \"sk-live-ABCDEF1234567890\"\n"
    "bearer authorization = \"eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghijkl\"\n"
    "local config path: D:\\secrets\\private.key\n"
)
SYNTHETIC_CLAIM = "synthetic secret bundle（SECRET_BLOCKED 演示，禁止入链）"


def step(name, fn):
    result = fn()
    print("  [ok] %s" % name)
    return result


def tree_hashes(path):
    out = {}
    for p in sorted(Path(path).rglob("*")):
        if p.is_file():
            rel = p.relative_to(path).as_posix()
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def scan_secret_patterns(root):
    """递归扫描目录全部文件：HIGH_RISK_SECRET_PATTERNS 命中 -> 列表（带上下文）。"""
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
                start = max(0, m.start() - 40)
                end = min(len(text), m.end() + 40)
                hits.append({"path": p.relative_to(root).as_posix(),
                             "pattern": pat.pattern,
                             "context": text[start:end]})
    return hits


def scan_sentinel_bytes(root, sentinel):
    """GOAL-3 SF2 语义：递归字节扫描 durable root 全部文件字节中 sentinel
    出现位置。utf-8 编码后逐文件二进制 in 检查（不 decode）；返回相对路径
    列表（空 = 零足迹）。"""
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


def adjudicate_legacy_hits(hits):
    """对 canonical-main 中既有 HIGH_RISK pattern 命中逐条分类裁决。

    GOAL-EMH-5 新摄入证据（Git blob + runtime receipt）在 sensitivity gate
    时均无 high-risk 命中；以下为 GOAL-EMH-5 之前已存在的材料，非 secret：
      - goal3_fixture_synthetic    : GOAL-3 fixture bootstrap 的 MEM-SECRET
        合成测试实体（SYNTHETIC_FIXTURE provenance，故意构造，非真实 secret，
        属既有 canonical 历史；GOAL-3 SF2 验收语义为 sentinel==0 而非
        pattern 零命中）
      - pipeline_local_path_metadata: ingestion receipt/registry 中的本地绝对
        路径（output_dir / evidence path / receipt_path），pipeline 设计产物
      - regex_self_reference      : readmodel-candidate/manifest.json 中
        flagged_keyword_only 正则模式字符串自引用
    任何无法归类的命中 -> UNCLASSIFIED（断言失败）。
    """
    out = []
    for h in hits:
        p = h["path"]
        if p.startswith("ingestion/receipts/") or p == "ingestion/registry.jsonl":
            kind = "pipeline_local_path_metadata"
        elif p.startswith("readmodel-candidate/"):
            kind = "regex_self_reference"
        elif p in ("events.jsonl", "canonical_projection.sqlite3",
                   "fts5_discovery.sqlite3"):
            kind = "goal3_fixture_synthetic"
        else:
            kind = "UNCLASSIFIED"
        out.append({"path": p, "pattern": h["pattern"],
                    "context": h["context"], "kind": kind})
    return out


def _rmtree_force(path):
    """Windows 下删除含只读文件（git 对象）的目录树：chmod + 重试。"""
    import stat
    def onerror(func, p, exc_info):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except Exception:
            raise
    shutil.rmtree(path, onerror=onerror)


def build_git_fixture():
    """M13 fixture：commit A 含 content.txt；commit B 只改 README（content.txt
    blob 不变）。返回 (repo, sha_a, sha_b, rel_path)。"""
    if FIXTURE_DIR.exists():
        _rmtree_force(FIXTURE_DIR)
    FIXTURE_DIR.mkdir(parents=True)
    env = {"GIT_AUTHOR_NAME": "emh5-fixture", "GIT_AUTHOR_EMAIL": "fixture@local",
           "GIT_COMMITTER_NAME": "emh5-fixture", "GIT_COMMITTER_EMAIL": "fixture@local"}
    def git(*args):
        subprocess.run(["git", "-C", str(FIXTURE_DIR), *args],
                       check=True, env={**os.environ, **env},
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    git("init", "-q")
    (FIXTURE_DIR / "content.txt").write_text(
        "SAME_CONTENT_NEW_SOURCE_REVISION fixture blob payload\n", encoding="utf-8")
    (FIXTURE_DIR / "README.md").write_text("fixture root\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "commit A: content.txt + README")
    sha_a = git_out("rev-parse", "HEAD")
    (FIXTURE_DIR / "README.md").write_text("fixture root v2\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-q", "-m", "commit B: README only, content.txt blob unchanged")
    sha_b = git_out("rev-parse", "HEAD")
    return sha_a, sha_b


def git_out(*args):
    proc = subprocess.run(["git", "-C", str(FIXTURE_DIR), *args],
                          stdout=subprocess.PIPE, check=True)
    return proc.stdout.decode("utf-8").strip()


def main():
    print("== Phase B: cross-process durable restart verification ==")
    pa = json.loads(PHASEA_REPORT.read_text(encoding="utf-8"))
    quant_room_id = pa["room"]["room_id"]
    git_ingestion = pa["git_evidence"]
    rt_ingestion = pa["runtime_receipt"]

    # ---- 1. 重开 canonical-main：Journal / checkpoint / state_digest ----
    eng = JournalEngine(str(CANONICAL_ROOT))
    stats = eng.open(read_only=True)
    try:
        revision = eng.canonical_revision()
        state_digest = eng.state.aggregate_digest()
        cp = eng.checkpoints.latest
        events = eng.journal.load(read_only=True)[0]
        entities = {}
        for eid in sorted(eng.state.entity_ids()):
            etype, ent = eng.state.get(eid)
            entities[eid] = (etype, ent)
    finally:
        eng.close()
    verify = {
        "ok": True,
        "canonical_revision": revision,
        "checkpoint_id": cp["checkpoint_id"],
        "state_digest": state_digest,
        "event_count": len(events),
    }
    assert revision == pa["final_canonical"]["canonical_revision"], verify
    assert state_digest == pa["final_canonical"]["state_digest"], verify
    assert len(events) == pa["final_canonical"]["event_count"], verify

    # ---- 2. Quant Room / Memory / Provenance 在位 ----
    rooms = {eid: ent for eid, (etype, ent) in entities.items() if etype == "ROOM"}
    assert quant_room_id in rooms, "quant Room 不在 canonical state"
    qr = rooms[quant_room_id]
    assert qr["status"] == "ACTIVE" and qr["project_id"] == "project:quant-research-workbench"
    assert qr["default_detail_search"] is True
    quant_mems = [ent for eid, (etype, ent) in entities.items()
                  if etype == "MEMORY" and ent.get("room_id") == quant_room_id]
    quant_provs = [ent for eid, (etype, ent) in entities.items()
                   if etype == "PROVENANCE" and ent.get("room_scope") == quant_room_id]
    assert len(quant_mems) == 2 and len(quant_provs) == 2, (quant_mems, quant_provs)
    # provenance trace（§16）：MEMORY -> PROVENANCE -> content_hash -> evidence
    store = EvidenceStore(str(CANONICAL_ROOT))
    mem_by_ref = {m["provenance_refs"][0]: m for m in quant_mems}
    prov_by_id = {p["provenance_id"]: p for p in quant_provs}
    provenance_trace = []
    for pid, mem in sorted(mem_by_ref.items()):
        p = prov_by_id[pid]
        assert store.verify(p["content_hash"]), "evidence verify 失败: %s" % pid
        provenance_trace.append({
            "memory_id": mem["memory_id"], "claim": mem["claim"][:60] + "...",
            "provenance_id": pid, "source_type": p["source_type"],
            "source_ref": p["source_ref"], "source_revision": p["source_revision"],
            "content_hash": p["content_hash"], "room_scope": p["room_scope"],
            "authority_level": p["authority_level"],
            "claim_domain": p["claim_domain"],
            "verification_status": p["verification_status"],
            "captured_at": p["captured_at"],
            "notes": p["notes"],
            "evidence_verified": True,
            "approval_trace": None,  # 由 receipt 提供，见下方
        })

    # ---- 3. SQLite Projection + FTS5 重建健康（discard 后由 Journal 全量重建）----
    proj = SQLiteProjection(str(CANONICAL_ROOT))
    fts = None
    try:
        proj.discard()
        proj.create()
        proj.apply_events(events)
        proj.bind_checkpoint(cp)
        health = proj.health(latest_checkpoint=cp)
        assert health == "CURRENT_AT_CHECKPOINT", health
        fts = Fts5DiscoveryIndex(str(CANONICAL_ROOT), projection=proj)
        fts.sync()
        fts_health = fts.health()
        assert fts_health == "CURRENT_AT_PROJECTION", fts_health
    finally:
        if fts is not None:
            fts.close()
        proj.close()

    # ---- 4. Read Model Candidate 重建 + Front Door（M15/M16/M17）----
    from runtime.readmodel_builder import ReadModelBuilder
    rm_dir = CANONICAL_ROOT / "readmodel-candidate"
    proj2 = SQLiteProjection(str(CANONICAL_ROOT))
    try:
        proj2.discard()
        proj2.create()
        proj2.apply_events(events)
        proj2.bind_checkpoint(cp)
        builder = ReadModelBuilder(proj2, output_dir=str(rm_dir))
        rm = builder.build(commit=True)
        assert rm["build_status"] == "READY", rm
    finally:
        proj2.close()
    registry = json.loads(
        (rm_dir / "catalog" / "room-registry.json").read_text(encoding="utf-8"))
    catalog = json.loads((rm_dir / "catalog" / "catalog.json").read_text(encoding="utf-8"))
    qr_row = next(r for r in registry["rooms"] if r["room_id"] == quant_room_id)
    frontdoor = {
        "quant_room": {
            "room_id": qr_row["room_id"], "status": qr_row["status"],
            "default_detail_search": qr_row["default_detail_search"],
            "detail_in_default_scope": qr_row["detail_in_default_scope"],
            "publish_status": qr_row["publish_status"],
            "project_id": qr_row["project_id"],
        },
        "catalog_quant": {},
    }
    assert qr_row["status"] == "ACTIVE", qr_row
    assert qr_row["detail_in_default_scope"] is True, qr_row
    assert qr_row["publish_status"] == "EMITTED", qr_row
    qc = next(r for r in catalog["rooms"] if r["room_id"] == quant_room_id)
    frontdoor["catalog_quant"] = {
        "entity_types": sorted(s["entity_type"] for s in qc["entity_summaries"]),
        "detail_pointer": qc["detail_pointer"],
    }
    # M16/M17：GLOBAL 与 sandbox-beta(CLOSED) 语义未变
    global_rows = [r for r in registry["rooms"] if r["room_type"] == "GLOBAL"]
    beta_row = next(r for r in registry["rooms"]
                    if r.get("project_id") == "project:sandbox-beta")
    assert global_rows and all(r["detail_in_default_scope"] for r in global_rows), global_rows
    assert beta_row["status"] == "CLOSED" and beta_row["detail_in_default_scope"] is False, beta_row

    # ---- 5. Idempotent replay（M11/M12）：同一 Git envelope 重放 ----
    from ingestion.receipt import load_envelope
    # envelope 存档按 ingestion_id 查（registry 条目 -> ingestion_id）
    from ingestion.registry import IngestionRegistry
    reg = IngestionRegistry(str(CANONICAL_ROOT))
    entries = reg.all()
    git_entry = next(e for e in entries
                     if e["source_content_hash"] == git_ingestion["content_hash"])
    env_git = load_envelope(str(CANONICAL_ROOT), git_entry["ingestion_id"])
    assert env_git is not None, "Git envelope 存档缺失"
    journal_before = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    pipeline = IngestionPipeline(str(CANONICAL_ROOT), root=str(CANONICAL_ROOT),
                                 readmodel_dir=str(rm_dir))
    rep = pipeline.dry_run(env_git, claim_text=git_ingestion["claim"])
    assert rep["status"] == STATUS_IDEMPOTENT_REPLAY, rep
    journal_after = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    assert journal_before == journal_after, "idempotent replay 修改了 journal"
    replay = {"status": rep["status"], "events_appended": 0,
              "journal_unchanged": journal_before == journal_after}

    # ---- 6. SAME_CONTENT_NEW_SOURCE_REVISION（M13）----
    sha_a, sha_b = step("build git fixture (commit A/B, same blob)",
                        build_git_fixture)
    adapter = GitFileAdapter()
    res_a = adapter.ingest(str(FIXTURE_DIR), sha_a, "content.txt",
                           requested_room_id=quant_room_id)
    env_a = res_a.to_envelope()
    rep_a = pipeline.dry_run(env_a, claim_text="fixture A: same blob")
    # 首次运行：NOT_COMMITTED（新内容）；跨运行重放：DUPLICATE_SOURCE
    # （SAME_CONTENT_NEW_SOURCE_REVISION——fixture blob 内容固定、revision
    # 每次重建不同）——两者均零 canonical append，是同一去重语义的两面
    assert rep_a["status"] in (STATUS_NOT_COMMITTED, STATUS_DUPLICATE_SOURCE), rep_a
    assert rep_a["journal_effects"]["events_appended"] == 0, rep_a
    res_b = adapter.ingest(str(FIXTURE_DIR), sha_b, "content.txt",
                           requested_room_id=quant_room_id)
    env_b = res_b.to_envelope()
    assert env_b["source_content_hash"] == env_a["source_content_hash"], "fixture blob 应相同"
    assert env_b["source_revision"] != env_a["source_revision"], "fixture revision 应不同"
    rep_b = pipeline.dry_run(env_b, claim_text="fixture B: same content new revision")
    assert rep_b["status"] == STATUS_DUPLICATE_SOURCE, rep_b
    assert "SAME_CONTENT_NEW_SOURCE_REVISION" in rep_b["dedup"]["reason"], rep_b
    m13 = {"fixture": {"commit_a": sha_a, "commit_b": sha_b,
                       "path": "content.txt",
                       "blob_hash": env_a["source_content_hash"],
                       "same_blob": True},
           "first": {"status": rep_a["status"]},
           "second": {"status": rep_b["status"],
                      "reason": rep_b["dedup"]["reason"]}}

    # ---- 7. Secret 零足迹（M14）----
    # GOAL-3 SF2 冻结语义：SECRET_BLOCKED 阻断后递归扫描 durable root 全部
    # 文件字节：secret sentinel == 0（receipts/journal/checkpoints 必被扫到；
    # envelopes/registry/evidence/sqlite/fts/readmodel 若存在必被扫到）
    from ingestion.adapters.local_file import LocalFileAdapter
    secret_file = E2E_ROOT / "sources" / "synthetic-secret-bundle.txt"
    secret_file.write_bytes(SYNTHETIC_SECRET.encode("utf-8"))
    lfa = LocalFileAdapter()
    env_secret = lfa.ingest(str(secret_file), requested_room_id=quant_room_id,
                            source_type="DOCUMENT")
    rep_s = pipeline.dry_run(env_secret, claim_text=SYNTHETIC_CLAIM)
    assert rep_s["status"] == SECRET_BLOCKED, rep_s
    assert rep_s["sensitivity"]["class"] == SECRET_BLOCKED, rep_s
    journal_after_secret = (CANONICAL_ROOT / "events.jsonl").read_bytes()
    assert journal_after_secret == journal_before, "SECRET_BLOCKED 产生了 canonical 事件"
    # SF2 主断言：GOAL-3 历史 sentinel + 本包 M14 sentinel 全 durable root
    # 递归字节扫描 == 0（合成 source 文件在 e2e/emh5/sources/ 下，不在 root 内）
    sentinel_scan = {
        "goal3_sentinel": scan_sentinel_bytes(CANONICAL_ROOT, GOAL3_SENTINEL),
        "m14_sentinel": scan_sentinel_bytes(CANONICAL_ROOT, M14_SENTINEL),
    }
    assert all(not v for v in sentinel_scan.values()), sentinel_scan
    # 纵深断言：合成 secret 的原始片段（真实 secret 形态）同样不得落盘
    fragment_scan = {
        "api_key_value": scan_sentinel_bytes(
            CANONICAL_ROOT, "sk-live-ABCDEF1234567890"),
        "jwt_fragment": scan_sentinel_bytes(
            CANONICAL_ROOT, "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghijkl"),
        "local_key_path": scan_sentinel_bytes(
            CANONICAL_ROOT, "D:\\secrets\\private.key"),
    }
    assert all(not v for v in fragment_scan.values()), fragment_scan
    # GOAL-EMH-5 新摄入证据零 secret 形态：Git evidence 与 runtime receipt 的
    # evidence source.bin 字节无 HIGH_RISK pattern 命中
    store_new = EvidenceStore(str(CANONICAL_ROOT))
    new_evidence_bytes = [store_new.load(git_ingestion["content_hash"]),
                          store_new.load(rt_ingestion["content_hash"])]
    assert all(b is not None for b in new_evidence_bytes), "新摄入 evidence 缺失"
    new_evidence_hits = []
    for b in new_evidence_bytes:
        text = b.decode("utf-8", errors="replace")
        new_evidence_hits += [pat.pattern for pat in HIGH_RISK_SECRET_PATTERNS
                              if pat.search(text)]
    assert not new_evidence_hits, "新摄入证据含 high-risk pattern: %s" % new_evidence_hits
    # 既有 HIGH_RISK pattern 命中逐条分类裁决（GOAL-EMH-5 之前已存在的材料，
    # 与 sentinel 扫描正交：sentinel == 0 是冻结验收，pattern 命中须可归类）
    legacy_hits = scan_secret_patterns(CANONICAL_ROOT)
    adjudicated = adjudicate_legacy_hits(legacy_hits)
    unclassified = [h for h in adjudicated if h["kind"] == "UNCLASSIFIED"]
    assert not unclassified, "存在无法归类的 pattern 命中: %s" % unclassified
    m14 = {
        "secret_source_bytes": len(SYNTHETIC_SECRET.encode("utf-8")),
        "sentinel": M14_SENTINEL,
        "dry_run_status": rep_s["status"],
        "canonical_events_created": 0,
        "sentinel_scan": {k: {"hits": v} for k, v in sentinel_scan.items()},
        "fragment_scan": {k: {"hits": v} for k, v in fragment_scan.items()},
        "new_evidence_pattern_hits": new_evidence_hits,
        "legacy_pattern_hits": {"count": len(legacy_hits),
                                "adjudication": adjudicated},
    }

    # ---- 8. M18：github-readmodel 与 Phase A 基线一致 ----
    gh_now = tree_hashes(GITHUB_READMODEL)
    m18 = {"identical_to_phaseA_baseline": gh_now == pa["github_readmodel_baseline"]}
    assert m18["identical_to_phaseA_baseline"], "github-readmodel 被修改"

    # ---- 9. Room isolation（M10）：quant 新增实体只进 quant room ----
    # before 实体集由 Journal 机械重放得到（quant Room 创建事件之前的事件
    # 流，全量 ENTITY_CREATED），不依赖任何运行期报告——旧实体 scope 必须
    # 原样保留，新实体必须全部只在 quant Room
    quant_seq = next(e["sequence_number"] for e in events
                     if e["event_type"] == "ENTITY_CREATED"
                     and e["payload"].get("entity_id") == quant_room_id)
    before_entities = {}
    for e in events:
        if e["sequence_number"] >= quant_seq:
            break
        if e["event_type"] == "ENTITY_CREATED":
            pl = e["payload"]
            before_entities[pl["entity_id"]] = (pl["entity_type"], pl["entity"])
    before_scope = {eid: (ent.get("room_scope") or ent.get("room_id"))
                    for eid, (ptype, ent) in before_entities.items()
                    if ptype in ("PROVENANCE", "MEMORY")}
    after_scope = {eid: ent.get("room_scope") or ent.get("room_id")
                   for eid, (etype, ent) in entities.items()
                   if etype in ("PROVENANCE", "MEMORY")}
    new_ids = sorted(set(after_scope) - set(before_scope))
    isolation = {"new_entities": new_ids,
                 "all_new_in_quant_room": all(
                     after_scope[i] == quant_room_id for i in new_ids),
                 "old_rooms_unchanged": all(
                     before_scope[i] == after_scope[i] for i in before_scope)}
    assert isolation["all_new_in_quant_room"], isolation
    assert isolation["old_rooms_unchanged"], isolation

    report = {
        "ok": True,
        "goal": "GOAL-EMH-5",
        "phase": "B",
        "restart_verify": verify,
        "rooms": {eid: {"status": r["status"], "project_id": r.get("project_id"),
                        "default_detail_search": r.get("default_detail_search")}
                  for eid, r in rooms.items()},
        "quant": {"room_id": quant_room_id, "room": {
            "status": qr["status"], "default_detail_search": qr["default_detail_search"],
            "project_id": qr["project_id"]},
            "memories": [m["memory_id"] for m in quant_mems],
            "provenances": [p["provenance_id"] for p in quant_provs],
            "provenance_trace": provenance_trace},
        "rebuild": {"projection_health": health, "fts5_health": fts_health,
                    "readmodel_build_status": rm["build_status"],
                    "readmodel_file_count": rm.get("file_count")},
        "frontdoor": frontdoor,
        "replay": replay,
        "m13": m13,
        "m14": m14,
        "m18": m18,
        "isolation": isolation,
    }
    print(canonical_json(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
