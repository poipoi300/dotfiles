# SPDX-License-Identifier: GPL-2.0-or-later
"""Persistent material paths and plane sections. Lengths and gradients are in world space."""

import bpy
import numpy as np

from .bindings import Anchors, topology
from .deform import Batch, snapshot
from .geometry import LandmarkField, integer, points
from .sections import crossings, frame, trace_loops
from .surface import number


_TAPES = "_bl_shape_paths_v1"


def plane_path(xyz, tris, normal, height, near):
    values = xyz @ normal
    edges, i, j, t = crossings(values, tris, height)
    segments = (xyz[i] + (xyz[j] - xyz[i]) * t[:, None]).reshape(-1, 2, 3)
    loops, _ = trace_loops(edges, np.linalg.norm(segments[:, 1] - segments[:, 0], axis=1) > 1e-12)
    if not loops:
        raise ValueError("Measurement plane has no closed contour")
    candidates = []
    for loop in loops:
        a, b = np.array(loop).T
        span = values[b] - values[a]
        fraction = np.divide(height - values[a], span, out=np.zeros_like(span), where=a != b)
        anchors = Anchors(
            np.column_stack((a, b, b)), np.column_stack((1 - fraction, fraction, np.zeros_like(span)))
        )
        p = anchors.evaluate(xyz)
        if near is None:
            score = -np.linalg.norm(np.cross(p - p[0], np.roll(p, 1, axis=0) - p[0]).sum(axis=0))
        else:
            score = np.linalg.norm(p.mean(axis=0) - near)
        candidates.append((score, anchors))
    return min(candidates, key=lambda pair: pair[0])[1]


class Tape:
    def __init__(self, state, data):
        if topology(state.obj.data) != data["topology"]:
            raise ValueError("Measurement topology changed. Bind the path again")
        self.closed = data["closed"]
        self.tris = state.tris
        self.anchors = Anchors.read(data)
        self.normal = np.array(data["normal"]) if data["recut"] else None
        self.at = data.get("at")
        self.near = np.array(data["near"]) if data["recut"] else None

    def sample(self, xyz, tris=None):
        anchors = self.anchors
        if self.normal is not None:
            anchors = plane_path(xyz, self.tris if tris is None else tris, self.normal, self.at, self.near)
        return anchors, anchors.evaluate(xyz)

    def measure(self, xyz, tris=None):
        """Return length and a sparse derivative with respect to the mesh coordinates."""
        anchors, p = self.sample(xyz, tris)
        path = np.vstack((p, p[0])) if self.closed else p
        delta = np.diff(path, axis=0)
        length = np.linalg.norm(delta, axis=1)
        if np.any(length <= 1e-12):
            raise ValueError("Measurement has a collapsed segment")
        tangent = delta / length[:, None]
        grad = np.zeros_like(path)
        grad[:-1] -= tangent
        grad[1:] += tangent
        if self.closed:
            grad[0] += grad[-1]
            grad = grad[:-1]
        if self.normal is not None:
            # An intersection can slide along the edge as its endpoints move.
            a, b = anchors.indices[:, :2].T
            edge = xyz[b] - xyz[a]
            projected = np.divide(
                np.sum(grad * edge, axis=1), edge @ self.normal, out=np.zeros(len(p)), where=a != b
            )
            grad -= projected[:, None] * self.normal
        ids, inverse = np.unique(anchors.indices.ravel(), return_inverse=True)
        result = np.zeros((len(ids), 3))
        np.add.at(result, inverse, (anchors.weights[:, :, None] * grad[:, None, :]).reshape(-1, 3))
        return float(length.sum()), ids, result


def tape(name, label, *, path=None, axis="Z", at=None, near=None, recut=False, closed=True, replace=False):
    """Define a path once, then read its current length by object and label."""
    if bpy.context.mode != "OBJECT":
        raise ValueError("Measuring the base mesh requires Object Mode")
    if not isinstance(label, str) or not label or len(label.encode()) > 63:
        raise ValueError("Use a measurement name of 1..63 UTF-8 bytes")
    if any(type(v) is not bool for v in (closed, recut, replace)):
        raise TypeError("Measurement switches must be boolean")
    bpy.context.view_layer.update()
    state = snapshot(name, False)
    obj = state.obj
    record = obj.get(_TAPES, {}).get(label)
    create = at is not None or path is not None
    if not create:
        if record is None:
            raise ValueError("Unknown measurement. Supply a path or plane")
    else:
        if record is not None and not replace:
            raise ValueError("Measurement already exists. Use replace to redefine it")
        record = {"topology": topology(obj.data), "closed": closed, "recut": recut}
        if path is not None:
            if at is not None or recut or near is not None:
                raise ValueError("Choose a path or a plane")
            if all(type(i) is int for i in path):
                if len(path) < (3 if closed else 2) or min(path) < 0 or max(path) >= len(state.xyz):
                    raise ValueError("Invalid measurement vertex indices")
                anchors = Anchors(
                    np.repeat(np.array(path)[:, None], 3, axis=1), np.tile([1.0, 0.0, 0.0], (len(path), 1))
                )
            else:
                anchors = Anchors.project(state, points(path, minimum=3 if closed else 2))
        else:
            if not closed or type(at) not in (int, float) or not np.isfinite(at):
                raise ValueError("Plane measurements require a finite height and a closed contour")
            normal = frame(axis)[2]
            seed = None if near is None else points([near])[0]
            anchors = plane_path(state.xyz, state.tris, normal, at, seed)
            if recut:
                origin = anchors.evaluate(state.xyz).mean(axis=0) if seed is None else seed
                record.update(normal=normal.tolist(), at=float(at), near=origin.tolist())
        record.update(anchors.record())
    bound = Tape(state, record)
    length, _, _ = bound.measure(state.xyz)
    if create:
        if _TAPES not in obj:
            obj[_TAPES] = {}
        obj[_TAPES][label] = record
    return {
        "name": name,
        "label": label,
        "length": length,
        "closed": bool(bound.closed),
        "recut": bound.normal is not None,
        "samples": len(bound.sample(state.xyz)[1]),
    }


def targets_for(state, targets):
    if not isinstance(targets, dict) or not targets:
        raise ValueError("Expected named measurement targets")
    stored = state.obj.get(_TAPES, {})
    if any(k not in stored for k in targets):
        raise ValueError("Define each target with shape tape first")
    return [Tape(state, stored[k]) for k in targets], np.array(
        [number(v, "target length") for v in targets.values()]
    )


def stored_lengths(state, tapes):
    """Re-triangulate non-planar polygons as Blender will after quantization."""
    tris = None
    if any(t.normal is not None for t in tapes):
        mesh = state.obj.data.copy()
        try:
            mesh.vertices.foreach_set("co", state.local.ravel())
            mesh.update()
            tris = np.empty((len(mesh.loop_triangles), 3), "i")
            mesh.loop_triangles.foreach_get("vertices", tris.ravel())
        finally:
            bpy.data.meshes.remove(mesh)
    return np.array([t.measure(state.xyz, tris)[0] for t in tapes])


def sites(tape, xyz, count):
    _, p = tape.sample(xyz)
    path = np.vstack((p, p[0])) if tape.closed else p
    s = np.r_[0.0, np.linalg.norm(np.diff(path, axis=0), axis=1).cumsum()]
    u = np.linspace(0.0, s[-1], count, endpoint=not tape.closed)
    return np.column_stack([np.interp(u, s, c) for c in path.T])


def resize(
    name,
    targets,
    radius,
    *,
    controls=12,
    pins=(),
    objects=(),
    iterations=15,
    tolerance=1e-5,
    strict=True,
    thickness=(),
    **edit,
):
    """Simultaneous least-norm field steps on measured lengths, always from the original mesh."""
    integer(controls, 3, 128)
    integer(iterations, 1, 100)
    number(tolerance, "length tolerance")
    batch = Batch([name, *objects], allow_keys=True)
    state = batch[name]
    tapes, goal = targets_for(state, targets)
    if len(tapes) * controls + len(pins) > 512:
        raise ValueError("Use at most 512 combined measurement handles and pins")
    centers = np.vstack([sites(t, state.before, controls) for t in tapes])
    field = LandmarkField(centers, centers, number(radius, "radius"), pins)
    basis = np.eye(len(field.centers))
    if len(pins):
        rows = field.kernel(points(pins))
        basis = np.linalg.svd(rows, full_matrices=True)[2][np.linalg.matrix_rank(rows) :].T
        if not basis.size:
            raise ValueError("All measurement controls are pinned")
    for step in range(iterations + 1):
        measures = [t.measure(state.xyz) for t in tapes]
        lengths = np.array([row[0] for row in measures])
        if step == 0:
            initial = lengths
        error = goal - lengths
        if np.max(abs(error)) <= tolerance or step == iterations:
            break
        jac = np.stack(
            [(basis.T @ field.kernel(state.before[ids]).T @ grad).ravel() for _, ids, grad in measures]
        )
        update = basis @ np.linalg.lstsq(jac, error, rcond=1e-8)[0].reshape(-1, 3)
        original = field.coefficients
        for scale in 0.5 ** np.arange(12):
            field.coefficients = original + scale * update
            if field.check_centers() <= 0.01:
                continue
            state.xyz = field(state.before)
            state.stage()
            try:
                trial = np.array([t.measure(state.xyz)[0] for t in tapes])
            except ValueError:
                continue
            if (
                np.linalg.norm(trial - goal) < np.linalg.norm(error)
                and field.min_determinant(state.before) > 0.01
            ):
                break
        else:
            raise ValueError("Measurement constraints cannot be satisfied without stalling or folding")
    minimum = batch.apply(field)
    if thickness and len(pins):
        batch.protect(points(pins), radius)
    layers = batch.layers(thickness)
    final = stored_lengths(state, tapes)
    residual = float(np.max(abs(final - goal)))
    if residual > tolerance:
        raise ValueError(f"Measured length residual {residual:g} exceeds {tolerance:g}")
    return batch.commit(strict or bool(layers), **edit) | {
        "thickness": layers,
        "iterations": step,
        "max_error": residual,
        "before": dict(zip(targets, initial.tolist())),
        "after": dict(zip(targets, final.tolist())),
        "minimum_sampled_determinant": minimum,
    }
