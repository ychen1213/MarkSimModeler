"""Conforming interfaces of a piecewise-linear, multi-material score field."""

from __future__ import annotations

from itertools import combinations, permutations, product

import numpy as np

from .project import UNKNOWN


_CORNERS = np.array([[index & 1, index >> 1 & 1, index >> 2 & 1] for index in range(8)])
# One common diagonal on each cube face, including paired periodic faces.
_TETRAHEDRA = [(0, 1 << a, (1 << a) | (1 << b), 7) for a, b, _ in permutations(range(3))]
_TET_BITS = np.array([1, 2, 4, 8], dtype=np.int8)
_VERTEX_WELD = 2e-7  # Fraction of the sampling step. Removes nearly coincident junctions.
_MAX_NODES = 12_000_000
_MAX_TRIANGLES = 4_000_000
_SAMPLE_BATCH = 120_000
_PLANE_TOLERANCE_NM = 1e-7


def _edge_cycles():
    """Intersection edge order for each possible sign pattern on a tetrahedron."""
    result = {}
    for case in range(1, 15):
        positive = [i for i in range(4) if case & (1 << i)]
        negative = [i for i in range(4) if not case & (1 << i)]
        if len(positive) == 2:
            p, q = positive
            r, s = negative
            result[case] = [(p, r), (p, s), (q, s), (q, r)]
        else:
            result[case] = list(product(positive, negative))
    return result


_CYCLES = _edge_cycles()


class _Triangles:
    def __init__(self):
        self.points = []
        self.material_a = []
        self.material_b = []
        self.count = 0

    def emit(self, polygons, a, b, flip=False):
        """Fan-triangulate convex polygons and keep their winding consistent."""
        if len(polygons) == 0 or polygons.shape[1] < 3:
            return
        second = np.arange(1, polygons.shape[1] - 1)
        triangles = polygons[:, np.column_stack((np.zeros_like(second), second, second + 1))]
        if np.isscalar(flip):
            if flip:
                triangles = triangles[..., ::-1, :]
        else:
            triangles[flip] = triangles[flip, :, ::-1, :]
        triangles = triangles.reshape(-1, 3, 3)
        self.count += len(triangles)
        if self.count > _MAX_TRIANGLES:
            raise ValueError("三角面数量超过 400 万。请增大三角面采样间距。")
        self.points.append(triangles)
        self.material_a.append(np.full(len(triangles), a, dtype=np.uint16))
        self.material_b.append(np.full(len(triangles), b, dtype=np.uint16))

    def finish(self, origin, spacing):
        if not self.points:
            return (np.empty((0, 3)), np.empty((0, 3), dtype=np.int64),
                    np.empty(0, np.uint16), np.empty(0, np.uint16))

        data = np.concatenate(self.points).reshape(-1, 3)
        self.points.clear()
        magnitude = np.rint(data / _VERTEX_WELD).astype(np.int64)
        # Key uses integer coordinates. Keep an actual intersection point for
        # each key so exact cell caps stay on the physical domain boundary.
        _, retained, indexed = np.unique(magnitude, axis=0, return_inverse=True, return_index=True)
        lattice_points = data[retained]
        del data, magnitude
        points = lattice_points * spacing + origin
        triangles = indexed.reshape(-1, 3)
        a, b = np.concatenate(self.material_a), np.concatenate(self.material_b)
        unique = (triangles[:, 0] != triangles[:, 1]) & (triangles[:, 1] != triangles[:, 2]) & (triangles[:, 2] != triangles[:, 0])
        triangles = triangles[unique]
        a, b = a[unique], b[unique]
        # Collapse zero-area fragments left over from snapped junctions.
        vertices = lattice_points[triangles]
        normals = np.cross(vertices[:, 1] - vertices[:, 0], vertices[:, 2] - vertices[:, 0])
        nonzero = np.any(normals != 0, axis=1)
        used, triangles = np.unique(triangles[nonzero], return_inverse=True)
        return points[used], triangles.reshape(-1, 3), a[nonzero], b[nonzero]


def _clip_polygon(points, values, owner, competitors):
    """Clip a polygon by the half-space in which its owner beats a competitor."""
    for other in competitors:
        difference = values[:, owner] - values[:, other]
        inside = difference >= 0
        if inside.all():
            continue
        if not inside.any():
            return points[:0]
        new_points, new_values = [], []
        for i, j in zip(range(-1, len(points) - 1), range(len(points)), strict=True):
            if inside[i] != inside[j]:
                weight = difference[i] / (difference[i] - difference[j])
                new_points.append(points[i] + weight * (points[j] - points[i]))
                new_values.append(values[i] + weight * (values[j] - values[i]))
            if inside[j]:
                new_points.append(points[j])
                new_values.append(values[j])
        points, values = np.asarray(new_points), np.asarray(new_values)
    return points


def _add_pair(builder, points, scores, a, b, material_ids):
    difference = scores[..., b] - scores[..., a]
    cases = (difference > 0) @ _TET_BITS
    competitors = [i for i in range(len(material_ids)) if i not in (a, b)]
    for case, edges in _CYCLES.items():
        takes = np.flatnonzero(cases == case)
        if not len(takes):
            continue
        i, j = np.asarray(edges).T
        p, f = points[takes], scores[takes]
        d = difference[takes]
        weight = (d[:, i] / (d[:, i] - d[:, j]))[..., None]
        polygons = p[:, i] + weight * (p[:, j] - p[:, i])
        values = f[:, i] + weight * (f[:, j] - f[:, i])
        normal = np.cross(polygons[:, 1] - polygons[:, 0], polygons[:, 2] - polygons[:, 0])
        # Vertex i belongs to the positive (B) side of the plane.
        flip = np.einsum("ij,ij->i", normal, p[:, i[0]] - polygons[:, 0]) < 0
        excess = values[..., competitors] - values[..., a, None]
        full = np.all(excess <= 0, axis=(1, 2))
        builder.emit(polygons[full], material_ids[a], material_ids[b], flip[full])
        active = ~full & ~np.any(np.all(excess > 0, axis=1), axis=1)
        for k in np.flatnonzero(active):
            polygon = _clip_polygon(polygons[k], values[k], a, competitors)
            builder.emit(polygon[None], material_ids[a], material_ids[b], bool(flip[k]))


def _add_interior(builder, sampled, first_z, ids):
    labels = np.argmax(sampled, axis=-1)
    root = labels[:-1, :-1, :-1]
    mixed = np.zeros(root.shape, dtype=bool)
    for x, y, z in _CORNERS[1:]:
        mixed |= root != labels[z:z + root.shape[0], y:y + root.shape[1], x:x + root.shape[2]]

    cube = np.argwhere(mixed)[:, ::-1]
    pairs = tuple(combinations(range(len(ids)), 2))
    for begin in range(0, len(cube), 24_000):
        indices = cube[begin:begin + 24_000, None, :] + _CORNERS
        x, y, z = indices.transpose(2, 0, 1)
        scores, winners = sampled[z, y, x], labels[z, y, x]
        indices[..., 2] += first_z
        for tetra in _TETRAHEDRA:
            tetra = list(tetra)
            owners = winners[:, tetra]
            definite = np.any(owners[:, :1] != owners[:, 1:], axis=1)
            if not definite.any():
                continue
            points = indices[definite][:, tetra]
            tetra_scores = scores[definite][:, tetra]
            for a, b in pairs:
                _add_pair(builder, points, tetra_scores, a, b, ids)


def _add_cap(builder, sampled, first_z, axis, side, ids):
    """Partition the cell's boundary triangles by the same material scores."""
    xyz_sizes = sampled.shape[2::-1]
    u, v = (axis + 1) % 3, (axis + 2) % 3
    uv = np.indices((xyz_sizes[u] - 1, xyz_sizes[v] - 1)).reshape(2, -1).T
    corners = np.zeros((len(uv), 4, 3), dtype=np.int64)
    corners[..., axis] = 0 if side == 0 else xyz_sizes[axis] - 1
    corners[..., u] = uv[:, 0, None] + (0, 1, 1, 0)
    corners[..., v] = uv[:, 1, None] + (0, 0, 1, 1)
    x, y, z = corners.transpose(2, 0, 1)
    scores = sampled[z, y, x]
    corners[..., 2] += first_z

    for simplex in ((0, 1, 2), (0, 2, 3)):
        f = scores[:, simplex]
        p = corners[:, simplex]
        winners = np.argmax(f, axis=-1)
        mixed = np.any(winners[:, :1] != winners[:, 1:], axis=1)
        for owner, mid in enumerate(ids):
            builder.emit(p[~mixed & (winners[:, 0] == owner)], mid, UNKNOWN, side == 0)

        for vertices, values in zip(p[mixed], f[mixed], strict=True):
            for owner, mid in enumerate(ids):
                competitors = [i for i in range(len(ids)) if i != owner]
                if np.any(np.all(values[:, competitors] > values[:, owner, None], axis=0)):
                    continue
                polygon = _clip_polygon(vertices, values, owner, competitors)
                builder.emit(polygon[None], mid, UNKNOWN, side == 0)


def _directed_boundary(faces):
    edges = np.stack((faces.ravel(), np.roll(faces, -1, axis=1).ravel()), axis=1)
    keys = np.sort(edges, axis=1)
    order = np.lexsort((keys[:, 1], keys[:, 0]))
    ordered = keys[order]
    breaks = np.r_[0, np.flatnonzero(np.any(ordered[:-1] != ordered[1:], axis=1)) + 1, len(edges)]
    counts = np.diff(breaks)
    if np.any(counts > 2):
        return None
    start = breaks[:-1]
    left = start[counts == 2]
    if not np.array_equal(edges[order[left]], edges[order[left + 1], ::-1]):
        return None
    return edges[order[start[counts == 1]]]


def _signed_area(points):
    local = points - points[:1]
    x, y = local.T
    return 0.5 * (np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def _loops(edges):
    remaining = dict(edges.tolist())
    if len(remaining) != len(edges) or remaining.keys() != set(remaining.values()):
        return []
    loops = []
    while remaining:
        start = next(iter(remaining))
        chain = [start]
        end = remaining.pop(start)
        while end != start:
            chain.append(end)
            end = remaining.pop(end)
        if len(chain) < 3:
            return []
        loops.append(chain)
    return loops


def _consolidate_patch(points, faces, sign, shapely):
    edges = _directed_boundary(faces)
    if edges is None or len(edges) == 0:
        return None
    rings = _loops(edges)
    if not rings:
        return None

    exteriors, holes = [], []
    for loop in rings:
        coords = points[loop]
        signed = _signed_area(coords) * sign
        poly = shapely.Polygon(coords)
        if signed == 0 or not poly.is_valid:
            return None
        (exteriors if signed > 0 else holes).append(poly)
    if not exteriors:
        return None

    interiors = [[] for _ in exteriors]
    for hole in holes:
        probe = hole.representative_point()
        parents = [(shell.area, i) for i, shell in enumerate(exteriors)
                   if shell.area > hole.area and shell.contains(probe)]
        if not parents:
            return None
        interiors[min(parents)[1]].append(hole.exterior.coords)

    lookup = {tuple(points[index]): index for index in edges[:, 0]}
    if len(lookup) != len(edges):
        return None
    replacement = []
    original_area = 0.0
    for shell, inner in zip(exteriors, interiors, strict=True):
        polygon = shapely.Polygon(shell.exterior.coords, inner)
        if not polygon.is_valid:
            return None
        original_area += polygon.area
        try:
            retriangulated = shapely.constrained_delaunay_triangles(polygon)
        except shapely.GEOSException:
            return None
        for triangle in retriangulated.geoms:
            coords = np.asarray(triangle.exterior.coords)[:-1]
            try:
                indices = [lookup[tuple(point)] for point in coords]
            except KeyError:
                return None
            if _signed_area(coords) * sign < 0:
                indices.reverse()
            replacement.append(indices)

    if not replacement or len(replacement) >= len(faces):
        return None
    result = np.asarray(replacement, dtype=np.int64)
    new_edges = _directed_boundary(result)
    if new_edges is None or set(map(tuple, edges)) != set(map(tuple, new_edges)):
        return None
    vertices = points[result]
    u, v = (vertices[:, 1] - vertices[:, 0]).T, (vertices[:, 2] - vertices[:, 0]).T
    area = (u[0] * v[1] - u[1] * v[0]).sum() * sign / 2
    if not np.isclose(area, original_area, rtol=1e-10, atol=1e-10):
        return None
    return result


def consolidate_coplanar(mesh):
    """Retriangulate planar partitions without changing their shared boundary edges.

    Curved and oblique pieces retain their original facets. Planes are grouped
    within a 0.1 femtometre coordinate tolerance, without moving any vertices.
    """
    try:
        import shapely
        if not hasattr(shapely, "constrained_delaunay_triangles"):
            return mesh
    except ImportError:
        return mesh

    points, triangles, a, b = mesh
    if not len(triangles):
        return mesh
    vertices = points[triangles]
    normals = np.cross(vertices[:, 1] - vertices[:, 0], vertices[:, 2] - vertices[:, 0])
    kept = np.ones(len(triangles), dtype=bool)
    parts, side_a, side_b = [], [], []
    for axis in range(3):
        projected = points[:, [(axis + 1) % 3, (axis + 2) % 3]]
        eligible = np.flatnonzero(kept & (np.ptp(vertices[..., axis], axis=1) <= _PLANE_TOLERANCE_NM)
                                  & (normals[:, axis] != 0))
        if not len(eligible):
            continue
        # Nearby parallel surfaces must only share a patch if all vertices
        # are on that plane to tolerance. The cap boundary remains exact.
        planes = np.rint(vertices[eligible, 0, axis] / _PLANE_TOLERANCE_NM).astype(np.int64)
        signs = np.sign(normals[eligible, axis]).astype(np.int8)
        order = np.lexsort((b[eligible], a[eligible], signs, planes))
        sorted_ids = eligible[order]
        group_keys = np.column_stack((planes[order], signs[order], a[sorted_ids], b[sorted_ids]))
        stops = np.r_[0, np.flatnonzero(np.any(group_keys[:-1] != group_keys[1:], axis=1)) + 1, len(order)]
        for start, end in zip(stops[:-1], stops[1:], strict=True):
            if end - start < 24:
                continue
            selection = sorted_ids[start:end]
            if np.ptp(vertices[selection, :, axis]) > _PLANE_TOLERANCE_NM:
                continue
            sign = int(group_keys[start, 1])
            result = _consolidate_patch(projected, triangles[selection], sign, shapely)
            if result is not None:
                kept[selection] = False
                parts.append(result)
                side_a.append(np.full(len(result), a[selection[0]], dtype=np.uint16))
                side_b.append(np.full(len(result), b[selection[0]], dtype=np.uint16))

    if not parts:
        return mesh
    new_tris = np.concatenate([triangles[kept], *parts])
    used, remap = np.unique(new_tris, return_inverse=True)
    return (points[used], remap.reshape(-1, 3), np.concatenate([a[kept], *side_a]),
            np.concatenate([b[kept], *side_b]))


def sampled_interface_mesh(grid, *, consolidate=True):
    """Mesh the highest-valued material on a shared tetrahedral sampling lattice.

    Between lattice nodes, material scores are affine in each tetrahedron.
    A shared interface is the equality of two scores clipped by the rest.
    The same construction partitions each boundary cap without overlapping it.
    """
    ids = tuple(grid.score_material_ids)
    if (not ids or len(set(ids)) != len(ids)
            or any(int(mid) != mid or not 0 <= mid < UNKNOWN for mid in ids)):
        raise ValueError("连续材料场需要为每个通道指定有效且唯一的材料 ID。")
    origin = np.asarray(grid.origin_nm, dtype=float)
    extent = np.asarray(grid.spacing_nm) * grid.labels.shape[::-1]
    target = np.asarray(grid.surface_spacing_nm if grid.surface_spacing_nm is not None else grid.spacing_nm)
    if target.shape != (3,) or np.any(~np.isfinite(target) | (target <= 0)):
        raise ValueError("三角面采样间距需要三个正数。")
    with np.errstate(over="ignore"):
        requested = np.maximum(1, np.ceil(extent / target - 1e-10))
    if np.any(~np.isfinite(requested) | (requested > _MAX_NODES)):
        raise ValueError("三角面采样超过 1200 万个节点。请增大三角面采样间距。")
    counts = tuple(map(int, requested))
    nx, ny, nz = counts
    if (nx + 1) * (ny + 1) * (nz + 1) > _MAX_NODES:
        raise ValueError("三角面采样超过 1200 万个节点。请增大三角面采样间距。")
    spacing = extent / counts
    start_xy = origin[:2]
    xs = start_xy[0] + spacing[0] * np.arange(nx + 1)
    ys = start_xy[1] + spacing[1] * np.arange(ny + 1)
    # Horizontal geometry repeats. Exact equal samples force matching traces
    # on both sides of the cell while keeping the opposite caps spatially apart.
    xs[-1] = xs[0]
    ys[-1] = ys[0]
    z_width = max(1, _SAMPLE_BATCH // ((ny + 1) * (nx + 1)) - 1)
    builder = _Triangles()
    priority = (len(ids) - np.argsort(np.argsort(ids))) / len(ids)

    for start in range(0, nz, z_width):
        end = min(nz, start + z_width)
        zs = origin[2] + spacing[2] * np.arange(start, end + 1)
        scores = np.asarray(grid.score_sampler(xs[None, None, :], ys[None, :, None], zs[:, None, None]), dtype=float)
        if scores.shape != (len(ids), len(zs), len(ys), len(xs)) or not np.isfinite(scores).all():
            raise ValueError("连续材料场返回了无效得分。请检查采样形状和有限值。")
        sampled = np.moveaxis(scores, 0, -1)
        scale = np.maximum(np.max(np.abs(sampled), axis=-1, keepdims=True), 1.0)
        sampled = sampled + 1e-10 * scale * priority
        _add_interior(builder, sampled, start, ids)
        for axis in (0, 1):
            for side in (0, 1):
                _add_cap(builder, sampled, start, axis, side, ids)
        if start == 0:
            _add_cap(builder, sampled, start, 2, 0, ids)
        if end == nz:
            _add_cap(builder, sampled, start, 2, 1, ids)
    mesh = builder.finish(origin, spacing)
    return consolidate_coplanar(mesh) if consolidate else mesh
