"""Domain membership, receiving points and first departures on small ESRI grids."""

import unittest
import random

import numpy as np

from qgis_plugin.hydro_d8.network import AuditCancelled, AuditError, D8, StudyArea
from qgis_plugin.hydro_d8.domain import audit_domain


class Grid:
    def __init__(self, rows):
        self.height = len(rows)
        self.width = len(rows[0])
        self.cells = [v for row in rows for v in row]

    def value(self, cell):
        return self.cells[cell]


def check(row, mask=None, **kwargs):
    a = StudyArea(0, 0, 1, len(row), None if mask is None else np.array([mask], bool))
    return audit_domain(Grid([row]), a, **kwargs)


class DomainTests(unittest.TestCase):
    def test_first_departure_reentry_does_not_reach_target(self):
        d = check([1, 1, 1, 1, 256], [1, 1, 0, 1, 1], terminal_mode="exit_256", target=4)
        self.assertEqual(d.counts, {"scope_exit": 2, "outlet": 2})
        self.assertEqual(d.reached.tolist(), [[False, False, False, True, True]])
        self.assertEqual(d.labels.tolist(), [[1, 1, 0, 2, 2]])
        self.assertEqual((d.sites[0].cell, d.sites[0].affected), (1, 2))
        self.assertEqual((d.sites[0].external, d.sites[0].return_cell), ("reentry", 3))
        self.assertEqual(d.sites[1].reached, 2)
        self.assertEqual(d.outside_visited, 1)

    def test_target_is_a_section_not_a_cutoff(self):
        d = check([1, 1, 1, 16], target=1)
        self.assertEqual(d.reached.tolist(), [[True, True, False, False]])
        self.assertEqual(d.counts, {"cycle": 4})
        self.assertEqual(d.sites[0].length, 2)
        self.assertEqual(d.sites[0].reached, 2)
        d = check([1, 1, 1, 16], target=3)
        self.assertTrue(d.reached.all())
        self.assertEqual(d.sites[0].affected, 4)

    def test_disjoint_categories_and_zero_in_mask(self):
        d = check([16, 1, None, 3, 256, 1, 0], terminal_mode="exit_256")
        self.assertIsNone(d.reached)
        self.assertEqual(d.counts, {"edge": 1, "nodata": 1, "missing": 1,
                                    "invalid": 1, "outlet": 1, "zero": 2})
        self.assertEqual(sum(d.counts.values()), 7)
        self.assertEqual(d.labels[0,5], d.labels[0,6])
        self.assertEqual(d.sites[0].cell, 6)
        self.assertTrue(all(site.reached is None for site in d.sites))
        self.assertEqual(check([42], terminal_mode="custom", custom_codes={42}).counts, {"outlet": 1})

    def test_target_must_be_a_mapped_member_with_usable_value(self):
        for target in (-1, 1, 2, 3, 4):
            with self.subTest(target=target), self.assertRaises(AuditError):
                check([1, 1, None, 5], [1, 0, 1, 1], target=target)
        d = check([1, 1, 0], [1, 1, 1], target=0)
        self.assertEqual(d.reached.tolist(), [[True, False, False]])

    def test_unique_crossings_and_external_status(self):
        for rest, outcome in [([1, None], "nodata"), ([1, 16], "cycle"),
                              ([1, 1], "edge"), ([1, 256], "outlet"),
                              ([1, 7], "invalid"), ([1, 0], "zero")]:
            d = check([1, 1, *rest], [1, 1, 0, 0], terminal_mode="exit_256")
            self.assertEqual((d.sites[0].affected, d.sites[0].external), (2, outcome))
            self.assertEqual(d.counts, {"scope_exit": 2})
        d = check([1, None], [1, 0], trace_outside=False)
        self.assertEqual(d.sites[0].external, "unchecked")
        self.assertEqual(d.outside_visited, 0)
        d = check([1, None], [1, 0])
        self.assertEqual(d.sites[0].external, "nodata")

    def test_two_exits_share_one_external_path(self):
        grid = Grid([[2, None, 8], [None, 4, None], [None, 0, None]])
        area = StudyArea(0, 0, 3, 3, np.array([[1, 0, 1], [0, 0, 0], [0, 1, 0]], bool))
        d = audit_domain(grid, area)
        self.assertEqual(d.outside_visited, 1)
        self.assertEqual([i.return_cell for i in d.sites], [7, 7, None])
        self.assertEqual([i.cell for i in d.sites], [0, 2, 7])

    def test_source_msk_and_domain_mask_are_independent(self):
        d = check([1, 0, 0], [1, 0, 1], terminal_mode="zero", hydro_mask=Grid([[1, 2, 3]]))
        self.assertEqual(d.counts, {"scope_exit": 1, "inland": 1})
        self.assertEqual(d.sites[0].external, "coastal")

    def test_offsets_missing_and_limits(self):
        area = StudyArea(1, 1, 1, 3)
        d = audit_domain(Grid([[None]*6, [1, 1, 1, 0, 1, 0]]), area, target=8)
        self.assertEqual(d.reached.tolist(), [[True, True, False]])
        self.assertEqual(d.sites[0].cell, 9)
        with self.assertRaises(AuditCancelled):
            check([1, 0], cancelled=lambda: True)
        with self.assertRaises(AuditError):
            check([1, 1, 1, 0], [1, 0, 0, 0], limit=2)

    def test_random_masks_vs_direct_walks(self):
        rng = random.Random(101)
        for _ in range(50):
            grid = Grid([[rng.choice([*D8, None, 256, 11]) for _ in range(8)] for _ in range(6)])
            grid.cells[10] = 4
            domain = {10} | {i for i in range(48) if rng.random()<.74}
            a = StudyArea(0, 0, 6, 8, np.array([i in domain for i in range(48)]).reshape((6,8)))
            d = audit_domain(grid, a, target=10, terminal_mode="exit_256")
            self.assertEqual(sum(i.affected for i in d.sites),len(domain))
            for start in domain:
                cell, path = start, []
                while True:
                    if cell in path:
                        kind, stop = "cycle", min(path[path.index(cell):])
                        break
                    path.append(cell)
                    v = grid.value(cell)
                    if v not in D8:
                        kind,stop = {None:"missing", 256:"outlet"}.get(v,"invalid"), cell
                        break
                    i,j = divmod(cell,8)
                    di,dj=D8[v]
                    nxt=(i+di)*8+j+dj
                    if not (0<=i+di<6 and 0<=j+dj<8):
                        kind,stop="edge",cell
                        break
                    if nxt not in domain:
                        kind,stop="scope_exit",cell
                        break
                    if grid.value(nxt) is None:
                        kind,stop="nodata",cell
                        break
                    cell=nxt
                site=d.sites[d.labels.flat[start]-1]
                self.assertEqual((site.kind,site.cell),(kind,stop))
                self.assertEqual(d.reached.flat[start],10 in path)
