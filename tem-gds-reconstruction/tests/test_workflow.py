import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from scipy.ndimage import distance_transform_edt

from tem_gds.demo import MATERIALS, make_demo
from tem_gds.export import export, interface_mesh
from tem_gds.geometry import Reconstruction
from tem_gds.project import UNKNOWN, Grid, load_mask, load_project
from tem_gds.segmentation import colors_to_labels, load_image, seeds_to_labels
from tem_gds.workflow import build, section, sweep


class ReconstructTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.demo = make_demo(cls.root / "demo")
        cls.project = load_project(cls.demo)
        cls.model = Reconstruction(cls.project)
        cls.base = build(cls.project, model=cls.model)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_exact_cut_and_voxel_error(self):
        s, z, discrete = section(self.base, self.project)
        observed = self.model.observed_at(s[None, :], z[:, None])
        xy = np.asarray(self.project.cut_anchor_nm) + s[:, None] * self.project.cut_direction
        continuous = self.model.labels_at(xy[None, :, 0], xy[None, :, 1], z[:, None])
        np.testing.assert_array_equal(continuous, observed)
        limit = np.linalg.norm(self.base.spacing_nm) + max(self.project.pixel_nm)
        for material in MATERIALS:
            from_image = observed == material.id
            from_voxels = discrete == material.id
            diff = distance_transform_edt(~from_voxels, sampling=(z[1] - z[0], s[1] - s[0]))
            self.assertLessEqual(diff[from_image].max(), limit)

    def test_oblique_through_neighbor_cells(self):
        project = load_project(self.demo.with_name("oblique.json"))
        model = Reconstruction(project)
        mask = load_mask(project.mask_path)
        cols = np.arange(4, mask.shape[1] - 4, 6)
        rows = np.arange(2, mask.shape[0] - 2, 7)
        s = (cols - project.tem_anchor_px[0]) * project.pixel_nm[0]
        xy = np.asarray(project.cut_anchor_nm) + s[:, None] * project.cut_direction
        self.assertTrue(np.any((xy < 0) | (xy >= project.period_nm)))
        z = (project.tem_anchor_px[1] - rows[:, None]) * project.pixel_nm[1]
        actual = model.labels_at(xy[:, 0][None, :], xy[:, 1][None, :], z)
        np.testing.assert_array_equal(actual, mask[np.ix_(rows, cols)])

    def test_partial_multi_and_transverse_structure(self):
        partial = Reconstruction(load_project(self.demo.with_name("partial.json")))
        self.assertGreater(partial.diagnostics["tem_cut_inferred_fraction"], 0)
        self.assertEqual(int(partial.labels_at(1300, 151, -100)), 2)
        multi = Reconstruction(load_project(self.demo.with_name("multi.json")))
        self.assertEqual(multi.diagnostics["tem_cut_inferred_fraction"], 0)
        self.assertEqual(int(self.model.labels_at(700, 390, -100)), 2)
        continuous = Reconstruction(load_project(self.demo.with_name("continuous.json")))
        self.assertEqual(int(continuous.labels_at(700, 390, -100)), 1)
        np.testing.assert_array_equal(self.model.labels_at(700, [-4, 0, 4], -100),
                                      self.model.labels_at(700, [636, 640, 644], -100))

    def test_zero_bias_and_scanned_dimensions(self):
        zero = build(self.project, {"cd_x_nm": 0, "cd_y_nm": 0, "depth_nm": 220,
                                    "left_angle_deg": 0, "right_angle_deg": 0}, model=self.model)
        np.testing.assert_array_equal(zero.labels, self.base.labels)
        larger = build(self.project, {"period_y_nm": 700, "cd_x_nm": 24, "depth_nm": 240,
                                      "left_angle_deg": 4, "film.3.nm": 12, "film.4.nm": 16}, model=self.model)
        metadata = larger.metadata["reference_dimensions_nm"]
        self.assertEqual(larger.metadata["period_nm"], [1440., 700.])
        self.assertAlmostEqual(larger.metadata["mark_depth_nm"], 240)
        self.assertAlmostEqual(metadata["film.3.nm"], 12, delta=larger.spacing_nm[2])
        self.assertAlmostEqual(metadata["film.4.nm"], 16, delta=larger.spacing_nm[2])
        self.assertGreater(metadata["reference_cd_x_nm"], self.base.metadata["reference_dimensions_nm"]["reference_cd_x_nm"])

    def test_software_outputs_and_sweep_failure_recovery(self):
        labels = np.array([[[0, 1], [2, 1]], [[2, 1], [2, 0]]], dtype=np.uint16)
        grid = Grid(labels, (0., 0., -6.), (2., 3., 5.))
        points, faces, a, b = interface_mesh(grid)
        for material in (0, 1, 2):
            triangles = np.concatenate((faces[a == material], faces[b == material][:, ::-1]))
            p, q, r = points[triangles].transpose(1, 0, 2)
            volume = np.einsum("ij,ij->", p, np.cross(q, r)) / 6
            self.assertAlmostEqual(volume, np.count_nonzero(labels == material) * np.prod(grid.spacing_nm))
        destination = self.root / "exports"
        files = export(grid, self.project, destination)
        with np.load(destination / files["npz"]) as archive:
            np.testing.assert_array_equal(archive["labels"], labels)

        quick = replace(self.project, spacing_nm=(40, 30, 4))
        scan = {"values": {"depth_nm": [-5, 220]}, "formats": ["npz"]}
        folder = self.root / "scan"
        for _ in range(2):
            rows = sweep(quick, scan, folder)
            self.assertEqual([row["status"] for row in rows], ["failed", "ok"])
        self.assertTrue((folder / "manifest.csv").exists())

    def test_palette_and_real_tem_seeds(self):
        image = load_image(self.project.image_path)
        desired = load_mask(self.project.mask_path)
        np.testing.assert_array_equal(colors_to_labels(image, MATERIALS, 1), desired)
        figure = Path(__file__).resolve().parents[1] / "examples" / "real" / "wu-photonics-fig5.jpg"
        gray_tem = load_image(figure)[20:111, 331:427]
        seeds = np.full(gray_tem.shape[:2], UNKNOWN, dtype=np.uint16)
        seeds[24:29, 45:51] = 1
        seeds[12:17, 17:22] = 0
        mask = seeds_to_labels(gray_tem, seeds)
        self.assertEqual(set(np.unique(mask)), {0, 1})
        np.testing.assert_array_equal(mask[seeds != UNKNOWN], seeds[seeds != UNKNOWN])


if __name__ == "__main__":
    unittest.main()
