# SPDX-License-Identifier: GPL-2.0-or-later
"""Measure projected envelopes of evaluated, disconnected parts without fitting them."""

import numpy as np

from .geometry import integer
from .inspection import scan
from .projection import Projection
from .reference import mask_points
from .surface import number


def projected_edges(obj, data, count):
    if obj.type != "CURVES":
        edges = np.empty((len(data.edges), 2), "i")
        data.edges.foreach_get("vertices", edges.ravel())
        return edges
    # Never span the gap between two strands. Include one-point strands as points.
    offsets = np.empty(len(data.curves) + 1, "i")
    data.curve_offset_data.foreach_get("value", offsets)
    ids = np.arange(count, dtype="i")
    ends = ids + 1
    ends[offsets[1:] - 1] = offsets[1:] - 1
    cyclic = data.attributes.get("cyclic")
    if cyclic is not None:
        closed = np.empty(len(data.curves), dtype=bool)
        cyclic.data.foreach_get("value", closed)
        ends[offsets[1:][closed] - 1] = offsets[:-1][closed]
    return np.column_stack((ids, ends))


def sample_rows(rows):
    if not isinstance(rows, (list, tuple)) or not 1 <= len(rows) <= 1024:
        raise ValueError("Supply 1..1024 rows from top to bottom")
    for value in rows:
        row = dict(value) if isinstance(value, dict) else {"at": value}
        if row.keys() - {"at", "label", "width"}:
            raise ValueError("Use at, label and optional width per row")
        if number(row.get("at"), "row fraction", zero=True) > 1:
            raise ValueError("Use row fractions in [0,1]")
        if "width" in row:
            row["target"] = number(row.pop("width"), "reference width", zero=True)
        yield row


def measure_edges(name, pixels, edges, rows, pad):
    """Intersect actual segments, including horizontal edges and both end rows."""
    if not len(edges):
        return
    x, y = pixels.T
    p, q = edges.T
    low = np.minimum(y[p], y[q])
    high = np.maximum(y[p], y[q])
    for row in rows:
        level = row["level"]
        a, b = edges[(low <= level + pad) & (level - pad <= high)].T
        if not len(a):
            continue
        dy = y[b] - y[a]
        t0 = np.divide(level - pad - y[a], dy, out=np.zeros_like(dy), where=dy != 0)
        t1 = np.divide(level + pad - y[a], dy, out=np.ones_like(dy), where=dy != 0)
        hits = x[a] + np.clip([t0, t1], 0, 1) * (x[b] - x[a])
        left, right = float(hits.min()), float(hits.max())
        if left < row.get("left", np.inf):
            row.update(left=left, left_object=name)
        if right > row.get("right", -np.inf):
            row.update(right=right, right_object=name)


def projection(view, size=None):
    if view is None:
        return Projection([[1, 0, 0, 0], [0, 0, -1, 0], [0, 0, 0, 1]]), np.ones(2)
    if not isinstance(view, dict) or view.keys() - {"camera", "matrix", "frame", "size"}:
        raise ValueError("Expected a camera, matrix or orthographic frame and image size")
    if size is not None and "size" in view:
        raise ValueError("The mask determines the view size")
    if size is None:
        size = np.asarray(view.get("size"), dtype=float)
    if size.shape != (2,) or not np.isfinite(size).all() or size.min() < 2:
        raise ValueError("Provide view size [width,height] in pixels")
    return Projection.from_view(view, size[0] / size[1]), size


def silhouette(rows, objects=None, *, view=None, image=None, channel="alpha", threshold=0.5, half_band=0):
    """Compare widths as fractions of height. A missing slice has no measured span."""
    samples = list(sample_rows(rows))
    if number(half_band, "half-band", zero=True) > 1:
        raise ValueError("Use half_band as a fraction of height")
    size = None
    if image is not None:
        if any("target" in row for row in samples):
            raise ValueError("Use reference widths or a reference mask")
        pixels, size = mask_points(image, channel, threshold)
        left, right = np.split(pixels, 2)
        h = int(left[-1, 1] - left[0, 1]) + 1
        indices = (left[:, 1] - left[0, 1]).astype(int)
        for row in samples:
            lo = min(h - 1, int(h * max(0, row["at"] - half_band)))
            hi = min(h - 1, int(h * (row["at"] + half_band)))
            select = (indices >= lo) & (indices <= hi)
            row["target"] = None
            if select.any():
                row["target"] = float((right[select, 0].max() - left[select, 0].min() + 1) / h)
    camera, size = projection(view, size)
    parts = []

    def collect(obj, data, xyz):
        uv = camera.project(xyz) * size
        parts.append((obj.name, uv, projected_edges(obj, data, len(xyz))))

    bounds = scan(objects, False, False, collect)
    if not parts:
        raise ValueError("No geometry to measure")
    top = float(min(uv[:, 1].min() for _, uv, _ in parts))
    bottom = float(max(uv[:, 1].max() for _, uv, _ in parts))
    height = bottom - top
    if height <= 0:
        raise ValueError("Projected height must be positive")
    for row in samples:
        row["level"] = top * (1 - row["at"]) + bottom * row["at"]
    for part in parts:
        measure_edges(*part, samples, half_band * height)
    for row in samples:
        row["width"] = (row["right"] - row["left"]) / height if "left" in row else None
        if "target" in row:
            row["delta"] = None
            if row["width"] is not None and row["target"] is not None:
                row["delta"] = row["width"] - row["target"]
    return {
        "measured": bounds["measured"], "top": top, "bottom": bottom, "height": height, "half_band": half_band,
        "units": "world_x_negative_z" if view is None else "pixels", "rows": samples,
    }


def visibility(name, occluders, *, view=None, resolution=(64, 64)):
    """Estimate the visible projected area of one part behind explicitly named opaque surfaces."""
    from collections import Counter

    from .audit import triangles
    from .contacts import Surface

    if not isinstance(occluders, (tuple, list)) or not occluders:
        raise ValueError("Supply occluding object names")
    cols, rows = (integer(n, 2, 512) for n in resolution)
    camera, size = projection(view)
    parts = {}

    def collect(obj, data, xyz):
        if obj.type == "CURVES":
            raise ValueError("Visibility requires tessellated surfaces")
        parts[obj.name] = Surface(xyz, triangles(data))

    bounds = scan([name, *occluders], False, False, collect)
    if bounds["empty"]:
        raise ValueError(f"Empty objects: {bounds['empty']}")
    target = parts[name]
    uv = camera.project(target.xyz)
    lo, hi = uv.min(0), uv.max(0)
    if view is not None:
        lo, hi = np.maximum(lo, 0), np.minimum(hi, 1)
    if np.any(lo >= hi):
        raise ValueError("Target has no projected area inside this view")
    y, x = np.indices((rows, cols))
    centers = (np.column_stack((x.ravel(), y.ravel())) + 0.5) / [cols, rows]
    samples = lo + (hi - lo) * centers
    origins, directions = camera.rays(samples, [p.xyz for p in parts.values()])
    visible, blockers = [], Counter()
    for i, (origin, ray) in enumerate(zip(origins, directions)):
        distance = target.index.ray_cast(origin, ray)[3]
        if distance is None:
            continue
        first = None
        for other in occluders:
            depth = parts[other].index.ray_cast(origin, ray, distance)[3]
            if depth is not None and depth < distance:
                first, distance = other, depth
        if first is None:
            visible.append(i)
        else:
            blockers[first] += 1
    hits = len(visible) + sum(blockers.values())
    if not hits:
        raise ValueError("No target hits. Increase resolution or change the view")
    return {
        "name": name, "resolution": [cols, rows], "target_samples": hits,
        "visible_samples": len(visible), "visible_fraction": len(visible) / hits,
        "blocked_by": dict(blockers), "units": "world_x_negative_z" if view is None else "pixels",
        "visible_center": (samples[visible].mean(0) * size).tolist() if visible else None,
    }
