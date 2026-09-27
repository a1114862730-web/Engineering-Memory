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
import os
import site
import sys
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


def _runtime_log_handlers():
    """Use the file logger under pythonw; add a console only when available."""
    handlers = [logging.FileHandler(log_path(), encoding="utf-8")]
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    return handlers


def main(argv=None):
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

    loopback_only(args.host)
    if not (1 <= args.port <= 65535):
        parser.error("port 必须在 [1, 65535]")

    permit = admit_entry("console", control_root=args.installation_control_root,
        run_root=args.run_dir, canonical_root=args.canonical_root)

    # Runtime path overrides must be active before creating the credential,
    # logger or PID.  Otherwise --run-dir can silently write to console/run.
    if args.run_dir:
        os.environ["EMH_RUN_DIR"] = args.run_dir
    if args.canonical_root:
        os.environ["EMH_CANONICAL_ROOT"] = args.canonical_root
    if args.readmodel_dir:
        os.environ["EMH_READMODEL_DIR"] = args.readmodel_dir

    with permit.guarded() if permit else nullcontext():
        if permit and not permit.initial:
            if read_token() is None:
                raise SecurityError("RESTART_EXISTING_CREDENTIAL_REQUIRED")
        else:
            ensure_run_dir()
            load_or_create_token()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=_runtime_log_handlers())
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

    static_dir = None if args.no_static else (
        args.static_dir or str(resource_root() / "console" / "ui" / "dist"))
    with permit.guarded() if permit else nullcontext():
        app = create_app(static_dir=static_dir)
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
        with permit.guarded():
            config = uvicorn.Config(app, host=args.host, port=args.port,
                log_config=None, log_level="warning", access_log=False)
            sock = config.bind_socket()
        try:
            uvicorn.Server(config).run(sockets=[sock])
        finally:
            sock.close()
        return
    # A genuine pythonw.exe has no stdout/stderr handles.  Keep Uvicorn on the
    # file logger above instead of installing its default console handlers.
    uvicorn.run(app, host=args.host, port=args.port, log_config=None,
                log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
