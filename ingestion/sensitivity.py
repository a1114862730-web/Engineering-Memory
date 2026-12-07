"""SensitivityClassifier：Ingestion 层敏感度五级分类（GOAL-EMH-3 §9）。

五级（ingestion 层内部类别，与 canonical sensitivityClass 四枚举不同域）：
  PUBLIC_SAFE / INTERNAL / CONFIDENTIAL / SECRET_BLOCKED / UNKNOWN_REVIEW_REQUIRED

规则（保守优先，机械可测）：
1. 命中 HIGH_RISK_SECRET_PATTERNS（与 readmodel_builder 同一模式集合）-> SECRET_BLOCKED；
   secret 形态是内容事实，hint 不可覆盖（发现 secret -> zero canonical append）。
2. hint（调用方提示，不等于 canonical ruling）：SECRET_BLOCKED 优先于 hint；
   其余按 hint 映射。
3. 内容关键词信号：confidential/restricted/机密 -> CONFIDENTIAL；
   internal/内部 -> INTERNAL。
4. 机器可验证类型（TEST_RESULT / RUNTIME_RECEIPT / POWERSHELL_FACT）无信号 -> PUBLIC_SAFE。
5. 其他类型无信号 / 空文本 -> UNKNOWN_REVIEW_REQUIRED（人工 review 边界）。

canonical 映射（Normalizer 调用）：
  PUBLIC_SAFE -> PUBLIC；INTERNAL -> INTERNAL；CONFIDENTIAL -> CONFIDENTIAL；
  SECRET_BLOCKED / UNKNOWN_REVIEW_REQUIRED 不直接映射——SECRET_BLOCKED 强制
  zero append；UNKNOWN_REVIEW_REQUIRED 由 approve 阶段显式人工裁定
  （裁定前保守按 INTERNAL）。
"""
import json
import re

from runtime.readmodel_builder import (
    HIGH_RISK_SECRET_PATTERNS, credential_key_name_of,
    is_literal_escape_credential_key,
)
from runtime.jcs import SAFE_INT_MAX, SAFE_INT_MIN

PUBLIC_SAFE = "PUBLIC_SAFE"
INTERNAL = "INTERNAL"
CONFIDENTIAL = "CONFIDENTIAL"
SECRET_BLOCKED = "SECRET_BLOCKED"
UNKNOWN_REVIEW_REQUIRED = "UNKNOWN_REVIEW_REQUIRED"

SENSITIVITY_CLASSES = (
    PUBLIC_SAFE, INTERNAL, CONFIDENTIAL, SECRET_BLOCKED, UNKNOWN_REVIEW_REQUIRED,
)

# Structured material semantic inspection：判定域与 durable JCS 域保持一致，但
# secret 判定永远针对原始 semantic string leaf，而不是 JSON/JCS representation。
SEMANTIC_SAFE = "SAFE"
SEMANTIC_SECRET_BLOCKED = SECRET_BLOCKED
SEMANTIC_INVALID_INPUT = "INVALID_INPUT"

SEMANTIC_MAX_DEPTH = 64
SEMANTIC_MAX_NODES = 10000
SEMANTIC_MAX_STRING_CHARS = 1024 * 1024

# hint 接受值（五级或 canonical 四枚举；统一归一化到五级）
_HINT_MAP = {
    PUBLIC_SAFE: PUBLIC_SAFE, "PUBLIC": PUBLIC_SAFE,
    INTERNAL: INTERNAL,
    CONFIDENTIAL: CONFIDENTIAL, "RESTRICTED": CONFIDENTIAL,
    SECRET_BLOCKED: SECRET_BLOCKED,
    UNKNOWN_REVIEW_REQUIRED: UNKNOWN_REVIEW_REQUIRED,
}

# 机器可验证类型：内容形态即事实，无信号时默认 PUBLIC_SAFE
MACHINE_VERIFIABLE_TYPES = ("TEST_RESULT", "RUNTIME_RECEIPT", "POWERSHELL_FACT")

# 已知项目根路径掩蔽占位符（GOAL-EMH-10 P1 fix）：项目文档自引用自身绝对路径
# （如 D:\\quant-research-workbench）是公开项目身份的一部分，不是 secret；
# 掩蔽仅作用于 classify 输入（不落盘、不改 envelope），其余绝对路径（用户目录/
# UNC/任意盘符）仍由 HIGH_RISK_SECRET_PATTERNS 阻断。项目根列表由应用层
# （write_loop）注入，本模块保持纯判定、零新依赖。
PROJECT_ROOT_PLACEHOLDER = "%PROJECT_ROOT%"


def mask_known_project_paths(text, project_roots=()):
    """把已知项目根路径（反斜杠/正斜杠两种形式）替换为中性占位符。"""
    if not text:
        return text
    masked = text
    for root in project_roots or ():
        if not isinstance(root, str) or not root.strip():
            continue
        masked = masked.replace(root, PROJECT_ROOT_PLACEHOLDER)
        masked = masked.replace(root.replace("\\", "/"), PROJECT_ROOT_PLACEHOLDER)
    return masked

# 内容关键词信号（仅作无 hint 时的保守信号，不覆盖 secret pattern）
_CONFIDENTIAL_MARKERS = re.compile(
    r"(?i)\b(confidential|restricted)\b|机密|绝密|内部资料")
_INTERNAL_MARKERS = re.compile(r"(?i)\binternal\b|内部")


class SensitivityClassifier:
    """五级分类器；classify 不修改任何状态（纯判定）。"""

    def classify(self, text, hint=None, source_type=None):
        """文本 -> (sensitivity_class, [reasons])。

        text: source 解码文本（供 secret 形态扫描）；hint: 调用方提示；
        source_type: envelope.source_type（无信号时的机器可验证默认）。
        """
        reasons = []
        if not isinstance(text, str) or not text.strip():
            reasons.append("empty_text")
            return UNKNOWN_REVIEW_REQUIRED, reasons
        # 1. secret 形态优先（不可被 hint 覆盖）
        for pattern in HIGH_RISK_SECRET_PATTERNS:
            if pattern.search(text):
                reasons.append("secret_pattern_hit:%s" % pattern.pattern)
        if reasons and reasons[0].startswith("secret_pattern_hit"):
            return SECRET_BLOCKED, reasons
        # 2. hint 映射
        if hint is not None:
            norm = _HINT_MAP.get(hint)
            if norm is None:
                reasons.append("unknown_hint:%r" % (hint,))
            else:
                reasons.append("hint:%s" % norm)
                if norm == SECRET_BLOCKED:
                    return SECRET_BLOCKED, reasons
                return norm, reasons
        # 3. 内容关键词信号
        if _CONFIDENTIAL_MARKERS.search(text):
            reasons.append("confidential_marker")
            return CONFIDENTIAL, reasons
        if _INTERNAL_MARKERS.search(text):
            reasons.append("internal_marker")
            return INTERNAL, reasons
        # 4. 机器可验证类型默认
        if source_type in MACHINE_VERIFIABLE_TYPES:
            reasons.append("machine_verifiable:%s" % (source_type,))
            return PUBLIC_SAFE, reasons
        # 5. 其他 -> 人工 review
        reasons.append("needs_human_review")
        return UNKNOWN_REVIEW_REQUIRED, reasons

    def canonical_sensitivity(self, sensitivity_class):
        """ingestion 五级 -> canonical sensitivityClass（SECRET_BLOCKED 无映射）。"""
        return {
            PUBLIC_SAFE: "PUBLIC",
            INTERNAL: "INTERNAL",
            CONFIDENTIAL: "CONFIDENTIAL",
            UNKNOWN_REVIEW_REQUIRED: "INTERNAL",  # 裁定前保守（approve 可显式覆盖）
        }[sensitivity_class]


_SENSITIVITY_RANK = {
    PUBLIC_SAFE: 0,
    UNKNOWN_REVIEW_REQUIRED: 1,
    INTERNAL: 2,
    CONFIDENTIAL: 3,
    SECRET_BLOCKED: 4,
}


#: 结构化扫描的内部标记：该字符串是某个 dict 的 **key**。用 NUL 前缀把"结构位置"
#: 传给叶子判定，而不是靠行内上下文猜——散文里的字段名与真正的键名必须分开。
_STRUCTURAL_KEY_MARKER = "\x00KEY\x00"


def _credential_key_specimen(text):
    """把"键名 + **分隔符 + 值**"归一成纯键名（仅限凭据键名），否则 None。

    适用的两类值：

      * **字面转义**：`token=\\nabcdefghijklmnop`（两字符 `\\n`）。它不是
        whitespace，因此行内赋值规则与其它形态规则都不命中；
      * **真实控制字符**：`token=\\n…` 里的 `\\n` 是真正的换行。行内规则能命中
        它，但结构化扫描是按叶子逐个检查的，key 叶子里的换行值不该被放过。

    两种情况都只在"整段文本就是这个键名的声明位置"时算数。`api_key` 系键名
    按既有分类器语义**不参与**字面转义判定（`api_key=\\n…` 一直是 SAFE）。
    返回归一后的键名，供调用方按内容取规则（诊断不得回显叶子原文）。
    """
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    for separator in ("=", ":"):
        if separator not in stripped:
            continue
        head, _sep, tail = stripped.partition(separator)
        literal_escape = (len(tail) > 2 and tail[0] == "\\"
                          and tail[1] in "nrt" and tail[2:].strip())
        real_control = any(character in tail for character in "\n\r\t")
        if literal_escape:
            if is_literal_escape_credential_key(head):
                return head.strip()
        elif real_control and credential_key_name_of(head.strip()) is not None:
            return head.strip()
    return stripped if credential_key_name_of(stripped) is not None else None


def _is_credential_key(leaf):
    """该 leaf 是否是**独立出现的凭据键名**（键名本身，而不是散文里的字段提及）。

    两种情形算数：(a) 扫描器标记过的 dict key；(b) 一个恰好就是键名（可带**字面
    转义值**后缀）的独立字符串——例如 `token=\\n…`，那里两字符 `\\n` 不是
    whitespace，其它值规则都不命中，覆盖只能来自键名本身。散文（`The password
    field is optional.`）、"键名 + 普通词尾"，以及**只有转义没有内容**的
    `api_key=\\n` 都不算。
    """
    if not isinstance(leaf, str):
        return False
    return _structural_key_name(leaf) is not None


def _structural_key_name(leaf):
    """取出"结构化键名"（dict key 或独立键名文本）；不是键名则 None。

    两种情况都按**内容**归一：标记过的 dict key 去掉内部标记后同样要剥离
    `键名=\\n…` 这类字面转义后缀，否则 payload 只要把转义写进 key 就能绕过。
    """
    if not isinstance(leaf, str):
        return None
    if leaf.startswith(_STRUCTURAL_KEY_MARKER):
        return _credential_key_specimen(leaf[len(_STRUCTURAL_KEY_MARKER):])
    return _credential_key_specimen(leaf)


def _credential_key_rule_index():
    """凭据键名规则在冻结规则集里的索引（按**对象身份**取，不按子串猜）。"""
    pattern = credential_key_name_of("password")
    for index, candidate in enumerate(HIGH_RISK_SECRET_PATTERNS):
        if candidate is pattern:
            return index
    raise KeyError("credential key-name rule is not part of the frozen rule set")


def _secret_diagnostic(text, field_path):
    """返回零原文 secret diagnostic；规则仍唯一来自 frozen pattern list。"""
    for index, pattern in enumerate(HIGH_RISK_SECRET_PATTERNS):
        if pattern.search(text):
            return {
                "field_path": field_path,
                "rule_id": "HIGH_RISK_SECRET_PATTERNS[%d]" % index,
                "value_type": "string",
                "value_length": len(text),
                "redacted_shape": "STRING_REDACTED",
            }
    return None


def classify_structured_source(value, classifier=None, *, hint=None,
                               source_type=None, project_roots=(),
                               max_depth=SEMANTIC_MAX_DEPTH,
                               max_nodes=SEMANTIC_MAX_NODES,
                               max_string_chars=SEMANTIC_MAX_STRING_CHARS):
    """按 JSON semantic leaf 分类，绝不扫描序列化后的 transport text。

    返回 classification、safe reasons、decision/reason_code 与可选零原文
    diagnostic。dict key 也属于攻击者可控语义面；field_path 使用结构位置而非
    key/value 原文，避免诊断泄漏。非法/超界结构保持 fail-closed。
    """
    classifier = classifier if classifier is not None else SensitivityClassifier()

    def result(decision, reason_code, classification, reasons=(), diagnostic=None):
        return {
            "decision": decision,
            "reason_code": reason_code,
            "classification": classification,
            "reasons": list(reasons),
            "diagnostic": diagnostic,
            "structured": True,
        }

    try:
        if not (type(max_depth) is int and max_depth >= 0
                and type(max_nodes) is int and max_nodes > 0
                and type(max_string_chars) is int and max_string_chars >= 0):
            return result(
                SEMANTIC_INVALID_INPUT, "INVALID_INSPECTION_LIMIT",
                SECRET_BLOCKED,
                ("structured_invalid:INVALID_INSPECTION_LIMIT",))

        stack = [("value", value, 0, "$")]
        active_containers = set()
        node_count = 0
        string_chars = 0
        leaf_classes = []
        leaf_reasons = []

        while stack:
            action, current, depth, field_path = stack.pop()
            if action == "exit":
                active_containers.discard(current)
                continue

            node_count += 1
            if node_count > max_nodes:
                return result(
                    SEMANTIC_INVALID_INPUT, "MAX_NODES_EXCEEDED",
                    SECRET_BLOCKED, ("structured_invalid:MAX_NODES_EXCEEDED",))
            if depth > max_depth:
                return result(
                    SEMANTIC_INVALID_INPUT, "MAX_DEPTH_EXCEEDED",
                    SECRET_BLOCKED, ("structured_invalid:MAX_DEPTH_EXCEEDED",))

            current_type = type(current)
            if current is None or current_type is bool:
                continue
            if current_type is int:
                if not (SAFE_INT_MIN <= current <= SAFE_INT_MAX):
                    return result(
                        SEMANTIC_INVALID_INPUT, "INTEGER_OUT_OF_RANGE",
                        SECRET_BLOCKED,
                        ("structured_invalid:INTEGER_OUT_OF_RANGE",))
                continue
            if current_type is float:
                return result(
                    SEMANTIC_INVALID_INPUT, "FLOAT_FORBIDDEN", SECRET_BLOCKED,
                    ("structured_invalid:FLOAT_FORBIDDEN",))
            if current_type is str:
                string_chars += len(current)
                if string_chars > max_string_chars:
                    return result(
                        SEMANTIC_INVALID_INPUT, "MAX_STRING_CHARS_EXCEEDED",
                        SECRET_BLOCKED,
                        ("structured_invalid:MAX_STRING_CHARS_EXCEEDED",))
                try:
                    current.encode("utf-8")
                except UnicodeEncodeError:
                    return result(
                        SEMANTIC_INVALID_INPUT, "INVALID_UNICODE",
                        SECRET_BLOCKED,
                        ("structured_invalid:INVALID_UNICODE",))
                masked = mask_known_project_paths(current, project_roots)
                specimen = _structural_key_name(current)
                if specimen is not None:
                    # 键名的证明依据是**结构位置或"整段就是一个键名"**，因此直接
                    # 命中该规则，不再用行内上下文规则去猜——散文里的同名单词不是
                    # 键名。注意：标记前缀不属于键名，判定与诊断都用归一后的键名。
                    index = _credential_key_rule_index()
                    # 诊断长度带**负号**表示"这是被抹掉前缀的键名文本"（例如
                    # `token=\n…`），从而既不回显叶子原文，也不给出误导性的长度。
                    reported_length = (len(current) if current.startswith(
                        _STRUCTURAL_KEY_MARKER) else -len(current))
                    return result(
                        SEMANTIC_SECRET_BLOCKED, "SECRET_PATTERN_MATCH",
                        SECRET_BLOCKED,
                        ("secret_pattern_hit:HIGH_RISK_SECRET_PATTERNS[%d]" % index,),
                        {
                            "field_path": field_path,
                            "rule_id": "HIGH_RISK_SECRET_PATTERNS[%d]" % index,
                            "value_type": "string",
                            "value_length": reported_length,
                            "redacted_shape": "STRING_REDACTED",
                        })
                if isinstance(current, str) and current.startswith(_STRUCTURAL_KEY_MARKER):
                    # 被标记为 key 但不是凭据键名：它只是字段名，不作值扫描。
                    continue
                diagnostic = _secret_diagnostic(masked, field_path)
                if diagnostic is not None:
                    return result(
                        SEMANTIC_SECRET_BLOCKED, "SECRET_PATTERN_MATCH",
                        SECRET_BLOCKED,
                        ("secret_pattern_hit:%s" % diagnostic["rule_id"],),
                        diagnostic)
                sensitivity, reasons = classifier.classify(
                    masked, hint=None, source_type=source_type)
                if sensitivity == SECRET_BLOCKED:
                    return result(
                        SEMANTIC_SECRET_BLOCKED, "SECRET_PATTERN_MATCH",
                        SECRET_BLOCKED, ("secret_pattern_hit:CLASSIFIER",), {
                            "field_path": field_path,
                            "rule_id": "CLASSIFIER_SECRET",
                            "value_type": "string",
                            "value_length": len(current),
                            "redacted_shape": "STRING_REDACTED",
                        })
                leaf_classes.append(sensitivity)
                leaf_reasons.extend(reasons)
                continue
            if current_type is list:
                identity = id(current)
                if identity in active_containers:
                    return result(
                        SEMANTIC_INVALID_INPUT, "CYCLIC_STRUCTURE",
                        SECRET_BLOCKED,
                        ("structured_invalid:CYCLIC_STRUCTURE",))
                active_containers.add(identity)
                stack.append(("exit", identity, depth, field_path))
                for index in range(len(current) - 1, -1, -1):
                    stack.append((
                        "value", current[index], depth + 1,
                        "%s[%d]" % (field_path, index)))
                continue
            if current_type is dict:
                identity = id(current)
                if identity in active_containers:
                    return result(
                        SEMANTIC_INVALID_INPUT, "CYCLIC_STRUCTURE",
                        SECRET_BLOCKED,
                        ("structured_invalid:CYCLIC_STRUCTURE",))
                active_containers.add(identity)
                stack.append(("exit", identity, depth, field_path))
                items = list(current.items())
                for index in range(len(items) - 1, -1, -1):
                    key, item = items[index]
                    if type(key) is not str:
                        return result(
                            SEMANTIC_INVALID_INPUT, "NON_STRING_KEY",
                            SECRET_BLOCKED,
                            ("structured_invalid:NON_STRING_KEY",))
                    # key 与 value 都是外部可控语义面；分别以 raw string 检查。
                    # key 额外带上"这是结构键名"的标记：散文里的同名字段名不得
                    # 因词汇本身被判为凭据（IR-C1-F04）。
                    stack.append((
                        "value", item, depth + 1,
                        "%s[%d].value" % (field_path, index)))
                    stack.append((
                        "value", _STRUCTURAL_KEY_MARKER + key, depth + 1,
                        "%s[%d].key" % (field_path, index)))
                continue
            return result(
                SEMANTIC_INVALID_INPUT, "UNSUPPORTED_TYPE", SECRET_BLOCKED,
                ("structured_invalid:UNSUPPORTED_TYPE",))
    except Exception:
        return result(
            SEMANTIC_INVALID_INPUT, "INSPECTION_FAILURE", SECRET_BLOCKED,
            ("structured_invalid:INSPECTION_FAILURE",))

    if not leaf_classes:
        classification, reasons = classifier.classify(
            "", hint=hint, source_type=source_type)
        return result(SEMANTIC_SAFE, "SAFE", classification, reasons)

    if hint is not None:
        classification, reasons = classifier.classify(
            "structured_source", hint=hint, source_type=source_type)
        if classification == SECRET_BLOCKED:
            return result(
                SEMANTIC_SECRET_BLOCKED, "SECRET_HINT",
                SECRET_BLOCKED, ("hint:SECRET_BLOCKED",), {
                    "field_path": "$",
                    "rule_id": "SENSITIVITY_HINT",
                    "value_type": "structured",
                    "value_length": 0,
                    "redacted_shape": "STRUCTURED_REDACTED",
                })
        return result(SEMANTIC_SAFE, "SAFE", classification, reasons)

    classification = max(
        leaf_classes, key=lambda item: _SENSITIVITY_RANK[item])
    reasons = []
    for reason in leaf_reasons:
        if reason not in reasons:
            reasons.append(reason)
    return result(SEMANTIC_SAFE, "SAFE", classification, reasons)


def classify_source_content(text, classifier=None, *, hint=None,
                            source_type=None, project_roots=()):
    """自动区分 structured JSON 与 raw text，并保留 raw scanner 行为。"""
    classifier = classifier if classifier is not None else SensitivityClassifier()
    if not isinstance(text, str):
        return {
            "decision": SEMANTIC_INVALID_INPUT,
            "reason_code": "SOURCE_TEXT_REQUIRED",
            "classification": SECRET_BLOCKED,
            "reasons": ["structured_invalid:SOURCE_TEXT_REQUIRED"],
            "diagnostic": None,
            "structured": False,
        }
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        parsed = None
    if type(parsed) in (dict, list):
        return classify_structured_source(
            parsed, classifier=classifier, hint=hint,
            source_type=source_type, project_roots=project_roots)

    masked = mask_known_project_paths(text, project_roots)
    classification, reasons = classifier.classify(
        masked, hint=hint, source_type=source_type)
    diagnostic = (_secret_diagnostic(masked, "$")
                  if classification == SECRET_BLOCKED else None)
    return {
        "decision": (SEMANTIC_SECRET_BLOCKED
                     if classification == SECRET_BLOCKED else SEMANTIC_SAFE),
        "reason_code": ("SECRET_PATTERN_MATCH"
                        if classification == SECRET_BLOCKED else "SAFE"),
        "classification": classification,
        "reasons": reasons,
        "diagnostic": diagnostic,
        "structured": False,
    }


def inspect_semantic_content(value, classifier=None, *, project_roots=(),
                             max_depth=SEMANTIC_MAX_DEPTH,
                             max_nodes=SEMANTIC_MAX_NODES,
                             max_string_chars=SEMANTIC_MAX_STRING_CHARS):
    """递归检查 JSON 语义值，返回兼容的固定、零原文裁决。"""
    report = classify_structured_source(
        value, classifier=classifier, project_roots=project_roots,
        max_depth=max_depth, max_nodes=max_nodes,
        max_string_chars=max_string_chars)
    return {"decision": report["decision"],
            "reason_code": report["reason_code"]}
