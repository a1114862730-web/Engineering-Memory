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
"""
import json
from pathlib import Path

from runtime.jcs import jcs_sha256_hex

MANIFEST_NAME = "manifest.json"

STATUS_OK = "OK"
STATUS_MISSING = "MISSING"
STATUS_CORRUPT = "CORRUPT"
STATUS_INCOMPLETE = "INCOMPLETE"
STATUS_CONTENT_MISMATCH = "CONTENT_MISMATCH"
STATUS_UNBOUND = "MANIFEST_UNBOUND"


def _sha256_file(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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
    report["observed_file_count"] = sum(1 for p in root.rglob("*") if p.is_file())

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

    # ---- overall -----------------------------------------------------------
    if missing:
        report["status"] = STATUS_MISSING
    elif mismatched:
        report["status"] = STATUS_CONTENT_MISMATCH
    elif not report["manifest_binding"]["ok"]:
        report["status"] = STATUS_UNBOUND
    else:
        report["status"] = STATUS_OK
    return report
