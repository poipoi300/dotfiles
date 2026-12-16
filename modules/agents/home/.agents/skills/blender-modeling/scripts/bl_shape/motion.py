# SPDX-License-Identifier: GPL-2.0-or-later
"""Rigid motion sampled against evaluated stationary geometry. No pose or frame changes."""

import bpy
import numpy as np
from mathutils import Matrix

from .audit import triangles
from .contacts import Surface, check
from .geometry import integer, points
from .inspection import scan, selection, TYPES
from .optics import unit
from .surface import number


def _parts(pivot, moving, obstacles, axis):
    pivot_obj = None
    if isinstance(pivot, str):
        pivot_obj = bpy.context.scene.objects[pivot]
        matrix = pivot_obj.evaluated_get(bpy.context.evaluated_depsgraph_get()).matrix_world
        origin = np.asarray(matrix.translation)
        axis = np.asarray(matrix.to_3x3()) @ axis
    else:
        origin = points([pivot])[0] if pivot is not None else np.zeros(3)
    if moving is None:
        if pivot_obj is None:
            raise ValueError("Specify moving objects or a named pivot and its descendants")
        moving = [o.name for o in (pivot_obj, *pivot_obj.children_recursive)
                  if o.type in TYPES and o.name in bpy.context.scene.objects]
    movers = {o.name for o in selection(moving)}
    fixed = {o.name for o in selection(obstacles)}
    if obstacles is None:
        fixed -= movers
    if not fixed or movers & fixed:
        raise ValueError("Moving and stationary objects must be nonempty and disjoint")
    return origin, unit(axis), movers, fixed


def sweep(*, axis, angles=None, distances=None, pivot=None, moving=None, obstacles=None,
          minimum=0., max_reports=32):
    """Test rigid rotations in degrees or offsets in scene units relative to the current pose."""
    number(minimum, "minimum clearance", zero=True)
    integer(max_reports, 1, 4096)
    if (angles is None) == (distances is None) or (angles is not None and pivot is None):
        raise ValueError("Supply angles and a pivot, or translation distances")
    samples = angles if angles is not None else distances
    if (not isinstance(samples, (list, tuple)) or not 1 <= len(samples) <= 4096
            or not all(type(v) in (int, float) and np.isfinite(v) for v in samples)):
        raise ValueError("Use 1..4096 finite motion samples")
    origin, axis, movers, fixed = _parts(pivot, moving, obstacles, unit(axis))
    geometry = {}

    def capture(obj, mesh, xyz):
        if obj.type == "CURVES" or not len(mesh.loop_triangles):
            raise ValueError(f"Motion checks require tessellated faces on {obj.name}")
        geometry[obj.name] = Surface(xyz, triangles(mesh))

    bounds = scan(sorted(movers | fixed), False, False, capture)
    if bounds["empty"]:
        raise ValueError(f"Empty motion geometry: {bounds['empty']}")
    names = sorted(fixed)
    lower, upper = np.array([geometry[n].limits for n in names]).transpose(1, 0, 2)
    rows, reports = [], []
    failed, tested = 0, 0
    for value in samples:
        if angles is not None:
            rotation = np.asarray(Matrix.Rotation(float(np.deg2rad(value % 360)), 3, axis))
        hits = 0
        for key in sorted(movers):
            part = geometry[key]
            if angles is not None:
                xyz = (part.xyz-origin) @ rotation.T + origin
            else:
                xyz = part.xyz + axis*value
            posed = Surface(xyz, part.tris)
            lo, hi = posed.limits
            candidates = np.all((hi + minimum >= lower) & (lo - minimum <= upper), axis=1)
            for j in np.flatnonzero(candidates):
                target = names[j]
                row = check((key, target), posed, geometry[target], "clear", minimum)
                tested += 1
                if not row["ok"]:
                    hits += 1
                    if len(reports) < max_reports:
                        reports.append({"sample": len(rows), "value": value, **row})
        rows.append({"value": value, "failed_pairs": hits})
        failed += hits
    return dict(ok=not failed, motion="rotation_degrees" if angles is not None else "translation",
                axis=axis.tolist(), origin=origin.tolist(), moving=len(movers), stationary=len(fixed),
                samples=rows, pairs_checked=len(movers)*len(fixed)*len(rows), candidates=tested,
                failures=failed, contacts=reports, truncated=failed > len(reports))
