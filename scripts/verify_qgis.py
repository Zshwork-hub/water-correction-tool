"""Install a local ZIP into a throwaway QGIS profile and exercise its provider."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
import zipfile
from collections import Counter
from pathlib import Path


PLUGIN = "hydro_d8"
ALGORITHM = "hydrod8:check_network"
DOMAIN = "hydrod8:check_domain"


def start_qgis(folder, archive):
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["QGIS_CUSTOM_CONFIG_PATH"] = str(folder)
    os.environ["GDAL_PAM_ENABLED"] = "NO"
    from qgis.PyQt.QtCore import QSettings
    from qgis.core import QgsApplication
    from qgis import utils
    from osgeo import gdal

    gdal.UseExceptions()

    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, str(folder))
    QgsApplication.setPrefixPath(os.environ["QGIS_PREFIX_PATH"], True)
    app = QgsApplication([], False, str(folder))
    app.initQgis()
    profile = Path(app.qgisSettingsDirPath()).resolve()
    if not profile.is_relative_to(folder.resolve()):
        raise RuntimeError("QGIS is not using the isolated test profile")
    plugins = profile / "python" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        for member in z.namelist():
            if (len(member.split("/")) != 2 or member.split("/")[0] != PLUGIN
                    or "\\" in member or member.split("/")[1] in ("", ".", "..")):
                raise ValueError("Unexpected plugin archive layout")
    from pyplugin_installer.unzip import unzip
    unzip(str(archive), str(plugins))
    sys.path.insert(0, str(plugins))
    utils.plugin_paths = [str(plugins)]
    utils.updateAvailablePlugins()
    return app


def load_provider(processing_only=False):
    from qgis import utils
    from qgis.core import QgsApplication

    if PLUGIN not in utils.available_plugins or not utils.loadPlugin(PLUGIN):
        raise RuntimeError("Plugin discovery/load failure")
    start = utils.startProcessingPlugin if processing_only else utils.startPlugin
    if not start(PLUGIN):
        raise RuntimeError("Plugin registration failed")
    utils.plugins[PLUGIN].initProcessing()
    registry = QgsApplication.processingRegistry()
    ids = [a.id() for a in registry.providerById("hydrod8").algorithms()]
    if sorted(ids) != [DOMAIN, ALGORITHM]:
        raise RuntimeError("Expected the network and domain algorithms exactly once")


def unload_provider():
    from qgis import utils
    from qgis.core import QgsApplication
    if not utils.unloadPlugin(PLUGIN) or QgsApplication.processingRegistry().providerById("hydrod8"):
        raise RuntimeError("Plugin did not unload cleanly")


def execute(params, feedback=None, project=None, algorithm_id=ALGORITHM):
    from qgis.core import (
        QgsApplication, QgsProcessing, QgsProcessingContext, QgsProcessingFeedback, QgsProcessingUtils
    )
    context = QgsProcessingContext()
    if project is not None:
        context.setProject(project)
    feedback = feedback or QgsProcessingFeedback()
    alg = QgsApplication.processingRegistry().createAlgorithmById(algorithm_id)
    main_layer = "SITES" if algorithm_id == DOMAIN else "CYCLES"
    outputs = {key: QgsProcessing.TEMPORARY_OUTPUT for key in (main_layer, "SUMMARY", "REPORT")}
    values = {**outputs, **params}
    ok, error = alg.checkParameterValues(values, context)
    if not ok:
        raise ValueError(error)
    try:
        result, success = alg.run(values, context, feedback, catchExceptions=False)
    except Exception:
        # SIP tracebacks may retain the private test context and lock Windows fixtures.
        context.temporaryLayerStore().removeAllMapLayers()
        raise
    if not success:
        raise RuntimeError(feedback.textLog())
    layers = {}
    for key in ("CYCLES", "SUMMARY", "CHECKS", "CELLS", "SITES", "ZONES", "DIFF"):
        if result.get(key):
            layer = QgsProcessingUtils.mapLayerFromString(result[key], context)
            if layer is None or not layer.isValid():
                raise RuntimeError(f"Cannot read {key}")
            layers[key] = layer
    report = json.loads(Path(result["REPORT"]).read_text(encoding="utf-8"))
    return context, result, layers, report


class PluginTests(unittest.TestCase):
    def setUp(self):
        from qgis.core import QgsApplication, QgsProcessingException
        self.error = QgsProcessingException
        # OGR may retain a pooled GeoPackage handle until exitQgis on Windows.
        # The private profile and all its fixtures are removed after shutdown.
        self.root = Path(tempfile.mkdtemp(prefix="case_", dir=QgsApplication.qgisSettingsDirPath()))
        self.flow = self.create_grid("流向 图", [[1, 4, -9999, 1], [128, 16, 3, 0]])

    def check(self, inputs, project=None):
        ctx, result, layers, info = execute(inputs, project=project)
        self.addCleanup(lambda: ctx.temporaryLayerStore().removeAllMapLayers())
        return ctx, result, layers, info

    def domain(self, inputs, project=None):
        ctx, result, layers, info = execute(inputs, project=project, algorithm_id=DOMAIN)
        self.addCleanup(lambda: ctx.temporaryLayerStore().removeAllMapLayers())
        return ctx, result, layers, info

    def test_domain_crop_and_reference_not_replacing_mask(self):
        from qgis.core import QgsProcessing
        grid = self.create_grid("全幅", [[1, 1, 1, 1, 256]])
        mask = self.create_grid("小掩膜", [[1, 0, 1, 1]], shift=1)
        ref = self.vector("Polygon", "POLYGON ((0 1, 4 1, 4 2, 0 2, 0 1))", 4326)
        sink = QgsProcessing.TEMPORARY_OUTPUT
        ctx, results, layers, data = self.domain({
            "FDR": grid, "MASK": mask, "TERMINALS": 3,
            "TARGET": "4.5,1.5 [EPSG:4326]", "REFERENCE": ref, "ZONES": sink, "DIFF": sink})
        self.assertEqual(results["N_SITES"], 2)
        self.assertEqual(data["mask_stats"]["active"], 3)
        self.assertEqual(data["counts"]["scope_exit"], 1)
        self.assertEqual(data["reentry_starts"], 1)
        self.assertEqual(data["target"]["reached"], 2)
        self.assertAlmostEqual(data["target"]["area_fraction"], 2/3)
        self.assertEqual(data["target"]["col0"], 4)
        self.assertEqual(data["reference_stats"]["mask_only"], 1)
        self.assertEqual(data["reference_stats"]["reference_only"], 2)
        self.assertAlmostEqual(data["reference_stats"]["iou"], .4)
        self.assertEqual(data["reference_stats"]["both"], 2)
        self.assertGreater(data["area_km2"], 36000)
        differences = Counter()
        components = []
        for f in layers["DIFF"].getFeatures():
            differences[f["category"]] += f["starts"]
            components.append((f["category"], f.geometry().boundingBox().xMinimum()))
            self.assertAlmostEqual(f.geometry().area(), f["starts"])
        self.assertEqual(differences, {"mask_only": 1, "reference_only": 2})
        self.assertCountEqual(components, [("mask_only", 4), ("reference_only", 0), ("reference_only", 2)])
        self.assertAlmostEqual(sum(f.geometry().area() for f in layers["ZONES"].getFeatures()),3)
        self.assertEqual(sum(f["starts"] for f in layers["SITES"].getFeatures()),3)
        f=next(f for f in layers["SITES"].getFeatures() if f["category"]=="scope_exit")
        self.assertEqual((f["col0"], f["next_col"], f["back_col"]),(1,2,3))
        self.assertEqual(f["display"], "reentry")
        self.assertEqual({f["display"] for f in layers["ZONES"].getFeatures()}, {"reached", "reentry"})

    def test_domain_missing_and_target_are_explicit(self):
        from qgis.core import QgsProcessing
        fdr = self.create_grid("穿过站点", [[1, 1, 1, 16, -9999]])
        mask = self.create_grid("全选", [[1, 0, 1, 1, 1]])
        params = {"FDR": fdr, "MASK": mask, "MASK_RULE": 1, "ZONES": QgsProcessing.TEMPORARY_OUTPUT}
        ctx, _, layers, info = self.domain(params)
        self.assertIsNone(info["target"])
        self.assertEqual(info["counts"]["missing"],1)
        self.assertEqual(info["counts"]["cycle"],4)
        self.assertEqual(info["mask_stats"]["zeros"],1)
        ctx2, _, ly, info2 = self.domain({**params,"TARGET":"1.5,1.5 [EPSG:4326]"})
        self.assertEqual(info2["target"]["reached"],2)
        self.assertEqual(info2["counts"]["cycle"],4)
        self.assertEqual(ly["ZONES"].featureCount(),3)
        self.assertTrue(all(f.geometry().isGeosValid() for f in ly["ZONES"].getFeatures()))
        with self.assertRaisesRegex(self.error, "有效格"):
            self.domain({**params, "MASK_RULE":0, "TARGET":"1.5,1.5 [EPSG:4326]"})

    def test_domain_unknown_crs_area_and_output_protection(self):
        from qgis.core import QgsProcessing
        f = self.create_grid("no_crs",[[1, 0]],crs=None)
        m = self.create_grid("no_crs_mask",[[1, 1]],crs=None)
        params = {"FDR":f,"MASK":m}
        _, _, _, info = self.domain(params)
        self.assertIsNone(info["area_km2"])
        with self.assertRaisesRegex(self.error,"坐标系"):
            self.domain({**params,"TARGET":"0.5,1.5"})
        existing = self.root / "结果.gpkg"
        with self.assertRaises((self.error,ValueError)):
            self.domain({**params,"SITES":str(existing),"ZONES":str(existing)})
        self.assertFalse(existing.exists())
        with self.assertRaises((self.error,ValueError)):
            self.domain({**params,"SITES":m})
        with self.assertRaises((self.error,ValueError)):
            self.domain({**params,"MASK":self.create_grid("shift",[[1,1]],crs=None,shift=.5)})

    def test_domain_missing_neighbour_is_not_a_mask_exit(self):
        from qgis.core import QgsProcessing, QgsProcessingOutputLayerDefinition, QgsProject
        grid = self.create_grid("流向缺测", [[1, -9999]])
        m = self.create_grid("域内", [[1, 1]])
        project = QgsProject()
        dest = QgsProcessingOutputLayerDefinition(QgsProcessing.TEMPORARY_OUTPUT, project)
        ctx, outputs, layers, info = self.domain({"FDR":grid, "MASK":m, "SITES":dest})
        self.assertEqual(outputs["N_EXITS"], 0)
        sites = layers["SITES"]
        ctx.layerToLoadOnCompletionDetails(outputs["SITES"]).postProcessor().postProcessLayer(sites,ctx,None)
        self.assertEqual(sites.attributeDisplayName(sites.fields().indexOf("next_col")), "下一格列号")
        f = next(f for f in sites.getFeatures() if f["category"] == "nodata")
        self.assertEqual((f["next_row"], f["next_col"]), (0, 1))

    def test_site_after_reentry_is_distinct_without_affecting_first_exit(self):
        from qgis.core import QgsProcessing
        mask = self.create_grid("双边界", [[1, 0, 1, 1, 0]])
        fdr = self.create_grid("双去向", [[1, 1, 1, 1, 256]])
        _, _, layers, info = self.domain({
            "FDR": fdr, "MASK": mask, "TERMINALS": 3, "ZONES": QgsProcessing.TEMPORARY_OUTPUT})
        self.assertEqual(info["counts"]["scope_exit"], 3)
        self.assertEqual(info["external_starts"], {"outlet": 2, "reentry": 1})
        for k in ("SITES", "ZONES"):
            self.assertEqual({f["category"] for f in layers[k].getFeatures()}, {"scope_exit"})
            self.assertEqual({f["display"] for f in layers[k].getFeatures()}, {"scope_exit", "reentry"})

    def test_domain_projected_area_and_polygons_saved_and_styled(self):
        from qgis.core import QgsProcessingOutputLayerDefinition, QgsProject
        p=QgsProject()
        grid = self.create_grid("proj", [[1, 4, 0], [1, 16, 0]],crs=3857)
        m = self.create_grid("projMask", [[1, 1, 1], [1, 1, 1]],crs=3857)
        args={key: QgsProcessingOutputLayerDefinition(str(self.root/f"{key}.gpkg"),p)
              for key in ("ZONES","SITES","SUMMARY")}
        ctx, outputs, layers, info = self.domain({"FDR":grid,"MASK":m,**args})
        self.assertAlmostEqual(info["area_km2"], 0.000006, places=11)
        self.assertEqual(info["counts"]["cycle"],4)
        for key, layer in layers.items():
            details=ctx.layerToLoadOnCompletionDetails(outputs[key])
            details.postProcessor().postProcessLayer(layer,ctx,None)
            self.assertTrue(layer.isValid())
            if key!="SUMMARY":
                self.assertEqual(layer.renderer().type(),"categorizedSymbol")

    def create_grid(self, name, values, crs=4326, shift=0.0):
        import numpy as np
        from osgeo import gdal, osr
        path = self.root / (name + ".tif")
        with gdal.GetDriverByName("GTiff").Create(
            str(path), len(values[0]), len(values), 1, gdal.GDT_Int32
        ) as ds:
            ds.SetGeoTransform((shift, 1, 0, 2, 0, -1))
            if crs:
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(crs)
                ds.SetSpatialRef(srs)
            ds.GetRasterBand(1).SetNoDataValue(-9999)
            ds.GetRasterBand(1).WriteArray(np.array(values, dtype="int32"))
        return str(path)

    def vector(self, geom, wkt, epsg):
        from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayer
        layer = QgsVectorLayer(f"{geom}?crs=EPSG:{epsg}", geom, "memory")
        feature = QgsFeature()
        feature.setGeometry(QgsGeometry.fromWkt(wkt))
        self.assertTrue(layer.dataProvider().addFeatures([feature])[0])
        return layer

    def test_real_provider_output_and_selection(self):
        from qgis.core import QgsProcessing
        ctx, result, layers, info = self.check({
            "FDR": self.flow, "CHECKS": QgsProcessing.TEMPORARY_OUTPUT,
        })
        cycles = layers["CYCLES"]
        self.assertEqual(cycles.featureCount(), 1)
        row = next(cycles.getFeatures())
        self.assertEqual((row["row0"], row["col0"], row["n_cells"], row["affected"]), (0, 1, 3, 4))
        self.assertTrue(row.geometry().isGeosValid())
        self.assertEqual(row["d8_path"], "4,16,128")
        self.assertAlmostEqual(row.geometry().area(), 3.0)
        cycles.selectByIds([row.id()])
        self.assertTrue(cycles.boundingBoxOfSelected().contains(row.geometry().boundingBox()))
        self.assertEqual(layers["CHECKS"].featureCount(), 3)
        self.assertGreater(layers["SUMMARY"].featureCount(), 0)
        self.assertEqual(result["N_CYCLES"], 1)
        self.assertEqual(info["starts"], 7)
        self.assertEqual(info["excluded"], 1)
        self.assertEqual(info["counts"]["invalid"], 1)
        self.assertEqual(info["unresolved"], 3)
        self.assertEqual(info["crs"], "EPSG:4326")

    def test_two_cell_cycles_have_zoomable_exact_footprints(self):
        from qgis.core import QgsWkbTypes
        for n, (values, path) in enumerate((([[1, 16]], "1,16"),
                                             ([[4], [64]], "4,64"),
                                             ([[2, -9999], [-9999, 32]], "2,32"))):
            with self.subTest(path=path):
                fdr = self.create_grid(f"pair{n}", values)
                ctx, result, layers, info = self.check({"FDR": fdr})
                layer = layers["CYCLES"]
                self.assertEqual(layer.geometryType(), QgsWkbTypes.PolygonGeometry)
                row = next(layer.getFeatures())
                self.assertEqual(row["d8_path"], path)
                geom = row.geometry()
                self.assertTrue(geom.isGeosValid())
                self.assertAlmostEqual(geom.area(), 2.0)
                layer.selectByIds([row.id()])
                self.assertFalse(layer.boundingBoxOfSelected().isEmpty())

    def test_ring_footprint_preserves_hole_and_omits_upstream_cells(self):
        from qgis.core import QgsPointXY
        fdr = self.create_grid("空心", [[1, 1, 4], [64, 1, 4], [64, 16, 16]])
        ctx, result, layers, info = self.check({"FDR": fdr})
        row = next(layers["CYCLES"].getFeatures())
        self.assertEqual((row["n_cells"], row["affected"]), (8, 9))
        self.assertEqual(row["d8_path"], "1,1,4,4,16,16,64,64")
        self.assertAlmostEqual(row.geometry().area(), 8.0)
        self.assertFalse(row.geometry().contains(QgsPointXY(1.5, 0.5)))

    def test_readme_example_matches_both_tools(self):
        from create_demo import create_demo

        target = self.root / "demo"
        fdr, mask = create_demo(target)
        with self.assertRaises(FileExistsError):
            create_demo(target)
        params = {"FDR": str(fdr), "TERMINALS": 3, "MISSING_CRS": "EPSG:3857"}
        _, _, _, net = self.check(params)
        self.assertEqual((net["starts"], net["cycle_count"], net["cycle_cells"]), (21, 1, 2))
        self.assertEqual((net["cycle_starts"], net["counts"]["outlet"]), (9, 12))
        _, _, _, domain = self.domain({**params, "MASK": str(mask), "MASK_RULE": 0})
        self.assertEqual(domain["starts"], 20)
        self.assertEqual(domain["counts"]["cycle"], 9)
        self.assertEqual(domain["counts"]["scope_exit"], 3)
        self.assertEqual(domain["counts"]["outlet"], 8)
        self.assertEqual(domain["reentry_starts"], 3)

    def test_zero_endpoint_and_empty_cycle_layer(self):
        f = self.create_grid("terminal", [[1, 1, 0]])
        ctx, result, layers, info = self.check({"FDR": f, "TERMINALS": 1})
        self.assertEqual(layers["CYCLES"].featureCount(), 0)
        self.assertEqual(info["counts"]["outlet"], 3)
        self.assertEqual(info["unresolved"], 0)
        self.assertEqual(result["N_AFFECTED"], 0)

    def test_network_terminal_profiles_counts_and_feedback(self):
        from qgis.core import QgsProcessingFeedback
        fdr = self.create_grid("profiles", [[1, 1, 256, 0, 91]])
        fb = QgsProcessingFeedback()
        ctx, result, _, info = execute({"FDR": fdr, "TERMINALS": 3}, feedback=fb)
        self.addCleanup(lambda: ctx.temporaryLayerStore().removeAllMapLayers())
        self.assertEqual(info["locations"]["outlet"], 1)
        self.assertEqual(info["counts"]["outlet"], 3)
        self.assertEqual(info["counts"]["invalid"], 1)
        self.assertEqual(result["N_UNRESOLVED"], 2)
        self.assertIn("待核实 2 处", fb.textLog())
        self.assertIn("profiles.tif", fb.textLog())
        _, _, _, custom = self.check({"FDR": fdr, "TERMINALS": 4, "CUSTOM_CODES": "256,91"})
        self.assertEqual(custom["terminal_codes"], [91, 256])
        self.assertEqual(custom["counts"]["outlet"], 4)
        for codes in ("", "1,0", "9999.0", "-9999"):
            with self.assertRaises((self.error, ValueError)):
                execute({"FDR": fdr, "TERMINALS": 4, "CUSTOM_CODES": codes})

    def test_cycle_cell_linkage_and_output_protection(self):
        from qgis.core import QgsProcessing, QgsProcessingOutputLayerDefinition, QgsProject
        project = QgsProject()
        fdr = self.create_grid("互指", [[1, 1, 16]])
        stream = self.create_grid("背景", [[1, 1, -9999]])
        values = {"FDR": fdr, "STREAM": stream, "STREAM_BACKGROUND": True,
                  "CELLS": QgsProcessingOutputLayerDefinition(QgsProcessing.TEMPORARY_OUTPUT, project)}
        ctx, result, layers, info = self.check(values)
        cells = layers["CELLS"]
        self.assertEqual(info["cycle_cells"], 2)
        self.assertEqual([(f["issue_id"], f["step"], f["d8"], f["river"]) for f in cells.getFeatures()],
                         [(1, 1, 1, 1), (1, 2, 16, 0)])
        proc = ctx.layerToLoadOnCompletionDetails(result["CELLS"]).postProcessor()
        proc.postProcessLayer(cells, ctx, None)
        self.assertEqual(cells.renderer().classAttribute(), "river")
        dest = str(self.root / "duplicate.gpkg")
        with self.assertRaises((self.error, ValueError)):
            execute({"FDR": self.flow, "CELLS": dest, "CYCLES": dest})
        self.assertFalse(Path(dest).exists())

    def test_source_mask_optional_and_separate_from_active_domain(self):
        fdr = self.create_grid("dir", [[1, 0, 0, 0]])
        msk = self.create_grid("msk", [[1, 2, 3, 1]])
        active = self.create_grid("active", [[1, 0, 1, 1]])
        params = {"FDR": fdr, "HYDRO_MSK": msk, "TERMINALS": 1}
        _, _, _, report = self.check(params)
        self.assertEqual(report["counts"]["coastal"], 2)
        self.assertEqual(report["counts"]["inland"], 1)
        self.assertEqual(report["counts"]["zero"], 1)
        _, _, _, domain = self.domain({**params, "MASK": active})
        self.assertEqual(domain["external_sites"], {"coastal": 1})
        self.assertEqual(domain["counts"]["inland"], 1)
        with self.assertRaisesRegex(self.error, "MSK"):
            self.check({**params, "TERMINALS": 3})
        with self.assertRaisesRegex(self.error, "错位"):
            self.check({**params, "HYDRO_MSK": self.create_grid("misplaced",[[1,2,3,1]],shift=.5)})

    def test_cancellation_stops_before_creating_report(self):
        from qgis.core import QgsProcessingFeedback
        feedback = QgsProcessingFeedback()
        feedback.cancel()
        report = self.root / "cancelled.json"
        with self.assertRaisesRegex(self.error, "取消"):
            execute({"FDR": self.flow, "REPORT": str(report)}, feedback)
        self.assertFalse(report.exists())

    def test_selected_polygons_only_are_processed(self):
        from qgis.core import QgsProcessingFeatureSourceDefinition, QgsFeature, QgsGeometry, QgsProject
        layer = self.vector("Polygon", "POLYGON ((0 1,2 1,2 2,0 2,0 1))", 4326)
        first = next(layer.getFeatures()).id()
        other = QgsFeature()
        other.setGeometry(QgsGeometry.fromWkt("POLYGON ((3 0,4 0,4 2,3 2,3 0))"))
        self.assertTrue(layer.dataProvider().addFeatures([other])[0])
        project = QgsProject()
        project.addMapLayer(layer)
        layer.selectByIds([first])
        selected = QgsProcessingFeatureSourceDefinition(layer.id(), selectedFeaturesOnly=True)
        ctx, result, layers, info = self.check({"FDR": self.flow, "SCOPE": selected}, project)
        self.assertEqual(info["starts"], 2)
        self.assertTrue(info["scope"]["selected_only"])
        self.assertEqual(result["N_AFFECTED"], 2)
        project.removeAllMapLayers()

    def test_output_to_real_scope_path_is_refused_without_changing_file(self):
        from osgeo import ogr, osr
        from qgis.core import QgsProcessingFeatureSourceDefinition
        path = self.root / "area.gpkg"
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        with ogr.GetDriverByName("GPKG").CreateDataSource(str(path)) as dataset:
            dataset.CreateLayer("area", srs=srs, geom_type=ogr.wkbPolygon)
        before = path.read_bytes()
        uri = f"ogr:dbname='{path.as_posix()}' table=\"output\" (geom)"
        with self.assertRaisesRegex(self.error, "覆盖|已存在"):
            execute({"FDR": self.flow, "SCOPE": QgsProcessingFeatureSourceDefinition(str(path)),
                     "CYCLES": uri})
        self.assertEqual(path.read_bytes(), before)

    def test_persistent_outputs_and_readonly_input(self):
        before = Path(self.flow).read_bytes()
        params = {"FDR": self.flow, "REPORT": str(self.root / "记录.json")}
        params.update({key: str(self.root / (key + ".gpkg")) for key in ("CYCLES", "SUMMARY", "CHECKS")})
        ctx, result, layers, info = self.check(params)
        self.assertEqual(layers["CYCLES"].featureCount(), 1)
        row = next(layers["CYCLES"].getFeatures())
        self.assertAlmostEqual(row.geometry().area(), 3.0)
        self.assertEqual(row["d8_path"], "4,16,128")
        self.assertEqual(Path(self.flow).read_bytes(), before)
        self.assertEqual(Path(result["REPORT"]), self.root / "记录.json")
        self.assertEqual(info["cycle_starts"], 4)

    def test_crs_transform_and_boundary_modes(self):
        polygon = self.vector("Polygon", "POLYGON ((100 120000,220000 120000,220000 214000,100 214000,100 120000))", 3857)
        for mode in (True, False):
            ctx, result, layers, info = self.check({"FDR": self.flow, "SCOPE": polygon, "FOLLOW": mode})
            self.assertEqual(info["starts"], 2)
            self.assertEqual(result["N_CYCLES"], int(mode))
            if mode:
                feature = next(layers["CYCLES"].getFeatures())
                self.assertEqual((feature["affected"], feature["crossed"], feature["outside"]), (2, 2, 2))
            else:
                self.assertEqual(info["counts"]["scope_exit"], 2)

    def test_unknown_raster_crs_requires_explicit_choice_for_overlay(self):
        f = self.create_grid("unknown", [[1,16]], crs=None)
        polygon = self.vector("Polygon", "POLYGON ((0 1,2 1,2 2,0 2,0 1))", 4326)
        with self.assertRaisesRegex(self.error, "坐标系"):
            execute({"FDR": f, "SCOPE": polygon})
        ctx, result, layers, info = self.check({"FDR": f, "SCOPE": polygon, "MISSING_CRS": "EPSG:4326"})
        self.assertEqual(result["N_CYCLES"], 1)
        self.assertEqual(info["crs_source"], "specified")
        self.assertEqual(layers["CYCLES"].crs().authid(), "EPSG:4326")

    def test_known_outlet_and_optional_stream(self):
        stream = self.create_grid("河道", [[1, -9999, -9999, -9999], [-9999]*4])
        outlet = self.vector("Point", "POINT (3.5 0.5)", 4326)
        ctx, result, layers, info = self.check({"FDR": self.flow, "OUTLETS": outlet, "STREAM": stream})
        self.assertEqual(info["counts"]["outlet"], 1)
        self.assertEqual(info["stream_gaps"], 0)
        self.assertEqual(info["stream_unknown"], 1)
        self.assertNotIn("CHECKS",layers)

    def test_river_background_choice_and_point_categories(self):
        from qgis.core import QgsProcessing
        stream = self.create_grid("仅河道", [[1, -9999, -9999, -9999], [-9999]*4])
        for background, category in ((True, "stream_gap"), (False, "stream_unknown")):
            ctx, result, layers, info = self.check({
                "FDR": self.flow, "STREAM": stream, "STREAM_BACKGROUND": background,
                "CHECKS": QgsProcessing.TEMPORARY_OUTPUT,
            })
            self.assertEqual(info["stream_background"], background)
            self.assertEqual([f["category"] for f in layers["CHECKS"].getFeatures()
                              if f["category"].startswith("stream_")], [category])

    def test_provider_limits_persistent_layers_to_new_geopackages(self):
        from qgis.core import QgsApplication
        provider = QgsApplication.processingRegistry().providerById("hydrod8")
        self.assertEqual(provider.supportedOutputVectorLayerExtensions(), ["gpkg"])
        self.assertEqual(provider.supportedOutputTableExtensions(), ["gpkg"])
        for has_geometry in (False, True):
            self.assertEqual(provider.defaultVectorFileExtension(has_geometry), "gpkg")

    def test_auto_extension_and_sidecars_cannot_overwrite_existing_data(self):
        from hydro_d8.results import validate_destinations
        from hydro_d8.network import AuditError
        existing = self.root / "area.gpkg"
        existing.write_bytes(b"existing")
        (self.root / "fdr.prj").write_bytes(b"existing")
        for key, target in (("CYCLES", "area"), ("CYCLES", "fdr.shp"),
                            ("SUMMARY", "stats.shp"), ("CYCLES", "line.csv"),
                            ("CHECKS", "point.geojson"), ("CYCLES", "line.gpkg|layername=other")):
            with self.subTest(target=target), self.assertRaises(AuditError):
                validate_destinations({key: str(self.root / target)}, [self.root / "fdr.asc"])
        with self.assertRaises((self.error, ValueError)):
            execute({"FDR": self.flow, "CYCLES": str(existing.with_suffix(""))})
        self.assertEqual(existing.read_bytes(), b"existing")

    def test_misalignment_fails_before_outputs(self):
        stream = self.create_grid("错位", [[1]*4]*2, shift=0.5)
        report = self.root / "不应生成.json"
        with self.assertRaisesRegex(self.error, "错位"):
            execute({"FDR": self.flow, "STREAM": stream, "REPORT": str(report)})
        self.assertFalse(report.exists())

    def test_bad_destination_never_overwrites_input(self):
        before = Path(self.flow).read_bytes()
        with self.assertRaises((self.error, ValueError)):
            execute({"FDR": self.flow, "REPORT": self.flow})
        self.assertEqual(Path(self.flow).read_bytes(), before)

    def test_wrapped_and_provider_outputs_cannot_alias_another_layer(self):
        from qgis.core import QgsProcessingOutputLayerDefinition
        from hydro_d8.results import validate_destinations
        from hydro_d8.network import AuditError
        gpkg = self.root / "同名.gpkg"
        uri = f"ogr:dbname='{gpkg.as_posix()}' table=\"out\" (geom)"
        with self.assertRaises(AuditError):
            validate_destinations({"SUMMARY": QgsProcessingOutputLayerDefinition(uri)}, [gpkg])
        with self.assertRaises(AuditError):
            validate_destinations({"CYCLES": str(gpkg), "SUMMARY": uri}, [])
        with self.assertRaises(AuditError):
            validate_destinations({"CYCLES": str(self.root / "scope.dbf")}, [self.root / "scope.shp"])

    def test_selection_input_protection_for_scope_and_stations(self):
        from qgis.core import QgsProcessingContext, QgsProcessingFeatureSourceDefinition
        from hydro_d8.algorithm import _input_vector_path
        from qgis.core import QgsApplication, QgsVectorLayer
        from osgeo import ogr, osr
        alg = QgsApplication.processingRegistry().createAlgorithmById(ALGORITHM)
        ctx = QgsProcessingContext()
        self.addCleanup(lambda: ctx.temporaryLayerStore().removeAllMapLayers())
        for key, kind in (("SCOPE", ogr.wkbPolygon), ("OUTLETS", ogr.wkbPoint)):
            path = self.root / (key + ".gpkg")
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            with ogr.GetDriverByName("GPKG").CreateDataSource(str(path)) as source:
                source.CreateLayer("features", srs=srs, geom_type=kind)
            layer = QgsVectorLayer(str(path), key, "ogr")
            self.assertTrue(layer.isValid())
            ctx.temporaryLayerStore().addMapLayer(layer)
            value = QgsProcessingFeatureSourceDefinition(layer.id(), True)
            self.assertEqual(_input_vector_path(alg, {key: value}, key, ctx), path.resolve())

    def test_previous_results_are_never_mixed_with_a_failed_rerun(self):
        existing = self.root / "已完成.json"
        existing.write_text("prior report", encoding="utf-8")
        cycles = self.root / "should_not_exist.gpkg"
        with self.assertRaisesRegex(self.error, "已存在"):
            execute({"FDR": self.flow, "CYCLES": str(cycles), "REPORT": str(existing)})
        self.assertEqual(existing.read_text(encoding="utf-8"), "prior report")
        self.assertFalse(cycles.exists())

    def test_desktop_postprocessing_and_metadata(self):
        from qgis.core import QgsProcessing, QgsProcessingOutputLayerDefinition, QgsProject
        project = QgsProject()
        output = QgsProcessingOutputLayerDefinition(QgsProcessing.TEMPORARY_OUTPUT, project)
        ctx, result, layers, info = self.check({"FDR": self.flow, "CYCLES": output})
        self.assertEqual(info["version"], "0.2.1")
        self.assertEqual(info["fdr_nodata"], -9999)
        details = ctx.layerToLoadOnCompletionDetails(result["CYCLES"])
        processor = details.postProcessor()
        self.assertIsNotNone(processor)
        processor.postProcessLayer(layers["CYCLES"], ctx, None)
        self.assertEqual(layers["CYCLES"].attributeDisplayName(2), "受影响起点数")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip", type=Path, help="Trusted, locally built plugin archive")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="hydro_profile_") as folder:
        app = start_qgis(Path(folder), args.zip)
        try:
            load_provider()
            unload_provider()
            load_provider(processing_only=True)
            print("QGIS plugin install / load / unload / reload OK")
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(PluginTests)
            passed = unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()
            unload_provider()
        finally:
            app.exitQgis()
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
