# SPDX-License-Identifier: GPL-2.0-or-later
"""Local cubic surface measurements and a constrained, reduced-space least-squares solve."""

import numpy as np

from .geometry import points


def unit(v):
    a = points([v])[0]
    length = np.linalg.norm(a)
    if not np.isfinite(length) or not length:
        raise ValueError("Expected a nonzero direction")
    return a / length


def frame(axis):
    z = unit(axis)
    x = np.eye(3)[np.argmin(abs(z))]
    x = unit(x - z * (x @ z))
    return np.stack([x, np.cross(z, x), z])


def cubic(x, y):
    """Taylor basis. Coefficients are the derivatives, not monomial coefficients."""
    return np.stack(
        [
            np.ones_like(x),
            x,
            y,
            x * x / 2,
            x * y,
            y * y / 2,
            x**3 / 6,
            x * x * y / 2,
            x * y * y / 2,
            y**3 / 6,
        ],
        axis=-1,
    )


def stencil(offsets):
    """One scale-normalised, weighted cubic reconstruction per neighbourhood."""
    scale = np.linalg.norm(offsets, axis=-1).max(axis=1)
    if np.any(scale <= 0):
        raise ValueError("Coincident surface samples")
    x, y = (offsets / scale[:, None, None]).transpose(2, 0, 1)
    weights = np.exp(-1.5 * (x * x + y * y))
    a = cubic(x, y) * weights[..., None]
    left, s, right = np.linalg.svd(a, full_matrices=False)
    if s.shape[-1] < 10 or np.any(s[:, -1] < 1.0e-7 * s[:, 0]):
        raise ValueError("Insufficient independent points for a cubic fit. Widen the neighbourhood.")
    inverse = (right.transpose(0, 2, 1) / s[:, None]) @ left.transpose(0, 2, 1)
    order = np.array([1, 1, 2, 2, 2, 3, 3, 3, 3])
    return inverse[:, 1:] * weights[:, None] / (scale[:, None] ** order)[:, :, None]


def sections(jets):
    """Arc-length rates of signed section curvature in four directions."""
    x, y, xx, xy, yy, xxx, xxy, xyy, yyy = jets.T
    d = np.sqrt(0.5)
    p = np.stack([x, y, (x + y) * d, (x - y) * d])
    q = np.stack([xx, yy, (xx + yy) / 2 + xy, (xx + yy) / 2 - xy])
    r = np.stack([xxx, yyy, (xxx + 3 * xxy + 3 * xyy + yyy) * d / 2, (xxx - 3 * xxy + 3 * xyy - yyy) * d / 2])
    a = 1 + p * p
    return r / a**2 - 3 * p * q * q / a**3


def reflections(jets, views):
    """Hessians of the stripe coordinate dot(2 (V.N) N - V, stripe).

    Write N=m/|m|. Differentiate (m.m) f = 2 (V.m) (stripe.m)
    twice, so the derivatives also work with complex-step perturbations.
    """
    x, y, xx, xy, yy, xxx, xxy, xyy, yyy = jets.T
    zero = np.zeros_like(x)
    m = np.stack([-x, -y, zero + 1])
    first = (np.stack([-xx, -xy, zero]), np.stack([-xy, -yy, zero]))
    second = (np.stack([-xxx, -xxy, zero]), np.stack([-xxy, -xyy, zero]), np.stack([-xyy, -yyy, zero]))
    dot = lambda a, b: np.sum(a * b, axis=0)
    g = dot(m, m)
    dg = [2 * dot(m, v) for v in first]
    out = []
    for view, stripe in views:
        a, b = view @ m, stripe @ m
        f = 2 * a * b / g
        da = [view @ v for v in first]
        db = [stripe @ v for v in first]
        df = [(2 * (da[i] * b + a * db[i]) - f * dg[i]) / g for i in range(2)]
        for (i, j), v in zip(((0, 0), (0, 1), (1, 1)), second):
            ddg = 2 * (dot(m, v) + dot(first[i], first[j]))
            ddf = 2 * ((view @ v) * b + da[i] * db[j] + da[j] * db[i] + a * (stripe @ v))
            h = (ddf - ddg * f - dg[i] * df[j] - dg[j] * df[i]) / g
            out.append(h * (np.sqrt(2) if i != j else 1))
    return np.stack(out)


def normals(jets):
    m = np.column_stack([-jets[:, :2], np.ones(len(jets))])
    return m / np.sqrt((m * m).sum(axis=1, keepdims=True))


def feasible(matrix, targets):
    """A particular solution and orthonormal basis of all handle-preserving edits."""
    if not len(targets):
        return np.zeros(matrix.shape[1]), np.eye(matrix.shape[1])
    u, s, vh = np.linalg.svd(matrix, full_matrices=True)
    rank = np.count_nonzero(s > s[0] * 1.0e-10)
    initial = vh[:rank].T @ ((u[:, :rank].T @ targets) / s[:rank])
    if np.max(abs(matrix @ initial - targets)) > 1.0e-9:
        raise ValueError("Incompatible height, feature, boundary or symmetry constraints")
    return initial, vh[rank:].T


class Objective:
    """All derivative measurements use the same physical samples for the whole edit."""

    def __init__(self, indices, operator, weights, length, curvature, reflection, views, references):
        self.indices, self.operator = indices, operator
        self.weights = np.sqrt(weights / weights.sum())
        self.length, self.curvature, self.reflection = length, curvature, reflection
        self.views, self.references = views, references

    def jets(self, h):
        # Subtract the local constant to reduce cancellation. Stencils differentiate
        # an actual mesh, including sampling and taper effects on the trial field.
        result = []
        for i in range(0, len(self.indices), 128):
            block = slice(i, i + 128)
            values = h[self.indices[block]]
            result.append(self.operator[block] @ (values - values[:, :1]))
        return np.concatenate(result)

    def residual(self, jets):
        blocks = []
        if self.curvature:
            blocks.append(sections(jets) * (self.length**3 / 2) * self.weights)
        if self.reflection:
            norm = np.sqrt(3 * len(self.views) / self.reflection)
            blocks.append(reflections(jets, self.views) * (self.length**3 / norm) * self.weights)
        return np.vstack(blocks).T if blocks else np.empty((len(jets), 0))

    def measure(self, jets):
        def rms(field):
            return float(np.sqrt(np.mean(np.sum((field * self.weights) ** 2, axis=1))))

        result = {"variation_rms": rms(sections(jets)), "reflection_rms": rms(reflections(jets, self.views))}
        if self.references:
            ids, targets, weights = self.references
            dot = (normals(jets[ids]) * targets).sum(axis=1)
            angles = np.degrees(np.arccos(np.clip(dot, -1, 1)))
            result["normal_rms_degrees"] = float(np.sqrt(np.average(angles**2, weights=weights)))
        return result

    def evaluate(self, jets, delta, basis=None):
        residual = self.residual(jets) - self.target
        terms = [residual.ravel(), delta / np.sqrt(len(delta))]
        if self.references:
            ids, targets, weights = self.references
            scale = self.length * np.sqrt(weights / len(ids))
            terms.append(((normals(jets[ids]) - targets) * scale[:, None]).ravel())
        if basis is None:
            return np.concatenate(terms)

        # Only nine local variables regardless of the number of controls. Complex
        # steps avoid differencing nearly equal floating point highlight values.
        field, change = basis
        deriv = np.empty((*residual.shape, 9))
        if self.references:
            dn = np.empty((len(ids), 3, 2))
        for i in range(9):
            z = jets.astype(complex)
            z[:, i] += 1.0e-20j
            deriv[:, :, i] = self.residual(z).imag * 1.0e20
            if self.references and i < 2:
                dn[:, :, i] = normals(z[ids]).imag * 1.0e20 * scale[:, None]
        k = field.shape[1]
        jac = [(deriv @ change).reshape(-1, k), field / np.sqrt(len(delta))]
        if self.references:
            jac.append((dn @ change[ids, :2]).reshape(-1, k))
        return np.concatenate(terms), np.vstack(jac)

    def solve(self, height, seed, field, iterations, limit, detail):
        original = self.jets(height[:, None])[:, :, 0]
        self.target = self.residual(original) * detail
        current = original + self.jets(seed[:, None])[:, :, 0]
        before = self.measure(current)
        residual = self.evaluate(current, seed)
        history = [float(residual @ residual)]
        if field.shape[1]:
            change = self.jets(field)
            for _ in range(iterations):
                residual, jac = self.evaluate(current, seed, (field, change))
                # Damped Gauss-Newton in the null space of the hard constraints.
                a = jac.T @ jac
                damping = max(float(np.trace(a) / len(a)) * 1.0e-8, 1.0e-16)
                a.flat[:: len(a) + 1] += damping
                step = np.linalg.solve(a, -(jac.T @ residual))
                move = field @ step
                dj = change @ step
                for alpha in 0.5 ** np.arange(15):
                    trial = seed + alpha * move
                    if np.max(abs(trial)) > limit:
                        continue
                    candidate = current + alpha * dj
                    r = self.evaluate(candidate, trial)
                    cost = float(r @ r)
                    if cost < history[-1] * (1 - 1.0e-9):
                        seed, current = trial, candidate
                        history.append(cost)
                        break
                else:
                    break
        return seed, {"initial": self.measure(original), "constrained": before, "energy": history}
