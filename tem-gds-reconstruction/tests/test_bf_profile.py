import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import gdstk
import numpy as np

from tem_gds.geometry import Reconstruction
from tem_gds.project import Material, Project, save_mask


class SegmentedBFTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.materials = tuple(Material(code, name, (40 + code, 60, 70))
                               for code, name in enumerate(("Air", "Silicon", "SOD", "Oxide", "Nitride", "PR")))
        self.z = (40 - np.arange(185))[:, None]

    def _fixture(self, kind, *, along_x=False, polarity="silicon", special=False, depth=(-120, 0),
                 direction=(1.0, 0.0), partial=False, position=None, narrow_rung=False):
        pitch = np.array([200, 80])
        boxes = [((40, 0), (140, 80)), ((0, 0), (200, 26))] if kind == "bridge" else [
            ((40, 0), (140, 22)), ((40, 40), (140, 80)),
        ]
        if narrow_rung:
            boxes = [((40, 0), (140, 80)), ((39.2, 3), (41, 26))]
        polygons = [gdstk.rectangle(*box) for box in boxes]
        if polarity == "trench":
            polygons = gdstk.boolean(gdstk.rectangle((0, 0), pitch), polygons, "not")
        angle = 27
        radians = np.deg2rad(angle)
        rotation = np.array([[np.cos(radians), np.sin(radians)], [-np.sin(radians), np.cos(radians)]])
        origin = np.array([60, -21])
        layout = self.root / "mark.gds"
        library = gdstk.Library(unit=1e-9, precision=0.01e-9)
        cell = library.new_cell("MARK")
        for polygon in polygons:
            xy = polygon.points[:, ::-1] if along_x else polygon.points
            cell.add(gdstk.Polygon(xy @ rotation + origin, layer=1))
        library.write_gds(layout)

        segment = 14 if kind == "bridge" else 30
        y = segment if special else (22 if direction[1] else 53)
        if position is not None:
            y = position
        ray = np.asarray(direction)
        ray /= np.linalg.norm(ray)
        s = np.arange(20, 80) if partial else np.arange(200)
        u = ray[0] * s
        v = y + ray[1] * s
        # Physical CD differs from the ideal GDS width/offset throughout the
        # mark, with a small sidewall taper measured in the source pixels.
        level = np.clip((self.z + 120) / 120, 0, 1)
        silicon = (u >= 34 + 5 * level) & (u < 137 - 7 * level)
        if kind == "bridge":
            silicon |= (v % 80) < 26
        else:
            silicon &= ((v % 80) < 22) | ((v % 80) >= 40)
        mask = np.select((self.z < -120, self.z < 0, self.z < 4, self.z < 12, self.z < 28),
                         (1, np.where(silicon, 1, 2), 3, 4, 5)).astype(np.uint16)
        file = self.root / "section.png"
        save_mask(mask, file)
        axis = "x" if along_x else "y"
        project = Project(layout, None, file, "MARK", 1, 0, tuple(origin), angle,
                          tuple(pitch[::-1] if along_x else pitch), (y, 0) if along_x else (0, y),
                          tuple(ray[::-1] if along_x else ray), (-float(s[0]), 40), (1, 1), False,
                          (3, 2, 1), self.materials, depth, structure_type="segmented_bf",
                          bf_stripe_axis=axis, bf_mask_polarity=polarity)
        return Reconstruction(project), mask, u, v

    def test_bridge_and_slot_keep_tem_cd_and_all_cover_films(self):
        for kind in ("bridge", "slot"):
            with self.subTest(kind=kind):
                model, mask, u, v = self._fixture(kind)
                diagnostic = model.diagnostics["segmented_bf"]
                self.assertEqual(diagnostic["status"], "ready")
                self.assertEqual(diagnostic["parallel_axis"], "y")
                self.assertEqual(diagnostic["ordinary_phase_coverage"], 1)
                self.assertIn(kind, [phase["kind"] for phase in diagnostic["phases"]])
                np.testing.assert_array_equal(model.continuous_labels_at(u[None, :], v[None, :], self.z), mask)
                np.testing.assert_array_equal(model.continuous_labels_at(u[None, :], 64, self.z), mask)
                if kind == "bridge":
                    np.testing.assert_array_equal(model.continuous_labels_at(165, np.array([25.96, 26.04]), -60), (1, 2))
                    self.assertEqual(model.continuous_labels_at(165, 14, -60), 1)
                    probe, active, inactive = (165, 14), 1, 2
                else:
                    np.testing.assert_array_equal(model.continuous_labels_at(80, np.array([21.96, 22.04]), -60), (1, 2))
                    self.assertEqual(model.continuous_labels_at(80, 30, -60), 2)
                    probe, active, inactive = (80, 30), 2, 1
                ids, scores = model.continuous_scores_at(*probe, 0)
                self.assertGreater(scores[ids == active][0], scores[ids == inactive][0])
                self.assertEqual(ids[np.argmax(scores)], 3)
                z = np.array([-125, 2, 8, 22, 34])[:, None]
                y = np.array([0, 14, 30, 53, 80])[None, :]
                np.testing.assert_array_equal(model.continuous_labels_at(60, y, z),
                                              np.repeat([[1], [3], [4], [5], [0]], 5, axis=1))

    def test_trench_polarity_x_stripes_and_inferred_depth(self):
        model, mask, u, v = self._fixture("bridge", along_x=True, polarity="trench", depth=None)
        diagnostic = model.diagnostics["segmented_bf"]
        self.assertEqual(diagnostic["status"], "ready")
        self.assertEqual(diagnostic["depth_source"], "tem_contrast")
        np.testing.assert_allclose(diagnostic["depth_band_nm"], (-120, 0), atol=0.51)
        np.testing.assert_array_equal(model.continuous_labels_at(v[None, :], u[None, :], self.z), mask)
        self.assertEqual(model.continuous_labels_at(14, 165, -60), 1)
        self.assertEqual(model.continuous_labels_at(54, 165, -60), 2)

    def test_cut_through_special_band_reports_insufficient_transverse_reference(self):
        for kind in ("bridge", "slot"):
            with self.subTest(kind=kind):
                model, mask, u, v = self._fixture(kind, special=True)
                diagnostic = model.diagnostics["segmented_bf"]
                self.assertEqual(diagnostic["status"], "insufficient_reference")
                self.assertIn(kind, [phase["kind"] for phase in diagnostic["phases"]])
                np.testing.assert_array_equal(model.continuous_labels_at(u[None, :], v[None, :], self.z), mask)
                # No nominal rib CD is introduced into the unobserved band.
                expected = 1 if kind == "bridge" else 2
                np.testing.assert_array_equal(model.continuous_labels_at(u, 55, -60), expected)

    def test_partial_and_oblique_reference_keeps_known_tem_samples(self):
        for options in ({"partial": True}, {"direction": (1.0, 0.08)}):
            with self.subTest(options=options):
                model, mask, u, v = self._fixture("bridge", **options)
                diagnostic = model.diagnostics["segmented_bf"]
                self.assertEqual(diagnostic["status"], "ready")
                self.assertLess(diagnostic["ordinary_phase_coverage"], 1)
                np.testing.assert_array_equal(model.continuous_labels_at(u[None, :], v[None, :], self.z), mask)
                self.assertEqual(model.continuous_labels_at(165, 14, -60), 1)
                self.assertEqual(model.continuous_labels_at(80, 60, -60), 1)
                self.assertEqual(model.continuous_labels_at(165, 60, -60), 2)

    def test_observed_ordinary_cut_close_to_segment_keeps_longitudinal_boundary(self):
        for kind, position, edge, transverse in (("bridge", 28, 26, 165), ("slot", 20, 22, 80)):
            with self.subTest(kind=kind):
                model, mask, u, v = self._fixture(kind, position=position)
                self.assertEqual(model.diagnostics["segmented_bf"]["status"], "ready")
                np.testing.assert_array_equal(model.continuous_labels_at(u[None, :], v[None, :], self.z), mask)
                near = np.array([edge - 0.06, edge + 0.06])
                np.testing.assert_array_equal(model.continuous_labels_at(transverse, near, -60), (1, 2))

    def test_partial_rung_reports_generic_transport(self):
        model, _, _, _ = self._fixture("bridge", narrow_rung=True)
        self.assertEqual(model.diagnostics["segmented_bf"]["status"], "unsupported_layout")
        generic = Reconstruction(replace(model.project, structure_type="general"))
        x = np.array([39, 40, 41, 80, 111])
        np.testing.assert_array_equal(model.continuous_scores_at(x, 13, -80)[1],
                                      generic.continuous_scores_at(x, 13, -80)[1])


if __name__ == "__main__":
    unittest.main()
