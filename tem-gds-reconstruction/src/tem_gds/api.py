"""Public, non-interactive API for programs and reproducible scripts."""

from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

import numpy as np

from .export import export, interface_mesh
from .project import Grid, Material, Project, UNKNOWN, load_mask, load_project, save_mask, save_project
from .segmentation import colors_to_labels, load_image, seeds_to_labels
from .workflow import FORMATS, bf_section, build, section, sweep


class RegistrationNeedsConfirmation(ValueError):
    """Registration evidence is missing or supports more than one location."""

    def __init__(self, suggestion):
        super().__init__(suggestion.message)
        self.suggestion = suggestion


@dataclass
class ReconstructionResult:
    project: Project
    grid: Grid

    @cached_property
    def mesh(self):
        """Points (nm), triangles and the two material IDs of each interface."""
        return interface_mesh(self.grid)

    def section(self, direction="measured", offset_nm=0, *, continuous=True, span_nm=None):
        """Return abscissa, height (nm) and materials on a vertical cut."""
        return section(self.grid, self.project, direction, offset_nm, continuous=continuous, span_nm=span_nm)

    def bf_sections(self, *, continuous=True):
        """Return representative ordinary/segmented cross-stripe cuts for a BF project."""
        sections = []
        for phase in self.grid.metadata.get("bf_phase_comparison", []):
            transverse, z, labels = bf_section(self.grid, self.project, phase["coordinate_nm"], continuous=continuous)
            sections.append({**phase, "transverse_nm": transverse, "z_nm": z, "labels": labels})
        return sections

    def export(self, directory: str | Path, *, formats=FORMATS):
        formats = tuple(formats)
        return export(self.grid, self.project, Path(directory), formats=formats,
                      mesh=self.mesh if {"vtp", "stl", "lsf"}.intersection(formats) else None)


def reconstruct(project: Project | str | Path, *, variant: dict | None = None) -> ReconstructionResult:
    """Reconstruct an existing project without importing Qt or starting a window."""
    if not isinstance(project, Project):
        project = load_project(project)
    return ReconstructionResult(project, build(project, variant))


def run_sweep(project: Project | str | Path, scan: dict, directory: str | Path, *, progress=None, cancel=None):
    if not isinstance(project, Project):
        project = load_project(project)
    return sweep(project, scan, Path(directory), progress=progress, cancel=cancel)


def _read_labels(values):
    if isinstance(values, (str, Path)):
        return load_mask(Path(values))
    array = np.asarray(values)
    if array.ndim != 2 or array.dtype.kind not in "uib" or np.any(array < 0) or np.any(array > UNKNOWN):
        raise ValueError("掩膜或种子必须是二维整数材料 ID，未知像素用 65535。")
    return array.astype(np.uint16, copy=False)


def prepare_project(
    gds_path: str | Path,
    project_path: str | Path,
    *,
    pixel_nm,
    image_path: str | Path | None = None,
    mask: np.ndarray | str | Path | None = None,
    seeds: np.ndarray | str | Path | None = None,
    materials: tuple[Material, ...] | None = None,
    registration: dict | None = None,
    tem_anchor_px: tuple[float, float] | None = None,
    accept_ambiguous: bool = False,
    **project_settings,
) -> Project:
    """Prepare a saved project from an image, material labels and a GDS layout.

    An explicit registration can supply the cell/layer, XY lattice and cut. An
    optional roi_nm bounds period detection to a world-coordinate GDS rectangle.
    Missing values are inferred from repeated GDS geometry and the labeled section when
    the evidence permits. Unresolved suggestions carry their candidates on the
    raised RegistrationNeedsConfirmation.suggestion.
    """
    from .auto_registration import detect_period, suggest_cut
    from .geometry import load_layout

    gds_path, project_path = Path(gds_path).resolve(), Path(project_path).resolve()
    image_path = Path(image_path).resolve() if image_path is not None else None
    if mask is not None and seeds is not None:
        raise ValueError("请提供材料掩膜或分区种子中的一项。")
    if mask is not None:
        labels = _read_labels(mask)
        if image_path is not None and load_image(image_path).shape[:2] != labels.shape:
            raise ValueError("TEM 图像和材料掩膜尺寸不一致。")
    elif image_path is not None and seeds is not None:
        labels = seeds_to_labels(load_image(image_path), _read_labels(seeds))
    elif image_path is not None and materials is not None:
        labels = colors_to_labels(load_image(image_path), materials)
    else:
        raise ValueError("请提供材料掩膜，或使用 TEM 图像与分区种子/颜色表。")
    ids = set(map(int, np.unique(labels))) - {UNKNOWN}
    if not ids - {0}:
        raise ValueError("需要至少一个已标注的固体区域。")
    if materials is None:
        palette = ((237, 242, 248), (60, 91, 148), (92, 176, 172), (232, 156, 79), (171, 110, 159))
        materials = tuple(Material(i, "空气" if i == 0 else f"材料 {i}", palette[i % len(palette)])
                          for i in sorted(ids | {0}))
    if ids - {material.id for material in materials}:
        raise ValueError("掩膜包含材料表未声明的 ID。")
    pixel_nm = tuple(float(value) for value in np.broadcast_to(pixel_nm, (2,)))
    if not all(np.isfinite(value) and value > 0 for value in pixel_nm):
        raise ValueError("TEM 标尺必须是正的 nm/px。")
    if tem_anchor_px is None:
        height, width = labels.shape
        tem_anchor_px = (width / 2 - 0.5, height - 0.5)

    reg = {key: value for key, value in (registration or {}).items() if value is not None}
    roi_nm = reg.pop("roi_nm", None)
    layout_keys = ("cell", "layer", "datatype")
    lattice_keys = ("origin_nm", "period_nm")
    if not all(reg.get(key) is not None for key in layout_keys + lattice_keys):
        options = {"roi_nm": roi_nm} if roi_nm is not None else {}
        detection = detect_period(gds_path, **{key: reg.get(key) for key in layout_keys}, **options)
        for key in layout_keys:
            if reg.get(key) is None:
                reg[key] = getattr(detection, key)
        if any(reg.get(key) is None for key in lattice_keys):
            if detection.best is None or detection.ambiguous and not accept_ambiguous:
                raise RegistrationNeedsConfirmation(detection)
            for key in (*lattice_keys, "angle_deg"):
                reg.setdefault(key, getattr(detection.best, key))
    reg.setdefault("angle_deg", 0.0)
    reg.setdefault("flip_x", False)
    polygons = load_layout(gds_path, reg["cell"], reg["layer"], reg["datatype"])
    if not all(reg.get(key) is not None for key in ("cut_anchor_nm", "cut_direction")):
        suggest, options = suggest_cut, {}
        if project_settings.get("structure_type") == "segmented_bf":
            from .auto_registration import suggest_bf_cut

            suggest = suggest_bf_cut
            options = {"bf_stripe_axis": project_settings.get("bf_stripe_axis", "y"),
                       "bf_mask_polarity": project_settings.get("bf_mask_polarity", "silicon"), "materials": materials}
        cuts = suggest(
            polygons, labels, origin_nm=reg["origin_nm"], period_nm=reg["period_nm"], angle_deg=reg["angle_deg"],
            pixel_nm=pixel_nm, tem_anchor_px=tem_anchor_px, flip_x=reg["flip_x"],
            direction_hint=reg.get("cut_direction"), anchor_hint_nm=reg.get("cut_anchor_nm"),
            **options,
        )
        if cuts.best is None or cuts.ambiguous and not accept_ambiguous:
            raise RegistrationNeedsConfirmation(cuts)
        for key in ("cut_anchor_nm", "cut_direction"):
            reg.setdefault(key, getattr(cuts.best, key))

    sx, sz = pixel_nm
    extent = (*reg["period_nm"], labels.shape[0] * sz)
    step = np.asarray((2 * sx, 2 * sx, sz), dtype=float)
    step[:2] *= max(1, np.sqrt(np.prod(np.asarray(extent) / step) / 5_000_000))
    project_settings.setdefault("spacing_nm", tuple(step))
    mask_path = project_path.with_name(project_path.stem + "-labels.png")
    project = Project(gds_path=gds_path, image_path=image_path, mask_path=mask_path,
                      materials=materials, pixel_nm=pixel_nm, tem_anchor_px=tem_anchor_px,
                      **reg, **project_settings)
    save_mask(labels, mask_path)
    save_project(project, project_path)
    return project
