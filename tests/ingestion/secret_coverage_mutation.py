"""产品负向变异驱动（阶段 A）。

任务卡与独立复核都要求：变异必须作用于**真实产品判断条件**，而不是只删测试
自己的 raise/assert。本驱动通过在**子进程**中运行时移除产品规则集里的某一条，
验证新回归测试确实会失败。

用法：
  python tests/ingestion/secret_coverage_mutation.py            # 跑全部变异臂
  python tests/ingestion/secret_coverage_mutation.py --list      # 只列出变异臂

不修改任何产品文件：变异以运行时 monkeypatch 在子进程内生效。
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TARGET_TEST = "tests/ingestion/test_secret_sensitivity_coverage.py"

# 每个变异臂：削弱产品规则集的一个真实判断条件
MUTATIONS = {
    "DROP_jwt_bare_rule": {
        "fragment": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ",
        "expect_fail_substring": "JWT_bare",
    },
    "DROP_github_underscore_rule": {
        "fragment": r"\bgithub_pat_[A-Za-z0-9_]{20,}",
        "expect_fail_substring": "github_pat_classic",
    },
    "DROP_slack_segmented_rule": {
        "fragment": r"\bxox[baprs]-[A-Za-z0-9]{9,}",
        "expect_fail_substring": "slack_bot",
    },
    "DROP_compound_key_assign_rule": {
        "fragment": r"secret[_-]?access[_-]?key",
        "expect_fail_substring": "aws_secret_assign",
    },
    "DROP_dsn_scheme_rule": {
        "fragment": r"://[^\s/@:]+:[^\s/@]+@",
        "expect_fail_substring": "dsn_with_password",
    },
    # IR-C1-F04（Correction #2）：凭据键名的赋值/结构判定。
    # 削弱这条必须让"键名后跟真实值"的覆盖消失——那正是本轮修好过拦时
    # **不能**一起丢掉的保护。fragment 取该规则独有的片段，避免连带删掉
    # 更早的复合形态规则而使变异失去针对性。
    "DROP_credential_key_assignment_rule": {
        "fragment": r"(?!['\"]?\s*$|['\"]['\"]?\s*$)",
        "expect_fail_substring": "credential_key_name_as_dict_key",
        "target_test": "tests/console/test_c2_correction_findings.py",
    },
}

CHILD = r'''
import json, sys
from pathlib import Path
ROOT = Path(r"{root}")
sys.path.insert(0, str(ROOT))
import runtime.readmodel_builder as rb
fragment = {fragment!r}
before = len(rb.HIGH_RISK_SECRET_PATTERNS)
kept = [p for p in rb.HIGH_RISK_SECRET_PATTERNS if fragment not in p.pattern]
removed = before - len(kept)
rb.HIGH_RISK_SECRET_PATTERNS[:] = kept
# 同步稳定句柄，避免导入期已解析的句柄掩盖变异
import importlib
sys.argv = ["pytest", "-p", "no:cacheprovider", "-q", {target!r}]
import pytest
code = pytest.main(sys.argv[1:])
print("MUTATION_REMOVED", removed, "of", before)
sys.exit(code)
'''


def run_arm(name, spec):
    target = spec.get("target_test", TARGET_TEST)
    child = CHILD.format(root=str(ROOT), fragment=spec["fragment"], target=target)
    proc = subprocess.run([sys.executable, "-c", child], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=900,
                          env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    out = (proc.stdout or "") + (proc.stderr or "")
    removed = None
    for line in out.splitlines():
        if line.startswith("MUTATION_REMOVED"):
            removed = line.split()[1]
    return {
        "arm": name,
        "removed_rules": removed,
        "pytest_exit": proc.returncode,
        "test_failed_as_expected": proc.returncode != 0,
        "expected_failure_visible": spec["expect_fail_substring"] in out,
        "tail": out.strip().splitlines()[-6:],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args()
    if args.list:
        print(json.dumps(sorted(MUTATIONS), indent=2))
        return 0

    results = [run_arm(name, spec) for name, spec in sorted(MUTATIONS.items())]
    ok = all(r["test_failed_as_expected"] and r["removed_rules"] not in (None, "0")
             for r in results)
    print(json.dumps({
        "artifact": "STAGE_A_PRODUCT_MUTATION_PROBE",
        "target_test": TARGET_TEST,
        "arms": results,
        "verdict": "MUTATIONS_CAUGHT" if ok else "MUTATION_SURVIVED",
        "meaning": ("a surviving mutation would mean the regression test does not "
                    "actually depend on the product predicate"),
    }, indent=2, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
