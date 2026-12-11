"""Evidence-based rectangular GDS repeats and TEM section suggestions."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
import re

import gdstk
import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.spatial import cKDTree

from .project import UNKNOWN


@dataclass(frozen=True)
class PeriodCandidate:
    origin_nm: tuple[float, float]
    period_nm: tuple[float, float]
    angle_deg: float
    confidence: float
    method: str
    overlap: tuple[float, float]
    repetitions: tuple[int, int]


@dataclass(frozen=True)
class PeriodDetection:
    candidates: tuple[PeriodCandidate, ...]
    ambiguous: bool
    message: str
    cell: str
    layer: int
    datatype: int

    @property
    def best(self) -> PeriodCandidate | None:
        return self.candidates[0] if self.candidates else None


@dataclass(frozen=True)
class CutCandidate:
    cut_anchor_nm: tuple[float, float]
    cut_direction: tuple[float, float]
    score: float
    offset_range_nm: tuple[float, float] | None
    material_id: int
    observed_edges: int = 0
    equivalent_offset_ranges_nm: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class CutDetection:
    candidates: tuple[CutCandidate, ...]
    ambiguous: bool
    message: str

    @property
    def best(self) -> CutCandidate | None:
        return self.candidates[0] if self.candidates else None


@dataclass(frozen=True)
class _Group:
    points: np.ndarray
    method: str
    angle: float | None = None
    steps: tuple[np.ndarray, ...] = ()


def _rotation(angle):
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, -s], [s, c]])


def _reference_groups(cell, scale, layer, datatype):
    def walk(parent, origin, transform, ancestors):
        by_family = defaultdict(list)
        for reference in parent.references:
            child = reference.cell
            if not isinstance(child, gdstk.Cell) or child.name in ancestors:
                continue
            key = child.name, reference.rotation, reference.magnification, reference.x_reflection
            by_family[key].append(reference)
        for (name, angle, magnification, reflected), references in by_family.items():
            child = references[0].cell
            if not child.get_polygons(layer=layer, datatype=datatype):
                continue
            locations = []
            declared_steps = []
            for reference in references:
                repetition = reference.repetition
                offsets = repetition.get_offsets()
                if not len(offsets):
                    offsets = np.zeros((1, 2))
                local = (offsets + reference.origin) * scale
                locations.extend(local @ transform.T + origin)
                if repetition.columns is not None:
                    if repetition.spacing is None:
                        vectors = (repetition.v1, repetition.v2)
                    else:
                        x, y = repetition.spacing
                        vectors = ((x, 0), (0, y))
                    declared_steps.extend(transform @ np.asarray(vector) * scale
                                          for count, vector in zip((repetition.columns, repetition.rows), vectors, strict=True)
                                          if count > 1)
            points = np.unique(locations, axis=0)
            reflection = np.diag((1, -1)) if reflected else np.eye(2)
            child_transform = transform @ (_rotation(angle) @ reflection) * magnification
            direction = child_transform[:, 0]
            if len(points) >= 4:
                angle_hint = float(np.arctan2(direction[1], direction[0]))
                yield _Group(points, "hierarchy", angle_hint, tuple(declared_steps))
            middle = points[np.argmin(np.linalg.norm(points - np.median(points, axis=0), axis=1))]
            yield from walk(child, middle, child_transform, ancestors | {name})

    yield from walk(cell, np.zeros(2), np.eye(2), {cell.name})


def _polygon_groups(polygons):
    # Tolerant shape buckets only nominate shifts. A polygon Boolean comparison
    # of the whole selected layer is required before any shift is reported.
    buckets = defaultdict(list)
    for v in polygons:
        edges = np.roll(v, -1, axis=0) - v
        perimeter = np.linalg.norm(edges, axis=1).sum()
        q = v - v.mean(axis=0)
        area = abs(np.sum(q[:, 0] * np.roll(q[:, 1], -1) - q[:, 1] * np.roll(q[:, 0], -1))) / 2
        if area <= 0 or perimeter <= 0:
            continue
        bounds = np.ptp(v, axis=0)
        descriptor = np.array([perimeter, area**0.5, *bounds])
        for target, points in buckets[len(v)]:
            if np.max(np.abs(descriptor - target) / np.maximum(target, 1e-8)) <= 0.025:
                points.append(v.mean(axis=0))
                break
        else:
            buckets[len(v)].append((descriptor, [v.mean(axis=0)]))
    for bucket in buckets.values():
        for _, points in bucket:
            if len(points) >= 4:
                yield _Group(np.unique(points, axis=0), "geometry")


def _group_steps(points, precision):
    tree = cKDTree(points)
    if len(points) <= 120:
        start, end = np.triu_indices(len(points), 1)
        deltas = points[end] - points[start]
    else:
        _, neighbors = tree.query(points, k=min(len(points), 18))
        deltas = (points[neighbors[:, 1:]] - points[:, None]).reshape(-1, 2)
        if len(deltas) > 100_000:
            deltas = deltas[::2]
    steps = _cluster_vectors(deltas, precision)
    if len(points) > 120:
        # Nearest neighbors alone can all lie on the shorter repeat axis.
        # Also compare adjacent points across rows of that established axis.
        extra = []
        for direction in steps[:3]:
            direction = direction / np.linalg.norm(direction)
            position = points @ direction
            transverse = points @ np.array([-direction[1], direction[0]])
            order = np.argsort(position)
            bands = np.split(order, np.flatnonzero(np.diff(position[order]) > 4 * precision) + 1)
            for band in bands:
                if len(band) > 1:
                    extra.extend(np.diff(points[band[np.argsort(transverse[band])]], axis=0))
        steps.extend(_cluster_vectors(np.asarray(extra).reshape(-1, 2), precision))
    return tree, steps


def _cluster_vectors(deltas, precision):
    deltas = deltas[np.linalg.norm(deltas, axis=1) > precision * 5]
    if not len(deltas):
        return []
    signs = np.where((deltas[:, 0] < -precision)
                     | ((np.abs(deltas[:, 0]) <= precision) & (deltas[:, 1] < 0)), -1, 1)
    deltas *= signs[:, None]
    # Detect nearby equivalent vectors across integer-grid rounding without
    # depending on the location of a bin boundary.
    vector_tree = cKDTree(deltas)
    used = np.zeros(len(deltas), dtype=bool)
    steps = []
    for index in np.argsort(np.linalg.norm(deltas, axis=1)):
        if used[index]:
            continue
        delta = deltas[index]
        radius = max(2.2 * precision, np.linalg.norm(delta) * 0.0005)
        matching = np.asarray(vector_tree.query_ball_point(delta, radius))
        used[matching] = True
        if len(matching) >= 2:
            steps.append(np.median(deltas[matching], axis=0))
        if len(steps) == 18:
            break
    return steps


def _axes(first, second, preferred):
    ref = 0.0 if preferred is None else preferred
    wanted = np.array([np.cos(ref), np.sin(ref)])
    if abs(first @ wanted / np.linalg.norm(first)) < abs(second @ wanted / np.linalg.norm(second)):
        first, second = second, first
    if first @ wanted < 0:
        first = -first
    if first[0] * second[1] - first[1] * second[0] < 0:
        second = -second
    direction = first + np.array([second[1], -second[0]])
    angle = float(np.arctan2(direction[1], direction[0]))
    if preferred is not None and abs(np.angle(np.exp(1j * (angle - ref)))) < 0.001:
        angle = ref
    basis = _rotation(angle)
    periods = np.array([first @ basis[:, 0], second @ basis[:, 1]])
    return basis, periods, angle


def _nomination(group, precision):
    if len(group.points) < 4:
        return
    tree, vectors = _group_steps(group.points, precision)
    for candidate in group.steps:
        if not any(min(np.linalg.norm(v - candidate), np.linalg.norm(v + candidate)) <= 3 * precision for v in vectors):
            vectors.append(candidate)
    for first, second in combinations(vectors, 2):
        af, bf = np.linalg.norm(first), np.linalg.norm(second)
        orthogonal_tolerance = min(0.02, max(0.001, 3 * precision / min(af, bf)))
        if abs(first @ second) > af * bf * orthogonal_tolerance:
            continue
        basis, periods, angle = _axes(first, second, group.angle)
        steps = (basis * periods).T
        tolerance = max(3.5 * precision, min(periods) * 0.002)
        queries = group.points[None] + np.array([steps[0], steps[1], steps.sum(axis=0)])[:, None]
        distances, _ = tree.query(queries.reshape(-1, 2))
        corners = np.all(distances.reshape(3, -1) <= tolerance, axis=0)
        if not np.any(corners):
            continue
        yield basis, periods, angle, float(np.mean(corners))


def _compare_period(polygons, basis, periods, precision, roi=None):
    # Restrict the comparison to the common finite-layout support so a finite
    # array is not penalized for not continuing outside the GDS.
    origin = polygons[0][0]
    transformed = [(v - origin) @ basis for v in polygons]
    quantum = max(precision / 4, 1e-6)
    if roi is None:
        window = None
        union = gdstk.boolean(transformed, [], "or", precision=quantum)
    else:
        window = (gdstk.rectangle(*roi).points - origin) @ basis
        union = gdstk.boolean(transformed, [window], "and", precision=quantum)
    total_area = sum(p.area() for p in union)
    if total_area <= 0:
        return None
    points = np.concatenate(transformed if window is None else [p.points for p in union])
    low, high = points.min(axis=0), points.max(axis=0)
    agreement = []
    for axis, period in enumerate(periods):
        shift = np.zeros(2)
        shift[axis] = period
        if np.any(low + shift >= high - quantum):
            return None
        clip = [gdstk.rectangle(low + shift, high)]
        if window is not None:
            visible = gdstk.boolean([window], [window + shift], "and", precision=quantum)
            clip = gdstk.boolean(clip, visible, "and", precision=quantum)
        original = gdstk.boolean(union, clip, "and", precision=quantum)
        translated = gdstk.boolean([p.points + shift for p in union], clip, "and", precision=quantum)
        combined = gdstk.boolean(original, translated, "or", precision=quantum)
        union_area = sum(p.area() for p in combined)
        if union_area < total_area * 0.12:
            return None
        matched = gdstk.boolean(original, translated, "and", precision=quantum)
        witnessed = gdstk.boolean(matched, [p.points - shift for p in matched], "or", precision=quantum)
        # A rough world-aligned box can clip partial copies near the corners
        # of a rotated array, even when the overlapping profile agrees.
        minimum_coverage = 0.94 if roi is None else 0.85
        if sum(p.area() for p in witnessed) < total_area * minimum_coverage:
            return None
        agreement.append(float(np.clip(sum(p.area() for p in matched) / union_area, 0, 1)))
    return tuple(agreement)


def _same_lattice(first, second, precision):
    turns = int(round((first.angle_deg - second.angle_deg) / 90))
    residual = abs(first.angle_deg - second.angle_deg - 90 * turns)
    other = second.period_nm if turns % 2 == 0 else second.period_nm[::-1]
    return residual < 0.15 and np.allclose(first.period_nm, other, rtol=0.002, atol=3 * precision)


def _origin_candidate(group, basis, periods, spread, roi):
    if roi is None:
        if group.method == "hierarchy":
            center = np.median(group.points, axis=0)
            return group.points[np.argmin(np.linalg.norm(group.points - center, axis=1))]
        local = spread @ basis
        center = (np.min(local, axis=0) + np.max(local, axis=0)) / 2
        return basis @ (center - periods / 2)

    p, q = periods
    offsets = np.array([[0, 0], [p, 0], [p, q], [0, q]]) @ basis.T
    lower = roi[0] - offsets.min(axis=0)
    upper = roi[1] - offsets.max(axis=0)
    if np.any(lower > upper):
        return None
    center = (lower + upper) / 2
    if group.method == "hierarchy":
        inside = np.all((group.points >= lower) & (group.points <= upper), axis=1)
        origins = group.points[inside]
        if len(origins):
            return origins[np.argmin(np.linalg.norm(origins - center, axis=1))]
    else:
        return center
    return None


def detect_period(path, cell=None, layer=None, datatype=None, *, roi_nm=None) -> PeriodDetection:
    """Find independently verified rectangular translations in a GDS layer.

    Repeated reference origins or congruent polygon centers must contain a
    rectangular group. Both translations must agree with the selected flattened
    layer, including all visible feature families. A single bbox does not imply
    a period. Optional ``roi_nm=(xmin, ymin, xmax, ymax)`` limits observation to
    that rectangle in GDS world coordinates. The proposed cell fits inside it.
    """
    roi = None
    if roi_nm is not None:
        coordinates = np.asarray(roi_nm, dtype=float)
        if coordinates.shape != (4,) or not np.isfinite(coordinates).all() or np.any(coordinates[:2] >= coordinates[2:]):
            raise ValueError("检测范围需要四个有限的 GDS 坐标 (xmin, ymin, xmax, ymax)，且宽高为正。")
        roi = coordinates.reshape(2, 2)
    library = gdstk.read_gds(str(Path(path)))
    scale = library.unit * 1e9
    precision = library.precision * 1e9
    if cell is not None:
        cells = [candidate for candidate in library.cells if candidate.name == cell]
    else:
        cells = sorted(library.top_level(), key=lambda item: (-len(item.references), item.name))
    for selected in cells:
        flattened = selected.get_polygons()
        layers = sorted({(p.layer, p.datatype) for p in flattened
                         if (layer is None or p.layer == layer) and (datatype is None or p.datatype == datatype)})
        if layers:
            layer, datatype = layers[0]
            polygons = [p.points * scale for p in flattened if (p.layer, p.datatype) == (layer, datatype)]
            break
    else:
        raise ValueError("指定的 GDS 单元或图层没有可用图形。")
    hierarchy = list(_reference_groups(selected, scale, layer, datatype))
    grouped_polygons = polygons
    if roi is not None:
        polygons = [p for p in polygons if np.all(p.max(axis=0) > roi[0]) and np.all(p.min(axis=0) < roi[1])]
        if not polygons:
            return PeriodDetection((), False, "圈定的检测范围内没有版图图形。", selected.name, int(layer), int(datatype))
        grouped_polygons = [p for p in polygons if np.all((p.mean(axis=0) >= roi[0]) & (p.mean(axis=0) <= roi[1]))]
        hierarchy = [_Group(group.points[np.all((group.points >= roi[0]) & (group.points <= roi[1]), axis=1)],
                            group.method, group.angle, group.steps) for group in hierarchy]
    spread = np.concatenate(polygons)
    nominees = []
    for group in hierarchy + list(_polygon_groups(grouped_polygons)):
        for basis, periods, angle, support in _nomination(group, precision):
            scores = (group.method == "hierarchy", support, -float(np.prod(periods)))
            nominees.append((scores, group, basis, periods, angle))
    nominees.sort(key=lambda item: item[0], reverse=True)
    candidates = []
    compared = []
    for _, group, basis, periods, angle in nominees:
        degrees = float(np.rad2deg(angle))
        dimensions = tuple(float(value) for value in periods)
        span = np.ptp(group.points @ basis, axis=0)
        repetitions = tuple(int(n) for n in np.maximum(2, np.rint(span / periods) + 1))
        origin = _origin_candidate(group, basis, periods, spread, roi)
        if origin is None:
            continue
        candidate = PeriodCandidate(tuple(float(v) for v in origin), dimensions, degrees, 0.0,
                                    group.method, (0.0, 0.0), repetitions)
        if any(_same_lattice(candidate, other, precision) for other in compared):
            continue
        compared.append(candidate)
        if len(compared) > 36:
            break
        overlap = _compare_period(polygons, basis, periods, precision, roi)
        if overlap is None or min(overlap) < 0.965:
            continue
        confidence = min(overlap)
        candidates.append(PeriodCandidate(candidate.origin_nm, dimensions, degrees, confidence,
                                          group.method, overlap, repetitions))
    # Prefer the smallest verified rectangular repeat. Raw overlap differences
    # below the GDS quantization tolerance should not promote a larger supercell.
    candidates.sort(key=lambda c: (np.prod(c.period_nm), -c.confidence, c.method != "hierarchy"))
    if candidates:
        best = candidates[0]
        primitive = [best]
        for item in candidates[1:]:
            turns = round((best.angle_deg - item.angle_deg) / 90)
            alt = item.period_nm if turns % 2 == 0 else item.period_nm[::-1]
            ratio = np.asarray(alt) / best.period_nm
            is_supercell = (abs(best.angle_deg - item.angle_deg - turns * 90) < 0.15
                            and np.allclose(ratio, np.rint(ratio), atol=0.004))
            if not is_supercell:
                primitive.append(item)
        candidates = primitive[:8]
    ambiguous = len(candidates) > 1
    if not candidates:
        if roi is None:
            message = "这一图层没有足够证据验证两个互相垂直的重复方向。请手动圈出周期。"
        else:
            message = "检测范围内未验证两个方向的重复。请扩大范围、多圈几组重复图形，或手动选单胞。"
    elif ambiguous:
        message = "版图存在多个经过几何验证的周期候选。请选取对应目标的单胞。"
    elif candidates[0].method == "geometry":
        message = "两个平移均通过版图几何验证。单胞原点取靠近版图中心的位置，可按需平移。"
    else:
        message = "重复单元在两个方向都与实际版图几何吻合。"
    return PeriodDetection(tuple(candidates), ambiguous, message, selected.name, int(layer), int(datatype))


def _section_profiles(labels):
    materials = np.unique(labels)
    valid = labels != UNKNOWN
    profiles = []
    for material in materials[(materials != 0) & (materials != UNKNOWN)]:
        hit = labels == material
        edges = np.count_nonzero((hit[:, 1:] != hit[:, :-1]) & valid[:, 1:] & valid[:, :-1], axis=1)
        fraction = hit.sum(axis=1) / np.maximum(valid.sum(axis=1), 1)
        rows = np.flatnonzero((edges >= 1) & (fraction >= 0.04) & (fraction <= 0.96) & (valid.mean(axis=1) >= 0.5))
        if len(rows):
            take = np.unique(np.round(np.linspace(0, len(rows) - 1, min(6, len(rows)))).astype(int))
            profiles.extend((int(material), valid[row], hit[row], int(edges[row])) for row in rows[take])
    return profiles


def _axis_profiles(footprint, axis, periods, samples):
    transverse = 1 - axis
    bounds = np.r_[0.0, periods[transverse], np.concatenate([p.points[:, transverse] for p in footprint])]
    bounds = np.unique(bounds.clip(0, periods[transverse]))
    if len(bounds) > 90:
        bounds = np.linspace(0.0, periods[transverse], 90)
    # Oblique polygon edges change the apparent widths within an interval.
    vectors = np.concatenate([np.roll(p.points, -1, axis=0) - p.points for p in footprint])
    if np.any(np.all(np.abs(vectors) > 1e-6, axis=1)):
        bounds = np.unique(np.r_[bounds, np.linspace(0.0, periods[transverse], 49)])
    intervals = np.column_stack((bounds[:-1], bounds[1:]))
    intervals = intervals[np.diff(intervals, axis=1)[:, 0] > max(periods) * 1e-8]
    along = np.arange(samples) * periods[axis] / samples
    probes = np.empty((len(intervals), samples, 2))
    probes[:, :, axis] = along
    probes[:, :, transverse] = intervals.mean(axis=1)[:, None]
    hits = np.asarray(gdstk.inside(probes.reshape(-1, 2), footprint)).reshape(len(intervals), samples)
    groups = []
    for (lower, upper), pattern in zip(intervals, hits, strict=True):
        if groups and np.array_equal(pattern, groups[-1][2]) and np.isclose(lower, groups[-1][1]):
            groups[-1] = groups[-1][0], upper, pattern
        elif np.any(pattern) and not np.all(pattern):
            groups.append((lower, upper, pattern))
    return groups


def _observed_fft(profiles, s, period, resolution):
    index = np.rint(s / period * resolution).astype(np.int64) % resolution
    weights, centered, lengths, energies = [], [], [], []
    for _, valid, hit, _ in profiles:
        phase = index[valid]
        count = np.bincount(phase, minlength=resolution)
        occupied = np.bincount(phase, weights=hit[valid], minlength=resolution)
        average = hit[valid].mean()
        weights.append(count)
        centered.append(occupied - count * average)
        lengths.append(len(phase))
        energies.append(len(phase) * average * (1 - average))
    return (np.fft.rfft(weights).conj(), np.fft.rfft(centered).conj(),
            np.asarray(lengths)[:, None], np.asarray(energies)[:, None])


def _phase_scores(pattern, observed, sigma):
    weights, centered, lengths, energies = observed
    nominal = gaussian_filter1d(pattern.astype(float), sigma, mode="wrap")
    transform = np.fft.rfft(nominal)
    covariance = np.fft.irfft(centered * transform)
    total = np.fft.irfft(weights * transform)
    squared = np.fft.irfft(weights * np.fft.rfft(nominal ** 2))
    variance = np.maximum(squared - total**2 / lengths, 0)
    norm = np.sqrt(variance * energies)
    raw_count = np.fft.irfft(weights * np.fft.rfft(pattern.astype(float)))
    enough_coverage = (raw_count >= 1.5) & (lengths - raw_count >= 1.5)
    return np.divide(covariance, norm, out=np.zeros_like(covariance), where=(norm > 1e-7) & enough_coverage)


def _weighted_peaks(score):
    previous, following = np.roll(score, 1), np.roll(score, -1)
    maximum = np.max(score)
    if maximum < 0.48:
        return []
    indices = np.flatnonzero((score >= previous) & (score >= following) & (score >= maximum - 0.055))
    peaks = []
    for index in sorted(indices, key=lambda i: (-score[i], i)):
        count = len(score)
        if any(min(abs(index - phase), count - abs(index - phase)) <= 3 for phase, _ in peaks):
            continue
        curvature = previous[index] + following[index] - 2 * score[index]
        correction = 0.5 * (previous[index] - following[index]) / curvature if curvature < -1e-12 else 0.0
        phase = (float(index) + np.clip(correction, -0.5, 0.5)) % count
        peaks.append((phase, int(index)))
        if len(peaks) == 4:
            break
    return peaks


def _axis_cuts(footprint, profiles, s, periods, pixel, direction_hint, anchor_hint):
    options = ((axis, sign) for axis in range(2) for sign in (1, -1))
    for axis, sign in options:
        direction = np.zeros(2)
        direction[axis] = sign
        if direction_hint is not None and np.linalg.norm(direction_hint - direction) > 1e-6:
            continue
        length = periods[axis]
        resolution = 2 ** int(np.ceil(np.log2(np.clip(2 * length / pixel, 256, 1024))))
        observed = _observed_fft(profiles, s * sign, length, resolution)
        sigma = max(1, resolution * 0.022, pixel * resolution / length * 0.6)
        minimum_band = min(pixel * 0.15, periods[1 - axis] * 0.005)
        patterns = [(low, high, pattern) for low, high, pattern in _axis_profiles(footprint, axis, periods, resolution)
                    if high - low >= minimum_band]
        ranges = defaultdict(list)
        for low, high, pattern in patterns:
            ranges[pattern.tobytes()].append((float(low), float(high)))
        for low, high, pattern in patterns:
            scores = _phase_scores(pattern, observed, sigma)
            maxima = scores.max(axis=0)
            for phase, index in _weighted_peaks(maxima):
                point = np.zeros(2)
                point[axis] = phase * length / resolution
                if anchor_hint is None:
                    point[1 - axis] = (low + high) / 2
                else:
                    inset = min((high - low) / 4, pixel * 0.01)
                    point[1 - axis] = np.clip(anchor_hint[1 - axis], low + inset, high - inset)
                material, _, _, edges = profiles[int(scores[:, index].argmax())]
                yield CutCandidate(tuple(map(float, point)), tuple(map(float, direction)),
                                   float(np.clip(maxima[index], 0, 1)), (float(low), float(high)), material, edges,
                                   tuple(ranges[pattern.tobytes()]))


def _oblique_cuts(footprint, profiles, s, periods, direction, hint):
    axes = [(np.arange(33) + 0.5) * period / 33 for period in periods]
    anchors = np.column_stack([v.ravel() for v in np.meshgrid(*axes, indexing="ij")])
    if hint is not None:
        anchors = np.vstack((hint, anchors))
    chosen = slice(None, None, max(1, len(s) // 192))
    queries = np.mod(anchors[:, None] + s[chosen, None] * direction, periods)
    labels = np.asarray(gdstk.inside(queries.reshape(-1, 2), footprint)).reshape(queries.shape[:2])
    maximum = np.zeros(len(anchors))
    identifiers = np.zeros(len(anchors), dtype=int)
    observed_edges = np.zeros_like(identifiers)
    for material, valid, hit, edges in profiles:
        good = valid[chosen]
        observed = hit[chosen][good].astype(float)
        if len(observed) < 3 or np.all(observed == observed[0]):
            continue
        observed -= observed.mean()
        nominal = labels[:, good].astype(float)
        nominal -= nominal.mean(axis=1)[:, None]
        numerator = nominal @ observed
        denominator = np.linalg.norm(nominal, axis=1) * np.linalg.norm(observed)
        score = np.divide(numerator, denominator, out=np.zeros_like(numerator), where=denominator > 1e-8)
        better = score > maximum
        maximum[better], identifiers[better] = score[better], material
        observed_edges[better] = edges
    for index in np.argsort(-maximum)[:20]:
        if maximum[index] < 0.48:
            break
        yield CutCandidate(tuple(map(float, anchors[index])), tuple(map(float, direction)),
                           float(np.clip(maximum[index], 0, 1)), None, int(identifiers[index]), int(observed_edges[index]))


def suggest_cut(polygons_nm, labels, *, origin_nm, period_nm, angle_deg=0.0,
                pixel_nm, tem_anchor_px, flip_x=False, direction_hint=None,
                anchor_hint_nm=None) -> CutDetection:
    """Rank nominal cut candidates by calibrated TEM material-profile agreement.

    Search along signed local X/Y axes by default. A supplied direction constrains
    the search, including for an oblique direction. Scores compare lateral shape
    and allow widths to differ. Repeated or transverse-equivalent profiles are
    reported explicitly; callers should ask the operator to confirm a candidate.
    """
    periods = np.asarray(period_nm, dtype=float)
    origin = np.asarray(origin_nm, dtype=float)
    if periods.shape != (2,) or origin.shape != (2,) or not np.isfinite([*periods, *origin, angle_deg]).all() or np.any(periods <= 0):
        raise ValueError("切线建议需要两个正的周期和有效的单胞坐标。")
    sx, sz = pixel_nm
    if not np.isfinite([sx, sz, *tem_anchor_px]).all() or min(sx, sz) <= 0:
        raise ValueError("请先标定有效的 TEM 像素尺寸和对应点。")
    if direction_hint is not None:
        direction_hint = np.asarray(direction_hint, dtype=float)
        if direction_hint.shape != (2,) or not np.isfinite(direction_hint).all() or not np.any(direction_hint):
            raise ValueError("切线方向提示必须是有效的 XY 向量。")
        direction_hint = direction_hint / np.linalg.norm(direction_hint)
    if anchor_hint_nm is not None:
        anchor_hint_nm = np.asarray(anchor_hint_nm, dtype=float)
        if anchor_hint_nm.shape != (2,) or not np.isfinite(anchor_hint_nm).all():
            raise ValueError("切线起点提示必须含有两个有限坐标。")
        anchor_hint_nm = anchor_hint_nm % periods
    labels = np.asarray(labels)
    if labels.ndim != 2 or min(labels.shape) < 2:
        return CutDetection((), False, "TEM 截面数据不足以确定切线。")
    height, width = labels.shape
    stride_x = max(1, width // 2048)
    stride_z = max(1, height // 160)
    profiles = _section_profiles(labels[::stride_z, ::stride_x])
    if not profiles:
        return CutDetection((), False, "TEM 标注中没有足够的横向材料边界，请在版图上手动选择切线。")
    s = (np.arange(0, width, stride_x) - tem_anchor_px[0]) * sx * (-1 if flip_x else 1)
    basis = _rotation(np.deg2rad(angle_deg))
    transformed = [(np.asarray(points) - origin) @ basis for points in polygons_nm]
    cell = [gdstk.rectangle((0, 0), periods)]
    footprint = gdstk.boolean(transformed, cell, "and", precision=max(1e-6, periods.max() * 1e-8))
    if not footprint:
        return CutDetection((), False, "选定单胞里没有图形，请检查单胞范围。")
    if direction_hint is not None and min(abs(direction_hint)) > 1e-6:
        candidates = list(_oblique_cuts(footprint, profiles, s, periods, direction_hint, anchor_hint_nm))
    else:
        candidates = list(_axis_cuts(footprint, profiles, s, periods, sx, direction_hint, anchor_hint_nm))
    if not candidates:
        return CutDetection((), False, "没有找到与 TEM 材料轮廓吻合的切线，请调整版图或手动点选。")
    best_score = max(candidate.score for candidate in candidates)

    def priority(candidate):
        distance = 0.0
        if anchor_hint_nm is not None:
            dxy = (np.asarray(candidate.cut_anchor_nm) - anchor_hint_nm + periods / 2) % periods - periods / 2
            distance = float(np.linalg.norm(dxy))
        return (candidate.score >= best_score - 0.035, -distance, candidate.score)

    distinct = []
    for candidate in sorted(candidates, key=priority, reverse=True):
        if candidate.score < best_score - 0.07:
            continue
        for other in distinct:
            residual = (np.asarray(candidate.cut_anchor_nm) - other.cut_anchor_nm + periods / 2) % periods - periods / 2
            if candidate.cut_direction == other.cut_direction and np.linalg.norm(residual) <= max(sx * 1.5, 1e-6):
                break
        else:
            distinct.append(candidate)
        if len(distinct) == 8:
            break
    best = distinct[0]
    interval = best.offset_range_nm
    offset_ambiguous = interval is not None and interval[1] - interval[0] > sx * 2
    ambiguous = len(distinct) > 1 or offset_ambiguous or best.observed_edges < 2
    if best.observed_edges < 2:
        message = "当前匹配依赖一条可见材料边界。请结合已知方向和取样位置确认。"
    elif ambiguous:
        message = "单张截面支持多个近似切线或一段等价的横向位置，请结合取样位置确认。"
    else:
        message = "已按标定尺寸匹配材料轮廓。请确认切线位置后再用于重建。"
    return CutDetection(tuple(distinct), ambiguous, message)


def _bf_profiles(labels, materials, polarity):
    silicon, filling = [], []
    for material in materials:
        name = f"{material.name} {material.lumerical}".casefold()
        if re.search(r"\bsod\b|spin[ -]?on dielectric", name, re.ASCII):
            filling.append(material.id)
        elif (re.search(r"\bsi\b|\bsilicon\b", name, re.ASCII) or "硅" in name) and not any(
            term in name for term in ("oxide", "nitride", "氧化", "氮化")
        ):
            silicon.append(material.id)
    if not silicon or not filling:
        return labels, False

    si = np.isin(labels, silicon)
    sod = np.isin(labels, filling)
    rows = np.flatnonzero(si.any(axis=1) & sod.any(axis=1))
    if not len(rows):
        return None, True
    foreground = si if polarity == "silicon" else sod
    identifier = silicon[0] if polarity == "silicon" else filling[0]
    section = np.where(foreground[rows], identifier, 0)
    section[labels[rows] == UNKNOWN] = UNKNOWN
    return (np.repeat(section, 2, axis=0) if len(rows) == 1 else section), True


def suggest_bf_cut(polygons_nm, labels, *, bf_stripe_axis="y", bf_mask_polarity="silicon",
                   materials=None, direction_hint=None, **calibration) -> CutDetection:
    """Suggest a segmented BF TEM cut from the two signed transverse directions.

    `bf_stripe_axis` follows the long silicon ribs in local cell coordinates.
    An explicit direction hint constrains the search. With both material roles
    declared, only rows spanning Si and SOD constrain phase; the mask polarity
    determines which of the two can match nominal polygon interiors. A uniform
    segment cut does not establish an in-plane phase or anchor by itself.
    """
    if bf_stripe_axis not in {"x", "y"} or bf_mask_polarity not in {"silicon", "trench"}:
        raise ValueError("分段 BF mark 需要有效的条纹方向和 GDS 图形含义。")
    labels = np.asarray(labels)
    if labels.ndim != 2 or min(labels.shape) < 2:
        return CutDetection((), False, "TEM 截面数据不足以确定切线。")
    profiles, declared = _bf_profiles(labels, () if materials is None else materials, bf_mask_polarity)
    if profiles is None:
        message = "当前 TEM 同一高度未见硅与 SOD 两种材料。请换用横穿条纹的截面，或按已知取样位置手动点选。"
        return CutDetection((), False, message)
    across = (0, 1) if bf_stripe_axis == "x" else (1, 0)
    directions = (across, tuple(-value for value in across)) if direction_hint is None else (direction_hint,)
    # The same polygon input is evaluated twice when the transverse sign is unknown.
    polygons = tuple(polygons_nm)
    results = [suggest_cut(polygons, profiles, direction_hint=axis, **calibration) for axis in directions]
    ranked = sorted((candidate for result in results for candidate in result.candidates),
                    key=lambda candidate: candidate.score, reverse=True)
    if not ranked:
        return CutDetection((), False, "未找到有依据的 BF 切面匹配。请检查条纹方向、GDS 图形含义和 TEM 中的硅与 SOD 标注。")
    best_score = ranked[0].score
    shortlist = [candidate for candidate in ranked if candidate.score >= best_score - 0.07]
    leaders = [result.best for result in results if result.best is not None and result.best in shortlist]
    candidates = tuple(sorted(dict.fromkeys(shortlist[:8 - len(leaders)] + leaders),
                              key=lambda candidate: candidate.score, reverse=True))
    interval = candidates[0].offset_range_nm
    ambiguous = (not declared or len(candidates) > 1 or candidates[0].observed_edges < 2
                 or (interval is not None and interval[1] - interval[0] > 2 * calibration["pixel_nm"][0]))
    if not declared:
        message = "请在材料表标明硅和 SOD，以核对相似轮廓是否来自标记本身。"
    elif ambiguous:
        message = "相似切线或等价区间仍须按实际 BF 取样位置确认。"
    else:
        message = "已按 BF 材料匹配轮廓。核对实际取样位置后应用。"
    return CutDetection(candidates, ambiguous, message)
