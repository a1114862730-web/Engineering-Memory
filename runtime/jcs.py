"""RFC 8785 JSON Canonicalization Scheme — 受控测试级实现（正式契约 = RFC 8785）。

与 tests/schema/validate_schema_v0_1.py 的受控近似（sort_keys + ensure_ascii=False +
紧凑分隔符）对 ASCII 键完全等价；对契约 21.5 固定向量（VECTOR-1/2）必须产出相同 digest
（G4/G5 implementation-independent oracle）。

实现要点：
- 对象键按 UTF-16 code units 排序（非 BMP 字符按 surrogate pair 字节序比较）
- 字符串最短转义：\\b \\t \\n \\f \\r + 引号/反斜杠 + 其余控制字符 \\uXXXX；非 ASCII 原样
- 数字：cross-runtime safe integer only（Runtime Gate Closure G2）——
  JCS_NUMERIC_DOMAIN: floating_point FORBIDDEN / arbitrary_precision_integer FORBIDDEN /
  safe_integer [-9007199254740991, 9007199254740991]；任何 float / NaN / Infinity /
  超范围整数 -> REJECT BEFORE JCS DIGEST（不依赖 Python arbitrary precision 行为）
- bool 是 int 子类，必须先于 int 判定
- 输出紧凑（逗号/冒号无空白），UTF-8 编码
"""
import hashlib
import json as _json
from json.encoder import encode_basestring

_C_JSON_ENCODE = _json.JSONEncoder(
    skipkeys=False,
    ensure_ascii=False,
    check_circular=True,
    allow_nan=False,
    sort_keys=True,
    separators=(",", ":"),
).encode


def _is_fast_jcs_safe(v):
    """Verify v is strictly within the C-encoder-identical RFC 8785 subset.

    Enforces G2 safe integer bounds and rejects floats/subclasses/non-ASCII dict
    keys back to the reference `_dump_value` path.
    """
    t = type(v)
    if t is str or v is None or v is True or v is False:
        return True
    if t is int:
        if not (SAFE_INT_MIN <= v <= SAFE_INT_MAX):
            raise JcsNumberDomainError(
                "JCS number 超出 safe integer 域 [%d, %d]: %d"
                % (SAFE_INT_MIN, SAFE_INT_MAX, v))
        return True
    if t is dict:
        for k, val in v.items():
            if type(k) is not str or not k.isascii():
                return False
            if val is not None and type(val) is not str and not _is_fast_jcs_safe(val):
                return False
        return True
    if t is list or t is tuple:
        for x in v:
            if x is not None and type(x) is not str and not _is_fast_jcs_safe(x):
                return False
        return True
    return False

# G2: JCS_NUMERIC_DOMAIN 边界 = ±(2^53 - 1)（IEEE-754 double 可无损表示的最大整数，
# 跨运行时一致；超出即依赖实现特定的 arbitrary precision，契约禁止）
SAFE_INT_MIN = -9007199254740991
SAFE_INT_MAX = 9007199254740991


class JcsNumberDomainError(ValueError):
    """JCS number 超出契约域（float / NaN / Infinity / 超范围整数）。

    必须在 JCS digest 计算之前 REJECT，不得产出 canonical 字符串。
    """


def _utf16_sort_key(s):
    """按 UTF-16 code units 比较的排序键（对 BMP 字符与 code point 序一致）。"""
    return s.encode("utf-16-be")


def _dump_string(s):
    # CPython's JSON string encoder uses the identical shortest escapes and
    # leaves non-ASCII code points unchanged. Keep subclass iteration semantics
    # on the original path; only plain immutable strings use the native loop.
    if type(s) is str:
        return encode_basestring(s)
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif o < 0x20:
            out.append("\\u%04x" % o)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _dump_value(v):
    t = type(v)
    if t is str:
        return encode_basestring(v)
    if v is None:
        return "null"
    if v is True:
        return "true"
    if v is False:
        return "false"
    if t is int:
        # bool 已先行捕获；任意精度整数超出跨运行时安全域 -> REJECT BEFORE JCS DIGEST
        if not (SAFE_INT_MIN <= v <= SAFE_INT_MAX):
            raise JcsNumberDomainError(
                "JCS number 超出 safe integer 域 [%d, %d]: %d"
                % (SAFE_INT_MIN, SAFE_INT_MAX, v))
        return str(v)
    if t is dict:
        if all(type(k) is str and k.isascii() for k in v):
            return "{" + ",".join(
                encode_basestring(k) + ":" + _dump_value(val)
                for k, val in sorted(v.items())
            ) + "}"
        items = sorted(v.items(), key=lambda kv: _utf16_sort_key(kv[0]))
        return "{" + ",".join(_dump_string(k) + ":" + _dump_value(val) for k, val in items) + "}"
    if t is list or t is tuple:
        return "[" + ",".join(_dump_value(x) for x in v) + "]"
    if isinstance(v, str):
        return _dump_string(v)
    if isinstance(v, int):
        if not (SAFE_INT_MIN <= v <= SAFE_INT_MAX):
            raise JcsNumberDomainError(
                "JCS number 超出 safe integer 域 [%d, %d]: %d"
                % (SAFE_INT_MIN, SAFE_INT_MAX, v))
        return str(v)
    if isinstance(v, float):
        # G2: floating_point FORBIDDEN（含 NaN/Infinity）——不再有 repr 近似
        raise JcsNumberDomainError(
            "JCS_NUMERIC_DOMAIN: floating_point FORBIDDEN（含 NaN/Infinity）: %r" % (v,))
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(_dump_value(x) for x in v) + "]"
    if isinstance(v, dict):
        items = sorted(v.items(), key=lambda kv: _utf16_sort_key(kv[0]))
        return "{" + ",".join(_dump_string(k) + ":" + _dump_value(val) for k, val in items) + "}"
    raise TypeError("JCS: 不支持的 JSON 值类型: %r" % type(v))


def canonical_json(obj):
    """返回 RFC 8785 canonical JSON 字符串（无空白、键排序、最短转义）。"""
    if _is_fast_jcs_safe(obj):
        return _C_JSON_ENCODE(obj)
    return _dump_value(obj)


def jcs_sha256(obj):
    """SHA-256( RFC 8785 JCS(obj) )，返回 raw 32 字节 digest。"""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).digest()


def jcs_sha256_hex(obj):
    """SHA-256( RFC 8785 JCS(obj) )，返回 64 位小写 hex。"""
    return jcs_sha256(obj).hex()
