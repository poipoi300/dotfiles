"""Which folder T3 Code opens a thread's pull request from, mirrored from its source. No network.

Pinned to ``t3_folders.T3_SOURCE``; each test names the T3 lines it copies."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(os.path.abspath(__file__)).parents[1]))
import t3_folders


class FolderFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="t3-folders-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, {"T3CODE_HOME": str(self.root / "t3-home"), "GIT_CONFIG_NOSYSTEM": "1",
                                      "GIT_CONFIG_GLOBAL": "/dev/null"})
        env.start()
        self.addCleanup(env.stop)
        # A loaded machine must not turn a slow git call into an allowed call; budget tests set their own.
        budget = patch.object(t3_folders, "BUDGET_SECONDS", 60.0)
        budget.start()
        self.addCleanup(budget.stop)
        self.project = self.root / "project"
        self.project.mkdir()

    def repository(self, folder: Path) -> Path:
        subprocess.run(["git", "init", "-q", str(folder)], check=True)
        return folder

    def assert_folder(self, expected: Path | None, folder: Path | None = None):
        self.assertEqual(t3_folders.pr_folder(folder or self.project), expected)


class PrFolderTests(FolderFixture):
    def test_the_thread_folder_when_it_is_a_repository(self):
        # pullRequestCwd: the thread's own folder wins over anything inside it.
        self.repository(self.project)
        self.repository(self.project / "inner")
        self.assert_folder(self.project)

    def test_a_folder_inside_a_repository_is_that_repository_only_with_a_remote_that_names_one(self):
        # pullRequestCwd: a project with a repository identity runs git in its folder.
        # RepositoryIdentityResolver: the identity comes from a fetch URL that is not a local path.
        outer = self.repository(self.root / "outer")
        folder = outer / "sub"
        folder.mkdir()
        inner = self.repository(folder / "inner")
        self.assert_folder(inner, folder)
        for url in ("/srv/backup.git", "../backup.git", ".", "file:///srv/backup.git", "C:/backup.git"):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", str(outer), "remote", "add", "local", url], check=True)
                self.assert_folder(inner, folder)
                subprocess.run(["git", "-C", str(outer), "remote", "remove", "local"], check=True)
        for url in ("https://example.com/o/r.git", "git@github.com:o/r.git", "ssh://host/o/r.git"):
            with self.subTest(url=url):
                subprocess.run(["git", "-C", str(outer), "remote", "add", "named", url], check=True)
                self.assert_folder(folder, folder)
                subprocess.run(["git", "-C", str(outer), "remote", "remove", "named"], check=True)

    def test_one_repository_two_levels_down_and_none_three(self):
        # scanFolders: a plain child is looked into once.
        deep = self.repository(self.project / "src" / "deep")
        self.assert_folder(deep)
        self.repository(self.project / "a" / "b" / "third")
        self.assert_folder(deep)

    def test_several_or_none_is_left_to_t3(self):
        # pullRequestCwd: with several, T3 opens no PR.
        self.assert_folder(None)
        self.repository(self.project / "one")
        self.repository(self.project / "two")
        self.assert_folder(None)
        self.assert_folder(None, self.root / "missing")

    def test_hidden_folders_node_modules_and_mix_deps_are_skipped(self):
        # scanFolders and childFolders: hidden names and node_modules at both levels, deps beside mix.exs.
        only = self.repository(self.project / "only")
        self.repository(self.project / ".hidden")
        self.repository(self.project / "node_modules")
        self.repository(self.project / "group" / "node_modules")
        self.repository(self.project / "group" / ".cache")
        self.repository(self.project / "deps")
        self.assert_folder(None)
        (self.project / "mix.exs").write_text("", encoding="utf-8")
        self.assert_folder(only)
        # Only at the first level.
        nested = self.root / "nested"
        nested.mkdir()
        kept = self.repository(nested / "group" / "deps")
        (nested / "mix.exs").write_text("", encoding="utf-8")
        self.assert_folder(kept, nested)

    def test_links_that_leave_the_folder_are_not_its_repositories(self):
        # discoverFolders: a link's real path must be inside the folder, and not the folder.
        outside = self.repository(self.root / "outside")
        (self.project / "link").symlink_to(outside)
        self.assert_folder(None)
        inside = self.repository(self.project / "inside")
        (self.project / "again").symlink_to(inside)
        # One repository under two names is one repository; the first name in T3's order is kept.
        self.assert_folder(self.project / "again")

    def test_t3_json_ignores_repositories(self):
        # discoverFolders, read with the lenient JSON's comments and trailing commas.
        kept = self.repository(self.project / "kept")
        self.repository(self.project / "vendor" / "big")
        self.repository(self.project / "vendor" / "small")
        cases = {
            '{"ignoreRepositories": ["vendor/big", "vendor/small"]}': kept,
            '{"ignoreRepositories": ["vendor"]}': kept,
            '/* a "quoted" note */ {"ignoreRepositories": ["vendor",],} // end': kept,
            '{"ignoreRepositories": ["vendor/big"]}': None,
            '{"ignoreRepositories": ["//vendor"]}': None,
            '{"ignoreRepositories": [NaN]}': None,
            '{"ignoreRepositories": "vendor"}': None,
            '{"ignoreRepositories": ["."]}': None,
            '{"ignoreRepositories": [".."]}': None,
            '{"ignoreRepositories": ["vendor"]': None,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                (self.project / "t3.json").write_text(text, encoding="utf-8")
                self.assert_folder(expected)

    def test_a_code_workspace_lists_folders(self):
        # readCodeWorkspaceFolders and scanFolders: the first workspace file that reads as one is used.
        listed = self.repository(self.project / "a" / "b" / "listed")
        (self.project / "a.code-workspace").write_text('{"folders": [{"path": 3}]}', encoding="utf-8")
        (self.project / "b.code-workspace").write_text('{"folders": [{"path": "a/b/listed",},]}', encoding="utf-8")
        (self.project / "c.code-workspace").write_text('{"folders": [{"path": "a/b/listed"}]}', encoding="utf-8")
        self.assert_folder(listed)
        # A file too big for the guard is the one T3 uses, so the guard takes no other.
        (self.project / "b.code-workspace").write_text(" " * (t3_folders.JSON_LIMIT + 1), encoding="utf-8")
        self.assert_folder(None)
        # A path with spaces at either end is dropped.
        (self.project / "b.code-workspace").write_text('{"folders": [{"path": " a/b/listed"}]}', encoding="utf-8")
        self.assert_folder(None)

    def test_submodules_follow_their_parent(self):
        # scanFolders: paths .gitmodules declares are not repositories of their own.
        self.repository(self.project / "lib")
        only = self.repository(self.project / "app")
        (self.project / ".gitmodules").write_text('[submodule "lib"]\n\tpath = lib/\n', encoding="utf-8")
        self.assert_folder(only)

    def test_a_task_folder_counts_every_checkout_under_its_root(self):
        # forTaskFolder and allocateRoot: recorded worktrees sit anywhere under the task folder's root.
        task = self.root / "t3-home" / "worktrees" / "app" / "feature-0123456789abcdef"
        thread = task / "app"
        thread.mkdir(parents=True)
        worktree = task / "libs" / "lib"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: /elsewhere/.git/worktrees/lib\n", encoding="utf-8")
        self.assert_folder(worktree, thread)
        # A checkout inside a checkout belongs to it, and node_modules holds none of T3's.
        (worktree / "inner").mkdir()
        (worktree / "inner" / ".git").mkdir()
        (thread / "node_modules" / "dep").mkdir(parents=True)
        (thread / "node_modules" / "dep" / ".git").mkdir()
        self.assert_folder(worktree, thread)
        (thread / "clone").mkdir()
        (thread / "clone" / ".git").mkdir()
        self.assert_folder(None, thread)

    def test_a_task_folder_skips_linked_plain_folders_and_gives_up_on_a_linked_repository(self):
        task = self.root / "t3-home" / "worktrees" / "app" / "feature-0123456789abcdef"
        (task / "tools" / "x" / ".git").mkdir(parents=True)
        self.assert_folder(task / "tools" / "x", task)
        # T3 links the project's plain folders in (linkFolder); those hold none of its checkouts.
        docs = self.root / "docs"
        (docs / "guide").mkdir(parents=True)
        (task / "docs").symlink_to(docs)
        self.assert_folder(task / "tools" / "x", task)
        # A link to a repository may be the worktree T3 recorded (relink).
        elsewhere = self.root / "elsewhere"
        (elsewhere / ".git").mkdir(parents=True)
        (task / "app").symlink_to(elsewhere)
        self.assert_folder(None, task)

    def test_a_search_that_runs_long_is_left_to_t3(self):
        task = self.root / "t3-home" / "worktrees" / "app" / "feature-0123456789abcdef"
        (task / "only" / ".git").mkdir(parents=True)
        self.assert_folder(task / "only", task)
        for index in range(3):
            (task / f"plain-{index}").mkdir()
        with patch.object(t3_folders, "WALK_LIMIT", 2):
            self.assert_folder(None, task)
        with patch.object(t3_folders, "BUDGET_SECONDS", -1):
            self.assert_folder(None, task)
            self.repository(self.project / "one")
            self.assert_folder(None)

    def test_the_worktrees_setting_adds_an_absolute_folder_other_than_the_root(self):
        # resolveWorktreesDirectory: an absolute folder other than the file-system root, ~ expanded.
        settings = self.root / "t3-home" / "userdata" / "settings.json"
        settings.parent.mkdir(parents=True)
        for value, expected in (("", []), ("relative", []), ("/", []), ("~/wt", [os.path.expanduser("~/wt")]),
                                (str(self.root / "wt") + "/", [str(self.root / "wt")])):
            with self.subTest(value=value):
                settings.write_text(json.dumps({"worktreesDirectory": value}), encoding="utf-8")
                self.assertEqual(t3_folders._worktree_directories(),
                                 [str(self.root / "t3-home" / "worktrees"), *expected])


if __name__ == "__main__":
    unittest.main()
