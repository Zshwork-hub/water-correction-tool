"""Synthetic D8 networks. No QGIS, GDAL or real project files are needed."""

import random
import unittest
from collections import Counter

from qgis_plugin.hydro_d8.network import (
    D8, AuditCancelled, AuditError, StudyArea, audit_network,
)


class Grid:
    def __init__(self, rows):
        self.height, self.width = len(rows), len(rows[0])
        self.data = [v for row in rows for v in row]
        self.reads = 0

    def value(self, cell):
        self.reads += 1
        return self.data[cell]


def run(rows, **kwargs):
    return audit_network(Grid(rows), **kwargs)


class NetworkTests(unittest.TestCase):
    def test_all_eight_directions_and_confirmed_outlet(self):
        rows = [[2, 4, 8], [1, 0, 16], [128, 64, 32]]
        result = run(rows, outlets={4})
        self.assertEqual(result.counts, {"outlet": 9})
        self.assertEqual(result.cycles, [])
        self.assertEqual(result.unresolved, 0)
        self.assertEqual(run(rows).counts, {"zero": 9})

    def test_two_cycles_many_branches_sorted_and_canonical(self):
        # Four branches and two cycle members in the upper component.
        result = run([[2, 4, 4, 8], [1, 1, 16, 16], [None, 1, 16, None]])
        self.assertEqual([item.cells for item in result.cycles], [(5, 6), (9, 10)])
        self.assertEqual([item.affected for item in result.cycles], [8, 2])
        self.assertEqual(result.counts, {"cycle": 10})
        self.assertEqual(result.excluded, 2)
        self.assertEqual(result.starts, 10)

    def test_nontrivial_loop_and_long_upstream_chain_are_iterative(self):
        result = run([[1, 4], [64, 16]])
        self.assertEqual(result.cycles[0].cells, (0, 1, 3, 2))
        grid = Grid([[1] * 19999 + [16]])
        report = audit_network(grid)
        self.assertEqual(report.cycles[0].cells, (19998, 19999))
        self.assertEqual(report.cycles[0].affected, 20000)
        self.assertLess(grid.reads, 50000)

    def test_outside_then_back_to_scope_distinguishes_two_modes(self):
        scope = StudyArea(0, 0, 1, 2)
        rows = [[1, 4], [128, 16]]
        result = run(rows, area=scope)
        self.assertEqual(result.counts, {"cycle": 2})
        self.assertEqual(result.cycles[0].cells, (1, 3, 2))
        self.assertEqual(result.cycles[0].outside, 2)
        self.assertEqual(result.cycles[0].crossed, 2)
        stopped = run(rows, area=scope, follow_outside=False)
        self.assertEqual(stopped.counts, {"scope_exit": 2})
        self.assertEqual(stopped.cycles, [])

    def test_external_cycle_and_internal_cycle_with_external_upstream(self):
        ext = run([[1, 1, 16]], area=StudyArea(0, 0, 1, 1))
        self.assertEqual(ext.cycles[0].outside, 2)
        self.assertEqual(ext.cycles[0].affected, 1)
        import numpy as np
        area = StudyArea(0, 0, 1, 4, np.array([[1, 0, 1, 1]], dtype=bool))
        result = run([[1, 1, 1, 16]], area=area)
        self.assertEqual(result.cycles[0].outside, 0)
        self.assertEqual(result.cycles[0].crossed, 1)
        self.assertEqual(result.cycles[0].affected, 3)
        self.assertEqual(result.crossed, 1)

    def test_different_terminal_kinds_and_invalid_values(self):
        rows = [[16, 1, None, 0, -1, 3, 1.5, 1]]
        result = run(rows)
        self.assertEqual(result.counts, {"edge": 2, "nodata": 1, "zero": 1, "minus_one": 1, "invalid": 2})
        self.assertEqual(result.unresolved, 7)
        self.assertEqual(result.excluded, 1)
        self.assertEqual(run(rows, terminal_mode="legacy").counts["inland"], 1)
        self.assertEqual(run(rows, terminal_mode="zero").counts["outlet"], 1)
        self.assertEqual(run([[None, None, None]]).starts, 0)
        self.assertEqual(run([[float("nan")]]).counts, {"invalid": 1})

    def test_known_outlets_do_not_mask_cycles_or_invalid_codes(self):
        result = run([[1, 16, 3, 1, None, 1]], outlets={0, 2, 3, 5})
        self.assertEqual(result.counts, {"cycle": 2, "outlet": 2, "invalid": 1})
        self.assertEqual(result.unused_outlets, {0, 2})

    def test_known_outlet_cannot_confirm_a_still_flowing_scope_exit(self):
        result = run([[1, 1, 0]], area=StudyArea(0, 0, 1, 2),
                     follow_outside=False, outlets={1})
        self.assertEqual(result.counts, {"scope_exit": 2})
        self.assertEqual(result.unused_outlets, {1})

    def test_terminal_profiles_are_explicit_and_stop_before_nodata(self):
        from qgis_plugin.hydro_d8.network import TERMINAL_MODES
        self.assertEqual(TERMINAL_MODES[:3], ("unknown", "zero", "legacy"))
        rows = [[1, 256, 0, -1, 1, None]]
        self.assertEqual(run(rows).counts["invalid"], 2)
        coded = run(rows, terminal_mode="exit_256")
        self.assertEqual(coded.counts, {"outlet": 2, "zero": 1, "minus_one": 1, "nodata": 1})
        self.assertEqual(coded.ends[0].code, 256)
        self.assertEqual(coded.ends[0].cells, (1,))
        self.assertEqual(coded.unresolved, 3)
        self.assertEqual(coded.unresolved_sites, 3)
        self.assertEqual(coded.locations["outlet"], 1)
        self.assertEqual(run(rows, terminal_mode="zero").counts["invalid"], 2)
        self.assertEqual(run([[1, 1, 0]]).unresolved_sites, 1)

    def test_custom_terminal_codes_exclude_arrows_and_invalid_specifications(self):
        from qgis_plugin.hydro_d8.network import parse_terminal_codes
        codes = parse_terminal_codes("0, 99, -2, 99")
        self.assertEqual(codes, frozenset({0, 99, -2}))
        result = run([[1, 99, 0, -2, 3, None]], terminal_mode="custom", custom_codes=codes)
        self.assertEqual(result.counts, {"outlet": 4, "invalid": 1})
        self.assertEqual(result.excluded, 1)
        for text in ("", "  ", "99, ", "32", "99,1", "4.5", "x", "1e4", "1_2"):
            with self.subTest(text=text), self.assertRaises(AuditError):
                parse_terminal_codes(text)
        for codes in ((), (2,), (1.5,)):
            with self.assertRaises(AuditError):
                run([[1, 16]], terminal_mode="custom", custom_codes=codes)

    def test_hydro_mask_only_interprets_zero_not_ordinary_arrows(self):
        rows = [[1, 0, 0, 0, 0, 0, 1, 16]]
        msk = Grid([[2, 2, 3, 1, None, 9, 2, 3]])
        d = run(rows, terminal_mode="zero", hydro_mask=msk)
        self.assertEqual(d.counts, {"coastal": 2, "inland": 1, "zero": 3, "cycle": 2})
        self.assertEqual((d.unresolved, d.unresolved_sites), (3, 3))
        self.assertEqual(run(rows, terminal_mode="zero").counts["outlet"], 6)
        with self.assertRaises(AuditError):
            run(rows, terminal_mode="exit_256", hydro_mask=msk)
        with self.assertRaises(AuditError):
            run(rows, terminal_mode="zero", hydro_mask=Grid([[3]]))

    def test_stream_departures_are_separate_from_terminal_counts(self):
        result = run([[1, 16, 1, 0]], stream=Grid([[1, 0, 1, 1]]))
        self.assertEqual(result.stream_gaps, [(0, 1)])
        self.assertEqual(result.counts, {"cycle": 2, "zero": 2})
        self.assertEqual(result.unresolved, 2)
        self.assertEqual(run([[1, None]], stream=Grid([[1, None]])).stream_gaps, [])

    def test_missing_river_cells_are_distinct_from_background(self):
        river = Grid([[1, None, 0]])
        result = run([[1, 1, 0]], stream=river)
        self.assertEqual(result.stream_gaps, [])
        self.assertEqual(result.stream_unknown, [(0, 1)])
        result = run([[1, 1, 0]], stream=river, stream_background=True)
        self.assertEqual(result.stream_gaps, [(0, 1)])
        self.assertEqual(result.stream_unknown, [])

    def test_only_immediate_confirmed_stops_are_exempt_from_gap_warnings(self):
        area = StudyArea(0, 0, 1, 1)
        for background in (0, None):
            for options in ({"outlets": {2}}, {"terminal_mode": "zero"}):
                result = run([[1, 1, 0]], stream=Grid([[0, 1, background]]), area=area, **options)
                self.assertEqual(result.counts, {"outlet": 1})
                self.assertEqual(result.stream_gaps, [])
                self.assertEqual(result.stream_unknown, [])
                upstream = run([[1, 1, 0]], stream=Grid([[1, 0, 1]]), area=area, **options)
                self.assertEqual(upstream.stream_gaps, [(0, 1)])

    def test_stream_gap_on_reachable_path_outside_scope_is_recorded_once(self):
        area = StudyArea(0, 0, 1, 1)
        result = run([[1, 1, 16]], stream=Grid([[0, 1, 0]]), area=area)
        self.assertEqual(result.stream_gaps, [(1, 2)])
        self.assertEqual(result.cycles[0].affected, 1)

    def test_study_area_uses_global_strides_in_partial_blocks(self):
        import numpy as np
        mask = np.arange(132*134).reshape((132, 134)) % 5 == 0
        area = StudyArea(123, 126, *mask.shape, mask)
        cells = list(area.cells(400))
        expected = {(123+i)*400+126+j for i,j in zip(*np.nonzero(mask))}
        self.assertEqual(set(cells), expected)
        self.assertEqual(len(cells), len(expected))

    def test_cancellation_and_limits_do_not_return_partial_success(self):
        with self.assertRaises(AuditCancelled):
            run([[1, 16]], cancelled=lambda: True)
        grid = Grid([[1] * 10000 + [0]])
        with self.assertRaises(AuditCancelled):
            audit_network(grid, cancelled=lambda: grid.reads > 50)
        with self.assertRaisesRegex(AuditError, "上限"):
            audit_network(grid, area=StudyArea(0, 0, 1, 1), limit=5)
        with self.assertRaises(AuditError):
            run([[1]], area=StudyArea(0, 1, 1, 1))

    def test_random_small_networks_match_independent_per_start_walks(self):
        rng = random.Random(2842)
        for _ in range(60):
            rows = [[rng.choice([*D8, None, 0, 7]) for _ in range(6)] for _ in range(5)]
            grid = Grid(rows)
            counts = Counter()
            for start in range(30):
                seen = []
                cell = start
                while cell not in seen and grid.data[cell] in D8:
                    seen.append(cell)
                    r, c = divmod(cell, 6)
                    dr, dc = D8[grid.data[cell]]
                    if not (0 <= r+dr < 5 and 0 <= c+dc < 6):
                        break
                    cell = (r+dr)*6+c+dc
                else:
                    if cell in seen:
                        counts[frozenset(seen[seen.index(cell):])] += 1
            result = audit_network(grid)
            self.assertEqual({frozenset(i.cells): i.affected for i in result.cycles}, counts)
            self.assertEqual(sum(result.counts.values()) + result.excluded, 30)
