"""Distribution roots and executable identity for source and release carriers."""
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path

from . import paths


DISCOVERY_LOCATOR_ENV = "EMH_DISCOVERY_LOCATOR"


class DistributionMode(str, Enum):
    SOURCE_DEVELOPMENT = "SOURCE_DEVELOPMENT"
    RELEASE = "RELEASE"


class CarrierKind(str, Enum):
    MODULE = "MODULE"
    SCRIPT = "SCRIPT"
    CLI_ENTRY = "CLI_ENTRY"


def _resolved(value):
    return Path(value).expanduser().resolve(strict=False)


def standard_discovery_locator_path(*, environ=None, home_dir=None):
    """Return the standard per-user locator without consulting its override."""
    environment = os.environ if environ is None else environ
    base = (environment.get("XDG_CONFIG_HOME")
            or environment.get("LOCALAPPDATA")
            or environment.get("APPDATA"))
    if base:
        return Path(base) / "emh" / "locator.json"
    home = Path.home() if home_dir is None else Path(home_dir)
    return home / ".config" / "emh" / "locator.json"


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

    def release_environment(self):
        """Return roots that keep legacy consumers inside the release layout."""
        environment = self.environment()
        environment.update({
            "EMH_CANONICAL_ROOT": str(self.data_root / paths.CANONICAL_ROOT_NAME),
            "EMH_RUN_DIR": str(self.runtime_root),
            "EMH_READMODEL_DIR": str(
                self.data_root / "readmodel" / "generated-v0.1"),
            DISCOVERY_LOCATOR_ENV: str(standard_discovery_locator_path()),
        })
        return environment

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
    "STDIO_CONNECTOR": "console_runtime.stdio_connector",
}


def resolve_carrier(carrier, *, roots, interpreter, mode=DistributionMode.RELEASE):
    """Return a shell-free executable identity without consulting global PATH."""
    carrier = str(carrier).upper()
    mode = DistributionMode(mode)
    executable = _resolved(interpreter)
    if carrier == "STDIO_CONNECTOR":
        executable = executable.with_name("pythonw.exe")
    if mode is DistributionMode.RELEASE and not is_within(executable, roots.install_root):
        raise ValueError("release interpreter must be inside install_root")
    environment = (roots.release_environment()
                   if mode is DistributionMode.RELEASE
                   else roots.environment())
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    python_options = ("-I", "-B")
    if mode is DistributionMode.SOURCE_DEVELOPMENT:
        environment["PYTHONPATH"] = os.pathsep.join((
            str(roots.install_root / "console"), str(roots.install_root)))
        python_options = ("-B",)
    if carrier in _MODULE_CARRIERS:
        return ExecutionSpec(
            carrier, CarrierKind.MODULE, executable,
            (*python_options, "-m", _MODULE_CARRIERS[carrier]), environment)
    if carrier == "WATCHDOG":
        script = roots.install_root / "console" / "console_runtime" / "resident.py"
        return ExecutionSpec(
            carrier, CarrierKind.SCRIPT, executable,
            (*python_options, str(script), "--runtime-root", str(roots.runtime_root)),
            environment)
    if carrier == "DISCOVERY":
        script = roots.install_root / "console" / "emh.py"
        return ExecutionSpec(
            carrier, CarrierKind.CLI_ENTRY, executable,
            (*python_options, str(script)), environment)
    raise ValueError("unknown carrier: %s" % carrier)
