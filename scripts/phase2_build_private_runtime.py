"""Build the hash-bound Windows private Runtime Artifact.

Application bytes come only from an exact Git commit. Dependencies come only
from the exact, pre-verified wheel set in the source-controlled manifest.
Network acquisition is a separate command; ``build`` is offline.
"""
from __future__ import annotations

import argparse
import base64
import csv
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import stat
import subprocess
import sys
import urllib.request
import zipfile


# Load the one packaged implementation from this checkout, including when this
# builder is invoked as a script rather than with -m. Never use an installed copy.
_APPLICATION_HELPER = Path(__file__).resolve().parents[1] / "console/console_runtime/artifact_verification.py"
_application_spec = importlib.util.spec_from_file_location("emh_application_artifacts", _APPLICATION_HELPER)
application_artifacts = importlib.util.module_from_spec(_application_spec)
_application_spec.loader.exec_module(application_artifacts)
_GENERATION_HELPER = Path(__file__).resolve().parents[1] / "console/console_runtime/generation_convergence.py"
_generation_spec = importlib.util.spec_from_file_location("emh_generation_convergence", _GENERATION_HELPER)
generation_convergence = importlib.util.module_from_spec(_generation_spec)
_generation_spec.loader.exec_module(generation_convergence)


MANIFEST_PATH = "runtime/private_runtime_manifest.json"
ARTIFACT_NAME = "emh-private-runtime-windows-x64-cp311.zip"
DESCRIPTOR_NAME = "emh-private-runtime-windows-x64-cp311.artifact.json"
RUNTIME_MANIFEST_NAME = "runtime-manifest.json"
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
SOURCE_DIRECTORIES = (
    "console", "runtime", "ingestion", "readmodel", "schema", "schemas",
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")
_DEPENDENCY_PROVENANCE_SUFFIXES = {".pyd", ".dll"}


class DistributionBuildError(RuntimeError):
    """A fail-closed input, source, or artifact-contract violation."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_bytes(value) -> bytes:
    return (json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n").encode("utf-8")


def _git(source_root: Path, *args: str, binary: bool = False):
    completed = subprocess.run(
        ["git", "-C", str(source_root), *args], shell=False,
        capture_output=True, text=not binary, check=False,
        encoding=None if binary else "utf-8",
        errors=None if binary else "replace", timeout=60)
    if completed.returncode != 0:
        raise DistributionBuildError("Git source query failed")
    return completed.stdout if binary else completed.stdout.strip()


def _source_identity(source_root: Path, expected_commit: str,
                     expected_tree: str) -> dict:
    source_root = source_root.resolve()
    actual_commit = _git(source_root, "rev-parse", "HEAD")
    actual_tree = _git(source_root, "rev-parse", "HEAD^{tree}")
    if actual_commit != expected_commit:
        raise DistributionBuildError("wrong source commit")
    if actual_tree != expected_tree:
        raise DistributionBuildError("wrong source tree")
    if _git(source_root, "status", "--porcelain=v1", "--untracked-files=all"):
        raise DistributionBuildError("source checkout must be clean")
    return {"repository": "Engineering-Memory", "commit": actual_commit,
            "tree": actual_tree}


def _git_file(source_root: Path, commit: str, path: str) -> bytes:
    try:
        return _git(source_root, "show", "%s:%s" % (commit, path), binary=True)
    except DistributionBuildError as exc:
        raise DistributionBuildError(
            "manifest-listed file missing: %s" % path) from exc


def _safe_relative(value: str, *, label: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise DistributionBuildError("%s must be a POSIX relative path" % label)
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or "." in path.parts:
        raise DistributionBuildError("unsafe %s" % label)
    if ":" in path.parts[0]:
        raise DistributionBuildError("absolute %s" % label)
    return path.as_posix()


def _normalize_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _validate_manifest(manifest: dict) -> None:
    if manifest.get("manifest_version") != "EMH_PRIVATE_RUNTIME_BUILD_INPUT_V1":
        raise DistributionBuildError("unsupported runtime manifest version")
    if manifest.get("profile") != "WINDOWS_X64_CP311_PRIVATE_RUNTIME":
        raise DistributionBuildError("wrong platform input")
    generation = manifest.get("generation_contract")
    if (not isinstance(generation, dict) or set(generation) != {
            "artifact_contract", "recovery_protocol", "state_compatibility"}
            or generation["artifact_contract"]
            != generation_convergence.ARTIFACT_CONTRACT_VERSION
            or generation["recovery_protocol"]
            != generation_convergence.recovery_protocol_contract()):
        raise DistributionBuildError("generation contract input invalid")
    try:
        generation_convergence.validate_state_compatibility(
            generation["state_compatibility"])
    except generation_convergence.GenerationConvergenceError as exc:
        raise DistributionBuildError(exc.code) from exc
    seen = set()
    for section in ("application_files", "schemas"):
        entries = manifest.get(section)
        if not isinstance(entries, list) or not entries:
            raise DistributionBuildError("missing manifest section: %s" % section)
        for entry in entries:
            if not isinstance(entry, dict):
                raise DistributionBuildError("invalid manifest file entry")
            path = _safe_relative(entry.get("path"), label="manifest path")
            if path in seen:
                raise DistributionBuildError("duplicate manifest path")
            seen.add(path)
            if entry.get("source_identity_rule") != "GIT_BLOB_AT_SOURCE_COMMIT":
                raise DistributionBuildError("unsupported source identity rule")
    python = manifest.get("python") or {}
    if (python.get("implementation"), python.get("abi"), python.get("platform")) != (
            "CPython", "cp311", "windows_x64"):
        raise DistributionBuildError("wrong platform input")
    dependencies = manifest.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise DistributionBuildError("dependency manifest is empty")
    dep_names, dep_files = set(), set()
    for item in dependencies:
        name = _normalize_name(str(item.get("normalized_name") or ""))
        filename = str(item.get("artifact_filename") or "")
        digest = str(item.get("sha256") or "")
        if not name or name in dep_names or filename in dep_files:
            raise DistributionBuildError("duplicate dependency identity")
        if not filename.endswith(".whl") or not _SHA256.fullmatch(digest):
            raise DistributionBuildError("invalid dependency artifact identity")
        tag = str(item.get("platform_tag") or "")
        if tag not in filename[:-4] or not (
                tag.endswith("-any") or tag.endswith("-win_amd64")):
            raise DistributionBuildError("wrong platform input")
        dep_names.add(name)
        dep_files.add(filename)


def load_committed_manifest(source_root: Path, commit: str) -> tuple[dict, bytes]:
    raw = _git_file(source_root, commit, MANIFEST_PATH)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DistributionBuildError("runtime manifest is invalid JSON") from exc
    _validate_manifest(manifest)
    return manifest, raw


def _validate_source_closure(source_root: Path, commit: str,
                             manifest: dict) -> None:
    listed = {item["path"] for section in ("application_files", "schemas")
              for item in manifest[section]}
    tracked = set(_git(
        source_root, "ls-tree", "-r", "--name-only", commit).splitlines())
    eligible = {
        path for path in tracked
        if (path == "console/emh.py"
            or (path.startswith("console/console_runtime/") and path.endswith(".py"))
            or (path.startswith("runtime/") and path.endswith(".py"))
            or (path.startswith("ingestion/") and path.endswith(".py"))
            or (path.startswith("schema/v0.1/") and path.endswith(".json"))
            or (path.startswith("schemas/") and path.endswith(".json")))
    }
    deliberately_excluded = {
        "console/console_runtime/heal_candidate.py",
    }
    unexpected = sorted(eligible - listed - deliberately_excluded)
    missing = sorted(listed - tracked)
    if missing:
        raise DistributionBuildError("manifest-listed file missing: %s" % missing[0])
    if unexpected:
        raise DistributionBuildError("extra undeclared source: %s" % unexpected[0])


def _archive_members(archive: zipfile.ZipFile):
    result, seen = [], set()
    for info in archive.infolist():
        raw = info.filename
        if "\\" in raw:
            raise DistributionBuildError("archive member uses non-POSIX separator")
        name = raw.rstrip("/")
        if not name:
            continue
        normalized = _safe_relative(name, label="archive member")
        key = normalized.casefold()
        if key in seen:
            raise DistributionBuildError("duplicate normalized member")
        seen.add(key)
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise DistributionBuildError("archive symlink is forbidden")
        result.append((info, normalized))
    return result


def _extract_safe_zip(archive_path: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        for info, name in _archive_members(archive):
            target = destination.joinpath(*PurePosixPath(name).parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(info) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def _verify_inputs(manifest: dict, input_dir: Path):
    input_dir = input_dir.resolve()
    if not input_dir.is_dir():
        raise DistributionBuildError("input directory is missing")
    python = manifest["python"]
    archive = input_dir / python["archive_filename"]
    if not archive.is_file() or sha256_file(archive) != python["sha256"]:
        raise DistributionBuildError("CPython input SHA-256 mismatch")
    wheels, expected = [], {python["archive_filename"]}
    for item in manifest["dependencies"]:
        path = input_dir / item["artifact_filename"]
        expected.add(path.name)
        if not path.is_file() or sha256_file(path) != item["sha256"]:
            raise DistributionBuildError(
                "dependency hash mismatch: %s" % item["normalized_name"])
        wheels.append(path)
    actual = {path.name for path in input_dir.iterdir() if path.is_file()}
    if actual != expected:
        raise DistributionBuildError("unexpected dependency input artifact")
    return archive, wheels


def _isolated_pip_environment() -> dict[str, str]:
    """Retain the process carrier while disabling host pip/Python policy."""
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("PIP_")
        and key.upper() not in {"PYTHONHOME", "PYTHONPATH"}
    }
    environment["PIP_CONFIG_FILE"] = os.devnull
    return environment


def fetch_inputs(*, source_root, expected_commit, expected_tree, output_dir):
    source_root = Path(source_root).resolve()
    _source_identity(source_root, expected_commit, expected_tree)
    manifest, _raw = load_committed_manifest(source_root, expected_commit)
    output_dir = Path(output_dir).resolve()
    if output_dir.exists():
        raise DistributionBuildError("input output directory already exists")
    output_dir.mkdir(parents=True)
    try:
        python = manifest["python"]
        urllib.request.urlretrieve(
            python["source_url"], output_dir / python["archive_filename"])
        if sha256_file(output_dir / python["archive_filename"]) != python["sha256"]:
            raise DistributionBuildError("CPython input SHA-256 mismatch")
        for item in manifest["dependencies"]:
            requirement = "%s==%s" % (item["normalized_name"], item["version"])
            completed = subprocess.run([
                sys.executable, "-m", "pip", "--isolated", "download",
                "--disable-pip-version-check", "--only-binary=:all:", "--no-deps",
                "--no-cache-dir",
                "--platform", "win_amd64", "--python-version", "311",
                "--implementation", "cp", "--abi", "cp311",
                "--dest", str(output_dir), requirement,
            ], shell=False, capture_output=True, text=True, check=False, timeout=300,
                env=_isolated_pip_environment())
            if completed.returncode != 0:
                raise DistributionBuildError(
                    "binary dependency input unavailable: %s" % requirement)
        _verify_inputs(manifest, output_dir)
        return {"status": "INPUTS_VERIFIED",
                "dependency_count": len(manifest["dependencies"])}
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise


def _install_dependencies(manifest: dict, verified_wheels: list[Path],
                          site_packages: Path) -> dict:
    site_packages.mkdir(parents=True)
    if len(verified_wheels) != len(manifest["dependencies"]):
        raise DistributionBuildError("installer wheel input count mismatch")
    installer_inputs = []
    for item, raw_path in zip(manifest["dependencies"], verified_wheels):
        path = Path(raw_path).resolve()
        if (not path.is_file()
                or path.name != item["artifact_filename"]
                or sha256_file(path) != item["sha256"]):
            raise DistributionBuildError("installer wheel input identity mismatch")
        installer_inputs.append(str(path))
    completed = subprocess.run([
        sys.executable, "-m", "pip", "--isolated", "install",
        "--disable-pip-version-check", "--no-index", "--no-deps",
        "--no-compile", "--no-cache-dir", "--no-warn-script-location",
        "--target", str(site_packages), *installer_inputs,
    ], shell=False, capture_output=True, text=True, check=False, timeout=600,
        env=_isolated_pip_environment())
    if completed.returncode != 0:
        raise DistributionBuildError("offline wheel installation failed")
    installed = {}
    for dist in importlib.metadata.distributions(path=[str(site_packages)]):
        name = _normalize_name(dist.metadata.get("Name") or "")
        if name:
            installed[name] = dist.version
    expected = {_normalize_name(item["normalized_name"]): item["version"]
                for item in manifest["dependencies"]}
    if installed != expected:
        raise DistributionBuildError("installed dependency closure mismatch")
    return {
        "manifest_wheels": len(manifest["dependencies"]),
        "verified_wheels": len(verified_wheels),
        "installer_input_wheels": len(installer_inputs),
        "exact_path_binding": True,
        "unexpected_install_source": False,
    }


def _read_record(path: Path) -> list[list[str]]:
    try:
        rows = list(csv.reader(io.StringIO(path.read_text(
            encoding="utf-8", errors="strict"), newline="")))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DistributionBuildError("invalid dist-info RECORD") from exc
    if any(len(row) != 3 for row in rows):
        raise DistributionBuildError("invalid dist-info RECORD row")
    return rows


def _write_record(path: Path, rows: list[list[str]]) -> None:
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerows(rows)
    path.write_text(output.getvalue(), encoding="utf-8", newline="\n")


def _record_digest(value: bytes) -> str:
    encoded = base64.urlsafe_b64encode(hashlib.sha256(value).digest())
    return "sha256=" + encoded.rstrip(b"=").decode("ascii")


def _synchronize_record_entry(site_packages: Path, relative_path: str) -> None:
    target = site_packages.joinpath(*PurePosixPath(relative_path).parts)
    if not target.is_file():
        raise DistributionBuildError("transformed runtime file is missing")
    matches = 0
    for record in sorted(site_packages.glob("*.dist-info/RECORD")):
        rows = _read_record(record)
        changed = False
        for row in rows:
            if row[0].replace("\\", "/") == relative_path:
                value = target.read_bytes()
                row[1], row[2] = _record_digest(value), str(len(value))
                matches += 1
                changed = True
        if changed:
            _write_record(record, rows)
    if matches != 1:
        raise DistributionBuildError("transformed runtime RECORD entry mismatch")


def _validate_record_integrity(site_packages: Path,
                               expected_distributions: int) -> dict:
    records = sorted(site_packages.glob("*.dist-info/RECORD"))
    if len(records) != expected_distributions:
        raise DistributionBuildError("dist-info RECORD distribution count mismatch")
    checked = unhashed = 0
    for record in records:
        for record_path, recorded_digest, recorded_size in _read_record(record):
            if (not record_path or "\\" in record_path
                    or PurePosixPath(record_path).is_absolute()
                    or ".." in PurePosixPath(record_path).parts):
                raise DistributionBuildError("unsafe dist-info RECORD path")
            target = site_packages.joinpath(*PurePosixPath(record_path).parts)
            if not target.is_file():
                raise DistributionBuildError("dist-info RECORD path is missing")
            if not recorded_digest and not recorded_size:
                unhashed += 1
                continue
            if (not recorded_digest.startswith("sha256=")
                    or not recorded_size.isdecimal()):
                raise DistributionBuildError("unsupported dist-info RECORD identity")
            value = target.read_bytes()
            if (_record_digest(value) != recorded_digest
                    or str(len(value)) != recorded_size):
                raise DistributionBuildError("dist-info RECORD identity mismatch")
            checked += 1
    return {"result": "PASS", "distributions": len(records),
            "entries_with_identity": checked,
            "standard_unhashed_entries": unhashed,
            "stale_entries": 0}


def _materialize_source(source_root: Path, commit: str, manifest: dict,
                        staging: Path) -> None:
    for section in ("application_files", "schemas"):
        for item in manifest[section]:
            path = item["path"]
            target = staging.joinpath(*PurePosixPath(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(_git_file(source_root, commit, path))


def _validate_installed_metadata(site_packages: Path) -> None:
    for path in site_packages.rglob("*"):
        if not path.is_file():
            continue
        lowered = path.name.lower()
        if lowered.endswith(".egg-link"):
            raise DistributionBuildError("editable install metadata is forbidden")
        if lowered == "direct_url.json":
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise DistributionBuildError("invalid direct_url.json") from exc
            if ((body.get("dir_info") or {}).get("editable")
                    or str(body.get("url") or "").startswith("file:")):
                raise DistributionBuildError("editable or host-path install metadata")
        if lowered.endswith(".pth"):
            text = path.read_text(encoding="utf-8", errors="strict")
            for line in text.splitlines():
                value = line.strip()
                if not value or value.startswith("#"):
                    continue
                if re.match(r"^import(?:\s|\t)", value):
                    raise DistributionBuildError("executable .pth is forbidden")
                if Path(value).is_absolute() or _WINDOWS_ABSOLUTE.match(value):
                    raise DistributionBuildError("absolute .pth entry is forbidden")


def _materialize_pywin32_portable(staging: Path) -> list[dict[str, str]]:
    """Replace pywin32's executable .pth bootstrap with inert relative paths.

    The wheel's two runtime DLLs are copied byte-for-byte beside python.exe,
    which is already a Windows DLL search location. No host path is recorded.
    """
    site_packages = staging / "Lib" / "site-packages"
    pth = site_packages / "pywin32.pth"
    system32 = site_packages / "pywin32_system32"
    if not pth.is_file():
        raise DistributionBuildError("pywin32.pth is missing")
    lines = pth.read_text(encoding="utf-8", errors="strict").splitlines()
    executable = [line.strip() for line in lines
                  if re.match(r"^import(?:\s|\t)", line.strip())]
    if executable != ["import pywin32_bootstrap"]:
        raise DistributionBuildError("unexpected executable pywin32 .pth")
    relative = [line.strip() for line in lines
                if line.strip() and not line.lstrip().startswith("#")
                and not re.match(r"^import(?:\s|\t)", line.strip())]
    if relative != ["win32", "win32\\lib", "pythonwin"]:
        raise DistributionBuildError("unexpected pywin32 .pth paths")
    relocations = []
    for name in ("pywintypes311.dll", "pythoncom311.dll"):
        source = system32 / name
        if not source.is_file():
            raise DistributionBuildError("pywin32 runtime DLL is missing")
        (staging / name).write_bytes(source.read_bytes())
        relocations.append({
            "source_member": "pywin32_system32/" + name,
            "materialized_member": name,
        })
    pth.write_text(
        "# Inert relative paths; runtime DLLs are materialized beside python.exe.\n"
        "win32\nwin32\\lib\npythonwin\n",
        encoding="utf-8", newline="\n")
    return relocations


def _dependency_member_provenance(manifest: dict,
                                  verified_wheels: list[Path],
                                  staging: Path,
                                  relocations: list[dict[str, str]]) -> list[dict]:
    """Bind final dependency binaries to exact members in verified wheels."""
    if len(verified_wheels) != len(manifest["dependencies"]):
        raise DistributionBuildError("member provenance wheel count mismatch")
    sources: dict[str, list[dict]] = {}
    for dependency, raw_path in zip(manifest["dependencies"], verified_wheels):
        wheel = Path(raw_path).resolve()
        if (not wheel.is_file()
                or wheel.name != dependency["artifact_filename"]
                or sha256_file(wheel) != dependency["sha256"]):
            raise DistributionBuildError("member provenance wheel identity mismatch")
        with zipfile.ZipFile(wheel) as archive:
            for info, source_member in _archive_members(archive):
                if (info.is_dir()
                        or PurePosixPath(source_member).suffix.casefold()
                        not in _DEPENDENCY_PROVENANCE_SUFFIXES):
                    continue
                value = archive.read(info)
                sources.setdefault(source_member.casefold(), []).append({
                    "dependency": _normalize_name(dependency["normalized_name"]),
                    "wheel_filename": dependency["artifact_filename"],
                    "wheel_sha256": dependency["sha256"],
                    "source_member": source_member,
                    "source_member_sha256": sha256_bytes(value),
                })

    requested = []
    site_packages = staging / "Lib" / "site-packages"
    for path in sorted(
            (item for item in site_packages.rglob("*")
             if item.is_file() and item.suffix.casefold()
             in _DEPENDENCY_PROVENANCE_SUFFIXES),
            key=lambda item: item.relative_to(site_packages).as_posix()):
        source_member = path.relative_to(site_packages).as_posix()
        requested.append((source_member, path.relative_to(staging).as_posix(),
                          "EXACT_BYTES"))
    for relocation in relocations:
        requested.append((relocation["source_member"],
                          relocation["materialized_member"],
                          "RELOCATE_EXACT_BYTES"))

    records = []
    seen_materialized = set()
    for source_member, materialized_member, materialization in requested:
        target = staging.joinpath(*PurePosixPath(materialized_member).parts)
        if not target.is_file():
            raise DistributionBuildError("materialized dependency member is missing")
        materialized_sha = sha256_file(target)
        candidates = [
            item for item in sources.get(source_member.casefold(), [])
            if item["source_member_sha256"] == materialized_sha]
        if not candidates:
            raise DistributionBuildError(
                "materialized dependency member has no exact wheel source")
        if len(candidates) != 1:
            raise DistributionBuildError(
                "ambiguous materialized dependency member ownership")
        key = materialized_member.casefold()
        if key in seen_materialized:
            raise DistributionBuildError("duplicate member provenance target")
        seen_materialized.add(key)
        record = dict(candidates[0])
        record.update({
            "materialized_member": materialized_member,
            "materialized_member_sha256": materialized_sha,
            "materialization": materialization,
        })
        records.append(record)
    return sorted(records, key=lambda item: (
        item["materialized_member"], item["dependency"], item["source_member"]))


def _remove_installer_direct_url_metadata(site_packages: Path) -> None:
    """Remove local-wheel path metadata; the manifest owns provenance."""
    paths = sorted(site_packages.glob("*.dist-info/direct_url.json"))
    if not paths:
        raise DistributionBuildError("installer direct_url boundary was not materialized")
    relative_paths = {
        path.relative_to(site_packages).as_posix() for path in paths}
    for path in paths:
        path.unlink()
    removed_records = 0
    for record in site_packages.glob("*.dist-info/RECORD"):
        rows = _read_record(record)
        retained = [row for row in rows if row[0] not in relative_paths]
        removed_records += len(rows) - len(retained)
        _write_record(record, retained)
    if removed_records != len(relative_paths):
        raise DistributionBuildError("installer direct_url RECORD mismatch")


def _remove_generated_console_scripts(site_packages: Path) -> None:
    """Remove pip's build-root-bound launchers and their RECORD entries.

    EMH launches through its own explicit interpreter and module/script argv;
    dependency console entry points are not part of the Runtime closure.
    """
    scripts = site_packages / "bin"
    if not scripts.is_dir():
        raise DistributionBuildError("pip console-script directory is missing")
    generated = [path for path in scripts.rglob("*") if path.is_file()]
    if not generated or not any(path.suffix.lower() == ".exe" for path in generated):
        raise DistributionBuildError("pip console-script boundary was not materialized")
    shutil.rmtree(scripts)
    removed_records = 0
    for record in site_packages.glob("*.dist-info/RECORD"):
        rows = _read_record(record)
        retained = [row for row in rows if not row[0].startswith("../../bin/")]
        removed_records += len(rows) - len(retained)
        _write_record(record, retained)
    if removed_records == 0:
        raise DistributionBuildError("console-script RECORD entries were not found")


def _remove_dependency_test_trees(site_packages: Path) -> None:
    """Exclude wheel-bundled test/fixture trees from the product Runtime."""
    forbidden_components = {"test", "tests", "fixtures"}
    directories = sorted(
        (path for path in site_packages.rglob("*")
         if path.is_dir() and path.name.casefold() in forbidden_components),
        key=lambda path: len(path.parts), reverse=True)
    if not directories:
        raise DistributionBuildError("dependency test-tree boundary was not exercised")
    for directory in directories:
        if directory.exists():
            shutil.rmtree(directory)
    removed_records = 0
    for record in site_packages.glob("*.dist-info/RECORD"):
        rows = _read_record(record)
        retained = []
        for row in rows:
            record_path = row[0].replace("\\", "/")
            components = {item.casefold() for item in PurePosixPath(record_path).parts}
            if components & forbidden_components:
                removed_records += 1
            else:
                retained.append(row)
        _write_record(record, retained)
    if removed_records == 0:
        raise DistributionBuildError("dependency test-tree RECORD entries were not found")


def _forbidden_artifact_path(path: str, manifest: dict) -> bool:
    lower = path.casefold()
    for raw in manifest.get("forbidden_prefixes") or []:
        prefix = _safe_relative(raw.rstrip("/"), label="forbidden prefix") + "/"
        if lower.startswith(prefix.casefold()):
            return True
    names = {name.casefold() for name in manifest.get("forbidden_filenames") or []}
    parts = PurePosixPath(path).parts
    return (any(part.casefold() in names for part in parts)
            or any(part.casefold() in {"__pycache__", ".pytest_cache", ".git"}
                   for part in parts))


def _scan_staging(staging: Path, manifest: dict) -> None:
    for path in staging.rglob("*"):
        if path.is_symlink():
            raise DistributionBuildError("artifact symlink is forbidden")
        if path.is_file():
            relative = path.relative_to(staging).as_posix()
            if _forbidden_artifact_path(relative, manifest):
                raise DistributionBuildError("state or development path in artifact")
    _validate_installed_metadata(staging / "Lib" / "site-packages")


def _configure_embedded_python(staging: Path) -> None:
    pth_files = list(staging.glob("python*._pth"))
    stdlib = list(staging.glob("python*.zip"))
    if len(pth_files) != 1 or len(stdlib) != 1 or not (staging / "python.exe").is_file():
        raise DistributionBuildError("CPython embeddable archive layout mismatch")
    pth_files[0].write_text(
        "%s\n.\nLib\nLib\\site-packages\nconsole\nimport site\n" % stdlib[0].name,
        encoding="utf-8", newline="\n")


def _mode_class(path: Path) -> str:
    return "EXECUTABLE" if path.suffix.lower() in {".exe", ".dll", ".pyd"} else "DATA"


def _file_manifest(staging: Path) -> list[dict]:
    files = []
    paths = sorted((item for item in staging.rglob("*") if item.is_file()),
                   key=lambda item: item.relative_to(staging).as_posix())
    for path in paths:
        relative = path.relative_to(staging).as_posix()
        _safe_relative(relative, label="materialized file")
        files.append({"path": relative, "sha256": sha256_file(path),
                      "size": path.stat().st_size, "mode_class": _mode_class(path)})
    if len({item["path"].casefold() for item in files}) != len(files):
        raise DistributionBuildError("duplicate normalized materialized member")
    return files


def _write_deterministic_zip(staging: Path, output: Path) -> None:
    if output.exists():
        raise DistributionBuildError("artifact output already exists")
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED,
                         compresslevel=9, strict_timestamps=True) as archive:
        paths = sorted((item for item in staging.rglob("*") if item.is_file()),
                       key=lambda item: item.relative_to(staging).as_posix())
        for path in paths:
            relative = path.relative_to(staging).as_posix()
            info = zipfile.ZipInfo(relative, FIXED_ZIP_TIME)
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if _mode_class(path) == "EXECUTABLE" else 0o644
            info.external_attr = (mode | stat.S_IFREG) << 16
            archive.writestr(info, path.read_bytes(),
                             compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def _application_extension(source_root, commit, manifest, staging, files):
    """Bind the committed membership and blobs to the actual staged members."""
    paths = sorted(item["path"] for item in manifest["application_files"])
    records = []
    by_name = {item["path"]: item for item in files}
    for name in paths:
        raw = _git_file(source_root, commit, name)
        row = {"path": name, "size": len(raw), "sha256": sha256_bytes(raw)}
        if (name not in by_name or any(by_name[name].get(key) != value for key, value in row.items())
                or (staging / name).read_bytes() != raw):
            raise DistributionBuildError("application source/member mismatch: " + name)
        records.append(row)
    try:
        identity = application_artifacts.application_identity(records)
    except application_artifacts.ArtifactVerificationError as exc:
        raise DistributionBuildError(exc.code) from exc
    return {"application_paths": paths, "application_identity": identity}


def build_runtime_artifact(*, source_root, expected_commit, expected_tree,
                           input_dir, output_dir) -> dict:
    if platform.system() != "Windows" or platform.machine().lower() not in {
            "amd64", "x86_64"}:
        raise DistributionBuildError("wrong platform input")
    source_root = Path(source_root).resolve()
    source = _source_identity(source_root, expected_commit, expected_tree)
    if (_APPLICATION_HELPER != source_root / "console/console_runtime/artifact_verification.py"
            or _APPLICATION_HELPER.read_bytes() != _git_file(source_root, expected_commit,
                "console/console_runtime/artifact_verification.py")):
        raise DistributionBuildError("application identity helper source mismatch")
    if (_GENERATION_HELPER != source_root / "console/console_runtime/generation_convergence.py"
            or _GENERATION_HELPER.read_bytes() != _git_file(source_root, expected_commit,
                "console/console_runtime/generation_convergence.py")):
        raise DistributionBuildError("generation contract helper source mismatch")
    manifest, manifest_raw = load_committed_manifest(source_root, expected_commit)
    _validate_source_closure(source_root, expected_commit, manifest)
    input_dir = Path(input_dir).resolve()
    python_archive, verified_wheels = _verify_inputs(manifest, input_dir)
    output_dir = Path(output_dir).resolve()
    if output_dir.exists():
        raise DistributionBuildError("output directory already exists")
    output_dir.mkdir(parents=True)
    staging = output_dir / ".staging"
    staging.mkdir()
    try:
        _extract_safe_zip(python_archive, staging)
        dependency_provenance = _install_dependencies(
            manifest, verified_wheels, staging / "Lib" / "site-packages")
        _remove_installer_direct_url_metadata(
            staging / "Lib" / "site-packages")
        relocations = _materialize_pywin32_portable(staging)
        _remove_generated_console_scripts(staging / "Lib" / "site-packages")
        _remove_dependency_test_trees(staging / "Lib" / "site-packages")
        _synchronize_record_entry(
            staging / "Lib" / "site-packages", "pywin32.pth")
        record_integrity = _validate_record_integrity(
            staging / "Lib" / "site-packages", len(manifest["dependencies"]))
        _materialize_source(source_root, expected_commit, manifest, staging)
        _configure_embedded_python(staging)
        _scan_staging(staging, manifest)
        dependency_member_provenance = _dependency_member_provenance(
            manifest, verified_wheels, staging, relocations)
        builder_bytes = _git_file(
            source_root, expected_commit, "scripts/phase2_build_private_runtime.py")
        runtime_manifest = {
            "runtime_manifest_version": "EMH_PRIVATE_RUNTIME_MATERIALIZED_V1",
            "artifact_profile": manifest["profile"], "source": source,
            "build_recipe_sha256": sha256_bytes(builder_bytes),
            "build_input_manifest_sha256": sha256_bytes(manifest_raw),
            "python": {key: manifest["python"][key] for key in (
                "implementation", "version", "abi", "platform",
                "archive_filename", "sha256")},
            "dependencies": [{key: item[key] for key in (
                "normalized_name", "version", "artifact_filename", "sha256",
                "platform_tag")} for item in manifest["dependencies"]],
            "dependency_provenance": dependency_provenance,
            "dependency_member_provenance": dependency_member_provenance,
            "record_integrity": record_integrity,
            "files": _file_manifest(staging),
            "self_reference_policy": (
                "runtime-manifest.json is excluded from its own file digest list; "
                "the descriptor binds its exact SHA-256 and the verifier requires "
                "the archive member set to equal files plus this manifest."),
            "capabilities": manifest["capabilities"],
            "installation_contract": manifest.get("installation_contract"),
            "limitations": manifest["limitations"],
        }
        runtime_manifest.update(_application_extension(source_root, expected_commit,
            manifest, staging, runtime_manifest["files"]))
        try:
            runtime_manifest["production_generation_contract"] = \
                generation_convergence.build_artifact_contract(
                    source=source, files=runtime_manifest["files"],
                    application_identity=runtime_manifest["application_identity"],
                    state_compatibility=manifest["generation_contract"][
                        "state_compatibility"])
        except generation_convergence.GenerationConvergenceError as exc:
            raise DistributionBuildError(exc.code) from exc
        runtime_manifest_bytes = _json_bytes(runtime_manifest)
        (staging / RUNTIME_MANIFEST_NAME).write_bytes(runtime_manifest_bytes)
        _scan_staging(staging, manifest)
        artifact_path = output_dir / ARTIFACT_NAME
        _write_deterministic_zip(staging, artifact_path)
        artifact_hash = sha256_file(artifact_path)
        descriptor = {
            "artifact_contract": "EMH_PRIVATE_RUNTIME_ARTIFACT_V1",
            "artifact_identity": "sha256:" + artifact_hash,
            "source_commit": source["commit"], "source_tree": source["tree"],
            "build_recipe_sha256": runtime_manifest["build_recipe_sha256"],
            "runtime_manifest_sha256": sha256_bytes(runtime_manifest_bytes),
            "artifact_sha256": artifact_hash,
            "artifact_size": artifact_path.stat().st_size,
            "platform": "windows-x64", "python": runtime_manifest["python"],
            "logical_manifest_identity": "sha256:" + sha256_bytes(runtime_manifest_bytes),
            "limitations": manifest["limitations"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "application_identity": runtime_manifest["application_identity"],
        }
        descriptor_path = output_dir / DESCRIPTOR_NAME
        descriptor_path.write_bytes(_json_bytes(descriptor))
        return {"status": "ARTIFACT_BUILT", "artifact": str(artifact_path),
                "descriptor": str(descriptor_path), "descriptor_body": descriptor,
                "application_file_count": len(manifest["application_files"]),
                "dependency_count": len(manifest["dependencies"]),
                "materialized_file_count": len(runtime_manifest["files"]) + 1}
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def build_candidate(*, archive_path, archive_sha256, runtime_source,
                    runtime_version, source_root, site_packages, output_root):
    """Narrow compatibility fixture for existing Foundation tests."""
    del runtime_source, runtime_version
    archive_path, source_root = Path(archive_path).resolve(), Path(source_root).resolve()
    site_packages, output_root = Path(site_packages).resolve(), Path(output_root).resolve()
    if sha256_file(archive_path) != archive_sha256.lower():
        raise ValueError("runtime archive SHA-256 mismatch")
    if any(path.is_file() for path in site_packages.rglob("*")):
        raise ValueError("fixture compatibility path refuses host site-packages")
    if output_root.exists():
        raise ValueError("output_root already exists")
    allowed = source_root / "schemas" / "EMH_PREFLIGHT_CONTRACT_V1.schema.json"
    if not allowed.is_file():
        raise ValueError("missing explicit fixture schema")
    output_root.mkdir(parents=True)
    try:
        _extract_safe_zip(archive_path, output_root)
        target = output_root / "schemas" / allowed.name
        target.parent.mkdir(parents=True)
        target.write_bytes(allowed.read_bytes())
        (output_root / "Lib" / "site-packages").mkdir(parents=True)
        _configure_embedded_python(output_root)
        return {"scratch_only": True, "explicit_fixture_files": [target.name]}
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("fetch-inputs", "build"):
        item = sub.add_parser(name)
        item.add_argument("--source-root", required=True)
        item.add_argument("--expected-commit", required=True)
        item.add_argument("--expected-tree", required=True)
        if name == "fetch-inputs":
            item.add_argument("--output-dir", required=True)
        else:
            item.add_argument("--input-dir", required=True)
            item.add_argument("--output-dir", required=True)
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "fetch-inputs":
        result = fetch_inputs(source_root=args.source_root,
            expected_commit=args.expected_commit, expected_tree=args.expected_tree,
            output_dir=args.output_dir)
    else:
        result = build_runtime_artifact(source_root=args.source_root,
            expected_commit=args.expected_commit, expected_tree=args.expected_tree,
            input_dir=args.input_dir, output_dir=args.output_dir)
    print(json.dumps(result, ensure_ascii=True, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
