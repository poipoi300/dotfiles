# SPDX-License-Identifier: GPL-2.0-or-later
"""Stage deformation in world coordinates, then commit the entire batch or none of it."""

from dataclasses import dataclass, field

import bpy
import numpy as np

from .audit import coordinates
from .geometry import LandmarkField
from .surface import validate_mesh
from .transport import mesh_writes, publish, rest_write


@dataclass
class MeshState:
    obj: bpy.types.Object
    before: np.ndarray
    xyz: np.ndarray
    matrix: np.ndarray
    inverse: np.ndarray
    tris: np.ndarray
    fixed: np.ndarray
    local: np.ndarray | None = field(default=None, init=False)

    def group_weights(self, group):
        if group is None:
            return np.ones(len(self.before))
        index = self.obj.vertex_groups[group].index
        return np.array([
            sum(g.weight for g in v.groups if g.group == index) for v in self.obj.data.vertices
        ], dtype=float)

    def stage(self):
        """Quantize like Blender before measuring the final wall or image error."""
        # Only transform displacement. An absolute world -> local round trip
        # can move untouched vertices at a rotated or translated panel rim.
        original = np.empty(self.before.shape, dtype="f")
        self.obj.data.vertices.foreach_get("co", original.ravel())
        delta = (self.xyz - self.before) @ self.inverse[:3, :3].T
        self.local = np.ascontiguousarray(original + delta, dtype="f")
        if not np.isfinite(self.local).all():
            raise ValueError(f"Non-finite coordinates for {self.obj.name}")
        self.xyz = self.local @ self.matrix[:3, :3].T + self.matrix[:3, 3]


def snapshot(name, editable=True, *, allow_keys=False):
    obj = bpy.context.scene.objects[name]
    if obj.type != "MESH":
        raise ValueError(f"{name} must be a mesh")
    mesh = obj.data
    if editable and (mesh.users > 1 or not mesh.is_editable):
        raise ValueError(f"{name} requires an editable single-user mesh")
    if editable and mesh.shape_keys and not allow_keys:
        raise ValueError(f"{name} requires a mesh without shape keys")
    matrix = np.array(obj.matrix_world, dtype=np.float64)
    inverse = np.linalg.inv(matrix)
    before = coordinates(mesh, matrix)
    tri = np.empty(3 * len(mesh.loop_triangles), dtype="i")
    mesh.loop_triangles.foreach_get("vertices", tri)
    tris = tri.reshape(-1, 3)
    if np.linalg.det(matrix[:3, :3]) < 0:
        tris = tris[:, ::-1].copy()
    return MeshState(
        obj=obj,
        before=before,
        xyz=before.copy(),
        matrix=matrix,
        inverse=inverse,
        tris=tris,
        fixed=np.zeros(len(before), bool),
    )


class Batch(dict):
    def __init__(self, objects, *, allow_keys=False, allow_empty=False):
        if bpy.context.mode != "OBJECT":
            raise ValueError("Fitting requires Object Mode")
        if (
            not isinstance(objects, list)
            or (not objects and not allow_empty)
            or len(set(objects)) != len(objects)
        ):
            raise ValueError("Expected distinct mesh names")
        bpy.context.view_layer.update()
        super().__init__((name, snapshot(name, allow_keys=allow_keys)) for name in objects)
        self.field = None
        self.readonly = {}
        self.layer_bases = set()

    def reference(self, name):
        if name in self:
            return self[name]
        if name not in self.readonly:
            self.readonly[name] = snapshot(name, False)
        return self.readonly[name]

    def apply(self, field):
        self.field = field
        minimum = field.check_centers()
        for state in self.values():
            minimum = min(minimum, field.min_determinant(state.before))
            state.xyz = field(state.before)
            state.stage()
        if not np.isfinite(minimum) or minimum <= 0.01:
            raise ValueError("Field folds or collapses at a sample. Increase radius or reduce displacement.")
        return float(minimum)

    def protect(self, centers, radius):
        for state in self.values():
            for center in centers:
                state.fixed |= np.linalg.norm(state.before - center, axis=1) < max(radius * 1.0e-7, 1.0e-10)

    def layers(self, rules):
        from .layers import constrain

        if not isinstance(rules, (list, tuple)) or not all(isinstance(r, dict) for r in rules):
            raise TypeError("thickness must be a list of layer constraints")
        # Order chains from inside to outside. A later projection must never
        # invalidate the base of an earlier one.
        pending = list(rules)
        self.layer_bases.update(rule["base"] for rule in rules if rule.get("base"))
        keys = [rule.get("shell") or rule.get("surface") for rule in pending]
        if len(keys) != len(set(keys)):
            raise ValueError("Only one rule per moving surface")
        reports = []
        while pending:
            i = next(
                (i for i, v in enumerate(pending) if v.get("base") not in keys or not v.get("base")), None
            )
            if i is None:
                raise ValueError("Circular thickness dependencies")
            keys.pop(i)
            reports.append(constrain(self, **pending.pop(i)))
        return reports

    def commit(
        self,
        strict,
        *,
        preview=False,
        allow_existing_contacts=False,
        check_pairs=(),
        followers=(),
        armatures=(),
    ):
        """Preflight every write before publishing topology-preserving edits as one unit."""
        if any(type(v) is not bool for v in (strict, preview, allow_existing_contacts)):
            raise ValueError("Validation and preview switches must be boolean")
        if isinstance(followers, str) and followers == "auto":
            from .bindings import dependents

            followers = dependents(self)
        for names in (armatures, followers):
            if not isinstance(names, (list, tuple)) or len(set(names)) != len(names):
                raise ValueError("Supply distinct object names")
        if armatures and self.field is None:
            raise ValueError("Armatures require a continuous deformation field")
        paths = {}
        if followers:
            from .bindings import propagate

            if self.layer_bases.intersection(followers):
                raise ValueError("A reference layer cannot follow an edit after its clearance was solved")
            paths = propagate(self, followers)
        if not isinstance(check_pairs, (list, tuple)):
            raise TypeError("check_pairs must be a list of mesh pairs")
        planned = []
        total, peak, existing, keys, normals = 0, 0.0, 0, 0, 0
        triangles = {}
        for name, state in self.items():
            mesh = state.obj.data
            if state.local is None:
                state.stage()
            original = np.empty_like(state.local)
            mesh.vertices.foreach_get("co", original.ravel())
            if strict or allow_existing_contacts or check_pairs:
                temp = mesh.copy()
                try:
                    temp.vertices.foreach_set("co", state.local.ravel())
                    reversed_axes = np.linalg.det(state.matrix[:3, :3]) < 0
                    source = state.tris[:, ::-1] if reversed_axes else state.tris
                    baseline = (original, source) if allow_existing_contacts else None
                    report = {}
                    _, tri = validate_mesh(temp, baseline=baseline, report=report)
                    triangles[name] = tri[:, ::-1] if reversed_axes else tri
                    existing += report["existing_contacts"]
                finally:
                    bpy.data.meshes.remove(temp)
            transform = None if name in followers else self.field
            writes, key_count, normal_count = mesh_writes(state, original, transform)
            planned.extend(writes)
            keys += key_count
            normals += normal_count
            peak = max(peak, float(np.linalg.norm(state.xyz - state.before, axis=1).max()))
            total += len(state.local)
        for state in paths.values():
            planned.extend(state.writes())
            peak = max(peak, float(np.linalg.norm(state.xyz - state.before, axis=1).max()))
            total += len(state.xyz)
        contacts = []
        if check_pairs:
            from .contacts import validate_pairs

            contacts, tolerated = validate_pairs(self, paths, triangles, check_pairs, allow_existing_contacts)
            existing += tolerated
        joints = 0
        for name in armatures:
            item = rest_write(name, self.field)
            joints += len(item.after)
            planned.append(item)
        if not preview:
            publish(planned)
        return {
            "objects": list(self) + list(paths),
            "vertices": total,
            "max_move": peak,
            "existing_contacts": existing,
            **({"contacts": contacts} if contacts else {}),
            "key_blocks": keys,
            "custom_normals": normals,
            "bones": joints,
            "preview": preview,
        }


def fit(
    objects,
    source,
    target,
    radius,
    pins=(),
    mirror=False,
    *,
    core_radius=0.0,
    thickness=(),
    strict=False,
    **edit,
):
    batch = Batch(objects, allow_keys=True)
    field = LandmarkField(source, target, radius, pins, mirror, core_radius=core_radius)
    minimum = batch.apply(field)
    if thickness:
        batch.protect(field.centers, radius)
    layers = batch.layers(thickness)
    return batch.commit(strict or bool(layers), **edit) | {
        "minimum_sampled_determinant": minimum,
        "landmark_error": float(abs(field(source) - target).max()),
        "thickness": layers,
    }


def thickness(objects, rules, **edit):
    batch = Batch(objects, allow_keys=True)
    layers = batch.layers(rules)
    if not layers:
        raise ValueError("No thickness constraints")
    return batch.commit(True, **edit) | {"thickness": layers}
