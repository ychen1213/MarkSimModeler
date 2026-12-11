"""Dimensions and observation coverage for segmented BF alignment marks."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .project import Project


def observed_film_thickness(mask: np.ndarray, z_pixel_nm: float, material_ids) -> dict[int, float]:
    """Estimate thickness for regions appearing as a band in most TEM columns.

    Exclude columns where the material touches a crop edge or has multiple
    disjoint runs. The reported thickness describes the annotated image.
    """
    thickness = {}
    for material in material_ids:
        if material == 0:
            continue
        band = mask == material
        pixels = band.sum(axis=0)
        first = band.argmax(axis=0)
        end = len(band) - band[::-1].argmax(axis=0)
        usable = (pixels > 0) & (pixels == end - first) & (first > 0) & (end < len(band))
        if usable.mean() >= 0.5:
            thickness[material] = float(np.median(pixels[usable]) * z_pixel_nm)
    return thickness


def phase_seen(project: Project, interval_nm, tem_interval_nm) -> bool:
    """Check whether the calibrated TEM trace entered an XY phase band."""
    if not tem_interval_nm or len(tem_interval_nm) != 2:
        return False
    along = "xy".index(project.bf_stripe_axis)
    period = project.period_nm[along]
    start, stop = interval_nm
    lower, upper = sorted(project.cut_anchor_nm[along] + project.cut_direction[along] * s for s in tem_interval_nm)
    if upper - lower < 1e-8:
        return (lower - start) % period < stop - start
    image = math.floor((lower - start) / period)
    return any(min(upper, stop + n * period) > max(lower, start + n * period) for n in (image, image + 1))


def single_segment(phases, period_nm):
    """Return one segment's unwrapped interval, joining its pieces across a seam."""
    merged = []
    for phase in sorted(phases, key=lambda value: value["start_nm"]):
        kind = phase["kind"]
        if kind not in {"bridge", "slot"}:
            continue
        start, stop = phase["start_nm"], phase["stop_nm"]
        if merged and merged[-1][2] == kind and math.isclose(start, merged[-1][1], abs_tol=1e-5):
            merged[-1] = (merged[-1][0], stop, kind)
        else:
            merged.append((start, stop, kind))
    if len(merged) == 2:
        first, last = merged
        if first[2] == last[2] and first[0] < 1e-5 and abs(last[1] - period_nm) < 1e-5:
            merged = [(last[0], first[1] + period_nm, first[2])]
    return merged[0] if len(merged) == 1 else None


@dataclass(frozen=True)
class SegmentDimensions:
    source_period: float
    source_width: float
    source_center: float
    period: float
    width: float

    @property
    def center(self):
        return self.source_center * self.period / self.source_period

    @staticmethod
    def _map(coordinate, period, width, center, dest_period, dest_width, dest_center):
        location = np.asarray(coordinate) - center
        cycles = np.floor((location + period / 2) / period)
        offset = location - cycles * period
        distance = abs(offset)
        inside = distance * dest_width / width
        outside = dest_width / 2 + (distance - width / 2) * (dest_period - dest_width) / (period - width)
        return dest_center + cycles * dest_period + np.sign(offset) * np.where(distance <= width / 2, inside, outside)

    def to_source(self, coordinate):
        return self._map(coordinate, self.period, self.width, self.center,
                         self.source_period, self.source_width, self.source_center)

    def to_variant(self, coordinate):
        return self._map(coordinate, self.source_period, self.source_width, self.source_center,
                         self.period, self.width, self.center)


def phase_comparison(project: Project, metadata: dict, dimensions: SegmentDimensions | None = None) -> list[dict]:
    """Pick one ordinary and one contrasting phase, in the output cell coordinates."""
    along = "xy".index(project.bf_stripe_axis)
    bf_data = metadata.get("segmented_bf") or {}
    period = metadata.get("period_nm", project.period_nm)[along]
    scale = period / project.period_nm[along]
    phases = bf_data.get("phases", [])
    if not phases:
        return []
    phases = sorted(phases, key=lambda value: value["start_nm"])
    if len(phases) > 1 and phases[0]["kind"] == phases[-1]["kind"] and phases[0]["start_nm"] < 1e-5:
        source_period = project.period_nm[along]
        if abs(phases[-1]["stop_nm"] - source_period) < 1e-5:
            phases = phases[1:-1] + [{**phases[-1], "stop_nm": phases[0]["stop_nm"] + source_period}]
    widest = {}
    for phase in phases:
        kind = phase["kind"]
        if kind not in {"ordinary", "bridge", "slot", "segment"}:
            continue
        bounds = phase["start_nm"], phase["stop_nm"]
        lower, upper = dimensions.to_variant(bounds) if dimensions else np.asarray(bounds) * scale
        width = float(upper - lower)
        if width > 0 and (kind not in widest or width > widest[kind]["width_nm"]):
            widest[kind] = {"kind": kind, "width_nm": width, "coordinate_nm": float((lower + upper) / 2 % period),
                            "seen_in_tem": phase_seen(project, bounds, metadata.get("tem_interval_nm"))}
    if "ordinary" not in widest or len(widest) < 2:
        return []
    segment = max((value for key, value in widest.items() if key != "ordinary"), key=lambda item: item["width_nm"])
    return [widest["ordinary"], segment]
