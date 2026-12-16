# SPDX-License-Identifier: GPL-2.0-or-later
"""Match sampled boundary jets across a network of quad strips without welding it."""

import itertools
from collections import defaultdict

import numpy as np

from .deform import Batch
from .geometry import integer
from .optics import unit
from .panels import check_faces
from .surface import number


def strip(mesh, rail):
    """Follow the opposite edges of the next three quads inward."""
    row = [integer(i, 0, len(mesh.vertices) - 1) for i in rail]
    if len(set(row)) != len(row) or len(row) < 3:
        raise ValueError("Supply at least three distinct consecutive boundary vertices")
    adjacency = defaultdict(list)
    for face in mesh.polygons:
        vertices = list(face.vertices)
        for i, j in zip(vertices, vertices[1:] + vertices[:1]):
            adjacency[min(i, j), max(i, j)].append((face.index, vertices))
    rows, visited = [row], set()
    for _ in range(3):
        inner = []
        for a, b in itertools.pairwise(row):
            available = [(f, v) for f, v in adjacency[min(a, b), max(a, b)] if f not in visited]
            if len(available) != 1 or len(available[0][1]) != 4:
                raise ValueError("Seams need three unambiguous inward quad rows from a boundary")
            face, verts = available[0]
            visited.add(face)
            x = verts[(verts.index(b) + 2) % 4]
            y = verts[(verts.index(a) + 2) % 4]
            if not inner:
                inner.append(x)
            if inner[-1] != x:
                raise ValueError("Quad rows diverge along the seam")
            inner.append(y)
        row = inner
        rows.append(row)
    return np.asarray(rows).T


def derivatives(x):
    # Non-uniform cubic interpolation in a common signed transverse coordinate.
    size = np.max(abs(x), axis=1)
    powers = np.arange(4)
    v = (x[:, :, None] / size[:, None, None]) ** powers
    if np.any(np.linalg.cond(v) > 1.0e6):
        raise ValueError("Ill-conditioned cross-seam intervals")
    return np.linalg.inv(v) * (np.array([1.0, 1.0, 2.0, 6.0]) / size[:, None] ** powers)[:, :, None]


def normalise(p):
    length = np.linalg.norm(p, axis=1)
    if np.any(length < 1.0e-12):
        raise ValueError("Collapsed boundary frame")
    return p / length[:, None]


def forms(jets, spacing):
    """Normal and second fundamental form in an orthonormal tangent frame."""

    def along(x):
        return np.gradient(x, spacing, axis=0, edge_order=2)

    tangent = along(jets[:, 0])
    transverse = jets[:, 1]
    u = normalise(tangent)
    normal = normalise(np.cross(u, transverse))
    v = np.cross(normal, u)
    coords = np.stack([u, v], axis=1) @ np.stack([tangent, transverse], axis=2)
    inv = np.linalg.inv(coords)
    entries = np.stack([along(tangent), along(transverse), jets[:, 2]], axis=1)
    a, b, c = np.einsum("ijk,ik->ji", entries, normal)
    second = np.stack([a, b, b, c], axis=1).reshape(-1, 2, 2)
    return normal, inv.transpose(0, 2, 1) @ second @ inv


class Seam:
    def __init__(self, batch, a, b, order=2, direction=None, *, views=()):
        self.order = integer(order, 2, 3)
        self.names = a["name"], b["name"]
        if a["name"] == b["name"] or len(a["rail"]) != len(b["rail"]):
            raise ValueError("Use two different meshes with corresponding boundary samples")
        self.rows = [strip(batch[s["name"]].obj.data, s["rail"]) for s in (a, b)]
        self.direction = None if direction is None else unit(direction)
        self.batch = batch
        self.views = views

    def sample(self):
        a, b = [self.batch[name].xyz[ids] for name, ids in zip(self.names, self.rows)]
        if self.direction is None:
            d = normalise(b[:, 1] - b[:, 0] - a[:, 1] + a[:, 0])
        else:
            d = np.broadcast_to(self.direction, (len(a), 3))
        operators, values = [], []
        for sign, p in [(-1, a), (1, b)]:
            t = np.einsum("ijk,ik->ij", p - p[:, :1], d)
            if np.any(sign * np.diff(t, axis=1) <= 0):
                raise ValueError(
                    "Cross rows must advance in opposite directions. Check rail order and direction."
                )
            op = derivatives(t)
            jets = op @ (p - p[:, :1])
            jets[:, 0] = p[:, 0]
            operators.append(op)
            values.append(jets)
        path = (a[:, 0] + b[:, 0]) / 2
        spacing = np.r_[0.0, np.cumsum(np.linalg.norm(np.diff(path, axis=0), axis=1))]
        if np.any(np.diff(spacing) <= 0):
            raise ValueError("Invalid rail correspondence")
        (na, fa), (nb, fb) = [forms(jets, spacing) for jets in values]
        angle = np.degrees(np.arctan2(np.linalg.norm(np.cross(na, nb), axis=1), (na * nb).sum(axis=1)))
        error = values[0] - values[1]
        fields = dict(zip(("position", "first", "second", "third"), np.linalg.norm(error, axis=2).T))
        fields["angle_degrees"] = angle
        fields["second_form"] = np.linalg.norm(fa - fb, axis=(1, 2))
        if self.views:
            # Specular rays can jump twice as much as the angle between normals.
            # Evaluate the actual directions so grazing and oblique views count correctly.
            def reflected(n, view):
                return 2 * n * (n @ view)[:, None] - view

            errors = []
            for view in self.views:
                ra, rb = reflected(na, view), reflected(nb, view)
                errors.append(np.degrees(np.arctan2(np.linalg.norm(np.cross(ra, rb), axis=1),
                                                    (ra * rb).sum(axis=1))))
            fields["reflection_degrees"] = np.max(errors, axis=0)
        report = {
            "objects": list(self.names),
            "order": self.order,
            "samples": len(a),
            "maximum": {k: float(v.max()) for k, v in fields.items()},
            "worst_sample": {k: int(v.argmax()) for k, v in fields.items()},
        }
        if self.views:
            report["reflection_max_degrees"] = np.max(errors, axis=1).tolist()
            report["worst_view"] = int(np.argmax(report["reflection_max_degrees"]))
        return report, operators, error


def project(network, pins, smoothness):
    """Minimum squared 3D displacements with a first-difference regularizer.

    Shared vertices contribute exactly one unknown, including multi-seam junctions.
    All coordinates use the same factorization. Row scaling changes no equality.
    """
    lookup = {}
    blocks, rhs = [], []
    edges = set()
    for seam in network:
        _, ops, error = seam.sample()
        order = seam.order + 1
        for i in range(len(error)):
            block = []
            for sign, name, ids, op in zip((1, -1), seam.names, seam.rows, ops):
                for j, vertex in enumerate(ids[i]):
                    key = (name, int(vertex))
                    if key not in pins:
                        block.append((lookup.setdefault(key, len(lookup)), sign * op[i, :order, j]))
            blocks.append(block)
            rhs.append(-error[i, :order])
        for name, grid in zip(seam.names, seam.rows):
            for lines in (grid, grid.T):
                for line in lines:
                    for a, b in itertools.pairwise(line):
                        edges.add(((name, min(a, b)), (name, max(a, b))))
    y = np.vstack(rhs)
    n = len(lookup)
    if len(y) > 1600 or n > 3200:
        raise ValueError("Use a smaller seam network (1600 equations and 3200 free vertices maximum)")
    if n == 0:
        raise ValueError("No unpinned seam samples")
    matrix = np.zeros((len(y), n))
    offset = 0
    for block, target in zip(blocks, rhs):
        for column, values in block:
            matrix[offset : offset + len(target), column] += values
        offset += len(target)
    scale = np.linalg.norm(matrix, axis=1)
    scale[scale == 0] = 1
    matrix /= scale[:, None]
    y /= scale[:, None]
    if smoothness:
        regularizer = np.eye(n)
        for a, b in edges:
            i, j = lookup.get(a), lookup.get(b)
            if i is not None:
                regularizer[i, i] += smoothness
            if j is not None:
                regularizer[j, j] += smoothness
            if i is not None and j is not None:
                regularizer[i, j] -= smoothness
                regularizer[j, i] -= smoothness
        inverse = np.linalg.solve(regularizer, matrix.T)
        dual = np.linalg.lstsq(matrix @ inverse, y, rcond=1.0e-12)[0]
        move = inverse @ dual
    else:
        move = np.linalg.lstsq(matrix, y, rcond=1.0e-11)[0]
    for (name, vertex), delta in zip(lookup, move):
        network[0].batch[name].xyz[vertex] += delta


def align(
    seams,
    *,
    pins=None,
    tolerances=None,
    reflection_views=None,
    smoothness=2.0,
    max_move=None,
    thickness=(),
    preview=False,
    measure_only=False,
    iterations=4,
):
    """Simultaneous boundary compatibility, with independent post-quantization checks."""
    if type(preview) is not bool or type(measure_only) is not bool or not seams:
        raise ValueError("Supply seams and boolean preview and measure_only flags")
    integer(iterations, 1, 12)
    smoothness = number(smoothness, "smoothness", zero=True)
    limit = np.inf if max_move is None else number(max_move, "maximum movement")
    bounds = {
        "position": 1.0e-6,
        "first": 1.0e-5,
        "second": 1.0e-3,
        "third": 0.05,
        "angle_degrees": 0.001,
        "second_form": 0.002,
    }
    views = []
    if reflection_views is not None:
        integer(len(reflection_views), 1, 16)
        views = [unit(view) for view in reflection_views]
        bounds["reflection_degrees"] = .002
    for key, value in (tolerances or {}).items():
        if key not in bounds:
            raise ValueError(f"Unknown seam tolerance {key}")
        bounds[key] = number(value, key)

    def passes(row):
        return all(row["maximum"][k] <= v for k, v in bounds.items() if k != "third" or row["order"] == 3)

    names = list(dict.fromkeys(s[side]["name"] for s in seams for side in ("a", "b")))
    if any("surface" not in rule for rule in thickness):
        raise ValueError("Use paired surfaces for seam thickness rules")
    batch = Batch(names + [r["surface"] for r in thickness if r["surface"] not in names])
    network = [Seam(batch, views=views, **options) for options in seams]
    locked = set()
    for name, ids in (pins or {}).items():
        for i in ids:
            integer(i, 0, len(batch[name].xyz) - 1)
            locked.add((name, i))
            batch[name].fixed[i] = True
    before = [seam.sample()[0] for seam in network]
    if measure_only:
        return {"seams": before, "within_tolerance": all(map(passes, before))}
    after = before
    for step in range(iterations):
        if not all(map(passes, after)):
            project(network, locked, smoothness)
        for state in batch.values():
            state.stage()
        layers = batch.layers(thickness)
        for state in batch.values():
            check_faces(state)
            if np.linalg.norm(state.xyz - state.before, axis=1).max() > limit:
                raise ValueError("Seam network exceeds the movement limit")
        after = [seam.sample()[0] for seam in network]
        if all(map(passes, after)):
            return batch.commit(True, preview=preview) | {
                "before": before,
                "after": after,
                "passes": step + 1,
                "layers": layers,
                "preview": preview,
            }
    worst = next(row for row in after if not passes(row))
    raise ValueError(
        f"Conflicting seam constraints or insufficient precision on {worst['objects']}: {worst['maximum']}"
    )
