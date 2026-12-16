# SPDX-License-Identifier: GPL-2.0-or-later
"""Seeded, area-weighted surface strands with finite-radius contact rejection."""

from collections import defaultdict
from itertools import product
from math import floor

import bpy
from mathutils import Vector
import numpy as np

from .audit import evaluated, tree
from .bindings import Anchors, frames
from .deform import snapshot
from .draping import vertex_normals
from .geometry import integer, points
from .metrics import norm, normalized
from .paths import bound_curve
from .surface import check_name, number


def separation_squared(a, b, c, d):
    """Closest pair of points on two finite segments, including parallel segments."""
    u, v, w = b - a, d - c, a - c
    uu, vv, uv = u.dot(u), v.dot(v), u.dot(v)
    uw, vw = u.dot(w), v.dot(w)
    det = uu * vv - uv * uv
    s = max(0, min(1, (uv * vw - vv * uw) / det)) if det > 0 else 0
    t = max(0, min(1, (uv * s + vw) / vv))
    s = max(0, min(1, (uv * t - uw) / uu))
    return (w + u * s - v * t).length_squared


def blocked(index, a, b, radius, depth=0):
    # Distance to a closed set is 1-Lipschitz. A clear midpoint certifies
    # the entire interval if its margin exceeds half the segment length.
    mid = (a + b) * 0.5
    half = (b - a).length * 0.5
    dist = index.find_nearest(mid, half + radius)[3]
    if dist is None or dist > half + radius:
        return False
    if dist <= radius or depth >= 10:
        return True
    return blocked(index, a, mid, radius, depth + 1) or blocked(index, mid, b, radius, depth + 1)


def bins(a, b, padding, cell):
    return product(*(range(floor((min(x, y) - padding) / cell), floor((max(x, y) + padding) / cell) + 1)
                     for x, y in zip(a, b)))


def strands(source, name, count, length, radius, *, segments=6, spacing=0, group=None,
            direction=(0, 0, 0), bend=(0, 0, 0), scatter=0.12, variation=0.2, tip=0.15,
            avoid=(), seed=0, attempts=10, caps=False, preview=False):
    """Grow tapered splines from a mesh. Reject unsafe candidates rather than packing through obstacles."""
    check_name(name)
    integer(count, 1, 100000)
    integer(segments, 1, 64)
    integer(attempts, 1, 100)
    if count * (segments + 1) > 500_000 or count * attempts > 1_000_000:
        raise ValueError("Reduce strand count, segments or attempts")
    if bpy.context.mode != "OBJECT" or type(preview) is not bool or type(caps) is not bool:
        raise ValueError("Use Object Mode and boolean caps and preview switches")
    if not isinstance(avoid, (list, tuple)) or source in avoid or len(set(avoid)) != len(avoid):
        raise ValueError("Supply distinct obstacles excluding the driver")
    radius = number(radius, "radius")
    pad = radius + 0.5 * number(spacing, "spacing", zero=True)
    length = number(length, "length")
    number(scatter, "scatter", zero=True)
    if number(variation, "length variation", zero=True) >= 1 or number(tip, "tip ratio") > 1:
        raise ValueError("Use 0 <= variation < 1 and 0 < tip <= 1")
    if length * (1 - variation) <= 2 * radius:
        raise ValueError("Shortest strand must exceed its diameter")
    direction, bend = points([direction, bend])
    rng = np.random.default_rng(integer(seed, 0, 2**32 - 1))
    bpy.context.view_layer.update()
    driver = snapshot(source, False)
    x, tri = driver.xyz, driver.tris
    a, b, c = x[tri].transpose(1, 0, 2)
    weights = driver.group_weights(group)[tri]
    area = norm(np.cross(b - a, c - a)) * weights.max(axis=1)
    if not area.sum():
        raise ValueError("No positive area to sample")
    distribution = (area / area.sum()).cumsum()
    distribution[-1] = 1
    normals = vertex_normals(x, tri)
    surface = tree(x, tri)
    obstacles = []
    for key in avoid:
        with evaluated(key, curves=True) as (_, xyz, faces):
            obstacles.append(tree(xyz, faces))

    grid = defaultdict(list)
    cell = max(2 * pad, length * (1 + variation) / segments)
    paths, roots, bary = [], [], []
    rejected = {"density": 0, "curvature": 0, "obstacle": 0, "spacing": 0}
    t = np.linspace(0, 1, segments)[:, None]

    def accept(path):
        vec = [Vector(p) for p in path]
        for i, (a, b) in enumerate(zip(vec, vec[1:])):
            if a == b:
                raise ValueError("Strand segments collapse at this coordinate precision")
            if any(blocked(index, a, b, radius) for index in obstacles):
                return "obstacle"
            # A root intentionally touches its driver. Check for re-entry
            # immediately, then test the full tube beyond its attachment.
            axis = (b - a).normalized()
            if i == 0 and surface.ray_cast(a + axis * (radius * 0.01), axis, (b - a).length)[0] is not None:
                return "obstacle"
            trim = max(0.0, 2 * radius - (a - vec[0]).length)
            if trim < (b - a).length and blocked(surface, a + axis * trim, b, radius):
                return "obstacle"
            for key in bins(a, b, pad, cell):
                if any(separation_squared(a, b, c, d) < (2 * pad)**2 for c, d in grid.get(key, ())):
                    return "spacing"
        for a, b in zip(vec, vec[1:]):
            for key in bins(a, b, pad, cell):
                grid[key].append((a, b))
        return None

    for _ in range(count * attempts):
        i = distribution.searchsorted(rng.random(), side="right")
        s, h = rng.random(2)
        r = np.sqrt(s)
        w = np.array([1 - r, r * (1 - h), r * h])
        if rng.random() * weights[i].max() >= weights[i] @ w:
            rejected["density"] += 1
            continue
        ids = tri[i]
        root = w @ x[ids]
        normal = w @ normals[ids]
        n = np.linalg.norm(normal)
        if n < 1e-6:
            rejected["curvature"] += 1
            continue
        normal /= n
        tilt = direction + scatter * rng.standard_normal(3)
        start = normal + tilt - (tilt @ normal) * normal
        tangents = normalized(start + t * bend)
        step = length * (1 + variation * rng.uniform(-1, 1)) / segments
        # Linear direction interpolation stays in a convex cone. Reject
        # reversals and tube radii larger than the discrete bend radius.
        if (min(tangents @ tangents[0]) <= 0 or
                np.any(norm(np.diff(tangents, axis=0)) * radius >= step)):
            rejected["curvature"] += 1
            continue
        path = np.vstack([root, root + step * tangents.cumsum(axis=0)]).astype("f")
        if not np.isfinite(path).all():
            raise ValueError("Non-finite strand coordinates")
        reason = accept(path)
        if reason:
            rejected[reason] += 1
            continue
        paths.append(path)
        roots.append(ids)
        bary.append(w)
        if len(paths) == count:
            break
    report = {"name": name, "source": source, "requested": count, "splines": len(paths),
              "complete": len(paths) == count, "rejected": rejected, "seed": seed, "preview": preview}
    if preview:
        return report
    if not paths:
        raise ValueError(f"No strands fit. Rejections {rejected}")
    anchors = Anchors(np.repeat(roots, segments + 1, axis=0), np.repeat(bary, segments + 1, axis=0))
    xyz = np.vstack(paths)
    offsets = np.einsum("nij,nj->ni", frames(x[anchors.indices]), xyz - anchors.evaluate(x))
    taper = np.linspace(1.0, tip, segments + 1, dtype="f")
    bound_curve(name, driver, anchors, offsets, xyz, radius, paths, taper=taper, caps=caps)
    return report | {"bound": len(xyz)}
