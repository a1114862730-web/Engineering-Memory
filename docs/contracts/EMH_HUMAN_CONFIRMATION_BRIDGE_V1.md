# EMH Human Confirmation Bridge V1

> 状态：`CONTRACT_COMPLETE / NOT_ENABLED_BY_DESIGN`

## 1. 文档定位

本文档固化 `GOAL-EMH-HUMAN-CONFIRMATION-BRIDGE-1` 的 Human Confirmation Bridge 合同边界。Bridge 的唯一职责，是把一个已确定、可回显、受 digest 绑定的 `PendingAction` 快照交给本地人类确认，再把该确认交回既有 EMH Approval Gate。

本文档是合同文档，不是实现，也不授予任何新权限。它不创建 Intent Runtime、intent resolver、intent engine、permission system、新 Review 系统、新 MCP tool、新 Canonical writer 或新 Canonical 写路径。

本文档中的 `MUST`、`MUST NOT`、`SHOULD` 分别表示必须、禁止和建议。除非另有说明，所有状态、结果和展示字段仅定义 Bridge 的合同语义，不修改现有 Candidate、Receipt、Review、Policy、WriteLoop 或 Canonical schema。

## 2. 不变量与信任原点（S1）

下列自然语言本身不是权限、不是批准，也不是 Canonical 写入授权：

- “继续”
- “同意”
- “可以”
- “执行”

聊天消息、语音转写、Agent 总结、最近任务和模型推测都不是有效确认来源。唯一有效的 Human Confirmation 签发点是：

```text
trust_origin = LOCAL_CONSOLE
```

有效确认必须由本地控制台中的人类显式作出，并在 `approved_by` 记录可审计、可归责的真实人类身份。共享名称、通用占位、Agent 身份或代理签名不得充当 `approved_by`。AI、Agent、MCP 调用方和 Web ChatGPT 均不得：

- 自行解释一句自然语言已经构成确认；
- 自生成、代签、重放或扩大 Human Confirmation；
- 从聊天上下文推导确认对象、digest 或授权级别；
- 自选 PendingAction 或把一个确认迁移到另一个对象；
- 绕过既有 policy、review、digest binding 或 Canonical transaction。

唯一合法信任链为：

```text
Human Intent
    ↓
PendingAction Snapshot
    ↓
Human Confirmation (LOCAL_CONSOLE)
    ↓
Existing EMH Approval Gate
```

Human Confirmation 只是送入既有 Gate 的受绑定输入；是否允许动作、是否执行既有写路径以及最终结果，仍由既有 Gate 裁决。确认成功本身不得被表述为 Candidate 已批准或 Canonical 已写入。

## 3. PendingAction 派生模型（S6）

### 3.1 定位

`PendingAction` 是从 `CandidateStore` 当前状态派生的确认快照，不是新的事实源、队列、权威存储或第二状态机。Bridge 不得独立制造 PendingAction，也不得用自己的状态覆盖 CandidateStore。

PendingAction 至少绑定：

```yaml
pending_action_id: <stable local identifier>
action_type: <existing EMH action represented by this snapshot>
target:
  candidate_id: <candidate identifier>
evidence_binding:
  candidate_digest: <exact digest>
  review_packet_digest: <exact digest>
required_authority: CONFIRM | APPROVE
status: WAITING_CONFIRMATION | CONFIRMED | CANCELLED | STALE
```

`pending_action_id` 只定位本次确认快照；它不替代 `candidate_id`，也不成为 Canonical identity。

### 3.2 状态与既有 Candidate 状态兼容

Bridge 的确认状态语义为：

- `WAITING_CONFIRMATION`：来源 Candidate 在确认时仍满足既有 Gate 的前置条件，且快照正在等待本地人类确认；
- `CONFIRMED`：本地人类已对该精确快照作出符合 `required_authority` 的确认；这不等于 `APPROVED`，也不证明 Canonical effect；
- `CANCELLED`：确认被人类取消，或流程被显式停止；不得复用；
- `STALE`：来源 Candidate、Review Packet 或 evidence binding 已变化，或既有 Gate 返回 stale/binding failure；这是终态，旧确认不得复用。

Bridge 必须与来源 Candidate 的既有状态 `READY_FOR_REVIEW`、`STALE`、`REJECTED` 兼容：

- 只有满足既有 review flow、处于 `READY_FOR_REVIEW` 的 Candidate 才可派生等待确认的 Candidate approval PendingAction；
- 来源 Candidate 变为 `STALE` 时，对应 PendingAction 必须成为 `STALE`，旧确认不得重放；
- 来源 Candidate 变为 `REJECTED` 时，对应 PendingAction 必须成为 `CANCELLED`，不得继续批准；
- Bridge 不得把 `WAITING_CONFIRMATION`、`CONFIRMED`、`CANCELLED` 或 Bridge 视图中的 `STALE` 写回为新的 Candidate 状态。

在每次 Preview、确认和交付 Existing EMH Approval Gate 前，Bridge 都必须从 `CandidateStore` 重读并校验来源状态和绑定值。缓存或会话中的旧快照不能替代该校验。

## 4. Digest Binding（S2）

Human Confirmation 确认的是一个确定版本快照，而不是聊天上下文、最近任务或模型推测。每个可确认快照必须包含：

```yaml
evidence_binding:
  candidate_digest: <exact candidate digest>
  review_packet_digest: <exact review packet digest>
```

确认绑定由 `target.candidate_id`、`candidate_digest` 和 `review_packet_digest` 共同确定。自然语言只表达用户意图，不提供、替换或修复 digest。两个 digest 必须来自 PendingAction 所绑定的既有 Candidate/Review 数据，并在确认前的 Preview 中原样回显，在交付既有 Approval Gate 时原样传入；Bridge 不得重算后静默替换、降级为单 digest 或忽略 target identity。

如果 Candidate、Review Packet 或任一 digest 已变化，原 PendingAction 必须 `STALE`，该次确认不可复用。既有 Gate 返回 `APPROVAL_STALE` 或其他 stale/binding failure 时，Bridge 必须如实 readback，将 PendingAction 置为终态 `STALE`，保持零 Canonical 写入，并要求基于新快照重新开始；不得吞掉或自动重试该失败。

## 5. 用户意图与 Authority 映射（S3）

V1 用户层动作词汇是闭集，仅定义 `CONTINUE`、`CONFIRM`、`APPROVE`、`STOP`：

| 用户意图 | 合同用途 | Authority 边界 |
| --- | --- | --- |
| `CONTINUE` | bootstrap、recall、context restore | 只读；不创建确认，不触发 approval 或 Canonical 写入 |
| `CONFIRM` | 确认当前明确点名且 `required_authority=CONFIRM` 的 PendingAction | 不是万能执行按钮；不得用于高影响动作，不得降低 digest binding |
| `APPROVE` | 对当前明确点名且 `required_authority=APPROVE` 的高影响 PendingAction 作出本地人类批准输入 | 例如 Candidate 的 digest-bound approval；仍必须通过既有 EMH Approval Gate |
| `STOP` | 停止当前流程并产生既有 Receipt 阻塞语义 | 必须使用 `outcome.result=BLOCKED`；不得继续交付确认或触发写入 |

Candidate digest-bound approval 属于高影响动作，只接受 `APPROVE`，且必须明确点名 PendingAction/target。`CONFIRM` 不得替代 `APPROVE`，模型也不得根据措辞热度、上下文或“用户大概同意”提升 Authority。

Bridge 对风险与 Authority 的判断必须直接复用既有 `_candidate_high_impact` 分类，不得创建第二套风险或权限分级。既有高影响判定包括 `DECISION` Candidate、`POLICY` Memory、`claim_domain=POLICY` 和 `AUTHORITATIVE_RULING`；命中任一既有高影响条件的 PendingAction 都必须 `required_authority=APPROVE`。

`STOP` 优先于任何肯定词或继续词。否定表达必须 fail-closed；例如“不同意”不得因包含“同意”而被识别为确认。语音转写也遵守相同规则，并必须经过 Preview/readback 后才能形成有效确认。

## 6. Review Receipt 边界（S4）

Bridge 不创建新的 Review 系统或安全层。Review 只来源于既有：

- Receipt Gateway；
- Candidate `prepare`；
- existing review flow。

`Review Receipt PASS` 只表示既有 Gateway/prepare/review flow 已产生可供人类查看的审查证据；它不是 Human Confirmation、不是 Candidate approval，也不是 Canonical authorization。Candidate 到达 `READY_FOR_REVIEW` 只是派生相应 PendingAction 的必要条件，不是充分授权。

Bridge 只把一次受绑定的 Human Confirmation 交给既有 approval 调用。既有 approve/ingestion/read-model 行为仍属于既有 pipeline 与 transaction 边界；本文档不拆分、复制或新增其中任何步骤。

## 7. 零、单个与多个 PendingAction 安全（S7）

PendingAction 查询必须限定在明确的 `project_id` 与当前 `LOCAL_CONSOLE` 人类确认会话中。不得跨项目、跨会话或跨确认人聚合后推测目标。

### 7.1 0 Pending

当作用域内没有可确认 PendingAction 时，即使输入“同意”“可以”“确认”或类似表达，也必须返回：

```text
NO_PENDING_CONFIRMATION
```

结果必须为零动作。禁止从最近任务、最近 Candidate、聊天内容、时间顺序或模型推测中猜测对象。

### 7.2 1 Pending

当作用域内恰有一个 PendingAction 时，可以进入确认流程，但仍必须：

1. 重读 CandidateStore 并校验状态与双 digest；
2. 回显 Confirmation Preview；
3. 要求人类使用满足 `required_authority` 的词汇确认明确 target；
4. 将确认交给 Existing EMH Approval Gate；
5. 回显 Gate 的真实结果。

只有一个 PendingAction 不构成隐式确认，也不允许省略 Preview、digest binding 或 Existing Gate。

### 7.3 多 Pending

当作用域内有多个 PendingAction，未明确点名唯一对象的确认输入必须返回：

```text
AMBIGUOUS_CONFIRMATION
```

Bridge 必须先回显候选列表，再由本地人类点名 `pending_action_id` 或其唯一 target，随后展示该对象的 Confirmation Preview，并重新取得确认。

禁止：

- 按最近时间自动选择；
- 按优先级自动选择；
- 按 ULID、digest、列表顺序或其他 tie-break 自动选择；
- 由 AI/Agent 自选或暗示默认对象；
- 把对一个对象的确认复用于另一个对象。

列表排序只能用于展示，永远不能形成选择。

## 8. Confirmation Preview 与 Readback

### 8.1 确认前 Preview

Human Confirmation 形成前，Bridge 必须以人类可读方式回显至少以下内容：

```yaml
confirmation_preview:
  pending_action_id: <id>
  target:
    candidate_id: <id>
  action_type: <existing action>
  evidence_binding:
    candidate_digest: <exact digest>
    review_packet_digest: <exact digest>
  risk: <existing EMH classification>
  required_authority: CONFIRM | APPROVE
  trust_origin_required: LOCAL_CONSOLE
```

Preview 是待确认快照的 readback，不是新的事实、Receipt 或授权记录。

### 8.2 确认后与 Gate 后 Readback

Bridge 必须分别如实回显：

- 是否由 `LOCAL_CONSOLE` 人类对该精确快照确认；
- `approved_by`、`pending_action_id`、target、action 与双 digest；
- PendingAction 当前状态；
- Existing EMH Approval Gate 的真实结果或稳定错误码；
- 已有流程报告的 Canonical effect；若没有机器证据，必须明确为 `NONE` 或 `EVIDENCE_GAP`，不得推断成功。

Readback 是既有结果的展示，不得把 `CONFIRMED` 伪装成 `APPROVED`，也不得从 UI/聊天显示推断 Canonical 已改变。

## 9. 端到端合同流程

```text
Existing Gateway / prepare / review flow
    ↓
CandidateStore: READY_FOR_REVIEW
    ↓ derive, never become a second fact source
PendingAction: WAITING_CONFIRMATION
    ↓ preview target + exact digests + required authority
LOCAL_CONSOLE human: CONFIRM or APPROVE
    ↓ revalidate CandidateStore and binding
PendingAction: CONFIRMED, CANCELLED, or STALE
    ↓ only when valid
Existing EMH Approval Gate
    ↓
Readback of actual Gate result and Canonical effect
```

任一对象不唯一、状态不兼容、digest 变化、Authority 不足、否定/停止、身份不可审计或 trust origin 不满足，都必须 fail-closed，且不得产生 Canonical 写入副作用。

## 10. Future Placeholders 与禁止的能力升级

以下名称只能作为未来占位：

- `EXECUTE_TASK`
- `AUTHORIZE_CLOSEOUT`

它们在 V1 中没有 action mapping、runtime handler、permission、authority、PendingAction 派生规则或执行能力。任何后续启用都需要独立设计、评审、任务授权与实现，不得从本文档推导。

本文档明确不改变：

- `console/**` 或任何 runtime；
- `schema/**`；
- MCP surface；
- UI；
- Candidate approval policy；
- Canonical writer、Journal、transaction 或 read model；
- Git closeout authority。

## 11. S1–S7 合同覆盖表

| Requirement | 正文位置 | 合同结论 |
| --- | --- | --- |
| S1 信任原点 | §2 | 唯一来源为 `LOCAL_CONSOLE` 人类确认；自然语言和 AI 均无授权力 |
| S2 Digest Binding | §4、§8 | target + `candidate_digest` + `review_packet_digest` 绑定确定快照；失效不可复用 |
| S3 Intent Authority Mapping | §5 | V1 仅 `CONTINUE`/`CONFIRM`/`APPROVE`/`STOP`，高影响动作必须 `APPROVE` |
| S4 Review Receipt 边界 | §6 | Review 复用 Gateway/prepare/existing flow，不新增 Review 系统 |
| S5 STOP 语义 | §5 | 使用既有 `outcome.result=BLOCKED`，不创建新阻断动作或结果 |
| S6 PendingAction 模型 | §3 | 派生自 CandidateStore，不是事实源；兼容 `READY_FOR_REVIEW`/`STALE`/`REJECTED` |
| S7 多 Pending 安全 | §7 | 0/1/多分支 fail-closed；多对象禁止自动选择 |

## 12. Stage-4 终态与职责闭环

### 12.1 必须由本地人类完成的动作

- 在明确的 `project_id` 与本地确认会话中点名唯一 PendingAction/target；
- 阅读 Confirmation Preview、target、action、`candidate_digest` 与 `review_packet_digest`；
- 对高影响动作给出明确 `APPROVE`，对普通确认给出合同允许的明确意图；
- 对歧义、多对象、否定或停止作出选择；AI、聊天上下文和系统默认值不得替代这些动作。

### 12.2 系统可自动完成的机械流程

- 从既有 CandidateStore 状态派生 PendingAction，不另建事实源；
- 检查 project/session/target 唯一性、Candidate 状态、Authority 与双 digest binding；
- 展示 Preview，并在取得合格人类输入后把原始绑定交给既有 Approval Gate；
- 如实回显 Gate 结果，将变化或失效对象标记为 `STALE`/`CANCELLED`，不自动重试或推断 Canonical effect。

### 12.3 当前启用条件与最终状态

合同层 S1–S7 已完整定义，达到 `CONTRACT_COMPLETE`。但当前仓库没有获授权的 Bridge runtime handler、UI、MCP action mapping 或独立 PendingAction 存储；Stage-4 又明确禁止扩展新能力，因此启用条件**未通过实现方式达成，也不在本阶段补实现**。

```yaml
HUMAN_CONFIRMATION_BRIDGE_V1:
  contract_status: COMPLETE
  boundary_review_ready: true
  runtime_implemented: false
  runtime_enabled: false
  execution_status: NOT_EXECUTED_BY_DESIGN
  candidate_processed: false
  canonical_effect: NONE
  unresolved_contract_work: false
```

`NOT_EXECUTED_BY_DESIGN` 是本历史工作流的明确终态，不是永久 PAUSED，也不是未来 runtime 授权。若未来需要启用，必须重新取得独立设计、评审和施工授权；本文档本身不创建下一 Goal 或路线。
