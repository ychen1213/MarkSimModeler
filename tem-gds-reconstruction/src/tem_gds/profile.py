"""Continuous TEM material fields inferred from an annotated section."""

from pathlib import Path

import numpy as np
from PIL import Image
from scipy.ndimage import distance_transform_edt, gaussian_filter

from .project import UNKNOWN


SMOOTHING_PIXELS = 0.55
MAX_GRAYSCALE_SHIFT_PX = 0.30


def _grayscale(path: Path | None, shape: tuple[int, int]) -> tuple[np.ndarray | None, str]:
    if path is None:
        return None, "no_source_image"
    try:
        with Image.open(path) as source:
            if source.size != shape[::-1]:
                return None, "image_mask_shape_mismatch"
            if source.mode in {"1", "L", "I", "F", "I;16", "I;16B", "I;16L"}:
                pixels = np.asarray(source, dtype=np.float32)
            else:
                rgb = np.asarray(source.convert("RGB"), dtype=np.float32)
                if np.percentile(np.ptp(rgb, axis=-1), 95) > 2:
                    return None, "color_image"
                pixels = rgb.mean(axis=-1)
    except OSError:
        return None, "unreadable_source_image"
    finite = np.isfinite(pixels)
    if not np.any(finite):
        return None, "invalid_intensity"
    low, high = np.percentile(pixels[finite], (2, 98))
    if high <= low:
        return None, "low_dynamic_range"
    values = (pixels - low) / (high - low)
    return values, "grayscale"


def _boundary_offsets(gray: np.ndarray, labels: np.ndarray, axis: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    values = gray if axis == 1 else gray.T
    phases = labels if axis == 1 else labels.T
    if values.shape[1] < 6:
        return np.empty(0, dtype=int), np.empty(0, dtype=int), np.empty(0)

    left = phases[:, 2:-3]
    right = phases[:, 3:-2]
    stable = ((left != right) & (left != UNKNOWN) & (right != UNKNOWN)
              & (left == phases[:, 1:-4]) & (left == phases[:, :-5])
              & (right == phases[:, 4:-1]) & (right == phases[:, 5:]))
    first, second = values[:, 2:-3], values[:, 3:-2]
    plateau_left = (values[:, :-5] + values[:, 1:-4]) / 2
    plateau_right = (values[:, 4:-1] + values[:, 5:]) / 2
    contrast = plateau_right - plateau_left
    noise = np.maximum(np.abs(values[:, :-5] - values[:, 1:-4]),
                       np.abs(values[:, 4:-1] - values[:, 5:]))
    gradient = second - first
    fraction = np.divide((plateau_left + plateau_right) / 2 - first, gradient,
                         out=np.zeros_like(gradient), where=np.abs(gradient) > 1e-12)
    usable = (stable & (np.abs(contrast) >= 0.08) & (noise <= 0.30 * np.abs(contrast))
              & (gradient * contrast > 0) & (np.abs(gradient) >= 0.25 * np.abs(contrast))
              & (fraction >= 0.1) & (fraction <= 0.9))
    rows, columns = np.nonzero(usable)
    offsets = np.clip(fraction[usable] - 0.5, -MAX_GRAYSCALE_SHIFT_PX, MAX_GRAYSCALE_SHIFT_PX)
    return rows, columns + 2, offsets


def _refine_boundaries(fields: np.ndarray, mask: np.ndarray, ids: np.ndarray,
                       gray: np.ndarray, span_nm: tuple[float, float]) -> tuple[int, float]:
    corrections = np.zeros_like(fields)
    counts = np.zeros(fields.shape, dtype=np.uint8)
    total, largest = 0, 0.0
    for axis, spacing in enumerate(span_nm):
        position, along, offsets = _boundary_offsets(gray, mask, axis)
        if not len(offsets):
            continue
        if axis == 1:
            y0, x0, y1, x1 = position, along, position, along + 1
        else:
            y0, x0, y1, x1 = along, position, along + 1, position
        a = np.searchsorted(ids, mask[y0, x0])
        b = np.searchsorted(ids, mask[y1, x1])
        d0 = fields[a, y0, x0] - fields[b, y0, x0]
        d1 = fields[a, y1, x1] - fields[b, y1, x1]
        # Move the score equality relative to its current position; this
        # preserves the contour fit if gray evidence shows a centered edge.
        correction = np.clip((d0 - d1) * offsets / 2, -0.30 * spacing, 0.30 * spacing)
        for material, change in ((a, correction), (b, -correction)):
            np.add.at(corrections, (material, y0, x0), change)
            np.add.at(corrections, (material, y1, x1), change)
            np.add.at(counts, (material, y0, x0), 1)
            np.add.at(counts, (material, y1, x1), 1)
        total += int(np.count_nonzero(np.abs(offsets) >= 1e-3))
        largest = max(largest, float(np.max(np.abs(offsets)) * spacing))

    np.divide(corrections, counts, out=corrections, where=counts != 0)
    fields += corrections
    return total, largest


def section_fields(mask: np.ndarray, filled: np.ndarray, ids: np.ndarray,
                   pixel_nm: tuple[float, float], source_path: Path | None) -> tuple[np.ndarray, dict]:
    """Return smooth distances in nm with the annotated phase winning at each pixel center."""
    span = pixel_nm[::-1]
    minimum = min(span)
    fields = np.empty((len(ids), *filled.shape), dtype=np.float32)
    extent = max(filled.shape[0] * span[0], filled.shape[1] * span[1])
    for field, material in zip(fields, ids):
        inside = filled == material
        if not np.any(inside):
            field.fill(-extent)
        elif np.all(inside):
            field.fill(extent)
        else:
            distance = distance_transform_edt(inside, sampling=span)
            distance -= distance_transform_edt(~inside, sampling=span)
            distance -= np.where(inside, 0.50 * minimum, -0.50 * minimum)
            smooth = gaussian_filter(distance, sigma=SMOOTHING_PIXELS, mode="nearest")
            field[:] = distance + np.clip(smooth - distance, -0.30 * minimum, 0.30 * minimum)

    gray, evidence = _grayscale(source_path, mask.shape)
    offset_count, largest = (0, 0.0) if gray is None else _refine_boundaries(fields, mask, ids, gray, span)
    margin = 0.12 * minimum
    for field, material in zip(fields, ids):
        inside = filled == material
        field[inside] = np.maximum(field[inside], margin)
        field[~inside] = np.minimum(field[~inside], -margin)
    return fields, {"source_intensity": evidence, "refined_edge_samples": offset_count,
                    "largest_gray_offset_nm": largest, "smoothing_sigma_source_px": SMOOTHING_PIXELS,
                    "gray_offset_limit_source_px": MAX_GRAYSCALE_SHIFT_PX}
