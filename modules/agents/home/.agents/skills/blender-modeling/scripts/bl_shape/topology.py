# SPDX-License-Identifier: GPL-2.0-or-later
"""Non-uniform refinement and surface-following contour loops."""

import heapq
import math
from itertools import pairwise

import bmesh
import bpy
import numpy as np
from mathutils import Vector
from mathutils.kdtree import KDTree

from .audit import area_limit
from .geometry import integer, points
from .surface import number, publish, workspace


def refinement_edges(bm, error, max_length, quads):
    bm.normal_update()
    marked = set()
    maximum = 0.0
    for edge in bm.edges:
        a, b = edge.verts
        length = edge.calc_length()
        # A circular chord L with endpoint normal angle t has sagitta L*tan(t/4)/2.
        # Include dihedrals to retain creases with split or flat shading.
        turn = max(a.normal.angle(b.normal, 0.0), edge.calc_face_angle(0.0))
        estimate = 0.5 * length * math.tan(turn * 0.25)
        maximum = max(maximum, estimate)
        if (error is not None and estimate > error) or (max_length is not None and length > max_length):
            marked.add(edge)
    if quads:
        # Propagate split points along opposite edges so regular quad strips
        # remain quads and no neighbour is left with a T junction.
        pending = list(marked)
        while pending:
            for loop in pending.pop().link_loops:
                if len(loop.face.verts) == 4:
                    opposite = loop.link_loop_next.link_loop_next.edge
                    if opposite not in marked:
                        marked.add(opposite)
                        pending.append(opposite)
    return marked, maximum


def adapt(
    source, name="Refined", *, error=None, max_length=None, passes=3, quads=True, smooth=0.0, budget=500000
):
    """Refine only edges exceeding a curvature or edge-length target."""
    if error is None and max_length is None:
        raise ValueError("Specify an error or max_length in scene units")
    if error is not None:
        number(error, "chord error")
    if max_length is not None:
        number(max_length, "maximum length")
    integer(passes, 1, 10)
    integer(budget, 4, 5_000_000)
    if type(quads) is not bool or not 0 <= smooth <= 1:
        raise ValueError("Use a boolean quads and smooth in [0,1]")
    with workspace([source], name) as (bm, _, attributes):
        original = len(bm.verts)
        if original > budget:
            raise ValueError("Input exceeds the vertex budget")
        splits = []
        marked, first = refinement_edges(bm, error, max_length, quads)
        peak = first
        for _ in range(passes):
            if not marked:
                break
            # One midpoint per edge and at most one center per incident regular face.
            affected = {f for e in marked for f in e.link_faces if all(side in marked for side in f.edges)}
            if len(bm.verts) + len(marked) + len(affected) > budget:
                raise ValueError("Refinement would exceed the vertex budget")
            splits.append(len(marked))
            bmesh.ops.subdivide_edges(
                bm,
                edges=sorted(marked, key=lambda edge: edge.index),
                cuts=1,
                use_grid_fill=True,
                use_single_edge=True,
                smooth=smooth,
            )
            if len(bm.verts) > budget:
                raise ValueError("Refinement exceeded the vertex budget")
            bm.edges.index_update()
            marked, peak = refinement_edges(bm, error, max_length, quads)
        return publish(bm, name, attributes) | {
            "original_vertices": original,
            "splits": splits,
            "estimated_error_before": first,
            "estimated_error_after": peak,
            "remaining_edges": len(marked),
            "converged": not marked,
        }


def feature_sources(bm, seeds, vertices, crease, group_index):
    bm.verts.index_update()
    bm.verts.ensure_lookup_table()
    if sum(x is not None for x in (seeds, vertices, crease, group_index)) > 1:
        raise ValueError("Choose world-space seeds, vertex indices, a group or a crease angle")
    if group_index is not None:
        deform = bm.verts.layers.deform.active
        return {v for v in bm.verts if deform and v[deform].get(group_index, 0.0) > 0.0}
    if vertices is not None:
        return {bm.verts[integer(i, 0, len(bm.verts) - 1)] for i in vertices}
    if seeds is not None:
        kd = KDTree(len(bm.verts))
        for v in bm.verts:
            kd.insert(v.co, v.index)
        kd.balance()
        return {bm.verts[kd.find(Vector(p))[1]] for p in points(seeds)}
    if crease is not None:
        if not 0 < number(crease, "crease angle") < 180:
            raise ValueError("Expected a crease angle below 180")
        return {v for e in bm.edges if e.calc_face_angle(0.0) >= math.radians(crease) for v in e.verts}
    # Pick the strongest integrated normal variation, independent of mesh scale.
    score = lambda v: sum(e.calc_face_angle(0.0) ** 2 for e in v.link_edges) / max(1, len(v.link_edges))
    peak = max(bm.verts, key=score)
    if score(peak) < 1.0e-10:
        raise ValueError("No curved feature. Supply seeds on a flat surface.")
    return {peak}


def _rings(edges):
    """Return simple cycles, excluding open or branched edge components."""
    remaining = set(edges)
    while remaining:
        start = remaining.pop()
        ring = {start}
        queue = [start]
        while queue:
            for v in queue.pop().verts:
                for edge in v.link_edges:
                    if edge in remaining:
                        remaining.remove(edge)
                        queue.append(edge)
                        ring.add(edge)
        if all(sum(e in ring for e in v.link_edges) == 2 for edge in ring for v in edge.verts):
            yield ring


def ridge_sources(region):
    """Walk nested quad strips and find the strongest closed bend.

    A region may include both the feature and the transition back into
    a rectangular cage. An offset should then start at the feature.
    """
    faces = {f for v in region for f in v.link_faces if all(p in region for p in f.verts)}
    boundary = {e for f in faces for e in f.edges if sum(q in faces for q in e.link_faces) == 1}
    outer = max(_rings(boundary), key=lambda ring: sum(e.calc_length() for e in ring), default=None)
    if outer is None:
        raise ValueError("A ridge needs a region with a simple boundary")
    best = None
    score = 0.0
    visited = set()
    previous = None
    ring = outer
    depth = 0
    while ring:
        # Aggregate normal turn by length. A single tiny, sharp edge
        # should not outrank a persistent bend along a long contour.
        length = sum(e.calc_length() for e in ring)
        turn = sum(e.calc_face_angle(0.0) * e.calc_length() for e in ring) / max(length, 1.0e-20)
        if turn > score:
            best = (ring, depth, previous)
            score = turn
        following = set()
        band = set()
        for edge in ring:
            inward = [face for face in edge.link_faces if face in faces and face not in visited]
            if len(inward) != 1 or len(inward[0].verts) != 4:
                break
            face = inward[0]
            band.add(face)
            loop = next(link for link in edge.link_loops if link.face == face)
            following.add(loop.link_loop_next.link_loop_next.edge)
        if len(band) != len(ring) or len(following) != len(ring):
            break
        visited.update(band)
        previous = ring
        ring = next(_rings(following), None)
        if not ring or len(ring) != len(following):
            break
        depth += 1
    if best is None or score < 1.0e-6:
        raise ValueError("No curved ridge found in the group")
    ring, depth, previous = best
    rim = {v for e in ring for v in e.verts}
    # Fill the side away from the outer band, including any cap beyond
    # the labelled region, so propagation produces only outward offsets.
    if depth == 0:
        interior = {v for e in ring for f in e.link_faces if f in faces for v in f.verts if v not in rim}
        outside = {v for e in ring for f in e.link_faces if f not in faces for v in f.verts if v not in rim}
    else:
        outside = {v for e in previous for v in e.verts}
        adjacent = {e.other_vert(v) for v in rim for e in v.link_edges}
        interior = adjacent - rim - outside
    if not interior:
        raise ValueError("Ridge needs distinct interior and exterior sides")
    queue = list(interior)
    interior.update(rim)
    while queue:
        v = queue.pop()
        if v in outside:
            raise ValueError("A ridge must separate the mesh into two sides")
        for e in v.link_edges:
            other = e.other_vert(v)
            if other not in interior:
                interior.add(other)
                queue.append(other)
    return interior, {"edges": len(ring), "depth": depth, "mean_turn_degrees": math.degrees(score)}


def distances(bm, sources, limit):
    """Multi-source graph geodesics along the mesh, including virtual quad diagonals."""
    if not sources:
        raise ValueError("No vertices qualify for feature tracing")
    d = {v: (0.0 if v in sources else math.inf) for v in bm.verts}
    queue = [(0.0, v.index) for v in sources]
    heapq.heapify(queue)
    while queue:
        value, key = heapq.heappop(queue)
        v = bm.verts[key]
        if value > d[v]:
            continue
        if value > limit:
            continue
        near = [e.other_vert(v) for e in v.link_edges]
        near.extend(l.link_loop_next.link_loop_next.vert for l in v.link_loops if len(l.face.verts) == 4)
        for other in near:
            proposal = value + (other.co - v.co).length
            if proposal < d[other]:
                d[other] = proposal
                heapq.heappush(queue, (proposal, other.index))
    return d


def isoline(bm, d, level, closed, eps):
    """Split crossed edges once, then connect the new edge points across each face."""
    # Reuse hits near existing vertices. Cutting both edges just beside
    # a corner would create a sub-resolution sliver triangle.

    def side(v):
        s = d[v] - level
        return 0 if abs(s) <= eps else (1 if s > 0 else -1)

    # Only triangulate cells with ambiguous crossings or concave n-gons.
    cells = []
    for face in bm.faces:
        values = [side(v) for v in face.verts]
        if (
            -1 in values
            and 1 in values
            and (len(values) > 4 or sum(x * y == -1 for x, y in zip(values, values[1:] + values[:1])) > 2)
        ):
            cells.append(face)
    if cells:
        bmesh.ops.triangulate(bm, faces=cells)
    faces = set()
    for edge in list(bm.edges):
        a, b = edge.verts
        if side(a) * side(b) != -1:
            continue
        faces.update(edge.link_faces)
        t = (level - d[a]) / (d[b] - d[a])
        _, v = bmesh.utils.edge_split(edge, a, float(t))
        d[v] = level
    # Also cut faces whose two opposite vertices fall exactly on the level.
    faces.update(f for f in bm.faces if any(side(v) == 0 for v in f.verts))
    bm.faces.index_update()
    for face in sorted(faces, key=lambda cell: cell.index):
        hits = [v for v in face.verts if side(v) == 0]
        if len(hits) == 2 and not bm.edges.get(tuple(hits)):
            bmesh.utils.face_split(face, *hits)
        elif len(hits) > 2 and any(side(v) < 0 for v in face.verts) and any(side(v) > 0 for v in face.verts):
            raise ValueError("Ambiguous contour at a saddle. Adjust the distance.")
    edges = [e for e in bm.edges if all(side(v) == 0 for v in e.verts)]
    if not edges:
        raise ValueError("Contour lies outside the chosen surface")
    neighbours = {}
    for edge in edges:
        a, b = edge.verts
        neighbours.setdefault(a, set()).add(b)
        neighbours.setdefault(b, set()).add(a)
    if any(len(row) > 2 or (closed and len(row) != 2) for row in neighbours.values()):
        raise ValueError("Contour branches or reaches an open edge. Adjust the distance or feature.")
    left = set(neighbours)
    components = 0
    while left:
        components += 1
        queue = [left.pop()]
        while queue:
            for v in neighbours[queue.pop()]:
                if v in left:
                    left.remove(v)
                    queue.append(v)
    return set(neighbours), {
        "distance": level,
        "max_snap": max(abs(d[v] - level) for v in neighbours),
        "edges": len(edges),
        "components": components,
        "length": sum(e.calc_length() for e in edges),
        "closed": all(len(row) == 2 for row in neighbours.values()),
    }


def flow(
    source,
    offsets,
    name="Flow",
    *,
    seeds=None,
    vertices=None,
    crease=None,
    group=None,
    ridge=False,
    closed=True,
):
    """Trace loops around one or more surface features, leaving the input unchanged."""
    if not offsets or len(offsets) > 64 or type(closed) is not bool:
        raise ValueError("Supply 1..64 increasing loop offsets and a boolean closed")
    levels = [number(s, "contour distance") for s in offsets]
    if any(b <= a for a, b in pairwise(levels)):
        raise ValueError("Loop distances must increase")
    with workspace([source], name) as (bm, _, attributes):
        group_index = attributes.groups.index(group) if group is not None else None
        anchors = feature_sources(bm, seeds, vertices, crease, group_index)
        if type(ridge) is not bool or (ridge and group is None):
            raise ValueError("Use a vertex group for ridge detection")
        if ridge:
            anchors, result_ridge = ridge_sources(anchors)
        d = distances(bm, anchors, levels[-1])
        spans = np.ptp(np.array([v.co for v in bm.verts]), axis=0)
        snap = math.sqrt(8.0 * area_limit(spans))
        # Keep neighbouring contour bands disjoint, even on small models.
        gaps = np.diff([0.0, *levels, math.inf])
        curves = [
            isoline(bm, d, s, closed, min(snap, s * 0.001, 0.1 * gaps[i], 0.1 * gaps[i + 1]))
            for i, s in enumerate(levels)
        ]
        bm.verts.index_update()
        result = publish(bm, name, attributes)
        obj = bpy.data.objects[name]
        try:
            for i, (ring, stats) in enumerate(curves):
                group = obj.vertex_groups.new(name=f"Contour.{i + 1:03d}")
                group.add([v.index for v in ring], 1.0, "REPLACE")
                stats["group"] = group.name
        except Exception:
            mesh = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
            raise
        if ridge:
            result["ridge"] = result_ridge
        return result | {"seed_count": len(anchors), "loops": [stats for _, stats in curves]}
