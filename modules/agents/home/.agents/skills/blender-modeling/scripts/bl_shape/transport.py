# SPDX-License-Identifier: GPL-2.0-or-later
"""Reversible writes for topology-preserving edits. All inputs are in world space."""

from contextlib import contextmanager
from dataclasses import dataclass

import bpy
import numpy as np


@dataclass
class Write:
    setter: object
    before: object
    after: object


def publish(writes):
    applied = []
    try:
        for item in writes:
            applied.append(item)
            item.setter(item.after)
    except Exception as error:
        for item in reversed(applied):
            try:
                item.setter(item.before)
            except Exception as failure:
                error.add_note(f"Could not restore a staged write: {failure}")
        raise


def different_rows(a, b):
    """Both operands are contiguous float32 triples from Blender."""
    return np.flatnonzero((a[:, 0] != b[:, 0]) | (a[:, 1] != b[:, 1]) | (a[:, 2] != b[:, 2]))


def key_write(key, old, new, changed):
    """Keep sparse undo buffers for the many localized keys on a production mesh."""
    if len(changed) * 2 >= len(old):
        return Write(lambda a: key.points.foreach_set("co", a.ravel()), old, new)

    size = old.shape

    def update(values):
        coords = np.empty(size, dtype="f")
        key.points.foreach_get("co", coords.ravel())
        coords[changed] = values
        key.points.foreach_set("co", coords.ravel())

    return Write(update, old[changed], new[changed])


def gradients(state):
    """Fit local differentials to one-rings, with a unit normal completing a planar frame."""
    tri = state.tris
    a, b = tri.ravel(), tri[:, [1, 2, 0]].ravel()
    n = len(state.xyz)

    def frame(x):
        edges = x[b] - x[a]
        sides = edges.reshape(-1, 3, 3)
        normals = np.zeros((n, 3))
        np.add.at(normals, a, np.repeat(np.cross(sides[:, 0], sides[:, 1]), 3, axis=0))
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-30)
        return np.vstack([edges, edges, normals])

    x, y = frame(state.before), frame(state.xyz)
    owners = np.r_[a, b, np.arange(n)]
    weights = 1 / np.maximum(np.sum(x * x, axis=1), 1e-30)

    def covariance(u):
        result = np.zeros((n, 3, 3))
        np.add.at(result, owners, weights[:, None, None] * u[:, :, None] * x[:, None, :])
        return result

    # Underdetermined directions keep their original displacement.
    return np.eye(3) + covariance(y - x) @ np.linalg.pinv(covariance(x), rcond=1e-10)


def mesh_writes(state, original, field):
    """Transport key endpoints and split normals without replacing Blender data-blocks."""
    mesh = state.obj.data
    moved = not np.array_equal(state.local, original)
    if not moved and (mesh.shape_keys is None or field is None):
        return [], 0, 0
    linear, inverse = state.matrix[:3, :3], state.inverse[:3, :3]
    writes = []
    jac = None
    keys = list(mesh.shape_keys.key_blocks) if mesh.shape_keys else []
    if keys:
        if not mesh.shape_keys.is_editable:
            raise ValueError(f"Read-only shape keys on {state.obj.name}")
        if field is None:
            jac = gradients(state)
        else:
            base = field(state.before)
        for key in keys:
            if len(key.points) != len(state.before):
                raise ValueError("Key and mesh topology disagree")
            old = np.empty_like(state.local)
            key.points.foreach_get("co", old.ravel())
            # A key usually differs from the rest mesh at very few vertices. Reuse the
            # quantized base elsewhere. Relative keys still store absolute endpoints.
            ids = different_rows(old, original)
            new = state.local.copy()
            if len(ids):
                pos = old[ids] @ linear.T + state.matrix[:3, 3]
                if field is None:
                    delta = state.xyz[ids] - pos + np.einsum("nij,nj->ni", jac[ids], pos - state.before[ids])
                else:
                    delta = field(pos) - pos + (state.xyz[ids] - base[ids])
                new[ids] = old[ids] + delta @ inverse.T
                if not np.isfinite(new[ids]).all():
                    raise ValueError(f"Non-finite shape key {key.name}")
            changed = different_rows(old, new)
            if len(changed):
                writes.append(key_write(key, old, new, changed))

    normals = 0
    before_normals = after_normals = None
    if moved and mesh.has_custom_normals:
        if jac is None:
            jac = field.jacobian(state.before) if field is not None else gradients(state)
        local = inverse @ jac @ linear
        indices = np.empty(len(mesh.loops), "i")
        mesh.loops.foreach_get("vertex_index", indices)
        old = np.empty((len(indices), 3), "f")
        mesh.corner_normals.foreach_get("vector", old.ravel())
        new = np.einsum("ni,nij->nj", old, np.linalg.inv(local)[indices])
        length = np.linalg.norm(new, axis=1, keepdims=True)
        if np.any(length < 1e-12) or not np.isfinite(length).all():
            raise ValueError("Undefined transformed normal")
        normals = len(old)
        before_normals, after_normals = old, new / length

    def update(values):
        # Blender encodes custom normals relative to the current geometry. Restore
        # coordinates first on rollback as well as on the forward write.
        coords, directions = values
        mesh.vertices.foreach_set("co", coords.ravel())
        mesh.update()
        if directions is not None:
            mesh.normals_split_custom_set(directions.tolist())
            mesh.update()

    if moved:
        writes.insert(0, Write(update, (original, before_normals), (state.local, after_normals)))
    return writes, len(keys), normals


@contextmanager
def edit_bones(obj):
    """Only armature rest edits require a mode switch. Keep selection and context intact."""
    view = bpy.context.view_layer
    previous = view.objects.active
    selected = list(bpy.context.selected_objects)
    try:
        for other in selected:
            other.select_set(False)
        view.objects.active = obj
        obj.select_set(True)
        if "FINISHED" not in bpy.ops.object.mode_set(mode="EDIT"):
            raise ValueError("Cannot edit armature")
        yield obj.data.edit_bones
    finally:
        if obj.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        obj.select_set(False)
        for other in selected:
            other.select_set(True)
        view.objects.active = previous


def rest_write(name, field):
    """Fit neutral rest joints and transport roll using a transformed transverse vector."""
    obj = bpy.context.view_layer.objects[name]
    if obj.type != "ARMATURE" or obj.data.users != 1 or not obj.data.is_editable or not obj.visible_get():
        raise ValueError("Expected a visible, editable single-user armature")
    if obj.data.use_mirror_x:
        raise ValueError("Disable mirrored bone editing before transporting rest joints")
    bones = list(obj.data.bones)
    if not bones:
        raise ValueError("Armature is empty")
    world = np.array(obj.matrix_world)
    inv = np.linalg.inv(world[:3, :3])
    local = np.array([[b.head_local, b.tail_local] for b in bones], dtype=float)
    p = local.reshape(-1, 3) @ world[:3, :3].T + world[:3, 3]
    q = (field(p) - world[:3, 3]) @ inv.T
    # Check the same single-precision endpoints the rig will actually store.
    q = q.reshape(-1, 2, 3).astype("f")
    z = np.array([b.matrix_local.col[2][:3] for b in bones])
    axes = np.einsum("nij,nj->ni", inv @ field.jacobian(p[::2]) @ world[:3, :3], z)
    span = q[:, 1] - q[:, 0]
    if (
        not np.isfinite(q).all()
        or not np.isfinite(axes).all()
        or np.any(np.linalg.norm(span, axis=1) < 1e-5)
        or np.any(np.linalg.norm(np.cross(span, axes), axis=1) < 1e-10)
    ):
        raise ValueError("Rest edit would collapse a bone or its roll axis")
    old = {}
    targets = {b.name: (v, axis) for b, v, axis in zip(bones, q, axes)}

    def update(values):
        if values is old and not old:
            return
        with edit_bones(obj) as edits:
            if values is not old:
                # Capture edit coordinates before touching a connected parent or child.
                # Reconstructing the tail from length and orientation loses precision.
                old.update({b.name: (b.head.copy(), b.tail.copy(), b.roll) for b in edits})
            for bone in edits:
                if values is old:
                    bone.head, bone.tail, bone.roll = old[bone.name]
                else:
                    ends, axis = values[bone.name]
                    bone.head, bone.tail = ends.tolist()
                    bone.align_roll(axis.tolist())
        if values is not old:
            for bone in obj.data.bones:
                expected, _ = values[bone.name]
                actual = np.array([bone.head_local, bone.tail_local])
                if not np.allclose(actual, expected, atol=1e-6, rtol=1e-6):
                    raise ValueError(f"Rest joint placement failed on {bone.name}")

    return Write(update, old, targets)
