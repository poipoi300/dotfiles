"""Shared module-level state isolation helper for hook unit tests."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def isolate_hook_module(native_mod, prefix: str) -> Path:
    """Keep hook tests off live usage/routing modules and real ~/.agents/hooks/state."""
    state = tempfile.TemporaryDirectory(prefix=prefix)
    unittest.addModuleCleanup(state.cleanup)
    root = Path(state.name)
    for target, attr, value in (
        (native_mod, "ROOT", root),
        (native_mod, "budget", None),
        (native_mod.model_guard, "routing", None),
        # Neither this machine's jobs nor another test's launches may decide whether a builder fits.
        (native_mod.model_guard.agent_memory, "slice_folder", lambda: root / "jobs"),
        (native_mod.model_guard.agent_memory, "_runtime_folder", lambda: root),
        (native_mod.model_guard.agent_memory, "_new_builders", lambda now: []),
    ):
        patcher = patch.object(target, attr, value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)
    return root
