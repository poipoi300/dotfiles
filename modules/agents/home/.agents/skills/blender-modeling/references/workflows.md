# Practical Blender + `bl_shape` Workflows

Pick the lightest workflow that fits the task; combine live MCP and headless runs freely.

## 1. Live MCP vs Headless vs Hybrid

| Situation | Best fit | Notes |
|---|---|---|
| Interactive tweaking in an open Blender window, visual exploration, Poly Haven / Sketchfab dressing | **Live MCP** (`execute_blender_code`, `look`, `get_scene_info`) | Use `look(mode="angles", shading="solid"\|"wireframe"\|"xray"\|"material"\|"rendered", target=[...], max_size=...)` for fast multi-angle and topology/layer checks without disk renders; `get_scene_info(fields=["placement","contents","health"])` surfaces topology and rig weight issues directly. |
| Reproducible multi-part procedural build, automated audits/sweeps, or when Blender GUI isn't open | **Headless (`scripts/blender-cli`)** | Clean factory state, fast full re-runs, zero interference with open user scenes, deterministic `.blend` + `.py`. Inspect saved renders/contact sheets directly via file read (or `look(image="<path>")` if MCP is connected). |
| Complex code-built model you also want to polish interactively | **Hybrid** | Author a modular Python generator (`build_*.py`) with independently re-runnable part builders (`build_base()`, `build_details()`, `build_layers()`, `setup_materials()`), iterate and verify via `blender-cli` + `bl_helpers.render_views`, then open the `.blend` in live Blender when ready. |

When re-running a single builder in a live MCP session, remove/replace the previous object before calling `bl_shape.make_mesh` (which rejects duplicate object names).

## 2. Working from Reference Images

### Clean orthographic turnarounds (front / side / back sheets)
- Pass `view={"frame": [origin, right_span, down_span], "size": [w, h]}` to `bl_shape.silhouette` or `match` (note: `_bl_cli`'s `frame` verb sets animation frame numbers, not camera views).
- Enforce bilateral symmetry (`fit(..., mirror=True)` or `solve` symmetry constraints) so matching one side never skews the other.
- `match` evaluates only the outer silhouette—interior features (seams, limbs separated from torso, open frames/spokes) still need landmarks or direct visual inspection.

### Mixed-angle, stylized, or partly occluded references
Concept sheets, illustrations, and casual photos rarely share a consistent camera or 3D geometry:
- Do not force rigid `calibrate`/`match` pixel fits across mutually inconsistent drawings—conflicting views distort the mesh.
- Extract proportions and design language (head-to-body ratio, widths, limb taper, silhouette landmarks, color palette, key details) and model in a clean canonical pose centered at `X = 0`, resting on `Z = 0`, facing `-Y`.
- Keep the base form symmetric (`bl_helpers.check_symmetry`) and introduce intentional asymmetry only where the design calls for it.
- Review multi-angle renders (`render_views` with `front`, `three_quarter`, `side`, `back`, plus close-ups via `focus_center`/`focus_radius`) after each major stage; forms that read well straight-on often flatten in 3/4 and profile views.

## 3. Layered Assemblies & Removable Parts

For characters with removable clothing or hard-surface shells over inner cores:

1. **Finish and verify the base first.** Keep the underlying base mesh clean, symmetric (`bl_helpers.check_symmetry`), and cleanly capped before building outer layers.
2. **Isolate each removable piece in an exclusive collection.** Because `bl_shape` links new objects to `Scene Collection`, call `bl_helpers.move_to_collection(objs, "LayerName", exclusive=True)` so `bl_helpers.toggle_collection("LayerName", visible=False)` cleanly hides and shows that layer (and preserves hidden sibling/child variant collections).
3. **Model outer layers with real clearance and thickness.**
   - Use open tubes (`bl_shape.loft(..., cap=False)` for vertical sections), `patch`/`network`, or `shell` / `Solidify` modifiers so end caps don't slice through the base.
   - Pass `thickness=[{"base": "Base", "surface": "Outer", "minimum": 0.003}]` during `fit`/`folds`/`solve`, or `check_pairs` when adding pleats and trims (`conform`, `trace` with `followers="auto"`).
   - For tight garments or posed characters where minor skin poke-through is hard to eliminate purely by offset, add a `Mask` modifier on the base mesh driven by a covered vertex group and toggle it alongside that clothing collection.
4. **Verify both assembled and stripped states.** Run `bl_helpers.audit_layers(base, layers, minimum=0.001)` (or `bl_shape.audit(..., group_by="collection")`) to catch triangle crossings, and render turnarounds both with layers visible and hidden.

## 4. Stylized Form & Rendering Notes

- **Sculpt real 3D planes instead of painted lines:** Give facial planes, collars, cuffs, hair clumps, and trim genuine 3D relief that catches key and rim light across 3/4 and profile views.
- **Pick the right tube primitive:** Use `bl_shape.loft` for vertical Z-axis sections, `bl_shape.volume` for smoothly blended organic junctions, and native Blender `CURVE` objects (with custom bevel profiles and per-point `radius`/`tilt`) for hero sculpted hair locks, ribbons, cables, or off-axis limbs; reserve `bl_shape.strands` for distributed fibers/fur.
- **Fast Cycles inspection:** `bl_helpers.render_views(..., lighting="studio", contact_sheet="turnaround.png")` automatically selects GPU Cycles in headless mode, installs a neutral mid-grey backdrop and three-point studio lights, and restores every scene/Cycles setting on exit. Keep sample counts low during iteration and raise them for final stills.
- **Clean reload check:** Save the clean `.blend` without temporary test cameras or lights, then verify on reload:
  ```sh
  scripts/blender-cli open out/asset.blend validate shape audit '{"full":true}'
  ```

## 5. The Three Layers

Combine three layers on stock Blender and mix them as the task fits:

- **Live Blender MCP:** interactive edits on a running Blender window, multi-angle viewport inspection (`look`), and library/generated assets.
- **`bl_shape`** (`scripts/bl_shape/`): parametric construction (`volume`, `loft`, `patch`, `network`, `aperture`, `folds`, `strands`), landmark/constraint fitting (`fit`, `solve`, `calibrate`, `match`, `thickness`), and quantitative geometry audits (`preflight`, `audit`, `gap`, `section`, `sweep`).
- **Headless CLI & helpers** (`scripts/blender-cli`, `scripts/bl_helpers.py`): reproducible `.py` builds, JSONL `--stream` workers with `checkpoint`/`undo`, auto-GPU Cycles setup, non-destructive multi-angle studio renders, bilateral symmetry checks, and layered clearance audits.

If `import bl_shape, bl_helpers` raises `ImportError`, either link them once into Blender's user `addons/modules` directory via `<skill-dir>/scripts/blender-cli install-modules`, or add `<skill-dir>/scripts` to `sys.path` inside your script.

Run `bl_shape.guide()` (or `bl_shape.guide("<topic>")`) to inspect runnable recipes directly from the engine (`organic`, `opening`, `detail`, `fabric`, `strands`, `landmarks`, `calibration`, `panels`, `motion`, `checks`).

## 6. General Flow

- **Pick live MCP, headless, or hybrid.** Use live MCP when iterating interactively on an open scene or pulling library assets. Use `scripts/blender-cli` when Blender GUI isn't open, when you want a reproducible generator script + `.blend`, or for unattended audits and renders.
- **Match the build method to the part.** Build symmetric, articulated, or layered parts in code (`bpy`/`bmesh` + `bl_shape`) so they stay named, separable, and editable; pull generic environments/PBR materials from asset libraries; treat `generate_3d` as a fast single-object blockout or background prop (generated meshes lack clean topology, symmetry, and separable parts).
- **Lock structure before bindings.** Establish scale, coordinate conventions (`bl_shape` defaults to metres, Z-up, front `-Y`, symmetry across `X = 0`), and major topology before binding surface details (`bind`, `conform`, `trace`, `strands`) so later driver edits propagate with `followers="auto"`. Put separable or removable parts in exclusive named collections (`bl_helpers.move_to_collection`).
- **Pair visuals with measurements.** Inspect from multiple angles (`look(mode="angles", ...)` in live MCP, or `bl_helpers.render_views(..., contact_sheet="sheet.png")`) to judge form and appeal; check `bl_shape.audit`, `gap`, `preflight`, `bl_helpers.check_symmetry`, and `bl_helpers.audit_layers` to catch poke-through, non-manifold edges, asymmetry, and subdivision stalls.

## 7. Key Invariants & Sharp Edges

- **Print return dicts in MCP:** `bl_shape` and `bl_helpers` return structured dicts—`print(json.dumps(result))` inside `execute_blender_code` so you actually read `ok`, `issues`, and `overlap_pairs`.
- **Object Mode required:** Most `bl_shape` edits require Object Mode on single-user meshes; call `bl_helpers.ensure_object_mode()` first in live sessions.
- **Live-session safety:** Live MCP has no undo stack for arbitrary scripts (unlike `blender-cli --stream`'s `checkpoint`/`undo`). Save a backup (`bpy.ops.wm.save_as_mainfile(copy=True)`) before destructive edits, and keep live `render_views` calls lightweight (or prefer `look`) so synchronous renders don't freeze Blender's UI.
- **`audit(full=True)` includes hidden meshes:** It checks every mesh in `bpy.context.scene.objects`. Remove temporary construction blanks or pass explicit `objects=[...]`.
- **Collection unlinking:** `bl_shape` constructors link new objects to `Scene Collection`. Use `bl_helpers.move_to_collection(..., exclusive=True)` so `toggle_collection` actually hides them.
- **Subdivision & Blender 5.x traps:** Run `bl_shape.preflight()` before subdividing dense rings (`loft(..., cap="auto")` or `quad_caps` prevents high-valence stalls). `mesh.use_auto_smooth` was removed in Blender 4.1+—use `shade_smooth` with sharp edges or `WeightedNormal`/`EdgeSplit`.
- **Cycles GPU setup:** `bl_helpers.setup_cycles("AUTO")` switches `render.engine` to `CYCLES`, configures GPU + OIDN + persistent data, and installs a `render_init` hook. (`render_views` configures GPU Cycles transiently and restores all scene/Cycles settings afterwards.)
- **Reference-fitting limits:** `calibrate`, `solve`, `match`, and `silhouette` measure explicit correspondences or foreground masks; they do not segment photos or invent occluded geometry. For mixed-angle or stylized references, rely on symmetry, multi-angle visual review, and targeted dimensional rules rather than brittle pixel fits.
