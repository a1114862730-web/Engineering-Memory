"""Deterministic Read Model Builder v0.1（GOAL-EMH-2 Stage 3）。

权威边界（冻结，与 SQLite Projection / FTS5 Discovery 同构）：
  Journal   = Canonical Event Truth
  SQLite    = Canonical State Projection
  FTS5      = Discovery Index（本 Builder 不依赖、不读取）
  Read Model = External Consumption Projection（本 Builder 输出）

Builder 输入 = SQLite Projection，且要求 health == CURRENT_AT_CHECKPOINT；
第一版禁止从 CURRENT_UNCHECKPOINTED 生成可发布 Read Model（BUILD_NOT_PUBLISHABLE -> STOP），
绝不偷偷绑定 mutable Journal Head。事实内容只来自 canonical_entities + canonical
Relations + checkpoint metadata；bm25 / search ranking 不参与任何事实裁决。

本模块只生成本地 candidate（默认 readmodel/generated-v0.1/）：
- 绝不写 github-readmodel/；
- 绝不 git add / commit / push；
- 绝不产生 canonical_revision（canonical_revision 只来自 projection checkpoint binding）；
- Builder 是严格 read-only consumer（Journal / Projection / FTS / Checkpoint 全部只读）。

确定性（§15）：相同 canonical_revision + builder_version + readmodel_schema_version +
publish policy -> 相同文件集合 + 相同文件内容 hash。唯一例外：manifest.json 的
generated_at 作为独立 manifest metadata 存在（§15 明确允许），manifest 自身不参与
output_digest，也不参与 rebuild 文件 hash 比较。

发布边界（§12/§13）：
- READMODEL_FIELD_POLICY 按实体类型显式白名单：ALLOW / DERIVE / OMIT / REDACT；
- 禁止 dump 完整 canonical_json 到 markdown（输出后全量机械校验）；
- 实体内容命中高风险 secret pattern -> READMODEL_PUBLISH_BLOCKED（宁可不生成该 Detail）；
- sensitivity_class=CONFIDENTIAL/RESTRICTED -> REDACT（Detail 内容不生成）；
- 关键词过滤只作报告（flagged_keyword_only），不宣称绝对安全。

状态语义（Publication Metadata Closure）：manifest 只声明 Builder artifact role
（artifact_role=GENERATED_READMODEL_CANDIDATE），不声明 GitHub 发布状态；发布状态
由 destination 的 publisher-owned publish receipt（catalog/publish-receipt.json）
+ Git commit 表达。canonical_revision（Canonical Memory revision）、candidate
output_digest（Builder artifact identity）、Git commit（published Read Model
revision）三者不得混用。

原子构建（§17）：build 临时目录 -> 全量校验 -> 计算 manifest -> staged directory swap。
Windows 目录级 rename 非 power-loss 原子（如实报告 manifest.atomicity）；失败构建
绝不留下被当作完整版本的半份 Read Model（manifest.build_status=READY 只在完整
校验通过并 swap 成功后存在）。
"""
import json
import logging
import os
import re
import shutil
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps

from .checkpoint import CheckpointStore
from .jcs import canonical_json, jcs_sha256_hex


def __getattr__(name):
    if name == "HEALTH_CURRENT_AT_CHECKPOINT":
        from .sqlite_projection import HEALTH_CURRENT_AT_CHECKPOINT
        return HEALTH_CURRENT_AT_CHECKPOINT
    raise AttributeError(name)


READMODEL_SCHEMA_VERSION = "0.1"
BUILDER_VERSION = "0.1.0"
DEFAULT_OUTPUT_DIRNAME = "generated-v0.1"
FRONTDOOR_MARKER = "EMH_FRONTDOOR_V1"
ENGINEERING_RECEIPT_MARKER = "ENGINEERING_FACT_RECEIPT_V1"

BUILD_STATUS_READY = "READY"
BUILD_STATUS_BUILDING = "BUILDING"
BUILD_STATUS_INVALID = "INVALID"

# 实体类型固定展示顺序（确定性输出）
ENTITY_TYPE_ORDER = ("MEMORY", "DECISION", "INCIDENT", "RELATION", "PROMOTION", "PROVENANCE")
ENTITY_TYPE_FILENAME = {
    "MEMORY": "memories.json",
    "DECISION": "decisions.json",
    "INCIDENT": "incidents.json",
    "RELATION": "relations.json",
    "PROMOTION": "promotions.json",
    "PROVENANCE": "provenance.json",
}

FIELD_ACTION_ALLOW = "ALLOW"
FIELD_ACTION_DERIVE = "DERIVE"
FIELD_ACTION_OMIT = "OMIT"
FIELD_ACTION_REDACT = "REDACT"

# ---------------------------------------------------------------------------
# READMODEL_FIELD_POLICY：按实体类型白名单决定 ALLOW / OMIT / REDACT。
# 字段名与冻结 schema/v0.1/*.schema.json 的 properties 逐一对齐（测试机械校验）。
# OMIT 理由统一：extensions（非 core 扩展槽）/ source_locator+content_hash（契约
# §16：完整 provenance 内部字段不进 Read Model）/ notes（自由文本风险）/
# review_refs+cross_project_evidence（promotion 内部评审细节，契约 §16）/
# entity_digest 用于完整性追溯，保持 ALLOW。
# ---------------------------------------------------------------------------
READMODEL_FIELD_POLICY = {
    "ROOM": {
        "room_id": "ALLOW", "room_type": "ALLOW", "title": "ALLOW", "status": "ALLOW",
        "project_id": "ALLOW", "parent_room_id": "ALLOW", "description": "ALLOW",
        "created_at": "ALLOW", "closed_at": "ALLOW", "archived_at": "ALLOW",
        "default_detail_search": "ALLOW", "catalog_discoverable": "ALLOW",
        "summary_readable": "ALLOW", "sensitivity_class": "ALLOW",
        "authority_scope": "ALLOW", "schema_version": "ALLOW", "entity_digest": "ALLOW",
        "legacy_ids": "ALLOW", "extensions": "OMIT",
    },
    "MEMORY": {
        "memory_id": "ALLOW", "room_id": "ALLOW", "memory_type": "ALLOW", "claim": "ALLOW",
        "summary": "ALLOW", "topics": "ALLOW", "status": "ALLOW",
        "freshness_status": "ALLOW", "confidence": "ALLOW", "authority_scope": "ALLOW",
        "valid_from": "ALLOW", "valid_to": "ALLOW", "observed_at": "ALLOW",
        "created_at": "ALLOW", "last_verified_at": "ALLOW", "stale_since": "ALLOW",
        "derived_from": "ALLOW", "related_entities": "ALLOW", "provenance_refs": "ALLOW",
        "promotion_state": "ALLOW", "sensitivity_class": "ALLOW", "schema_version": "ALLOW",
        "entity_digest": "ALLOW", "legacy_ids": "ALLOW", "extensions": "OMIT",
    },
    "DECISION": {
        "decision_id": "ALLOW", "room_id": "ALLOW", "title": "ALLOW", "decision": "ALLOW",
        "decision_status": "ALLOW", "rationale": "ALLOW", "alternatives_considered": "ALLOW",
        "trigger_refs": "ALLOW", "evidence_refs": "ALLOW", "effective_from": "ALLOW",
        "effective_to": "ALLOW", "decided_at": "ALLOW", "reviewed_at": "ALLOW",
        "authority": "ALLOW", "provenance_refs": "ALLOW", "related_memories": "ALLOW",
        "related_incidents": "ALLOW", "schema_version": "ALLOW", "entity_digest": "ALLOW",
        "legacy_ids": "ALLOW", "extensions": "OMIT",
    },
    "INCIDENT": {
        "incident_id": "ALLOW", "room_id": "ALLOW", "title": "ALLOW", "description": "ALLOW",
        "severity": "ALLOW", "started_at": "ALLOW", "detected_at": "ALLOW",
        "resolved_at": "ALLOW", "status": "ALLOW", "symptoms": "ALLOW", "impact": "ALLOW",
        "root_cause": "ALLOW", "evidence_refs": "ALLOW", "triggered_decisions": "ALLOW",
        "related_memories": "ALLOW", "provenance_refs": "ALLOW", "schema_version": "ALLOW",
        "entity_digest": "ALLOW", "legacy_ids": "ALLOW", "extensions": "OMIT",
    },
    "RELATION": {
        "relation_id": "ALLOW", "from_entity_type": "ALLOW", "from_entity_id": "ALLOW",
        "relation_type": "ALLOW", "to_entity_type": "ALLOW", "to_entity_id": "ALLOW",
        "status": "ALLOW", "valid_from": "ALLOW", "valid_to": "ALLOW",
        "provenance_refs": "ALLOW", "created_at": "ALLOW", "schema_version": "ALLOW",
        "entity_digest": "ALLOW", "extensions": "OMIT",
    },
    "PROMOTION": {
        "promotion_id": "ALLOW", "source_room_id": "ALLOW", "source_entity_refs": "ALLOW",
        "candidate_claim": "ALLOW", "reason": "ALLOW", "status": "ALLOW",
        "reviewed_by": "ALLOW", "reviewed_at": "ALLOW", "target_room_id": "ALLOW",
        "promoted_entity_id": "ALLOW", "provenance_refs": "ALLOW", "schema_version": "ALLOW",
        "entity_digest": "ALLOW", "extensions": "OMIT",
        "cross_project_evidence": "OMIT", "review_refs": "OMIT",
    },
    "PROVENANCE": {
        "provenance_id": "ALLOW", "source_type": "ALLOW", "source_ref": "ALLOW",
        "source_revision": "ALLOW", "source_timestamp": "ALLOW", "captured_at": "ALLOW",
        "authority_level": "ALLOW", "claim_domain": "ALLOW",
        "verification_status": "ALLOW", "room_scope": "ALLOW", "schema_version": "ALLOW",
        "entity_digest": "ALLOW", "legacy_refs": "ALLOW",
        "source_locator": "OMIT", "content_hash": "OMIT", "notes": "OMIT",
        "extensions": "OMIT",
    },
}

# 条目内派生键（derived display fields，明确标注派生，不写入 canonical）
DERIVED_FIELD_NAMES = ("supersedes", "superseded_by", "referenced_by",
                       "default_scope_member", "eligibility")

# 高风险 secret pattern：命中 -> READMODEL_PUBLISH_BLOCKED（宁可不生成该 Detail）。
# 与关键词过滤不同：这里是内容形态（真实 secret 材料 / 本地绝对路径），不依赖否定上下文。
#
# ROOT FAMILY SECRET_SENSITIVITY_COVERAGE（W-01 = IDCHAIN-003，一个修复族）：
# 本列表是**唯一共享根因点**——ingestion/sensitivity.py 的 classify()、
# _secret_diagnostic() 与 classify_structured_source() 全部消费它，readmodel
# publish gate 亦复用同一列表。因此修复只在此处扩展形态覆盖，不在各 receipt
# 入口分别贴规则。
#
# 设计约束（防止"补正则"变成"过拦"）：
#   * 每一条都锚定到**已知凭据形态**，不引入"任意高熵串一律封禁"。
#   * 合法工程文本必须继续通过：git commit SHA、JCS/内容 digest、UUID、
#     版本号、候选/实体 ULID 后缀、开关型 `token: true`、带占位符的连接串。
#   * 高熵但合法的 digest 不在本列表；无法判定的文本走 UNKNOWN_REVIEW_REQUIRED
#     （既有语义），不在这里猜。
#
# 索引稳定性（重要）：本列表**前 8 条是原始冻结集合，索引 0..7 被现有测试与
# 诊断字符串引用**。新增形态必须**追加到末尾**，不得插入中间——插入会静默
# 改变 rule_id 所指规则，并令按索引断言 UNC/本地路径的既有测试误判
# （本卡阶段 A 第一版就踩过这个坑，已用实测记录）。
# 需要按语义取用时，请使用下面的 _pattern_containing()，不要新增魔法索引。
# 例外：凭据键名赋值规则按**对象身份**引用（见 CREDENTIAL_KEY_ASSIGNMENT_PATTERN），
# 因为 `_pattern_containing()` 是子串匹配，会被更早的复合键名赋值规则抢走。
CREDENTIAL_KEY_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(?:^|[\s\"'\[{,])"
    r"(api[_-]?key|access[_-]?key|secret[_-]?access[_-]?key|"
    r"secret[_-]?key|client[_-]?secret|aws[_-]?secret[_-]?access[_-]?key|"
    r"password|passwd)"
    # 分隔符后必须紧跟**值或引号包裹的值**。键名后接普通词尾（散文，如
    # `password field` / `password rotation policy`）不算；`api_key=\n…` 这种
    # 字面两字符转义也不算（`\` 不在值字符域内）。
    r"\s*[:=]\s*"
    # 键名后**什么都没有**（`api_key:` / `api_key:   ` / `api_key: ""` / `api_key: ''`）
    # 不是凭据材料：它只声明了一个字段名。用**不消费**的负向前瞻排除，
    # 避免行尾空格或空引号被后续分支当成"值"。
    r"(?!['\"]?\s*$|['\"]['\"]?\s*$)"
    r"['\"]?"
    # 值与"没有值"的判定必须**原子**：如果先消费一个值字符再看后续，
    # `api_key: null` 会先吃掉 `n`，负向前瞻就再也看不到 `null`。因此这里先用
    # 前瞻断言把 `null` / `none`（可带引号）整体排除，再消费内容。
    r"(?![A-Za-z_]*\s*['\"]?(?:null|none)\b)"
    # 值可以是引号包裹的内容（`client_secret: "…"`）或裸值（`password = hunter2`）。
    # 裸值不接受 `\`：字面 `api_key=\n…` 不是赋值（既有语义，由本规则第一条分支
    # 的正则回顾处理），而真实的高熵值由更早的形态规则负责。
    r"(?:['\"][^'\"]*['\"]?|[^'\"\s\\]+)")

HIGH_RISK_SECRET_PATTERNS = [
    # ---- 原始冻结集合（索引 0..7，顺序不得改动）----
    re.compile(r"(?i)\b(sk|pk|ghp|gho|ghu|github_pat|xox[baprs])-[A-Za-z0-9]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(bearer|authorization)\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)(https?|ftp)://[^\s/]*:[^\s@/]*@"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?key|secret|password|passwd|token|"
               r"client[_-]?secret)\b\s*[:=]\s*[\"']?[A-Za-z0-9_\-/+.]{16,}"),
    re.compile(r"(?i)\b[A-Za-z]:\\[^\s\"']+"),        # 本地绝对路径（反斜杠形式）
    re.compile(r"(?i)\\\\[^\\\s]+\\[^\\\s]*"),        # UNC 路径
    # ---- SECRET_SENSITIVITY_COVERAGE 修复族新增（索引 8..，只许追加）----
    # GitHub PAT 两种前缀形态：classic 用 `ghp_<alnum>`，fine-grained 用
    # `github_pat_<alnum_underscore>`。索引 0 的 dash 系列只覆盖 `ghp-` 形态。
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{30,}"),
    # Slack token：真实形态 `xoxb-<数字段>-<数字段>-<字母数字段>`，中间还有连字符，
    # 索引 0 的 `[A-Za-z0-9]{16,}` 会在第二个连字符处断开而漏判。
    re.compile(r"\bxox[baprs]-[A-Za-z0-9]{9,}(?:-[A-Za-z0-9]{9,})+"),
    # GitLab PAT（独立前缀）。
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    # Stripe live secret key：下划线夹在 sk 与 key 之间，索引 0 覆盖不到。
    re.compile(r"\bsk_live_[A-Za-z0-9]{16,}"),
    # Google API key：固定 4 字符前缀 + 35 字符载荷。
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    # npm access token。
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    # 裸 JWT：三段 base64url（第三段可省略，容忍行尾省略号）。段长下限刻意保守，
    # 避免误伤普通 base64 工程文本。
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}"
               r"(?:\.[A-Za-z0-9_\-]{10,}\.?(?:\.\.\.)?|\.[A-Za-z0-9_\-]{10,}\.\.\.)"),
    # 带内嵌凭据的连接串：scheme 不限于 http/ftp（postgres/mysql/mongodb/redis…）。
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]{1,31}://[^\s/@:]+:[^\s/@]+@"),
    # 复合键名赋值：显式列出 `secret_access_key` 这类复合名——下划线是词字符，
    # `\b<prefix>*secret` 的写法对它们无效（已实测证伪）。值下限 8 覆盖较短口令；
    # 负向前瞻排除 `token: true/null/none` 开关型合法文本。
    re.compile(r"(?i)\b(secret[_-]?access[_-]?key|secret[_-]?key|client[_-]?secret|"
               r"aws[_-]?secret[_-]?access[_-]?key)\b\s*[:=]\s*[\"']?"
               r"(?![A-Za-z_]*\b(?:true|false|null|none)\b)"
               r"[A-Za-z0-9_\-/+.]{8,}"),
    # 凭据键名的**赋值/声明**形态（IR-C1-F04 修正）。
    #
    # 旧版（Correction #1）只要求"键名 + 分隔符 + 任意一个字符"，于是把普通工程
    # 散文当成秘密：`The password field is optional.` 里 `password` 后面是空格，
    # 空格后是普通单词，照样命中；`api_key: null` 这类开关/空值声明也被拦。
    # 这是**新增的合法输入误伤**，而且不在原冻结集合里。
    #
    # 修正后的判定保留"真实凭据赋值"覆盖，只排除非凭据材料：
    #   * 命中：`password = <值>`、`api_key: <值>`、`client_secret: "<值>"`
    #           （分隔符后紧跟值或引号，无论值长短——含 4 字符短口令，含 null/true
    #           这类字面值：写出来的字面量本身就是"这里有值"的证据）；
    #   * 不命中：`password field`（键名后直接是普通词尾）这类自然语言；
    #   * 不命中：`api_key=\n...`（字面两字符转义）——既有语义明确要求两字符
    #     `\n` 不是 whitespace，不得发明第二套规则把它判为 secret；
    #   * 不命中：`api_key: null`（分隔符后是**值终结**而不是值）——它声明"没有
    #     凭据材料"，属于合法的开关/空值写法，与 `token: true` 同类。
    # 结构化扫描里"dict 的 key 就是键名本身"的情形由
    # `credential_key_name_of()` 按结构判定，不依赖本正则的行内上下文。
    CREDENTIAL_KEY_ASSIGNMENT_PATTERN,
]


#: 凭据**键名**（结构化语义面）。`classify_structured_source` 用它判断"某个 dict
#: 的 key 本身就是凭据键名"，也用于"整段文本就是一个键名"的情形——后者是
#: `token=\n…` 这类**字面转义**文本的唯一覆盖点（两字符 `\n` 不是 whitespace，
#: 值扫描不会命中），因此 `token` 必须留在集合里。
#: 注意与索引 18 的**行内**赋值规则的区别：这里描述的是"独立出现的键名"，
#: 不要求分隔符，因此 `password` 这种裸字段名仍按既有语义算凭据键。
CREDENTIAL_KEY_NAME_PATTERN = re.compile(
    r"(?i)^(api[_-]?key|access[_-]?key|secret[_-]?access[_-]?key|"
    r"secret[_-]?key|client[_-]?secret|aws[_-]?secret[_-]?access[_-]?key|"
    r"password|passwd|token)$")


#: **字面转义**赋值（`key=\n<内容>`）里，哪些键名被视为凭据键的声明位置。
#: 这份键名集合沿用既有分类器语义：`token=\n…` 被拦，而 `api_key=\n…` 不被拦
#: （`tests/ingestion/test_sensitivity.py` 与
#: `tests/ingestion/test_structured_secret_classification.py` 分别守护这两侧）。
#: `api_key` / `apikey` 因此**刻意不在**本集合内——既有分类器对
#: `api_key=\\n…` 明确不判为 secret（字面两字符 `\\n` 不是 whitespace），
#: 沿用该语义比在此发明新判定更安全。
LITERAL_ESCAPE_CREDENTIAL_KEYS = frozenset({
    "access_key", "secret_access_key", "secret_key", "client_secret",
    "aws_secret_access_key", "password", "passwd", "token",
})


def is_literal_escape_credential_key(name):
    """`name` 是否是"字面转义赋值"左侧被视为凭据键的键名。"""
    if not isinstance(name, str):
        return False
    return name.strip().casefold() in LITERAL_ESCAPE_CREDENTIAL_KEYS


def credential_key_name_of(text):
    """text 是否是**独立的凭据键名**；是则返回对应规则，否则 None。

    返回值**按对象身份**解析：上面那条赋值规则也含 `secret[_-]?key` 片段，用
    `_pattern_containing()` 按子串取会拿到赋值规则而不是这一条。
    """
    if not isinstance(text, str) or not CREDENTIAL_KEY_NAME_PATTERN.match(text):
        return None
    return CREDENTIAL_KEY_ASSIGNMENT_PATTERN


def _pattern_containing(fragment):
    """按内容取规则，供测试与诊断使用——避免再引入魔法索引。"""
    for pattern in HIGH_RISK_SECRET_PATTERNS:
        if fragment in pattern.pattern:
            return pattern
    raise KeyError("no HIGH_RISK_SECRET_PATTERNS entry contains %r" % (fragment,))


#: 稳定的语义句柄：UNC 路径规则（原索引 7）。
UNC_PATH_SECRET_PATTERN = _pattern_containing(r"\\\\[^\\\s]+\\[^\\\s]*")
#: 稳定的语义句柄：本地绝对路径规则（原索引 6）。
LOCAL_ABSOLUTE_PATH_SECRET_PATTERN = _pattern_containing(r"[A-Za-z]:\\")

# 关键词级提示：只进入 sanitization 报告（flagged_keyword_only），不单独决定 BLOCK
KEYWORD_ONLY_PATTERNS = [
    re.compile(r"(?i)\b(secret|token|password|passwd|api[_-]?key|authorization|"
               r"credential|private[_-]?key|client[_-]?secret)\b"),
]

# 敏感等级：CONFIDENTIAL / RESTRICTED 内容不进 Detail（REDACT）
SENSITIVITY_BLOCKED = ("CONFIDENTIAL", "RESTRICTED")

# 默认 Detail scope（§6 冻结语义）
DEFAULT_SCOPE_STATUSES = ("ALWAYS", "ACTIVE")

# current-answer 资格：UNKNOWN freshness 需要的高权威已验证来源
HIGH_AUTHORITY_LEVELS = ("OPERATIONAL_PRIMARY", "OPERATIONAL_SECONDARY", "AUTHORITATIVE_RULING")

EVALUATOR_VERSION = "readmodel-builder-eligibility-v1"

UNRESOLVED_ROOM_BUCKET = "UNRESOLVED"


class ReadModelBuilderError(Exception):
    """Read Model Builder 层错误基类。"""


class BuildNotPublishableError(ReadModelBuilderError):
    """投影 health != CURRENT_AT_CHECKPOINT -> BUILD_NOT_PUBLISHABLE -> STOP。"""


class BuildInvalidError(ReadModelBuilderError):
    """构建产物校验失败 -> BUILD INVALID（不得成为 READY）。"""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_date(value):
    """ISO-8601（datetime 或 date-only）-> date；无法解析返回 None。"""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            return None


_PERSISTENT_SCAN_CACHE = {}
# A clean scan is the common case. Keep one immutable result pair, not two
# empty frozensets and a pair per distinct string in each rendered shard.
_EMPTY_SCAN = ((), ())
_PERSISTENT_SCAN_RULES = None
_PERSISTENT_SCAN_CACHE_MAX = 262144
_DEFAULT_SCAN_RULES = (tuple(HIGH_RISK_SECRET_PATTERNS), tuple(KEYWORD_ONLY_PATTERNS))
# Exact necessary-condition prefilter for the default 19 HIGH_RISK_SECRET_PATTERNS.
# Paths contain a backslash, URI credentials an @, and PEM its literal opener.
# The other rules start at a word boundary, including credential assignments
# preceded by start-of-string, whitespace or a non-word delimiter. Match their
# prefixes rather than ':' or '=' (ubiquitous in lineage and evidence text).
# Modified rule sets still take the exhaustive path in _scan_text.
_HIGH_RISK_PREFILTER = re.compile(
    r"[@\\]|-----BEGIN "
    r"|\b(?:AKIA|AIza|eyJ|(?:github_pat|ghp|sk_live|npm)_"
    r"|(?i:(?:sk|pk|ghp|gho|ghu|github_pat|xox[baprs]|glpat)-"
    r"|(?:bearer|authorization)\s"
    r"|api|access|secret|token|password|passwd|client|aws))"
)
_KEYWORD_PREFILTER = re.compile(
    "|".join(f"(?:{p.pattern[4:] if p.pattern.startswith('(?i)') else p.pattern})" for p in KEYWORD_ONLY_PATTERNS),
    re.IGNORECASE,
)


_ENTITY_ENTRY_CACHE = {}
_ENTITY_ENTRY_CACHE_MAX = 16384


def _reference_owners(prov_index, eid):
    """Expose the same sequence for compact V2 edges and the V1 list index."""
    owners = prov_index.get(eid, ())
    return (owners,) if type(owners) is str else owners


def _entry_cache_key(snapshot, entity_type, eid, entity, as_of_date, rel_index, prov_index):
    digest = entity.get("entity_digest")
    if not isinstance(digest, str) or len(digest) != 64:
        return None
    sup_out = tuple(sorted(r["to_entity_id"] for r in rel_index["supersedes_out"].get(eid, ())))
    sup_in = tuple(sorted(r["from_entity_id"] for r in rel_index["supersedes_in"].get(eid, ())))
    # Independent histories can reuse a relation ID. Eligibility exposes
    # the opposite endpoint, so bind both directions in this shared cache.
    contradicts = tuple(sorted(
        (r["relation_id"], r["from_entity_id"], r["to_entity_id"])
        for r in rel_index.get("contradicts", {}).get(eid, ())
    ))
    refs = sorted(set((entity.get("provenance_refs") or []) + (entity.get("evidence_refs") or [])))
    prov_sig = tuple(
        (ref, (snapshot["entities"].get(ref) or {}).get("entity_digest"))
        for ref in refs
    )
    ref_by_sig = (tuple(_reference_owners(prov_index, eid))
                  if entity_type == "PROVENANCE" and prov_index is not None else None)
    room_id = entity.get("room_id") or entity.get("source_room_id") or entity.get("room_scope")
    room = snapshot["rooms"].get(room_id, {})
    room_scope = (room.get("status"), bool(room.get("default_detail_search")))
    rules = (tuple(HIGH_RISK_SECRET_PATTERNS), tuple(KEYWORD_ONLY_PATTERNS))
    return (
        entity_type, eid, digest, entity.get("sensitivity_class"),
        as_of_date, sup_out, sup_in, contradicts, prov_sig, ref_by_sig,
        room_scope, rules, snapshot.get("_render_policy"),
    )


def _scan_text(text):
    """文本扫描 -> (high_risk_hits, keyword_hits)。

    Memoizes pure regex scan results per immutable string for the current
    (HIGH_RISK_SECRET_PATTERNS, KEYWORD_ONLY_PATTERNS) rule tuple, avoiding
    redundant rescans of immutable historical entities across builds.
    """
    global _PERSISTENT_SCAN_RULES
    rules = (tuple(HIGH_RISK_SECRET_PATTERNS), tuple(KEYWORD_ONLY_PATTERNS))
    if _PERSISTENT_SCAN_RULES != rules:
        _PERSISTENT_SCAN_CACHE.clear()
        _PERSISTENT_SCAN_RULES = rules
    is_plain_str = type(text) is str
    if is_plain_str and len(text) <= 32768:
        cached = _PERSISTENT_SCAN_CACHE.get(text)
        if cached is not None:
            return list(cached[0]), list(cached[1])
    if rules == _DEFAULT_SCAN_RULES:
        if len(text) < 4:
            high, kw = [], []
        else:
            # In one ASCII alphanumeric word there is no interior word
            # boundary or path, PEM or URI delimiter. Both default filters
            # can only start at offset zero. Always run full rules on a hit.
            word = is_plain_str and text.isascii() and text.isalnum()
            if (_HIGH_RISK_PREFILTER.match(text) if word else _HIGH_RISK_PREFILTER.search(text)) is None:
                high = []
            else:
                high = [p.pattern for p in HIGH_RISK_SECRET_PATTERNS if p.search(text)]
            if (_KEYWORD_PREFILTER.match(text) if word else _KEYWORD_PREFILTER.search(text)) is None:
                kw = []
            else:
                kw = [p.pattern for p in KEYWORD_ONLY_PATTERNS if p.search(text)]
    else:
        high = [p.pattern for p in HIGH_RISK_SECRET_PATTERNS if p.search(text)]
        kw = [p.pattern for p in KEYWORD_ONLY_PATTERNS if p.search(text)]
    if is_plain_str and len(text) <= 32768:
        if len(_PERSISTENT_SCAN_CACHE) >= _PERSISTENT_SCAN_CACHE_MAX:
            # Evict oldest half rather than clearing everything mid-build.
            drop_n = _PERSISTENT_SCAN_CACHE_MAX // 2
            for old_key in list(_PERSISTENT_SCAN_CACHE.keys())[:drop_n]:
                _PERSISTENT_SCAN_CACHE.pop(old_key, None)
        _PERSISTENT_SCAN_CACHE[text] = (tuple(high), tuple(kw)) if high or kw else _EMPTY_SCAN
    return high, kw


def _scan_engineering_receipt_claim(text, high, kw):
    """按语义扫描 ReceiptGateway._claim() 的确定性结构化摘要。

    claim 中的 ``resulting_state=<JCS>`` 与 ``- <JCS>`` 是 serialized
    structured facts，而不是原始文本。先还原 JSON semantic values，避免 JSON
    escape representation 被 UNC pattern 误判；任何无法解析的片段仍按原始文本
    fail-closed 扫描。
    """
    if type(text) is str and not text.startswith(ENGINEERING_RECEIPT_MARKER):
        return False
    lines = text.splitlines()
    if not lines or lines[0] != ENGINEERING_RECEIPT_MARKER:
        return False
    for line in lines[1:]:
        encoded = None
        if line.startswith("- "):
            encoded = line[2:]
        elif "=" in line:
            encoded = line.split("=", 1)[1]
        if encoded and encoded[0] in "{[\"":
            try:
                semantic = json.loads(encoded)
            except json.JSONDecodeError:
                semantic = None
            else:
                _scan_content(semantic, high, kw)
                continue
        hits, keywords = _scan_text(line)
        high.update(hits)
        kw.update(keywords)
    return True


_OUTPUT_BATCH_MAX_CHARS = 4 * 1024 * 1024
_BUILD_SCAN_MAX_ENTRIES = 262144
_BUILD_SCAN_MAX_CHARACTERS = 64_000_000
_BUILD_SCAN_CACHE = ContextVar('readmodel_build_scan_cache', default=None)


def _reuse_build_scans(function):
    @wraps(function)
    def scoped(*args, **kwargs):
        token = _BUILD_SCAN_CACHE.set({'rules': None, 'values': {}, 'characters': 0})
        try:
            return function(*args, **kwargs)
        finally:
            _BUILD_SCAN_CACHE.reset(token)
    return scoped


_ENTITY_DIGEST_MARKER = '"entity_digest":"'
_ENTITY_DIGEST_MARKER_LEN = len(_ENTITY_DIGEST_MARKER)


def _build_digest_position_index(content):
    """Single-pass C-speed index mapping 64-hex entity_digest -> offsets of '\"entity_digest\":\"<hex>\"'.

    Every canonical entity JSON with a 64-char entity_digest contains the exact
    82-char substring '\"entity_digest\":\"<hex>\"'. Indexing its occurrences once
    per output file makes checking thousands of canonical entity dumps O(|content| + sum(|dump|))
    instead of O(N * |content|), while remaining 100% mathematically equivalent to `dump in content`.
    """
    positions = {}
    pos = content.find(_ENTITY_DIGEST_MARKER)
    content_len = len(content)
    while pos != -1:
        val_start = pos + _ENTITY_DIGEST_MARKER_LEN
        val_end = val_start + 64
        if val_end < content_len and content[val_end] == '"':
            digest = content[val_start:val_end]
            bucket = positions.get(digest)
            if bucket is None:
                positions[digest] = pos
            elif type(bucket) is int:
                positions[digest] = [bucket, pos]
            else:
                bucket.append(pos)
        pos = content.find(_ENTITY_DIGEST_MARKER, pos + _ENTITY_DIGEST_MARKER_LEN)
    return positions


def _canonical_dump_present(content, dump, starts, *, entity_digest=None):
    """Exact substring check accelerated by a per-file entity_digest position index.

    Mathematically equivalent to `dump in content` for every canonical JSON
    object dump, with full fallback when entity_digest is absent.
    """
    if isinstance(entity_digest, str) and len(entity_digest) == 64:
        needle = _ENTITY_DIGEST_MARKER + entity_digest + '"'
        rel = dump.find(needle)
        if rel != -1:
            index = starts.get("_digest_index")
            if index is None:
                index = _build_digest_position_index(content)
                starts["_digest_index"] = index
            hits = index.get(entity_digest)
            if hits is None:
                return False
            if type(hits) is int:
                hits = (hits,)
            dump_len = len(dump)
            content_len = len(content)
            for pos in hits:
                start = pos - rel
                end = start + dump_len
                if start >= 0 and end <= content_len and content[start:end] == dump:
                    return True
            return False
    return dump in content


def _scan_content(value, high=None, kw=None):
    """递归扫描实体所有字符串内容（含 extensions 等未发布字段——BLOCK 判定必须基于
    完整 canonical 内容，而不是已白名单化后的子集）。"""
    high = set() if high is None else high
    kw = set() if kw is None else kw
    _scan_value(value, high, kw, _document_scan_cache())
    return high, kw


def _document_scan_cache():
    # Rules are fixed for one decoded document. Check again at the next
    # document boundary, including when scanning decoded receipt fragments.
    cache = _BUILD_SCAN_CACHE.get()
    if cache is not None:
        rules = (tuple(HIGH_RISK_SECRET_PATTERNS), tuple(KEYWORD_ONLY_PATTERNS))
        if cache['rules'] != rules:
            cache['values'].clear()
            cache['characters'] = 0
            cache['rules'] = rules
    return cache


def _scan_value(value, high, kw, cache):
    if isinstance(value, str):
        if type(value) is not str:
            cache = None
        if cache is not None:
            previous = cache['values'].get(value)
            if previous is not None:
                if previous is not _EMPTY_SCAN:
                    high.update(previous[0])
                    kw.update(previous[1])
                return
        if type(value) is not str or value.startswith(ENGINEERING_RECEIPT_MARKER):
            hits, keywords = set(), set()
            if not _scan_engineering_receipt_claim(value, hits, keywords):
                hits, keywords = _scan_text(value)
        else:
            hits, keywords = _scan_text(value)
        # Bound only reuse storage, never the amount of text inspected. Beyond
        # the bound, the unchanged scanner still runs for every occurrence.
        if (cache is not None and len(cache['values']) < _BUILD_SCAN_MAX_ENTRIES
                and cache['characters'] + len(value) <= _BUILD_SCAN_MAX_CHARACTERS):
            cache['values'][value] = ((frozenset(hits), frozenset(keywords))
                                      if hits or keywords else _EMPTY_SCAN)
            cache['characters'] += len(value)
        if hits:
            high.update(hits)
        if keywords:
            kw.update(keywords)
    elif isinstance(value, list):
        known = cache['values'] if cache is not None else None
        for item in value:
            if item is None or (type(item) is str and known is not None
                                and known.get(item) is _EMPTY_SCAN):
                continue
            _scan_value(item, high, kw, cache)
    elif isinstance(value, dict):
        # Only exact negative results under this document's rules are complete.
        # Hits must still reach this caller's sets, including hits on keys.
        known = cache['values'] if cache is not None else None
        for key, item in value.items():
            if type(key) is not str or known is None or known.get(key) is not _EMPTY_SCAN:
                _scan_value(key, high, kw, cache)
            if item is None or (type(item) is str and known is not None
                                and known.get(item) is _EMPTY_SCAN):
                continue
            _scan_value(item, high, kw, cache)


def _scan_output_content(path, content):
    """扫描 Read Model 输出的逻辑内容，而不是 JSON escape representation。"""
    if path.endswith(".json"):
        try:
            if len(content) >= 256 * 1024 and os.path.basename(path).startswith("shard-"):
                # V2 writes unique keys in canonical JSON. Visit every object
                # bottom-up as the decoder completes it. A parent needs no
                # second copy of already scanned child dictionaries.
                high, kw = set(), set()
                cache = _document_scan_cache()

                # The decoder emits plain JSON strings. Keys and direct
                # string values contribute to the same two sets for this
                # document, so inspect distinct strings in bounded batches.
                # Child objects have already been consumed, arrays may
                # still contain strings or further arrays.
                pending = set()
                batch = len(content) <= _OUTPUT_BATCH_MAX_CHARS
                known = cache["values"] if cache is not None else None

                def flush():
                    for text in pending:
                        if known is None or known.get(text) is not _EMPTY_SCAN:
                            _scan_value(text, high, kw, cache)
                    pending.clear()

                def consume(obj):
                    if not batch or len(obj) > 256:
                        _scan_value(obj, high, kw, cache)
                        return None
                    pending.update(obj)
                    for item in obj.values():
                        if type(item) is str:
                            pending.add(item)
                        elif type(item) is list:
                            _scan_value(item, high, kw, cache)
                    if len(pending) >= 4096:
                        flush()
                    return None

                root = json.loads(content, object_hook=consume)
                flush()
                _scan_value(root, high, kw, cache)  # scalar or array root
                return high, kw
            return _scan_content(json.loads(content))
        except json.JSONDecodeError as exc:
            raise BuildInvalidError(
                "READ MODEL INVALID: 输出文件 %s 不是有效 JSON" % path) from exc
    if path.endswith(".jsonl"):
        high, kw = set(), set()
        for line_number, line in enumerate(content.splitlines(), 1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise BuildInvalidError(
                    "READ MODEL INVALID: 输出文件 %s 第 %d 行不是有效 JSON"
                    % (path, line_number)) from exc
            _scan_content(value, high, kw)
        return high, kw
    return _scan_text(content)


def _room_slug(room_id):
    """room_id -> 确定性目录 slug（派生 display path，非 canonical 字段）。"""
    slug = re.sub(r"[^a-z0-9]+", "-", room_id.lower()).strip("-")
    return slug or "room"


def _first_non_null(mapping, keys):
    for key in keys:
        if mapping.get(key) is not None:
            return mapping[key]
    return None


class ReadModelBuilder:
    """从 checkpoint-bound SQLite Projection 确定性构建本地 Read Model candidate。"""

    def __init__(self, projection, output_dir=None, as_of=None):
        if not hasattr(projection, "data_dir") or not hasattr(projection, "metadata"):
            raise ReadModelBuilderError("builder 输入必须是 SQLiteProjection 实例")
        self._projection = projection
        self.output_dir = output_dir
        self.as_of = as_of  # 显式 as_of（测试）；None -> checkpoint.created_at

    # ======================================================================
    # 准入（§2）：health == CURRENT_AT_CHECKPOINT，否则 BUILD_NOT_PUBLISHABLE
    # ======================================================================
    def _assert_publishable(self):
        from .sqlite_projection import HEALTH_CURRENT_AT_CHECKPOINT
        try:
            health = self._projection.health()
        except Exception as exc:
            raise BuildNotPublishableError(
                "BUILD_NOT_PUBLISHABLE: projection health 判定失败 -> STOP: %s" % exc) from exc
        if health != HEALTH_CURRENT_AT_CHECKPOINT:
            raise BuildNotPublishableError(
                "BUILD_NOT_PUBLISHABLE: projection health=%s（第一版只允许 "
                "CURRENT_AT_CHECKPOINT）-> STOP" % health)
        meta = self._projection.metadata()
        if not meta or not meta["source_checkpoint_digest"] or not meta["source_canonical_revision"]:
            raise BuildNotPublishableError(
                "BUILD_NOT_PUBLISHABLE: projection 无 checkpoint binding -> STOP")
        ok, errors = self._projection.verify()
        if not ok:
            raise BuildNotPublishableError(
                "BUILD_NOT_PUBLISHABLE: projection verify 失败 -> STOP: %s" % errors[:3])

    # ======================================================================
    # 快照加载（唯一数据源：SQLite Projection + checkpoint metadata；不读 FTS）
    # ======================================================================
    def _load_snapshot(self):
        meta = self._projection.metadata()
        parsed = (self._projection.entities_parsed()
                  if hasattr(self._projection, "entities_parsed") else None)
        entities = {}
        if parsed is not None:
            for eid, etype, entity, edig in parsed:
                entities[eid] = {
                    "entity_type": etype,
                    "entity": entity,
                    "entity_digest": edig,
                }
        else:
            rows = self._projection.entities()
            for row in rows:
                try:
                    entity = json.loads(row["canonical_json"])
                except json.JSONDecodeError as exc:
                    raise ReadModelBuilderError(
                        "投影行 %s canonical_json 损坏" % row["entity_id"]) from exc
                entities[row["entity_id"]] = {
                    "entity_type": row["entity_type"],
                    "entity": entity,
                    "entity_digest": row["entity_digest"],
                }
        rooms = {}
        global_room_id = None
        for eid, rec in entities.items():
            if rec["entity_type"] != "ROOM":
                continue
            entity = rec["entity"]
            rooms[eid] = entity
            if entity.get("room_type") == "GLOBAL":
                global_room_id = eid
        return {
            "meta": meta,
            "entities": entities,
            "rooms": rooms,
            "global_room_id": global_room_id,
        }

    def _bound_checkpoint(self, snapshot):
        store = CheckpointStore(self._projection.data_dir)
        store.load(read_only=True)
        return store.get_by_digest(snapshot["meta"]["source_checkpoint_digest"])

    def _resolve_as_of(self, snapshot):
        if self.as_of is not None:
            return self.as_of
        checkpoint = self._bound_checkpoint(snapshot)
        return checkpoint.get("created_at") if checkpoint else None

    # ======================================================================
    # Room 归属解析（与 FTS 同构的单值语义；RELATION 为双端点并集）
    # ======================================================================
    def _room_of(self, snapshot, entity_type, entity):
        if entity_type == "ROOM":
            return entity["room_id"]
        if entity_type in ("MEMORY", "DECISION", "INCIDENT"):
            return entity.get("room_id")
        if entity_type == "PROMOTION":
            return entity.get("source_room_id")
        if entity_type == "PROVENANCE":
            raw = entity.get("room_scope")
            if raw == "GLOBAL":
                return snapshot["global_room_id"]
            return raw
        return None  # RELATION 走 _rooms_of_relation

    def _rooms_of_relation(self, snapshot, relation):
        rooms = []
        for key in ("from_entity_id", "to_entity_id"):
            eid = relation[key]
            rec = snapshot["entities"].get(eid)
            if rec is None:
                return None  # 端点不可解析（fail-closed，不猜 scope）
            room = self._room_of(snapshot, rec["entity_type"], rec["entity"])
            if room is None or room not in snapshot["rooms"]:
                return None
            rooms.append(room)
        return sorted(set(rooms))

    # ======================================================================
    # Relations 索引（SUPERSEDES / CONTRADICTS 等；Builder 事实只来自 canonical Relation）
    # ======================================================================
    def _build_relation_index(self, snapshot):
        supersedes_out = {}
        supersedes_in = {}
        contradicts = {}
        relations = []
        for eid, rec in snapshot["entities"].items():
            if rec["entity_type"] != "RELATION":
                continue
            rel = rec["entity"]
            relations.append(rel)
            rtype = rel["relation_type"]
            if rtype == "SUPERSEDES" and rel.get("status") == "ACTIVE":
                supersedes_out.setdefault(rel["from_entity_id"], []).append(rel)
                supersedes_in.setdefault(rel["to_entity_id"], []).append(rel)
            if rtype == "CONTRADICTS" and rel.get("status") == "ACTIVE":
                contradicts.setdefault(rel["from_entity_id"], []).append(rel)
                contradicts.setdefault(rel["to_entity_id"], []).append(rel)
        return {
            "supersedes_out": supersedes_out,
            "supersedes_in": supersedes_in,
            "contradicts": contradicts,
            "relations": relations,
        }

    # ======================================================================
    # Current-answer eligibility（契约 §22 规则 1-9；v1 实现，宁缺毋滥）
    # ======================================================================
    def _provenance_pass(self, snapshot, refs):
        """规则 7：provenance 可解析且非全 FAILED。返回 (ok, reasons)。"""
        reasons = []
        unresolved = [r for r in refs if r not in snapshot["entities"]]
        if unresolved:
            return False, ["provenance_unresolved:%s" % ",".join(sorted(unresolved))]
        resolved = [snapshot["entities"][r]["entity"] for r in refs]
        if resolved and all(p.get("verification_status") == "FAILED" for p in resolved):
            return False, ["provenance_failed"]
        return True, []

    def _freshness_pass(self, snapshot, entity):
        """规则 5：FRESH 通过；UNKNOWN 仅当存在已验证高权威来源；STALE/NEEDS_REVERIFY 不过。"""
        freshness = entity.get("freshness_status")
        if freshness == "FRESH":
            return True, []
        if freshness == "UNKNOWN":
            refs = entity.get("provenance_refs") or []
            provs = [snapshot["entities"][r]["entity"] for r in refs
                     if r in snapshot["entities"]]
            if any(p.get("verification_status") == "VERIFIED"
                   and p.get("authority_level") in HIGH_AUTHORITY_LEVELS for p in provs):
                return True, ["freshness_unknown_with_verified_high_authority"]
            return False, ["freshness_unverified_unknown"]
        return False, ["freshness_%s" % (freshness or "unknown").lower()]

    def _temporal_pass(self, entity, as_of_date, from_key, to_key):
        """规则 6：as_of 落在 valid/effective 区间（null=无约束；as_of 缺失=不锚定）。"""
        if as_of_date is None:
            return True, ["temporal_not_anchored"]
        vf = _parse_date(entity.get(from_key))
        vt = _parse_date(entity.get(to_key))
        if vf is not None and vf > as_of_date:
            return False, ["temporal_not_yet_effective"]
        if vt is not None and vt < as_of_date:
            return False, ["temporal_expired"]
        return True, []

    def _base_pass(self, snapshot, entity_type, entity, as_of_date):
        """rules 1/2/3/5/6/7 的基础资格（不含冲突规则 8/9）。返回 (ok, reasons)。"""
        reasons = []
        room_id = self._room_of(snapshot, entity_type, entity)
        room = snapshot["rooms"].get(room_id)
        if room is None:
            return False, ["room_unresolved"]
        rstatus = room.get("status")
        if not (rstatus in DEFAULT_SCOPE_STATUSES and room.get("default_detail_search")):
            reasons.append("room_out_of_default_scope:%s" % (rstatus or "UNKNOWN"))
            return False, reasons
        if entity_type == "MEMORY":
            status = entity.get("status")
            if status == "ARCHIVED":
                reasons.append("lifecycle_archived")
            elif status == "SUPERSEDED":
                reasons.append("lifecycle_superseded")
            ok, r = self._freshness_pass(snapshot, entity)
            if not ok:
                reasons.extend(r)
            ok, r = self._temporal_pass(entity, as_of_date, "valid_from", "valid_to")
            if not ok:
                reasons.extend(r)
            ok, r = self._provenance_pass(snapshot, entity.get("provenance_refs") or [])
            if not ok:
                reasons.extend(r)
        elif entity_type == "DECISION":
            status = entity.get("decision_status")
            if status == "SUPERSEDED":
                reasons.append("lifecycle_superseded")
            elif status == "ARCHIVED":
                reasons.append("lifecycle_archived")
            elif status == "PROPOSED":
                reasons.append("decision_proposed")
            elif status == "REJECTED":
                reasons.append("decision_rejected")
            elif status == "REVOKED":
                reasons.append("decision_revoked")
            elif status == "DEPRECATED":
                reasons.append("decision_deprecated")
            ok, r = self._temporal_pass(entity, as_of_date, "effective_from", "effective_to")
            if not ok:
                reasons.extend(r)
            ok, r = self._provenance_pass(snapshot, entity.get("evidence_refs") or [])
            if not ok:
                reasons.extend(r)
        return not reasons, reasons

    def evaluate(self, snapshot, entity_type, entity, as_of_date, rel_index):
        """契约 §22 多维规则求值 -> eligibility metadata（不替代最终 current ruling）。

        返回 {"applicable", "evaluator", "as_of", "status", "eligible", "reasons",
              "conflicting_with"?}。
        """
        base = {"applicable": True, "evaluator": EVALUATOR_VERSION,
                "as_of": as_of_date.isoformat() if as_of_date is not None else None}
        if entity_type not in ("MEMORY", "DECISION"):
            return {"applicable": False, "note": "only MEMORY/DECISION carry current-answer eligibility"}
        ok, reasons = self._base_pass(snapshot, entity_type, entity, as_of_date)
        if entity_type == "MEMORY" and entity.get("status") == "DISPUTED":
            return dict(base, status="DISPUTED", eligible=False,
                        reasons=reasons + ["disputed_state_no_winner"],
                        conflicting_with=self._conflict_partners(snapshot, entity, rel_index))
        if not ok:
            return dict(base, status="NOT_ELIGIBLE", eligible=False, reasons=reasons)
        # 规则 8/9：active CONTRADICTS 且对方也通过基础资格 -> 无人为裁定，不猜 winner
        partners = self._conflict_partners(snapshot, entity, rel_index)
        if partners:
            return dict(base, status="CURRENT_RULING_NOT_COMPUTED", eligible=False,
                        reasons=["human_ruling_required", "conflict_unresolved"],
                        conflicting_with=partners)
        return dict(base, status="ELIGIBLE", eligible=True, reasons=reasons or ["pass"])

    def _conflict_partners(self, snapshot, entity, rel_index):
        eid = entity.get("memory_id") if "memory_id" in entity else entity.get("decision_id")
        out = []
        for rel in rel_index["contradicts"].get(eid, []):
            other_id = rel["to_entity_id"] if rel["from_entity_id"] == eid else rel["from_entity_id"]
            out.append(other_id)
        return sorted(set(out))

    # ======================================================================
    # 条目渲染（字段白名单 + 派生 + eligibility + provenance 摘要）
    # ======================================================================
    @staticmethod
    def _build_provenance_used_by_index(snapshot):
        id_fields = {
            "MEMORY": "memory_id",
            "DECISION": "decision_id",
            "INCIDENT": "incident_id",
            "RELATION": "relation_id",
            "PROMOTION": "promotion_id",
        }
        used_by = {}
        for rec in snapshot["entities"].values():
            id_field = id_fields.get(rec["entity_type"])
            if id_field is None:
                continue
            ent = rec["entity"]
            ref_owner = ent.get(id_field)
            if ref_owner is None:
                continue
            refs = list(ent.get("provenance_refs") or ()) + list(ent.get("evidence_refs") or ())
            if not refs:
                continue
            for ref in set(refs):
                bucket = used_by.get(ref)
                if bucket is None:
                    used_by[ref] = [ref_owner]
                else:
                    bucket.append(ref_owner)
        return {ref: sorted(owners) for ref, owners in used_by.items()}

    def _entry(self, snapshot, entity_type, entity, as_of_date, rel_index):
        eid = entity[entity_type.lower() + "_id"] if entity_type != "ROOM" else entity["room_id"]
        id_field = {"MEMORY": "memory_id", "DECISION": "decision_id", "INCIDENT": "incident_id",
                    "RELATION": "relation_id", "PROMOTION": "promotion_id",
                    "PROVENANCE": "provenance_id", "ROOM": "room_id"}[entity_type]
        prov_index = None
        if entity_type == "PROVENANCE":
            prov_index = snapshot.get("_provenance_used_by")
            if prov_index is None:
                prov_index = self._build_provenance_used_by_index(snapshot)
                snapshot["_provenance_used_by"] = prov_index
        # A sharded build larger than this cache already skips unchanged
        # buckets. Avoid retaining a second tree of dirty entries after render.
        cache_key = None
        if "_digests" not in snapshot or len(snapshot["entities"]) <= _ENTITY_ENTRY_CACHE_MAX:
            cache_key = _entry_cache_key(snapshot, entity_type, eid, entity, as_of_date, rel_index, prov_index)
        if cache_key is not None:
            cached = _ENTITY_ENTRY_CACHE.get(cache_key)
            if cached is not None:
                return dict(cached[0]), set(cached[1])
        high, kw = _scan_content(entity)
        sensitivity = entity.get("sensitivity_class")
        if high or sensitivity in SENSITIVITY_BLOCKED:
            reason = "secret_pattern_hit" if high else "sensitivity_redacted"
            entry = {
                "entity_id": eid,
                "entity_type": entity_type,
                "publish_status": "READMODEL_PUBLISH_BLOCKED",
                "publish_reason": reason,
                "sensitivity_class": sensitivity,
                "fields": {id_field: eid, "entity_digest": entity.get("entity_digest")},
            }
            if cache_key is not None:
                if len(_ENTITY_ENTRY_CACHE) >= _ENTITY_ENTRY_CACHE_MAX:
                    _ENTITY_ENTRY_CACHE.clear()
                _ENTITY_ENTRY_CACHE[cache_key] = (entry, frozenset(kw))
            return dict(entry), kw
        policy = READMODEL_FIELD_POLICY[entity_type]
        fields = {}
        for field, action in policy.items():
            if action == FIELD_ACTION_ALLOW and field in entity:
                fields[field] = entity[field]
        supersedes = sorted(r["to_entity_id"] for r in rel_index["supersedes_out"].get(eid, []))
        superseded_by = sorted(r["from_entity_id"] for r in rel_index["supersedes_in"].get(eid, []))
        derived = {
            "supersedes": supersedes,
            "superseded_by": superseded_by,
        }
        if entity_type == "PROVENANCE":
            derived["referenced_by"] = list(_reference_owners(prov_index, eid))
        provenance = self._provenance_summary(snapshot, entity)
        eligibility = self.evaluate(snapshot, entity_type, entity, as_of_date, rel_index)
        entry = {
            "entity_id": eid,
            "entity_type": entity_type,
            "publish_status": "EMITTED",
            "sensitivity_class": sensitivity,
            "fields": fields,
            "derived": derived,
            "provenance": provenance,
            "eligibility": eligibility,
        }
        if cache_key is not None:
            if len(_ENTITY_ENTRY_CACHE) >= _ENTITY_ENTRY_CACHE_MAX:
                _ENTITY_ENTRY_CACHE.clear()
            _ENTITY_ENTRY_CACHE[cache_key] = (entry, frozenset(kw))
        return dict(entry), kw

    def _provenance_summary(self, snapshot, entity):
        refs = (entity.get("provenance_refs") or []) + (entity.get("evidence_refs") or [])
        out = []
        for ref in sorted(set(refs)):
            rec = snapshot["entities"].get(ref)
            if rec is None or rec["entity_type"] != "PROVENANCE":
                continue
            prov = rec["entity"]
            out.append({
                "provenance_id": prov["provenance_id"],
                "source_type": prov.get("source_type"),
                "source_ref": prov.get("source_ref"),
                "source_revision": prov.get("source_revision"),
                "authority_level": prov.get("authority_level"),
                "claim_domain": prov.get("claim_domain"),
                "verification_status": prov.get("verification_status"),
                "room_scope": prov.get("room_scope"),
            })
        return out

    # ======================================================================
    # 文件渲染（确定性：全部排序 + JCS JSON）
    # ======================================================================
    def _render(self, snapshot, as_of):
        as_of_date = _parse_date(as_of) if as_of is not None else None
        rel_index = self._build_relation_index(snapshot)
        files = {}
        blocked = []
        keyword_flagged = []

        rooms_by_id = {}
        for eid, room in sorted(snapshot["rooms"].items()):
            entry, kw = self._entry(snapshot, "ROOM", room, as_of_date, rel_index)
            rooms_by_id[eid] = entry
            keyword_flagged.extend(kw)
            if entry["publish_status"] != "EMITTED":
                blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})

        # 实体 -> Room 分组（RELATION 进每个端点 Room；PROVENANCE 按 room_scope）
        grouped = {}
        for eid in sorted(snapshot["entities"]):
            rec = snapshot["entities"][eid]
            etype = rec["entity_type"]
            if etype == "ROOM":
                continue
            entity = rec["entity"]
            if etype == "RELATION":
                room_ids = self._rooms_of_relation(snapshot, entity)
                if room_ids is None:
                    room_ids = [UNRESOLVED_ROOM_BUCKET]
            else:
                room_id = self._room_of(snapshot, etype, entity)
                room_ids = [room_id] if room_id is not None else [UNRESOLVED_ROOM_BUCKET]
            for room_id in room_ids:
                grouped.setdefault(room_id, {}).setdefault(etype, []).append(eid)

        # Room 详情文件 + CLOSED Room 摘要（catalog/summary 可发现，Detail 不进入默认 scope）
        rooms = {}
        for room_id in sorted(snapshot["rooms"]):
            rooms[room_id] = self._render_room(snapshot, room_id, grouped.get(room_id, {}),
                                               as_of_date, rel_index, files,
                                               blocked, keyword_flagged)
            room = snapshot["entities"][room_id]["entity"]
            if room.get("status") == "CLOSED" and room.get("summary_readable"):
                files["catalog/closed-room-summaries/%s.md" % _room_slug(room_id)] = \
                    self._closed_room_summary(snapshot, room_id, room,
                                              grouped.get(room_id, {}), as_of_date,
                                              rel_index, blocked, keyword_flagged)
        unresolved = grouped.get(UNRESOLVED_ROOM_BUCKET, {})
        if unresolved:
            files["catalog/unresolved-rooms.json"] = canonical_json({
                "readmodel_schema_version": READMODEL_SCHEMA_VERSION,
                "room_id": UNRESOLVED_ROOM_BUCKET,
                "note": "derived bucket: room 归属不可解析的实体（fail-closed 不猜 scope）",
                "entities": unresolved,
            }) + "\n"

        # 目录 / 注册表 / 知识图谱 / lineage
        files["catalog/room-registry.json"] = canonical_json(
            self._registry(snapshot, rooms_by_id, files)) + "\n"
        files["catalog/catalog.json"] = canonical_json(
            self._catalog(snapshot, rooms_by_id, rooms, files)) + "\n"
        files["catalog/knowledge-map.jsonl"] = self._knowledge_map(snapshot, rel_index, grouped)
        files["catalog/lineage-index.md"] = self._lineage_index(snapshot, rel_index, grouped)
        files["README.md"] = self._frontdoor_readme(snapshot)

        return files, blocked, keyword_flagged

    def _closed_room_summary(self, snapshot, room_id, room, grouped, as_of_date,
                             rel_index, blocked, keyword_flagged):
        """CLOSED Room 摘要文档（derived display document）：

        Closed != Invisible（catalog/summary 可发现）；Closed Detail != 默认当前上下文。
        只列白名单字段的轻量概览；BLOCKED 实体只列 id 与状态，不复制内容。
        """
        slug = _room_slug(room_id)
        lines = [
            "# Closed Room Summary — %s" % (room.get("title") or room_id),
            "",
            "```text",
            "EMH_ROOM_SUMMARY",
            "room_id: %s" % room_id,
            "status: %s" % (room.get("status") or "UNKNOWN"),
            "closed_at: %s" % (room.get("closed_at") or "n/a"),
            "```",
            "",
            "## 摘要（Summary 层，可读）",
            "",
            "> 本文件由 Read Model Builder 机械派生（derived display document），内容只来自",
            "> READMODEL_FIELD_POLICY 白名单字段，不包含 canonical 原始 JSON。",
            "",
        ]
        for etype in ENTITY_TYPE_ORDER:
            ids = sorted(grouped.get(etype) or [])
            if not ids:
                continue
            lines.append("### %s" % etype)
            lines.append("")
            for eid in ids:
                rec = snapshot["entities"].get(eid)
                if rec is None:
                    continue
                entry, kw = self._entry(snapshot, etype, rec["entity"], as_of_date, rel_index)
                keyword_flagged.extend(kw)
                if entry["publish_status"] != "EMITTED":
                    blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})
                    lines.append("- %s (%s): %s" % (eid, etype, entry["publish_status"]))
                    continue
                fields = entry["fields"]
                title = _first_non_null(fields, (
                    ("title",) if etype in ("DECISION", "INCIDENT") else
                    ("summary", "claim") if etype == "MEMORY" else
                    ("candidate_claim",) if etype == "PROMOTION" else
                    ("source_ref",) if etype == "PROVENANCE" else ("relation_type",)))
                status = _first_non_null(fields, ("status", "decision_status"))
                lines.append("- %s: %s (status=%s, freshness=%s)"
                             % (eid, title, status, fields.get("freshness_status")))
            lines.append("")
        lines.extend([
            "## 使用边界",
            "",
            "- 本摘要允许被普通检索发现（Closed != Invisible）。",
            "- 本房间的 Detail（完整实体内容）默认不进入普通检索，不得作为当前项目事实",
            "  使用（Closed Detail != 默认当前上下文）；读取 Detail 属于显式 scope 请求。",
            "",
            "## 引用",
            "",
            "- Detail 位置：rooms/%s/（显式 scope 请求）" % slug,
        ])
        return "\n".join(lines) + "\n"

    def _render_room(self, snapshot, room_id, grouped, as_of_date, rel_index, files,
                     blocked, keyword_flagged):
        room_rec = snapshot["entities"].get(room_id)
        if room_rec is None:
            return None
        room = room_rec["entity"]
        entry, kw = self._entry(snapshot, "ROOM", room, as_of_date, rel_index)
        if entry["publish_status"] != "EMITTED":
            blocked.append({"entity_id": room_id, "reason": entry["publish_reason"]})
        keyword_flagged.extend(kw)

        slug = _room_slug(room_id)
        status = room.get("status")
        default_scope = status in DEFAULT_SCOPE_STATUSES and room.get("default_detail_search")
        per_type = {}
        for etype in ENTITY_TYPE_ORDER:
            ids = grouped.get(etype) or []
            if not ids:
                continue
            doc = self._type_document(snapshot, etype, ids, as_of_date, rel_index,
                                      room_id, default_scope, blocked, keyword_flagged)
            per_type[etype] = doc
            files["rooms/%s/%s" % (slug, ENTITY_TYPE_FILENAME[etype])] = canonical_json(doc) + "\n"

        counts = {etype: len(doc["entries"]) for etype, doc in per_type.items()}
        readme = self._room_readme(room_id, room, default_scope, counts)
        files["rooms/%s/README.md" % slug] = readme
        return {"entry": entry, "counts": counts, "per_type": per_type}

    def _type_document(self, snapshot, etype, ids, as_of_date, rel_index, room_id,
                       default_scope, blocked, keyword_flagged):
        entries = []
        for eid in ids:
            rec = snapshot["entities"][eid]
            entry, kw = self._entry(snapshot, etype, rec["entity"], as_of_date, rel_index)
            keyword_flagged.extend(kw)
            if entry["publish_status"] != "EMITTED":
                blocked.append({"entity_id": eid, "reason": entry["publish_reason"]})
            entries.append(entry)
        entries.sort(key=lambda e: e["entity_id"])
        sections = self._sections(etype, entries)
        doc = {
            "room_id": room_id,
            "entity_type": etype,
            "default_scope": default_scope,
            "explicit_scope_required": not default_scope,
            "sections": sections,
            "entries": entries,
        }
        if etype == "DECISION":
            doc["lineage"] = self._decision_lineage(snapshot, rel_index, room_id)
        return doc

    def _sections(self, etype, entries):
        eligible = [e["entity_id"] for e in entries
                    if e.get("eligibility", {}).get("status") == "ELIGIBLE"]
        disputed = [e["entity_id"] for e in entries
                    if e.get("eligibility", {}).get("status")
                    in ("DISPUTED", "CURRENT_RULING_NOT_COMPUTED")]
        blocked_ids = [e["entity_id"] for e in entries
                       if e.get("publish_status") != "EMITTED"]
        classified = set(eligible).union(disputed)
        historical = [e["entity_id"] for e in entries
                      if e["entity_id"] not in classified
                      and e.get("publish_status") == "EMITTED"]
        if etype == "MEMORY":
            stale = [e["entity_id"] for e in entries
                     if e.get("fields", {}).get("freshness_status") in ("STALE", "NEEDS_REVERIFY")]
            superseded = [e["entity_id"] for e in entries
                          if e.get("fields", {}).get("status") == "SUPERSEDED"]
            return {"current_candidates": eligible, "historical": historical,
                    "stale": stale, "superseded": superseded, "disputed": disputed,
                    "blocked": blocked_ids}
        if etype == "DECISION":
            return {"current_candidates": eligible, "historical": historical,
                    "disputed": disputed, "blocked": blocked_ids}
        if etype == "INCIDENT":
            active = [e["entity_id"] for e in entries
                      if e.get("fields", {}).get("status") in ("OPEN", "MITIGATED")]
            return {"active": active,
                    "historical": [e["entity_id"] for e in entries
                                   if e["entity_id"] not in active],
                    "blocked": blocked_ids}
        if etype == "RELATION":
            active = [e["entity_id"] for e in entries
                      if e.get("fields", {}).get("status") == "ACTIVE"]
            return {"active": active,
                    "historical": [e["entity_id"] for e in entries
                                   if e["entity_id"] not in active],
                    "blocked": blocked_ids}
        if etype == "PROMOTION":
            active = [e["entity_id"] for e in entries
                      if e.get("fields", {}).get("status")
                      in ("CANDIDATE", "UNDER_REVIEW", "APPROVED")]
            return {"active": active,
                    "completed": [e["entity_id"] for e in entries
                                  if e["entity_id"] not in active],
                    "blocked": blocked_ids}
        return {"all": [e["entity_id"] for e in entries], "blocked": blocked_ids}

    def _decision_lineage(self, snapshot, rel_index, room_id, *, room_decisions=None):
        if room_decisions is None:
            dec_ids = {eid for eid, rec in snapshot["entities"].items()
                       if rec["entity_type"] == "DECISION"
                       and self._room_of(snapshot, "DECISION", rec["entity"]) == room_id}
        else:
            dec_ids = set(room_decisions)
        heads = [eid for eid in sorted(dec_ids)
                 if not any(r["from_entity_id"] in dec_ids
                            for r in rel_index["supersedes_in"].get(eid, []))]
        chains = []
        for head in heads:
            chain = [head]
            seen = {head}
            while True:
                nxt = [r["to_entity_id"] for r in rel_index["supersedes_out"].get(chain[-1], [])
                       if r["to_entity_id"] in dec_ids and r["to_entity_id"] not in seen]
                if not nxt:
                    break
                nxt.sort()
                seen.update(nxt)
                chain.append(nxt[0])
            chains.append({"head": head, "chain": chain})
        return chains

    # ======================================================================
    # 注册表 / 目录 / 知识图谱 / lineage / README
    # ======================================================================
    def _registry(self, snapshot, rooms_by_id, files):
        rows = []
        for room_id, entry in sorted(rooms_by_id.items()):
            room = snapshot["entities"][room_id]["entity"]
            slug = _room_slug(room_id)
            status = room.get("status")
            default_scope = status in DEFAULT_SCOPE_STATUSES and room.get("default_detail_search")
            row = {
                "room_id": room_id,
                "title": room.get("title"),
                "room_type": room.get("room_type"),
                "status": status,
                "project_id": room.get("project_id"),
                "default_detail_search": room.get("default_detail_search"),
                "catalog_discoverable": room.get("catalog_discoverable"),
                "summary_readable": room.get("summary_readable"),
                "sensitivity_class": room.get("sensitivity_class"),
                "detail_in_default_scope": default_scope if entry["publish_status"] == "EMITTED" else False,
                "publish_status": entry["publish_status"],
            }
            if entry["publish_status"] == "EMITTED":
                row["detail_pointer"] = "rooms/%s/" % slug
                row["summary_pointer"] = (
                    "catalog/closed-room-summaries/%s.md" % slug
                    if status == "CLOSED" and room.get("summary_readable") else None)
            rows.append(row)
        return {
            "readmodel_schema_version": READMODEL_SCHEMA_VERSION,
            "default_detail_scope_rule": "GLOBAL/ALWAYS + ACTIVE(default_detail_search=true)",
            "closed_room_rule": "Closed != Invisible（catalog/summary 可发现）；Closed Detail != "
                                "默认当前上下文（detail 需显式 scope 请求）",
            "derived_fields": ["detail_pointer", "summary_pointer", "detail_in_default_scope",
                               "publish_status"],
            "rooms": rows,
        }

    def _catalog(self, snapshot, rooms_by_id, rooms, files):
        room_entries = []
        for room_id, entry in sorted(rooms_by_id.items()):
            if entry["publish_status"] != "EMITTED":
                room_entries.append({
                    "room_id": room_id, "status": entry["fields"].get("status"),
                    "publish_status": "READMODEL_PUBLISH_BLOCKED",
                })
                continue
            room = snapshot["entities"][room_id]["entity"]
            slug = _room_slug(room_id)
            status = room.get("status")
            default_scope = status in DEFAULT_SCOPE_STATUSES and room.get("default_detail_search")
            search_scope = ("always" if status == "ALWAYS"
                            else "default" if default_scope else "catalog_only")
            summaries = []
            for etype in ENTITY_TYPE_ORDER:
                doc = rooms[room_id]["per_type"].get(etype)
                if not doc:
                    continue
                for ent in doc["entries"]:
                    if ent["publish_status"] != "EMITTED":
                        summaries.append({
                            "entity_id": ent["entity_id"], "entity_type": etype,
                            "publish_status": "READMODEL_PUBLISH_BLOCKED",
                            "detail_pointer": "rooms/%s/%s" % (slug, ENTITY_TYPE_FILENAME[etype]),
                        })
                        continue
                    fields = ent["fields"]
                    summaries.append({
                        "entity_id": ent["entity_id"],
                        "entity_type": etype,
                        "title": _first_non_null(fields, (
                            ("title",) if etype == "DECISION" else
                            ("title",) if etype == "INCIDENT" else
                            ("summary", "claim") if etype == "MEMORY" else
                            ("candidate_claim",) if etype == "PROMOTION" else
                            ("source_ref",) if etype == "PROVENANCE" else
                            ("relation_type",))),
                        "status": _first_non_null(fields, ("status", "decision_status",
                                                           "incident_status")),
                        "freshness_status": fields.get("freshness_status"),
                        "eligibility_status": ent.get("eligibility", {}).get("status"),
                        "detail_pointer": "rooms/%s/%s" % (slug, ENTITY_TYPE_FILENAME[etype]),
                    })
            room_entries.append({
                "room_id": room_id,
                "title": room.get("title"),
                "status": status,
                "room_type": room.get("room_type"),
                "search_scope": search_scope,
                "detail_pointer": "rooms/%s/" % slug,
                "summary_pointer": ("catalog/closed-room-summaries/%s.md" % slug
                                    if status == "CLOSED" and room.get("summary_readable") else None),
                "entity_counts": rooms[room_id]["counts"],
                "entity_summaries": summaries,
            })
        return {
            "readmodel_schema_version": READMODEL_SCHEMA_VERSION,
            "canonical_revision": snapshot["meta"]["source_canonical_revision"],
            "note": "catalog 告诉外部消费者“有什么”，不把全部 Detail 塞进首页；"
                    "detail 一律经 detail_pointer 进入 scoped Room Detail",
            "derived_fields": ["search_scope", "detail_pointer", "summary_pointer",
                               "entity_counts", "entity_summaries"],
            "rooms": room_entries,
        }

    def _knowledge_map(self, snapshot, rel_index, grouped):
        lines = []
        for rel in sorted(rel_index["relations"], key=lambda r: r["relation_id"]):
            room_ids = self._rooms_of_relation(snapshot, rel)
            lines.append(canonical_json({
                "relation_id": rel["relation_id"],
                "relation_type": rel["relation_type"],
                "from_entity_type": rel["from_entity_type"],
                "from_entity_id": rel["from_entity_id"],
                "to_entity_type": rel["to_entity_type"],
                "to_entity_id": rel["to_entity_id"],
                "status": rel.get("status"),
                "rooms": room_ids if room_ids is not None else [UNRESOLVED_ROOM_BUCKET],
                "provenance_refs": rel.get("provenance_refs") or [],
            }))
        return "".join(line + "\n" for line in lines)

    def _lineage_index(self, snapshot, rel_index, grouped):
        lines = ["# EMH Lineage Index (derived from canonical SUPERSEDES relations)",
                 "",
                 "> 全部 lineage 由 canonical Relation SUPERSEDES（new -> old）机械派生；",
                 "> 实体不持久化 supersedes/superseded_by 字段（Final Hardening H2）。",
                 "> derived fields: superseded_by / supersedes / chain。",
                 ""]
        for room_id in sorted(snapshot["rooms"]):
            room = snapshot["entities"][room_id]["entity"]
            slug = _room_slug(room_id)
            lines.append("## Room: %s (%s)" % (room_id, room.get("status")))
            lines.append("")
            for etype in ("DECISION", "MEMORY"):
                # 从 grouped 重建 room 内该类型 id 列表
                ids = grouped.get(room_id, {}).get(etype, [])
                if not ids:
                    continue
                lines.append("### %s supersession chains" % etype)
                supersedes_in = rel_index["supersedes_in"]
                supersedes_out = rel_index["supersedes_out"]
                if not supersedes_in and not supersedes_out:
                    lines.extend("- " + eid for eid in sorted(ids))
                    lines.append("")
                    continue
                id_set = set(ids)
                heads = [eid for eid in sorted(ids)
                         if not supersedes_in.get(eid)]
                for head in heads:
                    chain = [head]
                    seen = {head}
                    while True:
                        nxt = sorted(r["to_entity_id"] for r in supersedes_out.get(chain[-1], [])
                                     if r["to_entity_id"] in id_set and r["to_entity_id"] not in seen)
                        if not nxt:
                            break
                        seen.add(nxt[0])
                        chain.append(nxt[0])
                    lines.append("- " + " -> ".join(chain))
                lines.append("")
        return "\n".join(lines)

    def _frontdoor_readme(self, snapshot):
        meta = snapshot["meta"]
        return (
            "# Engineering Memory Hub — Read Model\n"
            "\n"
            "```text\n"
            "EMH_FRONTDOOR_V1\n"
            "EMH_SCHEMA=0.1\n"
            "EMH_CANONICAL_REVISION=%s\n"
            "EMH_ARTIFACT=GENERATED_READMODEL_CANDIDATE\n"
            "```\n"
            "\n"
            "本 Read Model 由 Deterministic Read Model Builder v0.1 从 checkpoint-bound\n"
            "SQLite Projection 确定性生成（Builder artifact）。\n"
            "\n"
            "## Publication 状态\n"
            "\n"
            "- manifest.json 与本文件只声明 Builder artifact role（artifact_role），"
            "不声明 GitHub 发布状态。\n"
            "- 已发布版本的 Publication 状态以 publish receipt + Git commit 为事实来源："
            "catalog/publish-receipt.json（publisher-owned，由 Publish Gate 在"
            "destination 生成）。\n"
            "- canonical_revision（Canonical Memory revision）、candidate output_digest\n"
            "  （Builder artifact identity）、Git commit（published Read Model revision）\n"
            "  三者不得混用。\n"
            "\n"
            "## 固定阅读顺序（Front Door，新会话从本文件开始）\n"
            "\n"
            "1. 本文件（README.md）— 找到 EMH_FRONTDOOR_V1 锚点\n"
            "2. catalog/room-registry.json — Room 状态与默认 Detail scope 边界\n"
            "3. catalog/catalog.json — 每个 Room 有什么（实体目录与 detail 指针）\n"
            "4. 按问题进入 scoped Room Detail：rooms/<room>/README.md -> <entity-type>.json\n"
            "\n"
            "禁止：跳过 Front Door 直接全量扫描；CLOSED/ARCHIVED Room 的 Detail 不在\n"
            "默认 scope 内，必须先经 catalog/closed-room-summaries/ 读取摘要，只有显式\n"
            "scope 请求才允许读取其 Detail。\n"
            "\n"
            "## 默认 Detail scope（冻结语义）\n"
            "\n"
            "- GLOBAL/ALWAYS Room：总是参与\n"
            "- ACTIVE Room with default_detail_search=true：参与\n"
            "- CLOSED/ARCHIVED Room：catalog/summary 可发现，Detail 不进入默认 scope\n"
            "\n"
            "## 说明\n"
            "\n"
            "- 本输出是 Builder 确定性产物（artifact_role=GENERATED_READMODEL_CANDIDATE），\n"
            "  manifest.json 记录 canonical_revision 与确定性摘要；canonical_revision\n"
            "  只来自 Projection checkpoint binding。\n"
            "- 事实内容直接来自 canonical_entities + canonical Relations + checkpoint\n"
            "  metadata；检索 ranking 不参与任何事实裁决。\n"
            "- 敏感内容按 READMODEL_FIELD_POLICY 过滤；命中高风险规则的 Detail 标记\n"
            "  READMODEL_PUBLISH_BLOCKED（宁可不生成）。\n"
            % meta["source_canonical_revision"])

    def _room_readme(self, room_id, room, default_scope, counts):
        status = room.get("status")
        scope = "DEFAULT" if default_scope else "EXPLICIT_ONLY"
        pointer_lines = "\n".join(
            "- [%s](%s)" % (etype, ENTITY_TYPE_FILENAME[etype])
            for etype in ENTITY_TYPE_ORDER if etype in counts)
        notice = ("CLOSED Room：Detail 冻结、不进入默认 scope；读取本 Detail 属于显式 scope "
                  "请求，结论不得作为其他 Room 的当前事实。\n" if status == "CLOSED"
                  else "ARCHIVED Room：只可追溯，不参与任何当前检索。\n" if status == "ARCHIVED"
                  else "GLOBAL/ACTIVE Room：Detail 在默认 scope 内。\n")
        return (
            "# EMH_ROOM_DETAIL_V1\n"
            "\n"
            "```text\n"
            "room_id: %s\n"
            "status: %s\n"
            "scope: %s\n"
            "```\n"
            "\n"
            "## 实体文件\n"
            "\n"
            "%s\n"
            "\n"
            "## Room 边界\n"
            "\n"
            "- default_detail_search=%s\n"
            "- catalog_discoverable=%s\n"
            "- summary_readable=%s\n"
            "- %s"
            % (room_id, status, scope, pointer_lines,
               str(bool(room.get("default_detail_search"))).lower(),
               str(bool(room.get("catalog_discoverable"))).lower(),
               str(bool(room.get("summary_readable"))).lower(), notice))

    # ======================================================================
    # 输出校验（§15/§17：失败构建不得成为 READY）
    # ======================================================================
    def _validate_files(self, files, blocked, keyword_flagged):
        if "README.md" not in files or FRONTDOOR_MARKER not in files["README.md"]:
            raise BuildInvalidError("READ MODEL INVALID: README 缺少 EMH_FRONTDOOR_V1")
        if "FTS" in files["README.md"]:
            raise BuildInvalidError("READ MODEL INVALID: README 不得包含 FTS-first 引导")
        for path in ("catalog/room-registry.json", "catalog/catalog.json",
                     "catalog/knowledge-map.jsonl", "catalog/lineage-index.md"):
            if path not in files:
                raise BuildInvalidError("READ MODEL INVALID: 缺少 %s" % path)
        for path, content in files.items():
            if not isinstance(content, str):
                raise BuildInvalidError("READ MODEL INVALID: %s 非文本内容" % path)
        registry = json.loads(files["catalog/room-registry.json"])
        catalog = json.loads(files["catalog/catalog.json"])
        for room in registry["rooms"]:
            if room["publish_status"] != "EMITTED":
                continue
            for key in ("detail_pointer",):
                target = room[key]
                # detail_pointer 指向目录：目录下至少存在 README.md
                if not any(p.startswith(target) for p in files):
                    raise BuildInvalidError("READ MODEL INVALID: 指针不可解析 %s" % target)
            if room["summary_pointer"] and room["summary_pointer"] not in files:
                raise BuildInvalidError("READ MODEL INVALID: 指针不可解析 %s"
                                        % room["summary_pointer"])
        for room in catalog["rooms"]:
            if room.get("publish_status") == "READMODEL_PUBLISH_BLOCKED":
                continue
            if room["detail_pointer"] and not any(
                    p.startswith(room["detail_pointer"]) for p in files):
                raise BuildInvalidError("READ MODEL INVALID: catalog 指针不可解析 %s"
                                        % room["detail_pointer"])
            if room["summary_pointer"] and room["summary_pointer"] not in files:
                raise BuildInvalidError("READ MODEL INVALID: catalog 指针不可解析 %s"
                                        % room["summary_pointer"])
            for summary in room["entity_summaries"]:
                if summary["detail_pointer"] not in files:
                    raise BuildInvalidError("READ MODEL INVALID: 实体指针不可解析 %s"
                                            % summary["detail_pointer"])
        # 全量输出二次扫描（纵深防御）：JSON/JSONL 按 semantic values 扫描，
        # 其余文本按原始内容扫描；高风险 pattern 命中 -> INVALID。
        for path, content in files.items():
            high, _ = _scan_output_content(path, content)
            if high:
                raise BuildInvalidError(
                    "READ MODEL INVALID: 输出文件 %s 命中高风险 pattern %s"
                    % (path, sorted(high)))
        # §12 禁止 dump 完整 canonical_json：逐实体机械校验
        file_indices = []
        for path, content in files.items():
            idx = _build_digest_position_index(content)
            file_indices.append((path, content, {"_digest_index": idx}, idx))
        for eid, rec in sorted(self._snapshot_cache.items()):
            entity = rec["entity"]
            digest = entity.get("entity_digest")
            has_digest = isinstance(digest, str) and len(digest) == 64
            dump = None
            for path, content, starts, idx in file_indices:
                if has_digest and digest not in idx:
                    continue
                if dump is None:
                    dump = canonical_json(entity)
                if _canonical_dump_present(content, dump, starts, entity_digest=digest):
                    raise BuildInvalidError(
                        "READ MODEL INVALID: %s 包含完整 canonical_json dump（%s）" % (path, eid))

    # ======================================================================
    # Manifest（§14/§18）
    # ======================================================================
    def _make_manifest(self, snapshot, files, as_of, generated_at, blocked, keyword_flagged):
        meta = snapshot["meta"]
        file_hashes = {}
        for path in sorted(files):
            if path == "manifest.json":
                continue
            file_hashes[path] = _sha256_text(files[path])
        output_digest = jcs_sha256_hex({"files": file_hashes})
        checkpoint = self._bound_checkpoint(snapshot)
        return {
            "readmodel_schema_version": READMODEL_SCHEMA_VERSION,
            "builder_version": BUILDER_VERSION,
            "canonical_revision": meta["source_canonical_revision"],
            "source_checkpoint_digest": meta["source_checkpoint_digest"],
            "source_state_digest": meta["state_digest"],
            "checkpoint_id": checkpoint["checkpoint_id"] if checkpoint else None,
            "checkpoint_created_at": checkpoint["created_at"] if checkpoint else None,
            "as_of": as_of,
            "generated_at": generated_at,
            "file_count": len(file_hashes),
            "files": file_hashes,
            "output_digest": output_digest,
            "build_status": BUILD_STATUS_READY,
            "artifact_role": "GENERATED_READMODEL_CANDIDATE",
            "fts_dependency": "NONE",
            "atomicity": "STAGED_SWAP_NOT_POWER_LOSS_ATOMIC_ON_WINDOWS",
            "default_detail_scope": "GLOBAL/ALWAYS + ACTIVE(default_detail_search=true)",
            "closed_room_policy": "catalog/summary discoverable; detail requires explicit scope",
            "sanitization": {
                "policy": "READMODEL_FIELD_POLICY v1 + HIGH_RISK_SECRET_PATTERNS + sensitivity REDACT",
                "blocked_entities": blocked,
                "flagged_keyword_only": sorted(set(keyword_flagged)),
                "note": "关键词过滤不是绝对安全；高风险 pattern 与敏感等级才是 BLOCK 依据",
            },
        }

    # ======================================================================
    # 原子提交（§17：staged swap；Windows 如实报告）
    # ======================================================================
    @staticmethod
    def _rename_directory(source, destination):
        """Bounded recovery from Windows readers temporarily denying rename.

        Never change permissions or repeat an operation whose source/destination
        changed. Persistent access denial remains an error, including on rollback.
        """
        identity = os.stat(source, follow_symlinks=False)
        identity = (identity.st_dev, identity.st_ino, identity.st_mode)
        deadline = time.monotonic() + 1.0
        delays = (0.01, 0.02, 0.04, 0.08, 0.16, 0.20, 0.20, 0.20)
        first_error = None
        for attempt in range(len(delays) + 1):
            try:
                os.rename(source, destination)
                return
            except OSError as exc:
                if first_error is None:
                    first_error = exc
                if (os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33)
                        or attempt == len(delays)):
                    raise first_error
                delay = delays[attempt]
                if time.monotonic() + delay >= deadline:
                    raise first_error
                logging.getLogger(__name__).warning(
                    "Read Model rename denied temporarily: winerror=%s attempt=%s",
                    exc.winerror, attempt + 1)
                time.sleep(delay)
                try:
                    current = os.stat(source, follow_symlinks=False)
                except OSError:
                    raise first_error
                if ((current.st_dev, current.st_ino, current.st_mode) != identity
                        or os.path.lexists(destination)
                        or time.monotonic() >= deadline):
                    raise first_error

    def _commit(self, files):
        final = os.path.abspath(self.output_dir)
        parent = os.path.dirname(final)
        os.makedirs(parent, exist_ok=True)
        tmp = os.path.join(parent, os.path.basename(final) + ".tmp-" + str(os.getpid()))
        if os.path.exists(tmp):
            shutil.rmtree(tmp)
        os.makedirs(tmp)
        try:
            # manifest.json 最后写入（其余文件顺序无关紧要，但统一排序保证可复现）
            for path in sorted(files):
                if path == "manifest.json":
                    continue
                target = os.path.join(tmp, path)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "w", encoding="utf-8", newline="") as f:
                    f.write(files[path])
            with open(os.path.join(tmp, "manifest.json"), "w", encoding="utf-8", newline="") as f:
                f.write(files["manifest.json"])
            # staged swap：final -> prev -> tmp -> final -> 删除 prev
            prev = os.path.join(parent, os.path.basename(final) + ".prev-" + str(os.getpid()))
            if os.path.exists(prev):
                shutil.rmtree(prev)
            had_prev = os.path.exists(final)
            if had_prev:
                self._rename_directory(final, prev)
            try:
                self._rename_directory(tmp, final)
            except BaseException:
                if had_prev:
                    self._rename_directory(prev, final)
                raise
            if had_prev:
                shutil.rmtree(prev, ignore_errors=True)
        except BaseException:
            if os.path.exists(tmp):
                shutil.rmtree(tmp, ignore_errors=True)
            raise
        # 清理同目录遗留 tmp（防御）
        for name in os.listdir(parent):
            if name.startswith(os.path.basename(final) + ".tmp-"):
                shutil.rmtree(os.path.join(parent, name), ignore_errors=True)

    # ======================================================================
    # 主入口
    # ======================================================================
    @_reuse_build_scans
    def build(self, commit=True):
        """从 checkpoint-bound projection 构建 Read Model。

        commit=True：原子写入 self.output_dir（默认 <workspace>/readmodel/generated-v0.1）。
        commit=False：仅返回 (files, manifest) 不落盘（测试用）。
        """
        self._assert_publishable()
        snapshot = self._load_snapshot()
        self._snapshot_cache = snapshot["entities"]  # 供 _validate_files 的 raw-dump 校验
        as_of = self._resolve_as_of(snapshot)
        files, blocked, keyword_flagged = self._render(snapshot, as_of)
        self._validate_files(files, blocked, keyword_flagged)
        generated_at = _now_iso()
        manifest = self._make_manifest(snapshot, files, as_of, generated_at,
                                       blocked, keyword_flagged)
        files["manifest.json"] = canonical_json(manifest) + "\n"
        if not commit:
            return {"files": files, "manifest": manifest, "output_dir": None,
                    "build_status": BUILD_STATUS_BUILDING}
        if self.output_dir is None:
            raise ReadModelBuilderError("commit=True 需要 output_dir")
        self._commit(files)
        return {
            "output_dir": os.path.abspath(self.output_dir),
            "build_status": BUILD_STATUS_READY,
            "canonical_revision": manifest["canonical_revision"],
            "source_checkpoint_digest": manifest["source_checkpoint_digest"],
            "source_state_digest": manifest["source_state_digest"],
            "readmodel_schema_version": READMODEL_SCHEMA_VERSION,
            "builder_version": BUILDER_VERSION,
            "file_count": manifest["file_count"],
            "output_digest": manifest["output_digest"],
            "files": manifest["files"],
            "as_of": as_of,
            "generated_at": generated_at,
            "fts_dependency": "NONE",
            "artifact_role": "GENERATED_READMODEL_CANDIDATE",
            "atomicity": manifest["atomicity"],
            "blocked_entities": blocked,
        }


def _sha256_text(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
