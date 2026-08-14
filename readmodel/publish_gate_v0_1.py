"""GOAL-EMH-2 Read Model Publish Gate v0.1 — 只读验证门禁（审计资产）。

职责（全部只读，绝不写 destination；git 操作由执行者分步执行）：
  1. verify-candidate  : §3 candidate identity + manifest 自洽 + 目录树 SHA-256 完整
  2. sanitize          : §4 独立字节级 sanitization 扫描（独立 regex 实现，
                         含 blocked 实体指纹 / 答案泄漏 / canonical_json 泄漏指纹）
  3. validate-tree DIR : §8 语义验证（Front Door / registry / catalog / 指针 /
                         default scope / CLOSED exclusion / manifest READY /
                         canonical_revision 匹配 / 无 publish=false 声明）
  4. tree-equality DIR : §9 managed paths 相对路径集 + SHA-256 与 candidate 相等
                         （publisher-owned receipt 单独验证，不计入）
  5. verify-receipt DIR: Publish Receipt 验证（字段完整 + 与 manifest 一致 +
                         Git identity 机械核验）

扫描独立性：本脚本的 high-risk / keyword 模式为独立编码，不 import builder 的
pattern 列表（避免同一实现自我背书）；判定标准仍与
READMODEL_FIELD_POLICY / HIGH_RISK_SECRET_PATTERNS 语义对齐。

运行：python readmodel/publish_gate_v0_1.py <command> [args]
"""
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
CANDIDATE_DIR = WORKSPACE / "readmodel" / "generated-v0.1"
DESTINATION_DIR = WORKSPACE / "github-readmodel"
FRONTDOOR_MARKER = "EMH_FRONTDOOR_V1"
ROOM_DETAIL_MARKER = "EMH_ROOM_DETAIL_V1"
ROOM_SUMMARY_MARKER = "EMH_ROOM_SUMMARY"
ARTIFACT_ROLE = "GENERATED_READMODEL_CANDIDATE"

# Publisher-owned 文件：由 Publish Gate 在 destination 生成，单独验证，
# 不计入 candidate deterministic equality（Equality Gate 只比较 generated managed files）
PUBLISHER_OWNED_FILES = {"catalog/publish-receipt.json"}

# ---------------------------------------------------------------------------
# 独立 sanitization 模式（与 builder 不同编码，覆盖同一威胁类别）
# ---------------------------------------------------------------------------
HIGH_RISK_PATTERNS = [
    # 已知服务令牌前缀（GitHub / Slack / OpenAI 等）
    re.compile(r"(?i)\b(sk|ghp|gho|ghu|github_pat|xox[baprs]|glpat|ya29|xai)-[A-Za-z0-9_\-]{16,}"),
    # AWS Access Key
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # PEM 私钥块
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    # Authorization / Bearer 头
    re.compile(r"(?i)\b(authorization|bearer)\b[^\n]{0,20}[:= ][^\n]{12,}"),
    # URL 内嵌凭据
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s/]*:[^\s@/]*@"),
    # 赋值型 secret：key = 16+ 字符值
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?key|secret|password|passwd|"
               r"client[_-]?secret|auth[_-]?token)\b\s*[:=]\s*[\"']?[A-Za-z0-9_\-/+.]{16,}"),
    # 本地绝对路径 / UNC（真实环境指纹，fixture 不应出现）
    re.compile(r"(?i)\b[a-z]:\\[^\s\"']{3,}"),
    re.compile(r"(?i)\\\\\\[^\\\s]+\\[^\\\s]{2,}"),
]

# 泄露指纹：以下内容出现即违反发布边界
LEAK_FINGERPRINTS = [
    # OMIT 字段（READMODEL_FIELD_POLICY 明确不发布）
    '"fixture_note"',       # extensions 槽（OMIT）
    '"content_hash"',       # PROVENANCE.content_hash（OMIT）
    '"source_locator"',     # PROVENANCE.source_locator（OMIT）
    '"cross_project_evidence"', '"review_refs"',  # PROMOTION（OMIT）
    # 评测答案 / canary 元数据
    "EXPECTED_ANSWER", "expected-answers", "canary-meta",
    # 已知 blocked 实体内容指纹（fixture world 中 MEM-SECRET / MEM-CONF 的 claim 值）
    "0a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5",
    "internal pipeline details must stay private",
]

# 关键词级（对照 builder flagged_keyword_only；命中只进 WARN，不单独 BLOCK）
KEYWORD_PATTERNS = [
    re.compile(r"(?i)\b(secret|token|password|passwd|api[_-]?key|authorization|"
               r"credential|private[_-]?key|client[_-]?secret)\b"),
]


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def tree_hashes(root):
    root = Path(root)
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and ".git" not in p.relative_to(root).parts:
            rel = p.relative_to(root).as_posix()
            out[rel] = sha256_bytes(p.read_bytes())
    return out


# ---------------------------------------------------------------------------
# §3 Candidate identity + 树完整性
# ---------------------------------------------------------------------------
def verify_candidate():
    report = {"gate": "CANDIDATE_IDENTITY", "checks": {}, "pass": False}
    manifest_path = CANDIDATE_DIR / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    checks = report["checks"]

    def check(name, ok, detail=""):
        checks[name] = {"ok": bool(ok), "detail": detail}
        return bool(ok)

    check("build_status", manifest.get("build_status") == "READY",
          manifest.get("build_status"))
    check("artifact_role", manifest.get("artifact_role") == ARTIFACT_ROLE,
          manifest.get("artifact_role"))
    # manifest 不得再声明可变 GitHub 发布状态（发布状态 = receipt + Git commit）
    check("no_publish_state_fields",
          "publish_state" not in manifest and "github_publish" not in manifest,
          "fields=%s" % sorted(k for k in ("publish_state", "github_publish")
                               if k in manifest))
    cr = manifest.get("canonical_revision")
    cpd = manifest.get("source_checkpoint_digest")
    ssd = manifest.get("source_state_digest")
    check("canonical_revision_non_null", bool(cr), str(cr))
    check("source_checkpoint_digest_non_null", bool(cpd), str(cpd))
    check("source_state_digest_non_null", bool(ssd), str(ssd))
    check("revision_digest_self_consistent",
          cr == "journal:" + cpd,
          "canonical_revision == journal:<source_checkpoint_digest>")
    check("checkpoint_id_non_null", bool(manifest.get("checkpoint_id")),
          manifest.get("checkpoint_id"))
    check("builder_version", manifest.get("builder_version") == "0.1.0",
          manifest.get("builder_version"))
    check("fts_dependency_none", manifest.get("fts_dependency") == "NONE",
          manifest.get("fts_dependency"))

    # 树完整性：磁盘 20 文件（19 files + manifest.json）SHA-256 == manifest.files
    disk = tree_hashes(CANDIDATE_DIR)
    expected = dict(manifest.get("files") or {})
    expected["manifest.json"] = sha256_bytes(manifest_path.read_bytes())
    check("file_set_identical", sorted(disk) == sorted(expected),
          "disk=%d manifest=%d" % (len(disk), len(expected)))
    mism = {k: (disk.get(k), expected.get(k)) for k in set(disk) | set(expected)
            if disk.get(k) != expected.get(k)}
    check("hashes_match_manifest", not mism, "mismatch=%s" % sorted(mism))
    check("file_count", manifest.get("file_count") == len(expected) - 1,
          str(manifest.get("file_count")))
    report["pass"] = all(c["ok"] for c in checks.values())
    return report


# ---------------------------------------------------------------------------
# §4 独立字节级 sanitization 扫描
# ---------------------------------------------------------------------------
def sanitize_scan(root=None):
    root = Path(root) if root is not None else CANDIDATE_DIR
    report = {"gate": "BYTE_SANITIZATION", "result": "PASS",
              "target": str(root),
              "blocked": False, "review_required": False,
              "scanned_files": 0, "high_risk_hits": [], "leak_hits": [],
              "keyword_only_hits": [], "exemptions": []}
    for rel in sorted(tree_hashes(root)):
        path = root / rel
        text = path.read_text(encoding="utf-8", errors="replace")
        report["scanned_files"] += 1
        for pat in HIGH_RISK_PATTERNS:
            m = pat.search(text)
            if m:
                snippet = text[max(0, m.start() - 24):m.end() + 24].replace("\n", " ")
                report["high_risk_hits"].append({"file": rel, "pattern": pat.pattern,
                                                 "snippet": snippet})
        for fp in LEAK_FINGERPRINTS:
            if fp in text:
                report["leak_hits"].append({"file": rel, "fingerprint": fp})
        for pat in KEYWORD_PATTERNS:
            m = pat.search(text)
            if m:
                report["keyword_only_hits"].append({"file": rel,
                                                    "word": m.group(0)})

    # 已知豁免（对照 builder 语义核实过的模式字面量 / fixture 人造值）
    manifest_path = root / "manifest.json"
    manifest = (json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest_path.is_file() else {})
    flagged = manifest.get("sanitization", {}).get("flagged_keyword_only", [])
    report["exemptions"] = [
        {"note": "manifest.json flagged_keyword_only 正则字面量（模式描述，非内容）",
         "pattern": "/(?i)\\b(secret|token|password|...)\\b/"},
        {"note": "README.md EMH_CANONICAL_REVISION=journal:<sha256>（派生 digest 元数据）"},
        {"note": "MEM-KW claim 'token rotation policy applies quarterly per ops runbook'（fixture 人造事实，builder 已列 flagged_keyword_only）"},
        {"note": "PROVENANCE source_ref 'ps://2026-01-15/token-rotation'（fixture 人造 ref，'token' 为单词命中非凭据）"},
        {"note": "builder flagged_keyword_only 报告条目", "count": len(flagged)},
    ]

    if report["leak_hits"] or report["high_risk_hits"]:
        report["result"] = "BLOCK"
        report["blocked"] = True
    elif report["keyword_only_hits"]:
        report["result"] = "WARN_REVIEW_REQUIRED"
        report["review_required"] = True
    return report


def validate_release_tree(root):
    """Independent semantic + byte-sanitization contract for a release tree."""
    semantic = validate_readmodel_tree(root)
    sanitization = sanitize_scan(root)
    return {
        "gate": "READMODEL_RELEASE_VALIDATION",
        "target": str(Path(root)),
        "semantic": semantic,
        "sanitization": sanitization,
        "pass": bool(semantic["pass"] and not sanitization["blocked"]),
    }


# ---------------------------------------------------------------------------
# §8 语义验证（对 staging / destination 均适用）
# ---------------------------------------------------------------------------
def validate_readmodel_tree(root):
    root = Path(root)
    report = {"gate": "SEMANTIC_VALIDATION", "target": str(root),
              "checks": {}, "pass": False}
    checks = report["checks"]

    def check(name, ok, detail=""):
        checks[name] = {"ok": bool(ok), "detail": detail}
        return bool(ok)

    readme_path = root / "README.md"
    manifest_path = root / "manifest.json"
    registry_path = root / "catalog" / "room-registry.json"
    catalog_path = root / "catalog" / "catalog.json"
    lineage_path = root / "catalog" / "lineage-index.md"
    knowledge_map = root / "catalog" / "knowledge-map.jsonl"

    check("readme_exists", readme_path.is_file())
    check("frontdoor_marker",
          readme_path.is_file() and FRONTDOOR_MARKER in readme_path.read_text(encoding="utf-8"))
    check("manifest_exists", manifest_path.is_file())
    check("registry_exists", registry_path.is_file())
    check("catalog_exists", catalog_path.is_file())
    if not (readme_path.is_file() and manifest_path.is_file()
            and registry_path.is_file() and catalog_path.is_file()):
        report["pass"] = False
        return report

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))

    check("manifest_build_ready", manifest.get("build_status") == "READY",
          manifest.get("build_status"))
    check("manifest_artifact_role",
          manifest.get("artifact_role") == ARTIFACT_ROLE,
          manifest.get("artifact_role"))

    # Front Door 语义：不再声称 GitHub publish=false；提供 receipt pointer
    readme_text = readme_path.read_text(encoding="utf-8")
    check("readme_no_publish_false_claim",
          "EMH_GITHUB_PUBLISH=false" not in readme_text
          and "github_publish" not in readme_text)
    check("readme_artifact_role",
          "EMH_ARTIFACT=" + ARTIFACT_ROLE in readme_text)
    check("readme_receipt_pointer",
          "catalog/publish-receipt.json" in readme_text)

    # canonical_revision 匹配：manifest == catalog == README
    cr = manifest.get("canonical_revision")
    m = re.search(r"EMH_CANONICAL_REVISION=(\S+)", readme_text)
    check("manifest_revision_non_null", bool(cr), str(cr))
    check("catalog_revision_matches", catalog.get("canonical_revision") == cr,
          str(catalog.get("canonical_revision")))
    check("readme_revision_matches", bool(m) and m.group(1) == cr,
          m.group(1) if m else "MISSING")

    # registry 指针 + Room 策略
    rooms = {r["room_id"]: r for r in registry["rooms"]}
    check("registry_has_rooms", len(rooms) >= 3, "rooms=%d" % len(rooms))
    for room in registry["rooms"]:
        rid = room["room_id"]
        if room["publish_status"] != "EMITTED":
            continue
        dp = room.get("detail_pointer")
        check("registry_detail_pointer_%s" % rid, bool(dp) and (root / dp).is_dir(),
              str(dp))
        sp = room.get("summary_pointer")
        if sp:
            check("registry_summary_pointer_%s" % rid, (root / sp).is_file(), str(sp))

    # default detail scope 策略：GLOBAL/ALWAYS + ACTIVE(true) 参与；CLOSED 不参与
    for room in registry["rooms"]:
        rid = room["room_id"]
        status = room["status"]
        if status == "CLOSED":
            check("closed_detail_excluded_%s" % rid,
                  room["detail_in_default_scope"] is False,
                  str(room["detail_in_default_scope"]))
        elif status in ("ALWAYS", "ACTIVE"):
            check("default_scope_included_%s" % rid,
                  room["detail_in_default_scope"] is True
                  and room["default_detail_search"] is True,
                  "detail=%s default_search=%s" % (room["detail_in_default_scope"],
                                                   room["default_detail_search"]))

    # CLOSED room summary 存在且带 EMH_ROOM_SUMMARY
    for room in registry["rooms"]:
        sp = room.get("summary_pointer")
        if sp:
            summary_text = (root / sp).read_text(encoding="utf-8")
            check("closed_summary_marker_%s" % room["room_id"],
                  ROOM_SUMMARY_MARKER in summary_text)

    # catalog 指针
    for room in catalog["rooms"]:
        if room.get("publish_status") == "READMODEL_PUBLISH_BLOCKED":
            continue
        dp = room.get("detail_pointer")
        if dp:
            check("catalog_detail_pointer_%s" % room["room_id"],
                  (root / dp).is_dir(), str(dp))
        sp = room.get("summary_pointer")
        if sp:
            check("catalog_summary_pointer_%s" % room["room_id"],
                  (root / sp).is_file(), str(sp))
        for summary in room.get("entity_summaries", []):
            ptr = summary.get("detail_pointer")
            if ptr:
                check("catalog_entity_pointer_%s" % summary.get("entity_id"),
                      (root / ptr).is_file(), str(ptr))

    # Room detail 文件带 EMH_ROOM_DETAIL_V1
    for room in registry["rooms"]:
        dp = room.get("detail_pointer")
        if not dp or room["publish_status"] != "EMITTED":
            continue
        rreadme = root / dp / "README.md"
        check("room_detail_marker_%s" % room["room_id"],
              rreadme.is_file() and ROOM_DETAIL_MARKER in rreadme.read_text(encoding="utf-8"))

    # 历史 / stale / disputed / provenance 语义（结构性断言，不依赖随机 ID）
    # 注意：GLOBAL room 也是 default_scope=true；必须按 registry 的 status==ACTIVE
    # 定位 sandbox-alpha 的 memories.json（stale/superseded/disputed 只在其内）
    active_pointer = None
    for room in registry["rooms"]:
        if room["status"] == "ACTIVE" and room["publish_status"] == "EMITTED":
            active_pointer = room.get("detail_pointer")
            break
    check("active_room_pointer_found", bool(active_pointer), str(active_pointer))
    if active_pointer:
        active_mem_path = root / active_pointer / "memories.json"
        active_mem = (json.loads(active_mem_path.read_text(encoding="utf-8"))
                      if active_mem_path.is_file() else None)
        check("active_room_memories_found", active_mem is not None)
        if active_mem:
            sec = active_mem["sections"]
            check("current_candidates_non_empty", bool(sec.get("current_candidates")),
                  str(sec.get("current_candidates")))
            check("stale_section_non_empty", bool(sec.get("stale")),
                  str(sec.get("stale")))
            check("superseded_section_non_empty", bool(sec.get("superseded")),
                  str(sec.get("superseded")))
            check("disputed_section_non_empty", bool(sec.get("disputed")),
                  str(sec.get("disputed")))
            stale_ids = set(sec.get("stale") or [])
            entries = {e["entity_id"]: e for e in active_mem["entries"]}
            for sid in stale_ids:
                e = entries.get(sid) or {}
                check("stale_entry_marked_%s" % sid,
                      e.get("fields", {}).get("freshness_status") == "STALE",
                      str(e.get("fields", {}).get("freshness_status")))
            # supersession 对称：superseded 条目的 superseded_by 非空
            sup_ok = True
            for sid in (sec.get("superseded") or []):
                e = entries.get(sid) or {}
                if not e.get("derived", {}).get("superseded_by"):
                    sup_ok = False
            check("superseded_has_superseded_by", sup_ok)

    dec_paths = sorted((root / "rooms").glob("*/decisions.json"))
    for p in dec_paths:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("default_scope") is True and doc.get("lineage"):
            chain_ok = any(len(c.get("chain", [])) >= 2 for c in doc["lineage"])
            check("decision_supersession_lineage", chain_ok,
                  json.dumps(doc["lineage"], ensure_ascii=False))
            break

    prov_paths = sorted((root / "rooms").glob("*/provenance.json"))
    for p in prov_paths:
        doc = json.loads(p.read_text(encoding="utf-8"))
        refs_ok = all(e.get("derived", {}).get("referenced_by")
                      for e in doc["entries"]
                      if e.get("publish_status") == "EMITTED")
        check("provenance_referenced_by_%s" % p.parent.name, refs_ok)

    check("lineage_index_exists", lineage_path.is_file())
    if lineage_path.is_file():
        check("lineage_index_has_chains", "->" in lineage_path.read_text(encoding="utf-8"))
    check("knowledge_map_exists", knowledge_map.is_file())
    if knowledge_map.is_file():
        try:
            for line in knowledge_map.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    json.loads(line)
            check("knowledge_map_jsonl_parses", True)
        except json.JSONDecodeError as exc:
            check("knowledge_map_jsonl_parses", False, str(exc))

    # 不允许的旧结构（确保彻底替换，无残留）：rooms/sandbox/ 与 work_mode.json
    check("legacy_room_sandbox_absent", not (root / "rooms" / "sandbox").exists())
    check("legacy_work_mode_absent", not (root / "work_mode.json").exists())
    check("legacy_catalog_manifest_absent", not (root / "catalog" / "manifest.json").exists())

    report["pass"] = all(c["ok"] for c in checks.values())
    return report


def _git(args, cwd):
    return subprocess.run(["git", "-C", str(cwd)] + args,
                          capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Publish Receipt（publisher-owned，单独验证）
# ---------------------------------------------------------------------------
def verify_receipt(root):
    root = Path(root)
    report = {"gate": "PUBLISH_RECEIPT", "target": str(root),
              "checks": {}, "pass": False}
    checks = report["checks"]

    def check(name, ok, detail=""):
        checks[name] = {"ok": bool(ok), "detail": detail}
        return bool(ok)

    receipt_path = root / "catalog" / "publish-receipt.json"
    manifest_path = root / "manifest.json"
    check("receipt_exists", receipt_path.is_file())
    check("manifest_exists", manifest_path.is_file())
    if not (receipt_path.is_file() and manifest_path.is_file()):
        report["pass"] = False
        return report

    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        check("receipt_json_parses", False, str(exc))
        report["pass"] = False
        return report
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    required = ("publish_status", "canonical_revision", "source_checkpoint_digest",
                "source_state_digest", "source_candidate_output_digest",
                "git_commit", "branch", "published_at")
    missing = [k for k in required if k not in receipt]
    check("receipt_fields_complete", not missing, "missing=%s" % missing)

    check("publish_status", receipt.get("publish_status") == "PUBLISHED",
          str(receipt.get("publish_status")))
    check("canonical_revision_matches_manifest",
          receipt.get("canonical_revision") == manifest.get("canonical_revision"),
          str(receipt.get("canonical_revision")))
    check("checkpoint_digest_matches_manifest",
          receipt.get("source_checkpoint_digest") == manifest.get("source_checkpoint_digest"))
    check("state_digest_matches_manifest",
          receipt.get("source_state_digest") == manifest.get("source_state_digest"))
    check("candidate_output_digest_matches_manifest",
          receipt.get("source_candidate_output_digest") == manifest.get("output_digest"),
          str(receipt.get("source_candidate_output_digest")))

    # Git identity 机械核验：commit 存在、位于当前分支、作者可读
    git_commit = receipt.get("git_commit")
    branch = receipt.get("branch")
    r1 = _git(["cat-file", "-e", git_commit + "^{commit}"], root)
    check("git_commit_exists", r1.returncode == 0, str(git_commit))
    if r1.returncode == 0:
        author = _git(["log", "-1", "--format=%an <%ae>", git_commit], root).stdout.strip()
        check("git_identity_readable", bool(author), author)
        contains = _git(["branch", "--contains", git_commit], root).stdout
        check("git_commit_on_branch", branch in contains,
              "branch=%s contains=%r" % (branch, contains.strip()))
    actual_branch = _git(["symbolic-ref", "--short", "HEAD"], root).stdout.strip()
    check("branch_matches_head", branch == actual_branch,
          "receipt=%s head=%s" % (branch, actual_branch))

    # receipt 引用的是内容 commit（其 tree 含本 Read Model 的 README/manifest）
    if r1.returncode == 0:
        tree_has = _git(["ls-tree", "--name-only", git_commit, "README.md",
                         "manifest.json"], root).stdout
        check("git_commit_contains_readmodel",
              "README.md" in tree_has and "manifest.json" in tree_has,
              tree_has.replace("\n", ","))

    report["pass"] = all(c["ok"] for c in checks.values())
    return report


def tree_equality(target):
    """Equality Gate：candidate generated managed files == destination generated
    managed files（同相对路径集 + 同 SHA-256）。Publisher-owned metadata
    （catalog/publish-receipt.json）单独验证（verify-receipt），不计入本比较。
    """
    report = {"gate": "TREE_EQUALITY", "target": str(target), "pass": False}
    manifest = json.loads((CANDIDATE_DIR / "manifest.json").read_text(encoding="utf-8"))
    managed = set(manifest["files"].keys()) | {"manifest.json"}
    src = tree_hashes(CANDIDATE_DIR)
    dst = tree_hashes(target)
    src_managed = {k: src[k] for k in managed if k in src}
    dst_managed = {k: dst[k] for k in managed if k in dst}
    missing = sorted(managed - set(src_managed))
    absent = sorted(managed - set(dst_managed))
    diff = {k: (src_managed.get(k), dst_managed.get(k))
            for k in managed if src_managed.get(k) != dst_managed.get(k)}
    # 目标上允许存在的非 managed 文件：仅 publisher-owned receipt
    extra = sorted(set(dst) - managed - PUBLISHER_OWNED_FILES)
    report["managed_count"] = len(managed)
    report["source_missing"] = missing
    report["target_missing"] = absent
    report["hash_mismatch"] = sorted(diff)
    report["extra_target_files"] = extra
    report["publisher_owned_excluded"] = sorted(
        set(dst) & PUBLISHER_OWNED_FILES)
    report["pass"] = (not missing and not absent and not diff and not extra)
    return report


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "verify-candidate":
        print(json.dumps(verify_candidate(), ensure_ascii=False, indent=2))
        return 0 if verify_candidate()["pass"] else 1
    if cmd == "sanitize":
        print(json.dumps(sanitize_scan(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "validate-release":
        rep = validate_release_tree(sys.argv[2])
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["pass"] else 1
    if cmd == "validate-tree":
        rep = validate_readmodel_tree(sys.argv[2])
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["pass"] else 1
    if cmd == "tree-equality":
        rep = tree_equality(sys.argv[2])
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["pass"] else 1
    if cmd == "verify-receipt":
        rep = verify_receipt(sys.argv[2])
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep["pass"] else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
