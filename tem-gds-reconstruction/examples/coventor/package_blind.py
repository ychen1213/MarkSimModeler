"""Extract a blind image and preserve independent Coventor truth with explicit coordinates."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image


MATERIALS = (
    (0, "Air", (237, 242, 248), "", "Air"),
    (1, "Crystalline silicon", (60, 91, 148), "Si (Silicon) - Palik", "Si_Xtal"),
    (2, "TEOS oxide fill", (92, 176, 172), "SiO2 (Glass) - Palik", "SiO2_TEOS"),
    (3, "Silicon nitride liner", (232, 156, 79), "Si3N4 (Silicon Nitride) - Phillip", "Si3N4_LPCVD"),
    (4, "Hafnium oxide cap", (185, 106, 145), "", "HfOx"),
)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--reader", type=Path, default=Path("D:/CoventorProjects/VDATA_Standalone/vdata_standalone"))
    args = parser.parse_args()
    root = args.output.resolve()
    blind, truth = root / "blind_input", root / "truth"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(args.reader.resolve()))
    from reader import decode_vdata

    raw, meta = decode_vdata(truth / "ValidationSpecimen.vdata")
    step = round(meta["voxel_size_m"] * 1e9, 9)
    native_origin = np.round(np.asarray(meta["origin_m"]) * 1e9, 9)
    period = np.array((1600.0, 800.0))
    first = np.rint(-native_origin[:2] / step).astype(int)
    counts = np.rint(period / step).astype(int)
    if not np.allclose(native_origin[:2] + first * step, 0.0, atol=1e-6):
        raise ValueError("Native grid does not place the selected central period on voxel edges")
    if not np.allclose(counts * step, period, atol=1e-6):
        raise ValueError("Native grid step does not tile the selected central period")
    if np.any(first < 0) or np.any(first + counts > raw.shape[:2]):
        raise ValueError("Native output does not contain the entire central period")

    # Geometry and process coordinates are stored exclusively on the evaluator side.
    native_ids = {item["name"].rsplit("/", 1)[-1]: item["id"] for item in meta["materials"]}
    lookup = np.full(256, 65535, dtype=np.uint16)
    for mid, _, _, _, native_name in MATERIALS:
        lookup[native_ids[native_name]] = mid
    lookup[255] = 0
    labels = lookup[np.where(raw[..., 0] >= 64, raw[..., 1], raw[..., 2])]
    if np.any(labels == 65535):
        raise ValueError(f"Unmapped occupied native material IDs. Native palette: {meta['materials']}")

    # The analyzer uses z=0 at the lower image edge. Add a known air margin if
    # the native export crops away all top air at its minimal material bounds.
    nz = labels.shape[2]
    top_material_index = np.flatnonzero(np.any(labels != 0, axis=(0, 1)))[-1]
    air_padding = max(0, 6 - (nz - top_material_index - 1))
    if air_padding:
        labels = np.pad(labels, [(0, 0), (0, 0), (0, air_padding)], constant_values=0)
    x0, y0 = first.tolist()
    nx, ny = counts.tolist()
    truth_labels = np.ascontiguousarray(labels[x0:x0 + nx, y0:y0 + ny, :].transpose(2, 1, 0))
    if set(np.unique(truth_labels)) != {item[0] for item in MATERIALS}:
        raise ValueError("Native central cell did not contain all specified materials")

    phase_shift = 13
    cut_index = 32
    pixels = labels[x0 + phase_shift:x0 + phase_shift + nx, y0 + cut_index, :].T[::-1]
    if set(np.unique(pixels)) != {item[0] for item in MATERIALS}:
        raise ValueError("Chosen image does not contain all specified materials")
    colors = np.array([item[2] for item in MATERIALS], dtype=np.uint8)
    Image.fromarray(colors[pixels]).save(blind / "section.png")

    palette = [{"id": mid, "name": name, "color": color, "lumerical": lumerical}
               for mid, name, color, lumerical, _ in MATERIALS]
    calibration = {
        "figure_kind": "Material-colored virtual cross-section from a Coventor process simulation",
        "nominal_gds": "nominal.gds", "section_image": "section.png",
        "pixel_nm": [step, step], "z_datum": "lower image edge is z=0; columns increase along +x, rows decrease in z",
        "section_orientation": "parallel to nominal GDS X (X-Z section)",
        "materials": palette,
    }
    write_json(blind / "calibration.json", calibration)
    truth_info = {
        "length_unit": "nm", "voxel_axis_order": "zyx", "origin_nm": [0.0, 0.0, 0.0],
        "spacing_nm": [step] * 3, "shape_zyx": list(truth_labels.shape),
        "period_nm": period.tolist(), "materials": palette,
        "native_vdata_sha256": meta["source_sha256"],
        "native_origin_nm": native_origin.tolist(), "native_dimensions_xyz": meta["dimensions_xyz"],
        "native_plane_equations_preserved_in_source": meta["has_plane_equations"],
        "truth_crop_indices_xy": [[x0, x0 + nx], [y0, y0 + ny]],
        "fraction_to_label_rule": "majority occupancy; exact half assigned to material_1",
        "classifier_native_ids": {native_name: native_ids[native_name] for *_, native_name in MATERIALS},
        "top_air_padding_voxels": int(air_padding), "native_to_truth_offset_nm": [0.0, 0.0, -native_origin[2]],
    }
    np.savez_compressed(truth / "volume.npz", labels=truth_labels, origin_nm=np.zeros(3),
                        spacing_nm=[step] * 3, metadata_json=json.dumps(truth_info, ensure_ascii=False))
    write_json(truth / "volume_metadata.json", truth_info)
    write_json(truth / "alignment.json", {
        "x_image_lower_edge_nm": phase_shift * step,
        "y_cut_nm": (cut_index + 0.5) * step,
        "z_image_lower_edge_nm": 0.0,
        "x_image_first_pixel_center_nm": (phase_shift + 0.5) * step,
        "cut_direction": [1.0, 0.0], "pixel_nm": [step, step],
        "input_sha256": {file.name: digest(file) for file in sorted(blind.iterdir()) if file.is_file()},
    })
    print(f"Blind input: {blind}\nNative-derived truth: {truth / 'volume.npz'}", flush=True)


if __name__ == "__main__":
    main()
