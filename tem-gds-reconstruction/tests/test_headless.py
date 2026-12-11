import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from tem_gds import detect_period, load_project, prepare_project, reconstruct
from tem_gds.demo import make_demo
from tem_gds.project import load_mask


class HeadlessTest(unittest.TestCase):
    def test_prepare_reconstruct_and_export_from_arrays(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            template = load_project(make_demo(directory / "inputs"))
            chosen = {key: getattr(template, key) for key in (
                "cell", "layer", "datatype", "origin_nm", "period_nm", "angle_deg",
                "cut_anchor_nm", "cut_direction", "flip_x",
            )}
            project_path = directory / "prepared.json"
            prepare_project(template.gds_path, project_path, pixel_nm=template.pixel_nm,
                            tem_anchor_px=template.tem_anchor_px, registration=chosen,
                            mask=load_mask(template.mask_path), materials=template.materials,
                            spacing_nm=(36, 24, 4))
            result = reconstruct(project_path)
            s, z, labels = result.section()
            self.assertEqual(labels.shape, (len(z), len(s)))
            self.assertGreater(len(z), result.grid.labels.shape[0])
            files = result.export(directory / "out", formats=("npz",))
            with np.load(directory / "out" / files["npz"]) as archive:
                np.testing.assert_array_equal(archive["labels"], result.grid.labels)

    def test_period_from_rotated_reference_array(self):
        with TemporaryDirectory() as folder:
            project = load_project(make_demo(Path(folder)))
            period = detect_period(project.gds_path, project.cell, project.layer, project.datatype)
            self.assertIsNotNone(period.best)
            np.testing.assert_allclose(period.best.period_nm, project.period_nm, atol=.2)
            self.assertAlmostEqual(period.best.angle_deg, project.angle_deg, delta=.02)
