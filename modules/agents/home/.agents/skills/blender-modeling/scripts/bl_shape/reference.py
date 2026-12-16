# SPDX-License-Identifier: GPL-2.0-or-later
"""Fit a shared deformation to calibrated image envelopes, in pixel units."""

from pathlib import Path

import numpy as np

from .geometry import LandmarkField, integer, points
from .projection import Projection, check_views


def mask_points(path, channel, threshold):
    """Row endpoints suffice for support in every direction, even on large masks."""
    import bpy

    if channel not in ("alpha", "luma") or not 0 < threshold < 1:
        raise ValueError("Choose alpha or luma with a threshold in (0,1)")
    image = bpy.data.images.load(str(Path(path).resolve()), check_existing=False)
    try:
        w, h = image.size
        if min(w, h) < 2 or image.channels != 4:
            raise ValueError("Expected a readable image with at least two rows and columns")
        pixels = np.empty(w * h * 4, dtype="f")
        image.pixels.foreach_get(pixels)
        pixels = pixels.reshape(h, w, 4)[::-1]
        value = (
            pixels[:, :, 3]
            if channel == "alpha"
            else pixels[:, :, :3] @ np.array([0.2126, 0.7152, 0.0722], "f")
        )
        fg = value >= threshold
    finally:
        bpy.data.images.remove(image)
    if not fg.any() or fg.all():
        raise ValueError("Reference mask needs both foreground and background")
    rows = np.flatnonzero(fg.any(axis=1))
    L = fg.argmax(axis=1)[rows]
    R = w - 1 - fg[:, ::-1].argmax(axis=1)[rows]
    return np.column_stack([np.r_[L, R], np.tile(rows, 2)]) + 0.5, np.array([w, h], float)


def support(uv, directions):
    """Index of each extreme point without allocating a dense vertices x angles matrix."""
    best = np.full(len(directions), -np.inf)
    ids = np.zeros(len(directions), dtype=int)
    step = 524288 // len(directions)
    for start in range(0, len(uv), step):
        dots = directions @ uv[start : start + step].T
        indices = dots.argmax(axis=1)
        values = dots[np.arange(len(indices)), indices]
        better = values > best
        ids[better] = indices[better] + start
        best[better] = values[better]
    return best, ids


def scanlines(pixels, edges, fractions, derivative):
    """Extremal intersections with rows relative to the current projected height.

    Differentiate both endpoints of the active edge and the changing height
    of the scanline. This keeps a local indentation distinguishable from
    a straight side with the same convex hull.
    """
    x, y = pixels.T
    top, bottom = int(y.argmin()), int(y.argmax())
    left, right = edges.T
    low = np.minimum(y[left], y[right])
    high = np.maximum(y[left], y[right])
    spans = []
    ids = []
    gradients = []
    for f in fractions:
        level = (1 - f) * y[top] + f * y[bottom]
        hits = edges[(low <= level) & (level < high)]
        if not len(hits):
            raise ValueError("A sampled image row has no corresponding geometry")
        a, b = hits.T
        t = (level - y[a]) / (y[b] - y[a])
        u = x[a] + t * (x[b] - x[a])
        for i in (u.argmin(), u.argmax()):
            spans.append(u[i])
            if derivative:
                slope = (x[b[i]] - x[a[i]]) / (y[b[i]] - y[a[i]])
                ids.append((a[i], b[i], top, bottom))
                gradients.append(
                    (
                        (1 - t[i], -slope * (1 - t[i])),
                        (t[i], -slope * t[i]),
                        (0, slope * (1 - f)),
                        (0, slope * f),
                    )
                )
    return np.asarray(spans), np.asarray(ids), np.asarray(gradients)


def mesh_edges(batch):
    """Triangulation diagonals cannot extend beyond a projected triangle."""
    all_edges = []
    start = 0
    for state in batch.values():
        data = state.obj.data
        indices = np.empty(2 * len(data.edges), "i")
        data.edges.foreach_get("vertices", indices)
        all_edges.append(indices.reshape(-1, 2) + start)
        start += len(state.before)
    return np.vstack(all_edges)


class Envelope:
    def __init__(
        self,
        directions,
        *,
        profile_rows=None,
        image=None,
        matrix=None,
        camera=None,
        frame=None,
        contour=None,
        size=None,
        channel="alpha",
        threshold=0.5,
    ):
        if (image is None) == (contour is None):
            raise ValueError("Supply an image or a normalized contour per view")
        if profile_rows is None:
            profile_rows = 24 if image is not None else 0
        integer(profile_rows, 0, 256)
        self.fractions = []
        if image is not None:
            pixels, self.size = mask_points(image, channel, threshold)
            if size is not None and not np.array_equal(size, self.size):
                raise ValueError("The calibrated view size must match the mask dimensions")
            # Include the half-pixel footprint of the selected raster cells.
            self.target = support(pixels, directions)[0] + 0.5 * abs(directions).sum(axis=1)
            if profile_rows:
                left, right = np.split(pixels, 2)
                take = np.unique(((np.arange(profile_rows) + 0.5) * len(left) / profile_rows).astype(int))
                self.fractions = (left[take, 1] - left[0, 1] + 0.5) / (left[-1, 1] - left[0, 1] + 1)
                self.spans = np.column_stack((left[take, 0] - 0.5, right[take, 0] + 0.5)).ravel()
        else:
            self.size = np.asarray(size, float)
            if self.size.shape != (2,) or not np.isfinite(self.size).all() or min(self.size) < 2:
                raise ValueError("Provide image size [width,height] in pixels for a contour")
            pixels = points(contour, columns=2, minimum=3) * self.size
            if np.linalg.matrix_rank(pixels - pixels[0]) != 2:
                raise ValueError("Degenerate reference contour")
            self.target = support(pixels, directions)[0]
            if profile_rows:
                self.fractions = (np.arange(profile_rows) + 0.5) / profile_rows
                order = np.arange(len(pixels))
                edges = np.column_stack([order, np.roll(order, -1)])
                self.spans = scanlines(pixels, edges, self.fractions, False)[0]
        self.camera = Projection.from_view(
            {k: v for k, v in (("matrix", matrix), ("camera", camera), ("frame", frame)) if v is not None},
            self.size[0] / self.size[1],
        )
        self.directions = directions

    def measurements(self, xyz, edges, derivative):
        pixels = self.camera.project(xyz) * self.size
        extent, ids = support(pixels, self.directions)
        yield extent - self.target, ids[:, None], self.directions[:, None, :]
        if len(self.fractions):
            spans, indices, grad = scanlines(pixels, edges, self.fractions, derivative)
            yield spans - self.spans, indices, grad


def sites(xyz, count):
    """Deterministic farthest-point coverage in world coordinates."""
    selected = []
    minimum = np.full(len(xyz), np.inf)
    p = xyz.mean(axis=0)
    for _ in range(count):
        delta = xyz - p
        d = np.einsum("ij,ij->i", delta, delta)
        minimum = d if not selected else np.minimum(minimum, d)
        i = minimum.argmax()
        if minimum[i] <= 1.0e-24:
            break
        p = xyz[i]
        selected.append(p)
        if len(selected) == 1:
            minimum.fill(np.inf)
    if len(selected) < 3:
        raise ValueError("Degenerate source geometry")
    return np.asarray(selected)


class SurfaceMarks:
    """Evaluate actual mesh anchors and their derivatives alongside an outline."""

    def __init__(self, batch, landmarks, views, observations, field, basis):
        from .landmarks import resolve

        keys = set()
        self.targets = []
        for view, obs in zip(views, observations):
            pixels = view.get("pixels", {})
            if not isinstance(pixels, dict):
                raise ValueError("Use named pixel pairs")
            keys.update(pixels)
            self.targets.append((obs, list(pixels), points(list(pixels.values()), 2) if pixels else None))
        self.samples = {}
        if not keys and landmarks is None:
            return
        if not keys or not isinstance(landmarks, dict) or keys != landmarks.keys() or len(keys) > 512:
            raise ValueError("Match each of 1..512 named surface landmarks to pixels in at least one view")
        _, samples = resolve(batch, landmarks, [dict(v, size=o.size) for v, o in zip(views, observations)])
        if keys != samples.keys():
            raise ValueError("Use mesh anchors for match. Use solve for free world landmarks")
        start, offsets = 0, {}
        for name, state in batch.items():
            offsets[name] = start
            start += len(state.before)
        for key, (state, ids, weights) in samples.items():
            # A surface centroid follows the weighted vertex motions. Evaluating
            # the field at its initial centre would give a different derivative.
            kernel = np.zeros(len(field.centers))
            for i in range(0, len(ids), 4096):
                block = slice(i, i+4096)
                kernel += weights[block] @ field.kernel(state.before[ids[block]])
            self.samples[key] = (ids + offsets[state.obj.name], weights, kernel @ basis)

    def evaluate(self, index, xyz, derivative):
        obs, keys, targets = self.targets[index]
        samples = [self.samples[k] for k in keys]
        p = np.array([w @ xyz[ids] for ids, w, _ in samples])
        uv = obs.camera.project(p, derivative=derivative)
        if not derivative:
            return uv * obs.size - targets, None
        pixels, jac = uv
        kernel = np.stack([row[2] for row in samples])
        jac = jac * obs.size[None, :, None]
        block = kernel[:, None, :, None] * jac[:, :, None, :]
        return pixels * obs.size - targets, block.reshape(2*len(keys), -1)


def match(
    objects,
    views,
    *,
    radius=None,
    controls=32,
    directions=64,
    pins=(),
    tolerance=1.0,
    iterations=24,
    regularization=0.01,
    landmarks=None,
    landmark_weight=1.0,
    tolerance_px=None,
    thickness=(),
    strict=True,
    **edit,
):
    """Minimize sampled support discrepancies with an analytic active-set Jacobian."""
    from .deform import Batch
    from .surface import number

    integer(controls, 4, 128)
    integer(directions, 8, 256)
    integer(iterations, 1, 100)
    number(tolerance, "pixel tolerance")
    number(regularization, "regularization")
    number(landmark_weight, "landmark weight")
    if tolerance_px is not None:
        number(tolerance_px, "landmark pixel tolerance", zero=True)
        if not landmarks:
            raise ValueError("tolerance_px requires surface landmarks")
    if not 2 <= len(views) <= 32:
        raise ValueError("Provide 2..32 calibrated views")
    batch = Batch(objects, allow_keys=True)
    before = np.vstack([s.before for s in batch.values()])
    angle = np.arange(directions) * (2 * np.pi / directions)
    axes = np.column_stack((np.cos(angle), np.sin(angle)))
    observations = [Envelope(axes, **{k: v for k, v in view.items() if k != "pixels"}) for view in views]
    check_views([v.camera for v in observations], before.mean(0))
    size = np.linalg.norm(np.ptp(before, axis=0))
    centers = sites(before, controls)
    field = LandmarkField(centers, centers, radius if radius is not None else 0.72 * size)
    basis = np.eye(len(field.centers))
    if len(pins):
        pin_points = points(pins)
        if len(pin_points) > 512:
            raise ValueError("Use at most 512 pins")
        constraint = field.kernel(pin_points)
        _, _, vt = np.linalg.svd(constraint, full_matrices=True)
        basis = vt[np.linalg.matrix_rank(constraint) :].T
        if not basis.size:
            raise ValueError("Pins fix every control")
        batch.protect(pin_points, field.radius)

    edges = mesh_edges(batch) if any(len(obs.fractions) for obs in observations) else None
    marks = SurfaceMarks(batch, landmarks, views, observations, field, basis)
    lengths = [len(obs.target) + 2 * len(obs.fractions) + 2 * len(keys) for obs, keys, _ in marks.targets]
    weights = np.ones(sum(lengths))
    for end, (_, keys, _) in zip(np.cumsum(lengths), marks.targets):
        if keys:
            weights[end-2*len(keys):end] = np.sqrt(landmark_weight)

    def evaluate(xyz, derivative=False):
        rows = []
        jac = []
        for i, obs in enumerate(observations):
            for residual, indices, gradient in obs.measurements(xyz, edges, derivative):
                rows.append(residual)
                if derivative:
                    # A row endpoint depends on up to four vertices. Sum
                    # their derivatives by the chain rule before solving.
                    ids = indices.ravel()
                    _, projection = obs.camera.project(xyz[ids], derivative=True)
                    world = np.einsum("ij,ijk->ik", gradient.reshape(-1, 2) * obs.size, projection)
                    kernel = field.kernel(before[ids]) @ basis
                    block = kernel[:, :, None] * world[:, None, :]
                    jac.append(block.reshape(*indices.shape, -1).sum(axis=1))
            if marks.targets[i][1]:
                errors, block = marks.evaluate(i, xyz, derivative)
                rows.append(errors.ravel())
                if derivative:
                    jac.append(block)
        return np.concatenate(rows), np.vstack(jac) if derivative else None

    def rms(r):
        return float(np.sqrt(np.mean(r * r)))

    def peak(r):
        return max((float(np.linalg.norm(r[end-2*len(keys):end].reshape(-1, 2), axis=1).max())
                    for end, (_, keys, _) in zip(np.cumsum(lengths), marks.targets) if keys), default=0.)

    xyz = before
    parameters = np.zeros(3 * basis.shape[1])
    initial = rms(evaluate(xyz)[0])
    for step in range(iterations + 1):
        residual, jac = evaluate(xyz, True)
        if step == iterations or (rms(residual) <= tolerance and
                                  (tolerance_px is None or peak(residual) <= tolerance_px)):
            break
        weighted = residual * weights
        jac *= weights[:, None]
        # Scale the prior with the data Jacobian so unit changes (m/mm)
        # and mask resolution do not change its strength.
        reg = regularization * max(np.linalg.norm(jac) / np.sqrt(len(parameters)), 1.0e-10)
        lhs = jac.T @ jac + reg**2 * np.eye(len(parameters))
        delta = np.linalg.solve(lhs, -jac.T @ weighted - reg**2 * parameters)
        for fraction in 2.0 ** -np.arange(10):
            candidate = parameters + fraction * delta
            field.coefficients = basis @ candidate.reshape(-1, 3)
            if field.check_centers() <= 0.01:
                continue
            trial = field(before)
            try:
                error = rms(evaluate(trial)[0] * weights)
            except ValueError:  # A perspective trial may cross the camera plane.
                continue
            if error < rms(weighted) and field.min_determinant(before) > 0.01:
                parameters = candidate
                xyz = trial
                break
        else:
            break
    if rms(residual) > tolerance:
        raise ValueError(f"Image fit residual {rms(residual):g} px exceeds {tolerance:g} px")
    field.coefficients = basis @ parameters.reshape(-1, 3)
    minimum = batch.apply(field)
    layers = batch.layers(thickness)
    staged = np.vstack([state.xyz for state in batch.values()])
    final = evaluate(staged)[0]
    if rms(final) > tolerance:
        raise ValueError(f"Thickness constraints violate image fit ({rms(final):g} px)")
    if tolerance_px is not None and peak(final) > tolerance_px:
        raise ValueError(f"Measured landmark error {peak(final):g} px exceeds the tolerance")
    measured = []
    for i, (_, keys, targets) in enumerate(marks.targets):
        if keys:
            errors, _ = marks.evaluate(i, staged, False)
            for key, target, error in zip(keys, targets, errors):
                measured.append(dict(view=i, landmark=key, pixel=(target + error).tolist(),
                                     error_px=float(np.linalg.norm(error))))
    return batch.commit(strict or bool(layers), **edit) | {
        "controls": len(centers),
        "iterations": step,
        "initial_rms_px": initial,
        "final_rms_px": rms(final),
        "per_view_rms_px": [rms(row) for row in np.split(final, np.cumsum(lengths)[:-1])],
        "max_error_px": float(abs(final).max()),
        "reprojection": measured,
        "measured_max_error_px": peak(final) if measured else None,
        "minimum_sampled_determinant": minimum,
        "thickness": layers,
    }
