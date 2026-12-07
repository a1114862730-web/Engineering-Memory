"""Engineering Memory Console — Interaction Runtime V1（GOAL-EMH-9）。

职责边界（与 Canonical EMH 严格分离）：
- Interaction Runtime = Application Layer：project resolution / candidate intake /
  review packet orchestration / approval orchestration / recall / context pack /
  lineage queries / health / UI-API contracts。
- 绝不承担：Canonical truth authority、automatic supersession、automatic
  conflict winner（全部由冻结的 runtime/ + ingestion/ 决定）。
- Canonical Journal / Schema v0.1 / Room / Provenance / Temporal / Sensitivity /
  Approval binding 语义零修改。

Operational Store（candidate 队列等）明确 canonical:false、authority:none、
rebuildable_where_possible:true——禁止复制 canonical truth 作为第二事实源。
"""
