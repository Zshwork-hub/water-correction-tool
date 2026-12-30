"""QGIS Processing adapter for the D8 network audit."""

from __future__ import annotations

import os
import time
from configparser import ConfigParser
from contextlib import ExitStack
from pathlib import Path

from osgeo import gdal, ogr
from qgis.core import (
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeatureRequest,
    QgsGeometry, QgsProcessing, QgsProcessingAlgorithm, QgsProcessingException,
    QgsProcessingFeatureSource, QgsProcessingFeatureSourceDefinition, QgsProcessingOutputNumber,
    QgsProcessingParameterBoolean, QgsProcessingParameterCrs, QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink, QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFileDestination, QgsProcessingParameterRasterLayer, QgsProcessingParameterString,
    QgsProviderRegistry,
)

from .network import (
    AuditCancelled, AuditError, MAX_CELLS, StudyArea, TERMINAL_MODES, audit_network,
    parse_terminal_codes, terminal_codes,
)
from .raster import RasterGrid, aligned, rasterize_scope
from .results import save_outputs, validate_destinations


def _raster_path(layer):
    if layer is None or not layer.isValid() or layer.providerType() != "gdal":
        raise AuditError("无法读取栅格，请使用本地 ASC 或 GeoTIFF。")
    uri = QgsProviderRegistry.instance().decodeUri("gdal", layer.source())
    path = Path(uri.get("path") or layer.source())
    if not path.is_file():
        raise AuditError(f"无法打开本地栅格 {path.name}。")
    return path.resolve()


def _grid_crs(grid, fallback):
    if grid.crs_wkt:
        crs = QgsCoordinateReferenceSystem()
        if not crs.createFromWkt(grid.crs_wkt):
            raise AuditError("无法解析栅格坐标系。")
        return crs, "dataset"
    if fallback.isValid():
        return fallback, "specified"
    return QgsCoordinateReferenceSystem(), "unknown"


def _input_vector_path(algorithm, params, key, context):
    value = params.get(key)
    if isinstance(value, QgsProcessingFeatureSourceDefinition):
        value = value.source.valueAsString(context.expressionContext())[0]
    layer = algorithm.parameterAsVectorLayer({key: value}, key, context)
    if layer is not None and layer.providerType() == "ogr":
        uri = QgsProviderRegistry.instance().decodeUri("ogr", layer.source())
        if uri.get("path"):
            return Path(uri["path"]).resolve()
    return None


def _selection_details(value, source):
    if source is None:
        return None
    info = {"layer": source.sourceName(), "selected_only": False}
    if isinstance(value, QgsProcessingFeatureSourceDefinition):
        info.update(selected_only=value.selectedFeaturesOnly, limit=value.featureLimit,
                    filtered=bool(value.filterExpression))
    return info


def _features(source, target, context, feedback):
    if not target.isValid() or not source.sourceCrs().isValid():
        raise AuditError("叠加矢量需要已知坐标系，请指定缺失的栅格坐标系并检查矢量图层。")
    transform = None
    if source.sourceCrs() != target:
        transform = QgsCoordinateTransform(source.sourceCrs(), target, context.transformContext())
    request = QgsFeatureRequest().setNoAttributes()
    # Handle invalid polygons ourselves so a skipped feature cannot silently shrink the area.
    flags = QgsProcessingFeatureSource.FlagSkipGeometryValidityChecks
    for feature in source.getFeatures(request, flags):
        if feedback.isCanceled():
            raise AuditCancelled()
        geom = QgsGeometry(feature.geometry())
        if geom.isNull() or geom.isEmpty():
            raise AuditError(f"要素 {feature.id()} 为空，请检查矢量图层。")
        if transform is not None:
            geom.transform(transform)
        yield geom


def _polygons(source, target, context, feedback):
    for geom in _features(source, target, context, feedback):
        geom.convertToStraightSegment()
        yield ogr.CreateGeometryFromWkb(bytes(geom.asWkb()))


def _outlets(grid, source, target, context, feedback):
    cells = set()
    for geom in _features(source, target, context, feedback):
        for point in geom.vertices():
            cells.add(grid.index(point.x(), point.y()))
    return cells


def add_terminal_options(algorithm):
    # Do not reorder the first three values: existing Processing models store indices.
    algorithm.addParameter(QgsProcessingParameterEnum(
        "TERMINALS", "终点编码方案", options=[
            "通用 D8（0 和 -1 待核实）", "0 为终点（如 HydroSHEDS 1.1）",
            "0 为出口，-1 为内流终点", "256 为出域出口", "自定义整数编码",
        ], defaultValue=0))
    codes = QgsProcessingParameterString(
        "CUSTOM_CODES", "自定义终点（仅自定义方案，多值用逗号分隔）", optional=True)
    codes.setFlags(codes.flags() | codes.FlagAdvanced)
    algorithm.addParameter(codes)
    msk = QgsProcessingParameterRasterLayer(
        "HYDRO_MSK", "HydroSHEDS 终点分类 MSK（仅 0 方案，须与 FDR 同网格）", optional=True)
    msk.setFlags(msk.flags() | msk.FlagAdvanced)
    algorithm.addParameter(msk)


def terminal_options(algorithm, params, context, grid, feedback):
    index = algorithm.parameterAsEnum(params, "TERMINALS", context)
    mode = TERMINAL_MODES[index]
    text = algorithm.parameterAsString(params, "CUSTOM_CODES", context).strip()
    if mode == "custom":
        codes = parse_terminal_codes(text)
        if grid.nodata in codes:
            raise AuditError("自定义终点不能与流向文件的 NoData 相同。")
    else:
        codes = terminal_codes(mode)
        if text:
            feedback.pushWarning("当前不是自定义方案，忽略自定义终点输入。")
        if grid.nodata in codes:
            feedback.pushWarning("终点编码与流向 NoData 重合，已优先按缺测处理。")
    feedback.pushInfo(f"流向文件：{Path(grid.path).name}，终点方案：{mode}，编码：{sorted(codes)}")
    return mode, codes


class D8Algorithm(QgsProcessingAlgorithm):
    def group(self):
        return "流向诊断"

    def groupId(self):
        return "diagnostics"

    def processAlgorithm(self, parameters, context, feedback):
        try:
            with ExitStack() as stack:
                if hasattr(gdal, "ExceptionMgr"):
                    stack.enter_context(gdal.ExceptionMgr())
                return self._run(parameters, context, feedback, stack)
        except AuditCancelled:
            raise QgsProcessingException("检查已取消，未完成的结果不可用。") from None
        except (AuditError, OSError, RuntimeError, ValueError) as exc:
            raise QgsProcessingException(str(exc)) from exc

    def _open_flow(self, params, context, feedback, stack):
        if feedback.isCanceled():
            raise AuditCancelled()
        path = _raster_path(self.parameterAsRasterLayer(params, "FDR", context))
        grid = stack.enter_context(RasterGrid(path))
        mode, codes = terminal_options(self, params, context, grid, feedback)
        fallback = QgsCoordinateReferenceSystem()
        if params.get("MISSING_CRS"):
            fallback = self.parameterAsCrs(params, "MISSING_CRS", context)
        crs, source = _grid_crs(grid, fallback)
        if not crs.isValid():
            feedback.pushWarning("流向文件未声明坐标系，仅作行列检查，不可用于空间叠加。")
        hydro = None
        layer = self._optional(params, context, "HYDRO_MSK", self.parameterAsRasterLayer)
        if layer is not None:
            if mode != "zero":
                raise AuditError("提供 HydroSHEDS MSK 时必须选择“0 为终点”方案。")
            hydro = stack.enter_context(RasterGrid(_raster_path(layer)))
            aligned(grid, hydro, "MSK")
            if _grid_crs(hydro, fallback)[0] != crs:
                raise AuditError("流向与 MSK 坐标系不一致或未指定。")
        return path, grid, crs, source, fallback, mode, codes, hydro

    def _optional(self, params, context, key, reader):
        if key not in params or params[key] in (None, ""):
            return None
        layer = reader(params, key, context)
        if layer is None:
            raise AuditError(f"无法打开可选输入 {key}。")
        return layer


def run_details(grid, crs, crs_source, mode, codes, area, hydro):
    metadata = ConfigParser(interpolation=None)
    metadata.read(Path(__file__).with_name("metadata.txt"), encoding="utf-8")
    return {
        "version": metadata["general"]["version"], "fdr": Path(grid.path).name,
        "fdr_nodata": grid.nodata if grid.nodata is None or abs(grid.nodata) < float("inf") else str(grid.nodata),
        "crs": crs.authid() or crs.toWkt() or None, "crs_source": crs_source,
        "grid": [grid.height, grid.width], "transform": list(grid.transform),
        "window": [area.row, area.col, area.height, area.width],
        "max_cells": MAX_CELLS, "terminal_mode": mode, "terminal_codes": sorted(codes),
        "hydro_msk": Path(hydro.path).name if hydro else None,
    }


class CheckNetwork(D8Algorithm):
    def name(self):
        return "check_network"

    def displayName(self):
        return "检查流向网络（D8）"

    def tags(self):
        return ["流向", "环路", "闭环", "水文", "D8", "FDR", "cycle"]

    def shortHelpString(self):
        return (
            "检查单波段 ESRI D8 流向，按受影响的有效起点数排列闭环。默认追踪到研究范围以外，"
            "范围仅限定起算格。代表行列从栅格左上角的 0 开始。\n\n"
            "文件缺少坐标系时，请按数据说明指定。仅在无矢量输入时允许按未知坐标系做行列检查。"
            "已知终点不截断有效流向。河道栅格 1 为河道，0 为非河道。若河道文件以 NoData "
            "标记非河道，请勾选对应选项。流向文件的 NoData 始终优先。\n\n"
            "256 方案将该值作为出口，不推断海口或内流。自定义时在高级参数填写整数编码。"
            "0 方案可加同网格 MSK 区分海侧和内流。"
            "闭环面每环一条记录。放大查看逐格箭头，蓝色是河道，灰色是非河道。"
            "已选闭环面遮挡时请清除选择或临时隐藏该面层。"
            "矢量输出请选临时图层或各自独立的新 .gpkg。未发现闭环不能证明水文正确。最多访问 120 万格。"
        )

    def createInstance(self):
        return CheckNetwork()

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer("FDR", "流向栅格（ASC / GeoTIFF）"))
        self.addParameter(QgsProcessingParameterFeatureSource(
            "SCOPE", "研究范围（面）", [QgsProcessing.TypeVectorPolygon], optional=True))
        self.addParameter(QgsProcessingParameterCrs(
            "MISSING_CRS", "栅格坐标系（仅文件缺失时指定）", optional=True))
        self.addParameter(QgsProcessingParameterRasterLayer(
            "STREAM", "河道栅格（河道值为 1）", optional=True))
        self.addParameter(QgsProcessingParameterBoolean(
            "STREAM_BACKGROUND", "河道栅格用 NoData 表示非河道", defaultValue=False))
        add_terminal_options(self)
        follow = QgsProcessingParameterBoolean("FOLLOW", "越过研究范围继续追踪", defaultValue=True)
        follow.setFlags(follow.flags() | follow.FlagAdvanced)
        self.addParameter(follow)
        outlets = QgsProcessingParameterFeatureSource(
            "OUTLETS", "已知终点（仅确认实际停止格）", [QgsProcessing.TypeVectorPoint], optional=True)
        outlets.setFlags(outlets.flags() | outlets.FlagAdvanced)
        self.addParameter(outlets)
        self.addParameter(QgsProcessingParameterFeatureSink(
            "CYCLES", "流向闭环", QgsProcessing.TypeVectorPolygon))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "CELLS", "闭环逐格箭头", QgsProcessing.TypeVectorPolygon,
            optional=True, createByDefault=True))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "SUMMARY", "流向统计", QgsProcessing.TypeVector))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "CHECKS", "待核查点", QgsProcessing.TypeVectorPoint,
            optional=True, createByDefault=True))
        self.addParameter(QgsProcessingParameterFileDestination(
            "REPORT", "运行说明", "JSON (*.json)"))
        self.addOutput(QgsProcessingOutputNumber("N_CYCLES", "闭环数"))
        self.addOutput(QgsProcessingOutputNumber("N_AFFECTED", "进入闭环的起点数"))
        self.addOutput(QgsProcessingOutputNumber("N_UNRESOLVED", "待核实的停止位置数"))

    def _run(self, params, context, feedback, stack):
        started = time.perf_counter()
        fdr_path, grid, crs, crs_source, fallback, mode, codes, hydro = self._open_flow(
            params, context, feedback, stack)
        stream_layer = self._optional(params, context, "STREAM", self.parameterAsRasterLayer)
        scope = self._optional(params, context, "SCOPE", self.parameterAsSource)
        stations = self._optional(params, context, "OUTLETS", self.parameterAsSource)
        follow = self.parameterAsBool(params, "FOLLOW", context)
        background = self.parameterAsBool(params, "STREAM_BACKGROUND", context)
        inputs = [fdr_path]
        if hydro:
            inputs.append(Path(hydro.path))

        stream = None
        if stream_layer is not None:
            path = _raster_path(stream_layer)
            inputs.append(path)
            stream = stack.enter_context(RasterGrid(path))
            feedback.pushInfo(f"河道文件：{path.name}，NoData 按{'非河道' if background else '未知'}处理。")
            aligned(grid, stream)
            stream_crs, _ = _grid_crs(stream, fallback)
            if crs != stream_crs:
                raise AuditError("请确认河道与流向栅格坐标系相同，缺失时需显式指定。")
        for key, source in (("SCOPE", scope), ("OUTLETS", stations)):
            if source is not None:
                path = _input_vector_path(self, params, key, context)
                if path is not None:
                    inputs.append(path)
        validate_destinations(params, inputs)

        feedback.setProgressText("检查研究范围与网格")
        area = StudyArea(0, 0, grid.height, grid.width)
        repairs = {"repaired": 0, "changed_cells": 0}
        if scope is not None:
            area, repairs = rasterize_scope(
                grid, _polygons(scope, crs, context, feedback), feedback.isCanceled)
            if repairs["repaired"]:
                feedback.pushWarning(
                    f"已在内存中修复 {repairs['repaired']} 个范围要素，"
                    f"改变 {repairs['changed_cells']} 个起算格，原文件未修改。")
        outlets = _outlets(grid, stations, crs, context, feedback) if stations is not None else set()
        feedback.setProgressText("按下游路径检查流向")
        result = audit_network(
            grid, area=area, stream=stream, outlets=outlets, terminal_mode=mode,
            follow_outside=follow, stream_background=background, custom_codes=codes, hydro_mask=hydro,
            cancelled=feedback.isCanceled,
            progress=lambda percent: feedback.setProgress(5 + 80 * percent),
        )
        if result.unused_outlets:
            feedback.pushWarning(f"{len(result.unused_outlets)} 个已知终点未命中可确认的停止位置。")
        if not result.starts:
            feedback.pushWarning("范围内只有 NoData，没有有效起点。")
        details = {
            **run_details(grid, crs, crs_source, mode, codes, area, hydro),
            "stream": os.path.basename(stream.path) if stream else None,
            "stream_nodata": str(stream.nodata) if stream is not None and stream.nodata is not None else None,
            "stream_background": background if stream is not None else None,
            "scope": _selection_details(params.get("SCOPE"), scope),
            "outlets": _selection_details(params.get("OUTLETS"), stations),
            "repair_method": "OGR MakeValid, polygon parts" if repairs["repaired"] else None,
            "follow_outside": follow, "known_outlets": len(outlets), **repairs,
        }
        return save_outputs(self, params, context, feedback, grid, crs, result, details, started, stream)
