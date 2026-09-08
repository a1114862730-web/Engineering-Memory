"""Build a scratch-only Windows private-runtime candidate from a verified zip."""
import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path, PurePath
import shutil
import zipfile


SOURCE_DIRECTORIES = (
    "console", "runtime", "ingestion", "readmodel", "schema", "schemas",
)


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_archive(archive):
    for member in archive.infolist():
        target = PurePath(member.filename)
        if target.is_absolute() or ".." in target.parts:
            raise ValueError("unsafe archive member")


def _ignore_transient(_directory, names):
    return [name for name in names
            if name == "__pycache__" or name.endswith((".pyc", ".pyo"))]


def _validate_pth_files(site_packages, forbidden_roots):
    for path in site_packages.glob("*.pth"):
        text = path.read_text(encoding="utf-8", errors="strict")
        lowered = text.lower()
        for root in forbidden_roots:
            if str(root).lower() in lowered:
                raise ValueError("external path escape in %s" % path.name)
        for line in text.splitlines():
            value = line.strip()
            if value and not value.startswith(("#", "import ")) and Path(value).is_absolute():
                raise ValueError("absolute .pth entry in %s" % path.name)


def build_candidate(*, archive_path, archive_sha256, runtime_source,
                    runtime_version, source_root, site_packages, output_root):
    archive_path = Path(archive_path).resolve()
    source_root = Path(source_root).resolve()
    site_packages = Path(site_packages).resolve()
    output_root = Path(output_root).resolve()
    actual_sha = sha256_file(archive_path)
    if actual_sha.lower() != archive_sha256.lower():
        raise ValueError("runtime archive SHA-256 mismatch")
    if output_root.exists():
        raise ValueError("output_root already exists")
    output_root.mkdir(parents=True)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            _safe_archive(archive)
            archive.extractall(output_root)
        if not (output_root / "python.exe").is_file():
            raise ValueError("archive does not contain python.exe")
        pth_files = list(output_root.glob("python*._pth"))
        if len(pth_files) != 1:
            raise ValueError("expected exactly one embedded Python _pth file")
        (output_root / "Lib" / "site-packages").mkdir(parents=True)
        shutil.copytree(
            site_packages, output_root / "Lib" / "site-packages",
            dirs_exist_ok=True, ignore=_ignore_transient)
        _validate_pth_files(
            output_root / "Lib" / "site-packages", (source_root, site_packages))
        for name in SOURCE_DIRECTORIES:
            source = source_root / name
            if not source.is_dir():
                raise ValueError("missing application source directory: %s" % name)
            shutil.copytree(source, output_root / name, ignore=_ignore_transient)
        zip_name = next((path.name for path in output_root.glob("python*.zip")), None)
        if not zip_name:
            raise ValueError("embedded Python stdlib zip is missing")
        pth_files[0].write_text(
            "%s\n.\nLib\nLib\\site-packages\nconsole\nimport site\n" % zip_name,
            encoding="utf-8", newline="\n")
        packages = {}
        for dist in importlib.metadata.distributions(path=[str(site_packages)]):
            name = dist.metadata.get("Name")
            if name:
                packages[name] = dist.version
        provenance = {
            "schema_version": "EMH_PRIVATE_RUNTIME_CANDIDATE_PROVENANCE_V1",
            "runtime": {"source": runtime_source, "version": runtime_version,
                        "archive_sha256": actual_sha},
            "source_root": str(source_root),
            "source_site_packages": str(site_packages),
            "packages": dict(sorted(packages.items(), key=lambda item: item[0].lower())),
            "scratch_only": True,
        }
        (output_root / "candidate-provenance.json").write_text(
            json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return provenance
    except Exception:
        shutil.rmtree(output_root, ignore_errors=True)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-archive", required=True)
    parser.add_argument("--runtime-sha256", required=True)
    parser.add_argument("--runtime-source", required=True)
    parser.add_argument("--runtime-version", required=True)
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--site-packages", required=True)
    parser.add_argument("--output-root", required=True)
    args = parser.parse_args(argv)
    result = build_candidate(
        archive_path=args.runtime_archive, archive_sha256=args.runtime_sha256,
        runtime_source=args.runtime_source, runtime_version=args.runtime_version,
        source_root=args.source_root, site_packages=args.site_packages,
        output_root=args.output_root)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
