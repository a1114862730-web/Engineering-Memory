"""Private-runtime launcher; deployed as app/launcher.py with a closed _pth."""
import os
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parent.parent
    runtime = root / "runtime"
    if Path(sys.executable).parent != runtime or not sys.flags.isolated:
        raise RuntimeError("PRIVATE_ISOLATED_INTERPRETER_REQUIRED")
    for entry in sys.path:
        if not Path(entry).resolve().is_relative_to(root):
            raise RuntimeError("IMPORT_PATH_OUTSIDE_DEPLOYMENT")
    os.environ["TEMP"] = os.environ["TMP"] = str(root / "state/tmp")
    os.environ["PATH"] = str(runtime) + os.pathsep + str(Path(os.environ["SystemRoot"]) / "System32")
    sys.dont_write_bytecode = True
    from console_runtime.windows_installation import ensure_cache_context
    ensure_cache_context(deployment_root=root)
    from console_runtime import legacy_tunnel_transport
    return legacy_tunnel_transport.main()


if __name__ == "__main__":
    raise SystemExit(main())
