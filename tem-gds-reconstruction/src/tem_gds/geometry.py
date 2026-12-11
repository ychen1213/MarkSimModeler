"""Periodic GDS footprint transport constrained by a calibrated TEM section."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import gdstk
import numpy as np
from scipy.ndimage import distance_transform_edt, map_coordinates

from .bf_profile import SegmentedBF
from .profile import section_fields
from .project import Project, UNKNOWN, load_mask


def list_layout(path: str | Path) -> dict[str, list[tuple[int, int]]]:
    """List cell names and their flattened (layer, datatype) pairs."""
    library = gdstk.read_gds(str(path))
    return {
        cell.name: sorted({(polygon.layer, polygon.datatype) for polygon in cell.get_polygons()})
        for cell in library.cells
    }


def load_layout(path: str | Path, cell: str, layer: int, datatype: int) -> list[np.ndarray]:
    """Read one flattened layer of a GDS cell, in world nanometers."""
    library = gdstk.read_gds(str(path))
    cells = {item.name: item for item in library.cells}
    if cell not in cells:
        raise ValueError(f"GDS cell {cell!r} does not exist. Available cells: {', '.join(sorted(cells))}")
    scale = library.unit * 1e9
    polygons = cells[cell].get_polygons(layer=layer, datatype=datatype)
    if not polygons:
        raise ValueError(f"GDS cell {cell!r} has no geometry on layer {layer}/{datatype}.")
    return [np.asarray(polygon.points, dtype=float) * scale for polygon in polygons]


def _cross(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    return left[..., 0] * right[..., 1] - left[..., 1] * right[..., 0]


def _cut_interval(anchor: np.ndarray, direction: np.ndarray, period: np.ndarray) -> tuple[float, float]:
    moving = np.abs(direction) > 1e-12
    if np.any(anchor[~moving] < 0) or np.any(anchor[~moving] > period[~moving]):
        raise ValueError("The TEM cut does not cross the selected GDS unit cell.")
    bounds = np.array([-anchor[moving], period[moving] - anchor[moving]]) / direction[moving]
    start = float(np.max(np.min(bounds, axis=0)))
    end = float(np.min(np.max(bounds, axis=0)))
    if end <= start:
        raise ValueError("The TEM cut must intersect the selected unit cell over a finite length.")
    return start, end


def _cut_period(direction: np.ndarray, period: np.ndarray) -> float | None:
    if abs(direction[0]) < 1e-12:
        return float(period[1])
    if abs(direction[1]) < 1e-12:
        return float(period[0])
    slope = abs(direction[1] * period[0] / (direction[0] * period[1]))
    ratio = Fraction(slope).limit_denominator(16)
    if ratio.numerator <= 16 and np.isclose(slope, float(ratio), rtol=1e-9, atol=1e-12):
        return float(np.hypot(ratio.denominator * period[0], ratio.numerator * period[1]))
    return None


class Reconstruction:
    """Sample a material-labeled periodic unit cell in local nanometer coordinates.

    Samples near a GDS edge use a TEM profile at the same signed distance from
    its nominal crossing. The measured cut supplies a local material constraint
    wherever its calibrated pixels are valid. Reused profiles farther from the
    cut describe inferred geometry.
    """

    def __init__(self, project: Project):
        self.project = project
        self.period = np.asarray(project.period_nm, dtype=float)
        self.anchor = np.asarray(project.cut_anchor_nm, dtype=float)
        self.direction = np.asarray(project.cut_direction, dtype=float)
        self.direction = self.direction / np.linalg.norm(self.direction)
        self.cut_interval_nm = _cut_interval(self.anchor, self.direction, self.period)
        self.cut_period_nm = _cut_period(self.direction, self.period)
        self.pixel_x, self.pixel_z = map(float, project.pixel_nm)
        self.anchor_col, self.anchor_row = map(float, project.tem_anchor_px)
        self.image_direction = -1 if project.flip_x else 1
        self.mask = load_mask(project.mask_path)
        if self.mask.ndim != 2 or not np.any(self.mask != UNKNOWN):
            raise ValueError("The TEM mask must contain at least one labeled pixel.")
        self.height, self.width = self.mask.shape
        self.z_bounds_nm = ((self.anchor_row - self.height + 0.5) * self.pixel_z,
                            (self.anchor_row + 0.5) * self.pixel_z)
        self.image_interval_nm = tuple(sorted(
            (np.array([-0.5, self.width - 0.5]) - self.anchor_col)
            * self.pixel_x * self.image_direction
        ))
        self.profile_radius_nm = float(project.profile_radius_nm or 0.15 * min(self.period))
        self.tolerance = max(1e-7, 1e-10 * max(self.period))
        self._shifts = np.array([(i, j) for i in (0, -1, 1) for j in (0, -1, 1)]) * self.period
        self._observed_intervals = self._trace_intervals()
        self._trace = self._tile_segments(self._observed_intervals)

        known = self.mask != UNKNOWN
        self._section_confidence = known.astype(np.float32)
        if np.all(known):
            self._filled_mask = self.mask
        else:
            indices = distance_transform_edt(~known, sampling=(self.pixel_z, self.pixel_x),
                                             return_distances=False, return_indices=True)
            self._filled_mask = self.mask[tuple(indices)]
        self._material_ids = np.unique(self._filled_mask)
        undeclared = set(map(int, self._material_ids)) - {material.id for material in project.materials}
        if undeclared:
            raise ValueError(f"The TEM mask contains undeclared material IDs: {sorted(undeclared)}.")
        self._fields: dict[int, np.ndarray] = {}
        self._sampling_cache: tuple | None = None
        self._continuous_cache: tuple | None = None
        self._section_scores: np.ndarray | None = None
        self._score_ids = np.union1d(self._material_ids, np.array([0], dtype=np.uint16))
        self.score_material_ids = tuple(map(int, self._score_ids))
        self._build_footprint()
        self._build_profiles()
        self._profile_pairs = self._paired_profiles()
        self._blend_width_nm = float(min(self.profile_radius_nm / 2,
                                         max(1.5 * self.pixel_x, 0.035 * min(self.period))))
        self.diagnostics = self._make_diagnostics()
        self._bf = None
        if project.structure_type == "segmented_bf":
            segmented = SegmentedBF(self)
            self.diagnostics["segmented_bf"] = segmented.metadata
            if segmented.status != "unsupported_layout":
                self._bf = segmented

    def _trace_intervals(self, padding: float = 0) -> list[tuple[float, float]]:
        """Represent the selected chord and all measured cut phases compactly."""
        first, last = self.cut_interval_nm
        low = self.image_interval_nm[0] - padding
        high = self.image_interval_nm[1] + padding
        intervals = [(first, last)]
        period = self.cut_period_nm
        if period is None:
            intervals.append((low, high))
        else:
            end = first + period
            span = min(high - low, period)
            start = first + (low - first) % period
            intervals.append((start, min(start + span, end)))
            if start + span > end:
                intervals.append((first, first + start + span - end))

        merged: list[tuple[float, float]] = []
        for low, high in sorted(intervals):
            if high - low <= self.tolerance:
                continue
            if merged and low <= merged[-1][1] + self.tolerance:
                merged[-1] = (merged[-1][0], max(high, merged[-1][1]))
            else:
                merged.append((low, high))
        return merged

    def _tile_segments(self, intervals: list[tuple[float, float]]) -> list[tuple[float, float, np.ndarray]]:
        """Walk the cut through every unit cell it intersects in those intervals."""
        segments = []
        for low, high in intervals:
            boundaries = [np.array([low, high])]
            for anchor, direction, period in zip(self.anchor, self.direction, self.period):
                if abs(direction) <= 1e-12:
                    continue
                sides = sorted((anchor + low * direction, anchor + high * direction))
                tile_indices = np.arange(np.floor(sides[0] / period) + 1, np.ceil(sides[1] / period))
                boundaries.append((tile_indices * period - anchor) / direction)
            positions = np.sort(np.concatenate(boundaries))
            for start, end in zip(positions[:-1], positions[1:]):
                if end - start <= self.tolerance:
                    continue
                middle = self.anchor + ((start + end) / 2) * self.direction
                translation = np.floor(middle / self.period) * self.period
                segments.append((float(start), float(end), translation))
        first, last = self.cut_interval_nm
        return sorted(segments, key=lambda item: (
            max(first - item[1], item[0] - last, 0), abs((item[0] + item[1]) / 2),
        ))

    def _build_footprint(self) -> None:
        world = load_layout(self.project.gds_path, self.project.cell,
                            self.project.layer, self.project.datatype)
        angle = np.deg2rad(self.project.angle_deg)
        inverse = np.array([[np.cos(angle), -np.sin(angle)],
                            [np.sin(angle), np.cos(angle)]])
        polygons = [(points - self.project.origin_nm) @ inverse for points in world]
        precision = max(1e-5, self.tolerance)
        _, gds_precision = gdstk.gds_units(str(self.project.gds_path))
        # Rotation transforms the GDS lattice error into both local axes.
        # Join intended periodic contacts within the maximum projected error.
        seam_tolerance = max(precision * 2, gds_precision * 1e9 / np.sqrt(2) + precision)
        for points in polygons:
            points[np.abs(points) <= seam_tolerance] = 0
            near_upper = np.abs(points - self.period) <= seam_tolerance
            np.copyto(points, np.broadcast_to(self.period, points.shape), where=near_upper)
        rectangle = gdstk.rectangle((0, 0), self.period)
        self.footprint = gdstk.boolean(polygons, [rectangle], "and", precision=precision)
        if not self.footprint:
            raise ValueError("The selected GDS layer has no polygons within the unit cell.")

        tiled = [np.asarray(polygon.points) + shift
                 for polygon in self.footprint for shift in self._shifts]
        self._tiled_footprint = gdstk.boolean(tiled, [], "or", precision=precision)
        starts = np.concatenate([poly.points for poly in self._tiled_footprint])
        ends = np.concatenate([np.roll(poly.points, -1, axis=0) for poly in self._tiled_footprint])
        vectors = ends - starts
        lengths = np.linalg.norm(vectors, axis=1)
        valid = lengths > precision
        starts, ends, vectors, lengths = starts[valid], ends[valid], vectors[valid], lengths[valid]
        normals = np.column_stack((-vectors[:, 1], vectors[:, 0])) / lengths[:, None]
        centers = (starts + ends) / 2
        epsilon = np.minimum(lengths / 10, precision * 2)[:, None]
        plus = np.asarray(gdstk.inside(centers + normals * epsilon, self._tiled_footprint))
        minus = np.asarray(gdstk.inside(centers - normals * epsilon, self._tiled_footprint))
        # Remove bridge segments in polygons with holes and the artificial
        # exterior of the neighboring cells used for periodic queries.
        outer_distance = np.minimum(centers + self.period, 2 * self.period - centers)
        valid = (plus != minus) & np.all(outer_distance > precision, axis=1)
        self._edge_starts = starts[valid]
        self._edge_ends = ends[valid]
        self._edge_normals = (normals * np.where(plus, 1, -1)[:, None])[valid]

    def _build_profiles(self) -> None:
        vectors = self._edge_ends - self._edge_starts
        determinant = _cross(self.direction, vectors)
        crosses = np.abs(determinant) > self.tolerance
        candidate_indices = np.flatnonzero(crosses)
        candidate_vectors = vectors[crosses]
        candidate_determinant = determinant[crosses]
        candidate_starts = self._edge_starts[crosses] - self.anchor
        profile_segments = self._tile_segments(self._trace_intervals(padding=max(self.period)))
        crossing_segments = []
        crossing_positions = []
        for start, end, translation in profile_segments:
            displacement = candidate_starts + translation
            s = _cross(displacement, candidate_vectors) / candidate_determinant
            fraction = _cross(displacement, self.direction) / candidate_determinant
            valid = ((fraction >= -1e-9) & (fraction <= 1 + 1e-9)
                     & (s >= start - self.tolerance) & (s <= end + self.tolerance))
            crossing_segments.append(candidate_indices[valid])
            crossing_positions.append(s[valid])
        indices = np.concatenate(crossing_segments)
        s = np.concatenate(crossing_positions)
        order = np.argsort(s, kind="stable")
        indices, s = indices[order], s[order]

        # At a vertex, confirm that the line changes membership. Tangencies
        # have no illuminated sidewall along the section and give no profile.
        if len(s):
            distinct = np.r_[True, np.diff(s) > self.tolerance]
            indices, s = indices[distinct], s[distinct]
            points = np.mod(self.anchor + s[:, None] * self.direction, self.period)
            offset = self.direction * max(self.tolerance * 4, 1e-4)
            inside_before = np.asarray(gdstk.inside(points - offset, self._tiled_footprint))
            inside_after = np.asarray(gdstk.inside(points + offset, self._tiled_footprint))
            changed = inside_before != inside_after
            indices, s, inside_after = indices[changed], s[changed], inside_after[changed]
        else:
            inside_after = np.empty(0, dtype=bool)

        self._crossings_nm = s
        if not len(s):
            if self.project.fallback_edges:
                raise ValueError("GDS edge assignments require at least one measured cut crossing.")
            self._edge_profile = np.full(len(self._edge_starts), -1, dtype=int)
            self._profile_s = self._profile_slopes = self._profile_low = self._profile_high = np.empty(0)
            return

        slope = np.abs(self._edge_normals[indices] @ self.direction) * np.where(inside_after, 1, -1)
        midpoints = (s[:-1] + s[1:]) / 2
        low = np.r_[s[0] - max(self.period), midpoints]
        high = np.r_[midpoints, s[-1] + max(self.period)]
        if self.cut_period_nm is not None and s[-1] - s[0] < self.cut_period_nm:
            low[0] = (s[-1] - self.cut_period_nm + s[0]) / 2
            high[-1] = low[0] + self.cut_period_nm
        sample_width = np.minimum(np.minimum(s - low, high - s) / 3, self.profile_radius_nm / 3)
        sample_width = np.maximum(sample_width, self.pixel_x)
        image_start, image_end = self.image_interval_nm
        source_s = self._nearest_repeat(s, image_start + sample_width, image_end - sample_width)
        observed = ((source_s - sample_width >= image_start) & (source_s + sample_width <= image_end)
                    & (np.abs(slope) >= 1e-3))
        profiles = np.flatnonzero(observed)
        if self.cut_period_nm is not None:
            cut_start, cut_end = self.cut_interval_nm
            from_cut = np.maximum(cut_start - s, np.maximum(s - cut_end, 0))
            by_reference = sorted(profiles, key=lambda index: (from_cut[index], abs(s[index])))
            representative = []
            for index in by_reference:
                offsets = s[index] - s[representative]
                offsets -= self.cut_period_nm * np.round(offsets / self.cut_period_nm)
                if np.all(np.abs(offsets) > max(self.tolerance, 1e-4)):
                    representative.append(index)
            profiles = np.asarray(sorted(representative), dtype=np.intp)
        self._profile_s = source_s[profiles]
        self._profile_slopes = slope[profiles]
        self._profile_low = low[profiles] + source_s[profiles] - s[profiles]
        self._profile_high = high[profiles] + source_s[profiles] - s[profiles]
        selected_indices = indices[profiles]
        self._edge_profile = np.full(len(self._edge_starts), -1, dtype=int)

        if len(self._profile_s):
            centers = (self._edge_starts + self._edge_ends) / 2
            profile_points = self.anchor + self._profile_s[:, None] * self.direction
            displacement = centers[:, None, :] - profile_points[None, :, :]
            displacement -= self.period * np.round(displacement / self.period)
            distance_squared = np.sum(displacement ** 2, axis=2)
            similarity = self._edge_normals @ self._edge_normals[selected_indices].T
            orientation_scale = 0.2 * min(self.period)
            cost = distance_squared + orientation_scale ** 2 * (1 - similarity)
            self._edge_profile = np.argmin(cost, axis=1)
            for edge in np.unique(selected_indices):
                own = np.flatnonzero(selected_indices == edge)
                self._edge_profile[edge] = own[np.argmin(cost[edge, own])]

        for target, source in self.project.fallback_edges.items():
            target_index = int(target)
            source_index = int(source)
            if not 0 <= target_index < len(self._edge_starts) or not 0 <= source_index < len(self._profile_s):
                raise ValueError(f"Invalid GDS edge override {target!r} → {source!r}.")
            self._edge_profile[target_index] = source_index

    def _make_diagnostics(self) -> dict:
        cut_samples = np.linspace(*self.cut_interval_nm, 512, endpoint=False)
        observed_columns = np.any(self.mask != UNKNOWN, axis=0)
        columns = self._column(cut_samples)
        direct = ((columns >= -0.5) & (columns < self.width - 0.5)
                  & observed_columns[self._index(columns, self.width)])
        repeated = np.zeros_like(direct)
        if self.cut_period_nm:
            alternative = self._nearest_repeat(cut_samples)
            repeated_columns = self._column(alternative)
            repeated = ((repeated_columns >= -0.5) & (repeated_columns < self.width - 0.5)
                        & observed_columns[self._index(repeated_columns, self.width)] & ~direct)
        notes = []
        if not len(self._profile_s):
            notes.append("No measured GDS edge crossing was available. Off-cut sampling falls back to the observed stack.")
        if len(self._trace) > 1:
            notes.append("The cut crosses periodic boundaries; all covered phases are mapped into one unit cell.")
        if np.any(~(direct | repeated)):
            notes.append("Uncovered cut locations inherit the nearest available same-side GDS edge profile or observed stack.")
        repeat_samples, repeat_difference = self._repeat_difference()
        return {
            "cut_interval_nm": list(self.cut_interval_nm),
            "cut_period_nm": self.cut_period_nm,
            "tem_interval_nm": [float(value) for value in self.image_interval_nm],
            "tem_cut_direct_fraction": float(np.mean(direct)),
            "tem_cut_repeat_fraction": float(np.mean(repeated)),
            "tem_cut_inferred_fraction": float(np.mean(~(direct | repeated))),
            "unknown_mask_fraction": float(np.mean(self.mask == UNKNOWN)),
            "cut_trace_segments": len(self._trace),
            "cut_trace_intervals_nm": [list(interval) for interval in self._observed_intervals],
            "cut_repeat_comparison_samples": repeat_samples,
            "cut_repeat_label_disagreement_fraction": repeat_difference,
            "profile_radius_nm": self.profile_radius_nm,
            "nominal_crossings_nm": [float(value) for value in self._crossings_nm
                                    if self.cut_interval_nm[0] <= value <= self.cut_interval_nm[1]],
            "measured_profile_positions_nm": self._profile_s.tolist(),
            "extension_edges": len(self._edge_starts),
            "notes": notes,
        }

    def _repeat_difference(self) -> tuple[int, float | None]:
        """Compare adjacent TEM repeats without blending their measured labels."""
        period = self.cut_period_nm
        low, high = self.image_interval_nm
        if period is None or high - low <= period:
            return 0, None
        samples = low + (high - low - period) * (np.arange(512) + 0.5) / 512
        rows = np.linspace(0, self.height - 1, min(128, self.height), dtype=int)
        left = self.mask[np.ix_(rows, self._index(self._column(samples), self.width))]
        right = self.mask[np.ix_(rows, self._index(self._column(samples + period), self.width))]
        comparable = (left != UNKNOWN) & (right != UNKNOWN)
        count = int(np.count_nonzero(comparable))
        return count, float(np.mean(left[comparable] != right[comparable])) if count else None

    def _column(self, s: np.ndarray) -> np.ndarray:
        return self.anchor_col + self.image_direction * s / self.pixel_x

    def _row(self, z: np.ndarray) -> np.ndarray:
        return self.anchor_row - z / self.pixel_z

    @staticmethod
    def _index(coordinate: np.ndarray, size: int) -> np.ndarray:
        return np.clip(np.floor(coordinate + 0.5).astype(np.intp), 0, size - 1)

    def _nearest_repeat(self, s: np.ndarray, low=None, high=None) -> np.ndarray:
        if self.cut_period_nm is None:
            return s
        if low is None:
            low, high = self.image_interval_nm
            high = np.nextafter(high, low)
        first = np.ceil((low - s) / self.cut_period_nm)
        last = np.floor((high - s) / self.cut_period_nm)
        shifts = np.minimum(np.maximum(0, first), last)
        return np.where(first <= last, s + shifts * self.cut_period_nm, s)

    def _observed_sample(self, s: np.ndarray, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        s, z = np.broadcast_arrays(s, z)
        columns, rows = self._column(s), self._row(z)
        row_index = self._index(rows, self.height)
        valid_rows = (rows >= -0.5) & (rows < self.height - 0.5)

        def lookup(cols: np.ndarray) -> np.ndarray:
            valid = valid_rows & (cols >= -0.5) & (cols < self.width - 0.5)
            return np.where(valid, self.mask[row_index, self._index(cols, self.width)], UNKNOWN)

        direct = lookup(columns)
        labels = direct
        repeated_s = self._nearest_repeat(s)
        if self.cut_period_nm is not None and np.any(labels == UNKNOWN):
            base = repeated_s
            # Nearby repeats may contain valid material where the primary
            # cycle was occluded. Preserve the anchor cycle wherever it exists.
            span = int(np.ceil((self.image_interval_nm[1] - self.image_interval_nm[0])
                               / self.cut_period_nm))
            for offset in range(span + 1):
                for sign in ((0,) if not offset else (-1, 1)):
                    candidate = base + sign * offset * self.cut_period_nm
                    other = lookup(self._column(candidate))
                    use = (labels == UNKNOWN) & (other != UNKNOWN)
                    labels = np.where(use, other, labels)
                    repeated_s = np.where(use, candidate, repeated_s)
                if np.all(labels != UNKNOWN):
                    break
        source_s = np.where(direct != UNKNOWN, s, repeated_s)
        return labels.astype(np.uint16), source_s

    def observed_at(self, s: np.ndarray, z: np.ndarray) -> np.ndarray:
        """Return observed section labels, allowing equivalent in-image repeats."""
        return self._observed_sample(np.asarray(s, dtype=float), np.asarray(z, dtype=float))[0]

    def _nearest_cut(self, points: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        s = np.zeros(len(points))
        squared = np.full(len(points), np.inf)
        for start, end, translation in self._trace:
            length = end - start
            local_start = self.anchor + start * self.direction - translation
            local_end = self.anchor + end * self.direction - translation
            low = np.minimum(local_start, local_end)
            high = np.maximum(local_start, local_end)
            for shift in self._shifts:
                # A segment can only improve points whose current distance
                # exceeds their distance to its bounding box.
                outside = np.maximum(low + shift - points, np.maximum(points - high - shift, 0))
                eligible = np.flatnonzero(np.sum(outside ** 2, axis=1) < squared)
                if not len(eligible):
                    continue
                displacement = points[eligible] - local_start - shift
                along = np.clip(displacement @ self.direction, 0, length)
                delta = displacement - along[:, None] * self.direction
                candidate = np.sum(delta ** 2, axis=1)
                closer = candidate < squared[eligible] - self.tolerance ** 2
                update = eligible[closer]
                s[update] = start + along[closer]
                squared[update] = candidate[closer]
        return s, np.sqrt(squared)

    def _nearest_edges(self, points: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        squared = np.full(len(points), np.inf)
        closest = np.zeros(len(points), dtype=np.intp)
        closest_offset = np.zeros_like(points)
        for index, (start, end) in enumerate(zip(self._edge_starts, self._edge_ends)):
            vector = end - start
            displacement = points - start
            fraction = np.clip(displacement @ vector / (vector @ vector), 0, 1)
            normal_offset = displacement - fraction[:, None] * vector
            candidate = np.sum(normal_offset ** 2, axis=1)
            nearer = candidate < squared
            squared[nearer] = candidate[nearer]
            closest[nearer] = index
            closest_offset[nearer] = normal_offset[nearer]

        inside = np.asarray(gdstk.inside(points, self._tiled_footprint))
        sign = np.where(inside, 1, -1)
        if not len(self._edge_starts):
            return min(self.period) * sign, closest, closest_offset
        distance = np.sqrt(squared)
        on_edge = distance <= self.tolerance
        scale = np.where(on_edge, 1, distance) * -sign
        normals = closest_offset / scale[:, None]
        normals[on_edge] = -self._edge_normals[closest[on_edge]]
        return distance * sign, closest, normals

    def boundary_at(self, x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Return positive-inside nominal distance and outward unit normal components."""
        x, y = np.broadcast_arrays(np.asarray(x, dtype=float), np.asarray(y, dtype=float))
        points = np.column_stack((x.ravel(), y.ravel())) % self.period
        distance, _, normals = self._nearest_edges(points)
        return distance.reshape(x.shape), normals[:, 0].reshape(x.shape), normals[:, 1].reshape(x.shape)

    def _transport(self, points: np.ndarray, cut_s: np.ndarray) -> np.ndarray:
        if not len(self._profile_s):
            return self._nearest_repeat(cut_s)
        signed_distance, closest, _ = self._nearest_edges(points)
        profile = self._edge_profile[closest]
        s = self._profile_s[profile] + signed_distance / self._profile_slopes[profile]
        return np.clip(s, self._profile_low[profile], self._profile_high[profile])

    def _field(self, material: int) -> np.ndarray:
        if material not in self._fields:
            mask = self._filled_mask == material
            distance = distance_transform_edt(mask, sampling=(self.pixel_z, self.pixel_x))
            distance -= distance_transform_edt(~mask, sampling=(self.pixel_z, self.pixel_x))
            self._fields[material] = distance.astype(np.float32)
        return self._fields[material]

    def _paired_profiles(self) -> np.ndarray:
        """Pair opposite sides of the same measured GDS interval for transverse transfer."""
        partner = np.arange(len(self._profile_s), dtype=np.intp)
        for index, (s, slope) in enumerate(zip(self._profile_s, self._profile_slopes)):
            middle = self._profile_high[index] if slope > 0 else self._profile_low[index]
            delta = self._profile_s - (2 * middle - s)
            if self.cut_period_nm is not None:
                delta -= self.cut_period_nm * np.round(delta / self.cut_period_nm)
            eligible = (slope * self._profile_slopes < 0) & (np.abs(delta) <= max(1e-4, self.tolerance))
            if np.any(eligible):
                partner[index] = np.flatnonzero(eligible)[0]
        return partner

    @staticmethod
    def _ease(value: np.ndarray) -> np.ndarray:
        value = np.clip(value, 0, 1)
        return value * value * (3 - 2 * value)

    def _soft_profile_clamp(self, s: np.ndarray, profile: np.ndarray) -> np.ndarray:
        low, high = self._profile_low[profile], self._profile_high[profile]
        bend = np.minimum(1.5 * self.pixel_x, (high - low) / 4)
        left = np.clip((s - low) / bend, 0, 1)
        right = np.clip((high - s) / bend, 0, 1)
        # Match the slope inside the interval and reach zero slope at the
        # cap. Straight clipping made flats meet the profile at a sharp kink.
        low_value = low + bend * left ** 2 * (2 - left)
        high_value = high - bend * right ** 2 * (2 - right)
        return np.where(left < 1, low_value, np.where(right < 1, high_value, s))

    def _smooth_transport(self, points: np.ndarray, cut_s: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if not len(self._profile_s):
            return self._column(self._nearest_repeat(cut_s))[None, :], np.ones((1, len(points)))

        signed, _, _ = self._nearest_edges(points)
        near_distance = np.abs(signed)
        width = self._blend_width_nm
        weights = np.zeros((len(self._profile_s), len(points)), dtype=np.float32)
        orientation = np.abs(self._edge_normals @ self.direction)
        symmetry = 0.5 * self._ease(1 - orientation / 0.7)
        vectors = self._edge_ends - self._edge_starts
        lengths = np.linalg.norm(vectors, axis=1)
        for edge, (start, vector, length) in enumerate(zip(self._edge_starts, vectors, lengths)):
            end = start + vector
            lower, upper = np.minimum(start, end), np.maximum(start, end)
            outside = np.maximum(lower - points, np.maximum(points - upper, 0))
            eligible = np.flatnonzero(np.sum(outside ** 2, axis=1) < (near_distance + width) ** 2)
            if not len(eligible):
                continue
            dx, dy = (points[eligible] - start).T
            along = np.clip((dx * vector[0] + dy * vector[1]) / length ** 2, 0, 1)
            distance = np.hypot(dx - along * vector[0], dy - along * vector[1])
            weight = self._ease(1 - (distance - near_distance[eligible]) / width)
            weight *= min(length / width, 1)
            profile = self._edge_profile[edge]
            paired = self._profile_pairs[profile]
            if paired == profile:
                weights[profile, eligible] += weight
            else:
                weights[profile, eligible] += weight * (1 - symmetry[edge])
                weights[paired, eligible] += weight * symmetry[edge]

        # Every edge entering or leaving the blend has zero weight at its
        # support boundary. This includes ties between three or more edges.
        weights /= weights.sum(axis=0)
        profiles = np.arange(len(self._profile_s))[:, None]
        s = self._profile_s[:, None] + signed / self._profile_slopes[:, None]
        return self._column(self._soft_profile_clamp(s, profiles)).astype(np.float32), weights

    def _continuous_positions(self, x: np.ndarray, y: np.ndarray) -> tuple:
        cached = self._continuous_cache
        if cached is not None and np.array_equal(x, cached[0]) and np.array_equal(y, cached[1]):
            return cached[2:]
        grid_x, grid_y = np.broadcast_arrays(x, y)
        xy = np.column_stack((grid_x.ravel(), grid_y.ravel())) % self.period
        cut_s, distance = self._nearest_cut(xy)
        transport = self._bf.transport if self._bf is not None else self._smooth_transport
        columns, weights = transport(xy, cut_s)
        cut_columns, cut_weights = columns.copy(), weights.copy()
        anchored = (distance > self.tolerance) & (distance < self.profile_radius_nm)
        if np.any(anchored):
            points = (self.anchor + cut_s[anchored, None] * self.direction) % self.period
            cut_columns[:, anchored], cut_weights[:, anchored] = transport(points, cut_s[anchored])
        along = along_cut = None
        if self._bf is not None and self._bf.status == "ready":
            axis = self._bf.long
            along = xy[:, axis].reshape(grid_x.shape)
            along_cut = (self.anchor[axis] + cut_s * self.direction[axis]).reshape(grid_x.shape)
        result = (cut_s.reshape(grid_x.shape), distance.reshape(grid_x.shape),
                  columns.reshape(-1, *grid_x.shape), weights.reshape(-1, *grid_x.shape),
                  cut_columns.reshape(-1, *grid_x.shape), cut_weights.reshape(-1, *grid_x.shape),
                  along, along_cut)
        self._continuous_cache = (x.copy(), y.copy(), *result)
        return result

    @staticmethod
    def _profile_samples(row: np.ndarray, columns: np.ndarray, weights: np.ndarray,
                         target: np.ndarray | None = None) -> list:
        shape = row.shape
        plans = []
        for column, weight in zip(columns, weights):
            weight = np.broadcast_to(weight, shape).ravel()
            column = np.broadcast_to(column, shape).ravel()
            active = weight > 0
            if target is not None:
                active = active[target]
            if not np.any(active):
                continue
            local = slice(None) if np.all(active) else np.flatnonzero(active)
            location = local if target is None else target[local]
            plans.append((local, np.stack((row.ravel()[location], column[location])), weight[location]))
        return plans

    @staticmethod
    def _interpolate_profiles(field: np.ndarray, plans: list, count: int) -> np.ndarray:
        result = np.zeros(count, dtype=np.float32)
        for local, coordinates, weight in plans:
            result[local] += map_coordinates(field, coordinates, order=1, mode="nearest") * weight
        return result

    def continuous_scores_at(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Evaluate calibrated phase scores; pairwise score equality defines interfaces."""
        if self._section_scores is None:
            self._section_scores, diagnostics = section_fields(
                self.mask, self._filled_mask, self._score_ids, (self.pixel_x, self.pixel_z), self.project.image_path,
            )
            diagnostics.update({"transverse_profile_blend_nm": self._blend_width_nm,
                                "paired_measured_profiles": int(np.count_nonzero(
                                    self._profile_pairs != np.arange(len(self._profile_pairs)))),
                                "measured_pixel_center_margin_nm": 0.12 * min(self.pixel_x, self.pixel_z)})
            self.diagnostics["continuous_profile"] = diagnostics

        cut_s, distance, columns, weights, cut_columns, cut_weights, along, along_cut = self._continuous_positions(
            np.asarray(x, dtype=float), np.asarray(y, dtype=float),
        )
        z = np.asarray(z, dtype=float)
        row, measured = np.broadcast_arrays(self._row(z), cut_s)
        bottom, top = self.z_bounds_nm
        # At the sampled domain faces use one-sided interior values. Mesh
        # caps are generated separately by the caller.
        epsilon = min(self.pixel_z * 1e-6, self.tolerance)
        clipped_z = np.clip(z, bottom + epsilon, top - epsilon)
        measured_weight = np.broadcast_to(self._ease(1 - distance / self.profile_radius_nm), row.shape)
        _, observed_s = self._observed_sample(measured, clipped_z)
        ravel = row.ravel()
        measured_col = self._column(observed_s).ravel()
        influenced = np.flatnonzero(measured_weight)
        mask_coordinates = np.stack((np.clip(ravel[influenced], 0, self.height - 1), measured_col[influenced]))
        confidence = map_coordinates(self._section_confidence, mask_coordinates, order=1, mode="grid-constant")
        # Let confidence fade over one source pixel at holes and the crop
        # edge, so the measured residual does not create a new vertical wall.
        exact = (np.broadcast_to(distance, row.shape).ravel()[influenced] <= self.tolerance) & (confidence >= 1)
        exact_at = influenced[exact]
        transition = (confidence > 0) & ~exact
        transition_at = influenced[transition]
        residual_weight = measured_weight.ravel()[transition_at] * confidence[transition]
        exact_coordinates = np.stack((ravel[exact_at], measured_col[exact_at]))
        observed_coordinates = np.stack((ravel[transition_at], measured_col[transition_at]))
        prior_plans = self._profile_samples(row, columns, weights)
        cut_plans = self._profile_samples(row, cut_columns, cut_weights, transition_at)
        output = np.stack([self._interpolate_profiles(field, prior_plans, row.size) for field in self._section_scores])
        at_cut = np.stack([self._interpolate_profiles(field, cut_plans, len(transition_at))
                           for field in self._section_scores])
        if along is not None:
            z_values = np.broadcast_to(z, row.shape).ravel()
            if len(transition_at):
                cut_along_values = np.broadcast_to(along_cut, row.shape).ravel()[transition_at]
                special = self._bf.segmented_at(cut_along_values)
                special_scores = at_cut[:, special]
                self._bf.apply(special_scores, cut_along_values[special], z_values[transition_at[special]])
                at_cut[:, special] = special_scores
        if len(transition_at):
            for index, field in enumerate(self._section_scores):
                local_observed = map_coordinates(field, observed_coordinates, order=1, mode="nearest")
                output[index, transition_at] += residual_weight * (local_observed - at_cut[index])
        # The longitudinal segmentation is applied after correcting the
        # ordinary TEM profile. This keeps its boundary at the GDS position
        # even when the observed cross-section passes nearby.
        if along is not None:
            self._bf.apply(output, np.broadcast_to(along, row.shape).ravel(), z_values)
        outside = (row < -0.5 - epsilon / self.pixel_z) | (row > self.height - 0.5 + epsilon / self.pixel_z)
        outside = outside.ravel()
        for index, field in enumerate(self._section_scores):
            scores = output[index]
            if len(exact_at):
                scores[exact_at] = map_coordinates(field, exact_coordinates, order=1, mode="nearest")
            scores[outside] = self.pixel_z if self._score_ids[index] == 0 else -self.pixel_z
        return self._score_ids.copy(), output.reshape(len(self._score_ids), *row.shape)

    def continuous_labels_at(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> np.ndarray:
        """Select the winning phase in the continuous reconstruction."""
        ids, scores = self.continuous_scores_at(x, y, z)
        return ids[np.argmax(scores, axis=0)]

    def _sampling_positions(
        self, x: np.ndarray, y: np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        cached = self._sampling_cache
        if cached is not None and np.array_equal(x, cached[0]) and np.array_equal(y, cached[1]):
            return cached[2:]
        grid_x, grid_y = np.broadcast_arrays(x, y)
        xy = np.column_stack((grid_x.ravel(), grid_y.ravel())) % self.period
        cut_s, distance = self._nearest_cut(xy)
        prior_s = self._transport(xy, cut_s).reshape(grid_x.shape)
        cut_prior_s = cut_s.copy()
        influenced = (distance > self.tolerance) & (distance < self.profile_radius_nm)
        if np.any(influenced):
            cut_points = (self.anchor + cut_s[influenced, None] * self.direction) % self.period
            cut_prior_s[influenced] = self._transport(cut_points, cut_s[influenced])
        result = (prior_s, cut_s.reshape(grid_x.shape), distance.reshape(grid_x.shape),
                  cut_prior_s.reshape(grid_x.shape))
        self._sampling_cache = (x.copy(), y.copy(), *result)
        return result

    def labels_at(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> np.ndarray:
        """Return uint16 materials at broadcastable local coordinates x, y, z."""
        prior_s, cut_s, distance, cut_prior_s = self._sampling_positions(
            np.asarray(x, dtype=float), np.asarray(y, dtype=float),
        )
        z = np.asarray(z, dtype=float)

        row, prior_col = np.broadcast_arrays(self._row(z), self._column(prior_s))
        row_indices = self._index(row, self.height)
        prior_labels = self._filled_mask[row_indices, self._index(prior_col, self.width)]
        output = np.array(prior_labels, copy=True)
        weight = np.clip(1 - distance / self.profile_radius_nm, 0, 1)
        weight = weight ** 2 * (3 - 2 * weight)

        # Carry only the cut's residual into the inferred field. This retains
        # GDS-driven transverse changes even close to the cut.
        influenced = np.broadcast_to(weight > 0, output.shape)
        if np.any(influenced):
            observed, section_s = self._observed_sample(cut_s, z)
            exact = np.broadcast_to(distance <= self.tolerance, output.shape) & (observed != UNKNOWN)
            transition = influenced & ~exact & (observed != UNKNOWN)
            if np.any(transition) and len(self._material_ids) > 1:
                w = np.broadcast_to(weight, output.shape)[transition]
                zrow = row[transition]
                base_coords = np.array([zrow, prior_col[transition]])
                section_coords = np.array([zrow, self._column(section_s[transition])])
                cut_prior_col = np.broadcast_to(self._column(cut_prior_s), output.shape)
                cut_prior_coords = np.array([zrow, cut_prior_col[transition]])
                best = np.full(len(w), -np.inf)
                results = output[transition]
                for material in self._material_ids:
                    field = self._field(int(material))
                    prior_score = map_coordinates(field, base_coords, order=1, mode="nearest")
                    section_score = map_coordinates(field, section_coords, order=1, mode="nearest")
                    cut_prior = map_coordinates(field, cut_prior_coords, order=1, mode="nearest")
                    scores = prior_score + w * (section_score - cut_prior)
                    wins = scores > best
                    results[wins] = material
                    np.maximum(best, scores, out=best)
                output[transition] = results
            output[exact] = observed[exact]

        output[(row < -0.5) | (row >= self.height - 0.5)] = 0
        return output
