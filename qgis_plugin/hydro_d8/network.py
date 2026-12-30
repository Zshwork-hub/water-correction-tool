"""Read-only D8 audit. Cell ids always use the full raster width."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol

import numpy as np

D8 = {
    1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
    16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
}
MAX_CELLS = 1_200_000
MAX_WINDOW = 4_000_000
BLOCK_SIZE = 128
TERMINAL_MODES = ("unknown", "zero", "legacy", "exit_256", "custom")
_CODES = {"unknown": (), "zero": (0,), "legacy": (0, -1), "exit_256": (256,)}
CONFIRMED = frozenset({"outlet", "coastal", "inland"})


class AuditError(ValueError):
    """Input ambiguity or a limit that prevents a complete audit."""


class AuditCancelled(Exception):
    pass


def terminal_codes(mode, custom_codes=()):
    if mode == "custom":
        if not custom_codes or any(type(v) is not int or not -(2**31) <= v < 2**31
                                   or v in D8 for v in custom_codes):
            raise AuditError("自定义终点须为 32 位整数，不能使用有效 D8 方向码。")
        return frozenset(custom_codes)
    if mode not in _CODES:
        raise AuditError("未知的终点约定。")
    return frozenset(_CODES[mode])


def parse_terminal_codes(text):
    fields = text.replace("，", ",").split(",")
    if not all(re.fullmatch(r"[+-]?[0-9]{1,10}", field.strip()) for field in fields):
        raise AuditError("请填写自定义终点整数，多个值用逗号分隔，例如 0,256。")
    return terminal_codes("custom", {int(field) for field in fields})


def terminal_kind(code, mode, codes, cell, hydro_mask):
    if mode == "zero" and code == 0 and hydro_mask is not None:
        return {2: "coastal", 3: "inland"}.get(hydro_mask.value(cell), "zero")
    if code in codes:
        return "inland" if mode == "legacy" and code == -1 else "outlet"
    return {0: "zero", -1: "minus_one"}.get(code, "invalid")


class Grid(Protocol):
    height: int
    width: int

    def value(self, cell: int) -> Optional[float]:
        """Return None for a masked or NoData cell."""


@dataclass(frozen=True)
class StudyArea:
    row: int
    col: int
    height: int
    width: int
    mask: Optional[np.ndarray] = None

    def validate(self, grid: Grid):
        if (min(self.row, self.col) < 0 or min(self.height, self.width) <= 0
                or self.row + self.height > grid.height or self.col + self.width > grid.width):
            raise AuditError("起算范围超出流向栅格或为空。")
        if self.mask is not None and self.mask.shape != (self.height, self.width):
            raise AuditError("范围掩膜尺寸与窗口不一致。")
        if self.width * self.height > MAX_WINDOW:
            raise AuditError("范围外包窗口超过上限，请缩小或分区检查。")

    def contains(self, cell, stride):
        row, col = divmod(cell, stride)
        i, j = row - self.row, col - self.col
        return (0 <= i < self.height and 0 <= j < self.width
                and (self.mask is None or bool(self.mask[i, j])))

    def cells(self, stride):
        # Finish each global tile before moving across a wide raster.
        for top in range(self.row // BLOCK_SIZE * BLOCK_SIZE, self.row + self.height, BLOCK_SIZE):
            for left in range(self.col // BLOCK_SIZE * BLOCK_SIZE, self.col + self.width, BLOCK_SIZE):
                lo = max(0, left - self.col)
                hi = min(self.width, left + BLOCK_SIZE - self.col)
                for row in range(max(self.row, top), min(self.row + self.height, top + BLOCK_SIZE)):
                    start = row * stride + self.col + lo
                    if self.mask is None:
                        yield from range(start, start + hi - lo)
                    else:
                        for j in np.flatnonzero(self.mask[row-self.row, lo:hi]):
                            yield start + int(j)


@dataclass
class Destination:
    kind: str
    cells: tuple[int, ...]
    outside: int = 0
    affected: int = 0
    crossed: int = 0
    code: Optional[float] = None


@dataclass
class AuditResult:
    counts: Counter = field(default_factory=Counter)
    excluded: int = 0
    crossed: int = 0
    visited: int = 0
    cycles: list[Destination] = field(default_factory=list)
    ends: list[Destination] = field(default_factory=list)
    stream_gaps: list[tuple[int, int]] = field(default_factory=list)
    stream_unknown: list[tuple[int, int]] = field(default_factory=list)
    unused_outlets: set[int] = field(default_factory=set)

    @property
    def starts(self):
        return sum(self.counts.values())

    @property
    def unresolved(self):
        return self.starts - self.counts["cycle"] - sum(self.counts[key] for key in CONFIRMED)

    @property
    def locations(self):
        counts = Counter(end.kind for end in self.ends)
        counts["cycle"] = len(self.cycles)
        return counts

    @property
    def unresolved_sites(self):
        return sum(end.kind not in CONFIRMED for end in self.ends)


def audit_network(
    grid: Grid, *, area: Optional[StudyArea] = None, stream: Optional[Grid] = None,
    outlets=(), terminal_mode: str = "unknown", follow_outside: bool = True,
    stream_background: bool = False, custom_codes=(), hydro_mask: Optional[Grid] = None,
    limit: int = MAX_CELLS, cancelled: Callable[[], bool] = lambda: False,
    progress: Optional[Callable[[float], None]] = None,
    path_observer: Optional[Callable[[list[int], Optional[int], Destination], None]] = None,
) -> AuditResult:
    """Trace once per unique downstream segment. Count only in-scope, non-NoData starts."""
    area = area or StudyArea(0, 0, grid.height, grid.width)
    area.validate(grid)
    if stream is not None and (stream.width, stream.height) != (grid.width, grid.height):
        raise AuditError("河道和流向栅格尺寸不一致。")
    if hydro_mask is not None:
        if terminal_mode != "zero" or (hydro_mask.width, hydro_mask.height) != (grid.width, grid.height):
            raise AuditError("MSK 只适用于 HydroSHEDS 0 终点方案且必须与流向同网格。")
    codes = terminal_codes(terminal_mode, custom_codes)
    total = (int(np.count_nonzero(area.mask)) if area.mask is not None
             else area.width * area.height)
    if total == 0:
        raise AuditError("范围内没有栅格中心。")
    if not 0 < limit <= MAX_CELLS or total > limit:
        raise AuditError(f"起算格数或访问预算超过上限（最多 {MAX_CELLS:,} 格），请缩小范围。")

    result = AuditResult(unused_outlets=set(outlets))
    known = set(result.unused_outlets)
    width = grid.width
    memo: dict[int, Destination] = {}
    via_outside: set[int] = set()

    def terminal(kind, cell, code):
        # Never cut a real arrow at a station. A known outlet can only confirm a stop.
        if cell in known and (kind in CONFIRMED or kind in {"edge", "nodata", "zero", "minus_one"}):
            result.unused_outlets.discard(cell)
            if kind not in CONFIRMED:
                kind = "outlet"
        end = Destination(kind, (cell,), code=code)
        result.ends.append(end)
        return end

    def trace(start, first_code):
        positions = {}
        path = []
        cell = start
        code = first_code
        while True:
            if cell in memo:
                dest = memo[cell]
                crossed = cell in via_outside
                break
            if cell in positions:
                ring = path[positions[cell]:]
                anchor = ring.index(min(ring))
                cycle = tuple(ring[anchor:] + ring[:anchor])
                outside = sum(not area.contains(p, width) for p in cycle)
                dest = Destination("cycle", cycle, outside)
                result.cycles.append(dest)
                crossed = bool(outside)
                break
            if len(memo) + len(path) >= limit:
                raise AuditError(f"下游追踪达到 {limit:,} 格访问上限。请缩小研究范围。")
            if len(path) % 512 == 0 and cancelled():
                raise AuditCancelled()
            positions[cell] = len(path)
            path.append(cell)
            crossed = False
            delta = D8.get(code)
            if delta is None:
                kind = terminal_kind(code, terminal_mode, codes, cell, hydro_mask)
                dest = terminal(kind, cell, code)
                break
            row, col = divmod(cell, width)
            row += delta[0]
            col += delta[1]
            if not (0 <= row < grid.height and 0 <= col < width):
                dest = terminal("edge", cell, code)
                break
            nxt = row * width + col
            if not follow_outside and not area.contains(nxt, width):
                dest = terminal("scope_exit", cell, code)
                break
            value = grid.value(nxt)
            if value is None:
                dest = terminal("nodata", cell, code)
                break
            if stream is not None and stream.value(cell) == 1:
                downstream = stream.value(nxt)
                if downstream == 0 or (stream_background and downstream is None):
                    result.stream_gaps.append((cell, nxt))
                elif downstream != 1:
                    result.stream_unknown.append((cell, nxt))
            cell, code = nxt, value

        # Notify before memoization: the observer can distinguish a new loop
        # from a path joining an already classified suffix.
        if path_observer is not None:
            path_observer(path, cell if cell in memo else None, dest)
        # Crossing belongs to the path from each start, not to the whole basin.
        for item in reversed(path):
            crossed = crossed or not area.contains(item, width)
            if crossed:
                via_outside.add(item)
            memo[item] = dest
        return dest

    for index, start in enumerate(area.cells(width)):
        if index % 512 == 0:
            if cancelled():
                raise AuditCancelled()
            if progress:
                progress(index / total)
        dest = memo.get(start)
        if dest is None:
            value = grid.value(start)
            if value is None:
                result.excluded += 1
                continue
            dest = trace(start, value)
        dest.affected += 1
        result.counts[dest.kind] += 1
        if start in via_outside:
            dest.crossed += 1
            result.crossed += 1
    result.visited = len(memo)
    result.cycles.sort(key=lambda cycle: (-cycle.affected, cycle.cells[0]))
    result.ends.sort(key=lambda end: (-end.affected, end.cells[0]))
    # The destination becomes known after tracing. Exempt the last step only.
    def enters_stop(edge):
        dest = memo[edge[1]]
        return dest.kind in CONFIRMED and dest.cells[0] == edge[1]

    result.stream_gaps = [edge for edge in result.stream_gaps if not enters_stop(edge)]
    result.stream_unknown = [edge for edge in result.stream_unknown if not enters_stop(edge)]
    result.stream_gaps.sort()
    result.stream_unknown.sort()
    if cancelled():
        raise AuditCancelled()
    if progress:
        progress(1.0)
    return result
