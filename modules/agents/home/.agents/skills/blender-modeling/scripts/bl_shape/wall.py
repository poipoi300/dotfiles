# SPDX-License-Identifier: GPL-2.0-or-later
"""Check the actual evaluated wall while keeping the live modifier and source intact."""

import bpy
import numpy as np

from .audit import evaluated, tree
from .layers import report
from .surface import validate_mesh


def _distances(name, count):
    with evaluated(name) as (mesh, xyz, tri):
        validate_mesh(mesh)
        if len(xyz) != count * 2:
            raise ValueError("Expected two corresponding Solidify layers")
        outer = tri[np.all(tri < count, axis=1)]
        inner = tri[np.all(tri >= count, axis=1)]
        if len(np.unique(outer)) != count or len(np.unique(inner)) != count:
            raise ValueError("Solidify did not generate two complete walls")
        # Both directions matter at tightly curved regions. Pair samples by
        # source vertex, never by the changing tessellation of the quads.
        xyz -= xyz.mean(axis=0)
        distances = []
        for faces, queries in ((outer, xyz[count:]), (inner, xyz[:count])):
            index = tree(xyz, faces)
            distances.extend(index.find_nearest(q)[3] for q in queries)
        return np.array(distances)


def solidify(state, tolerance):
    obj = state.obj
    active = [m for m in obj.modifiers if m.show_viewport]
    if len(active) != 1 or active[0].type != "SOLIDIFY" or active[0].solidify_mode != "EXTRUDE":
        raise ValueError(
            "preserve_thickness needs one simple live Solidify. Use thickness rules for paired meshes."
        )
    if not active[0].thickness:
        raise ValueError("Expected a nonzero Solidify thickness")
    count = len(state.before)
    before = _distances(obj.name, count)
    probe = obj.copy()
    mesh = obj.data.copy()
    try:
        probe.data = mesh
        mesh.vertices.foreach_set("co", state.local.ravel())
        mesh.update()
        bpy.context.scene.collection.objects.link(probe)
        after = _distances(probe.name, count)
    finally:
        bpy.data.objects.remove(probe, do_unlink=True)
        bpy.data.meshes.remove(mesh)
    error = float(np.max(abs(after - before)))
    if min(before.min(), after.min()) <= 0 or error > tolerance:
        raise ValueError(f"Solidify wall changed by {error:g}. Tolerance is {tolerance:g}")
    return {"before": report(before), "after": report(after), "max_error": error}
