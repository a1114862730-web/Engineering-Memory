# Engineering Memory Hub (EMH)

换一个 AI 或新开一个会话，还能查清「上次为什么这样改」吗？用 EMH 把项目决策、检查结果和依据保存在本机。下次让有权访问同一项目的 AI 通过 MCP 查回记录，并指出答案来自哪里。

EMH gives AI tools a local project memory. Record a decision and its evidence once, then ask an authorized MCP client in a fresh session what the team decided and why.

[下载开发预发布版 · Download v0.40.0.dev0](https://github.com/a1114862730-web/Engineering-Memory/releases/tag/v0.40.0.dev0) · [安装 · Install](#installation) · [第一次验证 · First recall](#first-recall)

## First recall

先按[安装步骤](#installation)和 [Quickstart](#quickstart) 建好本地 `project:demo`，连接有该项目写入权限的 MCP 客户端。选一个只用于本次验证的检索词，替换下例中的 `firstcheck73`。

1. **当前会话** — 在刚安装 EMH 的环境里运行 `emh --help`，记下退出码并复制一行实际输出。把两者交给 AI：「先检查 EMH 写入权限，再把命令、退出码和这行输出记入 `project:demo`，检索词用 `firstcheck73`。请给我回执 ID 和提交状态。」等回执中的 `canonical_effect` 为 `CANONICAL_COMMITTED` 再继续；`NONE_PENDING_HUMAN_REVIEW` 表示记录还在等审核。
2. **全新会话** — 用同一授权身份开一个空白会话，只问：「请用 EMH 搜索 `project:demo` 的 `firstcheck73`。上次运行了什么命令？退出码和那行输出是什么？请附记录来源。」把答案与第一步的实际结果核对；能查回相同内容并给出可核对的来源，这次验证就通过了。

To try this in English, record the command, exit code and one actual output line from `emh --help` under a unique search term. Once the receipt shows `CANONICAL_COMMITTED`, open a fresh session with the same authorized identity. Give it only the project ID and search term, then compare its answer and source with the original check.

## Requirements

- Python `>= 3.11`
- Runtime dependencies declared in `pyproject.toml` (`cryptography`, `fastapi`, `httpx`, `jsonschema`, `mcp`, `pydantic`, `referencing`, `uvicorn`, and `pywin32` on Windows).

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
python -m pip install "https://github.com/a1114862730-web/Engineering-Memory/releases/download/v0.40.0.dev0/engineering_memory_hub-0.40.0.dev0-py3-none-any.whl#sha256=9738b7bec3e6a98c763bd969d9f95b26495b453f8b7f6fb2012e28d8192aa4d5"
emh --help
```

<a name="quickstart"></a>

## Quickstart: Private Local Workspace, Startup, Authorized Write & Recall, and Restart Recovery

All runtime state is stored externally inside a **user-private directory** (for example `$HOME\.emh-workspace` on Windows or `~/.emh-workspace` on Linux/macOS)—never inside the installed package and never inside a shared cross-user temp directory.

### 1. Initialize a User-Private Workspace and Explicitly Enable Standalone Local Writes

Generate a fresh random Owner credential locally (never reuse a hardcoded example token) and pass it via `stdin`:

```powershell
# Windows PowerShell (on Linux/macOS use $HOME/.emh-workspace and openssl rand -hex 24)
$ROOT = Join-Path $HOME ".emh-workspace"
$OWNER_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(24))"
New-Item -ItemType Directory -Force -Path "$ROOT\install", "$ROOT\resource" | Out-Null

$OWNER_TOKEN | emh setup init `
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

> **Security boundary**: `--standalone-local-writes` applies ONLY to an Owner-authorized standalone workspace that is physically disjoint from any managed EMH installation. It never degrades a managed installation into standalone mode, and v1 standalone mode admits only `emh_submit_engineering_receipt` (high-impact `emh_memory_work` and `emh_relation_work` writes remain behind existing review boundaries).

### 3. Authorized Write, Correction, and Authenticated Recall

Connect any MCP Streamable HTTP client to `http://127.0.0.1:18790/mcp` with `Authorization: Bearer <your-generated-token>`:

1. **Unauthenticated requests fail closed**: calling `emh_actor_context` or `emh_recall` without a valid Bearer token returns `ACTOR_CREDENTIAL_REQUIRED` (and an unrecognized or revoked token returns `ACTOR_CREDENTIAL_INVALID` / `ACTOR_DISABLED`).
2. **Check live write eligibility**: call `emh_write_contract` — the response separates the supported receipt format from `result.write_admission` (`writable`, `write_authority_source`, `admitted_write_tools`, `denial_reason_code`). Actual writes always re-verify authority, credentials, project bindings, and directory identities right before commit.
3. **Record a lesson and a later correction**: call `emh_submit_engineering_receipt` with `producer_input_version: "EMH_RECEIPT_PRODUCER_INPUT_V1"`. If a call times out or its outcome is unknown, query with `status_only=True` using the exact same `submission_key` instead of blindly resubmitting.
4. **Recall across sessions**: call `emh_recall(project_id="project:demo", query="...", intent="CURRENT_CONTEXT", include_history=True, include_provenance=True)` to retrieve prior lessons, subsequent corrections, and verifiable evidence.

### 4. Graceful Stop, Restart, and Recovery Verification

1. Request a graceful shutdown by creating the stop-file inside the workspace run directory (or pressing `Ctrl+C`):

```powershell
Set-Content -Path "$ROOT\state\run\gateway-stop.request" -Value "{}" -Encoding UTF8
```

2. Confirm the gateway process exits cleanly (`exit code 0`), then start `emh mcp-serve` again against the exact same `--state-root`.
3. Re-authenticate (including from a second authorized AI actor bound to `project:demo`) and call `emh_recall`: previously committed records and corrections remain durable and retrievable across restarts, while actors bound only to a different project cannot read `project:demo`.

## Architecture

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

- **Local-first & loopback-only**: the MCP gateway binds exclusively to loopback (`127.0.0.1`).
- **Two explicit, non-degrading write-authority sources**: managed installations enforce strict artifact-manifest & generation convergence; standalone local workspaces require explicit Owner opt-in, owner-private directory ACLs, and live directory-identity verification.
- **Zero-footprint secret rejection**: detected secrets fail closed before canonical persistence.
- **Reproducible read models**: derived SQLite/FTS5 projections are rebuildable from the Canonical Journal and verified by the Publish Gate.

## License

Licensed under the **Apache License, Version 2.0**. See [`LICENSE`](LICENSE) for the full license text and [`THIRD_PARTY_NOTICES.txt`](THIRD_PARTY_NOTICES.txt) for third-party dependency notices (including `certifi` under `MPL-2.0`).
