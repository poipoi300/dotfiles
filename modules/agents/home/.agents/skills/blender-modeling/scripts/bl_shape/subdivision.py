# SPDX-License-Identifier: GPL-2.0-or-later
"""Inspect unmodified subdivision cages and fill selected caps on independent copies."""

import numpy as np

from .geometry import CAP_THRESHOLD, integer, quad_caps


def face_sizes(mesh):
    starts = np.empty(len(mesh.polygons) + 1, "i")
    starts[-1] = len(mesh.loops)
    if len(mesh.polygons):
        mesh.polygons.foreach_get("loop_start", starts[:-1])
    return np.diff(starts)


def preflight(objects=None, *, threshold=CAP_THRESHOLD, quad_budget=2_000_000):
    """Estimate subdivision cost without requesting a dependency graph or evaluating modifiers."""
    from .inspection import selection

    integer(threshold, 5, 65536)
    integer(quad_budget, 1, 2**63 - 1)
    inspected, risks = 0, []
    for obj in selection(objects):
        if obj.type != "MESH":
            continue
        modifiers = []
        for mod in obj.modifiers:
            if mod.type != "SUBSURF" or mod.subdivision_type != "CATMULL_CLARK":
                continue
            levels = max(mod.levels if mod.show_viewport else 0, mod.render_levels if mod.show_render else 0)
            if levels:
                modifiers.append((mod, levels))
        if not modifiers and objects is None:
            continue
        inspected += 1
        mesh = obj.data
        degrees = face_sizes(mesh)
        indices = np.empty(2 * len(mesh.edges), "i")
        if len(indices):
            mesh.edges.foreach_get("vertices", indices)
        valence = np.bincount(indices)
        large = np.flatnonzero(degrees >= threshold)
        poles = np.flatnonzero(valence >= threshold)
        excessive = any(len(mesh.loops) * 4 ** (level - 1) > quad_budget for _, level in modifiers)
        if not len(large) and not len(poles) and not excessive:
            continue
        advice = []
        if len(large):
            advice.append("Try shape recap on convex even caps before subdivision.")
        if len(poles):
            advice.append("Redistribute edges around high-valence vertices before subdivision.")
        if excessive:
            advice.append("Check viewport and render subdivision levels against the quad budget.")
        risks.append({
            "name": obj.name,
            "max_sides": int(degrees.max(initial=0)),
            "large_faces": len(large),
            "face_examples": large[:12].tolist(),
            "max_valence": int(valence.max(initial=0)),
            "high_valence_vertices": len(poles),
            "vertex_examples": poles[:12].tolist(),
            "modifiers": [
                {"name": mod.name, "limit_surface": mod.use_limit_surface, "levels": levels,
                 "estimated_quads": len(mesh.loops) * 4 ** (levels - 1)}
                for mod, levels in modifiers
            ],
            "over_budget": excessive, "advice": " ".join(advice),
        })
    return {"inspected": inspected, "threshold": threshold, "quad_budget": quad_budget, "risks": risks}


def _fill(bm, face):
    """Check the projected polygon and interpolate Blender custom data before removing it."""
    boundary = list(face.verts)
    if len(boundary) % 2 or len(boundary) < 6:
        raise ValueError("A cap needs an even number of sides, at least six")
    ring = np.asarray([v.co for v in boundary], dtype=float)
    edge = np.roll(ring, -1, axis=0) - ring
    normal = np.asarray(face.normal, dtype=float)
    radius = ring - ring.mean(0)
    span = np.ptp(ring, axis=0).max()
    if not span or np.max(np.abs(radius @ normal)) > 0.01 * span:
        raise ValueError("Cap must be approximately planar")
    # Positive local turns alone also admit star polygons. Require one full revolution.
    turns = np.cross(edge, np.roll(edge, -1, axis=0)) @ normal
    planar = edge - np.outer(edge @ normal, normal)
    angles = np.arctan2(turns, np.sum(planar * np.roll(planar, -1, axis=0), axis=1))
    if np.any(turns <= 0) or not np.isclose(angles.sum(), 2 * np.pi):
        raise ValueError("Cap must be a simple, strictly convex polygon")
    xyz, quads = quad_caps(ring, [list(range(len(ring)))])
    vertices = boundary.copy()
    for point in xyz[len(ring):]:
        vertex = bm.verts.new(point)
        vertex.copy_from_face_interp(face)
        vertices.append(vertex)
    for ids in quads:
        patch = bm.faces.new([vertices[i] for i in ids], face)
        for loop in patch.loops:
            loop.copy_from_face_interp(face, False, False)
    bm.faces.remove(face)
    return len(quads)


def recap(source, name=None, *, threshold=CAP_THRESHOLD, faces=None, replace=False):
    """Build on a new base mesh, swapping it into the scene only after validation."""
    import bmesh
    import bpy

    from .bindings import _BINDING
    from .measurements import _TAPES
    from .surface import check_name, validate_mesh

    if type(replace) is not bool or (replace and name is not None):
        raise ValueError("Supply a new name or use replace=true")
    if not replace:
        check_name(name)
    integer(threshold, 5, 65536)
    obj = bpy.context.scene.objects[source]
    if bpy.context.mode != "OBJECT" or obj.type != "MESH":
        raise ValueError("Use an Object Mode mesh")
    mesh = obj.data
    if mesh.shape_keys or mesh.has_custom_normals or _BINDING in obj or _TAPES in obj or any(
            mod.type == "MULTIRES" for mod in obj.modifiers):
        raise ValueError("Recap before adding shape keys, custom normals, tapes, bindings or multiresolution")
    if replace:
        if not obj.is_editable or mesh.users != 1 or not mesh.is_editable:
            raise ValueError("Replacement needs an editable single-user mesh")
        if any(_BINDING in child and child[_BINDING].get("source") == obj for child in bpy.data.objects):
            raise ValueError("Cannot replace a driver with bound followers. Make a named copy instead")
    if faces is None:
        faces = np.flatnonzero(face_sizes(mesh) >= threshold).tolist()
    if not isinstance(faces, (list, tuple)) or not faces or len(set(faces)) != len(faces):
        raise ValueError("Select one or more distinct cap polygons")
    for index in faces:
        integer(index, 0, len(mesh.polygons) - 1)
    bm = bmesh.new()
    output = result = None
    try:
        bm.from_mesh(mesh)
        bm.normal_update()
        bm.faces.ensure_lookup_table()
        selected = [bm.faces[i] for i in faces]
        quads = sum(_fill(bm, face) for face in selected)
        bm.normal_update()
        output = mesh.copy()
        bm.to_mesh(output)
        validate_mesh(output)
        report = {"name": source if replace else name, "source": source, "replaced": len(faces),
                  "cap_quads": quads, "vertices": len(output.vertices), "faces": len(output.polygons)}
        if replace:
            obj.data = output
            return report
        output.name = name
        result = obj.copy()
        result.data = output
        result.name = name
        bpy.context.scene.collection.objects.link(result)
        return report
    except Exception:
        if result is not None:
            bpy.data.objects.remove(result, do_unlink=True)
        if output is not None:
            bpy.data.meshes.remove(output)
        raise
    finally:
        bm.free()
