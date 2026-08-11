"""GOAL-EMH-6 §20：Fresh Consumer Local Read（独立 reader 进程）。

只根据 local Read Model Front Door（readmodel-candidate 目录文件）回答：
  1. Quant Room 有哪些 ingestion observations？
  2. 各自来自什么 source revision？
  3. 哪个是 Runtime point-in-time observation？
  4. 是否存在 automatic supersession？

零状态继承：不 import ingestion/runtime 库，纯文件 JSON 读取（front door）。
stdout 最后一行 = canonical JSON 报告。

用法：python e2e/emh6/consumer_read.py <readmodel-dir> [quant-room-id]
"""
import json
import sys
from pathlib import Path

RM_DIR = Path(sys.argv[1]) if len(sys.argv) > 1 else \
    Path(__file__).resolve().parents[2] / "canonical-main" / "readmodel-candidate"
QUANT_ROOM = sys.argv[2] if len(sys.argv) > 2 else "ROOM-01KZQ41SFZPBCFY1H4Z2EP5MYM"


def load_json(rel):
    p = RM_DIR / rel
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def main():
    # ---- Front Door：registry + catalog ----
    registry = load_json("catalog/room-registry.json")
    catalog = load_json("catalog/catalog.json")
    if registry is None or catalog is None:
        raise SystemExit("front door 缺失: catalog/room-registry.json 或 catalog.json")

    qr = next((r for r in registry["rooms"] if r["room_id"] == QUANT_ROOM), None)
    if qr is None:
        raise SystemExit("front door 中找不到 quant room: %s" % QUANT_ROOM)
    qc = next((r for r in catalog["rooms"] if r["room_id"] == QUANT_ROOM), None)
    detail_pointer = qc["detail_pointer"] if qc else qr.get("detail_pointer")

    # ---- Detail：memories + provenance ----
    mem_file = load_json(detail_pointer + "memories.json")
    prov_file = load_json(detail_pointer + "provenance.json")
    rel_file = load_json(detail_pointer + "relations.json")
    if mem_file is None or prov_file is None:
        raise SystemExit("quant room detail 缺失: %s" % detail_pointer)

    observations = []
    for entry in sorted(prov_file["entries"], key=lambda e: e["fields"]["captured_at"]):
        f = entry["fields"]
        refs = entry.get("derived", {}).get("referenced_by", [])
        observations.append({
            "provenance_id": f["provenance_id"],
            "source_type": f["source_type"],
            "source_ref": f["source_ref"],
            "source_revision": f.get("source_revision"),
            "captured_at": f.get("captured_at"),
            "verification_status": f.get("verification_status"),
            "authority_level": f.get("authority_level"),
            "referenced_by": refs,
            "supersedes": entry.get("derived", {}).get("supersedes", []),
            "superseded_by": entry.get("derived", {}).get("superseded_by", []),
        })

    memory_count = len(mem_file["entries"])
    runtime_obs = [o for o in observations if o["source_type"] == "RUNTIME_RECEIPT"]
    git_obs = [o for o in observations if o["source_type"] in ("GIT_FILE", "GIT_COMMIT")]

    # automatic supersession 判定：provenance 无 supersedes/superseded_by，
    # detail 无 relations.json，catalog 无 RELATION 实体
    any_supersede = any(o["supersedes"] or o["superseded_by"] for o in observations)
    catalog_types = sorted({s.get("entity_type") for s in qc.get("entity_summaries", [])})
    has_relation_entity = "RELATION" in catalog_types
    automatic_supersession = {
        "present": any_supersede,
        "provenance_supersede_fields": [o for o in observations
                                        if o["supersedes"] or o["superseded_by"]],
        "relations_file_present": rel_file is not None,
        "catalog_relation_entities": has_relation_entity,
        "conclusion": not (any_supersede or rel_file is not None or has_relation_entity),
    }

    report = {
        "consumer": "GOAL-EMH-6-fresh-consumer-local-read",
        "readmodel_frontdoor": str(RM_DIR),
        "quant_room": {
            "room_id": qr["room_id"], "status": qr["status"],
            "detail_pointer": detail_pointer,
            "detail_in_default_scope": qr["detail_in_default_scope"],
            "publish_status": qr["publish_status"],
        },
        "answers": {
            "q1_observations": {
                "count": len(observations),
                "list": [{"provenance_id": o["provenance_id"],
                          "source_type": o["source_type"],
                          "captured_at": o["captured_at"],
                          "memory_refs": o["referenced_by"]} for o in observations],
            },
            "q2_source_revisions": {
                "count": len(git_obs),
                "git_revisions": sorted({o["source_revision"] for o in git_obs}),
                "per_observation": [{"provenance_id": o["provenance_id"],
                                     "source_revision": o["source_revision"]}
                                    for o in observations],
            },
            "q3_runtime_point_in_time": {
                "count": len(runtime_obs),
                "observations": [{"provenance_id": o["provenance_id"],
                                  "source_ref": o["source_ref"],
                                  "captured_at": o["captured_at"]}
                                 for o in runtime_obs],
            },
            "q4_automatic_supersession": automatic_supersession,
        },
        "memory_count_in_room": memory_count,
        "memory_entries_preserved": [e["entity_id"] for e in mem_file["entries"]],
    }
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
