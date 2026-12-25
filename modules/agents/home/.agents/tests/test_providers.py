"""Antigravity and Grok: MCP translation, native config ownership, skill links, roles, launch."""

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import tomllib
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

# abspath, not resolve(): run from ~/.agents/tests, not from the dotfiles repository the links point into.
AGENTS = Path(os.path.abspath(__file__)).parents[1]


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sync = load("agent_common_sync_providers", AGENTS / "sync.py")
try:
    import tomlkit  # noqa: F401  python-tomlkit, installed by the agents module
except ImportError:
    tomlkit = None
needs_tomlkit = unittest.skipIf(tomlkit is None, "python-tomlkit is not installed")

GROK_CONFIG = """# Grok writes this file itself
disabled_mcp_servers = ["elsewhere"]

[marketplace]
official_marketplace_auto_installed = true

[[marketplace.sources]]
name = "xAI Official"
git = "https://example.test/plugins.git"

[ui]
yolo = false

[mcp_servers.unmanaged]
command = "keep"
enabled = true

[compat.claude]
rules = true
"""


class TranslationTests(unittest.TestCase):
    def test_antigravity_inherits_forwarded_environment_and_keeps_constants(self):
        registry = {"mcpServers": {
            "stdio": {"command": "tool", "args": ["mcp"], "env": {"TOKEN": "${TOKEN}", "PORT": "9000"}},
            "only_forwarded": {"command": "tool", "env": {"TOKEN": "${TOKEN}"}},
            "http": {"type": "http", "url": "https://example.test/mcp", "headers": {"X-Mode": "local"}},
        }}
        servers = sync.native_servers(registry, "antigravity")
        self.assertEqual(servers["stdio"], {"command": "tool", "args": ["mcp"], "env": {"PORT": "9000"}})
        self.assertEqual(servers["only_forwarded"], {"command": "tool"})
        self.assertEqual(servers["http"], {"url": "https://example.test/mcp", "headers": {"X-Mode": "local"}})

    def test_antigravity_rejects_references_it_would_pass_through_literally(self):
        for server in ({"type": "http", "url": "https://example.test", "headers": {"Authorization": "${AUTH}"}},
                       {"command": "x", "env": {"TOKEN": "${OTHER}"}},
                       {"command": "x", "env": {"TOKEN": "Bearer ${TOKEN}"}},
                       {"command": "x", "args": ["${DIR}"]}):
            with self.subTest(server=server), self.assertRaises(sync.SyncError):
                sync.native_servers({"mcpServers": {"sample": server}}, "antigravity")

    def test_grok_keeps_references_because_it_expands_them(self):
        registry = {"mcpServers": {
            "stdio": {"command": "tool", "args": ["${DIR}"], "env": {"TOKEN": "${TOKEN}"}},
            "http": {"type": "http", "url": "https://example.test/mcp", "headers": {"Authorization": "Bearer ${AUTH}"}},
        }}
        servers = sync.native_servers(registry, "grok")
        self.assertEqual(servers["stdio"], {"command": "tool", "args": ["${DIR}"], "env": {"TOKEN": "${TOKEN}"}})
        self.assertEqual(servers["http"], {"url": "https://example.test/mcp",
                                           "headers": {"Authorization": "Bearer ${AUTH}"}})
        for name in ("dotted.name", "9starts-with-digit", "trailing_", "double__underscore"):
            with self.subTest(name=name), self.assertRaisesRegex(sync.SyncError, "Grok skips the tools"):
                sync.native_servers({"mcpServers": {name: {"command": "x"}}}, "grok")
        self.assertEqual(set(sync.native_servers({"mcpServers": {"_ok": {"command": "x"}, "ok-1_a": {"command": "x"}}},
                                                 "grok")), {"_ok", "ok-1_a"})

    def test_the_public_example_registry_translates_for_every_provider(self):
        example_path = AGENTS / "mcp.example.json"
        example = json.loads(example_path.read_text())
        for provider in sync.PROVIDERS:
            with self.subTest(provider=provider):
                self.assertEqual(set(sync.native_servers(example, provider)), set(example["mcpServers"]))
        # Also validate top-level registry keys (including claudePluginOverrides and grokPluginOverrides) via prepare().
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for folder in (".agents", ".claude", ".codex", ".gemini", ".grok"):
                (home / folder).mkdir()
            changes, _, _ = sync.prepare(home, example_path)
            self.assertTrue(changes)

    def test_provider_env_reaches_only_the_named_provider(self):
        registry = {"mcpServers": {"tool": {"command": "x", "providerEnv": {"grok": {"MODE": "g"},
                                                                          "antigravity": {"MODE": "a"}}}}}
        self.assertEqual(sync.native_servers(registry, "grok")["tool"]["env"], {"MODE": "g"})
        self.assertEqual(sync.native_servers(registry, "antigravity")["tool"]["env"], {"MODE": "a"})
        self.assertNotIn("env", sync.native_servers(registry, "codex")["tool"])


class ProviderHomeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        for folder in (".agents", ".claude", ".codex"):
            (self.home / folder).mkdir()
        self.registry = self.home / ".agents/mcp.json"
        self.registry.write_text(json.dumps({"mcpServers": {
            "sample": {"command": "sample", "args": ["--flag"], "env": {"MODE": "x"}},
            "remote": {"type": "http", "url": "https://example.test/mcp"},
        }}))

    def enable(self, *providers):
        for provider in providers:
            (self.home / sync.PROVIDER_HOMES[provider]).mkdir(exist_ok=True)

    def test_absent_providers_are_left_alone(self):
        sync.apply(self.home, self.registry)
        self.assertFalse((self.home / ".gemini").exists())
        self.assertFalse((self.home / ".grok").exists())

    def test_antigravity_mcp_entries_are_owned_beside_unmanaged_ones(self):
        self.enable("antigravity")
        path = self.home / sync.ANTIGRAVITY_MCP
        path.parent.mkdir(parents=True)
        path.write_text("")  # Antigravity creates the file empty
        sync.apply(self.home, self.registry)
        servers = json.loads(path.read_text())["mcpServers"]
        self.assertEqual(servers["sample"], {"command": "sample", "args": ["--flag"], "env": {"MODE": "x"}})
        self.assertEqual(servers["remote"], {"url": "https://example.test/mcp"})
        config = json.loads(path.read_text())
        config["mcpServers"]["mine"] = {"command": "kept"}
        path.write_text(json.dumps(config))
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])
        config["mcpServers"]["sample"]["disabled"] = True
        path.write_text(json.dumps(config))
        with self.assertRaisesRegex(sync.SyncError, "Drift in managed Antigravity MCP entry sample"):
            sync.prepare(self.home, self.registry)

    @needs_tomlkit
    def test_grok_config_keeps_everything_else_and_turns_off_claude_compatibility(self):
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        path.write_text(GROK_CONFIG)
        sync.apply(self.home, self.registry)
        text = path.read_text()
        self.assertTrue(text.startswith("# Grok writes this file itself\n"))
        config = tomllib.loads(text)
        before = tomllib.loads(GROK_CONFIG)
        for key in ("disabled_mcp_servers", "marketplace", "ui"):
            self.assertEqual(config[key], before[key])
        self.assertEqual(config["mcp_servers"], {
            "unmanaged": {"command": "keep", "enabled": True},
            "sample": {"command": "sample", "args": ["--flag"], "env": {"MODE": "x"}},
            "remote": {"url": "https://example.test/mcp"},
        })
        self.assertEqual(config["compat"]["claude"], {"rules": True, "mcps": False})
        self.assertEqual(config["skills"]["ignore"], ["~/.claude/skills"])
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])
        # A registry removal deletes only the owned table.
        self.registry.write_text(json.dumps({"mcpServers": {"remote": {"type": "http", "url": "https://example.test/mcp"}}}))
        sync.apply(self.home, self.registry)
        self.assertEqual(set(tomllib.loads(path.read_text())["mcp_servers"]), {"unmanaged", "remote"})

    @needs_tomlkit
    def test_grok_native_edits_to_owned_settings_are_drift(self):
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        sync.apply(self.home, self.registry)
        edited = path.read_text().replace('[mcp_servers.sample]\n', '[mcp_servers.sample]\nenabled = false\n')
        path.write_text(edited)
        with self.assertRaisesRegex(sync.SyncError, "Drift in managed Grok MCP entry sample"):
            sync.prepare(self.home, self.registry)
        path.write_text(edited.replace("enabled = false\n", "").replace("mcps = false", "mcps = true"))
        with self.assertRaisesRegex(sync.SyncError, "Drift in managed Grok Claude compatibility entry mcps"):
            sync.prepare(self.home, self.registry)
        path.write_text(edited.replace("enabled = false\n", "").replace('"~/.claude/skills"', ""))
        with self.assertRaisesRegex(sync.SyncError, "Drift in managed Grok skills.ignore entry"):
            sync.prepare(self.home, self.registry)

    @needs_tomlkit
    def test_grok_compatibility_the_user_turned_on_is_not_overridden(self):
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        path.write_text("[compat.claude]\nmcps = true\n")
        with self.assertRaisesRegex(sync.SyncError, "Unmanaged Grok Claude compatibility entry collides with mcps"):
            sync.apply(self.home, self.registry)
        self.assertEqual(path.read_text(), "[compat.claude]\nmcps = true\n")

    @needs_tomlkit
    def test_grok_compat_claude_agents_is_unowned(self):
        # compat.claude.agents gates CLAUDE*.md instruction files, not ~/.claude/agents, so sync.py
        # must leave it unowned (never written, never colliding, and never treated as drift).
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        state_path = self.home / ".agents/state/sync-state.json"
        sync.apply(self.home, self.registry)
        self.assertEqual(tomllib.loads(path.read_text())["compat"]["claude"], {"mcps": False})
        self.assertEqual(set(json.loads(state_path.read_text())["grokClaudeCompat"]), {"mcps"})

        # A user-managed agents = true cell is preserved without collision or overwrite.
        path.write_text("[compat.claude]\nagents = true\n")
        state_path.unlink()
        sync.apply(self.home, self.registry)
        self.assertEqual(tomllib.loads(path.read_text())["compat"]["claude"], {"agents": True, "mcps": False})
        self.assertEqual(set(json.loads(state_path.read_text())["grokClaudeCompat"]), {"mcps"})

        # Flipping the user-managed cell later causes neither changes nor drift.
        path.write_text(path.read_text().replace("agents = true", "agents = false"))
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])

    @needs_tomlkit
    def test_grok_keeps_its_other_ignored_skills_and_inline_tables(self):
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        original = ('mcp_servers = { mine = { command = "kept" } }\ncompat = { cursor = { skills = false } }\n\n'
                    '[skills]\nignore = ["~/wip"]\n')
        path.write_text(original)
        sync.apply(self.home, self.registry)
        config = tomllib.loads(path.read_text())
        self.assertEqual(set(config["mcp_servers"]), {"mine", "sample", "remote"})
        self.assertEqual(config["compat"], {"cursor": {"skills": False}, "claude": {"mcps": False}})
        self.assertEqual(config["skills"]["ignore"], ["~/wip", "~/.claude/skills"])
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])

    @needs_tomlkit
    def test_grok_owned_tables_under_dotted_keys_leave_later_root_keys_in_place(self):
        # A [header] inserted where a dotted key stands would take in the root keys after it.
        for original in ('compat.cursor.skills = false\nmcp_servers.mine.command = "kept"\ntitle = "t"\n',
                         'mcp_servers.mine.command = "kept"\ncompat.cursor.skills = false\ntitle = "t"\n\n'
                         '[ui]\nyolo = false\n',
                         'skills.paths = ["~/mine"]\ncompat.cursor.skills = false\ntitle = "t"\n'):
            with self.subTest(original=original):
                self.setUp()  # a fresh home each time
                self.enable("grok")
                path = self.home / sync.GROK_CONFIG
                path.write_text(original)
                sync.apply(self.home, self.registry)
                config = tomllib.loads(path.read_text())
                before = tomllib.loads(original)
                self.assertEqual(config["title"], "t")
                self.assertEqual(config.get("ui"), before.get("ui"))
                self.assertEqual(config["compat"], {**before["compat"], "claude": {"mcps": False}})
                self.assertEqual(config["skills"], {**before.get("skills", {}), "ignore": ["~/.claude/skills"]})
                self.assertEqual(config["mcp_servers"], {
                    **before.get("mcp_servers", {}),
                    "sample": {"command": "sample", "args": ["--flag"], "env": {"MODE": "x"}},
                    "remote": {"url": "https://example.test/mcp"},
                })
                self.assertEqual(sync.prepare(self.home, self.registry)[0], [])
                # A changed registry entry is rewritten in the same place, still without moving keys.
                self.registry.write_text(json.dumps({"mcpServers": {"sample": {"command": "changed"}}}))
                sync.apply(self.home, self.registry)
                config = tomllib.loads(path.read_text())
                self.assertEqual(config["title"], "t")
                self.assertEqual(config["mcp_servers"], {**before.get("mcp_servers", {}),
                                                         "sample": {"command": "changed"}})
                self.registry.write_text(json.dumps({"mcpServers": {}}))
                sync.apply(self.home, self.registry)
                config = tomllib.loads(path.read_text())
                self.assertEqual(config["title"], "t")
                self.assertEqual(config.get("mcp_servers", {}), before.get("mcp_servers", {}))

    @needs_tomlkit
    def test_grok_unmanaged_compatibility_tables_keep_their_form(self):
        # Only owned cells are written; rewriting the others would turn a dotted or inline table
        # into a [header] table, which moves later keys or reformats the user's settings.
        for original in ('compat.claude.extra.depth = 1\ntitle = "t"\n',
                         '[compat]\nclaude.extra.depth = 1\nother = 2\n',
                         '[compat.claude]\nextra = { depth = 1 }\n'):
            with self.subTest(original=original):
                self.setUp()
                self.enable("grok")
                path = self.home / sync.GROK_CONFIG
                path.write_text(original)
                sync.apply(self.home, self.registry)
                text = path.read_text()
                self.assertNotIn("[compat.claude.extra]", text)
                config = tomllib.loads(text)
                self.assertEqual(config["compat"]["claude"], {"extra": {"depth": 1}, "mcps": False})
                self.assertEqual({k: v for k, v in config.items() if k not in ("compat", "mcp_servers", "skills")},
                                 {k: v for k, v in tomllib.loads(original).items() if k != "compat"})

    @needs_tomlkit
    def test_grok_plugin_overrides_adopt_detect_drift_preserve_order_and_clean_up(self):
        self.enable("grok")
        path = self.home / sync.GROK_CONFIG
        path.write_text(
            GROK_CONFIG
            + '\n[plugins]\npaths = ["~/custom-plugins"]\nenabled = ["context7", "keep-on"]\ndisabled = ["other-off"]\n',
            encoding="utf-8",
        )
        # Unused grokPluginOverrides leaves [plugins] untouched and omits grokPlugins from sync-state.json.
        sync.apply(self.home, self.registry)
        state = json.loads((self.home / ".agents/state/sync-state.json").read_text())
        self.assertNotIn("grokPlugins", state)
        self.assertEqual(tomllib.loads(path.read_text())["plugins"]["enabled"], ["context7", "keep-on"])

        # Adding {"context7": False} adopts the pre-existing enabled flag, moves context7 to disabled,
        # and leaves unmanaged plugins and paths intact.
        base_reg = json.loads(self.registry.read_text())
        self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": False}}))
        sync.apply(self.home, self.registry)
        cfg = tomllib.loads(path.read_text())
        self.assertEqual(cfg["plugins"], {
            "paths": ["~/custom-plugins"],
            "enabled": ["keep-on"],
            "disabled": ["other-off", "context7"],
        })
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])

        # Unrelated MCP change preserves the existing order in plugins.disabled (no remove+re-append churn).
        path.write_text(path.read_text().replace('["other-off", "context7"]', '["context7", "other-off"]'))
        self.registry.write_text(json.dumps({
            "mcpServers": {"sample": {"command": "sample", "args": ["--v2"], "env": {"MODE": "x"}}},
            "grokPluginOverrides": {"context7": False},
        }))
        sync.apply(self.home, self.registry)
        self.assertEqual(tomllib.loads(path.read_text())["plugins"]["disabled"], ["context7", "other-off"])

        # Native drift: re-enabling, removing from disabled, or listing in both are all refused.
        good_text = path.read_text()
        for mutated in (
            good_text.replace('enabled = ["keep-on"]', 'enabled = ["keep-on", "context7"]')
                     .replace('disabled = ["context7", "other-off"]', 'disabled = ["other-off"]'),
            good_text.replace('disabled = ["context7", "other-off"]', 'disabled = ["other-off"]'),
            good_text.replace('enabled = ["keep-on"]', 'enabled = ["keep-on", "context7"]'),
        ):
            path.write_text(mutated)
            with self.assertRaisesRegex(sync.SyncError, "Drift in managed Grok plugin entry context7"):
                sync.prepare(self.home, self.registry)
        path.write_text(good_text)

        # Flipping override False -> True moves context7 back to enabled.
        self.registry.write_text(json.dumps({
            "mcpServers": {"sample": {"command": "sample", "args": ["--v2"], "env": {"MODE": "x"}}},
            "grokPluginOverrides": {"context7": True},
        }))
        sync.apply(self.home, self.registry)
        self.assertEqual(tomllib.loads(path.read_text())["plugins"], {
            "paths": ["~/custom-plugins"],
            "enabled": ["keep-on", "context7"],
            "disabled": ["other-off"],
        })

        # Removing the override drops context7 from enabled and omits empty grokPlugins from sync-state.json.
        self.registry.write_text(json.dumps({
            "mcpServers": {"sample": {"command": "sample", "args": ["--v2"], "env": {"MODE": "x"}}},
        }))
        sync.apply(self.home, self.registry)
        self.assertEqual(tomllib.loads(path.read_text())["plugins"], {
            "paths": ["~/custom-plugins"],
            "enabled": ["keep-on"],
            "disabled": ["other-off"],
        })
        self.assertNotIn("grokPlugins", json.loads((self.home / ".agents/state/sync-state.json").read_text()))

    @needs_tomlkit
    def test_grok_plugin_overrides_refuse_conflicts_duplicates_and_bad_schema_with_provider_isolation(self):
        self.enable("grok", "antigravity")
        path = self.home / sync.GROK_CONFIG
        base_reg = json.loads(self.registry.read_text())

        # Pre-existing "both" conflict or duplicate entry is refused even on first sync (never adopted).
        for broken in (
            '[plugins]\nenabled = ["context7"]\ndisabled = ["context7"]\n',
            '[plugins]\ndisabled = ["context7", "context7"]\n',
        ):
            with self.subTest(broken=broken):
                path.write_text(broken)
                self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": False}}))
                with self.assertRaisesRegex(sync.SyncError, "collides with context7"):
                    sync.apply(self.home, self.registry)
                self.assertEqual(path.read_text(), broken)

        # Malformed native [plugins] shapes in Grok config.toml are refused cleanly.
        for bad_toml in ('plugins = "not-a-table"\n', '[plugins]\nenabled = [123]\n', '[plugins]\ndisabled = "bad"\n'):
            with self.subTest(bad_toml=bad_toml):
                path.write_text(bad_toml)
                self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": False}}))
                with self.assertRaisesRegex(sync.SyncError, "Grok plugins"):
                    sync.apply(self.home, self.registry)

        # Invalid grokPluginOverrides stays isolated to Grok in problems-mode and raises in strict mode.
        path.write_text("")
        for bad in ({"context7": "false"}, {"": False}, {" context7 ": False}, ["context7"]):
            with self.subTest(bad=bad):
                self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": bad}))
                with self.assertRaisesRegex(sync.SyncError, "grokPluginOverrides"):
                    sync.apply(self.home, self.registry)
                problems = {}
                sync.apply(self.home, self.registry, problems)
                self.assertEqual(set(problems), {"grok"})
                self.assertIn("sample", json.loads((self.home / sync.ANTIGRAVITY_MCP).read_text())["mcpServers"])

        # Strict mode catches bad grokPluginOverrides even when ~/.grok is absent.
        shutil.rmtree(self.home / ".grok")
        self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": "no"}}))
        with self.assertRaisesRegex(sync.SyncError, "grokPluginOverrides"):
            sync.prepare(self.home, self.registry)

    @needs_tomlkit
    def test_grok_plugin_overrides_preserve_dotted_split_and_inline_tables_and_rollback(self):
        base_reg = json.loads(self.registry.read_text())
        for original in (
            'plugins.paths = ["~/mine"]\ntitle = "t"\n',
            'plugins.paths = ["~/mine"]\ntitle = "t"\nplugins.enabled = ["context7"]\n',
            'plugins.enabled = ["context7"]\ntitle = "t"\n',
            'plugins = { paths = ["~/mine"], enabled = ["context7"] }\ntitle = "t"\n',
        ):
            with self.subTest(original=original):
                self.setUp()
                self.enable("grok")
                path = self.home / sync.GROK_CONFIG
                path.write_text(original)
                self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": False}}))
                sync.apply(self.home, self.registry)
                cfg = tomllib.loads(path.read_text())
                self.assertEqual(cfg["title"], "t")
                self.assertEqual(cfg["plugins"]["disabled"], ["context7"])
                self.assertNotIn("enabled", cfg["plugins"])
                # Removing override restores clean state (and deletes empty [plugins] when nothing remains).
                self.registry.write_text(json.dumps(base_reg))
                sync.apply(self.home, self.registry)
                cfg_after = tomllib.loads(path.read_text())
                self.assertEqual(cfg_after["title"], "t")
                if "paths" in original:
                    self.assertEqual(cfg_after["plugins"], {"paths": ["~/mine"]})
                else:
                    self.assertNotIn("plugins", cfg_after)

        # Write-failure rollback restores Grok config.toml and keeps sync-state.json canonical.
        self.setUp()
        self.enable("grok", "antigravity")
        grok_path = self.home / sync.GROK_CONFIG
        state_path = self.home / ".agents/state/sync-state.json"
        self.registry.write_text(json.dumps({**base_reg, "grokPluginOverrides": {"context7": False}}))
        sync.apply(self.home, self.registry)
        before_grok = grok_path.read_bytes()
        before_state = json.loads(state_path.read_text())
        self.assertIn("grokPlugins", before_state)

        self.registry.write_text(json.dumps(base_reg))
        problems = {}
        with mock.patch.object(
            sync, "atomic_write", side_effect=self._fail_write_for(grok_path, "grok write failed", state_path, [])
        ):
            sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"grok"})
        self.assertEqual(grok_path.read_bytes(), before_grok)
        self.assertEqual(json.loads(state_path.read_text())["grokPlugins"], before_state["grokPlugins"])

    @needs_tomlkit
    def test_one_providers_refusal_leaves_the_others_to_sync(self):
        self.enable("grok", "antigravity")
        grok = self.home / sync.GROK_CONFIG
        grok.write_text("[compat.claude]\nmcps = true\n")
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"grok"})
        self.assertEqual(grok.read_text(), "[compat.claude]\nmcps = true\n")
        self.assertIn("sample", json.loads((self.home / ".claude.json").read_text())["mcpServers"])
        self.assertIn("sample", json.loads((self.home / sync.ANTIGRAVITY_MCP).read_text())["mcpServers"])
        state = json.loads((self.home / ".agents/state/sync-state.json").read_text())
        self.assertNotIn("grok", state)
        with self.assertRaisesRegex(sync.SyncError, "collides with mcps"):
            sync.apply(self.home, self.registry)  # strict mode, as `sync.py sync` and `launch.py sync` use

    def test_backups_stay_private_whatever_the_umask(self):
        self.enable("antigravity")
        path = self.home / sync.ANTIGRAVITY_MCP
        path.parent.mkdir(parents=True)
        (self.home / ".agents/state").mkdir()  # exists on a real machine; 0177 could not create it
        for umask in (0o022, 0o177):  # 0177 also drops the owner's x from a new folder
            with self.subTest(umask=oct(umask)):
                path.write_text('{"mcpServers": {"other": {"command": "%s"}}}' % umask)
                path.chmod(0o600)
                previous = os.umask(umask)
                try:
                    sync.apply(self.home, self.registry)
                finally:
                    os.umask(previous)
                backups = self.home / ".agents/backups"
                self.assertEqual(backups.stat().st_mode & 0o777, 0o700)
                for item in backups.rglob("*"):
                    self.assertEqual(item.stat().st_mode & 0o777, 0o700 if item.is_dir() else 0o600, item)
                (self.home / ".agents/state/sync-state.json").unlink()

    def test_unreadable_provider_files_stay_inside_that_provider(self):
        self.enable("grok")
        (self.home / sync.GROK_CONFIG).mkdir()  # a folder where the file belongs
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"grok"})
        self.assertIn("sample", json.loads((self.home / ".claude.json").read_text())["mcpServers"])

    def test_a_file_where_a_skills_folder_belongs_is_that_providers_collision(self):
        self.enable("antigravity")
        source = self.home / ".agents/skills/alpha"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n")
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude/skills").write_text("not a folder")
        with self.assertRaisesRegex(sync.SyncError, "not a folder"):
            sync.apply(self.home, self.registry)
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"claude"})
        self.assertTrue((self.home / sync.ANTIGRAVITY_MCP).exists())

    def test_a_failed_link_write_undoes_only_that_provider(self):
        self.enable("antigravity")
        source = self.home / ".agents/skills/alpha"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n")
        skills = self.home / ".claude/skills"
        skills.mkdir(parents=True)
        skills.chmod(0o500)  # read-only: planning passes, creating the link fails
        self.addCleanup(skills.chmod, 0o700)
        with self.assertRaises(OSError):
            sync.apply(self.home, self.registry)
        self.assertFalse((self.home / sync.ANTIGRAVITY_MCP).exists())  # strict: Antigravity's new file is undone too
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"claude"})
        self.assertTrue((self.home / sync.ANTIGRAVITY_MCP).exists())
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertNotIn("claude", json.loads((self.home / ".agents/state/sync-state.json").read_text()))

    def _fail_write_for(self, target: Path, message: str, state_path: Path, state_writes: list[bytes]):
        real_write = sync.atomic_write

        def fake_write(path, content):
            if path == state_path:
                state_writes.append(content)
            if path == target:
                raise OSError(message)
            real_write(path, content)

        return fake_write

    def test_failed_write_with_empty_state_section_stays_canonical_and_stable(self):
        self.enable("antigravity")
        state_path = self.home / ".agents/state/sync-state.json"
        sync.apply(self.home, self.registry)
        state = json.loads(state_path.read_text())
        state_path.write_bytes(sync.json_bytes({
            "version": 1,
            "claude": {},
            "codex": state["codex"],
            "claudePlugins": {},
            "claudeSkillOverrides": {},
            "antigravity": state["antigravity"],
        }))
        (self.home / ".claude.json").write_text('{"mcpServers": {}}\n')
        self.registry.write_text(json.dumps({"mcpServers": {
            "sample": {"command": "sample", "args": ["--v2"], "env": {"MODE": "x"}},
            "remote": {"type": "http", "url": "https://example.test/mcp"},
        }}))

        problems = {}
        with mock.patch.object(
            sync, "atomic_write", side_effect=self._fail_write_for(self.home / ".claude.json", "claude write refused", state_path, [])
        ):
            sync.apply(self.home, self.registry, problems)

        self.assertEqual(set(problems), {"claude"})
        self.assertIsInstance(problems["claude"], OSError)
        self.assertIn("claude write refused", str(problems["claude"]))
        self.assertEqual(json.loads((self.home / ".claude.json").read_text()), {"mcpServers": {}})
        self.assertEqual(
            json.loads((self.home / sync.ANTIGRAVITY_MCP).read_text())["mcpServers"]["sample"]["args"],
            ["--v2"],
        )
        self.assertEqual(
            tomllib.loads((self.home / ".codex/config.toml").read_text())["mcp_servers"]["sample"]["args"],
            ["--v2"],
        )
        after_fail_bytes = state_path.read_bytes()
        after_fail_state = json.loads(after_fail_bytes)
        self.assertEqual(list(after_fail_state), ["version", "claude", "codex", "claudePlugins", "antigravity", "antigravitySkills"])
        self.assertEqual(after_fail_state["claude"], {})
        self.assertNotEqual(after_fail_state["antigravity"], state["antigravity"])

        # Next unchanged sync with the same failure leaves sync-state.json bytes alone (no rewrite).
        problems_repeat = {}
        state_writes: list[bytes] = []
        with mock.patch.object(
            sync, "atomic_write", side_effect=self._fail_write_for(self.home / ".claude.json", "claude write refused", state_path, state_writes)
        ):
            sync.apply(self.home, self.registry, problems_repeat)
        self.assertEqual(set(problems_repeat), {"claude"})
        self.assertEqual(state_writes, [])
        self.assertEqual(state_path.read_bytes(), after_fail_bytes)
        self.assertEqual(sync.prepare(self.home, self.registry, {"claude": problems["claude"]})[0], [])

        # Subsequent successful write updates Claude in canonical order and stays stable.
        sync.apply(self.home, self.registry)
        self.assertEqual(
            json.loads((self.home / ".claude.json").read_text())["mcpServers"]["sample"]["args"],
            ["--v2"],
        )
        self.assertEqual(
            list(json.loads(state_path.read_text())),
            ["version", "claude", "codex", "claudePlugins", "antigravity", "antigravitySkills"],
        )
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])

    def test_failed_write_clearing_optional_section_preserves_canonical_order(self):
        self.enable("antigravity")
        state_path = self.home / ".agents/state/sync-state.json"
        skill = self.home / ".agents/skills/skill-creator"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: skill-creator\ndescription: d\n---\n")
        sync.apply(self.home, self.registry)
        before_removal_bytes = state_path.read_bytes()
        self.assertEqual(
            list(json.loads(before_removal_bytes)),
            ["version", "claude", "codex", "claudePlugins", "claudeSkillOverrides", "codexDisabledSkills", "antigravity", "antigravitySkills"],
        )
        (skill / "SKILL.md").unlink()

        # When only Claude is attempted (Codex skipped), exact bytes and section order survive rollback.
        only_claude_problems = {"codex": sync.SyncError("skip codex")}
        only_claude_writes: list[bytes] = []
        with mock.patch.object(
            sync,
            "atomic_write",
            side_effect=self._fail_write_for(self.home / ".claude/settings.json", "settings write refused", state_path, only_claude_writes),
        ):
            sync.apply(self.home, self.registry, only_claude_problems)
        self.assertIn("claude", only_claude_problems)
        self.assertEqual(only_claude_writes, [])
        self.assertEqual(state_path.read_bytes(), before_removal_bytes)

        # When Codex and Antigravity succeed while Claude fails, canonical order holds and the next
        # unchanged sync leaves sync-state.json bytes alone.
        self.registry.write_text(json.dumps({"mcpServers": {
            "sample": {"command": "sample", "args": ["--v2"], "env": {"MODE": "x"}},
            "remote": {"type": "http", "url": "https://example.test/mcp"},
        }}))
        mixed_problems = {}
        with mock.patch.object(
            sync,
            "atomic_write",
            side_effect=self._fail_write_for(self.home / ".claude/settings.json", "settings write refused", state_path, []),
        ):
            sync.apply(self.home, self.registry, mixed_problems)
        self.assertEqual(set(mixed_problems), {"claude"})
        self.assertIn("settings write refused", str(mixed_problems["claude"]))
        self.assertEqual(
            json.loads((self.home / sync.ANTIGRAVITY_MCP).read_text())["mcpServers"]["sample"]["args"],
            ["--v2"],
        )
        self.assertEqual(
            tomllib.loads((self.home / ".codex/config.toml").read_text())["mcp_servers"]["sample"]["args"],
            ["--v2"],
        )
        self.assertEqual(
            json.loads((self.home / ".claude.json").read_text())["mcpServers"]["sample"]["args"],
            ["--flag"],
        )
        self.assertEqual(
            json.loads((self.home / ".claude/settings.json").read_text())["skillOverrides"],
            {sync.CLAUDE_SKILL_CREATOR_KEY: "off"},
        )
        mixed_bytes = state_path.read_bytes()
        self.assertEqual(
            list(json.loads(mixed_bytes)),
            ["version", "claude", "codex", "claudePlugins", "claudeSkillOverrides", "antigravity", "antigravitySkills"],
        )
        self.assertEqual(sync.prepare(self.home, self.registry, {"claude": mixed_problems["claude"]})[0], [])
        mixed_state_writes: list[bytes] = []
        mixed_repeat = {}
        with mock.patch.object(
            sync,
            "atomic_write",
            side_effect=self._fail_write_for(self.home / ".claude/settings.json", "settings write refused", state_path, mixed_state_writes),
        ):
            sync.apply(self.home, self.registry, mixed_repeat)
        self.assertEqual(set(mixed_repeat), {"claude"})
        self.assertEqual(mixed_state_writes, [])
        self.assertEqual(state_path.read_bytes(), mixed_bytes)

        # Subsequent successful write completes cleanly and stays stable.
        sync.apply(self.home, self.registry)
        self.assertEqual(
            list(json.loads(state_path.read_text())),
            ["version", "claude", "codex", "claudePlugins", "antigravity", "antigravitySkills"],
        )
        self.assertEqual(sync.prepare(self.home, self.registry)[0], [])

    def test_undoing_a_file_written_through_a_dangling_link_keeps_the_link(self):
        self.enable("antigravity")
        source = self.home / ".agents/skills/alpha"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n")
        config = self.home / ".gemini/config"
        config.mkdir(parents=True)
        target = self.home / "managed/mcp_config.json"
        target.parent.mkdir()
        (config / "mcp_config.json").symlink_to(target)  # dangling until something writes it
        (config / "skills").mkdir()
        (config / "skills/alpha").symlink_to(source)  # retired: removing it fails in a read-only folder
        (config / "skills").chmod(0o500)
        self.addCleanup((config / "skills").chmod, 0o700)
        sync.apply(self.home, self.registry, {})
        self.assertTrue((config / "mcp_config.json").is_symlink())
        self.assertFalse(target.exists())
        self.assertTrue((config / "skills/alpha").is_symlink())

    def test_a_concurrent_state_edit_undoes_the_run(self):
        self.enable("antigravity")
        source = self.home / ".agents/skills/alpha"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n")
        state = self.home / ".agents/state/sync-state.json"
        real = sync.create_skill_link

        def someone_edits_the_state(link):
            state.write_text('{"version": 1, "edited": true}')
            real(link)

        with mock.patch.object(sync, "create_skill_link", side_effect=someone_edits_the_state), \
             self.assertRaisesRegex(sync.SyncError, "Concurrent edit"):
            sync.apply(self.home, self.registry, {})
        self.assertEqual(json.loads(state.read_text()), {"version": 1, "edited": True})
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertFalse((self.home / ".claude/skills/alpha").exists())

    def test_providers_sharing_one_file_through_links_are_refused(self):
        self.enable("antigravity")
        shared = self.home / "shared.json"
        shared.write_text('{"mcpServers": {}}')
        (self.home / ".gemini/config").mkdir(parents=True)
        (self.home / ".claude.json").symlink_to(shared)
        (self.home / sync.ANTIGRAVITY_MCP).symlink_to(shared)
        with self.assertRaisesRegex(sync.SyncError, "same file"):
            sync.apply(self.home, self.registry)
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"claude", "antigravity"})
        self.assertEqual(shared.read_text(), '{"mcpServers": {}}')
        self.assertNotIn("claude", json.loads((self.home / ".agents/state/sync-state.json").read_text()))

    def test_a_symlinked_native_file_stays_a_link(self):
        target = self.home / "managed-claude.json"
        target.write_text('{"keep": true}')
        (self.home / ".claude.json").symlink_to(target)
        sync.apply(self.home, self.registry)
        self.assertTrue((self.home / ".claude.json").is_symlink())
        self.assertIn("sample", json.loads(target.read_text())["mcpServers"])

    def test_a_skill_collision_holds_back_all_of_that_providers_changes(self):
        self.enable("antigravity")
        for name in ("alpha", "beta"):
            source = self.home / ".agents/skills" / name
            source.mkdir(parents=True)
            (source / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
        (self.home / ".claude/skills/alpha").mkdir(parents=True)  # someone else's folder
        problems = {}
        sync.apply(self.home, self.registry, problems)
        self.assertEqual(set(problems), {"claude"})
        self.assertFalse((self.home / ".claude.json").exists())
        self.assertFalse((self.home / ".claude/skills/beta").exists())
        self.assertTrue((self.home / sync.ANTIGRAVITY_MCP).exists())
        self.assertNotIn("claude", json.loads((self.home / ".agents/state/sync-state.json").read_text()))

    def test_grok_without_tomlkit_refuses_instead_of_rewriting(self):
        self.enable("grok")
        with mock.patch.dict(sys.modules, {"tomlkit": None}), self.assertRaisesRegex(sync.SyncError, "python-tomlkit"):
            sync.prepare(self.home, self.registry)

    def test_antigravity_skills_use_manifest_and_cli_links_while_retiring_config_skills(self):
        # Antigravity 1.5.30 denies read_file through ~/.gemini/config/skills and does not scan
        # ~/.agents/skills globally: sync.py retires config/skills links, writes skills.json to
        # load ~/.agents/skills cleanly, and links into ~/.gemini/antigravity-cli/skills for T3.
        self.enable("antigravity")
        source = self.home / ".agents/skills/example"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: example\ndescription: Example\n---\n")
        skills = self.home / ".gemini/config/skills"
        skills.mkdir(parents=True)
        retired = skills / "example"
        retired.symlink_to(source)
        dangling = skills / "renamed"
        dangling.symlink_to(self.home / ".agents/skills/renamed")
        own = skills / "own-skill"
        own.mkdir()
        (self.home / "elsewhere").mkdir()
        foreign = skills / "foreign"
        foreign.symlink_to(self.home / "elsewhere")
        alias = skills / "my-alias"  # a user's own name for a shared skill, not a link sync.py made
        alias.symlink_to(source)
        # Existing user entries in skills.json are preserved alongside the managed shared entry.
        manifest_path = self.home / sync.ANTIGRAVITY_SKILLS_MANIFEST
        manifest_path.write_text(json.dumps({"entries": [{"path": "~/custom-skills"}]}))
        self.assertEqual(
            sync.skill_link_roots(self.home)["antigravity"],
            self.home / ".gemini/antigravity-cli/skills",
        )
        sync.apply(self.home, self.registry)
        self.assertFalse(os.path.lexists(retired))
        self.assertFalse(os.path.lexists(dangling))
        self.assertTrue(own.is_dir())
        self.assertTrue(foreign.is_symlink())
        self.assertTrue(alias.is_symlink())
        self.assertTrue((self.home / ".claude/skills/example").samefile(source))
        self.assertTrue((self.home / ".gemini/antigravity-cli/skills/example").samefile(source))
        self.assertEqual(
            json.loads(manifest_path.read_text()),
            {"entries": [{"path": "~/custom-skills"}, {"path": "~/.agents/skills"}]},
        )
        manifest = json.loads(sorted((self.home / ".agents/backups").glob("*/manifest.json"))[-1].read_text())
        self.assertEqual({entry["path"] for entry in manifest["removedLinks"]}, {str(retired), str(dangling)})
        self.assertEqual(sync.apply(self.home, self.registry), [])


class RoleAdapterTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.out = Path(scratch.name)
        self.roles = AGENTS / "roles"
        self.grok = load("shared_grok_role_renderer", self.roles / "sync_grok.py")
        self.antigravity = load("shared_antigravity_role_renderer", self.roles / "sync_antigravity.py")
        self.catalog = self.grok.load_claude_renderer().load_catalog(self.roles)

    def header(self, content: bytes) -> dict:
        _, header, body = content.decode().split("---", 2)
        return {line.split(": ", 1)[0]: json.loads(line.split(": ", 1)[1]) for line in header.strip().splitlines()}, body

    def test_grok_adapters_name_the_role_and_load_the_shared_brief(self):
        for role in self.catalog:
            with self.subTest(role=role["name"]):
                metadata, body = self.header(self.grok.render_adapter(role, self.roles))
                self.assertEqual(metadata, {"name": role["name"], "description": role["description"]})
                self.assertIn((self.roles / role["brief"]).as_posix(), body)

    def test_grok_and_claude_adapters_share_exact_names_and_filenames(self):
        # Grok searches its own folder first and deduplicates subagents by exact declared name.
        roles = self.copy_roles_fixture("roles-grok-claude-parity")
        claude = load("copied_sync_claude_parity", roles / "sync_claude.py")
        grok = load("copied_sync_grok_parity", roles / "sync_grok.py")
        claude_dir = self.out / "claude-parity"
        grok_dir = self.out / "grok-parity"
        with mock.patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(claude.synchronize(roles, claude_dir, write=True), 0)
            self.assertEqual(grok.synchronize(roles, grok_dir, write=True), 0)
        catalog = claude.load_catalog(roles)
        # Named primary sessions also require the filename to match the declared name.
        roles_by_filename = {f"{role['name']}.md": role for role in catalog}
        grok_entries = list(grok_dir.iterdir())
        claude_entries = list(claude_dir.iterdir())
        self.assertTrue(all(entry.is_file() and entry.suffix == ".md" for entry in grok_entries))
        self.assertTrue(all(entry.is_file() and entry.suffix == ".md" for entry in claude_entries))
        self.assertEqual({entry.name for entry in grok_entries}, set(roles_by_filename))
        self.assertEqual({entry.name for entry in claude_entries}, set(roles_by_filename))
        # Exercise a mixed-case name, such as Explore.
        self.assertTrue(any(role["name"] != role["name"].lower() for role in catalog))
        for filename, role in roles_by_filename.items():
            with self.subTest(role=role["name"]):
                grok_file = grok_dir / filename
                claude_file = claude_dir / filename
                grok_meta, _ = self.header(grok_file.read_bytes())
                claude_meta, _ = self.header(claude_file.read_bytes())
                self.assertEqual(grok_meta["name"], role["name"])
                self.assertEqual(claude_meta["name"], role["name"])
                self.assertEqual(claude.markdown_agent_name(grok_file), role["name"])
                self.assertEqual(claude.markdown_agent_name(claude_file), role["name"])
                self.assertNotIn("tools", grok_meta)
                self.assertIn("tools", claude_meta)

    def test_antigravity_adapters_are_subagents_with_mapped_tools(self):
        reviewer = next(role for role in self.catalog if role["name"] == "reviewer")
        metadata, body = self.header(self.antigravity.render_adapter(reviewer, self.roles))
        self.assertEqual(metadata["tools"], ["read_file", "run_command", "manage_task", "invoke_subagent"])
        self.assertIs(metadata["subagent"], True)
        self.assertIs(metadata["mainAgent"], False)
        self.assertTrue(body.strip().startswith("# reviewer\n"))
        for role in self.catalog:
            with self.subTest(role=role["name"]):
                self.assertIn("read_file", self.antigravity.native_tools(role))  # needed to read the brief
        with self.assertRaisesRegex(ValueError, "No Antigravity tool"):
            self.antigravity.native_tools({"name": "x", "claude": {"tools": "Read, NotebookEdit"}})
        with self.assertRaisesRegex(ValueError, "built-in"):
            self.antigravity.render_adapter({**reviewer, "name": "self"}, self.roles)

    def test_written_adapters_are_current_and_edits_are_not_overwritten(self):
        # A copy, so the adapter state files land in the scratch folder, not the live roles folder.
        roles = self.out / "roles"
        shutil.copytree(self.roles, roles, ignore=shutil.ignore_patterns("archive", "*-state.json", "__pycache__"))
        for renderer in ("sync_grok", "sync_antigravity"):
            with self.subTest(renderer=renderer), mock.patch("sys.stdout", new_callable=StringIO):
                module = load(f"copied_{renderer}", roles / f"{renderer}.py")
                agents = self.out / renderer
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                self.assertEqual(module.synchronize(roles, agents), 0)
                self.assertEqual(len(list(agents.glob("*.md"))), len(self.catalog))
                edited = agents / "reviewer.md"
                edited.write_text(edited.read_text() + "local edit\n")
                with self.assertRaisesRegex(ValueError, "edited adapter"):
                    module.synchronize(roles, agents, write=True)
                edited.unlink()
                edited.symlink_to(self.out / "elsewhere.md")  # dangling
                with self.assertRaisesRegex(ValueError, "through a symlink"):
                    module.synchronize(roles, agents, write=True)
                self.assertFalse((self.out / "elsewhere.md").exists())
                edited.unlink()
                # A run that wrote the adapters but not its state is repaired, not refused later.
                state = roles / module.STATE_FILE
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                state.write_text("{}")
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                self.assertIn(str((agents / "reviewer.md").absolute()), json.loads(state.read_text()))
                state.unlink()
                state.symlink_to(self.out / "state-target.json")
                with self.assertRaisesRegex(ValueError, "through a symlink"):
                    module.synchronize(roles, agents, write=True)
                self.assertFalse((self.out / "state-target.json").exists())
                state.unlink()

    def test_another_agent_declaring_a_role_name_is_refused_not_reported_current(self):
        # The provider resolves agents by declared name, so a hand-written file with a role's name
        # but its own file name would win over (or lose to) the adapter while the check says current.
        roles = self.out / "roles"
        shutil.copytree(self.roles, roles, ignore=shutil.ignore_patterns("archive", "*-state.json", "__pycache__"))
        markdown = ("---\nname: reviewer\ndescription: mine\n---\nHand-written.\n",
                    "---\nname: 'Reviewer'  # my own\n---\n",
                    '---\ndescription: x\nname: "reviewer"\n---\n',
                    "\ufeff---\r\nname: reviewer # mine\r\n...\r\n",
                    '---\n"name" : reviewer\n---\n')
        cases = {"sync_claude": (".md", markdown), "sync_grok": (".md", markdown),
                 "sync_antigravity": (".md", markdown),
                 "sync_codex": (".toml", ('name = "reviewer"\ndescription = "mine"\n',
                                          '\ufeffname = "reviewer"\n'))}
        # Not front matter, or no name in it: the body's text is not the agent's name.
        unrelated = ("---\ndescription: x\n...\nname: reviewer\n", "---\nA leading rule.\nname: reviewer\n")
        for renderer, (suffix, contents) in cases.items():
            module = load(f"copied_{renderer}_shadow", roles / f"{renderer}.py")
            agents = self.out / f"{renderer}-shadow"
            with mock.patch("sys.stdout", new_callable=StringIO):
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                own = agents / f"my-own{suffix}"
                own.write_text(contents[0].replace("reviewer", "my-own").replace("Reviewer", "my-own"))
                self.assertEqual(module.synchronize(roles, agents), 0)  # other names are left alone
                for index, content in enumerate(contents):
                    for place in (agents / f"hand{suffix}", agents / "nested" / f"hand{suffix}"):
                        with self.subTest(renderer=renderer, content=index, place=place.parent.name):
                            place.parent.mkdir(exist_ok=True)
                            place.write_text(content)
                            for write in (False, True):
                                with self.assertRaisesRegex(ValueError, "also declares the reviewer role"):
                                    module.synchronize(roles, agents, write=write)
                            place.unlink()
                stem_only = agents / "nested" / f"Reviewer{suffix}"
                for content in ("No metadata; the file name is the agent name.\n", "---\nname: # later\n---\n",
                                '---\nname: ""\n---\n') if suffix == ".md" else ("", 'name = " "\n'):
                    with self.subTest(renderer=renderer, stem_only=content):
                        stem_only.write_text(content)
                        with self.assertRaisesRegex(ValueError, "also declares the reviewer role"):
                            module.synchronize(roles, agents)
                stem_only.unlink()
                if suffix == ".md":
                    for index, content in enumerate(unrelated):
                        with self.subTest(renderer=renderer, unrelated=index):
                            (agents / "notes.md").write_text(content)
                            self.assertEqual(module.synchronize(roles, agents), 0)
                    (agents / "notes.md").unlink()

    def test_dot_entries_that_shadow_a_role_are_refused_while_editor_artifacts_stay_ignored(self):
        # Every provider loads dot entries (recorded in roles/README.md); normal editor/VCS
        # artifacts do not end in a regular agent file and must stay untouched.
        cases = {
            "sync_claude": (".md", "---\nname: reviewer\ndescription: mine\n---\n",
                            "---\nname: my-notes\ndescription: mine\n---\n"),
            "sync_codex": (".toml", 'name = "reviewer"\ndescription = "mine"\n',
                           'name = "my-notes"\ndescription = "mine"\n'),
            "sync_grok": (".md", "---\nname: reviewer\ndescription: mine\n---\n",
                          "---\nname: my-notes\ndescription: mine\n---\n"),
            "sync_antigravity": (".md", "---\nname: reviewer\ndescription: mine\n---\n",
                                 "---\nname: my-notes\ndescription: mine\n---\n"),
        }
        roles = self.copy_roles_fixture("roles-dot-entries")
        for renderer, (suffix, shadow_content, other_content) in cases.items():
            module = load(f"copied_{renderer}_dot", roles / f"{renderer}.py")
            agents = self.out / f"{renderer}-dot"
            with mock.patch("sys.stdout", new_callable=StringIO):
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                # Documented editor and VCS artifacts plus non-shadowing dot entries stay ignored and intact.
                ignored_files = {
                    agents / f".reviewer{suffix}.swp": shadow_content,
                    agents / f"reviewer{suffix}~": shadow_content,
                    agents / f".reviewer{suffix}~": shadow_content,
                    agents / f"#reviewer{suffix}#": shadow_content,
                    agents / f".reviewer{suffix}.tmp123.tmp": shadow_content,
                    agents / ".DS_Store": shadow_content,
                    agents / ".vscode" / "settings.json": shadow_content,
                    agents / ".git" / "HEAD": "ref: refs/heads/main\n",
                    agents / ".git" / "config": shadow_content,
                    agents / f".notes{suffix}": other_content,
                    agents / f".reviewer{suffix}": "No front matter; stem is .reviewer, not reviewer.\n"
                    if suffix == ".md" else "# No name key; stem is .reviewer, not reviewer.\n",
                    agents / ".drafts" / f"other{suffix}": other_content,
                }
                for path, text in ignored_files.items():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
                # Emacs lockfile: dangling symlink whose name still ends in the agent suffix.
                emacs_lock = agents / f".#reviewer{suffix}"
                emacs_lock.symlink_to("user@host.12345")
                self.assertEqual(module.synchronize(roles, agents), 0)
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                for path, text in ignored_files.items():
                    self.assertEqual(path.read_text(encoding="utf-8"), text)
                self.assertTrue(emacs_lock.is_symlink())

                # Same-name agents in dot files and dot folders are refused (and preserved untouched).
                places = [
                    (agents / f".hidden{suffix}", shadow_content, rf"^\.hidden\{suffix} also declares the reviewer role"),
                    (agents / suffix, shadow_content, rf"^\{suffix} also declares the reviewer role"),
                    (agents / ".drafts" / f"hand{suffix}", shadow_content,
                     rf"^\.drafts/hand\{suffix} also declares the reviewer role"),
                    (agents / ".drafts" / f"Reviewer{suffix}", "" if suffix == ".toml" else "Stem-only.\n",
                     rf"^\.drafts/Reviewer\{suffix} also declares the reviewer role"),
                    (agents / ".hidden" / ".deep" / f"x{suffix}", shadow_content,
                     rf"^\.hidden/\.deep/x\{suffix} also declares the reviewer role"),
                    (agents / ".git" / f"x{suffix}", shadow_content,
                     rf"^\.git/x\{suffix} also declares the reviewer role"),
                ]
                if suffix == ".md":
                    places.extend([
                        (agents / ".hiddenform" / "agent.md", shadow_content,
                         r"^\.hiddenform/agent\.md also declares the reviewer role"),
                        (agents / ".hiddenform" / "AGENT.MD", shadow_content,
                         r"^\.hiddenform/AGENT\.MD also declares the reviewer role"),
                    ])
                for place, text, pattern in places:
                    with self.subTest(renderer=renderer, place=place.relative_to(agents).as_posix()):
                        place.parent.mkdir(parents=True, exist_ok=True)
                        place.write_text(text, encoding="utf-8")
                        try:
                            for write in (False, True):
                                with self.assertRaisesRegex(ValueError, pattern):
                                    module.synchronize(roles, agents, write=write)
                            self.assertEqual(place.read_text(encoding="utf-8"), text)
                        finally:
                            place.unlink()
                self.assertEqual(module.synchronize(roles, agents), 0)

    def test_a_same_name_agent_behind_a_linked_folder_is_refused_where_the_provider_follows_links(self):
        # Whether each provider's loader enters a linked folder is recorded in roles/README.md.
        follows = {"sync_claude": True, "sync_codex": True, "sync_grok": False, "sync_antigravity": True}
        roles = self.out / "roles"
        shutil.copytree(self.roles, roles, ignore=shutil.ignore_patterns("archive", "*-state.json", "__pycache__"))
        for renderer, follows_links in follows.items():
            suffix = ".toml" if renderer == "sync_codex" else ".md"
            content = 'name = "reviewer"\n' if suffix == ".toml" else "---\nname: reviewer\n---\n"
            module = load(f"copied_{renderer}_linked", roles / f"{renderer}.py")
            agents = self.out / f"{renderer}-linked"
            elsewhere = self.out / f"{renderer}-elsewhere"
            (elsewhere / "deeper").mkdir(parents=True)
            with mock.patch("sys.stdout", new_callable=StringIO):
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                # Ancestor, self, mutual, duplicate, broken and unreadable links must end cleanly.
                (agents / "up").symlink_to(agents, target_is_directory=True)
                (elsewhere / "deeper" / "loop").symlink_to(elsewhere, target_is_directory=True)
                (agents / "self").symlink_to("self")
                (agents / f"self{suffix}").symlink_to(f"self{suffix}")
                (agents / "loop-a").symlink_to("loop-b")
                (agents / "loop-b").symlink_to("loop-a")
                (agents / "linked").symlink_to(elsewhere, target_is_directory=True)
                (agents / "twice").symlink_to(elsewhere, target_is_directory=True)
                (agents / "dangling").symlink_to(self.out / "missing", target_is_directory=True)
                regular = self.out / f"{renderer}-regular"
                regular.write_text("not a folder\n")
                (agents / "notdir").symlink_to(regular / "sub")
                (agents / f"notdir{suffix}").symlink_to(regular / "sub")
                locked = agents / "locked"
                locked.mkdir()
                (locked / "sub").mkdir()
                (locked / f"secret{suffix}").write_text(content)
                locked.chmod(0)
                self.addCleanup(locked.chmod, 0o755)
                (agents / "to-locked-dir").symlink_to(locked / "sub", target_is_directory=True)
                (agents / f"to-locked{suffix}").symlink_to(locked / f"secret{suffix}")
                noexec = agents / "noexec"
                noexec.mkdir()
                (noexec / f"hidden-by-mode{suffix}").write_text(content)
                noexec.chmod(0o444)
                self.addCleanup(noexec.chmod, 0o755)
                # Hidden broken, looping, and unreadable entries must end cleanly too.
                (agents / ".up").symlink_to(agents, target_is_directory=True)
                (agents / ".self").symlink_to(".self")
                (agents / f".self{suffix}").symlink_to(f".self{suffix}")
                (agents / ".dangling").symlink_to(self.out / "missing", target_is_directory=True)
                hidden_locked = agents / ".locked"
                hidden_locked.mkdir()
                (hidden_locked / f"secret{suffix}").write_text(content)
                hidden_locked.chmod(0)
                self.addCleanup(hidden_locked.chmod, 0o755)
                self.assertEqual(module.synchronize(roles, agents), 0)
                # Antigravity loads `<folder>/agent.md` from a direct (or linked) subfolder.
                for place in (elsewhere / f"agent{suffix}", elsewhere / "deeper" / f"hand{suffix}"):
                    with self.subTest(renderer=renderer, place=place.relative_to(elsewhere).as_posix()):
                        place.write_text(content)
                        try:
                            for write in (False, True):
                                if follows_links:
                                    with self.assertRaisesRegex(ValueError, r"^linked/.*also declares the reviewer role"):
                                        module.synchronize(roles, agents, write=write)
                                else:
                                    self.assertEqual(module.synchronize(roles, agents, write=write), 0)
                        finally:
                            place.unlink()
                # Linked dot folders follow the same per-provider link rule as visible linked folders.
                hidden = agents / ".linked"
                hidden.symlink_to(elsewhere, target_is_directory=True)
                (agents / "linked").unlink()
                (agents / "twice").unlink()
                for place in (elsewhere / f"agent{suffix}", elsewhere / f"hand{suffix}"):
                    with self.subTest(renderer=renderer, hidden_link=place.name):
                        place.write_text(content)
                        try:
                            for write in (False, True):
                                if follows_links:
                                    with self.assertRaisesRegex(ValueError, r"^\.linked/.*also declares the reviewer role"):
                                        module.synchronize(roles, agents, write=write)
                                else:
                                    self.assertEqual(module.synchronize(roles, agents, write=write), 0)
                        finally:
                            place.unlink()
                hidden.unlink()
                # Top-level linked files (visible and hidden) are loaded by every provider, including Grok.
                (elsewhere / f"hand{suffix}").write_text(content)
                for link_name, pattern in ((f"filelink{suffix}", r"^filelink\..*also declares the reviewer role"),
                                           (f".filelink{suffix}", r"^\.filelink\..*also declares the reviewer role")):
                    with self.subTest(renderer=renderer, filelink=link_name):
                        filelink = agents / link_name
                        filelink.symlink_to(elsewhere / f"hand{suffix}")
                        try:
                            for write in (False, True):
                                with self.assertRaisesRegex(ValueError, pattern):
                                    module.synchronize(roles, agents, write=write)
                        finally:
                            filelink.unlink()

    def copy_roles_fixture(self, name: str) -> Path:
        roles = self.out / name
        shutil.copytree(self.roles, roles, ignore=shutil.ignore_patterns("archive", "*-state.json", "__pycache__"))
        return roles

    def rename_brief(self, roles: Path, role_name: str, new_brief: str) -> None:
        catalog_path = roles / "catalog.json"
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
        role = next(entry for entry in catalog["roles"] if entry["name"] == role_name)
        (roles / role["brief"]).rename(roles / new_brief)
        role["brief"] = new_brief
        catalog_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")

    def test_renaming_a_brief_removes_unmodified_old_adapter_and_refuses_edited_one(self):
        for renderer, suffix in (("sync_claude", ".md"), ("sync_codex", ".toml"),
                                 ("sync_grok", ".md"), ("sync_antigravity", ".md")):
            with self.subTest(renderer=renderer), mock.patch("sys.stdout", new_callable=StringIO):
                roles = self.copy_roles_fixture(f"roles-{renderer}-rename")
                module = load(f"copied_{renderer}_rename", roles / f"{renderer}.py")
                agents = self.out / f"{renderer}-rename"
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                old = agents / f"reviewer{suffix}"
                new = agents / f"code-reviewer{suffix}"
                self.assertTrue(old.is_file())
                self.rename_brief(roles, "reviewer", "code-reviewer.md")
                # Read-only check reports regeneration needed without deleting the old adapter.
                self.assertEqual(module.synchronize(roles, agents), 1)
                self.assertTrue(old.is_file())
                self.assertFalse(new.exists())
                # Writing removes the unmodified old adapter and creates the new one.
                self.assertEqual(module.synchronize(roles, agents, write=True), 0)
                self.assertFalse(old.exists())
                self.assertTrue(new.is_file())
                self.assertEqual(module.synchronize(roles, agents), 0)
                # An edited old adapter is refused and preserved when its brief is renamed again.
                unmodified_bytes = new.read_bytes()
                edited_text = new.read_text(encoding="utf-8") + "\n# local edit\n"
                new.write_text(edited_text, encoding="utf-8")
                self.rename_brief(roles, "reviewer", "final-reviewer.md")
                final = agents / f"final-reviewer{suffix}"
                for write in (False, True):
                    with self.assertRaisesRegex(ValueError, "also declares the reviewer role"):
                        module.synchronize(roles, agents, write=write)
                self.assertEqual(new.read_text(encoding="utf-8"), edited_text)
                self.assertFalse(final.exists())
                # An unmodified adapter that is absent from state (untracked) is also refused and preserved.
                new.write_bytes(unmodified_bytes)
                state_path = roles / module.STATE_FILE
                state_path.unlink()
                for write in (False, True):
                    with self.assertRaisesRegex(ValueError, "also declares the reviewer role"):
                        module.synchronize(roles, agents, write=write)
                self.assertEqual(new.read_bytes(), unmodified_bytes)
                self.assertFalse(final.exists())

    def test_rename_refusals_preserve_unmodified_old_adapter_and_conflicting_files(self):
        roles = self.copy_roles_fixture("roles-rename-conflicts")
        claude = load("copied_sync_claude_conflicts", roles / "sync_claude.py")
        agents = self.out / "claude-conflicts"
        with mock.patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            old = agents / "reviewer.md"
            old_bytes = old.read_bytes()
            state_path = roles / claude.STATE_FILE
            state_bytes = state_path.read_bytes()
            self.rename_brief(roles, "reviewer", "code-reviewer.md")
            new = agents / "code-reviewer.md"
            # 1. Another untracked agent declaring the same role blocks removal and writes.
            shadow = agents / "hand-reviewer.md"
            shadow.write_text("---\nname: reviewer\ndescription: mine\n---\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hand-reviewer.md also declares the reviewer role"):
                claude.synchronize(roles, agents, write=True)
            self.assertEqual(old.read_bytes(), old_bytes)
            self.assertFalse(new.exists())
            self.assertEqual(state_path.read_bytes(), state_bytes)
            shadow.unlink()
            # 2. An unrecognized file already at the new target path blocks removal and writes.
            new.write_text("---\nname: custom\ndescription: mine\n---\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unrecognized or edited adapter"):
                claude.synchronize(roles, agents, write=True)
            self.assertEqual(old.read_bytes(), old_bytes)
            self.assertEqual(new.read_text(encoding="utf-8"), "---\nname: custom\ndescription: mine\n---\n")
            self.assertEqual(state_path.read_bytes(), state_bytes)
            new.unlink()
            # 3. A symlink at the new target path blocks removal and writes without touching its target.
            external = self.out / "external-target.md"
            new.symlink_to(external)
            with self.assertRaisesRegex(ValueError, "through a symlink"):
                claude.synchronize(roles, agents, write=True)
            self.assertEqual(old.read_bytes(), old_bytes)
            self.assertTrue(new.is_symlink())
            self.assertFalse(external.exists())
            new.unlink()
            # 4. A symlinked state file is refused before reading or deleting anything.
            saved_state = self.out / "saved-state.json"
            saved_state.write_bytes(state_bytes)
            state_path.unlink()
            state_path.symlink_to(saved_state)
            with self.assertRaisesRegex(ValueError, "through a symlink"):
                claude.synchronize(roles, agents, write=True)
            self.assertEqual(old.read_bytes(), old_bytes)
            self.assertEqual(saved_state.read_bytes(), state_bytes)
            state_path.unlink()
            state_path.write_bytes(state_bytes)
            # 5. Malformed state fails cleanly without removing anything.
            state_path.write_text("[]\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid role adapter state"):
                claude.synchronize(roles, agents, write=True)
            self.assertEqual(old.read_bytes(), old_bytes)

    def test_stale_cleanup_never_follows_symlinks_or_deletes_external_paths(self):
        roles = self.copy_roles_fixture("roles-rename-symlinks")
        claude = load("copied_sync_claude_symlinks", roles / "sync_claude.py")
        agents = self.out / "claude-symlinks"
        with mock.patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            old = agents / "reviewer.md"
            old_bytes = old.read_bytes()
            state_path = roles / claude.STATE_FILE
            # Replace the tracked adapter with a symlink to an external file carrying the exact same bytes.
            outside = self.out / "outside-reviewer.md"
            outside.write_bytes(old_bytes)
            old.unlink()
            old.symlink_to(outside)
            self.rename_brief(roles, "reviewer", "code-reviewer.md")
            with self.assertRaisesRegex(ValueError, "reviewer.md also declares the reviewer role"):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(old.is_symlink())
            self.assertEqual(outside.read_bytes(), old_bytes)
            # A dangling or non-shadowing symlink at a formerly tracked path is preserved, not unlinked.
            old.unlink()
            dangling_target = self.out / "missing-target.md"
            old.symlink_to(dangling_target)
            # Inject paths outside agents_dir (sibling, traversal, nested) with matching digests into state.
            sibling = self.out / "outside-keep.md"
            sibling.write_text("keep outside\n", encoding="utf-8")
            nested = agents / "nested" / "keep.md"
            nested.parent.mkdir()
            nested.write_text("keep nested\n", encoding="utf-8")
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state[str(sibling.absolute())] = claude.digest(sibling.read_bytes())
            state[f"{agents.absolute()}/../{sibling.name}"] = claude.digest(sibling.read_bytes())
            state[str(nested.absolute())] = claude.digest(nested.read_bytes())
            state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            self.assertTrue(old.is_symlink())
            self.assertFalse(dangling_target.exists())
            self.assertTrue((agents / "code-reviewer.md").is_file())
            self.assertEqual(sibling.read_text(encoding="utf-8"), "keep outside\n")
            self.assertEqual(nested.read_text(encoding="utf-8"), "keep nested\n")

    def test_rename_recovers_from_interrupted_writes_and_handles_removed_roles(self):
        roles = self.copy_roles_fixture("roles-rename-interrupted")
        claude = load("copied_sync_claude_interrupted", roles / "sync_claude.py")
        agents = self.out / "claude-interrupted"
        with mock.patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            old = agents / "reviewer.md"
            new = agents / "code-reviewer.md"
            state_path = roles / claude.STATE_FILE
            self.rename_brief(roles, "reviewer", "code-reviewer.md")
            real_replace = claude.replace_file

            # 1. Crash while writing the new adapter: old adapter stays intact, retry finishes cleanly.
            def fail_new(path: Path, content: bytes) -> None:
                if path == new:
                    raise OSError("disk full")
                real_replace(path, content)

            with mock.patch.object(claude, "replace_file", side_effect=fail_new), self.assertRaises(OSError):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(old.is_file())
            self.assertFalse(new.exists())
            self.assertIn(str(old.absolute()), json.loads(state_path.read_text(encoding="utf-8")))

            # 2. Crash after writing the new adapter, before removing the old one and updating state.
            real_unlink = Path.unlink

            def fail_old_unlink(path: Path, *args, **kwargs) -> None:
                if path == old:
                    raise OSError("interrupted before unlink")
                real_unlink(path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_old_unlink), \
                 self.assertRaises(OSError):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(new.is_file())
            self.assertTrue(old.is_file())
            self.assertIn(str(old.absolute()), json.loads(state_path.read_text(encoding="utf-8")))
            # Check mode sees the leftover stale adapter as needing cleanup (exit 1), without deleting it.
            self.assertEqual(claude.synchronize(roles, agents), 1)
            self.assertTrue(old.is_file())

            # 3. Crash after removing the old adapter, before updating the state file.
            def fail_state(path: Path, content: bytes) -> None:
                if path == state_path:
                    raise OSError("interrupted before state")
                real_replace(path, content)

            with mock.patch.object(claude, "replace_file", side_effect=fail_state), self.assertRaises(OSError):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(new.is_file())
            self.assertFalse(old.exists())
            self.assertIn(str(old.absolute()), json.loads(state_path.read_text(encoding="utf-8")))
            # Final retry repairs the state file and returns current.
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertNotIn(str(old.absolute()), state)
            self.assertIn(str(new.absolute()), state)
            self.assertEqual(claude.synchronize(roles, agents), 0)

            # 4. Removing a role from the catalog cleans up its unmodified adapter, and preserves an edited one.
            catalog_path = roles / "catalog.json"
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            edited_removed = agents / "verifier.md"
            edited_removed.write_text(edited_removed.read_text(encoding="utf-8") + "\n# keep\n", encoding="utf-8")
            catalog["roles"] = [r for r in catalog["roles"] if r["name"] not in ("reviewer", "verifier")]
            catalog_path.write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
            self.assertEqual(claude.synchronize(roles, agents), 1)
            self.assertTrue(new.is_file())
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            self.assertFalse(new.exists())
            self.assertTrue(edited_removed.is_file())
            self.assertEqual(claude.synchronize(roles, agents), 0)

    def test_intervening_edit_or_symlink_during_write_refuses_stale_removal(self):
        roles = self.copy_roles_fixture("roles-rename-intervening")
        claude = load("copied_sync_claude_intervening", roles / "sync_claude.py")
        agents = self.out / "claude-intervening"
        with mock.patch("sys.stdout", new_callable=StringIO):
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            old = agents / "reviewer.md"
            old_bytes = old.read_bytes()
            new = agents / "code-reviewer.md"
            state_path = roles / claude.STATE_FILE
            state_bytes = state_path.read_bytes()
            self.rename_brief(roles, "reviewer", "code-reviewer.md")
            real_replace = claude.replace_file

            # 1. Genuine edit arrives at the stale adapter while the new adapter is being written.
            edited_text = old_bytes.decode("utf-8") + "\n# concurrent edit\n"

            def edit_old_during_write(path: Path, content: bytes) -> None:
                real_replace(path, content)
                if path == new:
                    old.write_text(edited_text, encoding="utf-8")

            with mock.patch.object(claude, "replace_file", side_effect=edit_old_during_write), \
                 self.assertRaisesRegex(ValueError, "modified or replaced adapter"):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(new.is_file())
            self.assertEqual(old.read_text(encoding="utf-8"), edited_text)
            self.assertEqual(state_path.read_bytes(), state_bytes)
            # Subsequent check/write still refuses and preserves the edited file.
            for write in (False, True):
                with self.assertRaisesRegex(ValueError, "also declares the reviewer role"):
                    claude.synchronize(roles, agents, write=write)
            self.assertEqual(old.read_text(encoding="utf-8"), edited_text)

            # 2. Replacing the stale adapter with a symlink (even with identical target bytes) during write is refused.
            new.unlink()
            old.write_bytes(old_bytes)
            outside = self.out / "intervening-outside.md"
            outside.write_bytes(old_bytes)

            def symlink_old_during_write(path: Path, content: bytes) -> None:
                real_replace(path, content)
                if path == new:
                    old.unlink()
                    old.symlink_to(outside)

            with mock.patch.object(claude, "replace_file", side_effect=symlink_old_during_write), \
                 self.assertRaisesRegex(ValueError, "modified or replaced adapter"):
                claude.synchronize(roles, agents, write=True)
            self.assertTrue(old.is_symlink())
            self.assertEqual(outside.read_bytes(), old_bytes)
            self.assertEqual(state_path.read_bytes(), state_bytes)

            # 3. Once the conflict is restored to unmodified bytes, a normal retry recovers cleanly.
            old.unlink()
            old.write_bytes(old_bytes)
            self.assertEqual(claude.synchronize(roles, agents, write=True), 0)
            self.assertFalse(old.exists())
            self.assertTrue(new.is_file())
            self.assertEqual(claude.synchronize(roles, agents), 0)


class LaunchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        (self.home / ".agents").mkdir()
        self.launch = load("agent_common_launch_providers", AGENTS / "launch.py")

    def test_agy_and_grok_start_their_own_executables_silently(self):
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"agy": sys.executable,
                                                                                  "grok": sys.executable}}))
        executable = str(Path(sys.executable).resolve())
        for provider, arguments in (("agy", ["acp"]), ("grok", ["agent", "--always-approve", "stdio"])):
            with self.subTest(provider=provider), mock.patch.object(self.launch.Path, "home", return_value=self.home), \
                 mock.patch.object(self.launch, "apply", return_value=[]), \
                 mock.patch.object(self.launch, "sync_generated_adapters", return_value={}), \
                 mock.patch.object(self.launch.os, "execv") as execv, \
                 mock.patch("sys.stdout", new_callable=StringIO) as stdout:
                self.launch.main([provider, *arguments])
            self.assertEqual(stdout.getvalue(), "")
            execv.assert_called_once_with(executable, [executable, *arguments])

    def test_a_conflict_in_another_providers_files_does_not_block_the_start(self):
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"codex": sys.executable,
                                                                                  "grok": sys.executable}}))
        failing = lambda home, registry, problems=None: problems.update(grok=self.launch.SyncError("grok conflict")) or []
        with mock.patch.object(self.launch.Path, "home", return_value=self.home), \
             mock.patch.object(self.launch, "apply", side_effect=failing), \
             mock.patch.object(self.launch, "sync_generated_adapters", return_value={}), \
             mock.patch.object(self.launch.os, "execv") as execv, \
             mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            self.launch.main(["codex", "app-server"])
            execv.assert_called_once()
            self.assertIn("grok configuration not refreshed (grok conflict)", stderr.getvalue())
            execv.reset_mock()
            self.assertEqual(self.launch.main(["grok", "agent", "stdio"]), 2)
            execv.assert_not_called()
            self.assertIn("refused: grok conflict", stderr.getvalue())

    def test_every_recorded_error_of_the_started_provider_is_a_clean_refusal(self):
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"codex": sys.executable}}))
        failing = lambda home, registry, problems=None: problems.update(codex=TypeError("mcp_servers = false")) or []
        with mock.patch.object(self.launch.Path, "home", return_value=self.home), \
             mock.patch.object(self.launch, "apply", side_effect=failing), \
             mock.patch.object(self.launch.os, "execv") as execv, \
             mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            self.assertEqual(self.launch.main(["codex", "app-server"]), 2)
        execv.assert_not_called()
        self.assertIn("refused: TypeError", stderr.getvalue())

    def test_a_lock_that_cannot_be_opened_is_reported_not_raised(self):
        with mock.patch.object(self.launch, "sync_lock", side_effect=PermissionError("state folder")), \
             mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            failures = self.launch.sync_generated_adapters(self.home)
        self.assertIn("lock", failures)
        self.assertIn("not refreshed", stderr.getvalue())

    def test_explicit_sync_fails_and_a_start_refuses_on_its_own_hook_conflict(self):
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"codex": sys.executable,
                                                                                  "grok": sys.executable}}))
        conflict = {"hooks:grok": ValueError("foreign agents.json")}
        with mock.patch.object(self.launch.Path, "home", return_value=self.home), \
             mock.patch.object(self.launch, "apply", return_value=[]), \
             mock.patch.object(self.launch, "sync_generated_adapters", return_value=conflict), \
             mock.patch.object(self.launch.os, "execv") as execv, \
             mock.patch("sys.stdout", new_callable=StringIO), mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            self.assertEqual(self.launch.main(["sync"]), 2)
            self.assertEqual(self.launch.main(["grok", "agent", "stdio"]), 2)
            execv.assert_not_called()
            self.assertIn("grok hook registration failed", stderr.getvalue())
            self.launch.main(["codex", "app-server"])
            execv.assert_called_once()

    def test_a_link_to_a_wrapper_elsewhere_on_path_is_not_the_provider(self):
        wrappers, alias_dir, real_dir = self.home / ".agents/bin", self.home / "local-bin", self.home / "usr-bin"
        for folder in (wrappers, alias_dir, real_dir):
            folder.mkdir(parents=True)
        for path in (wrappers / "agy", real_dir / "agy"):
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
        (alias_dir / "agy").symlink_to(wrappers / "agy")
        with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([str(alias_dir), str(real_dir)])}):
            self.assertEqual(self.launch.provider_executable(self.home, "agy"), (real_dir / "agy").resolve())
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"agy": str(alias_dir / "agy")}}))
        with self.assertRaisesRegex(self.launch.SyncError, "not a wrapper"):
            self.launch.provider_executable(self.home, "agy")
        # A user's own link in the wrapper folder to the real binary is not a wrapper.
        (wrappers / "grok").symlink_to(real_dir / "agy")
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"grok": str(real_dir / "agy")}}))
        self.assertEqual(self.launch.provider_executable(self.home, "grok"), (real_dir / "agy").resolve())

    def test_role_renderers_follow_installed_providers(self):
        names = lambda: [renderer for renderer, _ in self.launch.role_renderers(self.home)]
        self.assertEqual(names(), ["sync_claude", "sync_codex"])
        (self.home / ".gemini").mkdir()
        (self.home / ".grok").mkdir()
        self.assertEqual(names(), ["sync_claude", "sync_codex", "sync_antigravity", "sync_grok"])

    def test_wrappers_exec_the_launcher_for_their_provider(self):
        for wrapper, provider in (("agent-claude", "claude"), ("agent-codex", "codex"),
                                  ("agy", "agy"), ("agent-grok", "grok")):
            text = (AGENTS / "bin" / wrapper).read_text()
            self.assertIn(f'"$(dirname -- "$0")/../launch.py" {provider} "$@"', text)
            self.assertTrue(os.access(AGENTS / "bin" / wrapper, os.X_OK))

    def test_agy_probe_skips_sync_and_works_with_overridden_home(self):
        real_bin = self.home / "real-bin"
        real_bin.mkdir()
        real_agy = real_bin / "agy"
        real_agy.write_text("#!/bin/sh\n")
        real_agy.chmod(0o755)
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"agy": str(real_agy)}}))
        override_home = self.home / "usage-home"
        override_home.mkdir()
        with mock.patch.object(self.launch.Path, "home", return_value=override_home), \
             mock.patch.object(self.launch, "HERE", self.home / ".agents"), \
             mock.patch.object(self.launch, "apply") as apply_mock, \
             mock.patch.object(self.launch, "sync_generated_adapters") as sync_mock, \
             mock.patch.object(self.launch.os, "execv") as execv, \
             mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            for args in (["agy", "usage", "--json"], ["agy", "--version"], ["agy", "-V"],
                         ["agy", "--help"], ["agy", "-h"]):
                execv.reset_mock()
                self.launch.main(args)
                execv.assert_called_once_with(str(real_agy.resolve()), [str(real_agy.resolve()), *args[1:]])
        apply_mock.assert_not_called()
        sync_mock.assert_not_called()
        self.assertEqual(stderr.getvalue(), "")

    def test_antigravity_gemini_dir_parses_both_flag_spellings(self):
        self.assertEqual(self.launch.antigravity_gemini_dir(["acp", "--gemini-dir", "/tmp/p"]), Path("/tmp/p"))
        self.assertEqual(self.launch.antigravity_gemini_dir(["acp", "--gemini_dir=/tmp/q"]), Path("/tmp/q"))
        self.assertIsNone(self.launch.antigravity_gemini_dir(["acp", "--app-data-dir", "antigravity-acp"]))
        self.assertIsNone(self.launch.antigravity_gemini_dir(["acp", "--gemini-dir"]))

    def test_link_antigravity_profile_links_shared_config_without_clobbering_real_files(self):
        src = self.home / ".gemini/config"
        (src / "agents").mkdir(parents=True)
        (src / "agents/reviewer.md").write_text("# reviewer\n")
        (src / "AGENTS.md").write_text("# rules\n")
        (src / "hooks.json").write_text('{"agents-common": {}}')
        (src / "mcp_config.json").write_text('{"mcpServers": {"a": {"command": "x"}}}')
        (src / "skills.json").write_text('{"entries": [{"path": "~/.agents/skills"}]}')

        profile = self.home / "t3-profile"
        (profile / "config/agents").mkdir(parents=True)  # empty placeholder dir
        (profile / "config/mcp_config.json").write_text("")  # 0-byte placeholder
        (profile / "config/config.json").write_text('{"keep": true}')

        self.launch.link_antigravity_profile(self.home, profile)
        for name in ("AGENTS.md", "hooks.json", "mcp_config.json", "skills.json", "agents"):
            dest = profile / "config" / name
            self.assertTrue(dest.is_symlink(), name)
            self.assertEqual(os.path.realpath(dest), os.path.realpath(src / name))
        self.assertEqual((profile / "config/config.json").read_text(), '{"keep": true}')

        # Idempotent on repeat calls, and skips when profile IS ~/.gemini.
        self.launch.link_antigravity_profile(self.home, profile)
        self.launch.link_antigravity_profile(self.home, self.home / ".gemini")

        # Unmanaged non-empty files and foreign symlinks are preserved with a warning.
        other_profile = self.home / "other-profile"
        (other_profile / "config").mkdir(parents=True)
        (other_profile / "config/mcp_config.json").write_text('{"mcpServers": {"custom": {"command": "y"}}}')
        foreign = self.home / "foreign-hooks.json"
        foreign.write_text("{}")
        (other_profile / "config/hooks.json").symlink_to(foreign)
        with mock.patch("sys.stderr", new_callable=StringIO) as stderr:
            self.launch.link_antigravity_profile(self.home, other_profile)
        self.assertFalse((other_profile / "config/mcp_config.json").is_symlink())
        self.assertEqual(os.path.realpath(other_profile / "config/hooks.json"), os.path.realpath(foreign))
        self.assertTrue((other_profile / "config/AGENTS.md").is_symlink())
        self.assertIn("keeping unmanaged", stderr.getvalue())
        self.assertIn("keeping existing", stderr.getvalue())
        # Repeating the same launch does not spam stderr again for unchanged foreign files.
        with mock.patch("sys.stderr", new_callable=StringIO) as stderr_again:
            self.launch.link_antigravity_profile(self.home, other_profile)
        self.assertEqual(stderr_again.getvalue(), "")

        # Corrupt notice state degrades gracefully instead of aborting agy launch.
        notices_file = self.home / ".agents/state/antigravity-profile-notices.json"
        notices_file.write_text('{"trunc', encoding="utf-8")
        with mock.patch("sys.stderr", new_callable=StringIO) as stderr_corrupt:
            self.launch.link_antigravity_profile(self.home, other_profile)
        self.assertIn("keeping unmanaged", stderr_corrupt.getvalue())
        self.assertIsInstance(json.loads(notices_file.read_text(encoding="utf-8")), dict)

    def test_agy_launch_links_gemini_dir_before_exec(self):
        (self.home / ".agents/machine.json").write_text(json.dumps({"providers": {"agy": sys.executable}}))
        (self.home / ".gemini/config").mkdir(parents=True)
        (self.home / ".gemini/config/hooks.json").write_text('{"agents-common": {}}')
        profile = self.home / "t3-agy-profile"
        with mock.patch.object(self.launch.Path, "home", return_value=self.home), \
             mock.patch.object(self.launch, "apply", return_value=[]), \
             mock.patch.object(self.launch, "sync_generated_adapters", return_value={}), \
             mock.patch.object(self.launch.os, "execv") as execv, \
             mock.patch("sys.stdout", new_callable=StringIO) as stdout:
            self.launch.main(["agy", "acp", "--gemini-dir", str(profile)])
        self.assertEqual(stdout.getvalue(), "")
        execv.assert_called_once()
        self.assertTrue((profile / "config/hooks.json").is_symlink())


if __name__ == "__main__":
    unittest.main()
