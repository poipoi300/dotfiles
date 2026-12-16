# `bl_shape`, `bl_helpers`, and `blender-cli` Reference

All `bl_shape` coordinates and lengths use world-space scene units (typically metres, Z-up, front `-Y`). Call functions directly in Python (`import bl_shape as s`) or via `scripts/blender-cli shape <action> '<json>'` / `--stream`. Note: `make_mesh` raises `ValueError` if an object with the same name already exists—remove or replace the old object first when re-running modular builders.

## 1. Construction (`bl_shape`)

| Signature | Purpose | Key notes & limits |
|---|---|---|
| `volume(name, parts, voxel, *, smooth=0.0)` | Smoothly blended organic masses, arbitrary-axis tapered sweeps, and rounded boolean cuts via surface nets | Parts: sphere (`center`, `radius`), ellipsoid (`center`, `radii`, `axes`), tapered sweep (`start`, `end`, `radius`, `tip`); ops `union`/`subtract`/`intersect`. Use several voxels across the smallest feature (max 8M samples / 1M quads). |
| `loft(sections, segments=64, steps=6, exponent=2.0, cap="auto", *, error=None)` | Vertical Z-axis cross-section hulls (torsos, skirts, vertical vessels, housings) | **Z-axis only:** rows `[z, x_radius, y_min, y_max]` (+ optional `x_center`) must have strictly increasing `z`. For off-axis limbs, curved tubes, or sweeping hair locks, use `volume`, `patch`/`network`, or native beveled `CURVE` objects. `cap=False` leaves open tubes (useful for garments). Returns `(xyz, faces)` -> `make_mesh(name, xyz, faces)`. |
| `patch(bottom, top, left, right, u=16, v=16)` | Coons patch from 4 boundary rails | Corners must agree. Returns `(xyz, faces)` -> `make_mesh(...)`. |
| `network(rows, columns, *, u=8, v=8, u_knots=None, v_knots=None, tolerance=1e-6)` | Gordon surface interpolating 2–64 crossing rails per family | Crossings must agree within `tolerance`. Returns `(xyz, faces)`. |
| `blend(start, end, before=None, after=None, steps=12, tension=1.0, closed=False, *, continuity="G1", before2=None, after2=None, error=None)` | Hermite/quintic strip joining paired rails | Use `continuity="G2"` with `before2`/`after2` for curvature matching. Returns `(xyz, faces)`. |
| `shell(source, thickness, name="Shell", *, tolerance=None)` | Offset wall with tagged interior/exterior (`bl_shape_side`) | Offsets inward; sharp/concave inputs can fail. |
| `quad_caps(xyz, faces)` | Replace even convex end n-gons with regular quad grids | Run before subdivision or attributes. |
| `from bl_shape.head import head; head(name="Head", seed=None, shape=None)` | Procedural realistic human head + eyeballs (`Head.Eye.L`/`R`) | Imported from `bl_shape.head` (not lazy-exposed on `bl_shape`). Static realistic form study (13 controls in `[-1, 1]`, eye line `Z=0`, facing `-Y`); not rigged, no UVs/mouth interior. CLI verb: `human head`. |

## 2. Openings, Details & Surface Editing (`bl_shape`)

| Signature | Purpose | Key notes & limits |
|---|---|---|
| `aperture(source, name, center, u, v, *, surround=2.0, faces=None, steps=6, pinch=0.0, outline=None, crown=0.0, support=None, gap=0.0, minimum=0.0)` | Cut a rounded (`pinch`) or polygonal (`outline`) opening into a mesh copy, optionally backed by `support` | Original remains in scene—hide or remove it after checking. |
| `trim(name, *, patch=None, outline=None, holes=None, surround=None, gap_uv=None, resolution=None, template=None)` | Cut an editable insert, optional holes, and surround from a Coons patch | Stores recipe for clean rebuilds via `template=...`. |
| `conform(source, template, name, *, direction=None, offset=0.0, relief=0.0, max_distance=None, minimum=None, preview=False)` | Project a raised/flat mesh detail onto a surface and bind it | Driver edits with `followers="auto"` update bound details automatically. |
| `trace(source, name, points, spacing, radius, *, offset=0.0, inset=0.0, closed=False, dash=None, max_distance=None)` | Project editable POLY curves (trim, piping, stitching) onto a mesh and bind them | `dash=[length, gap]` centers dashes along the path. |
| `paint(name, attribute, points, radius, color, *, background=(0,0,0,1), opacity=1.0, hardness=0.0, max_distance=None, preview=False)` | Write linear RGBA marks into a `POINT FLOAT_COLOR` attribute | Wire the attribute into the shader; avoids overlapping geometry. |
| `folds(name, guides=(), *, waves=(), strain=None, max_slope=0.6, group=None, thickness=(), strict=True, **edit)` | Static cloth drape, directional pleats, or compression wrinkles from a rest mesh | Resolve each wavelength with >=4 edges. Supports `followers="auto"`, `check_pairs`, `preview=True`. |
| `strands(source, name, count, length, radius, *, segments=6, spacing=0, group=None, direction=(0,0,0), bend=(0,0,0), scatter=0.12, variation=0.2, tip=0.15, avoid=(), seed=0, attempts=10, caps=False, preview=False)` | Distributed tapered POLY strands (fur, bristles, flyaway hairs) with obstacle avoidance and bound roots | Best for distributed fibers; for hero sculpted hair locks/ribbons, native beveled `CURVE` objects give direct silhouette control. Re-audit with `audit(full=True, curves=True)`. |
| `optimize(name, *, handles=(), axis=None, lock_boundary=True, features=(), pins=(), lock_sharp=True, preserve_symmetry=False, preserve_thickness=False, thickness=(), ...)` | Fair/lift a connected sheet while minimizing curvature and reflection distortion | Split closed or folded geometry into open sheets first. |
| `align(seams, *, pins=None, tolerances=None, reflection_views=None, smoothness=2.0, max_move=None, thickness=(), preview=False, measure_only=False, iterations=4)` | Match sampled G2/G3 derivatives across multi-panel seams | `order` (`2` or `3`) is a key **inside each seam dict**, not a top-level argument. Keeps separate meshes; use `weld` to merge physically. |
| `weld(objects, name="Welded", tolerance=1e-5, closed=False, allow_existing_contacts=False)` | Split coarse boundary edges and join matching open seams into one evaluated mesh | Fails on point contacts or ambiguous overlaps. |
| `relax(name, limit, *, strength=0.5, iterations=3, bend=0.35, pins=(), group=None, thickness=(), strict=True, **edit)` | Curvature-preserving normal smoothing | Leaves open boundaries, pins, and zero-weight `group` vertices fixed. |
| `adapt(source, name="Refined", *, error=None, max_length=None, passes=3, quads=True, smooth=0.0, budget=500000)` / `flow(source, offsets, name="Flow", *, seeds=None, vertices=None, crease=None, group=None, ridge=False, closed=True)` | Curvature-driven subdivision or contour loop routing around features/creases | Both operate on evaluated geometry and create a new mesh. |
| `recap(source, name=None, *, threshold=64, faces=None, replace=False)` | Rebuild high-valence convex planar end n-gons into quad grids | Run before binding, shape keys, or subdivision. |

## 3. Fitting, Constraints & Assemblies (`bl_shape`)

| Signature | Purpose | Key notes & limits |
|---|---|---|
| `fit(objects, source, target, radius, pins=(), mirror=False, *, core_radius=0.0, thickness=(), strict=False, **edit)` | Compact Wendland RBF deformation moving world landmarks | `mirror=True` enforces symmetry across `X=0`; `core_radius>0` translates inserts rigidly. Supports `preview=True`, `followers="auto"`, `check_pairs`, `armatures`. |
| `solve(objects, landmarks, radius, *, thickness=(), strict=True, core_radius=0.0, preview=False, allow_existing_contacts=False, check_pairs=(), followers=(), armatures=(), tolerance_px=None, **options)` | Satisfy geometric constraints (`distance`, `angle`, `ratio`, `perimeter`, `plane`, `symmetry`, `fraction`, `chains`) and/or calibrated 2D `views` | Single view requires `lock_depth=True` and reliable starting depth. Pass `pins`, `targets`, `constraints`, `views` via `**options`. |
| `calibrate(landmarks, views, *, robust_px=None, tolerance_px=None, iterations=50, cameras=None)` | Estimate pinhole camera pose and focal length from 3D-to-2D correspondences | Needs >=6 non-coplanar points (or >=4 with `initial` guess). Withhold `check_pixels` to spot inconsistent drawings. |
| `match(objects, views, *, radius=None, controls=32, directions=64, pins=(), tolerance=1.0, iterations=24, regularization=0.01, landmarks=None, landmark_weight=1.0, tolerance_px=None, thickness=(), strict=True, **edit)` | Fit a shared field to 2+ calibrated silhouettes (masks or contours) and optional surface landmarks | Evaluates outer envelope + scanlines only; holes and interior gaps between separate parts are invisible to it. |
| `tape(name, label, *, path=None, axis="Z", at=None, near=None, recut=False, closed=True, replace=False)` & `resize(name, targets, radius, *, controls=12, pins=(), objects=(), iterations=15, tolerance=1e-5, strict=True, thickness=(), **edit)` | Measure named path lengths / circumferences and deform to target values | Stored tapes survive `.blend` reload until topology changes. |
| `morph(name, regions, *, landmarks=(), targets=None, regularization=1e-10, overlap=0.0, iterations=20, tolerance=None, strict=True, thickness=(), **edit)` | Blend aligned example meshes or regional modes | Requires matching vertex/polygon indexing across examples. |
| `thickness(objects, rules, **edit)` | Enforce clearance across paired layers (`{"base":"Body","surface":"Top","minimum":0.003}`) | Can also be passed as `thickness=[...]` during `fit`, `solve`, `match`, `resize`, `morph`, `folds`, `relax`. |
| `bind(source, name, *, max_distance=None, replace=False, pins=())` / `transfer(followers, *, strict=True, **edit)` / `lod(source, name, ratio, *, lock_boundary=True)` | Bind follower mesh/curve `name` to `source`, propagate updates, or build boundary-locked LODs | Pass `followers="auto"` on driver edits to propagate chains automatically. |

## 4. Inspection & Verification (`bl_shape`)

- `preflight(objects=None, *, threshold=64, quad_budget=2000000)` — Check base meshes for high-valence/high-sided subdivision hazards without evaluating modifiers.
- `audit(name=None, intersections=False, *, objects=None, check_pairs=(), all_pairs=False, curves=False, details=False, strand_radius=False, size_limits=None, full=False, group_by=None)` — Topology defects, self-intersections, and cross-object pair rules: `{"pair":["A","B"],"minimum":0.002}`, `{"pair":[...],"mode":"join"|"allow"}`, `{"within":[...],"mode":...}`, `{"between":[groupA,groupB],"minimum":...}`, plus `group_by="collection"|"parent"`. Inspect `result["ok"]` and `coverage`.
- `gap(source, target)` — Vertex-to-surface distance quantiles (`min_median_max`), `closest_point`, and `overlap_pairs`. Reverse args to sample both directions.
- `section(name, at, axis="Z", *, loops=False)` — Planar slices (axis string or 3D normal vector); `loops=True` traces closed contour areas and Fourier harmonics.
- `bounds(objects=None, *, strand_radius=False, details=False, size_limits=None)` — Evaluated world bounds across meshes, curves, surfaces, and strands.
- `silhouette(rows, objects=None, *, view=None, image=None, channel="alpha", threshold=0.5, half_band=0)` / `visibility(name, occluders, *, view=None, resolution=(64,64))` — Outline widths against a mask or ray-sampled visible fraction.
- `sweep(*, axis, angles=None, distances=None, pivot=None, moving=None, obstacles=None, minimum=0.0, max_reports=32)` — Rigidly sweep `moving` (or `pivot` descendants) against `obstacles` across intermediate poses without mutating the scene.
- `fairness(name, origin, u, v, depth, *, resolution=(65,65), window=11)` / `differential(name, *, vertices=None)` — Curvature variation scans and principal curvature / quad-flow / UV-stretch diagnostics.

## 5. Helpers (`bl_helpers`)

- `ensure_object_mode()` — Switch to Object Mode if needed; returns prior mode.
- `setup_cycles(backend="AUTO")` — Switches `render.engine` to `CYCLES`, enables GPU + GPU OIDN + persistent data, and installs the `render_init` hook idempotently.
- `validate_scene()` / `inspect_scene()` — Python wrappers over `_bl_cli.validate` (includes NaN check) and `_bl_cli.inspect_scene`.
- `move_to_collection(objects, collection_name, *, exclusive=True, parent=None)` — Moves object(s) into a named collection (creating it if needed) and unlinks from all other collections (`Scene Collection` included) when `exclusive=True`.
- `toggle_collection(name, visible=True, recursive=False)` — Shows/hides a collection in viewport and render, clears `LayerCollection.exclude` when showing, preserves hidden child variants by default (`recursive=False`), and reports actual `visible_objects`.
- `check_symmetry(name, *, axis="X", plane=0.0, tolerance=1e-3, mode="surface", evaluated=True)` — Measures bilateral symmetry (`mode="surface"` via BVHTree tolerates asymmetric cap tessellation; `mode="vertex"` checks strict vertex pairing).
- `audit_layers(base, layers, *, minimum=0.001, check_between_layers=True, allow_pairs=(), intersections=False)` — Audits clearance between one or more `base` meshes and `layers` (plus layer-to-layer pairs minus `allow_pairs`) with per-layer `gaps_to_base`.
- `render_views(out_dir, *, targets=None, views=None, resolution=(768,768), samples=16, engine=None, lens=50.0, ortho=False, padding=1.25, lighting="studio", focus_center=None, focus_radius=None, contact_sheet=None, columns=2)` — Renders multi-angle PNGs (`front`, `three_quarter`, `side`, `back` by default) cleanly without leaking temporary cameras, lights, world, or Cycles/render settings. Defaults to GPU `CYCLES` in headless mode; with `lighting="studio"` hides existing lights and adds a neutral mid-grey world backdrop; pass `focus_center`/`focus_radius` for close-ups.

## 6. Headless CLI (`scripts/blender-cli`)

Runs stock Blender headlessly with JSON/script output on stdout and Blender logs on stderr:

- `scripts/blender-cli help` — JSON inventory of verbs, formats (`glb`, `gltf`, `fbx`, `obj`, `stl`, `ply`, `abc`, `usd*`), and primitives.
- `scripts/blender-cli install-modules [--force]` — Symlinks `bl_shape`, `_bl_cli.py`, and `bl_helpers.py` into Blender's user `addons/modules`.
- `scripts/blender-cli probe file.blend` — Lists datablocks in a `.blend` without opening it.
- `scripts/blender-cli script.py [args...]` — Runs a Python script with `bpy`, `bl_shape`, and `bl_helpers` importable.
- `scripts/blender-cli open in.blend validate shape audit '{"full":true}' export out.glb save out.blend` — Chained verbs (`open`, `save`, `import`, `export`, `preview`, `render`, `cycles`, `shape`, `human`, `validate`, `inspect`).
- `scripts/blender-cli --stream` — Persistent JSONL worker supporting `checkpoint` / `undo` / `redo`.
