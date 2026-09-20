"""EMH_AP_V1 — 路径角色枚举：store 角色是"谁"定的，未知时是否 fail-closed。

只读：仅在隔离目录与真实 %TEMP% 下建立空 store 文件，绝不触碰生产存储。

用法：
    python tools/attack/path_role_enum.py --repo D:\\Engineering-Memory
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def probe(installation, label, path, control_root=None):
    saved = os.environ.get("EMH_CONTROL_ROOT")
    try:
        if control_root is None:
            os.environ.pop("EMH_CONTROL_ROOT", None)
        else:
            os.environ["EMH_CONTROL_ROOT"] = control_root
        try:
            value = installation.candidate_mutation_context(path)
            return {"probe": label, "path": str(path), "role": "NON_PRODUCTION"
                    if value is None else "PRODUCTION", "returned": value}
        except Exception as exc:  # noqa: BLE001
            return {"probe": label, "path": str(path), "role": "DENIED",
                    "raised": type(exc).__name__,
                    "code": getattr(exc, "code", str(exc))}
    finally:
        if saved is None:
            os.environ.pop("EMH_CONTROL_ROOT", None)
        else:
            os.environ["EMH_CONTROL_ROOT"] = saved


def main(argv=None):
    parser = argparse.ArgumentParser(description="EMH_AP_V1 path role enumeration")
    parser.add_argument("--repo", required=True)
    args = parser.parse_args(argv)
    repo = Path(args.repo)
    sys.path.insert(0, str(repo))
    sys.path.insert(0, str(repo / "console"))
    from console_runtime import installation

    lab = Path(tempfile.mkdtemp(prefix="emh-path-role-"))
    temp_store = Path(tempfile.gettempdir()) / ("emh-role-probe-%d" % os.getpid())
    temp_store.mkdir(parents=True, exist_ok=True)
    temp_file = temp_store / "candidates.jsonl"
    temp_file.write_text("", encoding="utf-8")
    lab_store = lab / "lab" / "candidates.jsonl"
    lab_store.parent.mkdir(parents=True, exist_ok=True)
    lab_store.write_text("", encoding="utf-8")

    results = []
    try:
        live = installation.Installation().read()
    except Exception as exc:  # noqa: BLE001
        live = None
        results.append({"probe": "live-record", "raised": type(exc).__name__,
                        "code": getattr(exc, "code", str(exc))})
    if live and live.get("current"):
        production_store = Path(installation.production_binding(live["current"])["path"])
        results.append(probe(installation, "live-production-store", production_store))
        results.append(probe(installation, "live-production-store-relative",
                             os.path.relpath(production_store)))
        results.append(probe(installation, "live-production-store-dotdot",
                             str(production_store.parent / "x" / ".." / production_store.name)))
        roots = installation._roots(live["current"])
        results.append(probe(installation, "alternate-store-inside-data-root",
                             roots.data_root / "elsewhere" / "candidates.jsonl"))
    results.append(probe(installation, "real-temp-store", temp_file))
    results.append(probe(installation, "real-temp-store-explicit-control-root",
                         temp_file, control_root=str(lab / "explicit")))
    results.append(probe(installation, "unresolved-outside-production-and-temp",
                         lab_store, control_root=str(lab / "explicit")))
    link = temp_store / "alias.jsonl"
    try:
        if link.exists():
            link.unlink()
        os.link(temp_file, link)
        results.append(probe(installation, "real-temp-hardlink-alias", link))
    except OSError as exc:
        results.append({"probe": "real-temp-hardlink-alias", "skipped": str(exc)})
    finally:
        shutil.rmtree(lab, ignore_errors=True)
        shutil.rmtree(temp_store, ignore_errors=True)

    print(json.dumps({"results": results}, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
