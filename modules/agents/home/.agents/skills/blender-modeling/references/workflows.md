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
