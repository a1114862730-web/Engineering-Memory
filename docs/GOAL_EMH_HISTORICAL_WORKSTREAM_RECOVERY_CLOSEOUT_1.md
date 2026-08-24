# GOAL-EMH-HISTORICAL-WORKSTREAM-RECOVERY-CLOSEOUT-1

## 文档定位

本文件是本 Goal 的 `Recovery Ledger / Closeout Record`。它只记录历史资产归属、已发生的受控收口证据和暂停边界；不是新规范、新架构、Canonical 事实源或后续建设授权。

记录时间：`2026-08-24T12:17:59+08:00`

## Goal 边界

- Goal：`GOAL-EMH-HISTORICAL-WORKSTREAM-RECOVERY-CLOSEOUT-1`
- 模式：单一 Recovery Goal；内部 Stage 不产生新 Goal。
- 目标：归档历史施工资产、恢复可控 Git 状态，并保留尚未裁决路线的原始证据。
- 未授权效果：push、Canonical mutation、Receipt 扩展、Candidate 创建、Evidence intake、migration execution、新能力开发、新 Goal 或路线扩展。

## Stage 状态

| Stage | 状态 | 证据 |
|---|---|---|
| Stage-1 Recovery inventory | `COMPLETE / READ_ONLY` | DeepSeek 只读盘点作为参考；Codex 以实时 Git 状态复核 |
| Stage-2 Classification | `APPROVED` | 用户批准 Bucket-A/B/C 分类与 Stage-3 严格边界 |
| Stage-3 Controlled closeout | `CLOSEOUT_UNITS_COMMITTED` | 下列四个精确 commit；本文件是最终状态记录单元 |
| Stage-4 Mainline recovery | `NOT_STARTED` | 本轮未授权确定或启动下一建设路线 |
| Stage-5 Final Goal close | `NOT_STARTED` | 须以后续明确裁决与实时验收为准 |

## 基线与盘点纠偏

Stage-3 开始时机器基线：

- branch：`master`
- HEAD：`dde76424b3635ee49bd15439a91dcbfae6068124`
- tracked modified：6 个文件
- untracked：25 个文件
- dirty 文件总数：31
- `docs/genesis-bootstrap/`：7 个文件，不是早期盘点文字中的 6 个
- `UNIT_RUNTIME_0822`：9 路径原子单元

## Bucket-A：已验证并收口

### UNIT_RUNTIME_0822

精确 9 路径：

- `console/console_runtime/bootstrap.py`
- `console/console_runtime/receipt_producer.py`
- `console/console_runtime/actor_registry.py`
- `console/console_runtime/mcp_server.py`
- `console/emh.py`
- `docs/EMH_BOOTSTRAP_V1.md`
- `docs/contracts/RECEIPT_PRODUCER_V1.md`
- `tests/console/test_receipt_producer.py`
- `tools/produce_emh_receipt.ps1`

Git closeout：`1c2394ac650ad6ab4582316cda86afa331972a68`

### UNIT_TEST_HYGIENE

精确 2 路径：

- `.gitignore`
- `tests/ingestion/test_git_file_adapter.py`

Git closeout：`be8ed848473c6114900eeaea5396fd0bd34b7de2`

### 正式测试证据

命令：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "D:\Engineering-Memory\tools\run_tests.ps1" -Python "D:\Engineering-Memory\.venv\Scripts\python.exe" -Suite full
```

结果：exit `0`。

- 前置 ingestion unittest：53 tests，`OK`
- targeted pytest：9 passed
- full ingestion unittest：202 tests，`OK`
- full runtime unittest：266 tests，`OK`
- full console/MCP pytest：176 passed，2 warnings
- Canonical Schema：31/31 valid PASS；30/30 invalid REJECTED；5/5 temporal PASS；47/47 special PASS
- Goal-0：31/31 checks PASS
- Read Model release validation：`pass: true`
- CLI help gates：PASS

历史无效入口 `-Suite ingestion` 未被用作 PASS 依据。

## Bucket-B：已归档资产

### Genesis approved bytes

7 个文件均在提交前重新计算 SHA-256，并与批准包内绑定值一致；未修改内容。

| 文件 | SHA-256 |
|---|---|
| `BOOTSTRAP_RECEIPT.json` | `fa1229c9246108a28a67d07b1a374c1bbf47666c48e508aa6250f93ef2904ff6` |
| `EVIDENCE_MAPPING.md` | `cd62db5f6d8e885426cc98768c057a2fb965cb2b803b92f33c536720239482e8` |
| `GENESIS_CANDIDATE.json` | `06bd4b7d4af7c28414981975e00440b5acf35965d1a5e4f66ac5a7517098c1a9` |
| `REVIEW_PACKET.json` | `b5b22a9a96decfc45f63ffee5669454c459443728b3268e121065f47a0047332` |
| `ROOM_CANDIDATE.json` | `48074d128b89e79a4de56f73c22e7abf2a66d5be6fec06577adf3ce1e3e6ec1a` |
| `SECURITY_INCIDENT_CANDIDATE.json` | `70cdc258ad45c576d1ea7fe7b2970a641e87e726b9d25dbd48a459de58924018` |
| `SUPERSEDES_CANDIDATE.json` | `fd896734fe1639c17ccdd4a0f119a1ce5fcf919166f9f0d12ea02ffb4a39d453` |

Git closeout：`c157dcd94ec248450fcf65408a0a21410cf951d7`

普通完成文档 `README.md` 与 `docs/contracts/EMH_OPERATIONAL_GOAL_TRACKING_V1.md` 随历史资产归档 commit 收口：`e4d0ee121b398ab7dacf9145b533baaef905083d`。

## Bucket-C：冻结资产

统一状态：

```text
PAUSED
WAITING_RESUME
NOT_CURRENT_ROUTE
```

冻结路径：

- `docs/EMH_ENGINEERING_HISTORY_MODEL_V1.md`
- `docs/GOAL_EMH_CHATGPT_BRAIN_CONNECTION_LANDING_1_ACCEPTANCE.md`
- `docs/contracts/EMH_HUMAN_CONFIRMATION_BRIDGE_V1.md`
- `docs/contracts/EMH_HISTORY_MIGRATION_INTAKE_PREFLIGHT_V1.md`
- `docs/migration-pilot/CLAIM_MAPPING_DRAFT.md`
- `docs/migration-pilot/EVIDENCE_INVENTORY.md`
- `docs/migration-pilot/INTAKE_AUTHORIZATION.yaml`
- `docs/migration-pilot/MAT011_SANITIZATION_RECORD.yaml`
- `docs/migration-pilot/MIGRATION_MANIFEST.yaml`
- `docs/migration-pilot/REVIEW_PACKET_DRAFT.md`
- `docs/migration-pilot/materials/MAT-011-SANITIZED.md`

这些文件以原有状态归档于 `e4d0ee121b398ab7dacf9145b533baaef905083d`。归档没有推进 review、intake、Candidate、Canonical 或 migration，也不表示其中提案已获裁决。

## 非效果声明

Stage-3 没有执行：

- Git push
- Canonical、Journal 或数据库写入
- Receipt 生成或提交
- Candidate 创建、review 或 approve
- Evidence intake 或 migration
- Runtime 新能力、接口或架构扩展
- 新 Goal 或新路线创建

## 最终关闭条件

本 Recovery Goal 只有在以下条件均有实时证据时才能进入 Stage-5：

- Git worktree 无未归属 dirty 或 untracked 文件
- 所有暂停资产仍保持 `PAUSED / WAITING_RESUME / NOT_CURRENT_ROUTE`
- 当前主线与下一授权 Goal 由用户/ChatGPT 明确裁决
- 没有 push、Canonical、Receipt、Candidate、intake、migration 或新路线越权效果
- 最终审计记录 commit 后 status、diff、测试证据与残余 dirty

任何后续恢复必须回到本 Goal 的既有 Bucket 与授权门，不得把暂停资产自动激活。
