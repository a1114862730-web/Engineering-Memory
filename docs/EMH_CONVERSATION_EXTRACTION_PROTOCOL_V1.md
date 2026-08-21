# EMH Conversation Extraction Protocol V1

> 状态：正式工程规则；适用目标：`GOAL-EMH-CONVERSATION-EXTRACTION-PROTOCOL-IMPLEMENTATION-1`

本文是 EMH 对 ChatGPT Conversation 进行提取、归档、交班导航和后续人工晋升时的唯一协议来源。它只定义工程规则，不授权历史迁移、Schema 修改、Runtime 修改、Room 创建、Memory/Canonical 写入或 UI 开发。

## 1. 定位

```text
Conversation != Memory
Conversation = Evidence Source
```

Conversation 中的讨论、判断、机器输出和 AI 解释在进入人工 review 前都只是潜在证据。对话本身不因被提取、摘要或组织而获得事实权威，也不得直接成为 CURRENT 或 Canonical。

## 2. 四层模型

| Layer | 名称 | 定位 | 权威边界 |
|---|---|---|---|
| Layer 0 | Conversation Evidence | 来源系统中的原始、有界对话窗口 | Evidence Source；不是 Memory |
| Layer 1 | Engineering Evidence Archive | 通过安全门后的字节级工程证据及其来源身份 | Evidence；不是 Canonical Fact |
| Layer 2 | Handoff Snapshot | 指向 evidence、receipt、candidate、revision 和 next action 的交班导航 | `NAVIGATION_ONLY` |
| Layer 3 | Canonical Facts | 经既有 review、digest binding 和人工 approve 后形成的正式事实 | 唯一事实层 |

Layer 0、Layer 1、Layer 2 不得绕过 Layer 3 的人工晋升门槛成为“当前答案”。本协议不引入新实体，也不改变既有 Schema 或 Canonical 写入路径。

## 3. 输入协议

ChatGPT Conversation 只有在形成显式、可复核的 bounded material 后才可进入 EMH 的证据处理链。每个输入必须同时满足：

- **Bounded window**：明确对话窗口的起止边界，不抓取整个账号、全部 ChatGPT Memory 或未声明的相邻会话；
- **Sanitized material**：在进入 material store、candidate payload 或 diagnostics 前完成敏感信息检查；secret 或 credential material 必须 zero-footprint 拒绝；
- **Exact accepted bytes**：以 UTF-8 保存通过安全门的精确材料字节；不得先摘要再把摘要冒充原始材料；
- **SHA-256**：对通过安全门的 exact accepted bytes 计算 SHA-256，作为内容身份和重放校验依据；不得保存 secret-derived digest；
- **Source locator**：记录可回到来源窗口和具体片段的稳定 locator；locator 缺失时不得形成可晋升 claim；
- **时间范围**：记录窗口的开始时间、结束时间和时区；无法可靠确定时必须显式标记 `EVIDENCE_GAP`，不得猜测；
- **显式范围**：绑定已知的 `project_id`，并在存在时记录 `goal_id` / `task_id`；不得自动注册项目或创建 Room；
- **逐项隔离**：多个窗口或材料必须显式列举、逐项处理和逐项报告，单项失败不得被批量摘要掩盖。

不满足上述条件的输入应被拒绝或保留为 `EVIDENCE_GAP`；禁止通过 AI 补齐缺失 locator、时间、来源身份或内容边界。

## 4. 提取规则

### 允许角色

- **Extractor**：从 bounded material 中提取明确出现的原文、机器输出、裁定、未决项和来源指针；
- **Summarizer**：生成便于 review 的摘要，同时保留 evidence locator 与 digest；
- **Organizer**：按 project、goal、task、时间和 claim domain 组织材料；
- **Evidence Mapper**：建立 extracted item 到 exact evidence、source locator、SHA-256 和时间范围的映射。

### 禁止角色

- **Fact Authority**：Extractor 不得宣布某项讨论已经成为事实；
- **Canonical Writer**：Extractor 不得直接写入 Canonical、CURRENT 或 Memory；
- **Decision Maker**：Extractor 不得替人作出裁定、消解冲突或选择最终方案。

提取时必须分离来源语义：机器可验输出保留原文和可复验定位；明确的人类裁定才可标为 Human Ruling；AI 解释、推测和归纳保持 `INTERPRETATION / UNVERIFIED`；未决项和分歧保持 unresolved 或 `EVIDENCE_GAP`。人工 approve 不能反向改变原始来源类型。

## 5. 信息保留规则

```text
禁止：摘要覆盖原文
必须：Evidence > Summary
```

具体规则：

1. Layer 1 的 accepted evidence 是信息保留层；摘要只能增加索引和导航，不得替换、删除或重写其指向的原始证据。
2. 每个摘要项和 extracted claim 都必须保留 evidence locator、source locator 和内容 digest；没有 locator 的陈述不得进入 review-to-canonical 路径。
3. 冲突必须并列保留并标明各自来源，不得为了形成流畅叙事而合并成伪统一事实。
4. 被否决方案、反对意见及否决依据必须保留，不能只留下最终方案。
5. 禁止把“摘要的摘要”作为唯一证据；后续提炼必须仍可追溯到 accepted evidence。
6. AI 不得补造时间顺序、动机、因果或决策理由。缺少显式证据或 Relation 时输出 `EVIDENCE_GAP`，不得从相邻消息推断因果。

## 6. Handoff Snapshot

Handoff Snapshot 的唯一定位是：

```text
Navigation Only
```

它可以保存指向 receipt、candidate、evidence、current goal、canonical revision 和 next action 的指针，用于新窗口或新 agent 恢复导航；它不复制或重述工程事实。

Handoff Snapshot 不是：

- Canonical；
- Memory；
- Fact Source；
- CURRENT projection source；
- 绕过 review 或人工 approve 的通道。

任何由交班材料形成的 SUMMARY 或 Decision 都必须作为独立 Candidate 走既有 review 和人工 approve 路径；Handoff Snapshot 本身始终保持 `NAVIGATION_ONLY`。

## 7. 未来迁移策略

本协议不授权或执行迁移。未来历史迁移明确禁止：

```text
ChatGPT Memory 全量导入
```

唯一允许的策略顺序是：

```text
High Value First
    -> Evidence
    -> Review
    -> Canonical
```

具体含义：先人工选择高价值、可界定的对话窗口；再形成 sanitized、content-addressed、带 locator 和时间范围的 Evidence；随后逐项 review，保留冲突、否决方案和不确定性；只有通过既有 digest-bound 人工 approve 门槛的 Candidate 才能进入 Canonical。

任何试点都必须另行获得精确任务卡与写入授权。本 Goal 到协议文档和入口指针为止，不开始 `GOAL-EMH-HISTORY-MIGRATION-PILOT-1`，也不预先创建 Room、Receipt、Candidate 或 Memory。
