from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image


UNKNOWN = 65535


@dataclass(frozen=True)
class Material:
    id: int
    name: str
    color: tuple[int, int, int]
    lumerical: str = ""

    def __post_init__(self) -> None:
        if not 0 <= self.id < UNKNOWN or int(self.id) != self.id:
            raise ValueError("材料 ID 必须是 0–65534 的整数，其中 0 表示空气。")
        if len(self.color) != 3 or any(not 0 <= channel <= 255 for channel in self.color):
            raise ValueError(f"材料 {self.name} 的 RGB 颜色无效。")
        if not self.name.strip():
            raise ValueError("材料名称不能为空。")


@dataclass
class Project:
    gds_path: Path
    image_path: Path | None
    mask_path: Path
    cell: str
    layer: int
    datatype: int
    origin_nm: tuple[float, float]
    angle_deg: float
    period_nm: tuple[float, float]
    cut_anchor_nm: tuple[float, float]
    cut_direction: tuple[float, float]
    tem_anchor_px: tuple[float, float]
    pixel_nm: tuple[float, float]
    flip_x: bool
    spacing_nm: tuple[float, float, float]
    materials: tuple[Material, ...]
    depth_band_nm: tuple[float, float] | None = None
    profile_radius_nm: float | None = None
    fallback_edges: dict[str, int] = field(default_factory=dict)
    film_reference_nm: tuple[float, float] | None = None
    surface_spacing_nm: tuple[float, float, float] | None = None
    surface_mode: str = "continuous"
    structure_type: str = "general"
    bf_stripe_axis: str = "y"
    bf_mask_polarity: str = "silicon"

    def __post_init__(self) -> None:
        self.gds_path = Path(self.gds_path)
        self.mask_path = Path(self.mask_path)
        if self.image_path is not None:
            self.image_path = Path(self.image_path)
        for key, size in (
            ("origin_nm", 2), ("period_nm", 2), ("cut_anchor_nm", 2),
            ("cut_direction", 2), ("tem_anchor_px", 2), ("pixel_nm", 2),
            ("spacing_nm", 3), ("depth_band_nm", 2), ("film_reference_nm", 2), ("surface_spacing_nm", 3),
        ):
            values = getattr(self, key)
            if values is None and key in {"depth_band_nm", "film_reference_nm", "surface_spacing_nm"}:
                continue
            if values is None or len(values) != size or not all(math.isfinite(v) for v in values):
                raise ValueError(f"{key} 需要 {size} 个有限数值。")
            setattr(self, key, tuple(float(v) for v in values))
        if min(*self.period_nm, *self.pixel_nm, *self.spacing_nm) <= 0:
            raise ValueError("周期、标尺和网格步长都必须为正数。")
        if self.surface_spacing_nm is not None and min(self.surface_spacing_nm) <= 0:
            raise ValueError("连续表面采样步长必须为正数。")
        if self.surface_mode not in {"continuous", "voxel"}:
            raise ValueError("surface_mode 应为 continuous 或 voxel。")
        if self.structure_type not in {"general", "segmented_bf"}:
            raise ValueError("structure_type 应为 general 或 segmented_bf。")
        if self.bf_stripe_axis not in {"x", "y"}:
            raise ValueError("BF 条纹延伸方向应为 x 或 y。")
        if self.bf_mask_polarity not in {"silicon", "trench"}:
            raise ValueError("BF 版图图形应表示保留的硅（silicon）或刻蚀沟槽（trench）。")
        if not math.isfinite(self.angle_deg):
            raise ValueError("单胞转角必须为有限数值。")
        norm = math.hypot(*self.cut_direction)
        if norm == 0:
            raise ValueError("切线方向需要两个不同的点。")
        self.cut_direction = tuple(value / norm for value in self.cut_direction)
        if self.depth_band_nm is not None and self.depth_band_nm[0] >= self.depth_band_nm[1]:
            raise ValueError("标记底面的 Z 必须小于顶面。")
        if self.profile_radius_nm is not None and (
            not math.isfinite(self.profile_radius_nm) or self.profile_radius_nm <= 0
        ):
            raise ValueError("剖面修正范围必须为正数。")
        ids = [material.id for material in self.materials]
        if len(set(ids)) != len(ids) or 0 not in ids or len(ids) < 2:
            raise ValueError("材料表需要唯一 ID、0 号空气及至少一种固体。")


@dataclass
class Grid:
    labels: np.ndarray
    origin_nm: tuple[float, float, float]
    spacing_nm: tuple[float, float, float]
    metadata: dict = field(default_factory=dict)
    score_sampler: Callable[..., np.ndarray] | None = field(default=None, repr=False, compare=False)
    score_material_ids: tuple[int, ...] = ()
    surface_spacing_nm: tuple[float, float, float] | None = None

    def sample(self, x, y, z) -> np.ndarray:
        """Return material at local coordinates, including between voxel centers."""
        if self.score_sampler is not None:
            return np.asarray(self.score_material_ids, dtype=np.uint16)[self.score_sampler(x, y, z).argmax(axis=0)]
        nz, ny, nx = self.labels.shape
        dx, dy, dz = self.spacing_nm
        ox, oy, oz = self.origin_nm
        x, y, z = np.broadcast_arrays(x, y, z)
        ix = np.minimum(np.floor(np.mod((x - ox) / dx, nx)).astype(np.intp), nx - 1)
        iy = np.minimum(np.floor(np.mod((y - oy) / dy, ny)).astype(np.intp), ny - 1)
        iz = np.floor((z - oz) / dz).astype(np.intp)
        return np.where((iz >= 0) & (iz < nz), self.labels[iz.clip(0, nz - 1), iy, ix], 0)


def load_mask(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        values = np.asarray(image)
    if values.ndim != 2 or values.dtype.kind not in "bui" or np.any(values < 0) or np.any(values > UNKNOWN):
        raise ValueError("掩膜必须是二维整数 ID 图像。彩色 TEM 应先分区。")
    return values.astype(np.uint16, copy=True)


def save_mask(labels: np.ndarray, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(np.asarray(labels, dtype=np.uint16)).save(path)


def read_json(path: Path) -> dict:
    with Path(path).open(encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 根节点应为对象：{path}")
    return data


def write_json(path: Path, data: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def load_project(path: Path) -> Project:
    path = Path(path).resolve()
    data = read_json(path)
    if data.pop("schema_version", 1) != 1:
        raise ValueError("此程序支持版本 1 的工程文件。")
    for field_name in ("gds_path", "image_path", "mask_path"):
        if data.get(field_name) is not None:
            data[field_name] = (path.parent / data[field_name]).resolve()
    data.setdefault("image_path", None)
    data["materials"] = tuple(
        Material(**{**entry, "color": tuple(entry["color"])}) for entry in data["materials"]
    )
    return Project(**data)


def save_project(project: Project, path: Path) -> None:
    path = Path(path).resolve()
    data = asdict(project)
    for field_name in ("gds_path", "image_path", "mask_path"):
        value = data[field_name]
        if value is not None:
            value = value.resolve()
            data[field_name] = str(value.relative_to(path.parent) if value.is_relative_to(path.parent) else value)
    write_json(path, {"schema_version": 1, **data})
