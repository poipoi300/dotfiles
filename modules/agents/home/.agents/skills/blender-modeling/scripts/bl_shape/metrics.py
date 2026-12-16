# SPDX-License-Identifier: GPL-2.0-or-later
"""Differential geometry of polygon surfaces. NumPy only until the Blender adapter."""

from collections import Counter

import numpy as np

from .geometry import points


def dot(x, y):
    return np.einsum("ij,ij->i", x, y)


def norm(x):
    return np.sqrt(dot(x, x))


def normalized(x):
    length = norm(x)[:, None]
    return np.divide(x, length, out=np.zeros_like(x), where=length > 0)


def _corners(xyz, faces):
    if not len(faces):
        raise ValueError("Expected polygon faces")
    sizes = np.fromiter(map(len, faces), dtype=np.int64)
    if min(sizes) < 3:
        raise ValueError("Faces need three or more corners")
    ids = np.concatenate(faces)
    if ids.ndim != 1 or ids.dtype.kind not in "iu" or ids.min() < 0 or ids.max() >= len(xyz):
        raise ValueError("Invalid vertex index")
    ids = ids.astype(np.int64, copy=False)
    ends = sizes.cumsum() - 1
    nxt = np.arange(1, len(ids) + 1)
    nxt[ends] -= sizes
    if np.any(ids == ids[nxt]):
        raise ValueError("Repeated adjacent index")
    prev = np.empty_like(nxt)
    prev[nxt] = np.arange(len(ids))
    return sizes, ids, prev, nxt


def _tensor(xyz, normal, edges, interior):
    """Fit a symmetric tangent map dN = S dX to a one-ring, with equal directional weights."""
    n = len(xyz)
    u = normalized(np.cross(normal, np.eye(3)[np.abs(normal).argmin(axis=1)]))
    v = np.cross(normal, u)
    i, j = np.vstack((edges, edges[:, ::-1])).T
    d = xyz[j] - xyz[i]
    dn = normal[j] - normal[i]
    axes = u[i], v[i]
    x, y = (dot(d, a) for a in axes)
    r = np.hypot(x, y)
    use = (r > norm(d) * 1e-6) & (norm(normal[j]) > 0)
    w = np.divide(1.0, r, out=np.zeros_like(r), where=use)
    x, y = x * w, y * w
    dx, dy = (dot(dn, a) * w for a in axes)

    def acc(values):
        return np.bincount(i, weights=values, minlength=n)

    # Each sample contributes rows [x,y,0] and [0,x,y] for (Sxx,Sxy,Syy).
    xx, xy, yy = acc(x * x), acc(x * y), acc(y * y)
    a = np.zeros((n, 3, 3))
    a[:, 0, 0], a[:, 1, 1], a[:, 2, 2] = xx, xx + yy, yy
    a[:, 0, 1] = a[:, 1, 0] = a[:, 1, 2] = a[:, 2, 1] = xy
    b = np.stack((acc(x * dx), acc(y * dx + x * dy), acc(y * dy)), axis=1)
    valid = interior & (acc(use) >= 3) & (xx * yy - xy * xy > 1e-5 * (xx + yy) ** 2)
    tensor = np.zeros_like(b)
    tensor[valid] = np.linalg.solve(a[valid], b[valid, :, None])[..., 0]
    s, t, h = tensor.T
    mean, spread = (s + h) * 0.5, np.hypot(s - h, 2 * t) * 0.5
    k = np.column_stack((mean - spread, mean + spread))
    # The frame is undetermined on planes and umbilics, even for a perfect quad grid.
    angle = 0.5 * np.arctan2(2 * t, s - h)
    radius = acc(r) / np.maximum(1, acc(use))
    scale = np.max(np.abs(k), axis=1)
    bent = valid & (scale * radius > 1e-6)
    oriented = bent & (2 * spread > 0.2 * scale)
    error = np.abs((np.arctan2(y, x) - angle[i] + np.pi / 4) % (np.pi / 2) - np.pi / 4)
    deviation = np.full(n, np.nan)
    deviation[oriented] = np.degrees(acc(error * use)[oriented] / acc(use)[oriented])
    direction = np.cos(angle[:, None]) * u + np.sin(angle[:, None]) * v
    direction[~oriented] = np.nan
    k[~valid] = np.nan
    return {
        "valid": valid,
        "curvature": k,
        "direction_max": direction,
        "alignment_degrees": deviation,
        "saddle": bent & (k[:, 0] < -0.05 * scale) & (k[:, 1] > 0.05 * scale),
        "edge_scale": radius,
    }


def _uv_metric(xyz, uv, ids, prev, nxt, first, second, paired):
    """Corner singular-value ratio, independent of global texture resolution."""
    uv = points(uv, columns=2)
    if len(uv) != len(ids):
        raise ValueError("UVs must have one row per face corner")
    # Map the two tangent vectors at each corner into its UV chart. This avoids
    # inserting a preferred triangulation diagonal into quads.
    a, b = xyz[ids[nxt]] - xyz[ids], xyz[ids[prev]] - xyz[ids]
    p, q = uv[nxt] - uv, uv[prev] - uv
    area = norm(np.cross(a, b))
    det = abs(p[:, 0] * q[:, 1] - p[:, 1] * q[:, 0])
    valid = (area > norm(a) * norm(b) * 1e-9) & (det > norm(p) * norm(q) * 1e-9)
    # tr(J^T J)/(2|det J|) = (ratio + 1/ratio)/2.
    numerator = dot(p, p) * dot(b, b) + dot(q, q) * dot(a, a) - 2 * dot(p, q) * dot(a, b)
    ratio = np.full(len(ids), np.nan)
    c = np.maximum(1, numerator[valid] / (2 * area[valid] * det[valid]))
    ratio[valid] = c + np.sqrt(c * c - 1)
    f, s = first[paired], second[paired]
    seam = np.zeros(len(first), bool)
    seam[paired] = (norm(uv[f] - uv[nxt[s]]) > 1e-6) | (norm(uv[nxt[f]] - uv[s]) > 1e-6)
    return {"uv_ratio": ratio, "uv_seam": seam}


def analyze(xyz, faces, *, uv=None):
    """Return per-vertex, per-edge and optional per-corner fields in input index order."""
    xyz = points(xyz, minimum=3)
    sizes, ids, prev, nxt = _corners(xyz, faces)
    ends = np.stack((ids, ids[nxt]), axis=1)
    edges, inverse, counts = np.unique(np.sort(ends, axis=1), axis=0, return_inverse=True, return_counts=True)
    order = np.argsort(inverse.ravel(), kind="stable")
    last = counts.cumsum() - 1
    first, second = order[last - counts + 1], order[last]
    paired = (counts == 2) & (ids[first] != ids[second])
    boundary = counts == 1
    invalid = ~(paired | boundary)
    n = len(xyz)
    valence = np.bincount(edges.ravel(), minlength=n)
    interior = valence >= 3
    interior[edges[~paired]] = False
    # Vector area for arbitrary polygons. Center before summing to reduce cancellation.
    p = xyz[ids] - xyz[ids[0]]
    normals = np.add.reduceat(np.cross(p, p[nxt]), np.r_[0, sizes.cumsum()[:-1]])
    vertex_normals = np.zeros_like(xyz)
    np.add.at(vertex_normals, ids, np.repeat(normals, sizes, axis=0))
    interior[ids[np.repeat(norm(normals) == 0, sizes)]] = False
    field = _tensor(xyz, normalized(vertex_normals), edges, interior)
    field.update(
        valence=valence,
        edges=edges,
        boundary=boundary,
        invalid=invalid,
        corners=ids,
        face_sizes=sizes,
        interior=interior,
    )
    if uv is not None:
        field.update(_uv_metric(xyz, uv, ids, prev, nxt, first, second, paired))
    return field


def quantiles(values):
    finite = values[np.isfinite(values)]
    if not len(finite):
        return None
    median, tail = np.percentile(finite, [50, 90])
    return {"median": float(median), "p90": float(tail)}


def summarize(field):
    counts, edges = field["valence"], field["edges"]
    interior, good = field["interior"], field["valid"]
    curv = field["curvature"]
    valid_n = int(good.sum())
    poles = interior & (counts != 4)
    pair = np.sort(counts[edges], axis=1)
    summary = {
        "vertices": len(counts),
        "edges": len(edges),
        "faces": len(field["face_sizes"]),
        "quads": int(np.count_nonzero(field["face_sizes"] == 4)),
        "boundary_edges": int(field["boundary"].sum()),
        "nonmanifold_or_reversed_edges": int(field["invalid"].sum()),
        "valence_interior": {str(k): v for k, v in sorted(Counter(counts[interior]).items())},
        "irregular_interior": int(poles.sum()),
        "adjacent_3_5": int(np.count_nonzero((pair[:, 0] == 3) & (pair[:, 1] == 5) & interior[edges].all(1))),
        "fitted": valid_n,
        "saddle_fraction": float(field["saddle"].sum() / valid_n) if valid_n else None,
        "abs_k_max": quantiles(np.max(np.abs(curv), axis=1)),
        "alignment_degrees": quantiles(field["alignment_degrees"]),
        "oriented": int(np.isfinite(field["alignment_degrees"]).sum()),
    }
    if "uv_ratio" in field:
        summary.update(
            uv_ratio=quantiles(field["uv_ratio"]),
            invalid_uv_corners=int(np.count_nonzero(~np.isfinite(field["uv_ratio"]))),
            uv_seams=int(field["uv_seam"].sum()),
        )
    return summary


def differential(name, *, vertices=None):
    """Measure evaluated, world-space geometry without changing a Blender mesh."""
    from .audit import evaluated
    from .geometry import integer

    with evaluated(name) as (mesh, xyz, _):
        indices = np.empty(len(mesh.loops), dtype="i")
        mesh.loops.foreach_get("vertex_index", indices)
        offsets = np.empty(len(mesh.polygons), dtype="i")
        mesh.polygons.foreach_get("loop_start", offsets)
        uv = None
        if mesh.uv_layers.active is not None:
            uv = np.empty((len(indices), 2), dtype="f")
            mesh.uv_layers.active.uv.foreach_get("vector", uv.ravel())
        field = analyze(xyz, np.split(indices, offsets[1:]), uv=uv)
    result = summarize(field)
    if vertices is not None:
        result["samples"] = []
        for i in vertices:
            i = integer(i, 0, len(xyz) - 1)
            direction = field["direction_max"][i]
            result["samples"].append(
                {
                    "vertex": i,
                    "valence": int(field["valence"][i]),
                    "k": field["curvature"][i].tolist() if field["valid"][i] else None,
                    "direction_max": direction.tolist() if np.isfinite(direction).all() else None,
                }
            )
    return result
