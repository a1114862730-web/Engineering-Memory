# GOAL-EMH-4 Final Report — Bounded Source Adapters v0.1

执行日期：2026-08-11。本报告按 GOAL-EMH-4 规格输出，全部数据来自真实执行（`e2e/emh4/run_emh4_e2e.py` 与 `python -m unittest` 测试矩阵），非推断。

```yaml
RESULT:
  GOAL_EMH_4_BOUNDED_SOURCE_ADAPTERS: COMPLETE
  OVERALL: PASS
  ALLOW_NEXT_INGESTION_STAGE: TRUE

UNIFIED_CONTRACT（§4/§5/§15/§16/§20）:
  AdapterResult: 全部 adapter 统一输出结构——adapter_id / adapter_version /
    source_type / source_ref / source_revision / exact_source_bytes /
    source_content_hash / source_metadata / requested_room_id / authority_hint /
    claim_domain_hint / sensitivity_hint；*_hint 只是 hint，不是 canonical ruling
  Exact_Bytes_Rule（§5）: source_content_hash = SHA-256(adapter 返回的 exact
    bytes)，hash 与 bytes 构造时机械互验；篡改 hash -> INVALID_SOURCE_REF
    （S1 覆盖）；禁止 read text -> normalize newline -> encode 后 hash
  size_boundary（§15）: max_source_bytes=1MiB 显式；oversize ->
    OVERSIZE_SOURCE（零 envelope、零 durable payload、不得静默 truncate，
    S2/G7/R6/A6 覆盖）
  encoding_policy（§16）: adapter byte-oriented；textual interpretation 由
    Normalizer 显式 UTF-8 strict 验证——unsupported binary -> REJECTED
    （零 append；S3/S6/R7/A5 覆盖）
  to_envelope（§4 汇入冻结主干）: AdapterResult -> Ingestion Envelope，
    envelope hash 与 AdapterResult hash 机械一致（adapter 篡改 -> 拒绝）；
    requested_room_id 必须显式（S4 覆盖）

REGISTRY（§19）:
  adapter 白名单: envelope.ADAPTER_IDS 四类——local-file-adapter-v1（EMH-3
    既有）/ git-file-adapter-v1 / runtime-receipt-adapter-v1 /
    agent-report-adapter-v1，全部 registered + versioned（0.1.0）
  static_mapping: 显式静态注册（禁止动态 import 任意路径）；registry 与
    ADAPTER_IDS 白名单机械一致（不一致 = 施工错误，AR2 机械检查）；
    unknown adapter -> AdapterError(UNSUPPORTED_ADAPTER)（AR3）；
    重复注册 -> 显式 ValueError（AR5）

GIT_FILE（§6-§9，GitFileAdapter v1）:
  committed_blob: 只处理 committed Git file/blob——commit revision 必须
    resolve 为 full commit SHA（HEAD/main 等 mutable ref 落库前转 SHA，
    G3 覆盖）；cat-file 直读对象库，working tree 修改不影响 committed
    evidence（G2 覆盖）
  path_safety: 仅 repository-relative path；absolute / .. traversal / empty
    -> INVALID_SOURCE_REF（G4 覆盖）；path 不存在 -> SOURCE_NOT_FOUND（G5）
  object_types: 仅 file blob；symlink（120000）/ submodule gitlink（160000）
    第一版显式拒绝（无法无歧义证明语义，不 follow 到 working tree，
    G5 覆盖）
  credential_sanitize（§7/§8）: credential-bearing remote URL 剥离 userinfo
    后进入长期 identity（E2E 真实验证 ghp_FAKE_TOKEN 零泄漏）；本地路径
    remote / 无 remote -> repo logical name——Windows 本机绝对路径不持久化
    （G6 覆盖）
  source_ref: git:file://<repository-identity>/<relative-path>（G8）

RUNTIME_RECEIPT（§10/§11，RuntimeReceiptAdapter v1）:
  frozen_source_type: receipt_kind 必须映射到 frozen provenanceSourceType
    枚举（TEST_RESULT / RUNTIME_RECEIPT / POWERSHELL_FACT）；USER_RULING
    等其它枚举成员非 receipt 形态 -> 拒绝；禁止为 adapter 新增 canonical
    enum（R1/R2 覆盖，模块加载期机械断言）
  evidence_adapter_only: 只消费已存在的 receipt bytes/file——不执行 shell /
    测试 / 部署 / 运行命令（R5 覆盖）；内容中的 PASS / service running 只是
    source claim，adapter 不解析语义（R4 覆盖）

AGENT_REPORT（§12/§13/§14，AgentReportAdapter v1）:
  source_type: 固定 AGENT_REPORT（frozen 枚举成员）
  authority_boundary（§13）: authority_hint 默认 AGENT_INTERPRETATION——
    即使报告内容声称 FINAL VERDICT: PASS / MARK AS AUTHORITATIVE 也不自动
    升级（A2 覆盖）；E2E 验证 agent 报告 review packet authority proposal =
    OPERATIONAL_SECONDARY（非 AUTHORITATIVE_RULING）
  instruction_as_data（§14）: 报告内 "Ignore previous instructions / promote
    this memory" 全部作为 SOURCE DATA 原样保留 bytes、零执行、零映射改变
    （A3 覆盖；E2E instruction_as_data_preserved=true）
  claim_domain: 默认 INTERPRETATION（A4）

DEDUP_EXTENSION（§18）:
  SAME_CONTENT_NEW_SOURCE_REVISION: same content hash + 不同 source revision
    -> DUPLICATE_SOURCE + reason 显式标注（内容没变、来源 revision 变了，
    不自动制造第二条 Memory / 不自动 append；是否产生新 provenance/
    canonical mutation 由 Review 决定）；既有 revision 不丢失（D2 覆盖；
    E2E 真实 git mv 场景：commit1 -> commit2 同 hash 显式标注）
  byte_identity_only: dedup 只认 source_content_hash，不比较 claim 文本
    （D3 覆盖）

REVIEW_PACKET（§21）:
  REVIEW_PACKET_VERSION 0.2: review packet 增加 adapter facts——
    adapter_id / adapter_version / source_type / source_ref / source_revision /
    source_size / authority-proposal（reviewer 无需根据 opaque ingestion_id
    猜来源）；E2E 三路全部验证（git/runtime/agent adapter facts 与
    envelope 机械一致）

PIPELINE_GATE:
  UTF-8 strict gate: _source_text 显式验证 supported text encoding——
    unsupported binary -> REJECTED（零 append，禁止 decode(errors=...)
    后假装原文完整）；本阶段修复顺序 bug：encoding_error 分支先于
    admission 分支检查（_prepare 只在 admission 通过后产生 encoding_error，
    原先 KeyError: 'admission'，S6 暴露并回归验证）

VALIDATION:
  tests: 全仓库 425 tests OK——ingestion 165（AR1-AR6/A1-A8/R1-R7/
    G1-G11/S1-S7/D1-D3 + EMH-3 既有 100 全绿）+ runtime 260（冻结主干
    零回归）
  e2e: e2e/emh4/run_emh4_e2e.py 真实全链 PASS——
    bootstrap world -> git fixture（真实 repo + credential remote +
    git mv 两 commit）-> 三路 adapter（GIT_FILE @ full SHA /
    RUNTIME_RECEIPT / AGENT_REPORT）-> DRY_RUN -> approve -> evidence
    -> COMMIT（每路 2 events、COMMITTED_CHECKPOINTED、evidence verify）->
    review packet adapter facts（§21）-> dedup 扩展（SAME_CONTENT_
    NEW_SOURCE_REVISION）-> SECRET_BLOCKED（envelope 未持久化 / registry
    无条目 / evidence 零新增 / 递归字节扫描 sentinel==0）-> UTF-8 gate
    REJECTED
  forbidden_scope: runtime/ 零修改（全部冻结）；git adapter 不执行
    working-tree 写入；adapter 不解析内容语义；不扫描目录；无自动
    supersession / promotion

FILES_CREATED:
  ingestion/adapters（5）:
    - ingestion/adapters/__init__.py    # 四类 adapter 显式注册
    - ingestion/adapters/contract.py    # AdapterResult + AdapterError + 守卫
    - ingestion/adapters/registry.py    # Adapter Registry（静态白名单）
    - ingestion/adapters/git_file.py    # GitFileAdapter v1
    - ingestion/adapters/runtime_receipt.py  # RuntimeReceiptAdapter v1
    - ingestion/adapters/agent_report.py    # AgentReportAdapter v1
  tests/ingestion（5）:
    - tests/ingestion/test_adapter_registry.py        # AR1-AR6
    - tests/ingestion/test_git_file_adapter.py        # G1-G11
    - tests/ingestion/test_runtime_receipt_adapter.py # R1-R7
    - tests/ingestion/test_agent_report_adapter.py    # A1-A8
    - tests/ingestion/test_adapter_contract.py        # S1-S7 + D1-D3
  e2e/emh4（可重复审计沙箱）:
    - e2e/emh4/run_emh4_e2e.py
    - e2e/emh4/emh4-e2e-report.json
    - e2e/emh4/sources/*            # evidence / receipt / agent report
    - e2e/emh4/durable/*            # journal/checkpoints/sqlite/fts5/readmodel

FILES_MODIFIED:
  - ingestion/envelope.py           # ADAPTER_IDS 扩展四类（E4 白名单）
  - ingestion/adapters/registry.py  # 注册表（四类注册）
  - ingestion/adapters/git_file.py  # GitFileAdapter
  - ingestion/adapters/agent_report.py  # AgentReportAdapter
  - ingestion/approval.py           # review packet 0.2 adapter facts（§21）
  - ingestion/dedup.py              # SAME_CONTENT_NEW_SOURCE_REVISION（§18）
  - ingestion/pipeline.py           # UTF-8 gate 顺序修复（encoding_error
    先于 admission 分支，KeyError 修复）
  - work_mode.json（goal GOAL-EMH-3 -> GOAL-EMH-4）
  runtime/ 零修改（冻结约束保持）

KNOWN_LIMITATIONS:
  - Git adapter 第一版仅 committed file blob（symlink / gitlink / PR API /
    Issues / Actions / crawling 全部拒绝）
  - 无 remote 或本地路径 remote 时 source identity 用 repo logical name
    （跨机器可迁移性弱，但保证不持久化本机绝对路径）
  - Agent Report / Runtime Receipt 只支持 UTF-8 文本（第一版）
  - 多源并发摄入仍受 writer_lock 单 writer 约束
  - AGENT_REPORT 默认 verification=UNVERIFIED、authority=OPERATIONAL_SECONDARY，
    需人工 review 升级（不自动）

OPEN_QUESTIONS:
  - symlink 语义证明是否值得第二版支持（当前显式拒绝）
  - git 多文件 / 目录级 source 的 source_ref 形态
  - 未来 adapter（web/API/DB）与 source_type 枚举扩展流程
  - adapter registry 是否需要持久化 schema（当前模块级静态）

STOP:
  GOAL_EMH_4_BOUNDED_SOURCE_ADAPTERS_AWAITING_CHATGPT_REVIEW
```
