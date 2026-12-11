"""Layer-aware transport for segmented bright-field alignment stripes."""

from __future__ import annotations

from typing import TYPE_CHECKING

import gdstk
import numpy as np

from .project import UNKNOWN

if TYPE_CHECKING:
    from .geometry import Reconstruction


_FILL, _ORDINARY, _SILICON = range(3)
_BAND_NAMES = {0: "slot", 1: "ordinary", 2: "bridge"}


class SegmentedBF:
    """Use TEM across the ribs and GDS for the segmentation along the ribs."""

    def __init__(self, model: Reconstruction):
        self.model = model
        self.long = int(model.project.bf_stripe_axis == "y")
        self.cross = 1 - self.long
        self.pu, self.pv = model.period[[self.cross, self.long]]
        self.silicon_mask = model.project.bf_mask_polarity == "silicon"
        self.du = model.direction[self.cross]
        self.u0 = model.anchor[self.cross]
        self.reference_period = self.pu / max(abs(self.du), 1e-12)
        self.status = "unsupported_layout"
        self.metadata = {"parallel_axis": model.project.bf_stripe_axis,
                         "mask_polarity": model.project.bf_mask_polarity}
        self._prepare()

    def _finish(self, status: str, message: str) -> None:
        self.status = status
        self.metadata.update(status=status, message=message)

    def _points(self, u: np.ndarray, v: np.ndarray) -> np.ndarray:
        u, v = np.broadcast_arrays(u, v)
        coordinates = np.stack((u, v) if self.cross == 0 else (v, u), axis=-1)
        return coordinates.reshape(-1, 2) % self.model.period

    def _silicon(self, u: np.ndarray, v: np.ndarray) -> np.ndarray:
        membership = np.asarray(gdstk.inside(self._points(u, v), self.model._tiled_footprint), dtype=bool)
        return membership if self.silicon_mask else ~membership

    def _band_state(self, v: np.ndarray) -> np.ndarray:
        indices = np.searchsorted(self.bounds[1:], v % self.pv, side="right")
        return self.bands[np.minimum(indices, len(self.bands) - 1)]

    @staticmethod
    def _partition(vertices: np.ndarray, period: float, tolerance: float) -> np.ndarray:
        coords = np.sort(np.r_[0.0, vertices, period].clip(0, period))
        groups = np.split(coords, np.flatnonzero(np.diff(coords) > tolerance) + 1)
        return np.array([0.0, *[float(np.median(group)) for group in groups[1:-1]], float(period)])

    def _layout_bands(self) -> bool:
        vertices = np.concatenate([polygon.points for polygon in self.model.footprint])
        _, gds_precision = gdstk.gds_units(str(self.model.project.gds_path))
        tolerance = max(self.model.tolerance, 2 * gds_precision * 1e9)
        self.bounds = self._partition(vertices[:, self.long], self.pv, tolerance)
        across = self._partition(vertices[:, self.cross], self.pu, tolerance)
        v = (self.bounds[:-1] + self.bounds[1:]) / 2
        u = (across[:-1] + across[1:]) / 2
        stripes = self._silicon(u[None, :], v[:, None]).reshape(len(v), -1)
        self.bands = np.where(stripes.all(axis=1), _SILICON,
                              np.where(stripes.any(axis=1), _ORDINARY, _FILL))
        self.metadata["phases"] = [
            {"start_nm": float(low), "stop_nm": float(high), "kind": _BAND_NAMES[state]}
            for low, high, state in zip(self.bounds[:-1], self.bounds[1:], self.bands)
        ]
        kinds = set(self.bands)
        self.metadata["topology"] = {
            frozenset({_ORDINARY}): "continuous_stripes",
            frozenset({_ORDINARY, _SILICON}): "si_bridge",
            frozenset({_ORDINARY, _FILL}): "sod_slot",
            frozenset({_ORDINARY, _FILL, _SILICON}): "mixed_bridge_and_slot",
        }.get(frozenset(kinds), "unresolved")
        ordinary = np.flatnonzero(self.bands == _ORDINARY)
        if not len(ordinary):
            return False
        reference = ordinary[np.argmax(np.diff(self.bounds)[ordinary])]
        self.reference_v = v[reference]
        directions = self.model._edge_ends - self.model._edge_starts
        if np.any(np.min(np.abs(directions), axis=1) > tolerance) or np.any(stripes[ordinary] != stripes[reference]):
            return False

        # Local rounding of rotated GDS is handled by the model's footprint.
        # Bisection locates the actual transverse edges more precisely than the
        # occupancy samples used to classify the longitudinal bands.
        different = stripes[reference] != np.roll(stripes[reference], -1)
        index = np.flatnonzero(different)
        left, right = u[index].copy(), np.r_[u[1:], u[0] + self.pu][index]
        before = stripes[reference, index]
        for _ in range(30):
            mid = (left + right) / 2
            on_left = self._silicon(mid, self.reference_v) == before
            left = np.where(on_left, mid, left)
            right = np.where(on_left, right, mid)
        self.transverse_edges = ((left + right) / 2) % self.pu
        self.edge_inward = np.where(before, -1, 1)
        return bool(len(index))

    def _candidate_ordinary(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        model = self.model
        s = (np.arange(model.width) - model.anchor_col) * model.pixel_x * model.image_direction
        u = self.u0 + s * self.du
        v = model.anchor[self.long] + s * model.direction[self.long]
        ordinary = (self._band_state(v) == _ORDINARY) & np.any(model.mask != UNKNOWN, axis=0)
        order = np.argsort(s)
        on = ordinary[order]
        start = np.flatnonzero(np.diff(np.r_[False, on, False].astype(np.int8)) == 1)
        end = np.flatnonzero(np.diff(np.r_[False, on, False].astype(np.int8)) == -1) - 1
        self.ordinary_spans = np.stack((s[order][start] - model.pixel_x / 2,
                                        s[order][end] + model.pixel_x / 2), axis=1)
        return s, u, ordinary

    def _source_at(self, u: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        base = (u - self.u0) / self.du
        choice = np.full_like(base, np.nan, dtype=float)
        span_index = np.full(base.shape, -1, dtype=np.intp)
        best = np.full_like(base, np.inf, dtype=float)
        for index, (low, high) in enumerate(self.ordinary_spans):
            first = np.ceil((low - base) / self.reference_period)
            last = np.floor((np.nextafter(high, low) - base) / self.reference_period)
            shift = np.minimum(np.maximum(0, first), last)
            preference = np.abs(shift)
            candidate = (first <= last) & (preference < best)
            choice[candidate] = (base + shift * self.reference_period)[candidate]
            span_index[candidate] = index
            best[candidate] = preference[candidate]
        return choice, span_index, np.isfinite(choice)

    def _consensus(self, select: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        section = self.model.mask[:, select]
        ids = self.model._score_ids
        counts = np.stack([np.sum(section == material, axis=1) for material in ids])
        known = np.sum(section != UNKNOWN, axis=1)
        winners = np.argmax(counts, axis=0)
        strength = np.max(counts, axis=0)
        return ids[winners], (known >= 3) & (strength >= np.maximum(3, 0.65 * known))

    @staticmethod
    def _longest_contrast(silicon: np.ndarray, fill: np.ndarray, supported: np.ndarray) -> tuple:
        pairs = silicon.astype(np.int64) * 65536 + fill
        best = (0, 0, 0)
        for pair in np.unique(pairs[supported]):
            hit = (pairs == pair) & supported
            changes = np.diff(np.r_[False, hit, False].astype(np.int8))
            starts, ends = np.flatnonzero(changes == 1), np.flatnonzero(changes == -1)
            index = np.argmax(ends - starts)
            if ends[index] - starts[index] > best[1] - best[0]:
                best = (int(starts[index]), int(ends[index]), int(pair))
        return best

    def _prepare(self) -> None:
        if not self._layout_bands():
            self._finish("unsupported_layout", "所选 GDS 未形成共用普通条纹剖面的全宽分段，使用通用 GDS 延拓。")
            return
        self._finish("insufficient_reference", "TEM 需要穿过普通条纹区并同时覆盖硅台和 SOD 沟槽，以确定横向 CD。当前仅延续可见膜堆。")
        if abs(self.du) < 0.5:
            self._finish("insufficient_reference", "TEM 切线过于接近沿条纹方向。请增加横跨普通条纹区的切面，以确定横向 CD。")
            return
        s, u, ordinary = self._candidate_ordinary()
        footprint = self._silicon(u, self.reference_v)
        distance = self._transverse_distances(u).min(axis=1)
        selections = []
        for side in (footprint, ~footprint):
            usable = ordinary & side
            if np.count_nonzero(usable) < 3:
                return
            threshold = min(0.07 * self.pu, 0.6 * float(np.percentile(distance[usable], 80)))
            selections.append(usable & (distance >= threshold))

        silicon, silicon_ok = self._consensus(selections[0])
        fill, fill_ok = self._consensus(selections[1])
        rows_z = self.model.anchor_row * self.model.pixel_z - np.arange(self.model.height) * self.model.pixel_z
        depth = self.model.project.depth_band_nm
        in_band = np.ones(len(rows_z), dtype=bool) if depth is None else (rows_z > depth[0]) & (rows_z < depth[1])
        distinct = silicon_ok & fill_ok & (silicon != fill) & (silicon != 0) & (fill != 0) & in_band
        low_row, high_row, pair = self._longest_contrast(silicon, fill, distinct)
        support = high_row - low_row
        if support < max(3, (np.count_nonzero(in_band) * 0.45 if depth is not None else 3)):
            return

        silicon_id, fill_id = divmod(pair, 65536)
        region = self.model.mask[low_row:high_row]
        silicon_count, fill_count = np.sum(region == silicon_id, axis=0), np.sum(region == fill_id, axis=0)
        confident = np.maximum(silicon_count, fill_count) >= np.ceil(0.60 * support)
        indices = np.flatnonzero(ordinary & confident)
        changed = ((np.diff(silicon_count[indices] > fill_count[indices]) != 0)
                   & (np.diff(indices) <= 3))
        found = (s[indices[:-1][changed]] + s[indices[1:][changed]]) / 2
        if not len(found):
            return

        self.depth = depth or (rows_z[high_row - 1] - self.model.pixel_z / 2,
                               rows_z[low_row] + self.model.pixel_z / 2)
        self.si_index = self.model.score_material_ids.index(silicon_id)
        self.fill_index = self.model.score_material_ids.index(fill_id)
        self.edge_s, self.edge_span, self.edge_observed = self._source_at(self.transverse_edges)
        reference_coverage = self._source_at(self.pu * (np.arange(1024) + 0.5) / 1024)[2]
        self.metadata.update(
            si_id=silicon_id, fill_id=fill_id, depth_band_nm=list(map(float, self.depth)),
            depth_source="project" if depth is not None else "tem_contrast",
            score_top_overlap_nm=0.25 * self.model.pixel_z,
            ordinary_phase_coverage=float(np.mean(reference_coverage)),
            transferable_ordinary_edges=int(np.count_nonzero(self.edge_observed)),
            observed_transverse_crossings_nm=sorted(map(float, (self.u0 + found * self.du) % self.pu)),
            observed_cut_crossings_nm=sorted(map(float, found)),
        )
        self._finish("ready", "横向 CD 与膜堆取自普通 TEM 切面。纵向桥槽按 GDS 分段，仅替换标记深度内的硅和 SOD。")

    def _transverse_distances(self, u: np.ndarray) -> np.ndarray:
        return np.abs((u[..., None] - self.transverse_edges + self.pu / 2) % self.pu - self.pu / 2)

    def transport(self, points: np.ndarray, cut_s: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if self.status != "ready":
            source = self.model._nearest_repeat(cut_s)
        else:
            u = points[:, self.cross]
            source, _, known = self._source_at(u)
            inferred = ~known
            if np.any(inferred):
                coords = u[inferred]
                available = np.flatnonzero(self.edge_observed)
                if len(available):
                    distances = self._transverse_distances(coords)
                    nearest = np.argmin(distances, axis=1)
                    profiles = available[np.argmin(distances[:, available], axis=1)]
                    inside = self._silicon(coords, self.reference_v)
                    distance = distances[np.arange(len(coords)), nearest] * np.where(inside, 1, -1)
                    projected_s = self.edge_s[profiles] + distance / (self.du * self.edge_inward[profiles])
                    limits = self.ordinary_spans[self.edge_span[profiles]]
                    source[inferred] = np.clip(projected_s, limits[:, 0], limits[:, 1])
                else:
                    source[inferred] = self.model._nearest_repeat(cut_s[inferred])
        return self.model._column(source)[None, :], np.ones((1, len(points)), dtype=np.float32)

    def _signed_band(self, v: np.ndarray, state: int) -> np.ndarray:
        chosen = self.bands == state
        edges = self.bounds[:-1][chosen != np.roll(chosen, 1)]
        distance = np.min(np.abs((v[..., None] - edges + self.pv / 2) % self.pv - self.pv / 2), axis=-1)
        return np.where(self._band_state(v) == state, distance, -distance)

    def segmented_at(self, v: np.ndarray) -> np.ndarray:
        return self._band_state(v) != _ORDINARY

    def apply(self, scores: np.ndarray, v: np.ndarray, z: np.ndarray) -> None:
        if self.status != "ready":
            return
        silicon, fill = scores[self.si_index], scores[self.fill_index]
        winner = np.maximum(silicon, fill)
        gap = silicon - fill
        # Continue the underlying phase scores a quarter source pixel past
        # the upper mark plane. The winning Si/SOD score against the coating
        # is unchanged, while the losing phase stays inactive at the interface.
        depth = np.minimum(z - self.depth[0], self.depth[1] + 0.25 * self.model.pixel_z - z)
        if np.any(self.bands == _SILICON):
            gap = np.maximum(gap, 2 * np.minimum(depth, self._signed_band(v, _SILICON)))
        if np.any(self.bands == _FILL):
            gap = np.minimum(gap, -2 * np.minimum(depth, self._signed_band(v, _FILL)))
        silicon[:] = winner - np.maximum(-gap, 0)
        fill[:] = winner - np.maximum(gap, 0)
