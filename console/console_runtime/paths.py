"""EMH source/release 路径解析的单一事实源。

布局（与 canonical-main 物理隔离）：
  <workspace>/canonical-main/        Canonical Journal Root（只读消费 + 批准后写入）
  <workspace>/console/                Console 本体（本包 + API + UI）
  <workspace>/console/run/            Runtime 目录：PID / write token / temp log /
                                      cache / frontend generated temp（非 canonical）
  <workspace>/console/run/candidates.jsonl   Candidate Operational Store
  <workspace>/readmodel/generated-v0.1/      Read Model（现有 Builder 输出，只读）
"""
from dataclasses import dataclass
import os
from pathlib import Path

DEFAULT_WORKSPACE = Path(os.environ.get(
    "EMH_WORKSPACE", Path(__file__).resolve().parents[1]))
INSTALL_ROOT_ENV = "EMH_INSTALL_ROOT"
RESOURCE_ROOT_ENV = "EMH_RESOURCE_ROOT"
DATA_ROOT_ENV = "EMH_DATA_ROOT"
RUNTIME_ROOT_ENV = "EMH_RUNTIME_ROOT"
CONFIG_ROOT_ENV = "EMH_CONFIG_ROOT"
CANONICAL_ROOT_NAME = "canonical-main"
RUN_DIR_NAME = "run"
CANDIDATES_FILENAME = "candidates.jsonl"
GOAL_LEDGER_FILENAME = "goal-ledger.jsonl"
TOKEN_FILENAME = "write_token"
PID_FILENAME = "console.pid"
LOG_FILENAME = "console.log"


def _explicit_absolute(value, field):
    if value is None:
        raise ValueError("%s is required" % field)
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("%s must be an absolute path" % field)
    return path.resolve(strict=False)


def declared_root(name, fallback, *, strict=False):
    """Explicit producer declarations are strict; retain legacy empty defaults."""
    if name not in os.environ:
        return fallback()
    value = os.environ[name]
    if value == "" and not strict and os.environ.get("EMH_EXPLICIT_PRODUCER_ROOTS") != "1":
        return fallback()
    path = Path(value)
    if (not value or value != value.strip() or not path.is_absolute()
            or ".." in path.parts or value.startswith("\\\\")):
        raise ValueError("%s_INVALID_EXPLICIT_ROOT" % name)
    return path


def _bind_process_temporary_roots(temporary, alternate):
    """Route a process only after its caller pins both real private roots."""
    import tempfile
    os.environ["TEMP"] = str(temporary)
    os.environ["TMP"] = str(alternate)
    os.environ["TMPDIR"] = str(temporary)
    tempfile.tempdir = str(temporary)


def validate_producer_environment():
    """Opt-in explicit entry contract. Resolve and pin every declared native root.

    This is routing preflight, never installation or Canonical write authority.
    It creates nothing, changes no identity and does not consult profile defaults.
    """
    from contextlib import ExitStack
    from . import windows_installation as host
    names = (INSTALL_ROOT_ENV, RESOURCE_ROOT_ENV, DATA_ROOT_ENV, RUNTIME_ROOT_ENV,
             CONFIG_ROOT_ENV, "EMH_CANONICAL_ROOT", "EMH_CONTROL_ROOT",
             "EMH_MANAGEMENT_CACHE_ROOT", "TEMP", "TMP")
    roots = {}
    with ExitStack() as guards:
        for name in names:
            if name not in os.environ:
                raise ValueError("%s_REQUIRED" % name)
            root = declared_root(name, lambda: None, strict=True)
            if root == Path(root.anchor) or not root.is_dir():
                raise ValueError("%s_UNAVAILABLE" % name)
            guards.enter_context(host.path_guard(root))
            roots[name] = root
        if roots["EMH_CANONICAL_ROOT"] != roots[DATA_ROOT_ENV] / CANONICAL_ROOT_NAME:
            raise ValueError("EMH_CANONICAL_ROOT_LAYOUT_CONFLICT")
        _bind_process_temporary_roots(roots["TEMP"], roots["TMP"])
    return roots


@dataclass(frozen=True)
class ResolvedEmhRoots:
    """Explicit future-Setup routing; resolution never creates a path.

    ``state_root`` is a parent locator only.  The five Distribution roots remain
    the public ownership model, and existing source/Production defaults are not
    consulted by this explicit Setup path.
    """

    state_root: Path
    install_root: Path
    resource_root: Path
    data_root: Path
    config_root: Path
    run_root: Path

    @classmethod
    def resolve(cls, *, state_root, install_root, resource_root,
                data_root=None, config_root=None, run_root=None):
        state = _explicit_absolute(state_root, "state_root")
        return cls(
            state_root=state,
            install_root=_explicit_absolute(install_root, "install_root"),
            resource_root=_explicit_absolute(resource_root, "resource_root"),
            data_root=_explicit_absolute(
                data_root if data_root is not None else state / "data",
                "data_root"),
            config_root=_explicit_absolute(
                config_root if config_root is not None else state / "config",
                "config_root"),
            run_root=_explicit_absolute(
                run_root if run_root is not None else state / "run",
                "run_root"),
        )

    @property
    def canonical_root(self):
        return self.data_root / CANONICAL_ROOT_NAME

    @property
    def readmodel_root(self):
        return self.data_root / "readmodel" / "generated-v0.1"

    @property
    def candidate_store_path(self):
        return self.data_root / "candidates" / CANDIDATES_FILENAME

    @property
    def goal_ledger_path(self):
        return self.data_root / "goal-ledger" / GOAL_LEDGER_FILENAME

    @property
    def audit_root(self):
        return self.data_root / "audit"

    @property
    def relation_root(self):
        return self.data_root / "relation-work"

    @property
    def handoff_root(self):
        return self.data_root / "handoff"

    @property
    def lock_root(self):
        return self.run_root / "locks"

    def lock_path(self, owner):
        return self.lock_root / str(owner)

    def as_dict(self):
        return {
            "install_root": str(self.install_root),
            "resource_root": str(self.resource_root),
            "data_root": str(self.data_root),
            "config_root": str(self.config_root),
            "run_root": str(self.run_root),
        }


def console_root() -> Path:
    """console/ 根（本文件 parents[1] = console/）。"""
    return DEFAULT_WORKSPACE


def workspace_root() -> Path:
    """工程工作区根（console/ 的父目录）。"""
    return console_root().parent


def install_root() -> Path:
    """Immutable distribution carrier; source mode defaults to the checkout."""
    return declared_root(INSTALL_ROOT_ENV, workspace_root)


def resource_root() -> Path:
    """Immutable schemas/static assets; release mode may separate this root."""
    return declared_root(RESOURCE_ROOT_ENV, install_root)


def data_root() -> Path:
    """Persistent product data parent; no directory is created by resolution."""
    return declared_root(DATA_ROOT_ENV, workspace_root)


def runtime_root() -> Path:
    """Ephemeral PID/log/lock root; preserves the source-mode legacy default."""
    return declared_root(RUNTIME_ROOT_ENV, lambda: console_root() / RUN_DIR_NAME)


def config_root() -> Path:
    """Product-owned configuration root; explicit in release layouts."""
    return declared_root(CONFIG_ROOT_ENV, data_root)


def canonical_root() -> Path:
    """Canonical Journal root（可由 env EMH_CANONICAL_ROOT 覆盖，测试隔离用）。"""
    return declared_root("EMH_CANONICAL_ROOT", lambda: data_root() / CANONICAL_ROOT_NAME)


def run_dir() -> Path:
    """Runtime 运行目录（PID / token / log；可 env 覆盖，测试隔离用）。"""
    return declared_root("EMH_RUN_DIR", runtime_root)


def readmodel_dir() -> Path:
    """本地 Read Model candidate 目录（Builder 输出，只读消费）。"""
    return declared_root("EMH_READMODEL_DIR", lambda: data_root() / "readmodel" / "generated-v0.1")


def ensure_run_dir() -> Path:
    d = run_dir()
    d.mkdir(parents=True, exist_ok=True)
    return d


def candidates_path() -> Path:
    return run_dir() / CANDIDATES_FILENAME


def token_path() -> Path:
    return run_dir() / TOKEN_FILENAME


def pid_path() -> Path:
    return run_dir() / PID_FILENAME


def log_path() -> Path:
    return run_dir() / LOG_FILENAME
