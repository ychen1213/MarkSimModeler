from __future__ import annotations

import csv
import hashlib
import itertools
import json
import math
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from .bf_metrics import SegmentDimensions, observed_film_thickness, phase_comparison, single_segment
from .geometry import Reconstruction
from .project import Grid, Project, UNKNOWN, load_mask, read_json, write_json


BF_PARAMETERS = {"bf_segment_period_nm", "bf_segment_width_nm", "bf_rib_width_bias_nm"}
PARAMETERS = {"period_x_nm", "period_y_nm", "cd_x_nm", "cd_y_nm", "depth_nm",
              "left_angle_deg", "right_angle_deg", *BF_PARAMETERS}
FORMATS = ("npz", "vtp", "lsf")


def _axis(low: float, high: float, step: float) -> tuple[np.ndarray, float]:
    count = max(1, math.ceil((high - low) / step - 1e-10))
    spacing = (high - low) / count
    return low + (np.arange(count) + 0.5) * spacing, spacing


def surface_spacing(project: Project, extent_nm, voxel_spacing_nm, films_nm=None, segment_nm=None):
    """Keep axial sampling at the TEM scale, independently of voxel export."""
    if project.surface_spacing_nm is not None:
        return project.surface_spacing_nm
    px, pz = project.pixel_nm
    step = np.minimum(voxel_spacing_nm, (2 * px, 2 * px, pz))
    target = 3_000_000
    if project.structure_type == "segmented_bf":
        along = "xy".index(project.bf_stripe_axis)
        if films_nm:
            step[2] = min(step[2], min(films_nm.values()) / 2)
        if segment_nm:
            step[along] = min(step[along], segment_nm / 5)
    count = np.prod(np.asarray(extent_nm) / step)
    if count > target:
        if project.structure_type == "segmented_bf":
            # Preserve the short segment direction and thin blanket films first.
            transverse_factor = min(2, count / target)
            step[1 - along] *= transverse_factor
            count /= transverse_factor
        step[:2] *= np.sqrt(max(count / target, 1))
    return tuple(map(float, step))


def _film_id(key: str) -> int | None:
    parts = key.split(".")
    if len(parts) == 3 and parts[0] == "film" and parts[1].isdigit() and parts[2] == "nm":
        return int(parts[1])
    return None


def _intervals(columns: np.ndarray, z: np.ndarray, step: float, material: int):
    matches = columns == material
    present = matches.any(axis=0)
    first = matches.argmax(axis=0)
    last = len(z) - 1 - matches[::-1].argmax(axis=0)
    if np.any(present & (matches.sum(axis=0) != last - first + 1)):
        raise ValueError(f"膜层 {material} 在部分 Z 柱中有多个区段，请将各膜层独立编号。")
    return z[first] - step / 2, z[last] + step / 2, present


class _Variant:
    def __init__(self, project: Project, reconstruction: Reconstruction, values: dict):
        self.project = project
        self.model = reconstruction
        self.smooth = project.surface_mode == "continuous"
        self.continuous_labels = self.smooth or project.structure_type == "segmented_bf"
        self.score_material_ids = tuple(reconstruction.score_material_ids) if self.continuous_labels else ()
        self.values = {key: float(value) for key, value in values.items()}
        for key, value in self.values.items():
            if key not in PARAMETERS and _film_id(key) is None:
                raise ValueError(f"未知扫描参数 {key}。")
            if not math.isfinite(value):
                raise ValueError(f"扫描参数 {key} 需要有限数值。")

        self.period = np.array([self.values.get("period_x_nm", project.period_nm[0]),
                                self.values.get("period_y_nm", project.period_nm[1])])
        self.bf_along = "xy".index(project.bf_stripe_axis)
        self.bf_data = reconstruction.diagnostics.get("segmented_bf", {})
        source_along = project.period_nm[self.bf_along]
        self.bf_segment = single_segment(self.bf_data.get("phases", []), source_along)
        self.segment_dimensions = self._segment_dimensions()
        if np.min(self.period) <= 0:
            raise ValueError("周期必须为正数。")
        self.scale = self.period / project.period_nm
        self.cd_bias = np.array([self.values.get("cd_x_nm", 0), self.values.get("cd_y_nm", 0)])
        if "bf_rib_width_bias_nm" in self.values:
            silicon_sign = 1 if project.bf_mask_polarity == "silicon" else -1
            self.cd_bias[1 - self.bf_along] += silicon_sign * self.values["bf_rib_width_bias_nm"]
        angles = np.array([self.values.get("left_angle_deg", 0), self.values.get("right_angle_deg", 0)])
        if np.any(np.abs(angles) >= 89):
            raise ValueError("侧壁角变化量需要小于 89°。")
        self.slope_delta = np.tan(np.deg2rad(angles))
        self.angle_active = bool(np.any(angles))
        self.lateral = bool(np.any(self.cd_bias) or self.angle_active)
        self.base_bottom, self.base_top = reconstruction.z_bounds_nm
        self.depth_ratio = 1.0
        self.depth_shift = 0.0
        self.mark = project.depth_band_nm
        if self.mark is None and project.structure_type == "segmented_bf" and self.bf_data.get("status") == "ready":
            depth = self.bf_data.get("depth_band_nm")
            if depth:
                self.mark = tuple(depth)
        if "depth_nm" in self.values or self.angle_active:
            if self.mark is None:
                raise ValueError("请在工程中设置标记底面和顶面，再扫描深度或侧壁角。")
            bottom, top = self.mark
            if not self.base_bottom <= bottom < top <= self.base_top:
                raise ValueError("标记深度区间应位于 TEM 的有效高度内。")
            depth = self.values.get("depth_nm", top - bottom)
            if depth <= 0:
                raise ValueError("刻蚀深度必须为正数。")
            self.depth_ratio = depth / (top - bottom)
            self.depth_shift = depth - (top - bottom)

        self.low = self.base_bottom - self.depth_shift
        self.high = self.base_top
        probe_step = min(project.pixel_nm[1] / 2, project.spacing_nm[2] / 2)
        self.probe, self.probe_step = _axis(self.low, self.high, probe_step)
        ref = project.film_reference_nm or project.cut_anchor_nm
        self.reference = np.mod(np.asarray(ref) * self.scale, self.period)
        if self.segment_dimensions is not None:
            self.reference[self.bf_along] = self.segment_dimensions.to_variant(ref[self.bf_along]) % self.period[self.bf_along]
        self.films: dict[int, float] = {}
        film_targets = {_film_id(key): value for key, value in self.values.items() if _film_id(key) is not None}
        if film_targets:
            available = {m.id for m in project.materials if m.id != 0}
            column = self._geometry(self.reference[0], self.reference[1], self.probe)
            for material, target in film_targets.items():
                if material not in available or target <= 0:
                    raise ValueError(f"膜层 {material} 需要有效的固体 ID 和正厚度。")
                low, high, present = _intervals(column, self.probe, self.probe_step, material)
                if not present:
                    raise ValueError(f"膜层 {material} 未穿过膜厚参考点，请改选参考点。")
                if self.continuous_labels:
                    low, high = self._refine_film_edges(self.reference[0], self.reference[1], material, low, high)
                delta = float(target - (high - low))
                if abs(delta) > self.probe_step * 1e-6:
                    self.films[material] = delta

    def _segment_dimensions(self):
        selected = BF_PARAMETERS.intersection(self.values)
        if selected and (self.project.structure_type != "segmented_bf" or self.bf_data.get("status") != "ready"):
            raise ValueError("BF 尺寸扫描需要分段 BF 模式和一张穿过硅条纹及 SOD 沟槽的参考截面。")
        if not selected.intersection({"bf_segment_period_nm", "bf_segment_width_nm"}):
            return None
        if self.bf_segment is None:
            raise ValueError("单独扫描分段节距或宽度时，沿线单胞须包含一条连续横桥或切槽。")
        along = self.bf_along
        axis = "xy"[along]
        if (f"period_{axis}_nm" in self.values and "bf_segment_period_nm" in self.values) or f"cd_{axis}_nm" in self.values:
            raise ValueError("分段尺寸和沿线版图尺寸使用同一方向，请保留一套扫描参数。")
        start, stop, _ = self.bf_segment
        source_width = stop - start
        source_period = self.project.period_nm[along]
        period = self.values.get("bf_segment_period_nm", self.period[along])
        width = self.values.get("bf_segment_width_nm", source_width)
        if not 0 < width < period:
            raise ValueError("分段宽度须大于零，且小于沿条纹方向的周期。")
        self.period[along] = period
        return SegmentDimensions(source_period, source_width, (start + stop) / 2, period, width)

    def _coordinates(self, x, y, z):
        base_x = x / self.scale[0]
        base_y = y / self.scale[1]
        if self.segment_dimensions is not None:
            if self.bf_along == 0:
                base_x = self.segment_dimensions.to_source(x)
            else:
                base_y = self.segment_dimensions.to_source(y)
        base_z = z
        if self.depth_shift:
            bottom, top = self.mark
            new_bottom = bottom - self.depth_shift
            base_z = np.where(z < new_bottom, z + self.depth_shift,
                              np.where(z < top, top + (z - top) / self.depth_ratio, z))

        if self.lateral:
            distance, nx, ny = self.model.boundary_at(base_x, base_y)
            nx, ny = nx / self.scale[0], ny / self.scale[1]
            norm = np.maximum(np.hypot(nx, ny), 1e-12)
            nx, ny = nx / norm, ny / norm
            distance = distance / norm
            shift = (self.cd_bias[0] * nx ** 2 + self.cd_bias[1] * ny ** 2) / 2
            if self.angle_active:
                bottom, top = self.mark
                cross = nx * self.project.cut_direction[0] + ny * self.project.cut_direction[1]
                left_weight = (1 - np.clip(cross, -1, 1)) / 2
                slope = self.slope_delta[0] * left_weight + self.slope_delta[1] * (1 - left_weight)
                new_depth = (top - bottom) * self.depth_ratio
                below = np.clip(top - z, 0, new_depth)
                # Ease the displacement to zero below the mark into the substrate.
                tail = np.clip(1 - (top - new_depth - z) / max(new_depth / 2, 1e-6), 0, 1)
                shift = shift + below * slope * tail

            reach = min(self.period) / 2
            fraction = np.clip((np.abs(distance) - reach / 3) / (2 * reach / 3), 0, 1)
            weight = 1 - fraction ** 2 * (3 - 2 * fraction)
            base_x = base_x - nx * weight * shift / self.scale[0]
            base_y = base_y - ny * weight * shift / self.scale[1]

        return base_x, base_y, base_z

    def _geometry(self, x, y, z):
        coordinates = self._coordinates(x, y, z)
        if self.continuous_labels:
            ids, scores = self.model.continuous_scores_at(*coordinates)
            return np.asarray(ids, dtype=np.uint16)[scores.argmax(axis=0)]
        return self.model.labels_at(*coordinates)

    def scores_at(self, x, y, z):
        query = self._film_query(x, y, z) if self.films else np.asarray(z)
        coordinates = self._coordinates(x, y, np.clip(query, self.low, self.high))
        _, scores = self.model.continuous_scores_at(*coordinates)
        outside = np.broadcast_to((query < self.low) | (query > self.high), scores.shape[1:])
        if np.any(outside):
            scores[:, outside] = -1
            scores[self.score_material_ids.index(0), outside] = 1
        return scores

    def raster(self) -> Grid:
        high = self.high + sum(max(0.0, delta) for delta in self.films.values())
        x, dx = _axis(0, self.period[0], self.project.spacing_nm[0])
        y, dy = _axis(0, self.period[1], self.project.spacing_nm[1])
        z, dz = _axis(self.low, high, self.project.spacing_nm[2])
        labels = np.empty((len(z), len(y), len(x)), dtype=np.uint16)
        if self.films:
            rows = max(1, 300_000 // (len(x) * max(len(z), len(self.probe))))
            for start in range(0, len(y), rows):
                stop = min(start + rows, len(y))
                gx = x[None, None, :]
                gy = y[None, start:stop, None]
                query = self._film_query(gx, gy, z[:, None, None])
                labels[:, start:stop, :] = np.where(query >= self.high, 0,
                                                     self._geometry(gx, gy, np.minimum(query, self.high - 1e-9)))
        else:
            slab = max(1, 300_000 // (len(y) * len(x)))
            for start in range(0, len(z), slab):
                stop = min(start + slab, len(z))
                labels[start:stop] = self._geometry(x[None, None, :], y[None, :, None], z[start:stop, None, None])

        mask = self.model.mask
        source_ids = set(map(int, np.unique(mask))) - {UNKNOWN}
        found = set(map(int, np.unique(labels)))
        if UNKNOWN in found:
            raise ValueError("结果中存在未分配材料，请补画 TEM 分区。")
        lost = sorted(source_ids - found - {0})
        lost_requested = (set(lost) & {_film_id(key) for key in self.values})
        if lost_requested:
            raise ValueError(f"膜层 {sorted(lost_requested)} 在当前体素分辨率下消失。")
        diagnostics = dict(self.model.diagnostics)
        diagnostics.update({"variant": self.values, "period_nm": self.period.tolist(),
                            "tem_shape_px": list(mask.shape),
                            "missing_observed_ids": lost})
        if self.mark is not None:
            diagnostics["mark_depth_nm"] = (self.mark[1] - self.mark[0]) * self.depth_ratio
        films_nm, segment_nm = {}, None
        if self.project.structure_type == "segmented_bf":
            phases = phase_comparison(self.project, diagnostics, self.segment_dimensions)
            if phases:
                diagnostics["bf_phase_comparison"] = phases
                segment_nm = phases[1]["width_nm"]
            if self.bf_segment is not None:
                start, stop, kind = self.bf_segment
                segment_nm = (self.segment_dimensions.width if self.segment_dimensions else
                              (stop - start) * self.scale[self.bf_along])
                diagnostics["bf_segment_dimensions"] = {"kind": kind, "period_nm": float(self.period[self.bf_along]),
                                                        "width_nm": segment_nm}
            bf_status = diagnostics.get("segmented_bf", {})
            base = {bf_status.get("si_id"), bf_status.get("fill_id")}
            films_nm = observed_film_thickness(mask, self.project.pixel_nm[1], source_ids - base)
            diagnostics["bf_tem_band_thickness_nm"] = {str(material): thickness for material, thickness in films_nm.items()}
            films_nm = {key: self.values.get(f"film.{key}.nm", value) for key, value in films_nm.items()}
        spacing = (surface_spacing(self.project, (*self.period, high - self.low), (dx, dy, dz), films_nm, segment_nm)
                   if self.smooth else None)
        grid = Grid(labels, (0.0, 0.0, self.low), (dx, dy, dz), diagnostics,
                    self.scores_at if self.smooth else None, self.score_material_ids, spacing)
        diagnostics.update(surface_model=self.project.surface_mode, surface_spacing_target_nm=spacing)
        diagnostics["reference_dimensions_nm"] = self._measure(grid)
        for key in self.values:
            material = _film_id(key)
            if material is not None:
                thickness = diagnostics["reference_dimensions_nm"].get(f"film.{material}.nm", 0)
                if thickness == 0 or (material in self.films and abs(thickness - self.values[key]) > dz + self.probe_step):
                    raise ValueError(f"膜层 {material} 在输出参考柱的厚度超差，请缩小 Z 步长。")
        return grid

    def _film_query(self, x, y, z):
        horizontal_x, horizontal_y = np.broadcast_arrays(x, y)
        if not hasattr(self, "_film_cache") or not (
            np.array_equal(self._film_cache[0], horizontal_x) and np.array_equal(self._film_cache[1], horizontal_y)
        ):
            changes = self._film_intervals(horizontal_x, horizontal_y)
            self._film_cache = horizontal_x.copy(), horizontal_y.copy(), changes
        else:
            changes = self._film_cache[2]
        bounds, widths, deltas = changes
        # Ordered interfaces are shared by all materials. Recover original Z at each new Z.
        order = np.argsort(bounds, axis=0)
        expanded_deltas = deltas.reshape((-1,) + (1,) * horizontal_x.ndim)
        query = np.broadcast_to(z, np.broadcast_shapes(np.shape(z), horizontal_x.shape)).copy()
        for indices in order[::-1]:
            low = np.take_along_axis(bounds, indices[None, ...], axis=0)[0]
            width = np.take_along_axis(widths, indices[None, ...], axis=0)[0]
            earlier = np.sum((bounds < low[None, ...]) * expanded_deltas, axis=0)
            new_low = low + earlier
            delta = np.where(np.isfinite(low), deltas[indices], 0)
            fraction = np.clip((query - new_low) / np.maximum(width + delta, 1e-12), 0, 1)
            query -= delta * fraction
        return query

    def _film_intervals(self, x, y):
        probe = self.probe.reshape((-1,) + (1,) * x.ndim)
        columns = np.empty((len(probe), *x.shape), dtype=np.uint16)
        slab = max(1, 300_000 // x.size)
        for start in range(0, len(probe), slab):
            end = min(start + slab, len(probe))
            columns[start:end] = self._geometry(x[None, ...], y[None, ...], probe[start:end])
        changes = []
        for material, delta in self.films.items():
            low, high, present = _intervals(columns, self.probe, self.probe_step, material)
            if self.continuous_labels:
                low, high = self._refine_film_edges(x, y, material, low, high)
            width = high - low
            if np.any(present & (width + delta <= 0)):
                raise ValueError(f"膜层 {material} 在变体中出现零厚度或界面倒置。")
            changes.append((np.where(present, low, np.inf), width, delta))

        bounds = np.stack([change[0] for change in changes])
        widths = np.stack([change[1] for change in changes])
        deltas = np.array([change[2] for change in changes])
        return bounds, widths, deltas

    def _refine_film_edges(self, x, y, material, low, high):
        # Locate the continuous crossing within the probe interval before warping a film.
        index = self.score_material_ids.index(material)
        other = np.arange(len(self.score_material_ids)) != index
        half = self.probe_step / 2

        def margin(z):
            _, scores = self.model.continuous_scores_at(*self._coordinates(x, y, z))
            return scores[index] - np.max(scores[other], axis=0)

        def crossing(estimate):
            a, b = np.maximum(estimate - half, self.low), np.minimum(estimate + half, self.high)
            fa, fb = margin(a), margin(b)
            difference = fb - fa
            valid = ((fa * fb <= 0) & (np.abs(difference) > 1e-12)
                     & (estimate > self.low + 1e-9) & (estimate < self.high - 1e-9))
            return np.where(valid, a - fa * (b - a) / np.where(valid, difference, 1), estimate)

        return crossing(low), crossing(high)

    def _measure(self, grid: Grid) -> dict:
        dx, dy, dz = grid.spacing_nm
        ix, iy = np.minimum((self.reference / [dx, dy]).astype(int), np.array(grid.labels.shape[:0:-1]) - 1)
        column = grid.labels[:, iy, ix]
        heights = {f"film.{material}.nm": float(np.count_nonzero(column == material) * dz)
                   for material in (_film_id(key) for key in self.values) if material is not None}
        if self.mark is None:
            return heights
        bottom, top = self.mark
        z = top - (top - bottom) * self.depth_ratio / 2
        # Account for changed overlying/buried film positions in a measured line, where present.
        iz = int(np.clip((z - grid.origin_nm[2]) / dz, 0, len(column) - 1))
        plane = grid.labels[iz]
        material = int(plane[iy, ix])
        return {**heights, "reference_material_id": material, "reference_z_nm": grid.origin_nm[2] + (iz + .5) * dz,
                "reference_cd_x_nm": _run_length(plane[iy, :], ix) * dx,
                "reference_cd_y_nm": _run_length(plane[:, ix], iy) * dy}


def _run_length(values: np.ndarray, start: int) -> int:
    matching = np.roll(values, -start) == values[start]
    if matching.all():
        return len(values)
    return int(np.argmin(matching) + np.argmin(np.r_[True, matching[:0:-1]]) - 1)


def build(project: Project, variant: dict | None = None, *, model: Reconstruction | None = None) -> Grid:
    return _Variant(project, model or Reconstruction(project), variant or {}).raster()


def section(grid: Grid, project: Project, direction: str = "measured", offset_nm: float = 0,
            *, span_nm: tuple[float, float] | None = None, continuous: bool = False):
    """Sample a calibrated cut of the voxel output or of its continuous field."""
    nz, ny, nx = grid.labels.shape
    dx, dy, dz = grid.spacing_nm
    period = np.array([nx * dx, ny * dy])
    scale = period / project.period_nm
    anchor = np.asarray(project.cut_anchor_nm) * scale
    tangent = np.asarray(project.cut_direction) * scale
    tangent /= np.linalg.norm(tangent)
    normal = np.array([-tangent[1], tangent[0]])
    if direction == "measured":
        anchor += normal * offset_nm
        shape = grid.metadata.get("tem_shape_px") or load_mask(project.mask_path).shape
        t0 = (-0.5 - project.tem_anchor_px[0]) * project.pixel_nm[0]
        t1 = (shape[1] - 0.5 - project.tem_anchor_px[0]) * project.pixel_nm[0]
        if project.flip_x:
            t0, t1 = -t1, -t0
    elif direction == "orthogonal":
        anchor = np.mod(anchor + tangent * offset_nm, period)
        tangent = normal
        corners = np.array([[0, 0], [period[0], 0], [0, period[1]], period])
        projections = (corners - anchor) @ tangent
        t0, t1 = float(min(projections)), float(max(projections))
    else:
        raise ValueError("截面方向应为 measured 或 orthogonal。")
    if span_nm is not None:
        t0, t1 = span_nm
        if not (math.isfinite(t0) and math.isfinite(t1) and t0 < t1):
            raise ValueError("截面范围需要两个递增的有限坐标。")
    return _sample_cut(grid, project, anchor, tangent, (t0, t1), continuous)


def bf_section(grid: Grid, project: Project, phase_nm: float, *, continuous: bool = True):
    """Sample the across-stripe plane at an along-stripe coordinate in the output cell."""
    along = "xy".index(project.bf_stripe_axis)
    across = 1 - along
    period = np.asarray(grid.labels.shape[:0:-1]) * grid.spacing_nm[:2]
    anchor = np.zeros(2)
    tangent = np.zeros(2)
    anchor[along] = float(phase_nm) % period[along]
    tangent[across] = 1
    return _sample_cut(grid, project, anchor, tangent, (0, period[across]), continuous)


def _sample_cut(grid, project, anchor, tangent, span_nm, continuous):
    nz, ny, nx = grid.labels.shape
    dx, dy, dz = grid.spacing_nm
    period = np.array([nx * dx, ny * dy])
    t0, t1 = span_nm
    high_resolution = continuous and grid.score_sampler is not None
    ds = min(dx, dy, project.pixel_nm[0])
    if high_resolution:
        # Evaluate between annotation and export grid samples for a faithful screen preview.
        low_z, high_z = grid.origin_nm[2], grid.origin_nm[2] + nz * dz
        ds /= 2
        step_z = min(dz, project.pixel_nm[1]) / 2
        scale_render = max(1, math.sqrt((t1 - t0) * (high_z - low_z) / (ds * step_z * 900_000)))
        s, _ = _axis(t0, t1, ds * scale_render)
        z, _ = _axis(low_z, high_z, step_z * scale_render)
        xy = anchor + s[:, None] * tangent
        labels = np.empty((len(z), len(s)), dtype=np.uint16)
        slab = max(1, 250_000 // len(s))
        for start in range(0, len(z), slab):
            stop = min(start + slab, len(z))
            labels[start:stop] = grid.sample(xy[None, :, 0], xy[None, :, 1], z[start:stop, None])
        return s, z, labels
    s, _ = _axis(t0, t1, ds)
    z = grid.origin_nm[2] + (np.arange(nz) + 0.5) * dz
    xy = np.mod(anchor + s[:, None] * tangent, period)
    ix = (xy[:, 0] / dx).astype(int).clip(0, nx - 1)
    iy = (xy[:, 1] / dy).astype(int).clip(0, ny - 1)
    return s, z, grid.labels[:, iy, ix]


def scan_cases(scan: dict) -> list[dict]:
    options = scan.get("values", {})
    if not isinstance(options, dict):
        raise ValueError("扫描 values 必须为对象。")
    names, series = [], []
    for key, values in options.items():
        if key not in PARAMETERS and _film_id(key) is None:
            raise ValueError(f"未知扫描参数 {key}。")
        if isinstance(values, dict):
            start, stop, count = values["start"], values["stop"], values["count"]
            if isinstance(count, bool) or not isinstance(count, int) or count < 1:
                raise ValueError(f"{key} 的点数需要为正整数。")
            values = np.linspace(start, stop, count).tolist()
        if not isinstance(values, (list, tuple)) or not values:
            raise ValueError(f"{key} 需要非空的数值列表或起止范围。")
        numbers = [float(value) for value in values]
        if not all(math.isfinite(value) for value in numbers):
            raise ValueError(f"{key} 包含无效数值。")
        names.append(key)
        series.append(list(dict.fromkeys(numbers)))
    return [dict(zip(names, combination, strict=True)) for combination in itertools.product(*series)]


def _fingerprint(project: Project) -> str:
    details = asdict(project)
    for key in ("gds_path", "mask_path"):
        with details[key].open("rb") as stream:
            details[key] = hashlib.file_digest(stream, "sha256").hexdigest()
    details.pop("image_path")
    encoded = json.dumps(details, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def sweep(project: Project, scan: dict, output: Path, progress=None, cancel=None) -> list[dict]:
    from .export import export

    cases = scan_cases(scan)
    formats = tuple(scan.get("formats", FORMATS))
    if not formats or set(formats) - set(FORMATS):
        raise ValueError("输出格式应从 npz、vtp、lsf 中选择。")
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    model = Reconstruction(project)
    fingerprint = _fingerprint(project)
    rows = []
    for index, values in enumerate(cases, start=1):
        name = f"case_{index:04d}"
        target = output / name
        identity = {"base_sha256": fingerprint, "parameters": values, "formats": list(formats)}
        row = {"case": name, "parameters": values, "base_sha256": fingerprint}
        if cancel is not None and (cancel() if callable(cancel) else cancel.is_set()):
            row["status"] = "cancelled"
        else:
            try:
                if target.exists():
                    previous = read_json(target / "case.json")
                    if previous["identity"] != identity:
                        raise ValueError("同名目录对应其他参数，请另选扫描输出目录。")
                    dimensions = previous["dimensions"]
                    diagnostic = previous.get("lumerical_import_diagnostic")
                else:
                    grid = build(project, values, model=model)
                    dimensions = {"period_nm": grid.metadata["period_nm"],
                                  "depth_nm": grid.metadata.get("mark_depth_nm"),
                                  **grid.metadata["reference_dimensions_nm"]}
                    if "bf_segment_dimensions" in grid.metadata:
                        dimensions["bf_segment"] = grid.metadata["bf_segment_dimensions"]
                    with TemporaryDirectory(prefix=".case-", dir=output) as temporary:
                        staging = Path(temporary) / name
                        files = export(grid, project, staging, formats=formats)
                        diagnostic = read_json(staging / files["metadata"]).get("lumerical_import_diagnostic")
                        write_json(staging / "case.json", {"identity": identity, "dimensions": dimensions,
                                                           "lumerical_import_diagnostic": diagnostic})
                        staging.rename(target)
                row.update(status="ok", dimensions=dimensions, path=name)
                if diagnostic:
                    row.update(status="warning", error=diagnostic)
            except (OSError, ValueError, KeyError, RuntimeError) as error:
                row.update(status="failed", error=str(error))
        rows.append(row)
        if progress is not None:
            progress(index, len(cases), row)
    write_json(output / "manifest.json", {"cases": rows})
    parameter_keys = list(dict.fromkeys(key for row in rows for key in row["parameters"]))
    with (output / "manifest.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, ["case", "status", "path", *parameter_keys, "dimensions", "error", "base_sha256"])
        writer.writeheader()
        for row in rows:
            flattened = {**row}
            flattened.update(flattened.pop("parameters"))
            flattened["dimensions"] = json.dumps(row.get("dimensions", {}), ensure_ascii=False)
            writer.writerow(flattened)
    return rows
