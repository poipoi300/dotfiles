# SPDX-License-Identifier: GPL-2.0-or-later
"""Trim a four-rail surface in its parameter plane and retain the construction parameters."""

import json

import bpy
import numpy as np
from mathutils.geometry import delaunay_2d_cdt

from . import make_mesh
from .audit import gap
from .geometry import Coons, integer, points
from .surface import check_name, number, validate_mesh

RECIPE = "bl_shape_trim"
SQUARE = np.array([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]])


def cross(a, b):
    return a[..., 0] * b[..., 1] - a[..., 1] * b[..., 0]


def ring(vertices):
    p = points(vertices, 2, 3)
    if np.any((p < 0) | (p > 1)) or len(p) > 1024:
        raise ValueError("Use at most 1024 outline points inside the unit square")
    edges = np.roll(p, -1, axis=0) - p
    area = cross(p, edges).sum()
    if abs(area) < 1.0e-9 or np.min(np.linalg.norm(edges, axis=1)) < 1.0e-6:
        raise ValueError("Collapsed trim contour. Omit the repeated last point.")
    return p if area > 0 else p[::-1]


def offset(loop, distance):
    edges = np.roll(loop, -1, axis=0) - loop
    normal = edges[:, [1, 0]] * [1, -1] / np.linalg.norm(edges, axis=1, keepdims=True)
    bisector = normal + np.roll(normal, 1, axis=0)
    divisor = (normal * bisector).sum(axis=1)
    if np.any(divisor < 0.01):
        raise ValueError("Trim corner too sharp for a mitred offset")
    result = loop + distance * bisector / divisor[:, None]
    if np.any(((np.roll(result, -1, axis=0) - result) * edges).sum(axis=1) <= 0):
        raise ValueError("Gap collapses a trim segment")
    return ring(result)


def validate_rings(loops):
    if sum(map(len, loops)) > 2048:
        raise ValueError("Use at most 2048 trim corners")
    start = np.vstack(loops)
    end = np.vstack([np.roll(p, -1, axis=0) for p in loops])
    base = 0
    for loop in loops:
        for j in range(len(loop)):
            i = base + j
            mask = np.arange(len(start)) > i
            mask[base + (j + 1) % len(loop)] = False
            mask[base + (j - 1) % len(loop)] = False
            a, b = start[i], end[i]
            c, d = start[mask], end[mask]
            box = np.all(np.maximum(a, b) >= np.minimum(c, d), axis=1)
            box &= np.all(np.minimum(a, b) <= np.maximum(c, d), axis=1)
            hit = cross(b - a, c - a) * cross(b - a, d - a) <= 0
            hit &= cross(d - c, a - c) * cross(d - c, b - c) <= 0
            if (hit & box).any():
                raise ValueError("Trim contours cross or touch")
        base += len(loop)


def tessellate(loops, resolution):
    validate_rings(loops)
    coords, polygons = [], []
    for loop in loops:
        first = len(coords)
        for a, b in zip(loop, np.roll(loop, -1, axis=0)):
            count = max(1, int(np.ceil(np.max(abs(a - b) * resolution))))
            if count + len(coords) > 65536:
                raise ValueError("Trim boundary exceeds sample budget")
            coords.extend(np.linspace(a, b, count, endpoint=False).tolist())
        polygons.append(list(range(first, len(coords))))
    cols, rows = [np.linspace(0, 1, n + 1)[1:-1] for n in resolution]
    coords.extend(np.stack(np.meshgrid(cols, rows), axis=-1).reshape(-1, 2).tolist())
    return triangulate(coords, polygons)


def triangulate(coords, polygons, *, preserve=False):
    """Constrained triangulation with optional exact, ordered boundary correspondence."""
    start = sum(map(len, polygons))
    # Orig-face memberships distinguish holes from the outer polygon even
    # for a concave outline. Grid points outside the domain are discarded.
    uv, _, tris, origins, _, membership = delaunay_2d_cdt(coords, [], polygons, 1, 1.0e-7)
    kept = [t for t, faces in zip(tris, membership) if faces == [0]]
    if not kept or not all(len(t) == 3 for t in kept):
        raise ValueError("Empty or invalid trim")
    if any(0 not in group or len(group) > 2 for group in membership):
        raise ValueError("Holes must be disjoint and inside the outer contour")
    ids, faces = np.unique(kept, return_inverse=True)
    faces = faces.reshape(-1, 3)
    uv = np.asarray(uv)[ids]
    a, b, c = uv[faces].transpose(1, 0, 2)
    area = cross(b - a, c - a)
    if area.min() <= 0:
        raise ValueError("Collapsed parameter triangles")
    boundary, n = np.unique(
        np.sort(np.vstack([faces[:, [0, 1]], faces[:, [1, 2]], faces[:, [2, 0]]]), axis=1),
        axis=0,
        return_counts=True,
    )
    if (n > 2).any() or (n == 1).sum() < start:
        raise ValueError("Trim contour could not be preserved at this precision")
    perimeter = np.unique(boundary[n == 1])
    if preserve:
        # An extra vertex on a perimeter edge would leave a crack in an existing mesh.
        ordered = np.full(start, -1, dtype=int)
        for i in perimeter:
            if len(origins[ids[i]]) != 1 or origins[ids[i]][0] >= start:
                raise ValueError("Triangulation split or merged a perimeter edge")
            ordered[origins[ids[i]][0]] = i
        if (ordered < 0).any() or len(perimeter) != start:
            raise ValueError("Incomplete perimeter correspondence")
        perimeter = ordered
    return uv, faces, perimeter, float(area.sum() / 2)


def trim(
    name, *, patch=None, outline=None, holes=None, surround=None, gap_uv=None, resolution=None, template=None
):
    """Produce a new editable insert and optionally the complement with a shared UV cutback."""
    check_name(name)
    if surround is not None:
        check_name(surround)
        if name == surround:
            raise ValueError("Use different names for both sides of a gap")
    recipe = {} if template is None else json.loads(bpy.context.scene.objects[template][RECIPE])
    recipe.update(
        {
            key: value
            for key, value in {
                "patch": patch,
                "outline": outline,
                "holes": holes,
                "gap_uv": gap_uv,
                "resolution": resolution,
            }.items()
            if value is not None
        }
    )
    if "patch" not in recipe or "outline" not in recipe:
        raise ValueError("Specify patch rails and a trim outline or reuse a template")
    source = Coons(**recipe["patch"])
    path = ring(recipe["outline"])
    inner = [ring(h) for h in recipe.get("holes", [])]
    width = number(recipe.get("gap_uv", 0.0), "gap_uv", zero=True)
    u, v = (integer(n, 2, 384) for n in recipe.get("resolution", [32, 32]))
    outputs = [(name, [offset(path, -width / 2), *inner])]
    if surround is not None:
        if width <= 0:
            raise ValueError("A separate surround needs a positive gap_uv")
        outputs.append((surround, [SQUARE, offset(path, width / 2)]))
    encoded = json.dumps(recipe, allow_nan=False)
    created, result = [], {"surfaces": []}
    try:
        for key, loops in outputs:
            uv, faces, boundary, area = tessellate(loops, [u, v])
            obj = make_mesh(key, source(*uv.T), faces.tolist())
            created.append(obj)
            mesh = obj.data
            validate_mesh(mesh)
            layer = mesh.uv_layers.new(name="SurfaceUV")
            layer.uv.foreach_set("vector", np.ascontiguousarray(uv[faces], dtype="f").ravel())
            obj.vertex_groups.new(name="TrimBoundary").add(boundary.tolist(), 1.0, "REPLACE")
            obj[RECIPE] = encoded
            result["surfaces"].append(
                {
                    "name": key,
                    "vertices": len(uv),
                    "triangles": len(faces),
                    "boundary": len(boundary),
                    "area_uv": area,
                }
            )
        if surround is not None:
            pair = [gap(name, surround), gap(surround, name)]
            if any(row["overlap_pairs"] for row in pair):
                raise ValueError("Trimmed surfaces intersect in world space")
            result["sampled_gap"] = min(row["min_median_max"][0] for row in pair)
        return result
    except Exception:
        for obj in created:
            mesh = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
        raise
