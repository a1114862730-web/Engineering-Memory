"""EMH source/release 路径解析的单一事实源。

布局（与 canonical-main 物理隔离）：
  <workspace>/canonical-main/        Canonical Journal Root（只读消费 + 批准后写入）
  <workspace>/console/                Console 本体（本包 + API + UI）
  <workspace>/console/run/            Runtime 目录：PID / write token / temp log /
                                      cache / frontend generated temp（非 canonical）
  <workspace>/console/run/candidates.jsonl   Candidate Operational Store
  <workspace>/readmodel/generated-v0.1/      Read Model（现有 Builder 输出，只读）
"""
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


def console_root() -> Path:
    """console/ 根（本文件 parents[1] = console/）。"""
    return DEFAULT_WORKSPACE


def workspace_root() -> Path:
    """工程工作区根（console/ 的父目录）。"""
    return console_root().parent


def install_root() -> Path:
    """Immutable distribution carrier; source mode defaults to the checkout."""
    override = os.environ.get(INSTALL_ROOT_ENV)
    return Path(override) if override else workspace_root()


def resource_root() -> Path:
    """Immutable schemas/static assets; release mode may separate this root."""
    override = os.environ.get(RESOURCE_ROOT_ENV)
    return Path(override) if override else install_root()


def data_root() -> Path:
    """Persistent product data parent; no directory is created by resolution."""
    override = os.environ.get(DATA_ROOT_ENV)
    return Path(override) if override else workspace_root()


def runtime_root() -> Path:
    """Ephemeral PID/log/lock root; preserves the source-mode legacy default."""
    override = os.environ.get(RUNTIME_ROOT_ENV)
    return Path(override) if override else console_root() / RUN_DIR_NAME


def config_root() -> Path:
    """Product-owned configuration root; explicit in release layouts."""
    override = os.environ.get(CONFIG_ROOT_ENV)
    return Path(override) if override else data_root()


def canonical_root() -> Path:
    """Canonical Journal root（可由 env EMH_CANONICAL_ROOT 覆盖，测试隔离用）。"""
    override = os.environ.get("EMH_CANONICAL_ROOT")
    return Path(override) if override else data_root() / CANONICAL_ROOT_NAME


def run_dir() -> Path:
    """Runtime 运行目录（PID / token / log；可 env 覆盖，测试隔离用）。"""
    override = os.environ.get("EMH_RUN_DIR")
    return Path(override) if override else runtime_root()


def readmodel_dir() -> Path:
    """本地 Read Model candidate 目录（Builder 输出，只读消费）。"""
    override = os.environ.get("EMH_READMODEL_DIR")
    return Path(override) if override else data_root() / "readmodel" / "generated-v0.1"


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
