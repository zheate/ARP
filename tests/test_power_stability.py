"""Replay meter grids using calibrated, unrounded readings."""
import json
import unittest
from pathlib import Path

from combined_test.power_plateau import observed_step


class OnlineResolutionTests(unittest.TestCase):
    def test_repeated_adjacent_increments_only(self):
        for step in (.001, .01, .05, .1):
            for codes in ((0,1), (0,1,2,1), (2,1,0,2,0,1)):
                powers = [(5+code*step)*1.022 for code in codes*10]
                self.assertAlmostEqual(observed_step(powers), step*1.022)

    def test_ambiguous_or_one_way_motion_cannot_establish_a_grid(self):
        for values in ([20.]*40, [20.]*20+[20.1]*20, [20.,20.1,20.15]*12,
                       [20.,20.1,20.2,20.3]*10, [20.,25.]*20):
            self.assertEqual(observed_step(values), 0.)

    def test_old_dark_data_does_not_qualify_as_a_lit_signal(self):
        samples = json.loads((Path(__file__).parent/"fixtures/laserpoint-background-180s.json").read_text())
        self.assertEqual(observed_step([p for _,p in samples]), 0.)
