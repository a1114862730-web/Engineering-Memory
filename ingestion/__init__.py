"""GOAL-EMH-3 Controlled Real Ingestion Pipeline v0.1。

权威边界（与 frozen runtime 同构）：
  Source Evidence          = external operational truth（非 canonical）
  Ingestion Envelope       = 摄入请求载体（immutable source identity）
  Candidate Entities       = CANDIDATE_ONLY（绝不直接 append）
  Journal Accepted Event   = 唯一 canonical truth

本包不修改 runtime/（Journal / Checkpoint / Schema Gate / SQLite Projection /
FTS5 / Read Model Builder 全部冻结）；只在其上叠加受控摄取层。
"""
