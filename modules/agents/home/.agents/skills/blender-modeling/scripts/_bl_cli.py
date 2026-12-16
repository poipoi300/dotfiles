# SPDX-License-Identifier: GPL-2.0-or-later
# Modified for BlenderCLI on 2026-12-13. Share script definitions within a session.
"""Command mode for Blender's embedded Python. No socket, add-on or second process."""
import json
import math
import os
from pathlib import Path
import runpy
import sys
import time
import traceback

import bpy

# Fixed arity keeps negative numbers and filenames unambiguous. The two
# modelling groups also accept a bare help action or an options-free head.
VERBS = {
    "help": "", "new": "", "open": "file", "save": "file",
    "shape": "action json", "human": "action json",
    "inspect": "", "validate": "", "frame": "number",
    "select": "name", "get": "rna_path", "set": "rna_path json",
    "ops": "filter", "describe": "operator", "op": "operator json",
    "import": "file", "export": "file", "render": "file", "cycles": "backend",
    "preview": "file.png", "checkpoint": "label", "undo": "", "redo": "",
    "run": "script.py", "eval": "expression", "exec": "code", "script": "code",
}

FORMATS = {
    "glb": ("import_scene.gltf", "export_scene.gltf"),
    "gltf": ("import_scene.gltf", "export_scene.gltf"),
    "fbx": ("import_scene.fbx", "export_scene.fbx"),
    "obj": ("wm.obj_import", "wm.obj_export"),
    "stl": ("wm.stl_import", "wm.stl_export"),
    "ply": ("wm.ply_import", "wm.ply_export"),
    "abc": ("wm.alembic_import", "wm.alembic_export"),
    **{fmt: ("wm.usd_import", "wm.usd_export") for fmt in ("usd", "usda", "usdc", "usdz")},
}


# These operations use data blocks directly. They do not require a selected
# object, a particular layout, an event queue or a redraw.
PRIMITIVES = {
    "cube": ("create_cube", {"size": 2.0}),
    "plane": ("create_grid", {"x_segments": 1, "y_segments": 1, "size": 1.0}),
    "sphere": ("create_uvsphere", {"u_segments": 32, "v_segments": 16, "radius": 1.0}),
    "icosphere": ("create_icosphere", {"subdivisions": 2, "radius": 1.0}),
    "cylinder": ("create_cone", {"segments": 32, "radius1": 1.0, "radius2": 1.0,
                                 "depth": 2.0, "cap_ends": True}),
    "cone": ("create_cone", {"segments": 32, "radius1": 1.0, "radius2": 0.0,
                             "depth": 2.0, "cap_ends": True}),
}

BOX_DEFAULTS = {"size": [2, 2, 2], "radius": 0.15, "segments": 8}


def primitive_operators():
    # Discover the factory operators registered in this build. Keep the direct
    # BMesh path for common shapes and its existing argument names.
    result = {}
    for module in ("mesh", "curve", "surface"):
        for method in dir(getattr(bpy.ops, module)):
            if method.startswith("primitive_") and method.endswith("_add"):
                kind = method[len("primitive_"):-len("_add")]
                if kind == "nurbs_surface_surface":
                    kind = "nurbs_surface"
                if kind not in PRIMITIVES:
                    result[kind] = f"{module}.{method}"
    return result


def rounded_box(bm, shape):
    import bmesh
    from mathutils import Matrix
    if shape.keys() - BOX_DEFAULTS.keys():
        raise ValueError(f"Expected rounded_box parameters like {BOX_DEFAULTS}")
    options = BOX_DEFAULTS | shape
    size, radius, segments = options["size"], options["radius"], options["segments"]
    if len(size) != 3 or not 0 < radius < min(size) / 2:
        raise ValueError("Use three dimensions and a positive radius below half the shortest side")
    if type(segments) is not int or not 1 <= segments <= 128:
        raise ValueError("Use 1 to 128 bevel segments")
    # Bake dimensions before beveling to keep a circular radius on uneven sides.
    bmesh.ops.create_cube(bm, size=1, matrix=Matrix.Diagonal((*size, 1)))
    result = bmesh.ops.bevel(bm, geom=list(bm.edges), offset=radius, segments=segments,
                             affect='EDGES', profile=0.5)
    for face in result["faces"]:
        face.smooth = True


def operator_primitive(op, name, shape, options):
    # A primitive operator in edit mode would append to the active mesh.
    if bpy.context.mode != 'OBJECT' or shape.get("enter_editmode"):
        raise ValueError("Named creation needs Object Mode. Use op to add to an edit mesh.")
    layer = bpy.context.view_layer
    layer.update()
    active = layer.objects.active
    selected = list(bpy.context.selected_objects)
    try:
        invoke(op, shape, object_mode=True)
        obj = layer.objects.active
        if obj is None or obj == active:
            raise RuntimeError(f"{op} did not create an object")
        try:
            obj.name = name
            obj.data.name = obj.name
            properties(obj, options)
            return obj.name
        except Exception:
            data = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            if data.users == 0:
                bpy.data.batch_remove(ids=[data])
            raise
    finally:
        for ob in bpy.context.selected_objects:
            ob.select_set(False)
        for ob in selected:
            ob.select_set(True)
        layer.objects.active = active


def properties(owner, values, *, restore=False):
    if not isinstance(values, dict):
        raise ValueError("Expected a JSON object of RNA properties")
    for key in values:
        prop = owner.bl_rna.properties.get(key)
        if not prop or prop.is_readonly:
            raise ValueError(f"{owner.bl_rna.identifier}.{key} is missing or read-only")
    previous = []
    try:
        for key, value in values.items():
            if restore:
                prop = owner.bl_rna.properties[key]
                old = getattr(owner, key)
                if getattr(prop, 'is_array', False):
                    # Mathutils vectors reference live RNA storage. Snapshot their values.
                    old = old.copy() if hasattr(old, 'copy') else tuple(old)
                if key == 'name' and (not isinstance(value, str) or not value or
                                      len(value.encode()) > 63 or
                                      (value != owner.name and value in bpy.data.objects)):
                    raise ValueError("Expected a new object name of 1..63 UTF-8 bytes")
            set_property(owner, key, value)
            if restore:
                previous.append((key, old))
    except Exception:
        for key, old in reversed(previous):
            setattr(owner, key, old)
        raise


def set_property(owner, key, value):
    prop = owner.bl_rna.properties[key]
    if prop.type == 'POINTER':
        if isinstance(value, str) and prop.fixed_type.identifier == "Object":
            value = bpy.data.objects[value]
        elif isinstance(value, dict) and value.keys() == {"$ref"}:
            value = resolve(value["$ref"])
    elif prop.type == 'ENUM' and prop.is_enum_flag and isinstance(value, list):
        value = set(value)
    setattr(owner, key, value)


def add(kind, name, options):
    import bmesh
    if not isinstance(options, dict):
        raise ValueError("add requires a JSON object")
    if not isinstance(name, str) or not name or name in bpy.data.objects or len(name.encode()) > 63:
        raise ValueError(f"Expected a new object name, got {name!r}")
    if "name" in options:
        raise ValueError("Use the name argument to add. Rename existing objects with edit.")
    options = options.copy()
    shape = options.pop("shape", {})
    if not isinstance(shape, dict):
        raise ValueError("shape must be a JSON object")
    data = obj = None
    try:
        if kind in PRIMITIVES or kind == "rounded_box":
            data = bpy.data.meshes.new(name)
            bm = bmesh.new()
            try:
                if kind == "rounded_box":
                    rounded_box(bm, shape)
                else:
                    factory, defaults = PRIMITIVES[kind]
                    if unknown := shape.keys() - defaults.keys():
                        raise ValueError(f"Unknown {kind} parameters: {sorted(unknown)}. Defaults: {defaults}")
                    getattr(bmesh.ops, factory)(bm, **(defaults | shape))
                bm.to_mesh(data)
            finally:
                bm.free()
        elif kind == "mesh":
            data = bpy.data.meshes.new(name)
            data.from_pydata(shape["vertices"], shape.get("edges", []), shape["faces"])
            if data.validate():
                raise ValueError("Invalid mesh topology")
        elif kind == "camera":
            data = bpy.data.cameras.new(name)
            properties(data, shape)
        elif kind in {"sun", "spot", "area", "point"}:
            data = bpy.data.lights.new(name, kind.upper())
            properties(data, shape)
        elif kind != "empty" or shape:
            op = primitive_operators().get(kind)
            if op:
                return operator_primitive(op, name, shape, options)
            raise ValueError(f"Unknown kind or unsupported shape: {kind}. See help or ops primitive_")
        obj = bpy.data.objects.new(name, data)
        properties(obj, options)
        bpy.context.scene.collection.objects.link(obj)
        if kind == "camera":
            bpy.context.scene.camera = obj
        return obj.name
    except Exception:
        if obj is not None:
            bpy.data.objects.remove(obj, do_unlink=True)
        if data is not None:
            bpy.data.batch_remove(ids=[data])
        raise


def named(verb, args):
    from mathutils import Vector
    if verb == "add":
        return add(*args)
    obj = bpy.context.scene.objects[args[0]]
    if verb == "copies":
        # Object.copy keeps the mesh, materials and animation linked. Defer
        # dependency graph evaluation until a subsequent command needs it.
        specs = args[1]
        if not isinstance(specs, list) or not all(isinstance(spec, dict) for spec in specs):
            raise ValueError("Expected a list of objects with a name and optional RNA properties")
        names = [spec.get("name") for spec in specs]
        if any(not isinstance(n, str) or not n or n in bpy.data.objects for n in names):
            raise ValueError("Each copy requires a new object name")
        if len(set(names)) != len(names):
            raise ValueError("Copy names must be unique")
        created = []
        try:
            for spec in specs:
                copy = obj.copy()
                created.append(copy)
                properties(copy, spec)
                if copy.name != spec["name"]:
                    raise ValueError(f"Cannot assign exact name {spec['name']!r}")
                bpy.context.scene.collection.objects.link(copy)
        except Exception:
            for copy in reversed(created):
                bpy.data.objects.remove(copy, do_unlink=True)
            raise
        return names
    if verb == "edit":
        properties(obj, args[1], restore=True)
        return obj.name
    if verb == "remove":
        bpy.data.objects.remove(obj, do_unlink=True)
        return args[0]
    if verb == "aim":
        bpy.context.view_layer.update()
        direction = Vector(args[1]) - obj.matrix_world.translation
        if not direction.length:
            raise ValueError("Target coincides with the object")
        rot = direction.to_track_quat('-Z', 'Y')
        matrix = obj.matrix_world
        obj.matrix_world = matrix.LocRotScale(matrix.translation, rot, matrix.to_scale())
        return obj.name
    if verb == "key":
        if not obj.keyframe_insert(data_path=args[1], frame=float(args[2])):
            raise ValueError(f"Cannot key {args[1]}")
        return args[1]
    if verb == "modifier":
        mod = obj.modifiers.new(name=args[1].title(), type=args[1].upper())
        try:
            properties(mod, args[2])
        except Exception:
            obj.modifiers.remove(mod)
            raise
        return mod.name
    if verb == "material":
        if not hasattr(obj.data, "materials"):
            raise ValueError(f"{obj.type} has no materials")
        mat = bpy.data.materials.get(args[1])
        created = mat is None
        if created:
            mat = bpy.data.materials.new(args[1])
        try:
            shader = next(node for node in mat.node_tree.nodes if node.type == 'BSDF_PRINCIPLED')
            for key, val in args[2].items():
                shader.inputs[key].default_value = val
            if "Base Color" in args[2]:
                mat.diffuse_color = args[2]["Base Color"]
            obj.active_material = mat
        except Exception:
            if created:
                bpy.data.materials.remove(mat)
            raise
        return mat.name


NAMED = {
    "copies": "source json",
    "add": "kind name json", "edit": "name json", "aim": "name json",
    "key": "name data_path frame", "modifier": "name type json",
    "material": "name material json", "remove": "name",
}
VERBS.update(NAMED)


def operator(name):
    module, method = name.removeprefix("bpy.ops.").split(".")
    if not all(s.isidentifier() and not s.startswith("_") for s in (module, method)):
        raise ValueError("Expected an operator like mesh.primitive_cube_add")
    fn = getattr(getattr(bpy.ops, module), method)
    try:
        rna = fn.get_rna_type()
    except KeyError:
        raise ValueError(f"Unknown operator {name}. Use ops to search registered operators.") from None
    return fn, rna


def describe(name):
    fn, rna = operator(name)
    props = {}
    for prop in rna.properties:
        if prop.identifier == "rna_type":
            continue
        item = {"type": prop.type, "description": prop.description}
        if prop.type == 'ENUM':
            item["choices"] = list(prop.enum_items.keys())
            item["flags"] = prop.is_enum_flag
        if getattr(prop, "is_array", False):
            item["size"] = prop.array_length
        props[prop.identifier] = item
    return {"name": name, "description": rna.description, "ready": fn.poll(), "properties": props}


def invoke(name, args, *, object_mode=False):
    if not isinstance(args, dict):
        raise ValueError("Operator arguments must be a JSON object")
    fn, rna = operator(name)
    props = rna.properties
    if object_mode and "enter_editmode" in props:
        args = dict(args, enter_editmode=False)
    for key, value in args.items():
        prop = props.get(key)
        if prop is None or key == "rna_type":
            raise ValueError(f"Unknown parameter {key!r} for {name}. Try describe {name}.")
        if prop.type == 'ENUM' and prop.is_enum_flag and isinstance(value, list):
            args[key] = set(value)
    # Only execute. Never open an interactive file selector or request a mouse gesture.
    status = fn("EXEC_DEFAULT", **args)
    if 'FINISHED' not in status:
        raise RuntimeError(f"{name} returned {sorted(status)}")
    return sorted(status)


def invoke_in_context(name, args, area_type=None):
    if not area_type:
        return invoke(name, args)
    # A saved screen can supply an editor context without a desktop window.
    # Do not change layout or try to run modal tools.
    window = bpy.context.window
    if window:
        for area in window.screen.areas:
            if area.type == area_type:
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                if region:
                    with bpy.context.temp_override(window=window, area=area, region=region):
                        return invoke(name, args)
    raise ValueError(f"No {area_type} area in the current workspace")


def inspect_scene():
    from bl_shape.inspection import bounds

    scene = bpy.context.scene
    summary = bounds(details=True)
    measured = {r["name"]: r for r in summary.pop("objects")}
    objects = []
    for ob in scene.objects:
        row = measured.get(ob.name)
        if row is None:
            row = {"name": ob.name, "type": ob.type, "dimensions": list(ob.dimensions), "world_bounds": None}
        row["position"] = list(ob.matrix_world.translation)
        objects.append(row)
    return {
        "file": bpy.data.filepath, "scene": scene.name,
        "frame": scene.frame_current, "engine": scene.render.engine,
        "camera": scene.camera.name if scene.camera else None,
        "bounds": summary, "objects": objects,
    }


def validate():
    # Mesh.validate() repairs its input. Only ever call it on a temporary copy.
    problems = []
    faces = vertices = meshes = 0
    deps = bpy.context.evaluated_depsgraph_get()
    for ob in bpy.context.scene.objects:
        if ob.type != 'MESH':
            continue
        evaluated = ob.evaluated_get(deps)
        mesh = evaluated.to_mesh()
        try:
            meshes += 1
            faces += len(mesh.polygons)
            vertices += len(mesh.vertices)
            if not mesh.vertices:
                problems.append([ob.name, "empty mesh"])
                continue
            if bpy.app.version < (5, 4, 0):
                # Stock Blender 5.0 can silently repair NaN positions in Mesh.validate().
                import numpy as np
                coords = np.empty(len(mesh.vertices) * 3, dtype=np.float32)
                mesh.vertices.foreach_get("co", coords)
                if not np.isfinite(coords).all():
                    problems.append([ob.name, "non-finite vertex position"])
                    continue
            if mesh.validate(clean_customdata=False):
                problems.append([ob.name, "invalid topology or attributes"])
        finally:
            evaluated.to_mesh_clear()
    if problems:
        raise ValueError(f"Mesh checks failed: {problems!r}")
    return {"meshes": meshes, "vertices": vertices, "faces": faces}


def resolve(path):
    owner, sep, rest = path.partition(".")
    root = {"scene": bpy.context.scene, "data": bpy.data, "context": bpy.context}.get(owner)
    if not root or not sep:
        raise ValueError("Use a path starting with scene., data. or context.")
    return root.path_resolve(rest)


# Cache plain device metadata, never RNA references. Loading a file or
# resetting factory settings can replace the Preferences and Scene instances.
_cycles_policy = "AUTO"
_device_cache = {}
_last_device = None


def _detect_device(prefs, backend, *, automatic=False):
    # An explicit Metal request can include devices excluded from automatic selection.
    auto_metal = automatic and backend == "METAL"
    key = ("AUTO", backend) if auto_metal else backend
    if key in _device_cache:
        return _device_cache[key]
    if backend == "CPU":
        return ("CPU", (), ("CPU",), False)
    if backend == "AUTO":
        # Prefer hardware ray tracing. Do not initialize every installed driver.
        for candidate in ("OPTIX", "METAL", "CUDA", "HIP", "ONEAPI"):
            try:
                result = _detect_device(prefs, candidate, automatic=True)
            except (RuntimeError, ValueError, OSError):
                continue
            break
        else:
            result = _detect_device(prefs, "CPU")
    else:
        supported = [key for key, *_ in prefs.get_device_types(bpy.context) if key != "NONE"]
        if backend not in supported:
            raise ValueError(f"Choose auto, scene, cpu or a compiled GPU backend from {supported}")
        devices = []
        for device in prefs.get_device_list(backend):
            if hasattr(device, "meets_driver_requirement"):
                if device.type == backend and device.meets_driver_requirement:
                    devices.append((device.id, device.name, device.has_openimagedenoise))
            elif device[1] == backend:
                # Blender 5.0 returns (name, type, id, ..., OIDN, ...) tuples.
                devices.append((device[2], device[0], device[5]))
        if auto_metal:
            # Apple exposes a Metal display device in a VM. Cycles can enumerate it but
            # wait indefinitely on a render. Filter only that device, leaving physical
            # GPUs eligible and offscreen graphics contexts untouched.
            devices = [d for d in devices if "paravirtual" not in d[0].casefold()]
        if not devices:
            raise RuntimeError(f"No compatible {backend} device detected")
        ids, names, oidn = zip(*devices)
        result = (backend, ids, names, any(oidn))
    _device_cache[key] = result
    return result


def _configure_cycles(scene, policy):
    global _last_device
    addon = bpy.context.preferences.addons.get("cycles")
    if not addon:
        raise RuntimeError("Cycles is not enabled")
    prefs = addon.preferences
    backend, ids, names, oidn = _detect_device(prefs, policy)
    if ids:
        # Factory resets may discard the device entries. Repopulate only if needed.
        if not set(ids).issubset(d.id for d in prefs.devices):
            prefs.get_device_list(backend)
        if prefs.compute_device_type != backend:
            prefs.compute_device_type = backend
        for device in prefs.devices:
            if device.type in (backend, "CPU") and device.use != (device.id in ids):
                device.use = device.id in ids
    target = "GPU" if ids else "CPU"
    if scene.cycles.device != target:
        scene.cycles.device = target
    if scene.cycles.denoising_use_gpu != oidn:
        scene.cycles.denoising_use_gpu = oidn
    if not scene.render.use_persistent_data:
        scene.render.use_persistent_data = True
    if _last_device != (backend, names):
        print(f"Cycles {backend} ({', '.join(names)})", file=sys.stderr)
        _last_device = (backend, names)
    return {"backend": backend, "devices": names, "persistent": True,
            "denoiser": scene.cycles.denoiser if scene.cycles.use_denoising else None,
            "gpu_oidn": oidn}


@bpy.app.handlers.persistent
def _before_render(scene, *_):
    # Called before the render pipeline copies scene settings, including
    # animation and direct bpy.ops.render.render calls from scripts.
    if scene.render.engine == "CYCLES" and _cycles_policy != "SCENE":
        _configure_cycles(scene, _cycles_policy)


def cycles(backend):
    global _cycles_policy
    policy = backend.upper()
    if policy == "SCENE":
        _cycles_policy = policy
        return {"backend": "SCENE"}
    scene = bpy.context.scene
    result = _configure_cycles(scene, policy)
    scene.render.engine = "CYCLES"
    _cycles_policy = policy
    return result


def preview(path):
    """Produce a fresh draft without changing the authored final settings."""
    import tempfile
    path = Path(path).resolve()
    if path.suffix.lower() != ".png":
        raise ValueError("preview requires a .png path")
    scene = bpy.context.scene
    r = scene.render
    options = []
    percent = min(r.resolution_percentage,
                  max(1, 96000 // max(r.resolution_x, r.resolution_y)))
    options.append((r, "resolution_percentage", percent))
    if r.engine == "CYCLES":
        options.append((scene.cycles, "samples", min(4, scene.cycles.samples)))
    elif r.engine == "BLENDER_EEVEE":
        options.append((scene.eevee, "taa_render_samples", min(4, scene.eevee.taa_render_samples)))
    original = [(obj, key, getattr(obj, key)) for obj, key, _ in options]
    path.parent.mkdir(parents=True, exist_ok=True)
    # A failed preview must never acknowledge a previous image at the same path.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".preview-") as folder:
        draft = Path(folder) / path.name
        try:
            for obj, key, value in options:
                setattr(obj, key, value)
            result = file_action("render", draft)
            draft.replace(path)
            result.update(file=str(path), percent=percent, engine=r.engine)
            if len(options) > 1:
                result["samples"] = options[-1][2]
            return result
        finally:
            for obj, key, value in reversed(original):
                setattr(obj, key, value)


def file_action(verb, path):
    path = Path(path).resolve()
    ext = path.suffix.lower()[1:]
    if verb in {"open", "import"} and not path.is_file():
        raise FileNotFoundError(str(path))
    if verb == "open":
        invoke("wm.open_mainfile", {"filepath": str(path), "load_ui": False, "use_scripts": False})
    elif verb == "save":
        if ext != "blend":
            raise ValueError("save requires a .blend file")
        invoke("wm.save_as_mainfile", {"filepath": str(path), "check_existing": False})
    elif verb == "render":
        formats = {"png": "PNG", "jpg": "JPEG", "jpeg": "JPEG", "exr": "OPEN_EXR",
               "webp": "WEBP", "tif": "TIFF", "tiff": "TIFF"}
        if ext not in formats:
            raise ValueError(f"Unsupported render format {ext!r}. Choose from {sorted(formats)}")
        fmt = formats[ext]
        scene = bpy.context.scene
        if scene.camera is None:
            raise ValueError("No active camera. Set scene.camera before rendering.")
        r = scene.render
        has_media = hasattr(r.image_settings, "media_type")
        old = (
            r.filepath,
            r.image_settings.media_type if has_media else None,
            r.image_settings.file_format,
            r.use_file_extension,
        )
        try:
            if has_media and r.image_settings.media_type != "IMAGE":
                r.image_settings.media_type = "IMAGE"
            r.filepath, r.image_settings.file_format, r.use_file_extension = str(path), fmt, False
            invoke("render.render", {"write_still": True})
        finally:
            if has_media and old[1] is not None:
                r.image_settings.media_type = old[1]
            r.filepath, r.image_settings.file_format, r.use_file_extension = old[0], old[2], old[3]
    else:
        if ext not in FORMATS:
            raise ValueError(f"Unknown format {ext!r}. Try ops {verb} for other formats.")
        options = {"filepath": str(path)}
        if verb == "export" and ext in ("glb", "gltf"):
            options["export_apply"] = True
            options["export_format"] = 'GLB' if ext == "glb" else 'GLTF_SEPARATE'
        invoke(FORMATS[ext][verb == "export"], options)
    if not path.is_file() or not path.stat().st_size:
        raise OSError(f"Expected file is missing or empty: {path}")
    result = {"file": str(path), "bytes": path.stat().st_size}
    if verb in {"open", "save"} and any(
            m.type == "SUBSURF" for ob in bpy.context.scene.objects for m in ob.modifiers):
        # A graph update to inspect evaluated geometry can itself be the expensive operation.
        from bl_shape import preflight
        if risks := preflight()["risks"]:
            result["subdivision_warnings"] = risks
    if verb == "render" and scene.render.engine == "CYCLES":
        if _cycles_policy != "SCENE" and _last_device:
            result["backend"], result["devices"] = _last_device
        result["persistent"] = scene.render.use_persistent_data
    return result


def run_in_session(path, scope):
    """Use the same globals for files, functions defined by them, and later commands."""
    script = Path(path).resolve(strict=True)
    code = compile(script.read_bytes(), str(script), "exec", dont_inherit=True)
    saved = scope.copy()
    argv, search = sys.argv, sys.path
    try:
        sys.argv = [str(path)]
        sys.path = [str(script.parent), *search]
        scope.update(__file__=str(script), __name__="__main__", __package__="", __spec__=None)
        try:
            exec(code, scope)
        except SystemExit as exc:
            # A file used inside a stream must not terminate its caller.
            if exc.code is not None and exc.code != 0:
                raise RuntimeError(f"{script.name} exited with {exc.code}") from exc
    except BaseException:
        # Restore name bindings. Edits to objects or the scene can still survive an error.
        scope.clear()
        scope.update(saved)
        raise
    finally:
        sys.argv, sys.path = argv, search


def dispatch(verb, args, scope, area=None):
    if verb not in VERBS:
        raise ValueError(f"Unknown verb {verb!r}. Use help for syntax.")
    if (verb in ("shape", "human") and args == ["help"]) or (verb == "human" and args == ["head"]):
        args = [args[0], {}]
    if not isinstance(args, list) or len(args) != len(VERBS[verb].split()):
        raise ValueError(f"Expected {verb} {VERBS[verb]}")
    if area is not None and verb != "op":
        raise ValueError("area is only supported for op")
    if verb in ("shape", "human"):
        from bl_shape import command
        return command(verb, *args)
    if verb in NAMED:
        return named(verb, args)
    if verb == "help":
        binary = "blender.exe" if sys.platform == "win32" else "./blender"
        return {"python": f"{binary} script.py [args ...]",
                "standalone": "probe file.blend",
                "modelling": ["shape guide {}", "shape help", "human help"],
                "cycles": "auto (default), scene (manual), cpu, optix, cuda, hip, metal, oneapi",
                "version": bpy.app.version_string, "verbs": VERBS, "formats": sorted(FORMATS),
                "shapes": {name: props for name, (_, props) in PRIMITIVES.items()} | {"rounded_box": BOX_DEFAULTS},
                "operator_shapes": primitive_operators(),
                "other_kinds": ["empty", "mesh", "camera", "area", "sun", "spot", "point"],
                "stream": {"id": 1, "cmd": "op", "args": ["mesh.primitive_cube_add", {"size": 2}]}}
    if verb == "new":
        status = invoke("wm.read_factory_settings", {"use_empty": True})
        scope.clear()
        scope.update(bpy=bpy, __name__="__main__")
        return status
    if verb == "inspect":
        return inspect_scene()
    if verb == "validate":
        return validate()
    if verb == "checkpoint":
        if not isinstance(args[0], str) or not args[0].strip():
            raise ValueError("A checkpoint needs a label")
        invoke("ed.undo_push", {"message": args[0]})
        return args[0]
    if verb in {"undo", "redo"}:
        if not getattr(bpy.ops.ed, verb).poll():
            raise ValueError(f"No {verb} step available. Use checkpoint before and after editing.")
        status = invoke("ed." + verb, {})
        # An undo may replace any ID that was referenced by a Python variable.
        scope.clear()
        scope.update(bpy=bpy, __name__="__main__")
        return status
    value = args[0]
    if verb == "preview":
        return preview(value)
    if verb == "cycles":
        return cycles(value)
    if verb in ("open", "save", "render", "import", "export"):
        result = file_action(verb, value)
        if verb == "open":
            scope.clear()
            scope.update(bpy=bpy, __name__="__main__")
        return result
    if verb == "ops":
        return [name for mod in dir(bpy.ops) for op in dir(getattr(bpy.ops, mod))
                if value in (name := f"{mod}.{op}")]
    if verb == "describe":
        return describe(value)
    if verb == "op":
        return invoke_in_context(value, args[1], area)
    if verb == "frame":
        bpy.context.scene.frame_set(int(value))
        return bpy.context.scene.frame_current
    if verb == "select":
        layer = bpy.context.view_layer
        layer.update()
        obj = layer.objects[value]
        for other in bpy.context.selected_objects:
            other.select_set(False)
        obj.select_set(True)
        layer.objects.active = obj
        return obj.name
    if verb == "get":
        return resolve(value)
    if verb == "set":
        path, _, prop = value.rpartition(".")
        target = bpy.context.scene if path == "scene" else resolve(path)
        if prop not in target.bl_rna.properties:
            raise ValueError(f"Not an RNA property: {value}")
        set_property(target, prop, args[1])
        return getattr(target, prop)
    if verb == "run":
        run_in_session(value, scope)
        return value
    if verb == "eval":
        return eval(value, scope)
    if verb == "script":
        # Mirror Blender MCP's one-shot namespace and printed result.
        import io
        from contextlib import redirect_stdout
        output = io.StringIO()
        with redirect_stdout(output):
            exec(value, {"bpy": bpy})
        return output.getvalue()
    if verb == "exec":
        exec(value, scope)
        return None


def serialize(value):
    if isinstance(value, bpy.types.ID):
        return value.name_full
    if isinstance(value, set):
        return sorted(value)
    return list(value)


def parse_number(value):
    # JSON permits exponents large enough to overflow float coordinates.
    # Reject them before a malformed request can mutate the current scene.
    number = float(value)
    if not math.isfinite(number) or abs(number) > 3.4028234663852886e38:
        raise ValueError("Number outside Blender's finite float range")
    return number


def parse_json(value):
    return json.loads(value, parse_float=parse_number, parse_constant=parse_number)


def respond(out, request, scope):
    ident = verb = None
    try:
        if isinstance(request, bytes):
            request = parse_json(request)
        if not isinstance(request, dict):
            raise ValueError("Expected a JSON object")
        ident = request.get("id")
        verb = request["cmd"]
        if unknown := request.keys() - {"cmd", "id", "args", "area"}:
            raise ValueError(f"Unknown fields: {sorted(unknown)}")
        start = time.perf_counter()
        result = dispatch(verb, request.get("args", []), scope, request.get("area"))
        elapsed = round((time.perf_counter() - start) * 1000, 3)
        line = json.dumps({"id": ident, "cmd": verb, "ok": True, "result": result, "ms": elapsed},
                          default=serialize, allow_nan=False, separators=(",", ":"))
        ok = True
    except Exception as exc:
        if verb in ("run", "exec", "eval", "script"):
            traceback.print_exc()
        line = json.dumps({"id": ident, "cmd": verb, "ok": False,
                           "error": {"type": type(exc).__name__, "message": str(exc)}})
        ok = False
    print(line, file=out, flush=True)
    return ok


def parse_chain(tokens):
    commands = []
    index = 0
    while index < len(tokens):
        verb = tokens[index]
        index += 1
        if verb not in VERBS:
            raise ValueError(f"Unknown verb {verb!r}. Use help for syntax.")
        names = VERBS[verb].split()
        if (verb in ("shape", "human") and tokens[index:index+1] == ["help"]) or (
                verb == "human" and tokens[index:index+1] == ["head"]):
            if index+1 == len(tokens) or tokens[index+1] in VERBS:
                names = ["action"]
        if len(tokens) - index < len(names):
            raise ValueError(f"Expected {verb} {VERBS[verb]}")
        args = tokens[index:index + len(names)]
        index += len(names)
        if "json" in names:
            args[-1] = parse_json(args[-1])
        commands.append({"cmd": verb, "args": args, "id": len(commands) + 1})
    return commands


def run_file(out):
    from contextlib import redirect_stdout

    script = sys.argv[1]
    if not Path(script).is_file():
        print(f"Cannot open Python file: {script}", file=sys.stderr)
        return 2
    argv, path = sys.argv, sys.path
    try:
        sys.argv = argv[1:]
        sys.path = [str(Path(script).resolve().parent), *path]
        with redirect_stdout(out):
            runpy.run_path(script, run_name="__main__", init_globals={"bpy": bpy})
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(exc.code, file=sys.stderr)
        return 1
    except Exception:
        traceback.print_exc()
        return 1
    finally:
        sys.argv, sys.path = argv, path
    return 0


def main(output_fd, python_file=False):
    bpy.app.handlers.render_init.append(_before_render)
    with os.fdopen(output_fd, "w", encoding="utf-8", newline="\n") as out:
        if python_file:
            return run_file(out)
        # Keep __main__ importable for dataclasses, pickling and helper modules.
        from types import ModuleType

        old_main = sys.modules.get("__main__")
        session = sys.modules["__main__"] = ModuleType("__main__")
        session.bpy = bpy
        try:
            return run_commands(out, session.__dict__)
        finally:
            if old_main is None:
                sys.modules.pop("__main__", None)
            else:
                sys.modules["__main__"] = old_main


def run_commands(out, scope):
    if sys.argv[1:] == ["--stream"]:
        failed = False
        for line in sys.stdin.buffer:
            if line.strip() and not respond(out, line, scope):
                failed = True
        return int(failed)
    try:
        commands = parse_chain(sys.argv[1:])
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": {"type": "Usage", "message": str(exc)}}), file=out)
        return 2
    for request in commands:
        if not respond(out, request, scope):
            return 1
    return 0
