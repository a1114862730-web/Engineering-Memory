"""EMH_AP_V1 附录 A — 进程自杀毒药哨兵插件（复核期专用，不得进入产品路径）。

用法（本文件不导入仓库任何模块，可被 --import-mode 任意方式加载）：

    $env:PYTHONPATH = "<repo>/tools/attack"
    python -m pytest -p poison_plugin \
        -p no:cacheprovider -q --no-header \
        <test_id> [<test_id> ...]

环境变量：
    EMH_POISON_TARGETS = "module:attr,module:attr,..."   必填
    EMH_POISON_MARK    = "<绝对路径>"                     可选，命中日志；默认 %TEMP%\\emh-poison-hits.log
    EMH_POISON_MODE    = "exit" | "count"                 默认 exit

判定（附录 A2）：
    哨兵命中 且 测试 FAILED  → PASS_EVIDENCE
    哨兵命中 且 测试 PASSED  → TEST_EVIDENCE_MASKED
    哨兵未命中               → CODE_NOT_REACHED

为什么必须 os._exit(97)：raise AssertionError 会被被测代码的 except Exception
吞掉，或被 pytest 断言重写改变语义，产生"命中但通过"的假象（P5/Q1 假阳性）。
"""
from __future__ import annotations

import importlib
import os
import sys

_MARK = os.environ.get("EMH_POISON_MARK") or os.path.join(
    os.environ.get("TEMP", "."), "emh-poison-hits.log")
_MODE = (os.environ.get("EMH_POISON_MODE") or "exit").strip().lower()
_armed = {"done": False}


def _targets():
    raw = os.environ.get("EMH_POISON_TARGETS", "")
    out = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        module_name, _, attr = item.partition(":")
        if not module_name or not attr:
            raise SystemExit("EMH_POISON_TARGET_INVALID: %r" % item)
        out.append((module_name, attr))
    if not out:
        raise SystemExit("EMH_POISON_TARGETS_REQUIRED")
    return out


def _record(text):
    with open(_MARK, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def pytest_collection_modifyitems(session, config, items):
    """集合完成后安装：此时测试模块的 sys.path bootstrap 已执行（附录 A3）。"""
    if _armed["done"]:
        return
    for module_name, attr in _targets():
        module = importlib.import_module(module_name)
        if not hasattr(module, attr):
            raise SystemExit("EMH_POISON_ATTR_MISSING: %s.%s" % (module_name, attr))
        real = getattr(module, attr)

        def make(module_name, attr, real):
            def sentinel(*args, **kwargs):
                _record("HIT %s:%s pid=%d" % (module_name, attr, os.getpid()))
                if _MODE == "count":
                    # 伪造"什么都不发生"的放行值；调用方必须自行声明该值是伪造输入。
                    return {"production_write_ingress_allowed": True,
                            "reason_code": None,
                            "generation_status": "CONVERGED",
                            "__emh_poison__": "FORGED"}
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(97)
            sentinel.__emh_poison__ = "%s:%s" % (module_name, attr)
            sentinel.__emh_real__ = real
            return sentinel

        setattr(module, attr, make(module_name, attr, real))
    _record("ARMED mode=%s targets=%s" % (_MODE, os.environ.get("EMH_POISON_TARGETS")))
    _armed["done"] = True
