"""Strict validation for the shared `apps` fallback skill and all shipped app manifests."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import sys
import unittest

# abspath, not resolve(): keep the deployed ~/.agents tree across arcus per-file symlinks.
AGENTS = Path(os.path.abspath(__file__)).parents[1]
APPS = AGENTS / "apps"
APPS_SKILL = AGENTS / "skills" / "apps"
sys.path.insert(0, str(AGENTS / "hooks"))
import app_router

try:
    import yaml
except ImportError:
    yaml = None


def _load_validator():
    path = AGENTS / "skills/skill-creator/scripts/quick_validate.py"
    spec = importlib.util.spec_from_file_location("apps_skill_validator", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class AppManifestTests(unittest.TestCase):
    @unittest.skipIf(yaml is None, "python-yaml is not installed")
    def test_apps_skill_passes_quick_validate_and_uses_portable_frontmatter(self):
        valid, reason = _load_validator().validate_skill(APPS_SKILL)
        self.assertTrue(valid, reason)
        _, header, body = (APPS_SKILL / "SKILL.md").read_text(encoding="utf-8").split("---", 2)
        metadata = yaml.safe_load(header)
        self.assertEqual(set(metadata), {"name", "description"})
        self.assertEqual(metadata["name"], "apps")
        self.assertNotIn("disable-model-invocation", metadata)
        self.assertLessEqual(len(metadata["description"]), 1024)
        self.assertTrue(body.strip())

    def test_all_shipped_app_manifests_are_valid(self):
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        self.assertIn("vaultwarden", manifests)
        self.assertIn("omnivox", manifests)
        self.assertIn("cegep-rimouski", manifests["omnivox"].accounts)
        self.assertEqual(manifests["omnivox"].requires, ("vaultwarden",))

    def test_blender_filename_is_a_weak_signal(self):
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        decision = app_router.select_candidates(manifests, "Open scene.BLEND.", None)
        self.assertEqual(decision.tier, "weak")
        self.assertEqual([hint.target_id for hint in decision.hint_targets], ["blender-modeling"])
        self.assertFalse(decision.full_targets)
        for prompt in (
            "Blend the colors",
            "Copy scene.blend1",
            "Open scene.blend.png",
            "Open scene.blend_backup",
            "Open scene.blend..png",
            "Open models.blend/README.md",
            r"Open models.blend\README.md",
        ):
            with self.subTest(prompt=prompt):
                self.assertEqual(app_router.select_candidates(manifests, prompt, None).tier, "none")

    def test_relative_markdown_links_resolve(self):
        files = [APPS_SKILL / "SKILL.md", *sorted(APPS.glob("*/APP.md"))]
        for path in files:
            text = path.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)]+)\)", text):
                if "://" in target or target.startswith("#"):
                    continue
                with self.subTest(file=str(path), target=target):
                    self.assertTrue((path.parent / target.split("#", 1)[0]).exists())


if __name__ == "__main__":
    unittest.main()
