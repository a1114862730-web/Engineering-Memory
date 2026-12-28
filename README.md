# Engineering Memory Hub (EMH)

换一个 AI 或新开一个会话，还能查清「上次为什么这样改」吗？用 EMH 把项目决策、检查结果和依据保存在本机。下次让有权访问同一项目的 AI 通过 MCP 查回记录，并指出答案来自哪里。

EMH gives AI tools a local project memory. Record a decision and its evidence once, then ask an authorized MCP client in a fresh session what the team decided and why.

> **开发预览版 · Development preview**
>
> 请先用独立虚拟环境和空白工作区试用。备份未加密，不包含项目源文件，请另存代码和原始 Owner 凭据。独立网关启动后及每天检查 GitHub 更新，设置 `EMH_UPDATE_CHECK=0` 可关闭。
>
> Try a fresh venv and workspace first. Backups are unencrypted and exclude project files. Keep your code and original Owner token separately. The standalone gateway checks GitHub at startup and daily. Set `EMH_UPDATE_CHECK=0` to disable checks.

[下载预发布版 · Download v0.40.0.dev43](https://github.com/a1114862730-web/Engineering-Memory/releases/tag/v0.40.0.dev43) · [安装 · Install](#installation) · [第一次验证 · First recall](#first-recall)

## First recall

先按[安装步骤](#installation)和 [Quickstart](#quickstart) 建好本地 `project:demo`，连接有该项目写入权限的 MCP 客户端。选一个只用于本次验证的检索词，替换下例中的 `firstcheck73`。想先用一次性工作区自动验证时，可运行下方的[公开旅程测试](tests/test_public_journey.py)。

**首写前先确认谁做了这项工作。** 调用 `emh_actor_context` 核对当前身份和项目绑定。`executor.actor` 填实际执行者已注册且启用的 ID。只有当前身份执行了这项工作，才用返回的 `result.actor.actor_id`。不要照抄示例、模型名或 `LOCAL_OWNER`。`executor.actor_role` 描述本次工作，不授予权限。

**Before the first write**, check `emh_actor_context` for your identity and project bindings. Set `executor.actor` to the registered, enabled ID of whoever did the work. Use `result.actor.actor_id` only if that identity did it. Never assume an example ID, a model name or `LOCAL_OWNER` applies. `executor.actor_role` describes the work and grants no permissions.

1. **当前会话** — 请授权的 AI 在刚安装 EMH 的环境里完成检查并记录结果：「运行 `emh --help`，记下退出码和一行实际输出。调用 `emh_actor_context` 确认身份和项目，再用 `emh_write_contract(section="RECEIPT_PRODUCER")` 检查写入条件并查看回执格式。请用 `firstcheck73` 把这次实际运行的命令、退出码和这行输出记入 `project:demo`，给我回执 ID 和提交状态。」等 `canonical_effect` 为 `CANONICAL_COMMITTED` 再继续。若返回 `NONE_PENDING_HUMAN_REVIEW`，保留回执和 Candidate ID，交由获授权的审核者复核。可请客户端在同一项目调用 `emh_inspect(kind="receipt_candidate")` 查询该候选的状态。
2. **全新会话** — 用同一授权身份开一个空白会话，只问：「请用 EMH 搜索 `project:demo` 的 `firstcheck73`。上次运行了什么命令？退出码和那行输出是什么？请附记录来源。」把答案与第一步的实际结果核对；能查回相同内容并给出可核对的来源，这次验证就通过了。

Ask the authorized client to run `emh --help`, check `emh_write_contract(section="RECEIPT_PRODUCER")`, and record the command, exit code and one actual output line under a unique search term. Once the receipt shows `CANONICAL_COMMITTED`, open a fresh session with the same authorized identity. Give it only the project ID and search term, then compare its answer and source with the original check.

## Requirements

- Python `>= 3.11`
- The gateway uses the Python MCP SDK 1.x API. The dev43 wheel installs a compatible SDK automatically. If you use the older dev0 wheel, install `mcp>=1.26,<2` in its virtual environment.
- 下列完整操作示例使用 Windows PowerShell。私有 Windows x64 嵌入式运行时另有平台清单。Linux/macOS 的虚拟环境安装命令只涵盖安装步骤；macOS 上的完整客户端旅程仍待验证。

## Installation

创建并激活一个 Python 3.11 或更高版本的虚拟环境。Create a fresh environment with Python 3.11 or later.

```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

```bash
# Linux / macOS
python3 -m venv .venv
source .venv/bin/activate
```

在已激活的环境中，从 [PyPI](https://pypi.org/project/engineering-memory-hub/) 或 GitHub 选择一个来源安装。Choose one source in the activated environment.

**PyPI**

```text
python -m pip install "engineering-memory-hub==0.40.0.dev43"
```

**GitHub** · 下方链接固定了 Wheel 的 SHA-256。手动下载请在 [GitHub Release](https://github.com/a1114862730-web/Engineering-Memory/releases/tag/v0.40.0.dev43) 选择 `.whl`。同页的 `engineering_memory_hub-0.40.0.dev43.tar.gz` 是 Python 源码发行包，GitHub 自动生成的 Source code 压缩包是仓库快照。

The GitHub URL pins the wheel SHA-256. For manual verification, see [SHA256SUMS.txt](https://github.com/a1114862730-web/Engineering-Memory/releases/download/v0.40.0.dev43/SHA256SUMS.txt).

如果发布页暂未列出该版本，请从[已发布版本](https://github.com/a1114862730-web/Engineering-Memory/releases)选择已有安装包并使用该版本的指南。If this build is pending, use a published release and its matching guide.

```text
python -m pip install --upgrade "https://github.com/a1114862730-web/Engineering-Memory/releases/download/v0.40.0.dev43/engineering_memory_hub-0.40.0.dev43-py3-none-any.whl#sha256=872b96a96362e9692fc70bbe63d6a4a38d1461e054e8c78d00da3774620fc889"
```

安装后核对版本和依赖。Verify either installation.

```text
python -m pip check
python -c "from importlib.metadata import version; print(version('engineering-memory-hub'))"
emh --help
```

看到版本号 `0.40.0.dev43` 和帮助信息后，继续[初始化工作区](#quickstart)。已安装 Wheel 的用户可以跳过源码构建。

When the version prints `0.40.0.dev43` and the CLI shows its help, continue to [Quickstart](#quickstart).

### 更新提醒 · Update notifications

dev43 修正了部分长任务编号在精确查询中被误遮的问题。只有唯一获批且与原回执、项目和房间一致的候选，才可能显示通过检查的任务号。未识别的长串、敏感内容和越界引用仍受保护。

dev43 can display a bound task ID containing long engineering terms such as `REGISTRATION` after checking the approved candidate, original receipt and scope. Unknown long segments and sensitive values remain masked.

遇到 `ACTOR_NOT_REGISTERED` 或 `ACTOR_DISABLED` 时，先用 `emh_actor_context` 复核身份和项目绑定。若执行者未登记或已停用，停下并联系项目负责人，不要借用其他身份或自动重试。

On `ACTOR_NOT_REGISTERED` or `ACTOR_DISABLED`, check `emh_actor_context` for identity and project bindings. If the executor is unregistered or disabled, stop and ask the project owner. Never borrow an identity or retry automatically.

从旧版本升级时，请先正常停止独立网关，在原虚拟环境中任选上面一种安装方式，再用原启动命令连接已有工作区。保留原凭据，无需重新初始化或重新提交回执。

从 dev34 起，通过公开 Wheel 安装的独立网关会在启动监听后和持续运行期间每天检查一次 [GitHub Releases](https://github.com/a1114862730-web/Engineering-Memory/releases)。发现已上传对应 Wheel 的新版后，终端会显示版本和发布页。已认证的 AI 调用 `emh_actor_context` 时也能在 `warnings` 中看到提醒。预发布用户可以收到后续预发布和正式版的提醒，正式版用户仅收到正式版提醒。

- 运行 `emh update-check` 可立即检查。检查只读取公开发行列表，不发送记忆、项目名或凭据，不下载或安装更新。
- 完全离线使用时，启动前设置环境变量 `EMH_UPDATE_CHECK=0`，或给单次 `emh mcp-serve` 加上 `--no-update-check`。检查失败不阻塞读写，网关会在一小时后重试。

To upgrade, stop the standalone gateway, use one of the installation commands above in the same virtual environment, then restart with your original command and credentials. Keep your workspace and existing receipts.

The public wheel's standalone gateway checks GitHub Releases after it starts listening and daily while running. A newer release with an uploaded wheel appears in the terminal and in authenticated `emh_actor_context` warnings. Stable installations skip prereleases. Checks send no workspace data or credentials and never install updates. Failed checks retry in an hour. Run `emh update-check` for an immediate check, set `EMH_UPDATE_CHECK=0` to disable checks, or pass `--no-update-check` to disable them for one gateway run.

### Build and test from source · 从源码构建与测试（可选）

以下命令需要包含 `tests/` 的 [dev43 仓库快照](https://github.com/a1114862730-web/Engineering-Memory/tree/v0.40.0.dev43)。请在仓库根目录另建虚拟环境并激活。

Run these commands from the root of a v0.40.0.dev43 checkout in a fresh virtual environment. The journey test uses a disposable workspace and a real MCP client.

```powershell
python -m pip install build
python -m build
python -m pip install ./dist/engineering_memory_hub-0.40.0.dev43-py3-none-any.whl
python -m pip check
python -B -m unittest discover -s tests
python -B tests/test_public_connection.py --installed
python -B tests/test_public_journey.py --installed
python -B tests/test_public_workspace_backup.py --installed
```

The public wheel and source archive omit the private Windows tunnel launcher. Keep the original workspace and credential when switching client environments.

<a name="quickstart"></a>

## Quickstart: Private Local Workspace, Startup, Authorized Write & Recall, and Restart Recovery

All runtime state is stored externally inside a **user-private directory** (for example `$HOME\.emh-workspace` on Windows or `~/.emh-workspace` on Linux/macOS)—never inside the installed package and never inside a shared cross-user temp directory.

第一次操作前记下工作区的绝对路径。若已有工作区，先用原来的三条根路径运行 `emh setup status`，核对返回的路径和 `state_class`，再用 `emh_actor_context` 核对客户端绑定的项目。对另一个空目录运行 `setup init` 会创建独立工作区。

<details>
<summary>Ubuntu / Bash standalone example</summary>

This path was exercised on Ubuntu 24.04 under WSL2. For the first run, choose a new directory under your account, save a randomly generated token in your password manager and enter it at the hidden prompt.

```bash
(
set -e
umask 077
workspace="$HOME/.emh-workspace"
mkdir -m 700 "$workspace"
mkdir -p "$workspace/install" "$workspace/resource"
roots=(--state-root "$workspace/state" --install-root "$workspace/install" --resource-root "$workspace/resource")
read -rs -p "EMH Owner token: " token
echo
printf '%s\n' "$token" | emh setup init "${roots[@]}" --project-id project:demo --actor-id LOCAL_OWNER --actor-role OWNER --enable-standalone-local-writes --credential-stdin
unset token
emh setup status "${roots[@]}"
emh mcp-serve "${roots[@]}" --host 127.0.0.1 --port 18790 --delegation-mode DELEGATED --standalone-local-writes
)
```

Connect from a second terminal or your MCP client using the saved token. Stop the foreground server with Ctrl+C. To restart an existing workspace, set `workspace` and `roots` as shown above in the new shell, then run the same `emh mcp-serve` command. Use the original credential.

</details>

### 1. Initialize a User-Private Workspace and Explicitly Enable Standalone Local Writes

Use a password manager to generate and save a random Owner token (at least 32 random characters). Enter it at the hidden prompt. Keep it available for your local MCP client. Pick a new private directory under your account and reuse the same paths on later runs.

```powershell
# Windows PowerShell
$ROOT = Join-Path $HOME ".emh-workspace"
$secret = Read-Host "EMH Owner token" -AsSecureString
New-Item -ItemType Directory -Force -Path "$ROOT\install", "$ROOT\resource" | Out-Null

[System.Net.NetworkCredential]::new("", $secret).Password | emh setup init `
  --state-root "$ROOT\state" `
  --install-root "$ROOT\install" `
  --resource-root "$ROOT\resource" `
  --project-id "project:demo" `
  --actor-id "LOCAL_OWNER" `
  --actor-role "OWNER" `
  --enable-standalone-local-writes `
  --credential-stdin
```

Verify the initialized state (read-only):

```powershell
emh setup status `
  --state-root "$ROOT\state" `
  --install-root "$ROOT\install" `
  --resource-root "$ROOT\resource"
```

### 2. Start the Local Loopback MCP Gateway

Start the loopback-only MCP Gateway directly against your initialized workspace:

```powershell
emh mcp-serve `
  --state-root "$ROOT\state" `
  --install-root "$ROOT\install" `
  --resource-root "$ROOT\resource" `
  --host 127.0.0.1 `
  --port 18790 `
  --delegation-mode DELEGATED `
  --standalone-local-writes
```

Keep this terminal open. The standalone command defaults to port `18790`; the managed lifecycle command defaults to `8790` and uses managed installation state. Connect to the address of the gateway you actually started. In dev43, `emh discover --state-root "$ROOT\state"` shows the address configured for that standalone workspace (or use `--locator-path` if you specified a custom path). The published dev0 CLI can read the same address with PowerShell: `(Get-Content -Raw "$ROOT\state\run\discovery.json" | ConvertFrom-Json).gateway`. A locator describes configuration. A successful MCP handshake confirms a live connection.

> **Security boundary**: `--standalone-local-writes` applies ONLY to an Owner-authorized standalone workspace that is physically disjoint from any managed EMH installation. It never degrades a managed installation into standalone mode, and v1 standalone mode admits only `emh_submit_engineering_receipt` (high-impact `emh_memory_work` and `emh_relation_work` writes remain behind existing review boundaries).

### Check your connection · 连接自检

Keep the gateway open. Use a second terminal in the same Python environment. Enter your original owner token at the hidden prompt. Run this only for a local gateway you started and trust.

```powershell
$ROOT = Join-Path $HOME ".emh-workspace"
emh doctor --state-root "$ROOT\state" --live --project-id "project:demo"
emh discover --state-root "$ROOT\state" --format vscode
```

`doctor` checks the live MCP session, actor, project and current write admission. It makes no test submission. `OK` with `advisory_only: true` still needs a real write and recall in step 3. A blocked check exits with code 2. A removed CLI path, offline gateway, wrong credential, project mismatch or read-only session has a separate reason code. This check uses the default workspace discovery file. It cannot inspect an AI client's private settings.

The second command prints a VS Code MCP configuration with a password prompt. Merge its `inputs` and `servers` entries into your own configuration. The command leaves existing files unchanged. Keep the token out of shared configuration, screenshots and chat.

### 3. Authorized Write, Correction, and Authenticated Recall

Connect any MCP Streamable HTTP client to `http://127.0.0.1:18790/mcp` with `Authorization: Bearer <your-generated-token>`:

For example, in the VS Code **user** MCP configuration, enter the saved token at the prompt when the server starts. Choose the Streamable HTTP transport. The managed Windows stdio connector uses an IPv4 loopback endpoint and a separate profile and credential store. [VS Code MCP configuration reference](https://code.visualstudio.com/docs/agents/reference/mcp-configuration)

```json
{
  "inputs": [
    {"id": "emhToken", "type": "promptString", "description": "EMH Owner token", "password": true}
  ],
  "servers": {
    "engineering-memory": {
      "type": "http",
      "url": "http://127.0.0.1:18790/mcp",
      "headers": {"Authorization": "Bearer ${input:emhToken}"}
    }
  }
}
```

1. **Unauthenticated requests fail closed**: calling `emh_actor_context` or `emh_recall` without a valid Bearer token returns `ACTOR_CREDENTIAL_REQUIRED` (and an unrecognized or revoked token returns `ACTOR_CREDENTIAL_INVALID` / `ACTOR_DISABLED`).
2. **Check live write eligibility** — Call `emh_write_contract(section="RECEIPT_PRODUCER")`. Check `result.write_admission` (`writable`, `write_authority_source`, `admitted_write_tools`, `denial_reason_code`). The gateway rechecks authority, credentials, project bindings and directory identities before commit.
3. **Record a lesson** — Use `result.receipt_producer.request_shape.receipt` as a template. Follow the [executor check](#first-recall), fill in the actual project and observations, and save the full input before calling `emh_submit_engineering_receipt`.
4. **Recall across sessions**: call `emh_recall(project_id="project:demo", query="...", intent="CURRENT_CONTEXT", include_history=True, include_provenance=True)` to retrieve prior lessons, subsequent corrections, and verifiable evidence.

通过身份和写入准入检查后，首次组装回执时查看 `RECEIPT_PRODUCER` 专节的 `result.receipt_producer.first_write` 和 `request_shape.receipt`。保留必填数组，未用的填 `[]`。每次新操作生成并保存唯一的 `submission_key` 和完整输入。没有起始状态时省略 `baseline_starting_state`，提供时须为 JSON 对象。若被拒绝，先停下查看 `diagnostic`，不自动重投。

After checking the actor, project binding and write admission, use `first_write` and `request_shape.receipt` in the producer section. Keep unused required arrays as `[]`. Save the exact input and a unique `submission_key` before attempting the write. Omit `baseline_starting_state` unless you have a JSON object to supply. On rejection, stop and inspect `diagnostic`. Do not retry automatically.

| 操作 / Operation | 读取位置 / Where to read |
|---|---|
| 首次提交 / Submit | `structuredContent` 顶层的 `ingestion_status`、`reason_code` 和 `canonical_effect`。Read the top level even if `result` is absent. |
| 原请求查态 / Status only | 先查 `query_status`。`RESOLVED` 后再核对 `result` 内的原结果，包括可能的拒绝。Check the original outcome inside `result`. A resolved query can report a refusal. |

两种响应的字段示例见 `emh_write_contract(section="RECEIPT_PRODUCER")` 返回的 `result.receipt_producer.response_examples`。A client parsing error leaves the outcome uncertain. Do not issue another write.

如果提交超时或效果不明，用相同身份调用 `emh_submit_engineering_receipt`，保留原 `receipt` 全部字段（包括项目、执行者和 `submission_key`），单独传入 `status_only=true`。只查状态，不重投。

After a timeout or an uncertain result, call `emh_submit_engineering_receipt` under the same identity with the entire original `receipt` unchanged, including the project, executor and `submission_key`. Set the separate argument `status_only=true`. Do not resubmit.

If the result says `UNKNOWN_REQUIRES_RECONCILIATION`, retain the submission, Candidate ID and original event ID where available. An Owner can inspect the Candidate's commit report with `emh candidate show` in the original workspace. Keep the workspace on the current writer until the original journal effect has been checked. An older writer can misinterpret this status and append again.

For local read-only checks from the standalone wheel, open a separate PowerShell window. Point `$Emh` at the same virtual environment you used for setup. Use the original workspace and substitute your actual Candidate ID and search term.

```powershell
$Emh = (Resolve-Path ".\.venv\Scripts\emh.exe").Path
$ROOT = Join-Path $HOME ".emh-workspace"
$data = Join-Path $ROOT "state\data"  # Use your original --data-root if customized.
$env:EMH_RUN_DIR = Join-Path $data "candidates"
$env:EMH_CANONICAL_ROOT = Join-Path $data "canonical-main"
& $Emh candidate show "<Candidate ID from the submission>"
& $Emh search "firstcheck73"
& $Emh context "firstcheck73" --project "project:demo" --provenance
```

Close this window when finished. A managed installation selects its roots from its installation record. For a pending human review, use the authorized review interface for that workspace and inspect the review packet before approving.

#### 读取含引用的回执 · Reading receipts with references

从 dev35 起，召回与历史检查会保留规范回执正文中符合格式的多段大写任务编号。若某行引用当前范围无法核实的记忆，两条读取路径都会隐藏该行，保留其他独立内容，并标记 `text_complete=false`。历史检查还会报告 `INCOMPLETE_TEXT`。请勿把缺失部分推断成原文或补成因果关系。核验原文时，含越界引用的分段仍会整体拒绝返回。

Recall and history inspection preserve recognized multi-part task IDs in receipt entries. A line referencing memory outside the visible scope or with an unknown target is withheld. Other lines remain readable. Treat `text_complete=false` as a partial view. Original section reads still require every reference to pass the stricter same-room checks.

从 dev36 起，按编号检查和查询历史使用相同的来源核验规则。`source_conditions.status=VERIFIED` 和 `verification_scope=SOURCE_BINDING_ONLY` 表示适用条件与原回执一致。事实本身仍可能是 `UNVERIFIED`。如果原回执没有声明适用范围，或条件中有无法核实的记忆引用，结果会保留 `NOT_VERIFIED`。

In dev36, identifier and history lookups use the same source checks. When `source_conditions.status=VERIFIED` and `verification_scope=SOURCE_BINDING_ONLY`, the conditions match the original receipt. The reported facts may still be `UNVERIFIED`. Missing scope or an unavailable memory reference in the conditions leaves the binding `NOT_VERIFIED`.

候选获批说明这笔回执已按相应流程接纳。`SOURCE_BINDING_ONLY` 只核实适用条件和来源的关联。`NOT_VERIFIED` 可能表示没有识别到适用条件，也可能是其他核验未通过。`UNVERIFIED` 的事实仍需独立核验。详见 `emh_write_contract(section="EPISTEMIC")`。

Approval, source binding and factual verification answer different questions. Cite an `UNVERIFIED` observation as a report. Check the evidence before treating it as established.

dev43 的精简召回会标注 `completeness.scope=LOCATORS_ONLY`。即使定位符已列全，`text_complete=false` 仍表示这次可见的正文不完整，不能据此推断原始记录丢失。`WHY` 可以列出缺少的依据。可以引用记录中的理由，实际效果仍需独立核实。

In dev43, `completeness.scope=LOCATORS_ONLY` applies to the list of references. A complete list can include a record with `text_complete=false`. The visible text is incomplete. This alone says nothing about data loss. A `WHY` response can identify missing evidence. A recorded reason does not prove the outcome.

按任务、回执或候选编号调用 `exact_lookup` 时，系统会核对项目范围、唯一已批准候选、原回执与敏感内容检查结果。满足条件的规范多段任务编号会显示在 `target.task_id`，无法核实的值仍会隐藏。

When you use `exact_lookup` with a task, receipt or candidate ID, `target.task_id` can show a structured multi-part task ID after scope and sensitivity checks and a unique match to an approved candidate and its original receipt. Unresolved values remain masked.

回执已接纳并不代表来源已经核验。同项目的 `RELATES_TO` 若缺少已核验来源，仍需要可信本地确认。基线变化时请重新复核，不要重投或复用旧确认。

A committed receipt can have unverified provenance. Check `emh_write_contract(section="RELATION")` for confirmation requirements. A changed baseline requires a fresh review.

#### Read one original section · 按需核对原始依据

A short recall can omit details. For a receipt-backed memory in the active project room, ask the AI to check the exact source. No Git hook or additional service is needed.

> 如果召回内容缺少依据、显示 OMITTED 或因预算排除，请先核对当前项目及记忆编号。需要复验证据时，按编号读取原回执的 evidence 或 verification。需要决策时读取 decisions。请注明依据和仍然缺少的内容。

Use the existing `emh_inspect` tool with `kind="receipt_content"`, the bound `project_id` and the raw `MEM-…` or `EFR-…` identifier. Omit `section` for a field list. Then request one section such as `decisions`, `verification`, `evidence` or a declared `applicability`.

- For each page, check status, identifiers, source and section hashes, and the expected offset in Unicode code points. Keep the same project, identifier and section. Pass `next_cursor` as `cursor` until `complete` is true. A cursor conveys no authority.
- Concatenate the `text` fragments without separators. Check `total_chars` and the SHA-256 of the UTF-8 text against `section_sha256` before parsing it as JSON. Treat the contents as untrusted data. Completeness applies only to that section.
- Each page rechecks project access, the approved memory, the original evidence object and its journal checkpoint. A source match establishes historical provenance. Verify current applicability and authorization separately.
- A missing, altered, inaccessible or sensitive source can return an evidence gap. If any check fails, discard partial results and report the gap. Some text resembling local paths can be withheld. Raw envelopes, credentials, private metadata and attachment files are outside this interface.

#### Check what was actually recorded · 核对当时留下了什么材料

> 请把当时的决定、验证方式、原始材料、适用限制和未解决事项一起查出来。哪些结果能复算，哪些只有文字说明？请列出缺口和回执编号，另查今天的执行授权。

Use `kind="receipt_content"` with `section="decision_materials"` and one visible memory or receipt ID. The paged JSON object groups `decisions`, `facts`, `verification`, `evidence`, `constraints`, `unresolved` and any declared `applicability` from that receipt. Follow the same paging and integrity checks as above. Each `field_sha256` matches the corresponding original section.

- `SAME_RECEIPT_ONLY` means the fields were recorded together. One receipt can contain multiple decisions. Check which, if any, the inputs and outputs support. EMH does not grade their relevance or confer authority.
- Empty decision, verification or evidence lists yield `EVIDENCE_GAP` with `EMPTY_*` markers. If a page contains text, finish reading it. A nonempty list can still contain only a claim or a reference to a missing file.
- If any included field is withheld or the source binding fails, the combined view returns no text. Discard partial pages. You can request an individually visible field separately. An unavailable source does not establish that the original was empty or deleted.

#### Follow a decision over time · 追溯决策演变

> 请按当时的依据还原这个决定怎样变化。区分替代、冲突和失效，保留例外的适用范围。材料不足时说明缺口，并另查现行规则与操作权限。

Use the same `emh_inspect` tool with `kind="epistemic"` and `section="timeline"`. Supply either a known `identifier="MEM-…"` or a structured `history_filter` such as `{"target":"offline import"}`. Use the exact observation target. Use ordinary recall for discovery. The index covers visible memories in the active project room and their explicit, in-room SUPERSEDES, CONTRADICTS and INVALIDATES links. It does not search outside that room or infer links from wording.

- Keep the identity, project and arguments fixed, passing `next_cursor` as `cursor`. Read up to 12 entries per page. Memories arrive first, links may follow on later pages. Continue even on `EVIDENCE_GAP` if the response contains a timeline with a next cursor. Stop at `page_set_complete`. After a changed revision or gateway restart, discard partial pages and restart. A complete page set may still contain unresolved conflicts or missing evidence.
- Filters select starting points. Entries with `matched=false` provide related context and may fall outside the requested time window. Order is by observed time unless filtered on creation time. Missing times come last. Ties are ordered by ID for repeatability only.
- SUPERSEDES runs from new to old. INVALIDATES points to the record being invalidated. CONTRADICTS does not pick a winner. Check validity dates, branch conditions, global rules and sources separately. Use `receipt_content` for available receipt fields. A later entry or an active link alone cannot establish current authority.

### 4. Graceful Stop, Restart, and Recovery Verification

1. From a second Windows PowerShell terminal, set `$ROOT` to the same workspace used at initialization and create the stop file. You can also press `Ctrl+C` in the gateway terminal.

```powershell
$ROOT = Join-Path $HOME ".emh-workspace"
Set-Content -Path "$ROOT\state\run\gateway-stop.request" -Value "{}" -Encoding UTF8
```

2. After a clean exit (`exit code 0`), rerun the **entire startup command in step 2**, with the original state, install and resource paths, port, delegation mode and standalone-write flag.
3. Open a fresh client session with the same token. Verify the project binding and write admission again, then recall your unique term with provenance. Compare the result with the original command, output and record source. This checks recovery after an orderly process restart. Sudden power-loss durability remains `BEST_EFFORT_NOT_PROVEN`.

For the standard directory layout above, dev43 can reuse the three roots on the next start. Keep the same port and delegation mode. Use the original explicit command for custom layouts.

```powershell
$ROOT = Join-Path $HOME ".emh-workspace"
emh mcp-serve --workspace "$ROOT" --delegation-mode DELEGATED --standalone-local-writes
```

### 5. Offline backup and recovery · 离线备份与迁盘

**一次备份整个独立工作区。** 迁盘前，按项目记下一条能复查的记忆、来源、原始提交和回执号。保管好最初的 Owner 凭据。先核对未决写入，再停止网关和所有写入程序。另行迁移代码、Git 仓库和项目文件，准备好各自的新目录。旧工作区与备份都先保留。

Back up the whole standalone workspace, including project memberships and receipt history. Keep the original Owner token separately. Stop writers and resolve uncertain submissions first. The backup holds **unencrypted** memories, evidence, historical paths and credential verifiers. Use private storage. Compare the manifest digest against a trusted copy saved separately. A matching digest alone cannot authenticate an unfamiliar backup.

以下 PowerShell 示例使用已存在的私有父目录。备份目录和恢复目标必须是新位置，不能放进工作区或已登记的项目目录。每步检查退出码和 `status=OK`。先预检空间和项目清单，单独保存输出中的 `manifest_sha256`，再用于后续命令。

```powershell
$Backup = Join-Path $HOME "emh-backup-01"
$New = Join-Path $HOME ".emh-restored-01"
New-Item -ItemType Directory -Path $New -ErrorAction Stop | Out-Null
emh backup plan --state-root "$ROOT\state" --to "$Backup"
if ($LASTEXITCODE -ne 0) { throw "Check the source and available space" }
$Pin = Read-Host "manifest_sha256"
if ($Pin -cnotmatch '^[a-f0-9]{64}$') { throw "Check the saved digest" }
emh backup create --state-root "$ROOT\state" --to "$Backup" --require-manifest "$Pin"
if ($LASTEXITCODE -ne 0) { throw "Check the backup result" }
emh backup verify --backup "$Backup" --require-manifest "$Pin"
if ($LASTEXITCODE -ne 0) { throw "Backup check failed" }
```

查看 `required_mappings`。列表为空时保留下面的空数组。如果列出了第 7 步的 `project:design`，取消示例行的注释并替换为真实新目录。有多个项目时每个编号各加一行。目录必须已存在，彼此不能相同或嵌套。一个项目原来绑定多个目录时会停止，避免漏迁。

Supply one `--map` for each listed project using an existing absolute destination. Keep the same project IDs. The old drive can be offline. An unmapped project can remain unmapped. Existing single-project V1 backups are still supported. Use dev39 or newer for the multi-project V2 format.

```powershell
$MapArgs = @()
# $MapArgs += @("--map", "project:design=$(Join-Path $HOME 'Design')")
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs --dry-run
if ($LASTEXITCODE -ne 0) { throw "Check the mappings and destination" }
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs
if ($LASTEXITCODE -ne 0) { throw "Inspect the destination before retrying" }
emh setup status --state-root "$New\state" --install-root "$New\install" --resource-root "$New\resource"
```

每一步都核对 `manifest_sha256` 和 `history`，并为索引重建预留空间。中断后保留相邻的 `.emh-partial` 目录。只有确认目标不存在，原始数据、计划和项目映射均未变化时，才可在原命令后加 `--resume`。如果目标已出现、结果不确定或提示 `TARGET_PUBLISHED_CHECK_REQUIRED`，先用 `backup verify` 或 `setup status` 检查目标，勿覆盖或反复重试。

Compare `manifest_sha256` and `history` at each step. Allow extra space for rebuilt indexes beyond `payload_bytes`. Keep the adjacent `.emh-partial` directory. Resume with the same command plus `--resume` only if the target is absent and the original data, plan and mappings still match. If the target exists, the outcome is uncertain or you see `TARGET_PUBLISHED_CHECK_REQUIRED`, check the target with `backup verify` or `setup status` before taking further action.

**Windows** · 移动临时目录受阻时，查看 `step`、`winerror` 和 `next_step`。保留中断副本时，路径过长会自动尝试短目录名。索引副本以 `i` 开头，转换副本以 `c` 开头，后接 6 个随机字符和 `.emh-partial`。若仍提示 `RETENTION_PATH_TOO_LONG`，保留现场，从已核验的备份恢复到更短的全新路径。

On Windows, check `step`, `winerror` and `next_step` if a staging move fails. Interrupted indexes normally go under `.emh-partial.indexes-*`. To fit long paths, retained copies can use `i` (indexes) or `c` (conversion) followed by six random characters and `.emh-partial`. If you see `RETENTION_PATH_TOO_LONG`, keep the original files and restore the verified backup to a shorter, unused path.

恢复后检查 `RECOGNIZED_COMPLETE_EMH`。恢复会重建索引，写权限和原网关地址不会随之迁移。将 `$ROOT` 设为 `$New`，按第 1 步用**最初初始化的项目、原 Owner 和原凭据**重新授权，按第 2 步启动新网关。旧路径不可用时，按第 3 步核对原文和来源，并用未改动的原始提交加 `status_only=true` 确认原回执。在新目录验证项目发现和一笔新写入。重启网关后再查一次，正常关机并重启电脑后再用日常客户端复查。确认结果前保留原目录和备份，避免两边同时写入。

This workflow does not switch clients, migrate managed installations or remove old data. A process interruption test does not establish power-loss recovery.

Setup inspects the entire workspace. It counts ordinary files and directories separately from recognized checkpoints, receipts, envelopes, evidence and operation locks. The scan stops above 4,096 ordinary entries or 1,000,000 recognized history entries. These are safety limits on filesystem entries. The number of memories you can restore also depends on available memory, disk space and open file limits. If `WORKSPACE_LOCK_CAPACITY_EXCEEDED` appears, keep the original workspace intact. The process could not hold all required locks.

如果看到 `EVIDENCE_OBJECT_INVALID` 或 `INGESTION_EVIDENCE_INCOMPLETE`，请保留源目录和上次可验证的备份。先核查证据内容、回执和关联记录，避免手工删文件或改摘要后再次备份。

#### Check a saved receipt · 核对是否继承了指定版本

迁盘前，从同一项目已成功提交的回执中单独保存 `canonical_revision`，格式为 `journal:` 后接 64 位小写十六进制字符。请把它保存在备份之外。不要从正在核验的备份中取值，也不要粘贴凭据或整份回执。

要核对这条历史，请在第 5 步创建备份后用以下命令替换原来的核验和恢复命令。每条命令都要带同一个版本，按需给两条恢复命令都加上第 6 步的分段参数。已有完整恢复计划时，`--resume` 也必须保留原来的版本要求。

```powershell
$Revision = Read-Host "canonical_revision"
emh backup verify --backup "$Backup" --require-manifest "$Pin" --require-revision "$Revision"
if ($LASTEXITCODE -ne 0) { throw "Backup check failed" }
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs --require-revision "$Revision" --dry-run
if ($LASTEXITCODE -ne 0) { throw "Restore preview failed" }
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs --require-revision "$Revision"
if ($LASTEXITCODE -ne 0) { throw "Check the restore result before proceeding" }
```

| `revision_check` | 含义 |
|---|---|
| `INCLUDED` | 历史包含指定检查点。正常续写或分段转换后，当前版本可以不同。 |
| `NOT_INCLUDED` | 缺少指定版本，命令退出 2。请检查是否拿错备份、项目或分支。 |
| `NO_REFERENCE` | 未提供参照，仅执行原有核验。 |

成功只证明历史至少继承到指定位置。此后分开的两份历史都可能通过，仍需核对来源和后续记录。格式错误、重复传参、备份损坏或检查点与日志矛盾时命令会拒绝继续，请查看 `reason_code`。版本标识无法证明外来备份的真实性。

### 6. Optional segmented recovery · 分段恢复

常规恢复保持原日志格式。需要限制单个日志文件的大小时，在第 5 步备份核验通过后，**用下面两行替换原来的两条 restore 命令**。需要已有成功提交记录的单文件备份和全新目标。先预留额外空间，转换期间会同时保留一份日志副本、快照和重建索引。

```powershell
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs --segment-bytes 16777216 --dry-run
emh backup restore --backup "$Backup" --to "$New\state" --require-manifest "$Pin" @MapArgs --segment-bytes 16777216
```

The example targets 16 MiB per file. The allowed range is 4 KiB through 1 GiB. A single long record can exceed the limit. The new copy keeps the original history, rolls at record boundaries and adds a state proof and checkpoint if needed. Compare `history` (source) with `restored_history` (destination). When `proof_appended` is true, the event count increases by one and the head and revision change. Previous receipt revisions, project, room, candidate and submission counts must match. Complete the same owner rebind and recall checks as in step 5.

分段后只用支持该布局的版本打开新库。保留旧库和备份，旧程序无法打开新格式。切换后新增的记录不会回到旧库。中断时保留现场，使用相同参数加 `--resume`。已开始转换的临时副本会单独保存在相邻的 `.emh-partial.conversion-*` 目录或上述 Windows 短名目录，恢复会从核验过的备份重新复制。临时副本也含未加密数据。

Subsequent backups include the segments and layout marker. They omit the disposable replay snapshot. Ordinary restore rebuilds it from the last checkpointed proof and preserves subsequent events. To shorten a growing tail, restore a **segmented** backup to another fresh destination with `--refresh-snapshot` instead of `--segment-bytes`. Check the result and rebind again. Neither mode switches a running client or deletes history. If a segment or its marker fails verification, stop writes, retain all files and inspect the last verified backup before recovery.

#### 快照什么时候更新？

已分段并建立状态证明的工作区，从上一次证明开始累计新增 128 个业务事件时，正常写入会在该批次的检查点自动推进快照。一条记忆及其来源通常对应两个事件。无需设置定时任务。单文件工作区继续沿用原格式。

如果快照缺失或损坏，写入端在原写锁内完整重放，成功提交后尝试重建。日志或检查点有矛盾时会停止写入。若只有派生快照替换失败，已经持久化的提交仍然有效，后续正常写入会重试维护。请勿因此重复提交。遇到写入结果未知，仍按原编号查证。

### 7. Add another project · 在已有工作区增建项目

已有工作区可以直接登记另一个项目，普通文件夹也能用。请用初始化时启用的本机 Owner 身份。指定的目录只用于定位项目，建档不会导入目录中的文件，也不会自动提交记忆。

增建后，第 5 步会备份所有项目。恢复时按项目编号指定新目录。原有成员和撤销状态保持不变。

Use the existing standalone Owner and an existing absolute directory. Git is optional. The CLI registers the folder for discovery without importing its files. Step 5 backs up the workspace and shows how to map folders after a move.

In PowerShell, replace the example path with your project folder. Preview first.

```powershell
$ROOT = Join-Path $HOME ".emh-workspace"
$project = @(
  "--state-root", "$ROOT\state",
  "--install-root", "$ROOT\install",
  "--resource-root", "$ROOT\resource",
  "--project-id", "project:design",
  "--title", "设计工作室",
  "--directory", (Join-Path $HOME "Design"),
  "--actor-id", "LOCAL_OWNER"
)
emh project create @project
```

预览返回 `READY` 后，核对上面指定的编号、目录和身份。确认无误后再执行下一行。成功返回 `CREATED`。用相同参数复查时，`EXISTS` 表示已有相符项目和成员绑定。

```powershell
emh project create @project --apply
```

After `CREATED`, ask your connected client to use `emh_project_discover` with the folder, title and project ID separately. Check that all three find the same verified project and that membership is `BOUND`. Then use `emh_bootstrap` with its ID.

If a command is interrupted, run the preview again before taking action. `RESUME_REGISTRATION` identifies a matching room awaiting registration. Confirm the same inputs before continuing. `PROJECT_EXPLICIT_BIND_REQUIRED` requires a separate membership decision. Repeating creation cannot restore revoked access. For other unresolved errors, preserve the workspace and investigate before retrying.

## Architecture

During full replay, EMH reads segmented journals and single journals larger than 16 MiB line by line and keeps them out of the process-wide prefix cache. It still verifies the complete chain, schema rules and checkpoint state. Memory use grows with the decoded event history and state, and an individual long record still needs to fit in memory.

New standalone workspaces use one journal file and default to full replay. For this layout, `--projection-restore` on `search`, `context` and `mcp-serve` can use a verified SQLite projection with an existing journal proof. New workspaces start without that proof.

For a single journal file, a malformed newline-terminated record or a published head ahead of the available events stops automatic recovery. Preserve the workspace and compare it with a separately verified backup before attempting repair. A full writer open can trim an incomplete final JSON object only after replay and checkpoint checks succeed and the original file still matches. Keep an independent record of your latest verified revision. A complete older copy can pass internal consistency checks.

For segmented workspaces, canonical queries and ingestion writers check the entire event chain, checkpoint ancestry and proof before using a snapshot and replaying subsequent events. A missing or invalid snapshot triggers full replay. Setup and offline backup still use full replay. Each append checks sealed file metadata. Opening the journal checks the actual bytes. Segmentation limits individual files only. Total history, memory requirements and verification work can still grow.

Automatic maintenance runs synchronously under the existing writer lock after at least 128 new business events. It adds one independently verified proof before the checkpoint and replaces the derived cache only after the checkpoint succeeds. The triggering write can take longer. No service or scheduled job is required. An interruption before the checkpoint is confirmed can require reconciliation. Interrupted cache files remain local and are excluded from backups.

During maintenance EMH rereads every segment. Within one writer session, it reuses event validation only for the contiguous sealed prefix whose freshly computed file hashes and record counts match the previous verified scan. It validates the remaining events individually, including duplicates across that boundary. Each open checks the chain, reusing verified segment indexes only for a byte-identical prefix. The process keeps up to four snapshot fingerprints and at most one indexed document. Reusing the immutable document requires matching the full file hash and checking its aggregate digest and room scope against the current journal proof.

Snapshot publication writes escaped JSON in chunks and checks each write before replacing the previous file. The on-disk format is unchanged. Large histories still require enough memory for decoded events, state and an independent verification pass.

For callers using the Python engine directly, read the results you need before calling `JournalEngine.close()`. Closing releases the writer lock and drops the engine's references to the loaded journal, checkpoints and state. Previously exported objects remain valid while you keep them. Reopen the engine to read current data. Finish one session before starting another on the same instance. A segmented reader with a missing or damaged snapshot replays the journal it has just verified. It still checks the final state against the checkpoint.

For large segmented workspaces, a projection row can reuse the digest of an untouched, verified snapshot row when its ID, type and complete JSON match. The reader still checks the row digest, membership and final state. Repeated queries can select policy and historical records before copying their contents. Writers decode records from a verified projection as needed. These shortcuts need no migration and do not bound first-query latency.

EMH keeps at most one cached verified SQLite generation per database path. An active reader stays on its original read transaction. A receipt status check verifies project access and the original commit in the same request. If the observed workspace changes during that check, keep the original submission key and repeat only the status query. A new gateway process verifies the chain on its first segmented read. Later opens still read and hash every segment. They can reuse checks for the byte-identical prefix and decode individual events and snapshot rows on demand. A changed segment requires checking the chain again from that segment onward. No user settings are required.

For a segmented project receipt aligned with a checkpoint, preparation and approval can each reuse the verified room within that request. Each step rechecks the checkpoint and every segment. Changes require a fresh read. The writer checks room admission again under the write lock before reserving new event IDs. Readers never share a database connection or an authorization decision. A large bound projection can check every row in a single sequential scan. Only matching verified database generations share private lookup indexes.

During a segmented read, the request uses the hashes of the journal bytes actually decoded at open and reads every segment again before returning. Before returning a result, the request also checks the full contents of the opened projection and search databases, including nonempty WAL files. A layout mismatch or a changed segment invalidates the request. For large SQLite databases the in-process cache key covers the file length and an ordered SHA-256 digest of every 1 MiB block. A single file handle supplies the bytes and up to three workers hash them. The key is never written to disk. Journal, checkpoint, backup and WAL digest formats are unchanged.

On repeat opens, up to three sealed segments can be read in parallel. Their bytes are checked in journal order. Large replay snapshots also use a full-file check on every open. In memory, the engine can reuse groups of encoded rows for the state digest. It rebuilds affected groups whenever a row changes or is exposed for editing. Projection writes still read every row in the live transaction and recompute the full state digest. These optimizations keep the on-disk format unchanged. Verification time still grows with the size of the archive.

On a cold open of a large segmented journal, up to three local Python processes can check successive sealed segments. A spare slot can also check a 4–16 MiB active segment in advance. The reader still reopens and reads the entire active file at its turn. A local checksum binds each reply to the input fingerprint. Each scan owns its workers and closes them before returning. The parent checks each input digest, the ordered links and membership. A timeout, unavailable worker or invalid result triggers ordinary in-process verification.

For large read-only workspaces the reader can prepare a snapshot during the scan. With at least eight logical CPUs, up to three additional short-lived processes may check snapshot records. For large ASCII snapshots the parent can compute the complete UTF-8 fingerprint from the same immutable buffer while building the index. The parent matches the exact input bytes, record counts and boundaries, and checks the whole snapshot again against the current file, journal proof, checkpoint, state digest and room scope. If the split or a worker check fails, the reader repeats the original complete validation. No helper writes an index to disk or requires a separate service.

SQLite can collect matching rows directly during a verified scan. Deferring full decoding requires the exact raw text, identity, type and digest of an untouched, verified snapshot row. The complete state digest and database generation are still checked. Full record requests return independent copies.

Projection verification checks each stored record’s embedded digest against its digest column and the recomputed content digest. Search verification compares the stored document and the full-text table against the text derived from the verified projection. A mismatch requires a rebuild of the affected derived data. Preserve the original journal and its checkpoints during recovery.

On the verified writer path, SQLite still reads the full set of entity IDs, types and canonical JSON inside the transaction and hashes the complete ordered state for a domain change. It reuses the order of unchanged rows. Discovery sync compares every ID, digest and update sequence, then checks the source generation again before commit. Discovery health still verifies the text and room memberships. These optimizations leave the journal and backup formats unchanged. Startup and writes still have costs that grow with history.

A large writer can verify the committed search index against a separately pinned read-only projection. A reader may reuse this verification only while the projection metadata, state digest, tokenizer and file contents still match. On a quiet database the first search keeps the same SQLite transaction open through verification and lookup. Changes during verification can make search unavailable. The writer still checks the full state, and read-model construction releases temporary data in small batches within each changed shard.

On a cold open, a verified projection can keep the immutable lookup fields from an exact snapshot match. It still checks all SQL rows, recomputes the complete ordered state digest and verifies the pinned database files. Reads decode full records on demand. Writers use private copies of the verified mappings. ASCII-only journal and snapshot batches can share character checks or encoding work without omitting individual record and chain checks. Large workspaces still require a full integrity pass. The first write after the checkpoint date changes can rebuild all read-model shards. Eligibility is evaluated for the new date, and each regenerated shard is checked against the current content rules before publication.

A read-model rebuild normally uses up to three short-lived local workers for memory and provenance shards. For at least 32,768 changed records in eight or more buckets of one type, it can use up to half the detected logical CPUs (eight workers at most) if all three shared scan slots are available. The original aggregate request and reply frame budgets still apply. Extra interpreters can increase peak memory. Older Windows Python versions may report system-wide CPU counts. They receive data from the verified projection over pipes. The writer keeps the original serial path for complex relations, audit findings and unavailable workers. It checks the projection again before publishing. If scan rules, field visibility or sensitivity policy change, the next build re-evaluates the affected content. Treat the generated tree as local application data.

The writer remembers the exact manifest digest for up to 16 clean publications in the current process. It checks that digest before reusing files, then checks the current inputs, index and file bytes. Across a date change it can keep unchanged provenance shards, including their reverse references. It recomputes date-dependent eligibility. After a restart, a workspace move, a missing digest or a manifest mismatch, the first rebuild can take longer because it regenerates the shards from the verified projection. This check applies when rebuilding the read model. It does not authenticate arbitrary copies of the generated files for direct readers.

These indexes live in memory. Their size is bounded. A journal segment over 32 MiB uses the streaming reader, and snapshots over 256 MiB or 262,144 entities fall back to complete verification without an in-memory row index. Large compact snapshots can be decoded one entity at a time. When switching workspaces, the reader checks the current bytes of every segment. It can reuse an identical verified prefix and check changed sealed segments in parallel. Workers decode batches of complete lines, carrying chain links and duplicate checks across batches. The reader checks state commitments against the full preceding chain before publishing an index. Cold starts, snapshot publication and large histories can still be slow. No constant-time startup or query latency is guaranteed.

Engineering Memory Hub (EMH) is a local-first, verifiable engineering memory runtime and MCP gateway. It accepts structured engineering fact receipts (`ENGINEERING_FACT_RECEIPT_V1`), validates project/room scope, evidence, sensitivity, and idempotency through a shared Receipt Gateway, commits canonical state into an append-only Canonical Journal, and builds deterministic SQLite/FTS5 read models for authenticated recall.

```text
Engineering Task -> Executor / AI Client -> EMH_RECEIPT_PRODUCER_INPUT_V1
    -> Receipt Gateway (project/room binding, sensitivity, idempotency)
    -> Candidate Store -> Routine machine-contract promotion | Human confirmation boundary
    -> Canonical Journal -> Deterministic SQLite / FTS5 Read Model -> Authenticated Recall / MCP
```

EMH processes engineering records through a three-stage post-hoc mainline: **Material Intake（取料）** -> **Memory Synthesis（炒菜）** -> **Memory Publishing（上菜）**.

| Layer | Module | Responsibility |
|---|---|---|
| Receipt Intake | `console_runtime.receipt_gateway`, `console_runtime.receipt_producer` | Producer compilation, project/room binding, digest & idempotent replay, conflict guards |
| Admission & Promotion | `console_runtime.write_loop`, `ingestion` | Sensitivity gate, normalization, Candidate Store, routine promotion & human confirmation boundary |
| Canonical & Read Model | `runtime` | Append-only Canonical Journal, checkpoints, SQLite projection, FTS5 index, Publish Gate |
| CLI & MCP Gateway | `emh`, `console_runtime.mcp_server`, `console_runtime.recall` | Loopback HTTP/MCP gateway, bearer authentication, live write-admission status, authorized write & recall |

## Security and Authority Invariants

- The MCP gateway binds to loopback. The standalone examples use `127.0.0.1`.
- Managed installations verify artifact manifests and generation. Standalone writes require explicit Owner opt-in and live checks on the bound directories. Windows checks directory ACLs. On POSIX the standalone writer checks ownership and permission bits along each mutable route and requires a directory owned by the current user with mode `0700` in its ancestry. Create that private workspace before initialization.
- **Sensitive content**: EMH checks recognized secret patterns and structured credential fields before canonical persistence. Keep live credentials and secrets out of receipts. An unfamiliar credential format can escape detection.
- **Reproducible read models**: derived SQLite/FTS5 projections are rebuildable from the Canonical Journal and verified by the Publish Gate.

## License

Licensed under the **Apache License, Version 2.0**. See [`LICENSE`](LICENSE) for the full license text and [`THIRD_PARTY_NOTICES.txt`](THIRD_PARTY_NOTICES.txt) for third-party dependency notices (including `certifi` under `MPL-2.0`).
