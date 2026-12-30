"""Processing output contracts for the Hydro D8 network check."""

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType
from qgis.PyQt.QtGui import QColor
from qgis.core import (
    Qgis, QgsDataSourceUri, QgsFeature, QgsFeatureSink, QgsField, QgsFields, QgsGeometry,
    QgsRectangle,
    QgsProcessingLayerPostProcessorInterface,
    QgsPointXY, QgsProcessing, QgsProcessingOutputLayerDefinition, QgsProperty, QgsWkbTypes,
)

from .cycle_cells import ALIASES as CELL_ALIASES, COLUMNS as CELL_FIELDS, cycle_cells, style_cycle_cells
from .domain_map import ALIASES as DOMAIN_ALIASES, style_domain
from .network import AuditCancelled, AuditError, CONFIRMED, D8


LABELS = {
    "cycle": "进入闭环",
    "outlet": "确认终点",
    "inland": "确认内流终点",
    "coastal": "确认海侧终点",
    "zero": "0 值待核实",
    "minus_one": "-1 值待核实",
    "invalid": "非 D8 编码",
    "nodata": "流入缺测格",
    "edge": "流出栅格边界",
    "scope_exit": "在研究区边界停止",
}
INT = QMetaType.Type.Int
TEXT = QMetaType.Type.QString
CYCLE_FIELDS = [
    ("issue_id", INT), ("kind", TEXT), ("affected", INT), ("n_cells", INT),
    ("row0", INT), ("col0", INT), ("crosses", INT), ("crossed", INT), ("outside", INT),
    ("d8_path", TEXT),
]
SUMMARY_FIELDS = [("category", TEXT), ("label", TEXT), ("starts", INT), ("locations", INT)]
POINT_FIELDS = [
    ("category", TEXT), ("label", TEXT), ("row0", INT), ("col0", INT), ("starts", INT),
    ("code", TEXT),
]
ALIASES = {
    **CELL_ALIASES,
    **DOMAIN_ALIASES,
    "issue_id": "编号", "kind": "类型", "affected": "受影响起点数", "n_cells": "环长（格）",
    "row0": "行号（从 0 起）", "col0": "列号（从 0 起）", "crosses": "有路径经区外（1 是）",
    "crossed": "经区外的起点数", "outside": "区外环格数", "category": "分类代码",
    "label": "说明", "starts": "起点数", "locations": "位置数", "code": "原始编码",
    "d8_path": "D8 序列（从代表格起）",
}


class _Presentation(QgsProcessingLayerPostProcessorInterface):
    """Apply aliases in the target project without changing portable field names."""

    _pending = set()

    @classmethod
    def attach(cls, details, output):
        # SIP transfers C++ ownership, but the Python overrides need a live wrapper.
        for previous in tuple(cls._pending):
            if sip.isdeleted(previous):
                cls._pending.discard(previous)
        processor = cls(output)
        cls._pending.add(processor)
        details.setPostProcessor(processor)

    def __init__(self, output):
        super().__init__()
        self.output = output

    def postProcessLayer(self, layer, context, feedback):
        for field in layer.fields():
            if field.name() in ALIASES:
                layer.setFieldAlias(layer.fields().indexOf(field.name()), ALIASES[field.name()])
        if self.output in {"SITES", "ZONES", "DIFF"}:
            style_domain(layer, self.output)
        elif self.output == "CELLS":
            style_cycle_cells(layer)
            layer.setDisplayExpression("concat('环 ',issue_id,' · 第 ', step,' 格 · D8 ',d8)")
        elif self.output == "CYCLES":
            layer.setDisplayExpression("'闭环 ' || issue_id || ' · 影响 ' || affected || ' 格'")
            symbol = layer.renderer().symbol() if hasattr(layer.renderer(), "symbol") else None
            if symbol:
                symbol.setColor(QColor(198, 53, 36, 185))
        elif self.output == "CHECKS":
            layer.setDisplayExpression("label")
        layer.triggerRepaint()
        self._pending.discard(self)


def _local_path(name):
    if name.lower().startswith("ogr:"):
        uri = QgsDataSourceUri(name[4:])
        name = uri.database()
        if not name or not name.lower().endswith(".gpkg"):
            raise AuditError("请选择独立的本地 GeoPackage 输出文件。")
    if ":" in name[2:] or "://" in name or name.startswith("/vsi") or "|" in name:
        raise AuditError("仅支持临时图层或本地文件。")
    return Path(name).resolve()


def validate_destinations(params, inputs):
    """Do not let a file sink replace an input or another output in the same run."""
    occupied = set(inputs)
    for key in ("REPORT", "CYCLES", "CHECKS", "SUMMARY", "CELLS", "SITES", "ZONES", "DIFF"):
        value = params.get(key)
        if isinstance(value, QgsProcessingOutputLayerDefinition):
            value = value.sink
        if isinstance(value, QgsProperty):
            if value.propertyType() != QgsProperty.StaticProperty:
                raise AuditError("请为检查结果指定固定的独立输出路径。")
            value = value.staticValue()
        if not value or str(value) == QgsProcessing.TEMPORARY_OUTPUT:
            continue
        name = str(value)
        if name.startswith("memory:") and key != "REPORT":
            continue
        path = _local_path(name)
        if key == "REPORT" and (path.suffix.lower() != ".json" or name.lower().startswith("ogr:")):
            raise AuditError("运行说明必须另存为 .json 文件。")
        # QGIS may append an extension or overwrite a sibling .prj for other formats.
        if key != "REPORT" and path.suffix.lower() != ".gpkg":
            raise AuditError("矢量结果请选择临时图层或明确以 .gpkg 结尾的新文件。")
        if path in occupied:
            raise AuditError("输入与各项输出必须分别保存，不能覆盖源文件或使用同一个输出文件。")
        if path.exists():
            raise AuditError(f"{key} 文件已存在：{path.name}。请换用新文件名或改为临时输出。")
        occupied.add(path)


def _write_layer(algorithm, params, context, feedback, name, crs, wkb, columns, rows):
    fields = QgsFields()
    for key, kind in columns:
        fields.append(QgsField(key, kind))
    sink, destination = algorithm.parameterAsSink(params, name, context, fields, wkb, crs)
    if sink is None:
        raise AuditError(f"无法创建输出 {name}。")
    try:
        for index, (attrs, geometry) in enumerate(rows):
            if index % 256 == 0 and feedback.isCanceled():
                raise AuditCancelled()
            feature = QgsFeature(fields)
            feature.setAttributes(attrs)
            if geometry is not None:
                feature.setGeometry(geometry)
            if not sink.addFeature(feature, QgsFeatureSink.FastInsert):
                raise AuditError(f"无法写入 {name}，{sink.lastError()}")
        if not sink.flushBuffer():
            raise AuditError(f"无法完成 {name}，{sink.lastError()}")
    finally:
        sink.finalize()
    if context.willLoadLayerOnCompletion(destination):
        details = context.layerToLoadOnCompletionDetails(destination)
        details.layerSortKey = {"CELLS": 2, "SITES": 2, "CHECKS": 1, "DIFF": 1}.get(name, 0)
        _Presentation.attach(details, name)
    return destination


def _cycles(grid, result, feedback):
    # A horizontal or vertical line has an empty zoom extent in QGIS. Use the
    # exact footprint instead. Calculate shared edges from identical grid indices.
    x, dx, _, y, _, dy = grid.transform
    codes = {delta: str(code) for code, delta in D8.items()}
    for index, ring in enumerate(result.cycles, start=1):
        tiles, parts, path = [], [], []
        row, col = r, c = divmod(ring.cells[0], grid.width)
        for i in range(len(ring.cells)):
            if i % 1024 == 0 and feedback.isCanceled():
                raise AuditCancelled()
            rect = QgsRectangle(x+c*dx, y+(r+1)*dy, x+(c+1)*dx, y+r*dy)
            tiles.append(QgsGeometry.fromRect(rect))
            nr, nc = divmod(ring.cells[(i+1) % len(ring.cells)], grid.width)
            path.append(codes[nr-r, nc-c])
            r, c = nr, nc
            if len(tiles) == 1024 or i + 1 == len(ring.cells):
                parts.append(QgsGeometry.unaryUnion(tiles))
                tiles.clear()
        footprint = parts[0] if len(parts) == 1 else QgsGeometry.unaryUnion(parts)
        if footprint.isEmpty() or not footprint.convertToMultiType():
            raise AuditError(f"无法生成闭环 {index} 的像元范围。")
        attrs = [index, "闭环", ring.affected, len(ring.cells), row, col,
                 int(ring.crossed > 0), ring.crossed, ring.outside, ",".join(path)]
        yield attrs, footprint


def _totals(result):
    locations = result.locations
    for kind, label in LABELS.items():
        yield [kind, label, result.counts[kind], locations[kind]], None
    yield ["excluded", "起点为缺测，已排除", None, result.excluded], None
    yield ["stream_gap", "河道指向非河道，供复核", None, len(result.stream_gaps)], None
    yield ["stream_unknown", "下游河道值缺失或未定义", None, len(result.stream_unknown)], None
    yield ["unused", "未匹配的已知终点", None, len(result.unused_outlets)], None


def _checks(grid, result):
    def point(cell, kind, label, count):
        row, col = divmod(cell, grid.width)
        value = grid.value(cell)
        attrs = [kind, label, row, col, count, str(value) if value is not None else None]
        return attrs, QgsGeometry.fromPointXY(QgsPointXY(*grid.center(cell)))
    for end in result.ends:
        if end.kind not in CONFIRMED:
            yield point(end.cells[0], end.kind, LABELS[end.kind], end.affected)
    for source, _ in result.stream_gaps:
        yield point(source, "stream_gap", "河道指向非河道", None)
    for source, _ in result.stream_unknown:
        yield point(source, "stream_unknown", "下游河道值缺失或未定义", None)
    for cell in sorted(result.unused_outlets):
        yield point(cell, "unused", "未匹配的已知终点", None)


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    try:
        with tmp:
            json.dump(payload, tmp, ensure_ascii=False, allow_nan=False, indent=2)
            tmp.write("\n")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save_outputs(algorithm, params, context, feedback, grid, crs, result, details, started, stream=None):
    path = Path(algorithm.parameterAsFileOutput(params, "REPORT", context))
    if not path.name or path.suffix.lower() != ".json":
        raise AuditError("请选择 JSON 运行说明文件。")
    feedback.setProgressText("输出闭环与终点统计")
    outputs = {
        "N_CYCLES": len(result.cycles), "N_AFFECTED": result.counts["cycle"],
        "REPORT": str(path), "N_UNRESOLVED": result.unresolved_sites,
    }
    layers = [
        ("CYCLES", QgsWkbTypes.MultiPolygon, CYCLE_FIELDS, _cycles(grid, result, feedback)),
        ("SUMMARY", QgsWkbTypes.NoGeometry, SUMMARY_FIELDS, _totals(result)),
    ]
    if params.get("CHECKS"):
        layers.append(("CHECKS", QgsWkbTypes.Point, POINT_FIELDS, _checks(grid, result)))
    if params.get("CELLS"):
        rows = cycle_cells(grid, result, stream, details["stream_background"])
        layers.append(("CELLS", QgsWkbTypes.Polygon, CELL_FIELDS, rows))
    for index, (key, geom_type, fields, rows) in enumerate(layers):
        if feedback.isCanceled():
            raise AuditCancelled()
        outputs[key] = _write_layer(
            algorithm, params, context, feedback, key, crs, geom_type, fields, rows)
        feedback.setProgress(85 + (index+1)*13/len(layers))
    if feedback.isCanceled():
        raise AuditCancelled()
    locations = result.locations
    report = {
        "status": "complete", "algorithm": algorithm.id(), "qgis": Qgis.QGIS_VERSION,
        "fdr_read_blocks": grid.blocks_read, "fdr_read_pixels": grid.pixels_read,
        "row_col": "左上角为 (0,0)", **details,
        "starts": result.starts, "excluded": result.excluded, "visited": result.visited,
        "cycle_count": len(result.cycles), "cycle_starts": result.counts["cycle"],
        "cycle_cells": sum(len(ring.cells) for ring in result.cycles),
        "locations": {k: locations[k] for k in LABELS},
        "unresolved_sites": result.unresolved_sites,
        "crossed": result.crossed, "unresolved": result.unresolved,
        "counts": {k: result.counts[k] for k in LABELS}, "labels": LABELS,
        "stream_gaps": len(result.stream_gaps), "stream_unknown": len(result.stream_unknown),
        "unused_outlets": len(result.unused_outlets),
        "seconds": round(time.perf_counter() - started, 4),
    }
    _write_json(path, report)
    feedback.pushInfo(
        f"非缺测起点 {result.starts:,} 格，闭环 {len(result.cycles):,} 处，"
        f"受环影响 {result.counts['cycle']:,} 格。")
    feedback.pushInfo(
        f"待核实 {result.unresolved_sites:,} 处，对应 {result.unresolved:,} 个起点。"
        f"按约定确认终点 {sum(locations[k] for k in CONFIRMED):,} 处。")
    if result.unresolved_sites and not params.get("CHECKS"):
        feedback.pushInfo("要在地图定位待核实位置，请为“待核查点”选择输出。")
    if details.get("stream"):
        feedback.pushInfo(
            f"河道指向非河道 {len(result.stream_gaps):,} 处，"
            f"下游河道值缺失或未定义 {len(result.stream_unknown):,} 处。")
    feedback.setProgress(100)
    return outputs
