# SPDX-License-Identifier: GPL-2.0-or-later
"""Bounded normal displacement for localized drape and compression on arbitrary meshes."""

import numpy as np

from .deform import Batch
from .geometry import points
from .metrics import dot, norm, normalized
from .surface import number


def wave(xyz, tri, start, end, width, wavelength, height, *, across=None, bow=0.0,
         variation=0.35, seed=0, phase=0.0):
    """Localized wave train with directional compression, curved ridges and smooth phase drift."""
    from .geometry import integer

    a, b = points([start, end])
    length = number(float(np.linalg.norm(b - a)), "direction length")
    radius = number(width, "support radius")
    period = number(wavelength, "wavelength")
    if (not all(type(v) in (float, int) and np.isfinite(v) for v in (height, bow, variation, phase))
            or not height or not 0 <= variation <= 1 or (bow and across is None)):
        raise ValueError("Use nonzero height, variation in [0,1], finite phase and an across vector for bow")
    d = xyz - a
    axis = (b - a) / length
    s = d @ axis
    transverse = d - s[:, None] * axis
    radius2 = dot(transverse, transverse) / radius**2
    falloff = (np.maximum(1 - radius2, 0) * np.maximum(4 * (s / length) * (1 - s / length), 0))**3
    if not np.any(falloff):
        raise ValueError("No vertices in this wave support")
    if across is not None:
        side = points([across])[0]
        side = side - (side @ axis) * axis
        side /= number(float(np.linalg.norm(side)), "transverse direction")
        u = (transverse @ side) / radius
    else:
        u = radius2
    # Low-frequency perturbations of phase change spacing without adding a noise
    # displacement. The guide's C2 envelope fixes both ends and the outer edge.
    offsets = np.random.default_rng(integer(seed, 0, 2**32 - 1)).uniform(0, 2*np.pi, 3)
    t = 2*np.pi * s / period
    angle = 2*np.pi * (s - bow * u**2) / period + phase
    angle += variation * (1.4 * np.sin(0.34*t + 1.7*u + offsets[0])
                          + 0.55 * np.sin(0.57*t - 2.3*u + offsets[1]))
    amplitude = 1 + 0.45 * variation * np.sin(0.42*t + 2.1*u + offsets[2])
    # Check phase advance along mesh edges, including where the guide bends.
    active = tri[(falloff[tri] > 0).any(axis=1)]
    if np.max(np.ptp(angle[active], axis=1)) > np.pi * 0.500001:
        raise ValueError("Resolve each curved wavelength with four edges or refine the mesh")
    return height * falloff * amplitude * np.sin(angle)


def profile(xyz, start, end, width, height, kind="drape"):
    """Compact C2 taper at the two ends and across the support cylinder."""
    a, b = points([start, end])
    axis = b - a
    length = number(float(np.linalg.norm(axis)), "guide length")
    radius = number(width, "support radius")
    if type(height) not in (float, int) or not np.isfinite(height) or not height:
        raise ValueError("Expected a finite nonzero signed height")
    if kind not in ("drape", "compression"):
        raise ValueError("Choose drape or compression")
    delta = xyz - a
    s = np.clip((delta @ axis) / length**2, 0, 1)
    transverse = delta - s[:, None] * axis
    r2 = np.minimum(dot(transverse, transverse) / radius**2, 1)
    field = (4 * s * (1 - s) * (1 - r2)) ** 3
    if kind == "compression":
        # The signed transverse integral of (1-u^2)^3 (1-9u^2) is zero on [-1,1].
        field *= 1 - 9 * r2
    if not np.any(field):
        raise ValueError("No vertices in the fold support. Widen it or refine the mesh")
    return height * field


def vertex_normals(xyz, tri):
    a, b, c = xyz[tri].transpose(1, 0, 2)
    area = np.cross(b - a, c - a)
    normals = np.zeros_like(xyz)
    for ids in tri.T:
        np.add.at(normals, ids, area)
    return normalized(normals)


def slope(xyz, tri, delta):
    """Maximum change of the displacement vector per unit of original edge length."""
    peak = 0.0
    for i, j in ((0, 1), (1, 2), (2, 0)):
        a, b = tri[:, i], tri[:, j]
        length = norm(xyz[b] - xyz[a])
        if np.any(length <= 0):
            raise ValueError("Cannot limit slope on a collapsed edge")
        peak = max(peak, float(np.max(norm(delta[b] - delta[a]) / length)))
    return peak


def strain_wave(batch, state, *, rest, direction, wavelength, origin=(0, 0, 0), phase=0.0,
                strength=1.0, tension=1.0):
    """Estimate sinusoidal slack along a world direction from corresponding rest triangles."""
    from .bindings import topology

    reference = batch.reference(rest)
    if topology(reference.obj.data) != topology(state.obj.data):
        raise ValueError("The rest mesh needs the same vertices and polygon order")
    length = number(wavelength, "wavelength")
    gain = number(strength, "strength")
    damping = number(tension, "transverse tension", zero=True)
    axis, center = points([direction, origin])
    axis = axis / number(float(np.linalg.norm(axis)), "direction length")
    if type(phase) not in (int, float) or not np.isfinite(phase):
        raise ValueError("Expected a finite phase in radians")
    xyz, tri = state.before, state.tris
    a, b, c = xyz[tri].transpose(1, 0, 2)
    u, v = b - a, c - a
    n = np.cross(u, v)
    area = norm(n)
    r, s, t = reference.before[tri].transpose(1, 0, 2)
    if np.any(area == 0) or np.any(norm(np.cross(s - r, t - r)) == 0):
        raise ValueError("Degenerate triangle in current or rest mesh")
    n /= area[:, None]
    across = normalized(np.cross(n, axis))
    along = np.cross(across, n)

    def rest_length(unit):
        # Resolve a unit tangent in the current triangle, then lift to the rest triangle.
        x = dot(np.cross(unit, v), n) / area
        y = dot(np.cross(u, unit), n) / area
        return norm((s - r) * x[:, None] + (t - r) * y[:, None])

    slack = rest_length(along) - 1
    transverse = rest_length(across)
    active = slack > 1.0e-6
    if not active.any():
        raise ValueError("No compression along this direction relative to the rest mesh")
    coordinates = (xyz - center) @ axis
    if np.max(np.ptp(coordinates[tri[active]], axis=1)) > length * 0.250001:
        raise ValueError("Resolve each wavelength with at least four edges or refine the mesh")
    # For z=A sin(2 pi x/L), mean small-slope excess arc length is (pi A/L)^2.
    # Stretch across the wave attenuates its amplitude. Suppress grazing directions.
    pull = np.maximum(1 / np.maximum(transverse, 1.0e-12) - 1, 0)
    amplitude = (gain * length / np.pi * np.sqrt(np.where(active, slack, 0))
                 * norm(np.cross(n, axis)) / (1 + damping * pull))
    ids = tri.ravel()
    total = np.bincount(ids, np.repeat(area, 3), minlength=len(xyz))
    field = np.bincount(ids, np.repeat(amplitude * area, 3), minlength=len(xyz))
    field /= np.maximum(total, 1.0e-30)
    return field * np.sin(2 * np.pi * coordinates / length + phase), {
        "compressed_triangles": int(active.sum()), "peak_slack": float(slack.max()),
        "peak_amplitude": float(field.max()),
    }


def folds(name, guides=(), *, waves=(), strain=None, max_slope=0.6, group=None, thickness=(), strict=True, **edit):
    """Apply signed guides together so overlapping contributions share a single slope limit."""
    if (not isinstance(guides, (tuple, list)) or not all(isinstance(g, dict) for g in guides)
            or not isinstance(waves, (tuple, list)) or not all(isinstance(w, dict) for w in waves)
            or (strain is not None and not isinstance(strain, dict)) or not (guides or waves or strain)):
        raise ValueError("Supply fold guides, directional waves or a strain specification")
    limit = number(max_slope, "slope limit")
    batch = Batch([name], allow_keys=True)
    state = batch[name]
    xyz, tri = state.before, state.tris
    if not len(tri):
        raise ValueError("Folds require a surface")
    amount = np.zeros(len(xyz))
    report = {}
    if strain is not None:
        amount, report["strain"] = strain_wave(batch, state, **strain)
    for guide in guides:
        amount += profile(xyz, **guide)
    for spec in waves:
        amount += wave(xyz, tri, **spec)
    weights = state.group_weights(group)
    state.fixed = weights == 0
    delta = vertex_normals(xyz, tri) * (amount * weights)[:, None]
    peak = slope(xyz, tri, delta)
    if not np.isfinite(peak) or not peak:
        raise ValueError("No measurable displacement. Check guides, group weights and mesh resolution")
    scale = min(1.0, limit / peak)
    # Quantization to the mesh's float coordinates can round the limiting edge up.
    for _ in range(4):
        state.xyz = xyz + delta * scale
        state.stage()
        actual = state.xyz - xyz
        measured = slope(xyz, tri, actual)
        if 0 < measured <= limit:
            break
        if not measured:
            raise ValueError("Mesh precision cannot represent this fold")
        scale *= 0.99999 * limit / measured
    else:
        raise ValueError("Mesh precision cannot represent this fold within the slope limit")
    layers = batch.layers(thickness)
    if layers:
        actual = state.xyz - xyz
        measured = slope(xyz, tri, actual)
        if measured > limit:
            raise ValueError("Layer correction exceeds the fold slope limit")
    return batch.commit(strict or bool(layers), **edit) | report | {
        "thickness": layers,
        "guides": len(guides), "waves": len(waves), "affected": int(np.count_nonzero(norm(actual))),
        "scale": scale, "peak_slope": measured,
    }
