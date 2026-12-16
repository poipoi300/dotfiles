# SPDX-License-Identifier: GPL-2.0-or-later
"""Task-oriented discovery for the installed engine. Examples use the public action registry."""

from . import SHAPES


_TASKS = {
    "organic": ("Blend masses, tapered branches and smooth cuts", ["volume", "loft", "blend", "relax"]),
    "opening": ("Fit a curved opening or a panel insert", ["aperture", "trim", "visibility", "gap"]),
    "detail": ("Attach a raised part, line or pigment to a surface", ["conform", "trace", "paint", "bind", "transfer"]),
    "fabric": ("Vary folds with direction, tension and available resolution", ["folds", "adapt", "thickness"]),
    "strands": ("Space hair, grass and bristles around obstacles", ["strands", "audit"]),
    "landmarks": ("Match proportions, joints or named reference pixels", ["solve", "silhouette", "tape", "match"]),
    "calibration": ("Fit perspective views from matching world points and pixels", ["calibrate", "match", "solve"]),
    "panels": ("Interpolate crossing curves and cut a polygonal opening", ["network", "aperture", "optimize", "align"]),
    "motion": ("Test clearance through sampled rigid movement", ["sweep", "audit", "gap"]),
    "checks": ("Check a working copy before and after edits", ["preflight", "recap", "audit", "bounds"]),
}


def guide(topic=None):
    """Return a compact task index or an executable shape sequence for one topic in an empty scene."""
    if topic is None:
        return {key: {"purpose": text, "actions": actions} for key, (text, actions) in _TASKS.items()}
    if topic not in _TASKS:
        raise ValueError("Choose a topic from " + ", ".join(_TASKS))
    panel = ("patch", SHAPES["patch"])
    audit = ("audit", {"full": True})
    examples = {
        "organic": [("volume", SHAPES["volume"]), audit],
        "opening": [
            panel,
            ("volume", {"name": "Lens", "parts": [{"center": [0.5, 0.5, -0.08], "radius": 0.23}],
                        "voxel": 0.018}),
            ("aperture", dict(SHAPES["aperture"], support="Lens", gap=0.008)),
            ("gap", {"source": "Socket", "target": "Lens"}),
        ],
        "detail": [
            panel, ("patch", {**SHAPES["patch"], "name": "Stamp", "u": 12, "v": 12}),
            ("conform", {"source": "Panel", "template": "Stamp", "name": "Cover", "offset": 0.015}),
            ("gap", {"source": "Panel", "target": "Cover"}),
        ],
        "fabric": [
            panel, ("folds", {"name": "Panel", "waves": [
                {"start": [0, 0.5, 0.14], "end": [1, 0.5, 0.14], "width": 0.45, "wavelength": 0.55,
                 "height": 0.026, "across": [0, 1, 0], "bow": 0.05, "seed": 0}
            ]}), audit,
        ],
        "strands": [
            panel, ("strands", SHAPES["strands"]),
            ("audit", {"name": "Fibers", "intersections": True}),
        ],
        "landmarks": [
            panel, ("solve", {
                "objects": ["Panel"], "landmarks": {"mark": {"object": "Panel", "pixel": [521, 527]}},
                "views": [{"frame": [[0, 1, 1], [1, 0, 0], [0, -1, 0]], "size": [1000, 1000],
                           "pixels": {"mark": [547, 525]}}],
                "lock_depth": True, "radius": 0.5, "tolerance_px": 0.01, "preview": True,
            }),
        ],
        "calibration": [("calibrate", dict(SHAPES["calibrate"], tolerance_px=.1))],
        "panels": [
            ("network", SHAPES["network"]),
            ("aperture", {"source": "Skin", "name": "Cut", "center": [.5, .5, .12],
                          "u": [.15, 0, 0], "v": [0, .13, 0], "crown": .003,
                          "outline": [[-1, -.7], [1, -.7], [.8, .8], [0, .3], [-.9, .8]]}),
            ("audit", {"name": "Cut", "intersections": True}),
        ],
        "motion": [panel, ("loft", SHAPES["loft"]), ("sweep", SHAPES["sweep"])],
        "checks": [panel, ("preflight", {}), audit],
    }
    purpose, actions = _TASKS[topic]
    return {"purpose": purpose, "actions": actions, "commands": [
        {"cmd": "shape", "args": [op, args]} for op, args in examples[topic]
    ]}
