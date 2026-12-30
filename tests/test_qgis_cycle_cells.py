"""Run with the QGIS Python launcher; no plugin installation or user profile."""

import os
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

HAS_QGIS = find_spec("qgis") is not None
if HAS_QGIS:
    from qgis.PyQt.QtCore import QMetaType, QSettings, QSize
    from qgis.core import (
        NULL, QgsApplication, QgsFeature, QgsField, QgsMapRendererParallelJob,
        QgsMapSettings, QgsProject, QgsRectangle, QgsVectorFileWriter, QgsVectorLayer,
        QgsWkbTypes,
    )

    from qgis_plugin.hydro_d8.cycle_cells import ALIASES, COLUMNS, cycle_cells, style_cycle_cells
    from qgis_plugin.hydro_d8.network import audit_network


class Grid:
    def __init__(self, rows, transform=(0, 1, 0, 2, 0, -1)):
        self.width, self.height = len(rows[0]), len(rows)
        self.transform = transform
        self.values = [value for row in rows for value in row]

    def value(self, cell):
        return self.values[cell]


@unittest.skipUnless(HAS_QGIS, "requires QGIS Python")
class CycleCellsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if QgsApplication.instance() is not None:
            raise unittest.SkipTest("Run separately to avoid sharing an active application")
        tmp = tempfile.TemporaryDirectory(prefix="hydro_cycle_cells_")
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        env = patch.dict(os.environ, QT_QPA_PLATFORM="offscreen", QGIS_CUSTOM_CONFIG_PATH=tmp.name)
        env.start()
        cls.addClassCleanup(env.stop)
        cls.addClassCleanup(QSettings.setDefaultFormat, QSettings.defaultFormat())
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, tmp.name)
        QgsApplication.setPrefixPath(os.environ["QGIS_PREFIX_PATH"], True)
        cls.app = QgsApplication([], False, tmp.name)
        cls.app.initQgis()
        cls.addClassCleanup(cls.app.exitQgis)
        if not Path(cls.app.qgisSettingsDirPath()).resolve().is_relative_to(cls.root.resolve()):
            raise RuntimeError("QGIS profile is not isolated")

    def test_sorted_cycles_reset_steps_and_exclude_upstream_cells(self):
        grid = Grid([[1, 16, None, 4], [None, 1, 1, 16]], (10, 2.5, 0, 50, 0, -4))
        rows = cycle_cells(grid, audit_network(grid))
        self.assertIs(iter(rows), rows)
        names = [name for name, kind in COLUMNS]
        self.assertEqual(set(names), set(ALIASES))
        self.assertTrue(all(kind == QMetaType.Type.Int for _, kind in COLUMNS))
        actual = []
        for attrs, geom in rows:
            data = dict(zip(names, attrs, strict=True))
            actual.append(tuple(data[k] for k in ("issue_id", "step", "row0", "col0",
                                                  "d8", "river", "affected", "n_cells")))
            x, y = 10 + 2.5 * data["col0"], 50 - 4 * data["row0"]
            self.assertEqual(geom.wkbType(), QgsWkbTypes.Polygon)
            self.assertEqual(geom.boundingBox(), QgsRectangle(x, y - 4, x + 2.5, y))
            self.assertEqual(geom.area(), 10)
        self.assertEqual(actual, [
            (1, 1, 1, 2, 1, None, 4, 2), (1, 2, 1, 3, 16, None, 4, 2),
            (2, 1, 0, 0, 1, None, 2, 2), (2, 2, 0, 1, 16, None, 2, 2),
        ])
        empty = Grid([[0]])
        self.assertEqual(list(cycle_cells(empty, audit_network(empty))), [])

    def test_stream_nodata_is_background_only_by_explicit_choice(self):
        grid = Grid([[1, 4], [64, 16]])
        result = audit_network(grid)
        stream = Grid([[1, 0], [9, None]])
        index = [name for name, _ in COLUMNS].index("river")

        def rivers(source, background=False):
            return [attrs[index] for attrs, _ in cycle_cells(grid, result, source, background)]

        self.assertEqual(rivers(stream), [1, 0, None, None])
        self.assertEqual(rivers(stream, True), [1, 0, 0, None])
        self.assertEqual(rivers(None, True), [None] * 4)

    def test_mutual_pairs_render_all_directions_after_project_reload(self):
        grid = Grid([[1, 16, 4, 2, 8], [None, None, 64, 128, 32]], (0, 2, 0, 2, 0, -1))
        stream = Grid([[1, 0, None, 1, 0], [None] * 5])
        memory = QgsVectorLayer("Polygon?crs=EPSG:3857", "cells", "memory")
        provider = memory.dataProvider()
        self.assertTrue(provider.addAttributes([QgsField(k, t) for k, t in COLUMNS]))
        memory.updateFields()
        for attrs, geometry in cycle_cells(grid, audit_network(grid), stream):
            feature = QgsFeature(memory.fields())
            feature.setAttributes(attrs)
            feature.setGeometry(geometry)
            self.assertTrue(provider.addFeature(feature))
        memory.updateExtents()
        project = QgsProject()
        self.addCleanup(project.clear)
        gpkg = self.root / "cells.gpkg"
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = "GPKG"
        error, message, *_ = QgsVectorFileWriter.writeAsVectorFormatV3(
            memory, str(gpkg), project.transformContext(), options)
        self.assertEqual(error, QgsVectorFileWriter.NoError, message)
        layer = QgsVectorLayer(str(gpkg), "cells", "ogr")
        self.assertTrue(layer.isValid())
        self.assertEqual(layer.featureCount(), 8)
        self.assertEqual(next(f["river"] for f in layer.getFeatures() if f["d8"] == 4), NULL)
        before = gpkg.read_bytes()
        project.addMapLayer(layer)
        style_cycle_cells(layer)
        self.check_arrows(layer, zoom_out=1)
        path = str(self.root / "cycles.qgz")
        self.assertTrue(project.write(path))
        project.clear()
        self.assertTrue(project.read(path))
        self.check_arrows(project.mapLayersByName("cells")[0], zoom_out=2)
        self.assertEqual(gpkg.read_bytes(), before)

    def check_arrows(self, layer, zoom_out):
        settings = QgsMapSettings()
        settings.setLayers([layer])
        settings.setDestinationCrs(layer.crs())
        settings.setExtent(QgsRectangle(0, 2 - 2*zoom_out, 10*zoom_out, 2))
        settings.setOutputSize(QSize(1000, 200))
        job = QgsMapRendererParallelJob(settings)
        job.start()
        job.waitForFinished()
        self.assertFalse(job.errors())
        image = job.renderedImage()
        width, height = 200 // zoom_out, 100 // zoom_out
        river, land, unknown = [image.pixelColor(i*width + 8, 8) for i in range(3)]
        self.assertGreater(river.blue(), river.red() + 20)
        self.assertLess(abs(land.blue() - land.red()), 10)
        self.assertNotEqual(unknown, land)
        self.assertNotEqual(unknown, river)
        self.assertEqual(image.pixelColor(width // 2, height * 3 // 2), settings.backgroundColor())
        # Screen y increases southward. The head is wider than the shaft.
        for col, row, dx, dy in [(0, 0, 1, 0), (1, 0, -1, 0), (2, 0, 0, 1),
                                 (2, 1, 0, -1), (3, 0, 1, 1), (4, 1, -1, -1),
                                 (4, 0, -1, 1), (3, 1, 1, -1)]:
            with self.subTest(col=col, row=row):
                def ink(along, across=0):
                    x = int((col + 0.5 + dx*along - dy*across) * width)
                    y = int((row + 0.5 + dy*along + dx*across) * height)
                    return image.pixelColor(x, y).value() < 130

                self.assertTrue(ink(-0.2) and ink(0.2))
                self.assertFalse(ink(-0.44) or ink(0.44))
                head, tail = [sum(ink(d, i/100) for i in range(-20, 21, 2)) for d in (0.1, -0.1)]
                self.assertGreater(head, tail * 1.4)


if __name__ == "__main__":
    unittest.main()
