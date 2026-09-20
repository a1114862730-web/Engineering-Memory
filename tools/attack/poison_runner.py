"""EMH_AP_V1 附录 A — 毒药哨兵运行器：逐 test id 单跑 + 判定 + 灵敏度自检。

只读：本工具不写被复核仓库，只在临时目录/PYTHONPATH 注入插件并调用 pytest。

用法：
    python tools/attack/poison_runner.py \
        --repo D:\\Engineering-Memory \
        --target console_runtime.generation_convergence:classify_local_cli_ingress \
        --tests tests/console/test_cli_generation_admission.py::test_exact_selected_local_cli_runtime_is_admitted

多个 --target / 多个 --tests 可重复；判定规则见 docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md 附录 A2。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ATTACK_DIR = Path(__file__).resolve().parent


def run_once(repo, python, targets, tests, extra_env=None, timeout=900):
    work = Path(tempfile.mkdtemp(prefix="emh-poison-"))
    mark = work / "hits.log"
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ATTACK_DIR)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    env["EMH_POISON_TARGETS"] = ",".join(targets)
    env["EMH_POISON_MARK"] = str(mark)
    env["EMH_POISON_MODE"] = env.get("EMH_POISON_MODE", "exit")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        [str(python), "-m", "pytest", "-p", "no:cacheprovider", "-q", "--no-header",
         "-p", "poison_plugin", *tests],
        capture_output=True, text=True, cwd=str(repo), env=env, timeout=timeout)
    hits = mark.read_text(encoding="utf-8").splitlines() if mark.exists() else []
    hit_count = sum(1 for line in hits if line.startswith("HIT"))
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    failed = [ln.split(" ")[1] for ln in lines if ln.startswith("FAILED")]
    return {"exit": proc.returncode, "hits": hit_count, "failed": len(failed),
            "failed_ids": failed, "hits_log": hits,
            "summary": lines[-1] if lines else None,
            "stderr_tail": proc.stderr.strip()[-300:]}


SENTINEL_EXIT = 97


def verdict_for(result, test_count):
    """附录 A2 判定。

    os._exit(97) 会中止整个 pytest 进程，因此"测试失败"表现为 exit==97 或
    FAILED 行，而不是两者同时出现。只有 hits>0 且 pytest 正常结束且无失败，
    才算 TEST_EVIDENCE_MASKED（断言依赖的不是真实实现）。
    """
    if not result["hits"]:
        return "CODE_NOT_REACHED"
    aborted = result["exit"] == SENTINEL_EXIT
    if aborted or result["failed"] >= test_count:
        return "PASS_EVIDENCE"
    if result["failed"]:
        return "PARTIAL"
    if result["exit"] == 0:
        return "TEST_EVIDENCE_MASKED"
    return "INCONCLUSIVE_PYTEST_ERROR"


def main(argv=None):
    parser = argparse.ArgumentParser(description="EMH_AP_V1 poison sentinel runner")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--target", action="append", required=True,
                        help="module:attr (repeatable)")
    parser.add_argument("--tests", action="append", required=True,
                        help="test id or file path (repeatable)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    result = run_once(repo, Path(args.python), args.target, args.tests)
    report = {"repo": str(repo), "targets": args.target, "tests": args.tests,
              "observed": result,
              "verdict": verdict_for(result, len(args.tests))}
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json
          else json.dumps(report, ensure_ascii=False))
    return 0 if report["verdict"] == "PASS_EVIDENCE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
