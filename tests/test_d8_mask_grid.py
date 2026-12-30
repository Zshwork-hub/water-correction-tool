"""Centre-based mask comparisons and real, temporary GDAL rasters."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from qgis_plugin.hydro_d8.mask_grid import compare_areas, mask_area
from qgis_plugin.hydro_d8.network import (
    MAX_CELLS, MAX_WINDOW, AuditCancelled, AuditError, StudyArea,
)

try:
    from osgeo import gdal, ogr, osr
except ImportError:
    gdal = None

if gdal is not None:
    from qgis_plugin.hydro_d8.raster import RasterGrid, rasterize_scope


class CompareAreaTests(unittest.TestCase):
    grid = SimpleNamespace(height=10, width=12)

    def test_offsets_holes_and_full_rectangle_on_either_side(self):
        mask = np.array([[1, 0, 1], [1, 1, 0]], dtype=bool)
        mask.setflags(write=False)
        area = StudyArea(2, 3, 2, 3, mask)
        ref = StudyArea(1, 4, 3, 2)
        diff, stats = compare_areas(area, ref, self.grid)
        self.assertEqual((diff.row, diff.col, diff.height, diff.width), (1, 3, 3, 3))
        self.assertEqual(diff.mask.dtype, np.uint8)
        np.testing.assert_array_equal(diff.mask, [[0, 2, 2], [1, 2, 3], [1, 3, 2]])
        self.assertEqual(json.loads(json.dumps(stats, allow_nan=False)), {
            "mask_only": 2, "reference_only": 4, "both": 2, "union": 8, "iou": 0.25,
        })
        reverse, stats = compare_areas(ref, area, self.grid)
        np.testing.assert_array_equal(reverse.mask, [[0, 1, 1], [2, 1, 3], [2, 3, 1]])
        self.assertEqual((stats["mask_only"], stats["reference_only"]), (4, 2))

    def test_identical_and_disjoint(self):
        area = StudyArea(7, 9, 1, 2, np.array([[True, False]]))
        same, stats = compare_areas(area, area, self.grid)
        np.testing.assert_array_equal(same.mask, [[3, 0]])
        self.assertEqual(stats["iou"], 1.0)
        diff, stats = compare_areas(area, StudyArea(9, 11, 1, 1), self.grid)
        np.testing.assert_array_equal(diff.mask, [[1, 0, 0], [0, 0, 0], [0, 0, 2]])
        self.assertEqual((stats["both"], stats["union"], stats["iou"]), (0, 2, 0.0))

    def test_empty_intersection_is_distinct_from_empty_union(self):
        empty = StudyArea(0, 0, 1, 1, np.array([[False]]))
        diff, stats = compare_areas(empty, StudyArea(0, 0, 1, 1), self.grid)
        self.assertEqual((diff.mask.item(), stats["iou"]), (2, 0.0))
        with self.assertRaises(AuditError):
            compare_areas(empty, empty, self.grid)

    def test_bad_windows_and_oversized_combined_window(self):
        area = StudyArea(0, 0, 1, 1)
        for bad in (StudyArea(-1, 0, 1, 1), StudyArea(9, 11, 2, 1),
                    StudyArea(0, 0, 1, 2, np.ones((1, 1), dtype=bool))):
            with self.subTest(bad=bad), self.assertRaises(AuditError):
                compare_areas(area, bad, self.grid)
        grid = SimpleNamespace(width=MAX_WINDOW + 1, height=1)
        with self.assertRaisesRegex(AuditError, "上限"):
            compare_areas(area, StudyArea(0, MAX_WINDOW, 1, 1), grid)


GEO = (100, 2, 0, 200, 0, -3)


@unittest.skipIf(gdal is None, "Run with QGIS Python for GDAL coverage")
class MaskGridTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(gdal.ExceptionMgr())
        self.enterContext(osr.ExceptionMgr())
        self.enterContext(ogr.ExceptionMgr())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.flow = self.make_grid("流向", np.ones((5, 6)))

    def make_grid(self, name, values, gt=GEO, crs=4326, nodata=-9999, valid=None):
        path = self.folder / (name + ".tif")
        values = np.asarray(values, dtype=np.float64)
        with gdal.GetDriverByName("GTiff").Create(
            str(path), values.shape[1], values.shape[0], 1, gdal.GDT_Float64
        ) as ds:
            ds.SetGeoTransform(gt)
            if crs:
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(crs)
                ds.SetSpatialRef(srs)
            band = ds.GetRasterBand(1)
            band.SetNoDataValue(nodata)
            band.WriteArray(values)
            if valid is not None:
                band.CreateMaskBand(gdal.GMF_PER_DATASET)
                band.GetMaskBand().WriteArray(np.asarray(valid, dtype=np.uint8) * 255)
        return path

    def test_rounded_subwindow_at_south_east_edge_and_centre_hole(self):
        gt = (106 - 1e-12, 2 + 1e-12, 0, 194 + 1e-12, 0, -3)
        path = self.make_grid("窗口", [[1, 1, 1], [1, 0, 1], [-9999, 2, 1 + 1e-9]], gt)
        with RasterGrid(self.flow) as grid, RasterGrid(path) as mask:
            area, stats = mask_area(grid, mask)
            self.assertEqual((area.row, area.col, area.height, area.width), (2, 3, 3, 3))
            self.assertEqual(area.mask.dtype, np.bool_)
            self.assertEqual(list(area.cells(grid.width)), [15, 16, 17, 21, 23])
            self.assertEqual(stats["offset"], [2, 3])
            expected = dict(active=5, zeros=1, ones=5, other=2, missing=1)
            for key, value in expected.items():
                self.assertIs(type(stats[key]), int)
                self.assertEqual(stats[key], value)
            json.dumps(stats, allow_nan=False)
            valid, stats = mask_area(grid, mask, mode="valid")
            self.assertEqual(stats["active"], 8)
            self.assertTrue(valid.contains(22, grid.width))
            self.assertFalse(valid.contains(27, grid.width))
            self.assertEqual(grid.pixels_read, 0)

    def test_nodata_and_band_mask_are_combined_before_value_checks(self):
        path = self.make_grid("flags", [[0, 1, 1, np.nan, np.inf, 0, -7]], nodata=0,
                              valid=[[1, 1, 0, 0, 0, 0, 1]])
        flow = self.make_grid("wide", np.ones((1, 7)))
        with RasterGrid(flow) as grid:
            area, stats = mask_area(grid, path, "valid")
            np.testing.assert_array_equal(area.mask, [[0, 1, 0, 0, 0, 0, 1]])
            self.assertEqual((stats["missing"], stats["zeros"], stats["ones"]), (5, 0, 1))
        path.rename(self.folder / "closed.tif")

    def test_ascii_valid_cells_match_polygon_with_hole(self):
        flow = self.make_grid("square", np.ones((5, 6)), (0, 1, 0, 5, 0, -1), crs=None)
        values = np.zeros((3, 3))
        values[1, 1] = 1
        src = self.make_grid("hole", values, (1, 1, 0, 4, 0, -1), crs=None, nodata=1)
        path = self.folder / "mask.asc"
        with gdal.Open(str(src)) as ds:
            gdal.GetDriverByName("AAIGrid").CreateCopy(str(path), ds).Close()
        polygon = ogr.CreateGeometryFromWkt(
            "POLYGON ((1 1,4 1,4 4,1 4,1 1),(2 2,2 3,3 3,3 2,2 2))"
        )
        with RasterGrid(flow) as grid:
            area, counts = mask_area(grid, path, "valid")
            self.assertEqual((counts["zeros"], counts["ones"], counts["missing"]), (8, 0, 1))
            ref, _ = rasterize_scope(grid, [polygon])
            diff, stats = compare_areas(area, ref, grid)
            self.assertEqual((stats["both"], stats["iou"]), (8, 1.0))
            np.testing.assert_array_equal(diff.mask, [[3, 3, 3], [3, 0, 3], [3, 3, 3]])

    def test_declared_nan_and_undeclared_nonfinite(self):
        with RasterGrid(self.flow) as grid:
            path = self.make_grid("nodata", [[1, np.nan]], nodata=np.nan)
            self.assertEqual(mask_area(grid, path)[1]["missing"], 1)
            for i, value in enumerate((np.nan, np.inf, -np.inf)):
                path = self.make_grid(f"bad{i}", [[1, value]])
                for mode in ("one", "valid"):
                    with self.subTest(value=value, mode=mode), self.assertRaisesRegex(
                        AuditError, "非有限"
                    ):
                        mask_area(grid, path, mode)

    def test_zero_is_valid_but_never_one_and_empty_is_rejected(self):
        zeros = self.make_grid("zero", np.zeros((5, 6)), crs=None)
        empty = self.make_grid("empty", [[-9999]])
        with RasterGrid(self.flow) as grid:
            area, stats = mask_area(grid, zeros, "valid")
            self.assertTrue(area.mask.all())
            self.assertEqual((stats["offset"], stats["active"], stats["zeros"]), ([0, 0], 30, 30))
            for path, mode in ((zeros, "one"), (empty, "valid"), (empty, "one"), (zeros, "all")):
                with self.subTest(path=path, mode=mode), self.assertRaises(AuditError):
                    mask_area(grid, path, mode)

    def test_alignment_rejects_half_cells_overhang_and_different_crs(self):
        with RasterGrid(self.flow) as grid:
            for x, y in ((99, 200), (100, 201.5), (101, 200), (100, 198.5),
                         (98, 200), (100, 203), (110, 200), (100, 188)):
                path = self.make_grid("shift", np.ones((2, 2)), (x, 2, 0, y, 0, -3))
                with self.subTest(x=x, y=y), self.assertRaises(AuditError):
                    mask_area(grid, path)
            crs = self.make_grid("crs", [[1]], crs=3857)
            with self.assertRaisesRegex(AuditError, "坐标系"):
                mask_area(grid, crs)

    def test_near_and_far_edges_use_pixel_tolerance_on_both_axes(self):
        with RasterGrid(self.flow) as grid:
            data = np.ones((5, 6))
            near = self.make_grid("near", data, (100 - 1e-6, 2, 0, 200 + 1e-6, 0, -3))
            self.assertEqual(mask_area(grid, near)[1]["offset"], [0, 0])
            for gt in ((100 - 3e-6, 2, 0, 200, 0, -3),
                       (100, 2 + 5e-7, 0, 200, 0, -3),
                       (100, 2, 0, 200, 0, -3 - 7e-7),
                       (100 + 1e-6, 2 + 2e-7, 0, 200, 0, -3)):
                path = self.make_grid("drift", data, gt)
                with self.subTest(gt=gt), self.assertRaises(AuditError):
                    mask_area(grid, path)

    def test_cancelled_before_opening_mask(self):
        with RasterGrid(self.flow) as grid, self.assertRaises(AuditCancelled):
            mask_area(grid, self.folder / "not-opened.tif", cancelled=lambda: True)

    def test_partial_blocks_and_cancellation(self):
        data = np.zeros((129, 131))
        data[127:, 127:] = 1
        path = self.make_grid("blocks", data)
        with RasterGrid(path) as grid, RasterGrid(path) as mask:
            for limit in (0, 1):
                with self.assertRaises(AuditCancelled):
                    mask_area(grid, mask, cancelled=lambda: mask.blocks_read >= limit)
                self.assertEqual(mask.blocks_read, limit)
            area, stats = mask_area(grid, mask)
            np.testing.assert_array_equal(area.mask, data)
            self.assertEqual((mask.blocks_read, stats["active"]), (5, 8))

    def test_window_limit_before_read_and_active_limit_by_mode(self):
        flow = self.folder / "big.tif"
        width = 2000
        with gdal.GetDriverByName("GTiff").Create(
            str(flow), width, MAX_WINDOW // width + 1, 1, gdal.GDT_Byte
        ) as ds:
            ds.SetGeoTransform(GEO)
        data = np.zeros((MAX_CELLS // width + 1, width))
        data.flat[:MAX_CELLS] = 1
        path = self.make_grid("budget", data)
        with RasterGrid(flow) as grid:
            with self.assertRaisesRegex(AuditError, "上限"):
                mask_area(grid, grid)
            self.assertEqual(grid.blocks_read, 0)
            self.assertEqual(mask_area(grid, path)[1]["active"], MAX_CELLS)
            with self.assertRaisesRegex(AuditError, "上限"):
                mask_area(grid, path, "valid")
