# SPDX-License-Identifier: GPL-2.0-or-later
"""Ergonomic helpers bridging live Blender MCP sessions, headless scripts, and bl_shape."""

from __future__ import annotations

import math
from pathlib import Path
import re
import tempfile

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

import _bl_cli
import bl_shape


DEFAULT_VIEWS = (
    ("front", 0.0, 8.0),
    ("three_quarter", 38.0, 14.0),
    ("side", 90.0, 6.0),
    ("back", 180.0, 8.0),
)

_AXIS_INDEX = {"X": 0, "Y": 1, "Z": 2}
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def ensure_object_mode() -> str:
    """Switch to Object Mode if needed and return the previous mode."""
    prev = bpy.context.mode
    if prev != "OBJECT":
        if bpy.context.view_layer.objects.active is None:
            raise RuntimeError(f"Cannot leave {prev} mode without an active object")
        bpy.ops.object.mode_set(mode="OBJECT")
    return prev


def _has_cli_render_handler() -> bool:
    return any(
        getattr(h, "__module__", None) == "_bl_cli" and getattr(h, "__name__", None) == "_before_render"
        for h in bpy.app.handlers.render_init
    )


def setup_cycles(backend: str = "AUTO") -> dict:
    """Switch the active scene to Cycles with auto GPU/OIDN/persistent data and pre-render hook.

    Note: this switches `scene.render.engine` to 'CYCLES', updates Cycles user preferences, and
    registers a `render_init` handler for subsequent renders in this process.
    """
    if not _has_cli_render_handler():
        bpy.app.handlers.render_init.append(_bl_cli._before_render)
    return _bl_cli.cycles(backend)


def validate_scene() -> dict:
    """Validate all evaluated scene meshes for topology errors, empty meshes, and NaNs."""
    return _bl_cli.validate()


def inspect_scene() -> dict:
    """Return evaluated scene bounds, active camera/engine, and per-object inventory."""
    return _bl_cli.inspect_scene()


def _find_layer_collection(layer_col, target_col):
    if layer_col.collection == target_col:
        return layer_col
    for child in layer_col.children:
        found = _find_layer_collection(child, target_col)
        if found is not None:
            return found
    return None


def move_to_collection(
    objects: str | bpy.types.Object | list[str | bpy.types.Object],
    collection_name: str,
    *,
    exclusive: bool = True,
    parent: str | None = None,
) -> dict:
    """Link object(s) to a named collection (creating it if needed).

    With exclusive=True (default), unlinks the objects from all other collections (including Scene
    Collection) so toggling the target collection cleanly hides and shows them.
    """
    if isinstance(objects, (str, bpy.types.Object)):
        items = [objects]
    else:
        items = list(objects)
    if not items:
        raise ValueError("objects must be non-empty")

    col = bpy.data.collections.get(collection_name)
    if col is None:
        col = bpy.data.collections.new(collection_name)
        if parent is None:
            bpy.context.scene.collection.children.link(col)
        else:
            pcol = bpy.data.collections.get(parent)
            if pcol is None:
                raise KeyError(f"Unknown parent collection {parent!r}")
            pcol.children.link(col)
    elif parent is not None:
        pcol = bpy.data.collections.get(parent)
        if pcol is None:
            raise KeyError(f"Unknown parent collection {parent!r}")
        if col.name not in pcol.children:
            pcol.children.link(col)

    moved = []
    for item in items:
        obj = bpy.data.objects.get(item) if isinstance(item, str) else item
        if obj is None:
            raise KeyError(f"Unknown object {item!r}")
        if exclusive:
            for existing in list(obj.users_collection):
                if existing != col:
                    existing.objects.unlink(obj)
        if col not in obj.users_collection:
            col.objects.link(obj)
        moved.append(obj.name)

    bpy.context.view_layer.update()
    return {"collection": col.name, "exclusive": bool(exclusive), "objects": moved}


def toggle_collection(name: str, visible: bool = True, recursive: bool = False) -> dict:
    """Show or hide a collection in both viewport and render.

    Defaults to recursive=False so hiding a parent hides its subtree without clobbering
    deliberately hidden child variant collections when the parent is shown again.
    """
    col = bpy.data.collections.get(name)
    if col is None:
        available = sorted(c.name for c in bpy.data.collections)
        raise KeyError(f"Unknown collection {name!r}. Available: {available}")
    hidden = not bool(visible)

    def apply(c):
        c.hide_viewport = hidden
        c.hide_render = hidden
        lc = _find_layer_collection(bpy.context.view_layer.layer_collection, c)
        if lc is not None:
            if not hidden and lc.exclude:
                lc.exclude = False
            lc.hide_viewport = hidden
        if recursive:
            for child in c.children:
                apply(child)

    apply(col)
    bpy.context.view_layer.update()
    lc = _find_layer_collection(bpy.context.view_layer.layer_collection, col)
    direct = list(col.objects)
    measured_visible = [o.name for o in direct if o.visible_get()]
    return {
        "collection": col.name,
        "requested_visible": bool(visible),
        "hide_viewport": bool(col.hide_viewport),
        "hide_render": bool(col.hide_render),
        "excluded": bool(lc.exclude) if lc is not None else False,
        "visible_objects": measured_visible,
        "objects": [o.name for o in (col.all_objects if recursive else direct)],
    }


def check_symmetry(
    name: str,
    *,
    axis: str = "X",
    plane: float = 0.0,
    tolerance: float = 1e-3,
    mode: str = "surface",
    evaluated: bool = True,
) -> dict:
    """Measure bilateral symmetry of a mesh across an axis-aligned world plane.

    mode='surface' (default) measures mirrored-vertex-to-surface distance via BVHTree, so symmetric
    shapes pass even when left/right tessellation differs (e.g. quad_caps or remeshing).
    mode='vertex' measures mirrored-vertex-to-vertex distance via KDTree (strict vertex pairing).
    """
    axis_key = axis.upper()
    if axis_key not in _AXIS_INDEX:
        raise ValueError(f"axis must be X, Y, or Z, got {axis!r}")
    if mode not in {"surface", "vertex"}:
        raise ValueError(f"mode must be 'surface' or 'vertex', got {mode!r}")
    if tolerance <= 0:
        raise ValueError("tolerance must be positive")
    obj = bpy.context.scene.objects.get(name)
    if obj is None or obj.type != "MESH":
        raise ValueError(f"Expected a mesh object in the active scene: {name!r}")

    idx = _AXIS_INDEX[axis_key]
    if evaluated:
        deps = bpy.context.evaluated_depsgraph_get()
        eval_obj = obj.evaluated_get(deps)
        mesh = eval_obj.to_mesh()
        matrix = eval_obj.matrix_world.copy()
    else:
        eval_obj = None
        mesh = obj.data
        matrix = obj.matrix_world.copy()

    try:
        n = len(mesh.vertices)
        if n == 0:
            raise ValueError(f"Mesh {name!r} has no vertices")
        local = np.empty(n * 3, dtype=np.float64)
        mesh.vertices.foreach_get("co", local)
        local = local.reshape((n, 3))
        mat = np.array(matrix, dtype=np.float64)
        world = local @ mat[:3, :3].T + mat[:3, 3]
        if mode == "surface":
            mesh.calc_loop_triangles()
            if len(mesh.loop_triangles) == 0:
                raise ValueError(f"Mesh {name!r} has no faces for surface symmetry check")
            tris = [tuple(lt.vertices) for lt in mesh.loop_triangles]
            bvh = BVHTree.FromPolygons([tuple(v) for v in world], tris)
    finally:
        if eval_obj is not None:
            eval_obj.to_mesh_clear()

    mirrored = world.copy()
    mirrored[:, idx] = 2.0 * float(plane) - mirrored[:, idx]

    dists = np.empty(n, dtype=np.float64)
    if mode == "surface":
        for i, mco in enumerate(mirrored):
            _, _, _, dist = bvh.find_nearest((float(mco[0]), float(mco[1]), float(mco[2])))
            dists[i] = float("inf") if dist is None else dist
    else:
        kd = KDTree(n)
        for i, co in enumerate(world):
            kd.insert((float(co[0]), float(co[1]), float(co[2])), i)
        kd.balance()
        for i, mco in enumerate(mirrored):
            _, _, dist = kd.find((float(mco[0]), float(mco[1]), float(mco[2])))
            dists[i] = dist

    worst_order = np.argsort(dists)[::-1]
    outside = int(np.sum(dists > tolerance))
    worst = [
        {"vertex": int(i), "world": [round(float(x), 6) for x in world[i]], "error": round(float(dists[i]), 6)}
        for i in worst_order[:5]
        if dists[i] > 0
    ]
    return {
        "object": name,
        "axis": axis_key,
        "plane": float(plane),
        "mode": mode,
        "tolerance": float(tolerance),
        "ok": outside == 0,
        "vertex_count": n,
        "outside_tolerance": outside,
        "max_error": round(float(dists.max()), 6),
        "p95_error": round(float(np.percentile(dists, 95)), 6),
        "mean_error": round(float(dists.mean()), 6),
        "worst_samples": worst,
    }


def audit_layers(
    base: str | list[str],
    layers: list[str],
    *,
    minimum: float = 0.001,
    check_between_layers: bool = True,
    allow_pairs: list[tuple[str, str] | list[str]] = (),
    intersections: bool = False,
) -> dict:
    """Audit clearance and non-penetration for stacked layers over one or more base meshes.

    Uses bl_shape.audit's group pair rules (`between` base and layers, and optionally `within`
    layers) minus any explicit `allow_pairs`.
    """
    base_list = [base] if isinstance(base, str) else list(base)
    layer_list = list(layers)
    if not base_list:
        raise ValueError("base must be a mesh name or non-empty list of mesh names")
    if not layer_list:
        raise ValueError("layers must be a non-empty list of mesh names")
    if minimum < 0:
        raise ValueError("minimum must be non-negative")
    overlap_names = set(base_list) & set(layer_list)
    if overlap_names:
        raise ValueError(f"Objects cannot be in both base and layers: {sorted(overlap_names)}")

    allowed = {frozenset(p) for p in allow_pairs}
    rules = []
    for b in base_list:
        for layer in layer_list:
            if frozenset((b, layer)) in allowed:
                rules.append({"pair": [b, layer], "mode": "allow"})
            else:
                rules.append({"pair": [b, layer], "minimum": minimum})
    if check_between_layers and len(layer_list) > 1:
        for i, a in enumerate(layer_list):
            for b in layer_list[i + 1:]:
                if frozenset((a, b)) in allowed:
                    rules.append({"pair": [a, b], "mode": "allow"})
                else:
                    rules.append({"pair": [a, b], "minimum": minimum})

    all_objects = [*base_list, *layer_list]
    audit_report = bl_shape.audit(
        objects=all_objects,
        intersections=intersections,
        check_pairs=rules,
    )

    gaps = {}
    for layer in layer_list:
        best = None
        for b in base_list:
            g = bl_shape.gap(layer, b)
            min_d, med_d, max_d = g["min_median_max"]
            entry = {
                "base": b,
                "min_distance": round(float(min_d), 6),
                "median_distance": round(float(med_d), 6),
                "max_distance": round(float(max_d), 6),
                "overlap_pairs": int(g["overlap_pairs"]),
                "closest_point": [round(float(x), 6) for x in g["closest_point"]],
            }
            if best is None or entry["overlap_pairs"] > best["overlap_pairs"] or (
                entry["overlap_pairs"] == best["overlap_pairs"] and entry["min_distance"] < best["min_distance"]
            ):
                best = entry
        gaps[layer] = best

    return {
        "ok": bool(audit_report["ok"]),
        "base": base_list,
        "layers": layer_list,
        "minimum": float(minimum),
        "gaps_to_base": gaps,
        "issues": audit_report.get("issues", []),
        "contacts": audit_report.get("contacts", []),
    }


def _collect_targets(targets):
    scene = bpy.context.scene
    if targets is None:
        objs = [
            o for o in scene.objects
            if o.type in {"MESH", "CURVE", "SURFACE", "FONT", "CURVES"}
            and not o.hide_render
            and o.visible_get()
        ]
    else:
        objs = []
        for name in targets:
            obj = scene.objects.get(name)
            if obj is None:
                raise KeyError(f"Object not found in active scene: {name!r}")
            objs.append(obj)
    if not objs:
        raise ValueError("No visible target objects to frame")
    return objs


def _world_bbox(objs):
    deps = bpy.context.evaluated_depsgraph_get()
    mins = np.array([math.inf, math.inf, math.inf], dtype=np.float64)
    maxs = np.array([-math.inf, -math.inf, -math.inf], dtype=np.float64)
    for obj in objs:
        ev = obj.evaluated_get(deps)
        mat = ev.matrix_world
        for corner in ev.bound_box:
            w = mat @ Vector(corner)
            mins = np.minimum(mins, (w.x, w.y, w.z))
            maxs = np.maximum(maxs, (w.x, w.y, w.z))
    if not np.isfinite(mins).all() or not np.isfinite(maxs).all():
        raise ValueError("Target objects have degenerate bounding boxes")
    return Vector(mins), Vector(maxs)


def _stitch_contact_sheet(paths: list[Path], out_path: Path, columns: int = 2) -> str:
    """Combine rendered PNGs into a grid contact sheet using Pillow or Blender's Image API."""
    if not paths:
        raise ValueError("No images to stitch")
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        Image = None

    out_path = Path(out_path).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if Image is not None:
        imgs = [(p.stem, Image.open(p).convert("RGBA")) for p in paths]
        w, h = imgs[0][1].size
        cols = min(max(1, columns), len(imgs))
        rows = math.ceil(len(imgs) / cols)
        sheet = Image.new("RGBA", (cols * w, rows * h), (28, 28, 32, 255))
        draw = ImageDraw.Draw(sheet)
        for idx, (label, img) in enumerate(imgs):
            r, c = divmod(idx, cols)
            resized = img if img.size == (w, h) else img.resize((w, h))
            sheet.paste(resized, (c * w, r * h))
            draw.rectangle([c * w + 8, r * h + 8, c * w + 14 + len(label) * 7, r * h + 28], fill=(0, 0, 0, 180))
            draw.text((c * w + 12, r * h + 12), label, fill=(240, 240, 240, 255))
        sheet.save(out_path)
        return str(out_path)

    loaded = []
    try:
        for p in paths:
            im = bpy.data.images.load(str(p), check_existing=False)
            loaded.append(im)
        w, h = loaded[0].size
        cols = min(max(1, columns), len(loaded))
        rows = math.ceil(len(loaded) / cols)
        canvas = np.zeros((rows * h, cols * w, 4), dtype=np.float32)
        canvas[:, :, :3] = 0.11
        canvas[:, :, 3] = 1.0
        for idx, im in enumerate(loaded):
            iw, ih = im.size
            if (iw, ih) != (w, h):
                raise ValueError(f"Mismatched view dimensions: {(iw, ih)} vs {(w, h)}")
            arr = np.empty(iw * ih * 4, dtype=np.float32)
            im.pixels.foreach_get(arr)
            arr = arr.reshape((ih, iw, 4))
            r, c = divmod(idx, cols)
            y0 = (rows - 1 - r) * h
            x0 = c * w
            canvas[y0:y0 + h, x0:x0 + w, :] = arr
        out_im = bpy.data.images.new("_bl_contact_sheet", width=cols * w, height=rows * h, alpha=True)
        try:
            out_im.pixels.foreach_set(canvas.ravel())
            out_im.filepath_raw = str(out_path)
            out_im.file_format = "PNG"
            out_im.save()
        finally:
            bpy.data.images.remove(out_im)
    finally:
        for im in loaded:
            bpy.data.images.remove(im)
    return str(out_path)


def _create_studio_world() -> bpy.types.World:
    world = bpy.data.worlds.new("_bl_helper_world")
    if hasattr(world, "use_nodes"):
        world.use_nodes = True
    bg = next((n for n in world.node_tree.nodes if n.type == "BACKGROUND"), None)
    if bg is not None:
        bg.inputs[0].default_value = (0.22, 0.23, 0.25, 1.0)
        bg.inputs[1].default_value = 0.65
    return world


def render_views(
    out_dir: str | Path,
    *,
    targets: list[str] | None = None,
    views: tuple[tuple[str, float, float], ...] | list[tuple[str, float, float]] | None = None,
    resolution: tuple[int, int] = (768, 768),
    samples: int = 16,
    engine: str | None = None,
    lens: float = 50.0,
    ortho: bool = False,
    padding: float = 1.25,
    lighting: str = "studio",
    focus_center: tuple[float, float, float] | list[float] | None = None,
    focus_radius: float | None = None,
    contact_sheet: str | Path | None = None,
    columns: int = 2,
) -> dict:
    """Render multi-angle inspection images cleanly, restoring all scene and render settings.

    Each view tuple is (label, azimuth_deg, elevation_deg), where azimuth 0 looks from -Y toward +Y
    (Blender standard front), +90 looks from +X (right side), and 180 looks from +Y (back).
    Pass focus_center and focus_radius to frame a close-up region without splitting meshes.
    """
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    view_list = list(DEFAULT_VIEWS if views is None else views)
    if not view_list:
        raise ValueError("views must be non-empty")
    for label, _, _ in view_list:
        if not isinstance(label, str) or not _LABEL_RE.match(label):
            raise ValueError(f"Invalid view label {label!r}; use simple filename tokens without paths")
    if lighting not in {"studio", "none"}:
        raise ValueError("lighting must be 'studio' or 'none'")
    if (focus_center is None) != (focus_radius is None):
        raise ValueError("Specify both focus_center and focus_radius together, or neither")

    if focus_center is not None:
        center = Vector(focus_center)
        radius = float(focus_radius)
        if radius <= 0:
            raise ValueError("focus_radius must be positive")
        extent = Vector((radius * 2.0, radius * 2.0, radius * 2.0))
    else:
        objs = _collect_targets(targets)
        bmin, bmax = _world_bbox(objs)
        center = (bmin + bmax) * 0.5
        extent = bmax - bmin
        radius = max(extent.length * 0.5, 1e-3)

    scene = bpy.context.scene
    render = scene.render
    has_media = hasattr(render.image_settings, "media_type")
    cycles_addon = bpy.context.preferences.addons.get("cycles")
    cycles_prefs = cycles_addon.preferences if cycles_addon is not None else None

    saved = {
        "camera": scene.camera,
        "world": scene.world,
        "engine": render.engine,
        "res_x": render.resolution_x,
        "res_y": render.resolution_y,
        "res_pct": render.resolution_percentage,
        "filepath": render.filepath,
        "media_type": render.image_settings.media_type if has_media else None,
        "file_format": render.image_settings.file_format,
        "color_mode": render.image_settings.color_mode,
        "use_ext": render.use_file_extension,
        "use_persistent_data": render.use_persistent_data,
        "cycles_samples": scene.cycles.samples if hasattr(scene, "cycles") else None,
        "cycles_device": scene.cycles.device if hasattr(scene, "cycles") else None,
        "cycles_denoising_gpu": scene.cycles.denoising_use_gpu if hasattr(scene, "cycles") else None,
        "eevee_samples": scene.eevee.taa_render_samples if hasattr(scene, "eevee") else None,
        "cycles_policy": _bl_cli._cycles_policy,
        "prefs_compute_type": cycles_prefs.compute_device_type if cycles_prefs is not None else None,
        "prefs_devices": (
            [(d.id, d.use) for d in cycles_prefs.devices] if cycles_prefs is not None else None
        ),
        "light_hide_render": [(o, o.hide_render) for o in scene.objects if o.type == "LIGHT"],
    }

    temp_objects = []
    temp_data = []
    rendered_paths = []
    try:
        chosen_engine = engine
        if chosen_engine is None and bpy.app.background:
            chosen_engine = "CYCLES"
        if chosen_engine is not None:
            try:
                render.engine = chosen_engine
            except TypeError as exc:
                raise ValueError(f"Unsupported render engine {chosen_engine!r}: {exc}") from None

        if render.engine == "CYCLES":
            _bl_cli._configure_cycles(scene, "AUTO")
            scene.cycles.samples = int(samples)
        elif render.engine in {"BLENDER_EEVEE", "BLENDER_EEVEE_NEXT"}:
            scene.eevee.taa_render_samples = int(samples)

        render.resolution_x = int(resolution[0])
        render.resolution_y = int(resolution[1])
        render.resolution_percentage = 100
        if has_media and render.image_settings.media_type != "IMAGE":
            render.image_settings.media_type = "IMAGE"
        render.image_settings.file_format = "PNG"
        if render.film_transparent:
            render.image_settings.color_mode = "RGBA"
        render.use_file_extension = False

        cam_data = bpy.data.cameras.new("_bl_helper_cam")
        temp_data.append((bpy.data.cameras, cam_data))
        aspect = resolution[0] / max(1, resolution[1])
        cam_data.type = "ORTHO" if ortho else "PERSP"
        cam_data.lens = float(lens)
        cam_data.sensor_fit = "AUTO"

        # Bounding-sphere diameter guarantees zero border clipping from any azimuth/elevation.
        sphere_diam = 2.0 * radius * float(padding)
        if aspect >= 1.0:
            cam_data.ortho_scale = sphere_diam * aspect
            h_fov = 2.0 * math.atan(cam_data.sensor_width / (2.0 * cam_data.lens))
            v_fov = 2.0 * math.atan(math.tan(h_fov * 0.5) / aspect)
        else:
            cam_data.ortho_scale = sphere_diam / aspect
            v_fov = 2.0 * math.atan(cam_data.sensor_width / (2.0 * cam_data.lens))
            h_fov = 2.0 * math.atan(math.tan(v_fov * 0.5) * aspect)

        cam_data.clip_start = max(1e-4, radius * 0.01)
        cam_data.clip_end = max(100.0, radius * 50.0)
        cam_obj = bpy.data.objects.new("_bl_helper_cam", cam_data)
        scene.collection.objects.link(cam_obj)
        temp_objects.append(cam_obj)
        scene.camera = cam_obj

        if lighting == "studio":
            for lobj, _ in saved["light_hide_render"]:
                lobj.hide_render = True
            studio_world = _create_studio_world()
            temp_data.append((bpy.data.worlds, studio_world))
            scene.world = studio_world

            specs = [
                ("_bl_key", (1.8, -2.2, 2.0), 40.0 * radius * radius, radius * 1.4, (1.0, 0.98, 0.95)),
                ("_bl_fill", (-2.0, -1.6, 1.0), 16.0 * radius * radius, radius * 1.8, (0.90, 0.95, 1.0)),
                ("_bl_rim", (0.4, 2.4, 1.8), 24.0 * radius * radius, radius * 1.2, (0.96, 0.98, 1.0)),
            ]
            for lname, offset, energy, size, color in specs:
                ldata = bpy.data.lights.new(lname, "AREA")
                ldata.energy = float(energy)
                ldata.size = float(size)
                ldata.color = color
                temp_data.append((bpy.data.lights, ldata))
                lobj = bpy.data.objects.new(lname, ldata)
                lobj.location = center + Vector(offset) * radius
                lobj.rotation_euler = (center - lobj.location).to_track_quat("-Z", "Y").to_euler()
                scene.collection.objects.link(lobj)
                temp_objects.append(lobj)

        min_fov = min(h_fov, v_fov)
        distance = (radius * float(padding)) / max(math.sin(min_fov * 0.5), 1e-3)

        with tempfile.TemporaryDirectory(dir=out_path, prefix=".render-") as stage:
            stage_dir = Path(stage)
            for label, az_deg, el_deg in view_list:
                az = math.radians(float(az_deg))
                el = math.radians(float(el_deg))
                dx = math.sin(az) * math.cos(el)
                dy = -math.cos(az) * math.cos(el)
                dz = math.sin(el)
                cam_obj.location = center + Vector((dx, dy, dz)) * distance
                cam_obj.rotation_euler = (center - cam_obj.location).to_track_quat("-Z", "Y").to_euler()
                staged_file = stage_dir / f"{label}.png"
                target_file = out_path / f"{label}.png"
                render.filepath = str(staged_file)
                status = bpy.ops.render.render(write_still=True)
                if "FINISHED" not in status or not staged_file.is_file() or staged_file.stat().st_size == 0:
                    raise RuntimeError(f"Render failed for view {label!r}: status={sorted(status)}")
                staged_file.replace(target_file)
                rendered_paths.append(target_file)

        sheet_path = None
        if contact_sheet is not None:
            sheet_target = Path(contact_sheet)
            if not sheet_target.is_absolute():
                sheet_target = out_path / sheet_target
            sheet_path = _stitch_contact_sheet(rendered_paths, sheet_target, columns=columns)

        return {
            "files": [str(p) for p in rendered_paths],
            "contact_sheet": sheet_path,
            "engine": render.engine,
            "center": [round(float(c), 4) for c in center],
            "extent": [round(float(e), 4) for e in extent],
        }
    finally:
        for obj in temp_objects:
            bpy.data.objects.remove(obj, do_unlink=True)
        for lobj, prev_hide in saved["light_hide_render"]:
            if lobj.name in bpy.data.objects:
                lobj.hide_render = prev_hide
        scene.camera = saved["camera"]
        scene.world = saved["world"]
        for collection, datablock in temp_data:
            if datablock.users == 0:
                collection.remove(datablock)
        render.engine = saved["engine"]
        render.resolution_x = saved["res_x"]
        render.resolution_y = saved["res_y"]
        render.resolution_percentage = saved["res_pct"]
        render.filepath = saved["filepath"]
        if has_media and saved["media_type"] is not None:
            render.image_settings.media_type = saved["media_type"]
        render.image_settings.file_format = saved["file_format"]
        render.image_settings.color_mode = saved["color_mode"]
        render.use_file_extension = saved["use_ext"]
        render.use_persistent_data = saved["use_persistent_data"]
        if saved["cycles_samples"] is not None:
            scene.cycles.samples = saved["cycles_samples"]
        if saved["cycles_device"] is not None:
            scene.cycles.device = saved["cycles_device"]
        if saved["cycles_denoising_gpu"] is not None:
            scene.cycles.denoising_use_gpu = saved["cycles_denoising_gpu"]
        if saved["eevee_samples"] is not None:
            scene.eevee.taa_render_samples = saved["eevee_samples"]
        _bl_cli._cycles_policy = saved["cycles_policy"]
        if cycles_prefs is not None and saved["prefs_compute_type"] is not None:
            cycles_prefs.compute_device_type = saved["prefs_compute_type"]
            if saved["prefs_devices"] is not None:
                prev_map = dict(saved["prefs_devices"])
                for dev in cycles_prefs.devices:
                    if dev.id in prev_map:
                        dev.use = prev_map[dev.id]
