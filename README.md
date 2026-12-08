# Engineering Memory Hub (EMH)

换一个 AI 或新开一个会话，还能查清「上次为什么这样改」吗？用 EMH 把项目决策、检查结果和依据保存在本机。下次让有权访问同一项目的 AI 通过 MCP 查回记录，并指出答案来自哪里。

EMH gives AI tools a local project memory. Record a decision and its evidence once, then ask an authorized MCP client in a fresh session what the team decided and why.

[下载开发预发布版 · Download v0.40.0.dev1](https://github.com/a1114862730-web/Engineering-Memory/releases/tag/v0.40.0.dev1) · [安装 · Install](#installation) · [第一次验证 · First recall](#first-recall)

## First recall

先按[安装步骤](#installation)和 [Quickstart](#quickstart) 建好本地 `project:demo`，连接有该项目写入权限的 MCP 客户端。选一个只用于本次验证的检索词，替换下例中的 `firstcheck73`。想先用一次性工作区自动验证时，可运行下方的[公开旅程测试](tests/test_public_journey.py)。

1. **当前会话** — 在刚安装 EMH 的环境里运行 `emh --help`，记下退出码并复制一行实际输出。把两者交给 AI：「先调用 `emh_actor_context` 确认身份和项目，再用 `emh_write_contract` 检查写权限。请用 `firstcheck73` 把这次实际运行的命令、退出码和这行输出记入 `project:demo`，给我回执 ID 和提交状态。」等 `canonical_effect` 为 `CANONICAL_COMMITTED` 再继续。若返回 `NONE_PENDING_HUMAN_REVIEW`，保留回执和 Candidate ID，交由获授权的审核者复核。可请客户端在同一项目调用 `emh_inspect(kind="receipt_candidate")` 查询该候选的状态。
2. **全新会话** — 用同一授权身份开一个空白会话，只问：「请用 EMH 搜索 `project:demo` 的 `firstcheck73`。上次运行了什么命令？退出码和那行输出是什么？请附记录来源。」把答案与第一步的实际结果核对；能查回相同内容并给出可核对的来源，这次验证就通过了。

To try this in English, record the command, exit code and one actual output line from `emh --help` under a unique search term. Once the receipt shows `CANONICAL_COMMITTED`, open a fresh session with the same authorized identity. Give it only the project ID and search term, then compare its answer and source with the original check.

## Requirements

- Python `>= 3.11`
- The gateway uses the Python MCP SDK 1.x API. The dev1 wheel installs a compatible SDK automatically. If you use the older dev0 wheel, install `mcp>=1.26,<2` in its virtual environment.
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

在已激活的环境中运行下列命令，直接安装 GitHub Release 提供的 Wheel 并检查 CLI。In the activated environment, install the release wheel and verify that the CLI prints its help.

```text
python -m pip install "https://github.com/a1114862730-web/Engineering-Memory/releases/download/v0.40.0.dev1/engineering_memory_hub-0.40.0.dev1-py3-none-any.whl#sha256=6687b15990806c8fbd4e4dd01d200f4b874f596714dbfbbf8129be811f6dc031"
python -m pip check
emh --help
```

To test the source in this checkout, run `python -m pip install .` in a fresh virtual environment. Run `python -B -m unittest discover -s tests` from the repository, then `python -B tests/test_public_journey.py --installed` to exercise the installed entry point using a disposable workspace and a real MCP client.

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

Keep this terminal open. The standalone command defaults to port `18790`; the managed lifecycle command defaults to `8790` and uses managed installation state. Connect to the address of the gateway you actually started. In this checkout, `emh discover --state-root "$ROOT\state"` shows the address configured for that standalone workspace (or use `--locator-path` if you specified a custom path). The published dev0 CLI can read the same address with PowerShell: `(Get-Content -Raw "$ROOT\state\run\discovery.json" | ConvertFrom-Json).gateway`. A locator describes configuration. A successful MCP handshake confirms a live connection.

> **Security boundary**: `--standalone-local-writes` applies ONLY to an Owner-authorized standalone workspace that is physically disjoint from any managed EMH installation. It never degrades a managed installation into standalone mode, and v1 standalone mode admits only `emh_submit_engineering_receipt` (high-impact `emh_memory_work` and `emh_relation_work` writes remain behind existing review boundaries).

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
2. **Check live write eligibility**: call `emh_write_contract` — the response separates the supported receipt format from `result.write_admission` (`writable`, `write_authority_source`, `admitted_write_tools`, `denial_reason_code`). Actual writes always re-verify authority, credentials, project bindings, and directory identities right before commit.
3. **Record a lesson**: call `emh_submit_engineering_receipt` using the example returned by `emh_write_contract`, populate it with your actual observation, and retain the submitted input. The executor role describes the work performed (for example, `OTHER` for a manual check). For a timeout or unknown delivery result, query under the same authenticated actor with the **entire original receipt unchanged**, including its project and `submission_key`, and set the separate `status_only` argument to `true`.
4. **Recall across sessions**: call `emh_recall(project_id="project:demo", query="...", intent="CURRENT_CONTEXT", include_history=True, include_provenance=True)` to retrieve prior lessons, subsequent corrections, and verifiable evidence.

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

### 4. Graceful Stop, Restart, and Recovery Verification

1. From a second Windows PowerShell terminal, set `$ROOT` to the same workspace used at initialization and create the stop file. You can also press `Ctrl+C` in the gateway terminal.

```powershell
$ROOT = Join-Path $HOME ".emh-workspace"
Set-Content -Path "$ROOT\state\run\gateway-stop.request" -Value "{}" -Encoding UTF8
```

2. After a clean exit (`exit code 0`), rerun the **entire startup command in step 2**, with the original state, install and resource paths, port, delegation mode and standalone-write flag.
3. Open a fresh client session with the same token. Verify the project binding and write admission again, then recall your unique term with provenance. Compare the result with the original command, output and record source. This checks recovery after an orderly process restart. Sudden power-loss durability remains `BEST_EFFORT_NOT_PROVEN`.

## Architecture

The default cold query validates and replays the journal. This checkout offers `--projection-restore` on `search`, `context` and `mcp-serve` for workspaces with an existing journal proof. A verified projection can replace event replay. Without a matching proof the engine still performs full validation. The current journal grows in one segment. Verifying the chain and projection still takes time as the workspace grows, so the option does not guarantee a faster startup. New standalone workspaces start without that proof.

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
