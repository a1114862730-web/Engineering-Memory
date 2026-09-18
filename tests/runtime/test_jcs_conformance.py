"""H1 — RFC 8785 JCS Runtime Conformance（独立 oracle）。

独立于项目现有 validator（tests/schema/validate_schema_v0_1.py）的证明来源：
  1. 手工推导向量：从 RFC 8785 规则（§3.2 key ordering / §3.2.2.2 escaping /
     §3.2.2.3 UTF-8 / §3.2.2.1 number）逐字推导的预期 canonical 字符串；
  2. 标准库独立参考：json.dumps(sort_keys, ensure_ascii=False) 在 ASCII/无控制字符域
     与 RFC 8785 输出一致（stdlib 与项目 validator 是不同实现）；
  3. UTF-16 code unit 排序区分向量（非 BMP 字符，RFC 8785 §3.2.3）。

域判定（H1 要求先扫描 Canonical Schema v0.1；G2 收窄数字域）：
  schema/v0.1 全域无 "number"/"integer"/"float" 类型（grep 实证，25+ 处 type 声明
  全部为 string / object / array / null 组合）-> Canonical Domain = 整数域。
  Runtime Gate Closure G2 进一步收窄：JCS_NUMERIC_DOMAIN 仅 cross-runtime safe
  integer（±(2^53-1)）；float / NaN / Infinity / 超范围整数 -> REJECT BEFORE
  JCS DIGEST（不依赖 Python arbitrary precision，详见 test_jcs_safe_integer）。

运行：python -m unittest tests.runtime.test_jcs_conformance
"""
import json
import random
import string
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # D:\Engineering-Memory

from runtime.jcs import canonical_json

# RFC 8785 §3.2.2.2 最短转义：\b \t \n \f \r + 其余控制字符 \u00xx（小写 hex）
_SHORT_ESCAPES = {8: "\\b", 9: "\\t", 10: "\\n", 12: "\\f", 13: "\\r"}


def _escape(ch):
    o = ord(ch)
    return _SHORT_ESCAPES.get(o, "\\u%04x" % o)


class JcsConformanceTest(unittest.TestCase):
    # ---- object key ordering（RFC 8785 §3.2.3）----
    def test_01_key_ordering_ascii(self):
        self.assertEqual(canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')

    def test_02_key_ordering_nested(self):
        self.assertEqual(
            canonical_json({"z": {"y": {"x": 1}}, "a": [1, 2]}),
            '{"a":[1,2],"z":{"y":{"x":1}}}')

    def test_03_key_ordering_mixed_ascii_unicode(self):
        # code point 序：'a'(0x61) < 'z'(0x7A) < '中'(0x4E2D)
        self.assertEqual(canonical_json({"z": 1, "中": 2, "a": 3}),
                         '{"a":3,"z":1,"中":2}')

    def test_04_utf16_code_unit_ordering_non_bmp(self):
        # 区分 code unit 序与 code point 序的关键向量（RFC 8785 §3.2.3 按 UTF-16
        # code units 排序）：U+1D11E 的 surrogate 高半区 0xD834 < U+E000(0xE000)
        # -> "𝄞" 排前；若按 code point 序（0xE000 < 0x1D11E）则相反。
        self.assertEqual(canonical_json({"\uE000": 2, "\U0001D11E": 1}),
                         '{"\U0001D11E":1,"\uE000":2}')

    # ---- nested objects / arrays ----
    def test_05_arrays_preserve_order(self):
        self.assertEqual(canonical_json({"a": [3, 1, 2]}), '{"a":[3,1,2]}')

    def test_06_deep_nesting(self):
        self.assertEqual(canonical_json({"a": {"b": {"c": {"d": [1]}}}}),
                         '{"a":{"b":{"c":{"d":[1]}}}}')

    # ---- Unicode（RFC 8785 §3.2.2.3：非 ASCII 原样 UTF-8，不转义）----
    def test_07_unicode_values_utf8(self):
        self.assertEqual(canonical_json({"t": "大"}), '{"t":"大"}')
        self.assertEqual(canonical_json({"t": "中文\n内容"}), '{"t":"中文\\n内容"}')
        # 非 BMP 字符同样原样 UTF-8 输出（不转义）
        self.assertEqual(canonical_json({"t": "中文😀"}), '{"t":"中文😀"}')

    # ---- escaping（RFC 8785 §3.2.2.2：最短转义）----
    def test_08_escaping_shortest_forms(self):
        self.assertEqual(
            canonical_json({"t": "a\u0001b\nc\"d\\e\t\f\r"}),
            '{"t":"a\\u0001b\\nc\\"d\\\\e\\t\\f\\r"}')

    def test_09_all_control_chars(self):
        s = "".join(chr(i) for i in range(0x20))
        expected = '{"t":"' + "".join(_escape(ch) for ch in s) + '"}'
        self.assertEqual(canonical_json({"t": s}), expected)

    def test_10_no_escape_for_del_and_printable(self):
        # 0x20-0x7E 可打印字符 + DEL 不转义；但 "(0x22) 与 \(0x5C) 必须最短转义
        s = "".join(chr(i) for i in range(0x20, 0x7F))
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        self.assertEqual(canonical_json({"t": s}), '{"t":"' + escaped + '"}')

    # ---- boolean / null ----
    def test_11_boolean_null(self):
        self.assertEqual(canonical_json({"b": None, "a": True, "c": False}),
                         '{"a":true,"b":null,"c":false}')

    def test_12_bool_is_not_int(self):
        # True 序列化为 true（非 1）；键序 i < t
        self.assertEqual(canonical_json({"t": True, "i": 1}), '{"i":1,"t":true}')

    # ---- integer（Canonical Domain 数值类型；G2 收窄为 cross-runtime safe integer）----
    def test_13_integer_forms(self):
        # G2（Runtime Gate Closure）后仅 safe integer 域：±(2^53 - 1) 内可无损跨运行时表示
        self.assertEqual(
            canonical_json({"a": 0, "b": -1, "c": 42,
                            "d": 9007199254740991, "e": -9007199254740991}),
            '{"a":0,"b":-1,"c":42,"d":9007199254740991,"e":-9007199254740991}')

    def test_14_integer_no_leading_zeros(self):
        # Python int 无前导零概念；str() 十进制输出符合 RFC 8785 §3.2.2.1
        # （超域整数 +2^53 的 REJECT 见 test_jcs_safe_integer.N6/N7）
        for v in (0, 7, 100, -100, 9007199254740991, -9007199254740991):
            self.assertEqual(canonical_json({"n": v}), '{"n":%d}' % v)

    # ---- 综合向量 ----
    def test_15_mixed_composite(self):
        obj = {"outer": {"inner": [1, True, None, "x"], "key": "v"}, "\u4e2d": 1, "A": 2}
        self.assertEqual(
            canonical_json(obj),
            '{"A":2,"outer":{"inner":[1,true,null,"x"],"key":"v"},"中":1}')

    # ---- 独立参考实现对照（stdlib，与项目 validator 无共享实现）----
    def test_16_stdlib_independent_equivalence_ascii_domain(self):
        """ASCII/无控制字符域内与 json.dumps(sort_keys, ensure_ascii=False) 等价。

        stdlib 转义策略与 JCS 在控制字符上不同，故本对照限定在无控制字符的
        ASCII 键值域——该域内两者必须逐字节一致。
        """
        rng = random.Random(20260811)

        def rand_value(depth):
            if depth > 3:
                return rng.choice([None, True, False, rng.randint(-10**6, 10**6), "".join(rng.choice(string.ascii_letters) for _ in range(rng.randint(0, 8)))])
            kind = rng.randrange(5)
            if kind == 0:
                return None
            if kind == 1:
                return rng.choice([True, False])
            if kind == 2:
                return rng.randint(-10**12, 10**12)
            if kind == 3:
                return "".join(rng.choice(string.ascii_letters) for _ in range(rng.randint(0, 12)))
            if kind == 4:
                return [rand_value(depth + 1) for _ in range(rng.randint(0, 4))]

        def rand_object(depth):
            return {"k%d" % i: rand_value(depth + 1)
                    for i in rng.sample(range(0, 12), rng.randint(0, 6))}

        for _ in range(300):
            obj = rand_object(0)
            self.assertEqual(
                canonical_json(obj),
                json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))

    # ---- float：域外 REJECT（G2 收窄，不再有 repr 近似）----
    def test_17_float_out_of_domain_rejected(self):
        # G2（Runtime Gate Closure）：JCS_NUMERIC_DOMAIN floating_point FORBIDDEN——
        # Canonical Schema v0.1 全域无 number 类型，float 不在契约域；
        # 由旧的 repr() 近似收窄为 REJECT BEFORE JCS DIGEST（含 NaN/Infinity）。
        from runtime.jcs import JcsNumberDomainError
        for bad in (0.0, 2e3, 0.1, -1.5, float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(JcsNumberDomainError):
                canonical_json(bad)

    def test_18_native_string_encoder_matches_original_all_code_points(self):
        # The str subclass intentionally selects the unchanged reference loop.
        # Cover every Python code point, including unpaired surrogate behavior.
        class ReferenceString(str):
            pass
        for start in range(0, 0x110000, 4096):
            value = ''.join(chr(code) for code in range(start, min(start + 4096, 0x110000)))
            self.assertEqual(canonical_json(value), canonical_json(ReferenceString(value)))

    def test_19_native_strings_preserve_nested_digest_and_unicode_rejection(self):
        from runtime.jcs import jcs_sha256_hex
        class ReferenceString(str):
            pass
        value = 'Receipt \\ " \b\t\n\f\r 中文 \u2028\u2029 😀'
        native = {'\uE000': [value, True, None, 9007199254740991], '\U0001D11E': value}
        original = {ReferenceString(key): [ReferenceString(value), True, None, 9007199254740991]
                    if isinstance(item, list) else ReferenceString(item)
                    for key, item in native.items()}
        self.assertEqual(canonical_json(native).encode('utf-8'), canonical_json(original).encode('utf-8'))
        self.assertEqual(jcs_sha256_hex(native), jcs_sha256_hex(original))
        for value in ('\ud800', '\udfff', '\ud800\udfff'):
            for implementation in (value, ReferenceString(value)):
                with self.assertRaises(UnicodeEncodeError):
                    jcs_sha256_hex(implementation)


if __name__ == "__main__":
    unittest.main(verbosity=2)
