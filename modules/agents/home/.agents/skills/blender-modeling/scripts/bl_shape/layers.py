# SPDX-License-Identifier: GPL-2.0-or-later
"""Measured wall offsets on arbitrary paired layers and solidified shells."""

import bmesh
import numpy as np

from .audit import tree
from .surface import number, publish, workspace

ATTRIBUTE = "bl_shape_side"


def split_shell(mesh, tris):
    attribute = mesh.attributes.get(ATTRIBUTE)
    if not attribute or attribute.domain != "POINT" or attribute.data_type != "INT":
        raise ValueError("Use a generated shell or supply separate base and surface objects")
    sides = np.empty(len(mesh.vertices), "i")
    attribute.data.foreach_get("value", sides)
    layers = [tris[np.all(sides[tris] == k, axis=1)] for k in (1, 2)]
    if any(len(t) == 0 for t in layers):
        raise ValueError("Invalid shell layer tags")
    return layers


def samples(tris):
    """One sample per vertex plus face centroids, with barycentric back-projection."""
    unique = np.unique(tris)
    corners = np.vstack([np.repeat(unique[:, None], 3, axis=1), tris])
    factors = np.zeros((len(corners), 3))
    factors[: len(unique), 0] = 1.0
    factors[len(unique) :] = 1.0 / 3
    return corners, factors


def nearest(index, query, side):
    distance = np.empty(len(query))
    directions = np.empty_like(query)
    for i, p in enumerate(query):
        hit, normal, _, d = index.find_nearest(p)
        if hit is None:
            raise ValueError("Could not locate the reference surface")
        diff = p - np.asarray(hit)
        sign = side if np.dot(diff, normal) >= 0 else -side
        distance[i] = sign * d
        directions[i] = sign * diff / d if d > 1.0e-10 else side * np.asarray(normal)
    return distance, directions


def report(distance):
    return {
        "minimum": float(distance.min()),
        "maximum": float(distance.max()),
        "mean": float(distance.mean()),
        "samples": len(distance),
    }


def clearance_samples(moving, base, minimum):
    """Retain the closest violating point per moving triangle as a barycentric constraint."""
    from .contacts import violations
    from .metrics import dot

    closest = {}
    for near in violations(moving, base, minimum):
        i = near["triangles"][0]
        if i not in closest or near["distance"] < closest[i]["distance"]:
            closest[i] = near
    if not closest:
        return None
    ids = moving.tris[list(closest)]
    points = np.array([item["points"][0] for item in closest.values()])
    a, b, c = moving.xyz[ids].transpose(1, 0, 2)
    normal = np.cross(b - a, c - a)
    den = dot(normal, normal)
    if np.any(den == 0):
        raise ValueError("Degenerate moving layer triangle")
    v = dot(normal, np.cross(points - a, c - a)) / den
    w = dot(normal, np.cross(b - a, points - a)) / den
    weights = np.clip(np.column_stack([1 - v - w, v, w]), 0, 1)
    return ids, weights / weights.sum(axis=1, keepdims=True)


def shell(source, thickness, name="Shell", *, tolerance=None):
    thickness = number(thickness, "thickness")
    tol = number(tolerance, "tolerance") if tolerance is not None else max(1.0e-7, thickness * 0.02)
    with workspace([source], name) as (bm, _, attributes):
        if bm.verts.layers.int.get(ATTRIBUTE):
            raise ValueError("Input already contains shell layers")
        tag = bm.verts.layers.int.new(ATTRIBUTE)
        original = set(bm.verts)
        bmesh.ops.solidify(bm, geom=list(bm.faces), thickness=thickness)
        bm.verts.index_update()
        for v in bm.verts:
            v[tag] = 1 if v in original else 2
        sides = np.asarray([v[tag] for v in bm.verts])

        def verify(xyz, tris):
            a, b = [tris[np.all(sides[tris] == k, axis=1)] for k in (1, 2)]
            ids, w = samples(b)
            distance, _ = nearest(tree(xyz, a), np.einsum("ij,ijk->ik", w, xyz[ids]), -1)
            err = float(max(abs(distance - thickness)))
            if err > tol:
                raise ValueError(f"Shell offset error {err:g} exceeds tolerance {tol:g}")
            return {"measured": report(distance), "max_error": err}

        return publish(bm, name, attributes, closed=True, verify=verify)


def constrain(
    batch,
    *,
    shell=None,
    base=None,
    surface=None,
    minimum=None,
    maximum=None,
    preserve=False,
    side=1,
    tolerance=1.0e-5,
    iterations=40,
):
    """Project layer samples into an interval while retaining tangential movement."""
    from .geometry import integer

    integer(iterations, 1, 200)
    tol = number(tolerance, "thickness tolerance")
    if side not in (-1, 1) or type(preserve) is not bool:
        raise ValueError("Use a signed side and boolean preserve")
    if shell is not None:
        if base or surface:
            raise ValueError("Choose a shell or separate surfaces")
        fixed = moving = batch[shell]
        ref, wall = split_shell(fixed.obj.data, fixed.tris)
        side = -1
    else:
        if not base or not surface or base == surface:
            raise ValueError("Choose two distinct layers")
        fixed = batch.reference(base)
        moving = batch[surface]
        ref, wall = fixed.tris, moving.tris
    if not len(ref) or not len(wall):
        raise ValueError("Both layers require faces")
    if preserve and (minimum is not None or maximum is not None):
        raise ValueError("Specify preserve or a thickness interval")
    if not preserve and minimum is None and maximum is None:
        raise ValueError("Specify minimum, maximum or preserve")
    ids, weights = samples(wall)

    def sample(p):
        return np.einsum("ij,ijk->ik", weights, p[ids])

    if preserve:
        lo, _ = nearest(tree(fixed.before, ref), sample(moving.before), side)
        if lo.min() <= 0:
            raise ValueError("Initial layer is on the wrong side or already touching")
        hi = lo
    else:
        lo = number(minimum, "minimum") if minimum is not None else 0.0
        hi = number(maximum, "maximum") if maximum is not None else np.inf
        if lo > hi:
            raise ValueError("Thickness interval is reversed")
    from .contacts import Surface

    base_surface = Surface(fixed.xyz, ref)
    index = base_surface.index
    original_samples = len(ids)
    for step in range(iterations + 1):
        d, gradient = nearest(index, sample(moving.xyz), side)
        if step == 0:
            initial = report(d)
        error = np.clip(d, lo, hi) - d
        maximum_error = float(np.max(abs(error)))
        if maximum_error <= tol:
            candidate = Surface(moving.xyz, wall)
            if np.min(d) <= 0 or candidate.index.overlap(index):
                raise ValueError("Layer crosses or touches its reference surface")
            extra = None
            if minimum is not None and lo > tol:
                extra = clearance_samples(candidate, base_surface, lo - tol)
            if extra is not None:
                if step == iterations:
                    raise ValueError("Layer clearance still fails between samples. Refine the surfaces")
                ids = np.vstack([ids, extra[0]])
                weights = np.vstack([weights, extra[1]])
                continue
            return {
                "surface": moving.obj.name,
                "clearance_samples_added": len(ids) - original_samples,
                "before": initial,
                "after": report(d),
                "max_error": maximum_error,
                "iterations": step,
            }
        if step == iterations:
            break
        # Weighted simultaneous position projections. Each triangle constraint
        # distributes its correction to all three free vertices.
        active = abs(error) > tol * 0.25
        factors = weights[active].copy()
        indices = ids[active]
        factors[moving.fixed[indices]] = 0
        den = np.sum(factors**2, axis=1)
        if np.any((den == 0) & (abs(error[active]) > tol)):
            raise ValueError("A fixed landmark conflicts with the requested thickness")
        correction = (error[active] / np.maximum(den, 1.0e-20))[:, None] * gradient[active]
        delta = np.zeros_like(moving.xyz)
        np.add.at(delta, indices, correction[:, None, :] * factors[:, :, None])
        counts = np.bincount(indices.ravel(), (factors.ravel() > 0).astype(float), minlength=len(delta))
        moving.xyz += delta / np.maximum(1, counts[:, None])
        moving.stage()
    raise ValueError(f"Thickness solve failed to reach {tol:g}. Residual {maximum_error:g}")
