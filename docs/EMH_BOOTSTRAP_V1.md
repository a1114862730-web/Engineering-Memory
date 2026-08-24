# EMH_BOOTSTRAP_V1

本协议是 ChatGPT 新窗口连接 EMH、恢复工程事实的唯一启动协议。它只编排已经存在的 EMH 读能力，不创建新工具、不修改 Canonical，也不授予任何写权限。

## 适用时机

以下任一条件成立时，必须执行本协议：

- 新建 ChatGPT 会话或窗口；
- 当前会话尚未取得本项目的 EMH Context Pack；
- 项目身份、Canonical revision 或工程状态不确定；
- 用户明确要求从 EMH 恢复当前工程上下文。

同一会话已取得当前 Context Pack 且没有 revision 漂移证据时，不重复 Recall。

## 必需读取顺序

1. 完整读取本文件 `docs/EMH_BOOTSTRAP_V1.md`。
2. 完整读取仓库本地 Front Door `AGENTS.md`，继承当前产品主线、安全边界与施工纪律。
3. 仅当本窗口承担 Executor 提交职责时，在提交 Receipt 前读取 `docs/EMH_EXECUTOR_FRONTDOOR_V1.md`。该文件不是 EMH 读启动的写权限来源。

文件上下文只规定工作流与边界；工程状态事实必须来自下述 EMH 读链。

## 启动读链

### 1. 解析项目

调用：

```text
emh_project_context(project_id=<explicit project id>)
```

- 优先使用用户、任务卡或 Project Registry 已明确的 `project_id`。
- 不得猜测、自动注册项目或提交 `room_id`。
- 若省略 `project_id` 返回 `ProjectResolutionError`，必须要求或只读解析显式项目 ID 后再做一次 bounded retry；不得把错误折成空上下文或 PASS。
- 保存返回的 `project.project_id`、`scope.active_project_room_id` 和 `canonical_revision`。

### 2. 恢复 CURRENT_CONTEXT

对同一显式项目调用一次：

```text
emh_recall(
  query="恢复当前工程状态",
  project_id=<same project id>,
  intent="CURRENT_CONTEXT",
  include_history=false,
  include_provenance=true
)
```

- `current_context` 只能总结 `result.included` 中的事实，并保留实体 ID、status/freshness 与必要 provenance。
- `active_constraints` 取自 `result.included.constraints`；为空时输出空列表并标记 `EVIDENCE_GAP`，禁止从仓库背景或旧会话补造 Canonical 约束。
- `latest_decision` 取自 `result.included.decisions` 中具有可比较 Canonical 时间字段的最新项；为空或无法确定唯一最新项时输出 `null` 并标记 `EVIDENCE_GAP`。
- `excluded`、`warnings` 与 freshness 不得静默丢弃；它们必须影响输出中的 gaps/warnings。

### 3. 检查读模型

对同一显式项目调用：

```text
emh_inspect(kind="projection", project_id=<same project id>)
```

要求：

- 三次调用均为 `status=OK`；
- 三次调用的 `project.project_id` 完全一致；
- 三次调用的 `canonical_revision` 完全一致；
- Inspect 显示 SQLite 为 `CURRENT_AT_CHECKPOINT`、FTS 为 `CURRENT_AT_PROJECTION`、read model 为 `OK`。

任一要求不满足时输出 `ENGINEERING_CONTEXT_NOT_READY`，保留真实错误或 revision drift，不得继续声称上下文恢复完成。

## 输出合同

成功时必须输出以下结构，字段不得省略：

```yaml
ENGINEERING_CONTEXT_READY:
  canonical_revision: journal:<sha256>
  project:
    project_id: project:...
    title: ...
    active_project_room_id: ROOM-...
  current_context:
    - entity_id: ...
      status: ...
      freshness_status: ...
      claim: ...
  active_constraints: []
  latest_decision: null
  evidence_gaps:
    - ...
  warnings: []
```

`current_context` 可以为空，但只能在原样输出 `EVIDENCE_GAP` 后仍视具体任务决定是否继续；不得用旧窗口内容填充。`active_constraints` 或 `latest_decision` 为空不单独阻止读链 ready，但必须显式记录 gap。

失败时必须输出：

```yaml
ENGINEERING_CONTEXT_NOT_READY:
  project_id: project:... | null
  observed_canonical_revisions: []
  failed_step: emh_project_context | emh_recall | emh_inspect | revision_consistency
  error: ...
  evidence_gaps: []
```

## 权限与安全边界

- Bootstrap 全程只调用 `emh_project_context`、`emh_recall`、`emh_inspect`。
- 不调用 `emh_memory_work`、`emh_relation_work` 或 `emh_submit_engineering_receipt`。
- 不读取、输出或传递 tunnel runtime key、Credential Manager blob、写入令牌或其他 secret。
- MCP 固定 Actor/Policy/Audit、Room 解析、confirmation 与 Canonical transaction 边界继续生效；Bootstrap 不绕过这些边界。
- `ENGINEERING_CONTEXT_READY` 只证明该 revision 的读上下文已经恢复，不证明内容已完成迁移、不批准 Canonical 写入，也不授权 Git 操作。
