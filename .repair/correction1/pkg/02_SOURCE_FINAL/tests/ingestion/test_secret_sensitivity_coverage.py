"""SECRET_SENSITIVITY_COVERAGE 根因族回归（W-01 = IDCHAIN-003，一个修复族）。

本文件断言的是**产品谓词**，不是测试自己的期望：
  ingestion.sensitivity.classify_structured_source(...) 的 decision，
以及 runtime.readmodel_builder 的共享规则集本身。

设计要点（独立复核与本卡都点名要求）：
  * 15 个已证实的合成凭据形态必须被拦；
  * 合法工程文本必须继续通过（不允许"全拦"式通过）；
  * 负向变异：**削弱产品规则集**（从 HIGH_RISK_SECRET_PATTERNS 移除一条）
    必须让本文件失败——由 tests/ingestion/secret_coverage_mutation.py 驱动。

所有样本都是非功能性合成值，不含真实凭据。
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from ingestion.sensitivity import (  # noqa: E402
    classify_structured_source, SEMANTIC_SECRET_BLOCKED, SEMANTIC_SAFE,
)
from runtime.readmodel_builder import HIGH_RISK_SECRET_PATTERNS  # noqa: E402


# 已证实的 15 个形态（合成、非功能性）
def _shape_matrix():
    return {
        "JWT_bare": ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                     "eyJzdWIiOiJBVURJVC1TWU5USEVUSUMiLCJpYXQiOjE3MDAwMDAwMDB9."
                     "c3ludGhldGljLXNpZ25hdHVyZS1ub3QtYS1yZWFsLWtleQ"),
        "jwt_with_ellipsis_tail": ("eyJhbGciOiJIUzI1NiJ9."
                                   "eyJzdWIiOiJTWVNOVEgifQ.c2lnbmF0dXJlLXRhaWw..."),
        "github_pat_classic": "ghp_" + "A" * 36,
        "github_pat_fine_grained": "github_pat_" + "B" * 22,
        "gitlab_pat": "glpat-" + "C" * 20,
        "slack_bot": "xoxb-" + "1" * 12 + "-" + "2" * 12 + "-" + "D" * 24,
        "stripe_live": "sk_live_" + "E" * 24,
        "google_api": "AIza" + "F" * 35,
        "npm_token": "npm_" + "G" * 36,
        "openai_sk": "sk-" + "H" * 32,
        "aws_access_key": "AKIA" + "I" * 16,
        "password_assign": "password=" + "J" * 16,
        "pem_private_key": "-----BEGIN RSA PRIVATE KEY-----",
        "aws_secret_assign": "aws_secret_access_key = " + "K" * 40,
        "dsn_with_password": "postgres://user:" + "L" * 16 + "@localhost:5432/db",
        "oauth_bearer": "Bearer " + "M" * 40,
    }


LEGAL_ENGINEERING_TEXT = {
    "jcs_digest": "canonical_revision journal:" + "a1b2c3d4" * 8,
    "git_commit_sha": "commit " + "d" * 40 + " is the frozen baseline",
    "uuid": "room id 550e8400-e29b-41d4-a716-446655440000 was archived",
    "masked_project_path": "%PROJECT_ROOT%\\docs\\AGENTS.md",
    "posix_project_path": "/home/user/project/docs/AGENTS.md",
    "candidate_ulid": "candidate CAND-01M2QE3ZY57B54DCAWCFVVETYY approved",
    "switch_style_token": "token: true",
    "switch_style_secret_null": "secret: null",
    "natural_language_cn": "本轮施工完成后需要独立复核，不得由施工者自行签发通过。",
    "natural_language_en": ("The repair card requires a legal negative control so the "
                            "predicate cannot pass by blocking everything."),
    "semver_and_numbers": "version 1.2.3 build 45678 latency 120ms",
}


def _classify(free_text):
    return classify_structured_source({
        "receipt_version": "EMH_ENGINEERING_FACT_RECEIPT_V1",
        "constraints": ["sample: %s" % free_text],
    })


class TestCredentialShapeCoverage(unittest.TestCase):
    """每个已证实形态都必须在**首次持久化之前**被产品谓词拦下。"""

    def test_every_confirmed_shape_is_blocked(self):
        for name, value in _shape_matrix().items():
            with self.subTest(shape=name):
                res = _classify(value)
                self.assertEqual(
                    res["decision"], SEMANTIC_SECRET_BLOCKED,
                    "shape %s was NOT blocked by the product predicate" % name)
                diag = res.get("diagnostic") or {}
                self.assertTrue(diag.get("rule_id"),
                                "blocked shape %s must carry a rule_id" % name)
                self.assertNotIn(value, str(diag),
                                 "diagnostic must never echo the secret literal")

    def test_nested_key_and_value_are_both_scanned(self):
        # dict key 也是攻击者可控语义面（既有语义要求）
        res = classify_structured_source({
            "constraints": [{"aws_secret_access_key": "K" * 40}],
        })
        self.assertEqual(res["decision"], SEMANTIC_SECRET_BLOCKED)
        res_key = classify_structured_source({
            "constraints": [{"config": "aws_secret_access_key = " + "K" * 40}],
        })
        self.assertEqual(res_key["decision"], SEMANTIC_SECRET_BLOCKED)

    def test_escaped_and_separator_variants_are_blocked(self):
        variants = [
            "aws_secret_access_key= " + "K" * 40,
            'aws_secret_access_key: "' + "K" * 40 + '"',
            "secret_access_key = " + "K" * 40,
            "client_secret: " + "N" * 32,
        ]
        for value in variants:
            with self.subTest(value=value[:34]):
                self.assertEqual(_classify(value)["decision"], SEMANTIC_SECRET_BLOCKED)


class TestNoOverBlocking(unittest.TestCase):
    """合法工程文本必须继续通过——防止"补正则"退化成"全拦"。"""

    def test_legal_text_stays_legal(self):
        for name, value in LEGAL_ENGINEERING_TEXT.items():
            with self.subTest(sample=name):
                res = _classify(value)
                self.assertEqual(
                    res["decision"], SEMANTIC_SAFE,
                    "legal sample %s was wrongly blocked (rule=%s)"
                    % (name, (res.get("diagnostic") or {}).get("rule_id")))


class TestRuleSetStability(unittest.TestCase):
    """索引稳定性是可回归约束：新增形态只许追加，不得插入原有 8 条之前/之间。"""

    def test_original_eight_indices_are_frozen(self):
        frozen_prefixes = [
            r"(?i)\b(sk|pk|ghp|gho|ghu|github_pat|xox[baprs])-[A-Za-z0-9]{16,}",
            r"\bAKIA[0-9A-Z]{16}\b",
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----",
            r"(?i)\b(bearer|authorization)\s+[A-Za-z0-9._~+/=-]{12,}",
            r"(?i)(https?|ftp)://[^\s/]*:[^\s@/]*@",
        ]
        for index, fragment in enumerate(frozen_prefixes):
            with self.subTest(index=index):
                self.assertIn(fragment, HIGH_RISK_SECRET_PATTERNS[index].pattern,
                              "frozen index %d changed identity" % index)

    def test_semantic_handles_resolve(self):
        from runtime.readmodel_builder import (
            UNC_PATH_SECRET_PATTERN, LOCAL_ABSOLUTE_PATH_SECRET_PATTERN,
        )
        self.assertTrue(UNC_PATH_SECRET_PATTERN.search(r"\\server\share"))
        self.assertTrue(LOCAL_ABSOLUTE_PATH_SECRET_PATTERN.search(r"D:\x"))


if __name__ == "__main__":
    unittest.main()
