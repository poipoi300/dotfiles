# SPDX-License-Identifier: GPL-2.0-or-later
"""Blend swept spheres and ellipsoids into editable quad surfaces using surface nets."""

from math import prod

import numpy as np

from .geometry import points
from .metrics import norm


def primitive(*, center=None, radii=None, axes=None, radius=None, start=None, end=None, tip=None):
    """Return bounds and a negative-inside field in world units."""
    from .surface import number

    if center is not None:
        if any(x is not None for x in (start, end, tip)) or (radius is None) == (radii is None):
            raise ValueError("Specify a center and either radius or three radii")
        c = points([center])[0]
        r = points([radii])[0] if radii is not None else np.full(3, number(radius, "radius"))
        basis = points(axes) if axes is not None else np.eye(3)
        if min(r) <= 0 or basis.shape != (3, 3) or not np.allclose(basis @ basis.T, np.eye(3), atol=1e-7):
            raise ValueError("Use positive radii and three orthonormal world axes")
        extent = norm(basis.T * r)

        def ellipsoid(x):
            # First-order distance near the zero set. Avoid dividing by the gradient at the centre.
            q = (x - c) @ basis.T / r
            d = norm(q)
            return (d - 1) * np.divide(d, norm(q / r), out=np.full_like(d, min(r)), where=d > 0)

        return c - extent, c + extent, ellipsoid
    if radii is not None or axes is not None or start is None or end is None:
        raise ValueError("A sweep needs start, end and radius, with optional tip radius")
    a, b = points([start, end])
    r = number(radius, "radius")
    s = r if tip is None else number(tip, "tip radius")
    length = float(np.linalg.norm(b - a))
    if length <= abs(s - r):
        raise ValueError("Sweep endpoints must be distinct and neither ball may contain the other")
    axis = (b - a) / length
    slope = (s - r) / length
    bias = slope / np.sqrt(1 - slope**2)

    def sweep(x):
        # Minimize distance to the moving centre minus linearly changing radius.
        v = x - a
        along = v @ axis
        t = np.clip(along + bias * norm(v - along[:, None] * axis), 0, length)
        return norm(v - t[:, None] * axis) - (r + slope * t)

    return np.minimum(a - r, b - s), np.maximum(a + r, b + s), sweep


def compose(parts, smooth):
    from .surface import number

    if not isinstance(parts, (list, tuple)) or not 1 <= len(parts) <= 128:
        raise ValueError("Provide 1..128 volume parts")
    radius = number(smooth, "blend radius", zero=True)
    fields = []
    for item in parts:
        spec = dict(item)
        op = spec.pop("op", "union")
        k = number(spec.pop("smooth", radius), "blend radius", zero=True)
        low, high, f = primitive(**spec)
        if op not in ("union", "subtract", "intersect") or (not fields and op != "union"):
            raise ValueError("Start with a union, then use union, subtract or intersect")
        if not fields:
            lo, hi = low, high
        elif op == "union":
            # Smooth min differs from min by at most k/4. Bound its support conservatively.
            lo, hi = np.minimum(lo, low) - k / 4, np.maximum(hi, high) + k / 4
        fields.append((op, k, f))

    def value(x):
        d = fields[0][2](x)
        for op, k, f in fields[1:]:
            sign = 1 if op == "union" else -1
            a, b = sign * d, sign * f(x)
            if op == "subtract":
                b = -b
            d = np.minimum(a, b)
            if k:
                d -= (0.25 / k) * np.maximum(k - np.abs(a - b), 0)**2
            d *= sign
        return d

    return lo, hi, value


def surface_nets(grid):
    """One vertex per active cell, one oriented quad per grid-edge sign change."""
    inside = grid < 0
    shape = np.array(grid.shape)
    cells = shape - 1
    stride = np.array([cells[1] * cells[2], cells[2], 1])
    faces, hits = [], []
    total = 0
    for i in range(3):
        a, b = [slice(None)] * 3, [slice(None)] * 3
        a[i], b[i] = slice(None, -1), slice(1, None)
        crossing = inside[tuple(a)] != inside[tuple(b)]
        total += np.count_nonzero(crossing)
        if total > 1_000_000:
            raise ValueError("Increase voxel size to keep the surface below one million quads")
        if not crossing.any():
            continue
        p = np.argwhere(crossing)
        j, k = (i + 1) % 3, (i + 2) % 3
        if np.any(p[:, [j, k]] == 0) or np.any(p[:, [j, k]] >= cells[[j, k]]):
            raise ValueError("Volume touches the sampling boundary. Reduce smoothing or voxel size")
        base = p @ stride
        face = base[:, None] - [stride[j] + stride[k], stride[k], 0, stride[j]]
        x = grid[tuple(p.T)]
        face[x >= 0] = face[x >= 0, ::-1]
        hit = p.astype(float)
        p[:, i] += 1
        y = grid[tuple(p.T)]
        hit[:, i] += np.clip(x / (x - y), 1e-4, 1 - 1e-4)
        faces.append(face)
        hits.append(hit)
    if not faces:
        raise ValueError("No resolved surface. Check the Boolean operations and voxel size")
    _, inverse, counts = np.unique(np.vstack(faces).ravel(), return_inverse=True, return_counts=True)
    coords = np.column_stack([
        np.bincount(inverse, weights=np.repeat(col, 4)) / counts for col in np.vstack(hits).T
    ])
    return coords, inverse.reshape(-1, 4)


def volume(name, parts, voxel, *, smooth=0.0):
    """Sample an ordered field expression, then verify a closed manifold before publishing."""
    import bmesh
    import bpy

    from . import make_mesh
    from .surface import check_name, number, validate_mesh

    check_name(name)
    step = number(voxel, "voxel size")
    lo, hi, field = compose(parts, smooth)
    size = np.ceil((hi - lo) / step) + 6
    if not np.isfinite(size).all() or prod(size) > 8_000_000:
        raise ValueError("Increase voxel size to keep the grid under eight million samples")
    dims = tuple(size.astype(int))
    origin = (lo + hi - (size - 1) * step) * 0.5
    grid = np.empty(dims, dtype=float)
    for i in range(0, grid.size, 65536):
        ids = np.arange(i, min(i + 65536, grid.size))
        samples = origin + step * np.column_stack(np.unravel_index(ids, dims))
        values = field(samples)
        if not np.isfinite(values).all():
            raise ValueError("Non-finite field values. Check the shape dimensions and voxel size")
        grid.flat[i:i + len(ids)] = values
    xyz, faces = surface_nets(grid)
    obj = make_mesh(name, origin + xyz * step, faces)
    mesh = obj.data
    bm = bmesh.new()
    try:
        bm.from_mesh(mesh)
        if any(not e.is_manifold or not e.is_contiguous for e in bm.edges) or any(
            not v.is_manifold for v in bm.verts
        ):
            raise ValueError("Ambiguous or unresolved volume junction. Reduce voxel size")
        validate_mesh(mesh)
    except Exception:
        bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        raise
    finally:
        bm.free()
    return {"name": name, "vertices": len(xyz), "quads": len(faces), "samples": grid.size, "voxel": step}
