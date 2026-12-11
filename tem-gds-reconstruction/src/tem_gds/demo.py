from pathlib import Path

import gdstk
import numpy as np
from PIL import Image

from .project import Material, Project, save_mask, save_project, write_json


PERIOD = (1440., 640.)
ORIGIN = (250., -180.)
ANGLE = 17.
MATERIALS = (
    Material(0, "空气", (244, 247, 250)),
    Material(1, "硅标记与衬底", (67, 99, 157), "Si (Silicon) - Palik"),
    Material(2, "氧化硅沟槽填充", (92, 164, 171), "SiO2 (Glass) - Palik"),
    Material(3, "氧化硅薄膜", (244, 173, 86), "SiO2 (Glass) - Palik"),
    Material(4, "氮化硅薄膜", (185, 117, 147), "Si3N4 (Silicon Nitride) - Phillip"),
    Material(5, "覆盖层（演示用玻璃）", (200, 194, 151), "SiO2 (Glass) - Palik"),
)

BF_MATERIALS = (
    Material(0, "空气", (240, 246, 250)),
    Material(1, "晶体硅 (Si)", (60, 91, 148), "Si (Silicon) - Palik"),
    Material(2, "沟槽填充 (SOD)", (92, 176, 172)),
    Material(3, "氧化硅 (SiO₂)", (232, 156, 79), "SiO2 (Glass) - Palik"),
    Material(4, "氮化硅 (SiN)", (185, 106, 145), "Si3N4 (Silicon Nitride) - Phillip"),
    Material(5, "光刻胶 (PR)", (202, 192, 140)),
)


def _layout(path: Path, continuous: bool = False) -> None:
    library = gdstk.Library(unit=1e-9, precision=0.1e-9)
    mark = library.new_cell("UNIT_MARK")
    if continuous:
        mark.add(gdstk.rectangle((360, 0), (1060, PERIOD[1]), layer=1))
    else:
        mark.add(gdstk.rectangle((360, 0), (1060, 280), layer=1),
                 gdstk.rectangle((360, 470), (1060, 640), layer=1))
    array = library.new_cell("MARK_ARRAY")
    rotation = np.deg2rad(ANGLE)
    transform = np.array([[np.cos(rotation), -np.sin(rotation)],
                          [np.sin(rotation), np.cos(rotation)]])
    for i in range(-1, 2):
        for j in range(-1, 2):
            offset = np.asarray(ORIGIN) + transform @ [i * PERIOD[0], j * PERIOD[1]]
            array.add(gdstk.Reference(mark, origin=offset, rotation=rotation))
    library.write_gds(str(path))


def truth(x, y, z):
    """Analytic synthetic process, independent of the reconstruction engine."""
    u = np.mod(x, PERIOD[0])
    v = np.mod(y + 165, PERIOD[1]) - 165
    signed_x = np.minimum(u - 392, 1011 - u)
    signed_y = np.minimum(v + 165, 278 - v)
    surface = -14 * np.clip(-np.minimum(signed_x, signed_y) / 80, 0, 1)
    sidewall_z = np.minimum(z, 0)
    body = ((u >= 392 + 0.17 * sidewall_z) & (u <= 1011 - 0.10 * sidewall_z)
            & (v <= 278 - 0.09 * sidewall_z))
    labels = np.zeros(np.broadcast_shapes(np.shape(x), np.shape(y), np.shape(z)), dtype=np.uint16)
    labels = np.where(z < 156, 5, labels)
    labels = np.where(z < surface + 28, 4, labels)
    labels = np.where(z < surface + 8, 3, labels)
    labels = np.where(z < surface, np.where(body | (z < -220), 1, 2), labels)
    return labels.astype(np.uint16)


def make_demo(folder: Path) -> Path:
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    gds = folder / "segmented.gds"
    _layout(gds)
    _layout(folder / "continuous.gds", continuous=True)
    cases = (
        ("full", (720., 151.), (1., 0.), 360),
        ("partial", (470., 151.), (1., 0.), 176),
        ("multi", (720., 151.), (1., 0.), 936),
        ("oblique", (720., 151.), (0.88, 0.48), 464),
    )
    palette = np.array([material.color for material in MATERIALS], dtype=np.uint8)
    for name, anchor, direction, width in cases:
        direction = np.asarray(direction) / np.linalg.norm(direction)
        height = 230
        anchor_px = ((width - 1.) / 2, 89.5)
        column = (np.arange(width) - anchor_px[0]) * 4
        z = (anchor_px[1] - np.arange(height))[:, None] * 2
        mask = truth(anchor[0] + direction[0] * column, anchor[1] + direction[1] * column, z)
        image_path = folder / f"{name}.png"
        mask_path = folder / f"{name}-labels.png"
        save_mask(mask, mask_path)
        Image.fromarray(palette[mask]).save(image_path)
        project = Project(gds, image_path, mask_path, "MARK_ARRAY", 1, 0, ORIGIN, ANGLE, PERIOD,
                          anchor, tuple(direction), anchor_px, (4., 2.), False, (12., 10., 2.),
                          MATERIALS, (-220., 0.), film_reference_nm=(720., 151.))
        save_project(project, folder / f"{name}.json")
        if name == "full":
            rng = np.random.default_rng(1701)
            gray = np.array([169, 58, 125, 190, 99, 151], dtype=np.uint8)[mask].astype(float)
            noise = rng.normal(0, 4, size=mask.shape) + rng.normal(0, 3, size=(1, width))
            Image.fromarray(np.clip(gray + noise, 0, 255).astype(np.uint8)).save(folder / "synthetic-grayscale.png")
            save_project(Project(**{**vars(project), "gds_path": folder / "continuous.gds"}),
                         folder / "continuous.json")

    write_json(folder / "scan.json", {"values": {"cd_x_nm": [-24, 0, 24], "depth_nm": [200, 220, 240]},
                                      "formats": ["npz", "lsf"]})
    return folder / "full.json"
