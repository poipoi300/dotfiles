# SPDX-License-Identifier: GPL-2.0-or-later
"""Original static study. Dimensions are design choices in mm, with the eye line at Z=0."""

import numpy as np

from .geometry import fair, profile, quad_caps, quads

NAMES = (
    "skull_width",
    "jaw_width",
    "chin_depth",
    "cheek_volume",
    "brow",
    "nose_projection",
    "bridge_width",
    "mouth_width",
    "lip_volume",
    "eye_spacing",
    "eye_opening",
    "ear_flare",
    "asymmetry",
)
HELP = {
    "head": {"name": "Head", "seed": 17, "shape": {"jaw_width": 0.3, "nose_projection": -0.1}},
    "range": [-1, 1],
    "parameters": list(NAMES),
    "units": "metres, facing -Y, Z up",
    "output": "Editable static head and two eyes. No external content or runtime.",
}


def recipe(seed=None, shape=None):
    if seed is not None and (type(seed) is not int or seed < 0):
        raise ValueError("Supply a nonnegative integer seed")
    r = np.random.default_rng(seed or 0)
    p = {k: round(float(r.uniform(-0.75, 0.75)), 5) if seed is not None else 0.0 for k in NAMES}
    if shape is not None:
        if not isinstance(shape, dict):
            raise ValueError("shape must be a JSON object")
        for k, v in shape.items():
            if k not in p or type(v) not in (float, int) or not -1 <= v <= 1:
                raise ValueError(f"Expected a known parameter in [-1,1], got {k}={v}")
            p[k] = float(v)
    return p


def gauss(x):
    return np.exp(-x * x)


def fade(a, b, x):
    v = np.clip((x - a) / (b - a), 0, 1)
    return v * v * (3 - 2 * v)


def sections(p):
    # Cross sections ordered from jaw to crown, then width and front/back depths.
    # The undercut behind the chin lets the mandible turn into the cranium.
    w, j, c = 5 * p["skull_width"], 8 * p["jaw_width"], 6 * p["chin_depth"]
    return [
        [-114, 1.6, 76 + c, 72 + c],
        [-113, 13.0, 83 + c, 63 + c],
        [-109, 27 + j * 0.42, 88 + c, 47],
        [-101, 42 + j * 0.72, 90 + c, 18],
        [-90, 52 + j, 88 + c * 0.5, -19],
        [-75, 59 + j, 89, -42],
        [-60, 63 + j * 0.77, 91, -67],
        [-43, 65 + j * 0.4 + w * 0.35, 89, -82],
        [-25, 68.5 + w * 0.6, 88, -94],
        [-9, 69.5 + w * 0.7, 86, -100],
        [5, 70 + w, 87, -103],
        [21, 71.8 + w, 89, -104],
        [38, 72.5 + w, 86, -102],
        [58, 70 + w, 80, -97],
        [76, 65 + w, 71, -86],
        [91, 55 + w * 0.7, 59, -71],
        [104, 39 + w * 0.55, 40, -52],
        [112, 23 + w * 0.3, 27, -31],
        [115, 11, 12, -17],
        [116, 1.2, -1, -4],
    ]


def contact(x, p):
    a = np.abs(x)
    q = a / (26 + 4 * p["mouth_width"])
    return -66 + 0.94 * gauss((a - 6.3) / 5) + 0.36 * q**2 - 0.32 * gauss(a / 3.5) + p["asymmetry"] * x * 0.042


def face(x, z, p):
    """Relief in front of the cross sections, evaluated only on the anterior surface."""
    a = abs(x)
    g = lambda u, v, w, h: gauss((a - u) / w) * gauss((z - v) / h)
    # Cheekbone, hollow, nasal fold, orbital socket and brow.
    upper = (5.1 + 2.8 * p["cheek_volume"]) * g(42, -25, 21, 16) - 2.2 * g(46, -55, 16, 20)
    upper -= 3.8 * g(58, 10, 10, 22) + 6.1 * g(32, 1.5, 18, 9.8)
    upper += (6.55 + 3.15 * p["brow"]) * g(29, 14 + 0.09 * a - 0.0065 * (a - 30) ** 2, 24, 9.2) + 2.2 * g(
        6, 14, 9, 12
    )
    upper += 2.2 * g(29, -9, 16, 4.6) - 1.6 * g(25, -11 - 0.017 * (a - 24) ** 2, 15, 2.3)
    upper -= 1.3 * g(11, 1, 6.4, 9.4) + 0.78 * g(16, 7, 4, 6)
    upper += 0.83 * g(15, 17, 7, 9) - 0.5 * g(10, 20, 1.8, 7)
    upper -= 1.2 * g(52, -10 + 0.47 * (a - 48), 8, 1.8)
    upper -= 0.9 * g(18 + 0.45 * (-z - 42), -55, 3.5, 14)
    # The bridge changes both cross section and depth along its length.
    h = [
        [-55, 0, 6],
        [-49, 4.8, 5.5],
        [-46, 12.3, 6.5],
        [-42, 19, 8.9],
        [-38, 19.3, 10.5],
        [-32, 18.4, 9.9],
        [-17, 14.7, 9.5],
        [-2, 8, 8.1],
        [12, 4, 10],
        [24, 0, 10],
    ]
    height, width = np.moveaxis(profile(h, z), -1, 0)
    bridge = height * (1 + 0.22 * p["nose_projection"]) * gauss(a / (width * (1 + 0.16 * p["bridge_width"])))
    bridge += 3.9 * g(0, -39.4, 8.2, 6.1) + 10.4 * g(13.5, -42.6, 5.5, 6.4)
    bridge += 2.8 * g(7.5, -37, 9, 11) + 1.4 * g(15, -44, 5, 4.5)
    bridge -= 5.35 * g(10.25, -46 + 0.18 * (a - 10), 4.55, 1.65) + 2.1 * g(19, -44, 1.9, 6.1)
    bridge += 2.36 * g(0, -46.5, 3, 3.8) + 1.15 * g(4, -53, 2.1, 6) - 0.9 * g(0, -53, 2.4, 4.8)
    # The mouth is part of the same surface. Vary both the lip border and the contact line.
    q = a / (26 + 4 * p["mouth_width"])
    dz = z - contact(x, p)
    taper = (1 - 0.06 * gauss(a / 6)) * fade(1.19, 0.34, q)
    thick = 0.4 + 0.6 * taper
    top = 4.2 + 0.6 * gauss((a - 7) / 4)
    volume = 1 + 0.31 * p["lip_volume"]
    mouth = 3.45 * g(0, -63, 31, 17) + 3.15 * g(0, -98, 23, 12) - 0.86 * g(0, -80, 18, 6)
    mouth -= 0.8 * g(0, -93, 5, 5) + 0.8 * g(16, -73, 3, 3.1)
    mouth += (
        volume
        * taper
        * (3.85 * gauss((dz - top * thick) / (4.45 * thick)) + 5.2 * gauss((dz + 4.7 * thick) / (4.7 * thick)))
    )
    mouth -= 4.3 * fade(1.1, 0.87, q) * gauss(dz / 0.96) + 2.4 * gauss((q - 1.02) / 0.13) * gauss(dz / 2.5)
    return upper + bridge + mouth


class Surface:
    """Structured outer mesh with index-preserving annular patches at feature sites."""

    def __init__(self, params):
        self.p = params
        self.eye_x = 31.5 + params["eye_spacing"] * 2.8
        self.eye_d = 78.05
        self.radii = np.array([14.6, 11.9, 12.35])
        # More samples in front and around the mouth and nose. The poles are capped separately.
        z = np.r_[
            np.linspace(-114, -112, 4, endpoint=False),
            np.arange(-112, -78, 2),
            np.linspace(-78, -52, 46, endpoint=False),
            np.arange(-52, -34, 0.75),
            np.linspace(-34, 22, 36, endpoint=False),
            np.arange(22, 102, 2.6),
            np.arange(102, 115, 1.25),
            115.6,
            116.0,
        ]
        a = np.linspace(-np.pi, np.pi, 152, endpoint=False)
        self.theta = a - 0.57 * np.sin(a)
        self.z = z
        self.grid = np.arange(len(a) * len(z)).reshape(len(z), len(a))
        self.xyz = [self.evaluate(self.theta[None, :], z[:, None]).reshape(-1, 3)]
        self.mask = np.ones((len(z) - 1, len(a)), bool)
        self.extra = []
        self.regions = {}
        self.n = self.grid.size
        for sign in (-1, 1):
            self.orbit(sign)
            self.ear(sign)
        self.mouth()
        self.neck()

    def evaluate(self, t, z):
        w, front, rear = np.moveaxis(profile(sections(self.p), z), -1, 0)
        c, s = np.cos(t), np.sin(t)
        x = w * s
        d = 0.5 * (front + rear) + c * 0.5 * (front - rear)
        # Flatten the facial mask gradually into the cranium.
        d += (
            0.5
            * (front - rear)
            * s
            * s
            * np.maximum(c, 0) ** 1.64
            * 0.71
            * fade(-113, -76, z)
            * fade(96, 45, z)
        )
        d += fade(0.12, 0.7, c) * face(x, z, self.p)
        d += self.p["asymmetry"] * np.sin(t) * gauss((z + 28) / 45) * 1.7
        zz = z - fade(0.81, 1, c) * (
            2.5 * gauss(x / 7) * gauss((z + 43) / 6.5) + 0.18 * gauss(x / 6) * gauss((z + 67) / 4.3)
        )
        return np.stack(np.broadcast_arrays(x, -d, zz), axis=-1)

    def loop(self, low, high, bottom, top):
        # Counter-clockwise boundary along increasing angle then increasing Z.
        i, j = [int(np.argmin(abs(self.theta - u))) for u in (low, high)]
        a, b = [int(np.argmin(abs(self.z - u))) for u in (bottom, top)]
        if not self.mask[a:b, i:j].all():
            raise ValueError("Feature regions overlap")
        self.mask[a:b, i:j] = False
        ring = self.grid[a : b + 1, i : j + 1]
        ids = np.r_[ring[0, :-1], ring[:-1, -1], ring[-1, :0:-1], ring[:0:-1, 0]]
        uv = np.column_stack(np.unravel_index(ids, self.grid.shape))[:, ::-1].astype(float)
        uv = 2 * (uv - [i, a]) / [j - i, b - a] - 1
        return ids, np.arctan2(uv[:, 1], uv[:, 0])

    def inset(self, name, boundary, layers, cap=False):
        ids = np.arange(self.n, self.n + len(layers) * len(boundary)).reshape(-1, len(boundary))
        self.n += ids.size
        self.xyz.append(np.asarray(layers).reshape(-1, 3))
        self.regions[name] = ids.ravel()
        self.extra.extend(quads(np.vstack([boundary, ids]), True).tolist())
        if cap:
            self.extra.append(ids[-1].tolist())

        return ids[-1]

    def mouth(self):
        # Closed lips. Redirect the surrounding grid into nested contours, with
        # a narrow groove instead of a slit through the facial surface.
        ids, a = self.loop(-0.71, 0.71, -82, -52)
        roll = -int(np.argmin(abs(a)))
        ids, a = np.roll(ids, roll), np.roll(a, roll)
        outer = self.xyz[0][ids]
        c, s = np.cos(a), np.sin(a)
        width = 26 + 4 * self.p["mouth_width"]
        u = width * c * (1 - 0.29 * s * s)
        v = contact(u, self.p) + 0.48 * s
        f = np.linspace(1, 0, 25)[1:, None]
        x = u + f * (outer[:, 0] - u)
        z = v + f * (outer[:, 2] - v)
        w = profile(sections(self.p), z)[..., 0]
        layers = self.evaluate(np.arcsin(x / w), z)
        edges = self.inset("Lips", ids, layers)
        n = len(ids) // 2
        upper, lower = edges[1:n], edges[-1:n:-1]
        last = layers[-1]
        middle = (last[1:n] + last[-1:n:-1]) / 2
        middle[:, 1] += 1.6 * abs(s[1:n])
        between = np.arange(self.n, self.n + len(middle))
        self.xyz.append(middle)
        self.n += len(middle)
        self.extra.extend(quads([upper, between, lower]).tolist())
        self.extra.extend(
            [[edges[-1], edges[0], edges[1], between[0]], [edges[n - 1], edges[n], edges[n + 1], between[-1]]]
        )
        self.regions["Lips"] = np.r_[self.regions["Lips"], between]

    def orbit(self, sign):
        x0 = sign * self.eye_x
        ids, a = self.loop(*sorted((sign * 0.105, sign * 0.94)), -18, 17)
        rim = self.xyz[0][ids]
        c, s = np.cos(a), np.sin(a)
        x = x0 + 13.28 * c
        z = (
            -0.94
            + 0.87 * c * sign
            + s
            * (np.where(s >= 0, 5.3, 3.75) - 0.67 * c * sign)
            * (1 + 0.2 * self.p["eye_opening"])
            * (1 - 0.33 * c * c)
        )
        rx, rd, rz = self.radii
        layers = []
        # Interpolate planar coordinates to the lid contour. Depth is constrained
        # by the globe, with a rolled margin, supratarsal crease and orbital fold.
        f = np.array(
            [0.935, 0.84, 0.72, 0.6, 0.49, 0.4, 0.33, 0.27, 0.22, 0.175, 0.135, 0.099, 0.067, 0.04, 0.02, 0.0]
        )[:, None]
        xx = (1 - f) * x + f * rim[:, 0]
        zz = (1 - f) * z + f * rim[:, 2]
        r = np.hypot(xx - x, zz - z)
        w = profile(sections(self.p), zz)[..., 0]
        base = -self.evaluate(np.arcsin(np.clip(xx / w, -1, 1)), zz)[..., 1]
        sq = 1 - ((xx - x0) / rx) ** 2 - (zz / rz) ** 2
        sphere = self.eye_d + rd * (
            np.sqrt(np.maximum(0.14, sq)) + np.minimum(0.0, sq - 0.14) / (0.28**0.5 * 2**0.5)
        )
        margin = 0.63 + 1.17 * fade(0, 1.3, r) + 0.28 * fade(1, 4, r)
        tight = self.eye_d + rd * np.sqrt(1 - ((x - x0) / rx) ** 2 - (z / rz) ** 2)
        lid = tight + margin - r * (0.19 + 0.035 * abs(c))
        curve = base + fade(7.4, 0.25, r) * (lid - base)
        curve -= np.maximum(0, s) * 2.3 * gauss((r - 4.16) / 0.72)
        curve -= np.maximum(0, -s) * 0.45 * gauss((r - 2.4) / 0.64)
        curve += 0.47 * gauss((r - 1.9) / 1.35) * abs(s)
        safe = sphere + 0.56
        d = (curve + safe + np.sqrt((curve - safe) ** 2 + 1.15)) * 0.5
        d = d * fade(1, 0.72, f) + base * fade(0.72, 1, f)
        layers.extend(np.stack([xx, -d, zz], axis=-1))
        # Wrap the return surface around the eyeball. No flat painted opening.
        u, v = (x - x0) / rx, z / rz
        phi = np.arctan2(v, u)
        start = np.arcsin(np.hypot(u, v))
        for f in np.r_[0.008, 0.024, np.linspace(0.06, 1.0, 25)]:
            angle = (1 - f) * start + f * (np.pi - 0.055)
            extra = 0.22
            layers.append(
                np.column_stack(
                    [
                        x0 + (rx + extra) * np.sin(angle) * np.cos(phi),
                        -self.eye_d - (rd + extra) * np.cos(angle),
                        (rz + extra) * np.sin(angle) * np.sin(phi),
                    ]
                )
            )
        self.inset("Orbit." + ("L" if sign > 0 else "R"), ids, layers, True)

    def ear(self, sign):
        ids, a = self.loop(*sorted((sign * 1.26, sign * 1.84)), -54, 23)
        rim = self.xyz[0][ids]
        layers = []

        def shell(scale, elevation):
            u = sign * np.cos(a) * scale
            v = np.sin(a) * scale
            depth = -7.5 - u * (14.5 + 3.2 * v - 1.5 * v * v) - 5 * v
            height = -14 + 29.1 * v
            wing = 11 + 4 * self.p["ear_flare"]
            w = profile(sections(self.p), height)[:, 0]
            x = w + 4.9 + wing * (0.18 + 0.34 * u + 0.07 * v) + elevation
            return np.column_stack([sign * x, -depth, height])

        root = shell(0.8, -3.1)
        times = np.array([0.11, 0.28, 0.45, 0.66, 0.83, 1.0])
        t = times[:, None, None]
        path = ((1 - t) * rim + t * root).reshape(-1, 3)
        _w, f, b = profile(sections(self.p), path[:, 2]).T
        cosine = np.clip((-2 * path[:, 1] - f - b) / (f - b), -1, 1)
        angle = sign * np.arccos(cosine)
        # Solve the true cross-section inverse at each junction. The temple
        # has a flatter front than the ellipsoid used as the initial guess.
        for _ in range(4):
            uv = self.evaluate(angle, path[:, 2])
            deriv = (self.evaluate(angle + 1.0e-4, path[:, 2])[:, 1] - uv[:, 1]) * 1.0e4
            angle -= (uv[:, 1] - path[:, 1]) / deriv
        natural = self.evaluate(angle, path[:, 2])[:, 0]
        path[:, 0] += (natural - path[:, 0]) * np.repeat(fade(1, 0.5, times), len(ids))
        layers.extend(path.reshape(len(times), len(ids), 3))
        for scale, e in (
            (0.91, -1),
            (0.99, 1),
            (1.0, 3),
            (0.96, 5),
            (0.86, 5.1),
            (0.79, 3.7),
            (0.75, 1.5),
            (0.67, 1),
            (0.61, 2),
            (0.53, 3.6),
            (0.45, 3.5),
            (0.375, 1),
            (0.31, -1),
            (0.22, -2.8),
            (0.15, -3),
            (0.07, -3),
        ):
            ring = shell(scale, e)
            y, z = ring[:, 1], ring[:, 2]
            antihelix = 2.9 * gauss((y - 12 + 0.48 * (z + 8)) / 2.7) * gauss((z + 5) / 9)
            tragus = 4.1 * gauss((y - 1) / 4) * gauss((z + 16) / 5)
            ring[:, 0] += sign * (
                tragus
                + antihelix
                + 1.4 * gauss((z + 36) / 5)
                - 2.75 * gauss((y - 8) / 5) * gauss((z + 4) / 4.4)
            )
            layers.append(ring)
        self.inset("Auricle." + ("L" if sign > 0 else "R"), ids, layers, True)

    def neck(self):
        # An opening under the mandible wraps across the periodic seam of the skull.
        k = int(np.argmin(abs(self.theta - 1.43)))
        a, b = [int(np.argmin(abs(self.z - h))) for h in (-106, -56)]
        n = len(self.theta)
        cols = np.arange(k, 2 * n - k + 1) % n
        self.mask[a:b, cols[:-1]] = False
        block = self.grid[a : b + 1, cols]
        ids = np.r_[block[0, :-1], block[:-1, -1], block[-1, :0:-1], block[:0:-1, 0]]
        rim = self.xyz[0][ids]
        # Side, front and posterior spans have different angular sampling.
        # Preserve left/right order around the opening while turning toward -Z.
        h, w = b - a, len(cols) - 1
        ang = np.r_[
            np.linspace(0.55, -0.55, w, endpoint=False),
            np.linspace(-0.55, -1.61, h, endpoint=False),
            np.linspace(-1.61, -2 * np.pi + 1.61, w, endpoint=False),
            np.linspace(1.61, 0.55, h, endpoint=False),
        ]
        sx, c = np.sin(ang), np.cos(ang)
        factor = 1.0 + 0.065 * self.p["jaw_width"]
        layers = []
        for t in np.linspace(0.0, 1.0, 33)[1:]:
            # Along the back, match the skull slope before the neck widens.
            height = rim[:, 2] * (1 - t) - 182 * t
            v = (-height - 100) / 82
            radius = (45.0 + 8 * v * v) * factor
            depth = (50.0 + 6 * v * v) * factor
            tendon = 4.9 * gauss((abs(ang % (2 * np.pi) - np.pi) - np.pi + 1.22 - 0.82 * v) / 0.22)
            throat = 3.8 * gauss((v - 0.44) / 0.18) * gauss(sx / 0.23) * np.maximum(0, c)
            x = (radius + tendon) * sx
            y = (10 + 3 * v) - (depth + tendon + throat) * c
            # Roll into the underside of the chin, then flare at the collar.
            mix = fade(0, 0.77, t) ** 0.61
            x = rim[:, 0] + (x - rim[:, 0]) * mix
            y = rim[:, 1] + (y - rim[:, 1]) * mix
            y += (5.0 * c - 3.0 - 14.0 * np.maximum(-c, 0) ** 2) * np.sin(np.pi * t) * fade(0.78, 0.05, t)
            layers.append(np.column_stack([x, y, height]))
        self.inset("Neck", ids, layers, True)

    def build(self):
        faces = quads(self.grid, True)[self.mask.ravel()].tolist() + self.extra
        faces.extend([self.grid[0, ::-1].tolist(), self.grid[-1].tolist()])
        xyz, faces = quad_caps(np.vstack(self.xyz), faces)
        # Remap the regular quad table in a single indexed operation.
        faces = np.asarray(faces, dtype=np.int32)
        use = np.zeros(len(xyz), bool)
        use[faces] = True
        ix = np.cumsum(use, dtype=np.int32) - 1
        mesh, topology = xyz[use], ix[faces]
        _x, y, z = mesh.T
        junction = fade(-27.0, -62.0, z) * fade(-166.0, -112.0, z) * fade(-66.0, -16.0, y)
        chin = fade(-133.0, -109.0, z) * fade(-85.0, -108.0, z) * fade(-88.0, -55.0, y)
        weights = 0.77 * np.maximum(junction, chin)
        mesh = fair(mesh, topology, weights, passes=16)
        # Increase the fairing radius across the change in edge density at the nape.
        nape = fade(-145.0, -95.0, z) * fade(8.0, -50.0, z) * fade(8.0, 40.0, y)
        mesh = fair(mesh, topology, 0.78 * nape, passes=52)
        return mesh * 0.001, topology, {k: ix[v].tolist() for k, v in self.regions.items()}

    def globe(self, sign):
        a = np.linspace(0, 2 * np.pi, 72, endpoint=False)[None, :]
        phi = np.linspace(0.025, np.pi - 0.025, 55)[:, None]
        s = np.sin(phi)
        grid = np.stack(np.broadcast_arrays(s * np.cos(a), -np.cos(phi), s * np.sin(a)), axis=-1)
        ids = np.arange(grid.size // 3).reshape(grid.shape[:2])
        faces = quads(ids[::-1], True).tolist() + [ids[0].tolist(), ids[-1, ::-1].tolist()]
        xyz = grid.reshape(-1, 3) * self.radii + [sign * self.eye_x, -self.eye_d, 0.0]
        return quad_caps(xyz * 0.001, faces)


def head(name="Head", seed=None, shape=None):
    """Create a static, original study in Blender. Keep all generated parts editable."""
    import json

    import bpy

    from . import make_mesh

    p = recipe(seed, shape)
    names = [name, name + ".Eye.L", name + ".Eye.R"]
    if any(k in bpy.data.objects or len(k.encode()) > 63 for k in names):
        raise ValueError("Head and eye names must be new, at most 63 UTF-8 bytes")
    surface = Surface(p)
    xyz, faces, regions = surface.build()
    created = []
    try:
        obj = make_mesh(name, xyz, faces)
        created.append(obj)
        obj["shape_parameters"] = json.dumps(p)
        for label, indices in regions.items():
            obj.vertex_groups.new(name=label).add(indices, 1.0, "REPLACE")
        for k, sign in zip(names[1:], (1, -1)):
            eye = make_mesh(k, *surface.globe(sign))
            created.append(eye)
            eye.parent = obj
        return {
            "objects": names,
            "shape": p,
            "vertices": len(xyz),
            "faces": len(faces),
            "regions": list(regions),
        }
    except Exception:
        for item in reversed(created):
            mesh = item.data
            bpy.data.objects.remove(item, do_unlink=True)
            bpy.data.meshes.remove(mesh)
        raise
