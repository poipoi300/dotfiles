# SPDX-License-Identifier: GPL-2.0-or-later
"""Small dense landmark systems with exact pins and bounded geometric relations."""

from itertools import pairwise

import numpy as np

from .geometry import integer, points
from .projection import Projection, check_views


def _distance(p):
    return np.linalg.norm(p[1] - p[0])


def _angle(p):
    a, b = p[0] - p[1], p[2] - p[1]
    if min(np.linalg.norm(a), np.linalg.norm(b)) < 1.0e-12:
        raise ValueError("An angle needs distinct endpoints")
    return np.arctan2(np.linalg.norm(np.cross(a, b)), np.dot(a, b))


def _perimeter(p):
    return np.linalg.norm(p - np.roll(p, 1, axis=0), axis=1).sum()


def _ratio(p):
    denom = _distance(p[2:])
    if denom <= 1.0e-12:
        raise ValueError("Ratio has a zero denominator")
    return _distance(p[:2]) / denom


def _real(x):
    if type(x) not in (int, float) or not np.isfinite(x):
        raise ValueError("Expected a finite measurement")
    return float(x)


def relation(kind, points, *, value=None, minimum=None, maximum=None, normal=None, offset=0.0, weight=1.0):
    """Construct a constraint over named landmarks. No built-in body proportions."""
    weight = _real(weight)
    if weight <= 0:
        raise ValueError("Constraint weight must be positive")
    if kind in ("plane", "symmetry"):
        if len(points) != (2 if kind == "symmetry" else 1):
            raise ValueError("Use a point for a plane or a pair for reflection")
        n = np.asarray(normal, float)
        if n.shape != (3,) or not np.isfinite(n).all() or np.linalg.norm(n) < 1.0e-12:
            raise ValueError("A plane needs a nonzero normal")
        if any(v is not None for v in (value, minimum, maximum)):
            raise ValueError("A plane or reflection is defined using normal and offset")
        n = n / np.linalg.norm(n)
        offset = _real(offset)

        def project(p):
            distance = p[0] @ n - offset
            return np.array([distance]) if kind == "plane" else p[1] - p[0] + 2 * n * distance

        return lambda p: weight * project(p)
    if normal is not None or offset != 0:
        raise ValueError("normal and offset are for planes and symmetry")
    if kind == "fraction":
        if len(points) != 3 or minimum is not None or maximum is not None:
            raise ValueError("Use fraction with [start, intermediate, end] and a value in [0,1]")
        fraction = _real(value)
        if not 0 <= fraction <= 1:
            raise ValueError("Use a fraction in [0,1]")
        return lambda p: weight * (p[1] - ((1 - fraction) * p[0] + fraction * p[2]))
    if kind not in ("angle", "distance", "ratio", "perimeter"):
        raise ValueError(f"Unknown constraint {kind}")
    count, measure = {
        "angle": (3, _angle),
        "distance": (2, _distance),
        "ratio": (4, _ratio),
        "perimeter": (None, _perimeter),
    }[kind]
    if (count and len(points) != count) or (not count and len(points) < 3):
        raise ValueError(f"Invalid landmark count for {kind}")
    original = measure(points)
    factor = 1.0
    if kind == "angle":
        factor = min(np.linalg.norm(points[1] - points[0]), np.linalg.norm(points[1] - points[2]))
    if kind == "ratio":
        factor = _distance(points[2:])

    def units(x):
        n = _real(x)
        if n < 0 or (kind == "angle" and n > 180):
            raise ValueError("Invalid measurement range")
        return np.radians(n) if kind == "angle" else n

    if minimum is not None or maximum is not None:
        if value is not None:
            raise ValueError("Choose a target or an interval")
        lo = units(minimum) if minimum is not None else 0.0
        hi = units(maximum) if maximum is not None else np.inf
        if lo > hi:
            raise ValueError("Minimum exceeds maximum")
    else:
        lo = hi = original if value is None or value == "rest" else units(value)

    def residual(p):
        x = measure(p)
        return np.array([(x - np.clip(x, lo, hi)) * factor * weight])

    return residual


def _condition(before, x, keys, fixed, samples, noise=0.03):
    """Condition a covariance estimated from corresponding examples.

    Differences are relative to the input (the default identity). The
    conditional covariance gives the minimum-Mahalanobis update direction
    for underdetermined measurements. Keep a full-rank residual for details
    absent from the examples.
    """
    if not 2 <= len(samples) <= 2048 or not 0 < _real(noise) <= 1:
        raise ValueError("A prior needs 2..2048 aligned samples and noise in (0,1]")
    if len(keys) > 128:
        raise ValueError("Use at most 128 landmarks with an example prior")
    rows = []
    for sample in samples:
        if set(sample) != set(keys):
            raise ValueError("Each prior sample must have the same landmark names")
        rows.append(points([sample[key] for key in keys]).ravel())
    delta = np.asarray(rows)
    delta -= delta.mean(axis=0)
    spread = np.linalg.norm(delta)
    if spread < 1.0e-12:
        raise ValueError("All prior samples coincide")
    scaled = delta * (np.sqrt(delta.shape[1]) / spread)
    covariance = scaled.T @ scaled + np.eye(delta.shape[1]) * noise**2
    observed = np.repeat(fixed, 3)
    free = ~observed
    conditional = covariance[np.ix_(free, free)]
    if observed.any() and free.any():
        cross = covariance[np.ix_(observed, free)]
        gain = np.linalg.solve(covariance[np.ix_(observed, observed)], cross).T
        x[~fixed] += (gain @ (x[fixed] - before[fixed]).ravel()).reshape(-1, 3)
        conditional -= gain @ cross
    return np.linalg.cholesky(conditional)


def _seed_bend(before, x, indices, fixed, pole):
    """Find the intersection circle of two length spheres at a fixed reach.

    A straight chain has no first-order derivative perpendicular to its
    axis. Initialize the flexion plane using the rest shape or a pole.
    """
    a, i, b = indices
    if fixed[i] or not (fixed[a] and fixed[b]):
        return
    axis = x[b] - x[a]
    reach = np.linalg.norm(axis)
    u, v = np.linalg.norm(before[[a, b]] - before[i], axis=1)
    if not abs(u - v) < reach < u + v:
        return
    axis /= reach
    along = (reach**2 + u**2 - v**2) / (2 * reach)
    direction = (before[i] if pole is None else points([pole])[0]) - x[a]
    normal = direction - axis * np.dot(direction, axis)
    if np.linalg.norm(normal) < 1.0e-10 * u:
        if pole is not None:
            raise ValueError("Chain pole must be off the reach axis")
        guide = np.eye(3)[np.argmin(abs(axis))]
        normal = guide - axis * np.dot(guide, axis)
    x[i] = x[a] + axis * along + np.sqrt(max(0.0, u * u - along * along)) * normal / np.linalg.norm(normal)


def solve_points(
    landmarks,
    *,
    pins=(),
    targets=None,
    constraints=(),
    chains=(),
    views=(),
    lock_depth=False,
    prior=None,
    tolerance=1.0e-5,
    iterations=60,
):
    """Damped Gauss-Newton on local residual blocks. Jacobians touch only participating points."""
    integer(iterations, 1, 250)
    if _real(tolerance) <= 0:
        raise ValueError("Specify a positive tolerance")
    if not isinstance(landmarks, dict) or not 0 < len(landmarks) <= 512:
        raise ValueError("Expected 1..512 named landmarks")
    keys = list(landmarks)
    ids = {k: i for i, k in enumerate(keys)}
    before = points(list(landmarks.values()))
    x = before.copy()
    fixed = np.zeros(len(x), bool)
    for name in pins:
        fixed[ids[name]] = True
    for name, target in (targets or {}).items():
        i = ids[name]
        p = points([target])[0]
        if fixed[i] and not np.array_equal(x[i], p):
            raise ValueError(f"Conflicting pin and target for {name}")
        x[i] = p
        fixed[i] = True
    basis = _condition(before, x, keys, fixed, **prior) if prior is not None else None
    rules = list(constraints)
    for chain in chains:
        if not isinstance(chain, dict) or set(chain) - {"points", "minimum_angle", "maximum_angle", "pole"}:
            raise ValueError("A chain needs named points and optional joint angle limits")
        names = chain["points"]
        if len(names) < 2 or len(set(names)) != len(names):
            raise ValueError("Use a chain of distinct landmarks")
        rules.extend({"kind": "distance", "points": [a, b]} for a, b in pairwise(names))
        if "pole" in chain and len(names) != 3:
            raise ValueError("Use a pole on a two-link chain")
        if len(names) == 3:
            _seed_bend(before, x, [ids[key] for key in names], fixed, chain.get("pole"))
        if "minimum_angle" in chain or "maximum_angle" in chain:
            rules.extend(
                {
                    "kind": "angle",
                    "points": names[i : i + 3],
                    "minimum": chain.get("minimum_angle"),
                    "maximum": chain.get("maximum_angle"),
                }
                for i in range(len(names) - 2)
            )
    terms = []
    for spec in rules:
        spec = dict(spec)
        block = np.array([ids[k] for k in spec.pop("points")], int)
        fn = relation(points=before[block], **spec)
        terms.append((block, fn, None))
    extent = max(1.0e-6, np.linalg.norm(np.ptp(before, axis=0)))
    projections = []
    observations = []
    if type(lock_depth) is not bool or (lock_depth and len(views) != 1):
        raise ValueError("Use lock_depth=true for exactly one calibrated view")
    for view in views:
        if set(view) - {"matrix", "camera", "frame", "points", "pixels", "size", "weight", "aspect"}:
            raise ValueError("Use shape match for image masks or supply named image points")
        if ("pixels" in view) == ("points" in view):
            raise ValueError("Supply normalized points or pixels with image size")
        size = None
        aspect = view.get("aspect")
        if "pixels" in view or "size" in view:
            size = np.asarray(view.get("size"), dtype=float)
            if (size.shape != (2,) or not np.isfinite(size).all() or min(size) < 2
                    or "aspect" in view):
                raise ValueError("Use size [width, height] in pixels without an aspect override")
            aspect = size[0] / size[1]
        projection = Projection.from_view(view, aspect)
        projections.append(projection)
        weight = _real(view.get("weight", 1.0))
        samples = view.get("pixels", view.get("points"))
        if weight <= 0 or not isinstance(samples, dict) or not samples:
            raise ValueError("Empty or invalid reference observation")
        for key, xy in samples.items():
            if key not in ids:
                raise ValueError(f"Unknown landmark {key}")
            uv = points([xy], columns=2)[0]
            if "pixels" in view:
                uv /= size
            # Convert normalized image residuals to scene units even for
            # a single landmark, whose point-cloud diameter would be zero.
            index = ids[key]
            _, gradient = projection.project(before[[index]], derivative=True)
            scale = weight * np.sqrt(2.0) / np.linalg.norm(gradient)

            def observation(p, camera=projection, target=uv, mult=scale):
                return mult * (camera.project(p)[0] - target)

            def derivative(p, camera=projection, mult=scale):
                return mult * camera.project(p, derivative=True)[1][0]

            terms.append((np.array([index]), observation, derivative))
            observations.append((projection, index, uv, size))
            if lock_depth:
                axis = projection.depth_axis()

                def depth(p, normal=axis, origin=before[index]):
                    return (p - origin) @ normal

                def depth_gradient(p, normal=axis):
                    return normal[None, :]

                terms.append((np.array([index]), depth, depth_gradient))
    if views and not lock_depth:
        check_views(projections, before.mean(0))
    if not terms and not targets:
        raise ValueError("No measurements or targets")
    free = np.flatnonzero(~fixed)
    cols = {index: 3 * k for k, index in enumerate(free)}
    eps = extent * 1.0e-6

    def evaluate(q, differentiate=False):
        residuals = []
        blocks = []
        for indices, fn, analytic in terms:
            p = q[indices]
            y = fn(p)
            residuals.append(y)
            if differentiate:
                jac = np.zeros((len(y), len(free) * 3))
                for j, idx in enumerate(indices):
                    if idx not in cols:
                        continue
                    if analytic is not None:
                        jac[:, cols[idx] : cols[idx] + 3] = analytic(p)
                        continue
                    for k in range(3):
                        plus = p.copy()
                        minus = p.copy()
                        plus[j, k] += eps
                        minus[j, k] -= eps
                        jac[:, cols[idx] + k] += (fn(plus) - fn(minus)) / (2 * eps)
                blocks.append(jac)
        residual = np.concatenate(residuals) if residuals else np.zeros(1)
        if not np.isfinite(residual).all():
            raise ValueError("Non-finite constraint error")
        return residual, np.vstack(blocks) if blocks else None

    damping = 1.0e-5
    initial = float(np.max(abs(evaluate(x)[0])))
    for step in range(iterations + 1):
        r, j = evaluate(x, True)
        error = float(np.max(np.abs(r)))
        if error <= tolerance:
            break
        if step == iterations or not len(free) or damping > 1.0e9:
            raise ValueError(
                f"Measurements conflict or did not converge. Residual {error:g} exceeds {tolerance:g}"
            )
        if basis is not None:
            j = j @ basis
        delta = np.linalg.solve(j.T @ j + np.eye(j.shape[1]) * damping, -j.T @ r)
        if basis is not None:
            delta = basis @ delta
        candidate = x.copy()
        candidate[free] += delta.reshape(-1, 3)
        try:
            trial = evaluate(candidate)[0]
        except ValueError:
            damping *= 8
            continue
        if trial @ trial < r @ r:
            x = candidate
            damping = max(damping * 0.3, 1.0e-10)
        else:
            damping *= 8
    offsets = [(camera.project(x[[i]])[0] - uv, size) for camera, i, uv, size in observations]
    uv_error = max((float(np.linalg.norm(d)) for d, _ in offsets), default=None)
    pixel_error = max((float(np.linalg.norm(d * s)) for d, s in offsets if s is not None), default=None)
    return x, {
        "iterations": step,
        "max_image_error_uv": uv_error,
        "max_image_error_px": pixel_error,
        "depth_locked": lock_depth,
        "initial_error": initial,
        "max_error": error,
        "relations": len(terms),
        "landmarks": dict(zip(keys, x.tolist())),
    }


def solve(
    objects,
    landmarks,
    radius,
    *,
    thickness=(),
    strict=True,
    core_radius=0.0,
    preview=False,
    allow_existing_contacts=False,
    check_pairs=(),
    followers=(),
    armatures=(),
    tolerance_px=None,
    **options,
):
    """Resolve surface anchors, solve their positions, then fit all meshes in one transaction."""
    from .deform import Batch
    from .geometry import LandmarkField
    from .landmarks import fit_samples, measured, resolve

    if not isinstance(landmarks, dict) or not 0 < len(landmarks) <= 512:
        raise ValueError("Expected 1..512 named landmarks")
    batch = Batch(objects, allow_keys=True)
    views = options.get("views", ())
    coords, samples = resolve(batch, landmarks, views)
    target, stats = solve_points(coords, **options)
    field = LandmarkField(list(coords.values()), target, radius, core_radius=core_radius)
    fit_samples(field, coords, samples, target)
    minimum = batch.apply(field)
    if thickness:
        batch.protect(field.centers, radius)
    layers = batch.layers(thickness)
    stats.update(measured(field, coords, samples, views, tolerance_px))
    return (
        batch.commit(
            strict or bool(layers),
            preview=preview,
            allow_existing_contacts=allow_existing_contacts,
            check_pairs=check_pairs,
            followers=followers,
            armatures=armatures,
        )
        | stats
        | {"minimum_sampled_determinant": minimum, "thickness": layers}
    )
