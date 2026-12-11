"""Zero-dependency PEP 517 build backend using Python's standard library."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
from pathlib import Path
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parent


def _load_metadata() -> dict[str, object]:
    with open(ROOT / "pyproject.toml", "rb") as fh:
        data = tomllib.load(fh)
    return data["project"]  # type: ignore[return-value]


def _dist_info_name(meta: dict[str, object]) -> str:
    name = str(meta["name"]).replace("-", "_")
    version = str(meta["version"])
    return f"{name}-{version}.dist-info"


def _wheel_filename(meta: dict[str, object]) -> str:
    name = str(meta["name"]).replace("-", "_")
    version = str(meta["version"])
    return f"{name}-{version}-py3-none-any.whl"


def _render_metadata_files(meta: dict[str, object]) -> dict[str, bytes]:
    name = str(meta["name"])
    version = str(meta["version"])
    description = str(meta.get("description", ""))
    requires_python = str(meta.get("requires-python", ">=3.11"))
    scripts = meta.get("scripts", {})

    metadata_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
        f"Summary: {description}",
        f"Requires-Python: {requires_python}",
    ]
    readme_path = ROOT / str(meta.get("readme", "README.md"))
    if readme_path.exists():
        metadata_lines.append("Description-Content-Type: text/markdown")
        body = readme_path.read_text(encoding="utf-8")
        metadata_text = "\n".join(metadata_lines) + "\n\n" + body
    else:
        metadata_text = "\n".join(metadata_lines) + "\n"

    wheel_text = (
        "Wheel-Version: 1.0\n"
        "Generator: _buger_build 1.0\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )

    entry_lines = ["[console_scripts]"]
    if isinstance(scripts, dict):
        for cmd_name, target in scripts.items():
            entry_lines.append(f"{cmd_name} = {target}")
    entry_text = "\n".join(entry_lines) + "\n"

    return {
        "METADATA": metadata_text.encode("utf-8"),
        "WHEEL": wheel_text.encode("utf-8"),
        "entry_points.txt": entry_text.encode("utf-8"),
        "top_level.txt": b"buger\n",
    }


def _record_line(arcname: str, data: bytes) -> list[str]:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return [arcname, f"sha256={digest}", str(len(data))]


def _iter_package_files() -> list[tuple[str, Path]]:
    pkg_dir = ROOT / "buger"
    files: list[tuple[str, Path]] = []
    for path in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(ROOT).as_posix()
        files.append((rel, path))
    return files


def get_requires_for_build_wheel(config_settings: dict[str, object] | None = None) -> list[str]:
    return []


def get_requires_for_build_editable(config_settings: dict[str, object] | None = None) -> list[str]:
    return []


def get_requires_for_build_sdist(config_settings: dict[str, object] | None = None) -> list[str]:
    return []


def prepare_metadata_for_build_wheel(
    metadata_directory: str,
    config_settings: dict[str, object] | None = None,
) -> str:
    meta = _load_metadata()
    dist_info = _dist_info_name(meta)
    target_dir = Path(metadata_directory) / dist_info
    target_dir.mkdir(parents=True, exist_ok=True)
    for fname, content in _render_metadata_files(meta).items():
        (target_dir / fname).write_bytes(content)
    return dist_info


def prepare_metadata_for_build_editable(
    metadata_directory: str,
    config_settings: dict[str, object] | None = None,
) -> str:
    return prepare_metadata_for_build_wheel(metadata_directory, config_settings)


def _write_wheel(
    wheel_directory: str,
    *,
    editable: bool,
) -> str:
    meta = _load_metadata()
    wheel_name = _wheel_filename(meta)
    dist_info = _dist_info_name(meta)
    wheel_path = Path(wheel_directory) / wheel_name

    records: list[list[str]] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if editable:
            pth_name = f"{str(meta['name']).replace('-', '_')}.pth"
            pth_bytes = (str(ROOT) + "\n").encode("utf-8")
            zf.writestr(pth_name, pth_bytes)
            records.append(_record_line(pth_name, pth_bytes))
        else:
            for arcname, src_path in _iter_package_files():
                data = src_path.read_bytes()
                zf.writestr(arcname, data)
                records.append(_record_line(arcname, data))

        for fname, content in _render_metadata_files(meta).items():
            arcname = f"{dist_info}/{fname}"
            zf.writestr(arcname, content)
            records.append(_record_line(arcname, content))

        record_arcname = f"{dist_info}/RECORD"
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        for row in records:
            writer.writerow(row)
        writer.writerow([record_arcname, "", ""])
        zf.writestr(record_arcname, buf.getvalue().encode("utf-8"))

    return wheel_name


def build_wheel(
    wheel_directory: str,
    config_settings: dict[str, object] | None = None,
    metadata_directory: str | None = None,
) -> str:
    return _write_wheel(wheel_directory, editable=False)


def build_editable(
    wheel_directory: str,
    config_settings: dict[str, object] | None = None,
    metadata_directory: str | None = None,
) -> str:
    return _write_wheel(wheel_directory, editable=True)


def build_sdist(
    sdist_directory: str,
    config_settings: dict[str, object] | None = None,
) -> str:
    meta = _load_metadata()
    name = str(meta["name"])
    version = str(meta["version"])
    top = f"{name}-{version}"
    sdist_name = f"{top}.tar.gz"
    out_path = Path(sdist_directory) / sdist_name

    include_paths = [
        ROOT / "pyproject.toml",
        ROOT / "_buger_build.py",
    ]
    if (ROOT / "README.md").exists():
        include_paths.append(ROOT / "README.md")
    for _, pkg_file in _iter_package_files():
        include_paths.append(pkg_file)

    with tarfile.open(out_path, "w:gz") as tf:
        for src in include_paths:
            arcname = f"{top}/{src.relative_to(ROOT).as_posix()}"
            tf.add(src, arcname=arcname)
    return sdist_name
