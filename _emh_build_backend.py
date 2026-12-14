"""Zero-dependency PEP 517 build backend driven strictly by private_runtime_manifest.json.

The two public distributions share a file allowlist derived from the private
runtime manifest. Exclude its deployment-only launcher from both packages.
"""
import base64
import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _source_path(rel: str) -> Path:
    """Package explicit regular files under the source tree, including in sdists."""
    if (any(part in ("", ".", "..") for part in rel.split("/"))
            or any(char in rel for char in "\\:,\n\r")):
        raise ValueError(f"Invalid distribution path: {rel!r}")
    path = ROOT / rel
    if path.resolve() != path:
        raise ValueError(f"Indirect distribution path: {rel!r}")
    if not path.is_file():
        raise FileNotFoundError(f"Declared distribution file missing: {rel}")
    return path


def _load_project_config():
    data = tomllib.loads(_source_path("pyproject.toml").read_text(encoding="utf-8"))
    proj = data["project"]
    manifest_rel = data["tool"]["emh"]["packaging"]["manifest"]
    manifest = json.loads(_source_path(manifest_rel).read_bytes())
    return proj, manifest, manifest_rel


def _wheel_member_path(repo_rel: str) -> str:
    """Map repo-relative manifest paths into clean site-packages wheel layout."""
    if repo_rel.startswith("console/console_runtime/"):
        return repo_rel[len("console/"):]
    if repo_rel.startswith("console/client_templates/"):
        return repo_rel[len("console/"):]
    if repo_rel == "console/emh.py":
        return repo_rel[len("console/"):]
    return repo_rel


def _collect_declared_files(manifest: dict) -> list[tuple[str, str, bytes]]:
    forbidden_prefixes = tuple(manifest.get("forbidden_prefixes") or ())
    forbidden_names = set(manifest.get("forbidden_filenames") or ())
    items = []
    seen_targets = set()
    for section in ("application_files", "schemas"):
        for entry in manifest.get(section) or ():
            rel = entry["path"]
            if rel == "console/legacy_tunnel_launcher.py":
                continue  # Requires an isolated private Windows deployment.
            if any(rel.startswith(pref) for pref in forbidden_prefixes):
                raise RuntimeError(f"Forbidden prefix in manifest: {rel}")
            if Path(rel).name in forbidden_names:
                raise RuntimeError(f"Forbidden filename in manifest: {rel}")
            src = _source_path(rel)
            target = _wheel_member_path(rel)
            if target in seen_targets:
                raise RuntimeError(f"Duplicate wheel member target: {target}")
            seen_targets.add(target)
            items.append((rel, target, src.read_bytes()))
    return items


def _record_line(member: str, raw: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
    return f"{member},sha256={digest},{len(raw)}"


def _write_member(archive: zipfile.ZipFile, name: str, content: bytes) -> None:
    # Wheel members are importable code and data. Normalize their ZIP headers
    # to the DOS epoch and Unix regular-file mode on every build host.
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = 0o100644 << 16
    archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED)


def _collect_license_files(proj: dict) -> list[tuple[str, bytes]]:
    return [(rel, _source_path(rel).read_bytes()) for rel in proj.get("license-files", ())]


def _readme_text(proj: dict) -> tuple[str | None, str | None]:
    readme = proj.get("readme")
    if not readme:
        return None, None
    if isinstance(readme, dict) and "text" in readme:
        return readme["content-type"], readme["text"]
    rel = readme["file"] if isinstance(readme, dict) else str(readme)
    src = _source_path(rel)
    content_type = "text/markdown" if rel.lower().endswith(".md") else "text/plain"
    if isinstance(readme, dict) and readme.get("content-type"):
        content_type = str(readme["content-type"])
    return content_type, src.read_text(encoding="utf-8")


def _metadata_bytes(proj: dict) -> bytes:
    lines = [
        "Metadata-Version: 2.4",
        f"Name: {proj['name']}",
        f"Version: {proj['version']}",
        f"Summary: {proj['description']}",
        f"Requires-Python: {proj['requires-python']}",
    ]
    if proj.get("authors"):
        lines.append("Author: " + ", ".join(author["name"] for author in proj["authors"]))
    if proj.get("keywords"):
        lines.append("Keywords: " + ",".join(proj["keywords"]))
    for label, url in proj.get("urls", {}).items():
        lines.append(f"Project-URL: {label}, {url}")
    lic = proj.get("license")
    if isinstance(lic, str) and lic.strip():
        lines.append(f"License-Expression: {lic.strip()}")
    for rel in proj.get("license-files") or ():
        lines.append(f"License-File: {rel}")
    for cls in proj.get("classifiers") or ():
        lines.append(f"Classifier: {cls}")
    for dep in proj.get("dependencies") or ():
        lines.append(f"Requires-Dist: {dep}")
    content_type, readme_body = _readme_text(proj)
    if content_type:
        lines.append(f"Description-Content-Type: {content_type}")
    lines.append("")
    header = "\n".join(lines) + "\n"
    if readme_body:
        return (header + readme_body.rstrip("\n") + "\n").encode("utf-8")
    return header.encode("utf-8")


def _wheel_meta_bytes() -> bytes:
    return (
        "Wheel-Version: 1.0\n"
        "Generator: emh-in-tree-backend\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")


def _entry_points_bytes(proj: dict) -> bytes:
    scripts = proj.get("scripts") or {}
    if not scripts:
        return b""
    lines = ["[console_scripts]"]
    for name, target in sorted(scripts.items()):
        lines.append(f"{name} = {target}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def get_requires_for_build_wheel(config_settings=None):
    return []


def get_requires_for_build_sdist(config_settings=None):
    return []


def build_sdist(sdist_directory, config_settings=None):
    """Include only the public build inputs needed to reproduce this wheel."""
    project, manifest, manifest_rel = _load_project_config()
    prefix = project["name"].replace("-", "_") + "-" + project["version"]
    filename = prefix + ".tar.gz"
    sources = ["pyproject.toml", "_emh_build_backend.py", manifest_rel]
    readme = project.get("readme")
    if isinstance(readme, str):
        sources.append(readme)
    elif readme and "file" in readme:
        sources.append(readme["file"])
    members = [(name, _source_path(name).read_bytes()) for name in sources]
    members.extend(_collect_license_files(project))
    members.extend((rel, data) for rel, _, data in _collect_declared_files(manifest))
    members.append(("PKG-INFO", _metadata_bytes(project)))
    if len({name.casefold() for name, _ in members}) != len(members):
        raise ValueError("Duplicate source distribution path")

    # Suppress the output filename and wall clock in the gzip header. TarInfo
    # keeps ownership and timestamps independent of the checkout and build host.
    with tempfile.TemporaryDirectory(dir=sdist_directory) as staging:
        archive_path = Path(staging) / filename
        with (
            archive_path.open("wb") as output,
            gzip.GzipFile(filename="", fileobj=output, mode="wb", mtime=0) as stream,
            tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive,
        ):
            for rel, content in sorted(members):
                info = tarfile.TarInfo(f"{prefix}/{rel}")
                info.size = len(content)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(content))
        archive_path.replace(Path(sdist_directory) / filename)
    return filename


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    proj, _, _ = _load_project_config()
    dist_name = proj["name"].replace("-", "_")
    dist_info = f"{dist_name}-{proj['version']}.dist-info"
    out = Path(metadata_directory) / dist_info
    out.mkdir(parents=True, exist_ok=True)
    (out / "METADATA").write_bytes(_metadata_bytes(proj))
    (out / "WHEEL").write_bytes(_wheel_meta_bytes())
    ep = _entry_points_bytes(proj)
    if ep:
        (out / "entry_points.txt").write_bytes(ep)
    for rel, raw in _collect_license_files(proj):
        lic_dst = out / "licenses" / rel
        lic_dst.parent.mkdir(parents=True, exist_ok=True)
        lic_dst.write_bytes(raw)
    return dist_info


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    proj, manifest, _ = _load_project_config()
    dist_name = proj["name"].replace("-", "_")
    version = proj["version"]
    whl_name = f"{dist_name}-{version}-py3-none-any.whl"
    dist_info = f"{dist_name}-{version}.dist-info"
    out_path = Path(wheel_directory) / whl_name

    declared = _collect_declared_files(manifest)
    records = []

    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for _, target, raw in declared:
            _write_member(zf, target, raw)
            records.append(_record_line(target, raw))

        meta_files = [
            (f"{dist_info}/METADATA", _metadata_bytes(proj)),
            (f"{dist_info}/WHEEL", _wheel_meta_bytes()),
        ]
        ep = _entry_points_bytes(proj)
        if ep:
            meta_files.append((f"{dist_info}/entry_points.txt", ep))
        for rel, raw in _collect_license_files(proj):
            meta_files.append((f"{dist_info}/licenses/{rel}", raw))
        for member, raw in meta_files:
            _write_member(zf, member, raw)
            records.append(_record_line(member, raw))

        record_member = f"{dist_info}/RECORD"
        records.append(f"{record_member},,")
        _write_member(zf, record_member, ("\n".join(records) + "\n").encode("utf-8"))

    return whl_name
