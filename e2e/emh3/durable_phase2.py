"""GOAL-EMH-3 durable E2E Phase B：全新进程跨进程重启验证（G1-G3）。

由 run_durable_e2e.py 以 subprocess 启动（真实新 python 进程，零内存态继承）：
  1. verify：journal chain 重放校验 + checkpoint 加载 + state/事件/实体摘要
  2. rebuild：SQLite / FTS / Read Model 从 durable journal 重建
  3. replay：载入 envelope 存档 -> approve 同 ingestion（跨进程 dedup，零新事件）
  4. source mutation：改写外部 source 为 version B -> evidence 仍 version A
     （exact bytes 与 hash 均不变）

用法：python durable_phase2.py <root> <readmodel_dir> <ingestion_id> <source_file>
输出：stdout 单行 canonical JSON（ok=true 才表示全部通过）。
"""
import hashlib
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from runtime.jcs import canonical_json  # noqa: E402

from ingestion.evidence_store import EvidenceStore  # noqa: E402
from tests.ingestion.da_restart_worker import (  # noqa: E402
    mode_rebuild, mode_replay, mode_verify)


def main(argv):
    if len(argv) != 5:
        raise SystemExit(
            "usage: durable_phase2.py <root> <readmodel_dir> <ingestion_id> <source_file>")
    root, readmodel_dir, ingestion_id, source_file = argv[1], argv[2], argv[3], argv[4]

    verify = mode_verify(root)
    rebuild = mode_rebuild(root, readmodel_dir)
    replay = mode_replay(root, ingestion_id)

    # ---- source mutation：外部 source 修改不影响 retained evidence ----
    store = EvidenceStore(root)
    entries = store.entries()
    content_hash = entries[0]["content_hash"] if entries else None
    if content_hash is None:
        raise SystemExit("evidence store 为空（Phase A 未留 evidence）")
    original = store.load(content_hash)
    src = Path(source_file)
    src.write_bytes(original + b"\n# source mutated to version B\n")
    mutated_hash = hashlib.sha256(src.read_bytes()).hexdigest()
    after = store.load(content_hash)
    mut_ok = (after == original and store.verify(content_hash)
              and mutated_hash != content_hash)

    result = {
        "verify": verify,
        "rebuild": rebuild,
        "replay": replay,
        "source_mutation": {
            "ok": mut_ok,
            "evidence_unchanged": after == original,
            "verify_ok": store.verify(content_hash),
            "content_hash": content_hash,
            "mutated_source_hash": mutated_hash,
        },
        "ok": bool(verify["ok"] and rebuild["ok"] and replay["ok"] and mut_ok),
    }
    print(canonical_json(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
