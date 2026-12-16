# SPDX-License-Identifier: GPL-2.0-or-later
"""Boundary correspondence, edge splitting and consistent seam winding."""

from collections import defaultdict

import bmesh
from mathutils.kdtree import KDTree

from .surface import number, publish, workspace


def boundary_index(edges):
    verts = list(dict.fromkeys(v for e in edges for v in e.verts))
    kd = KDTree(len(verts))
    for i, v in enumerate(verts):
        kd.insert(v.co, i)
    kd.balance()
    return verts, kd


def split_seams(bm, owners, tolerance):
    boundary = [e for e in bm.edges if e.is_boundary]
    if not boundary:
        raise ValueError("No boundary edges to join")
    verts, kd = boundary_index(boundary)
    added = 0
    for edge in boundary:
        start, end = edge.verts
        owner = owners[start]
        delta = end.co - start.co
        length = delta.length
        if length <= 2 * tolerance:
            continue
        candidates = []
        for _, i, _ in kd.find_range((start.co + end.co) * 0.5, length / 2 + tolerance):
            other = verts[i]
            if owners[other] == owner:
                continue
            s = (other.co - start.co).dot(delta) / (length * length)
            if min(s, 1 - s) * length > tolerance and (start.co + s * delta - other.co).length <= tolerance:
                candidates.append(s)
        last = 0.0
        for s in sorted(candidates):
            if (s - last) * length <= tolerance:
                continue
            _, v = bmesh.utils.edge_split(edge, start, (s - last) / (1 - last))
            owners[v] = owner
            start = v
            edge = bm.edges.get((start, end))
            last = s
            added += 1
    return added


def stitch(bm, owners, tolerance):
    boundary = [e for e in bm.edges if e.is_boundary]
    verts, kd = boundary_index(boundary)
    cluster = {}
    members = defaultdict(list)
    # Only join a proposed pair when both ends of a boundary edge agree.
    # A point contact is never a seam. Neither is a pair of interior points.
    for v in verts:
        if v in cluster:
            continue
        group = [verts[i] for _, i, _ in kd.find_range(v.co, tolerance)]
        if len({owners[p] for p in group}) != len(group) or any(p in cluster for p in group):
            raise ValueError("Ambiguous seam correspondence. Reduce tolerance.")
        for p in group:
            cluster[p] = v
            members[v].append(p)
    by_edge = defaultdict(list)
    for e in boundary:
        loop = e.link_loops[0]
        a, b = cluster[loop.vert], cluster[loop.link_loop_next.vert]
        by_edge[frozenset((a, b))].append((owners[loop.vert], a, b))
    seams = set()
    graph = defaultdict(list)
    matched = 0
    for records in by_edge.values():
        if len(records) == 1:
            continue
        if len(records) != 2:
            raise ValueError("Three or more faces would share a boundary edge")
        (i, a, b), (j, c, _) = records
        if i == j:
            raise ValueError("Ambiguous boundary within one source")
        graph[i].append((j, a == c))
        graph[j].append((i, a == c))
        seams.update((a, b))
        matched += 1
    flips = {0: False}
    stack = [0]
    while stack:
        owner = stack.pop()
        for adjacent, reverse in graph[owner]:
            value = flips[owner] ^ reverse
            if adjacent not in flips:
                flips[adjacent] = value
                stack.append(adjacent)
            elif flips[adjacent] != value:
                raise ValueError("Incompatible seam orientation")
    if not matched or len(flips) != len(set(owners.values())):
        raise ValueError("Not all input surfaces share a connected seam within tolerance")
    reverse = [f for f in bm.faces if flips[owners[f.verts[0]]]]
    if reverse:
        bmesh.ops.reverse_faces(bm, faces=reverse)
    target = {}
    displacement = 0.0
    deform = bm.verts.layers.deform.active
    for key in seams:
        group = members[key]
        pos = sum((v.co for v in group), key.co * 0) / len(group)
        displacement = max(displacement, max((v.co - pos).length for v in group))
        if deform:
            weights = defaultdict(float)
            for vertex in group:
                for index, w in vertex[deform].items():
                    weights[index] += w / len(group)
            key[deform].clear()
            for index, w in weights.items():
                key[deform][index] = w
        key.co = pos
        target.update((v, key) for v in group if v != key)
    bmesh.ops.weld_verts(bm, targetmap=target)
    if sum(e.is_boundary for e in bm.edges) != len(boundary) - 2 * matched:
        raise ValueError("Unexpected edge loss while joining seams")
    return {
        "seam_edges": matched,
        "merged_vertices": len(target),
        "max_shift": displacement,
        "flipped_sources": sum(flips.values()),
    }


def weld(objects, name="Welded", tolerance=1.0e-5, closed=False, allow_existing_contacts=False):
    tolerance = number(tolerance, "weld tolerance")
    if len(objects) < 2:
        raise ValueError("Choose at least two independent surfaces")
    with workspace(objects, name) as (bm, owners, attributes):
        if type(allow_existing_contacts) is not bool or type(closed) is not bool:
            raise ValueError("Expected boolean weld options")
        added = split_seams(bm, owners, tolerance)
        # All boundary-adjacent faces are considered modified, including
        # those affected by an edge split or by welding onto another owner.
        interior = {v: i for v, i in owners.items() if not v.is_boundary} if allow_existing_contacts else {}
        stats = stitch(bm, owners, tolerance)
        unchanged = None
        if allow_existing_contacts:
            unchanged = [min(interior.get(v, -1) for v in face.verts) for face in bm.faces]
        return (
            publish(bm, name, attributes, closed=closed, unchanged=unchanged) | stats | {"split_edges": added}
        )
