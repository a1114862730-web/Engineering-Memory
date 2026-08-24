# RECEIPT_PRODUCER_V1

版本：`EMH_RECEIPT_PRODUCER_V1`。

Receipt Producer 是 `FACT_GENERATOR`，不是 Decision Maker、Authority 或 Canonical Writer。它把一份显式、bounded 的 Task Result 与本地 Git machine fact 转换为既有 [`ENGINEERING_FACT_RECEIPT_V1`](ENGINEERING_FACT_RECEIPT_V1.md)，并可将已验证 Receipt 提交到既有 Receipt Gateway。

```text
Task Result
    ↓ closed-field validation
Machine Fact Collector (git HEAD + porcelain status + modified files)
    ↓
ENGINEERING_FACT_RECEIPT_V1 schema validation
    ↓ optional explicit submit
Existing Receipt Gateway
    ↓
READY_FOR_REVIEW | explicit conflict/rejection
```

## 输入合同

Task Result 是 UTF-8 JSON object，最大 1 MiB。必填：`project_id`、`actor`、`outcome`，且 `goal_id` 或 `task_id` 至少一个。

可选字段：`actor_role`、`receipt_type`、`baseline`、`facts`、`decisions`、`friction`、`verification`、`unresolved`、`next_actions`、`constraints`、`evidence`、`extensions`。八个内容 section 缺省为空数组；未知顶层字段 fail-closed。

`verification` 中的 tests/review result 必须由 Task Result 显式提供。Producer 不运行测试、不伪造 Review，也不把缺失结果补成 PASS。

## Agent attribution

- 已启用 Agent 的 Receipt role 必须与 Registry 一致；
- 未知 Agent 返回 `PENDING_AUTHORIZATION`，可形成非权威 payload，但必须显式提供 Receipt role；
- `PENDING_AUTHORIZATION` Agent 在人工注册并启用前不得由 Producer 提交 Gateway；
- 所有 Agent 的 `approval_authority=false`、`canonical_write=false`。

Registry 不是 IAM；Agent 不能通过 Task Result 自行注册或取得 authority。

## Machine Fact Collector

Producer 只执行以下只读命令，`shell=false`：

```text
git -C <repo> rev-parse HEAD
git -C <repo> status --porcelain=v1 --untracked-files=all
```

HEAD 与完整 porcelain 保存到 `git.after`；解析出的 `modified_files` 保存到 `extensions.receipt_producer`。Read-only Reviewer 的 Git block 固定为 null。

## Secret 与 authority 边界

Producer 只读取调用方显式指定的 Task Result JSON，不扫描目录、不读取 credential store、`.env`、key 或其他 secret source。生成前复用 sensitivity classifier；命中 secret 时返回 `SECRET_BLOCKED`，不写 Receipt output。

Producer 不提供且不得调用 Candidate approve、ingest、Journal write、Canonical write 或 Agent registration。Gateway submit 仅产生既有 Gateway 的受控结果；`REVIEW_REQUIRED` 不等于 Review、Approval 或 Canonical effect。

## CLI

```powershell
tools/produce_emh_receipt.ps1 `
  -TaskResult <task-result.json> `
  -OutputPath <receipt.json> `
  [-Python <python.exe>] [-Submit]
```

默认使用 `EMH_TEST_PYTHON`，否则使用仓库 `.venv\Scripts\python.exe`。默认拒绝覆盖已有输出；`-Submit` 只调用既有 Receipt Gateway，不 approve、不 ingest。
