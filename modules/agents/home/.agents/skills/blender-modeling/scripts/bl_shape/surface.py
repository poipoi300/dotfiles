# SPDX-License-Identifier: GPL-2.0-or-later
"""World-space, copy-on-write topology operations. Inputs remain available for comparison."""

from contextlib import contextmanager
from dataclasses import dataclass, field

import bmesh
import bpy
import numpy as np

from .audit import area_limit, tree


def number(x, label, *, zero=False):
    if type(x) not in (int, float) or not np.isfinite(x) or x < 0 or (not x and not zero):
        raise ValueError(f"Expected a {'non-negative' if zero else 'positive'} finite {label}")
    return float(x)


def check_name(name):
    if not isinstance(name, str) or not name.strip() or name in bpy.data.objects or len(name.encode()) > 63:
        raise ValueError("Expected an unused output name of 1..63 UTF-8 bytes")


@dataclass
class Attributes:
    materials: list = field(default_factory=list)
    groups: list = field(default_factory=list)


@contextmanager
def workspace(objects, name):
    """Combine evaluated geometry in a temporary BMesh, preserving material slots and named UV layers."""
    check_name(name)
    if bpy.context.mode != "OBJECT":
        raise ValueError("Use Object Mode for topology operations")
    if not isinstance(objects, list) or not objects or len(set(objects)) != len(objects):
        raise ValueError("Expected distinct source objects")
    deps = bpy.context.evaluated_depsgraph_get()
    bm = bmesh.new()
    attributes = Attributes()
    materials = attributes.materials
    owners = {}
    try:
        for owner, key in enumerate(objects):
            ob = bpy.context.scene.objects[key]
            if ob.type != "MESH":
                raise ValueError(f"{key} must be a mesh")
            ev = ob.evaluated_get(deps)
            mesh = ev.to_mesh(preserve_all_data_layers=True, depsgraph=deps)
            try:
                if not len(mesh.polygons):
                    raise ValueError(f"Empty surface on {key}")
                world = ev.matrix_world
                if world.to_3x3().determinant() == 0:
                    raise ValueError(f"Singular transform on {key}")
                mesh.transform(world)
                if world.to_3x3().determinant() < 0:
                    mesh.flip_normals()
                mesh.update()
                base = len(bm.verts)
                first = len(bm.faces)
                # Append named UV layers before importing subsequent meshes.
                if owner:
                    for uv in mesh.uv_layers:
                        if uv.name not in bm.loops.layers.uv:
                            bm.loops.layers.uv.new(uv.name)
                if len(ev.vertex_groups):
                    bm.verts.layers.deform.verify()
                bm.from_mesh(mesh)
                bm.verts.ensure_lookup_table()
                bm.faces.ensure_lookup_table()
                owners.update((bm.verts[i], owner) for i in range(base, len(bm.verts)))
                # Deform weights use object-local indices. Map by name before
                # combining meshes, including sources with different group order.
                deform = bm.verts.layers.deform.active
                remap = {}
                for group in ev.vertex_groups:
                    if group.name not in attributes.groups:
                        attributes.groups.append(group.name)
                    remap[group.index] = attributes.groups.index(group.name)
                if deform:
                    for i in range(base, len(bm.verts)):
                        weights = bm.verts[i][deform]
                        old = list(weights.items())
                        weights.clear()
                        for index, value in old:
                            if index in remap:
                                weights[remap[index]] = value
                slots = []
                for slot in list(ev.material_slots) or [None]:
                    mat = slot.material if slot is not None else None
                    if mat not in materials:
                        materials.append(mat)
                    slots.append(materials.index(mat))
                for i in range(first, len(bm.faces)):
                    face = bm.faces[i]
                    face.material_index = slots[min(face.material_index, len(slots) - 1)]
            finally:
                ev.to_mesh_clear()
        bm.normal_update()
        if any(len(e.link_faces) > 2 or e.is_wire for e in bm.edges):
            raise ValueError("Source has overfull or wire edges")
        yield bm, owners, attributes
    finally:
        bm.free()


def unchanged_triangles(before, original, xyz, triangles):
    """Allow pre-existing overlaps only when both triangles survived the edit verbatim."""
    if triangles.shape != original.shape:
        return np.zeros(len(triangles), dtype=bool)
    same = np.all(triangles == original, axis=1)
    return same & np.all(np.all(before == xyz, axis=1)[triangles], axis=1)


def validate_mesh(mesh, *, unchanged=None, report=None, baseline=None):
    """Validate coordinates, triangles and collisions before linking a result."""
    mesh.update()
    if mesh.validate(clean_customdata=False):
        raise ValueError("Invalid generated mesh")
    co = np.empty(3 * len(mesh.vertices), "f")
    mesh.vertices.foreach_get("co", co)
    xyz = co.reshape(-1, 3).astype(float)
    if not len(xyz) or not np.isfinite(xyz).all():
        raise ValueError("Invalid generated coordinates")
    tri = np.empty(3 * len(mesh.loop_triangles), "i")
    mesh.loop_triangles.foreach_get("vertices", tri)
    tri = tri.reshape(-1, 3)
    if not len(tri):
        raise ValueError("No generated faces")
    a, b, c = xyz[tri].transpose(1, 0, 2)
    cross = np.linalg.norm(np.cross(b - a, c - a), axis=1)
    if np.any(0.5 * cross <= area_limit(np.ptp(xyz, axis=0))):
        raise ValueError("Degenerate triangles in result")
    index = tree(xyz, tri)
    existing = 0
    if baseline is not None:
        constant = unchanged_triangles(*baseline, xyz, tri)
    if unchanged is not None:
        # Only interior faces that did not participate in a seam can be
        # exempted. Cross-object collisions are always errors.
        polygons = np.empty(len(tri), "i")
        mesh.loop_triangles.foreach_get("polygon_index", polygons)
        sources = np.asarray(unchanged)[polygons]
    for i, j in index.overlap(index):
        if i < j and not set(tri[i]).intersection(tri[j]):
            if baseline is not None and constant[i] and constant[j]:
                existing += 1
                continue
            if unchanged is not None and sources[i] >= 0 and sources[i] == sources[j]:
                existing += 1
                continue
            raise ValueError(f"Result intersects at triangles {i} and {j}")
    if report is not None:
        report["existing_contacts"] = existing
    return xyz, tri


def publish(bm, name, attributes, *, verify=None, closed=False, unchanged=None):
    """No object or mesh is retained on failure."""
    bm.normal_update()
    boundary = 0
    for e in bm.edges:
        if e.is_boundary:
            boundary += 1
        elif not e.is_manifold or not e.is_contiguous:
            raise ValueError("Non-manifold or inconsistent edge in result")
    if closed and boundary:
        raise ValueError(f"Expected a closed surface, found {boundary} open edges")
    if any(not v.is_manifold for v in bm.verts):
        raise ValueError("Disconnected face fans or loose vertices")
    mesh = bpy.data.meshes.new(name)
    obj = None
    try:
        bm.to_mesh(mesh)
        materials = attributes.materials
        if materials != [None]:
            for mat in materials:
                mesh.materials.append(mat)
        # Blender validates deform weights against the object's group table.
        obj = bpy.data.objects.new(name, mesh)
        for group in attributes.groups:
            obj.vertex_groups.new(name=group)
        metadata = {}
        xyz, tris = validate_mesh(mesh, unchanged=unchanged, report=metadata)
        if verify:
            metadata.update(verify(xyz, tris))
        bpy.context.scene.collection.objects.link(obj)
        return dict(
            name=obj.name, vertices=len(xyz), faces=len(mesh.polygons), boundary_edges=boundary, **metadata
        )
    except Exception:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.meshes.remove(mesh)
        raise
