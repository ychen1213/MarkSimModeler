import unittest

import numpy as np

from tem_gds.export import _stl_boundary, _surface_manifold, interface_mesh
from tem_gds.mesh import sampled_interface_mesh
from tem_gds.project import Grid, UNKNOWN


class ContinuousMeshTest(unittest.TestCase):
    def grid(self, sampler, ids):
        return Grid(np.zeros((8, 8, 10), dtype=np.uint16), (0., 0., 0.), (1., 1., 1.),
                    score_sampler=sampler, score_material_ids=ids)

    def test_sloped_subvoxel_sheet_and_matching_periodic_caps(self):
        def sampler(x, y, z):
            x, _, z = np.broadcast_arrays(x, y, z)
            height = 3.25 + 0.30 * np.minimum(x, 10.0 - x)
            return np.stack((height - z, np.zeros_like(x), z - height - 0.2))

        points, faces, a, b = interface_mesh(self.grid(sampler, (1, 7, 0)))
        for material, expected_volume in [(1, 4.0 * 80), (7, 0.2 * 80), (0, 3.8 * 80)]:
            boundary = np.concatenate((faces[a == material], faces[b == material][:, ::-1]))
            self.assertTrue(_surface_manifold(boundary))
            p, q, r = points[boundary].transpose(1, 0, 2)
            measured = np.einsum("ij,ij->i", p, np.cross(q, r)).sum() / 6
            self.assertAlmostEqual(measured, expected_volume, places=6)

        first = np.unique(np.round(points[points[:, 0] == 0., 1:], 7), axis=0)
        last = np.unique(np.round(points[points[:, 0] == 10., 1:], 7), axis=0)
        np.testing.assert_array_equal(first, last)
        interface = faces[((a == 1) & (b == 7)) | ((a == 7) & (b == 1))]
        verts = points[interface]
        normals = np.cross(verts[:, 1] - verts[:, 0], verts[:, 2] - verts[:, 0])
        self.assertTrue(np.any((normals[:, 0] != 0) & (normals[:, 2] != 0)))

    def test_shared_triple_junction_survives_stl_precision(self):
        def sampler(x, y, z):
            x, _, z = np.broadcast_arrays(x, y, z)
            distance = np.minimum(x, 10.0 - x) - 2.1
            return np.stack((z - 4.35, -distance, distance))

        points, faces, a, b = interface_mesh(self.grid(sampler, (0, 1, 2)))
        pairs = set(zip(a.tolist(), b.tolist(), strict=True))
        self.assertTrue({(0, 1), (0, 2), (1, 2)} <= pairs)
        self.assertTrue(any(UNKNOWN in pair for pair in pairs))
        for material in (0, 1, 2):
            boundary = np.concatenate((faces[a == material], faces[b == material][:, ::-1]))
            self.assertTrue(_surface_manifold(boundary))
            _, stl_faces, _ = _stl_boundary(points, boundary)
            self.assertTrue(_surface_manifold(stl_faces))

    def test_loaded_voxel_grid_keeps_exact_faces(self):
        grid = Grid(np.zeros((1, 1, 1), dtype=np.uint16), (0., 0., 0.), (1., 1., 1.))
        vertices, faces, _, _ = interface_mesh(grid)
        self.assertEqual(len(vertices), 8)
        self.assertEqual(len(faces), 12)
        with self.assertRaises(ValueError):
            interface_mesh(grid, mode="smooth")

    def test_coplanar_retriangulation_removes_interior_vertices(self):
        def sampler(x, y, z):
            _, _, z = np.broadcast_arrays(x, y, z)
            return np.stack((z - 3.25, 3.25 - z))

        grid = self.grid(sampler, (0, 1))
        original = sampled_interface_mesh(grid, consolidate=False)
        final = sampled_interface_mesh(grid, consolidate=True)
        self.assertLess(len(final[1]), len(original[1]) / 2)
        points, faces, a, b = final
        boundary = np.concatenate((faces[a == 1], faces[b == 1][:, ::-1]))
        self.assertTrue(_surface_manifold(boundary))
        p, q, r = points[boundary].transpose(1, 0, 2)
        measured = np.einsum("ij,ij->i", p, np.cross(q, r)).sum() / 6
        self.assertAlmostEqual(measured, 3.25 * 80, places=6)


if __name__ == "__main__":
    unittest.main()
