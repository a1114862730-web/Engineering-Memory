"""Distribution roots and executable identity for source and release carriers."""
from dataclasses import dataclass
from enum import Enum
import json
import os
from pathlib import Path
import re

from . import paths


DISCOVERY_LOCATOR_ENV = "EMH_DISCOVERY_LOCATOR"
DISCOVERY_LOCATOR_VERSION = "EMH_DISCOVERY_LOCATOR_V1"
DISCOVERY_PROTOCOL = "MCP_STREAMABLE_HTTP"
SAFE_DISCOVERY_GATEWAY = re.compile(
    r"^http://(?:127\.0\.0\.1|localhost|\[::1\]):(?P<port>\d{1,5})/mcp$")
DISCOVERY_LOCATOR_FIELDS = frozenset({
    "contract_version", "installed", "instance_id", "protocol", "gateway",
    "onboarding", "cli_entry", "project_discovery", "project_id_required",
    "project_membership_embedded", "secret_material", "runtime_status",
    "locator_semantics",
})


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


def inspect_discovery_locator(locator_path):
    """Single closed-contract validator shared by Gateway discovery and standalone guards.

    Returns a 3-tuple `(state, record, reason_code)`:
    - `("ABSENT", None, "EMH_LOCATOR_NOT_AVAILABLE")`: file does not exist.
    - `("UNREADABLE", None, "EMH_LOCATOR_NOT_AVAILABLE")`: exists but unreadable/bad JSON.
    - `("INVALID", None, "EMH_LOCATOR_INVALID")`: exists and parsed, but violates the closed contract.
    - `("VALID", record, None)`: exact closed-contract record (extra keys stripped).
    """
    path = Path(locator_path)
    if not os.path.lexists(path):
        return ("ABSENT", None, "EMH_LOCATOR_NOT_AVAILABLE")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ("UNREADABLE", None, "EMH_LOCATOR_NOT_AVAILABLE")
    return validate_discovery_locator(value)


def validate_discovery_locator(value):
    """Validate the closed V1 record after the caller has read its own file."""
    expected = DISCOVERY_LOCATOR_FIELDS
    gateway = value.get("gateway") if isinstance(value, dict) else None
    gateway_match = (SAFE_DISCOVERY_GATEWAY.fullmatch(gateway)
                     if isinstance(gateway, str) else None)
    cli_entry = value.get("cli_entry") if isinstance(value, dict) else None
    if (not isinstance(value, dict)
            or value.get("contract_version") != DISCOVERY_LOCATOR_VERSION
            or set(value) != expected
            or value.get("installed") is not True
            or value.get("instance_id") != "EMH_LOCAL_USER_DEFAULT"
            or value.get("protocol") != DISCOVERY_PROTOCOL
            or value.get("onboarding") != "AVAILABLE"
            or gateway_match is None
            or not 1 <= int(gateway_match.group("port")) <= 65535
            or not isinstance(cli_entry, str) or not 1 <= len(cli_entry) <= 4096
            or "\n" in cli_entry or "\r" in cli_entry
            or Path(cli_entry).name.casefold() != "emh.py"
            or value.get("project_discovery") != "emh_project_discover"
            or value.get("project_id_required") is not False
            or value.get("project_membership_embedded") is not False
            or value.get("secret_material") is not False
            or value.get("runtime_status") != "CONFIGURED"
            or value.get("locator_semantics") != "STANDARD_USER_CONFIG_HOME"):
        return ("INVALID", None, "EMH_LOCATOR_INVALID")
    return ("VALID", {key: value[key] for key in expected}, None)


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
