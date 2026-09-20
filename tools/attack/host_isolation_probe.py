"""EMH_AP_V1 附录 C — 宿主隔离探针：测试是否偷偷咨询真实生产路径。

安装三个探针（candidate_mutation_context / Installation.read / selected_cli_routes），
记录每次传入的路径，并与本机真实生产路径比对。命中即判 UNISOLATED。

也可作为 pytest 插件使用：
    $env:PYTHONPATH = "<repo>/tools/attack"
    python -m pytest -p host_isolation_probe <tests>
    # 结束后读取 EMH_ISOLATION_MARK 指定的日志
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_MARK = os.environ.get("EMH_ISOLATION_MARK") or os.path.join(
    os.environ.get("TEMP", "."), "emh-isolation-hits.log")
_installed = {"done": False, "production": None}


def _record(text):
    with open(_MARK, "a", encoding="utf-8") as handle:
        handle.write(text + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _keys(path):
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except (TypeError, ValueError, OSError):
        return None


def production_paths():
    """本机真实生产路径（只读推导；失败返回空集）。"""
    out = set()
    try:
        from console_runtime import installation
        record = installation.Installation().read()
        selection = record and record["current"]
        if selection:
            out.add(_keys(installation.production_binding(selection)["path"]))
            for value in installation._roots(selection).__dict__.values() \
                    if hasattr(installation._roots(selection), "__dict__") else ():
                out.add(_keys(value))
    except Exception:  # noqa: BLE001 - 探针不得影响被测流程
        pass
    try:
        from console_runtime.paths import run_dir, canonical_root
        out.add(_keys(Path(run_dir()) / "candidates.jsonl"))
        out.add(_keys(canonical_root()))
    except Exception:  # noqa: BLE001
        pass
    return {item for item in out if item}


def install(production=None):
    if _installed["done"]:
        return
    from console_runtime import installation as inst
    prod = {_keys(p) for p in (production or production_paths()) if _keys(p)}
    _installed["production"] = prod

    real_ctx = inst.candidate_mutation_context
    real_read = inst.Installation.read
    real_routes = inst.selected_cli_routes

    def wrapped_ctx(path, *args, **kwargs):
        key = _keys(path)
        if key and (key in prod or any(key.startswith(p + os.sep) for p in prod)):
            _record("UNISOLATED candidate_mutation_context path=%s prod=%s"
                    % (path, sorted(prod)))
        return real_ctx(path, *args, **kwargs)

    def wrapped_read(self, *args, **kwargs):
        key = _keys(getattr(self, "root", None))
        if key and key in prod:
            _record("UNISOLATED Installation.read root=%s" % key)
        return real_read(self, *args, **kwargs)

    def wrapped_routes(carrier_root, *args, **kwargs):
        _record("ROUTES carrier_root=%s" % carrier_root)
        return real_routes(carrier_root, *args, **kwargs)

    inst.candidate_mutation_context = wrapped_ctx
    inst.Installation.read = wrapped_read
    inst.selected_cli_routes = wrapped_routes
    _installed["done"] = True
    _record("ARMED production=%s" % sorted(prod))


def pytest_collection_modifyitems(session, config, items):
    install()


def unisolated_hits():
    if not os.path.exists(_MARK):
        return []
    return [line for line in Path(_MARK).read_text(encoding="utf-8").splitlines()
            if line.startswith("UNISOLATED")]


def main(argv=None):
    install()
    hits = unisolated_hits()
    print(json.dumps({"mark": _MARK, "production": sorted(_installed["production"] or []),
                      "unisolated_hits": hits,
                      "verdict": "UNISOLATED" if hits else "ISOLATED"},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
