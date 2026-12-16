# SPDX-License-Identifier: GPL-2.0-or-later
"""Gordon interpolation of two families of intersecting space curves."""

import numpy as np

from .geometry import integer, quads


def parameters(values, n):
    x = np.linspace(0, 1, n) if values is None else np.asarray(values, float)
    if (x.shape != (n,) or x[0] != 0 or x[-1] != 1 or not np.isfinite(x).all()
            or np.min(np.diff(x)) < 1.e-8):
        raise ValueError(f"Use {n} increasing parameters from 0 to 1")
    return x


class Spline:
    """Natural cubic with vector-valued samples. Identity samples give cardinal weights."""

    def __init__(self, x, samples):
        self.x, self.y = x, samples
        h = np.diff(x)
        slopes = np.diff(samples, axis=0) / h[:, None]
        self.second = np.zeros_like(samples)
        if len(x) > 2:
            a = np.diag(h[1:-1], 1)
            a += a.T + np.diag(2 * (h[:-1] + h[1:]))
            self.second[1:-1] = np.linalg.solve(a, 6 * np.diff(slopes, axis=0))

    def __call__(self, t):
        i = np.clip(self.x.searchsorted(t, side="right") - 1, 0, len(self.x) - 2)
        h = self.x[i + 1] - self.x[i]
        b = ((t - self.x[i]) / h)[..., None]
        a = 1 - b
        curve = (a**3 - a) * self.second[i] + (b**3 - b) * self.second[i + 1]
        return a * self.y[i] + b * self.y[i + 1] + (h[..., None]**2 / 6) * curve


def rail(data, knots):
    p = np.asarray(data, float)
    if p.ndim != 2 or p.shape[1] not in (3, 4) or not 2 <= len(p) <= 128 or not np.isfinite(p).all():
        raise ValueError("Supply 2..128 finite [x,y,z] or [t,x,y,z] samples per rail")
    if p.shape[1] == 4:
        return Spline(parameters(p[:, 0], len(p)), p[:, 1:])
    return Spline(knots if len(p) == len(knots) else parameters(None, len(p)), p)


def network(rows, columns, *, u=8, v=8, u_knots=None, v_knots=None, tolerance=1.e-6):
    """Interpolate full rows and columns with u and v subdivisions per knot interval."""
    nr, nc = len(rows), len(columns)
    integer(nr, 2, 64)
    integer(nc, 2, 64)
    integer(u, 1, 512)
    integer(v, 1, 512)
    if ((nr - 1) * v + 1) * ((nc - 1) * u + 1) > 1_048_576:
        raise ValueError("Reduce the network to at most 1048576 samples")
    if type(tolerance) not in (float, int) or not np.isfinite(tolerance) or tolerance < 0:
        raise ValueError("Use a finite nonnegative crossing tolerance")
    x, y = parameters(u_knots, nc), parameters(v_knots, nr)
    rows = [rail(r, x) for r in rows]
    columns = [rail(c, y) for c in columns]
    a = np.stack([r(x) for r in rows])
    b = np.stack([c(y) for c in columns], axis=1)
    distances = np.linalg.norm(a - b, axis=2)
    if distances.max() > tolerance:
        i, j = np.unravel_index(distances.argmax(), distances.shape)
        raise ValueError(f"Row {i} and column {j} miss by {distances[i, j]:.9g}. Check parameters and direction")

    def samples(knots, steps):
        return np.r_[np.linspace(knots[:-1], knots[1:], steps, endpoint=False, axis=1).ravel(), 1.]

    s, t = samples(x, u), samples(y, v)
    wx, wy = Spline(x, np.eye(nc))(s), Spline(y, np.eye(nr))(t)
    # Sum the two curve skins, subtracting their common interpolated
    # intersection grid once. Average only roundoff-sized crossing offsets.
    grid = np.einsum("ijc,sj->isc", (a + b) * .5, wx)
    skin = np.stack([r(s) for r in rows]) - grid
    p = np.einsum("ti,isc->tsc", wy, skin)
    p += np.einsum("sj,jtc->tsc", wx, np.stack([c(t) for c in columns]))
    if not np.isfinite(p).all():
        raise ValueError("Non-finite network coordinates")
    # Test both diagonals. A reversed triangle indicates a folded or collapsed cell.
    du, dv = np.diff(p, axis=1), np.diff(p, axis=0)
    for l, r in [(dv[:, :-1], dv[:, 1:]), (dv[:, 1:], dv[:, :-1])]:
        n0, n1 = np.cross(du[:-1], l), np.cross(du[1:], r)
        if (np.einsum("...i,...i->...", n0, n1) <= 0).any():
            raise ValueError("Folded network cell. Check the order, spacing and curvature of the rails")
    faces = quads(np.arange(len(t) * len(s)).reshape(len(t), len(s)))
    return p.reshape(-1, 3), faces.tolist()
