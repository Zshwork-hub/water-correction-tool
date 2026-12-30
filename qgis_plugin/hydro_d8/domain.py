"""Strict Mask connectivity, independent of a model's travel-time scheme."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .network import (
    D8, MAX_CELLS, AuditCancelled, AuditError, audit_network, terminal_codes, terminal_kind,
)


@dataclass
class Site:
    kind: str
    cell: int
    length: int = 0
    affected: int = 0
    reached: Optional[int] = None
    external: Optional[str] = None
    return_cell: Optional[int] = None


@dataclass
class DomainResult:
    sites: list[Site]
    labels: np.ndarray
    reached: Optional[np.ndarray]
    counts: Counter
    outside_visited: int


def _outside_routes(grid, area, sites, mode, codes, hydro_mask, budget, cancelled):
    """Only probe the first trip outside. Do not splice it into the in-Mask path."""
    memo = {}
    width = grid.width

    def next_cell(cell, value):
        r, c = divmod(cell, width)
        dr, dc = D8[value]
        if 0 <= r+dr < grid.height and 0 <= c+dc < width:
            return (r+dr)*width+c+dc
        return None

    for site in sites:
        if site.kind != "scope_exit":
            continue
        if cancelled():
            raise AuditCancelled()
        cell = next_cell(site.cell, grid.value(site.cell))
        path = set()
        while True:
            if cell is None:
                outcome = ("edge", None)
                break
            if area.contains(cell, width):
                outcome = ("reentry", cell)
                break
            if cell in memo:
                outcome = memo[cell]
                break
            if cell in path:
                outcome = ("cycle", None)
                break
            if len(memo) + len(path) >= budget:
                raise AuditError("域外追踪超过总访问上限，请缩小范围或关闭域外追踪。")
            if len(path) % 512 == 0 and cancelled():
                raise AuditCancelled()
            path.add(cell)
            code = grid.value(cell)
            if code is None:
                outcome = ("nodata", None)
                break
            if code not in D8:
                outcome = (terminal_kind(code, mode, codes, cell, hydro_mask), None)
                break
            cell = next_cell(cell, code)
        for step in path:
            memo[step] = outcome
        site.external, site.return_cell = outcome
    return len(memo)


def audit_domain(grid, area, *, target=None, terminal_mode="unknown", custom_codes=(), hydro_mask=None,
                 trace_outside=True, limit=MAX_CELLS, cancelled=lambda: False, progress=None):
    """Partition every active cell, including missing FDR. Target is a waypoint, not a sink."""
    area.validate(grid)
    codes = terminal_codes(terminal_mode, custom_codes)
    if target is not None:
        if not area.contains(target, grid.width):
            raise AuditError("目标出口不在 Mask 有效格内，请核对点位和掩膜规则。")
        code = grid.value(target)
        if code is None or (code not in D8 and code not in codes and code not in (0, -1)):
            raise AuditError("目标所在格的流向缺失或非法，无法判断可达性。")
    labels = np.zeros((area.height, area.width), dtype=np.int32)
    reached = np.zeros_like(labels, dtype=bool) if target is not None else None
    unsorted = []
    site_ids = {}

    def local(cell):
        r, c = divmod(cell, grid.width)
        return r-area.row, c-area.col

    def classify(path, join, dest):
        anchor = dest.cells[0]
        key = site_ids.get(anchor)
        if key is None:
            unsorted.append(Site(dest.kind, anchor, len(dest.cells) if dest.kind == "cycle" else 0))
            key = site_ids[anchor] = len(unsorted)
        # A target within a ring is reachable by every member, whichever
        # member the traversal first entered. A downstream target never
        # retroactively makes a path crossing the Mask boundary reachable.
        hit = False
        if reached is not None:
            hit = (reached[local(join)] if join is not None
                   else dest.kind == "cycle" and target in dest.cells)
        for cell in reversed(path):
            pos = local(cell)
            labels[pos] = key
            if reached is not None:
                hit = hit or cell == target
                reached[pos] = hit

    network = audit_network(
        grid, area=area, follow_outside=False, terminal_mode=terminal_mode,
        custom_codes=codes, hydro_mask=hydro_mask, limit=limit, cancelled=cancelled,
        progress=progress, path_observer=classify)
    counts = network.counts.copy()
    active = network.starts + network.excluded
    if network.excluded:
        counts["missing"] = network.excluded
    del network, site_ids
    if counts["missing"]:
        missing = labels == 0
        if area.mask is not None:
            missing &= area.mask.astype(bool, copy=False)
        for i, (r, c) in enumerate(zip(*np.nonzero(missing))):
            if i % 512 == 0 and cancelled():
                raise AuditCancelled()
            cell = (area.row+int(r))*grid.width + area.col+int(c)
            unsorted.append(Site("missing", cell))
            labels[r,c] = len(unsorted)
    sizes = np.bincount(labels.ravel(), minlength=len(unsorted)+1)
    hits = np.bincount(labels[reached], minlength=len(unsorted)+1) if reached is not None else None
    for k, site in enumerate(unsorted, 1):
        site.affected = int(sizes[k])
        if hits is not None:
            site.reached = int(hits[k])
        if site.kind == "scope_exit":
            site.external = "unchecked"
    if sum(site.affected for site in unsorted) != active:
        raise AuditError("有效域分组不完整，请检查输入。")
    order = sorted(range(len(unsorted)), key=lambda k: (-unsorted[k].affected, unsorted[k].cell))
    index = np.zeros(len(unsorted)+1, dtype=np.int32)
    sites = []
    for i, k in enumerate(order, 1):
        index[k+1] = i
        sites.append(unsorted[k])
    labels = index[labels]
    del order, unsorted
    if cancelled():
        raise AuditCancelled()
    outside_visited = 0
    if trace_outside:
        outside_visited = _outside_routes(
            grid, area, sites, terminal_mode, codes, hydro_mask, limit-active, cancelled)
    return DomainResult(sites, labels, reached, counts, outside_visited)
