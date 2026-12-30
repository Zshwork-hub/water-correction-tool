"""QGIS layers and spatial statistics for the D8 computation domain."""

from collections import Counter
import math

import numpy as np
from osgeo import gdal, ogr
from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    Qgis, QgsCategorizedSymbolRenderer, QgsDistanceArea, QgsFillSymbol, QgsGeometry,
    QgsMarkerSymbol, QgsPointXY, QgsRendererCategory, QgsUnitTypes,
)

from .network import AuditCancelled, AuditError, D8

NAMES = {
    "scope_exit": "首次离开有效域", "edge": "离开流向栅格", "outlet": "编码终点",
    "inland": "内流终点", "coastal": "海侧终点", "cycle": "域内闭环", "zero": "0 值待核实",
    "minus_one": "-1 值待核实", "invalid": "非法编码", "nodata": "流向缺测格",
    "missing": "起点缺流向",
}
COLORS = {
    "scope_exit": "#ae5722", "edge": "#a87812", "cycle": "#7c49a4", "reentry": "#6350ab",
    "outlet": "#197595", "coastal": "#00868c", "inland": "#3463a0", "zero": "#bb6a0a",
    "minus_one": "#b75527", "invalid": "#b82337", "missing": "#555963",
    "nodata": "#7e6773", "reached": "#248468", "mask_only": "#2879cc",
    "reference_only": "#d74a35",
}
EXTRA = {"mask_only": "仅计算域", "reference_only": "仅参考范围", "reached": "可达目标"}
BEYOND = {**NAMES, "reentry": "重新入域", "unchecked": "未追踪", "cycle": "域外闭环",
          "nodata": "遇到缺测"}
INT, TEXT, REAL = QMetaType.Type.Int, QMetaType.Type.QString, QMetaType.Type.Double
KEYS = [("category", TEXT), ("label", TEXT), ("starts", INT)]
SITE_FIELDS = [("site_id", INT), *KEYS, ("area_km2", REAL),
               ("row0", INT), ("col0", INT), ("code", TEXT), ("n_cells", INT),
               ("next_row", INT), ("next_col", INT), ("external", TEXT), ("beyond", TEXT),
               ("back_row", INT), ("back_col", INT), ("reached", INT), ("display", TEXT)]
ZONE_FIELDS = [("site_id", INT), *KEYS, ("reached", INT), ("display", TEXT)]
SUMMARY_FIELDS = [*KEYS, ("locations", INT), ("area_km2", REAL), ("reached", INT)]

ALIASES = {
    "site_id": "位置编号", "area_km2": "起点覆盖面积 (km²)",
    "next_row": "下一格行号", "next_col": "下一格列号",
    "external": "域外代码", "beyond": "域外去向", "back_row": "首次回流行",
    "back_col": "首次回流列", "reached": "可达目标起点数", "display": "显示分组",
}


def style_domain(layer, key):
    if key == "DIFF":
        items = {"mask_only": EXTRA["mask_only"], "reference_only": EXTRA["reference_only"]}
    else:
        items = dict(NAMES)
        items["reentry"] = "离域后再入域"
        if key == "ZONES":
            items["reached"] = EXTRA["reached"]
    field = "category" if key == "DIFF" else "display"
    present = layer.uniqueValues(layer.fields().indexOf(field))
    categories = []
    for category, title in items.items():
        if category not in present:
            continue
        color = COLORS[category]
        if key == "SITES":
            symbol = QgsMarkerSymbol.createSimple({
                "name": "circle", "size": "3.2", "color": color, "outline_color": "#ffffff",
                "outline_width": "0.32",
            })
        else:
            symbol = QgsFillSymbol.createSimple({
                "color": color, "outline_color": color, "outline_width": "0.18",
            })
            symbol.setOpacity(.68 if key == "DIFF" else .39)
        categories.append(QgsRendererCategory(category, symbol, title))
    layer.setRenderer(QgsCategorizedSymbolRenderer(field, categories))
    layer.setDisplayExpression("concat(label,' · ',starts,' 格')")


def _row_areas(grid, area, crs, context, cancelled):
    """Surface areas for geographic rows; projected areas in the native grid plane."""
    if not crs.isValid():
        return None, "unknown"
    x, dx, _, y, _, dy = grid.transform
    unit = crs.mapUnits()
    if not crs.isGeographic():
        if unit in (Qgis.DistanceUnit.Unknown, Qgis.DistanceUnit.Degrees):
            return None, "unknown"
        factor = QgsUnitTypes.fromUnitToUnitFactor(unit, Qgis.DistanceUnit.Meters)
        return np.full(area.height, abs(dx*dy)*(factor/1000)**2), "projected_plane"
    if unit != Qgis.DistanceUnit.Degrees:
        return None, "unknown"
    calc = QgsDistanceArea()
    calc.setSourceCrs(crs, context.transformContext())
    if not crs.ellipsoidAcronym() or not calc.setEllipsoid(crs.ellipsoidAcronym()):
        return None, "unknown"
    rows = np.empty(area.height, dtype=float)
    x += area.col * dx
    for i in range(area.height):
        if i % 128 == 0 and cancelled():
            raise AuditCancelled()
        top = y + (area.row+i)*dy
        if top > 90.00000001 or top+dy < -90.00000001 or dx >= 180:
            raise AuditError("经纬度范围异常，请检查实际栅格坐标系。")
        poly = [QgsPointXY(x, top), QgsPointXY(x+dx, top),
                QgsPointXY(x+dx, top+dy), QgsPointXY(x, top+dy)]
        rows[i] = abs(calc.measurePolygon(poly)) / 1e6
        if not math.isfinite(rows[i]) or rows[i] <= 0:
            raise AuditError("无法在该坐标系中计算格网面积。")
    return rows, "ellipsoid_by_row"


def domain_metrics(grid, area, result, target, crs, context, cancelled):
    weights, method = _row_areas(grid, area, crs, context, cancelled)
    site_areas = None
    by_kind = None
    total = None
    if weights is not None:
        site_areas = np.bincount(
            result.labels.ravel(), weights=np.broadcast_to(weights[:, None], result.labels.shape).ravel(),
            minlength=len(result.sites)+1)
        total = float(site_areas[1:].sum())
        by_kind = {k: 0.0 for k in NAMES}
        for k, site in enumerate(result.sites, 1):
            by_kind[site.kind] += float(site_areas[k])
    target_info = None
    if target is not None:
        row, col = divmod(target, grid.width)
        n = int(result.reached.sum())
        km2 = None if weights is None else float(np.dot(result.reached.sum(axis=1), weights))
        target_info = {
            "row0": row, "col0": col, "reached": n,
            "cell_fraction": n / sum(result.counts.values()),
            "area_km2": km2, "area_fraction": km2 / total if total else None,
        }
    sites = Counter(s.kind for s in result.sites)
    external = Counter()
    external_starts = Counter()
    for site in result.sites:
        if site.external:
            external[site.external] += 1
            external_starts[site.external] += site.affected
    metrics = {
        "counts": {k: result.counts[k] for k in NAMES},
        "locations": {k: sites[k] for k in NAMES}, "labels": NAMES,
        "area_km2": total, "area_method": method, "area_by_category_km2": by_kind,
        "target": target_info, "outside_visited": result.outside_visited,
        "external_sites": dict(external), "external_starts": dict(external_starts),
        "reentry_starts": external_starts["reentry"],
    }
    return metrics, site_areas


def site_rows(grid, result, site_areas):
    for k, site in enumerate(result.sites, 1):
        r, c = divmod(site.cell, grid.width)
        nr, nc = br, bc = None, None
        value = grid.value(site.cell)
        if site.kind in {"scope_exit", "edge", "nodata"}:
            dr, dc = D8[value]
            nr, nc = r+dr, c+dc
        if site.return_cell is not None:
            br, bc = divmod(site.return_cell, grid.width)
        attrs = [k, site.kind, NAMES[site.kind], site.affected,
                 None if site_areas is None else float(site_areas[k]),
                 r, c, None if value is None else str(value), site.length or None, nr, nc,
                 site.external, BEYOND.get(site.external), br, bc, site.reached,
                 "reentry" if site.external == "reentry" else site.kind]
        yield attrs, QgsGeometry.fromPointXY(QgsPointXY(*grid.center(site.cell)))


def summary_rows(result, metrics):
    reached = Counter()
    if result.reached is not None:
        for site in result.sites:
            reached[site.kind] += site.reached
    areas = metrics["area_by_category_km2"]
    for key, label in NAMES.items():
        yield [key, label, result.counts[key], metrics["locations"][key],
               areas[key] if areas else None,
               reached[key] if result.reached is not None else None], None


def _polygons(grid, area, labels, cancelled):
    """Polygonize 4-connected components. Diagonal neighbours can share a site ID."""
    if not labels.any():
        return
    x, dx, _, y, _, dy = grid.transform
    mem = gdal.GetDriverByName("MEM")
    data = mem.Create("", area.width, area.height, 1, gdal.GDT_Int32)
    data.SetGeoTransform((x+area.col*dx, dx, 0, y+area.row*dy, 0, dy))
    band = data.GetRasterBand(1)
    band.WriteArray(labels)
    band.SetNoDataValue(0)
    source = (ogr.GetDriverByName("MEM") or ogr.GetDriverByName("Memory")).CreateDataSource("")
    layer = source.CreateLayer("parts", geom_type=ogr.wkbPolygon)
    layer.CreateField(ogr.FieldDefn("code", ogr.OFTInteger))
    try:
        status = gdal.Polygonize(band, band.GetMaskBand(), layer, 0, [],
                                 callback=lambda *args: int(not cancelled()))
    except RuntimeError:
        if cancelled():
            raise AuditCancelled() from None
        raise
    if cancelled():
        raise AuditCancelled()
    if status:
        raise AuditError("无法生成有效域分区。")
    for i, f in enumerate(layer):
        if i % 128 == 0 and cancelled():
            raise AuditCancelled()
        code = f.GetField(0)
        geom = QgsGeometry()
        geom.fromWkb(bytes(f.GetGeometryRef().ExportToWkb()))
        if not geom.isGeosValid():
            geom = geom.makeValid()
            geom.convertGeometryCollectionToSubclass(Qgis.GeometryType.Polygon)
        if geom.isEmpty() or not geom.convertToMultiType():
            raise AuditError("影响范围几何无效。")
        count = round(geom.area() / abs(dx*dy))
        if count < 1:
            raise AuditError("分区面积与网格不一致。")
        yield code, count, geom


def zone_rows(grid, area, result, cancelled):
    # Preserve separable target and non-target parts even if the last stop is shared.
    labels = result.labels
    if result.reached is not None:
        labels = np.where(result.reached, -labels, labels)
    sizes = Counter()
    for code, count, geom in _polygons(grid, area, labels, cancelled):
        key = abs(code)
        site = result.sites[key-1]
        hit = None if result.reached is None else (count if code < 0 else 0)
        display = "reentry" if site.external == "reentry" else site.kind
        if hit:
            display = "reached"
        sizes[key] += count
        yield [key, site.kind, NAMES[site.kind], count, hit, display], geom
    if any(sizes[i] != site.affected for i, site in enumerate(result.sites, 1)):
        raise AuditError("分区格数与关键位置的上游格数不一致。")


def difference_rows(grid, area, cancelled):
    labels = area.mask.copy()
    labels[labels == 3] = 0
    count = 0
    for code, n, geom in _polygons(grid, area, labels, cancelled):
        category = {1: "mask_only", 2: "reference_only"}[code]
        count += n
        yield [category, EXTRA[category], n], geom
    if count != int(np.count_nonzero(labels)):
        raise AuditError("参考差异分区的格数与掩膜不一致。")
