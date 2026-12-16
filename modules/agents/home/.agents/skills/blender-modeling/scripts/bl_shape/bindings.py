# SPDX-License-Identifier: GPL-2.0-or-later
"""Persistent surface correspondence for measurements, attachments and detail levels."""

from array import array
from dataclasses import dataclass
from hashlib import sha256

import bpy
import numpy as np

from .audit import tree
from .deform import Batch, snapshot
from .surface import check_name, number
from .transport import Write

_BINDING = "_bl_shape_binding_v1"


def topology(mesh):
    """Ignore coordinates and changing triangulation diagonals. Include polygon boundaries."""
    if isinstance(mesh, bpy.types.Curve):
        layout = [
            (s.type, len(s.points), s.use_cyclic_u, s.order_u if s.type == "NURBS" else 0)
            for s in mesh.splines
        ]
        return sha256(repr(layout).encode("ascii")).hexdigest()
    counts = (len(mesh.vertices), len(mesh.loops), len(mesh.polygons))
    digest = sha256(np.asarray(counts, dtype="<i8"))
    for seq, attr in ((mesh.loops, "vertex_index"), (mesh.polygons, "loop_total")):
        data = np.empty(len(seq), dtype=np.int32)
        seq.foreach_get(attr, data)
        digest.update(data.astype("<i4", copy=False))
    return digest.hexdigest()


def packed(values, code="d"):
    result = array(code)
    result.frombytes(np.ascontiguousarray(values, dtype=np.int32 if code == "i" else np.float64).tobytes())
    return result


def frames(points):
    a, b, c = points.transpose(1, 0, 2)
    u = b - a
    n = np.cross(u, c - a)
    for vector in (u, n):
        length = np.linalg.norm(vector, axis=1, keepdims=True)
        if np.any(length <= 1.0e-20):
            raise ValueError("Degenerate anchor triangle")
        vector /= length
    return np.stack((u, np.cross(n, u), n), axis=1)


@dataclass
class Anchors:
    indices: np.ndarray
    weights: np.ndarray

    @classmethod
    def project(cls, state, points, *, direction=None):
        """Freeze nearest or first ray-hit triangles and their barycentric weights at bind time."""
        index = tree(state.xyz, state.tris)
        hits = ([index.find_nearest(p) for p in points] if direction is None else
                [index.ray_cast(p, direction) for p in points])
        return cls.from_hits(state, hits)

    @classmethod
    def from_hits(cls, state, hits):
        if any(hit[0] is None for hit in hits):
            raise ValueError("Cannot project to the source mesh")
        tris = state.tris[[hit[2] for hit in hits]]
        a, b, c = state.xyz[tris].transpose(1, 0, 2)
        v = np.array([hit[0] for hit in hits]) - a
        u, w = b - a, c - a
        n = np.cross(u, w)
        area = np.sum(n * n, axis=1)
        if np.any(area <= 1e-40):
            raise ValueError("Cannot project onto a collapsed triangle")
        s = np.sum(n * np.cross(v, w), axis=1) / area
        t = np.sum(n * np.cross(u, v), axis=1) / area
        weights = np.clip(np.column_stack((1 - s - t, s, t)), 0, 1)
        return cls(tris.copy(), weights / weights.sum(axis=1, keepdims=True))

    def evaluate(self, values):
        if self.indices.min() < 0 or self.indices.max() >= len(values):
            raise ValueError("Invalid surface correspondence")
        return np.einsum("ni,ni...->n...", self.weights, values[self.indices])

    def record(self):
        return {"indices": packed(self.indices, "i"), "weights": packed(self.weights)}

    @classmethod
    def read(cls, record):
        indices = np.asarray(record["indices"], dtype=int).reshape(-1, 3)
        weights = np.asarray(record["weights"], dtype=float).reshape(-1, 3)
        if (
            indices.shape != weights.shape
            or not np.isfinite(weights).all()
            or not np.allclose(weights.sum(1), 1)
        ):
            raise ValueError("Corrupt surface binding")
        return cls(indices, weights)


class CurveState:
    """Stage 3D control points in spline order, preserving rational weights and tilt."""

    def __init__(self, obj):
        data = obj.data
        if data.users != 1 or not data.is_editable or data.shape_keys:
            raise ValueError(f"{obj.name} requires an editable single-user curve without shape keys")
        if data.dimensions != "3D" or not data.splines or any(
            s.type not in ("POLY", "NURBS") or not s.points for s in data.splines
        ):
            raise ValueError("A curve follower requires nonempty 3D POLY or NURBS splines")
        self.obj = obj
        self.matrix = np.asarray(obj.matrix_world, dtype=float)
        self.inverse = np.linalg.inv(self.matrix[:3, :3])
        self.original = []
        for spline in data.splines:
            values = np.empty((len(spline.points), 4), dtype="f")
            spline.points.foreach_get("co", values.ravel())
            self.original.append(values)
        self.before = np.vstack(self.original)[:, :3] @ self.matrix[:3, :3].T + self.matrix[:3, 3]
        self.xyz = self.before.copy()

    def writes(self):
        delta = (self.xyz - self.before) @ self.inverse.T
        self.staged = []
        start = 0
        for spline, old in zip(self.obj.data.splines, self.original):
            new = old.copy()
            new[:, :3] += delta[start : start + len(old)]
            if not np.isfinite(new).all():
                raise ValueError(f"Non-finite coordinates for {self.obj.name}")
            self.xyz[start : start + len(old)] = new[:, :3] @ self.matrix[:3, :3].T + self.matrix[:3, 3]
            start += len(old)

            def update(values, spline=spline):
                spline.points.foreach_set("co", values.ravel())
                self.obj.data.update_tag()

            self.staged.append(new)
            yield Write(update, old, new)


def follower(name):
    obj = bpy.context.scene.objects[name]
    return CurveState(obj) if obj.type == "CURVE" else snapshot(name, allow_keys=True)


def store_binding(obj, source, anchors, offsets):
    obj[_BINDING] = {
        "source": source,
        "driver_topology": topology(source.data),
        "topology": topology(obj.data),
        "offsets": packed(offsets),
        **anchors.record(),
    }


def conform(source, template, name, *, direction=None, offset=0.0, relief=0.0,
            max_distance=None, minimum=None, preview=False):
    """Project a copy of a mesh detail onto a base mesh and retain its local relief and binding."""
    from .contacts import Surface, check
    from .draping import vertex_normals
    from .geometry import points
    from .metrics import normalized
    from .surface import validate_mesh

    check_name(name)
    if source == template or bpy.context.mode != "OBJECT" or type(preview) is not bool:
        raise ValueError("Use distinct meshes in Object Mode and a boolean preview")
    if type(offset) not in (float, int) or not np.isfinite(offset):
        raise ValueError("Use a finite signed offset")
    number(relief, "relief factor", zero=True)
    if direction is not None:
        direction = points([direction])[0]
        direction /= number(float(np.linalg.norm(direction)), "direction length")
    elif relief:
        raise ValueError("Relief requires a projection direction")
    bpy.context.view_layer.update()
    driver, detail = snapshot(source, False), snapshot(template, False)
    if not len(detail.tris) or detail.obj.data.shape_keys:
        raise ValueError("Use a mesh template with faces and no shape keys")
    anchors = Anchors.project(driver, detail.xyz, direction=direction)
    foot = anchors.evaluate(driver.xyz)
    distance = float(np.linalg.norm(detail.xyz - foot, axis=1).max())
    if max_distance is not None and distance > number(max_distance, "maximum distance", zero=True):
        raise ValueError("Projection distance exceeds maximum")
    # Smooth interpolation keeps relief continuous across diagonal triangle edges.
    normals = normalized(anchors.evaluate(vertex_normals(driver.xyz, driver.tris)))
    if np.any(~normals.any(axis=1)):
        raise ValueError("Ambiguous support normal")
    height = np.full(len(foot), float(offset))
    if relief:
        if np.any(normals @ direction >= 0):
            raise ValueError("Relief must project onto the front of the support")
        depth = detail.xyz @ direction
        height += relief * (depth.max() - depth)
    xyz = foot + normals * height[:, None]
    mesh = detail.obj.data.copy()
    obj = None
    try:
        mesh.vertices.foreach_set("co", np.ascontiguousarray(xyz, dtype="f").ravel())
        if np.linalg.det(detail.matrix[:3, :3]) < 0:
            mesh.flip_normals()
        obj = bpy.data.objects.new(name, mesh)
        for group in detail.obj.vertex_groups:
            obj.vertex_groups.new(name=group.name)
        coords, tris = validate_mesh(mesh)
        if minimum is not None or offset > 0:
            clearance = 0.0 if minimum is None else number(minimum, "minimum clearance", zero=True)
            contact = check((source, name), Surface(driver.xyz, driver.tris), Surface(coords, tris),
                            "clear", clearance)
            if not contact["ok"]:
                raise ValueError(f"Projection violates clearance at triangles {contact['triangles']}. "
                                 "Refine the template with adapt or increase offset")
        if not preview:
            offsets = np.einsum("nij,nj->ni", frames(driver.xyz[anchors.indices]), coords - foot)
            store_binding(obj, driver.obj, anchors, offsets)
            bpy.context.scene.collection.objects.link(obj)
        return {"name": name, "source": source, "bound": len(xyz), "preview": preview,
                "max_distance": distance, "height": [float(height.min()), float(height.max())]}
    finally:
        if obj is None or not obj.users_collection:
            if obj is not None:
                bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)


def bind(source, name, *, max_distance=None, replace=False, pins=()):
    """Bind mesh vertices or spline points to a mesh without moving either object."""
    if bpy.context.mode != "OBJECT":
        raise ValueError("Binding requires Object Mode")
    if source == name or type(replace) is not bool:
        raise ValueError("Bind two distinct objects and use a boolean replace switch")
    bpy.context.view_layer.update()
    target = follower(name)
    driver = snapshot(source, False)
    if _BINDING in target.obj and not replace:
        raise ValueError("Already bound. Set replace to rebind")
    cursor = driver.obj
    visited = {name}
    while cursor is not None:
        if cursor.name in visited:
            raise ValueError("Circular mesh binding")
        visited.add(cursor.name)
        cursor = cursor[_BINDING]["source"] if _BINDING in cursor else None
    anchors = Anchors.project(driver, target.xyz)
    seen = set()
    for i, j in pins:
        if (
            type(i) is not int
            or type(j) is not int
            or i in seen
            or not 0 <= i < len(target.xyz)
            or not 0 <= j < len(driver.xyz)
        ):
            raise ValueError("Expected distinct follower indices mapped to valid source vertices")
        seen.add(i)
        # An exact seam correspondence needs neither a tangent nor a normal offset.
        anchors.indices[i, 0] = j
        anchors.weights[i] = [1, 0, 0]
    diff = target.xyz - anchors.evaluate(driver.xyz)
    distance = np.linalg.norm(diff, axis=1).max()
    if max_distance is not None and distance > number(max_distance, "maximum binding distance", zero=True):
        raise ValueError(f"Binding distance {distance:g} exceeds the limit")
    diff[list(seen)] = 0
    offsets = np.zeros_like(diff)
    use = np.any(diff != 0, axis=1)
    offsets[use] = np.einsum("nij,nj->ni", frames(driver.xyz[anchors.indices[use]]), diff[use])
    store_binding(target.obj, driver.obj, anchors, offsets)
    return {
        "name": name,
        "source": source,
        "bound": len(diff),
        "pins": len(seen),
        "max_distance": float(distance),
    }


def dependents(drivers):
    """Find the complete, ordered set of live scene bindings downstream of edited meshes."""
    from collections import defaultdict, deque

    children = defaultdict(list)
    for obj in bpy.context.scene.objects:
        if _BINDING in obj and (source := obj[_BINDING].get("source")):
            children[source.name].append(obj.name)
    queue = deque(drivers)
    found = []
    seen = set(drivers)
    while queue:
        for name in children[queue.popleft()]:
            if name in seen:
                raise ValueError(f"Direct edit conflicts with a binding or cycle at {name}")
            seen.add(name)
            found.append(name)
            queue.append(name)
    return found


def propagate(batch, followers):
    """Evaluate the requested dependency graph on staged coordinates, independent of input order."""
    pending = set(followers)
    paths = {}
    if pending.intersection(batch):
        raise ValueError("Cannot drive a mesh both directly and through a binding")
    while pending:
        for name in followers:
            if name not in pending:
                continue
            obj = bpy.context.scene.objects[name]
            if _BINDING not in obj or not (src := obj[_BINDING].get("source")):
                raise ValueError(f"No live surface binding on {name}")
            if src.name in pending:
                continue
            row = obj[_BINDING]
            state = follower(name)
            source = batch.reference(src.name)
            if topology(src.data) != row["driver_topology"] or topology(obj.data) != row["topology"]:
                raise ValueError(f"Topology changed. Rebind {name}")
            anchors = Anchors.read(row)
            offsets = np.asarray(row["offsets"], dtype=float).reshape(state.xyz.shape)
            state.xyz = anchors.evaluate(source.xyz)
            use = np.any(offsets != 0, axis=1)
            basis = frames(source.xyz[anchors.indices[use]])
            state.xyz[use] += np.einsum("ni,nij->nj", offsets[use], basis)
            if isinstance(state, CurveState):
                paths[name] = state
            else:
                state.stage()
                batch[name] = state
            pending.remove(name)
            break
        else:
            raise ValueError("Circular surface dependency")
    return paths


def transfer(followers, *, strict=True, **edit):
    if not isinstance(followers, (tuple, list)) or not followers:
        raise ValueError("Expected one or more bound objects")
    return Batch([], allow_empty=True).commit(strict, followers=followers, **edit)


def boundary(mesh):
    counts = np.zeros(len(mesh.edges), dtype=np.int32)
    indices = np.empty(len(mesh.loops), dtype=np.int32)
    mesh.loops.foreach_get("edge_index", indices)
    np.add.at(counts, indices, 1)
    edges = np.empty((len(counts), 2), dtype=np.int32)
    mesh.edges.foreach_get("vertices", edges.ravel())
    return edges[counts == 1]


def lod(source, name, ratio, *, lock_boundary=True):
    """Reduce the base mesh with native quadric collapse. Lock original open seams exactly."""
    if bpy.context.mode != "OBJECT":
        raise ValueError("Reduction requires Object Mode")
    check_name(name)
    if number(ratio, "ratio") >= 1 or type(lock_boundary) is not bool:
        raise ValueError("Use 0 < ratio < 1 and a boolean lock_boundary")
    bpy.context.view_layer.update()
    state = snapshot(source, False)
    obj = state.obj
    edges = boundary(obj.data) if lock_boundary else np.empty((0, 2), int)
    locked = np.unique(edges)
    work = bpy.data.objects.new("Reduction", obj.data.copy())
    if work.name == name:
        work.name = "Temporary reduction"
    result = None
    try:
        bpy.context.scene.collection.objects.link(work)
        work.matrix_world = obj.matrix_world
        if work.data.shape_keys:
            work.shape_key_clear()
        mod = work.modifiers.new("Quadric collapse", "DECIMATE")
        mod.ratio = ratio
        mod.use_collapse_triangulate = True
        if len(locked):
            interior = np.ones(len(state.xyz), bool)
            interior[locked] = False
            group = work.vertex_groups.new(name="Unconstrained")
            group.add(np.flatnonzero(interior).tolist(), 1.0, "REPLACE")
            mod.vertex_group = group.name
            mod.vertex_group_factor = 1.0
        deps = bpy.context.evaluated_depsgraph_get()
        mesh = bpy.data.meshes.new_from_object(
            work.evaluated_get(deps), preserve_all_data_layers=True, depsgraph=deps
        )
        result = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(result)
        result.matrix_world = obj.matrix_world
        if len(locked):
            result.vertex_groups.remove(result.vertex_groups[group.name])
        bpy.context.view_layer.update()
        count = len(mesh.loop_triangles)
        if count >= len(state.tris):
            raise ValueError("No available collapses with these locks")
        pins = []
        if lock_boundary:
            lookup = {tuple(obj.data.vertices[i].co): int(i) for i in locked}
            if len(lookup) != len(locked):
                raise ValueError("Coincident boundary vertices require explicit seam correspondence")
            reduced = boundary(mesh)
            for i in np.unique(reduced):
                key = tuple(mesh.vertices[i].co)
                if key not in lookup:
                    raise ValueError("Reduction changed a protected boundary")
                pins.append([int(i), lookup.pop(key)])
            if lookup:
                raise ValueError("Reduction removed a protected boundary")
            correspondence = dict(pins)
            original_edges = {tuple(sorted(edge)) for edge in edges}
            mapped_edges = {tuple(sorted((correspondence[i], correspondence[j]))) for i, j in reduced}
            if mapped_edges != original_edges:
                raise ValueError("Reduction rewired a protected boundary")
        info = bind(source, name, pins=pins)
        return info | {
            "triangles": count,
            "original_triangles": len(state.tris),
            "achieved_ratio": count / len(state.tris),
        }
    except Exception:
        if result is not None:
            bpy.data.meshes.remove(result.data, do_unlink=True)
        raise
    finally:
        bpy.data.meshes.remove(work.data, do_unlink=True)
