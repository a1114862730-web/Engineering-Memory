# EMH History Migration Intake Preflight V1

> 状态：正式设计合同；适用 Goal：`GOAL-EMH-HISTORY-MIGRATION-PILOT-PREFLIGHT-1`
> Stage-4 工作流终态：`CONTRACT_COMPLETE / TECHNICAL_CAPABILITY_READY / BOUNDED_ARCHIVE_COMPLETE / REMAINDER_NOT_EXECUTED_BY_DESIGN`

本合同只定义历史迁移试点第一次真实 Evidence intake 前必须满足的授权、来源身份、Conversation exact bytes 和责任分离规则。它不执行 Evidence Archive export，不提交 Receipt/Candidate，不创建 Memory，也不授权 Canonical 写入。

## 1. 状态语义

```text
DESIGN_COMPLETE
    ↓ authorization record is submitted for human ruling
AUTHORIZATION_REQUESTED
    ↓ explicit bounded human authority
AUTHORIZATION_APPROVED
    ↓ approved scope and immutable identities validate
INTAKE_ALLOWED
    ↓ bounded Evidence Archive export completes
INTAKE_COMPLETE
    ↓ independent evidence review completes
REVIEW_COMPLETE
    ↓ digest-bound human approval makes the package eligible
CANONICAL_ELIGIBLE
```

这七个值是唯一 workflow state。`PASS` 只能表示 review result，`APPROVED` 只能表示 human authority，`READY` 只能表示 technical capability；三者不得作为 workflow state 或互相替代。每次 intake 都必须有独立、显式、可审计的授权记录。

固定边界：

- Design ≠ Authorization。
- Review ≠ Approval。
- Export ≠ Canonical。
- Authorization 只覆盖其 `stop_at` 之前的动作，不能向后推导 Candidate、Canonical 或 Git closeout 权限。

## 2. Intake Authorization Contract

历史材料进入 Evidence Archive 前必须存在以下完整记录：

```yaml
INTAKE_AUTHORIZATION:
  workflow_state: AUTHORIZATION_REQUESTED
  goal_id: GOAL-...
  project_id: project:...
  history_window:
    start: 2026-01-01T00:00:00+08:00
    end: 2026-01-31T23:59:59+08:00
    timezone: Asia/Shanghai
  material_scope:
    manifest_ref: ...
    material_ids: []
  allowed_sources: []
  stop_at: EVIDENCE_ARCHIVE_ONLY
  prohibited_effects:
    - EVIDENCE_INTAKE_BEYOND_SCOPE
    - RECEIPT_SUBMIT
    - ROOM_CREATE
    - CANDIDATE_SUBMIT
    - CANDIDATE_APPROVAL
    - MEMORY_WRITE
    - CANONICAL_WRITE
  review_owner:
    actor: ...
    role: evidence_review
  approval_owner:
    actor: USER
    role: human_authority
```

校验规则：

1. 所有字段必填；`history_window` 必须 bounded，`material_ids` 必须逐项列举。
2. `goal_id` 是执行 intake 的 Goal，不得用设计 Goal、Review 结论或旧授权替代。
3. `allowed_sources` 是 allowlist；未列来源、相邻会话、整个账号、ChatGPT Memory 或无界目录均拒绝。
4. `stop_at` 必须是显式效果边界。试点首次 intake 应固定为 `EVIDENCE_ARCHIVE_ONLY`。
5. 授权记录或其绑定 manifest 发生任何变化，原授权失效，必须重新取得用户授权。
6. 缺失、过期、范围不一致或 owner 未分配时返回 `INTAKE_NOT_AUTHORIZED`，不得降级为警告。
7. 授权材料范围不产生写入权限；`material_scope` 中出现的材料或 Evidence ID 不能移除任何 `prohibited_effects`。

## 3. Source Identity Binding Contract

每个 material 在 intake 前必须绑定：

```yaml
SOURCE_IDENTITY:
  source_ref: content-ref:sha256:... | git-object://<commit>/<path> | ...
  source_type: WORKTREE_FILE | GIT_OBJECT | CHAT_RECORD | ...
  immutable_hash: sha256:<64 lowercase hex>
  hash_basis: GIT_OBJECT_BYTES | WORKTREE_BYTES | SANITIZED_EXPORT_BYTES
  captured_at: 2026-01-01T00:00:00+08:00
  source_revision: ...
  locator:
    path: ...
    start_line: 1
    end_line: 1
  evidence_extent: FULL_DOCUMENT | WINDOW
```

文件路径不能作为唯一身份。最低绑定为“机械 locator + evidence extent + hash basis + exact accepted bytes SHA-256 + captured_at + source_ref/source_revision”。核心 Evidence locator 必须包含 `path`、`start_line`、`end_line`，并在 locator 同级声明 `evidence_extent`；Markdown anchor 只能作为辅助显示字段，不得作为唯一机械定位。对 Git 来源，可变 branch/ref 必须先解析到 commit/blob；对未跟踪文件，使用 `content-ref:sha256:<digest>` 绑定当前内容快照，并明确它不是 Git-tracked fact。

`evidence_extent` 只允许：

- `FULL_DOCUMENT`：`locator.start_line` 到 `locator.end_line` 覆盖完整 source；
- `WINDOW`：locator 只覆盖用于 Claim/WHY 的证据片段。即使 extent 为 `WINDOW`，`immutable_hash` 仍绑定完整 source exact bytes，不得改为只哈希窗口 bytes。

例如：

```yaml
source_identity:
  source_ref: git-object://<commit>/docs/example.md
  source_type: GIT_OBJECT
  immutable_hash: sha256:<full-source-bytes-digest>
  hash_basis: GIT_OBJECT_BYTES
  locator:
    path: git-object://<commit>/docs/example.md
    start_line: 7
    end_line: 19
  evidence_extent: WINDOW
```

`source_type` 只描述来源，`evidence_role` 只描述用途。Git exact object 来源统一声明 `source_type: GIT_OBJECT`；历史用途在 Evidence binding 中声明 `evidence_role: historical_revision_evidence`。禁止使用 `GIT_HISTORICAL_OBJECT` 作为 source type 或 material class，也不得用 source type 暗示 current/historical/rationale 角色。

`immutable_hash` 的基准固定如下：

- Git source：从已解析的 commit/path 读取 **Git object bytes**，以 SHA-256 计算并声明 `hash_basis: GIT_OBJECT_BYTES`。禁止把 checkout/worktree file bytes 的 SHA-256 当作 Git identity；该规则隔离 `core.autocrlf`、checkout filter 与工作树换行转换。
- Worktree source：对 capture 时的 **current bytes** 计算 SHA-256，声明 `hash_basis: WORKTREE_BYTES`，并携带 `git_fact_declaration: NON_GIT_FACT`。路径相同不能把它升级为 Git fact。
- Conversation：只对 sanitization 完成后的 **sanitized exact export bytes** 计算 SHA-256，并声明 `hash_basis: SANITIZED_EXPORT_BYTES`。原始窗口、摘要或未经绑定的导出均不是该 identity。

身份绑定遵守：

- immutable identity：相同 digest 才是相同内容；路径相同但 digest 改变即为新 material revision；
- no overwrite：新 revision 追加新记录，旧 identity 与 review 结论保留；
- provenance：Claim 必须可回到 material identity 和 exact locator；
- review：来源 identity 通过机械校验不等于 Claim 已获语义认可；
- fail closed：hash、时间、revision、locator 或 `evidence_extent` 任一缺失时不得 intake。

Git SHA-1 object identity 可作为额外 revision 证据，但不能替代本合同要求的 accepted bytes SHA-256。

## 4. Conversation Exact Bytes Intake Rule

交班卡与 Conversation Evidence 是不同对象：

| 对象 | 层级 | 可保存内容 | 禁止替代 |
|---|---|---|---|
| Handoff Snapshot / 交班卡 | L2 `NAVIGATION_ONLY` | 当前状态、Goal、下一步、指针 | 不能替代 L1 原始证据 |
| Conversation Evidence / `CHAT_RECORD` | L1 Evidence | sanitized exact bytes、SHA-256、source metadata、bounded window | 不能由摘要、转述或任务卡 locator 替代 |

Conversation intake 必须形成：

```yaml
CHAT_RECORD:
  material_id: MAT-...
  bounded_window:
    start: ...
    end: ...
    timezone: ...
  sanitization:
    status: PASS
    secret_material_collected: false
  exact_bytes:
    encoding: UTF-8
    byte_length: 0
    immutable_hash: sha256:...
    hash_basis: SANITIZED_EXPORT_BYTES
    archive_locator: ...
  source_metadata:
    source_ref: ...
    source_type: CHAT_RECORD
    source_revision: ...
    captured_at: ...
    locator:
      path: ...
      start_line: 1
      end_line: 1
    evidence_extent: FULL_DOCUMENT | WINDOW
```

流水线顺序固定为 `Chat Window → Sanitized Export → CHAT_RECORD → Evidence`。在 sanitized export、exact bytes、SHA-256 或 source metadata 缺失时返回 `TASK_CARD_EXACT_BYTES_MISSING`（若材料是任务卡）或 `CONVERSATION_EXACT_BYTES_MISSING`；不得把 Handoff、Chat summary、Agent self-report 或 `conversation://...` locator 单独当作 L1 Evidence。

授权任务卡可作为权限边界，但除非它另行完成上述 `CHAT_RECORD` intake，否则不得同时充当 Claim Evidence。

## 5. Review / Approval Ownership Separation

```yaml
review_owner:
  actor: DeepSeek
  role: evidence_review
approval_owner:
  actor: USER
  role: human_authority
orchestration_owner:
  actor: ChatGPT
  role: orchestration
```

- Reviewer 检查 locator/hash、WHY、冲突、失败路线、authority 和 gap；只能返回 review disposition。
- Orchestrator 组织流程、呈现证据和请求裁决；不能把自己的编排结论变成批准。
- Approval Owner 对绑定的最终 digest 作人类裁定；材料或 digest 改变后必须重新 review/approve。
- AI Review ≠ AI Approval。任何 AI reviewer 或 orchestrator 都不得填充 `human_authority`。

## 6. Genesis 一次复杂，Routine 固定

Genesis 可以为第一次历史恢复执行复杂的材料盘点、identity 绑定和 Claim red-team，但只允许一次性、显式授权、bounded pilot。后续 Quant、AI-GATE 或其他项目不得复制人工考古流程；Routine 固定复用：

```text
Migration Manifest
    +
Routine Capture Pipeline
```

项目只填写 Manifest 与 Authorization 的范围字段；不得新增第二套 archive、review、approval 或 Canonical writer。

## 7. Preflight 完成判定

只有以下四项合同级 review result 同时为 `PASS`，才可报告 `technical_capability: READY`；workflow state 仍必须独立报告：

1. `intake_authorization_contract: PASS`；
2. `source_identity_contract: PASS`；
3. `conversation_exact_bytes_rule: PASS`；
4. `review_approval_ownership: PASS`。

即使四项 review result 为 `PASS` 且 technical capability 为 `READY`，**在任何尚未取得显式人类授权的请求中**，workflow state 仍为 `AUTHORIZATION_REQUESTED`，该请求的效果固定为：

```yaml
evidence_intake_allowed: false
evidence_archive_exported: false
candidate_created: false
canonical_write: false
```

本历史试点曾在独立用户授权下完成 `MAT-011-SANITIZED / EV-012-SANITIZED` 的单材料 Evidence Archive intake；该授权已经消费并停止在 Archive，没有 Receipt、Candidate 或 Canonical effect。其余 full-pilot scope 在 Stage-4 关闭为 `NOT_EXECUTED_BY_DESIGN`，因此没有当前待办授权人、没有进行中的 intake，也没有下一执行步骤。若未来重新打开剩余 scope，必须从新的、独立且显式的用户授权开始；DeepSeek 只读复核、ChatGPT 裁决、本合同或本次 closeout 都不能替代该授权。

```yaml
PREFLIGHT_WORKSTREAM_CLOSEOUT:
  contract_status: COMPLETE
  technical_capability: READY
  authorization_request_active: false
  authorization_request_disposition: CLOSED_WITHOUT_GRANT
  bounded_archive_intake:
    status: COMPLETE
    scope: MAT-011-SANITIZED / EV-012-SANITIZED ONLY
    ingestion_id: ING-01M0KX4081MRNMKD4M93B7BZ7E
  remaining_scope_execution: NOT_EXECUTED_BY_DESIGN
  evidence_intake_allowed: false
  evidence_archive_exported: true
  candidate_created: false
  canonical_write: false
  unresolved_workstream: false
```
