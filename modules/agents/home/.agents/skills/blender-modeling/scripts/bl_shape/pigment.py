# SPDX-License-Identifier: GPL-2.0-or-later
"""Surface marks stored on the original mesh, independent of cameras and images."""

from heapq import heappop, heappush

import bpy
import numpy as np

from .audit import tree
from .deform import snapshot
from .geometry import points as coordinates
from .metrics import norm
from .surface import number


def distances(state, centers, radius, max_distance):
    """Multi-source shortest paths along base edges, seeded inside the nearest triangles."""
    mesh = state.obj.data
    if not len(state.tris):
        raise ValueError("Surface marks need a mesh with faces")
    lookup = tree(state.xyz, state.tris)
    distance = np.full(len(state.xyz), np.inf)
    queue = []
    for center in centers:
        point, _, triangle, error = lookup.find_nearest(center)
        if point is None or (max_distance is not None and error > max_distance):
            raise ValueError("Mark centre outside the projection limit")
        ids = state.tris[triangle]
        lengths = norm(state.xyz[ids] - np.asarray(point))
        if lengths.min() >= radius:
            raise ValueError("No vertex inside a mark. Increase the radius or refine the surface")
        for i, d in zip(ids, lengths):
            if d < min(radius, distance[i]):
                distance[i] = d
                heappush(queue, (d, i))
    # Compact adjacency, excluding loose edges that could connect unrelated surfaces.
    edges = np.empty((len(mesh.edges), 2), "i")
    mesh.edges.foreach_get("vertices", edges.ravel())
    corners = np.empty(len(mesh.loops), "i")
    mesh.loops.foreach_get("edge_index", corners)
    edges = edges[np.bincount(corners, minlength=len(edges)) > 0]
    start, end = np.vstack((edges, edges[:, ::-1])).T
    order = start.argsort()
    offsets = np.r_[0, np.bincount(start, minlength=len(distance)).cumsum()]
    to = end[order]
    lengths = norm(state.xyz[to] - state.xyz[start[order]])
    while queue:
        d, i = heappop(queue)
        if d > distance[i]:
            continue
        for k in range(offsets[i], offsets[i + 1]):
            j = to[k]
            cost = d + lengths[k]
            if cost < min(radius, distance[j]):
                distance[j] = cost
                heappush(queue, (cost, j))
    return distance


def paint(name, attribute, points, radius, color, *, background=(0, 0, 0, 1), opacity=1.0,
          hardness=0.0, max_distance=None, preview=False):
    """Blend linear RGBA values into a vertex colour layer without adding overlapping surfaces."""
    if bpy.context.mode != "OBJECT" or type(preview) is not bool:
        raise ValueError("Use Object Mode and a boolean preview switch")
    if not isinstance(attribute, str) or not attribute.strip() or len(attribute.encode()) > 63:
        raise ValueError("Expected an attribute name of 1..63 bytes")
    radius = number(radius, "mark radius")
    if number(opacity, "opacity") > 1 or number(hardness, "hardness", zero=True) > 1:
        raise ValueError("Use opacity and hardness at most 1")
    if max_distance is not None:
        max_distance = number(max_distance, "projection limit", zero=True)
    colors = coordinates([color, background], columns=4)
    if colors.min() < 0 or colors.max() > 1:
        raise ValueError("Use linear RGBA components in [0, 1]")
    centers = coordinates(points)
    bpy.context.view_layer.update()
    state = snapshot(name, allow_keys=True)
    mesh = state.obj.data
    layer = mesh.attributes.get(attribute)
    if layer and (layer.domain != "POINT" or layer.data_type != "FLOAT_COLOR"):
        raise ValueError("Use a POINT FLOAT_COLOR layer or an unused attribute name")
    d = distances(state, centers, radius, max_distance)
    mask = d < radius
    t = np.clip((1 - d[mask] / radius) / max(1 - hardness, 1e-12), 0, 1)
    blend = (opacity * t * t * (3 - 2 * t))[:, None]
    if not preview:
        values = np.empty((len(d), 4), "f")
        created = layer is None
        if created:
            values[:] = colors[1]
        else:
            layer.data.foreach_get("color", values.ravel())
        values[mask] += blend * (colors[0] - values[mask])
        if created:
            layer = mesh.color_attributes.new(name=attribute, type="FLOAT_COLOR", domain="POINT")
        try:
            layer.data.foreach_set("color", values.ravel())
        except Exception:
            if created:
                mesh.color_attributes.remove(layer)
            raise
        mesh.update()
    return {"name": name, "attribute": attribute, "marks": len(centers),
            "affected": int(mask.sum()), "preview": preview}
