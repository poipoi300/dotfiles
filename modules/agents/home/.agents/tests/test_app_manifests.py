"""Strict validation for the shared `apps` fallback skill and all shipped app manifests."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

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

    def test_signed_in_sites_lead_to_the_users_own_browser(self):
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        decision = app_router.select_candidates(manifests, "Can you search my amazon orders for a boxer?", None)
        self.assertEqual([app for app, _ in app_router._expand_requires(manifests, decision.full_targets)],
                         ["amazon", "zen-browser", "vaultwarden"])
        for prompt in ("Copy the build to Amazon S3", "Which Amazon Linux image is this?"):
            with self.subTest(prompt=prompt):
                self.assertEqual(app_router.select_candidates(manifests, prompt, None).tier, "weak")
        self.assertEqual(app_router.select_candidates(
            manifests, "", None, hosts={"docs.aws.amazon.com"}, exact_only=True).tier, "none")

    def test_opening_any_site_in_the_t3_panel_names_the_other_browser_first(self):
        def opened(url: str) -> str:
            call = {"tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": url}}
            with mock.patch.object(app_router, "_append_log"):  # this root is the real one once deployed
                return app_router.route_tool("claude", call, AGENTS).context

        # Without a playbook, with one that needs only the password manager, and with one that needs Zen.
        for url in ("https://bills.example/account", "https://console.anthropic.com", "https://www.amazon.ca"):
            with self.subTest(url=url):
                context = opened(url)
                self.assertIn("apps.py zen-browser", context[:1000])
                self.assertLessEqual(len(context), app_router.MAX_RENDER_CHARS)
        self.assertTrue(opened("https://bills.example/account").startswith("[App router · t3-browser]\n"))
        self.assertIn("App `anthropic`", opened("https://console.anthropic.com"))

    def test_every_playbook_fits_what_providers_show(self):
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        for app_id in manifests:
            with self.subTest(app=app_id):
                text = app_router.render_playbooks(manifests, [(app_id, None)])
                self.assertLessEqual(len(text), app_router.MAX_RENDER_CHARS,
                                     "Move background to a REFERENCE.md beside the playbook and link it.")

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
