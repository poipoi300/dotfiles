# SPDX-License-Identifier: GPL-2.0-or-later
"""Hermite strips with matched transverse curvature and error-driven sampling."""

import numpy as np


def unit(vectors):
    length = np.linalg.norm(vectors, axis=-1, keepdims=True)
    if not np.isfinite(length).all() or np.any(length < 1.0e-12):
        raise ValueError("Degenerate or non-finite guide direction")
    return vectors / length, length


def end_frame(edge, near, far):
    """Tangent pointing out of the guide towards the seam, and dT/ds.

    A circumcircle through three points is exact on circular fillets. In
    the straight limit its curvature vanishes without a singular plane solve.
    """
    u, a = unit(edge - near)
    v, _ = unit(near - far)
    chord, _ = unit(edge - far)
    # Reflect the far chord in the adjacent secant using the inscribed angle.
    # The tangent at edge rotates by the angle between v and chord.
    # Curvature magnitude follows 2 sin(turn) / total chord length.
    cross = np.cross(v, u)
    turn = np.linalg.norm(cross, axis=1, keepdims=True)
    if np.any((turn < 1.0e-10) & (np.sum(u * v, axis=1, keepdims=True) < 0)):
        raise ValueError("Guide reverses direction at a seam")
    sine = np.linalg.norm(np.cross(v, chord), axis=1, keepdims=True)
    cosine = np.sum(v * chord, axis=1, keepdims=True)
    axis = cross / np.maximum(turn, 1.0e-30)
    tangent = unit(cosine * u + sine * np.cross(axis, u))[0]
    curvature = np.cross(axis, tangent) * (2 * sine / a)
    return tangent, curvature


class Strip:
    """Cubic G1 or quintic G2 interpolation with an explicit derivative API."""

    def __init__(
        self, start, end, before=None, after=None, before2=None, after2=None, continuity="G1", tension=1.0
    ):
        from .geometry import points

        self.start = points(start, minimum=2)

        def rail(value):
            r = points(value)
            if r.shape != self.start.shape:
                raise ValueError("All guide rails must have the same number of points")
            return r

        a, b = self.start, rail(end)
        delta = b - a
        direct, span = unit(delta)
        if not 0 < tension <= 3:
            raise ValueError("Use tension in (0,3]")
        speed = span * tension
        if continuity == "G1":
            if before2 is not None or after2 is not None:
                raise ValueError("Use continuity G2 with second guides")
            ta = (direct if before is None else unit(a - rail(before))[0]) * speed
            tb = (direct if after is None else unit(rail(after) - b)[0]) * speed
            coeff = [a, ta, 3 * delta - 2 * ta - tb, -2 * delta + ta + tb]
        elif continuity == "G2":
            if any(t is None for t in (before, before2, after, after2)):
                raise ValueError("G2 needs two neighbouring rows on each side")
            left, k0 = end_frame(a, rail(before), rail(before2))
            right, k1 = end_frame(b, rail(after), rail(after2))
            v0, v1 = left * speed, -right * speed
            acc0, acc1 = k0 * speed**2, k1 * speed**2
            # Solve for the three remaining quintic coefficients from the end jet.
            r = delta - v0 - 0.5 * acc0
            q = v1 - v0 - acc0
            s = acc1 - acc0
            coeff = [a, v0, 0.5 * acc0, 10 * r - 4 * q + 0.5 * s, -15 * r + 7 * q - s, 6 * r - 3 * q + 0.5 * s]
        else:
            raise ValueError("Expected continuity G1 or G2")
        self.coefficients = np.stack(coeff)

    def evaluate(self, t, derivative=0):
        if derivative not in (0, 1, 2):
            raise ValueError("Expected derivative order 0, 1 or 2")
        x = np.asarray(t, dtype=float)[..., None, None]
        c = self.coefficients
        for _ in range(derivative):
            c = c[1:] * np.arange(1, len(c))[:, None, None]
        result = c[-1]
        for row in c[-2::-1]:
            result = result * x + row
        return result


def refine(sample, coordinates, tolerance, width, max_rows=8192):
    """Bisect intervals using three interior samples, including on inflected spans."""
    if type(tolerance) not in (float, int) or not np.isfinite(tolerance) or tolerance <= 0:
        raise ValueError("error must be positive and finite")
    max_rows = min(max_rows, 2_000_000 // width)
    t = np.asarray(coordinates, dtype=float)
    for _ in range(22):
        if len(t) > max_rows:
            raise ValueError("Surface sampling budget exceeded. Increase error.")
        endpoints = sample(t)
        split = np.zeros(len(t) - 1, bool)
        for u in (0.25, 0.5, 0.75):
            actual = sample(t[:-1] * (1 - u) + t[1:] * u)
            linear = endpoints[:-1] * (1 - u) + endpoints[1:] * u
            split |= np.linalg.norm(actual - linear, axis=-1).max(axis=1) > tolerance
        if not split.any():
            return t
        t = np.sort(np.r_[t, (t[:-1] + np.diff(t) * 0.5)[split]])
    raise ValueError("Requested surface sampling did not converge")
