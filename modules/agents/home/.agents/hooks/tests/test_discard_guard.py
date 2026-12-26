"""Bash guard: deny a command that would throw away uncommitted work in a main checkout."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parents[2]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent))
import _isolation
import discard_guard
import fix_route
import native
import test_fix_route


def setUpModule():
    _isolation.isolate_hook_module(native, "discard-guard-test-")


class Fixture(test_fix_route.RepoFixture):
    """A main checkout with a linked worktree. The test directory is itself under /tmp, so the
    throwaway roots are narrowed to one folder inside it."""

    def setUp(self):
        super().setUp()
        self.throwaway = self.root / "throwaway"
        self.throwaway.mkdir()
        roots = patch.object(discard_guard, "throwaway_roots", return_value=(self.throwaway,))
        roots.start()
        self.addCleanup(roots.stop)
        self.main = self.root / "main"
        self.git("init", "-q", "-b", "main", str(self.main))
        self.write("a.txt", "a\n")
        self.write("b.txt", "b\n")
        self.write("sub/c.txt", "c\n")
        self.write(".gitignore", "*.log\nbuild/\n")
        self.git("-C", str(self.main), "add", "-A")
        self.git("-C", str(self.main), "commit", "-qm", "seed")
        self.git("-C", str(self.main), "branch", "other")
        self.linked = self.root / "linked"
        self.git("-C", str(self.main), "worktree", "add", "-q", "-b", "side", str(self.linked))

    def write(self, name, text, repository=None):
        path = (repository or self.main) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def dirty(self, repository=None):
        self.write("a.txt", "SECRET-CONTENT\n", repository)

    def decide(self, command, cwd=None):
        return discard_guard.guard({"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                    "cwd": str(cwd or self.main), "tool_input": {"command": command}})

    def assert_deny(self, command, cwd=None):
        decision = self.decide(command, cwd)
        self.assertIsNotNone(decision, command)
        specific = decision["hookSpecificOutput"]
        self.assertEqual(specific["permissionDecision"], "deny", command)
        return specific["permissionDecisionReason"]

    def assert_allow(self, command, cwd=None):
        self.assertIsNone(self.decide(command, cwd), command)

    def follow_advice(self, command, *paths, cwd=None):
        """The denied command goes through after the denial's own stash command, in one line."""
        reason = self.assert_deny(command, cwd)
        advice = re.search(r'git -C .+? stash push (?:-u )?-m "<why>"(?: -- <paths>)?', reason)[0]
        stash = advice.replace("<why>", "keep").replace("<paths>", " ".join(paths))
        self.assert_allow(f"{stash} && {command}", cwd)
        # And the advised stash really works.
        done = subprocess.run(stash, shell=True, check=False, capture_output=True, text=True, cwd=cwd or self.main)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_allow(command, cwd)


DISCARDS = (
    "git reset --hard", "git reset --hard HEAD", "git reset -q --hard",
    "git checkout -- a.txt", "git checkout .", "git checkout -- .", "git checkout a.txt",
    "git checkout HEAD -- a.txt", "git checkout HEAD .", "git checkout other -- a.txt",
    "git checkout -f", "git checkout -f other", "git checkout --force other", "git checkout -qf other",
    "git checkout -f -b new", "git checkout -fB new",
    "git switch --discard-changes other", "git switch -f other", "git switch --force other",
    "git switch --discard-changes -c new",
    "git restore a.txt", "git restore .", "git restore -- a.txt", "git restore -W a.txt",
    "git restore -SW a.txt", "git restore --staged --worktree .", "git restore --source=HEAD a.txt",
    "git restore -s HEAD a.txt", "git restore --source other .",
)

SAFE = (
    "git reset", "git reset --soft HEAD", "git reset HEAD a.txt", "git checkout main", "git checkout other",
    "git checkout -b new", "git checkout -", "git checkout", "git switch other", "git switch -c new",
    "git switch -C new", "git restore --staged .", "git restore -S a.txt", "git restore -p a.txt",
    "git checkout -p", "git checkout -- b.txt", "git restore b.txt sub", "git checkout -m other",
    "git stash", "git status", "git diff", "git log --grep=reset", "git clean -n", "git reset --help",
    "git checkout -h", 'echo "git reset --hard"', "git commit -m 'reset --hard'",
    "cat <<'EOF'\ngit reset --hard\nEOF", "git reset --hard --help",
)


class DiscardTests(Fixture, unittest.TestCase):
    def test_every_discard_form_is_denied_in_a_dirty_main_checkout(self):
        self.dirty()
        for command in DISCARDS:
            self.assert_deny(command)

    def test_a_clean_tree_is_always_allowed(self):
        self.write("ignored.log", "x\n")
        for command in (*DISCARDS, "git clean -f", "git clean -fdx", "git clean -ffdX"):
            self.assert_allow(command)

    def test_commands_that_keep_the_changes_are_allowed_in_a_dirty_main_checkout(self):
        self.dirty()
        for command in SAFE:
            self.assert_allow(command)

    def test_a_linked_worktree_is_allowed(self):
        self.dirty(self.linked)
        self.write("new.txt", "n\n", self.linked)
        self.dirty()
        for command in (*DISCARDS, "git clean -fdx"):
            self.assert_allow(command, self.linked)

    def test_a_submodule_counts_as_the_checkout_it_is_in(self):
        for checkout in (self.main, self.linked):
            self.git("-C", str(checkout), "-c", "protocol.file.allow=always", "submodule", "add", "-q",
                     str(self.main), "module")
            self.dirty(checkout / "module")
        self.assert_deny("git reset --hard", self.main / "module")
        self.assert_allow("git reset --hard", self.linked / "module")

    def test_throwaway_clones_are_allowed(self):
        clone = self.throwaway / "clone"
        self.git("clone", "-q", str(self.main), str(clone))
        self.dirty(clone)
        self.write("new.txt", "n\n", clone)
        for command in ("git reset --hard", "git checkout .", "git restore .", "git clean -fd"):
            self.assert_allow(command, clone)

    def test_the_denial_names_the_files_and_a_way_to_keep_them(self):
        for index in range(9):
            self.write(f"many{index}.txt", "x\n")
        self.git("-C", str(self.main), "add", "-A")
        self.dirty()
        reason = self.assert_deny("git reset --hard")
        self.assertIn(os.path.realpath(self.main), reason)
        self.assertIn("a.txt", reason)
        self.assertIn("more", reason)
        self.assertLess(reason.count(".txt"), 7)
        self.assertNotIn("SECRET-CONTENT", reason)
        self.assertIn("stash push -m", reason)
        self.assertIn("commit", reason)

    def test_following_the_advice_lets_the_command_through(self):
        self.dirty()
        self.write("new.txt", "n\n")
        self.assert_deny("git reset --hard")
        self.assertIn("stash push -u", self.assert_deny("git clean -f"))
        self.git("-C", str(self.main), "stash", "push", "-u", "-m", "keep")
        self.assert_allow("git reset --hard")
        self.assert_allow("git clean -f")

    def test_an_earlier_stash_or_commit_in_the_script_saves_the_work(self):
        self.dirty()
        for command in ("git stash && git reset --hard", "git stash push -m why -- a.txt && git checkout -- a.txt",
                        "git stash -u; git checkout -f other", "git commit -am wip && git reset --hard HEAD~1",
                        "rtk git stash push -m why && rtk git restore ."):
            self.assert_allow(command)
        for command in ("git stash list && git reset --hard", "git stash pop; git checkout .",
                        "git stash show -p && git restore .", "git commit --dry-run && git reset --hard",
                        "git add -A && git reset --hard", "git reset --hard && git stash",
                        f"git -C {self.linked} stash && git reset --hard"):
            self.assert_deny(command)

    def test_staged_changes_survive_what_restores_from_the_index(self):
        self.write("a.txt", "staged\n")
        self.git("-C", str(self.main), "add", "a.txt")
        for command in ("git restore .", "git checkout .", "git checkout -- a.txt", "git restore --staged .",
                        "git restore -S a.txt", "git restore --source=HEAD~0 --staged a.txt",
                        "git restore --source=HEAD a.txt"):
            self.assert_allow(command)
        for command in ("git reset --hard", "git restore -SW .", "git checkout HEAD -- a.txt", "git checkout -f"):
            self.assert_deny(command)

    def test_bringing_back_a_deleted_file_loses_nothing(self):
        (self.main / "a.txt").unlink()
        for command in ("git checkout -- a.txt", "git restore .", "git reset --hard"):
            self.assert_allow(command)
        self.git("-C", str(self.main), "rm", "-q", "--cached", "b.txt")
        (self.main / "b.txt").unlink()
        self.assert_allow("git restore -SW a.txt b.txt")

    def test_untracked_files_only_matter_to_clean(self):
        self.write("new.txt", "n\n")
        for command in ("git reset --hard", "git checkout .", "git restore .", "git checkout -f other"):
            self.assert_allow(command)
        for command in ("git clean -f", "git clean -fd", "git clean --force", "git clean -qf", "git clean -xdf",
                        "git clean -f -- new.txt", "git clean -f new.txt", "git clean -f -e other.txt"):
            self.assertIn("new.txt", self.assert_deny(command))
        for command in ("git clean -n", "git clean -nfd", "git clean -fd --dry-run", "git clean -f -e new.txt",
                        "git clean -f sub", "git clean -i", "git clean -fi", "git clean", "git clean -fX"):
            self.assert_allow(command)
        self.assertTrue((self.main / "new.txt").is_file())

    def test_clean_counts_what_its_own_flags_would_remove(self):
        self.write("fresh/deep.txt", "n\n")
        self.assert_allow("git clean -f")
        self.assertIn("fresh", self.assert_deny("git clean -fd"))
        self.assert_allow("git clean -fd sub")

    def test_clean_leaves_ignored_files_to_the_agent(self):
        self.write("out.log", "x\n")
        self.write("build/o", "x\n")
        self.dirty()
        for command in ("git clean -fdx", "git clean -fdX", "git clean -f"):
            self.assert_allow(command)
        self.assertTrue((self.main / "out.log").is_file())

    def test_folders_are_followed_like_the_shell_does(self):
        self.dirty()
        parent = self.root
        for command in ("cd main && git reset --hard", "git -C main reset --hard", "cd main; git checkout .",
                        "cd main || exit 1\ngit restore .", "cd main/sub && git -C .. reset --hard",
                        f"git -C {self.main} reset --hard", "if true; then git -C main reset --hard; fi",
                        "ls && { git -C main reset --hard; }"):
            self.assert_deny(command, parent)
        for command in ("rtk git reset --hard", "rtk proxy git reset --hard", "GIT_PAGER=cat git reset --hard",
                        "FOO=1 rtk git checkout .", "env FOO=1 git reset --hard", "command git reset --hard",
                        "git -c core.pager=cat reset --hard", "git --no-pager checkout -- .",
                        "git fetch && git reset --hard origin/main 2>&1 | tail -1", "git checkout -- '*.txt'",
                        "git checkout -- *.txt", f"cd {self.main} && git reset --hard"):
            self.assert_deny(command)
        self.assert_allow(f"cd {self.linked} && git reset --hard")
        self.assert_allow(f"git -C {self.linked} checkout .")
        # From a subfolder, "." covers that folder alone.
        self.assert_allow("git checkout .", self.main / "sub")
        self.assert_allow("cd sub && git restore .")
        self.assert_deny("git restore ..", self.main / "sub")
        self.assert_deny("git restore :/", self.main / "sub")
        self.assert_deny("cd sub && git reset --hard")

    def test_what_cannot_be_followed_is_allowed(self):
        self.dirty()
        for command in ('git reset --hard "', "echo $(date) && git reset --hard", "(git reset --hard)",
                        "cd missing && git reset --hard", 'git -C "$REPO" reset --hard', 'cd "$X" && git reset --hard',
                        "cd - && git reset --hard", "pushd linked && git reset --hard",
                        "GIT_DIR=/elsewhere git reset --hard", "git --work-tree=/elsewhere reset --hard",
                        'git checkout -- "$FILE"', "for d in x; do cd $d; git reset --hard; done",
                        "if cd ../linked; then git reset --hard; fi", "git checkout --ours -- a.txt",
                        "git checkout --pathspec-from-file=list", "git clean -f --unknown-flag"):
            self.assert_allow(command)
        outside = self.root / "plain"
        outside.mkdir()
        self.assert_allow("git reset --hard", outside)

    def test_a_conflict_says_how_to_stash_and_resolving_it_stays_allowed(self):
        self.write("a.txt", "mine\n")
        self.git("-C", str(self.main), "commit", "-qam", "mine")
        self.git("-C", str(self.main), "switch", "-q", "other")
        self.write("a.txt", "theirs\n")
        self.git("-C", str(self.main), "commit", "-qam", "theirs")
        merged = subprocess.run(["git", "-C", str(self.main), "merge", "main"], check=False, capture_output=True)
        self.assertEqual(merged.returncode, 1)
        reason = self.assert_deny("git reset --hard")
        self.assertIn("git add", reason)
        self.assertIn("--abort", reason)
        for command in ("git checkout -- a.txt", "git checkout HEAD -- a.txt", "git checkout --theirs a.txt",
                        "git restore --source=main -SW a.txt", "git merge --abort"):
            self.assert_allow(command)

    def test_no_git_runs_for_commands_that_cannot_discard(self):
        with patch.object(fix_route, "run", side_effect=AssertionError("git ran")):
            for command in ("ls -la", "git status", "git log --oneline", "git push", "npm run clean",
                            "git commit -m 'clean up'", "git reset HEAD a.txt", "git clean -n",
                            "git restore --staged ."):
                self.assert_allow(command)

    def test_it_never_raises_and_fails_open(self):
        self.dirty()
        for error in (subprocess.TimeoutExpired("git", 1), OSError("no git"), RuntimeError("boom"),
                      UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")):
            with patch.object(fix_route, "run", side_effect=error):
                self.assert_allow("git reset --hard")
        with patch.object(discard_guard, "BUDGET_SECONDS", 0):
            self.assert_allow("git reset --hard")
        for payload in ({}, {"tool_input": None}, {"tool_input": {"command": 3}},
                        {"tool_name": "Edit", "tool_input": {"command": "git reset --hard"}},
                        {"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(self.main),
                         "tool_input": {"command": "git reset --hard"}}):
            self.assertIsNone(discard_guard.guard(payload))


class CoverageTests(Fixture, unittest.TestCase):
    def test_clean_ignores_directories_that_hold_no_file(self):
        (self.main / "empty/nested/deeper").mkdir(parents=True)
        (self.main / "sub/hollow").mkdir()
        for command in ("git clean -fd", "git clean -fdx", "git clean -fd empty", "git clean -f empty/"):
            self.assert_allow(command)
        self.write("fresh/deep.txt", "n\n")
        reason = self.assert_deny("git clean -fd")
        self.assertIn("fresh/deep.txt", reason)
        self.assertNotIn("empty", reason)
        self.follow_advice("git clean -fd", "fresh")
        self.assertTrue((self.main / "empty/nested/deeper").is_dir())

    def test_clean_counts_the_files_its_exclusions_leave_to_it(self):
        self.write("mixed/keep.txt", "k\n")
        self.write("mixed/drop.txt", "d\n")
        reason = self.assert_deny("git clean -fd -e keep.txt")
        self.assertIn("mixed/drop.txt", reason)
        self.assertNotIn("keep.txt", reason)
        self.assert_allow("git clean -fd -e keep.txt -e drop.txt")

    def test_clean_of_a_nested_repository_offers_what_stash_cannot(self):
        self.git("init", "-q", str(self.main / "nest"))
        self.write("nest/x", "x\n")
        reason = self.assert_deny("git clean -ffd")
        self.assertIn("second -f", reason)
        self.assert_allow("git clean -fd")
        self.assert_deny("git stash -u && git clean -ffd")

    def test_a_stash_excuses_only_what_it_takes(self):
        self.dirty()
        self.write("b.txt", "B\n")
        self.write("new.txt", "n\n")
        for command in ("git stash && git clean -f", "git stash push -m why && git clean -f",
                        "git stash push -u -- a.txt && git clean -f", "git stash push -- a.txt && git reset --hard",
                        "git stash push -m why -- a.txt && git checkout -- b.txt", "git stash push -S && git reset --hard",
                        "git stash -p && git reset --hard", "git stash && git stash pop && git reset --hard",
                        "git stash push -- nothing-here && git reset --hard"):
            self.assert_deny(command)
        reason = self.assert_deny("git stash push -- a.txt && git reset --hard")
        self.assertIn("b.txt", reason)
        self.assertNotIn("a.txt", reason)
        for command in ("git stash -u && git clean -f", "git stash push -a -m why && git clean -f",
                        "git stash push -u -- new.txt && git clean -f", "git stash push -- a.txt b.txt && git reset --hard",
                        "git stash push -m why a.txt b.txt && git checkout .", "git stash -q && git reset --hard",
                        "git stash save why && git reset --hard", "git stash push -- '*.txt' && git reset --hard",
                        'git stash push -- "$FILES" && git reset --hard', "git add new.txt && git clean -f",
                        "git add -A && git stash && git reset --hard"):
            self.assert_allow(command)

    def test_a_commit_excuses_only_what_it_records(self):
        self.dirty()
        self.write("b.txt", "B\n")
        self.write("new.txt", "n\n")
        for command in ("git commit -m w && git reset --hard", "git commit -m w && git checkout .",
                        "git commit -m w -- a.txt && git reset --hard", "git commit -am w && git clean -f",
                        "git add a.txt && git commit -m w && git reset --hard",
                        "git add -u && git commit -m w && git clean -f", "git add -n . && git commit -m w && git clean -f",
                        "git add -A && git reset --hard"):
            self.assert_deny(command)
        for command in ("git commit -am w && git reset --hard HEAD~1", "git commit -a -m w && git checkout .",
                        "git commit -m w -- a.txt b.txt && git reset --hard", "git commit -m w a.txt && git checkout a.txt",
                        "git add a.txt && git commit -m w && git checkout a.txt",
                        "git add -A && git commit -m w && git clean -fd", "git add . && git commit -m w && git reset --hard",
                        "git add new.txt && git commit -m w && git clean -f",
                        "git commit -i b.txt -m w && git checkout b.txt"):
            self.assert_allow(command)
        self.git("-C", str(self.main), "add", "a.txt", "b.txt")
        self.assert_allow("git commit -m w && git reset --hard HEAD~1")

    def test_the_advice_works_when_paths_have_spaces(self):
        spaced = self.root / "my repo"
        self.git("init", "-q", "-b", "main", str(spaced))
        self.write("a.txt", "a\n", spaced)
        self.git("-C", str(spaced), "add", "-A")
        self.git("-C", str(spaced), "commit", "-qm", "seed")
        self.dirty(spaced)
        self.follow_advice("git reset --hard", "a.txt", cwd=spaced)

    def test_quoted_patterns_reach_subfolders_as_git_matches_them(self):
        self.write("sub/c.txt", "changed\n")
        for command in ("git checkout -- '*.txt'", "git restore '*.txt'", "git checkout '*.txt'"):
            self.assert_deny(command)
        self.assert_allow("git checkout -- '*.md'")

    def test_a_file_removed_from_the_index_but_still_there_is_not_lost_yet(self):
        self.dirty()
        self.git("-C", str(self.main), "rm", "-q", "--cached", "a.txt")
        for command in ("git checkout -- .", "git restore .", "git restore --staged ."):
            self.assert_allow(command)
        for command in ("git checkout -f", "git restore --source=HEAD a.txt", "git restore -s HEAD .",
                        "git checkout HEAD -- a.txt", "git restore -SW a.txt"):
            self.assert_deny(command)
        # ``stash push -- a.txt`` does not find the path, so the advice names none.
        self.assertNotIn("<paths>", self.assert_deny("git reset --hard"))
        self.assert_deny("git stash push -- a.txt && git reset --hard")
        self.follow_advice("git reset --hard")

    def test_untracking_an_ignored_file_can_still_be_stashed(self):
        self.write("local.log", "base\n")
        self.git("-C", str(self.main), "add", "-f", "local.log")
        self.git("-C", str(self.main), "commit", "-qm", "tracked")
        self.write("local.log", "edited\n")
        self.git("-C", str(self.main), "rm", "-q", "--cached", "local.log")
        self.follow_advice("git reset --hard")
        self.git("-C", str(self.main), "stash", "pop", "-q")
        self.assertEqual((self.main / "local.log").read_text(encoding="utf-8"), "edited\n")

    def test_clean_names_files_from_the_top_whatever_folder_it_runs_in(self):
        self.write("sub/fresh/deep.txt", "n\n")
        self.write("new.txt", "n\n")
        self.assertIn("sub/fresh/deep.txt", self.assert_deny("git clean -fd", self.main / "sub"))
        self.assertIn("new.txt", self.assert_deny("git clean -f ../new.txt", self.main / "sub"))
        self.follow_advice("git clean -fd", "sub/fresh", cwd=self.main / "sub")

    def test_clean_counts_a_name_git_quotes(self):
        self.write('we"ird.txt', "n\n")
        self.assertIn("ird.txt", self.assert_deny("git clean -f"))

    def test_an_intent_to_add_file_says_how_to_stash_it(self):
        self.write("new.txt", "n\n")
        self.git("-C", str(self.main), "add", "-N", "new.txt")
        self.assertIn("git add", self.assert_deny("git reset --hard"))
        self.assert_deny("git stash && git reset --hard")
        self.assert_allow("git add new.txt && git stash && git reset --hard")

    def test_a_repository_named_by_the_environment_is_unknown(self):
        self.dirty()
        for command in ("GIT_DIR=/elsewhere git reset --hard", "env GIT_DIR=/elsewhere git reset --hard",
                        "env FOO=1 GIT_WORK_TREE=/elsewhere git checkout .", "rtk env GIT_DIR=/x git reset --hard",
                        "export GIT_DIR=/elsewhere && git reset --hard"):
            self.assert_allow(command)
        self.assert_deny("env GIT_DIR=/elsewhere git status; git reset --hard")


class ProviderTests(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        for module in (native.tmp_guard, native.rust_cache_guard):
            patcher = patch.object(module, "check")
            patcher.start()
            self.addCleanup(patcher.stop)
        self.dirty()
        self.dirty(self.linked)

    def payloads(self, provider, command, folder):
        """The payload each CLI sends for a shell call that runs in ``folder``."""
        session = str(self.root)
        if provider == "claude":
            return [{"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(folder),
                     "session_id": "s", "tool_input": {"command": command}}]
        if provider == "codex":
            # Codex reports a call's workdir as the event's cwd.
            return [{"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(folder),
                     "session_id": "s", "turn_id": "t", "tool_input": {"command": command}}]
        if provider == "grok":
            tool_input = {"command": command, "cwd": str(folder)}
            return [{"hookEventName": "pre_tool_use", "sessionId": "s", "cwd": session,
                     "toolName": "run_terminal_command", "toolInput": tool_input, "toolInputTruncated": False}]
        return [{"conversationId": "c", "hookEventName": "PreToolUse", "workspacePaths": [session],
                 "toolCall": {"id": "1", "name": "run_command",
                              "args": {"CommandLine": command, "Cwd": str(folder)}}}]

    def test_every_provider_denies_in_the_main_checkout_and_not_in_a_worktree(self):
        for provider in ("claude", "codex", "grok", "antigravity"):
            for payload in self.payloads(provider, "git reset --hard", self.main):
                decision = native.dispatch(provider, payload)
                if provider == "antigravity":
                    self.assertEqual(decision.get("decision"), "deny", provider)
                    reason = decision["reason"]
                else:
                    specific = decision["hookSpecificOutput"]
                    self.assertEqual(specific.get("permissionDecision"), "deny", provider)
                    self.assertNotIn("updatedInput", specific)
                    reason = specific["permissionDecisionReason"]
                self.assertIn("a.txt", reason, provider)
            for payload in self.payloads(provider, "git reset --hard", self.linked):
                decision = native.dispatch(provider, payload)
                self.assertNotEqual(decision.get("decision"), "deny", provider)
                self.assertNotEqual(decision.get("hookSpecificOutput", {}).get("permissionDecision"), "deny", provider)

    def test_a_failing_discard_guard_affects_nothing_else(self):
        for target in (patch.object(discard_guard, "guard", side_effect=RuntimeError("boom")),
                       patch.object(native.vcs_guard, "may_discard", side_effect=RuntimeError("boom"))):
            with target:
                for provider in ("claude", "codex", "grok", "antigravity"):
                    for payload in self.payloads(provider, "git reset --hard", self.main):
                        with patch.object(native, "_receipt_guard_pre", return_value=None) as later:
                            decision = native.dispatch(provider, payload)
                        self.assertNotEqual(decision.get("decision"), "deny")
                        later.assert_called_once()

    def test_only_shell_calls_reach_the_discard_guard(self):
        with patch.object(discard_guard, "guard") as guard:
            self.assertIsNone(native._discard_guard({"tool_name": "Edit", "tool_input": {"command": "git reset --hard"}}))
        guard.assert_not_called()

    def test_the_hooks_run_without_the_discard_guard(self):
        # arcus links a new file after the pull that updates native.py.
        with patch.dict(sys.modules, {"discard_guard": None}):
            for provider in ("claude", "codex", "grok", "antigravity"):
                for payload in self.payloads(provider, "git reset --hard", self.main):
                    decision = native.dispatch(provider, payload)
                    self.assertNotEqual(decision.get("decision"), "deny")


class LazyImportTests(unittest.TestCase):
    def test_a_shell_call_that_cannot_discard_loads_no_guard(self):
        script = ("import sys; sys.path.insert(0, sys.argv[1]); import native\n"
                  "for command in ('ls -la', 'git status', 'npm run clean'):\n"
                  "    native._discard_guard({'tool_name': 'Bash', 'tool_input': {'command': command}})\n"
                  "print('discard_guard' in sys.modules)")
        found = subprocess.run([sys.executable, "-I", "-B", "-c", script, str(ROOT / "hooks")], check=True,
                               capture_output=True, text=True, timeout=30)
        self.assertEqual(found.stdout.strip(), "False")


class ThrowawayRootTests(unittest.TestCase):
    def test_the_default_roots(self):
        with patch.dict(os.environ, {"TMPDIR": "/var/tmp/session-1"}):
            roots = discard_guard.throwaway_roots()
        home = Path.home()
        for root in (Path("/tmp"), home / ".cache", home / ".local/state", home / ".t3", Path("/var/tmp/session-1")):
            self.assertIn(root, roots)
        for unsafe in ("/", str(home), str(home.parent), "relative"):
            with patch.dict(os.environ, {"TMPDIR": unsafe}):
                self.assertNotIn(Path(unsafe), discard_guard.throwaway_roots())


if __name__ == "__main__":
    unittest.main()
