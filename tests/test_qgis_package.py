from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import package_qgis


MODULES = ("__init__.py", "provider.py", "algorithm.py", "network.py", "raster.py", "results.py",
           "cycle_cells.py", "domain.py", "domain_algorithm.py", "domain_map.py", "mask_grid.py")
METADATA = "[general]\nname=水系检查\nversion=0.4.1-rc1\ndescription=100% local\n"
ARCHIVE = "hydro_d8-0.4.1-rc1.zip"


class QgisPackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "水系 工程"
        self.plugin = self.root / "qgis_plugin" / "hydro_d8"
        self.plugin.mkdir(parents=True)
        self.output = self.root / "打包结果"
        self.metadata = self.plugin / "metadata.txt"
        self.metadata.write_bytes(METADATA.encode("utf-8"))
        for name in MODULES:
            (self.plugin / name).write_bytes(b"raise RuntimeError('plugin executed')\n")

    def test_cli_defaults_and_output_dir_from_unrelated_cwd(self):
        script = self.root / "scripts" / "package_qgis.py"
        script.parent.mkdir()
        shutil.copyfile(package_qgis.__file__, script)
        command = [sys.executable, "-B", "-X", "utf8", str(script)]
        for args, destination in [
            ([], self.root / "dist"),
            (["--output-dir", str(self.output)], self.output),
        ]:
            with self.subTest(args=args):
                result = subprocess.run(
                    command + args, cwd=self.root.parent, capture_output=True, encoding="utf-8"
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(Path(result.stdout.strip()), destination / ARCHIVE)
                self.assertTrue(zipfile.is_zipfile(destination / ARCHIVE))

    def test_only_top_level_plugin_sources_are_included(self):
        extra = self.plugin / "helpers.py"
        extra.write_bytes("# 中文注释\n".encode("utf-8"))
        for name in (
            "__pycache__/network.cpython-312.pyc", "tests/test_network.py",
            "nested/other.py", "directory.py/file.py", "icon.svg", "data.csv",
            "metadata.txt.bak", "test_network.py", "network_test.py", "tests.py",
            "conftest.py", ".hidden.py", "~provider.py", "temp_work.py",
            "network.tmp.py", "network.py~", "network.pyc", "notes.txt",
        ):
            path = self.plugin / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"\xff")

        target = package_qgis.build_package(self.plugin, self.output)
        self.assertEqual(target, self.output / ARCHIVE)
        expected = sorted((*MODULES, "metadata.txt", "helpers.py"))
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), [f"hydro_d8/{name}" for name in expected])
            for name in expected:
                self.assertEqual(archive.read(f"hydro_d8/{name}"), (self.plugin / name).read_bytes())

    def test_rebuild_is_byte_identical_after_timestamp_changes(self):
        target = package_qgis.build_package(self.plugin, self.output)
        original = target.read_bytes()
        for path in self.plugin.iterdir():
            os.utime(path, (1_000_000_000, 1_000_000_000))
        package_qgis.build_package(self.plugin, self.output)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(self.output.iterdir()), [target])

    def test_each_required_file_is_checked_before_writing(self):
        for name in (*MODULES, "metadata.txt"):
            with self.subTest(name=name):
                path = self.plugin / name
                hidden = path.rename(path.with_suffix(".bak"))
                with self.assertRaisesRegex(ValueError, name):
                    package_qgis.build_package(self.plugin, self.output)
                hidden.rename(path)
                self.assertFalse(self.output.exists())

    def test_missing_or_unsafe_version_is_rejected(self):
        for text in (
            "[general]\n", "[other]\nversion=1", "[general]\nversion= ",
            "[DEFAULT]\nversion=1\n[general]\n",
            "[general]\nversion=../bad", "[general]\nversion=1\\bad",
        ):
            with self.subTest(metadata=text):
                self.metadata.write_bytes(text.encode("utf-8"))
                with self.assertRaisesRegex(ValueError, "version"):
                    package_qgis.build_package(self.plugin, self.output)
                self.assertFalse(self.output.exists())

    def test_failed_write_preserves_previous_zip_and_leaves_no_temporary_file(self):
        target = package_qgis.build_package(self.plugin, self.output)
        original = target.read_bytes()
        with patch.object(zipfile.ZipFile, "writestr", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                package_qgis.build_package(self.plugin, self.output)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(self.output.iterdir()), [target])

    def test_invalid_utf8_and_bom_are_rejected(self):
        for path in (self.metadata, self.plugin / "network.py"):
            original = path.read_bytes()
            for prefix in (b"\xff", b"\xef\xbb\xbf"):
                with self.subTest(name=path.name, prefix=prefix):
                    path.write_bytes(prefix + original)
                    with self.assertRaisesRegex(ValueError, "UTF-8"):
                        package_qgis.build_package(self.plugin, self.output)
                    self.assertFalse(self.output.exists())
            path.write_bytes(original)

    def test_hard_links_are_excluded_and_cannot_supply_required_file(self):
        outside = self.root / "outside.py"
        outside.write_bytes(b"\xff")
        (self.plugin / "linked.py").hardlink_to(outside)
        target = package_qgis.build_package(self.plugin, self.output)
        with zipfile.ZipFile(target) as archive:
            self.assertNotIn("hydro_d8/linked.py", archive.namelist())
        provider = self.plugin / "provider.py"
        provider.unlink()
        provider.hardlink_to(outside)
        with self.assertRaisesRegex(ValueError, "provider.py"):
            package_qgis.build_package(self.plugin, self.output)

    def test_symbolic_links_and_windows_reparse_points_are_excluded(self):
        # Simulate lstat results even on Windows accounts without symlink privileges.
        links = {
            "symlink.py": SimpleNamespace(st_mode=stat.S_IFLNK, st_nlink=1),
            "reparse.py": SimpleNamespace(
                st_mode=stat.S_IFREG, st_nlink=1,
                st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
            ),
        }
        for name in links:
            (self.plugin / name).write_bytes(b"\xff")
        original_lstat = Path.lstat

        def lstat(path):
            return links.get(path.name) or original_lstat(path)

        with patch.object(Path, "lstat", lstat):
            target = package_qgis.build_package(self.plugin, self.output)
        with zipfile.ZipFile(target) as archive:
            for name in links:
                self.assertNotIn(f"hydro_d8/{name}", archive.namelist())


if __name__ == "__main__":
    unittest.main()
