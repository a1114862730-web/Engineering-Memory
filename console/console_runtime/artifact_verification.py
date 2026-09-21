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
    _application_declaration(manifest)
    return manifest, result


def verify_directory(root, *, manifest_sha256, require_application_identity=False):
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
    verify_application_identity(manifest, lambda name: (root / name).read_bytes(),
                                required=require_application_identity)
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
