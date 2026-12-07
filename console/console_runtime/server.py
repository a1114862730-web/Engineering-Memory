"""EMH Console 服务入口（GOAL-EMH-9 §22/§48/§49）。

- 强制 loopback（127.0.0.1）；拒绝 0.0.0.0 / LAN；
- 启动时确保 write token（console/run/write_token，Git 外、不进日志）；
- PID 写 console/run/console.pid（stop 脚本依赖）；
- 日志写 console/run/console.log（token 永不写入日志）；
- 单端口单进程：FastAPI serve 前端 build 产物 + API。
"""
import argparse
from contextlib import nullcontext
import logging
import json
import os
import site
import sys
import time
import traceback
from pathlib import Path


_RUNTIME_SITE_FLAG = "--runtime-site-packages"


def _activate_runtime_site_packages(argv):
    """Load a selected venv before importing Console dependencies.

    A scheduled task uses the base interpreter's genuine GUI-subsystem
    pythonw.exe and supplies the selected venv's site-packages explicitly.
    """
    if _RUNTIME_SITE_FLAG not in argv:
        return
    index = argv.index(_RUNTIME_SITE_FLAG)
    if index + 1 >= len(argv):
        raise SystemExit("--runtime-site-packages requires a path")
    selected = Path(argv[index + 1]).resolve()
    if not selected.is_dir():
        raise SystemExit("--runtime-site-packages must be a directory")
    site.addsitedir(str(selected))


_activate_runtime_site_packages(sys.argv)

# 引导：将包含 runtime/ingestion 包的工作区根加入 sys.path
_WORKSPACE = str(Path(__file__).resolve().parents[2])
if _WORKSPACE not in sys.path:
    sys.path.insert(0, _WORKSPACE)

from .api import create_app
from .paths import (canonical_root, ensure_run_dir, log_path, pid_path,
                    resource_root, run_dir)
from .security import load_or_create_token, loopback_only, read_token, SecurityError
from .same_selection_recovery import admit_entry

DEFAULT_PORT = 8787

_STARTUP_STAGES = frozenset(("CONTROL_READ", "ROLE_ADMISSION", "CREDENTIAL_CHECK",
    "LOGGER", "APP_GRAPH", "PID", "SOCKET", "SERVE"))
_STARTUP_CLASSES = frozenset(("InstallationError", "WindowsInstallationError",
    "WriterAlreadyActiveError", "SecurityError", "OSError", "PermissionError",
    "FileNotFoundError", "RuntimeError", "ValueError"))
_STARTUP_CODES = frozenset(("UPGRADE_ENTRY_TIMEOUT", "UPGRADE_ENTRY_REVOKED",
    "UPGRADE_ENTRY_INSTANCE_CHANGED", "UPGRADE_ENTRY_CONTROL_CHANGED",
    "UPGRADE_RUNTIME_NOT_READY", "CONTROL_LOCK_NOT_REENTRANT",
    "RESTART_ENTRY_TASK_IDENTITY_INVALID", "RESTART_EXISTING_CREDENTIAL_REQUIRED",
    "CONTROL_RECORD_INVALID", "RESTART_POLICY_ABSENT",
    "ROOT_RELOCATION_ENTRY_CONTROLLER_NOT_RETAINED"))
_STARTUP_FILES = frozenset(("console/console_runtime/server.py",
    "console/console_runtime/installation.py", "console/console_runtime/security.py",
    "console/console_runtime/committed_upgrade.py",
    "console/console_runtime/same_selection_recovery.py",
    "console/console_runtime/root_relocation.py",
    "console/console_runtime/windows_installation.py"))


def _qualified_diagnostic_root(record, requested):
    """Optional output locator, only after the full control read succeeded."""
    if not requested or not record or not record.get("current"):
        return None
    from . import installation
    try:
        root = Path(record["current"]["roots"]["runtime_root"]).absolute()
        if installation.windows.path_key(root) != installation.windows.path_key(requested):
            return None
        with installation.windows.path_guard(root):
            info = root.stat()
        return root, info.st_dev, info.st_ino
    except Exception:
        # Disable optional diagnostics; original admission is still mandatory.
        return None


def _record_startup_failure(state, exc):
    """A bounded private diagnostic; never exception text, locals or authority."""
    qualified = state.get("qualified_root")
    if qualified is None:
        return
    from . import installation
    try:
        kind = type(exc).__name__
        reason = getattr(exc, "code", None)
        stage = state.get("stage")
        known = {os.path.normcase(os.path.abspath(Path(_WORKSPACE) / name)): name
                 for name in _STARTUP_FILES}
        frames = []
        # Do not consult linecache or format arbitrary traceback source/messages.
        for index, (frame, line) in enumerate(traceback.walk_tb(exc.__traceback__)):
            if index >= 32:
                break
            name = known.get(os.path.normcase(os.path.abspath(frame.f_code.co_filename)))
            if name is not None and type(line) is int and 0 < line < 10000000:
                frames.append({"file": name, "line": line})
        row = {"status": "FAILED", "pid": os.getpid(),
            "stage": stage if stage in _STARTUP_STAGES else "UNKNOWN",
            "error_class": kind if kind in _STARTUP_CLASSES else "Exception",
            "reason_code": reason if isinstance(reason, str) and reason in _STARTUP_CODES
                           else "WRITER_ALREADY_ACTIVE" if kind == "WriterAlreadyActiveError"
                           else "UNCLASSIFIED", "frames": frames[-6:]}
        raw = (json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n").encode("utf-8")
        if len(raw) > 2048:
            return
        root, device, inode = qualified
        with installation.windows.path_guard(root):
            info = root.stat()
            if (info.st_dev, info.st_ino) != (device, inode):
                return
            installation.windows.publish_lifecycle_metadata(
                root / "console-startup-failure.json", raw, deadline=time.monotonic() + 1)
    except Exception:
        # No retry or success inference: preserve the original startup failure.
        return


def _runtime_log_handlers():
    """Use the file logger under pythonw; add a console only when available."""
    handlers = [logging.FileHandler(log_path(), encoding="utf-8")]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    return handlers


def _main(argv, diagnostic):
    parser = argparse.ArgumentParser(prog="emh-console",
                                     description="EMH Console V1 (loopback)")
    parser.add_argument("--host", default="127.0.0.1", help="loopback only")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--canonical-root", default=None)
    parser.add_argument("--run-dir", default=None)
    parser.add_argument("--readmodel-dir", default=None)
    parser.add_argument("--installation-control-root", default=None)
    parser.add_argument("--static-dir", default=None)
    parser.add_argument(_RUNTIME_SITE_FLAG, default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument("--no-static", action="store_true",
                        help="不 serve 前端产物（纯 API 模式）")
    args = parser.parse_args(argv)

    if os.environ.get("EMH_EXPLICIT_PRODUCER_ROOTS") == "1":
        from .paths import validate_producer_environment
        validate_producer_environment()
    from . import installation, root_relocation
    selected_root = args.installation_control_root
    if selected_root is None:
        selected_root = os.environ.get("EMH_CONTROL_ROOT")
    if selected_root == "":
        raise installation.InstallationError("CONTROL_ROOT_INVALID")
    selected_manager = installation.Installation(selected_root, scheduler=object()) if selected_root is not None else None
    if selected_manager is not None:
        if not selected_manager.root.is_dir():
            raise installation.InstallationError("CONTROL_ROOT_INVALID")
        diagnostic["stage"] = "CONTROL_READ"
        selected_record = installation.require_no_migration_intent(selected_manager.read())
        if not selected_record or not selected_record.get("current"):
            raise installation.InstallationError("RESTART_ENTRY_CONTEXT_MISSING")
        diagnostic["qualified_root"] = _qualified_diagnostic_root(selected_record, args.run_dir)
        installation.windows.ensure_cache_context(control_root=selected_manager.root)

    loopback_only(args.host)
    if not (1 <= args.port <= 65535):
        parser.error("port 必须在 [1, 65535]")

    diagnostic["stage"] = "ROLE_ADMISSION"
    permit = admit_entry("console", control_root=selected_root,
        run_root=args.run_dir, canonical_root=args.canonical_root)
    if permit is not None:
        selected_manager = getattr(permit, "manager", selected_manager)

    # Runtime path overrides must be active before creating the credential,
    # logger or PID.  Otherwise --run-dir can silently write to console/run.
    if args.run_dir:
        os.environ["EMH_RUN_DIR"] = args.run_dir
    if args.canonical_root:
        os.environ["EMH_CANONICAL_ROOT"] = args.canonical_root
    if args.readmodel_dir:
        os.environ["EMH_READMODEL_DIR"] = args.readmodel_dir

    diagnostic["stage"] = "CREDENTIAL_CHECK"
    with permit.guarded() if permit else nullcontext():
        if permit and not permit.initial:
            if read_token() is None:
                raise SecurityError("RESTART_EXISTING_CREDENTIAL_REQUIRED")
        else:
            ensure_run_dir()
            load_or_create_token()

    diagnostic["stage"] = "LOGGER"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=_runtime_log_handlers())
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    static_dir = None if args.no_static else (
        args.static_dir or str(resource_root() / "console" / "ui" / "dist"))
    # Build only the in-memory route graph outside the short control lease.
    # PID publication and socket binding each revalidate under their own lease.
    diagnostic["stage"] = "APP_GRAPH"
    app = create_app(static_dir=static_dir)
    if selected_manager is not None:
        root_relocation.guard_write_routes(app, selected_manager)
    diagnostic["stage"] = "PID"
    with permit.guarded() if permit else nullcontext():
        pid_path().write_text(str(os.getpid()), encoding="ascii")
    logging.getLogger("emh.console").info(
        "EMH Console 启动: http://%s:%d (pid=%d)",
        args.host, args.port, os.getpid())
    logging.getLogger("emh.console").info(
        "canonical_root=%s run_dir=%s", args.canonical_root or canonical_root(),
        run_dir())

    import uvicorn
    if permit:
        # Bind while the short control lease still validates operation/epoch.
        # Serving never retains that lock or waits for its own final generation.
        diagnostic["stage"] = "SOCKET"
        with permit.guarded():
            config = uvicorn.Config(app, host=args.host, port=args.port,
                log_config=None, log_level="warning", access_log=False)
            sock = config.bind_socket()
        try:
            diagnostic["stage"] = "SERVE"
            uvicorn.Server(config).run(sockets=[sock])
        finally:
            sock.close()
        return
    # A genuine pythonw.exe has no stdout/stderr handles.  Keep Uvicorn on the
    # file logger above instead of installing its default console handlers.
    diagnostic["stage"] = "SERVE"
    uvicorn.run(app, host=args.host, port=args.port, log_config=None,
                log_level="warning", access_log=False)


def main(argv=None):
    state = {"stage": "CONTROL_READ", "qualified_root": None}
    try:
        return _main(argv, state)
    except Exception as exc:
        try:
            _record_startup_failure(state, exc)
        except Exception:
            pass  # Optional diagnostics can never replace this original error.
        raise


if __name__ == "__main__":
    main()
