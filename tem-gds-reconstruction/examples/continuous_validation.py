"""Compare axis-aligned voxel faces and continuous triangulation against curved truth."""

from __future__ import annotations

import argparse
import time
from dataclasses import replace
from pathlib import Path

import gdstk
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter

from tem_gds import Material, Project, reconstruct
from tem_gds.project import save_mask, save_project, write_json


PERIOD = (580., 400.)
CUT_Y = 200.
PROBE_Y = 253.
Z_MAX = 244.


def sidewall(z):
    """Dimensions independent of either reconstruction's numerical representation."""
    z = np.clip(z, 0, 166)
    center_x = 286 + 8 * np.sin(z / 166 * np.pi / 2)
    radius_x = 175 - 28 * (z / 166) ** 1.8 + 4 * np.sin(z / 166 * 2 * np.pi)
    radius_y = 118 - 20 * (z / 166) ** 1.8
    return center_x, radius_x, radius_y


def true_walls(y, z):
    center, rx, ry = sidewall(z)
    half_width = rx * np.sqrt(np.maximum(0., 1 - ((y - CUT_Y) / ry) ** 2))
    return np.column_stack((center - half_width, center + half_width))


def true_labels(x, y, z):
    center, rx, ry = sidewall(z)
    radius = np.sqrt(((x - center) / rx) ** 2 + ((y - CUT_Y) / ry) ** 2)
    feature = np.maximum(np.minimum((1 - radius) * np.minimum(rx, ry), 166 - z), -z)
    return np.where(feature >= 0, 1, np.where(feature > -8, 3, np.where(z < 204, 2,
                    np.where(z < 224, 4, 0)))).astype(np.uint16)


def make_input(folder):
    library = gdstk.Library(unit=1e-9, precision=0.1e-9)
    cell = library.new_cell("CURVED_MARK")
    cell.add(gdstk.ellipse((290, CUT_Y), (184, 126), tolerance=1.4, layer=1))
    gds = folder / "nominal.gds"
    library.write_gds(str(gds))
    pitch = 4.0
    # Pixel centers at x = 2,6,... and z = 242,238,...,-30.
    x = np.arange(pitch / 2, PERIOD[0], pitch)[None, :]
    z = np.arange(Z_MAX - pitch / 2, -32, -pitch)[:, None]
    labels = true_labels(x, CUT_Y, z)
    levels = np.array([24, 83, 162, 215, 115.])
    image = np.zeros_like(labels, dtype=float)
    for dx in (-1.5, -.5, .5, 1.5):
        for dz in (-1.5, -.5, .5, 1.5):
            image += levels[true_labels(x + dx, CUT_Y, z + dz)] / 16
    image = gaussian_filter(image, .35) + np.random.default_rng(78).normal(0, .6, image.shape)
    Image.fromarray(np.rint(image).clip(0, 255).astype(np.uint8)).save(folder / "tem.png")
    save_mask(labels, folder / "labels.png")
    materials = (Material(0, "Air", (245, 247, 249)), Material(1, "Silicon", (49, 92, 151)),
                 Material(2, "Trench fill", (88, 158, 154)), Material(3, "Liner", (227, 166, 82)),
                 Material(4, "Planar cap", (165, 100, 146)))
    project = Project(gds, folder / "tem.png", folder / "labels.png", "CURVED_MARK", 1, 0,
                      (0, 0), 0, PERIOD, (290, CUT_Y), (1, 0),
                      ((len(x[0]) - 1) / 2, (Z_MAX - pitch / 2) / pitch), (pitch, pitch), False,
                      (12, 12, 4), materials, (-0., 166.), surface_spacing_nm=(6, 6, 3))
    save_project(project, folder / "project.json")
    return project


def mesh_walls(mesh, y, heights):
    points, faces, a, b = mesh
    match = ((a == 1) & (b == 3)) | ((a == 3) & (b == 1))
    triangles = points[faces[match]]
    vertical = triangles[:, :, 1:]
    intersects = (vertical[:, :, 0].min(axis=1) <= y) & (vertical[:, :, 0].max(axis=1) >= y)
    triangles, vertical = triangles[intersects], vertical[intersects]
    v, w = vertical[:, 1] - vertical[:, 0], vertical[:, 2] - vertical[:, 0]
    determinants = v[:, 0] * w[:, 1] - w[:, 0] * v[:, 1]
    good = abs(determinants) > 1e-12
    determinants = np.where(good, determinants, 1.)
    lines = []
    for z in heights:
        d = np.array([y, z]) - vertical[:, 0]
        s = (d[:, 0] * w[:, 1] - d[:, 1] * w[:, 0]) / determinants
        t = (v[:, 0] * d[:, 1] - v[:, 1] * d[:, 0]) / determinants
        hits = good & (s >= -1e-7) & (t >= -1e-7) & (s + t <= 1 + 1e-7)
        x = (triangles[:, 0, 0] + s * (triangles[:, 1, 0] - triangles[:, 0, 0])
             + t * (triangles[:, 2, 0] - triangles[:, 0, 0]))[hits]
        lines.append((float(x.min()), float(x.max())) if len(x) else (np.nan, np.nan))
    return np.asarray(lines)


def geometry_metrics(mesh, profile, truth):
    points, faces, a, b = mesh
    sloping = ((a == 1) & (b == 3)) | ((a == 3) & (b == 1))
    tris = points[faces[sloping]]
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    non_axial = np.count_nonzero(np.abs(normals) > 1e-6, axis=1) >= 2
    area = np.linalg.norm(normals, axis=1)
    errors = np.abs(profile - truth)
    return {"triangles": len(faces), "wall_non_axis_aligned_area_fraction": float(area[non_axial].sum() / area.sum()),
            "median_boundary_error_nm": float(np.nanmedian(errors)),
            "p95_boundary_error_nm": float(np.nanpercentile(errors, 95)),
            "boundary_samples": int(np.count_nonzero(np.isfinite(errors)))}


def validate(folder):
    folder.mkdir(parents=True, exist_ok=True)
    project = make_input(folder)
    heights = np.arange(16.3, 155., .91)
    profiles = {}
    summary = {}
    for mode in ("voxel", "continuous"):
        start = time.perf_counter()
        result = reconstruct(replace(project, surface_mode=mode))
        mesh = result.mesh
        elapsed = time.perf_counter() - start
        result.export(folder / mode, formats=("npz", "vtp"))
        profiles[mode] = [mesh_walls(mesh, y, heights) for y in (CUT_Y, PROBE_Y)]
        summary[mode] = {"seconds": elapsed, "sampled_surface_nm": result.grid.surface_spacing_nm}
        for location, y, wall in zip(("measured", "holdout"), (CUT_Y, PROBE_Y), profiles[mode], strict=True):
            summary[mode][location] = geometry_metrics(mesh, wall, true_walls(y, heights))

    figure = Figure(figsize=(10.6, 4.9), layout="constrained")
    FigureCanvasAgg(figure)
    axes = figure.subplots(1, 2, sharey=True)
    for i, (axis, y, caption) in enumerate(zip(axes, (CUT_Y, PROBE_Y), ("TEM plane", "Held-out parallel plane"), strict=True)):
        for profile, color, name, pattern in (
            (true_walls(y, heights), "#191c20", "Analytic truth", "-"),
            (profiles["voxel"][i], "#bb6a2d", "Voxel faces", "--"),
            (profiles["continuous"][i], "#177b71", "Continuous mesh", "-"),
        ):
            axis.plot(profile[:, 0], heights, pattern, color=color, label=name, linewidth=1.5)
        axis.set(xlabel="X at left material interface (nm)", title=f"{caption}  ·  Y = {y:g} nm")
        axis.grid(alpha=.2)
    axes[0].set_ylabel("Z (nm)")
    handles, legend = axes[0].get_legend_handles_labels()
    figure.legend(handles, legend, loc="outside lower center", ncol=3, frameon=False)
    figure.savefig(folder / "comparison.png", dpi=155)
    write_json(folder / "metrics.json", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    print(validate(parser.parse_args().output.resolve()))
