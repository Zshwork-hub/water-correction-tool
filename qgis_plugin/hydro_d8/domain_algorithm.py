"""Processing adapter for an explicit model Mask and one optional target section."""

import time
from pathlib import Path

from qgis.core import (
    Qgis, QgsProcessing, QgsProcessingOutputNumber, QgsProcessingParameterBoolean,
    QgsProcessingParameterCrs, QgsProcessingParameterEnum, QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource, QgsProcessingParameterFileDestination,
    QgsProcessingParameterPoint, QgsProcessingParameterRasterLayer, QgsWkbTypes,
)

from . import domain_map as maps
from .algorithm import (
    D8Algorithm, _grid_crs, _input_vector_path, _polygons, _raster_path, _selection_details,
    add_terminal_options, run_details,
)
from .domain import audit_domain
from .mask_grid import compare_areas, mask_area
from .network import AuditCancelled, AuditError
from .raster import RasterGrid, rasterize_scope
from .results import _write_json, _write_layer, validate_destinations


class CheckDomain(D8Algorithm):
    def name(self):
        return "check_domain"

    def displayName(self):
        return "检查计算域汇流（Mask 与 D8）"

    def createInstance(self):
        return CheckDomain()

    def tags(self):
        return ["Mask", "掩膜", "流向", "出域", "可达", "出口", "D8"]

    def shortHelpString(self):
        return (
            "选择实际计算域 Mask，不用参考面重新裁剪。Mask 可小于流向图，但必须按原格位对齐。"
            "选择“非 NoData”时 0 也参与。请按数据说明选择终点编码。"
            "没有目标点时只核对去向，不推断唯一出口。\n\n"
            "可在地图点选目标断面，按所在格判定，不吸附。到达目标前不能离开 Mask；"
            "到达后仍诊断下游。位置编号关联关键点和上游分区。"
            "离域点在最后一个域内格，域外去向只跟踪到第一次重入或停止。\n\n"
            "参考面按流向图幅内格心比较，需要图层时指定覆盖差异输出。"
            "地理坐标按行算椭球面积，投影坐标用平面面积。只检查静态路径，不估算水量损失。"
        )

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer("FDR", "流向栅格（完整网格）"))
        self.addParameter(QgsProcessingParameterRasterLayer("MASK", "实际计算域 Mask（全幅或对齐的裁剪）"))
        self.addParameter(QgsProcessingParameterEnum(
            "MASK_RULE", "参与计算的 Mask 值",
            options=["仅值为 1", "非 NoData（含 0）"], defaultValue=0))
        self.addParameter(QgsProcessingParameterCrs(
            "MISSING_CRS", "栅格坐标系（仅文件缺失时指定）", optional=True))
        self.addParameter(QgsProcessingParameterPoint(
            "TARGET", "目标断面（点选域内格，不自动吸附）", optional=True))
        add_terminal_options(self)
        self.addParameter(QgsProcessingParameterFeatureSource(
            "REFERENCE", "参考流域面（仅对照，不替换 Mask）", [QgsProcessing.TypeVectorPolygon],
            optional=True))
        follow = QgsProcessingParameterBoolean(
            "TRACE_OUTSIDE", "继续核对首次离域后的去向", defaultValue=True)
        follow.setFlags(follow.flags() | follow.FlagAdvanced)
        self.addParameter(follow)
        self.addParameter(QgsProcessingParameterFeatureSink(
            "SITES", "关键位置", QgsProcessing.TypeVectorPoint))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "SUMMARY", "计算域统计", QgsProcessing.TypeVector))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "ZONES", "上游影响分区", QgsProcessing.TypeVectorPolygon,
            optional=True, createByDefault=True))
        self.addParameter(QgsProcessingParameterFeatureSink(
            "DIFF", "覆盖差异（需参考面）", QgsProcessing.TypeVectorPolygon,
            optional=True, createByDefault=False))
        self.addParameter(QgsProcessingParameterFileDestination(
            "REPORT", "运行说明", "JSON (*.json)"))
        self.addOutput(QgsProcessingOutputNumber("N_SITES", "关键位置数"))
        self.addOutput(QgsProcessingOutputNumber("N_EXITS", "首次离域位置数"))

    def _run(self, params, context, feedback, stack):
        started = time.perf_counter()
        fdr, grid, crs, crs_source, fallback, mode, codes, hydro = self._open_flow(
            params, context, feedback, stack)
        mask_path = _raster_path(self.parameterAsRasterLayer(params, "MASK", context))
        mask = stack.enter_context(RasterGrid(mask_path))
        mask_crs, mask_source = _grid_crs(mask, fallback)
        if crs != mask_crs:
            raise AuditError("流向与掩膜坐标系不同或缺失，请确认输入。")
        rule = ("one", "valid")[self.parameterAsEnum(params, "MASK_RULE", context)]
        follow = self.parameterAsBool(params, "TRACE_OUTSIDE", context)
        reference = self._optional(params, context, "REFERENCE", self.parameterAsSource)
        inputs = [fdr, mask_path]
        if hydro:
            inputs.append(Path(hydro.path))
        if reference is not None:
            path = _input_vector_path(self, params, "REFERENCE", context)
            if path:
                inputs.append(path)
        elif params.get("DIFF"):
            raise AuditError("要生成覆盖差异，请指定参考流域面。")
        validate_destinations(params, inputs)
        path = Path(self.parameterAsFileOutput(params, "REPORT", context))
        if not path.name or path.suffix.lower() != ".json":
            raise AuditError("请选择 JSON 运行说明文件。")
        feedback.setProgressText("核对 Mask 格位与有效值")
        area, stats = mask_area(grid, mask, rule, feedback.isCanceled)
        feedback.pushInfo(f"Mask：{mask_path.name}，有效 {stats['active']:,} 格，"
                          f"0 值 {stats['zeros']:,} 格，其他非 1 值 {stats['other']:,} 格。")
        if stats["other"] or (rule == "valid" and stats["zeros"]):
            feedback.pushWarning("请确认 Mask 取值规则：非 NoData 模式下，0 及其他有效值也参与计算。")
        target = None
        if params.get("TARGET") not in (None, ""):
            if not crs.isValid():
                raise AuditError("使用目标断面前请指定栅格坐标系。")
            pt = self.parameterAsPoint(params, "TARGET", context, crs)
            target = grid.index(pt.x(), pt.y())
        diff = ref_stats = None
        repairs = {"repaired": 0, "changed_cells": 0}
        if reference is not None:
            ref_area, repairs = rasterize_scope(
                grid, _polygons(reference, crs, context, feedback), feedback.isCanceled)
            if (ref_area.row == 0 or ref_area.col == 0 or
                    ref_area.row+ref_area.height == grid.height or
                    ref_area.col+ref_area.width == grid.width):
                feedback.pushWarning("参考面接触或超出流向图幅；差异统计仅限图幅内格心。")
            if repairs["repaired"]:
                feedback.pushWarning(f"在内存修复 {repairs['repaired']} 个参考面，"
                                     f"改变 {repairs['changed_cells']} 个参考格。")
            diff, ref_stats = compare_areas(area, ref_area, grid)
            feedback.pushInfo(f"格心对照：仅 Mask {ref_stats['mask_only']:,} 格，"
                              f"仅参考 {ref_stats['reference_only']:,} 格，"
                              f"共同 {ref_stats['both']:,} 格，格数 IoU {ref_stats['iou']:.2%}。")

        feedback.setProgressText("按首次离域或停止位置汇总")
        result = audit_domain(
            grid, area, target=target, terminal_mode=mode, custom_codes=codes,
            trace_outside=follow, hydro_mask=hydro, cancelled=feedback.isCanceled,
            progress=lambda percent: feedback.setProgress(5+percent*67))
        metrics, areas = maps.domain_metrics(
            grid, area, result, target, crs, context, feedback.isCanceled)
        if metrics["target"] is not None:
            metrics["target"].update(point=[pt.x(), pt.y()], center=list(grid.center(target)))
        details = {
            **run_details(grid, crs, crs_source, mode, codes, area, hydro), **metrics,
            "algorithm": self.id(), "qgis": Qgis.QGIS_VERSION,
            "row_col": "左上角为 (0,0)", "mask": mask_path.name, "mask_rule": rule,
            "mask_nodata": str(mask.nodata) if mask.nodata is not None else None,
            "mask_crs_source": mask_source, "mask_stats": stats, "trace_outside": follow,
            "reference": _selection_details(params.get("REFERENCE"), reference),
            "reference_stats": ref_stats, "reference_repairs": repairs,
            "reference_method": "cell_centres_in_fdr_extent" if ref_stats else None,
            "starts": stats["active"], "site_count": len(result.sites),
        }
        return self._write(params, context, feedback, path, grid, crs, area, result,
                           areas, diff, details, started)

    def _write(self, params, context, feedback, path, grid, crs, area, result,
               areas, diff, details, started):
        feedback.setProgressText("写入关键位置和影响范围")
        outputs = {
            "REPORT": str(path), "N_SITES": len(result.sites),
            "N_EXITS": details["locations"]["scope_exit"],
        }
        layers = [
            ("SITES", QgsWkbTypes.Point, maps.SITE_FIELDS, maps.site_rows(grid, result, areas)),
            ("SUMMARY", QgsWkbTypes.NoGeometry, maps.SUMMARY_FIELDS, maps.summary_rows(result, details)),
        ]
        if params.get("ZONES"):
            zones = maps.zone_rows(grid, area, result, feedback.isCanceled)
            layers.append(("ZONES", QgsWkbTypes.MultiPolygon, maps.ZONE_FIELDS, zones))
        if diff is not None and params.get("DIFF"):
            rows = maps.difference_rows(grid, diff, feedback.isCanceled)
            layers.append(("DIFF", QgsWkbTypes.MultiPolygon, maps.KEYS, rows))
        for i, (name, kind, cols, rows) in enumerate(layers):
            if feedback.isCanceled():
                raise AuditCancelled()
            outputs[name] = _write_layer(
                self, params, context, feedback, name, crs, kind, cols, rows)
            feedback.setProgress(75 + 24*(i+1)/len(layers))
        if feedback.isCanceled():
            raise AuditCancelled()
        details.update(status="complete", fdr_read_pixels=grid.pixels_read,
                       fdr_read_blocks=grid.blocks_read, seconds=round(time.perf_counter()-started, 4))
        _write_json(path, details)
        feedback.pushInfo(f"计算域 {details['starts']:,} 格，关键位置 {len(result.sites):,} 处。")
        for key, label in maps.NAMES.items():
            if result.counts[key]:
                feedback.pushInfo(f"{label} {details['locations'][key]:,} 处，"
                                  f"对应 {result.counts[key]:,} 个起点。")
        if details["trace_outside"] and outputs["N_EXITS"]:
            feedback.pushInfo(f"离域后再入域 {details['external_sites'].get('reentry',0):,} 处，"
                              f"对应 {details['reentry_starts']:,} 个起点。")
        if details["target"]:
            t = details["target"]
            feedback.pushInfo(f"不离域可达目标 ({t['row0']}, {t['col0']})："
                              f"{t['reached']:,} 格，占格数 {t['cell_fraction']:.2%}。")
            if t["area_fraction"] is not None:
                feedback.pushInfo(f"可达面积 {t['area_km2']:,.3f} km²，"
                                  f"占计算域面积 {t['area_fraction']:.2%}。")
        feedback.setProgress(100)
        return outputs
