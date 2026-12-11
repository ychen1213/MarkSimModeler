from dataclasses import replace
from pathlib import Path
import unittest

import numpy as np

from tem_gds import load_project, reconstruct
from tem_gds.bf_metrics import SegmentDimensions, phase_comparison, single_segment


EXAMPLES = Path(__file__).resolve().parents[1] / "examples" / "bf-segmented"


class BFDimensionsTests(unittest.TestCase):
    def test_period_map_handles_segment_crossing_a_cell_face(self):
        phases = [dict(kind="slot", start_nm=0, stop_nm=20),
                  dict(kind="ordinary", start_nm=20, stop_nm=480),
                  dict(kind="slot", start_nm=480, stop_nm=500)]
        start, stop, _ = single_segment(phases, 500)
        self.assertEqual((start, stop), (480, 520))
        warp = SegmentDimensions(500, 40, 500, 600, 56)
        sample = np.linspace(-800, 800, 501)
        np.testing.assert_allclose(warp.to_source(warp.to_variant(sample)), sample, atol=1e-9)
        self.assertAlmostEqual(np.diff(warp.to_variant([480, 520]))[0], 56)
        np.testing.assert_allclose(warp.to_variant(sample + 500), warp.to_variant(sample) + 600)
        project = load_project(EXAMPLES / "slot" / "project.json")
        summary = phase_comparison(project, {"segmented_bf": {"phases": phases}, "period_nm": [2262.74, 600]}, warp)
        self.assertEqual(summary[1]["width_nm"], 56)
        self.assertEqual(summary[1]["coordinate_nm"], 0)

    def test_independent_segment_width_and_period_on_bf_examples(self):
        for kind, expected_id, probe_fraction, new_pitch, new_width in (
            ("bridge", 1, 0.09, 450, 120), ("slot", 2, 0.48, 610, 70),
        ):
            with self.subTest(kind=kind):
                project = replace(load_project(EXAMPLES / kind / "project.json"), spacing_nm=(40, 18, 6))
                original = reconstruct(project)
                variant = reconstruct(project, variant={"bf_segment_width_nm": new_width, "bf_segment_period_nm": new_pitch})
                info = variant.grid.metadata["bf_segment_dimensions"]
                self.assertEqual(info["width_nm"], new_width)
                self.assertTrue(np.isclose(variant.grid.metadata["period_nm"][1], new_pitch))
                phases = variant.bf_sections(continuous=False)
                self.assertEqual(len(phases), 2)
                self.assertTrue(phases[0]["seen_in_tem"])
                self.assertFalse(phases[1]["seen_in_tem"])
                y = (np.arange(10000) + 0.5) / 10000 * new_pitch
                probe_x = project.period_nm[0] * probe_fraction
                values = variant.grid.sample(probe_x, y, -140.)
                width = np.count_nonzero(values == expected_id) * new_pitch / len(y)
                self.assertAlmostEqual(width, new_width, delta=2.0)
                world_x = np.linspace(0, project.period_nm[0], 200)
                first_phase, second_phase = [result.grid.metadata["bf_phase_comparison"][0]["coordinate_nm"]
                                             for result in (original, variant)]
                np.testing.assert_array_equal(original.grid.sample(world_x, first_phase, -135),
                                              variant.grid.sample(world_x, second_phase, -135))
