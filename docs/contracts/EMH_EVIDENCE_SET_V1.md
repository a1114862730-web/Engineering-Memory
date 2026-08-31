# EMH Evidence Set V1

> Contract Version: `EMH_EVIDENCE_SET_V1`
> Status: `FORMAL EVIDENCE CONTRACT`
> Scope: binary-safe single-object intake and manifest-only multi-object mapping
> Authority: Evidence only; no Receipt, Candidate, Canonical, Room, Relation, approval, or publication effect

本合同为既有 `EvidenceStore` 增加二进制安全的单对象 intake，并定义多个既有 evidence object 的逻辑映射。它不创建第二套 Archive、附件库或 raw-byte store，不修改 Canonical Schema，也不授权 Receipt/Candidate/Canonical 写入。

## 1. 唯一字节层

原始字节的唯一权威存储继续是既有 `EvidenceStore`：

```text
evidence/<lowercase-sha256>/source.bin
evidence/<lowercase-sha256>/meta.json
```

`source.bin` 保存被接受的 exact original bytes。目录名与 `source.bin` 的 SHA-256 必须相同；`meta.json` 是该对象的完整性与首次 intake provenance companion，不是另一份事实或成员映射。

禁止创建或使用以下并行字节层：

```text
raw/<duplicate-bytes>
support-bundle/<duplicate-bytes>
attachments/<duplicate-bytes>
```

Evidence Set 不保存、复制、压缩、编码或转换 member bytes。一个 set 只引用已经存在的 EvidenceStore 对象。

## 2. 二进制安全单对象 Intake

二进制 intake 必须直接把 source file 的 bytes 流式写入既有 EvidenceStore，不经 UTF-8 decode、文本 Normalizer 或 base64 Envelope。该入口是 EvidenceStore 的受控扩展，不注册新的 Envelope adapter，也不改变现有文本 intake。

每次 intake 必须显式提供：

```yaml
path: local operation input only
expected_sha256: optional lowercase-or-uppercase SHA-256 guard
media_type: required
logical_name: required
classification: required
source_locator_sanitized: required
```

规则如下：

1. source 必须存在、可读且为 regular file；symlink、junction 或其他 reparse source fail closed；
2. 使用同一已打开 file handle 分块复制并同时计算 SHA-256，禁止先 hash 路径、再按路径重新读取；
3. 不进行 newline conversion、image reencode、executable rewrite 或任何内容转换；
4. `expected_sha256` 存在时，必须在最终对象可见前与复制所得 hash 比较；不一致时不得创建对象；
5. source 在复制期间发生 identity、size 或 modification-time 变化时 fail closed；
6. source file 永不因 intake 被删除、移动或修改；
7. 写入先在 EvidenceStore 内形成包含 `source.bin` 与 `meta.json` 的完整 staging object，再原子发布到最终 hash 目录；任何 pre-publish validator 返回后，必须重新计算 staged `source.bin` 的 SHA-256 与 size，并与原始 streaming 结果严格相等；失败不得发布，也不得留下可见的 partial 或 corrupt object；
8. 最终对象已经存在时，只允许严格验证后的幂等复用，绝不覆盖既有 bytes 或 meta；object directory、`source.bin` 与 `meta.json` 必须以不跟随链接的方式证明为 EvidenceStore root 内的真实 directory/regular file，symlink、junction 或其他 reparse point 一律拒绝；publish-collision 路径适用同一验证；任何 hash、size、immutability、schema 或 meta identity 冲突均 fail closed；
9. `media_type`、`logical_name`、`classification` 与 `source_locator_sanitized` 必须先通过闭集、长度、路径与 secret gate。它们不得成为 raw-byte identity；Evidence Set member 才是其长期逻辑映射。

`meta.json` 必须是无 duplicate keys、非有限数字或 trailing content 的 UTF-8 JSON object，并验证 required core fields、digest、actual size、immutability 与 store ownership。由本合同创建且带 `object_origin` 的新对象必须使用 exact `UTF8(JCS(meta) + "\n")`。历史 envelope `0.1` meta 为兼容既有 EvidenceStore，只接受冻结的 exact `UTF8(JCS(meta) + "\n")` 或 `UTF8(JCS(meta) + "\r\n")`；不得改写既有 meta，也不得把 pretty-print、任意 whitespace 或其他非规范表示当作 legacy。

大文件必须保持 streaming；实现不得为了 intake 29 MB 等普通诊断二进制而同时构造原始 bytes、base64 payload 与解码副本。

## 3. Evidence Set 角色

Evidence Set 是 manifest-only 的逻辑多对象映射：

```yaml
role: LOGICAL_MULTI_OBJECT_MAPPING_ONLY
member_bytes_embedded: false
member_bytes_copied: false
member_identity: existing EvidenceStore SHA-256
```

Set manifest 自身是 UTF-8 规范 JSON bytes，并作为一个普通 EvidenceStore object 保存。其 `evidence_set_id` 等于该 manifest object 的 content SHA-256。Set 不拥有另一份 raw bytes，也不改变 member object 的 identity、provenance、authority 或生命周期。

Evidence Set 不是：

- Canonical entity 或 Canonical Schema；
- Receipt、Candidate、Review Packet 或 Human Approval；
- Evidence Package 的替代 authority；
- 附件上传平台、外部 Support submission 或 publisher；
- 第二个 Archive、数据库、Ledger、index 或 writer。

## 4. Manifest 闭集

Manifest 顶层字段必须且只能是：

```yaml
evidence_set_version:
set_type:
project_id:
goal_id:
title:
members:
```

V1 固定值：

```yaml
evidence_set_version: EMH_EVIDENCE_SET_V1
set_type: EXTERNAL_SUPPORT_EVIDENCE
```

每个 `members[]` 对象必须且只能包含：

```yaml
artifact_id:
logical_name:
evidence_sha256:
size_bytes:
media_type:
classification:
transform:
support_attachment_eligible:
observed_at:
source_locator_sanitized:
```

字段规则：

- `artifact_id` 是 bounded ASCII identifier，并在 set 内唯一；
- `logical_name` 是 bounded、非空、无控制字符的显示名；
- `evidence_sha256` 是 64 位 lowercase hex，必须引用既有 EvidenceStore object；
- `size_bytes` 是非负 JCS safe integer；bool 不得冒充 integer；
- `media_type` 是显式、bounded 的标准 media type；
- `classification` 是显式、bounded 的 evidence classification token；
- `transform` 在 V1 中固定为 `NONE`；任何 sanitized 或 derived bytes 必须先成为具有自身 SHA-256 的独立 EvidenceStore object；
- `support_attachment_eligible` 必须是 JSON boolean；
- `observed_at` 是调用方显式提供、带 timezone 的 RFC3339 timestamp；序列化不得自行生成时间；
- `source_locator_sanitized` 必须通过第 7 节 gate。

未知字段、缺失字段、未知版本、错误 primitive type、空 members 或超出 bounded member limit 均 fail closed。V1 不定义 alias 字段，因此重复 `evidence_sha256` 一律拒绝；如未来需要 alias，必须通过新合同版本显式增加，不能借 unknown field 绕过闭集。

Manifest 不包含 `evidence_set_id`。把自身 digest 写入 manifest 会形成递归 identity；set ID 只能作为 manifest object 写入完成后的派生返回值。

规范结构示例：

```json
{
  "evidence_set_version": "EMH_EVIDENCE_SET_V1",
  "set_type": "EXTERNAL_SUPPORT_EVIDENCE",
  "project_id": "project:engineering-memory",
  "goal_id": "GOAL-...",
  "title": "Bounded external support evidence",
  "members": [
    {
      "artifact_id": "artifact-01",
      "logical_name": "Sanitized trace",
      "evidence_sha256": "<64 lowercase hex>",
      "size_bytes": 0,
      "media_type": "application/x-ndjson",
      "classification": "SANITIZED_CONTROL_PLANE_TRACE",
      "transform": "NONE",
      "support_attachment_eligible": true,
      "observed_at": "2026-01-01T00:00:00+08:00",
      "source_locator_sanitized": "<OS_TEMP>/bounded/trace.jsonl"
    }
  ]
}
```

示例中的 `<64 lowercase hex>` 只是合同占位符，不是合法可写 manifest 值。

## 5. 确定性序列化与 Set Identity

序列化顺序固定为：

1. 完整验证顶层与 member 闭集；
2. 把 `evidence_sha256` 规范为 lowercase；
3. 按 `artifact_id` 升序排列 members；
4. 使用既有 RFC 8785 JCS `canonical_json(normalized_manifest)`；
5. 追加一个且仅一个 LF（byte `0x0A`）；
6. 以 UTF-8 编码形成 exact manifest bytes；
7. 对 exact manifest bytes 计算 SHA-256。

定义：

```text
manifest_bytes = UTF8(JCS(normalized_manifest) + "\n")
evidence_set_id = lowercase_hex(SHA256(manifest_bytes))
```

尾部 LF 属于 hash preimage。不得用不含 LF 的 JCS digest 冒充 `evidence_set_id`。JCS 只规范 object keys，不重排 array；因此 members 的显式 `artifact_id` 排序是 identity 合同的一部分。

相同规范输入必须生成 byte-identical manifest 与相同 set ID。`created_at`、随机 ID、当前时间、运行时路径或不稳定遍历顺序不得进入序列化。

## 6. 全成员先验证

Evidence Set manifest 只有在所有成员已经存在且逐项验证通过后才能写入 EvidenceStore。每个成员至少验证：

```yaml
object_exists: true
directory_name_equals_evidence_sha256: true
object_directory_real_and_non_reparse: true
source_bin_regular_file: true
source_bin_non_reparse: true
stored_sha256_equals_evidence_sha256: true
stored_size_equals_size_bytes: true
meta_present_and_valid: true
meta_json_regular_and_non_reparse: true
meta_json_closed_canonical_representation: true
meta_content_hash_matches: true
meta_size_matches: true
meta_immutable: true
```

`has(hash)`、文件名存在或 meta 声明均不足以证明成员有效；验证必须重新读取 stored bytes 并计算 hash/size。任一成员缺失或损坏时，结果分别保持 `MISSING_MEMBER_OBJECT`、`MEMBER_OBJECT_HASH_MISMATCH`、`MEMBER_OBJECT_SIZE_MISMATCH` 或 `MEMBER_OBJECT_META_INVALID`，且不得写 manifest object。

固定创建顺序：

```text
validate closed manifest
  -> verify every member object
  -> serialize canonical manifest bytes
  -> store manifest as one normal EvidenceStore object
  -> reload exact manifest bytes
  -> validate and verify every member again
  -> return evidence_set_id and completeness=true
```

读取 Evidence Set 时也必须重新验证 manifest identity 与所有 member refs。Manifest object 存在不等于其成员当前完整；验证失败时不得声称 set complete。

如果第 N 个 raw member intake 失败，之前已成功写入的单对象可以保留，因为它们各自是合法内容寻址对象；但不得创建 manifest，也不得报告完整 Evidence Set。这不是 raw-byte rollback transaction。

## 7. Locator、Secret 与附件安全门

`source_locator_sanitized` 只允许可移植 locator。文件 locator 应使用以下占位符和 `/` 分隔符：

```text
<USER_HOME>/...
<OS_TEMP>/...
<PROJECT_ROOT>/...
```

受控非文件 locator 可以使用明确的 `urn:emh:...` 或 `content-ref:sha256:<lowercase-hash>`。以下内容必须拒绝，不能在 Evidence Set 层自动猜测或改写：

- Windows drive absolute path，包括 `C:\...` 与 `C:/...`；
- UNC、network share 或 `file://` URI；
- POSIX user-home absolute path；
- 反斜杠、`..` path segment、NUL 或控制字符；
- 未占位的本地用户名或 user-home segment。

完整 normalized manifest 必须在序列化和写入前通过结构化 secret 扫描。扫描覆盖 keys 与全部 string values，并对 credential、token、Authorization、Cookie、private key、credential-bearing URL、本地用户名的结构化归属形态与本地绝对路径形态 fail closed。除原始字符串外，检测必须使用 bounded Unicode NFKC 与 percent-decoded comparison views，以关闭 Unicode compatibility、forward-slash Windows path 与 encoded marker 绕过；这些 comparison views 只用于判定，不得改写 durable manifest。

OAuth `state`、`nonce`、`code_challenge` 等词只有在 query/form/assignment 或 token-like value 等结构化敏感上下文中才阻断。普通 prose，例如 `State: stable`、`the system state is healthy` 或 `nonce handling was reviewed`，不得仅因关键词存在而误判。Credential Manager 名称、target/value assignment 与其他 credential-carrier marker 必须拒绝，但普通讨论 credential policy 的 prose 不自动等于 credential material。

所有失败诊断只能返回 bounded error code、safe structural location、类型、长度或计数，禁止返回命中原文。该零原文规则先于 closed-field、duplicate-member、member-resolution 与 secret 检查：unknown key、重复 `artifact_id`、重复 digest 或其他调用方字符串均不得在异常文本中回显。

Closed fields 与 bounded string limits 同时禁止 `raw`、`bytes`、`payload`、`base64`、header、environment 或 command-line 内容进入 manifest。任何 raw member bytes 都只能存在于其 EvidenceStore `source.bin` 中。

PE attachment gate 同时检查声明与实际 bytes：

```text
media_type == application/vnd.microsoft.portable-executable
OR source.bin has PE/MZ signature
    => support_attachment_eligible must be false
```

调用方把 executable 错标为其他 media type 不能绕过该规则。`support_attachment_eligible=true` 只表示该 evidence object 可进入后续独立复核的最小附件候选集，不表示已批准外发或已经提交给任何支持渠道。

## 8. Idempotency、冲突与无重复字节

相同 member bytes 重跑只能复用同一个 `evidence/<sha256>/` 对象。相同规范 manifest 重跑只能复用同一个 manifest object 和相同 `evidence_set_id`。不得因重跑创建 suffix directory、复制 raw bytes、改写既有 meta 或生成新的时间戳 identity。

同 hash 既有对象出现 bytes/meta 冲突时必须返回 `CONFLICT`，不得修复、覆盖或把 incoming metadata 静默写入。多个逻辑角色需要引用相同 bytes 时，V1 set 内仍拒绝重复 hash；跨 set 的新逻辑映射只存在于各自 manifest，不复制或改写 raw object。

Evidence Set 的完整性状态是机械验证结果，不是 authority 结论：

```yaml
evidence_set_complete: true | false
canonical_effect: false
receipt_created: false
candidate_created: false
support_submission_performed: false
```

## 9. 非授权与实现边界

实现或创建 Evidence Set 不授权：

- 修改 `schema/v0.1/**`、Canonical Journal、Checkpoint、Recall 或 Read Model；
- 创建 Receipt、Candidate、Memory、Relation、Room 或 Human Approval；
- 改变 Gateway、Tunnel、OAuth、Auth0 或其他 Runtime；
- 上传、导出、发送附件或联系外部 Support；
- 建设 CLI、MCP tool、daemon、scheduler、database 或第二个 evidence writer；
- 删除原始 source file 或既有 EvidenceStore object。

本合同的第一版实现只提供本地 Python 合同能力；CLI 与任何外部提交入口均为未授权的后续范围。后续 Support Packet 只能从已经独立复核通过的 Evidence Set 引用或导出非权威副本，不能把导出目录提升为新的原始证据库。

## 10. 验收不变量

一次 Evidence Set 创建只有在下列条件同时成立时才可报告成功：

```yaml
raw_store: EXISTING_EVIDENCESTORE_ONLY
second_raw_store_created: false
canonical_schema_changed: false
member_objects_all_verified: true
manifest_closed_schema: PASS
manifest_secret_and_path_gate: PASS
manifest_bytes_canonical: true
manifest_object_verified: true
evidence_set_id_equals_manifest_sha256: true
member_bytes_embedded: false
member_bytes_duplicated: false
source_files_deleted: false
receipt_effect: false
candidate_effect: false
canonical_effect: false
runtime_effect: false
support_submission_performed: false
```

测试通过只证明本合同实现与该次 evidence set 的机械完整性，不证明 member 所表达的外部结论成立，也不替代独立只读复核或用户提交确认。
