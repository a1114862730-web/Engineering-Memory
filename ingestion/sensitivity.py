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
import re

from runtime.readmodel_builder import HIGH_RISK_SECRET_PATTERNS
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


def inspect_semantic_content(value, classifier=None, *,
                             max_depth=SEMANTIC_MAX_DEPTH,
                             max_nodes=SEMANTIC_MAX_NODES,
                             max_string_chars=SEMANTIC_MAX_STRING_CHARS):
    """递归检查 JSON 语义值，返回固定、可持久化且 total 的裁决。

    返回 ``{"decision", "reason_code"}``；不返回 path、原值或 classifier
    reasons，避免攻击者控制文本进入 receipt/quarantine。支持域是 Runtime JCS
    的跨运行时 JSON 域：dict(string key) / list / string / null / bool /
    safe integer。float（含 NaN/Infinity）、超范围整数、tuple/set/custom
    object、非法 Unicode、循环与资源上限外结构均 fail closed。

    实现使用显式栈，避免敌意深度触发 Python recursion traceback。任何普通
    exception（包括 classifier failure）都降为结构化 INVALID_INPUT。
    """
    classifier = classifier if classifier is not None else SensitivityClassifier()

    def result(decision, reason_code):
        return {"decision": decision, "reason_code": reason_code}

    try:
        if not (type(max_depth) is int and max_depth >= 0
                and type(max_nodes) is int and max_nodes > 0
                and type(max_string_chars) is int and max_string_chars >= 0):
            return result(SEMANTIC_INVALID_INPUT, "INVALID_INSPECTION_LIMIT")

        stack = [("value", value, 0)]
        active_containers = set()
        node_count = 0
        string_chars = 0

        while stack:
            action, current, depth = stack.pop()
            if action == "exit":
                active_containers.discard(current)
                continue

            node_count += 1
            if node_count > max_nodes:
                return result(SEMANTIC_INVALID_INPUT, "MAX_NODES_EXCEEDED")
            if depth > max_depth:
                return result(SEMANTIC_INVALID_INPUT, "MAX_DEPTH_EXCEEDED")

            current_type = type(current)
            if current is None or current_type is bool:
                continue
            if current_type is int:
                if not (SAFE_INT_MIN <= current <= SAFE_INT_MAX):
                    return result(
                        SEMANTIC_INVALID_INPUT, "INTEGER_OUT_OF_RANGE")
                continue
            if current_type is float:
                return result(SEMANTIC_INVALID_INPUT, "FLOAT_FORBIDDEN")
            if current_type is str:
                string_chars += len(current)
                if string_chars > max_string_chars:
                    return result(
                        SEMANTIC_INVALID_INPUT, "MAX_STRING_CHARS_EXCEEDED")
                try:
                    current.encode("utf-8")
                except UnicodeEncodeError:
                    return result(SEMANTIC_INVALID_INPUT, "INVALID_UNICODE")
                sensitivity, _reasons = classifier.classify(current, hint=None)
                if sensitivity == SECRET_BLOCKED:
                    return result(
                        SEMANTIC_SECRET_BLOCKED, "SECRET_PATTERN_MATCH")
                continue
            if current_type is list:
                identity = id(current)
                if identity in active_containers:
                    return result(SEMANTIC_INVALID_INPUT, "CYCLIC_STRUCTURE")
                active_containers.add(identity)
                stack.append(("exit", identity, depth))
                for item in reversed(current):
                    stack.append(("value", item, depth + 1))
                continue
            if current_type is dict:
                identity = id(current)
                if identity in active_containers:
                    return result(SEMANTIC_INVALID_INPUT, "CYCLIC_STRUCTURE")
                active_containers.add(identity)
                stack.append(("exit", identity, depth))
                items = list(current.items())
                for key, item in reversed(items):
                    if type(key) is not str:
                        return result(
                            SEMANTIC_INVALID_INPUT, "NON_STRING_KEY")
                    # key 与 value 都是外部可控语义面；分别以 raw string 检查。
                    stack.append(("value", item, depth + 1))
                    stack.append(("value", key, depth + 1))
                continue
            return result(SEMANTIC_INVALID_INPUT, "UNSUPPORTED_TYPE")
    except Exception:
        return result(SEMANTIC_INVALID_INPUT, "INSPECTION_FAILURE")

    return result(SEMANTIC_SAFE, "SAFE")
