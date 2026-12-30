"""Build a reproducible, locally installable hydro_d8 ZIP without loading QGIS."""

from __future__ import annotations

import argparse
import configparser
import re
import stat
import tempfile
import zipfile
from os import stat_result
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "qgis_plugin" / "hydro_d8"
REQUIRED = {
    "__init__.py",
    "metadata.txt",
    "provider.py",
    "algorithm.py",
    "network.py",
    "raster.py",
    "results.py",
    "cycle_cells.py",
    "domain.py",
    "domain_algorithm.py",
    "domain_map.py",
    "mask_grid.py",
}


def _is_module(path: Path) -> bool:
    stem = path.stem.casefold()
    return (
        path.suffix == ".py"
        and stem.isidentifier()
        and stem not in {"test", "tests", "conftest", "tmp", "temp", "backup"}
        and not stem.startswith(("test_", "tests_", "tmp_", "temp_", "backup_"))
        and not stem.endswith(("_test", "_tests", "_tmp", "_temp", "_backup", "_bak"))
    )


def _is_reparse_point(info: stat_result) -> bool:
    # Windows junctions are not necessarily reported as symbolic links.
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _read_files(plugin_dir: Path) -> dict[str, bytes]:
    for directory in (plugin_dir.parent, plugin_dir):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
            raise ValueError(f"Expected a non-linked plugin directory: {directory}")

    files = {}
    for path in sorted(plugin_dir.iterdir(), key=lambda p: p.name):
        if path.name != "metadata.txt" and not _is_module(path):
            continue
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or _is_reparse_point(info):
            continue
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path.name}: expected UTF-8") from exc
        if text.startswith("\ufeff"):
            raise ValueError(f"{path.name}: expected UTF-8 without BOM")
        files[path.name] = data

    missing = REQUIRED - files.keys()
    if missing:
        raise ValueError(f"Missing required files: {', '.join(sorted(missing))}")
    return files


def _version(metadata: bytes) -> str:
    # Require a local [general] version, not one inherited from [DEFAULT].
    config = configparser.ConfigParser(interpolation=None, default_section="")
    config.read_string(metadata.decode("utf-8"), source="metadata.txt")
    version = config.get("general", "version", fallback="").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version):
        raise ValueError("metadata.txt: missing or invalid [general] version")
    return version


def build_package(plugin_dir: Path, output_dir: Path) -> Path:
    files = _read_files(plugin_dir)
    version = _version(files["metadata.txt"])
    target = output_dir / f"hydro_d8-{version}.zip"
    output_dir.mkdir(parents=True, exist_ok=True)

    # Publish only a complete archive, even when replacing an earlier build.
    temporary = tempfile.NamedTemporaryFile(dir=output_dir, suffix=".tmp", delete=False)
    try:
        with temporary, zipfile.ZipFile(temporary, "w") as archive:
            for name, data in files.items():
                entry = zipfile.ZipInfo(f"hydro_d8/{name}", (1980, 1, 1, 0, 0, 0))
                entry.create_system = 3  # Unix, independent of the build host.
                entry.external_attr = (stat.S_IFREG | 0o644) << 16
                archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)
        Path(temporary.name).replace(target)
    finally:
        Path(temporary.name).unlink(missing_ok=True)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=ROOT / "dist",
        help="ZIP destination (default: repository dist/)",
    )
    args = parser.parse_args()
    try:
        target = build_package(PLUGIN_DIR, args.output_dir)
    except (OSError, ValueError, configparser.Error) as exc:
        parser.error(str(exc))
    print(target)


if __name__ == "__main__":
    main()
