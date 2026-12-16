# SPDX-License-Identifier: GPL-2.0-or-later
"""Directional curvature variation of an evaluated surface, at a specified physical scale."""

import numpy as np

from .geometry import integer, points


def _jet(values, step, window):
    """Least-squares cubic coefficients for every complete, equally spaced window."""
    half = window // 2
    x = np.linspace(-1., 1., window)
    # Normalise abscissas so millimetre and metre inputs have the same conditioning.
    weights = np.linalg.pinv(np.vander(x, 4, increasing=True))
    weights *= (np.array([1., 1., 2., 6.]) / (step * half) ** np.arange(4))[:, None]
    patches = np.lib.stride_tricks.sliding_window_view(values, window, axis=-1)
    return patches @ weights.T


def _section(jet):
    """Signed curvature of planar sections, its arc-length derivative and ds/dx."""
    p, q, r = np.moveaxis(jet[..., 1:], -1, 0)
    a = 1. + p * p
    return q / a**1.5, r / a**2 - 3. * p * q * q / a**3, np.sqrt(a)


def profiles(height, step, window):
    """Separable local polynomial fits on a height grid. Rows follow u, columns follow v."""
    h = np.asarray(height, dtype=float)
    if h.ndim != 2 or not np.isfinite(h).all():
        raise ValueError("Expected a finite height grid")
    integer(window, 5, min(127, *h.shape))
    if window % 2 == 0:
        raise ValueError("The window must contain an odd number of samples")
    spacing = np.asarray(step, dtype=float)
    if spacing.shape != (2,) or not np.isfinite(spacing).all() or spacing.min() <= 0:
        raise ValueError("Expected two positive sample spacings")
    h = h - h.mean()
    # First smooth across the section, then take derivatives along it.
    du, dv = spacing
    u = _jet(_jet(h.T, dv, window)[..., 0].T, du, window)
    v = _jet(_jet(h, du, window)[..., 0].T, dv, window).transpose(1, 0, 2)
    return _section(u), _section(v), u[..., 1], v[..., 1]


def sample(name, origin, u, v, resolution, depth):
    """First hit of each ray cast from a rectangular world-space grid along -u cross v."""
    from .audit import evaluated, tree
    from .surface import number

    frame = points([origin, u, v])
    if frame.shape != (3, 3):
        raise ValueError("Give one origin and two 3-vectors")
    origin, u, v = frame
    size = np.linalg.norm(frame[1:], axis=1)
    if not np.isfinite(size).all() or size.min() <= 0 or abs(u @ v) > 1e-7 * size.prod():
        raise ValueError("u and v must be perpendicular nonzero vectors")
    x, y = u / size[0], v / size[1]
    normal = np.cross(x, y)
    depth = number(depth, "ray depth")
    cols, rows = [integer(n, 5, 1024) for n in resolution]
    if cols * rows > 262144:
        raise ValueError("Use at most 262144 rays")
    step = size / [cols - 1, rows - 1]
    # Offset before building the float BVH so a distant scene origin does
    # not cost small differences in height.
    with evaluated(name) as (_, xyz, tris):
        index = tree(xyz - origin, tris)
    height = np.empty((rows, cols))
    ray = tuple(-normal)
    for j, start in enumerate(np.linspace(np.zeros(3), v, rows)):
        for i, p in enumerate(np.linspace(start, start + u, cols)):
            distance = index.ray_cast(p, ray, depth)[3]
            if distance is None:
                raise ValueError(f"Ray ({i}, {j}) missed. Inspect one continuous sheet at a time.")
            height[j, i] = -distance
    return height, step, np.stack([x, y, normal])


def _report(field, step, margin):
    k, change, weight = field
    peak = np.unravel_index(np.argmax(abs(change)), change.shape)
    return {
        "curvature_rms": float(np.sqrt(np.average(k * k, weights=weight))),
        "variation_rms": float(np.sqrt(np.average(change * change, weights=weight))),
        "variation_p95": float(np.percentile(abs(change), 95)),
        "variation_peak": float(abs(change[peak])),
        "peak_uv": ((np.array(peak[::-1]) + margin) * step).tolist(),
    }


def fairness(name, origin, u, v, depth, *, resolution=(65, 65), window=11):
    """Measure both directions on a single rectangular patch. No mesh writes."""
    height, step, _ = sample(name, origin, u, v, resolution, depth)
    along, across, _, _ = profiles(height, step, window)
    return {
        "name": name,
        "resolution": list(resolution),
        "sample_spacing": step.tolist(),
        "window_size": (step * (window - 1)).tolist(),
        "samples_per_direction": int(along[0].size),
        "u": _report(along, step, window // 2),
        "v": _report(across, step, window // 2),
    }
