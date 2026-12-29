"""Strict validation for the shared `apps` fallback skill and all shipped app manifests."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest import mock

# abspath, not resolve(): keep the deployed ~/.agents tree across arcus per-file symlinks.
AGENTS = Path(os.path.abspath(__file__)).parents[1]
APPS = AGENTS / "apps"
APPS_SKILL = AGENTS / "skills" / "apps"
SCRIPTS_SKILL = AGENTS / "skills" / "app-scripts"
# `tool --password "$(vw get ...)"` puts the value in the process list, where every program can read it.
SECRET_IN_ARGUMENT = re.compile(r"\$\(\s*(?:vw get|rbw|secret-tool lookup|cat [^)]*(?:secret|token|password|key))\b", re.IGNORECASE)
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

    def test_a_signed_in_site_is_hinted_by_name_and_leads_to_the_users_own_browser(self):
        with mock.patch.object(app_router, "_append_log"):  # this root is the real one once deployed
            hint = app_router.route_prompt("claude", {"prompt": "Can you search my amazon orders for a boxer?"}, AGENTS)
        self.assertRegex(hint, r"(?m)^- `amazon` \(name match\): ")
        self.assertLess(len(hint), 400)
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        self.assertIn("\n- `zen-browser`: ", app_router.render_playbooks(manifests, [("amazon", None)]))
        for prompt in ("Copy the build to Amazon S3", "Which Amazon Linux image is this?"):
            with self.subTest(prompt=prompt):
                self.assertEqual(app_router.select_candidates(manifests, prompt, None).tier, "weak")
        self.assertEqual(app_router.select_candidates(
            manifests, "", None, hosts={"docs.aws.amazon.com"}, exact_only=True).tier, "none")

    def test_opening_any_site_in_the_t3_panel_says_which_browser_to_use(self):
        # Without a playbook, with one that needs only the password manager, and with one that needs Zen.
        for url, site in (("https://bills.example/account", None), ("https://console.anthropic.com", "anthropic"),
                          ("https://www.amazon.ca", "amazon")):
            with self.subTest(url=url):
                call = {"tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": url}}
                with mock.patch.object(app_router, "_append_log"):
                    context = app_router.route_tool("claude", call, AGENTS).context
                self.assertIn("use the `zen-browser` playbook instead", context)
                self.assertLess(len(context), 1000)
                if site:
                    self.assertIn(f"- `{site}` (site match): ", context)

    def test_every_playbook_stays_a_short_list_of_commands(self):
        manifests = app_router.validate_all(APPS, skills_root=AGENTS / "skills")
        for app_id in manifests:
            with self.subTest(app=app_id):
                self.assertLessEqual(len(app_router.render_playbooks(manifests, [(app_id, None)])), 2500,
                                     "Move background to a REFERENCE.md beside the playbook.")

    def test_short_commands_run_the_scripts_they_name(self):
        commands = AGENTS.parent / ".local/bin"
        for name in ("playbook", "zen", "vw", "keyprobe", "blender-cli"):
            with self.subTest(command=name):
                self.assertTrue(os.access(commands / name, os.X_OK))
                (target,) = re.findall(r'"\$HOME/([^"]+)"', (commands / name).read_text(encoding="utf-8"))
                self.assertTrue((AGENTS.parent / target).is_file())
        shown = subprocess.run([str(commands / "playbook"), "zen-browser"], capture_output=True, text=True, check=True,
                               env={**os.environ, "HOME": str(AGENTS.parent)})
        self.assertIn("## App `zen-browser`", shown.stdout)

    def test_no_playbook_puts_a_secret_in_a_command_argument(self):
        for leak in ('zen type CSS "$(vw get ID --field totp)"', 'tool --token "$(cat ~/token.txt)"', '--key "$(secret-tool lookup a b)"'):
            with self.subTest(leak=leak):
                self.assertRegex(leak, SECRET_IN_ARGUMENT)
        for path in sorted([*APPS.glob("*/*.md"), *(AGENTS / "skills").glob("*/APP.md")]):
            with self.subTest(file=str(path)):
                self.assertIsNone(SECRET_IN_ARGUMENT.search(path.read_text(encoding="utf-8")),
                                  "Hand the value over as the app-scripts skill describes.")

    def test_the_apps_skill_leads_to_the_contract_for_handling_secrets(self):
        text = (APPS_SKILL / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("](../app-scripts/SKILL.md)", text)

    def test_relative_markdown_links_resolve(self):
        files = [APPS_SKILL / "SKILL.md", SCRIPTS_SKILL / "SKILL.md", *sorted(APPS.glob("*/APP.md"))]
        for path in files:
            text = path.read_text(encoding="utf-8")
            for target in re.findall(r"\]\(([^)]+)\)", text):
                if "://" in target or target.startswith("#"):
                    continue
                with self.subTest(file=str(path), target=target):
                    self.assertTrue((path.parent / target.split("#", 1)[0]).exists())


if __name__ == "__main__":
    unittest.main()
