"""Installation-time and launch-time verification of an externally anchored artifact.

The external archive digest is an Owner/Controller input, never learned from a
descriptor inside the artifact. Materialized manifests carry file closure, not
authority to approve themselves. No dependency installation or business data IO.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
import atexit
import copy
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import threading
import uuid
import zipfile

_verification_scope = ContextVar("emh_artifact_verification_scope", default=None)

# Windows NTFS recursive kernel change-notification cache for large immutable
# materialized runtime artifacts (>= 500 members). All handle probes and
# invalidations hold _dir_watcher_lock so a handle can never be probed after
# another thread closes or replaces it.
_DIR_WATCHER_MIN_FILES = 500
_DIR_WATCHER_MAX = 4
_dir_watcher_lock = threading.RLock()
_dir_watchers = {}  # (norm_root, manifest_sha256) -> dict
# Windows cancels a notification when its issuing thread exits. Only the
# native registration runs on this lazy, process-lifetime worker. Validation
# and ownership of the returned handle stay with the existing callers.
_watch_issuer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="emh-watch")
_extra_watcher_releasers = []
_FILE_NOTIFY_ALL = 0x00000001 | 0x00000002 | 0x00000004 | 0x00000008 | 0x00000010 | 0x00000100
_WAIT_TIMEOUT = 0x00000102
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_k32 = None


def _kernel32():
    global _k32
    if _k32 is None and os.name == "nt":
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.FindFirstChangeNotificationW.argtypes = [wt.LPCWSTR, wt.BOOL, wt.DWORD]
        k.FindFirstChangeNotificationW.restype = wt.HANDLE
        k.FindCloseChangeNotification.argtypes = [wt.HANDLE]
        k.FindCloseChangeNotification.restype = wt.BOOL
        k.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        k.WaitForSingleObject.restype = wt.DWORD
        _k32 = k
    return _k32


def _watch_directory(root):
    kernel = _kernel32()
    if kernel is None:
        return None
    try:
        handle = _watch_issuer.submit(
            kernel.FindFirstChangeNotificationW, str(root), True, _FILE_NOTIFY_ALL
        ).result()
    except (OSError, RuntimeError):
        return None  # No reusable proof. The caller still scans the directory.
    return handle if handle and handle != _INVALID_HANDLE_VALUE else None


def _close_watcher_handle(h):
    k = _kernel32()
    if k is not None and h and h != _INVALID_HANDLE_VALUE:
        try:
            k.FindCloseChangeNotification(h)
        except Exception:
            pass


def release_directory_watchers(root=None):
    """Release NTFS directory change handles (e.g., before cleanup/uninstall)."""
    norm = os.path.normcase(os.path.abspath(root)) if root is not None else None
    with _dir_watcher_lock:
        for key in list(_dir_watchers):
            if norm is None or key[0] == norm or key[0].startswith(norm + os.sep):
                entry = _dir_watchers.pop(key, None)
                if entry is not None:
                    _close_watcher_handle(entry.get("handle"))
    for releaser in list(_extra_watcher_releasers):
        try:
            releaser(norm)
        except Exception:
            pass
    import sys as _sys
    cp_mod = _sys.modules.get("runtime.checkpoint")
    if cp_mod is not None and hasattr(cp_mod, "release_checkpoint_watchers"):
        try:
            cp_mod.release_checkpoint_watchers()
        except Exception:
            pass


atexit.register(release_directory_watchers)


def _live_stat_key(path):
    try:
        info = Path(path).lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _directory_scope():
    from threading import get_ident
    import asyncio

    private = {}
    def actor():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        return get_ident(), task

    @contextmanager
    def scope():
        frame = _verification_scope.get()
        state = private.get(frame) if type(frame) is object else None
        if state is not None and state[0] == actor():
            yield
            return
        frame = object()
        private[frame] = (actor(), {})
        token = _verification_scope.set(frame)
        try:
            yield
        finally:
            private.pop(frame, None)
            _verification_scope.reset(token)

    def bind(function):
        namespace = object()
        def verified(root, *, manifest_sha256, require_application_identity=False):
            frame = _verification_scope.get()
            state = private.get(frame) if type(frame) is object else None
            cache = None
            if state is not None and state[0] == actor():
                cache = state[1].setdefault(namespace, {"directories": {}, "bytes": 0})
            return function(root, manifest_sha256=manifest_sha256,
                require_application_identity=require_application_identity, _verified_files=cache)
        verified.__name__ = function.__name__
        verified.__qualname__ = function.__qualname__
        verified.__doc__ = function.__doc__
        return verified
    return scope, bind


verification_scope, _bind_directory_verifier = _directory_scope()


class ArtifactVerificationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def digest_bytes(value):
    return hashlib.sha256(value).hexdigest()


def digest_file(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


_digest_file_impl = digest_file


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


_RESERVED_DEVICE_NAMES = frozenset(
    ("CON", "PRN", "AUX", "NUL", *("COM%d" % n for n in range(1, 10)),
     *("LPT%d" % n for n in range(1, 10))))


def member_name(name):
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or PurePosixPath(name).is_absolute()
            or any(part in ("", ".", "..") or part.endswith((" ", "."))
                   or part.split(".")[0].upper() in _RESERVED_DEVICE_NAMES
                   for part in name.split("/"))):
        raise ArtifactVerificationError("ARTIFACT_PATH_REJECTED")
    return name


APPLICATION_IDENTITY_VERSION = "EMH_APPLICATION_SUBTREE_IDENTITY_V1"


def application_identity(records):
    """Hash a logical application set, independent of host metadata/enumeration.

    Domain-separated JSON: {identity_version, files:[{path,size,sha256}]}.
    Exact path sort; ensure_ascii=True, sorted keys, compact separators, final
    LF; UTF-8. Neither modes, absolute paths nor the identity itself are covered.
    """
    if not isinstance(records, list) or not records:
        raise ArtifactVerificationError("APPLICATION_MEMBERS_REQUIRED")
    seen = set()
    for row in records:
        if not isinstance(row, dict) or set(row) != {"path", "size", "sha256"}:
            raise ArtifactVerificationError("APPLICATION_MEMBER_INVALID")
        name = member_name(row["path"])
        if (name != PurePosixPath(name).as_posix() or name == "runtime-manifest.json"
                or any(ord(c) < 32 or c in '<>"|?*' for c in name)
                or name.casefold() in seen
                or type(row["size"]) is not int or row["size"] < 0
                or not valid_digest(row["sha256"])):
            raise ArtifactVerificationError("APPLICATION_MEMBER_INVALID")
        seen.add(name.casefold())
    document = {"identity_version": APPLICATION_IDENTITY_VERSION,
                "files": sorted(records, key=lambda row: row["path"])}
    raw = (json.dumps(document, ensure_ascii=True, sort_keys=True,
                      separators=(",", ":")) + "\n").encode("utf-8")
    return {"identity_version": APPLICATION_IDENTITY_VERSION,
            "file_count": len(records), "subtree_sha256": digest_bytes(raw)}


def validate_application_identity(value):
    if (not isinstance(value, dict) or set(value) != {
            "identity_version", "file_count", "subtree_sha256"}
            or value["identity_version"] != APPLICATION_IDENTITY_VERSION
            or type(value["file_count"]) is not int or value["file_count"] < 1
            or not valid_digest(value["subtree_sha256"])):
        raise ArtifactVerificationError("APPLICATION_IDENTITY_INVALID")


def _application_declaration(manifest, *, required=False):
    identity_present = "application_identity" in manifest
    paths_present = "application_paths" in manifest
    if not identity_present and not paths_present:
        if required:
            raise ArtifactVerificationError("APPLICATION_IDENTITY_REQUIRED")
        return None  # Only wholly absent historical extensions are legacy.
    if not identity_present or not paths_present:
        raise ArtifactVerificationError("APPLICATION_IDENTITY_INCOMPLETE")
    claim = manifest["application_identity"]
    validate_application_identity(claim)
    paths, files = manifest["application_paths"], manifest.get("files")
    if not isinstance(paths, list) or not paths or not isinstance(files, list):
        raise ArtifactVerificationError("APPLICATION_MEMBERS_REQUIRED")
    by_name = {}
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or item["path"] in by_name:
            raise ArtifactVerificationError("APPLICATION_FILE_MAPPING_INVALID")
        by_name[item["path"]] = item
    records = []
    for name in paths:
        member_name(name)
        if name not in by_name:
            raise ArtifactVerificationError("APPLICATION_MEMBER_MISSING")
        item = by_name[name]
        records.append({"path": name, "size": item.get("size"), "sha256": item.get("sha256")})
    if application_identity(records) != claim:
        raise ArtifactVerificationError("APPLICATION_IDENTITY_MISMATCH")
    return records


def verify_application_identity(manifest, read_member, *, required=False):
    """Recompute from bytes, never from agreement between two declarations."""
    records = _application_declaration(manifest, required=required)
    if records is None:
        return {"status": "LEGACY_APPLICATION_IDENTITY_NOT_PRESENT"}
    actual = []
    for declared in records:
        raw = read_member(declared["path"])
        row = {"path": declared["path"], "size": len(raw), "sha256": digest_bytes(raw)}
        if row != declared:
            raise ArtifactVerificationError("APPLICATION_MEMBER_CHANGED")
        actual.append(row)
    computed = application_identity(actual)
    if computed != manifest["application_identity"]:
        raise ArtifactVerificationError("APPLICATION_IDENTITY_MISMATCH")
    return {"status": "VERIFIED", **computed}


def verify_generation_contract(manifest, read_member, *, require_v2=False):
    """Recompute the application bytes and bind them to the generation contract."""
    from . import generation_convergence as generations
    contract = manifest.get("production_generation_contract") \
        if isinstance(manifest, dict) else None
    try:
        generations.validate_artifact_contract(contract)
    except generations.GenerationConvergenceError as exc:
        raise ArtifactVerificationError(exc.code) from exc
    if require_v2 and contract["contract_version"] != generations.ARTIFACT_CONTRACT_VERSION:
        raise ArtifactVerificationError("GENERATION_V2_CONTRACT_REQUIRED")
    identity = verify_application_identity(manifest, read_member, required=True)
    identity_value = {
        "identity_version": identity["identity_version"],
        "file_count": identity["file_count"],
        "subtree_sha256": identity["subtree_sha256"],
    }
    if (manifest.get("source") != contract["source"]
            or generations.contract_sha256(identity_value)
            != contract["application_identity_sha256"]):
        raise ArtifactVerificationError("GENERATION_MANIFEST_BINDING_MISMATCH")
    return contract


def _decode_manifest(raw):
    try:
        return json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ArtifactVerificationError("MANIFEST_CORRUPT") from exc


def _manifest_files(manifest):
    if (not isinstance(manifest, dict) or manifest.get("runtime_manifest_version")
            != "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1"):
        raise ArtifactVerificationError("UNSUPPORTED_ARTIFACT_FORMAT")
    files = manifest.get("files")
    if not isinstance(files, list) or not files or len(files) > 100000:
        raise ArtifactVerificationError("ARTIFACT_CLOSURE_INVALID")
    result = {}
    folded = set()
    for item in files:
        if not isinstance(item, dict):
            raise ArtifactVerificationError("ARTIFACT_CLOSURE_INVALID")
        name = member_name(item.get("path"))
        if (name.casefold() in folded or name == "runtime-manifest.json"
                or not valid_digest(item.get("sha256"))
                or not isinstance(item.get("size"), int) or item["size"] < 0):
            raise ArtifactVerificationError("ARTIFACT_CLOSURE_INVALID")
        folded.add(name.casefold())
        result[name] = item
    for required in ("python.exe", "pythonw.exe", "console/emh.py",
                     "console/console_runtime/gateway_lifecycle.py"):
        if required not in result:
            raise ArtifactVerificationError("ARTIFACT_CLOSURE_INCOMPLETE")
    _application_declaration(manifest)
    return result


@lru_cache(maxsize=8)
def _large_manifest_paths(raw):
    # Only immutable manifest bytes and validated names survive this call.
    return tuple(_manifest_files(_decode_manifest(raw)))


def parse_manifest(raw, expected_digest):
    if not valid_digest(expected_digest) or digest_bytes(raw) != expected_digest:
        raise ArtifactVerificationError("EXTERNAL_MANIFEST_DIGEST_MISMATCH")
    if type(raw) is bytes and 16 * 1024 <= len(raw) <= 1024 * 1024:
        paths = _large_manifest_paths(raw)
        manifest = _decode_manifest(raw)
        return manifest, dict(zip(paths, manifest["files"], strict=True))
    manifest = _decode_manifest(raw)
    return manifest, _manifest_files(manifest)


@_bind_directory_verifier
def verify_directory(root, *, manifest_sha256, require_application_identity=False, _verified_files):
    """Verify the live file set, ACLs and bytes at every observation boundary."""
    from . import windows_installation as windows
    root = Path(root)
    norm_root = os.path.normcase(os.path.abspath(root))
    key = (norm_root, manifest_sha256)
    unpatched_win = (
        os.name == "nt"
        and windows.assert_regular is getattr(windows, "_assert_regular_impl", None)
        and windows.assert_acl is getattr(windows, "_assert_acl_impl", None)
        and digest_file is _digest_file_impl
    )
    # 1. Lock-protected kernel-monitored fast path for real materialized artifacts (>= 500 files).
    #    WaitForSingleObject runs strictly under _dir_watcher_lock so a handle can never be
    #    probed while another thread closes or replaces it.
    if unpatched_win:
        k = _kernel32()
        if k is not None:
            hit_entry = None
            with _dir_watcher_lock:
                w_entry = _dir_watchers.get(key)
                if w_entry is not None:
                    try:
                        signaled = k.WaitForSingleObject(w_entry["handle"], 0)
                    except Exception:
                        signaled = -1
                    if signaled == _WAIT_TIMEOUT:
                        hit_entry = w_entry
                    else:
                        if _dir_watchers.get(key) is w_entry:
                            _dir_watchers.pop(key, None)
                            _close_watcher_handle(w_entry.get("handle"))
            if hit_entry is not None:
                try:
                    rstat = root.lstat()
                    rid = (rstat.st_dev, rstat.st_ino)
                    raw_m = (root / "runtime-manifest.json").read_bytes()
                except OSError:
                    rid = None
                    raw_m = None
                if (rid == hit_entry["root_id"] and raw_m == hit_entry["raw"]
                        and (not require_application_identity or hit_entry["app_verified"])):
                    windows.assert_regular(root)
                    windows.assert_acl(root)
                    # Re-check watcher under lock after live ancestor & manifest checks.
                    still_clean = False
                    with _dir_watcher_lock:
                        if _dir_watchers.get(key) is hit_entry:
                            try:
                                still_clean = k.WaitForSingleObject(hit_entry["handle"], 0) == _WAIT_TIMEOUT
                            except Exception:
                                still_clean = False
                            if not still_clean:
                                _dir_watchers.pop(key, None)
                                _close_watcher_handle(hit_entry.get("handle"))
                    if still_clean:
                        return json.loads(raw_m)
                else:
                    with _dir_watcher_lock:
                        if _dir_watchers.get(key) is hit_entry:
                            _dir_watchers.pop(key, None)
                            _close_watcher_handle(hit_entry.get("handle"))
    # 2. Arm a fresh kernel watcher BEFORE scanning so any concurrent change signals it.
    new_watcher_handle = None
    root_id_before = None
    if unpatched_win:
        k = _kernel32()
        if k is not None:
            try:
                rstat = root.lstat()
                if not (getattr(rstat, "st_file_attributes", 0) & 0x400):
                    root_id_before = (rstat.st_dev, rstat.st_ino)
                    new_watcher_handle = _watch_directory(root)
            except OSError:
                new_watcher_handle = None
    try:
        raw_manifest = (root / "runtime-manifest.json").read_bytes()
        cache = _verified_files
        prior = cache["directories"].get(key) if cache is not None else None
        if prior is not None and raw_manifest == prior["raw"]:
            manifest, files = prior["manifest"], prior["files"]
        else:
            manifest, files = parse_manifest(raw_manifest, manifest_sha256)
            prior = None
        reusable = {} if prior is None else prior["members"]
        actual = set()
        file_sizes = {}
        acl_scope = windows.acl_sweep_scope() if (unpatched_win and hasattr(windows, "acl_sweep_scope")) else _null_ctx()
        with acl_scope:
            if windows.assert_regular is getattr(windows, "_assert_regular_impl", None):
                # Verify the full ancestor chain of `root` once (caller holds path_guard),
                # then check every descendant's reparse attribute via single-pass scandir.
                windows.assert_regular(root)
                stack = [(root, "")]
                while stack:
                    current_dir, rel_prefix = stack.pop()
                    with os.scandir(current_dir) as entries:
                        for entry in entries:
                            info = entry.stat(follow_symlinks=False)
                            if getattr(info, "st_file_attributes", 0) & 0x400:
                                raise windows.WindowsInstallationError("REPARSE_POINT_REJECTED")
                            entry_path = Path(entry.path)
                            windows.assert_acl(entry_path)
                            rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((entry_path, rel))
                            elif entry.is_file(follow_symlinks=False):
                                actual.add(rel)
                                file_sizes[rel] = info.st_size
            else:
                for path in root.rglob("*"):
                    windows.assert_regular(path)
                    windows.assert_acl(path)
                    if path.is_file():
                        actual.add(path.relative_to(root).as_posix())
        if actual != set(files) | {"runtime-manifest.json"}:
            raise ArtifactVerificationError("ARTIFACT_CLOSURE_MISMATCH")
        retain = (cache is not None and prior is None and len(cache["directories"]) < 8)
        members = {}
        used = 0
        single_read_ok = digest_file is _digest_file_impl
        for name, item in files.items():
            path = root / name
            size = file_sizes.get(name)
            if size is None:
                size = path.stat().st_size
            if size != item["size"]:
                raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
            if name in reusable:
                # These are previously authenticated, exact immutable bytes. Read
                # the member again even when directory/manifest timestamps match.
                with path.open("rb") as stream:
                    observed = stream.read(size + 1)
                if observed != reusable[name]:
                    raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
                continue
            if retain and single_read_ok and size <= 65536 and used + size + cache["bytes"] <= 8 * 1024 * 1024:
                with path.open("rb") as stream:
                    raw = stream.read(size + 1)
                if len(raw) != size or digest_bytes(raw) != item["sha256"]:
                    raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
                members[name] = raw
                used += size
                continue
            if digest_file(path) != item["sha256"]:
                raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
            if retain and size <= 65536 and used + size + cache["bytes"] <= 8 * 1024 * 1024:
                with path.open("rb") as stream:
                    raw = stream.read(size + 1)
                if len(raw) != size or digest_bytes(raw) != item["sha256"]:
                    raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
                members[name] = raw
                used += size
        if prior is None or require_application_identity and not prior["app_verified"]:
            verify_application_identity(manifest, lambda name: (root / name).read_bytes(),
                                        required=require_application_identity)
        if retain:
            cache["directories"][key] = dict(raw=raw_manifest, manifest=manifest, files=files,
                members=members, app_verified=bool(require_application_identity))
            cache["bytes"] += used
        elif prior is not None and require_application_identity:
            prior["app_verified"] = True
        if (new_watcher_handle is not None and len(files) >= _DIR_WATCHER_MIN_FILES
                and root_id_before is not None):
            k = _kernel32()
            if k is not None:
                with _dir_watcher_lock:
                    if k.WaitForSingleObject(new_watcher_handle, 0) == _WAIT_TIMEOUT:
                        prev_e = _dir_watchers.get(key)
                        keep_stronger = False
                        if (not require_application_identity and prev_e is not None
                                and prev_e.get("app_verified")
                                and prev_e.get("root_id") == root_id_before
                                and prev_e.get("raw") == raw_manifest):
                            try:
                                keep_stronger = k.WaitForSingleObject(prev_e["handle"], 0) == _WAIT_TIMEOUT
                            except Exception:
                                keep_stronger = False
                        if not keep_stronger:
                            if key not in _dir_watchers and len(_dir_watchers) >= _DIR_WATCHER_MAX:
                                old_k = next(iter(_dir_watchers))
                                old_e = _dir_watchers.pop(old_k, None)
                                if old_e is not None:
                                    _close_watcher_handle(old_e.get("handle"))
                            prev_e = _dir_watchers.pop(key, None)
                            if prev_e is not None:
                                _close_watcher_handle(prev_e.get("handle"))
                            _dir_watchers[key] = {
                                "handle": new_watcher_handle,
                                "root_id": root_id_before,
                                "raw": raw_manifest,
                                "app_verified": bool(require_application_identity),
                            }
                            new_watcher_handle = None
        return copy.deepcopy(manifest) if cache is not None else manifest
    finally:
        if new_watcher_handle is not None:
            _close_watcher_handle(new_watcher_handle)


@contextmanager
def _null_ctx():
    yield


def _member_bytes(archive, info, files, manifest_sha256):
    raw = archive.read(info)
    if info.filename == "runtime-manifest.json":
        parse_manifest(raw, manifest_sha256)
    else:
        item = files[info.filename]
        if len(raw) != item["size"] or digest_bytes(raw) != item["sha256"]:
            raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
    return raw


@contextmanager
def verified_archive(archive_path, *, archive_sha256, manifest_sha256,
                     require_application_identity=False):
    """Read-only trust/closure verification; keep the verified input handle open.

    No target code, extraction, directory, lock, cache or descriptor write.
    Materialization rechecks member bytes on this same handle before writing.
    """
    if not valid_digest(archive_sha256) or not valid_digest(manifest_sha256):
        raise ArtifactVerificationError("EXTERNAL_DIGEST_ANCHOR_REQUIRED")
    with open(archive_path, "rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != archive_sha256:
            raise ArtifactVerificationError("EXTERNAL_ARCHIVE_DIGEST_MISMATCH")
        source.seek(0)
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            names = [member_name(info.filename) for info in entries]
            if (len(names) != len({name.casefold() for name in names})
                    or sum(info.file_size for info in entries) > 2 * 1024**3
                    or any(info.is_dir() or stat.S_ISLNK(info.external_attr >> 16)
                           or info.flag_bits & 1 for info in entries)):
                raise ArtifactVerificationError("UNSAFE_ARTIFACT_ARCHIVE")
            manifest, files = parse_manifest(archive.read("runtime-manifest.json"), manifest_sha256)
            if set(names) != set(files) | {"runtime-manifest.json"}:
                raise ArtifactVerificationError("ARTIFACT_CLOSURE_MISMATCH")
            for info in entries:
                _member_bytes(archive, info, files, manifest_sha256)
            verify_application_identity(manifest, archive.read, required=require_application_identity)
            yield archive, manifest, files


def verify_archive(archive_path, *, archive_sha256, manifest_sha256,
                   require_application_identity=False):
    with verified_archive(archive_path, archive_sha256=archive_sha256,
                          manifest_sha256=manifest_sha256,
                          require_application_identity=require_application_identity) as (_, manifest, _files):
        return manifest


def materialize(archive_path, *, archive_sha256, manifest_sha256, destination_parent,
                require_application_identity=False):
    """A fresh protected directory is the only write target; never repair/overwrite.

    Failure retains a uniquely named unselected staging directory for diagnosis.
    It cannot become current and is not an automatic recovery/rollback carrier.
    """
    from . import windows_installation as windows
    if not valid_digest(archive_sha256) or not valid_digest(manifest_sha256):
        raise ArtifactVerificationError("EXTERNAL_DIGEST_ANCHOR_REQUIRED")
    parent = Path(destination_parent)
    with verified_archive(archive_path, archive_sha256=archive_sha256,
                          manifest_sha256=manifest_sha256,
                          require_application_identity=require_application_identity) as (archive, _manifest, files), windows.path_guard(parent):
        target = parent / archive_sha256
        if target.exists():
            with windows.path_guard(target):
                verify_directory(target, manifest_sha256=manifest_sha256,
                                 require_application_identity=require_application_identity)
            return target
        stage = parent / ("staging-" + uuid.uuid4().hex)
        windows.protect_new_directory(stage)
        for info in archive.infolist():
            raw = _member_bytes(archive, info, files, manifest_sha256)
            output = stage / info.filename
            output.parent.mkdir(parents=True, exist_ok=True)
            with output.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
        with windows.path_guard(stage):
            verify_directory(stage, manifest_sha256=manifest_sha256,
                             require_application_identity=require_application_identity)
        os.rename(stage, target)
        with windows.path_guard(target):
            verify_directory(target, manifest_sha256=manifest_sha256,
                             require_application_identity=require_application_identity)
        return target
