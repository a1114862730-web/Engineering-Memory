# EMH_SUBMISSION_PROTOCOL_V1

## 唯一内部入口

MCP `emh_submit_engineering_receipt` 与 CLI `emh submit-receipt --file <receipt.json>` 必须调用同一个 `ReceiptGateway.submit`。本轮不新增 REST 写面。

```text
ENGINEERING_FACT_RECEIPT_V1
  → deterministic contract validation
  → Project Registry / exactly-one ACTIVE Room
  → explicit receipt.project_id == room.project_id assertion
  → receipt digest / idempotent replay
  → baseline revision and machine Git evidence checks
  → existing WriteLoop.intake_agent_report
  → existing IngestionPipeline dry-run / prepare
  → READY_FOR_REVIEW
  → later explicit human digest-bound approve
```

Gateway 不直接调用 `JournalEngine.append_event`。事实类继续走路径 A `IngestionPipeline._commit`；RELATION 继续走路径 B `RelationWork._commit_record`。路径 B 有冻结引擎全量门和 Relation 专属 scope/stale/确认门；它不是无门 bypass。禁止路径 C。

## 返回合同

```yaml
transport_status: OK | RETRYABLE_ERROR
ingestion_status: ACCEPTED | REVIEW_REQUIRED | CONFLICT | REJECTED | null
reason_code: stable_machine_code
receipt_id: EFR-...
receipt_digest: sha256
project_id: project:...
room_resolved: ROOM-...
candidate_id: CAND-... | null
canonical_revision: journal:...
canonical_effect: NONE | NONE_PENDING_HUMAN_REVIEW | EXISTING_CANONICAL
idempotent_replay: true | false
```

`transport_status=RETRYABLE_ERROR` 时 ingestion 尚未形成终态，`ingestion_status=null`；工程任务本身不因此改判失败。格式、项目、baseline、Git 或 policy 问题属于 `transport_status=OK` 下的 ingestion 裁决。

## Handoff Snapshot

合法 Receipt 会生成 `EMH_HANDOFF_SNAPSHOT_V1` pointer-only 快照。它只含 receipt/candidate/canonical revision 与内容 JSON Pointer，不复制工程事实，不进入 Recall/FTS/Canonical，也不是第二 CURRENT 来源。可通过 scoped `emh_inspect(kind="handoff_snapshots")` 读取导航信息。

## Split-brain 兼容读取

旧 root `<canonical>/ingestion/receipts` 与 live root `<canonical>/ingestion/ingestion/receipts` 只做聚合读取和精确 hash replay 检查；live 同 ID 优先。禁止删除、迁移或重写历史运行数据。
