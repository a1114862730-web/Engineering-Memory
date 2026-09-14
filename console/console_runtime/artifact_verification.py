"""Installation-time and launch-time verification of an externally anchored artifact.

The external archive digest is an Owner/Controller input, never learned from a
descriptor inside the artifact. Materialized manifests carry file closure, not
authority to approve themselves. No dependency installation or business data IO.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import uuid
import zipfile


class ArtifactVerificationError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def digest_bytes(value):
    return hashlib.sha256(value).hexdigest()


def digest_file(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def member_name(name):
    if (not isinstance(name, str) or not name or "\\" in name or ":" in name
            or PurePosixPath(name).is_absolute()
            or any(part in ("", ".", "..") or part.endswith((" ", "."))
                   or part.split(".")[0].upper() in
                   {"CON", "PRN", "AUX", "NUL", *('COM%d' % n for n in range(1, 10)),
                    *('LPT%d' % n for n in range(1, 10))}
                   for part in name.split("/"))):
        raise ArtifactVerificationError("ARTIFACT_PATH_REJECTED")
    return name


def parse_manifest(raw, expected_digest):
    if not valid_digest(expected_digest) or digest_bytes(raw) != expected_digest:
        raise ArtifactVerificationError("EXTERNAL_MANIFEST_DIGEST_MISMATCH")
    try:
        manifest = json.loads(raw)
    except (ValueError, UnicodeError) as exc:
        raise ArtifactVerificationError("MANIFEST_CORRUPT") from exc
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
    return manifest, result


def verify_directory(root, *, manifest_sha256):
    """Caller holds path_guard throughout verification and launch/selection."""
    from . import windows_installation as windows
    root = Path(root)
    manifest, files = parse_manifest((root / "runtime-manifest.json").read_bytes(), manifest_sha256)
    actual = set()
    for path in root.rglob("*"):
        windows.assert_regular(path)
        windows.assert_acl(path)
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if actual != set(files) | {"runtime-manifest.json"}:
        raise ArtifactVerificationError("ARTIFACT_CLOSURE_MISMATCH")
    for name, item in files.items():
        path = root / name
        if path.stat().st_size != item["size"] or digest_file(path) != item["sha256"]:
            raise ArtifactVerificationError("ARTIFACT_MEMBER_CHANGED")
    return manifest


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
def verified_archive(archive_path, *, archive_sha256, manifest_sha256):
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
            yield archive, manifest, files


def verify_archive(archive_path, *, archive_sha256, manifest_sha256):
    with verified_archive(archive_path, archive_sha256=archive_sha256,
                          manifest_sha256=manifest_sha256) as (_, manifest, _files):
        return manifest


def materialize(archive_path, *, archive_sha256, manifest_sha256, destination_parent):
    """A fresh protected directory is the only write target; never repair/overwrite.

    Failure retains a uniquely named unselected staging directory for diagnosis.
    It cannot become current and is not an automatic recovery/rollback carrier.
    """
    from . import windows_installation as windows
    if not valid_digest(archive_sha256) or not valid_digest(manifest_sha256):
        raise ArtifactVerificationError("EXTERNAL_DIGEST_ANCHOR_REQUIRED")
    parent = Path(destination_parent)
    with verified_archive(archive_path, archive_sha256=archive_sha256,
                          manifest_sha256=manifest_sha256) as (archive, _manifest, files), windows.path_guard(parent):
        target = parent / archive_sha256
        if target.exists():
            with windows.path_guard(target):
                verify_directory(target, manifest_sha256=manifest_sha256)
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
            verify_directory(stage, manifest_sha256=manifest_sha256)
        os.rename(stage, target)
        with windows.path_guard(target):
            verify_directory(target, manifest_sha256=manifest_sha256)
        return target
