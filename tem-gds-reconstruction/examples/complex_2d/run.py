"""Build and score five independent, synthetic, doubly periodic layout cases."""

from __future__ import annotations

import argparse
import hashlib
from dataclasses import dataclass
from pathlib import Path

import gdstk
import numpy as np
from PIL import Image
from scipy.ndimage import label

from tem_gds.blind import evaluate
from tem_gds.export import export, interface_mesh
from tem_gds.geometry import Reconstruction
from tem_gds.project import Material, Project, save_mask, save_project, write_json
from tem_gds.workflow import build


PERIOD = (248.0, 176.0)
Z_BOUNDS = (-14.0, 54.0)
GRID_STEP = 2.0
MATERIALS = (
    Material(0, "Air", (242, 245, 248)),
    Material(1, "Silicon", (66, 97, 144)),
    Material(2, "Silicon oxide", (232, 149, 62)),
    Material(3, "Silicon nitride", (77, 160, 144)),
)
BRIDGE = (((-38, 65), (47, 112)), ((8, -18), (39, 92)), ((-16, 146), (38, 192)))
ISLANDS = (((19, 33), (72, 85)), ((89, 51), (146, 105)), ((159, 108), (224, 156)))
POLYGONS = (
    ((25, 39), (78, 26), (120, 61), (105, 104), (60, 128), (30, 100)),
    ((142, 88), (198, 59), (225, 87), (204, 132), (162, 143)),
)
RING_CENTER = (116, 85)
RING_OUTER = (60, 48)
RING_INNER = (26, 20)


@dataclass(frozen=True)
class Case:
    name: str
    description: str
    anchor: tuple[float, float]
    direction: tuple[float, float]
    orthogonal_offsets: tuple[float, float]
    probes: tuple[tuple[float, float], ...]
    width: int = 248


CASES = (
    Case("ring_hole", "Elliptical ring with a genuine interior hole", (116.5, 85.5), (1, 0),
         (0, 43), ((116, 85), (159, 85), (207, 85))),
    Case("seam_bridge", "Connected bridge crossing both periodic boundaries", (0.5, 85.5), (1, 0),
         (0, 25), ((1, 85), (247, 85), (19, 1), (19, 175))),
    Case("staggered_islands", "Three staggered islands with a lower, unseen third island", (45.5, 62.5), (1, 0),
         (0, 148), ((45, 63), (118, 65), (193, 131))),
    Case("oblique_polygons", "Two non-Manhattan polygons measured along a wrapping oblique cut", (115, 84), (1, 0.47),
         (-50, 70), ((66, 68), (179, 106), (125, 151)), 390),
    Case("no_edge_cut", "Negative control with all patterned edges outside the TEM cut", (45.5, 14.5), (1, 0),
         (0, 148), ((45, 63), (118, 65), (193, 131))),
)


def _layout(case: Case, path: Path) -> None:
    library = gdstk.Library(unit=1e-9, precision=0.01e-9)
    motif = library.new_cell("MOTIF")
    if case.name == "ring_hole":
        motif.add(*gdstk.boolean(gdstk.ellipse(RING_CENTER, RING_OUTER, tolerance=0.1),
                                 gdstk.ellipse(RING_CENTER, RING_INNER, tolerance=0.1), "not", layer=1))
    elif case.name == "oblique_polygons":
        motif.add(*(gdstk.Polygon(points, layer=1) for points in POLYGONS))
    else:
        boxes = BRIDGE if case.name == "seam_bridge" else ISLANDS
        motif.add(*(gdstk.rectangle(low, high, layer=1) for low, high in boxes))
    array = library.new_cell("ARRAY")
    array.add(*(gdstk.Reference(motif, origin=(i * PERIOD[0], j * PERIOD[1]))
                for i in (-1, 0, 1) for j in (-1, 0, 1)))
    library.write_gds(str(path))


def _box_distance(x: np.ndarray, y: np.ndarray, low, high) -> np.ndarray:
    px, py = PERIOD
    center_x, center_y = (np.array(low) + high) / 2
    half_x, half_y = (np.array(high) - low) / 2
    dx = np.abs((x - center_x + px / 2) % px - px / 2) - half_x
    dy = np.abs((y - center_y + py / 2) % py - py / 2) - half_y
    return -(np.hypot(np.maximum(dx, 0), np.maximum(dy, 0)) + np.minimum(np.maximum(dx, dy), 0))


def _polygon_distance(x: np.ndarray, y: np.ndarray, points) -> np.ndarray:
    points = np.asarray(points)
    edges = np.roll(points, -1, axis=0) - points
    return np.minimum.reduce([
        (dx * (y - start_y) - dy * (x - start_x)) / np.hypot(dx, dy)
        for (start_x, start_y), (dx, dy) in zip(points, edges)
    ])


def _height(case: Case, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    x, y = np.broadcast_arrays(np.mod(x, PERIOD[0]), np.mod(y, PERIOD[1]))
    if case.name == "ring_hole":
        u, v = x - RING_CENTER[0], y - RING_CENTER[1]
        outside = (1 - np.hypot(u / RING_OUTER[0], v / RING_OUTER[1])) * RING_OUTER[1]
        inside = (np.hypot(u / RING_INNER[0], v / RING_INNER[1]) - 1) * RING_INNER[1]
        distances = [np.minimum(outside, inside)]
        levels = [35]
    elif case.name == "oblique_polygons":
        distances = [_polygon_distance(x, y, vertices) for vertices in POLYGONS]
        levels = [35, 35]
    else:
        boxes = BRIDGE if case.name == "seam_bridge" else ISLANDS
        distances = [_box_distance(x, y, low, high) for low, high in boxes]
        levels = [35, 35, 35] if case.name == "seam_bridge" else [35, 35, 19]
    return np.maximum.reduce([height * np.clip((distance + 3.0) / 10.0 + 0.5, 0.0, 1.0)
                              for distance, height in zip(distances, levels)])


def _analytic_labels(case: Case, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> np.ndarray:
    """Independent taper, CD bias and topography-following film model."""
    height = _height(case, x, y)
    return np.select((z < height, z < height + 7, z < height + 12), (1, 2, 3)).astype(np.uint16)


def _inputs(case: Case, folder: Path) -> tuple[Project, np.ndarray, np.ndarray, np.ndarray]:
    layout = folder / "nominal.gds"
    _layout(case, layout)
    pixel_x = 1.0
    pixel_z = GRID_STEP
    direction = np.asarray(case.direction, dtype=float)
    direction /= np.linalg.norm(direction)
    anchor = np.asarray(case.anchor)
    anchor_column = anchor[0] - 0.5 if case.direction == (1, 0) else case.width / 2
    anchor_row = Z_BOUNDS[1] / pixel_z - 0.5
    sampled_s = (np.arange(case.width) - anchor_column) * pixel_x
    sampled_z = (anchor_row - np.arange(round((Z_BOUNDS[1] - Z_BOUNDS[0]) / pixel_z))) * pixel_z
    xy = anchor + sampled_s[:, None] * direction
    mask = _analytic_labels(case, xy[:, 0], xy[:, 1], sampled_z[:, None])
    source_mask = folder / "tem-mask.png"
    source_image = folder / "tem-colored.png"
    save_mask(mask, source_mask)
    palette = np.array([material.color for material in MATERIALS], dtype=np.uint8)
    Image.fromarray(palette[mask]).save(source_image)
    project = Project(layout, source_image, source_mask, "ARRAY", 1, 0, (0, 0), 0, PERIOD,
                      case.anchor, tuple(direction), (anchor_column, anchor_row), (pixel_x, pixel_z), False,
                      (GRID_STEP, GRID_STEP, GRID_STEP), MATERIALS, (0, 35))
    save_project(project, folder / "project.json")
    return project, mask, xy, sampled_z


def _truth(case: Case, path: Path) -> np.ndarray:
    x, y = (np.arange(0.5, extent / GRID_STEP) * GRID_STEP for extent in PERIOD)
    z = np.arange(Z_BOUNDS[0] + GRID_STEP / 2, Z_BOUNDS[1], GRID_STEP)
    values = _analytic_labels(case, x[None, None, :], y[None, :, None], z[:, None, None])
    np.savez_compressed(path, labels=values, origin_nm=[0, 0, Z_BOUNDS[0]],
                        spacing_nm=[GRID_STEP] * 3, metadata_json='{"voxel_axis_order":"zyx"}')
    return values


def _periodic_components(mask: np.ndarray) -> dict:
    components, count = label(mask)
    representative = np.arange(count + 1)

    def find(index):
        while representative[index] != index:
            index = representative[index]
        return index

    seams = []
    for first, last in ((components[:, 0], components[:, -1]), (components[0], components[-1])):
        overlap = (first != 0) & (last != 0)
        seams.append(int(np.count_nonzero(overlap)))
        for left, right in zip(first[overlap], last[overlap]):
            representative[find(left)] = find(right)
    return {"foreground_components_after_periodic_join": len({find(index) for index in range(1, count + 1)}),
            "opposite_face_contact_count_x_y": seams}


def _topology_plane(labels: np.ndarray, index: int) -> dict:
    material = labels[index] == 1
    return {"silicon": _periodic_components(material), "complement": _periodic_components(~material)}


def _topology_image(path: Path, truth: np.ndarray, reconstruction: np.ndarray, z: float) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Patch

    truth = truth == 1
    reconstruction = reconstruction == 1
    comparison = np.zeros((*truth.shape, 3), dtype=np.uint8)
    comparison[:] = (241, 244, 248)
    comparison[truth & reconstruction] = (66, 97, 144)
    comparison[truth & ~reconstruction] = (209, 57, 74)
    comparison[reconstruction & ~truth] = (231, 144, 51)
    figure = Figure(figsize=(11, 3.5), layout="constrained")
    FigureCanvasAgg(figure)
    figure.suptitle(f"Silicon in the periodic XY cell at z = {z:g} nm")
    tabs = ("Truth", "Reconstruction", "Agreement")
    for axis, view, caption in zip(figure.subplots(1, 3), (truth, reconstruction, comparison), tabs):
        axis.imshow(view, cmap="Blues", vmin=0, vmax=1, origin="lower", interpolation="nearest",
                    extent=(0, PERIOD[0], 0, PERIOD[1]))
        axis.set_title(caption, fontsize=9)
        axis.set_xlabel("X (nm)")
        axis.set_ylabel("Y (nm)")
    labels = ("Both", "Truth only", "Reconstruction only")
    colors = np.array([(66, 97, 144), (209, 57, 74), (231, 144, 51)]) / 255
    figure.legend(handles=[Patch(color=color, label=label) for color, label in zip(colors, labels)],
                  loc="outside lower center", ncol=3, frameon=False)
    figure.savefig(path, dpi=145)


def _summary(case: Case, output: Path) -> dict:
    folder = output / case.name
    folder.mkdir(parents=True, exist_ok=True)
    project, mask, xy, z = _inputs(case, folder)
    model = Reconstruction(project)
    direct = model.labels_at(xy[None, :, 0], xy[None, :, 1], z[:, None])
    continuous_mask_accuracy = float(np.mean(direct == mask))
    if continuous_mask_accuracy != 1.0:
        raise AssertionError(f"Continuous reconstructed section missed measured labels in {case.name}.")
    grid = build(project, model=model)
    export(grid, project, folder / "reconstruction", ("npz", "vtp"))
    reconstruction = folder / "reconstruction" / "volume.npz"
    with reconstruction.open("rb") as stream:
        frozen_hash = hashlib.file_digest(stream, "sha256").hexdigest()

    truth_path = folder / "truth.npz"
    truth = _truth(case, truth_path)
    scores = evaluate(folder / "project.json", reconstruction, truth_path, folder / "comparison",
                      held_out_offsets_nm=list(case.orthogonal_offsets))
    points, triangles, first, second = interface_mesh(grid)
    mesh_pairs = np.unique(np.sort(np.stack((first, second), axis=1), axis=1), axis=0).tolist()
    index = int((14 - Z_BOUNDS[0]) / GRID_STEP)
    topology_z = Z_BOUNDS[0] + (index + 0.5) * GRID_STEP
    truth_topology = _topology_plane(truth, index)
    reconstruction_topology = _topology_plane(grid.labels, index)
    _topology_image(folder / "xy-topology.png", truth[index], grid.labels[index], topology_z)
    probe_results = []
    for x, y in case.probes:
        ix, iy = int(x / GRID_STEP), int(y / GRID_STEP)
        probe_results.append({"xy_nm": [x, y], "z_nm": topology_z,
                              "truth_material_id": int(truth[index, iy, ix]),
                              "reconstruction_material_id": int(grid.labels[index, iy, ix]),
                              "truth_silicon_top_voxel_center_nm": _silicon_top(truth[:, iy, ix]),
                              "reconstruction_silicon_top_voxel_center_nm": _silicon_top(grid.labels[:, iy, ix])})
    result = {
        "case": case.name, "geometry": case.description, "period_nm": list(PERIOD),
        "frozen_reconstruction_sha256": frozen_hash,
        "continuous_input_pixel_accuracy": continuous_mask_accuracy,
        "voxel_input_pixel_accuracy": scores["observed_input_mask_resection"]["label_accuracy"],
        "voxel_label_accuracy": scores["volume"]["label_accuracy"],
        "non_air_mean_iou": scores["volume"]["mean_non_air_iou"],
        "per_material_iou": {row["name"]: row["iou"] for row in scores["volume"]["materials"]},
        "held_out_orthogonal_mean_iou": [part["mean_non_air_iou"] for part in scores["held_out_orthogonal_cuts"]],
        "same_z_probes": probe_results,
        "topology_z_nm": topology_z,
        "truth_topology": truth_topology, "reconstruction_topology": reconstruction_topology,
        "mesh": {"points": len(points), "triangles": len(triangles), "interface_material_pairs": mesh_pairs},
        "reconstruction_diagnostics": model.diagnostics,
    }
    if case.name == "ring_hole":
        assert [point["reconstruction_material_id"] == 1 for point in probe_results] == [False, True, False]
        assert reconstruction_topology["complement"]["foreground_components_after_periodic_join"] == 2
    if case.name == "seam_bridge":
        assert reconstruction_topology["silicon"]["foreground_components_after_periodic_join"] == 1
        assert all(reconstruction_topology["silicon"]["opposite_face_contact_count_x_y"])
    if case.name in {"staggered_islands", "oblique_polygons"}:
        expected = truth_topology["silicon"]["foreground_components_after_periodic_join"]
        assert reconstruction_topology["silicon"]["foreground_components_after_periodic_join"] == expected
    if case.name == "no_edge_cut":
        assert not model.diagnostics["measured_profile_positions_nm"]
        assert reconstruction_topology["silicon"]["foreground_components_after_periodic_join"] == 0
        assert all(point["reconstruction_material_id"] != 1 for point in probe_results)
    write_json(folder / "summary.json", result)
    print(f"{case.name}: input {result['voxel_input_pixel_accuracy']:.2%}, "
          f"solid mean IoU {result['non_air_mean_iou']:.3f}, held-out {result['held_out_orthogonal_mean_iou']}",
          flush=True)
    return result


def _silicon_top(column: np.ndarray) -> float | None:
    positions = np.flatnonzero(column == 1)
    return float(Z_BOUNDS[0] + (positions[-1] + 0.5) * GRID_STEP) if len(positions) else None


def _write_report(path: Path, results: list[dict]) -> None:
    lines = [
        "# 复杂双周期 GDS 验证", "",
        "输入为 248 × 176 nm 的双周期版图和一个已标注的合成 TEM 截面。"
        "重建与真值均在 2 nm 网格比较。每个真值体在重建体素写出并计算 SHA-256 后才采样。"
        "参考结构来自独立解析工艺模型，包含 CD 偏差、侧壁过渡及两层跟随表面起伏并保持固定 Z 向厚度的薄膜。", "",
        "体积和截面的 IoU 均为硅、氧化硅、氮化硅三种材料的算术平均。"
        "留出截面排除了与输入 TEM 共用的体素列。", "",
        "| 算例 | 输入 TEM 像素吻合率 | 体积平均 IoU | 两个留出正交截面 IoU | 硅连通分量（真值 / 重建） |",
        "| --- | ---: | ---: | --- | ---: |",
    ]
    names = {"ring_hole": "环孔", "seam_bridge": "跨周期桥接", "staggered_islands": "交错岛",
             "oblique_polygons": "非曼哈顿多边形", "no_edge_cut": "切面错过全部图形边缘"}
    for result in results:
        case = result["case"]
        first, second = result["held_out_orthogonal_mean_iou"]
        expected = result["truth_topology"]["silicon"]["foreground_components_after_periodic_join"]
        predicted = result["reconstruction_topology"]["silicon"]["foreground_components_after_periodic_join"]
        lines.append(f"| [{names[case]}]({case}/xy-topology.png) | {result['voxel_input_pixel_accuracy']:.2%} | "
                     f"{result['non_air_mean_iou']:.3f} | [{first:.3f}]({case}/comparison/held_out_01.png) / "
                     f"[{second:.3f}]({case}/comparison/held_out_02.png) | {expected} / {predicted} |")
    by_name = {result["case"]: result for result in results}
    bridge = by_name["seam_bridge"]
    true_contacts = " / ".join(map(str, bridge["truth_topology"]["silicon"]["opposite_face_contact_count_x_y"]))
    predicted_contacts = " / ".join(map(str, bridge["reconstruction_topology"]["silicon"]["opposite_face_contact_count_x_y"]))
    islands = by_name["staggered_islands"]
    third = islands["same_z_probes"][2]
    third_score = islands["held_out_orthogonal_mean_iou"][1]
    lines.extend(["", "## 可观察的差异", "",
                  "- 环孔在 z = 15 nm 保留一个硅环以及两个彼此分离的非硅区域。检测点覆盖环孔中心、环壁和外部。",
                  f"- 跨周期桥接在周期拼接后形成一个硅连通分量。沿 X / Y 接缝的相邻硅体素数为真值 {true_contacts}，重建 {predicted_contacts}。",
                  "- 交错岛重建了第三个岛的位置。"
                  f"它的硅顶面采样中心为 {third['reconstruction_silicon_top_voxel_center_nm']:g} nm，"
                  f"真值为 {third['truth_silicon_top_voxel_center_nm']:g} nm。穿过该岛的留出切面平均 IoU 为 {third_score:.3f}。",
                  "- 负对照中，TEM 记录的是平整膜堆。算法诊断未找到实测边缘，并延续该膜堆。参考结构在 z = 15 nm 有三个岛，重建在该高度没有硅岛。",
                  "", "各算例包含原始 GDS、TEM 图及标签、重建体素与 VTP 三角面、解析真值和逐材料指标。"
                  "完整指标及诊断保存在 [summary.json](summary.json)。", ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=root / "verify-output" / "complex-2d")
    parser.add_argument("--case", action="append", choices=[case.name for case in CASES])
    options = parser.parse_args()
    results = [_summary(case, options.output) for case in CASES if not options.case or case.name in options.case]
    if not options.case:
        write_json(options.output / "summary.json", {"cases": results})
        _write_report(options.output / "REPORT.md", results)


if __name__ == "__main__":
    main()
