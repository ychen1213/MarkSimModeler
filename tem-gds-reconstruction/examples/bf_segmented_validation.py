"""Prepare frozen analytic BF marks and score generic and segmented reconstructions."""

from __future__ import annotations

import argparse
import csv
import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import gdstk
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PIL import Image
from scipy.ndimage import gaussian_filter

from tem_gds.bf_metrics import observed_film_thickness
from tem_gds.export import export
from tem_gds.project import (
    UNKNOWN, Material, Project, load_mask, load_project, read_json, save_mask, save_project, write_json,
)
from tem_gds.segmentation import load_image, seeds_to_labels
from tem_gds.workflow import build


PX = 2262.74
ROTATION_DEG = 45.0
ORIGIN = (270.0, -120.0)
Z_BOUNDS = (-340.0, 230.0)
Z_MARK = (-280.0, 0.0)
FILMS = (5.1, 15.8, 170.0)
MATERIALS = (
    Material(0, "Air", (240, 246, 250)),
    Material(1, "Crystalline silicon", (60, 91, 148), "Si (Silicon) - Palik"),
    Material(2, "SOD trench fill", (92, 176, 172)),
    Material(3, "Silicon oxide film", (232, 156, 79), "SiO2 (Glass) - Palik"),
    Material(4, "Silicon nitride film", (185, 106, 145), "Si3N4 (Silicon Nitride) - Phillip"),
    Material(5, "Photoresist", (202, 192, 140)),
)
COLORS = np.asarray([material.color for material in MATERIALS], dtype=np.uint8)
# One-pixel strokes selected visually on the ordinary-phase grayscale images.
# Each tuple is (material ID, pixel row, first column, exclusive end column).
STROKES = (
    (0, 15, 95, 350), (1, 390, 172, 278), (2, 390, 25, 80), (2, 390, 369, 427),
    (3, 227, 90, 366), (4, 217, 90, 366), (5, 123, 90, 366),
)


@dataclass(frozen=True)
class Case:
    topology: str
    pitch_y: float
    nominal_width: float
    measured_phase: str

    @property
    def name(self):
        return f"{self.topology}-{self.measured_phase}"

    @property
    def band_center(self):
        return 0.22 * self.pitch_y

    @property
    def segment_probe_x(self):
        return PX * (0.48 if self.topology == "slot" else 0.09)

    @property
    def cut_y(self):
        return self.band_center if self.measured_phase == "segment" else 0.68 * self.pitch_y


CASES = tuple(Case(topology, pitch, width, phase)
              for topology, pitch, width in (("slot", 500., 50.), ("bridge", 350., 105.))
              for phase in ("ordinary", "segment"))


def _centers(low, high, maximum_step):
    count = int(np.ceil((high - low) / maximum_step))
    step = (high - low) / count
    return low + (np.arange(count) + 0.5) * step, step


def _physical_labels(case: Case, x, y, z):
    """Independent analytic specimen with depth-dependent CDs and segment width."""
    u, v, z = np.broadcast_arrays(np.mod(x, PX), np.mod(y, case.pitch_y), z)
    height = np.clip((z - Z_MARK[0]) / (Z_MARK[1] - Z_MARK[0]), 0.0, 1.0)
    left = PX / 4 + 17 + 37 * height + 4 * np.sin(np.pi * height)
    right = 3 * PX / 4 - 12 - 24 * height - 3 * np.sin(2 * np.pi * height)
    ordinary = (u >= left) & (u <= right)
    segment_width = case.nominal_width + 7 + 12 * (1 - height) + 3.5 * np.cos(2 * np.pi * u / PX)
    segment_center = case.band_center + 1.5 * np.sin(2 * np.pi * u / PX) * np.sin(np.pi * height)
    segmented = abs(v - segment_center) < segment_width / 2
    silicon = ordinary & ~segmented if case.topology == "slot" else ordinary | segmented

    oxide, nitride, cap = np.cumsum(FILMS)
    labels = np.where(z < cap, 5, 0)
    labels = np.where(z < nitride, 4, labels)
    labels = np.where(z < oxide, 3, labels)
    labels = np.where(z < Z_MARK[1], np.where(silicon, 1, 2), labels)
    return np.where(z < Z_MARK[0], 1, labels).astype(np.uint16)


def _gds(case: Case, path: Path):
    library = gdstk.Library(unit=1e-9, precision=1e-12)
    unit = library.new_cell("UNIT_BF")
    left, right = PX / 4, 3 * PX / 4
    y0, y1 = case.band_center + np.array([-0.5, 0.5]) * case.nominal_width
    if case.topology == "slot":
        rectangles = ((left, 0, right, y0), (left, y1, right, case.pitch_y))
    else:
        rectangles = ((left, 0, right, case.pitch_y), (0, y0, left, y1), (right, y0, PX, y1))
    unit.add(*(gdstk.rectangle(rect[:2], rect[2:], layer=1) for rect in rectangles))
    array = library.new_cell("BF_ARRAY")
    angle = np.deg2rad(ROTATION_DEG)
    transform = np.array(((np.cos(angle), -np.sin(angle)), (np.sin(angle), np.cos(angle))))
    for i in (-1, 0, 1):
        for j in (-1, 0, 1):
            offset = np.asarray(ORIGIN) + transform @ (PX * i, case.pitch_y * j)
            array.add(gdstk.Reference(unit, origin=offset, rotation=angle))
    library.write_gds(str(path))


def _capture(case: Case, folder: Path):
    x, dx = _centers(0, PX, 5)
    z, dz = _centers(*Z_BOUNDS, 1.0)
    z = z[::-1]
    mask = _physical_labels(case, x[None], case.cut_y, z[:, None])
    levels = np.array([232., 66., 131., 202., 171., 151.])
    image = np.zeros(mask.shape, dtype=float)
    for ox in (-0.375, -0.125, 0.125, 0.375):
        for oz in (-0.375, -0.125, 0.125, 0.375):
            image += levels[_physical_labels(case, x[None] + ox * dx, case.cut_y, z[:, None] + oz * dz)] / 16
    seed = sum(case.name.encode("ascii"))
    noise = np.random.default_rng(seed).normal(0, 0.7, image.shape)
    grayscale = np.clip(np.rint(gaussian_filter(image, (0.42, 0.38)) + noise), 0, 255).astype(np.uint8)
    image_path, mask_path, gds_path = (folder / name for name in ("tem_xz.png", "materials.png", "nominal.gds"))
    Image.fromarray(grayscale).save(image_path)
    save_mask(mask, mask_path)
    _gds(case, gds_path)

    target = (PX / 2, case.cut_y)
    working = Project(gds_path, image_path, mask_path, "BF_ARRAY", 1, 0, ORIGIN, ROTATION_DEG,
                      (PX, case.pitch_y), target, (1., 0.), ((target[0] - x[0]) / dx, z[0] / dz),
                      (dx, dz), False, (14., 9., 2.), MATERIALS, Z_MARK,
                      film_reference_nm=(PX * 0.48, case.cut_y), surface_spacing_nm=(18., 10., 2.))
    save_project(working, folder / "generic.json")
    data = read_json(folder / "generic.json")
    data.update(structure_type="segmented_bf", bf_stripe_axis="y")
    write_json(folder / "project.json", data)


def _frozen_truth(case: Case, path: Path):
    x, dx = _centers(0, PX, 4.0)
    y, dy = _centers(0, case.pitch_y, 1.35)
    z, dz = _centers(*Z_BOUNDS, 1.0)
    yz = _physical_labels(case, case.segment_probe_x, y[None], z[:, None])
    # Both hold-outs are offset from either of the two input TEM cuts.
    y_inside = case.band_center + 0.33 * case.nominal_width
    y_outside = 0.73 * case.pitch_y
    xz_inside = _physical_labels(case, x[None], y_inside, z[:, None])
    xz_outside = _physical_labels(case, x[None], y_outside, z[:, None])
    z_xy = -140.25
    xy = _physical_labels(case, x[None], y[:, None], z_xy)
    film_z, film_dz = _centers(-8., 205., 0.2)
    film_x = np.linspace(0, PX, 12, endpoint=False) + 0.1 * PX / 12
    films = _physical_labels(case, film_x[None], y_inside, film_z[:, None])
    probes_z = np.array([-267.25, -210.5, -140.25, -70.5, -13.25])
    probe = _physical_labels(case, case.segment_probe_x, case.band_center, probes_z)
    np.savez_compressed(path, x=x, y=y, z=z, dx=dx, dy=dy, dz=dz, y_inside=y_inside, y_outside=y_outside,
                        z_xy=z_xy, xz_inside=xz_inside, xz_outside=xz_outside, yz=yz, xy=xy,
                        film_x=film_x, film_z=film_z, film_dz=film_dz, films=films, probes_z=probes_z, probe=probe)


def _hash(path: Path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(root: Path):
    if root.exists() and any(root.iterdir()):
        raise ValueError("Use a new directory to freeze the case inputs.")
    truth_root = root / "truth"
    truth_root.mkdir(parents=True)
    assets = []
    for case in CASES:
        folder = root / "inputs" / case.name
        folder.mkdir(parents=True)
        _capture(case, folder)
        truth_file = truth_root / f"{case.name}.npz"
        _frozen_truth(case, truth_file)
        assets.extend([truth_file, *sorted(folder.iterdir())])
    write_json(root / "freeze.json", {
        "source": "Independent analytic geometry with BF-inspired nominal dimensions. Simulated grayscale, no measured TEM.",
        "longitudinal_width_bias_nm": "7 + 12*(1-depth_fraction) + 3.5*cos(2*pi*x/period_x)",
        "rotation_deg": ROTATION_DEG, "depth_band_nm": Z_MARK, "film_thickness_nm": FILMS,
        "inputs_sha256": {file.relative_to(root).as_posix(): _hash(file) for file in assets},
    })


def _vertical(grid, along, fixed, z, direction):
    parts = []
    for start in range(0, len(z), 70):
        xyz = (along[None], fixed) if direction == "x" else (fixed, along[None])
        parts.append(grid.sample(*xyz, z[start:start + 70, None]))
    return np.concatenate(parts)


def _predictions(case, grid, truth):
    x, y, z = (truth[key] for key in ("x", "y", "z"))
    return {
        "xz_inside": _vertical(grid, x, float(truth["y_inside"]), z, "x"),
        "xz_outside": _vertical(grid, x, float(truth["y_outside"]), z, "x"),
        "yz": _vertical(grid, y, case.segment_probe_x, z, "y"),
        "xy": np.concatenate([grid.sample(x[None], y[start:start + 180, None], float(truth["z_xy"]))
                              for start in range(0, len(y), 180)]),
        "films": _vertical(grid, truth["film_x"], float(truth["y_inside"]), truth["film_z"], "x"),
        "probe": grid.sample(case.segment_probe_x, case.band_center, truth["probes_z"]),
    }


def _metrics(case, reference, predicted):
    marked = (reference["z"] >= Z_MARK[0]) & (reference["z"] < Z_MARK[1])
    segment_mat = 2 if case.topology == "slot" else 1
    answer = {}
    for view in ("xz_inside", "xz_outside", "yz", "xy"):
        section = slice(None) if view == "xy" else marked
        actual, target = predicted[view][section], reference[view][section]
        answer[f"{view}_mark_agreement"] = float(np.mean(actual == target))
        for material, name in ((1, "silicon"), (2, "sod")):
            union = (actual == material) | (target == material)
            answer[f"{view}_{name}_iou"] = float(np.mean(actual[union] == target[union])) if union.any() else None

    cd = np.count_nonzero(predicted["xz_outside"][marked] == 1, axis=1) * reference["dx"]
    cd_truth = np.count_nonzero(reference["xz_outside"][marked] == 1, axis=1) * reference["dx"]
    width = np.count_nonzero(predicted["yz"][marked] == segment_mat, axis=1) * reference["dy"]
    true_width = np.count_nonzero(reference["yz"][marked] == segment_mat, axis=1) * reference["dy"]
    answer.update({
        "ordinary_silicon_cd_error_nm": float(np.mean(np.abs(cd - cd_truth))),
        "ordinary_silicon_cd_mean_nm": float(np.mean(cd)),
        "ordinary_silicon_cd_truth_mean_nm": float(np.mean(cd_truth)),
        "segment_width_error_nm": float(np.mean(np.abs(width - true_width))),
        "segment_width_mean_nm": float(np.mean(width)),
        "segment_width_truth_mean_nm": float(np.mean(true_width)),
        "segment_center_material_agreement": float(np.mean(predicted["probe"] == reference["probe"])),
        "segment_center_material_ids": predicted["probe"].tolist(),
        "segment_center_truth_ids": reference["probe"].tolist(),
    })
    for mid, nominal in ((3, FILMS[0]), (4, FILMS[1]), (5, FILMS[2])):
        thickness = np.count_nonzero(predicted["films"] == mid, axis=0) * reference["film_dz"]
        answer[f"film_{mid}_thickness_nm"] = float(np.mean(thickness))
        answer[f"film_{mid}_error_nm"] = float(np.mean(np.abs(thickness - nominal)))
    return answer


def _comparison(case, reference, candidates, path):
    titles = {"generic": "Generic smooth", "segmented_bf": "Segmented BF"}
    columns = [("Analytic truth", reference)] + [(titles[mode], data) for mode, data in candidates.items()]
    figure = Figure(figsize=(4.0 * len(columns), 7.7), layout="constrained")
    FigureCanvasAgg(figure)
    axes = figure.subplots(3, len(columns), squeeze=False)
    for column, (name, labels) in enumerate(columns):
        for row, (key, title) in enumerate((("xz_inside", "Held-out XZ cut through segment"),
                                            ("yz", "Held-out YZ cut"), ("xy", "Held-out XY at mid-depth"))):
            axis = axes[row, column]
            data = labels[key]
            limits = ({"xz_inside": (0, PX, *Z_BOUNDS), "yz": (0, case.pitch_y, *Z_BOUNDS),
                       "xy": (0, PX, 0, case.pitch_y)})[key]
            axis.imshow(COLORS[data], extent=limits, origin="lower", aspect="auto", interpolation="nearest")
            axis.set_title(f"{name}\n{title}" if row == 0 else title)
            axis.set_ylim(Z_MARK if key == "xz_inside" else limits[2:])
            axis.set_xlabel("Y (nm)" if key == "yz" else "X (nm)")
            if column == 0:
                axis.set_ylabel("Y (nm)" if key == "xy" else "Z (nm)")
    figure.suptitle(f"BF {case.topology} · TEM input at {case.measured_phase} phase")
    figure.savefig(path, dpi=145)


def _verify_frozen_inputs(root: Path):
    frozen = read_json(root / "freeze.json")
    for name, digest in frozen["inputs_sha256"].items():
        if _hash(root / name) != digest:
            raise ValueError(f"Frozen verification input changed: {name}")


def check_strokes(root: Path) -> int:
    """Run the grayscale UI segmentation operation on seven fixed manual strokes."""
    _verify_frozen_inputs(root)
    report = {
        "stroke_coordinates": "zero-based image pixels, start column inclusive and end column exclusive",
        "stroke_width_px": 1,
        "strokes": [dict(material_id=mid, row=row, x_start=left, x_end=right)
                    for mid, row, left, right in STROKES],
        "cases": {},
    }
    with TemporaryDirectory(prefix="bf-grayscale-") as scratch:
        for case in (entry for entry in CASES if entry.measured_phase == "ordinary"):
            project = load_project(root / "inputs" / case.name / "project.json")
            image = load_image(project.image_path)
            seeds = np.full(image.shape[:2], UNKNOWN, np.uint16)
            if seeds.shape != (570, 453):
                raise ValueError(f"Unexpected grayscale fixture dimensions for {case.name}")
            for mid, row, left, right in STROKES:
                seeds[row, left:right] = mid
            mask = seeds_to_labels(image, seeds)
            expected = load_mask(project.mask_path)
            recovered = Path(scratch) / f"{case.name}.png"
            save_mask(mask, recovered)
            grid = build(replace(project, mask_path=recovered))
            with np.load(root / "truth" / f"{case.name}.npz") as archive:
                truth = dict(archive)
            metrics = _metrics(case, truth, _predictions(case, grid, truth))
            status = grid.metadata["segmented_bf"]["status"]
            films = (3, 4, 5)
            result = {
                "image_shape_yx": list(mask.shape),
                "labeled_seed_pixels": int(np.count_nonzero(seeds != UNKNOWN)),
                "pixel_agreement": float(np.mean(mask == expected)),
                "film_thickness_nm": observed_film_thickness(mask, project.pixel_nm[1], films),
                "reference_label_thickness_nm": observed_film_thickness(expected, project.pixel_nm[1], films),
                "continuous_bf_status": status,
                "held_out_yz_mark_agreement": metrics["yz_mark_agreement"],
                "held_out_transverse_cd_mae_nm": metrics["ordinary_silicon_cd_error_nm"],
            }
            report["cases"][case.name] = result
            print(case.name, f"pixel agreement {result['pixel_agreement']:.3%}",
                  "BF status", status, flush=True)
    write_json(root / "results" / "grayscale_strokes.json", report)
    return int(any(case["continuous_bf_status"] != "ready" for case in report["cases"].values()))


def run(root: Path, modes, with_mesh: bool):
    _verify_frozen_inputs(root)
    results = root / "results"
    results.mkdir(exist_ok=True)
    metrics_path = results / "metrics.json"
    summary = read_json(metrics_path) if metrics_path.exists() else {}
    for case in CASES:
        folder = results / case.name
        folder.mkdir(exist_ok=True)
        candidate_views = {}
        case_summary = summary.setdefault(case.name, {})
        for previous in ("generic", "segmented_bf"):
            saved = folder / previous / "held_out_labels.npz"
            if previous not in modes and "metrics" in case_summary.get(previous, {}) and saved.is_file():
                with np.load(saved) as archive:
                    candidate_views[previous] = dict(archive)
        with np.load(root / "truth" / f"{case.name}.npz") as archive:
            truth = dict(archive)
        for mode in modes:
            started = perf_counter()
            project_path = root / "inputs" / case.name / ("generic.json" if mode == "generic" else "project.json")
            try:
                project = load_project(project_path)
                grid = build(project)
                predicted = _predictions(case, grid, truth)
                candidate_views[mode] = predicted
                measured = _metrics(case, truth, predicted)
                diagnostics = {key: value for key, value in grid.metadata.items()
                               if key.startswith("bf_") or key in {"structure_type", "segmented_bf", "notes"}}
                case_summary[mode] = {"run_seconds": perf_counter() - started,
                                      "metrics": measured, "diagnostics": diagnostics}
                destination = folder / mode
                selected = ("npz", "vtp", "lsf") if with_mesh and mode == "segmented_bf" and case.measured_phase == "ordinary" else ("npz",)
                export(grid, project, destination, formats=selected)
                np.savez_compressed(destination / "held_out_labels.npz", **predicted)
                print(case.name, mode, measured["yz_mark_agreement"], measured["segment_center_material_agreement"],
                      diagnostics.get("segmented_bf", {}).get("status"), flush=True)
            except (ValueError, RuntimeError, TypeError) as error:
                case_summary[mode] = {"error": str(error)}
                print(case.name, mode, str(error), flush=True)
        ordered_views = {mode: candidate_views[mode] for mode in ("generic", "segmented_bf") if mode in candidate_views}
        _comparison(case, truth, ordered_views, folder / "comparison.png")

    write_json(metrics_path, summary)
    rows = [{"case": case, "model": mode, **value["metrics"]} for case, pair in summary.items()
            for mode, value in pair.items() if "metrics" in value]
    if rows:
        with (results / "metrics.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    return int(any("error" in result for pair in summary.values() for result in pair.values()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "strokes"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--mode", action="append", choices=("generic", "segmented_bf"))
    parser.add_argument("--mesh", action="store_true", help="Export indexed meshes for ordinary-phase BF results")
    settings = parser.parse_args()
    root = settings.output.resolve()
    if settings.action == "prepare":
        prepare(root)
        return 0
    if settings.action == "strokes":
        return check_strokes(root)
    return run(root, settings.mode or ("generic", "segmented_bf"), settings.mesh)


if __name__ == "__main__":
    raise SystemExit(main())
