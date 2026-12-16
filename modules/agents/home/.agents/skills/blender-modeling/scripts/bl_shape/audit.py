# SPDX-License-Identifier: GPL-2.0-or-later
"""World-space diagnostics on evaluated geometry, without modifying source data."""

from collections import Counter
from contextlib import contextmanager

import numpy as np


def coordinates(mesh, world):
    values = np.empty(3 * len(mesh.vertices), dtype="f")
    mesh.vertices.foreach_get("co", values)
    transform = np.asarray(world, dtype=float)
    xyz = values.reshape(-1, 3) @ transform[:3, :3].T + transform[:3, 3]
    if not len(xyz) or not np.isfinite(xyz).all():
        raise ValueError("Expected nonempty, finite coordinates")
    return xyz


def triangles(mesh):
    tris = np.empty((len(mesh.loop_triangles), 3), dtype="i")
    mesh.loop_triangles.foreach_get("vertices", tris.ravel())
    return tris


@contextmanager
def evaluated(name, *, curves=False):
    import bpy

    from .inspection import TYPES, geometry

    obj = bpy.context.scene.objects[name]
    if obj.type != "MESH" and not (curves and obj.type in TYPES - {"CURVES"}):
        raise ValueError("Expected mesh object" if not curves else "Expected a tessellated surface")
    with geometry(obj, bpy.context.evaluated_depsgraph_get()) as (mesh, _, xyz, _matrix):
        if not len(xyz) or not len(mesh.loop_triangles):
            raise ValueError("Mesh has no faces")
        yield mesh, xyz, triangles(mesh)


def groups(edges):
    """Hook larger component roots onto smaller ones and compress all paths in parallel."""
    if not len(edges):
        return []
    edges = np.asarray(edges, dtype=np.intp)
    if edges.max() > 4 * len(edges):
        # Sparse boundary loops can reference just a few vertices of a very large mesh.
        edges = np.unique(edges, return_inverse=True)[1].reshape(-1, 2)
    used = np.bincount(edges.ravel()) > 0
    parent = np.arange(len(used))
    a, b = edges.T
    while len(a):
        np.minimum.at(parent, np.maximum(a, b), np.minimum(a, b))
        while not np.array_equal(parent[parent], parent):
            parent = parent[parent]
        a, b = parent[a], parent[b]
        cut = a != b
        a, b = a[cut], b[cut]
    sizes = np.bincount(parent[used])
    return sorted(sizes[sizes > 0].tolist(), reverse=True)


def tree(xyz, tris):
    from mathutils.bvhtree import BVHTree

    return BVHTree.FromPolygons(xyz.tolist(), tris.tolist(), all_triangles=True)


def area_limit(spans):
    """Use one relative triangle-area floor in audits and constructive operations."""
    return float(max(spans)) ** 2 * 1.0e-12


def measure(name, intersections=False):
    """Report connectivity, sampling, orientation and optionally triangle overlaps."""
    from .contacts import Surface

    with evaluated(name, curves=True) as (m, xyz, tris):
        return diagnostics(name, m, Surface(xyz, tris), intersections)


def diagnostics(name, m, surface, intersections):
    xyz, tris = surface.xyz, surface.tris
    loops = np.empty(len(m.loops), dtype="i")
    m.loops.foreach_get("vertex_index", loops)
    starts = np.empty(len(m.polygons), dtype="i")
    m.polygons.foreach_get("loop_start", starts)
    degree = np.diff(np.r_[starts, len(loops)])
    nxt = np.roll(loops, -1)
    nxt[starts + degree - 1] = loops[starts]
    # Blender already stores each corner's undirected edge. Counting these indices
    # avoids sorting a second copy of millions of directed pairs on evaluated meshes.
    idx = np.empty(len(loops), dtype="i")
    m.loops.foreach_get("edge_index", idx)
    counts = np.bincount(idx, minlength=len(m.edges))
    winding = np.bincount(idx, np.sign(nxt - loops), minlength=len(m.edges))
    edges = np.empty((len(m.edges), 2), dtype="i")
    m.edges.foreach_get("vertices", edges.ravel())
    used = counts > 0
    edges, counts, winding = edges[used], counts[used], winding[used]
    lengths = np.linalg.norm(xyz[edges[:, 0]] - xyz[edges[:, 1]], axis=1)
    a, b, c = xyz[tris].transpose(1, 0, 2)
    normals = np.cross(b - a, c - a)
    areas = 0.5 * np.linalg.norm(normals, axis=1)
    size = np.ptp(xyz, axis=0)
    invalid = np.flatnonzero(areas <= area_limit(size))
    boundary = edges[counts == 1]
    rings = groups(boundary)
    parts = groups(edges)
    clashes = np.flatnonzero((counts == 2) & (winding != 0))
    info = {
        "name": name,
        "vertices": len(xyz),
        "faces": len(m.polygons),
        "quads": int(np.count_nonzero(degree == 4)),
        "edges": len(m.edges),
        "face_sizes": dict(Counter(degree.tolist())),
        "size": size.tolist(),
        "components": len(parts),
        "largest_components": parts[:8],
        "unused_vertices": len(xyz) - sum(parts),
        "wire_edges": len(m.edges) - len(edges),
        "boundary_edges": len(boundary),
        "boundary_components": len(rings),
        "largest_boundaries": rings[:8],
        "overfull_edges": int(np.count_nonzero(counts > 2)),
        "inconsistent_edges": len(clashes),
        "degenerate_triangles": len(invalid),
        "degenerate_examples": invalid[:6].tolist(),
        "area": float(areas.sum()),
        "edge_p05_p50_p95": np.quantile(lengths, [0.05, 0.5, 0.95]).tolist(),
    }
    if not len(boundary) and max(counts) == 2 and not len(clashes):
        info["signed_volume"] = float(np.sum((a - xyz.mean(axis=0)) * normals) / 6)
    if intersections:
        index = surface.index
        pairs = [
            (i, j) for i, j in index.overlap(index) if i < j and not set(tris[i]).intersection(tris[j])
        ]
        info.update(overlap_pairs=len(pairs), overlap_examples=pairs[:6])
        if pairs:
            from .contacts import intersection_point

            info["overlap_points"] = [intersection_point(xyz[tris[i]], xyz[tris[j]]) for i, j in pairs[:6]]
            info["first_overlap_center"] = xyz[tris[pairs[0][0]]].mean(axis=0).tolist()
    return info


def _contact_groups(contacts, surfaces, group_by):
    """Summarize interface failures without inferring permission to intersect."""
    import bpy

    labels = {}
    if isinstance(group_by, dict):
        for label, names in group_by.items():
            if not isinstance(label, str) or not label or not isinstance(names, (list, tuple)) or not names:
                raise ValueError("Supply group labels and nonempty lists of surface names")
            for name in names:
                if name not in surfaces or name in labels:
                    raise ValueError(f"Unknown or repeated surface in contact groups: {name}")
                labels[name] = label
    elif group_by in ("collection", "parent"):
        for name in surfaces:
            obj = bpy.context.scene.objects[name]
            if group_by == "parent":
                labels[name] = obj.parent.name if obj.parent else None
            else:
                labels[name] = " / ".join(sorted(c.name for c in obj.users_collection)) or None
    else:
        raise ValueError("Use collection, parent or named groups of objects")
    groups = {}
    for row in contacts:
        if row["status"] == "clear":
            continue
        key = tuple(sorted((labels.get(n) for n in row["pair"]), key=lambda x: x or ""))
        bucket = groups.setdefault(key, {"groups": list(key), "failed": 0, "accepted": 0,
                                         "undeclared": 0, "examples": []})
        bucket["accepted" if row["ok"] else "failed"] += 1
        bucket["undeclared"] += int(not row["declared"])
        if len(bucket["examples"]) < 3:
            bucket["examples"].append(row["pair"])
    return sorted(groups.values(), key=lambda r: (-r["failed"], -r["accepted"], str(r["groups"])))


def audit(
    name=None, intersections=False, *, objects=None, check_pairs=(), all_pairs=False,
    curves=False, details=False, strand_radius=False, size_limits=None, full=False, group_by=None,
):
    """With a name, keep the original one-mesh report. Otherwise check an assembly."""
    import bpy
    from itertools import combinations

    from .contacts import Surface, candidates_by_bounds, check, policies
    from .inspection import scan

    if not all(type(x) is bool for x in (intersections, all_pairs, curves, details, full, strand_radius)):
        raise TypeError("Use boolean audit switches")
    if full:
        if name is not None or objects is not None:
            raise ValueError("A full audit covers the entire scene. Omit name and objects")
        intersections = all_pairs = True
    if name is not None:
        if objects is not None or size_limits is not None or group_by is not None or any(
                (check_pairs, all_pairs, curves, details, strand_radius)):
            raise ValueError("Use objects instead of name for an assembly audit")
        return measure(name, intersections)
    rules = policies(check_pairs)
    if group_by is not None and not (all_pairs or rules):
        raise ValueError("Contact groups require all_pairs, full or explicit check_pairs")
    required = {n for pair in rules for n in pair}
    surfaces, rows, issues, checked = {}, [], [], set()
    counts = Counter()

    def visit(obj, mesh, xyz):
        if obj.type == "CURVES" or (obj.type != "MESH" and not curves and obj.name not in required):
            return
        tri = triangles(mesh)
        if not len(tri):
            issues.append({"name": obj.name, "problems": {"no_faces": True}})
            return
        surface = Surface(xyz, tri)
        if all_pairs or obj.name in required:
            surfaces[obj.name] = surface
        if obj.type != "MESH" and not curves:
            return
        row = diagnostics(obj.name, mesh, surface, intersections)
        if obj.type == "MESH":
            checked.add(obj.name)
        counts.update(surfaces=1, vertices=len(xyz), faces=len(mesh.polygons))
        fields = ("unused_vertices", "wire_edges", "overfull_edges", "inconsistent_edges",
                  "degenerate_triangles", "overlap_pairs")
        problems = {key: row[key] for key in fields if row.get(key)}
        if row.get("signed_volume", 0) < 0:
            problems["negative_volume"] = row["signed_volume"]
        if problems:
            issues.append({"name": obj.name, "problems": problems, "points": row.get("overlap_points", [])})
        if details:
            rows.append(row)

    bounds = scan(objects, strand_radius, False, visit, size_limits=size_limits)
    if required - surfaces.keys():
        raise ValueError(f"Missing evaluated surfaces for {sorted(required - surfaces.keys())}")

    def interfaces():
        yield from rules
        if all_pairs:
            # Never prune explicit rules, including joins and positive clearances.
            pairs = combinations(sorted(surfaces), 2) if details else candidates_by_bounds(surfaces)
            yield from (pair for pair in pairs if pair not in rules)

    contacts, failures, implicit_hits, accepted = [], 0, 0, 0
    for pair in interfaces():
        mode, minimum = rules.get(pair, ("clear", 0.0))
        row = check(pair, surfaces[pair[0]], surfaces[pair[1]], mode, minimum)
        failures += not row["ok"]
        if row["overlap_pairs"]:
            implicit_hits += pair not in rules
            accepted += row["ok"]
        if not all_pairs or details or row["status"] != "clear":
            row["declared"] = pair in rules
            contacts.append(row)
    total = len(surfaces)
    pair_count = total * (total - 1) // 2 if all_pairs else len(rules)
    omitted = sorted(o.name for o in bpy.context.scene.objects if o.type == "MESH" and o.name not in checked)
    coverage = {
        "scene_meshes": len(checked) + len(omitted), "checked_meshes": len(checked),
        "omitted_meshes": len(omitted), "omitted_examples": omitted[:12],
        "all_meshes_checked": bool(checked) and not omitted,
        "all_pairs": all_pairs, "declared_pairs": len(rules),
    }
    valid_size = bounds["measured"] and not (bounds["empty"] or bounds.get("size_violations"))
    return {
        "ok": bool(valid_size and not issues and not failures and (not full or (counts["surfaces"] and not omitted))),
        "coverage": coverage,
        "bounds": bounds,
        "self_intersections_checked": intersections,
        "curves_checked": curves,
        "surfaces": counts["surfaces"], "vertices": counts["vertices"], "faces": counts["faces"],
        "issues": issues, "pairs_checked": pair_count, "failed_pairs": failures, "contacts": contacts,
        "undeclared_overlaps": implicit_hits, "accepted_overlaps": accepted,
        **({"reports": rows} if details else {}),
        **({"contact_groups": _contact_groups(contacts, surfaces, group_by)} if group_by is not None else {}),
    }


def gap(source, target):
    """Vertex-to-surface samples and BVH triangle pairs. All distances in world units."""
    from .contacts import intersection_point

    with evaluated(source, curves=True) as (_, a, ta), evaluated(target, curves=True) as (_, b, tb):
        other = tree(b, tb)
        distance = np.array([other.find_nearest(p)[3] for p in a])
        i = int(np.argmin(distance))
        pairs = tree(a, ta).overlap(other)
        return {
            "source": source,
            "target": target,
            "samples": len(distance),
            "closest_vertex": i,
            "closest_point": a[i].tolist(),
            "min_median_max": np.quantile(distance, [0, 0.5, 1]).tolist(),
            "overlap_pairs": len(pairs),
            "overlap_examples": pairs[:6],
            "overlap_points": [intersection_point(a[ta[i]], b[tb[j]]) for i, j in pairs[:6]],
        }


def section(name, at, axis="Z", *, loops=False):
    """Measure axis-aligned or oblique cuts on evaluated geometry in world space."""
    from .sections import sections

    with evaluated(name) as (_, xyz, tris):
        return {"name": name, **sections(xyz, tris, at, axis, loops)}
