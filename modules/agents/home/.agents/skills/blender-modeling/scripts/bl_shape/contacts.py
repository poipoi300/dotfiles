# SPDX-License-Identifier: GPL-2.0-or-later
"""Surface contact policies shared by staged edits and evaluated assembly checks."""

from dataclasses import dataclass
from functools import cached_property
from itertools import chain, combinations, product

import numpy as np
from mathutils import Vector
from mathutils.geometry import closest_point_on_tri, intersect_line_line, intersect_ray_tri

from .audit import coordinates, tree, triangles
from .surface import number, unchanged_triangles


@dataclass
class Surface:
    xyz: np.ndarray
    tris: np.ndarray

    def __post_init__(self):
        if not len(self.tris):
            raise ValueError("Contact checks need surfaces with faces")

    @cached_property
    def index(self):
        return tree(self.xyz, self.tris)

    @cached_property
    def limits(self):
        return self.xyz.min(0), self.xyz.max(0)


def candidates_by_bounds(surfaces):
    """Sweep along the widest centre distribution. Touching boxes remain candidates."""
    if len(surfaces) < 2:
        return
    limits = {name: surface.limits for name, surface in surfaces.items()}
    axis = np.ptp([lo + hi for lo, hi in limits.values()], axis=0).argmax()
    active = {}
    for name in sorted(limits, key=lambda key: limits[key][0][axis]):
        lo, hi = limits[name]
        active = {key: bounds for key, bounds in active.items() if bounds[1][axis] >= lo[axis]}
        for key, (lower, upper) in active.items():
            if np.all(lower <= hi) and np.all(lo <= upper):
                yield tuple(sorted((key, name)))
        active[name] = lo, hi


def _expand(rule):
    """Expand explicit group policies into the same pairs used by staged edits."""
    if not isinstance(rule, dict):
        yield rule, "clear", 0.0
        return
    keys = rule.keys() - {"mode", "minimum"}
    mode = rule.get("mode", "clear")
    minimum = number(rule.get("minimum", 0), "minimum clearance", zero=True)

    def group(names, size):
        if (not isinstance(names, (list, tuple)) or len(names) < size
                or not all(isinstance(n, str) and n for n in names) or len(set(names)) != len(names)):
            raise ValueError("Use distinct object names in each contact group")
        return names

    if keys == {"pair"}:
        pairs = [rule["pair"]]
    elif keys == {"within"}:
        pairs = combinations(group(rule["within"], 2), 2)
    elif keys == {"between"}:
        groups = rule["between"]
        if not isinstance(groups, (list, tuple)) or len(groups) != 2:
            raise ValueError("Supply two groups for a between rule")
        pairs = product(group(groups[0], 1), group(groups[1], 1))
    else:
        raise ValueError("Choose exactly one contact selector: pair, within or between")
    for pair in pairs:
        yield pair, mode, minimum


def policies(check_pairs):
    """One rule per unordered interface. Treat reversed duplicates identically."""
    if not isinstance(check_pairs, (list, tuple)):
        raise TypeError("check_pairs must be a list of pairs or interface rules")
    result = {}
    for pair, mode, minimum in chain.from_iterable(map(_expand, check_pairs)):
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or not all(isinstance(n, str) and n for n in pair) or pair[0] == pair[1]):
            raise ValueError("Each contact check needs two distinct objects")
        if mode not in ("clear", "allow", "join") or (minimum and mode != "clear"):
            raise ValueError("Use clear with optional minimum, allow or join")
        key = tuple(sorted(pair))
        if key in result and result[key] != (mode, minimum):
            raise ValueError(f"Conflicting contact requirements for {key}")
        result[key] = mode, minimum
    return result


def edges(t):
    return zip(t, (t[1], t[2], t[0]))


def intersection_point(a, b):
    """A point on the crossing, rather than the centroid of an entire triangle."""
    a, b = tuple(map(Vector, a)), tuple(map(Vector, b))
    for tri, other in ((a, b), (b, a)):
        for p, q in edges(tri):
            d = q - p
            if d.length_squared:
                hit = intersect_ray_tri(*other, d.normalized(), p)
                if hit is not None and (hit - p).length <= d.length * 1.00001:
                    return list(hit)
    # A grazing intersection can be below the ray test's precision.
    p, q = nearest_features(a, b)
    return list((p + q) * 0.5)


def nearest_features(a, b):
    """Disjoint triangle minima occur at a vertex/face or interior edge/edge pair."""
    candidates = [(p, closest_point_on_tri(p, *b)) for p in a]
    candidates.extend((closest_point_on_tri(q, *a), q) for q in b)
    for p, end in edges(a):
        for q, stop in edges(b):
            pair = intersect_line_line(p, end, q, stop)
            if pair is not None:
                x, y = pair
                if (x - p).dot(x - end) <= 0 and (y - q).dot(y - stop) <= 0:
                    candidates.append(pair)
    return min(candidates, key=lambda pair: (pair[0] - pair[1]).length_squared)


def candidates(a, b, minimum):
    """Conservative centroid spheres cover entire triangles, including edge interiors."""
    # Process a bounded batch at a time, even when the two surfaces differ greatly
    # in resolution. BVHTree stores float32 positions, so round search radii out.
    scale = max(float(np.abs(a.limits).max()), float(np.abs(b.limits).max()))
    pad = 4 * np.finfo("f").eps * scale
    left, right = [], []
    for start in range(0, len(a.tris), 4096):
        faces = a.xyz[a.tris[start : start + 4096]]
        centers = faces.mean(1)
        radii = np.linalg.norm(faces - centers[:, None], axis=2).max(1)
        for k, center in enumerate(centers):
            hits = b.index.find_nearest_range(center, float(radii[k] + minimum + pad))
            left.extend([start + k] * len(hits))
            right.extend(hit[2] for hit in hits)
            if len(left) >= 16384:
                yield np.asarray(left), np.asarray(right)
                left, right = [], []
    if left:
        yield np.asarray(left), np.asarray(right)


def separated(tri, other, minimum):
    """Reject only when the other triangle lies entirely beyond a parallel offset plane."""
    a, b, c = tri.transpose(1, 0, 2)
    normal = np.cross(b - a, c - a)
    distance = np.einsum("ij,ikj->ik", normal, other - a[:, None])
    threshold = minimum * np.linalg.norm(normal, axis=1)
    return (distance.min(1) > threshold) | (distance.max(1) < -threshold)


def violations(a, b, minimum):
    """Yield violating features in input order, regardless of broad-phase direction."""
    swapped = len(a.tris) > len(b.tris)
    if swapped:
        a, b = b, a
    for left, right in candidates(a, b, minimum):
        x, y = a.xyz[a.tris[left]], b.xyz[b.tris[right]]
        # Most candidates on curved, nearly parallel surfaces can be ruled out by
        # a separating plane. Only the ambiguous pairs need all 15 feature tests.
        keep = ~(separated(x, y, minimum) | separated(y, x, minimum))
        for k in np.flatnonzero(keep):
            p, q = nearest_features(tuple(map(Vector, x[k])), tuple(map(Vector, y[k])))
            if (p - q).length < minimum:
                i, j = int(left[k]), int(right[k])
                if swapped:
                    p, q, i, j = q, p, j, i
                yield {"triangles": [i, j], "points": [list(p), list(q)], "distance": (p - q).length}


def too_close(a, b, minimum):
    """Return one clearance witness without enumerating every violation."""
    return next(violations(a, b, minimum), None)


def check(pair, a, b, mode, minimum, *, unchanged=None):
    row = {"pair": list(pair), "mode": mode, "minimum": minimum, "overlap_pairs": 0, "ok": True}
    (lo, hi), (lower, upper) = a.limits, b.limits
    apart = np.maximum(lo - upper, lower - hi)
    hits = [] if np.any(apart > 0) else a.index.overlap(b.index)
    if hits:
        row["overlap_pairs"] = len(hits)
        chosen = hits[0]
        if mode == "clear":
            if unchanged is not None and not minimum:
                chosen = next(((i, j) for i, j in hits if not (unchanged[0][i] and unchanged[1][j])), None)
            row["ok"] = chosen is None
        i, j = chosen if chosen is not None else hits[0]
        row.update(triangles=[i, j], point=intersection_point(a.xyz[a.tris[i]], b.xyz[b.tris[j]]))
        row["status"] = "allowed_overlap" if row["ok"] else "intersection"
    elif mode == "join":
        row.update(status="missing_join", ok=False)
    elif minimum and not np.any(apart >= minimum) and (near := too_close(a, b, minimum)):
        row.update(near, status="insufficient_clearance", ok=False)
    else:
        row["status"] = "clear"
    return row


def curve_surface(obj, staged=None):
    """Tessellate the base bevel on an unlinked copy for an unpublished path edit."""
    import bpy

    owner = obj
    data = None
    try:
        if staged is not None:
            data = obj.data.copy()
            for spline, values in zip(data.splines, staged, strict=True):
                spline.points.foreach_set("co", values.ravel())
            owner = bpy.data.objects.new(obj.name, data)
        mesh = owner.to_mesh()
        try:
            return Surface(coordinates(mesh, obj.matrix_world), triangles(mesh))
        finally:
            owner.to_mesh_clear()
    finally:
        if owner != obj:
            bpy.data.objects.remove(owner, do_unlink=True)
        if data is not None:
            bpy.data.curves.remove(data)


def validate_pairs(batch, paths, staged_triangles, rules, allow_existing):
    """Test the same policies as the evaluated audit against staged base geometry."""
    import bpy

    def read(name):
        obj = bpy.context.scene.objects[name]
        fixed = None
        if obj.type == "CURVE":
            surface = curve_surface(obj, paths[name].staged if name in paths else None)
            if allow_existing:
                old = curve_surface(obj) if name in paths else surface
                fixed = unchanged_triangles(old.xyz, old.tris, surface.xyz, surface.tris)
        else:
            state = batch.reference(name)
            surface = Surface(state.xyz, staged_triangles.get(name, state.tris))
            if allow_existing:
                fixed = unchanged_triangles(state.before, state.tris, state.xyz, surface.tris)
        return surface, fixed

    cache, reports, existing = {}, [], 0
    for pair, (mode, minimum) in policies(rules).items():
        for name in pair:
            if name not in cache:
                cache[name] = read(name)
        (a, fixed_a), (b, fixed_b) = (cache[name] for name in pair)
        unchanged = (fixed_a, fixed_b) if allow_existing else None
        row = check(pair, a, b, mode, minimum, unchanged=unchanged)
        if not row["ok"]:
            label = f"Surfaces {pair[0]} and {pair[1]}"
            if row["status"] == "intersection":
                i, j = row["triangles"]
                raise ValueError(f"{label} intersect at triangles {i} and {j}, near {row['point']}")
            if row["status"] == "missing_join":
                raise ValueError(f"{label} do not intersect as required")
            raise ValueError(f"{label} need clearance {minimum:g}, found {row['distance']:g} at {row['points']}")
        if mode == "clear":
            existing += row["overlap_pairs"]
        reports.append(row)
    return reports, existing
