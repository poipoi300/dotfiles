# SPDX-License-Identifier: GPL-2.0-or-later
"""Read the current dependency graph once and measure geometry in world space."""

from collections import Counter
from contextlib import contextmanager

import bpy
import numpy as np


TYPES = {"MESH", "CURVE", "FONT", "SURFACE", "CURVES"}


def selection(objects):
    scene = bpy.context.scene
    if objects is None:
        return [obj for obj in scene.objects if obj.type in TYPES]
    if not isinstance(objects, (tuple, list)) or not objects or not all(isinstance(n, str) for n in objects):
        raise ValueError("Supply a nonempty list of object names")
    if len(set(objects)) != len(objects):
        raise ValueError("Repeated object in measurement")
    result = []
    for name in objects:
        obj = scene.objects.get(name)
        if obj is None or obj.type not in TYPES:
            raise ValueError(f"Expected a mesh, curve, strand, surface or text object: {name}")
        result.append(obj)
    return result


@contextmanager
def geometry(obj, graph):
    """Yield evaluated geometry, local points and world points. Never retain a temporary mesh."""
    ev = obj.evaluated_get(graph)
    strands = obj.type == "CURVES"
    temporary = not strands and obj.type != "MESH"
    data = ev.to_mesh() if temporary else ev.data
    try:
        if strands:
            attr = data.attributes.get("position")
            points = attr.data if attr is not None else ()
        else:
            points = data.vertices if data is not None else ()
        local = np.empty((len(points), 3), dtype="f")
        if len(points):
            points.foreach_get("vector" if strands else "co", local.ravel())
        world = np.asarray(ev.matrix_world, dtype=float)
        xyz = local @ world[:3, :3].T + world[:3, 3]
        if not np.isfinite(xyz).all():
            raise ValueError(f"Non-finite evaluated coordinates on {obj.name}")
        yield data, local, xyz, world
    finally:
        if temporary:
            ev.to_mesh_clear()


def strand_radii(data):
    # Read the point attribute, never the object location or a renderer's default strand width.
    radii = np.zeros(len(data.points), dtype="f")
    attr = data.attributes.get("radius")
    if attr is not None:
        if attr.domain != "POINT" or attr.data_type != "FLOAT":
            raise ValueError("Expected per-point strand radii")
        attr.data.foreach_get("value", radii)
        if not np.isfinite(radii).all() or radii.min() < 0:
            raise ValueError("Invalid strand radii")
    return radii[:, None]


def dimensions(obj, data, local, xyz, matrix, strand_radius):
    linear = matrix[:3, :3]
    lo, hi = xyz.min(0), xyz.max(0)
    lower, upper = local.min(0), local.max(0)
    if strand_radius and obj.type == "CURVES":
        radii = strand_radii(data)
        # The support of a transformed sphere along axis i is r times row norm i.
        padding = radii * np.linalg.norm(linear, axis=1)
        lo, hi = (xyz - padding).min(0), (xyz + padding).max(0)
        lower, upper = (local - radii).min(0), (local + radii).max(0)
    return {
        "name": obj.name,
        "type": obj.type,
        "dimensions": ((upper - lower) * np.linalg.norm(linear, axis=0)).tolist(),
        "world_bounds": [lo.tolist(), hi.tolist()],
    }


def aggregate(rows, counts, missing, strand_radius):
    result = {
        "measured": len(rows),
        "types": dict(Counter(r["type"] for r in rows)),
        "strands": counts["strands"],
        "strand_points": counts["points"],
        "strand_bounds": "control_point_spheres" if strand_radius else "control_points",
        "empty": missing,
    }
    if not rows:
        return result | {"minimum": None, "maximum": None, "size": None}
    bounds = np.array([r["world_bounds"] for r in rows])
    lo, hi = bounds[:, 0].min(0), bounds[:, 1].max(0)
    return result | {
        "minimum": lo.tolist(),
        "maximum": hi.tolist(),
        "size": (hi - lo).tolist(),
        "minimum_objects": [rows[i]["name"] for i in bounds[:, 0].argmin(0)],
        "maximum_objects": [rows[i]["name"] for i in bounds[:, 1].argmax(0)],
    }


def check_size(report, limits):
    """Use caller-supplied scale constraints. No asset-specific thresholds."""
    from .surface import number

    if not isinstance(limits, dict) or not limits or limits.keys() - set("XYZ"):
        raise ValueError("Supply size_limits by X, Y or Z")
    violations = []
    for axis, interval in limits.items():
        if not isinstance(interval, (list, tuple)) or len(interval) != 2:
            raise ValueError("Each dimension needs [minimum, maximum]")
        lo, hi = (number(n, "size", zero=True) for n in interval)
        if lo > hi:
            raise ValueError("Size limits are reversed")
        i = "XYZ".index(axis)
        value = report["size"][i] if report["size"] is not None else None
        if value is None or not lo <= value <= hi:
            violations.append({"axis": axis, "size": value, "limits": [lo, hi]})
    report.update(size_violations=violations, ok=not violations and not report["empty"])


def bounds(objects=None, *, strand_radius=False, details=False, size_limits=None):
    """Measure evaluated mesh vertices, tessellated curves and transformed hair points."""
    return scan(objects, strand_radius, details, size_limits=size_limits)


def scan(objects, strand_radius, details, visit=None, *, size_limits=None):
    if type(strand_radius) is not bool or type(details) is not bool:
        raise ValueError("strand_radius and details must be booleans")
    graph = bpy.context.evaluated_depsgraph_get()
    rows, missing, counts = [], [], Counter()
    for obj in selection(objects):
        with geometry(obj, graph) as (data, local, xyz, matrix):
            if not len(xyz):
                missing.append(obj.name)
                continue
            rows.append(dimensions(obj, data, local, xyz, matrix, strand_radius))
            if obj.type == "CURVES":
                counts.update(strands=len(data.curves), points=len(xyz))
            if visit is not None:
                visit(obj, data, xyz)
    result = aggregate(rows, counts, missing, strand_radius)
    if size_limits is not None:
        check_size(result, size_limits)
    if details:
        result["objects"] = rows
    return result
