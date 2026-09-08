import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime import paths
from console_runtime.distribution import (
    CarrierKind, DISCOVERY_LOCATOR_ENV, DistributionMode, DistributionRoots,
    resolve_carrier, standard_discovery_locator_path,
)
from console_runtime.mcp_server import (
    discovery_locator_path, publish_discovery_locator,
)
from runtime.schema_gate import default_schema_dir


ROOT_ENV = (
    "EMH_INSTALL_ROOT", "EMH_RESOURCE_ROOT", "EMH_DATA_ROOT",
    "EMH_RUNTIME_ROOT", "EMH_CONFIG_ROOT", "EMH_CANONICAL_ROOT",
    "EMH_RUN_DIR", "EMH_READMODEL_DIR", DISCOVERY_LOCATOR_ENV,
)


def _apply_environment(monkeypatch, environment):
    for name, value in environment.items():
        monkeypatch.setenv(name, value)


def test_source_mode_defaults_remain_compatible(monkeypatch):
    for name in ROOT_ENV:
        monkeypatch.delenv(name, raising=False)
    workspace = paths.workspace_root()
    assert paths.install_root() == workspace
    assert paths.resource_root() == workspace
    assert paths.data_root() == workspace
    assert paths.canonical_root() == workspace / "canonical-main"
    assert paths.run_dir() == paths.console_root() / "run"
    assert paths.readmodel_dir() == workspace / "readmodel" / "generated-v0.1"


def test_explicit_release_roots_are_physically_separate(tmp_path, monkeypatch):
    base = tmp_path / "distribution layout with spaces"
    roots = DistributionRoots.resolve(
        install_root=base / "install", resource_root=base / "resources",
        data_root=base / "data", runtime_root=base / "runtime",
        config_root=base / "config")
    for name, value in roots.environment().items():
        monkeypatch.setenv(name, value)
    assert len(set(roots.as_dict().values())) == 5
    assert paths.install_root() == roots.install_root
    assert paths.resource_root() == roots.resource_root
    assert paths.canonical_root() == roots.data_root / "canonical-main"
    assert paths.run_dir() == roots.runtime_root
    assert paths.readmodel_dir() == roots.data_root / "readmodel" / "generated-v0.1"
    assert default_schema_dir() == roots.resource_root / "schema" / "v0.1"


def test_release_carrier_normalizes_inherited_legacy_roots_at_real_consumers(
        tmp_path, monkeypatch):
    base = tmp_path / "release layout with spaces"
    legacy = tmp_path / "legacy checkout with spaces"
    legacy_roots = {
        "EMH_CANONICAL_ROOT": legacy / "canonical-main",
        "EMH_RUN_DIR": legacy / "console" / "run",
        "EMH_READMODEL_DIR": legacy / "readmodel" / "generated-v0.1",
    }
    for name, value in legacy_roots.items():
        monkeypatch.setenv(name, str(value))
    roots = DistributionRoots.resolve(
        install_root=base / "install", resource_root=base / "resources",
        data_root=base / "data", runtime_root=base / "runtime",
        config_root=base / "config")
    spec = resolve_carrier(
        "CONSOLE", roots=roots, interpreter=roots.install_root / "python.exe",
        mode=DistributionMode.RELEASE)
    _apply_environment(monkeypatch, spec.environment)

    assert paths.canonical_root() == roots.data_root / "canonical-main"
    assert paths.readmodel_dir() == roots.data_root / "readmodel" / "generated-v0.1"
    assert paths.run_dir() == roots.runtime_root
    paths.ensure_run_dir()
    paths.pid_path().write_text("123", encoding="ascii")
    paths.log_path().write_text("release", encoding="utf-8")
    assert paths.pid_path().is_file()
    assert paths.log_path().is_file()
    assert legacy.exists() is False


def test_source_carrier_preserves_inherited_legacy_root_compatibility(
        tmp_path, monkeypatch):
    base = tmp_path / "source layout with spaces"
    legacy = tmp_path / "source legacy roots"
    legacy_roots = {
        "EMH_CANONICAL_ROOT": legacy / "canonical",
        "EMH_RUN_DIR": legacy / "run",
        "EMH_READMODEL_DIR": legacy / "readmodel",
    }
    for name, value in legacy_roots.items():
        monkeypatch.setenv(name, str(value))
    roots = DistributionRoots.resolve(
        install_root=Path(__file__).resolve().parents[2],
        resource_root=base / "resources", data_root=base / "data",
        runtime_root=base / "runtime", config_root=base / "config")
    spec = resolve_carrier(
        "DISCOVERY", roots=roots, interpreter=Path(sys.executable).resolve(),
        mode=DistributionMode.SOURCE_DEVELOPMENT)
    _apply_environment(monkeypatch, spec.environment)

    assert paths.canonical_root() == legacy_roots["EMH_CANONICAL_ROOT"]
    assert paths.run_dir() == legacy_roots["EMH_RUN_DIR"]
    assert paths.readmodel_dir() == legacy_roots["EMH_READMODEL_DIR"]


def test_release_discovery_publishes_and_reads_standard_user_locator(
        tmp_path, monkeypatch):
    repository = Path(__file__).resolve().parents[2]
    base = tmp_path / "release discovery layout with spaces"
    foreign = tmp_path / "foreign cwd with spaces"
    foreign.mkdir()
    standard_config = tmp_path / "standard user config with spaces"
    legacy_locator = (
        tmp_path / "synthetic legacy checkout" / "config" / "locator.json")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(standard_config))
    monkeypatch.setenv(DISCOVERY_LOCATOR_ENV, str(legacy_locator))
    roots = DistributionRoots.resolve(
        install_root=base / "install", resource_root=base / "resources",
        data_root=base / "data", runtime_root=base / "runtime",
        config_root=base / "config")
    spec = resolve_carrier(
        "DISCOVERY", roots=roots,
        interpreter=roots.install_root / "python.exe",
        mode=DistributionMode.RELEASE)
    authoritative_locator = standard_config / "emh" / "locator.json"

    assert standard_discovery_locator_path() == authoritative_locator
    assert Path(spec.environment[DISCOVERY_LOCATOR_ENV]) == authoritative_locator
    _apply_environment(monkeypatch, spec.environment)
    published = publish_discovery_locator(
        cli_entry=roots.install_root / "console" / "emh.py")
    environment = os.environ.copy()
    completed = subprocess.run(
        [sys.executable, str(repository / "console" / "emh.py"),
         "discover", "--json"],
        shell=False, cwd=foreign, env=environment, text=True,
        capture_output=True, timeout=60)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == published
    assert discovery_locator_path(environ=environment) == authoritative_locator
    assert authoritative_locator.is_file()
    assert legacy_locator.exists() is False


def test_source_discovery_preserves_custom_locator_compatibility(
        tmp_path, monkeypatch):
    repository = Path(__file__).resolve().parents[2]
    foreign = tmp_path / "source foreign cwd with spaces"
    foreign.mkdir()
    standard_config = tmp_path / "source standard config"
    custom_locator = (
        tmp_path / "source custom locator" / "locator.json")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(standard_config))
    monkeypatch.setenv(DISCOVERY_LOCATOR_ENV, str(custom_locator))
    roots = DistributionRoots.resolve(
        install_root=repository, resource_root=tmp_path / "resources",
        data_root=tmp_path / "data", runtime_root=tmp_path / "runtime",
        config_root=tmp_path / "config")
    spec = resolve_carrier(
        "DISCOVERY", roots=roots, interpreter=Path(sys.executable).resolve(),
        mode=DistributionMode.SOURCE_DEVELOPMENT)

    assert DISCOVERY_LOCATOR_ENV not in spec.environment
    _apply_environment(monkeypatch, spec.environment)
    published = publish_discovery_locator(
        cli_entry=repository / "console" / "emh.py")
    completed = subprocess.run(
        [*spec.command(), "discover", "--json"], shell=False, cwd=foreign,
        env=os.environ.copy(), text=True, capture_output=True, timeout=60)

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == published
    assert discovery_locator_path() == custom_locator
    assert custom_locator.is_file()
    assert (standard_config / "emh" / "locator.json").exists() is False


def test_four_carriers_use_explicit_interpreter_and_structured_argv(tmp_path):
    install = tmp_path / "install root with spaces"
    interpreter = install / "python.exe"
    roots = DistributionRoots.resolve(
        install_root=install, resource_root=install,
        data_root=tmp_path / "data", runtime_root=tmp_path / "runtime",
        config_root=tmp_path / "config")
    expected = {
        "CONSOLE": CarrierKind.MODULE,
        "GATEWAY": CarrierKind.MODULE,
        "WATCHDOG": CarrierKind.SCRIPT,
        "DISCOVERY": CarrierKind.CLI_ENTRY,
    }
    for carrier, kind in expected.items():
        spec = resolve_carrier(carrier, roots=roots, interpreter=interpreter)
        assert spec.kind is kind
        assert spec.shell is False
        assert spec.command()[0] == str(interpreter.resolve())
        assert spec.environment["EMH_INSTALL_ROOT"] == str(install.resolve())
        assert spec.argv[:2] == ("-I", "-B")
        assert "PYTHONPATH" not in spec.environment
        assert "python" not in spec.command()[0].lower().replace(
            str(interpreter.resolve()).lower(), "")


def test_four_source_carriers_run_from_foreign_cwd_with_spaces(tmp_path):
    repository = Path(__file__).resolve().parents[2]
    interpreter = Path(sys.executable).resolve()
    foreign = tmp_path / "foreign cwd with spaces"
    foreign.mkdir()
    roots = DistributionRoots.resolve(
        install_root=repository, resource_root=repository,
        data_root=tmp_path / "data root", runtime_root=tmp_path / "runtime root",
        config_root=tmp_path / "config root")
    results = {}
    for carrier in ("CONSOLE", "GATEWAY", "WATCHDOG", "DISCOVERY"):
        spec = resolve_carrier(
            carrier, roots=roots, interpreter=interpreter,
            mode=DistributionMode.SOURCE_DEVELOPMENT)
        environment = os.environ.copy()
        for name in ROOT_ENV:
            environment.pop(name, None)
        environment.update(spec.environment)
        completed = subprocess.run(
            [*spec.command(), "--help"], shell=False, cwd=foreign,
            env=environment, text=True, capture_output=True, timeout=60)
        results[carrier] = completed

    assert interpreter.is_file()
    assert all(result.returncode == 0 for result in results.values()), {
        name: result.stderr for name, result in results.items()
    }
    assert not any(foreign.iterdir())


def test_release_carrier_rejects_host_interpreter(tmp_path):
    roots = DistributionRoots.resolve(
        install_root=tmp_path / "install", resource_root=tmp_path / "resource",
        data_root=tmp_path / "data", runtime_root=tmp_path / "runtime",
        config_root=tmp_path / "config")
    with pytest.raises(ValueError, match="inside install_root"):
        resolve_carrier("DISCOVERY", roots=roots, interpreter=sys.executable,
                        mode=DistributionMode.RELEASE)


def test_resident_help_accepts_explicit_runtime_root(tmp_path):
    resident = Path(__file__).resolve().parents[2] / "console" / "console_runtime" / "resident.py"
    result = subprocess.run(
        [sys.executable, str(resident), "--help"], shell=False,
        text=True, capture_output=True, cwd=tmp_path)
    assert result.returncode == 0
    assert "--runtime-root" in result.stdout
