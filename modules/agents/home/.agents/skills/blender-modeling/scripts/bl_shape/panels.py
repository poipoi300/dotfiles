# SPDX-License-Identifier: GPL-2.0-or-later
"""Edit an open surface in a world-space height chart, with hard geometric constraints."""

from math import comb

import numpy as np
from mathutils.kdtree import KDTree

from .deform import Batch
from .geometry import integer, points
from .optics import Objective, feasible, frame, stencil, unit
from .surface import number


def index_of(xyz, ids):
    tree = KDTree(len(ids))
    for i in ids:
        tree.insert(xyz[i], int(i))
    tree.balance()
    return tree


def chart(state, axis):
    x = state.before
    a, b, c = x[state.tris].transpose(1, 0, 2)
    cross = np.cross(b - a, c - a)
    basis = frame(cross.sum(axis=0) if axis is None else axis)
    area = cross @ basis[2]
    if not (np.all(area > 0) or np.all(area < 0)):
        raise ValueError(
            "Use one consistently oriented height sheet. Change axis or separate folded regions."
        )
    uvh = (x - x.mean(axis=0)) @ basis.T
    weights = np.bincount(state.tris.ravel(), np.repeat(abs(area), 3), minlength=len(x))
    if len(x) < 16 or np.any(weights <= 0):
        raise ValueError("Use a surface with at least 16 vertices and no loose points")
    return uvh, basis, weights


def protection(state, lock_boundary, features, pins, lock_sharp):
    mesh = state.obj.data
    indices = np.empty(len(mesh.loops), "i")
    mesh.loops.foreach_get("edge_index", indices)
    counts = np.bincount(indices, minlength=len(mesh.edges))
    if np.any((counts == 0) | (counts > 2)):
        raise ValueError("Use a manifold sheet without wire edges")
    edges = np.empty((len(mesh.edges), 2), "i")
    mesh.edges.foreach_get("vertices", edges.ravel())
    fixed = np.zeros(len(state.before), bool)
    if lock_boundary:
        fixed[edges[counts == 1]] = True
    if lock_sharp:
        for name in ("sharp_edge", "crease_edge"):
            attr = mesh.attributes.get(name)
            if attr and attr.domain == "EDGE":
                mask = np.array([v.value > 0 for v in attr.data])
                fixed[edges[mask]] = True
    if not isinstance(features, (list, tuple)) or not isinstance(pins, (list, tuple)):
        raise TypeError("Use lists of feature groups and pinned vertex indices")
    for name in features:
        group = state.obj.vertex_groups.get(name)
        if group is None:
            raise ValueError(f"Missing feature group {name}")
        members = [
            v.index for v in mesh.vertices if any(g.group == group.index and g.weight > 0 for g in v.groups)
        ]
        if not members:
            raise ValueError(f"Empty feature group {name}")
        fixed[members] = True
    for i in pins:
        fixed[integer(i, 0, len(fixed) - 1)] = True
    return fixed, edges


def symmetry(xyz, axis, preserve, tol):
    if preserve is False:
        return None
    if preserve is True:
        center = (xyz.max(axis=0) + xyz.min(axis=0)) / 2
        planes = [(n, center @ n) for n in np.eye(3) if abs(n @ axis) < 1.0e-6]
    elif isinstance(preserve, dict):
        planes = [(unit(preserve["normal"]), float(preserve.get("offset", 0)))]
    else:
        raise ValueError("Use a boolean or a symmetry plane with a normal and offset")
    tree = index_of(xyz, range(len(xyz)))
    for normal, offset in planes:
        if abs(normal @ axis) > 1.0e-6 or not np.isfinite(offset):
            continue
        reflected = xyz - 2 * (xyz @ normal - offset)[:, None] * normal
        pairs = np.array([tree.find(p)[1] for p in reflected])
        error = np.linalg.norm(reflected - xyz[pairs], axis=1).max()
        if error < tol and np.array_equal(pairs[pairs], np.arange(len(xyz))):
            return pairs
    raise ValueError("No matching mirror pairs within tolerance in a plane parallel to the edit axis")


def locate(xyz, items):
    tree = index_of(xyz, range(len(xyz)))
    result = []
    for item in items:
        if ("vertex" in item) == ("position" in item):
            raise ValueError("Specify one vertex index or world-space position per target")
        if "vertex" in item:
            result.append(integer(item["vertex"], 0, len(xyz) - 1))
        else:
            _, i, d = tree.find(points([item["position"]])[0])
            if "snap" in item and d > number(item["snap"], "snap distance"):
                raise ValueError("No vertex within target snap distance")
            result.append(i)
    return np.asarray(result, dtype=int)


def controls(xyz, uv, fixed, pairs, handles, offsets, radius, count, falloff):
    """Bernstein displacement space with a C2 window and interpolating radial seed."""
    if pairs is not None:
        fixed |= fixed[pairs]
    if radius is not None:
        radius = number(radius, "radius")
        if not len(handles):
            raise ValueError("Local support needs at least one height handle")
        distance = np.linalg.norm(xyz[:, None] - xyz[handles], axis=2) / radius
        if pairs is not None:
            distance = np.minimum(distance, distance[pairs])
        fixed |= distance.min(axis=1) >= 1
    if fixed.all():
        raise ValueError("No free vertices")
    extent = np.ptp(uv[~fixed], axis=0)
    if extent.min() <= 0:
        raise ValueError("The unlocked region must span both chart directions")
    size = extent.min()
    # Exclude the artificial radius boundary from the distance taper. Its own
    # radial window has three vanishing factors at the support limit.
    mask = fixed.copy()
    if radius is not None:
        mask &= distance.min(axis=1) < 1
    window = np.ones(len(xyz))
    if mask.any():
        width = size * 0.14 if falloff is None else number(falloff, "feature falloff")
        tree = index_of(xyz, np.flatnonzero(mask))
        t = np.minimum(1, np.array([tree.find(p)[2] for p in xyz]) / width)
        window = t**3 * (10 + t * (6 * t - 15))
    window[fixed] = 0
    if pairs is not None:
        window = (window + window[pairs]) / 2
    if radius is not None:
        seed = np.maximum(1 - distance, 0) ** 4 * (1 + 4 * distance) * window[:, None]
        window *= 1 - np.prod(1 - np.maximum(1 - distance**2, 0) ** 3, axis=1)
    t = np.clip((uv - uv[~fixed].min(axis=0)) / extent, 0, 1)

    def bernstein(u):
        return np.stack(
            [comb(count - 1, j) * u**j * (1 - u) ** (count - 1 - j) for j in range(count)], axis=1
        )

    a, b = (bernstein(s) for s in t.T)
    field = (a[:, :, None] * b[:, None, :]).reshape(len(t), -1) * window[:, None]
    if pairs is not None:
        field = (field + field[pairs]) / 2
    if radius is not None:
        field = np.column_stack([seed, field])
    start, kernel = feasible(field[handles], offsets)
    initial = field @ start
    if radius is not None:
        # Start from the familiar compact fit, so it is a feasible comparison.
        trial = seed @ np.linalg.lstsq(seed[handles], offsets, rcond=1.0e-10)[0]
        if np.max(abs(trial[handles] - offsets)) < 1.0e-9:
            initial = trial
    return initial, field @ kernel, size


def neighbourhoods(uv, edges, ids, count):
    # Use mesh connectivity first. Nearby points on the other side of a slot
    # or opening must not be used as immediate neighbours.
    links = [[] for _ in uv]
    for a, b in edges.tolist():
        links[a].append(b)
        links[b].append(a)
    visited = {0}
    stack = [0]
    while stack:
        for neighbour in links[stack.pop()]:
            if neighbour not in visited:
                visited.add(neighbour)
                stack.append(neighbour)
    if len(visited) != len(uv):
        raise ValueError("Separate disconnected sheets before fitting a panel")
    result = np.empty((len(ids), count), dtype=int)
    for row, i in enumerate(ids):
        seen = {int(i)}
        ring = seen
        while len(seen) < count and ring:
            ring = {k for j in ring for k in links[j]} - seen
            seen = seen | ring
        if len(seen) < count:
            raise ValueError("Too few connected points in the sheet for the requested neighbourhood")
        candidates = np.array(sorted(seen))
        order = np.argsort(np.sum((uv[candidates] - uv[i]) ** 2, axis=1), kind="stable")
        result[row] = candidates[order[:count]]
    return result


def measurements(state, chart_data, edges, ids, neighbours, length, curvature, reflection, views, targets):
    uvh, basis, weights = chart_data
    if views is None:
        views = [{"view": basis[2], "stripe": s} for s in basis[:2]]
    if not 1 <= len(views) <= 8:
        raise ValueError("Supply one to eight reflection views")
    rays = [(basis @ unit(v["view"]), basis @ unit(v["stripe"])) for v in views]
    references = None
    if len(targets):
        selected = locate(state.before, targets)
        ids = np.union1d(ids, selected)
        target = np.array([basis @ unit(t["normal"]) for t in targets])
        if np.any(target[:, 2] <= 0):
            raise ValueError("Normal references must face the positive edit axis")
        confidence = np.array([number(t.get("weight", 1), "normal weight") for t in targets])
        references = np.searchsorted(ids, selected), target, confidence
    n = min(integer(neighbours, 16, 128), len(uvh))
    indices = neighbourhoods(uvh[:, :2], edges, ids, n)
    offsets = uvh[indices, :2] - uvh[ids, None, :2]
    return Objective(indices, stencil(offsets), weights[ids], length, curvature, reflection, rays, references)


def check_faces(state):
    def cross(p):
        a, b, c = p[state.tris].transpose(1, 0, 2)
        return np.cross(b - a, c - a)

    if np.any((cross(state.before) * cross(state.xyz)).sum(axis=1) <= 0):
        raise ValueError(f"Edit turns a triangle over on {state.obj.name}")


def optimize(
    name,
    *,
    handles=(),
    axis=None,
    lock_boundary=True,
    features=(),
    pins=(),
    lock_sharp=True,
    preserve_symmetry=False,
    preserve_thickness=False,
    thickness=(),
    curvature_variation=True,
    reflection_distortion=True,
    reflection_weight=1.0,
    views=None,
    normal_targets=(),
    photometry=None,
    radius=None,
    falloff=None,
    length=None,
    controls_per_axis=7,
    neighbours=48,
    iterations=6,
    max_move=None,
    tolerance=1.0e-6,
    preview=False,
    detail=None,
    quality=None,
):
    """Solve and verify one panel plus any dependent layers before writing the scene."""
    flags = (
        lock_boundary,
        lock_sharp,
        preserve_thickness,
        curvature_variation,
        reflection_distortion,
        preview,
    )
    if not all(type(v) is bool for v in flags):
        raise TypeError("Use booleans for panel switches")
    reflection_weight = number(reflection_weight, "reflection weight")
    observations = {}
    if photometry is not None:
        from .photometry import reconstruct

        observations = reconstruct(name=name, **photometry)
        normal_targets = [*normal_targets, *observations.pop("normal_targets")]
    if not (curvature_variation or reflection_distortion or len(normal_targets)):
        raise ValueError("Enable an objective or provide normal targets")
    integer(controls_per_axis, 3, 12)
    integer(iterations, 1, 30)
    tolerance = number(tolerance, "constraint tolerance")
    limit = number(max_move, "movement limit") if max_move is not None else np.inf
    if len(handles) > 64 or len(normal_targets) > 16384:
        raise ValueError("Use at most 64 handles and 16384 normal observations")
    if any("surface" not in rule for rule in thickness):
        raise ValueError("Use paired surface rules for panels, or preserve_thickness for live Solidify")
    objects = [name] + [r["surface"] for r in thickness if r["surface"] != name]
    batch = Batch(objects)
    state = batch[name]
    if len(state.before) * (controls_per_axis**2 + len(handles)) > 12_000_000:
        raise ValueError("Use fewer controls or a smaller panel")
    data = chart(state, axis)
    uvh, basis, _ = data
    fixed, edges = protection(state, lock_boundary, features, pins, lock_sharp)
    pairs = symmetry(state.before, basis[2], preserve_symmetry, tolerance)
    selected = locate(state.before, handles)
    offsets = np.array([float(h["offset"]) for h in handles])
    if not np.isfinite(offsets).all() or np.any(abs(offsets) > limit):
        raise ValueError("Invalid offsets or movement limit exceeded")
    delta, field, size = controls(
        state.before, uvh[:, :2], fixed, pairs, selected, offsets, radius, controls_per_axis, falloff
    )
    if detail is None:
        detail = 1.0 if len(handles) else 0.0
    detail = number(detail, "detail retention", zero=True)
    if detail > 1:
        raise ValueError("Use detail between 0 and 1")
    length = (
        float(size) * (0.16 if len(handles) else 0.065)
        if length is None
        else number(length, "smoothing length")
    )
    ids = np.flatnonzero(~fixed)
    if len(ids) > 4096:
        ids = ids[np.linspace(0, len(ids) - 1, 4096, dtype=int)]
    columns = field.shape[1]
    rows = (len(ids) + len(normal_targets)) * (4 + 3 * (len(views) if views is not None else 2))
    if columns * rows > 24_000_000:
        raise ValueError("Use fewer controls, reflection views or normal samples")
    objective = measurements(
        state,
        data,
        edges,
        ids,
        neighbours,
        length,
        curvature_variation,
        reflection_weight if reflection_distortion else 0.,
        views,
        normal_targets,
    )
    delta, report = objective.solve(uvh[:, 2], delta, field, iterations, limit, detail)
    state.xyz += delta[:, None] * basis[2]
    state.fixed = fixed.copy()
    state.fixed[selected] = True
    state.stage()
    layers = batch.layers(thickness)
    wall = None
    if preserve_thickness:
        from .wall import solidify

        wall = solidify(state, tolerance)
    for item in batch.values():
        check_faces(item)
    applied = state.xyz - state.before
    move = applied @ basis[2]
    errors = abs(move[selected] - offsets)
    mirror = 0.0 if pairs is None else float(np.max(abs(move[pairs] - move)))
    if np.any(applied[fixed]) or np.any(errors > tolerance) or mirror > tolerance:
        raise ValueError("Staged edit breaks a pin, height or mirror constraint")
    if np.linalg.norm(applied, axis=1).max() > limit + tolerance:
        raise ValueError("Staged edit exceeds the movement limit")
    if np.max(np.linalg.norm(applied - move[:, None] * basis[2], axis=1)) > tolerance:
        raise ValueError("A layer correction moved the panel outside its edit direction")
    final = objective.jets((uvh[:, 2] + move)[:, None])[:, :, 0]
    r = objective.evaluate(final, move)
    energy = float(r @ r)
    if not np.isfinite(energy) or energy > report["energy"][0] * 1.00001 + tolerance**2:
        raise ValueError(
            "Staged edit increases the objective. Check compatible layer constraints and precision."
        )
    measured = objective.measure(final)
    for key, threshold in (quality or {}).items():
        if key not in measured:
            raise ValueError(f"Unavailable quality metric {key}")
        if measured[key] > number(threshold, key, zero=True):
            raise ValueError(f"Staged {key} {measured[key]:g} exceeds {threshold:g}")
    report.update(
        final=measured,
        photometry=observations,
        staged_energy=energy,
        axis=basis[2].tolist(),
        samples=len(final),
        fixed_vertices=int(fixed.sum()),
        handles=selected.tolist(),
        handle_error=float(errors.max(initial=0.0)),
        symmetry_error=mirror,
        length=length,
        detail=detail,
        layers=layers,
        wall=wall,
        preview=preview,
    )
    return report | batch.commit(True, preview=preview)


class surface:
    """Chainable Python interface. All geometry work is delegated to the same command as the CLI."""

    def __init__(self, name, **settings):
        self.name = name
        self.settings = settings

    def lock_boundary(self, value=True):
        self.settings["lock_boundary"] = value
        return self

    def preserve_features(self, names):
        if isinstance(names, str):
            raise TypeError("Pass feature names as a list")
        self.settings["features"] = list(names)
        return self

    def constrain_height(self, position, offset):
        self.settings.setdefault("handles", []).append({"position": position, "offset": offset})
        return self

    def optimize(self, **settings):
        return optimize(self.name, **(self.settings | settings))

    def validate(self):
        from .audit import measure

        return measure(self.name, intersections=True)
