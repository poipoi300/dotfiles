# SPDX-License-Identifier: GPL-2.0-or-later
"""Feature-sensitive smoothing using the existing principal curvature estimator."""

import numpy as np

from .deform import Batch
from .draping import vertex_normals
from .geometry import integer
from .metrics import analyze, dot, norm
from .surface import number


def relax(name, limit, *, strength=0.5, iterations=3, bend=0.35, pins=(), group=None,
          thickness=(), strict=True, **edit):
    """Smooth in the normal direction with a hard world displacement budget."""
    limit = number(limit, "maximum displacement")
    bend = number(bend, "curvature falloff")
    if number(strength, "strength") > 1:
        raise ValueError("Use strength in (0, 1]")
    integer(iterations, 1, 100)
    batch = Batch([name], allow_keys=True)
    state = batch[name]
    p = state.before
    metric = analyze(p, [list(f.vertices) for f in state.obj.data.polygons])
    # Curvature times local edge scale is dimensionless. Keep this initial mask
    # fixed so that a feature cannot progressively lose protection over passes.
    curvature = np.abs(metric["curvature"]).max(axis=1)
    rate = np.zeros(len(p))
    movable = metric["valid"]
    turning = curvature[movable] * metric["edge_scale"][movable]
    rate[movable] = strength / (1 + (turning / bend) ** 2)
    rate *= state.group_weights(group)
    for i in pins:
        rate[integer(i, 0, len(p) - 1)] = 0
    state.fixed = rate == 0
    if state.fixed.all():
        raise ValueError("No movable interior samples. Check boundaries, pins and weights")
    edges = metric["edges"]
    src, dst = np.vstack([edges, edges[:, ::-1]]).T
    for _ in range(iterations):
        normal = vertex_normals(state.xyz, state.tris)
        delta = state.xyz[dst] - state.xyz[src]
        # Discourage diffusion across ridges, including edges adjacent to a fixed point.
        w = np.exp((np.minimum(dot(normal[src], normal[dst]), 1) - 1) / bend**2)
        total = np.bincount(src, w, minlength=len(p))
        sums = np.bincount(src, w * dot(delta, normal[src]), minlength=len(p))
        step = rate * sums / np.maximum(total, 1e-30)
        move = state.xyz - p + step[:, None] * normal
        state.xyz = p + move * (limit / np.maximum(limit, norm(move)))[:, None]
    state.stage()
    layers = batch.layers(thickness)
    distance = norm(state.xyz - p)
    if distance.max() > limit * 1.00001:
        raise ValueError("Layer correction or coordinate precision exceeds the displacement limit")
    return batch.commit(strict or bool(layers), **edit) | {
        "iterations": iterations, "affected": int(np.count_nonzero(distance)),
        "fixed": int(state.fixed.sum()), "thickness": layers,
    }
