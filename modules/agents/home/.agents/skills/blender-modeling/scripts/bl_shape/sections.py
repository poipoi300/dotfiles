# SPDX-License-Identifier: GPL-2.0-or-later
"""Intersections and scale-aware descriptors of planar mesh sections."""

import numpy as np


def frame(axis):
    if isinstance(axis, str):
        if axis not in ("X", "Y", "Z"):
            raise ValueError("Expected X, Y, Z or a normal vector")
        i = "XYZ".index(axis)
        return np.eye(3)[[(i + 1) % 3, (i + 2) % 3, i]]
    n = np.array(axis, dtype=float)
    if n.shape != (3,) or not np.isfinite(n).all() or np.linalg.norm(n) < 1.0e-12:
        raise ValueError("Expected a nonzero plane normal")
    n /= np.linalg.norm(n)
    x = np.eye(3)[np.argmin(abs(n))]
    x -= n * x.dot(n)
    x /= np.linalg.norm(x)
    return np.stack([x, np.cross(n, x), n])


def describe(ring):
    """Equal arc-length harmonics. The first harmonic traces an ellipse."""
    path = np.vstack((ring, ring[0]))
    length = np.r_[0.0, np.linalg.norm(np.diff(path, axis=0), axis=1).cumsum()]
    samples = np.linspace(0, length[-1], 256, endpoint=False)
    uv = np.column_stack([np.interp(samples, length, values) for values in path.T])
    spectrum = np.fft.rfft(uv, axis=0)
    error = {}
    for degree in (1, 4, 8):
        truncated = spectrum.copy()
        truncated[degree + 1 :] = 0
        delta = uv - np.fft.irfft(truncated, axis=0)
        error[str(degree)] = float(np.sqrt(np.mean(np.sum(delta * delta, axis=1))))
    area = 0.5 * abs(np.sum(path[:-1, 0] * path[1:, 1] - path[:-1, 1] * path[1:, 0]))
    return {
        "perimeter": float(length[-1]),
        "area": float(area),
        "center": uv.mean(axis=0).tolist(),
        "spans": np.ptp(ring, axis=0).tolist(),
        "harmonic_rms": error,
    }


def trace_loops(edges, live):
    # Match endpoints by source edge identity, avoiding a distance threshold
    # that can collapse thin folds. An exact vertex hit has key (i,i).
    adjacent = {}
    for edge in edges[live]:
        a, b = map(tuple, edge)
        adjacent.setdefault(a, []).append(b)
        adjacent.setdefault(b, []).append(a)
    unseen = set(adjacent)
    loops = []
    open_count = 0
    for start in adjacent:
        if start not in unseen:
            continue
        unseen.remove(start)
        queue = [start]
        component = []
        while queue:
            v = queue.pop()
            component.append(v)
            for n in adjacent[v]:
                if n in unseen:
                    unseen.remove(n)
                    queue.append(n)
        if len(component) < 3 or any(len(adjacent[v]) != 2 for v in component):
            open_count += 1
            continue
        prev, key = start, adjacent[start][0]
        path = [start]
        while key != start:
            path.append(key)
            a, b = adjacent[key]
            prev, key = key, (b if a == prev else a)
        loops.append(path)
    return loops, open_count


def contours(edges, ends, live):
    loops, open_count = trace_loops(edges, live)
    uv = {tuple(e): p for e, p in zip(edges[live].reshape(-1, 2), ends[live].reshape(-1, 2))}
    loops = [describe(np.array([uv[key] for key in loop])) for loop in loops]
    return {"loops": sorted(loops, key=lambda item: -item["area"]), "unresolved_components": open_count}


def crossings(values, tris, height):
    """Half-open plane cut. Coincident endpoints are identified by vertex ID."""
    along = values[tris]
    hit = tris[(along.min(axis=1) <= height) & (along.max(axis=1) > height)]
    above = values[hit] > height
    mask = above != np.roll(above, -1, axis=1)
    i, j = hit[mask], np.roll(hit, -1, axis=1)[mask]
    t = (height - values[i]) / (values[j] - values[i])
    edges = np.column_stack((np.where(t == 1, j, i), np.where(t == 0, i, j)))
    edges.sort(axis=1)
    return edges.reshape(-1, 2, 2), i, j, t


def sections(xyz, tris, at, axis="Z", loops=False):
    if type(loops) is not bool or not isinstance(at, list) or not 1 <= len(at) <= 512:
        raise ValueError("Provide 1..512 plane offsets and a boolean loops")
    basis = frame(axis)
    local = xyz @ basis.T
    cuts = []
    for height in at:
        if type(height) not in (float, int) or not np.isfinite(height):
            raise ValueError("Use finite numeric plane coordinates")
        edges, i, j, t = crossings(local[:, 2], tris, height)
        a = local[i]
        delta = local[j] - a
        segments = (a[:, :2] + delta[:, :2] * t[:, None]).reshape(-1, 2, 2)
        lengths = np.linalg.norm(segments[:, 1] - segments[:, 0], axis=1)
        live = lengths > 1.0e-12
        projected = segments[live].reshape(-1, 2)
        cut = {"at": height, "spans": None, "length": float(lengths[live].sum()), "segments": int(live.sum())}
        if len(projected):
            cut.update(
                minimum=projected.min(0).tolist(),
                maximum=projected.max(0).tolist(),
                spans=np.ptp(projected, axis=0).tolist(),
            )
        if loops:
            cut.update(contours(edges, segments, live))
        cuts.append(cut)
    axes = (
        "".join("XYZ"[i] for i in basis[:2].argmax(axis=1)) if isinstance(axis, str) else basis[:2].tolist()
    )
    return {"axis": axis if isinstance(axis, str) else basis[2].tolist(), "span_axes": axes, "cuts": cuts}
