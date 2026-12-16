# SPDX-License-Identifier: GPL-2.0-or-later
"""Array geometry. No Blender, file, model, training data or plug-in dependencies."""

import numpy as np

try:
    from mathutils.geometry import radial_field as _native_field
except ImportError:  # Standalone NumPy scripts and older embedded runtimes.
    _native_field = None


def points(values, columns=3, minimum=1):
    a = np.asarray(values, dtype=float)
    if a.ndim != 2 or a.shape[1] != columns or len(a) < minimum or not np.isfinite(a).all():
        raise ValueError(f"Expected at least {minimum} rows of {columns} finite coordinates")
    return a


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"Expected integer in [{low},{high}]")
    return value


def profile(keys, t):
    """Shape-preserving cubic interpolation along a shared, nonuniform axis."""
    data = np.asarray(keys, dtype=float)
    if data.ndim != 2 or data.shape[1] < 2 or len(data) < 2 or not np.isfinite(data).all():
        raise ValueError("Expected at least two finite [t, value, ...] rows")
    x, y = data[:, 0], data[:, 1:]
    h = np.diff(x)[:, None]
    if np.min(h) <= 0:
        raise ValueError("Section coordinates must increase strictly")
    d = np.diff(y, axis=0) / h
    slope = np.zeros_like(y)
    slope[0], slope[-1] = d[0], d[-1]
    # Weighted harmonic mean of adjacent secants. Keep zero slope at extrema.
    a, b = 2 * h[1:] + h[:-1], h[1:] + 2 * h[:-1]
    np.divide((a + b) * d[:-1] * d[1:], a * d[1:] + b * d[:-1], out=slope[1:-1], where=d[:-1] * d[1:] > 0)
    t = np.clip(np.asarray(t, dtype=float), x[0], x[-1])
    j = np.clip(x.searchsorted(t, side="right") - 1, 0, len(x) - 2)
    u = (t - x[j])[..., None] / h[j]
    return (
        y[j]
        + (y[j + 1] - y[j]) * (u * u * (3 - 2 * u))
        + h[j] * u * (1 - u) * ((1 - u) * slope[j] - u * slope[j + 1])
    )


def quads(rows, wrap=False):
    """Join rows of vertex indices while preserving correspondence."""
    a = np.asarray(rows)
    if a.ndim != 2 or min(a.shape) < 2:
        raise ValueError("Expected two or more equal-length boundary rows")
    if wrap:
        a = np.column_stack((a, a[:, 0]))
    return np.stack([a[:-1, :-1], a[:-1, 1:], a[1:, 1:], a[1:, :-1]], axis=-1).reshape(-1, 4)


CAP_THRESHOLD = 64


def loft(sections, segments=64, steps=6, exponent=2.0, cap="auto", *, error=None):
    """[Z, X radius, front Y, back Y, optional X centre] stations."""
    integer(segments, 4, 2048)
    integer(steps, 1, 256)
    if not 0.6 <= exponent <= 8 or (type(cap) is not bool and cap not in ("quads", "auto")):
        raise ValueError("Use exponent 0.6..8 and cap true, false, auto or quads")
    if cap == "auto":
        cap = "quads" if segments >= CAP_THRESHOLD and segments % 2 == 0 and exponent > 1 else True
    if cap == "quads" and (segments % 2 or exponent < 1):
        raise ValueError("Quad caps require even segments and a convex section (exponent at least 1)")
    s = np.array(sections, dtype=float)
    if s.ndim != 2 or s.shape[1] not in (4, 5) or len(s) < 2:
        raise ValueError("Expected at least two sections [z,rx,ymin,ymax,optional cx]")
    if np.any(s[:, 1] <= 0) or np.any(s[:, 3] <= s[:, 2]):
        raise ValueError("Section widths and depths must be positive")
    if segments * ((len(s) - 1) * steps + 1) > 2_000_000:
        raise ValueError("Loft exceeds two million vertices")
    # Interpolate half-depth instead of independent limits, preserving positive thickness.
    s[:, 2:4] = np.column_stack([(s[:, 2] + s[:, 3]) / 2, (s[:, 3] - s[:, 2]) / 2])
    z = np.r_[np.linspace(s[:-1, 0], s[1:, 0], steps, endpoint=False).T.ravel(), s[-1, 0]]
    theta = np.arange(segments) * 2 * np.pi / segments
    x, y = np.sin(theta), -np.cos(theta)
    radius = (abs(x) ** exponent + abs(y) ** exponent) ** (-1 / exponent)

    def evaluate(z):
        p = profile(s, z)
        center = p[:, 3:4] if p.shape[1] == 4 else 0.0
        grid = np.stack(
            [
                center + x * radius * p[:, 0:1],
                p[:, 1:2] + y * radius * p[:, 2:3],
                np.broadcast_to(z[:, None], (len(z), segments)),
            ],
            axis=-1,
        )
        return grid

    if error is not None:
        from .interpolation import refine

        z = refine(evaluate, z, error, segments)
    grid = evaluate(z)
    ids = np.arange(grid.size // 3).reshape(-1, segments)
    faces = quads(ids, True).tolist()
    if cap:
        faces.extend([ids[0, ::-1].tolist(), ids[-1].tolist()])
    if cap == "quads":
        return quad_caps(grid.reshape(-1, 3), faces)
    return grid.reshape(-1, 3), faces


class Coons:
    """One four-rail surface for regular grids and arbitrary parameter samples."""

    def __init__(self, bottom, top, left, right):
        def rail(edge):
            e = points(edge, minimum=2)
            t = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(e, axis=0), axis=1))]
            if t[-1] <= 0:
                raise ValueError("Expected a nonzero boundary length")
            return np.column_stack([t / t[-1], e])

        self.edges = [rail(e) for e in (bottom, top, left, right)]
        b, t, l, r = self.edges
        self.ends = np.stack([b[0, 1:], b[-1, 1:], t[0, 1:], t[-1, 1:]])
        if not np.allclose(self.ends, [l[0, 1:], r[0, 1:], l[-1, 1:], r[-1, 1:]], rtol=0, atol=1.0e-8):
            raise ValueError("Corners disagree. Both rows run left to right, columns bottom to top.")

    def __call__(self, u, v):
        b, t, l, r = [profile(edge, s) for edge, s in zip(self.edges, (u, u, v, v))]
        x, y = np.asarray(u)[..., None], np.asarray(v)[..., None]
        a, c, d, e = self.ends
        bilinear = ((1 - x) * a + x * c) * (1 - y) + ((1 - x) * d + x * e) * y
        return b * (1 - y) + t * y + l * (1 - x) + r * x - bilinear


def patch(bottom, top, left, right, u=16, v=16):
    """Coons patch through four piecewise cubic boundary curves."""
    integer(u, 1, 1024)
    integer(v, 1, 1024)
    surface = Coons(bottom, top, left, right)
    p = surface(np.linspace(0, 1, u + 1)[None, :], np.linspace(0, 1, v + 1)[:, None])
    return p.reshape(-1, 3), quads(np.arange(p.size // 3).reshape(v + 1, u + 1)).tolist()


class LandmarkField:
    """C2 field with exact targets and pins, optionally translating disjoint rigid cores."""

    def __init__(self, source, target, radius, pins=(), mirror=False, *, core_radius=0.0):
        if type(mirror) is not bool:
            raise TypeError("mirror must be a boolean")
        src, dst = points(source), points(target)
        if len(src) != len(dst) or not np.isfinite(radius) or radius <= 0:
            raise ValueError("Supply corresponding landmarks and a positive radius")
        if len(pins):
            src, dst = np.vstack([src, points(pins)]), np.vstack([dst, points(pins)])
        if mirror:
            reflect = np.array([-1.0, 1.0, 1.0])
            src, dst = np.vstack([src, src * reflect]), np.vstack([dst, dst * reflect])
        if isinstance(core_radius, bool) or not 0 <= core_radius < radius:
            raise ValueError("Expected 0 <= core_radius < radius")
        self.radius = float(radius)
        self.core_radius = float(core_radius)
        self.centers, ix, inv = np.unique(src, axis=0, return_index=True, return_inverse=True)
        if len(ix) > 512:
            raise ValueError("Use at most 512 independent landmarks")
        if not np.allclose(dst[ix][inv.reshape(-1)], dst, atol=1.0e-10, rtol=0):
            raise ValueError("Conflicting landmark targets, pins or symmetry")
        if self.core_radius:
            distances = np.linalg.norm(self.centers[:, None] - self.centers, axis=2)
            np.fill_diagonal(distances, np.inf)
            if np.any(distances <= 2 * self.core_radius):
                raise ValueError("Rigid cores must be disjoint, including pins and mirrors")
            self.coefficients = dst[ix] - self.centers
            return
        a = self.kernel(self.centers)
        if np.linalg.cond(a) > 1.0e10:
            raise ValueError("Unstable landmarks. Separate close points or reduce radius.")
        self.coefficients = np.linalg.solve(a, dst[ix] - self.centers)

    def _weights(self, delta, derivative=False):
        d = np.linalg.norm(delta, axis=2)
        if not self.core_radius:
            r = d / self.radius
            v = np.maximum(1 - r, 0.0)
            weights = v**4 * (1 + 4 * r)
            if derivative:
                return (-20 / self.radius**2 * v**3)[:, :, None] * delta
            return weights

        width = self.radius - self.core_radius
        t = np.clip((d - self.core_radius) / width, 0, 1)
        v = 1 - t
        inside = t <= 1e-12
        fade = np.where(inside, 1, t**3 * (10 - 15 * t + 6 * t**2))
        odds = v**3 * (10 - 15 * v + 6 * v**2) / fade
        denom = 1 + odds.sum(axis=1, keepdims=True)
        weights = odds / denom
        fixed = inside.any(axis=1)
        if not derivative:
            weights[fixed] = inside[fixed]
            return weights
        slope = -30 * t**2 * v**2 / (np.where(inside, 1, d) * width * fade**2)
        grad = slope[:, :, None] * delta
        result = (grad - weights[:, :, None] * grad.sum(axis=1, keepdims=True)) / denom[:, :, None]
        result[fixed] = 0
        return result

    def kernel(self, xyz):
        return self._weights(xyz[:, None] - self.centers)

    def _evaluate(self, xyz, derivative):
        xyz = points(xyz)
        if _native_field is not None:
            data = _native_field(
                np.ascontiguousarray(xyz),
                np.ascontiguousarray(self.centers),
                np.ascontiguousarray(self.coefficients, dtype=float),
                self.radius,
                self.core_radius,
                derivative,
            )
            return np.frombuffer(data, dtype=float).reshape((-1, 3, 3) if derivative else (-1, 3)).copy()
        result = np.empty((len(xyz), 3, 3)) if derivative else xyz.copy()
        block = max(1, 131072 // len(self.centers))
        for i in range(0, len(xyz), block):
            rows = slice(i, i + block)
            delta = xyz[rows, None] - self.centers
            if derivative:
                g = self._weights(delta, True)
                result[rows] = np.eye(3) + np.einsum("njk,ji->nik", g, self.coefficients)
            else:
                result[rows] += self._weights(delta) @ self.coefficients
        return result

    def __call__(self, xyz):
        return self._evaluate(xyz, False)

    def jacobian(self, xyz):
        """Return spatial derivatives in row-major output-by-input order."""
        return self._evaluate(xyz, True)

    def check_centers(self):
        length = np.linalg.norm(self.coefficients, axis=1, keepdims=True)
        direction = self.coefficients / np.maximum(length, 1.0e-30)
        # Sample peak slope even if no mesh vertex lies in the falloff.
        peak = (self.radius + self.core_radius) / 2 if self.core_radius else self.radius / 4
        return self.min_determinant(
            np.concatenate([self.centers, self.centers + direction * peak, self.centers - direction * peak])
        )

    def min_determinant(self, xyz):
        return float(np.linalg.det(self.jacobian(xyz)).min())


def blend(
    start,
    end,
    before=None,
    after=None,
    steps=12,
    tension=1.0,
    closed=False,
    *,
    continuity="G1",
    before2=None,
    after2=None,
    error=None,
):
    """Join rails, optionally matching transverse curvature and refining locally."""
    from .interpolation import Strip, refine

    integer(steps, 1, 512)
    strip = Strip(start, end, before, after, before2, after2, continuity, tension)
    n = len(strip.start)
    if type(closed) is not bool or (closed and n < 3) or n * (steps + 1) > 2_000_000:
        raise ValueError("Invalid strip resolution or closure")
    t = np.linspace(0.0, 1.0, steps + 1)
    if error is not None:
        t = refine(strip.evaluate, t, error, n)
    grid = strip.evaluate(t)
    ids = np.arange(len(t) * n).reshape(-1, n)
    return grid.reshape(-1, 3), quads(ids, closed).tolist()


def _quad_grid(ring, ids, offset):
    """Harmonic extension onto the regular grid with the given oriented perimeter."""
    # Arrange opposing sides with equal edge counts. For 4m+2 loops the
    # vertical sides have one more edge than the horizontal sides.
    columns = len(ids) // 4
    rows = len(ids) // 2 - columns
    grid = np.zeros((rows + 1, columns + 1), dtype=np.int64)
    edge = np.arange(grid.size).reshape(grid.shape)
    order = np.r_[edge[0, :-1], edge[:-1, -1], edge[-1, :0:-1], edge[:0:-1, 0]]
    grid.flat[order] = ids
    shape = (rows - 1, columns - 1)
    grid[1:-1, 1:-1] = np.arange(offset, offset + np.prod(shape)).reshape(shape)
    p = np.zeros((*grid.shape, 3))
    p.reshape(-1, 3)[order] = ring
    rhs = p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:]

    # The discrete sine basis diagonalizes the Dirichlet grid Laplacian.
    def basis(size):
        t = np.arange(1, size)
        return np.sin(np.pi / size * np.outer(t, t)) * np.sqrt(2 / size), 2 - 2 * np.cos(np.pi / size * t)

    a, y = basis(rows)
    b, x = basis(columns)
    interior = (a @ rhs.transpose(2, 0, 1) @ b) / (y[:, None] + x[None, :])
    return (a @ interior @ b).transpose(1, 2, 0).reshape(-1, 3), quads(grid)


def quad_caps(xyz, faces):
    """Close convex even loops with quads, bounding the size of the regular grid."""
    xyz = points(xyz, minimum=4)
    extra, result = [], []
    for face in faces:
        if len(face) == 4:
            result.append(face)
            continue
        if len(face) < 4 or len(face) % 2:
            raise ValueError("Quad caps require even loops of at least four vertices")
        ids = list(face)
        if any(not isinstance(i, (int, np.integer)) or not 0 <= i < len(xyz) for i in ids):
            raise ValueError("Cap indices must refer to supplied vertices")
        if len(set(ids)) != len(ids):
            raise ValueError("Use a simple loop without repeated cap vertices")
        ring = xyz[ids]
        center = np.mean(ring, axis=0)
        # Bound the dense solve at 63 x 63 unknowns. A reduction strip on very
        # large perimeters keeps memory linear in the original boundary length.
        while len(ids) > 256:
            groups = len(ids) // 4
            keep = list(range(0, groups * 4, 2)) + list(range(groups * 4, len(ids)))
            ring = center + 0.56 * (ring[keep] - center)
            start = len(xyz) + len(extra)
            extra.extend(ring)
            inner = list(range(start, start + len(ring)))
            outer, inside = ids + [ids[0]], inner + [inner[0]]
            for k in range(groups):
                a, b, c, d, e = outer[4 * k : 4 * k + 5]
                l, m, r = inside[2 * k : 2 * k + 3]
                result.extend([[a, b, m, l], [b, c, d, m], [d, e, r, m]])
            if len(ids) % 4:
                for i in (-3, -2):
                    result.append([outer[i], outer[i + 1], inside[i + 1], inside[i]])
            # Separate consecutive reduction bands with a strip of regular quads.
            ring = center + 0.8 * (ring - center)
            start = len(xyz) + len(extra)
            extra.extend(ring)
            ids = list(range(start, start + len(ring)))
            result.extend(quads([inner, ids], True).tolist())
        interior, cap = _quad_grid(ring, ids, len(xyz) + len(extra))
        extra.extend(interior)
        result.extend(cap.tolist())
    return (np.vstack([xyz, extra]) if extra else xyz), result


def fair(xyz, faces, weights, passes=8):
    """Local, weighted Laplacian fairing. A zero weight pins a vertex."""
    integer(passes, 1, 100)
    p = points(xyz).copy()
    w = np.asarray(weights, dtype=float)
    if w.shape != (len(p),) or not np.isfinite(w).all() or w.min() < 0 or w.max() > 1:
        raise ValueError("Expected one weight in [0,1] per vertex")
    # One oriented half-edge per side on the closed, consistently wound quad cage.
    f = np.asarray(faces, dtype=int)
    src, dst = f.ravel(), np.roll(f, -1, axis=1).ravel()
    use = w[src] > 0
    src, dst = src[use], dst[use]
    scale = np.ones(len(src))
    scale *= w[src] / np.bincount(src, scale, minlength=len(p))[src]
    for _ in range(passes):
        for k in range(3):
            p[:, k] += np.bincount(src, (p[dst, k] - p[src, k]) * scale, minlength=len(p))
    return p
