from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import distance_transform_edt

from .project import Material, UNKNOWN


def load_image(path: Path) -> np.ndarray:
    with Image.open(path) as source:
        if source.mode not in {"I;16", "I;16B", "I;16L", "I", "F"}:
            return np.asarray(source.convert("RGB"), dtype=np.uint8)
        gray = np.asarray(source, dtype=np.float32)
    finite = np.isfinite(gray)
    if not finite.any():
        raise ValueError("图像中没有可用像素。")
    low, high = np.percentile(gray[finite], [0.5, 99.5])
    if high <= low:
        low, high = float(gray[finite].min()), float(gray[finite].max())
    normalized = np.clip((np.where(finite, gray, low) - low) / max(high - low, 1e-12), 0.0, 1.0)
    return np.repeat(np.rint(255 * normalized).astype(np.uint8)[..., None], 3, axis=2)


def colors_to_labels(image: np.ndarray, materials: tuple[Material, ...], tolerance: float = 20) -> np.ndarray:
    """Use perceptual Lab distance to the nearest assigned color."""
    if not materials or not np.isfinite(tolerance) or tolerance < 0:
        raise ValueError("请先设置材料颜色和有效容差。")
    lab = cv2.cvtColor(np.asarray(image, dtype=np.float32) / 255, cv2.COLOR_RGB2LAB)
    palette = np.asarray([[entry.color for entry in materials]], dtype=np.float32) / 255
    palette_lab = cv2.cvtColor(palette, cv2.COLOR_RGB2LAB)[0]
    distance = np.full(image.shape[:2], np.inf, dtype=np.float32)
    labels = np.full(image.shape[:2], UNKNOWN, dtype=np.uint16)
    for entry, color in zip(materials, palette_lab, strict=True):
        candidate = np.sum((lab - color) ** 2, axis=-1)
        better = candidate < distance
        distance[better] = candidate[better]
        labels[better] = entry.id
    labels[distance > tolerance ** 2] = UNKNOWN
    return labels


def seeds_to_labels(image: np.ndarray, seeds: np.ndarray) -> np.ndarray:
    """Grow labels from strokes with a marker-controlled watershed."""
    if image.shape[:2] != seeds.shape:
        raise ValueError("种子和图像尺寸不一致。")
    active = seeds != UNKNOWN
    ids = np.unique(seeds[active])
    if len(ids) < 2:
        raise ValueError("请在两种或以上的材料中画种子。")
    markers = np.zeros(seeds.shape, dtype=np.int32)
    markers[active] = np.searchsorted(ids, seeds[active]) + 1
    blurred = cv2.GaussianBlur(np.ascontiguousarray(image, dtype=np.uint8), (3, 3), 0)
    # Padding prevents OpenCV from treating the real image border as a watershed.
    markers = cv2.watershed(np.pad(blurred, ((1, 1), (1, 1), (0, 0)), mode="edge"),
                            np.pad(markers, 1, mode="edge"))[1:-1, 1:-1]
    undecided = markers <= 0
    if undecided.any():
        if not (~undecided).any():
            raise ValueError("无法从当前种子确定分区，请增加笔画。")
        nearest = distance_transform_edt(undecided, return_distances=False, return_indices=True)
        markers = markers[tuple(nearest)]
    labels = ids[markers - 1].astype(np.uint16, copy=False)
    labels[active] = seeds[active]
    return labels
