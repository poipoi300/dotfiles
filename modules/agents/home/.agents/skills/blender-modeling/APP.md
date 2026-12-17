+++
id = "blender-modeling"
description = "Auto-injected by the router hook on Blender matches. Load manually only when working in Blender and the playbook is not already in context."

[triggers]
exact = ["blender", "blender-cli", "bpy", "bl_shape"]
weak = [".blend", "blend file"]
binaries = ["blender", "blender-cli"]
+++

<!-- SPDX-License-Identifier: GPL-2.0-or-later -->

# Blender Modeling

Combine three layers on stock Blender and mix them as the task fits:

- **Live Blender MCP:** interactive edits on a running Blender window, multi-angle viewport inspection (`look`), and library/generated assets.
- **`bl_shape`** (`scripts/bl_shape/`): parametric construction (`volume`, `loft`, `patch`, `network`, `aperture`, `folds`, `strands`), landmark/constraint fitting (`fit`, `solve`, `calibrate`, `match`, `thickness`), and quantitative geometry audits (`preflight`, `audit`, `gap`, `section`, `sweep`).
- **Headless CLI & helpers** (`scripts/blender-cli`, `scripts/bl_helpers.py`): reproducible `.py` builds, JSONL `--stream` workers with `checkpoint`/`undo`, auto-GPU Cycles setup, non-destructive multi-angle studio renders, bilateral symmetry checks, and layered clearance audits.

## Setup & Discovery

If `import bl_shape, bl_helpers` raises `ImportError`, either link them once into Blender's user `addons/modules` directory via `<skill-dir>/scripts/blender-cli install-modules`, or add `<skill-dir>/scripts` to `sys.path` inside your script.

Run `bl_shape.guide()` (or `bl_shape.guide("<topic>")`) to inspect runnable recipes directly from the engine (`organic`, `opening`, `detail`, `fabric`, `strands`, `landmarks`, `calibration`, `panels`, `motion`, `checks`).

## General Flow

- **Pick live MCP, headless, or hybrid.** Use live MCP when iterating interactively on an open scene or pulling library assets. Use `scripts/blender-cli` when Blender GUI isn't open, when you want a reproducible generator script + `.blend`, or for unattended audits and renders.
- **Match the build method to the part.** Build symmetric, articulated, or layered parts in code (`bpy`/`bmesh` + `bl_shape`) so they stay named, separable, and editable; pull generic environments/PBR materials from asset libraries; treat `generate_3d` as a fast single-object blockout or background prop (generated meshes lack clean topology, symmetry, and separable parts).
- **Lock structure before bindings.** Establish scale, coordinate conventions (`bl_shape` defaults to metres, Z-up, front `-Y`, symmetry across `X = 0`), and major topology before binding surface details (`bind`, `conform`, `trace`, `strands`) so later driver edits propagate with `followers="auto"`. Put separable or removable parts in exclusive named collections (`bl_helpers.move_to_collection`).
- **Pair visuals with measurements.** Inspect from multiple angles (`look(mode="angles", ...)` in live MCP, or `bl_helpers.render_views(..., contact_sheet="sheet.png")`) to judge form and appeal; check `bl_shape.audit`, `gap`, `preflight`, `bl_helpers.check_symmetry`, and `bl_helpers.audit_layers` to catch poke-through, non-manifold edges, asymmetry, and subdivision stalls.

## Key Invariants & Sharp Edges

- **Print return dicts in MCP:** `bl_shape` and `bl_helpers` return structured dicts—`print(json.dumps(result))` inside `execute_blender_code` so you actually read `ok`, `issues`, and `overlap_pairs`.
- **Object Mode required:** Most `bl_shape` edits require Object Mode on single-user meshes; call `bl_helpers.ensure_object_mode()` first in live sessions.
- **Live-session safety:** Live MCP has no undo stack for arbitrary scripts (unlike `blender-cli --stream`'s `checkpoint`/`undo`). Save a backup (`bpy.ops.wm.save_as_mainfile(copy=True)`) before destructive edits, and keep live `render_views` calls lightweight (or prefer `look`) so synchronous renders don't freeze Blender's UI.
- **`audit(full=True)` includes hidden meshes:** It checks every mesh in `bpy.context.scene.objects`. Remove temporary construction blanks or pass explicit `objects=[...]`.
- **Collection unlinking:** `bl_shape` constructors link new objects to `Scene Collection`. Use `bl_helpers.move_to_collection(..., exclusive=True)` so `toggle_collection` actually hides them.
- **Subdivision & Blender 5.x traps:** Run `bl_shape.preflight()` before subdividing dense rings (`loft(..., cap="auto")` or `quad_caps` prevents high-valence stalls). `mesh.use_auto_smooth` was removed in Blender 4.1+—use `shade_smooth` with sharp edges or `WeightedNormal`/`EdgeSplit`.
- **Cycles GPU setup:** `bl_helpers.setup_cycles("AUTO")` switches `render.engine` to `CYCLES`, configures GPU + OIDN + persistent data, and installs a `render_init` hook. (`render_views` configures GPU Cycles transiently and restores all scene/Cycles settings afterwards.)
- **Reference-fitting limits:** `calibrate`, `solve`, `match`, and `silhouette` measure explicit correspondences or foreground masks; they do not segment photos or invent occluded geometry. For mixed-angle or stylized references, rely on symmetry, multi-angle visual review, and targeted dimensional rules rather than brittle pixel fits.

## References

- [references/bl_shape-catalog.md](references/bl_shape-catalog.md) — Verified signatures, options, and limits for `bl_shape`, `bl_helpers`, and `blender-cli`. Read when choosing specific geometry, fitting, or audit calls.
- [references/workflows.md](references/workflows.md) — Practical patterns for live MCP vs headless builds, clean vs messy references, layered/removable assemblies, and fast turnaround renders. Read when planning a build strategy.
