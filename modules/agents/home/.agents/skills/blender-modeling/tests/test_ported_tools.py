"""Self-contained tests for the ported blender-modeling skill scripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SKILL_DIR = Path(__file__).resolve().parents[1]
CLI = SKILL_DIR / "scripts/blender-cli"
BLENDER_BIN = os.environ.get("BLENDER_BIN") or shutil.which("blender")


def run_cli(*args: str, stdin: bytes | None = None, check_status: int = 0, env: dict | None = None) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [str(CLI), *args],
        input=stdin,
        capture_output=True,
        timeout=120,
        env=env,
    )
    if proc.returncode != check_status:
        raise AssertionError(
            f"Expected exit {check_status}, got {proc.returncode}\n"
            f"args={args}\nstdout={proc.stdout.decode(errors='replace')[-1200:]}\n"
            f"stderr={proc.stderr.decode(errors='replace')[-1200:]}"
        )
    return proc


@unittest.skipUnless(BLENDER_BIN is not None, "blender executable not found (set BLENDER_BIN or install on PATH)")
class PortedBlenderToolsTests(unittest.TestCase):
    def test_help_probe_and_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            blend_path = Path(tmp) / "box.blend"
            rows = [
                {"id": 1, "cmd": "add", "args": ["cube", "Panel", {}]},
                {"id": 2, "cmd": "validate", "args": []},
                {"id": 3, "cmd": "save", "args": [str(blend_path)]},
            ]
            payload = "".join(json.dumps(r) + "\n" for r in rows).encode()
            proc = run_cli("--stream", stdin=payload)
            replies = [json.loads(line) for line in proc.stdout.splitlines()]
            self.assertEqual(len(replies), 3)
            self.assertTrue(all(r["ok"] for r in replies))
            self.assertEqual(replies[1]["result"]["meshes"], 1)

            probe = run_cli("probe", str(blend_path))
            probed = json.loads(probe.stdout)
            self.assertTrue(probed["ok"])
            self.assertIn("Panel", probed["result"]["blocks"]["objects"])

    def test_bl_shape_loft_fit_audit_and_catalog_signatures(self):
        script = """
import inspect, json
import bl_shape
from bl_shape.head import head

assert "radius" in inspect.signature(bl_shape.solve).parameters
assert "name" in inspect.signature(bl_shape.bind).parameters
assert "order" not in inspect.signature(bl_shape.align).parameters
assert {"moving", "obstacles"} <= set(inspect.signature(bl_shape.sweep).parameters)
assert callable(head)

xyz, faces = bl_shape.loft([[0, 0.4, -0.3, 0.3], [0.5, 0.3, -0.25, 0.25]], segments=32, cap="quads")
bl_shape.make_mesh("Shell", xyz, faces)
bl_shape.fit(["Shell"], [[0.4, 0, 0]], [[0.44, 0, 0]], 0.4, pins=[[0.3, 0, 0.5]], mirror=True)
audit = bl_shape.audit(name="Shell", intersections=True)
print(json.dumps({"boundary_edges": audit["boundary_edges"], "overlap_pairs": audit["overlap_pairs"]}))
"""
        proc = run_cli("script", script)
        reply = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(reply["ok"], reply)
        data = json.loads(reply["result"].strip().splitlines()[-1])
        self.assertEqual(data["boundary_edges"], 0)
        self.assertEqual(data["overlap_pairs"], 0)

    def test_install_modules_in_isolated_user_scripts_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["BLENDER_USER_SCRIPTS"] = str(Path(tmp) / "scripts")
            proc = run_cli("install-modules", env=env)
            mod_dir = Path(tmp) / "scripts/addons/modules"
            self.assertTrue((mod_dir / "bl_shape/__init__.py").is_file(), proc.stderr.decode(errors="replace"))
            self.assertTrue((mod_dir / "_bl_cli.py").is_file())
            self.assertTrue((mod_dir / "bl_helpers.py").is_file())

    def test_bl_helpers_collections_symmetry_layers_and_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "exercise_helpers.py"
            script.write_text(
                """
import json
import bpy
import bl_shape
import bl_helpers

xyz, faces = bl_shape.loft([[0, 0.3, -0.2, 0.2], [0.6, 0.25, -0.18, 0.18]], segments=32, cap="quads")
base = bl_shape.make_mesh("Base", xyz, faces)
xyz2, faces2 = bl_shape.loft([[0.1, 0.32, -0.22, 0.22], [0.5, 0.27, -0.20, 0.20]], segments=32, cap=False)
coat = bl_shape.make_mesh("Coat", xyz2, faces2)
xyz3, faces3 = bl_shape.loft([[0.15, 0.35, -0.25, 0.25], [0.45, 0.30, -0.22, 0.22]], segments=32, cap=False)
alt = bl_shape.make_mesh("AltCape", xyz3, faces3)
xyz4, faces4 = bl_shape.loft([[0.1, 0.32, -0.22, 0.22], [0.5, 0.27, -0.20, 0.20]], segments=32, cap="quads")
bad_coat = bl_shape.make_mesh("BadCoat", xyz4, faces4)

# ensure_object_mode from EDIT mode
bpy.context.view_layer.objects.active = base
base.select_set(True)
bpy.ops.object.mode_set(mode="EDIT")
prev_mode = bl_helpers.ensure_object_mode()
cur_mode = bpy.context.mode

# Exclusive collection move + child variant visibility preservation + exclude clearing
bl_helpers.move_to_collection(coat, "Outfit", exclusive=True)
bl_helpers.move_to_collection(alt, "Outfit_Alt", exclusive=True, parent="Outfit")
coat_cols = [c.name for c in coat.users_collection]

bl_helpers.toggle_collection("Outfit_Alt", visible=False)
bl_helpers.toggle_collection("Outfit", visible=False)
coat_hidden = not coat.visible_get()
bl_helpers.toggle_collection("Outfit", visible=True)
coat_shown = coat.visible_get()
alt_still_hidden = not alt.visible_get()

# Test clearing LayerCollection.exclude
lc_outfit = bl_helpers._find_layer_collection(bpy.context.view_layer.layer_collection, bpy.data.collections["Outfit"])
lc_outfit.exclude = True
res_unexclude = bl_helpers.toggle_collection("Outfit", visible=True)
unexcluded_ok = (not res_unexclude["excluded"]) and ("Coat" in res_unexclude["visible_objects"])

# Symmetry (surface passes on quad_caps; outward perturbation fails)
sym_ok = bl_helpers.check_symmetry("Base", axis="X", tolerance=1e-4)
outer = max(base.data.vertices, key=lambda v: v.co.x)
outer.co.x += 0.05
sym_bad = bl_helpers.check_symmetry("Base", axis="X", tolerance=1e-4)
outer.co.x -= 0.05

# Multi-layer audit (good vs penetrating)
layer_ok = bl_helpers.audit_layers(["Base"], ["Coat", "AltCape"], minimum=0.005)
layer_bad = bl_helpers.audit_layers("Base", ["BadCoat"], minimum=0.005)
bpy.data.objects.remove(bad_coat, do_unlink=True)

print(json.dumps({
    "prev_mode": prev_mode,
    "cur_mode": cur_mode,
    "coat_cols": coat_cols,
    "coat_hidden": coat_hidden,
    "coat_shown": coat_shown,
    "alt_still_hidden": alt_still_hidden,
    "unexcluded_ok": unexcluded_ok,
    "sym_ok": sym_ok["ok"],
    "sym_bad": sym_bad["ok"],
    "sym_bad_max": sym_bad["max_error"],
    "layer_ok": layer_ok["ok"],
    "layer_bad": layer_bad["ok"],
    "coat_min_gap": layer_ok["gaps_to_base"]["Coat"]["min_distance"],
}))
""",
                encoding="utf-8",
            )
            proc = run_cli(str(script))
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(data["prev_mode"], "EDIT_MESH")
            self.assertEqual(data["cur_mode"], "OBJECT")
            self.assertEqual(data["coat_cols"], ["Outfit"])
            self.assertTrue(data["coat_hidden"])
            self.assertTrue(data["coat_shown"])
            self.assertTrue(data["alt_still_hidden"])
            self.assertTrue(data["unexcluded_ok"])
            self.assertTrue(data["sym_ok"])
            self.assertFalse(data["sym_bad"])
            self.assertGreater(data["sym_bad_max"], 0.04)
            self.assertTrue(data["layer_ok"])
            self.assertFalse(data["layer_bad"])
            self.assertGreater(data["coat_min_gap"], 0.01)

    def test_render_views_restores_state_handles_video_and_ortho_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "test_render.py"
            out_dir = Path(tmp) / "views"
            script.write_text(
                f"""
import json
from pathlib import Path
import bpy
import numpy as np
import _bl_cli
import bl_helpers

bpy.ops.mesh.primitive_cube_add(size=1.6)
cube = bpy.context.active_object
cube.name = "Box"

scene = bpy.context.scene
scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"
scene.render.use_persistent_data = False
scene.cycles.denoising_use_gpu = False
scene.render.film_transparent = True
has_media = hasattr(scene.render.image_settings, "media_type")
if has_media:
    scene.render.image_settings.media_type = "VIDEO"

handlers_before = len(bpy.app.handlers.render_init)
policy_before = _bl_cli._cycles_policy
objs_before = set(bpy.data.objects.keys())
worlds_before = set(bpy.data.worlds.keys())

res = bl_helpers.render_views(
    {str(out_dir)!r},
    views=[("diag", 45, 30)],
    resolution=(160, 160),
    samples=4,
    ortho=True,
    contact_sheet="sheet.png",
)

# Verify no subject pixels touch the 1px border in the 45-deg ortho render
im = bpy.data.images.load(res["files"][0], check_existing=False)
w, h = im.size
px = np.empty(w * h * 4, dtype=np.float32)
im.pixels.foreach_get(px)
alpha = px.reshape((h, w, 4))[:, :, 3]
border_alpha = float(max(alpha[0, :].max(), alpha[-1, :].max(), alpha[:, 0].max(), alpha[:, -1].max()))
bpy.data.images.remove(im)

# Verify focus_center / focus_radius close-up works too
res_focus = bl_helpers.render_views(
    {str(out_dir)!r},
    views=[("closeup", 0, 5)],
    resolution=(128, 128),
    samples=4,
    focus_center=(0.0, 0.0, 0.5),
    focus_radius=0.4,
)

# Verify invalid path-traversal view label is rejected
rejected_label = False
try:
    bl_helpers.render_views({str(out_dir)!r}, views=[("../escape", 0, 0)], resolution=(64, 64), samples=1)
except ValueError:
    rejected_label = True

print(json.dumps({{
    "border_alpha": round(border_alpha, 4),
    "sheet_exists": Path(res["contact_sheet"]).is_file(),
    "closeup_exists": Path(res_focus["files"][0]).is_file(),
    "rejected_label": rejected_label,
    "device_restored": scene.cycles.device == "CPU",
    "persistent_restored": scene.render.use_persistent_data is False,
    "oidn_restored": scene.cycles.denoising_use_gpu is False,
    "media_restored": (scene.render.image_settings.media_type == "VIDEO") if has_media else True,
    "handlers_unchanged": len(bpy.app.handlers.render_init) == handlers_before,
    "policy_unchanged": _bl_cli._cycles_policy == policy_before,
    "objs_clean": set(bpy.data.objects.keys()) == objs_before,
    "worlds_clean": set(bpy.data.worlds.keys()) == worlds_before,
}}))
""",
                encoding="utf-8",
            )
            proc = run_cli(str(script))
            data = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertEqual(data["border_alpha"], 0.0, data)
            self.assertTrue(data["sheet_exists"])
            self.assertTrue(data["closeup_exists"])
            self.assertTrue(data["rejected_label"])
            self.assertTrue(data["device_restored"])
            self.assertTrue(data["persistent_restored"])
            self.assertTrue(data["oidn_restored"])
            self.assertTrue(data["media_restored"])
            self.assertTrue(data["handlers_unchanged"])
            self.assertTrue(data["policy_unchanged"])
            self.assertTrue(data["objs_clean"])
            self.assertTrue(data["worlds_clean"])


if __name__ == "__main__":
    unittest.main()
