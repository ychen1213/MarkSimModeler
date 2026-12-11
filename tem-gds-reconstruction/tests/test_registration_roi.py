from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import gdstk
import numpy as np

from tem_gds.auto_registration import detect_period


class DetectionAreaTest(unittest.TestCase):
    def test_detects_selected_rotated_arm_in_mixed_layout(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "mixed-mark.gds"
            library = gdstk.Library(unit=1e-9, precision=1e-11)
            unit = library.new_cell("BF_UNIT")
            unit.add(gdstk.rectangle((100, 8), (390, 62), layer=1),
                     gdstk.rectangle((155, 82), (390, 104), layer=1))
            top = library.new_cell("MIXED_MARK")
            periods = np.array([600., 120.])
            angle = np.deg2rad(31.)
            rotation = np.array([[np.cos(angle), -np.sin(angle)],
                                 [np.sin(angle), np.cos(angle)]])
            for i in range(-2, 3):
                for j in range(-3, 4):
                    top.add(gdstk.Reference(unit, origin=rotation @ (np.array([i, j]) * periods), rotation=angle))
            low, high = np.asarray(top.bounding_box()) + [[-25, -25], [25, 25]]

            other = library.new_cell("OTHER_ARM")
            other.add(gdstk.rectangle((0, 0), (350, 620), layer=1),
                      gdstk.rectangle((80, 710), (410, 875), layer=1))
            for row in range(3):
                for col in range(4):
                    top.add(gdstk.Reference(other, origin=high + (240 + col * 615, 220 + row * 980)))
            top.add(gdstk.rectangle((-400, high[1] + 600), (high[0] - 80, high[1] + 1400), layer=1))
            library.write_gds(path)

            self.assertIsNone(detect_period(path).best)
            found = detect_period(path, roi_nm=(*low, *high)).best
            self.assertIsNotNone(found)
            np.testing.assert_allclose(found.period_nm, periods, atol=0.04)
            self.assertAlmostEqual(found.angle_deg, 31.)
            self.assertGreater(min(found.overlap), 0.99)
            corners = np.array([[0, 0], [found.period_nm[0], 0], found.period_nm, [0, found.period_nm[1]]])
            corners = corners @ rotation.T + found.origin_nm
            self.assertTrue(np.all((corners >= low) & (corners <= high)))
            self.assertIsNone(detect_period(path, roi_nm=(0, 0, 90, 70)).best)
            with self.assertRaises(ValueError):
                detect_period(path, roi_nm=(10, 20, 0, 5))

            flattened_path = Path(temporary) / "flattened-mark.gds"
            top.flatten()
            library.write_gds(flattened_path)
            clipped = (*(low + 70), *(high - 70))
            flattened = detect_period(flattened_path, cell=top.name, roi_nm=clipped).best
            self.assertIsNotNone(flattened)
            self.assertEqual(flattened.method, "geometry")
            np.testing.assert_allclose(flattened.period_nm, periods, atol=0.04)
            self.assertGreater(min(flattened.overlap), 0.99)
