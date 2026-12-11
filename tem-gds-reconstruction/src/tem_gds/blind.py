"""Score a frozen reconstruction against independent voxel truth in physical coordinates."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .geometry import _cut_interval
from .project import Project, UNKNOWN, load_mask, load_project, read_json, write_json


@dataclass(frozen=True)
class Volume:
    labels: np.ndarray
    origin: np.ndarray
    spacing: np.ndarray

    @property
    def shape_xyz(self) -> np.ndarray:
        return np.asarray(self.labels.shape[::-1])

    @property
    def upper(self) -> np.ndarray:
        return self.origin + self.spacing * self.shape_xyz


def _volume(path: Path) -> Volume:
    with np.load(path, allow_pickle=False) as data:
        labels = np.asarray(data["labels"])
        origin = np.asarray(data["origin_nm"], dtype=float)
        spacing = np.asarray(data["spacing_nm"], dtype=float)
        if "metadata_json" in data:
            metadata = json.loads(str(data["metadata_json"].item()))
            order = metadata.get("array_axis_order", metadata.get("axis_order", "zyx"))
            if "".join(order).lower() != "zyx":
                raise ValueError(f"{path} requires ZYX labels.")
    if (labels.ndim != 3 or not labels.size or labels.dtype.kind not in "bui"
            or labels.min() < 0 or labels.max() > UNKNOWN):
        raise ValueError(f"{path} requires a nonempty three-dimensional integer label array.")
    if (origin.shape != (3,) or spacing.shape != (3,) or np.any(spacing <= 0)
            or not np.all(np.isfinite(origin)) or not np.all(np.isfinite(spacing))):
        raise ValueError(f"{path} requires finite XYZ origin and positive XYZ spacing in nm.")
    return Volume(labels.astype(np.uint16, copy=False), origin, spacing)


def _indices(values: np.ndarray, origin: float, spacing: float, size: int) -> tuple[np.ndarray, np.ndarray]:
    relative = (values - origin) / spacing
    valid = (relative >= 0) & (relative < size)
    return np.clip(np.floor(relative).astype(np.intp), 0, size - 1), valid


def _centers(low: float, high: float, step: float) -> np.ndarray:
    count = max(1, int(np.ceil((high - low) / step - 1e-10)))
    return low + (np.arange(count) + 0.5) * ((high - low) / count)


def _confusion(expected: np.ndarray, predicted: np.ndarray, lut: np.ndarray, count: int) -> np.ndarray:
    indices = lut[expected] * count + lut[predicted]
    return np.bincount(indices.ravel(), minlength=count**2).reshape(count, count)


def _statistics(matrix: np.ndarray, material_ids: list[int], names: dict[int, str]) -> dict:
    true_counts = matrix.sum(axis=1)
    predicted_counts = matrix.sum(axis=0)
    intersection = matrix.diagonal()
    union = true_counts + predicted_counts - intersection
    total = int(matrix.sum())
    result = []
    for index, material in enumerate(material_ids):
        expected = int(true_counts[index])
        predicted = int(predicted_counts[index])
        same = int(intersection[index])
        total_union = int(union[index])
        result.append({
            "id": material,
            "name": names[material],
            "truth_samples": expected,
            "reconstruction_samples": predicted,
            "intersection_samples": same,
            "union_samples": total_union,
            "iou": same / total_union if total_union else None,
            "dice": 2 * same / (expected + predicted) if expected + predicted else None,
            "f1": 2 * same / (expected + predicted) if expected + predicted else None,
            "recall": same / expected if expected else None,
            "precision": same / predicted if predicted else None,
        })
    solids = [item["iou"] for item in result if item["id"] != 0 and item["iou"] is not None]
    air = material_ids.index(0)
    occupied = total - int(matrix[air, air])
    matching_solids = int(intersection.sum() - intersection[air])
    foreground_both = occupied - int(true_counts[air] + predicted_counts[air] - 2 * matrix[air, air])
    return {
        "samples": total,
        "label_accuracy": float(intersection.sum() / total) if total else None,
        "solid_label_accuracy_on_solid_union": matching_solids / occupied if occupied else None,
        "solid_union_iou": foreground_both / occupied if occupied else None,
        "mean_non_air_iou": float(np.mean(solids)) if solids else None,
        "materials": result,
        "confusion_rows_truth_columns_reconstruction": matrix.tolist(),
    }


class _Comparison:
    def __init__(self, project: Project, prediction: Volume, truth: Volume,
                 shift_nm: tuple[float, float, float], angle_deg: float,
                 truth_material_map: dict[int, int] | None):
        self.project = project
        self.prediction = prediction
        self.truth = truth
        self.shift = np.asarray(shift_nm, dtype=float)
        if self.shift.shape != (3,) or not np.all(np.isfinite(self.shift)) or not np.isfinite(angle_deg):
            raise ValueError("Registration offset and yaw must contain finite numbers.")
        angle = np.deg2rad(angle_deg)
        self.rotation = np.array([[np.cos(angle), np.sin(angle)], [-np.sin(angle), np.cos(angle)]])
        self.materials = {material.id: material for material in project.materials}
        self.ids = sorted(self.materials)
        self.names = {material.id: material.name for material in project.materials}
        self.lut = np.zeros(UNKNOWN + 1, dtype=np.intp)
        self.lut[self.ids] = np.arange(len(self.ids))
        self.truth_codes = np.arange(UNKNOWN + 1, dtype=np.uint16)
        if truth_material_map:
            for identity, canonical in truth_material_map.items():
                if not 0 <= identity < UNKNOWN or canonical not in self.materials:
                    raise ValueError(f"Invalid truth material mapping {identity} to {canonical}.")
                self.truth_codes[identity] = canonical
        actual = set(map(int, self.truth_codes[np.unique(truth.labels)])) - {UNKNOWN}
        reconstructed = set(map(int, np.unique(prediction.labels))) - {UNKNOWN}
        extra = (actual | reconstructed) - self.materials.keys()
        if extra:
            raise ValueError(f"Declare or map these material IDs before scoring: {sorted(extra)}.")

    def _matrix(self, truth: np.ndarray, prediction: np.ndarray, valid: np.ndarray) -> np.ndarray:
        truth = self.truth_codes[truth]
        valid = valid & (truth != UNKNOWN) & (prediction != UNKNOWN)
        return _confusion(truth[valid], prediction[valid], self.lut, len(self.ids))

    def volume_scores(self) -> dict:
        truth, prediction = self.truth, self.prediction
        nx, ny, nz = truth.shape_xyz
        x = truth.origin[0] + (np.arange(nx) + 0.5) * truth.spacing[0] - self.shift[0]
        y = truth.origin[1] + (np.arange(ny) + 0.5) * truth.spacing[1] - self.shift[1]
        z = truth.origin[2] + (np.arange(nz) + 0.5) * truth.spacing[2] - self.shift[2]
        xy = np.stack(np.meshgrid(x, y), axis=-1) @ self.rotation.T
        px, valid_x = _indices(xy[..., 0], prediction.origin[0], prediction.spacing[0], prediction.shape_xyz[0])
        py, valid_y = _indices(xy[..., 1], prediction.origin[1], prediction.spacing[1], prediction.shape_xyz[1])
        pz, valid_z = _indices(z, prediction.origin[2], prediction.spacing[2], prediction.shape_xyz[2])
        valid_xy = valid_x & valid_y
        matrix = np.zeros((len(self.ids), len(self.ids)), dtype=np.int64)
        for index in np.flatnonzero(valid_z):
            matrix += self._matrix(truth.labels[index], prediction.labels[pz[index], py, px], valid_xy)
        result = _statistics(matrix, self.ids, self.names)
        truth_voxel_volume = float(np.prod(truth.spacing))
        for entry in result["materials"]:
            entry["truth_sampled_volume_nm3"] = entry["truth_samples"] * truth_voxel_volume
            entry["reconstruction_sampled_volume_nm3"] = entry["reconstruction_samples"] * truth_voxel_volume
        result["truth_grid_samples"] = int(truth.labels.size)
        result["common_spatial_samples"] = int(np.count_nonzero(valid_xy) * np.count_nonzero(valid_z))
        result["truth_grid_coverage"] = result["samples"] / truth.labels.size
        if not result["samples"]:
            raise ValueError("Registered truth and reconstruction contain no common valid physical samples.")
        return result

    def _plane(self, xy: np.ndarray, z: np.ndarray, volume: Volume) -> tuple[np.ndarray, np.ndarray]:
        nx, ny, nz = volume.shape_xyz
        ix, valid_x = _indices(xy[:, 0], volume.origin[0], volume.spacing[0], nx)
        iy, valid_y = _indices(xy[:, 1], volume.origin[1], volume.spacing[1], ny)
        iz, valid_z = _indices(z, volume.origin[2], volume.spacing[2], nz)
        return volume.labels[iz[:, None], iy[None, :], ix[None, :]], (valid_x & valid_y)[None, :] & valid_z[:, None]

    def _training_footprint(self, mask: np.ndarray) -> np.ndarray:
        prediction = self.prediction
        nx, ny, _ = prediction.shape_xyz
        subdivisions = max(1, int(np.ceil(4 * self.project.pixel_nm[0] / min(prediction.spacing[:2]))))
        source_cols = np.repeat(np.flatnonzero(np.any(mask != UNKNOWN, axis=0)), subdivisions)
        positions = source_cols - 0.5 + np.tile((np.arange(subdivisions) + 0.5) / subdivisions,
                                               len(source_cols) // subdivisions)
        sign = -1 if self.project.flip_x else 1
        s = (positions - self.project.tem_anchor_px[0]) * self.project.pixel_nm[0] * sign
        xy = np.asarray(self.project.cut_anchor_nm) + s[:, None] * self.project.cut_direction
        local = (xy - prediction.origin[:2]) % (prediction.spacing[:2] * (nx, ny))
        indices = np.floor(local / prediction.spacing[:2]).astype(np.intp)
        footprint = np.zeros((ny, nx), dtype=bool)
        footprint[indices[:, 1].clip(0, ny - 1), indices[:, 0].clip(0, nx - 1)] = True
        return footprint

    def planes(self, mask: np.ndarray, offsets: list[float] | None, directory: Path) -> dict:
        prediction = self.prediction
        lower = prediction.origin[:2]
        period = prediction.upper[:2] - lower
        anchor = np.asarray(self.project.cut_anchor_nm)
        tangent = np.asarray(self.project.cut_direction)
        normal = np.array([-tangent[1], tangent[0]])
        chord = _cut_interval(anchor - lower, tangent, period)
        if offsets is None:
            offsets = (chord[0] + (chord[1] - chord[0]) * np.array([0.5, 0.75])).tolist()
        if not offsets or not all(np.isfinite(offsets)):
            raise ValueError("Held-out offsets must contain finite numbers.")
        footprint = self._training_footprint(mask)
        sign = -1 if self.project.flip_x else 1
        training_extent = np.sort((np.array([-0.5, mask.shape[1] - 0.5])
                                   - self.project.tem_anchor_px[0]) * self.project.pixel_nm[0] * sign)
        measured = self._section("measured_cut", anchor, tangent, tuple(training_extent), None, directory)
        held_out = []
        for index, offset in enumerate(offsets, 1):
            orthogonal_anchor = lower + (anchor - lower + tangent * offset) % period
            interval = _cut_interval(orthogonal_anchor - lower, normal, period)
            details = self._section(f"held_out_{index:02d}", orthogonal_anchor, normal, interval,
                                    footprint, directory)
            details["offset_from_tem_anchor_nm"] = float(offset)
            held_out.append(details)
        return {"measured_cut": measured, "observed_input_mask_resection": self._observed_input(mask),
                "held_out_orthogonal_cuts": held_out}

    def _observed_input(self, mask: np.ndarray) -> dict:
        """Compare the frozen reconstruction directly with original TEM mask pixels."""
        prediction = self.prediction
        sign = -1 if self.project.flip_x else 1
        s = (np.arange(mask.shape[1]) - self.project.tem_anchor_px[0]) * self.project.pixel_nm[0] * sign
        z = (self.project.tem_anchor_px[1] - np.arange(mask.shape[0])) * self.project.pixel_nm[1]
        xy = np.asarray(self.project.cut_anchor_nm) + s[:, None] * self.project.cut_direction
        lower = prediction.origin[:2]
        xy = lower + (xy - lower) % (prediction.upper[:2] - lower)
        predicted, covered = self._plane(xy, z, prediction)
        if set(map(int, np.unique(mask))) - self.materials.keys() - {UNKNOWN}:
            raise ValueError("The input TEM mask uses undeclared material IDs.")
        valid = covered & (mask != UNKNOWN) & (predicted != UNKNOWN)
        matrix = _confusion(mask[valid], predicted[valid], self.lut, len(self.ids))
        result = _statistics(matrix, self.ids, self.names)
        result["labeled_input_pixels"] = int(np.count_nonzero(mask != UNKNOWN))
        result["input_pixel_coverage"] = (result["samples"] / result["labeled_input_pixels"]
                                          if result["labeled_input_pixels"] else None)
        return result

    def _section(self, name: str, anchor: np.ndarray, direction: np.ndarray,
                 domain: tuple[float, float], training: np.ndarray | None, directory: Path) -> dict:
        prediction, truth = self.prediction, self.truth
        lower = prediction.origin[:2]
        period = prediction.upper[:2] - lower
        s = _centers(*domain, min(truth.spacing[:2]))
        vertical = (max(prediction.origin[2], truth.origin[2] - self.shift[2]),
                    min(prediction.upper[2], truth.upper[2] - self.shift[2]))
        z = _centers(*vertical, truth.spacing[2])
        xy = lower + (anchor - lower + s[:, None] * direction) % period
        predicted, valid = self._plane(xy, z, prediction)
        expected, valid_truth = self._plane(xy @ self.rotation + self.shift[:2], z + self.shift[2], truth)
        common = valid & valid_truth & (predicted != UNKNOWN) & (expected != UNKNOWN)
        if training is not None:
            ix, _ = _indices(xy[:, 0], lower[0], prediction.spacing[0], prediction.shape_xyz[0])
            iy, _ = _indices(xy[:, 1], lower[1], prediction.spacing[1], prediction.shape_xyz[1])
            excluded = training[iy, ix]
        else:
            excluded = np.zeros(len(s), dtype=bool)
        matrix = self._matrix(expected, predicted, common & ~excluded[None, :])
        result = _statistics(matrix, self.ids, self.names)
        result.update({"anchor_nm": anchor.tolist(), "direction": direction.tolist(),
                       "s_bounds_nm": list(map(float, domain)), "z_bounds_nm": list(map(float, vertical)),
                       "columns": len(s), "columns_overlapping_training_trace": int(np.count_nonzero(excluded)),
                       "png": name + ".png"})
        self._plot(directory / result["png"], expected, predicted, common, excluded, (*domain, *vertical))
        return result

    def _plot(self, path: Path, truth: np.ndarray, prediction: np.ndarray,
              common: np.ndarray, excluded: np.ndarray, extent: tuple[float, ...]) -> None:
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.patches import Patch

        colors = np.full((UNKNOWN + 1, 3), 170, dtype=np.uint8)
        for material in self.materials.values():
            colors[material.id] = material.color
        truth = self.truth_codes[truth]
        difference = np.full((*truth.shape, 3), 185, dtype=np.uint8)
        included = common & ~excluded[None, :]
        difference[included & (truth == prediction)] = (246, 246, 246)
        difference[included & (truth != prediction)] = (210, 43, 52)
        figure = Figure(figsize=(12, 4.5), layout="constrained")
        FigureCanvasAgg(figure)
        axes = figure.subplots(1, 3, sharex=True, sharey=True)
        codes = ["Truth", "Reconstruction", "Agreement"]
        for axis, image, label in zip(axes, (colors[truth], colors[prediction], difference), codes):
            axis.imshow(image, origin="lower", extent=extent, interpolation="nearest", aspect="equal")
            axis.set_title(label)
            axis.set_xlabel("Distance along cut (nm)")
        axes[0].set_ylabel("Z (nm)")
        present = np.union1d(truth[common], prediction[common])
        handles = [Patch(color=colors[identity] / 255, label=self.names[int(identity)]) for identity in present]
        handles.extend([Patch(color="white", ec="0.7", label="Match"),
                        Patch(color=np.array([210, 43, 52]) / 255, label="Mismatch")])
        if np.any(~included):
            handles.append(Patch(color="0.73", label="Excluded from score"))
        figure.legend(handles=handles, loc="outside lower center", ncol=min(4, len(handles)), frameon=False)
        figure.savefig(path, dpi=150)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def evaluate(project_path: Path, reconstruction_path: Path, truth_path: Path, output: Path,
             *, shift_nm=(0.0, 0.0, 0.0), angle_deg=0.0, registration="declared_common_frame",
             truth_material_map: dict[int, int] | None = None,
             held_out_offsets_nm: list[float] | None = None) -> dict:
    """Evaluate supplied registration and geometry; use the truth only for scoring."""
    project_path, reconstruction_path, truth_path, output = map(
        Path, (project_path, reconstruction_path, truth_path, output),
    )
    if reconstruction_path.resolve() == truth_path.resolve():
        raise ValueError("Select separate reconstruction and independent truth files.")
    project = load_project(project_path)
    prediction, truth = _volume(reconstruction_path), _volume(truth_path)
    comparison = _Comparison(project, prediction, truth, shift_nm, angle_deg, truth_material_map)
    report = {
        "registration": {"method": registration, "reconstruction_local_to_truth_translation_nm": list(shift_nm),
                         "reconstruction_local_to_truth_ccw_yaw_deg": angle_deg},
        "sampling": "nearest containing reconstruction voxel at each truth voxel center in the common physical extent",
        "truth_material_map": truth_material_map or {},
        "inputs": {key: {"path": str(path), "sha256": _digest(path)} for key, path in {
            "project": project_path, "gds": project.gds_path, "input_tem_mask": project.mask_path,
            "reconstruction": reconstruction_path, "truth": truth_path,
        }.items()},
        "volume": comparison.volume_scores(),
    }
    output.mkdir(parents=True, exist_ok=True)
    report.update(comparison.planes(load_mask(project.mask_path), held_out_offsets_nm, output))
    write_json(output / "scores.json", report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--reconstruction", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shift-nm", type=float, nargs=3, default=(0.0, 0.0, 0.0), metavar=("X", "Y", "Z"))
    parser.add_argument("--angle-deg", type=float, default=0)
    parser.add_argument("--registration", choices=("declared_common_frame", "supplied_estimate"),
                        default="declared_common_frame")
    parser.add_argument("--truth-material-map", type=Path)
    parser.add_argument("--held-out-offsets-nm", type=float, nargs="+")
    args = parser.parse_args()
    material_map = None
    if args.truth_material_map:
        material_map = {int(key): int(value) for key, value in read_json(args.truth_material_map).items()}
    report = evaluate(args.project, args.reconstruction, args.truth, args.output, shift_nm=args.shift_nm,
                      angle_deg=args.angle_deg, registration=args.registration, truth_material_map=material_map,
                      held_out_offsets_nm=args.held_out_offsets_nm)
    print(f"Compared {report['volume']['samples']:,} voxel samples. Scores: {args.output / 'scores.json'}")


if __name__ == "__main__":
    main()
