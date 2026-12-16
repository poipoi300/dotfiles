# SPDX-License-Identifier: GPL-2.0-or-later
"""Blender adapter for corresponding regional shape sets."""

import numpy as np
from mathutils import Euler

from .bindings import topology
from .deform import Batch
from .geometry import integer, points
from .measurements import targets_for, stored_lengths
from .regions import RegionalModel, principal_modes
from .surface import number


def patch(
    batch,
    state,
    *,
    group=None,
    examples=(),
    modes=(),
    components=None,
    coefficients=None,
    residual=None,
    translation=(0, 0, 0),
    rotation=(0, 0, 0),
    scale=1.0,
    pivot=None,
    weight=1.0,
):
    neutral = state.before
    weights = state.group_weights(group)
    ids = np.flatnonzero(weights > 0)
    if not len(ids):
        raise ValueError("Empty region")
    if not all(isinstance(refs, (list, tuple)) for refs in (examples, modes)):
        raise TypeError("Supply lists of mesh names for examples and modes")
    if (examples and modes) or (components is not None and not examples):
        raise ValueError("Choose aligned examples for PCA or explicit mode meshes")
    refs = examples or modes
    if len(refs) > 256 or len(refs) * len(neutral) * 3 > 32_000_000:
        raise ValueError("Supply a smaller list of corresponding examples")
    signature = topology(state.obj.data)

    def corresponding(ref):
        other = batch.reference(ref)
        if topology(other.obj.data) != signature:
            raise ValueError("Regional examples need corresponding vertex and polygon indices")
        return other.before[ids]

    arrays = [corresponding(ref) for ref in refs]
    base = neutral[ids]
    basis = np.empty((*base.shape, 0))
    if examples:
        base, basis = principal_modes(arrays, components)
    elif modes:
        basis = np.stack([v - base for v in arrays], axis=2)
    if residual is not None:
        if not isinstance(residual, (list, tuple)) or len(residual) != 2:
            raise ValueError("Supply residual as a pair of corresponding mesh names")
        # Preserve a fixed authored displacement independently of fitted coefficients.
        base = base + (corresponding(residual[1]) - corresponding(residual[0]))
    if coefficients is None:
        coefficients = np.zeros(basis.shape[2])
    prior = np.asarray(coefficients, dtype=float)
    if prior.shape != (basis.shape[2],) or not np.isfinite(prior).all():
        raise ValueError(f"Supply {basis.shape[2]} finite mode coefficients")
    center = (
        points([pivot])[0] if pivot is not None else np.average(neutral[ids], axis=0, weights=weights[ids])
    )
    transform = number(scale, "scale") * np.array(Euler(points([rotation])[0].tolist(), "XYZ").to_matrix())
    placed = (base - center) @ transform.T + center + points([translation])[0]
    return (ids, weights[ids] * number(weight, "region weight"), placed, transform @ basis), prior


def morph(
    name,
    regions,
    *,
    landmarks=(),
    targets=None,
    regularization=1e-10,
    overlap=0.0,
    iterations=20,
    tolerance=None,
    strict=True,
    thickness=(),
    **edit,
):
    """Fit vertex targets and actual length measurements in a shared regional basis."""
    if not isinstance(regions, list) or not 1 <= len(regions) <= 128:
        raise ValueError("Supply 1..128 regions")
    integer(iterations, 1, 100)
    number(regularization, "regularization", zero=True)
    number(overlap, "overlap", zero=True)
    if tolerance is not None:
        number(tolerance, "tolerance")
    batch = Batch([name], allow_keys=True)
    state = batch[name]
    patches, priors = zip(*(patch(batch, state, **spec) for spec in regions))
    model = RegionalModel(state.before, patches)
    controls = np.concatenate(priors)
    anchors = []
    for entry in landmarks:
        i = integer(entry["vertex"], 0, len(state.xyz) - 1)
        anchors.append((i, points([entry["target"]])[0], number(entry.get("weight", 1.0), "weight")))
    tapes, goal = targets_for(state, targets) if targets is not None else ([], np.empty(0))

    def observations(xyz, modes):
        r = []
        rows = []
        for index, p, w in anchors:
            r.extend((xyz[index] - p) * w)
            rows.extend(modes[index] * w)
        for tape, target in zip(tapes, goal):
            length, ids, grad = tape.measure(xyz)
            r.append(length - target)
            rows.append(np.einsum("ij,ijk->k", grad, modes[ids]))
        return np.array(r), np.asarray(rows).reshape(len(r), len(controls))

    if anchors or tapes or overlap:
        if not len(controls):
            raise ValueError("Supply modes or examples for the fitted regions")
        controls, steps = model.solve(
            controls,
            observations,
            regularization,
            overlap,
            iterations,
        )
    else:
        steps = 0
    state.xyz = model.evaluate(controls)
    state.stage()
    for index, _, _ in anchors:
        state.fixed[index] = True
    layers = batch.layers(thickness)
    lengths = stored_lengths(state, tapes)
    error = max([0.0, *abs(lengths - goal), *(np.linalg.norm(state.xyz[i] - p) for i, p, _ in anchors)])
    if tolerance is not None and error > tolerance:
        raise ValueError(f"Regional fit residual {error:g} exceeds {tolerance:g}")
    z = np.r_[1.0, controls]
    return batch.commit(strict or bool(layers), **edit) | {
        "thickness": layers,
        "coefficients": [controls[block].tolist() for block in model.blocks],
        "iterations": steps,
        "max_error": float(error),
        "lengths": dict(zip(targets or {}, lengths.tolist())),
        "overlap_energy": max(0.0, float(z @ model.disagreement @ z)),
    }
