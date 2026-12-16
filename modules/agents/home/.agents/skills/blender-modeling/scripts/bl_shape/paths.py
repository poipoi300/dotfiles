# SPDX-License-Identifier: GPL-2.0-or-later
"""Sample a guide by arc length and retain editable paths bound to the base surface."""

import bpy
import numpy as np

from .bindings import Anchors, frames, store_binding
from .deform import snapshot
from .geometry import points as coordinates
from .surface import check_name, number


def samples(guide, spacing, closed, inset, dash):
    if closed:
        if inset:
            raise ValueError("A closed path cannot have trimmed ends")
        guide = np.vstack((guide, guide[0]))
    lengths = np.linalg.norm(np.diff(guide, axis=0), axis=1)
    if np.any(lengths <= 0):
        raise ValueError("Use distinct consecutive guide points and omit the repeated closing point")
    knots = np.r_[0.0, lengths.cumsum()]
    total = float(knots[-1])
    span = total - 2 * inset
    if span <= 0:
        raise ValueError("The two insets consume the path")
    if dash is None:
        count, start, length, period = 1, inset, span, span
    else:
        if not isinstance(dash, (list, tuple)) or len(dash) != 2:
            raise ValueError("Supply dash as [length,gap]")
        length, gap = (number(v, "dash length or gap") for v in dash)
        period = length + gap
        count = int(np.floor((span + (0 if closed else gap)) / period + 1e-10))
        if count < 1:
            raise ValueError("The guide cannot fit a complete dash")
        start = inset + (span - count * period + gap) / 2
    if span / spacing + len(guide) + 2 * count > 1_000_000:
        raise ValueError("Reduce path density to at most one million samples")
    for i in range(count):
        a = start + i * period
        b = a + length
        # Split at each guide corner. No chord cuts the corner even on sparse paths.
        epsilon = np.spacing(total) * 8
        inner = knots[knots.searchsorted(a + epsilon, side="right") : knots.searchsorted(b - epsilon)]
        cuts = np.r_[a, inner, b]
        steps = np.maximum(1, np.ceil(np.diff(cuts) / spacing)).astype(int)
        distances = np.concatenate([
            np.linspace(x, y, n, endpoint=False) for x, y, n in zip(cuts, cuts[1:], steps)
        ])
        if not (closed and dash is None):
            distances = np.r_[distances, b]
        yield np.column_stack([np.interp(distances, knots, axis) for axis in guide.T])


def trace(source, name, points, spacing, radius, *, offset=0.0, inset=0.0, closed=False,
          dash=None, max_distance=None):
    """Project a polyline onto a mesh and save a binding for every sampled control point."""
    check_name(name)
    if bpy.context.mode != "OBJECT" or type(closed) is not bool:
        raise ValueError("Use Object Mode and a boolean closed switch")
    if type(offset) not in (int, float) or not np.isfinite(offset):
        raise ValueError("Expected a finite signed offset")
    radius = number(radius, "bevel radius")
    guide = coordinates(points, minimum=3 if closed else 2)
    paths = list(samples(guide, number(spacing, "spacing"), closed, number(inset, "inset", zero=True), dash))
    probes = np.vstack(paths)
    bpy.context.view_layer.update()
    driver = snapshot(source, False)
    anchors = Anchors.project(driver, probes)
    xyz = anchors.evaluate(driver.xyz)
    distance = float(np.linalg.norm(xyz - probes, axis=1).max())
    if max_distance is not None and distance > number(max_distance, "projection limit", zero=True):
        raise ValueError(f"Guide distance {distance:g} exceeds the projection limit")
    offsets = np.zeros_like(xyz)
    offsets[:, 2] = offset
    xyz += frames(driver.xyz[anchors.indices])[:, 2] * offset
    xyz = np.asarray(xyz, dtype="f")
    if not np.isfinite(xyz).all():
        raise ValueError("Invalid projected coordinates")
    cyclic = closed and dash is None
    bound_curve(name, driver, anchors, offsets, xyz, radius, paths, cyclic)
    return {
        "name": name, "source": source, "bound": len(xyz), "splines": len(paths),
        "cyclic": cyclic, "max_distance": distance, "offset": offset,
    }


def bound_curve(name, driver, anchors, offsets, xyz, radius, paths, cyclic=False, taper=None, caps=True):
    """Publish sampled paths and their control-point bindings only after all checks pass."""
    obj = None
    data = bpy.data.curves.new(name, "CURVE")
    try:
        data.dimensions = "3D"
        data.bevel_depth = radius
        data.use_fill_caps = caps
        start = 0
        for path in paths:
            coords = xyz[start : start + len(path)]
            start += len(path)
            collapsed = np.any(np.all(coords[1:] == coords[:-1], axis=1))
            if collapsed or (cyclic and np.array_equal(coords[0], coords[-1])):
                raise ValueError("A segment collapsed on projection. Move the guide closer to the surface")
            spline = data.splines.new("POLY")
            spline.points.add(len(path) - 1)
            values = np.ones((len(path), 4), "f")
            values[:, :3] = coords
            spline.points.foreach_set("co", values.ravel())
            if taper is not None:
                spline.points.foreach_set("radius", taper)
            spline.use_cyclic_u = cyclic
        obj = bpy.data.objects.new(name, data)
        store_binding(obj, driver.obj, anchors, offsets)
        bpy.context.scene.collection.objects.link(obj)
    except Exception:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.curves.remove(data)
        raise
