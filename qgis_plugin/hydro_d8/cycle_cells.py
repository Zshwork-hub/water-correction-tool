"""Per-cell cycle polygons and project-local QGIS symbology."""

from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    QgsCategorizedSymbolRenderer, QgsFillSymbol, QgsGeometry, QgsGeometryGeneratorSymbolLayer,
    QgsRectangle, QgsRendererCategory,
)


INT = QMetaType.Type.Int
COLUMNS = [
    ("issue_id", INT), ("step", INT), ("row0", INT), ("col0", INT),
    ("d8", INT), ("river", INT), ("affected", INT), ("n_cells", INT),
]
ALIASES = {
    "issue_id": "编号", "step": "环内步号（从 1 起）", "row0": "行号（从 0 起）",
    "col0": "列号（从 0 起）", "d8": "D8 流向", "river": "河道（1 是，0 否，空值未知）",
    "affected": "受影响起点数", "n_cells": "环长（格）",
}


def cycle_cells(grid, result, stream=None, stream_background=False):
    """Yield only cycle members, preserving the issue and path order of CYCLES."""
    x, dx, _, y, _, dy = grid.transform
    for issue_id, ring in enumerate(result.cycles, start=1):
        for step, cell in enumerate(ring.cells, start=1):
            row, col = divmod(cell, grid.width)
            river = None
            if stream is not None:
                value = stream.value(cell)
                if value in (0, 1):
                    river = int(value)
                elif value is None and stream_background:
                    river = 0
            rect = QgsRectangle(x+col*dx, y+(row+1)*dy, x+(col+1)*dx, y+row*dy)
            attrs = [issue_id, step, row, col, int(grid.value(cell)), river,
                     ring.affected, len(ring.cells)]
            yield attrs, QgsGeometry.fromRect(rect)


# ESRI codes double every clockwise 45 degrees from east. Rotate in the unit
# cell before scaling so diagonals follow the centres of rectangular cells too.
_ARROW = """
with_variable('centre', centroid($geometry),
    translate(
        scale(
            rotate(geom_from_wkt('POLYGON ((-0.36 -0.06, 0.03 -0.06, 0.03 -0.21,
                0.37 0, 0.03 0.21, 0.03 0.06, -0.36 0.06, -0.36 -0.06))'),
                45 * log(2, "d8"), make_point(0, 0)),
            bounds_width($geometry), bounds_height($geometry), make_point(0, 0)),
        x(@centre), y(@centre)))
"""


def style_cycle_cells(layer):
    """Attach native, serializable symbols to the layer, not its data source."""
    categories = []
    for value, label, color in (
        (1, "河道", "#b6e2fa"), (0, "非河道", "#e1e4e7"), (None, "河道未知", "#faf7ed"),
    ):
        symbol = QgsFillSymbol.createSimple({
            "color": color, "outline_color": "#8c989f", "outline_width": "0.15",
        })
        arrow = QgsGeometryGeneratorSymbolLayer.create({
            "geometryModifier": _ARROW, "SymbolType": "Fill",
        })
        arrow.setSubSymbol(QgsFillSymbol.createSimple({
            "color": "#193e54", "outline_style": "no",
        }))
        symbol.appendSymbolLayer(arrow)
        categories.append(QgsRendererCategory(value, symbol, label))
    layer.setRenderer(QgsCategorizedSymbolRenderer("river", categories))
