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
    # pywin32 supports custom COM cache locations. Reset registry-discovered
    # extension paths before importing clients; all client code stays private.
    import win32com
    packages = runtime / "packages"
    win32com.__path__ = [str(packages / "win32com"), str(packages / "win32comext")]
    win32com.__gen_path__ = str(root / "state/com-cache")
    win32com.gen_py.__path__ = [win32com.__gen_path__]
    from console_runtime import legacy_tunnel_transport
    return legacy_tunnel_transport.main()


if __name__ == "__main__":
    raise SystemExit(main())
