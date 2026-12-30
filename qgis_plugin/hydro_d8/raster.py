"""GDAL window access and centre-based study area selection."""

from __future__ import annotations

import math
import os
from collections import OrderedDict

import numpy as np
from osgeo import gdal, ogr, osr

from .network import AuditCancelled, AuditError, BLOCK_SIZE, MAX_WINDOW, StudyArea


class RasterGrid:
    """Cache small blocks, bounding combined value and mask storage per raster."""

    BLOCK = BLOCK_SIZE
    CACHE_BYTES = 16 * 1024 * 1024

    def __init__(self, path):
        self.path = os.fspath(path)
        self.blocks_read = self.pixels_read = 0
        self.cache_bytes = 0
        self._cache = OrderedDict()

    def __enter__(self):
        self._ds = gdal.OpenEx(
            self.path, gdal.OF_RASTER | gdal.OF_READONLY, allowed_drivers=["AAIGrid", "GTiff"]
        )
        try:
            if not self._ds or self._ds.RasterCount != 1:
                raise AuditError("请选择本地单波段 ASC 或 GeoTIFF 文件。")
            self.width = self._ds.RasterXSize
            self.height = self._ds.RasterYSize
            self.transform = self._ds.GetGeoTransform(can_return_null=True)
            gt = self.transform
            if (not gt or not all(map(math.isfinite, gt)) or gt[2] or gt[4]
                    or gt[1] <= 0 or gt[5] >= 0):
                raise AuditError("需要有地理定位、北向朝上的规则栅格。")
            self.crs_wkt = self._ds.GetProjectionRef()
            self._band = self._ds.GetRasterBand(1)
            if gdal.DataTypeIsComplex(self._band.DataType):
                raise AuditError("不支持复数栅格。")
            self.nodata = self._band.GetNoDataValue()
            flags = self._band.GetMaskFlags()
            self._mask = None if flags & (gdal.GMF_ALL_VALID | gdal.GMF_NODATA) else self._band.GetMaskBand()
            return self
        except Exception:
            self.close()
            raise

    def close(self):
        self._cache.clear()
        self.cache_bytes = 0
        self._mask = self._band = self._ds = None

    def __exit__(self, *args):
        self.close()

    def _read(self, top, left):
        w = min(self.BLOCK, self.width - left)
        h = min(self.BLOCK, self.height - top)
        values = self._band.ReadAsArray(left, top, w, h)
        if values is None:
            raise AuditError(f"流域数据块读取失败，起始行列为 {top}, {left}。")
        if self._mask is not None:
            mask = self._mask.ReadAsArray(left, top, w, h)
            if mask is None:
                raise AuditError("栅格掩膜读取失败。")
            missing = mask == 0
        else:
            missing = np.zeros(values.shape, dtype=bool)
        if self.nodata is not None:
            missing |= np.isnan(values) if math.isnan(self.nodata) else values == self.nodata
        self.blocks_read += 1
        self.pixels_read += w * h
        return values, missing

    def value(self, cell):
        row, col = divmod(cell, self.width)
        if not 0 <= row < self.height:
            raise AuditError("行列号超出栅格范围。")
        top = row - row % self.BLOCK
        left = col - col % self.BLOCK
        key = (top, left)
        block = self._cache.get(key)
        if block is None:
            block = self._read(top, left)
            self._cache[key] = block
            self.cache_bytes += sum(array.nbytes for array in block)
            while self.cache_bytes > self.CACHE_BYTES:
                _, dropped = self._cache.popitem(last=False)
                self.cache_bytes -= sum(array.nbytes for array in dropped)
        else:
            self._cache.move_to_end(key)
        values, missing = block
        idx = row - top, col - left
        return None if missing[idx] else values[idx].item()

    def center(self, cell):
        row, col = divmod(cell, self.width)
        x, dx, _, y, _, dy = self.transform
        return x + (col + 0.5) * dx, y + (row + 0.5) * dy

    def index(self, x, y):
        left, dx, _, top, _, dy = self.transform
        col, row = math.floor((x-left)/dx), math.floor((y-top)/dy)
        if not (0 <= row < self.height and 0 <= col < self.width):
            raise AuditError("已知出口位于栅格范围之外，请检查坐标系。")
        return row * self.width + col


def aligned(flow, stream, label="河道"):
    """Compare both corners in pixel units, allowing ASCII header round-off."""
    if (flow.width, flow.height) != (stream.width, stream.height):
        raise AuditError(f"流向与{label}栅格行列数不一致。")
    for axis, size in ((0, flow.width), (3, flow.height)):
        spacing = 1 if axis == 0 else 5
        a, b = flow.transform, stream.transform
        for n in (0, size):
            error = abs((a[axis] - b[axis]) + n * (a[spacing] - b[spacing]))
            if error > abs(a[spacing]) * 1e-6:
                raise AuditError(f"流向与{label}网格错位，不能合并诊断。")
    if flow.crs_wkt and stream.crs_wkt:
        if not osr.SpatialReference(flow.crs_wkt).IsSame(osr.SpatialReference(stream.crs_wkt)):
            raise AuditError(f"流向与{label}坐标系不一致。")


def _polygon_parts(geometry):
    kind = ogr.GT_Flatten(geometry.GetGeometryType())
    if kind == ogr.wkbPolygon and not geometry.IsEmpty():
        yield geometry
    elif kind in (ogr.wkbGeometryCollection, ogr.wkbMultiPolygon):
        for part in geometry:
            yield from _polygon_parts(part)


def _burn(grid, area, shapes, cancelled):
    """Rasterize only the clipped bounding window, preserving polygon holes."""
    x, dx, _, y, _, dy = grid.transform
    mem = ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")
    source = mem.CreateDataSource("")
    srs = osr.SpatialReference(grid.crs_wkt) if grid.crs_wkt else None
    if srs:
        # QGIS geometries and the affine transform both use x,y even for EPSG:4326.
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    layer = source.CreateLayer("scope", srs=srs, geom_type=ogr.wkbPolygon)
    for geom in shapes:
        if cancelled():
            raise AuditCancelled()
        for part in _polygon_parts(geom):
            f = ogr.Feature(layer.GetLayerDefn())
            f.SetGeometry(part)
            if layer.CreateFeature(f) != 0:
                raise AuditError("无法准备研究范围。")
    dst = gdal.GetDriverByName("MEM").Create("", area.width, area.height, 1, gdal.GDT_Byte)
    dst.SetGeoTransform((x + area.col*dx, dx, 0, y + area.row*dy, 0, dy))
    if srs:
        dst.SetSpatialRef(srs)
    if gdal.RasterizeLayer(dst, [1], layer, burn_values=[1], options=["ALL_TOUCHED=FALSE"]) != 0:
        raise AuditError("无法按像元中心生成研究范围。")
    return dst.GetRasterBand(1).ReadAsArray().astype(bool)


def rasterize_scope(grid, geometries, cancelled=lambda: False):
    """Accept polygon geometries in grid coordinates; repair only in memory."""
    raw, clean = [], []
    repaired = 0
    x, dx, _, y, _, dy = grid.transform
    r0, c0, r1, c1 = grid.height, grid.width, 0, 0
    for geom in geometries:
        if cancelled():
            raise AuditCancelled()
        if not geom or geom.IsEmpty():
            raise AuditError("范围含空几何，请先修复或移除。")
        xmin, xmax, ymin, ymax = geom.GetEnvelope()
        if not all(map(math.isfinite, (xmin, xmax, ymin, ymax))):
            raise AuditError("范围坐标无效，请检查坐标系。")
        bounds = (math.floor((ymax-y)/dy), math.floor((xmin-x)/dx),
                  math.ceil((ymin-y)/dy), math.ceil((xmax-x)/dx))
        if bounds[0] >= grid.height or bounds[1] >= grid.width or bounds[2] <= 0 or bounds[3] <= 0:
            continue
        r0, c0 = min(r0, bounds[0]), min(c0, bounds[1])
        r1, c1 = max(r1, bounds[2]), max(c1, bounds[3])
        raw.append(geom)
        # GEOS reports the same invalidity we explicitly count and show to the user.
        with gdal.quiet_errors():
            valid = geom.IsValid()
        if not valid:
            geom = geom.MakeValid()
            if not geom or not geom.IsValid() or not any(_polygon_parts(geom)):
                raise AuditError("研究范围无法修复为有效的面。")
            repaired += 1
        clean.append(geom)
    r0, c0 = max(0, r0), max(0, c0)
    r1, c1 = min(grid.height, r1), min(grid.width, c1)
    if not clean or r0 >= r1 or c0 >= c1:
        raise AuditError("范围为空或与流向栅格无交集。")
    area = StudyArea(r0, c0, r1-r0, c1-c0)
    if area.height * area.width > MAX_WINDOW:
        raise AuditError("范围外包窗口超过上限，请缩小或分区检查。")
    mask = _burn(grid, area, clean, cancelled)
    changed = 0
    if repaired:
        changed = int(np.count_nonzero(mask != _burn(grid, area, raw, cancelled)))
    if not mask.any():
        raise AuditError("范围内没有栅格中心。")
    info = {"repaired": repaired, "changed_cells": changed}
    return StudyArea(r0, c0, area.height, area.width, mask), info
