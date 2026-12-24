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
    ):
        patcher = patch.object(target, attr, value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)
    return root
