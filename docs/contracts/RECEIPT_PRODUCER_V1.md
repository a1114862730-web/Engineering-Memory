# RECEIPT_PRODUCER_V1

版本：`EMH_RECEIPT_PRODUCER_V1`。

Receipt Producer 是 `FACT_GENERATOR`，不是 Decision Maker、Authority 或 Canonical Writer。正式 MCP 路径把一份显式、bounded、closed 的 `EMH_RECEIPT_PRODUCER_INPUT_V1` 与机器拥有的 Canonical/Git facts 编译为既有 [`ENGINEERING_FACT_RECEIPT_V1`](ENGINEERING_FACT_RECEIPT_V1.md)，并在同一次调用中提交既有 Receipt Gateway。旧 Task Result 文件入口只保留为 offline CLI compatibility。

```text
EMH_RECEIPT_PRODUCER_INPUT_V1
    ↓ closed-field validation
Machine Fact Collector (fresh Canonical revision + optional current Git state)
    ↓
ENGINEERING_FACT_RECEIPT_V1 schema validation
    ↓ explicit submit through the same tool
Existing Receipt Gateway
    ↓
routine machine-contract promotion | READY_FOR_REVIEW | explicit conflict/rejection
```

## 输入合同

正式输入由 live `emh_write_contract(section="RECEIPT_PRODUCER")` 定义。顶层必填：`producer_input_version`、`project_id`、`goal_id`、`task_id`、`executor`、`receipt_type`、`outcome`、`git_evidence_mode` 与八个内容 section；只有 `baseline_starting_state`、`extensions`、`working_dir`、`submission_key` 可选。未知字段和调用方提供的 machine-owned 字段 fail closed。

`executor` 是只允许 `actor` 与 `actor_role` 的 closed object，两者均必填。`actor_role` 不得缺省、不得由 transport actor 或 Registry 自动推断；缺失时返回 `MISSING_PRODUCER_FIELD`，并以 `field_path=executor.actor_role`、`rule_id=EXECUTOR_REQUIRED_FIELD` 指明 `ACTOR_ROLE_REQUIRED` 语义。

以下最小示例是可执行合同样本；测试会直接交给 `ReceiptInputCompiler`。实际调用方应在首次提交前生成并持久保存自己的 key 和完整业务输入；响应不明时重用这份输入，不在重试循环中生成新 key。示例 key 仅用于隔离演示：

<!-- PRODUCER_MINIMAL_VALID_START -->
```json
{
  "producer_input_version": "EMH_RECEIPT_PRODUCER_INPUT_V1",
  "project_id": "project:sandbox-alpha",
  "goal_id": "GOAL-EXAMPLE",
  "task_id": "TASK-EXAMPLE",
  "executor": {"actor": "CODEX", "actor_role": "CONSTRUCTOR"},
  "receipt_type": "CONSTRUCTION",
  "outcome": {"result": "PASS", "resulting_state": {"status": "CONSTRUCTION_RECORDED"}},
  "facts": [{"fact": "Bounded engineering work completed."}],
  "decisions": [],
  "friction": [],
  "verification": [],
  "unresolved": [],
  "next_actions": [{"action": "INDEPENDENT_REVIEW"}],
  "constraints": [{"constraint": "NO_DIRECT_CANONICAL_WRITE"}],
  "evidence": [],
  "git_evidence_mode": "NOT_APPLICABLE",
  "baseline_starting_state": {},
  "submission_key": "example-persist-once-8c17f360"
}
```
<!-- PRODUCER_MINIMAL_VALID_END -->

旧 Task Result 文件入口仍接受最大 1 MiB 的 UTF-8 JSON object，但生成有效 Receipt 时同样必须显式提供 `actor_role`；它不代表正式 MCP Producer 输入可以省略该字段。

`verification` 中的 tests/review result 必须由调用方输入显式提供。Producer 不运行测试、不伪造 Review，也不把缺失结果补成 PASS。

## Agent attribution

- 已启用 Agent 的 Receipt role 必须与 Registry 一致；
- 未知 Agent 返回 `PENDING_AUTHORIZATION`，可形成非权威 payload，但必须显式提供 Receipt role；
- `PENDING_AUTHORIZATION` Agent 在人工注册并启用前不得由 Producer 提交 Gateway；
- 所有 Agent 的 `approval_authority=false`、`canonical_write=false`。

Registry 不是 IAM；Agent 不能通过 Task Result 自行注册或取得 authority。

## Machine Fact Collector

正式 Producer 每次 compile 都通过 Project context 取得 fresh Canonical revision。使用
`git_evidence_mode=NOT_APPLICABLE` 时输出 `git.before=null`、`git.after=null`；使用
`CURRENT_PROJECT_STATE` 时先验证 registered Project worktree，`working_dir` 只作为
worktree locator，随后以 `shell=false` 执行：

```text
git -C <repo> rev-parse HEAD
git -C <repo> status --porcelain=v1 --untracked-files=all
```

HEAD 与完整 porcelain 保存到 `git.after`。调用方不得提供 `baseline.revision`、
`git.before`、`git.after` 或其他 machine-owned 字段。旧 Task Result 文件 helper 另外把
解析出的 `modified_files` 保存到 `extensions.receipt_producer`；这不是正式 MCP
Producer 的输入字段。Read-only Reviewer 的 Git block 固定为 null。

## Secret 与 authority 边界

Producer 只读取调用方显式输入，不扫描目录、不读取 credential store、`.env`、key 或其他 secret source。生成前复用 sensitivity classifier；命中 secret 时返回 `SECRET_BLOCKED`，不写 Receipt output。

Producer 本身不提供 Candidate approve、ingest、Journal write、Canonical write 或 Agent registration。Gateway submit 仍按现有 policy 工作：机器合同完整、非 `MANUAL` 的 routine Receipt 可由 `EMH_MACHINE_CONTRACT` 完成 digest-bound 晋升；`REVIEW_REQUIRED` 仍不等于 Review、Approval 或 Canonical effect，高影响与人工边界不变。

## CLI

```powershell
tools/produce_emh_receipt.ps1 `
  -TaskResult <task-result.json> `
  -OutputPath <receipt.json> `
  [-Python <python.exe>] [-Submit]
```

默认使用 `EMH_TEST_PYTHON`，否则使用仓库 `.venv\Scripts\python.exe`。默认拒绝覆盖已有输出；`-Submit` 只调用既有 Receipt Gateway，不提供独立 approve/ingest 权限；Gateway 对 routine 与 `MANUAL`/high-impact 的既有 policy 分流不变。

## Authenticated MCP operation retry

### Read-only result query (preferred after a lost response)

The existing `emh_submit_engineering_receipt` tool accepts `status_only=true`
with the unchanged original `receipt` argument. This capability is explicitly
advertised as `EMH_RECEIPT_RESULT_QUERY_V1` in the live Producer contract. It is
an authenticated, current-project-membership-checked read, not a retry. It uses
the separate read lane and preserves the original Actor/Project/key/payload
binding. Full Receipts use their validated exact identity; keyed Producer
requests use the existing operation identity and payload fingerprint.

The live server may return its bounded retained actual response, including an
explicit rejection. After expiry or restart, a committed answer requires the
existing verified Receipt/envelope, Candidate, ingestion report and Journal
checkpoint evidence. The result is `COMMITTED_RESULT_CONFIRMED`, not a replay.
An unavailable ledger is not initialized; a missing request, damaged evidence
or a lost rejection reply with no retained result is not invented as success or
zero effect. The existing same-key retry contract below is unchanged, but the
connector's automatic confirmation never invokes that mutation-capable retry.

`submission_key` is optional and is supported only on authenticated MCP Producer
input. Create and persist a non-secret identifier before the first attempt (8–128
ASCII letters/digits with `.`, `_`, `:`, or `-` separators), then resend the same
key and all original caller fields after an uncertain result. A key is scoped to
the authenticated transport actor, project and Producer operation version. It is
not derived from content: a new key intentionally requests a new operation.

All caller input is fingerprinted, including executor attribution, explicit
baseline preconditions, Git evidence mode and working-directory locator. Changing
any of them under an existing key returns `IDEMPOTENCY_KEY_PAYLOAD_MISMATCH`.
Machine revision and Git facts are collected once, then exact compiled Receipt
bytes are durably stored before submission. Completed retry returns the original
Receipt/Candidate and committed revision without compiling new machine facts.
Access, actor enablement, project binding and policy are checked on every retry.
The `extensions.producer_operation` binding is machine-owned; caller-provided
bindings in Producer inputs or full Receipts are rejected.

The operation lock uses the existing native OS ownership primitive and spans
compile, Gateway effects and durable result persistence. A live paused owner
cannot be replaced by a timeout lease; contenders receive `SUBMISSION_IN_PROGRESS`.
Process exit releases the OS lock. An old live owner therefore never coexists
with a successor owner capable of writing the same operation.

SQLite operation rows are operational locators, not commit authority. Recovery
checks the original validated envelope and Candidate binding, the ingestion
report, and its verified Journal checkpoint and created entity IDs. Prepared
materials alone do not prove commit. Missing, corrupt or stale ledger state may
reconstruct a completed response from this evidence; unresolved states return
`UNKNOWN_REQUIRES_RECONCILIATION`. A damaged ledger is not silently replaced, and
new writes remain blocked until separately authorized operational recovery.
The existing initialization witness must contain the exact operation version
bytes. An existing database without its witness, a missing/empty database with
a witness, or a malformed witness is unavailable state, not fresh installation.
Admission does not replace or rewrite those artifacts. A completed response may
still be reconstructed from the original committed evidence without repairing
the ledger; this does not authorize a new operation.
If both ledger files are missing, existing Candidate/envelope operation bindings
also prohibit fresh initialization, including for a different key. This check
uses the existing initialization lock and read-only evidence path.
Before using a durable claim, its normalized caller-owned Receipt fields must
still equal the original retry input. A stored fingerprint label alone cannot
authorize replacement facts, Task identity, starting state or outcome. This
validation does not collect a new Canonical revision or Git snapshot.
Recovery also requires the stored ingestion report to be a well-formed object:
its own `ingestion_id` must equal the ingestion bound to the Candidate under
recovery, its `checkpoint` must be a `{checkpoint_id, canonical_revision}` object
of non-empty strings, and every `candidates` entry must be an object carrying a
non-empty string `entity_id`. Evidence that is malformed, or that is bound to a
different ingestion, is unavailable evidence rather than a completed effect, and
reaches the same structured unknown result.
Stored response JSON is operational evidence only. Without a verified original
effect, even a saved negative result requires reconciliation; it cannot serve as
an accepted-response authority. Malformed persisted objects fail closed with a
structured unknown result.
No new writer, Canonical schema, permission model or production restore default
is introduced.

Without `submission_key`, compatibility remains exact full-Receipt content
protection. Recompiling an unkeyed Producer input after revision changes can
produce a new Receipt and a second logical effect; callers must not treat this
legacy route as safe retry after an unknown response. Uncertain partial commits
must be reconciled, not blindly retried with a new key.
