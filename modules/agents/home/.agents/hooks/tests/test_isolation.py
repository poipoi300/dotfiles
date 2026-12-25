"""Unit tests pinning the shared hook-test module isolation helper."""

from __future__ import annotations

import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

TESTS_DIR = Path(os.path.abspath(__file__)).parent
sys.path.insert(0, str(TESTS_DIR))
import _isolation


class IsolationHelperTests(unittest.TestCase):
    def test_isolate_hook_module_patches_and_restores_state(self) -> None:
        orig_root = Path("/original/root")
        sentinel_budget = object()
        sentinel_routing = object()
        fake_model_guard = types.SimpleNamespace(routing=sentinel_routing, agent_memory=types.SimpleNamespace(
            slice_folder=None, _runtime_folder=None, _new_builders=None))
        fake_native = types.SimpleNamespace(
            ROOT=orig_root,
            budget=sentinel_budget,
            model_guard=fake_model_guard,
        )

        cleanups: list[tuple] = []

        def fake_add_cleanup(fn, *args, **kwargs) -> None:
            cleanups.append((fn, args, kwargs))

        with patch.object(unittest, "addModuleCleanup", side_effect=fake_add_cleanup):
            temp_root = _isolation.isolate_hook_module(fake_native, "test-iso-pin-")

        try:
            self.assertIsInstance(temp_root, Path)
            self.assertTrue(temp_root.is_dir())
            self.assertEqual(fake_native.ROOT, temp_root)
            self.assertNotEqual(fake_native.ROOT, orig_root)
            self.assertIsNone(fake_native.budget)
            self.assertIsNone(fake_model_guard.routing)
            self.assertGreaterEqual(len(cleanups), 4)
            for folder in (fake_model_guard.agent_memory.slice_folder, fake_model_guard.agent_memory._runtime_folder):
                self.assertTrue(folder().is_relative_to(temp_root))
            self.assertEqual(fake_model_guard.agent_memory._new_builders(0.0), [])
        finally:
            for fn, args, kwargs in reversed(cleanups):
                fn(*args, **kwargs)

        self.assertEqual(fake_native.ROOT, orig_root)
        self.assertIs(fake_native.budget, sentinel_budget)
        self.assertIs(fake_model_guard.routing, sentinel_routing)
        self.assertEqual(set(vars(fake_model_guard.agent_memory).values()), {None})
        self.assertFalse(temp_root.exists())


if __name__ == "__main__":
    unittest.main()
