"""Zero-dependency PEP 517 build backend driven strictly by private_runtime_manifest.json.

Guarantees single-source-of-truth parity between EMH's private runtime manifest
and standard PEP 427 wheel builds while failing closed on missing declared files
or forbidden operational/host artifacts.
"""
import base64
import hashlib
import json
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _load_project_config():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    proj = data["project"]
    manifest_rel = data["tool"]["emh"]["packaging"]["manifest"]
    manifest = json.loads((ROOT / manifest_rel).read_text(encoding="utf-8"))
    return proj, manifest


def _wheel_member_path(repo_rel: str) -> str:
    """Map repo-relative manifest paths into clean site-packages wheel layout."""
    if repo_rel.startswith("console/console_runtime/"):
        return repo_rel[len("console/"):]
    if repo_rel.startswith("console/client_templates/"):
        return repo_rel[len("console/"):]
    if repo_rel in ("console/emh.py", "console/legacy_tunnel_launcher.py"):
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
            if any(rel.startswith(pref) for pref in forbidden_prefixes):
                raise RuntimeError(f"Forbidden prefix in manifest: {rel}")
            if Path(rel).name in forbidden_names:
                raise RuntimeError(f"Forbidden filename in manifest: {rel}")
            src = ROOT / rel
            if not src.is_file():
                raise FileNotFoundError(f"Manifest-declared file missing on disk: {rel}")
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
    out = []
    for rel in proj.get("license-files") or ():
        src = ROOT / rel
        if not src.is_file():
            raise FileNotFoundError(f"Declared license file missing on disk: {rel}")
        out.append((rel, src.read_bytes()))
    return out


def _readme_text(proj: dict) -> tuple[str | None, str | None]:
    readme = proj.get("readme")
    if not readme:
        return None, None
    rel = readme["file"] if isinstance(readme, dict) else str(readme)
    src = ROOT / rel
    if not src.is_file():
        raise FileNotFoundError(f"Declared readme file missing on disk: {rel}")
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


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    proj, _ = _load_project_config()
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
    proj, manifest = _load_project_config()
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
