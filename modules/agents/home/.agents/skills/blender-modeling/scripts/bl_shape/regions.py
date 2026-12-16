# SPDX-License-Identifier: GPL-2.0-or-later
"""Linear shape spaces on overlapping sets of corresponding vertices. NumPy only."""

import numpy as np

from .geometry import integer, points


def principal_modes(samples, components=None):
    """Sample-space PCA. A unit coefficient represents one sample standard deviation."""
    x = np.asarray(samples, dtype=float)
    if x.ndim != 3 or x.shape[2] != 3 or len(x) < 2 or not np.isfinite(x).all():
        raise ValueError("Supply at least two aligned coordinate arrays of the same shape")
    if components is not None:
        integer(components, 1, len(x) - 1)
    mean = x.mean(axis=0)
    centered = (x - mean).reshape(len(x), -1)
    # Diagonalize the small example Gram matrix, never the vertex covariance.
    values, vectors = np.linalg.eigh(centered @ centered.T)
    ids = np.flatnonzero(values > values[-1] * 1e-12)[::-1][:components]
    if len(ids) == 0:
        raise ValueError("No variation in this region")
    modes = centered.T @ vectors[:, ids] / np.sqrt(len(x) - 1)
    # Resolve the sign ambiguity of principal axes for reproducible controls.
    strongest = modes[np.abs(modes).argmax(axis=0), np.arange(len(ids))]
    modes *= np.sign(strongest)
    return mean, modes.reshape(*mean.shape, -1)


class RegionalModel:
    """Blend regional predictions. The weight left over below unity retains the reference."""

    def __init__(self, neutral, patches):
        neutral = points(neutral)
        count = sum(patch[3].shape[-1] for patch in patches)
        if count > 256 or neutral.size * (count + 1) > 32_000_000:
            raise ValueError("Reduce the number of modes or the fitted mesh resolution")
        self.modes = np.zeros((*neutral.shape, count))
        self.base = neutral.copy()
        self.blocks = []
        total = np.zeros(len(neutral))
        for ids, w, _, _ in patches:
            if (
                ids.ndim != 1
                or len(ids) == 0
                or len(np.unique(ids)) != len(ids)
                or ids.min() < 0
                or ids.max() >= len(total)
                or w.shape != ids.shape
                or not np.isfinite(w).all()
                or np.any(w < 0)
            ):
                raise ValueError("Invalid region weights or indices")
            total[ids] += w
        # With z = [1, coefficients], z^T Q z measures weighted disagreement
        # of local predictions with their shared prediction, including the rest shape.
        Q = np.zeros((count + 1, count + 1))
        start = 0
        for ids, w, base, modes in patches:
            if (
                base.shape != (len(ids), 3)
                or modes.shape[:2] != base.shape
                or not np.isfinite(base).all()
                or not np.isfinite(modes).all()
            ):
                raise ValueError("Non-finite or inconsistent region data")
            w = w / np.maximum(1, total[ids])
            stop = start + modes.shape[2]
            self.blocks.append(slice(start, stop))
            offset = base - neutral[ids]
            self.base[ids] += w[:, None] * offset
            self.modes[ids, :, start:stop] = w[:, None, None] * modes
            local = np.concatenate([offset[:, :, None], modes], axis=2)
            local = (np.sqrt(w)[:, None, None] * local).reshape(-1, 1 + stop - start)
            cols = np.r_[0, np.arange(start + 1, stop + 1)]
            Q[np.ix_(cols, cols)] += local.T @ local
            start = stop
        # Accumulate in blocks to bound temporary storage on dense models.
        for i in range(0, len(neutral), 4096):
            rows = slice(i, i + 4096)
            merged = np.concatenate([(self.base[rows] - neutral[rows])[:, :, None], self.modes[rows]], axis=2)
            merged = merged.reshape(-1, count + 1)
            Q -= merged.T @ merged
        self.disagreement = Q

    def evaluate(self, coefficients):
        return self.base + self.modes @ coefficients

    def solve(self, prior, observations, regularization, overlap, iterations):
        """Gauss-Newton with bounded line search on a shared parameter vector."""
        Q = overlap * self.disagreement
        x = prior.copy()

        def objective(values, residual):
            z = np.r_[1.0, values]
            return residual @ residual + regularization * np.sum((values - prior) ** 2) + z @ Q @ z

        for step in range(iterations + 1):
            error, J = observations(self.evaluate(x), self.modes)
            if step == iterations or len(x) == 0:
                break
            H = J.T @ J + Q[1:, 1:] + regularization * np.eye(len(x))
            rhs = -J.T @ error - Q[1:] @ np.r_[1.0, x] - regularization * (x - prior)
            update = np.linalg.lstsq(H, rhs, rcond=1e-10)[0]
            if np.linalg.norm(update) < 1e-10 * (1 + np.linalg.norm(x)):
                break
            old = objective(x, error)
            for fraction in 0.5 ** np.arange(12):
                candidate = x + fraction * update
                try:
                    next_error, _ = observations(self.evaluate(candidate), self.modes)
                except ValueError:
                    continue
                if objective(candidate, next_error) < old:
                    x = candidate
                    break
            else:
                break
        return x, step
