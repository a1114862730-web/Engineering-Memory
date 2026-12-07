"""派生 Read Model 制品的**内容级**验证（RC-26 / RC-25）。

背景（独立复核已证实）：`readmodel_health()` 过去只看 manifest.json 与
catalog.json 是否存在、`build_status` 是否自报 READY、revision 是否相等。
删掉其余文件、只留两份最小 JSON，制品仍被判为 READY 且被视为"当前"。

本模块把"就绪"从**自报**变为**可机械验证**的三个维度，分别给出结论，不用一个
`verified` 混盖：

  existence        : manifest 声明的每个文件都在
  content          : 每个文件的 SHA-256 与 manifest 声明一致（截断/改写在此暴露）
  manifest_binding : manifest 自身的 output_digest == JCS({"files": files})

⚠️ 关于"空文件"：**零字节本身不是缺陷**。synthetic／空世界的
`catalog/knowledge-map.jsonl` 合法地是 0 字节；而"截断"会表现为**哈希不符**，
已被 content 维度抓住。因此零字节只作为**信息项** `empty_files` 报告，
不参与判定。早期版本把它当阻断项，实测会误拒产品自己生成的合法制品
（`test_setup_phase3` 的 state genesis），属**假阳性**，已修正。

只读、有界：不写任何东西，不触发 rebuild，不做隐式修复。

IR-C1-F03（Correction #2）：上面三个维度**全部只对"清单自己列出的文件"成立**，
因此"删除文件 + 把清单缩小到只剩两个 JSON + 按同一 JCS 算法重算 output_digest"
就能重新变绿——文件与自声明清单一致，不等于清单包含产品所需的全部载体。

本模块因此再补两个**不依赖清单自报**的维度：

  required_carriers : 制品合同与消费方实际读取的**载体**必须存在。
     这份清单不是"固定文件数"，而是从既有约定推导出来的最小结构：
     `ReadModelBuilder._validate_files()` 要求 README（含 EMH_FRONTDOOR_V1 锚点）
     与四个 catalog 载体，`_frontdoor_readme()` 又把这些载体写成消费入口。
     载体存在但内容不合约定（例如 README 丢了锚点）同样证明不了可用性。
  pointer_binding   : `catalog/room-registry.json` 与 `catalog/catalog.json` 里
     **每一条 detail_pointer / summary_pointer / entity_summaries.detail_pointer**
     都必须落在清单声明的文件集合内。指针不可解析 = 消费方按目录进入时会撞空。
  declared_inventory: 制品目录里**实际存在**的文件必须都在清单里。清单是
     "制品里有什么"的机械声明，不是"我验了几个文件"。
"""
import json
from pathlib import Path

from runtime.jcs import jcs_sha256_hex

MANIFEST_NAME = "manifest.json"

#: 消费方读取制品时依赖的根载体（由 `ReadModelBuilder._validate_files()` 的既有
#: 契约与 `_frontdoor_readme()` 写明的入口顺序推导，不是按某次构建的文件数硬编码）。
FRONTDOOR_MARKER = "EMH_FRONTDOOR_V1"
REQUIRED_ROOT_CARRIERS = (
    "README.md",
    "catalog/catalog.json",
    "catalog/room-registry.json",
    "catalog/knowledge-map.jsonl",
    "catalog/lineage-index.md",
)
#: 声明了指针、因此其载体必须可解析的两份 catalog 文件。
POINTER_CATALOGS = ("catalog/room-registry.json", "catalog/catalog.json")

STATUS_OK = "OK"
STATUS_MISSING = "MISSING"
STATUS_CORRUPT = "CORRUPT"
STATUS_INCOMPLETE = "INCOMPLETE"
STATUS_CONTENT_MISMATCH = "CONTENT_MISMATCH"
STATUS_UNBOUND = "MANIFEST_UNBOUND"
#: 清单自洽但缺少合同要求的载体/指针/锚点：制品不可用，且**不是**"少列了几个文件"。
STATUS_STRUCTURE_MISMATCH = "STRUCTURE_MISMATCH"


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pointer_entries(document, key):
    """收集一份 catalog 文档里指出的所有相对路径（含 entity_summaries）。"""
    found = []
    if not isinstance(document, dict):
        return found
    for room in document.get("rooms") or []:
        if not isinstance(room, dict):
            continue
        for field in ("detail_pointer", "summary_pointer"):
            value = room.get(field)
            if isinstance(value, str) and value:
                found.append((field, value))
        for summary in room.get("entity_summaries") or []:
            if not isinstance(summary, dict):
                continue
            value = summary.get("detail_pointer")
            if isinstance(value, str) and value:
                found.append(("entity_summaries.detail_pointer", value))
        shard_indexes = room.get("shard_indexes")
        if isinstance(shard_indexes, dict):
            for etype, idx_ptr in sorted(shard_indexes.items()):
                if isinstance(idx_ptr, str) and idx_ptr:
                    found.append((f"shard_indexes.{etype}", idx_ptr))
    return found


def _v2_shard_problems(root, files, document):
    """Verify every v0.2 shard index resolves to declared shards with exact SHA-256."""
    problems = []
    if not isinstance(document, dict):
        return problems
    for room in document.get("rooms") or []:
        if not isinstance(room, dict):
            continue
        shard_indexes = room.get("shard_indexes")
        if not isinstance(shard_indexes, dict):
            continue
        for etype, idx_ptr in sorted(shard_indexes.items()):
            if not isinstance(idx_ptr, str) or idx_ptr not in files:
                continue  # Already reported as POINTER_UNRESOLVABLE
            idx_path = root / idx_ptr
            if not idx_path.is_file():
                continue
            try:
                idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                problems.append({
                    "kind": "SHARD_INDEX_UNPARSEABLE",
                    "paths": [idx_ptr],
                })
                continue
            shards = idx_doc.get("shards") if isinstance(idx_doc, dict) else None
            if not isinstance(shards, list):
                problems.append({
                    "kind": "SHARD_INDEX_INVALID",
                    "paths": [idx_ptr],
                })
                continue
            bad = []
            for sh in shards:
                if not isinstance(sh, dict):
                    bad.append("invalid_entry")
                    continue
                sp = sh.get("path")
                shash = sh.get("sha256")
                if not isinstance(sp, str) or sp not in files or files.get(sp) != shash:
                    bad.append(str(sp))
            if bad:
                problems.append({
                    "kind": "SHARD_POINTER_OR_HASH_MISMATCH",
                    "paths": [idx_ptr],
                    "pointers": sorted(bad)[:20],
                })
    return problems


def _structure_problems(root, files):
    """合同级结构证明：必需载体存在 + 路径指针可解析 + README 锚点在场。

    只使用**制品自身**的机械事实（清单声明的文件集合 + 制品内的 catalog 文档），
    不依赖任何自报状态字段，也不需要外部签名。
    """
    problems = []
    missing_carriers = [rel for rel in REQUIRED_ROOT_CARRIERS if rel not in files]
    if missing_carriers:
        problems.append({
            "kind": "MISSING_REQUIRED_CARRIER",
            "paths": sorted(missing_carriers),
        })

    readme = root / "README.md"
    if readme.is_file():
        # 消费入口锚点是合同的机械部分：README 在、但没有锚点，就等于前端入口
        # 已经不可用，不能因为"文件存在且哈希相符"判 READY。
        try:
            if FRONTDOOR_MARKER not in readme.read_text(encoding="utf-8"):
                problems.append({
                    "kind": "FRONTDOOR_MARKER_ABSENT",
                    "paths": ["README.md"],
                })
        except (OSError, UnicodeDecodeError):
            problems.append({"kind": "FRONTDOOR_UNREADABLE", "paths": ["README.md"]})

    for rel in POINTER_CATALOGS:
        target = root / rel
        if not target.is_file():
            continue  # 缺失已由 required_carriers 报出，不重复计数
        try:
            document = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            problems.append({"kind": "POINTER_CATALOG_UNPARSEABLE", "paths": [rel]})
            continue
        unresolved = []
        for field, pointer in _pointer_entries(document, rel):
            declared = pointer if pointer in files else any(
                declared_path.startswith(pointer)
                for declared_path in files)
            if not declared or not (root / pointer).exists():
                unresolved.append("%s=%s" % (field, pointer))
        if unresolved:
            problems.append({
                "kind": "POINTER_UNRESOLVABLE",
                "paths": [rel],
                "pointers": sorted(unresolved)[:20],
            })
        if rel == "catalog/catalog.json" and document.get("readmodel_schema_version") == "0.2":
            problems.extend(_v2_shard_problems(root, files, document))
    return problems


def verify_readmodel_artifact(rm_dir):
    """校验 rm_dir 下的派生制品；返回结构化报告，不含实体内容。"""
    root = Path(rm_dir)
    report = {
        "verified_by": "READMODEL_ARTIFACT_VERIFICATION_V1",
        "path": str(root),
        "status": None,
        "existence": {"ok": False, "missing": []},
        "completeness": {"ok": False, "empty_or_truncated": []},
        "content": {"ok": False, "mismatched": [], "verified_files": 0},
        "manifest_binding": {"ok": False, "reason": None},
        "structure": {"ok": False, "problems": []},
        "inventory": {"ok": False, "undeclared": []},
        "declared_file_count": None,
        "observed_file_count": 0,
        "empty_files": [],
    }
    if not root.exists():
        report["status"] = STATUS_MISSING
        report["existence"]["missing"] = [MANIFEST_NAME]
        return report

    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        report["status"] = STATUS_MISSING
        report["existence"]["missing"] = [MANIFEST_NAME]
        return report
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        report["status"] = STATUS_CORRUPT
        report["manifest_binding"]["reason"] = "MANIFEST_UNPARSEABLE"
        return report
    if not isinstance(manifest, dict):
        report["status"] = STATUS_CORRUPT
        report["manifest_binding"]["reason"] = "MANIFEST_NOT_OBJECT"
        return report

    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        # 没有文件清单就无法证明完整性——不得当成 READY。
        report["status"] = STATUS_INCOMPLETE
        report["manifest_binding"]["reason"] = "MANIFEST_HAS_NO_FILE_INVENTORY"
        return report
    report["declared_file_count"] = manifest.get("file_count")

    # ---- existence + completeness + content -------------------------------
    missing, empty, mismatched = [], [], []
    verified = 0
    for rel, expected_hash in sorted(files.items()):
        target = root / rel
        if not target.is_file():
            missing.append(rel)
            continue
        size = target.stat().st_size
        if size == 0:
            # 信息项，不阻断：空文件若哈希相符就是合法的（例如空世界的知识图）。
            empty.append(rel)
        actual = _sha256_file(target)
        if expected_hash != actual:
            mismatched.append({"path": rel, "declared": str(expected_hash)[:16],
                               "actual": actual[:16], "bytes": size})
        else:
            verified += 1

    report["existence"]["missing"] = missing
    report["existence"]["ok"] = not missing
    report["empty_files"] = empty
    report["empty_files_note"] = ("informational only: a zero-byte file with a matching "
                                  "declared hash is legitimate; truncation shows up as a "
                                  "hash mismatch in content.mismatched")
    report["content"]["mismatched"] = mismatched
    report["content"]["verified_files"] = verified
    report["content"]["ok"] = not mismatched and not missing

    observed = sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
    report["observed_file_count"] = len(observed)

    # ---- 制品里实际存在的文件必须都在清单里 --------------------------------
    # manifest.json 自身是制品元数据，不是它的内容载体。
    undeclared = [rel for rel in observed
                  if rel != MANIFEST_NAME and rel not in files]
    report["inventory"]["undeclared"] = undeclared
    report["inventory"]["ok"] = not undeclared

    # ---- manifest self-binding --------------------------------------------
    declared_digest = manifest.get("output_digest")
    if not isinstance(declared_digest, str) or not declared_digest:
        report["manifest_binding"]["reason"] = "MANIFEST_DECLARES_NO_OUTPUT_DIGEST"
    else:
        recomputed = jcs_sha256_hex({"files": files})
        if recomputed != declared_digest:
            report["manifest_binding"]["reason"] = "OUTPUT_DIGEST_MISMATCH"
        else:
            report["manifest_binding"]["ok"] = True
            report["manifest_binding"]["reason"] = "OK"

    # ---- 合同级结构（不依赖清单自报）---------------------------------------
    structure_problems = _structure_problems(root, files)
    report["structure"]["problems"] = structure_problems
    report["structure"]["ok"] = not structure_problems

    # ---- overall -----------------------------------------------------------
    if missing:
        report["status"] = STATUS_MISSING
    elif mismatched:
        report["status"] = STATUS_CONTENT_MISMATCH
    elif not report["manifest_binding"]["ok"]:
        report["status"] = STATUS_UNBOUND
    elif not report["structure"]["ok"] or not report["inventory"]["ok"]:
        report["status"] = STATUS_STRUCTURE_MISMATCH
    else:
        report["status"] = STATUS_OK
    return report
