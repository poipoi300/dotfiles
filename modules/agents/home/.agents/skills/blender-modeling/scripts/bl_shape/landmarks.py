# SPDX-License-Identifier: GPL-2.0-or-later
"""Measured surface landmarks shared by calibrated image fitting and proportion constraints."""

import numpy as np

from .audit import tree
from .bindings import Anchors
from .geometry import integer, points
from .projection import Projection


def pixel_view(view):
    size = np.asarray(view.get("size"), float)
    if size.shape != (2,) or not np.isfinite(size).all() or size.min() < 2:
        raise ValueError("Pixel landmarks need a view with size [width,height]")
    return Projection.from_view(view, size[0] / size[1]), size


def resolve(batch, landmarks, views):
    """Capture affine combinations of base vertices, including hits between vertices."""
    coords, samples, indices, cameras = {}, {}, {}, {}
    for key, ref in landmarks.items():
        if not isinstance(ref, dict):
            coords[key] = points([ref])[0]
            continue
        state = batch[ref["object"]]
        options = set(ref) - {"object"}
        if options == {"vertex"}:
            ids = np.array([integer(ref["vertex"], 0, len(state.xyz) - 1)])
            weights = np.ones(1)
        elif options in ({"vertices"}, {"vertices", "weights"}):
            ids = np.array([integer(i, 0, len(state.xyz) - 1) for i in ref["vertices"]], dtype=int)
            if not len(ids) or len(np.unique(ids)) != len(ids):
                raise ValueError("Use nonempty, distinct landmark vertex indices")
            weights = np.asarray(ref.get("weights", np.ones(len(ids))), float)
        elif options == {"group"}:
            if not isinstance(ref["group"], str):
                raise ValueError("Supply a vertex group name")
            values = state.group_weights(ref["group"])
            ids = np.flatnonzero(values > 0)
            weights = values[ids]
        elif options in ({"pixel"}, {"pixel", "view"}):
            view = integer(ref.get("view", 0), 0, len(views) - 1)
            if view not in cameras:
                cameras[view] = pixel_view(views[view])
            camera, size = cameras[view]
            uv = points([ref["pixel"]], columns=2) / size
            origins, rays = camera.rays(uv, [state.xyz])
            if state.obj.name not in indices:
                indices[state.obj.name] = tree(state.xyz, state.tris)
            hit = indices[state.obj.name].ray_cast(origins[0], rays[0])
            if hit[0] is None:
                raise ValueError(f"Source pixel for {key} missed {state.obj.name}")
            anchor = Anchors.from_hits(state, [hit])
            ids, weights = anchor.indices[0], anchor.weights[0]
        else:
            raise ValueError("Use object and vertex, vertices, group or source pixel")
        if (weights.shape != ids.shape or not np.isfinite(weights).all() or np.any(weights < 0)
                or not 0 < weights.sum() < np.inf):
            raise ValueError("Landmark weights must be non-negative with a positive finite sum")
        weights = weights / weights.sum()
        state.fixed[ids[weights > 0]] = True
        coords[key] = weights @ state.before[ids]
        samples[key] = (state, ids, weights)
    return coords, samples


def fit_samples(field, coords, samples, target):
    """Solve averaged kernel rows so measured centroids move by the requested amount.

    Evaluating a nonlinear field at the centroid would move only a virtual point.
    Integrate the field over each actual footprint. Keep the original field centres
    and derivative checks, with a bounded temporary kernel matrix.
    """
    if all(len(ids) == 1 for _, ids, _ in samples.values()):
        return
    if len(field.centers) != len(coords):
        raise ValueError("Separate coincident landmarks when fitting weighted samples")
    before = np.array(list(coords.values()))
    matrix = field.kernel(before)
    step = 131072 // len(field.centers)
    for i, key in enumerate(coords):
        if key not in samples:
            continue
        state, ids, weights = samples[key]
        if len(ids) == 1:
            continue
        matrix[i] = 0
        for j in range(0, len(ids), step):
            chunk = slice(j, j + step)
            matrix[i] += weights[chunk] @ field.kernel(state.before[ids[chunk]])
    if np.linalg.cond(matrix) > 1e10:
        raise ValueError("Unstable surface landmarks. Increase radius or separate the samples")
    field.coefficients = np.linalg.solve(matrix, target - before)


def measured(field, coords, samples, views, tolerance_px):
    """Reproject the staged, float-quantized geometry before committing any writes."""
    from .surface import number

    actual = {}
    for key, center in coords.items():
        if key in samples:
            state, ids, weights = samples[key]
            actual[key] = weights @ state.xyz[ids]
        else:
            actual[key] = field([center])[0]
    reports = []
    for i, view in enumerate(views):
        if "size" not in view:
            continue
        camera, size = pixel_view(view)
        for key, xy in view.get("pixels", view.get("points")).items():
            pixel = camera.project([actual[key]])[0] * size
            target = np.asarray(xy) if "pixels" in view else np.asarray(xy) * size
            reports.append({"view": i, "landmark": key, "pixel": pixel.tolist(),
                            "anchor": "surface" if key in samples else "field",
                            "error_px": float(np.linalg.norm(pixel - target))})
    peak = max((r["error_px"] for r in reports), default=None)
    if tolerance_px is not None:
        if not reports or any("size" not in v for v in views):
            raise ValueError("Every view requires a size for a pixel tolerance")
        if peak > number(tolerance_px, "pixel tolerance", zero=True):
            raise ValueError(f"Measured landmark error {peak:g} px exceeds the tolerance")
    return {"measured_landmarks": {key: p.tolist() for key, p in actual.items()},
            "reprojection": reports, "measured_max_error_px": peak}
