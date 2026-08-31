# EMH Routine Capture Pipeline V1.1

> Goal: `GOAL-EMH-ROUTINE-CAPTURE-PIPELINE-V1-CONSOLIDATION-1`
> Contract Version: `V1.1`
> Status: `DESIGN CONTRACT`
> Scope: 未来项目接入 EMH 的标准工程知识捕获入口
> Effect: 只定义流程合同；不执行迁移，不创建 Room、Receipt、Candidate 或 Memory，不写 Canonical

本文将 EMH 第一次自注册与历史迁移试点所形成的经验固化为可复用合同。它不创建新的 Canonical 实体、Schema、Runtime 或发布路径；实际摄入、review、approve、Canonical commit 与 read-model publish 必须复用既有受控能力和独立授权。

本合同与以下既有合同共同生效：

- [`CANONICAL_MEMORY_CONTRACT_V0_1.md`](CANONICAL_MEMORY_CONTRACT_V0_1.md)：Canonical、authority、provenance、Relation、Journal 与 Read Model 的正式语义；
- [`EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md`](EMH_CONVERSATION_EXTRACTION_PROTOCOL_V1.md)：Conversation 的 bounded、sanitized、exact-bytes 与 locator 边界；
- [`EMH_EVIDENCE_SET_V1.md`](contracts/EMH_EVIDENCE_SET_V1.md)：复用唯一 EvidenceStore 的 binary-safe 单对象 intake 与 manifest-only 多对象映射；不复制 member bytes，也不产生 Receipt、Candidate 或 Canonical effect；
- [`ENGINEERING_FACT_RECEIPT_V1.md`](contracts/ENGINEERING_FACT_RECEIPT_V1.md) 与 [`EMH_SUBMISSION_PROTOCOL_V1.md`](contracts/EMH_SUBMISSION_PROTOCOL_V1.md)：正常 Receipt-first 提交合同；
- [`POST_HOC_MEMORY_MAINLINE_V1.md`](POST_HOC_MEMORY_MAINLINE_V1.md)：仅作为 legacy import、recovery 与 unstructured fallback；`POST_HOC_MEMORY_MAINLINE` 不是 Routine Primary Pipeline。

若本文与 Canonical 合同冲突，以 Canonical 合同为准。本文不是 Canonical 写入授权源，也不是第二条 publisher。

## 1. 固定 Pipeline

所有模式共享同一条单向流水线：

```text
Input Material
    ↓
Sanitize
    ↓
Evidence Package
    ↓
Claim Extraction
    ↓
ENGINEERING_FACT_RECEIPT
    ↓
Receipt Gateway
    ↓
Candidate
    ↓
Review Packet
    ↓
Human Approval
    ↓
Canonical
    ↓
Read Model Publish
```

不存在从 Input Material、Evidence Package、摘要、Handoff、Receipt、Candidate 或 Review Packet 直接跳到 Canonical 或取得 current-answer qualification 的捷径。尤其是，Evidence Package 只能进入 Claim Extraction，不能直接进入 Canonical。

| 阶段 | 输入 | 必须产物或裁决 | 门槛 |
|---|---|---|---|
| Input Material | 显式列举的有界来源 | material inventory、source type、project binding、source boundary | 不抓取未声明来源，不自动注册项目或创建 Room |
| Sanitize | 原始输入 | accepted material 或 zero-footprint rejection | secret / credential 命中时不得保留 payload、locator、path、revision、size、content hash 或 secret-derived batch digest |
| Evidence Package | 通过安全门的 exact accepted bytes | SHA-256、stable locator、完整上下文、来源与时间范围、authority/verification 元数据、gap/conflict 清单 | 摘要不得替换原文；逐项隔离；可确定性重放 |
| Claim Extraction | Evidence Package | 分类后的 bounded claim set 与逐 claim evidence mapping | 只提取证据明确支持的内容；不得补造时间、因果、WHY 或裁定 |
| `ENGINEERING_FACT_RECEIPT` | bounded claim set + evidence mapping | 符合既有 Receipt 合同、内容寻址且绑定 project/baseline/evidence 的 Receipt | Receipt 是 evidence/result carrier，不是 Candidate、Human Ruling 或 Canonical |
| Receipt Gateway | `ENGINEERING_FACT_RECEIPT` | receipt 校验、project → Room 唯一解析、baseline/Git/policy/audit 结果，以及 Candidate 或明确拒绝 | 只能复用既有 Gateway；不得绕过校验或另建 writer |
| Candidate | Gateway 接受的 Receipt 与 evidence mapping | digest-bound、review-ready Candidate | Candidate 只等待 review；不得自行取得 current-answer qualification |
| Review Packet | Candidate + evidence mapping | digest-bound review unit、冲突、缺口、所需人类裁定、拟议作用域 | 聊天摘要和 Agent self-report 不得被包装成事实权威 |
| Human Approval | Review Packet | 对具体 digest、具体 claim、具体 scope 的批准、拒绝或退回 | 人工判断语义成立性；批准不改变原始来源类型或 authority |
| Canonical | 已批准且 digest 一致的 Candidate | 既有 Canonical 实体、Provenance 与必要 Relation，以及可验证 revision | 只走既有事实写路径或 Relation 写路径；不建第三条 Journal writer |
| Read Model Publish | 新 Canonical revision | 白名单投影、publish gate 结果、可回读 revision | Read Model 是可重建派生物；raw chat、secret、受限内容与内部 locator 不得发布 |

任一阶段出现证据不足、冲突、digest 漂移、来源不可解析或 authority 不足时，必须返回 `EVIDENCE_GAP`、`CONFLICT`、`HUMAN_RULING_REQUIRED` 或明确拒绝结果，不得以 `latest wins` 或叙事连贯性代替裁决。

## 2. 双模式合同

### 2.1 Mode A：Genesis Mode

Genesis Mode 是例外模式，只能在以下至少一种情形获得显式任务授权后使用：

- EMH 的第一个项目接入；
- 历史复杂迁移；
- 架构演化恢复。

当前基准实例：

```yaml
project_id: project:engineering-memory
mode: GENESIS
```

Genesis Mode 允许：

- 人工大量参与材料选择、证据映射和逐 claim review；
- 对显式 `history_window` 做 bounded history analysis；
- 从证据中提取明确存在的 WHY；
- 在保留替代方案、反对意见和 provenance 的前提下重建 Decision；
- 形成多轮 Review Packet，保留未决项与 `EVIDENCE_GAP`。

Genesis Mode 不允许：

- 因为材料历史久远就降低 provenance、locator、sensitivity 或 approval 门槛；
- 把 Agent reconstruction 自动标为 Human Ruling；
- 用最终结论覆盖当时的冲突、失败路线或被否决方案；
- 直接重写既有 Canonical 历史；
- 把 Genesis 流程固化成所有后续项目都要重复的人工设计工作。

Genesis Mode 结束条件是形成可复用合同和经独立授权处理的 review/canonical 结果；“已分析历史”本身不等于已迁移或已 Canonicalize。

### 2.2 Mode B：Routine Mode

Routine Mode 是所有后续项目的默认模式，包括 Quant 与 AI-GATE。它禁止重新设计流程，只允许填写第 8 节的 Migration Manifest，并把显式材料送入本文固定 Pipeline。

Routine Mode 的固定输入类型为：

```text
TASK_EXECUTION_RECEIPT
CODEX_RECEIPT
DEEPSEEK_REVIEW
CHAT_RECORD
HANDOFF_SNAPSHOT
GIT_EVIDENCE
```

这些名称是 material class，不会自动获得 Canonical 权威，也不创建新的 Canonical entity type：

| 输入类型 | 语义边界 |
|---|---|
| `TASK_EXECUTION_RECEIPT` | 任务执行结果、状态、验证、未决项和 next route；优先适配既有 Receipt 合同 |
| `CODEX_RECEIPT` | Codex 产生的执行回执或 evidence report；自述部分保持 Agent interpretation，机器输出单独映射 |
| `DEEPSEEK_REVIEW` | 只读复核材料；属于 review evidence，不自动成为 Human Ruling |
| `CHAT_RECORD` | bounded、sanitized、带 locator 的 Conversation Evidence；永远不是直接 Memory |
| `HANDOFF_SNAPSHOT` | `NAVIGATION_ONLY` 指针层；不得取得 current-answer qualification 或成为第二事实源 |
| `GIT_EVIDENCE` | 已解析到不可变身份的 Git source/delta/history 证据；读取过程不得产生 Git 写入 |

### 2.3 Source Mapping

下表规定 Routine 输入的默认来源映射；它只提供初始语义，不能替代逐 claim 的 authority、claim domain 与 verification 裁决。

| 来源 | `source_type` | 默认语义 |
|---|---|---|
| ChatGPT Conversation | `CHAT_RECORD` | Evidence / Interpretation |
| DeepSeek Review | `AGENT_REPORT` | Interpretation / Unverified |
| Codex Receipt | `RUNTIME_RECEIPT` / `AGENT_REPORT` | 按 Receipt 合同与 claim 内容分别判断；机器证据和 Agent self-report 不得混同 |
| Git Evidence | `GIT_COMMIT` / `GIT_FILE` | Source Fact；必须绑定不可变身份并通过适用的机器核验 |

Review ≠ Human Ruling。DeepSeek Review、Codex review 或其他 Agent review 默认仍是 `AGENT_REPORT / INTERPRETATION / UNVERIFIED`；只有来源真实为人类裁定且满足既有 authority 合同时，才可标记为 Human Ruling。

Routine Mode 在 Sanitize 后的唯一统一前端输出是 `Evidence Package`。缺少某类输入是可接受的，但必须在 manifest inventory 或 Evidence Package 中明确为 `NOT_APPLICABLE` 或 `EVIDENCE_GAP`，不得用其他材料伪造补齐。

Routine Mode 不允许因项目、AI vendor、仓库布局或历史风格不同而新增另一套 stage、authority rule、publisher、Room rule 或 Canonical writer。确有合同不覆盖的第一性问题时，停止并请求新的设计任务卡；不得在迁移现场临时改协议。

`POST_HOC_MEMORY_MAINLINE` 的定位固定为 legacy / recovery fallback，`NOT Routine Primary Pipeline`。Routine Mode 不得把它提升为并行主线或用它绕过 Receipt Gateway。

## 3. Evidence Package 合同

Evidence Package 是通过 Sanitize 后、进入 Claim Extraction 前的完整证据单元。它是 Evidence，不是 Receipt、Candidate、Memory 或 Canonical；Claim Extraction 之后仍必须依次经过 `ENGINEERING_FACT_RECEIPT`、Receipt Gateway、Candidate、Review Packet 与 Human Approval。

每个 Package 至少必须表达：

```yaml
package_identity:
  project_id: project:...
  history_window: ...
  material_set_digest: sha256:...
materials:
  - material_id: ...
    material_class: TASK_EXECUTION_RECEIPT | CODEX_RECEIPT | DEEPSEEK_REVIEW | CHAT_RECORD | HANDOFF_SNAPSHOT | GIT_EVIDENCE
    content_hash: sha256:...
    source_locator: ...
    source_time_range: ...
    exact_context_preserved: true
    authority_level: ...
    claim_domain: RUNTIME | POLICY | SOURCE | INTERPRETATION
    verification_status: ...
rejections: []
evidence_gaps: []
conflicts: []
```

上例是设计层逻辑结构，不是新 Schema，也不授权创建持久化对象。实际表示必须复用届时已授权的 intake、envelope、receipt 与 review 能力。

Evidence Package 必须满足：

1. 只对通过安全门的 exact accepted bytes 计算 SHA-256；
2. material-set digest 在 secret rejection scrub 后重算，不保留 secret-derived 指纹；
3. 每项有稳定 source locator、来源时间与捕获时间；无法确定时显式记录 gap；
4. 冲突来源并列保存，不合并为伪统一事实；
5. 原始 evidence 与摘要分离，摘要只能作为索引；
6. material class 不决定 authority；authority 由 `authority_level + authority_scope + claim_domain + verification_status` 联合裁决；
7. Package 可重放、可逐项复核，单项失败不污染其他项。

## 4. Claim 分类与提取规则

Claim Extraction 必须先按语义分类，再形成可进入既有 Receipt 合同的 bounded claim set 与 evidence mapping。Candidate 只能由 Receipt Gateway 接受 `ENGINEERING_FACT_RECEIPT` 后产生：

| 输入语义 | Canonical 目标类别 |
|---|---|
| 事实 | `FACT` Memory |
| 决策 | `DECISION` |
| 规则 | `POLICY` Memory |
| 事故 | `INCIDENT` |
| 经验 | `LESSON` Memory |

分类不等于晋升。每个 claim 仍必须保留 source locator、content hash、时间、claim domain、authority、verification status 与 evidence mapping，并经过 Review Packet 和 Human Approval。

禁止：

- 聊天摘要直接成为 Memory；
- 把任务结果摘要拆成大量无边界“事实碎片”；
- 把 Agent 推测标为事实、决策或 WHY；
- 从时间相邻、文字顺序或最后一条消息推断因果；
- 把 `HANDOFF_SNAPSHOT` 当作 claim source；
- 为了满足 `claim_budget` 删除原始证据或隐藏冲突。

WHY 只有在明确 rationale、Human Ruling 或可解析的 provenance/Relation 支撑时才可进入候选。缺失时输出 `EVIDENCE_GAP`。Decision、Incident 与 Memory 之间的因果、验证、替代或冲突关系继续使用既有 Relation 语义，不在文本中脑补。

## 5. 四层细节保存规则

本流水线不做极限压缩。它与 Engineering History Model 共用以下唯一四层模型：

```text
L0 Conversation Evidence
    Pipeline Input Material（尚未取得事实资格的原始输入）
    ↓
L1 Engineering Evidence Archive
    仅限通过 Sanitize 的 exact accepted bytes
    hash
    locator
    完整上下文
    ↓
L2 Navigation / Recovery Material
    Handoff
    Snapshot
    pointer
    ↓
L3 Canonical Engineering Knowledge
    经 review 与 Human Approval 确认的工程知识
```

Pipeline 的 `Input Material` 统一属于 L0。L0 只描述 Conversation、Receipt、Review、Git Evidence 等原始材料进入流水线时的证据身份，不表示这些材料已经进入 L1 archive，更不表示它们具有 Canonical 或 current-answer qualification。

核心原则：

> Canonical 是索引后的工程知识，不是历史替代品。

具体规则：

- L0 是输入边界；材料必须先通过 Sanitize，secret / credential 命中时执行 zero-footprint rejection，不得进入后续层；
- L1 是信息保留层；摘要、Receipt、Candidate 和 Canonical 都不能替换或删除其证据身份；
- L2 只帮助恢复上下文和定位后续动作，始终是 `NAVIGATION_ONLY`；
- L3 只保存经确认、可追溯、适合长期回读的工程知识，不复制整段历史；
- L3 的每个 claim 必须能回到 L1 的 provenance；L2 不能作为中间权威替代 L1；
- 被否决方案、冲突、失败与事故证据保留在 L1，并按批准结果在 L3 形成必要的 Decision、Incident、LESSON 或 Relation；
- raw chat 不进入 ChatGPT-facing Read Model；secret / credential 在四层均为 zero-footprint。

## 6. 人机边界

### 机器负责

- 对 accepted exact bytes 计算 hash；
- 内容身份去重与幂等重放检查；
- 格式、字段、大小、UTF-8、locator 与 manifest 校验；
- 敏感信息与 secret 检测，并执行 zero-footprint rejection；
- 生成 Evidence Package；
- 按证据草拟 Candidate 和 evidence mapping；
- 暴露 `CONFLICT`、`EVIDENCE_GAP`、digest mismatch 与不可解析来源。

### 人负责

- 裁定 Decision 是否成立；
- 裁定 WHY 是否真实且证据充分；
- 决定项目经验是否具备 GLOBAL promotion 资格；
- 对具体 Review Packet / Candidate digest 执行 Canonical approve；
- 对不可裁决冲突作出明确 Human Ruling，或保留未决状态。

机器不得代替人的语义裁决；人类批准也不得把 `AGENT_INTERPRETATION / UNVERIFIED` 反向伪装为机器事实。项目经验不得因单项目成功自动提升为 GLOBAL；Promotion 继续遵守既有跨项目证据与 review 合同。

## 7. Git 经验映射

EMH 吸收 Git 的演化与可追溯思想，但不复制 Git：

```text
Git Working Tree
    ↓
Conversation / Material

Git Diff
    ↓
Evidence Delta

Git Commit
    ↓
Receipt

Git History
    ↓
Journal

Git Rebase 禁止
    ↓
Canonical history rewrite 禁止
```

映射含义：

| Git 侧 | EMH 侧 | 边界 |
|---|---|---|
| Working Tree | 尚在演化中的 Conversation / Material | 可变工作现场只作材料，不因“当前可见”成为正式事实 |
| Diff | Evidence Delta | 记录 before/after 与具体变化；必须保留不可变 source identity 和复核依据 |
| Commit | Receipt | 内容寻址、结果说明与基线绑定；Receipt 仍不是 Canonical |
| History | append-only Journal | 保存演化顺序与 revision，可重放、可审计 |
| 禁止 rebase 已发布历史 | 禁止改写 Canonical history | 纠正通过新实体、生命周期和显式 Relation 表达 |

EMH 与 Git 的关键差异：

- 不信任 branch 名称；可变 ref 必须解析到不可变 commit identity；
- 不接受 `latest wins`；权威、domain、verification、scope、temporal 与 conflict 先于新旧顺序；
- WHY 必须有 provenance、rationale 或显式 Relation，commit message、聊天叙事或 Agent summary 不能单独证明因果；
- authority 分层；Repository / Git / Test / Receipt 的 operational truth 与 Canonical engineering memory 各自受 claim domain 约束；
- Git intake 全程只读，不把 EMH 摄入变成 branch、index、commit 或 push 操作。

## 8. Migration Manifest

后续项目只填写以下六个字段；不得为每个项目重新设计流程：

```yaml
project_id: project:...
history_window:
  start: 2026-01-01T00:00:00+08:00
  end: 2026-01-31T23:59:59+08:00
material_sources:
  - material_class: TASK_EXECUTION_RECEIPT
    locator: ...
  - material_class: GIT_EVIDENCE
    locator: ...
claim_budget: 50
risk_level: LOW | MEDIUM | HIGH
review_owner: ...
```

字段合同：

| 字段 | 规则 |
|---|---|
| `project_id` | 必须显式、已知且可解析；不得猜测、自动注册项目或提交 `room_id` |
| `history_window` | 必须 bounded，含明确 start/end/timezone；Routine 可使用当前任务窗口，Genesis 可使用另行授权的历史窗口 |
| `material_sources` | 只列显式来源及 locator；不得使用“全部聊天”“整个账号”“所有历史”等无界表达 |
| `claim_budget` | 本批最多进入 review 的 claim 数；超出项延期并报告，不得以摘要覆盖或删除证据 |
| `risk_level` | `LOW / MEDIUM / HIGH`；影响 review 深度与所需人类裁定，不改变安全、provenance 或 approval 门槛 |
| `review_owner` | 对 Review Packet 作语义裁定的明确责任人或受控角色；Agent/Extractor 不能默认成为 owner |

Manifest 只声明一次执行的范围，不是 migration authorization、Room authorization、Canonical approval 或 Git closeout authorization。字段缺失、窗口无界、locator 不可解析或 project 未注册时，流水线必须停止在写入前并报告具体缺口。

## 9. Review Packet 与批准合同

Review Packet 至少必须让 reviewer 看见：

- Manifest 与 Evidence Package digest；
- 每个 Candidate claim 的分类、文本、作用域与拟议 Canonical 类型；
- claim → material → exact evidence 的 locator/hash 映射；
- 来源 authority、claim domain 与 verification status；
- 冲突、被否决方案、未决项和 `EVIDENCE_GAP`；
- 拟议 Relation 及方向，尤其 `SUPERSEDES` 必须是 new → old；
- GLOBAL promotion 请求及其跨项目证据；
- 预期 Canonical effect 与明确禁止的 effects。

批准必须绑定被 review 的 digest。材料、claim、Relation、scope 或 package digest 在 review 后变化时，原批准失效，必须重新 review。可按 claim 批准、拒绝或退回；不得用包级“总体同意”掩盖未决冲突。

## 10. 完成条件与停止点

一次未来流水线执行只有在以下独立事实均成立时才可分别报告对应状态：

1. Evidence Package 已生成并通过安全、hash、locator、format 与 scope 校验；
2. Claim Extraction 未把摘要、Agent self-report 或 Handoff 提升为事实，并形成逐 claim evidence mapping；
3. `ENGINEERING_FACT_RECEIPT` 符合既有合同，Receipt Gateway 完成校验并产生 review-ready Candidate；
4. Review Packet 完整暴露 gaps、conflicts、authority 与 provenance；
5. Human Approval 与最终 digest 一致；
6. Canonical commit 走既有唯一写路径并产生可验证 revision；
7. Read Model Publish 通过独立 publish gate，可从该 revision 回读。

前一步 PASS 不自动证明后一步完成。特别是：Evidence Package 完成不等于 Candidate approved；Receipt accepted 不等于 Canonical；Canonical commit 不等于 Read Model published；测试绿色不等于 Git closeout 已授权。

## 11. 本 Goal 的零效果边界

本文件只固化设计合同。本 Goal 明确未执行：

- Canonical 写入或 approve；
- Memory、Decision、Incident、Relation、Promotion 或 Room 操作；
- `schema/v0.1/` 修改；
- `runtime/` 修改；
- MCP Gateway 修改；
- 历史迁移或 Evidence Archive export；
- Git add、commit、push、rebase 或其他 closeout。

下一条独立授权链为：

```text
Codex 文档施工
    ↓
DeepSeek 只读复核
    ↓
用户 PowerShell Git closeout
    ↓
GOAL-EMH-HISTORY-MIGRATION-PILOT-EXPORT-1
```

只有最后一个 Goal 获得单独任务卡后，才可开始第一次真实历史材料进入 Evidence Archive。
