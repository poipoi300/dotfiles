# SPDX-License-Identifier: GPL-2.0-or-later
"""Bridge stock Blender's --python invocation to _bl_cli and bl_shape."""

import json
import os
from pathlib import Path
import sys

import bpy


def probe(args):
    reply = {"cmd": "probe", "id": 1, "ok": False}
    if len(args) != 1:
        reply["error"] = {"type": "Usage", "message": "Expected probe file.blend"}
        status = 2
    else:
        try:
            with bpy.data.libraries.load(os.path.abspath(args[0])) as (src, _):
                blocks = {
                    key: getattr(src, key)
                    for key in dir(src)
                    if key != "version" and getattr(src, key)
                }
                reply.update(ok=True, result={"version": src.version, "blocks": blocks})
            status = 0
        except (OSError, RuntimeError, ValueError) as exc:
            reply["error"] = {"type": "ReadError", "message": str(exc)}
            status = 1
    with os.fdopen(3, "w", encoding="utf-8") as out:
        print(json.dumps(reply), file=out)
    return status


def main():
    if "--" not in sys.argv:
        print("Expected '--' followed by command, script.py, or --stream", file=sys.stderr)
        return 2
    args = sys.argv[sys.argv.index("--") + 1:]
    if not args:
        print("Expected command, script.py, or --stream after '--'", file=sys.stderr)
        return 2
    if args[0] == "probe":
        return probe(args[1:])
    sys.argv = [sys.argv[0], *args]
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _bl_cli

    bpy.ops.wm.read_factory_settings(use_empty=True)
    return _bl_cli.main(3, args[0].lower().endswith(".py"))


sys.exit(main())
