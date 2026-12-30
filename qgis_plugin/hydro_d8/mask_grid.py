"""Read integer-aligned raster masks and compare cell-centre selections."""

import math
from contextlib import nullcontext

import numpy as np

from .network import MAX_CELLS, AuditCancelled, AuditError, StudyArea


def _offset(origin, step, mask_origin, mask_step, size):
    # Work in signed pixel units, including the negative north-up row step.
    position = (mask_origin - origin) / step
    if not math.isfinite(position):
        raise AuditError("掩膜与流向栅格的偏移无效。")
    offset = round(position)
    error = position - offset
    drift = (mask_step - step) / step
    if max(abs(error), abs(drift), abs(error + size * drift)) > 1e-6:
        raise AuditError("掩膜与流向栅格分辨率不一致或网格错位，请先对齐。")
    return offset


def _window(grid, mask):
    if grid.crs_wkt and mask.crs_wkt:
        from osgeo import osr

        if not osr.SpatialReference(grid.crs_wkt).IsSame(osr.SpatialReference(mask.crs_wkt)):
            raise AuditError("掩膜与流向栅格坐标系不一致。")
    x, dx, _, y, _, dy = grid.transform
    mx, mdx, _, my, _, mdy = mask.transform
    row = _offset(y, dy, my, mdy, mask.height)
    col = _offset(x, dx, mx, mdx, mask.width)
    area = StudyArea(row, col, mask.height, mask.width)
    area.validate(grid)
    return area


def mask_area(grid, mask, mode="one", cancelled=lambda: False):
    """Select ones or all valid cells from an open RasterGrid or a mask path.

    The FDR grid stays open. Offsets are zero-based [row, col] in that grid.
    """
    from .raster import RasterGrid

    if cancelled():
        raise AuditCancelled()
    if mode not in ("one", "valid"):
        raise AuditError("未知的掩膜模式，请选择值为 1 或全部有效格。")
    source = nullcontext(mask) if isinstance(mask, RasterGrid) else RasterGrid(mask)
    with source as raster:
        window = _window(grid, raster)
        selected = np.empty((window.height, window.width), dtype=bool)
        active = zeros = ones = valid_count = 0
        block = raster.BLOCK
        for top in range(0, window.height, block):
            for left in range(0, window.width, block):
                # RasterGrid combines the band's NoData and its GDAL validity mask.
                values, missing = raster._read(top, left)
                if cancelled():
                    raise AuditCancelled()
                valid = ~missing
                if np.any(valid & ~np.isfinite(values)):
                    raise AuditError("掩膜有效格中含有非有限值（NaN 或 Inf），请检查 NoData 设置。")
                is_one = valid & (values == 1)
                valid_count += int(np.count_nonzero(valid))
                zeros += int(np.count_nonzero(valid & (values == 0)))
                ones += int(np.count_nonzero(is_one))
                active = ones if mode == "one" else valid_count
                if active > MAX_CELLS:
                    raise AuditError(f"掩膜起算格数超过上限（最多 {MAX_CELLS:,} 格），请缩小范围。")
                selected[top:top+block, left:left+block] = is_one if mode == "one" else valid
    if not active:
        raise AuditError("掩膜中没有值为 1 的有效格。" if mode == "one" else "掩膜范围为空，没有有效格。")
    stats = {
        "active": active, "zeros": zeros, "ones": ones, "other": valid_count - zeros - ones,
        "missing": selected.size - valid_count, "offset": [window.row, window.col],
    }
    return StudyArea(window.row, window.col, window.height, window.width, selected), stats


def compare_areas(area, reference, grid):
    """Return cell-centre IoU and labels: 0 neither, 1 mask, 2 reference, 3 both."""
    area.validate(grid)
    reference.validate(grid)
    row = min(area.row, reference.row)
    col = min(area.col, reference.col)
    height = max(area.row + area.height, reference.row + reference.height) - row
    width = max(area.col + area.width, reference.col + reference.width) - col
    # Two tiny, distant inputs can still have an oversized bounding window.
    StudyArea(row, col, height, width).validate(grid)
    labels = np.zeros((height, width), dtype=np.uint8)
    for source, bit in ((area, 1), (reference, 2)):
        i, j = source.row - row, source.col - col
        view = labels[i:i+source.height, j:j+source.width]
        if source.mask is None:
            view |= bit
        else:
            np.bitwise_or(view, bit, out=view, where=np.asarray(source.mask, dtype=bool))

    mask_only, reference_only, both = (int(np.count_nonzero(labels == k)) for k in (1, 2, 3))
    union = mask_only + reference_only + both
    if not union:
        raise AuditError("掩膜与参考范围的并集为空，无法计算交并比。")
    stats = {
        "mask_only": mask_only, "reference_only": reference_only, "both": both,
        "union": union, "iou": both / union,
    }
    return StudyArea(row, col, height, width, labels), stats
