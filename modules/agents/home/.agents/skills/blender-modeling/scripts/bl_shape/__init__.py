# SPDX-License-Identifier: GPL-2.0-or-later
"""Constraint-based modelling commands for BlenderCLI and direct Python."""

from .audit import audit, gap, section
from .geometry import LandmarkField, blend, loft, patch, profile, quad_caps, quads
from .rails import network

# Only Blender-side operations need bpy. Array geometry and the landmark
# solver also work in a standalone Python process with NumPy.
_OPERATIONS = {
    "guide": "discovery",
    "calibrate": "calibration",
    "sweep": "motion",
    "volume": "implicit",
    "aperture": "apertures",
    "preflight": "subdivision",
    "recap": "subdivision",
    "bounds": "inspection",
    "silhouette": "outlines",
    "visibility": "outlines",
    "differential": "metrics",
    "fairness": "variation",
    "fit": "deform",
    "folds": "draping",
    "relax": "relaxation",
    "tape": "measurements",
    "resize": "measurements",
    "morph": "regional_fit",
    "lod": "bindings",
    "bind": "bindings",
    "conform": "bindings",
    "trace": "paths",
    "strands": "fibers",
    "paint": "pigment",
    "transfer": "bindings",
    "optimize": "panels",
    "align": "continuity",
    "trim": "trimming",
    "reconstruct": "photometry",
    "thickness": "deform",
    "solve": "constraints",
    "match": "reference",
    "shell": "layers",
    "flow": "topology",
    "adapt": "topology",
    "weld": "seams",
}
_CHECKS = {"audit": audit, "section": section, "gap": gap}
__all__ = ("LandmarkField", "blend", "command", "loft", "make_mesh", "patch", "profile", "quad_caps", "quads",
           "network", *_CHECKS, *_OPERATIONS)


def __getattr__(name):
    from importlib import import_module

    if name not in _OPERATIONS:
        raise AttributeError(name)
    return getattr(import_module("." + _OPERATIONS[name], __name__), name)


def make_mesh(name, xyz, faces):
    import bpy
    import numpy as np

    if not isinstance(name, str) or not name or name in bpy.data.objects or len(name.encode()) > 63:
        raise ValueError("Give the mesh a new name of 1..63 UTF-8 bytes")
    from .geometry import points

    xyz = points(xyz, minimum=3)
    if not len(faces) or abs(xyz).max() > np.finfo(np.float32).max:
        raise ValueError("A mesh needs faces and representable coordinates")
    mesh = bpy.data.meshes.new(name)
    try:
        if isinstance(faces, np.ndarray) and faces.ndim == 2 and faces.shape[1] == 4:
            # Internally generated quads have constant stride. Skip per-face Python conversion.
            if faces.dtype.kind not in "iu" or faces.min() < 0 or faces.max() >= len(xyz):
                raise ValueError("Quad indices must refer to supplied vertices")
            mesh.vertices.add(len(xyz))
            mesh.loops.add(faces.size)
            mesh.polygons.add(len(faces))
            mesh.vertices.foreach_set("co", np.ascontiguousarray(xyz, dtype="f").ravel())
            mesh.loops.foreach_set("vertex_index", np.ascontiguousarray(faces, dtype="i").ravel())
            mesh.polygons.foreach_set("loop_start", np.arange(0, faces.size, 4, dtype="i"))
            mesh.update(calc_edges=True)
            smooth = np.ones(len(faces), dtype=bool)
        else:
            if any(len(polygon) < 3 for polygon in faces):
                raise ValueError("A polygon requires three or more vertices")
            indices = np.concatenate(faces)
            if indices.dtype.kind not in "iu" or indices.min() < 0 or indices.max() >= len(xyz):
                raise ValueError("Polygon indices must refer to supplied vertices")
            mesh.from_pydata(xyz.tolist(), [], faces)
            smooth = np.fromiter((len(f) <= 4 for f in faces), dtype=bool)
        if mesh.validate(clean_customdata=False):
            raise ValueError("Invalid shape topology")
        mesh.polygons.foreach_set("use_smooth", smooth)
        mesh.update()
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        return obj
    except Exception:
        bpy.data.meshes.remove(mesh, do_unlink=True)
        raise


SHAPES = {
    "guide": {},
    "calibrate": {
        "landmarks": {k: [x, y, z] for k, (x, y, z) in zip(
            "abcdefgh", [(x, y, z) for z in (0, 1) for y in (-1, 1) for x in (-1, 1)])},
        "views": [
            {"size": [640, 480], "pixels": dict(zip("abcdefgh", [
                [200, 120], [440, 120], [200, 360], [440, 360],
                [220, 140], [420, 140], [220, 340], [420, 340]]))},
            {"size": [640, 480], "pixels": dict(zip("abcdefgh", [
                [395, 90], [370, 140], [395, 390], [370, 340],
                [245, 90], [270, 140], [245, 390], [270, 340]]))},
        ],
    },
    "volume": {
        "name": "Junction", "voxel": 0.035, "smooth": 0.12,
        "parts": [{"center": [0, 0, 0], "radii": [0.5, 0.4, 0.3]},
                  {"start": [0.25, 0, 0], "end": [0.9, 0.1, 0], "radius": 0.23, "tip": 0.13}],
    },
    "loft": {
        "name": "Hull",
        "sections": [[0, 1, -1, 1], [2, 0.8, -1, 0.7]],
        "segments": 32,
        "steps": 6,
        "exponent": 2,
        "cap": "auto",
    },
    "preflight": {"objects": ["Hull"]},
    "recap": {"source": "Hull", "name": "QuadHull", "threshold": 32},
    "patch": {
        "name": "Panel",
        "bottom": [[0, 0, 0], [1, 0, 0]],
        "top": [[0, 1, 0], [1, 1, 0]],
        "left": [[0, 0, 0], [0, 0.5, 0.2], [0, 1, 0]],
        "right": [[1, 0, 0], [1, 1, 0]],
        "u": 16,
        "v": 16,
    },
    "network": {
        "name": "Skin",
        "rows": [[[0, 0, 0], [1, 0, 0]], [[0, .5, 0], [.5, .5, .12], [1, .5, 0]],
                 [[0, 1, 0], [1, 1, 0]]],
        "columns": [[[0, 0, 0], [0, 1, 0]], [[.5, 0, 0], [.5, .5, .12], [.5, 1, 0]],
                    [[1, 0, 0], [1, 1, 0]]],
        "u": 8, "v": 8,
    },
    "aperture": {
        "source": "Panel", "name": "Socket", "center": [0.5, 0.5, 0.1],
        "u": [0.16, 0, 0], "v": [0, 0.1, 0], "pinch": 0.6, "crown": 0.015,
    },
    "differential": {"name": "Panel", "vertices": [0]},
    "relax": {"name": "Panel", "limit": 0.005, "preview": True},
    "folds": {
        "name": "Panel", "preview": True,
        "guides": [{"start": [0.1, 0.5, 0], "end": [0.9, 0.5, 0], "width": 0.25, "height": 0.03}],
    },
    "fairness": {
        "name": "Panel",
        "origin": [0.1, 0.1, 1],
        "u": [0.8, 0, 0],
        "v": [0, 0.8, 0],
        "depth": 2,
        "resolution": [65, 65],
        "window": 11,
    },
    "blend": {
        "name": "Shoulder",
        "start": [[i / 16, 1, 0] for i in range(17)],
        "end": [[i / 16, 2, 1] for i in range(17)],
        "before": [[i / 16, 0, 0] for i in range(17)],
        "before2": [[i / 16, -1, 0] for i in range(17)],
        "after": [[i / 16, 2, 2] for i in range(17)],
        "after2": [[i / 16, 2, 3] for i in range(17)],
        "continuity": "G2",
        "steps": 12,
        "tension": 1,
        "closed": False,
    },
    "fit": {
        "objects": ["Hull"],
        "source": [[1, 0, 0]],
        "target": [[1.1, 0, 0]],
        "pins": [[0, 0, 0]],
        "radius": 1,
        "mirror": True,
    },
    "lod": {"source": "Panel", "name": "PanelLow", "ratio": 0.6},
    "bind": {"source": "Panel", "name": "PanelLow", "replace": True},
    "conform": {"source": "Panel", "template": "PanelLow", "name": "Relief",
                "offset": 0.01, "preview": True},
    "paint": {
        "name": "Panel", "attribute": "Tint", "points": [[0.5, 0.5, 0]], "radius": 0.15,
        "color": [0.55, 0.2, 0.08, 1], "preview": True,
    },
    "transfer": {"followers": ["PanelLow"]},
    "trace": {
        "source": "Panel", "name": "Trim", "points": [[0.1, 0.4, 0.1], [0.9, 0.4, 0.1]],
        "spacing": 0.02, "radius": 0.002, "offset": 0.003, "dash": [0.06, 0.03],
    },
    "strands": {"source": "Panel", "name": "Fibers", "count": 48, "length": 0.08,
                "radius": 0.002, "spacing": 0.012, "bend": [0.3, 0, 0], "seed": 4},
    "bounds": {"objects": ["Hull", "Panel"], "strand_radius": False},
    "silhouette": {"objects": ["Hull"], "rows": [0.2, {"at": 0.5, "width": 0.8}, 0.8]},
    "visibility": {"name": "Hull", "occluders": ["Panel"]},
    "audit": {
        "full": True,
        "check_pairs": [{"pair": ["Panel", "Trim"], "mode": "clear", "minimum": 0.0001}],
    },
    "section": {"name": "Hull", "axis": "Z", "at": [0.1, 1, 1.9], "loops": True},
    "sweep": {"moving": ["Panel"], "obstacles": ["Hull"], "axis": [0, 0, 1],
              "distances": [2.1, 2.2, 2.3], "minimum": .001},
    "gap": {"source": "Hull", "target": "Panel"},
    "weld": {"objects": ["Panel", "Shoulder"], "name": "Joined", "tolerance": 0.00001},
    "adapt": {"source": "Panel", "max_length": 0.05, "name": "Refined"},
    "flow": {"source": "Panel", "seeds": [[0.5, 0.5, 0.1]], "offsets": [0.12, 0.23]},
    "shell": {"source": "Shoulder", "thickness": 0.002, "tolerance": 0.00015},
    "thickness": {"objects": ["Shell"], "rules": [{"shell": "Shell", "minimum": 0.0019}]},
    "solve": {
        "objects": ["Hull"],
        "landmarks": {"top": [0, 0, 2], "base": [0, 0, 0]},
        "pins": ["base"],
        "constraints": [{"kind": "distance", "points": ["base", "top"], "value": 2.02}],
        "radius": 1,
    },
    "match": {
        "objects": ["Hull"],
        "views": [
            {
                "matrix": [[0.25, 0, 0, 0.5], [0, 0, -0.25, 0.75], [0, 0, 0, 1]],
                "size": [256, 256],
                "contour": [[0.24, 0.75], [0.76, 0.75], [0.70, 0.25], [0.30, 0.25]],
            },
            {
                "matrix": [[0, 0.25, 0, 0.5], [0, 0, -0.25, 0.75], [0, 0, 0, 1]],
                "size": [256, 256],
                "contour": [[0.25, 0.75], [0.75, 0.75], [0.675, 0.25], [0.25, 0.25]],
            },
        ],
    },
    "reconstruct": {
        "lights": [[1, 0, 1], [-1, 0, 1], [0, 1, 1], [0, -1, 1]],
        "samples": [{"vertex": 144, "intensity": [0.35, 0.45, 0.4, 0.4]}],
    },
    "trim": {
        "name": "Insert",
        "surround": "Surround",
        "gap_uv": 0.01,
        "outline": [[0.15, 0.2], [0.85, 0.2], [0.75, 0.7], [0.5, 0.85], [0.25, 0.7]],
        "patch": {
            "bottom": [[0, 0, 0], [1, 0, 0]],
            "top": [[0, 1, 0], [1, 1, 0]],
            "left": [[0, 0, 0], [0, 0.5, 0.1], [0, 1, 0]],
            "right": [[1, 0, 0], [1, 1, 0]],
        },
    },
    "align": {
        "seams": [
            {
                "a": {"name": "Panel", "rail": list(range(272, 289))},
                "b": {"name": "Shoulder", "rail": list(range(17))},
                "order": 2,
            }
        ],
        "measure_only": True,
    },
    "tape": {"name": "Hull", "label": "Middle", "axis": "Z", "at": 0.85, "recut": True},
    "resize": {"name": "Hull", "targets": {"Middle": 5.6}, "radius": 1.2, "preview": True},
    "morph": {"name": "Panel", "regions": [{"rotation": [0, 0.12, 0]}], "preview": True},
    "optimize": {"name": "Panel", "handles": [{"position": [0.5, 0.5, 0.1], "offset": 0.01}], "radius": 0.48},
}


def command(group, action, options=None):
    options = {} if options is None else options
    if not isinstance(options, dict):
        raise TypeError("Expected a JSON object")
    if group not in ("human", "shape"):
        raise ValueError("Expected human or shape")
    if group == "human":
        from .head import HELP, head

        if action == "help":
            return HELP
        if action == "head":
            return head(**options)
        raise ValueError("Use human help for available commands")
    if action == "help":
        return SHAPES
    builders = {"loft": loft, "patch": patch, "blend": blend, "network": network}
    if action in builders:
        name, args = options.get("name", action.title()), options.copy()
        args.pop("name", None)
        xyz, faces = builders[action](**args)
        obj = make_mesh(name, xyz, faces)
        return {"name": obj.name, "vertices": len(xyz), "faces": len(faces)}
    if action in _OPERATIONS:
        return __getattr__(action)(**options)
    if action in _CHECKS:
        return _CHECKS[action](**options)
    raise ValueError("Use shape help for available commands")
