"""Use the GDAL shipped with QGIS. Desktop-only environments can skip this suite."""

import tempfile
import unittest
from pathlib import Path

import numpy as np

try:
    from osgeo import gdal, ogr, osr
except ImportError:
    gdal = None

if gdal is not None:
    from qgis_plugin.hydro_d8.network import AuditError, audit_network
    from qgis_plugin.hydro_d8.raster import RasterGrid, rasterize_scope, aligned

GEO = (0.0, 1.0, 0.0, 5.0, 0.0, -1.0)


@unittest.skipIf(gdal is None, "Run with QGIS Python for GDAL coverage")
class RasterTests(unittest.TestCase):
    def setUp(self):
        gdal.UseExceptions()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.dataset = self.make_grid("测试", np.ones((5, 5), dtype=np.int32))

    def make_grid(self, name, data, gt=GEO, crs=4326, nodata=-9999):
        path = self.folder / (name + ".tif")
        with gdal.GetDriverByName("GTiff").Create(
            str(path), data.shape[1], data.shape[0], 1, gdal.GDT_Float64
        ) as ds:
            ds.SetGeoTransform(gt)
            if crs:
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(crs)
                ds.SetSpatialRef(srs)
            band = ds.GetRasterBand(1)
            band.SetNoDataValue(nodata)
            band.WriteArray(data)
        return path

    def test_lazy_blocks_nodata_and_global_pixel_centers(self):
        data = np.zeros((301, 501))
        data[126, 127] = 1
        data[126, 128] = 16
        data[300, 500] = -9999
        path = self.make_grid("tile", data)
        with RasterGrid(path) as grid:
            self.assertEqual(grid.blocks_read, 0)
            self.assertIsNone(grid.value(301*501-1))
            self.assertEqual(grid.value(126*501+128), 16)
            self.assertEqual(grid.center(501+2), (2.5, 3.5))
            self.assertEqual(grid.index(2.5, 3.5), 503)
            self.assertEqual(grid.value(0), 0)
            self.assertLess(grid.pixels_read, data.size)
            with self.assertRaises(AuditError):
                grid.index(-0.01, 0.1)
        path.rename(self.folder / "closed.tif")

    def test_declared_nodata_has_priority_over_zero_and_mask_is_respected(self):
        t = self.make_grid("mask", np.array([[1, 0, 1, 16]]), nodata=0)
        with RasterGrid(t) as grid:
            self.assertIsNone(grid.value(1))
            self.assertEqual(audit_network(grid).counts, {"cycle": 2, "nodata": 1})
        with gdal.Open(str(t), gdal.GA_Update) as ds:
            ds.GetRasterBand(1).CreateMaskBand(gdal.GMF_PER_DATASET)
            ds.GetRasterBand(1).GetMaskBand().WriteArray(np.array([[255,255,255,0]], dtype=np.uint8))
        with RasterGrid(t) as grid:
            self.assertIsNone(grid.value(3))
            self.assertIsNone(grid.value(1))

    def test_alignment_rejects_shift_and_crs_mismatch(self):
        data = np.ones((5,5))
        good = self.make_grid("good", data, gt=(0, 1+1e-13, 0, 5, 0, -1))
        shift = self.make_grid("shift", data, gt=(0.25,1,0,5,0,-1))
        crs = self.make_grid("crs", data, crs=3857)
        with RasterGrid(self.dataset) as f, RasterGrid(good) as s:
            aligned(f,s)
        for path in (shift, crs):
            with RasterGrid(self.dataset) as f, RasterGrid(path) as s:
                with self.assertRaises(AuditError):
                    aligned(f,s)

    def test_multipart_holes_and_overlapping_polygons(self):
        square = ogr.CreateGeometryFromWkt(
            "POLYGON ((0 0,4 0,4 4,0 4,0 0),(1 1,1 3,3 3,3 1,1 1))"
        )
        other = ogr.CreateGeometryFromWkt(
            "MULTIPOLYGON (((4 4,5 4,5 5,4 5,4 4)),((0 4,1 4,1 5,0 5,0 4)))"
        )
        with RasterGrid(self.dataset) as f:
            area, info = rasterize_scope(f,[square,other,square])
            selected = set(area.cells(f.width))
            self.assertEqual(len(selected), 14)
            self.assertIn(4,selected)
            self.assertNotIn(12,selected)
            self.assertEqual(info["repaired"], 0)

    def test_burn_respects_xy_even_when_wgs84_lists_latitude_first(self):
        shape = ogr.CreateGeometryFromWkt(
            "POLYGON ((0.2 4.2,1.8 4.2,1.8 4.8,0.2 4.8,0.2 4.2))"
        )
        with RasterGrid(self.dataset) as f:
            area, info = rasterize_scope(f, [shape])
            self.assertEqual(list(area.cells(5)), [0, 1])

    def test_repairs_are_in_memory_and_empty_scope_is_rejected(self):
        bow = ogr.CreateGeometryFromWkt("POLYGON ((0 0,4 4,0 4,4 0,0 0))")
        before = bow.ExportToWkb()
        far = ogr.CreateGeometryFromWkt("POLYGON ((8 0,9 0,9 1,8 1,8 0))")
        with RasterGrid(self.dataset) as f:
            area, info = rasterize_scope(f,[bow])
            self.assertEqual(info["repaired"], 1)
            self.assertGreater(len(list(area.cells(5))),0)
            self.assertEqual(bow.ExportToWkb(), before)
            for polygons in ([], [far]):
                with self.assertRaises(AuditError):
                    rasterize_scope(f, polygons)

    def test_tiny_fractional_codes_are_not_coerced_to_d8(self):
        path = self.make_grid("fractional", np.array([[1.02,2,0]]), crs=None)
        with RasterGrid(path) as grid:
            self.assertFalse(grid.crs_wkt)
            self.assertEqual(audit_network(grid).counts["invalid"],1)

    def test_wide_study_area_reads_each_empty_tile_once(self):
        path = self.make_grid("strip", np.full((128, 33*128), -9999))
        with RasterGrid(path) as grid:
            report = audit_network(grid)
            self.assertEqual(report.excluded, 128*33*128)
            self.assertEqual(grid.blocks_read, 33)

    def test_repeated_long_eastbound_paths_do_not_evict_their_next_row(self):
        values = np.ones((128, 33 * 128))
        path = self.make_grid("east", values)
        with RasterGrid(path) as grid:
            report = audit_network(grid)
            self.assertEqual(report.counts["edge"], values.size)
            self.assertEqual(grid.blocks_read, 33)
            self.assertLessEqual(grid.cache_bytes, grid.CACHE_BYTES)

    def test_cached_values_and_missing_masks_share_one_byte_limit(self):
        with RasterGrid(self.make_grid("budget", np.ones((128, 512)))) as grid:
            grid.CACHE_BYTES = 128 * 128 * 9
            for col in (0, 128, 256, 384, 0):
                self.assertEqual(grid.value(col), 1)
                self.assertLessEqual(grid.cache_bytes, grid.CACHE_BYTES)
            self.assertEqual(grid.blocks_read, 5)
        self.assertEqual(grid.cache_bytes, 0)
