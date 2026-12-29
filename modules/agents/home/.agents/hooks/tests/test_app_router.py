"""Unit tests for the shared app router, cooperative rbw shell guardrail, and provider wiring."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HOOKS = Path(os.path.abspath(__file__)).parents[1]
AGENTS_SRC = HOOKS.parent
sys.path.insert(0, str(HOOKS))
sys.path.insert(0, str(AGENTS_SRC))

import app_router
import native
import register


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _seed_root(base: Path) -> Path:
    root = base / ".agents"
    (root / "hooks").mkdir(parents=True, exist_ok=True)
    _write(
        root / "apps/vaultwarden/APP.md",
        """+++
id = "vaultwarden"
description = "Vault status helper"
requires = []

[triggers]
exact = ["vaultwarden", "rbw"]
weak = ["password manager"]
binaries = ["rbw", "bitwarden-desktop"]
+++

## Facts

Use vw.py status.
""",
    )
    _write(
        root / "apps/omnivox/APP.md",
        """+++
id = "omnivox"
description = "College portal"
requires = ["vaultwarden"]

[triggers]
exact = ["omnivox"]
weak = ["homework", "devoir"]
domains = [".omnivox.ca"]

[account_defaults]
preferences = ["Submit immediately when requested."]
procedures = ["Sign in manually."]

[account_defaults.settings]
login_path = "/Login/Account/Login"
+++

## Facts

Shared portal body.
""",
    )
    _write(
        root / "apps/omnivox/accounts/cegep-rimouski.toml",
        """id = "cegep-rimouski"
label = "Collège de Rimouski"
url = "https://cegep-rimouski.omnivox.ca"
vault_item = "omnivox-cegep-rimouski"
vault_user = "hidden-student@example.invalid"

[triggers]
exact = ["rimouski", "cegep-rimouski"]
repos = []
""",
    )
    return root


def _seed_browser_app(root: Path, *, tools: str = '["preview_open", "preview_navigate"]', stop: str = "Use the other browser.") -> None:
    line = f'stop = "{stop}"\n' if stop else ""
    _write(root / "apps/panel/APP.md",
           f'+++\nid = "panel"\ndescription = "Browser panel"\n{line}[triggers]\ntools = {tools}\n+++\nPanel body.\n')


class RouterSkillTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="router-skills-")
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.root = self.home / ".agents"
        source = _write(
            self.home / "source/APP.md",
            '+++\nid = "mesh-guide"\ndescription = "Use for mesh work."\n'
            '[triggers]\nexact = ["mesh-cli", ".mesh"]\nweak = ["mesh guide"]\nbinaries = ["mesh-cli"]\n'
            '+++\n\nSynthetic mesh procedure.\n',
        )
        card = self.root / "skills/mesh-guide/APP.md"
        card.parent.mkdir(parents=True)
        card.symlink_to(source)
        _write(
            self.root / "skills/vector-guide/APP.md",
            '+++\nid = "vector-guide"\ndescription = "Use for vector work."\n'
            '[triggers]\nweak = ["mesh guide"]\n+++\n\nSynthetic vector procedure.\n',
        )
        _write(
            self.root / "skills/vector-guide/SKILL.md",
            '---\nname: vector-guide\ndescription: Use for vector work.\n'
            '---\nRead the [vector playbook](APP.md).\n',
        )
        _write(
            self.root / "skills/workflow/SKILL.md",
            '---\nname: workflow\ndescription: Use when asked about a workflow.\n---\nWorkflow body.\n',
        )

    def test_shared_skills_route_through_each_registered_prompt_hook(self):
        hooks = self.root / "hooks"
        hooks.mkdir()
        for source in HOOKS.glob("*.py"):
            (hooks / source.name).symlink_to(source)
        invalid = self.root / "skills/invalid/APP.md"
        invalid.parent.mkdir()
        invalid.write_bytes(b"\xff")

        for provider in ("claude", "codex", "antigravity"):
            with self.subTest(provider=provider):
                handler = register.handlers(self.home, provider)

                def submit(prompt):
                    if provider == "antigravity":
                        payload = {"hookEventName": "PreInvocation", "conversationId": "session",
                                   "lastUserInput": prompt}
                        command = handler["PreInvocation"][0]["command"]
                    else:
                        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "session",
                                   "prompt": prompt}
                        command = handler["UserPromptSubmit"][0]["hooks"][0]["command"]
                    result = subprocess.run(
                        ["/bin/sh", "-c", command], input=json.dumps(payload), text=True, capture_output=True,
                        cwd=self.home, env={"HOME": str(self.home), "PATH": os.defpath}, check=True, timeout=5,
                    )
                    self.assertEqual(result.stderr, "")
                    reply = json.loads(result.stdout or "{}")
                    if not reply:
                        return ""
                    if provider == "antigravity":
                        (step,) = reply["injectSteps"]
                        return step["systemMessage"]["systemMessage"]
                    output = reply["hookSpecificOutput"]
                    self.assertEqual(output["hookEventName"], "UserPromptSubmit")
                    return output["additionalContext"]

                self.assertEqual(submit("Review the workflow"), "")
                self.assertEqual(submit("Review model.mesh"), "")
                self.assertEqual(submit("Find a mesh guide"), "\n".join([
                    "[App router]",
                    "These playbooks may be useful. Open the ones you need with `playbook <id>`:",
                    "- `mesh-guide` (keyword match): Use for mesh work.",
                    "- `vector-guide` (keyword match): Use for vector work.",
                ]))
                self.assertEqual(submit("Find a mesh guide"), "")
                named = submit("Use mesh-cli")
                self.assertIn("- `mesh-guide` (name match): Use for mesh work.", named)
                self.assertNotIn("vector-guide", named)
                self.assertNotIn("procedure", named)
                self.assertEqual(submit("Try mesh-cli again"), "")

    def test_instructions_t3_code_puts_before_a_prompt_do_not_route(self):
        wrapped = "<t3_code_instructions>\n{}\n</t3_code_instructions>\n\n<user_request>\n{}\n</user_request>"
        for number, (instructions, request, routed) in enumerate((("mesh-cli", "Review this diff.", False),
                                                                  ("Be brief.", "mesh-cli", True))):
            payload = {"last_user_input": wrapped.format(instructions, request), "session_id": f"wrapped-{number}"}
            self.assertEqual(bool(app_router.route_prompt("antigravity", payload, self.root)), routed, request)

    def test_tool_activation_and_prompt_share_session_state(self):
        payload = {"session_id": "tool-first", "tool_name": "Bash", "tool_input": {"command": "mesh-cli --help"}}
        routed = app_router.route_tool("codex", payload, self.root)
        self.assertIn("- `mesh-guide` (its command): Use for mesh work.", routed.context)
        self.assertFalse(routed.should_deny)
        self.assertEqual(app_router.route_prompt("codex", {**payload, "prompt": "mesh-cli"}, self.root), "")

    def test_existing_app_wins_an_id_collision(self):
        _write(
            self.root / "apps/mesh-guide/APP.md",
            '+++\nid = "mesh-guide"\ndescription = "Existing app."\n'
            '[triggers]\nexact = ["mesh-cli"]\n+++\n\nExisting app body.\n',
        )
        full = app_router.route_prompt("claude", {"prompt": "mesh-cli"}, self.root)
        self.assertIn("- `mesh-guide` (name match): Existing app.", full)
        self.assertNotIn("Use for mesh work.", full)

    def test_invalid_skill_repo_trigger_leaves_valid_routes_available(self):
        for repo in ("~router-nonexistent-fixture-user/project", r"/tmp/\u0000"):
            with self.subTest(repo=repo):
                _write(
                    self.root / "skills/invalid/APP.md",
                    '+++\nid = "invalid"\ndescription = "Invalid fixture."\n'
                    f'[triggers]\nrepos = ["{repo}"]\n+++\n',
                )
                with self.assertRaisesRegex(app_router.ManifestError, "repository trigger"):
                    app_router.validate_all(self.root / "apps", skills_root=self.root / "skills")
                full = app_router.route_prompt("claude", {"prompt": "mesh-cli"}, self.root)
                self.assertIn("- `mesh-guide` (name match)", full)

    def test_opted_in_skill_requires_a_trigger(self):
        _write(
            self.root / "skills/empty/APP.md",
            '+++\nid = "empty"\ndescription = "Empty trigger set."\n[triggers]\n+++\nSkill body.\n',
        )
        with self.assertRaisesRegex(app_router.ManifestError, "at least one trigger"):
            app_router.validate_all(self.root / "apps", skills_root=self.root / "skills")


class ManifestValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-router-manifest-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_valid_manifest_merges_defaults_and_derives_domain(self):
        agents = _seed_root(self.root)
        manifests = app_router.validate_all(agents / "apps")
        account = app_router.load_account(agents / "apps", "omnivox", "cegep-rimouski")
        self.assertEqual(account.preferences, ("Submit immediately when requested.",))
        self.assertEqual(account.settings["login_path"], "/Login/Account/Login")
        self.assertIn("cegep-rimouski.omnivox.ca", account.triggers.domains)
        self.assertIn("vaultwarden", manifests)

    def test_rejects_unknown_keys_bad_ids_and_traversal(self):
        apps = self.root / "apps"
        _write(apps / "demo/APP.md", '+++\nid = "demo"\ndescription = "d"\nextra = 1\n+++\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)
        with self.assertRaises(app_router.ManifestError):
            app_router.load_account(apps, "../etc", "passwd")
        with self.assertRaises(app_router.ManifestError):
            app_router.load_account(apps, "demo", "../escape")

    def test_rejects_triggers_and_repos_in_account_defaults_and_top_level_account_repos(self):
        for bad_block in ('[account_defaults.triggers]\nexact = ["x"]\n', '[account_defaults]\nrepos = ["~/r"]\n'):
            apps = self.root / f"case-{abs(hash(bad_block))}"
            _write(apps / "demo/APP.md", f'+++\nid = "demo"\ndescription = "d"\n{bad_block}+++\n')
            with self.assertRaises(app_router.ManifestError):
                app_router.validate_all(apps)
        apps = self.root / "acct-top-repos"
        _write(apps / "demo/APP.md", '+++\nid = "demo"\ndescription = "d"\n+++\n')
        _write(apps / "demo/accounts/one.toml", 'id = "one"\nlabel = "One"\nrepos = ["~/r"]\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)

    def test_rejects_missing_requires_and_cycles(self):
        apps = self.root / "missing-dep"
        _write(apps / "a/APP.md", '+++\nid = "a"\ndescription = "a"\nrequires = ["b"]\n+++\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)
        cycle = self.root / "cycle-dep"
        _write(cycle / "a/APP.md", '+++\nid = "a"\ndescription = "a"\nrequires = ["b"]\n+++\n')
        _write(cycle / "b/APP.md", '+++\nid = "b"\ndescription = "b"\nrequires = ["a"]\n+++\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(cycle)

    def test_password_manager_alias_resolves_to_the_configured_manager(self):
        apps = self.root / "alias"
        _write(apps / "vaultwarden/APP.md", '+++\nid = "vaultwarden"\ndescription = "vw"\n+++\nVW\n')
        _write(apps / "keepass/APP.md", '+++\nid = "keepass"\ndescription = "kp"\n+++\nKP\n')
        _write(apps / "portal/APP.md", '+++\nid = "portal"\ndescription = "p"\nrequires = ["password-manager"]\n+++\nP\n')
        self.assertEqual(app_router.validate_all(apps)["portal"].requires, ("vaultwarden",))
        _write(apps / "config.toml", 'password_manager = "keepass"\n')
        self.assertEqual(app_router.validate_all(apps)["portal"].requires, ("keepass",))
        self.assertEqual(app_router.load_manifests(apps)["portal"].requires, ("keepass",))

    def test_password_manager_alias_errors_strictly_and_degrades_live(self):
        apps = self.root / "alias-missing"
        _write(apps / "portal/APP.md", '+++\nid = "portal"\ndescription = "p"\nrequires = ["password-manager"]\n+++\nP\n')
        _write(apps / "config.toml", 'password_manager = "absent"\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)
        self.assertEqual(app_router.load_manifests(apps)["portal"].requires, ())
        for bad in ('password_manager = 3\n', 'password_manager = "Bad Id"\n', 'other = "x"\n', "not toml ["):
            with self.subTest(config=bad):
                _write(apps / "config.toml", bad)
                with self.assertRaises(app_router.ManifestError):
                    app_router.validate_all(apps)
                self.assertEqual(app_router.load_manifests(apps)["portal"].requires, ())
        (apps / "config.toml").unlink()
        _write(apps / "password-manager/APP.md", '+++\nid = "password-manager"\ndescription = "x"\n+++\nX\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)
        self.assertNotIn("password-manager", app_router.load_manifests(apps))

    def test_password_manager_config_is_validated_even_when_no_app_needs_it(self):
        apps = self.root / "alias-unused"
        _write(apps / "plain/APP.md", '+++\nid = "plain"\ndescription = "p"\n+++\nP\n')
        _write(apps / "config.toml", 'password_manager = "Bad Id"\n')
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(apps)
        self.assertIn("plain", app_router.load_manifests(apps))

    def test_platform_and_shared_account_host_and_repo_promotion(self):
        apps = self.root / "shared"
        shared_repo = (self.root / "shared-repo").resolve()
        unique_repo = (self.root / "unique-repo").resolve()
        shared_repo.mkdir()
        unique_repo.mkdir()
        plat_repo = (self.root / "plat-repo").resolve()
        plat_repo.mkdir()
        _write(
            apps / "lms/APP.md",
            f'+++\nid = "lms"\ndescription = "LMS"\n[triggers]\nexact = ["lms"]\nrepos = ["{plat_repo}"]\n+++\nBody\n',
        )
        _write(
            apps / "lms/accounts/alpha.toml",
            f'id = "alpha"\nlabel = "Alpha"\nurl = "https://portal.example.edu"\n[triggers]\nexact = ["alpha"]\nrepos = ["{shared_repo}", "{unique_repo}"]\n',
        )
        _write(
            apps / "lms/accounts/beta.toml",
            f'id = "beta"\nlabel = "Beta"\nurl = "https://portal.example.edu"\n[triggers]\nexact = ["beta"]\nrepos = ["{shared_repo}"]\n',
        )
        manifests = app_router.validate_all(apps)
        # Shared host alone -> platform card + both hints.
        both = app_router.select_candidates(manifests, "open https://portal.example.edu/home", None)
        self.assertEqual(both.tier, "exact")
        self.assertEqual(both.full_targets, (("lms", None),))
        self.assertEqual([h.target_id for h in both.hint_targets], ["lms/alpha", "lms/beta"])
        # Shared host + unique alias -> selects that unique account.
        one = app_router.select_candidates(manifests, "open https://portal.example.edu for alpha", None)
        self.assertEqual(one.full_targets, (("lms", "alpha"),))
        self.assertEqual(one.hint_targets, ())
        # Shared host + both unique aliases -> tied account hints.
        tie = app_router.select_candidates(manifests, "compare alpha and beta on https://portal.example.edu", None)
        self.assertEqual(tie.full_targets, (("lms", None),))
        self.assertEqual([h.target_id for h in tie.hint_targets], ["lms/alpha", "lms/beta"])
        # Shared repo -> platform + hints; unique repo -> unique account; platform repo -> platform + hints.
        self.assertEqual(app_router.select_candidates(manifests, "check", shared_repo).full_targets, (("lms", None),))
        self.assertEqual(app_router.select_candidates(manifests, "check", unique_repo).full_targets, (("lms", "alpha"),))
        self.assertEqual(app_router.select_candidates(manifests, "check", plat_repo).full_targets, (("lms", None),))
        # Single-account platform repo matches the sole account.
        (apps / "lms/accounts/beta.toml").unlink()
        single = app_router.validate_all(apps)
        self.assertEqual(app_router.select_candidates(single, "check", plat_repo).full_targets, (("lms", "alpha"),))


class GuardAndMatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-router-match-")
        self.addCleanup(self.tmp.cleanup)
        self.root = _seed_root(Path(self.tmp.name))
        self.manifests = app_router.validate_all(self.root / "apps")

    def test_accent_folding_hyphen_space_and_tiers(self):
        hit = app_router.select_candidates(self.manifests, "Remets mon TP sur Cégep Rimouski", None)
        self.assertEqual(hit.tier, "exact")
        self.assertEqual(hit.full_targets, (("omnivox", "cegep-rimouski"),))
        weak = app_router.select_candidates(self.manifests, "Need to check my homework tonight", None)
        self.assertEqual(weak.tier, "weak")
        self.assertEqual(weak.full_targets, ())
        self.assertEqual([h.target_id for h in weak.hint_targets], ["omnivox"])
        none = app_router.select_candidates(self.manifests, "Refactor cargo workspace imports", None)
        self.assertEqual(none.tier, "none")

    def test_rbw_secret_guard_allow_and_deny(self):
        denied = [
            "rbw",
            "rbw get omnivox",
            "rbw show omnivox",
            "rbw code omnivox",
            "rbw totp omnivox",
            "rbw history omnivox",
            "rbw edit omnivox",
            "rbw config show",
            "rbw config set base_url https://example.com",
            "rbw login",
            "rbw unlock",
            "rbw sync",
            "rbw list",
            "rbw ls",
            "rbw list --raw",
            "rbw list --fields=id,user",
            "rbw list --fields name,password",
            "rbw unlocked extra",
            "rbw unknown",
            "/usr/bin/rbw get omnivox",
            "'rbw' get omnivox",
            "r''bw get omnivox",
            "rtk rbw get omnivox",
            "bash -c 'rbw get x'",
            "env -S 'rbw get x'",
            "watch -d rbw get x",
            "flock /tmp/l rbw get x",
            "timeout 5 rbw get x",
            "xargs rbw get",
            "eval 'rbw get x'",
            "su -c 'rbw get x'",
            "pkexec rbw get x",
            "taskset 0 rbw get x",
            "{ rbw get x; }",
            "if true; then rbw get x; fi",
            'echo "$(rbw get x)"',
            "echo `rbw code x`",
            'cat <<< "$(rbw get x)"',
            "cat <<EOF\n$(rbw get x)\nEOF",
            'gh pr create --body "$(cat <<EOF\n$(rbw get x)\nEOF\n)"',
            "echo 'unclosed rbw get x",
            'echo "$(rbw get x',
            "pacman -S rbw",
        ]
        for cmd in denied:
            with self.subTest(denied=cmd):
                reason = app_router.guard_secret_command({"tool_name": "Bash", "tool_input": {"command": cmd}})
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn("`vw list`", reason)
                self.assertIn("`vw get <id>`", reason)
                self.assertIn("rbw unlock", reason)
                self.assertNotIn("get_login", reason)
                self.assertNotIn("fill-login", reason)

        allowed = [
            "rbw --version",
            "rbw -V",
            "rbw --help",
            "rbw -h",
            "rbw help",
            "rbw help unlocked",
            "rbw help lock",
            "rbw help add",
            "rbw help edit",
            "rbw unlocked",
            "rbw unlocked --help",
            "rbw add --help",
            "rbw edit -h",
            "rbw lock",
            "rbw lock -h",
            "command -v rbw",
            "command -V rbw",
            "which rbw",
            "type -p rbw",
            "man rbw",
            "pacman -Qi rbw",
            "echo ';' rbw get secret",
            'echo ";" rbw get secret',
            'echo "rbw get x"',
            "echo '$(rbw get x)'",
            'git commit -m "block rbw get and rbw config show"',
            "cat <<'EOF'\nrbw get x\nEOF",
            "gh pr create --body \"$(cat <<'EOF'\ndon't run `rbw get` or `rbw config show`\nEOF\n)\"",
            "python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py status",
            "python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py list --url https://shop.example.test",
            "python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py get 0d0b1a77-0000-4000-8000-000000000001",
        ]
        for cmd in allowed:
            with self.subTest(allowed=cmd):
                self.assertIsNone(app_router.guard_secret_command({"tool_name": "Bash", "tool_input": {"command": cmd}}))

    def test_guard_verdicts_can_be_read_through_the_live_guard(self):
        script = HOOKS / "app_router.py"

        def bash(command: str) -> dict:
            return {"tool_name": "Bash", "tool_input": {"command": command}}

        cases = {"rbw get x": "deny", "bash -c 'rbw get x'": "deny", "rbw unlocked": "allow", "echo ok": "allow"}
        call = f"python3 -I -B {script} --lines <<'EOF'\n" + "\n".join(cases) + "\nEOF"
        self.assertIsNone(app_router.guard_secret_command(bash(call)))
        with tempfile.TemporaryDirectory() as folder:
            ran = Path(folder) / "ran"
            fake = _write(Path(folder) / "rbw", f"#!/bin/sh\ntouch {ran}\n")
            fake.chmod(0o755)
            env = {**os.environ, "PATH": f"{folder}:{os.environ['PATH']}"}
            shown = subprocess.run(["bash", "-c", call], capture_output=True, text=True, check=True, env=env)
            whole = subprocess.run([sys.executable, "-I", "-B", str(script)], input="cat <<EOF\n$(rbw get x)\nEOF\n",
                                   capture_output=True, text=True, check=True, env=env)
            self.assertFalse(ran.exists())
        rows = [json.loads(line) for line in shown.stdout.splitlines()]
        self.assertEqual({row["command"]: row["verdict"] for row in rows}, cases)
        self.assertEqual(json.loads(whole.stdout)["verdict"], "deny")

        # The entry point earns no exemption: a read beside it, fed into it or passed to it stays denied.
        for command in (
            f"{call}\nrbw get x",
            f"rbw get x | python3 -I -B {script}",
            f'python3 -I -B {script} <<< "$(rbw get x)"',
            f"python3 -I -B {script} <<EOF\n$(rbw get x)\nEOF",
            f"python3 -I -B {script} 'rbw get x'",
        ):
            with self.subTest(denied=command):
                self.assertEqual(app_router.guard_secret_command(bash(command)), app_router.RBW_DENY_MESSAGE)

    def test_shell_url_extraction_and_non_url_flags(self):
        def route(cmd: str) -> app_router.ToolRoute:
            return app_router.route_tool("claude", {"tool_name": "Bash", "tool_input": {"command": cmd}}, self.root)

        self.assertTrue(route('curl "https://cegep-rimouski.omnivox.ca/Login"').context)
        self.assertTrue(route("curl --url https://cegep-rimouski.omnivox.ca/Login").context)
        self.assertTrue(route("zen start --domain cegep-rimouski.omnivox.ca").context)
        self.assertTrue(route("zen open https://cegep-rimouski.omnivox.ca/Login").context)
        self.assertTrue(route("vw list --url cegep-rimouski.omnivox.ca").context)
        self.assertTrue(route("vw list --url=https://cegep-rimouski.omnivox.ca/Login").context)
        for inert in (
            'curl -A "https://cegep-rimouski.omnivox.ca/" https://example.com',
            'curl -H "Referer: https://cegep-rimouski.omnivox.ca/" https://example.com',
            'echo "https://cegep-rimouski.omnivox.ca/"',
            'git commit -m "https://cegep-rimouski.omnivox.ca/"',
            'rg "omnivox.ca" .',
            "cat <<'EOF'\ncurl https://cegep-rimouski.omnivox.ca/Login\nEOF",
            'echo "message; rbw status; done"',
        ):
            with self.subTest(inert=inert):
                self.assertEqual(route(inert).context, "")

    def test_browser_tool_registry_direct_and_wrapped(self):
        payloads = [
            {"tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "cegep-rimouski.omnivox.ca"}},
            {"tool_name": "mcp__t3_code__preview_navigate", "tool_input": {"target": {"url": "https://cegep-rimouski.omnivox.ca/Login"}}},
            {"tool_name": "mcp__t3-code__tool_call", "tool_input": {"name": "preview_open", "arguments": {"url": "https://cegep-rimouski.omnivox.ca"}}},
            {"tool_name": "mcp__t3_code__tool_call", "tool_input": {"tool_name": "t3-code__preview_navigate", "tool_input": json.dumps({"target": {"url": "cegep-rimouski.omnivox.ca"}})}},
        ]
        for payload in payloads:
            with self.subTest(payload=payload):
                routed = app_router.route_tool("claude", payload, self.root)
                self.assertIn("- `omnivox/cegep-rimouski` (site match): College portal", routed.context)
                self.assertNotIn("hidden-student@example.invalid", routed.context)

    def test_tool_trigger_fires_for_any_site_but_not_this_machine(self):
        _seed_browser_app(self.root)
        opened = [
            ("mcp__t3-code__preview_open", {"url": "https://shop.example/orders"}),
            ("mcp__t3-code__preview_open", {"url": "shop.example"}),
            ("mcp__t3_code__preview_navigate", {"target": {"url": "https://shop.example"}}),
            ("mcp__t3-code__tool_call", {"name": "preview_open", "arguments": {"url": "https://shop.example"}}),
            ("mcp__t3-code__tool_call", {"name": "t3-code__preview_navigate", "arguments": '{"url": "https://shop.example"}'}),
        ]
        for tool, arguments in opened:
            with self.subTest(tool=tool, arguments=arguments):
                routed = app_router.route_tool("claude", {"tool_name": tool, "tool_input": arguments}, self.root)
                self.assertIn("Use the other browser.\n", routed.context)
                self.assertIn("- `panel` (browser panel): Browser panel", routed.context)
        local = [
            {}, {"url": ""}, {"url": "about:blank"}, {"target": {"kind": "environment-port", "port": 5173}},
            *({"url": url} for url in (
                "http://localhost:3000", "localhost:5173/login", "http://app.localhost", "http://127.0.0.1:8080",
                "http://127.8.8.8", "http://[::1]:3000", "http://0.0.0.0:8000",
            )),
        ]
        for arguments in local:
            with self.subTest(arguments=arguments):
                routed = app_router.route_tool(
                    "claude", {"tool_name": "mcp__t3-code__preview_open", "tool_input": arguments}, self.root)
                self.assertEqual(routed, app_router.ToolRoute("", False))
        other = {"tool_name": "mcp__t3-code__tool_call", "tool_input": {"name": "preview_snapshot", "arguments": {"url": "https://shop.example"}}}
        self.assertEqual(app_router.route_tool("claude", other, self.root).context, "")

    def test_tool_trigger_refuses_a_tool_no_hook_sees(self):
        _seed_browser_app(self.root, tools='["preview_act"]')
        with self.assertRaisesRegex(app_router.ManifestError, "preview_act"):
            app_router.validate_all(self.root / "apps")

    def test_a_tool_trigger_needs_the_text_that_explains_the_refusal(self):
        for stop, tools in (("", '["preview_open"]'), ("Use the other browser.", "[]")):
            with self.subTest(stop=stop, tools=tools):
                _seed_browser_app(self.root, stop=stop, tools=tools)
                with self.assertRaisesRegex(app_router.ManifestError, "need each other"):
                    app_router.validate_all(self.root / "apps")

    def test_requirements_render_in_declared_order(self):
        _write(self.root / "apps/shop/APP.md",
               '+++\nid = "shop"\ndescription = "Shop"\nrequires = ["zz-browser", "vaultwarden"]\n+++\nShop body.\n')
        _write(self.root / "apps/zz-browser/APP.md",
               '+++\nid = "zz-browser"\ndescription = "Browser"\nrequires = ["vaultwarden"]\n+++\nBrowser body.\n')
        manifests = app_router.validate_all(self.root / "apps")
        self.assertEqual(app_router._expand_requires(manifests, [("shop", None)]),
                         [("shop", None), ("zz-browser", None), ("vaultwarden", None)])


class SessionStateAndDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="app-router-state-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.root = _seed_root(self.home)

    def test_session_dedupe_agent_isolation_reset_and_antigravity_mapping(self):
        p1 = {"session_id": "s1", "prompt": "check homework", "cwd": str(self.home)}
        hint = app_router.route_prompt("claude", p1, self.root)
        self.assertIn("- `omnivox` (keyword match): College portal", hint)
        self.assertEqual(app_router.route_prompt("claude", p1, self.root), "")
        # A name match after a keyword match is shown again, with the account it names, omitting vault_user.
        p2 = {"session_id": "s1", "prompt": "open rimouski", "cwd": str(self.home)}
        full = app_router.route_prompt("claude", p2, self.root)
        self.assertIn("- `omnivox/cegep-rimouski` (name match): College portal", full)
        self.assertNotIn("Shared portal body.", full)
        self.assertNotIn("hidden-student@example.invalid", full)
        self.assertEqual(app_router.route_prompt("claude", p2, self.root), "")
        # Subagent with distinct agent_id still gets its own copy.
        sub = app_router.route_prompt("claude", {**p2, "agent_id": "child-1"}, self.root)
        self.assertIn("`omnivox/cegep-rimouski`", sub)
        # Compaction/clear resets session dedupe.
        app_router.reset_session("claude", {"session_id": "s1"}, self.root)
        after_compact = app_router.route_prompt("claude", p2, self.root)
        self.assertIn("`omnivox/cegep-rimouski`", after_compact)
        # Antigravity last_user_input + repeated prompt honoring changed cwd + suppressed duplicate telemetry.
        repo = (self.home / "course-repo").resolve()
        repo.mkdir()
        _write(
            self.root / "apps/omnivox/accounts/cegep-rimouski.toml",
            f'id = "cegep-rimouski"\nlabel = "Rimouski"\nurl = "https://cegep-rimouski.omnivox.ca"\n[triggers]\nexact = ["rimouski"]\nrepos = ["{repo}"]\n',
        )
        log_path = self.root / "hooks/state" / app_router.LOG_FILE
        log_path.unlink(missing_ok=True)
        secret_sentinel = "SECRET-PROMPT-TOKEN-999"
        app_router.route_prompt("antigravity", {"session_id": "ag1", "last_user_input": f"submit {secret_sentinel}", "cwd": str(self.home), "invocationNum": 1}, self.root)
        app_router.route_prompt("antigravity", {"session_id": "ag1", "last_user_input": f"submit {secret_sentinel}", "cwd": str(self.home), "invocationNum": 2}, self.root)
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 1)
        changed_cwd = app_router.route_prompt("antigravity", {"session_id": "ag1", "last_user_input": f"submit {secret_sentinel}", "cwd": str(repo), "invocationNum": 3}, self.root)
        self.assertIn("- `omnivox/cegep-rimouski` (this repository)", changed_cwd)
        log_text = log_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_sentinel, log_text)
        self.assertNotIn(str(repo), log_text)

    def test_private_dir_tightening_symlink_rejection_lock_timeout_and_rotation(self):
        state = self.root / "hooks/state"
        sessions = state / app_router.SESSIONS_DIR
        sessions.mkdir(parents=True)
        os.chmod(state, 0o755)
        os.chmod(sessions, 0o755)
        old_file = sessions / "expired.json"
        old_file.write_text("{}", encoding="utf-8")
        os.chmod(old_file, 0o600)
        stale_time = time.time() - app_router.SESSION_RETENTION_SECONDS - 100
        os.utime(old_file, (stale_time, stale_time))

        _seed_browser_app(self.root)
        opened = {"tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "https://shop.example"}}
        payload = {"session_id": "s-perm", **opened}
        first = app_router.route_tool("claude", payload, self.root)
        self.assertTrue(first.should_deny)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(sessions.stat().st_mode), 0o700)
        self.assertFalse(old_file.exists())
        self.assertTrue((state / app_router.SESSIONS_LOCK).is_file())
        # Sequential second call passes with no deny.
        second = app_router.route_tool("claude", payload, self.root)
        self.assertFalse(second.should_deny)
        self.assertEqual(second.context, "")

        # Lock timeout fails open without denying.
        with app_router.open_private_dir(self.root, "hooks", "state", create=False, tighten_from=2) as sfd:
            with app_router.locked_file(sfd, app_router.SESSIONS_LOCK):
                with mock.patch.object(app_router, "LOCK_TIMEOUT_SECONDS", 0.05):
                    timed_out = app_router.route_tool("claude", {**payload, "session_id": "s-busy"}, self.root)
        self.assertFalse(timed_out.should_deny)
        self.assertIn("- `panel` (browser panel)", timed_out.context)

        # Missing session_id fails open without denying.
        no_sid = app_router.route_tool("claude", opened, self.root)
        self.assertFalse(no_sid.should_deny)

        # Unsafe-mode session file causes fail-open (no deny).
        key = app_router._session_hash("claude", {"session_id": "s-wide"})
        assert key is not None
        wide = sessions / f"{key}.json"
        wide.write_text("{}", encoding="utf-8")
        os.chmod(wide, 0o644)
        wide_route = app_router.route_tool("claude", {**payload, "session_id": "s-wide"}, self.root)
        self.assertFalse(wide_route.should_deny)

        # Log rotation at threshold, refusing symlink backup.
        log_file = state / app_router.LOG_FILE
        log_file.write_bytes(b"x" * app_router.LOG_ROTATE_BYTES)
        os.chmod(log_file, 0o600)
        app_router.route_prompt("claude", {"session_id": "s-rot", "prompt": "hi", "cwd": str(self.home)}, self.root)
        backup = state / app_router.LOG_BACKUP
        self.assertTrue(backup.is_file())
        self.assertLess(log_file.stat().st_size, app_router.LOG_ROTATE_BYTES)

        backup.unlink()
        outside = self.home / "outside.log"
        backup.symlink_to(outside)
        log_file.write_bytes(b"x" * app_router.LOG_ROTATE_BYTES)
        os.chmod(log_file, 0o600)
        app_router.route_prompt("claude", {"session_id": "s-rot2", "prompt": "hi", "cwd": str(self.home)}, self.root)
        self.assertFalse(outside.exists())

        # Symlinked router-sessions parent fails open without denying.
        shutil.rmtree(sessions)
        real_elsewhere = self.home / "elsewhere"
        real_elsewhere.mkdir(mode=0o700)
        sessions.symlink_to(real_elsewhere)
        sym_route = app_router.route_tool("claude", {**payload, "session_id": "s-sym"}, self.root)
        self.assertFalse(sym_route.should_deny)

    def test_parallel_distinct_tool_updates_preserve_both_hints(self):
        p_vw = {"session_id": "s-par", "tool_name": "Bash", "tool_input": {"command": "rbw unlocked"}}
        _write(
            self.root / "apps/alpha/APP.md",
            '+++\nid = "alpha"\ndescription = "Alpha"\n[triggers]\nbinaries = ["alpha-cli"]\n+++\nAlpha body\n',
        )
        p_al = {"session_id": "s-par", "tool_name": "Bash", "tool_input": {"command": "alpha-cli run"}}
        barrier = threading.Barrier(2)

        def worker(payload: dict) -> app_router.ToolRoute:
            barrier.wait()
            return app_router.route_tool("claude", payload, self.root)

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1, f2 = pool.submit(worker, p_vw), pool.submit(worker, p_al)
            r1, r2 = f1.result(), f2.result()
        self.assertIn("- `vaultwarden` (its command)", r1.context)
        self.assertIn("- `alpha` (its command)", r2.context)
        key = app_router._session_hash("claude", p_vw)
        saved = json.loads((self.root / "hooks/state" / app_router.SESSIONS_DIR / f"{key}.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["strong"], ["alpha", "vaultwarden"])

    def test_native_dispatch_codex_rtk_antigravity_merge_and_grok_compat(self):
        rtk_reply = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                            "updatedInput": {"command": "rtk rbw unlocked"}}}
        with mock.patch.object(native, "ROOT", self.root), \
             mock.patch.object(native, "budget", None), \
             mock.patch.object(native.behavior, "rewrite_shell", side_effect=lambda _: copy.deepcopy(rtk_reply)), \
             mock.patch.object(native, "_mid_session_budget", return_value="[Budget]"):
            # A hint on a shell command never refuses it, and keeps RTK's updatedInput and the budget context.
            call = {"hook_event_name": "PreToolUse", "session_id": "cx1", "tool_name": "Bash", "tool_input": {"command": "rbw unlocked"}}
            hinted = native.dispatch("codex", call)["hookSpecificOutput"]
            self.assertEqual(hinted["updatedInput"]["command"], "rtk rbw unlocked")
            self.assertIn("- `vaultwarden` (its command)", hinted["additionalContext"])
            self.assertIn("[Budget]", hinted["additionalContext"])
            again = native.dispatch("codex", call)["hookSpecificOutput"]
            self.assertEqual(again["additionalContext"], "[Budget]")
            # Fail-open (missing session_id) preserves RTK updatedInput + non-blocking additionalContext + budget.
            fail_open = native.dispatch("codex", {"hook_event_name": "PreToolUse",
                                                  "tool_name": "Bash", "tool_input": {"command": "rbw unlocked"}})
            self.assertEqual(fail_open["hookSpecificOutput"]["updatedInput"]["command"], "rtk rbw unlocked")
            self.assertIn("- `vaultwarden` (its command)", fail_open["hookSpecificOutput"]["additionalContext"])
            self.assertIn("[Budget]", fail_open["hookSpecificOutput"]["additionalContext"])
            # Router exception preserves RTK updatedInput and budget context.
            with mock.patch.object(app_router, "route_tool", side_effect=RuntimeError("boom")):
                err_open = native.dispatch("codex", {"hook_event_name": "PreToolUse", "session_id": "cx2",
                                                     "tool_name": "Bash", "tool_input": {"command": "rbw unlocked"}})
            self.assertEqual(err_open["hookSpecificOutput"]["updatedInput"]["command"], "rtk rbw unlocked")
            self.assertIn("[Budget]", err_open["hookSpecificOutput"]["additionalContext"])
            # Grok compatibility payload on Claude UserPromptSubmit returns empty.
            grok_compat = native.dispatch("claude", {"hook_event_name": "UserPromptSubmit", "hookEventName": "user_prompt_submit",
                                                     "prompt": "open rimouski"})
            self.assertEqual(grok_compat, {})
            # Grok direct PreToolUse blocks direct rbw get.
            grok_deny = native.dispatch("grok", {"hook_event_name": "PreToolUse", "tool_name": "run_terminal_command",
                                                 "tool_input": {"command": "rbw get x"}, "toolInputTruncated": False})
            self.assertEqual(grok_deny["hookSpecificOutput"]["permissionDecision"], "deny")
            # Antigravity PreInvocation merges budget and router into injectSteps.
            ag = native.dispatch("antigravity", {"hookEventName": "PreInvocation", "conversationId": "ag-m",
                                                 "cwd": str(self.home), "lastUserInput": "open rimouski"})
            self.assertEqual(len(ag["injectSteps"]), 2)
            self.assertEqual(ag["injectSteps"][0]["systemMessage"]["systemMessage"], "[Budget]")
            self.assertIn("`omnivox/cegep-rimouski` (name match)", ag["injectSteps"][1]["systemMessage"]["systemMessage"])
            # Antigravity PreToolUse fail-open without conversationId prints zero bytes.
            ag_fail = native.dispatch("antigravity", {"hookEventName": "PreToolUse", "cwd": str(self.home),
                                                      "toolCall": {"id": "t1", "name": "run_command",
                                                                   "args": {"CommandLine": "rbw unlocked"}}})
            self.assertEqual(ag_fail, {})

        # Real CLI stdout for Antigravity PreToolUse fail-open is literally zero bytes.
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(HOOKS / "native.py"), "antigravity"],
            input=json.dumps({"hookEventName": "PreToolUse", "cwd": str(self.home),
                              "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "echo ok"}}}),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, "")

    def test_first_browser_call_is_stopped_with_the_reason_once_per_session(self):
        _seed_browser_app(self.root)
        arguments = {"url": "https://shop.example/orders"}
        shared = {"hook_event_name": "PreToolUse", "session_id": "b1",
                  "tool_name": "mcp__t3-code__preview_open", "tool_input": arguments}
        antigravity = {"hookEventName": "PreToolUse", "conversationId": "b1", "cwd": str(self.home),
                       "toolCall": {"id": "t1", "name": "mcp_t3-code_preview_open", "args": arguments}}
        with mock.patch.object(native, "ROOT", self.root), \
             mock.patch.object(native, "budget", None), \
             mock.patch.object(native, "_mid_session_budget", return_value=None):
            for provider, payload in (("claude", shared), ("codex", shared), ("antigravity", antigravity)):
                with self.subTest(provider=provider):
                    first = native.dispatch(provider, payload)
                    reply = first.get("hookSpecificOutput") or first
                    self.assertEqual(reply.get("permissionDecision") or reply.get("decision"), "deny")
                    reason = reply.get("permissionDecisionReason") or reply.get("reason")
                    self.assertTrue(reason.startswith("[App router]\nUse the other browser.\nThese playbooks may be useful."))
                    self.assertNotIn("Panel body.", reason)
                    self.assertEqual(native.dispatch(provider, payload), {})

    def test_naming_the_panel_in_a_prompt_does_not_use_up_its_stop(self):
        _seed_browser_app(self.root)
        text = (self.root / "apps/panel/APP.md").read_text(encoding="utf-8")
        _write(self.root / "apps/panel/APP.md", text.replace("[triggers]\n", '[triggers]\nexact = ["browser panel"]\n'))
        prompt = {"session_id": "s-named", "prompt": "check my bill in the browser panel", "cwd": str(self.home)}
        self.assertIn("- `panel` (name match)", app_router.route_prompt("claude", prompt, self.root))
        opened = {"session_id": "s-named", "tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "https://shop.example"}}
        self.assertTrue(app_router.route_tool("claude", opened, self.root).should_deny)
        self.assertEqual(app_router.route_tool("claude", opened, self.root), app_router.ToolRoute("", False))

    def test_zen_requiring_site_still_stops_t3_panel_after_an_earlier_public_page_stop(self):
        _seed_browser_app(self.root)
        _write(self.root / "apps/zen-browser/APP.md",
               '+++\nid = "zen-browser"\ndescription = "Private Zen"\n+++\nZen body.\n')
        _write(self.root / "apps/shop/APP.md",
               '+++\nid = "shop"\ndescription = "Shop"\nrequires = ["zen-browser"]\n'
               '[triggers]\ndomains = ["shop.example"]\n+++\nShop body.\n')
        pub = {"session_id": "s-zen", "tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "https://docs.example"}}
        shop = {"session_id": "s-zen", "tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "https://shop.example/orders"}}
        # Public page spends the generic panel stop and succeeds on retry.
        self.assertTrue(app_router.route_tool("claude", pub, self.root).should_deny)
        self.assertEqual(app_router.route_tool("claude", pub, self.root), app_router.ToolRoute("", False))
        # Switching to an authenticated zen-browser app stops again with the browser-choice reason.
        shop_first = app_router.route_tool("claude", shop, self.root)
        self.assertTrue(shop_first.should_deny)
        self.assertIn("Use the other browser.", shop_first.context)
        self.assertIn("- `shop` (site match): Shop", shop_first.context)
        # Explicit retry after user confirmation still works.
        self.assertEqual(app_router.route_tool("claude", shop, self.root), app_router.ToolRoute("", False))
        # Loopback pages never get browser-panel stops even if an app lists localhost.
        _write(self.root / "apps/localapp/APP.md",
               '+++\nid = "localapp"\ndescription = "Local"\nrequires = ["zen-browser"]\n'
               '[triggers]\ndomains = ["localhost"]\n+++\nLocal body.\n')
        local = {"session_id": "s-zen", "tool_name": "mcp__t3-code__preview_open", "tool_input": {"url": "http://localhost:8080/"}}
        self.assertFalse(app_router.route_tool("claude", local, self.root).should_deny)

    def test_antigravity_gets_a_tool_hint_at_its_next_step_and_never_at_stop(self):
        shell = {"hookEventName": "PreToolUse", "conversationId": "ag-h", "cwd": str(self.home),
                 "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "rbw unlocked"}}}
        step = {"hookEventName": "PreInvocation", "conversationId": "ag-h", "cwd": str(self.home), "lastUserInput": "go"}
        with mock.patch.object(native, "ROOT", self.root), \
             mock.patch.object(native, "budget", None), \
             mock.patch.object(native, "_run_design_hook", return_value={}), \
             mock.patch.object(native, "_mid_session_budget", return_value=None):
            self.assertEqual(native.dispatch("antigravity", shell), {})
            (delivered,) = native.dispatch("antigravity", step)["injectSteps"]
            self.assertIn("- `vaultwarden` (its command)", delivered["systemMessage"]["systemMessage"])
            self.assertEqual(native.dispatch("antigravity", step), {})
            # Design feedback that fills the queue pushes out older feedback, never the hint.
            native.dispatch("antigravity", {**shell, "conversationId": "ag-full"})
            for number in range(native.ANTIGRAVITY_DESIGN_MAX_ITEMS + 2):
                native._enqueue_antigravity_design("ag-full", f"finding {number}")
            queued = native._drain_antigravity_design("ag-full")
            self.assertEqual(len(queued), native.ANTIGRAVITY_DESIGN_MAX_ITEMS)
            self.assertEqual(queued[0]["kind"], "hint")
            native.dispatch("antigravity", {**shell, "conversationId": "ag-stop"})
            stop = {"hookEventName": "Stop", "conversationId": "ag-stop", "cwd": str(self.home), "terminationReason": "NO_TOOL_CALL"}
            self.assertEqual(native.dispatch("antigravity", stop), {})

    def test_unquoted_heredoc_literal_quotes_do_not_hide_rbw_substitution(self):
        # Single quotes and apostrophes are literal inside unquoted heredoc bodies.
        for command in (
            "cat <<EOF\n'$(rbw get item)'\nEOF\n",
            "cat <<EOF\ndon't run $(rbw get item)\nEOF\n",
            "cat <<EOF\n'`rbw get item`'\nEOF\n",
            "cat <<EOF\n\\\\$(rbw get item)\nEOF\n",
            'echo "$(echo ok\n)" <<EOF\n\'$(rbw get item)\'\nEOF\n',
            'cat <<EOF "$(echo ok\n)"\n\'$(rbw get item)\'\nEOF\n',
            "cat <<EOF $(echo ok\n)\n'$(rbw get item)'\nEOF\n",
            "cat <<EOF `echo ok\n`\n'$(rbw get item)'\nEOF\n",
            'cat <<EOF "line1\nline2"\n\'$(rbw get item)\'\nEOF\n',
            'cat <<\'OUTER\' "$(cat <<INNER\n\'$(rbw get item)\'\nINNER\n)"\nsafe\nOUTER\n',
            "echo $(cat <<EOF $(echo ok\n)\n'$(rbw get item)'\nEOF\n)\n",
        ):
            with self.subTest(command=command):
                self.assertIsNotNone(app_router.guard_secret_command({"tool_name": "Bash", "tool_input": {"command": command}}))
        for safe in (
            "cat <<'EOF'\n'$(rbw get item)'\nEOF\n",
            'cat <<"EOF"\n\'$(rbw get item)\'\nEOF\n',
            "cat <<EOF\n\\$(rbw get item)\nEOF\n",
            "cat <<EOF\n'$(cat <<'INNER'\nrbw get item\nINNER\n)'\nEOF\n",
            'cat <<\'EOF\' "$(echo ok\n)"\n$(rbw get item)\nEOF\n',
            "cat <<'EOF' $(echo ok\n)\n$(rbw get item)\nEOF\n",
            "cat <<'EOF' `echo ok\n`\n$(rbw get item)\nEOF\n",
            'cat <<\'EOF\' "line1\nline2"\n$(rbw get item)\nEOF\n',
            'echo "$(echo ok\n)" <<\'EOF\'\n$(rbw get item)\nEOF\n',
            'cat <<\'OUTER\' "$(cat <<\'INNER\'\n$(rbw get item)\nINNER\n)"\n$(rbw get item)\nOUTER\n',
            'echo "rbw $((1 << 2))"',
            "declare -A a; a[')']=3; echo \"rbw $((a[')'] << 2))\"",
            "declare -A a; a['))']=3; echo \"rbw $((a['))'] << 2))\"",
            "cat foo\\ #tag <<'EOF'\nrbw get item\nEOF\n",
            "cat foo\\\n#tag <<'EOF'\nrbw get item\nEOF\n",
            "echo ok # <<EOF\necho rbw\n",
            "echo ok \\\n# <<EOF\necho rbw\n",
            "(( 1 ))# <<EOF\ncat <<'Q'\nrbw get item\nQ\n",
        ):
            with self.subTest(safe=safe):
                self.assertIsNone(app_router.guard_secret_command({"tool_name": "Bash", "tool_input": {"command": safe}}))
        # Arithmetic shift inside $((...)) keeps vcs_guard parsing intact, while embedded substitutions stay denied.
        self.assertIsNotNone(app_router.vcs_guard.parse_script('git log -1 --grep="$((1 << 2))"', self.home))
        self.assertIsNotNone(app_router.vcs_guard._extract_heredocs('(( x = 1 << 2 )) && echo "rbw ok"'))
        self.assertIsNotNone(app_router.vcs_guard._extract_heredocs("(( 1 ))# <<EOF\necho rbw\n"))
        self.assertFalse(app_router._has_expandable_rbw_substitution("(( 1 ))# <<EOF\necho rbw\n"))
        self.assertIsNone(app_router.vcs_guard._extract_heredocs("echo $(( 1 ))# <<EOF\necho rbw\n"))
        self.assertFalse(app_router._has_expandable_rbw_substitution('(( x = 1 << 2 )) && echo "rbw ok"'))
        self.assertFalse(app_router._has_expandable_rbw_substitution("echo ok # $(rbw get item)\n"))
        self.assertFalse(app_router._has_expandable_rbw_substitution("echo ok \\\n# $(rbw get item)\n"))
        # Nested ambiguous `$((...` subshell substitutions stay linear via scanner memoization.
        nested = "echo ok"
        for _ in range(20):
            nested = f"$(({nested}) && (echo ok))"
        calls = 0
        orig_scan = app_router.vcs_guard._scan_shell_inner

        def counted_scan(*args, **kwargs):
            nonlocal calls
            if kwargs.get("stop_on_rparen"):
                calls += 1
            return orig_scan(*args, **kwargs)

        with mock.patch.object(app_router.vcs_guard, "_scan_shell_inner", side_effect=counted_scan):
            self.assertIsNotNone(app_router.vcs_guard._extract_heredocs(f"echo {nested}"))
        self.assertLessEqual(calls, 40)
        # Nested arithmetic reading a shell variable named `rbw` stays allowed; command substitution stays denied.
        self.assertIsNone(app_router.guard_secret_command({
            "tool_name": "Bash",
            "tool_input": {"command": 'rbw=3; echo "$((1 + $((1 + $((1 + rbw))))))"'},
        }))
        self.assertIsNotNone(app_router.guard_secret_command({
            "tool_name": "Bash",
            "tool_input": {"command": 'echo "$((1 + $((1 + $((1 + $(rbw get item))))))))"'},
        }))
        # Deeply nested ordinary command substitutions stay parseable past the former 64-level cutoff.
        deep_sub = "ok"
        for _ in range(80):
            deep_sub = f"$(echo {deep_sub})"
        self.assertIsNotNone(app_router.vcs_guard._extract_heredocs(f"echo {deep_sub}"))
        self.assertIsNotNone(app_router.vcs_guard.parse_script(f'git log -1 --grep="{deep_sub}"', self.home))
        for denied_expr in (
            'echo "$((1 + $(rbw get item)))"',
            'echo $((rbw get item) && (echo ok))',
            "echo foo\\ #$(rbw get item)\n",
            "echo foo\\\n#$(rbw get item)\n",
        ):
            with self.subTest(denied_expr=denied_expr):
                self.assertIsNotNone(app_router.guard_secret_command({"tool_name": "Bash", "tool_input": {"command": denied_expr}}))

    def test_fifo_private_entries_fail_without_blocking(self):
        state = self.root / "hooks/state"
        sessions = state / app_router.SESSIONS_DIR
        sessions.mkdir(parents=True)
        os.chmod(state, 0o700)
        os.chmod(sessions, 0o700)
        key = app_router._session_hash("claude", {"session_id": "s-fifo"})
        assert key is not None
        os.mkfifo(sessions / f"{key}.json", 0o600)
        route = app_router.route_tool("claude", {"session_id": "s-fifo", "tool_name": "Bash", "tool_input": {"command": "rbw unlocked"}}, self.root)
        self.assertFalse(route.should_deny)

        (state / app_router.LOG_FILE).unlink(missing_ok=True)
        os.mkfifo(state / app_router.LOG_FILE, 0o600)
        app_router._append_log(self.root, {"schema_version": 1})

        os.mkfifo(state / "fifo.lock", 0o600)
        with app_router.open_private_dir(self.root, "hooks", "state", create=False, tighten_from=2) as sfd:
            with self.assertRaises(OSError):
                with app_router.locked_file(sfd, "fifo.lock"):
                    pass

    def test_symlinked_app_and_accounts_dirs_rejected_while_file_symlinks_load(self):
        outside = self.home / "outside"
        _write(outside / "APP.md", '+++\nid = "linked"\ndescription = "Linked"\n+++\nBody\n')
        (self.root / "apps/linked").symlink_to(outside)
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(self.root / "apps")
        self.assertNotIn("linked", app_router.load_manifests(self.root / "apps"))
        (self.root / "apps/linked").unlink()

        (self.root / "apps/vaultwarden/accounts").symlink_to(self.root / "apps/omnivox/accounts")
        with self.assertRaises(app_router.ManifestError):
            app_router.validate_all(self.root / "apps")
        self.assertNotIn("vaultwarden", app_router.load_manifests(self.root / "apps"))
        (self.root / "apps/vaultwarden/accounts").unlink()

        # Arcus-style per-file manifest and account symlinks remain valid.
        _write(outside / "acct.toml", 'id = "main"\nlabel = "Main"\nurl = "https://main.example.invalid"\n')
        real_app = self.root / "apps/filelinked"
        (real_app / "accounts").mkdir(parents=True)
        _write(outside / "fl.md", '+++\nid = "filelinked"\ndescription = "File linked"\n+++\nBody\n')
        (real_app / "APP.md").symlink_to(outside / "fl.md")
        (real_app / "accounts/main.toml").symlink_to(outside / "acct.toml")
        loaded = app_router.validate_all(self.root / "apps")
        self.assertIn("main", loaded["filelinked"].accounts)

    def test_malformed_bracketed_url_raises_manifest_error_without_breaking_routing(self):
        with self.assertRaises(app_router.ManifestError):
            app_router.normalize_url_host("https://[::1")
        for bad_url in (
            "https://alice:SUPERSECRET@example.invalid:99999",
            "https://alice:SUPERSECRET@[::1",
            "http://alice:SUPERSECRET@example.invalid",
        ):
            with self.assertRaises(app_router.ManifestError) as ctx:
                app_router.normalize_url_host(bad_url, require_https=True)
            self.assertNotIn("SUPERSECRET", str(ctx.exception))
            self.assertNotIn("alice", str(ctx.exception))
        _write(self.root / "apps/broken/APP.md", '+++\nid = "broken"\ndescription = "Broken"\n+++\nBody\n')
        _write(self.root / "apps/broken/accounts/bad.toml", 'id = "bad"\nlabel = "Bad"\nurl = "https://[::1"\n')
        loaded = app_router.load_manifests(self.root / "apps")
        self.assertNotIn("broken", loaded)
        self.assertIn("omnivox", loaded)
        injected = app_router.route_prompt(
            "claude",
            {"session_id": "s-bad-url", "prompt": "check https://[::1 and omnivox", "cwd": str(self.home)},
            self.root,
        )
        self.assertIn("`omnivox/cegep-rimouski`", injected)

    def test_live_routing_excludes_apps_with_missing_or_cyclic_requires(self):
        shutil.rmtree(self.root / "apps/vaultwarden")
        _write(self.root / "apps/cyc-a/APP.md", '+++\nid = "cyc-a"\ndescription = "A"\nrequires = ["cyc-b"]\n[triggers]\nexact = ["cyca"]\n+++\nA\n')
        _write(self.root / "apps/cyc-b/APP.md", '+++\nid = "cyc-b"\ndescription = "B"\nrequires = ["cyc-a"]\n[triggers]\nexact = ["cycb"]\n+++\nB\n')
        _write(self.root / "apps/solo/APP.md", '+++\nid = "solo"\ndescription = "Solo"\n[triggers]\nexact = ["soloapp"]\n+++\nSolo\n')
        loaded = app_router.load_manifests(self.root / "apps")
        self.assertEqual(list(loaded), ["solo"])
        self.assertEqual(app_router.route_prompt("claude", {"session_id": "s-dep", "prompt": "open omnivox", "cwd": str(self.home)}, self.root), "")
        self.assertEqual(app_router.route_prompt("claude", {"session_id": "s-dep", "prompt": "open cyca", "cwd": str(self.home)}, self.root), "")
        self.assertIn("`solo`", app_router.route_prompt("claude", {"session_id": "s-dep", "prompt": "open soloapp", "cwd": str(self.home)}, self.root))


if __name__ == "__main__":
    unittest.main()
