import tempfile
import unittest
from pathlib import Path

import gdstk
import numpy as np
from PIL import Image

from tem_gds.geometry import Reconstruction
from tem_gds.profile import section_fields
from tem_gds.project import Material, Project, save_mask


class ContinuousReconstructionTest(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        root = Path(self._temporary.name)
        library = gdstk.Library(unit=1e-9, precision=1e-11)
        cell = library.new_cell("MARK")
        cell.add(gdstk.rectangle((25, 20), (56, 60), layer=1))
        layout = root / "mark.gds"
        library.write_gds(layout)

        x = np.arange(80)[None, :]
        rows = np.arange(40)[:, None]
        mark = (x >= 25) & (x < 56) & (rows >= 8) & (rows < 30)
        self.mask = np.where(rows >= 30, 1, np.where(rows == 7, 2, mark.astype(np.uint16)))
        labels = root / "section.png"
        save_mask(self.mask, labels)
        self.true_left_edge = 24.72
        rise = 1 / (1 + np.exp(-(x - self.true_left_edge) / 0.35))
        fall = 1 / (1 + np.exp((x - 55.66) / 0.35))
        gray = np.where(rows >= 30, 199, np.where(rows == 7, 111,
                        np.where(rows < 8, 25, 25 + 174 * rise * fall)))
        source = root / "gray.png"
        Image.fromarray(np.rint(gray).astype(np.uint8)).save(source)
        palette = (Material(0, "Air", (238, 238, 238)), Material(1, "Silicon", (39, 60, 85)),
                   Material(2, "Film", (166, 97, 56)))
        self.project = Project(layout, source, labels, "MARK", 1, 0, (0, 0), 0, (80, 80),
                               (0, 40), (1, 0), (0, 25), (1, 1), False, (2, 2, 1), palette)

    def test_gray_edge_moves_continuously_and_preserves_annotation(self):
        model = Reconstruction(self.project)
        x = np.linspace(24, 25, 101)
        ids, scores = model.continuous_scores_at(x, 40, 10)
        gap = scores[ids == 0][0] - scores[ids == 1][0]
        inferred = np.interp(0, gap[::-1], x[::-1])
        self.assertLess(abs(inferred - self.true_left_edge), 0.10)
        self.assertGreater(inferred, 24.59)
        diagnostics = model.diagnostics["continuous_profile"]
        self.assertGreater(diagnostics["refined_edge_samples"], 0)
        self.assertLessEqual(diagnostics["largest_gray_offset_nm"], 0.30)
        x = np.arange(self.mask.shape[1])[None, :]
        z = (25 - np.arange(self.mask.shape[0]))[:, None]
        np.testing.assert_array_equal(model.continuous_labels_at(x, 40, z), self.mask)
        np.testing.assert_array_equal(model.labels_at(x, 40, z), self.mask)

    def test_thin_film_periodic_faces_and_one_sided_z_scores(self):
        model = Reconstruction(self.project)
        x = np.arange(0, 80, 5)[None, None, :]
        y = np.arange(0, 80, 5)[None, :, None]
        z = np.array([17, 18, 19])[:, None, None]
        ids, scores = model.continuous_scores_at(x, y, z)
        self.assertEqual(scores.shape, (3, 3, 16, 16))
        self.assertEqual(scores.dtype, np.float32)
        self.assertTrue(np.all(np.isfinite(scores)))
        self.assertTrue(np.all(ids[np.argmax(scores, axis=0)][1] == 2))
        np.testing.assert_allclose(scores, model.continuous_scores_at(x + 80, y - 80, z)[1])
        bottom, top = model.z_bounds_nm
        self.assertEqual(model.continuous_labels_at(35, 40, bottom), 1)
        self.assertEqual(model.continuous_labels_at(35, 40, bottom - 0.1), 0)
        self.assertEqual(model.continuous_labels_at(35, 40, top), 0)

    def test_colored_image_does_not_supply_subpixel_edges(self):
        rgb = np.asarray([material.color for material in self.project.materials], dtype=np.uint8)[self.mask]
        color = self.project.image_path.with_name("color.png")
        Image.fromarray(rgb).save(color)
        ids = np.unique(self.mask)
        fields, diagnostics = section_fields(self.mask, self.mask, ids, (1, 1), color)
        self.assertEqual(diagnostics["source_intensity"], "color_image")
        self.assertEqual(diagnostics["refined_edge_samples"], 0)
        np.testing.assert_array_equal(ids[np.argmax(fields, axis=0)], self.mask)


if __name__ == "__main__":
    unittest.main()
