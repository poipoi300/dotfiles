# SPDX-License-Identifier: GPL-2.0-or-later
"""Cut a disk of faces and connect its boundary to a curved opening on a copy."""

import bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree
import numpy as np

from .audit import evaluated
from .contacts import Surface, check
from .geometry import integer, points, quads
from .surface import number, publish, workspace


def boundary(bm, center, frame, normal, surround, faces):
    """Order the selected disk's perimeter in face winding order."""
    if faces is None:
        # Select only the front-facing connected sheet closest to the centre.
        candidates = {}
        origin, axis = Vector(center), Vector(normal)
        horizontal, vertical = map(Vector, frame)
        for f in bm.faces:
            if f.normal.dot(axis) <= 0:
                continue
            delta = f.calc_center_median() - origin
            if delta.dot(horizontal)**2 + delta.dot(vertical)**2 <= surround**2:
                candidates[f] = delta.length_squared
        if not candidates:
            raise ValueError("No front-facing faces. Check axes and surround")
        todo = [min(candidates, key=candidates.get)]
        selected = set(todo)
        while todo:
            for edge in todo.pop().edges:
                for other in edge.link_faces:
                    if other in candidates and other not in selected:
                        selected.add(other)
                        todo.append(other)
    else:
        bm.faces.ensure_lookup_table()
        selected = {bm.faces[integer(i, 0, len(bm.faces) - 1)] for i in faces}
    links = {}
    for face in selected:
        for loop in face.loops:
            edge = loop.edge
            if not edge.is_manifold:
                raise ValueError("The cut must be inside the surface, away from open edges")
            if any(f not in selected for f in edge.link_faces):
                if loop.vert in links:
                    raise ValueError("Pinched cut perimeter. Refine the surface")
                links[loop.vert] = loop.link_loop_next.vert
    if len(links) < 4:
        raise ValueError("Select a disk with at least four perimeter vertices")
    ring = [min(links, key=lambda v: v.index)]
    while links and ring[-1] in links:
        ring.append(links.pop(ring[-1]))
    if links or ring[-1] != ring[0]:
        raise ValueError("Choose one disk with one simple boundary")
    ring.pop()
    verts = {v for f in selected for v in f.verts}
    edges = {e for f in selected for e in f.edges}
    if len(verts) - len(edges) + len(selected) != 1:
        raise ValueError("The selected faces must form a disk")
    return selected, ring


def aperture(source, name, center, u, v, *, surround=2.0, faces=None, steps=6, pinch=0.0, outline=None,
             crown=0.0, support=None, gap=0.0, minimum=0.0):
    """Cut a rounded or polygonal opening, optionally fitting the rim over a backing mesh."""
    integer(steps, 2, 128)
    number(gap, "axial gap", zero=True)
    number(minimum, "minimum clearance", zero=True)
    if number(surround, "surround") <= 1 or not 0 <= number(pinch, "pinch", zero=True) < 1:
        raise ValueError("Use surround > 1 and 0 <= pinch < 1")
    if type(crown) not in (float, int) or not np.isfinite(crown):
        raise ValueError("Use a finite signed crown height")
    center, u, v = points([center, u, v])
    scale = np.linalg.norm([u, v], axis=1)
    if min(scale) == 0 or abs(u @ v) > np.prod(scale) * 1e-6:
        raise ValueError("Use two nonzero perpendicular half-axes")
    frame = np.array([u, v]) / scale[:, None]**2
    axis = np.cross(u, v) / np.prod(scale)
    backing, front = None, None
    if support is not None:
        if source == support:
            raise ValueError("Use a separate support")
        with evaluated(support) as (_, xyz, tri):
            support_mesh = Surface(xyz, tri)
            backing = support_mesh.index
            front = ((xyz - center) @ axis).max() + max(scale)
    elif gap or minimum:
        raise ValueError("A gap or clearance needs a support surface")

    with workspace([source], name) as (bm, _, attributes):
        selected, ring = boundary(bm, center, frame, axis, surround, faces)
        if len(ring) * (steps + 1) > 500_000:
            raise ValueError("Reduce rim density")
        outer = np.array([tuple(vtx.co) for vtx in ring])
        normals = np.array([tuple(vtx.normal) for vtx in ring])
        uv = (outer - center) @ frame.T
        if not all(f.normal.dot(Vector(axis)) > 0 for f in selected):
            raise ValueError("The disk must project onto the opening plane without folds")
        vertices = {v: i for i, v in enumerate(sorted({v for f in selected for v in f.verts}, key=lambda v: v.index))}
        disk = BVHTree.FromPolygons([v.co for v in vertices],
                                    [[vertices[v] for v in f.verts] for f in selected])
        above = max((np.asarray(v.co) - center) @ axis for v in vertices) + max(scale)
        slot = min(selected, key=lambda f: f.index).material_index
        if outline is None:
            layout = rounded(uv, normals @ axis, pinch, steps)
        else:
            if pinch:
                raise ValueError("Specify corners in outline instead of using pinch")
            layout = polygonal(uv, outline, steps)
        xy, cells, outer_ids, inner_ids, ratio, columns = layout
        flat = center + xy @ np.array([u, v])

        def backing_height(p):
            if backing is not None:
                hit, _, _, _ = backing.ray_cast(p + front * axis, -axis)
                if hit is not None:
                    return (np.asarray(hit) - center) @ axis + gap
            return None

        # Interpolate from the original disk to the supported rim. The quintic
        # weight and compact crown have zero first and second end derivatives.
        verts = dict(zip(outer_ids, ring))
        targets = [backing_height(flat[i]) for i in inner_ids]
        if backing is not None and None in targets:
            raise ValueError("The support must cover the entire rim")
        rim_heights = dict(zip(inner_ids, targets))
        bmesh.ops.delete(bm, geom=list(selected), context="FACES")
        for i, p in enumerate(flat):
            if i in verts:
                continue
            if i in rim_heights:
                verts[i] = bm.verts.new(p + (rim_heights[i] or 0.) * axis)
                continue
            hit, _, _, _ = disk.ray_cast(p + above * axis, -axis)
            if hit is None:
                raise ValueError("The transition must project inside the selected disk")
            original = (np.asarray(hit) - center) @ axis
            base = backing_height(p)
            target = base if columns is None else targets[columns[i]]
            t = ratio[i]
            weight = t**3 * (10 - 15*t + 6*t*t)
            h = (1 - weight) * original + weight * (target or 0.) + crown * (4 * t * (1 - t))**3
            verts[i] = bm.verts.new(p + (h if base is None else max(h, base)) * axis)
        for cell in cells:
            face = bm.faces.new([verts[i] for i in cell])
            face.material_index = slot
            face.smooth = True
        bm.verts.index_update()
        rim = [verts[i].index for i in inner_ids]

        def verify(xyz, tri):
            if backing is not None:
                result = check((name, support), Surface(xyz, tri), support_mesh, "clear", minimum)
                if not result["ok"]:
                    raise ValueError("The result intersects its support or violates minimum clearance. "
                                     "Increase gap or rim resolution")
            return {"rim": rim, "steps": steps, "removed_faces": len(selected), "support": support}

        return publish(bm, name, attributes, verify=verify)


def rounded(uv, facing, pinch, steps):
    """Plan a star-shaped quad annulus with a common column per rim vertex."""
    radius = np.linalg.norm(uv, axis=1)
    if min(radius) <= 1 or min(facing) < 0.05:
        raise ValueError("Use a wider, front-facing surround enclosing the opening")
    direction = uv / radius[:, None]
    x, y = direction.T
    if min(x * np.roll(y, -1) - y * np.roll(x, -1)) <= 1e-7:
        raise ValueError("Opening requires a star-shaped perimeter. Adjust selection or centre")
    # Contract along each ray for pointed corners, preserving the cyclic ordering.
    # Interpolate x² + y² = 1 towards the pointed arch x² + |y| = 1.
    linear = pinch * abs(y)
    taper = 2 / (np.sqrt(linear**2 + 4 * (1 - pinch * y**2)) + linear)
    plan = direction * taper[:, None]
    # Leave the stepped original perimeter intact. Start blending at a
    # smooth shoulder so the grid pattern cannot modulate the crown.
    shoulder = (1 + .92 * (min(radius) - 1)) * direction
    xy = np.vstack([uv, np.linspace(shoulder, plan, steps + 1).reshape(-1, 2)])
    ids = np.arange(len(xy)).reshape(-1, len(uv))
    ratio = np.repeat(np.r_[0., np.linspace(0, 1, steps + 1)], len(uv))
    return xy, quads(ids, wrap=True), ids[0], ids[-1], ratio, ids.ravel() % len(uv)


def distances(samples, loop):
    """Shortest distance to the piecewise-linear boundary in normalized coordinates."""
    delta = np.roll(loop, -1, axis=0) - loop
    lengths = np.sum(delta**2, axis=1)
    if lengths.min() < 1.e-14:
        raise ValueError("Collapsed perimeter segment")
    result = np.empty(len(samples))
    batch = max(1, 65536 // len(loop))
    for offset in range(0, len(samples), batch):
        block = slice(offset, offset + batch)
        d = samples[block, None] - loop
        t = np.clip(np.einsum("ijk,jk->ij", d, delta) / lengths, 0., 1.)
        d -= t[..., None] * delta
        result[block] = np.sqrt(np.einsum("ijk,ijk->ij", d, d).min(axis=1))
    return result


def polygonal(uv, outline, steps):
    """Plan a constrained triangulation of the gap around a polygon."""
    from .trimming import ring as contour, triangulate, validate_rings

    path = 2 * contour((points(outline, 2, 3) + 1) / 2) - 1
    validate_rings([uv, path])
    # Only subdivide the new rim. Preserve every existing perimeter edge and
    # every design corner, including re-entrant corners invisible from the centre.
    counts = np.ceil(np.linalg.norm(np.roll(path, -1, axis=0) - path, axis=1) * steps).astype(int)
    extent = np.ptp(uv, axis=0)
    budget = np.ceil(extent * steps)
    if (counts.sum() > 65536 or budget.max() > 4096 or budget.prod() > 131072
            or (budget.prod() + counts.sum()) * (len(uv) + len(path)) > 32_000_000):
        raise ValueError("Reduce the outline, selection or rim density")
    rim = np.concatenate([np.linspace(p, q, n, endpoint=False)
                          for p, q, n in zip(path, np.roll(path, -1, axis=0), counts)])
    axes = [np.linspace(lo, hi, int(n) + 1)[1:-1] for lo, hi, n in zip(uv.min(0), uv.max(0), budget)]
    grid = np.stack(np.meshgrid(*axes), axis=-1).reshape(-1, 2)
    keep = np.minimum(distances(grid, uv), distances(grid, path)) > .25 / steps
    coords = np.vstack([uv, rim, grid[keep]])
    polygons = [list(range(len(uv))), list(range(len(uv), len(uv) + len(rim)))]
    xy, faces, ids, _ = triangulate(coords.tolist(), polygons, preserve=True)
    outer, inner = ids[:len(uv)], ids[len(uv):]
    xy[ids] = coords[:len(ids)]
    # A distance ratio is defined on concave domains where radial rays cross.
    a, b = distances(xy, uv), distances(xy, path)
    if (a + b).min() <= 1.e-7:
        raise ValueError("Aperture touches the perimeter")
    return xy, faces, outer, inner, a / (a + b), None
