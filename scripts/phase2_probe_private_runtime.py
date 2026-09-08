"""Probe a private runtime candidate without writing EMH-managed state."""
import argparse
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

from console_runtime.distribution import DistributionRoots, is_within, resolve_carrier


NATIVE_MODULES = (
    "pydantic_core._pydantic_core", "rpds.rpds",
    "cryptography.hazmat.bindings._rust",
    "_cffi_backend", "_sqlite3", "_ssl",
)


def _origin(module_name):
    module = importlib.import_module(module_name)
    return str(Path(module.__file__).resolve())


def _run_sqlite_probes():
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE proof USING fts5(body)")
        connection.execute("INSERT INTO proof(body) VALUES ('foundation')")
        fts = connection.execute(
            "SELECT count(*) FROM proof WHERE proof MATCH 'foundation'").fetchone()[0] == 1
        json_ok = connection.execute(
            "SELECT json_extract('{\"ready\": true}', '$.ready')").fetchone()[0] == 1
    finally:
        connection.close()
    return fts, json_ok


def _minimal_environment(spec, scratch):
    environment = dict(spec.environment)
    for name in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT"):
        if os.environ.get(name):
            environment[name] = os.environ[name]
    environment["PATH"] = str(Path(os.environ["SYSTEMROOT"]) / "System32")
    environment["TEMP"] = str(scratch)
    environment["TMP"] = str(scratch)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def probe(*, distribution_root, scratch_root):
    distribution_root = Path(distribution_root).resolve()
    scratch_root = Path(scratch_root).resolve()
    scratch_root.mkdir(parents=True, exist_ok=True)
    roots = DistributionRoots.resolve(
        install_root=distribution_root, resource_root=distribution_root,
        data_root=scratch_root / "data root", runtime_root=scratch_root / "runtime root",
        config_root=scratch_root / "config root")
    interpreter = distribution_root / "python.exe"
    origins = {name: _origin(name) for name in NATIVE_MODULES}
    external_origins = {name: value for name, value in origins.items()
                        if not is_within(value, distribution_root)}
    external_sys_path = [value for value in sys.path if value and Path(value).exists()
                         and not is_within(value, distribution_root)]
    fts, json_ok = _run_sqlite_probes()
    carriers = {}
    foreign_cwd = scratch_root / "foreign cwd with spaces"
    foreign_cwd.mkdir()
    for name in ("CONSOLE", "GATEWAY", "WATCHDOG", "DISCOVERY"):
        spec = resolve_carrier(name, roots=roots, interpreter=interpreter)
        command = spec.command()
        if name == "DISCOVERY":
            command.extend([
                "preflight", "--mode", "RELEASE", "--deployment-profile", "CORE_ONLY",
                "--install-root", str(roots.install_root),
                "--resource-root", str(roots.resource_root),
                "--data-root", str(roots.data_root),
                "--runtime-root", str(roots.runtime_root),
                "--config-root", str(roots.config_root),
                "--interpreter", str(interpreter), "--emh-version", "phase2-candidate",
            ])
        else:
            command.append("--help")
        completed = subprocess.run(
            command, shell=False, cwd=foreign_cwd,
            env=_minimal_environment(spec, scratch_root),
            text=True, capture_output=True, timeout=60)
        carriers[name] = {
            "kind": spec.kind.value, "shell": False,
            "returncode": completed.returncode,
            "stderr": completed.stderr[-500:] if completed.returncode else "",
        }
    return {
        "interpreter": str(interpreter),
        "sys_executable": str(Path(sys.executable).resolve()),
        "sys_prefix": str(Path(sys.prefix).resolve()),
        "sys_base_prefix": str(Path(sys.base_prefix).resolve()),
        "interpreter_inside_distribution_root": is_within(interpreter, distribution_root),
        "sys_executable_inside_distribution_root": is_within(sys.executable, distribution_root),
        "sys_prefix_inside_distribution_root": is_within(sys.prefix, distribution_root),
        "base_prefix_escape": not is_within(sys.base_prefix, distribution_root),
        "external_site_packages_escape": bool(external_sys_path or external_origins),
        "external_sys_path": external_sys_path,
        "external_native_origins": external_origins,
        "native_origins": origins,
        "sqlite_version": sqlite3.sqlite_version,
        "fts5_real_probe": fts,
        "json_real_probe": json_ok,
        "carriers": carriers,
        "sanitized_path_pass": all(item["returncode"] == 0 for item in carriers.values()),
        "path_with_spaces_pass": " " in str(scratch_root) and
                                 all(item["returncode"] == 0 for item in carriers.values()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--distribution-root", required=True)
    parser.add_argument("--scratch-root", required=True)
    args = parser.parse_args(argv)
    result = probe(distribution_root=args.distribution_root,
                   scratch_root=args.scratch_root)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if (result["sanitized_path_pass"] and result["fts5_real_probe"]
                 and result["json_real_probe"]
                 and not result["external_site_packages_escape"]
                 and not result["base_prefix_escape"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
