+++
id = "blender-modeling"
description = "Work in Blender: the live MCP, parametric modelling and fitting with bl_shape, and headless builds, audits and renders with blender-cli"

[triggers]
exact = ["blender", "blender-cli", "bpy", "bl_shape"]
weak = [".blend", "blend file"]
binaries = ["blender", "blender-cli"]
+++

<!-- SPDX-License-Identifier: GPL-2.0-or-later -->

Every call and its limits: `~/.agents/skills/blender-modeling/references/bl_shape-catalog.md`. Choosing a build method, reference images, layered parts, sharp edges: `references/workflows.md` beside it.

```sh
blender-cli build.py                          # run a script with bpy, bl_shape and bl_helpers importable
blender-cli open in.blend validate shape audit '{"full":true}' export out.glb save out.blend   # verbs chain
blender-cli --stream                          # JSONL worker with checkpoint, undo and redo
blender-cli probe file.blend                  # list what a file holds without opening it
blender-cli help                              # every verb and format
blender-cli install-modules                   # once, so a live Blender can import bl_shape and bl_helpers
```

```python
# In the user's open Blender (MCP execute_blender_code), or in build.py
import bl_shape, bl_helpers, json
bl_shape.guide()                              # recipes by topic: guide("organic")
bl_helpers.ensure_object_mode()               # most edits need it
print(json.dumps(bl_shape.audit(full=True)))  # results come back as dicts: print them to read them
bl_helpers.render_views("renders", contact_sheet="sheet.png")   # several angles; in a live session prefer the MCP's look
```

- A live session has no undo for scripts: save a copy first with `bpy.ops.wm.save_as_mainfile(filepath=..., copy=True)`.
- Scale is metres, Z up, front `-Y`, mirrored across `X = 0`.
- Judge form from several angles, and check it with `audit`, `gap` and `preflight` before subdividing or delivering.
