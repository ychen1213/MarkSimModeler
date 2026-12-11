"""Export one material-labelled unit cell for viewing, analysis and Lumerical."""

from __future__ import annotations

import base64
import json
import struct
from collections import defaultdict
from functools import lru_cache
from itertools import product
from pathlib import Path

import numpy as np

from .mesh import sampled_interface_mesh
from .project import UNKNOWN, Grid, Project


def _mesh_mode(grid: Grid, mode: str) -> str:
    if mode == "auto":
        return "smooth" if grid.score_sampler is not None else "voxel"
    if mode not in {"smooth", "voxel"}:
        raise ValueError("三角面模式应为 smooth、voxel 或 auto。")
    if mode == "smooth" and grid.score_sampler is None:
        raise ValueError("该体素文件没有连续材料场。请选择体素边界三角面，或从工程重新生成。")
    return mode


def interface_mesh(grid: Grid, *, mode="auto") -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return XYZ points, indexed triangles and material IDs on both sides."""
    if _mesh_mode(grid, mode) == "smooth":
        return sampled_interface_mesh(grid)
    return _voxel_interface_mesh(grid)


def _voxel_interface_mesh(grid: Grid) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return shared XYZ vertices in nm and triangles facing from material A to B.

    Each interface appears once. On the finite cell boundary, the outside
    material ID is UNKNOWN. Opposite periodic faces are kept at their physical
    coordinates, so the cell can also be viewed and exported as a bounded solid.
    """
    labels = grid.labels
    lattice_shape = tuple(size + 1 for size in reversed(labels.shape))
    quads, negative, positive = [], [], []

    for axis in range(3):
        array_axis = 2 - axis
        padding = [(0, 0)] * 3
        padding[array_axis] = (1, 1)
        padded = np.pad(labels, padding, constant_values=UNKNOWN)
        lower = [slice(None)] * 3
        upper = [slice(None)] * 3
        lower[array_axis] = slice(None, -1)
        upper[array_axis] = slice(1, None)
        before, after = padded[tuple(lower)], padded[tuple(upper)]
        changed = before != after
        xyz = np.argwhere(changed)[:, ::-1]
        if not len(xyz):
            continue
        u = np.eye(3, dtype=np.int64)[(axis + 1) % 3]
        v = np.eye(3, dtype=np.int64)[(axis + 2) % 3]
        corners = np.stack((xyz, xyz + u, xyz + u + v, xyz + v), axis=-1)
        quads.append(np.ravel_multi_index(tuple(corners.transpose(1, 0, 2)), lattice_shape))
        negative.append(before[changed])
        positive.append(after[changed])

    if not quads:
        return (np.empty((0, 3)), np.empty((0, 3), dtype=np.int64),
                np.empty(0, dtype=labels.dtype), np.empty(0, dtype=labels.dtype))

    lattice_ids, corner_ids = np.unique(np.concatenate(quads), return_inverse=True)
    lattice_points = np.column_stack(np.unravel_index(lattice_ids, lattice_shape))
    points = lattice_points * np.asarray(grid.spacing_nm) + np.asarray(grid.origin_nm)
    triangles = corner_ids.reshape(-1, 4)[:, [0, 1, 2, 0, 2, 3]].reshape(-1, 3)
    return (points, triangles, np.repeat(np.concatenate(negative), 2),
            np.repeat(np.concatenate(positive), 2))


def _write_binary_array(stream, vtk_type, values, name=None, components=1):
    attributes = f'type="{vtk_type}" format="binary"'
    if name is not None:
        attributes += f' Name="{name}"'
    if components != 1:
        attributes += f' NumberOfComponents="{components}"'
    raw = values.tobytes(order="C")
    stream.write(f"<DataArray {attributes}>".encode("ascii"))
    stream.write(base64.b64encode(struct.pack("<Q", len(raw)) + raw))
    stream.write(b"</DataArray>\n")


def _write_vtp(path: Path, mesh) -> None:
    points, triangles, material_a, material_b = mesh
    with path.open("wb") as stream:
        stream.write((
            '<?xml version="1.0"?>\n'
            '<VTKFile type="PolyData" version="1.0" byte_order="LittleEndian" header_type="UInt64">\n'
            '<PolyData>\n'
            f'<Piece NumberOfPoints="{len(points)}" NumberOfPolys="{len(triangles)}" '
            'NumberOfVerts="0" NumberOfLines="0" NumberOfStrips="0">\n'
            '<CellData Scalars="material_a">\n'
        ).encode("ascii"))
        _write_binary_array(stream, "UInt16", material_a.astype("<u2", copy=False), "material_a")
        _write_binary_array(stream, "UInt16", material_b.astype("<u2", copy=False), "material_b")
        stream.write(b"</CellData>\n<Points>\n")
        _write_binary_array(stream, "Float64", points.astype("<f8", copy=False), components=3)
        stream.write(b"</Points>\n<Polys>\n")
        _write_binary_array(stream, "Int64", triangles.astype("<i8", copy=False), "connectivity")
        offsets = np.arange(1, len(triangles) + 1, dtype="<i8") * 3
        _write_binary_array(stream, "Int64", offsets, "offsets")
        stream.write(b"</Polys>\n</Piece>\n</PolyData>\n</VTKFile>\n")


def _write_stl(path: Path, points: np.ndarray, triangles: np.ndarray) -> None:
    records = np.zeros(len(triangles), dtype=[
        ("normal", "<f4", (3,)), ("vertices", "<f4", (3, 3)), ("attribute", "<u2"),
    ])
    for start in range(0, len(triangles), 65_536):
        batch = records[start:start + 65_536]
        # STL coordinates are float32, but small valid facets still need their
        # normals calculated and normalized at float64 precision.
        vertices = points[triangles[start:start + len(batch)]].astype(np.float64, copy=False)
        normals = np.cross(vertices[:, 1] - vertices[:, 0], vertices[:, 2] - vertices[:, 0])
        batch["normal"] = normals / np.linalg.norm(normals, axis=1, keepdims=True)
        batch["vertices"] = vertices

    with path.open("wb") as stream:
        stream.write(b"TEM/GDS unit cell - length unit nm".ljust(80, b" "))
        stream.write(struct.pack("<I", len(records)))
        records.tofile(stream)


def _stl_boundary(points, triangles):
    """Use STL's float32 precision before checking mesh topology."""
    vertices, indices = np.unique(triangles, return_inverse=True)
    point_data, remap = np.unique(points[vertices].astype(np.float32), axis=0, return_inverse=True)
    faces = remap[indices.reshape(-1, 3)]
    v = point_data[faces].astype(np.float64)
    nonzero = np.any(np.cross(v[:, 1] - v[:, 0], v[:, 2] - v[:, 0]) != 0, axis=1)
    return point_data, faces[nonzero], int(np.count_nonzero(~nonzero))


def _surface_manifold(triangles):
    """Check opposite edge winding and a single incident face fan per vertex."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    if not triangles.size or len(triangles) % 2:
        return False
    ends = np.roll(triangles, -1, axis=1)
    directed = np.stack((triangles.ravel(), ends.ravel()), axis=1)
    keys = np.sort(directed, axis=1)
    order = np.lexsort((keys[:, 1], keys[:, 0]))
    left, right = order[::2], order[1::2]
    if (not np.array_equal(directed[left], directed[right, ::-1])
            or np.any(np.all(keys[left[1:]] == keys[left[:-1]], axis=1))):
        return False
    ends = np.roll(np.arange(triangles.size).reshape(-1, 3), -1, axis=1).ravel()
    row = np.r_[left, ends[left]]
    col = np.r_[ends[right], right]
    graph = coo_matrix((np.ones(row.size, dtype=bool), (row, col)), shape=(triangles.size,) * 2).tocsr()
    fan_count = connected_components(graph, directed=False, return_labels=False)
    return bool(fan_count == np.unique(triangles).size)


@lru_cache(maxsize=1)
def _nonmanifold_patterns() -> np.ndarray:
    """Look up the 2x2x2 neighbourhoods with a non-manifold boundary vertex."""
    pairs = []
    for axis in range(3):
        u, v = (axis + 1) % 3, (axis + 2) % 3
        for su, sv in product(range(2), repeat=2):
            lower = (su << u) | (sv << v)
            upper = lower | (1 << axis)
            pairs.append((lower, upper, 2 * u + su, 2 * v + sv))

    invalid = np.zeros(256, dtype=bool)
    for pattern in range(1, 255):
        links = defaultdict(list)
        for lower, upper, u, v in pairs:
            if ((pattern >> lower) ^ (pattern >> upper)) & 1:
                links[u].append(v)
                links[v].append(u)
        if any(len(neighbours) != 2 for neighbours in links.values()):
            invalid[pattern] = True
            continue
        # A manifold vertex has one closed cycle on a small sphere around it.
        frontier = [next(iter(links))]
        visited = set(frontier)
        while frontier:
            for neighbour in links[frontier.pop()]:
                if neighbour not in visited:
                    visited.add(neighbour)
                    frontier.append(neighbour)
        invalid[pattern] = len(visited) != len(links)
    return invalid


def _is_manifold(labels: np.ndarray, material_id: int) -> bool:
    occupancy = np.pad(labels == material_id, 1).astype(np.uint8)
    nz, ny, nx = (size + 1 for size in labels.shape)
    patterns = np.zeros((nz, ny, nx), dtype=np.uint8)
    for z, y, x in product(range(2), repeat=3):
        patterns |= occupancy[z:z + nz, y:y + ny, x:x + nx] << (4 * z + 2 * y + x)
    return not np.any(_nonmanifold_patterns()[patterns])


def _voxel_boxes(labels: np.ndarray) -> dict[int, list[tuple[int, ...]]]:
    """Merge equal row runs in Y, then equal rectangles in Z without changing voxels."""
    boxes = defaultdict(list)
    open_slabs = {}
    for z, plane in enumerate(labels):
        rectangles = set()
        open_rows = {}
        for y, row in enumerate(plane):
            x_edges = np.r_[0, np.flatnonzero(row[:-1] != row[1:]) + 1, len(row)]
            next_rows = {}
            for x0, x1 in zip(x_edges[:-1].tolist(), x_edges[1:].tolist()):
                material = int(row[x0])
                if material != 0:
                    key = (material, x0, x1)
                    next_rows[key] = open_rows.pop(key, y)
            rectangles.update((*key, y0, y) for key, y0 in open_rows.items())
            open_rows = next_rows
        rectangles.update((*key, y0, plane.shape[0]) for key, y0 in open_rows.items())

        next_slabs = {key: open_slabs.pop(key, z) for key in rectangles}
        for (material, x0, x1, y0, y1), z0 in open_slabs.items():
            boxes[material].append((x0, x1, y0, y1, z0, z))
        open_slabs = next_slabs
    for (material, x0, x1, y0, y1), z0 in open_slabs.items():
        boxes[material].append((x0, x1, y0, y1, z0, labels.shape[0]))
    return {material: sorted(runs) for material, runs in boxes.items()}


def _lsf_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _lsf_boxes(solid: dict) -> list[str]:
    filename = _lsf_string(solid["boxes"])
    material_id = solid["id"]
    return [
        f"tem_boxes=readdata(tem_folder+{filename});",
        "for (tem_row=1:size(tem_boxes,1)) {",
        "  addrect;",
        f'  set("name","material_{material_id}_box_"+num2str(tem_row));',
        '  set("x min",1e-9*(tem_origin(1)+tem_spacing(1)*tem_boxes(tem_row,1)));',
        '  set("x max",1e-9*(tem_origin(1)+tem_spacing(1)*tem_boxes(tem_row,2)));',
        '  set("y min",1e-9*(tem_origin(2)+tem_spacing(2)*tem_boxes(tem_row,3)));',
        '  set("y max",1e-9*(tem_origin(2)+tem_spacing(2)*tem_boxes(tem_row,4)));',
        '  set("z min",1e-9*(tem_origin(3)+tem_spacing(3)*tem_boxes(tem_row,5)));',
        '  set("z max",1e-9*(tem_origin(3)+tem_spacing(3)*tem_boxes(tem_row,6)));',
        "  tem_set_material(tem_material);",
        "}",
    ]


def _lsf_smooth_bundle(solids: list[dict]) -> list[str]:
    # The entire group uses one geometry representation. An error in the
    # continuous import leaves the explicit voxel option available for retry.
    lines = ['tem_surface_error="";', 'if (tem_use_smooth) {', '  try {']
    for solid in (entry for entry in solids if entry["indexed_vertices"]):
        vertices = _lsf_string(solid["indexed_vertices"])
        faces = _lsf_string(solid["indexed_facets"])
        material = _lsf_string(solid["lumerical"])
        lines.extend([
            f"    tem_vertices=readdata(tem_folder+{vertices});",
            f"    tem_faces=readdata(tem_folder+{faces});",
            "    tem_facets=reshape(transpose(tem_faces),[3,1,size(tem_faces,1)]);",
            "    addplanarsolid;",
            f'    set("name","material_{solid["id"]}");',
            '    set("vertices",tem_vertices*1e-9);',
            '    set("facets",tem_facets);',
            f"    tem_set_material({material});",
        ])
    lines.extend([
        "  } catch(tem_surface_error);",
        '  if (tem_surface_error!="") {',
        "    selectall;",
        "    delete; # Remove only partially imported children in the new geometry group.",
        "    groupscope(tem_previous_scope);",
        '    error("Indexed surface import failed. Set tem_use_smooth=0 to import voxel boxes. "+tem_surface_error);',
        "  }",
        "} else {",
        '  ?"Importing exact voxel boxes for the entire unit cell.";',
    ])
    for solid in solids:
        if solid["boxes"]:
            lines.append(f'  tem_material={_lsf_string(solid["lumerical"])};')
            lines.extend(f"  {line}" for line in _lsf_boxes(solid))
    lines.append("}")
    return lines


def _write_lsf(path: Path, grid: Grid, solids: list[dict], *, smooth: bool, valid_surface: bool) -> None:
    origin = ",".join(f"{value:.17g}" for value in grid.origin_nm)
    spacing = ",".join(f"{value:.17g}" for value in grid.spacing_nm)
    vertex_radius_m = min(1e-12, min(grid.spacing_nm) * 1e-10)
    switch = "tem_use_smooth" if smooth else "tem_use_stl"
    lines = [
        "# Open and run this file in Ansys Lumerical FDTD Layout Mode.",
        "# When pasting into the Script Prompt, set the working directory to this bundle first.",
        f"# Set {switch}=0 below to import all regions as exact merged voxel boxes.",
        "# The script groups geometry and leaves the rest of the project intact.",
        f"{switch}=1;",
        f"tem_origin=[{origin}];",
        f"tem_spacing=[{spacing}];",
        "tem_script=currentscriptname;",
        "tem_folder=pwd;",
        'if (tem_script!="prompt") {',
        "  tem_script_folder=filedirectory(tem_script);",
        '  if (tem_script_folder!="") { tem_folder=tem_script_folder; }',
        "}",
        'tem_folder=tem_folder+"/";',
    ]
    if smooth:
        if not valid_surface:
            lines.extend([
                "if (tem_use_smooth) {",
                '  error("A smooth solid did not pass the topology check. See metadata.json, or set tem_use_smooth=0 to import voxel boxes.");',
                "}",
            ])
        for solid in (entry for entry in solids if entry["indexed_vertices"]):
            for key in ("indexed_vertices", "indexed_facets"):
                filename = _lsf_string(solid[key])
                lines.extend([
                    f"if (tem_use_smooth & !fileexists(tem_folder+{filename})) {{",
                    f'  error("The bundle is missing "+tem_folder+{filename}+". Set tem_use_smooth=0 for voxel boxes.");',
                    "}",
                ])
    for solid in solids:
        if not solid["boxes"]:
            continue
        boxes_file = _lsf_string(solid["boxes"])
        lines.extend([
            f"if (!fileexists(tem_folder+{boxes_file})) {{",
            f'  error("Geometry bundle is missing "+tem_folder+{boxes_file});',
            "}",
        ])
    lines.extend([
        "",
        "tem_previous_scope=groupscope;",
        'groupscope("::model");',
        'tem_group="TEM_GDS_unit_cell";',
        "tem_suffix=1;",
        'for (0;getnamednumber("::model::"+tem_group)>0;0) {',
        '  tem_group="TEM_GDS_unit_cell_"+num2str(tem_suffix);',
        "  tem_suffix=tem_suffix+1;",
        "}",
        "addstructuregroup;",
        'set("name",tem_group);',
        'groupscope("::model::"+tem_group);',
        "",
        "function tem_set_material(tem_material) {",
        "  if (materialexists(tem_material)) {",
        '    set("material",tem_material);',
        "  } else {",
        '    set("material","<Object defined dielectric>");',
        '    set("index",1);',
        "  }",
        "}",
        "",
    ])
    for solid in solids:
        material_id = solid["id"]
        material = _lsf_string(solid["lumerical"])
        lines.extend([
            f"tem_material={material};",
            "if (!materialexists(tem_material)) {",
            f'  ?("Material {material_id} uses geometry-only n=1. Assign a database material: "+tem_material);',
            "}",
        ])
    if smooth:
        lines.extend(_lsf_smooth_bundle(solids))
        legacy_solids = []
    else:
        legacy_solids = solids
    for solid in legacy_solids:
        material_id = solid["id"]
        material = _lsf_string(solid["lumerical"])
        stl_file = _lsf_string(solid["stl"])
        lines.extend([f"tem_material={material};", "tem_stl_imported=0;"])
        if solid["stl_manifold"]:
            lines.extend([
                f"if (tem_use_stl & fileexists(tem_folder+{stl_file})) {{",
                '  tem_stl_error="";',
                "  try {",
                f"    stlimport(tem_folder+{stl_file},1e-9,{vertex_radius_m:.17g},0);",
                "    tem_stl_imported=1;",
                "  } catch(tem_stl_error);",
                "  if (tem_stl_imported) {",
                f'    set("name","material_{material_id}");',
                "    tem_set_material(tem_material);",
                "  } else {",
                "    ?tem_stl_error;",
                "  }",
                "}",
            ])
        lines.extend(["if (!tem_stl_imported) {", *(f"  {line}" for line in _lsf_boxes(solid)), "}", ""])
    lines.extend(['groupscope(tem_previous_scope);', '# save(tem_folder+"tem_gds_unit_cell.fsp");', ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def export(grid: Grid, project: Project, output: Path, formats=("npz", "vtp", "lsf"), *,
           mesh_mode="auto", mesh=None) -> dict:
    """Write selected formats. An optional precomputed mesh must match mesh_mode."""
    formats = set(formats)
    unsupported = formats - {"npz", "vtp", "stl", "lsf"}
    if unsupported:
        raise ValueError(f"Unknown geometry export formats: {', '.join(sorted(unsupported))}")
    labels = grid.labels
    if labels.ndim != 3 or not labels.size or labels.dtype != np.uint16:
        raise ValueError("Geometry labels must be a nonempty uint16 grid in ZYX order.")
    spacing = np.asarray(grid.spacing_nm, dtype=float)
    origin = np.asarray(grid.origin_nm, dtype=float)
    if (spacing.shape != (3,) or origin.shape != (3,)
            or not np.all(np.isfinite(spacing) & (spacing > 0)) or not np.all(np.isfinite(origin))):
        raise ValueError("Geometry spacing must be positive and coordinates must be finite.")
    if np.any(labels == UNKNOWN):
        raise ValueError("The cell contains unresolved labels. Complete the section before exporting.")

    materials = {item.id: item for item in project.materials}
    voxel_ids = set(np.unique(labels).tolist()) - {0}
    if voxel_ids - materials.keys():
        raise ValueError(f"Material IDs missing from the project: {sorted(voxel_ids - materials.keys())}")

    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    mode = None
    surface_ids = set()
    if formats & {"vtp", "stl", "lsf"}:
        mode = _mesh_mode(grid, mesh_mode)
        if mesh is None:
            mesh = interface_mesh(grid, mode=mode)
        points, triangles, material_a, material_b = mesh
        surface_ids = (set(np.unique(material_a).tolist()) | set(np.unique(material_b).tolist())) - {0, UNKNOWN}
        if surface_ids - materials.keys():
            raise ValueError(f"Material IDs missing from the project: {sorted(surface_ids - materials.keys())}")
    files = {}
    extent_nm = spacing * tuple(reversed(labels.shape))
    metadata = {
        "schema_version": 1,
        "length_unit": "nm",
        "coordinates": "local_unit_cell_xyz",
        "voxel_axis_order": "zyx",
        "shape_zyx": list(labels.shape),
        "origin_nm": origin.tolist(),
        "origin_reference": "lower_voxel_corner",
        "spacing_nm": spacing.tolist(),
        "bounds_nm": [origin.tolist(), (origin + extent_nm).tolist()],
        "period_nm": extent_nm[:2].tolist(),
        "gds_period_nm": list(project.period_nm),
        "gds_origin_nm": list(project.origin_nm),
        "gds_angle_deg": project.angle_deg,
        "cut_anchor_nm": list(project.cut_anchor_nm),
        "cut_direction": list(project.cut_direction),
        "materials": [
            {"id": item.id, "name": item.name, "color": list(item.color), "lumerical": item.lumerical}
            for item in project.materials
        ],
        "air_id": 0,
        "interface_exterior_id": int(UNKNOWN),
        "interface_winding": "material_a to material_b",
        "mesh_mode": mode,
        "reconstruction": grid.metadata or {},
    }
    if mode == "smooth":
        target = np.asarray(grid.surface_spacing_nm if grid.surface_spacing_nm is not None else grid.spacing_nm)
        metadata.update({
            "surface_spacing_nm": (extent_nm / np.maximum(1, np.ceil(extent_nm / target - 1e-10))).tolist(),
            "voxel_only_material_ids": sorted(voxel_ids - surface_ids),
            "surface_only_material_ids": sorted(surface_ids - voxel_ids),
        })

    if "vtp" in formats:
        files["vtp"] = "interfaces.vtp"
        _write_vtp(output / files["vtp"], mesh)

    if formats & {"stl", "lsf"}:
        boxes = _voxel_boxes(labels) if "lsf" in formats else {}
        solids = []
        for material_id in sorted(voxel_ids | surface_ids):
            material = materials[material_id]
            solid = {
                "id": material_id,
                "stl": None,
                "stl_manifold": None,
                "lumerical": material.lumerical,
            }
            if material_id in surface_ids:
                solid["stl"] = f"material_{material_id}.stl"
                boundary = np.concatenate((triangles[material_a == material_id],
                                           triangles[material_b == material_id][:, ::-1]))
                if mode == "smooth":
                    stl_points, stl_triangles, discarded = _stl_boundary(points, boundary)
                    solid["stl_manifold"] = _surface_manifold(stl_triangles)
                    solid["stl_float32_collapsed_triangles"] = discarded
                else:
                    stl_points, stl_triangles = points, boundary
                    solid["stl_manifold"] = _is_manifold(labels, material_id)
                _write_stl(output / solid["stl"], stl_points, stl_triangles)
            if "lsf" in formats:
                if mode == "smooth":
                    solid["indexed_vertices"] = None
                    solid["indexed_facets"] = None
                    solid["indexed_manifold"] = None
                    if material_id in surface_ids:
                        solid["indexed_manifold"] = _surface_manifold(boundary)
                        nodes, indexed = np.unique(boundary, return_inverse=True)
                        solid["indexed_vertices"] = f"material_{material_id}_vertices_nm.txt"
                        solid["indexed_facets"] = f"material_{material_id}_triangle_indices.txt"
                        np.savetxt(output / solid["indexed_vertices"], points[nodes], fmt="%.17g", delimiter="\t")
                        np.savetxt(output / solid["indexed_facets"], indexed.reshape(-1, 3) + 1,
                                   fmt="%d", delimiter="\t")
                solid["boxes"] = None
                solid["box_count"] = 0
                if material_id in boxes:
                    solid["boxes"] = f"material_{material_id}_boxes.txt"
                    solid["box_count"] = len(boxes[material_id])
                    np.savetxt(output / solid["boxes"], boxes[material_id], fmt="%d", delimiter="\t")
            solids.append(solid)
        files["stl"] = [solid["stl"] for solid in solids if solid["stl"]]
        metadata["solids"] = solids
        if "lsf" in formats:
            files["lsf"] = "import_lumerical.lsf"
            files["boxes"] = [solid["boxes"] for solid in solids if solid["boxes"]]
            valid_surface = True
            if mode == "smooth":
                files["indexed_surface"] = [solid[key] for solid in solids if solid["indexed_vertices"]
                                            for key in ("indexed_vertices", "indexed_facets")]
                valid_surface = voxel_ids <= surface_ids and all(
                    solid["indexed_manifold"] for solid in solids if solid["indexed_vertices"]
                )
                metadata["lumerical_default_representation"] = "smooth_indexed" if valid_surface else "blocked_smooth_indexed"
                if not valid_surface:
                    metadata["lumerical_import_diagnostic"] = (
                        "Missing material shell or invalid topology. Set tem_use_smooth=0 to import exact voxel boxes."
                    )
            _write_lsf(output / files["lsf"], grid, solids, smooth=mode == "smooth", valid_surface=valid_surface)

    if "npz" in formats:
        files["npz"] = "volume.npz"
    files["metadata"] = "metadata.json"
    metadata["files"] = files
    metadata_json = json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False)
    if "npz" in formats:
        np.savez_compressed(output / files["npz"], labels=labels, spacing_nm=spacing,
                            origin_nm=origin, metadata_json=metadata_json)
    (output / files["metadata"]).write_text(metadata_json + "\n", encoding="utf-8")
    return files
