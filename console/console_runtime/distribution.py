"""Distribution roots and executable identity for source and release carriers."""
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path

from . import paths


class DistributionMode(str, Enum):
    SOURCE_DEVELOPMENT = "SOURCE_DEVELOPMENT"
    RELEASE = "RELEASE"


class CarrierKind(str, Enum):
    MODULE = "MODULE"
    SCRIPT = "SCRIPT"
    CLI_ENTRY = "CLI_ENTRY"


def _resolved(value):
    return Path(value).expanduser().resolve(strict=False)


def is_within(path, root):
    try:
        _resolved(path).relative_to(_resolved(root))
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class DistributionRoots:
    install_root: Path
    resource_root: Path
    data_root: Path
    runtime_root: Path
    config_root: Path

    @classmethod
    def resolve(cls, *, install_root=None, resource_root=None, data_root=None,
                runtime_root=None, config_root=None):
        install = _resolved(install_root or paths.install_root())
        resource = _resolved(resource_root or paths.resource_root())
        data = _resolved(data_root or paths.data_root())
        runtime = _resolved(runtime_root or paths.runtime_root())
        config = _resolved(config_root or paths.config_root())
        return cls(install, resource, data, runtime, config)

    def environment(self):
        return {
            paths.INSTALL_ROOT_ENV: str(self.install_root),
            paths.RESOURCE_ROOT_ENV: str(self.resource_root),
            paths.DATA_ROOT_ENV: str(self.data_root),
            paths.RUNTIME_ROOT_ENV: str(self.runtime_root),
            paths.CONFIG_ROOT_ENV: str(self.config_root),
        }

    def apply(self):
        for name, value in self.environment().items():
            os.environ[name] = value

    def as_dict(self):
        return {key: str(value) for key, value in (
            ("install_root", self.install_root),
            ("resource_root", self.resource_root),
            ("data_root", self.data_root),
            ("runtime_root", self.runtime_root),
            ("config_root", self.config_root),
        )}


@dataclass(frozen=True)
class ExecutionSpec:
    carrier: str
    kind: CarrierKind
    executable: Path
    argv: tuple
    environment: dict

    @property
    def shell(self):
        return False

    def command(self):
        return [str(self.executable), *self.argv]

    def as_dict(self):
        return {
            "carrier": self.carrier,
            "kind": self.kind.value,
            "executable_ref": str(self.executable),
            "shell": False,
            "argv": list(self.argv),
            "environment": dict(self.environment),
        }


_MODULE_CARRIERS = {
    "CONSOLE": "console_runtime.server",
    "GATEWAY": "console_runtime.mcp_server",
}


def resolve_carrier(carrier, *, roots, interpreter, mode=DistributionMode.RELEASE):
    """Return a shell-free executable identity without consulting global PATH."""
    carrier = str(carrier).upper()
    mode = DistributionMode(mode)
    executable = _resolved(interpreter)
    if mode is DistributionMode.RELEASE and not is_within(executable, roots.install_root):
        raise ValueError("release interpreter must be inside install_root")
    environment = roots.environment()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if carrier in _MODULE_CARRIERS:
        return ExecutionSpec(
            carrier, CarrierKind.MODULE, executable,
            ("-I", "-B", "-m", _MODULE_CARRIERS[carrier]), environment)
    if carrier == "WATCHDOG":
        script = roots.install_root / "console" / "console_runtime" / "resident.py"
        return ExecutionSpec(
            carrier, CarrierKind.SCRIPT, executable,
            ("-I", "-B", str(script), "--runtime-root", str(roots.runtime_root)),
            environment)
    if carrier == "DISCOVERY":
        script = roots.install_root / "console" / "emh.py"
        return ExecutionSpec(
            carrier, CarrierKind.CLI_ENTRY, executable,
            ("-I", "-B", str(script)), environment)
    raise ValueError("unknown carrier: %s" % carrier)
