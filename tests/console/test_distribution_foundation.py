import os
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "console"))

from console_runtime import paths
from console_runtime.distribution import (
    CarrierKind, DistributionMode, DistributionRoots, resolve_carrier,
)
from runtime.schema_gate import default_schema_dir


ROOT_ENV = (
    "EMH_INSTALL_ROOT", "EMH_RESOURCE_ROOT", "EMH_DATA_ROOT",
    "EMH_RUNTIME_ROOT", "EMH_CONFIG_ROOT", "EMH_CANONICAL_ROOT",
    "EMH_RUN_DIR", "EMH_READMODEL_DIR",
)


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
        assert "python" not in spec.command()[0].lower().replace(
            str(interpreter.resolve()).lower(), "")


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
