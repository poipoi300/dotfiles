"""Bash guard: deny a push or pull request that misses the route. No network."""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(os.path.abspath(__file__)).parents[2]
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(Path(os.path.abspath(__file__)).parent))
import _isolation
import behavior
import fix_route
import native
import t3_folders
import test_fix_route
import vcs_guard

CARRY = ("Ask the user whether the fork should carry it until upstream merges; if yes: "
         "git config agents.route upstream+carry, then merge the branch into main and push it.")
UPSTREAM_PUSH = ("vcs: never push to upstream. Push your branch to origin (git push -u origin HEAD) "
                 "and open a PR: gh pr create --repo")


def setUpModule():
    _isolation.isolate_hook_module(native, "vcs-guard-test-")


class GuardTests(test_fix_route.RepoFixture, unittest.TestCase):
    def payload(self, command, cwd):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(cwd),
                "tool_input": {"command": command}}

    def assert_deny(self, command, cwd, fragment):
        decision = vcs_guard.guard(self.payload(command, cwd))
        self.assertIsNotNone(decision, command)
        specific = decision["hookSpecificOutput"]
        self.assertEqual(set(decision), {"hookSpecificOutput"})
        self.assertEqual(set(specific), {"hookEventName", "permissionDecision", "permissionDecisionReason"})
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn(fragment, specific["permissionDecisionReason"])
        return specific["permissionDecisionReason"]

    def assert_allow(self, command, cwd):
        self.assertIsNone(vcs_guard.guard(self.payload(command, cwd)), command)

    def test_shell_splitting_keeps_quotes_and_tracks_cd(self):
        base = Path("/work")
        quoted = vcs_guard.parse_script('git commit -m "a && b" && git push origin main', base)
        self.assertEqual(quoted[1], (base, ["git", "push", "origin", "main"]))
        changed = vcs_guard.parse_script('cd "my work" && git push', base)
        self.assertEqual(changed[1][0], base / "my work")
        piped = vcs_guard.parse_script("cd sub | git push", base)
        self.assertEqual(piped[1][0], base)
        redirected = vcs_guard.parse_script("git push origin main 2>&1", base)
        self.assertEqual(redirected[0][1], ["git", "push", "origin", "main"])
        self.assertIsNone(vcs_guard.parse_script('git push "', base))
        self.assertEqual(vcs_guard.parse_script("FOO=bar rtk git push upstream", base)[0][1],
                         ["git", "push", "upstream"])

    def test_deny_rules_and_allowed_pushes(self):
        direct = self.repository(fork=False, name="direct")
        fork = self.repository(ahead=False, name="fork")
        carry = self.repository(ahead=True, name="carry")
        self.assert_deny("gh pr create", direct, "vcs: solo-owner/widget is the user's own and takes no PRs. Commit on main and push it: git push origin main.")
        # Offline, a fork without an upstream remote looks direct: a PR to another repo goes through.
        self.assert_allow("gh pr create --repo upstream-owner/widget", direct)
        self.assert_deny("gh pr create --repo solo-owner/widget", direct, "git remote add upstream")
        self.git("-C", str(direct), "config", "agents.route", "direct")
        self.assert_deny("gh pr create --repo upstream-owner/widget", direct, "takes no PRs")
        self.git("-C", str(direct), "config", "--unset", "agents.route")
        for command in ("gh pr create", "gh pr create --repo origin-owner/widget",
                        "gh pr create -R origin-owner/widget", "gh pr create --repo=https://github.com/origin-owner/widget"):
            self.assert_deny(command, fork, "gh pr create --repo upstream-owner/widget")
        for command in ("gh pr create --repo upstream-owner/widget", "gh pr create -R upstream-owner/widget",
                        "gh -R upstream-owner/widget pr create",
                        "gh pr create --repo=https://github.com/upstream-owner/widget.git"):
            self.assert_allow(command, fork)
        self.assert_allow("gh pr create --repo upstream-owner/widget", carry)
        for command in ("git push upstream", "git push upstream main",
                        "git push https://github.com/upstream-owner/widget.git",
                        "git push git@github.com:upstream-owner/widget.git",
                        "git push https://github.com/upstream-owner/widget"):
            self.assert_deny(command, fork, UPSTREAM_PUSH)
        self.assert_deny("git push upstream", direct, UPSTREAM_PUSH)
        for command in ("git push origin main", "git push origin HEAD:main", "git push origin x:refs/heads/main",
                        "git push origin +main", "git push", "git push origin HEAD",
                        "git push origin feature:main", 'git push origin "main"', "git push origin main 2>&1"):
            self.assert_deny(command, fork, CARRY)
        for command in ("git push origin feature", "git push -u origin HEAD:feature",
                        "git push origin --delete main", "git push origin refs/tags/v1",
                        "git push origin tag v1", "git push --tags", "git push origin main:feature"):
            self.assert_allow(command, fork)
        self.git("-C", str(fork), "switch", "-c", "feature")
        self.assert_allow("git push", fork)
        self.assert_allow("git push origin feature", fork)
        self.assert_deny("git push origin main", fork, CARRY)
        self.git("-C", str(fork), "switch", "main")
        self.assert_allow("git push origin main", direct)
        self.assert_allow("git push origin main", carry)
        self.assert_allow("git push", carry)

    def test_cd_git_directory_rtk_and_fail_open(self):
        fork = self.repository(ahead=False, name="nested")
        parent = fork.parent
        self.assert_deny("cd nested && git push upstream", parent, UPSTREAM_PUSH)
        self.assert_deny("git -C nested push upstream", parent, UPSTREAM_PUSH)
        self.assert_deny('cd "nested" && git -C . push origin main', parent, CARRY)
        self.assert_deny("rtk git push upstream", fork, UPSTREAM_PUSH)
        self.assert_deny("FOO=bar rtk git push upstream", fork, UPSTREAM_PUSH)
        self.assert_allow("git push origin feature", fork)
        self.assert_allow("ls -la", fork)
        self.assert_allow('echo "git push upstream"', fork)
        self.assert_allow('git push "', fork)
        self.assert_allow("git status", fork)
        self.assert_allow("git push upstream", self.root)
        self.assert_allow("gh pr create", self.root)
        self.git("-C", str(fork), "config", "agents.route", "sideways")
        # A bad agents.route is denied with the router's error, even for an upstream push.
        self.assert_deny("git push upstream", fork, "agents.route must be direct, pr, upstream, or upstream+carry")
        self.assert_deny("gh pr create", fork, "agents.route must be direct, pr, upstream, or upstream+carry")
        with patch.object(fix_route, "decide", side_effect=RuntimeError("boom")):
            self.assert_deny("git push upstream", fork, UPSTREAM_PUSH)
            self.assert_allow("gh pr create", fork)
            self.assert_allow("git push origin main", fork)

    def test_deny_precedes_rewrite_for_both_providers(self):
        fork = self.repository(ahead=False, name="dispatch")
        payload = self.payload("git push upstream", fork)
        with patch.object(behavior, "rewrite_shell") as rewrite:
            for provider in ("claude", "codex"):
                decision = native.dispatch(provider, payload)
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecision"], "deny")
            rewrite.assert_not_called()
        allowed = self.payload("git status", fork)
        with patch.object(behavior, "rewrite_shell", return_value={"rewritten": True}) as rewrite:
            self.assertEqual(native.dispatch("codex", allowed), {"rewritten": True})
            rewrite.assert_called_once()
            rewrite.reset_mock()
            self.assertEqual(native.dispatch("claude", allowed), {})
            rewrite.assert_not_called()

    def test_external_allows_a_pr_and_denies_the_default_branch(self):
        work = self.repository(fork=False, name="theirs")
        self.write_hosts_user("other-person")
        reason = self.assert_deny(
            "git push origin main", work,
            "vcs: solo-owner/widget isn't the user's, so never push its main.",
        )
        self.assertIn("git push -u origin HEAD", reason)
        self.assert_deny("git push", work, "isn't the user's")
        self.assert_allow("gh pr create", work)
        self.assert_allow("gh pr create --repo solo-owner/widget", work)
        self.assert_allow("git push -u origin feature", work)
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assert_allow("git push", work)
        self.assert_allow("git push origin feature", work)

    def test_pr_route_allows_a_pr_and_a_feature_push_and_denies_the_default_branch(self):
        work = self.repository(fork=False, name="own-pr")
        self.assert_deny("gh pr create", work, "takes no PRs")
        self.git("-C", str(work), "config", "agents.route", "pr")
        self.assert_allow("git push -u origin feature", work)
        self.assert_allow("git push origin HEAD:feature", work)
        self.assert_allow("git push --dry-run origin main", work)
        for command in ("git push origin main", "git push", "git push origin HEAD", "git push origin HEAD:main"):
            reason = self.assert_deny(command, work, "vcs: solo-owner/widget integrates through pull requests, "
                                                     "so never push its main.")
            self.assertIn("git push -u origin HEAD", reason)
            self.assertIn("gh pr create", reason)
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assert_allow("gh pr create", work)
        self.assert_allow("gh pr create --repo solo-owner/widget --fill", work)
        self.assert_allow("git push", work)
        self.assert_allow("git push origin feature", work)
        self.assert_deny("git push origin main", work, "never push its main")
        self.git("-C", str(work), "config", "--unset", "agents.route")
        self.assert_deny("gh pr create", work, "takes no PRs")
        self.git("-C", str(work), "switch", "main")
        self.assert_allow("git push origin main", work)

    def test_pr_route_denies_a_commit_on_the_default_branch_until_a_branch_exists(self):
        work = self.repository(fork=False, name="own-pr-commit")
        self.assert_allow("git commit -m x", work)
        self.git("-C", str(work), "config", "agents.route", "pr")
        reason = self.assert_deny("git commit -m x", work,
                                  "vcs: solo-owner/widget integrates through pull requests, "
                                  "so nothing is committed on its main.")
        self.assertIn("git switch -c <branch>", reason)
        self.assertIn("git push -u origin HEAD", reason)
        self.assertIn("gh pr create", reason)
        self.assert_allow("git commit --dry-run -m x", work)
        self.assert_allow("git switch -c fix && git commit -m x", work)
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assert_allow("git commit -m x", work)

    def pr_repository(self, name, branch="main"):
        work = self.repository(fork=False, name=name, branch=branch)
        self.git("-C", str(work), "config", "agents.route", "pr")
        return work

    def git_dir(self, work):
        return Path(self.git("-C", str(work), "rev-parse", "--absolute-git-dir").stdout.strip())

    def test_pr_route_denies_a_commit_on_the_default_branch_even_mid_merge_or_rebase(self):
        work = self.pr_repository("pr-in-progress")
        git_dir = self.git_dir(work)
        self.git("-C", str(work), "branch", "feature")
        for name in ("MERGE_HEAD", "SQUASH_MSG", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            path = git_dir / name
            if name.startswith("rebase"):
                path.mkdir()
            else:
                path.write_text("0" * 40 + "\n", encoding="utf-8")
            self.assert_deny("git commit --no-edit", work, "so nothing is committed on its main")
            self.git("-C", str(work), "symbolic-ref", "HEAD", "refs/heads/feature")
            self.assert_allow("git commit --no-edit", work)
            self.git("-C", str(work), "symbolic-ref", "HEAD", "refs/heads/main")
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()

    def test_pr_route_denies_operations_that_replay_commits_onto_the_default_branch(self):
        work = self.pr_repository("pr-replay")
        for command in ("git merge feature", "git merge --no-ff feature", "git merge --continue",
                        "git cherry-pick abc123", "git cherry-pick --continue", "git rebase --continue",
                        "git rebase --skip", "git rebase origin/main", "git am patch.mbox", "git am --continue",
                        "git revert HEAD", "git revert --continue", "git pull", "git pull origin main",
                        "git pull --rebase", "git pull --no-ff", "git pull --ff-only --rebase",
                        "git merge --ff-only --no-ff feature", "git -C . merge feature",
                        "cd . && git merge feature", "rtk git merge feature"):
            reason = self.assert_deny(command, work, "vcs: solo-owner/widget integrates through pull requests, "
                                                     "so nothing is merged, cherry-picked, rebased, applied, "
                                                     "reverted or pulled onto its main.")
            self.assertIn("git switch -c <branch>", reason)
            self.assertIn("git pull --ff-only", reason)
        for command in ("git merge --abort", "git cherry-pick --abort", "git rebase --abort", "git am --abort",
                        "git revert --quit", "git rebase --quit", "git am --show-current-patch",
                        "git merge --help", "git pull --ff-only", "git pull --ff-only origin main",
                        "git merge --ff-only origin/main", "git pull --ff-only --no-rebase", "git status",
                        "git log --merge", "git switch -c fix && git merge feature"):
            self.assert_allow(command, work)
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("git merge main", "git cherry-pick abc123", "git rebase main", "git pull",
                        "git revert HEAD", "git am patch.mbox", "git rebase --continue"):
            self.assert_allow(command, work)

    def test_replaying_commits_onto_the_default_branch_stays_allowed_for_the_other_routes(self):
        direct = self.repository(fork=False, name="replay-direct")
        fork = self.repository(ahead=False, name="replay-fork")
        theirs = self.repository(fork=False, name="replay-theirs")
        self.write_hosts_user("other-person")
        for work in (direct, fork, theirs):
            for command in ("git merge feature", "git cherry-pick abc123", "git rebase --continue",
                            "git pull", "git am patch.mbox", "git revert HEAD"):
                self.assert_allow(command, work)

    def test_pr_route_treats_a_rebase_of_the_default_branch_as_being_on_it(self):
        work = self.pr_repository("pr-rebasing")
        git_dir = self.git_dir(work)
        self.git("-C", str(work), "switch", "--detach")
        for name in ("rebase-merge", "rebase-apply"):
            state = git_dir / name
            state.mkdir()
            (state / "head-name").write_text("refs/heads/main\n", encoding="utf-8")
            for command in ("git rebase --continue", "git commit --no-edit"):
                self.assert_deny(command, work, "integrates through pull requests")
            (state / "head-name").write_text("refs/heads/feature\n", encoding="utf-8")
            for command in ("git rebase --continue", "git commit --no-edit"):
                self.assert_allow(command, work)
            (state / "head-name").unlink()
            state.rmdir()
        for command in ("git rebase --continue", "git commit --no-edit"):
            self.assert_allow(command, work)

    def test_a_tag_named_like_the_default_branch_does_not_hide_the_branch(self):
        pr = self.pr_repository("tagged-pr")
        fork = self.repository(ahead=False, name="tagged-fork")
        for work, fragment in ((pr, "integrates through pull requests"), (fork, "this is a fork")):
            self.git("-C", str(work), "tag", "main")
            self.assert_deny("git commit -m x", work, fragment)
        self.assert_deny("git push", pr, "never push its main")
        self.git("-C", str(pr), "switch", "-c", "feature")
        self.assert_allow("git commit -m x", pr)

    def test_a_configured_route_denies_mutations_while_the_default_branch_is_unknown(self):
        work = self.pr_repository("pr-no-head", branch="develop")
        self.git("-C", str(work), "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("git commit -m x", "git push -u origin feature", "git push", "gh pr create",
                        "git merge main"):
            reason = self.assert_deny(command, work, "vcs: the default branch of origin is unknown")
            self.assertIn("git remote set-head origin -a", reason)
        for command in ("git push --dry-run origin feature", "git commit --dry-run -m x", "git status",
                        "git merge --abort"):
            self.assert_allow(command, work)
        self.git("-C", str(work), "remote", "set-head", "origin", "develop")
        self.assert_allow("git commit -m x", work)
        self.assert_allow("git push -u origin feature", work)

    def test_unknown_default_stays_open_without_a_route_that_needs_it(self):
        unconfigured = self.repository(fork=False, name="open-no-head", branch="develop")
        direct = self.pr_repository("open-direct", branch="develop")
        self.git("-C", str(direct), "config", "agents.route", "direct")
        for work in (unconfigured, direct):
            self.git("-C", str(work), "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
            self.assert_allow("git commit -m x", work)
            self.assert_allow("git push origin develop", work)

    def test_a_configured_route_does_not_guess_main_when_origin_head_is_missing(self):
        work = self.pr_repository("pr-guess", branch="develop")
        self.git("-C", str(work), "update-ref", "refs/remotes/origin/main", "refs/remotes/origin/develop")
        self.git("-C", str(work), "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        for command in ("git commit -m x", "git push origin develop", "git push origin main", "gh pr create"):
            reason = self.assert_deny(command, work, "vcs: the default branch of origin is unknown")
            self.assertIn("git remote set-head origin -a", reason)
        self.git("-C", str(work), "remote", "set-head", "origin", "develop")
        self.assert_deny("git commit -m x", work, "so nothing is committed on its develop")

    def test_a_local_branch_named_like_the_remote_head_does_not_hide_the_default_branch(self):
        work = self.pr_repository("pr-shadow-head", branch="develop")
        self.git("-C", str(work), "branch", "origin/develop")
        self.assert_deny("git commit -m x", work, "so nothing is committed on its develop")
        self.assert_deny("git push origin develop", work, "so never push its develop")

    def test_pr_route_only_fast_forwards_from_origins_default_branch(self):
        work = self.pr_repository("pr-ff")
        self.git("-C", str(work), "branch", "feature")
        self.git("-C", str(work), "update-ref", "refs/remotes/origin/feature", "feature")
        for command in ("git merge --ff-only feature", "git pull --ff-only . feature",
                        "git pull --ff-only origin feature", "git pull --ff-only upstream main",
                        "git pull --ff-only origin main feature", "git pull --ff-only origin",
                        "git merge --ff-only origin/feature", "git merge --ff-only origin/main feature",
                        "git merge --ff-only -m note origin/main", "git merge --ff-only"):
            self.assert_deny(command, work, "so nothing is merged, cherry-picked, rebased")
        for command in ("git pull --ff-only", "git pull --ff-only origin main", "git pull -q --ff-only origin main",
                        "git pull --ff-only --no-rebase", "git merge --ff-only origin/main",
                        "git merge --ff-only refs/remotes/origin/main", "git merge --ff-only @{u}",
                        "git merge --ff-only @{upstream}"):
            self.assert_allow(command, work)
        self.git("-C", str(work), "branch", "--set-upstream-to=origin/feature")
        self.assert_deny("git merge --ff-only @{u}", work, "so nothing is merged")
        self.git("-C", str(work), "branch", "--unset-upstream")
        self.assert_deny("git merge --ff-only @{u}", work, "so nothing is merged")
        self.git("-C", str(work), "branch", "origin/main")
        self.assert_deny("git merge --ff-only origin/main", work, "so nothing is merged")

    def test_a_bare_pull_is_a_sync_only_when_the_branch_tracks_origins_default(self):
        work = self.pr_repository("pr-bare-pull")
        self.git("-C", str(work), "branch", "feature")
        self.git("-C", str(work), "update-ref", "refs/remotes/origin/feature", "feature")
        bare = ("git pull --ff-only", "git pull -q --ff-only --no-rebase", "git -C . pull --ff-only")
        for command in bare:
            self.assert_allow(command, work)
        # A bare pull follows the branch's own tracking configuration, not origin's default branch.
        self.git("-C", str(work), "branch", "--set-upstream-to=origin/feature")
        for command in bare:
            reason = self.assert_deny(command, work, "so nothing is merged, cherry-picked, rebased")
            self.assertIn("git switch -c <branch>", reason)
        self.git("-C", str(work), "branch", "--set-upstream-to=origin/main")
        self.git("-C", str(work), "config", "branch.main.remote", ".")
        self.git("-C", str(work), "config", "branch.main.merge", "refs/heads/feature")
        self.assert_deny("git pull --ff-only", work, "so nothing is merged")
        self.git("-C", str(work), "config", "branch.main.remote", "origin")
        self.git("-C", str(work), "config", "branch.main.merge", "refs/heads/main")
        self.git("-C", str(work), "config", "--add", "branch.main.merge", "refs/heads/feature")
        self.assert_deny("git pull --ff-only", work, "so nothing is merged")
        self.git("-C", str(work), "config", "--unset-all", "branch.main.merge")
        self.assert_deny("git pull --ff-only", work, "so nothing is merged")
        self.git("-C", str(work), "config", "branch.main.merge", "refs/heads/main")
        self.assert_allow("git pull --ff-only", work)
        self.git("-C", str(work), "config", "--unset", "branch.main.remote")
        self.assert_deny("git pull --ff-only", work, "so nothing is merged")

    def test_a_present_but_empty_route_fails_closed(self):
        work = self.repository(fork=False, name="empty-route")
        self.git("-C", str(work), "config", "agents.route", "")
        for command in ("git commit -m x", "git push origin main", "git merge feature", "gh pr create"):
            reason = self.assert_deny(command, work, "vcs: the configured route can't be applied")
            self.assertIn("agents.route must be direct, pr, upstream, or upstream+carry (got '')", reason)
        self.git("-C", str(work), "config", "--unset", "agents.route")
        self.assert_allow("git commit -m x", work)

    def test_every_mutation_under_a_failed_configured_route_shows_the_routers_error(self):
        fork = self.repository(ahead=False, name="bad-route-upstream-push")
        self.git("-C", str(fork), "config", "agents.route", "prr")
        for command in ("git push upstream", "git push upstream main",
                        "git push https://github.com/upstream-owner/widget.git"):
            reason = self.assert_deny(command, fork, "vcs: the configured route can't be applied")
            self.assertIn("agents.route must be direct, pr, upstream, or upstream+carry (got 'prr')", reason)
            self.assertNotIn("gh pr create", reason)
        self.assert_allow("git push --dry-run upstream", fork)
        # Without a failing route an upstream push keeps its own instruction.
        self.git("-C", str(fork), "config", "--unset", "agents.route")
        self.assert_deny("git push upstream", fork, UPSTREAM_PUSH)

    def test_a_configured_route_that_cannot_be_applied_fails_closed(self):
        work = self.repository(fork=False, name="bad-route")
        self.git("-C", str(work), "config", "agents.route", "prr")
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("git commit -m x", "git push -u origin feature", "git push origin main", "git push",
                        "git merge main", "git cherry-pick abc123", "git pull", "git rebase main",
                        "gh pr create", "git switch -c a && git commit -m x"):
            reason = self.assert_deny(command, work, "vcs: the configured route can't be applied")
            self.assertIn("agents.route must be direct, pr, upstream, or upstream+carry (got 'prr')", reason)
            self.assertNotIn("fix-route:", reason)
        for command in ("git push --dry-run origin feature", "git commit --dry-run -m x", "git merge --abort",
                        "git rebase --abort", "git status", "git log"):
            self.assert_allow(command, work)
        self.git("-C", str(work), "config", "agents.route", "pr")
        self.assert_allow("git commit -m x", work)

    def test_an_upstream_route_without_its_remote_or_refs_fails_closed(self):
        for route in ("upstream", "upstream+carry"):
            lone = self.repository(fork=False, name=f"lone-{route[-5:]}")
            self.git("-C", str(lone), "config", "agents.route", route)
            self.git("-C", str(lone), "switch", "-c", "feature")
            for command in ("git commit -m x", "git push -u origin feature", "gh pr create"):
                reason = self.assert_deny(command, lone, "vcs: the configured route can't be applied")
                self.assertIn(f"agents.route is {route} but this repository has no upstream remote", reason)
            fork = self.repository(ahead=False, name=f"refless-{route[-5:]}")
            self.git("-C", str(fork), "config", "agents.route", route)
            self.git("-C", str(fork), "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
            self.git("-C", str(fork), "update-ref", "-d", "refs/remotes/upstream/main")
            reason = self.assert_deny("git commit -m x", fork, "vcs: the configured route can't be applied")
            self.assertIn("default branch of upstream", reason)
            self.assert_deny("gh pr create --repo upstream-owner/widget", fork, "can't be applied")
        # Without a configured route the same gap is not a violation.
        open_fork = self.repository(ahead=False, name="refless-open")
        self.git("-C", str(open_fork), "symbolic-ref", "-d", "refs/remotes/upstream/HEAD")
        self.git("-C", str(open_fork), "update-ref", "-d", "refs/remotes/upstream/main")
        self.assert_allow("git commit -m x", open_fork)
        self.assert_allow("gh pr create", open_fork)

    def test_pr_route_rebase_checks_the_branch_being_rebased_not_the_checked_out_one(self):
        work = self.pr_repository("pr-rebase-branch")
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("git rebase feature main", "git rebase -q feature main", "git rebase --onto origin/main feature main",
                        "git rebase --root main", "git rebase -s ours -X theirs feature main"):
            self.assert_deny(command, work, "so nothing is merged, cherry-picked, rebased")
        for command in ("git rebase main", "git rebase main feature", "git rebase origin/main feature",
                        "git rebase --onto origin/main main feature"):
            self.assert_allow(command, work)
        self.git("-C", str(work), "switch", "main")
        for command in ("git rebase main", "git rebase --onto main feature", "git rebase origin/main main",
                        "git rebase --root"):
            self.assert_deny(command, work, "so nothing is merged, cherry-picked, rebased")
        for command in ("git rebase main feature", "git rebase refs/heads/main refs/heads/feature",
                        "git rebase --onto origin/main main feature"):
            self.assert_allow(command, work)

    def test_gh_repo_inside_bundled_short_options_and_after_equals_is_read(self):
        work = self.pr_repository("pr-bundled")
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("gh pr create -fRother-owner/widget", "gh pr create -fR other-owner/widget",
                        "gh pr create -dfRother-owner/widget", "gh pr create -R=other-owner/widget",
                        "gh pr create -fR=other-owner/widget", "gh pr create -Rother-owner/widget",
                        'gh pr create -ft "a title" -Rother-owner/widget', "gh pr create --repo=other-owner/widget"):
            self.assert_deny(command, work, "not to other-owner/widget")
        for command in ("gh pr create -fRsolo-owner/widget", "gh pr create -R=solo-owner/widget",
                        "gh pr create -fR=solo-owner/widget", "gh pr create -fR solo-owner/widget",
                        'gh pr create -ft "other-owner/widget" -Rsolo-owner/widget',
                        'gh pr create -ft "-R other-owner/widget"'):
            self.assert_allow(command, work)
        fork = self.repository(ahead=False, name="bundled-fork")
        self.assert_allow("gh pr create -fRupstream-owner/widget", fork)
        self.assert_allow("gh pr create -R=upstream-owner/widget", fork)
        self.assert_deny("gh pr create -fRorigin-owner/widget", fork, "gh pr create --repo upstream-owner/widget")

    def test_pr_route_pr_creation_must_target_origin_from_a_branch(self):
        work = self.pr_repository("pr-target")
        self.assert_deny("gh pr create", work, "so open the pull request from a branch")
        self.assert_deny("gh pr create --fill", work, "git switch -c <branch>")
        self.assert_allow("gh pr create --head feature --base main", work)
        self.assert_allow("git switch -c feature && gh pr create", work)
        self.git("-C", str(work), "switch", "-c", "feature")
        for command in ("gh pr create", "gh pr create --repo solo-owner/widget", "gh -R solo-owner/widget pr create",
                        "gh pr create -R https://github.com/Solo-Owner/widget.git",
                        "GH_REPO=solo-owner/widget gh pr create", "export GH_REPO=solo-owner/widget && gh pr create",
                        "GH_REPO=other-owner/widget gh pr create --repo solo-owner/widget",
                        "export GH_REPO=other-owner/widget && unset GH_REPO && gh pr create"):
            self.assert_allow(command, work)
        for command in ("gh pr create --repo other-owner/widget", "gh pr create -R other-owner/widget",
                        "gh -R other-owner/widget pr create", "gh pr create --repo=other-owner/widget",
                        "GH_REPO=other-owner/widget gh pr create", "GH_REPO=other-owner/widget rtk gh pr create",
                        "export GH_REPO=other-owner/widget && gh pr create",
                        "GH_REPO=solo-owner/widget gh pr create --repo other-owner/widget"):
            reason = self.assert_deny(command, work, "vcs: solo-owner/widget integrates through pull requests, "
                                                     "so a PR goes to it, not to other-owner/widget.")
            self.assertIn("gh pr create", reason)
        with patch.dict(os.environ, {"GH_REPO": "other-owner/widget"}):
            self.assert_deny("gh pr create", work, "not to other-owner/widget")
            self.assert_allow("gh pr create --repo solo-owner/widget", work)

    def test_pr_route_pr_creation_honours_gh_repo_set_default(self):
        work = self.pr_repository("pr-default")
        self.git("-C", str(work), "switch", "-c", "feature")
        self.git("-C", str(work), "remote", "add", "upstream", "https://github.com/other-owner/widget.git")
        self.assert_allow("gh pr create --repo solo-owner/widget", work)
        self.git("-C", str(work), "config", "remote.origin.gh-resolved", "base")
        self.assert_allow("gh pr create", work)
        self.git("-C", str(work), "config", "--unset", "remote.origin.gh-resolved")
        self.git("-C", str(work), "config", "remote.upstream.gh-resolved", "base")
        self.assert_deny("gh pr create", work, "not to other-owner/widget.")
        self.assert_allow("gh pr create --repo solo-owner/widget", work)
        self.git("-C", str(work), "config", "remote.upstream.gh-resolved", "solo-owner/widget")
        self.assert_allow("gh pr create", work)
        self.git("-C", str(work), "config", "remote.upstream.gh-resolved", "third-owner/widget")
        self.assert_deny("gh pr create", work, "not to third-owner/widget.")

    def test_pr_route_with_several_github_remotes_and_no_gh_default_needs_an_explicit_repo(self):
        work = self.pr_repository("pr-several")
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assert_allow("gh pr create", work)
        self.git("-C", str(work), "remote", "add", "backup", "/srv/not-github.git")
        self.assert_allow("gh pr create", work)
        self.git("-C", str(work), "remote", "add", "mirror", "git@github.com:Solo-Owner/widget.git")
        self.assert_allow("gh pr create", work)
        self.git("-C", str(work), "remote", "add", "upstream", "https://github.com/other-owner/widget.git")
        reason = self.assert_deny("gh pr create --fill", work, "gh may pick another one")
        self.assertIn("gh pr create --repo solo-owner/widget", reason)
        for command in ("gh pr create --repo solo-owner/widget", "gh pr create -R solo-owner/widget",
                        "GH_REPO=solo-owner/widget gh pr create"):
            self.assert_allow(command, work)
        # A stale entry for a remote that no longer exists is not a gh default.
        self.git("-C", str(work), "config", "remote.ghost.gh-resolved", "third-owner/widget")
        self.assert_deny("gh pr create", work, "gh pr create --repo solo-owner/widget")
        self.assert_allow("gh pr create --repo solo-owner/widget", work)
        self.git("-C", str(work), "config", "remote.origin.gh-resolved", "base")
        self.assert_allow("gh pr create", work)

    def test_a_stale_gh_default_for_a_missing_remote_does_not_deny_a_pr_to_origin(self):
        work = self.pr_repository("pr-stale")
        self.git("-C", str(work), "switch", "-c", "feature")
        self.git("-C", str(work), "config", "remote.ghost.gh-resolved", "third-owner/widget")
        self.assert_allow("gh pr create", work)
        self.assert_allow("gh pr create --repo solo-owner/widget", work)

    def test_pr_route_requires_repository_local_config(self):
        work = self.repository(fork=False, name="global-pr")
        self.git("config", "--global", "agents.route", "pr")
        self.assert_allow("git commit -m x", work)
        self.assert_allow("git push origin main", work)
        self.assert_deny("gh pr create", work, "takes no PRs")
        self.git("-C", str(work), "config", "--local", "agents.route", "pr")
        self.assert_deny("git commit -m x", work, "integrates through pull requests")

    def test_unknown_login_allows_every_command(self):
        work = self.repository(fork=False, name="no-login")
        self.write_hosts_user(None)
        self.assert_allow("gh pr create", work)
        self.assert_allow("git push origin main", work)
        self.assert_allow("git push", work)
        self.assert_allow("git push upstream", work)

    def test_heredoc_bodies_are_not_commands(self):
        fork = self.repository(ahead=False, name="heredoc")
        self.git("-C", str(fork), "switch", "-c", "feature")
        self.assert_allow("git commit -F - <<EOF\ngit push origin main\nEOF", fork)
        self.assert_allow("cat > f <<'EOF'\ngit push upstream main\nEOF", fork)
        self.assert_allow("cat > f <<-'EOF'\n\tgit push upstream main\n\tEOF", fork)
        self.assert_allow("git commit -F - <<EOF\ngit push origin main", fork)
        self.assert_deny("git commit -F - <<EOF\nnote\nEOF\ngit push origin main", fork, CARRY)
        self.assert_deny('echo "<<" && git push origin main', fork, CARRY)

    def test_unknown_origin_default_allows_a_feature_push(self):
        fork = self.repository(ahead=False, name="no-default")
        self.git("-C", str(fork), "switch", "-c", "feature")
        upstream = fix_route.Route(
            "upstream", "config", "main", "upstream-owner/widget", "origin-owner/widget", (),
        )
        with patch.object(fix_route, "decide", return_value=upstream), \
                patch.object(fix_route, "remote_default", return_value=None):
            self.assert_allow("git push", fork)
            self.assert_allow("git push origin feature", fork)
            self.assert_allow("git push origin HEAD", fork)

    def test_dry_run_push_is_allowed(self):
        fork = self.repository(ahead=False, name="dry")
        for command in ("git push --dry-run origin main", "git push -n origin main",
                        "git push origin main --dry-run", "git push -nu origin main",
                        "git push --dry-run upstream"):
            self.assert_allow(command, fork)
        self.assert_deny("git push origin main", fork, CARRY)

    def test_git_dir_and_pushd_make_the_directory_unknown(self):
        fork = self.repository(ahead=False, name="located")
        parent = fork.parent
        for command in ("GIT_DIR=/x git push origin main",
                        "GIT_WORK_TREE= git push upstream",
                        "GIT_WORK_TREE=/x git push origin main",
                        "FOO=bar GIT_DIR=/x git push origin main",
                        "pushd /x && git push origin main",
                        "pushd /x && git push upstream",
                        "popd && git push origin main",
                        "GIT_DIR=/x rtk git push origin main",
                        "rtk GIT_DIR=/tmp git push upstream"):
            self.assert_allow(command, fork)
        self.assert_deny("cd located && git push origin main", parent, CARRY)
        self.assert_deny("FOO=bar git push origin main", fork, CARRY)

    def test_host_owner_repo_counts_as_upstream(self):
        fork = self.repository(ahead=False, name="host-form")
        self.assert_allow("gh pr create --repo github.com/upstream-owner/widget", fork)
        self.assert_allow("gh pr create --repo https://github.com/upstream-owner/widget", fork)
        self.assert_deny("gh pr create --repo github.com/origin-owner/widget", fork,
                         "gh pr create --repo upstream-owner/widget")

    def test_explicit_direct_config_allows_an_upstream_push(self):
        fork = self.repository(ahead=False, name="forced-direct")
        self.assert_deny("git push upstream main", fork, UPSTREAM_PUSH)
        self.git("-C", str(fork), "config", "agents.route", "direct")
        self.assert_allow("git push upstream", fork)
        self.assert_allow("git push upstream main", fork)
        self.assert_deny("gh pr create", fork, "takes no PRs")
        with patch.object(fix_route, "decide", side_effect=RuntimeError("boom")):
            self.assert_allow("git push upstream", fork)

    def test_bare_push_respects_remote_push_default(self):
        fork = self.repository(ahead=False, name="push-default")
        self.git("-C", str(fork), "switch", "-c", "feature")
        self.git("-C", str(fork), "config", "remote.pushDefault", "upstream")
        self.assert_deny("git push", fork, UPSTREAM_PUSH)
        self.git("-C", str(fork), "config", "branch.feature.pushRemote", "origin")
        self.assert_allow("git push", fork)
        self.git("-C", str(fork), "switch", "main")
        self.git("-C", str(fork), "remote", "add", "other", "https://github.com/other/widget.git")
        self.git("-C", str(fork), "config", "remote.pushDefault", "other")
        self.assert_allow("git push", fork)

    def test_unrelated_commands_do_not_spawn_git(self):
        with patch.object(fix_route, "run") as run:
            self.assert_allow("ls -la", self.root)
            self.assert_allow('echo "git push upstream"', self.root)
            self.assert_allow('git log --grep "push the branch"', self.root)
            self.assert_allow('git log --grep "commit the branch"', self.root)
            self.assert_allow('git push "', self.root)
            run.assert_not_called()


    def test_commit_on_a_fork_default_branch_is_denied_with_the_workflow(self):
        fork = self.repository(ahead=False, name="commit-fork")
        carry = self.repository(ahead=True, name="commit-carry")
        direct = self.repository(fork=False, name="commit-direct")
        reason = self.assert_deny('git commit -m "Fix it"', fork, "vcs: this is a fork of upstream-owner/widget")
        self.assertIn("git switch -c <branch> upstream/main", reason)
        self.assertIn("gh pr create --repo upstream-owner/widget", reason)
        self.assertIn("ask the user whether the fork should carry it", reason)
        reason = self.assert_deny("git commit -am x", carry, "gh pr create --repo upstream-owner/widget")
        self.assertIn("git merge <branch> && git push origin main", reason)
        self.assert_deny("git -C commit-fork commit -m x", fork.parent, "this is a fork")
        self.assert_deny("cd commit-fork && rtk git commit --amend --no-edit", fork.parent, "this is a fork")
        for command in ("git commit --dry-run -m x", "git commit -h", "git commit-tree HEAD^{tree}",
                        "GIT_DIR=/x git commit -m x", 'echo "git commit"'):
            self.assert_allow(command, fork)
        self.assert_allow("git commit -m x", direct)
        self.git("-C", str(fork), "switch", "-c", "feature")
        self.assert_allow("git commit -m x", fork)

    def test_commit_during_a_merge_or_rebase_is_allowed(self):
        fork = self.repository(ahead=False, name="commit-merge")
        git_dir = Path(self.git("-C", str(fork), "rev-parse", "--absolute-git-dir").stdout.strip())
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            path = git_dir / name
            if name.startswith("rebase"):
                path.mkdir()
            else:
                path.write_text("0" * 40 + "\n", encoding="utf-8")
            self.assert_allow("git commit --no-edit", fork)
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()
        self.assert_deny("git commit --no-edit", fork, "this is a fork")

    def test_commit_on_someone_elses_default_branch_is_denied(self):
        work = self.repository(fork=False, name="commit-theirs")
        self.write_hosts_user("other-person")
        reason = self.assert_deny("git commit -m x", work, "vcs: solo-owner/widget isn't the user's")
        self.assertIn("git switch -c <branch>", reason)
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assert_allow("git commit -m x", work)
        self.write_hosts_user(None)
        self.git("-C", str(work), "switch", "main")
        self.assert_allow("git commit -m x", work)

    def post(self, command, cwd, response):
        return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "cwd": str(cwd),
                "tool_input": {"command": command}, "tool_response": response}

    def test_an_opened_upstream_pr_reminds_about_carrying(self):
        fork = self.repository(ahead=False, name="remind-fork")
        carry = self.repository(ahead=True, name="remind-carry")
        direct = self.repository(fork=False, name="remind-direct")
        created = "gh pr create --repo upstream-owner/widget --fill"
        url = "https://github.com/upstream-owner/widget/pull/7\n"
        for response in ({"stdout": url, "stderr": "", "interrupted": False}, url):
            context = vcs_guard.remind(self.post(created, carry, response))
            specific = context["hookSpecificOutput"]
            self.assertEqual(specific["hookEventName"], "PostToolUse")
            self.assertIn("git switch main && git merge <this branch> && git push origin main",
                          specific["additionalContext"])
        context = vcs_guard.remind(self.post(created, fork, {"stdout": url}))
        self.assertIn("Ask the user whether the fork should carry it",
                      context["hookSpecificOutput"]["additionalContext"])
        failed = {"stdout": "", "stderr": "GraphQL: rate limit exceeded"}
        self.assertIsNone(vcs_guard.remind(self.post(created, carry, failed)))
        self.assertIsNone(vcs_guard.remind(self.post("git status", carry, {"stdout": url})))
        self.assertIsNone(vcs_guard.remind(self.post(created, direct, {"stdout": url})))
        other = "https://github.com/origin-owner/widget/pull/3"
        self.assertIsNone(vcs_guard.remind(self.post("gh pr create --repo origin-owner/widget", carry, other)))
        with patch.object(behavior, "design_hook") as design:
            for provider in ("claude", "codex"):
                output = native.dispatch(provider, self.post(created, carry, {"stdout": url}))
                self.assertIn("additionalContext", output["hookSpecificOutput"])
                self.assertEqual(native.dispatch(provider, self.post("ls", carry, "")), {})
            design.assert_not_called()

    def test_bash_post_tool_use_is_registered_for_both_providers(self):
        import register
        for provider in ("claude", "codex"):
            groups = register.handlers(Path.home(), provider)["PostToolUse"]
            self.assertEqual([group["matcher"] for group in groups], ["^(Edit|Write|apply_patch)$", "^Bash$"])


    def test_a_branch_switch_earlier_in_the_script_makes_the_branch_unknown(self):
        fork = self.repository(ahead=False, name="chain-fork")
        work = self.repository(fork=False, name="chain-theirs")
        for command in ("git fetch upstream && git switch -c fix upstream/main && git commit -am x",
                        "git checkout -b fix && git add f && git commit -m x",
                        "git switch -c fix && git push -u origin HEAD",
                        "git switch -c fix && git push",
                        "git stash && git commit -m x"):
            self.assert_allow(command, fork)
        self.assert_deny("git switch -c fix && git push origin main", fork, CARRY)
        self.assert_deny("git status && git commit -m x", fork, "this is a fork")
        self.write_hosts_user("other-person")
        self.assert_allow("git switch -c fix && git commit -m x && git push -u origin HEAD", work)

    def test_messages_name_the_fork_default_branch(self):
        fork = self.repository(ahead=False, name="patched-fork")
        self.git("-C", str(fork), "branch", "-m", "main", "patched")
        self.git("-C", str(fork), "update-ref", "refs/remotes/origin/patched", "HEAD")
        self.git("-C", str(fork), "update-ref", "-d", "refs/remotes/origin/main")
        self.git("-C", str(fork), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/patched")
        self.git("-C", str(fork), "config", "agents.route", "upstream+carry")
        reason = self.assert_deny("git commit -m x", fork, "don't commit on the fork's patched")
        self.assertIn("upstream/main", reason)
        self.assertIn("git switch patched && git merge <branch> && git push origin patched", reason)
        url = "https://github.com/upstream-owner/widget/pull/9"
        context = vcs_guard.remind(self.post("gh pr create --repo upstream-owner/widget", fork, url))
        self.assertIn("git push origin patched", context["hookSpecificOutput"]["additionalContext"])

    def test_squash_merge_and_message_values(self):
        fork = self.repository(ahead=False, name="squash")
        git_dir = Path(self.git("-C", str(fork), "rev-parse", "--absolute-git-dir").stdout.strip())
        (git_dir / "SQUASH_MSG").write_text("squashed\n", encoding="utf-8")
        self.assert_allow("git commit -m x", fork)
        (git_dir / "SQUASH_MSG").unlink()
        self.assert_deny("git commit -m --dry-run", fork, "this is a fork")
        self.assert_deny("git commit -m -h", fork, "this is a fork")
        self.assert_allow("git commit -m x --dry-run", fork)

    def test_reminder_edge_cases(self):
        fork = self.repository(ahead=False, name="remind-edge")
        created = "gh pr create --repo upstream-owner/widget"
        exists = {"stderr": "a pull request for branch \"fix\" into branch \"main\" already exists:\n"
                            "https://github.com/upstream-owner/widget/pull/7"}
        self.assertIsNone(vcs_guard.remind(self.post(created, fork, exists)))
        upper = "https://github.com/Upstream-Owner/Widget/pull/7"
        self.assertIsNotNone(vcs_guard.remind(self.post(created, fork, upper)))
        self.assertIsNotNone(vcs_guard.remind(self.post(f"cd remind-edge && {created}", fork, upper)))
        self.assertIsNotNone(vcs_guard.remind(self.post(f"cd remind-edge && {created}", fork.parent, upper)))
        self.git("-C", str(fork), "config", "agents.route", "upstream")
        self.assertIsNone(vcs_guard.remind(self.post(created, fork, upper)))

    def test_quoted_and_escaped_operators_stay_literal_words(self):
        base = Path("/tmp")
        self.assertEqual(vcs_guard.parse_script("echo ';' rbw get secret", base),
                         [(base, ["echo", ";", "rbw", "get", "secret"])])
        self.assertEqual(vcs_guard.parse_script('echo ";" rbw get secret', base),
                         [(base, ["echo", ";", "rbw", "get", "secret"])])
        self.assertEqual(vcs_guard.parse_script(r"echo \; rbw get secret", base),
                         [(base, ["echo", ";", "rbw", "get", "secret"])])
        self.assertEqual(vcs_guard.parse_script('echo "&&" "||" "|" ">"', base),
                         [(base, ["echo", "&&", "||", "|", ">"])])
        self.assertEqual(vcs_guard.parse_script('echo "" && git status', base),
                         [(base, ["echo", ""]), (base, ["git", "status"])])

    def test_gh_help_opens_nothing(self):
        direct = self.repository(fork=False, name="help")
        for command in ("gh pr create --help", "gh pr create -h", "gh pr reopen --help", "gh pr reopen 7 -h",
                        "gh -R solo-owner/widget pr create --help"):
            with self.subTest(command=command):
                self.assertIsNone(vcs_guard.guard(self.payload(command, direct)))
        # A help word that is an option's value is not help.
        self.assertIsNotNone(vcs_guard.guard(self.payload("gh pr create --title --help", direct)))


T3_PR_CREATE = "mcp__t3-code__pull_request_create"
T3_PR_UPDATE = "mcp__t3-code__pull_request_update"
REOPEN = {"state": "open"}


class PullRequestFixture(test_fix_route.RepoFixture):
    """Shell ``gh`` payloads and the reason the guard denies one with."""

    def setUp(self):
        super().setUp()
        # T3's task folders live under its home; the user's own must never be read.
        self.t3_home = self.root / "t3-home"
        home = patch.dict(os.environ, {"T3CODE_HOME": str(self.t3_home)})
        home.start()
        self.addCleanup(home.stop)
        # A loaded machine must not turn a slow git call into an allowed call.
        budget = patch.object(t3_folders, "BUDGET_SECONDS", 60.0)
        budget.start()
        self.addCleanup(budget.stop)

    def gh(self, cwd, command="gh pr create"):
        return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": str(cwd),
                "tool_input": {"command": command}}

    def reason(self, payload):
        decision = vcs_guard.guard(payload)
        self.assertIsNotNone(decision, payload)
        self.assertEqual(decision["hookSpecificOutput"]["permissionDecision"], "deny")
        return decision["hookSpecificOutput"]["permissionDecisionReason"]


class T3PullRequestToolTests(PullRequestFixture, unittest.TestCase):
    """T3's pull_request_create gets the decision ``gh pr create`` gets, so it can't route around it."""

    def tool(self, cwd, arguments=None, name=T3_PR_CREATE):
        return {"hook_event_name": "PreToolUse", "tool_name": name, "cwd": str(cwd),
                "tool_input": {"title": "t", "body": "b", **(arguments or {})}}

    def assert_same_deny(self, cwd, payload):
        gh = self.reason(self.gh(cwd))
        self.assertEqual(self.reason(payload), gh)
        return gh

    def test_direct_route_denies_the_tool_with_the_gh_message(self):
        direct = self.repository(fork=False, name="direct")
        reason = self.assert_same_deny(direct, self.tool(direct))
        self.assertIn("solo-owner/widget is the user's own and takes no PRs", reason)
        for name in ("mcp__t3_code__pull_request_create", "mcp__t3-code-direct__pull_request_create",
                     "mcp__t3_code_direct__pull_request_create",
                     "mcp_t3-code_pull_request_create", "t3-code__pull_request_create"):
            with self.subTest(name=name):
                self.assert_same_deny(direct, self.tool(direct, name=name))
        for arguments in ({"head": "feature"}, {"draft": True, "private": True, "base": "main"}):
            with self.subTest(arguments=arguments):
                self.assert_same_deny(direct, self.tool(direct, arguments))

    def test_direct_route_denies_the_tool_through_the_deferred_tool_dispatcher(self):
        direct = self.repository(fork=False, name="dispatch")
        arguments = {"title": "t", "body": "b"}
        for wrapper in ("mcp__t3-code__tool_call", "mcp__t3_code__tool_call"):
            for inner in ({"tool_name": "t3-code__pull_request_create", "tool_input": json.dumps(arguments)},
                          {"name": "pull_request_create", "arguments": arguments},
                          {"tool_name": "mcp__t3-code__pull_request_create", "tool_input": arguments},
                          {"name": " pull_request_create\n", "arguments": arguments}):
                with self.subTest(wrapper=wrapper, inner=inner):
                    payload = {"hook_event_name": "PreToolUse", "tool_name": wrapper, "cwd": str(direct),
                               "tool_input": inner}
                    self.assert_same_deny(direct, payload)
        for inner in ({"tool_name": "t3-code__pull_request_read", "tool_input": "{}"},
                      {"tool_name": "t3-code__preview_open", "tool_input": "{}"},
                      {"tool_name": "t3-code__pull_request_create", "tool_input": "{not json"}):
            with self.subTest(inner=inner):
                payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__t3-code__tool_call",
                           "cwd": str(direct), "tool_input": inner}
                self.assertIsNone(vcs_guard.guard(payload))

    def test_pr_route_allows_the_tool_from_a_branch_and_denies_it_on_the_default_branch(self):
        work = self.repository(fork=False, name="own-pr")
        self.git("-C", str(work), "config", "agents.route", "pr")
        reason = self.assert_same_deny(work, self.tool(work))
        self.assertIn("open the pull request from a branch", reason)
        # A branch from another worktree is the PR's head, as with gh pr create --head.
        self.assertIsNone(vcs_guard.guard(self.gh(work, "gh pr create --head feature")))
        self.assertIsNone(vcs_guard.guard(self.tool(work, {"head": "feature"})))
        self.assertIsNone(vcs_guard.guard(self.gh(work, "gh pr create --head someone:main")))
        self.assertIsNone(vcs_guard.guard(self.tool(work, {"head": "someone:main"})))
        # Naming the default branch as the head is opening the PR from it.
        for head in ("main", "solo-owner:main", "Solo-Owner:main"):
            with self.subTest(head=head):
                reason = self.reason(self.gh(work, f"gh pr create --head {head}"))
                self.assertIn("open the pull request from a branch", reason)
                self.assertEqual(self.reason(self.tool(work, {"head": head})), reason)
        self.assertEqual(self.reason(self.tool(work, {"head": " main "})), reason)
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assertIsNone(vcs_guard.guard(self.gh(work)))
        self.assertIsNone(vcs_guard.guard(self.tool(work)))
        self.assertIsNone(vcs_guard.guard(self.tool(work, {"draft": True, "base": "main"})))
        # The hook's GH_REPO is not T3's: it steers gh, not the tool.
        with patch.dict(os.environ, {"GH_REPO": "someone/else"}):
            self.assertIsNotNone(vcs_guard.guard(self.gh(work)))
            self.assertIsNone(vcs_guard.guard(self.tool(work)))
        # gh's recorded default is a repository-level choice, so it is honoured for both.
        self.git("-C", str(work), "remote", "add", "other", "https://github.com/someone/else.git")
        self.git("-C", str(work), "config", "remote.other.gh-resolved", "base")
        self.assert_same_deny(work, self.tool(work))

    def test_fork_routes_send_the_pr_to_upstream_with_gh(self):
        fork = self.repository(ahead=False, name="fork")
        carry = self.repository(ahead=True, name="carry")
        for work in (fork, carry):
            with self.subTest(work=work.name):
                reason = self.assert_same_deny(work, self.tool(work))
                self.assertIn("gh pr create --repo upstream-owner/widget", reason)

    def test_routes_that_allow_gh_allow_the_tool(self):
        external = self.repository(fork=False, name="theirs")
        self.write_hosts_user("other-person")
        self.assertIsNone(vcs_guard.guard(self.gh(external)))
        self.assertIsNone(vcs_guard.guard(self.tool(external)))
        self.assertIsNone(vcs_guard.guard(self.tool(self.root)))

    def test_a_route_that_cannot_be_applied_denies_the_tool(self):
        work = self.repository(fork=False, name="broken")
        self.git("-C", str(work), "config", "agents.route", "sideways")
        self.assertIn("agents.route must be", self.assert_same_deny(work, self.tool(work)))
        self.git("-C", str(work), "config", "agents.route", "pr")
        self.git("-C", str(work), "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.assertIn("default branch of origin is unknown", self.assert_same_deny(work, self.tool(work)))

    def test_another_environment_is_still_judged_here(self):
        direct = self.repository(fork=False, name="elsewhere-env")
        # An environment id must not become a way around the route.
        for environment in ("env-remote", ""):
            with self.subTest(environment=environment):
                self.assert_same_deny(direct, self.tool(direct, {"environmentId": environment}))

    def test_a_folder_that_is_not_a_repository_is_judged_by_its_only_repository(self):
        # T3 opens the PR of a project folder that is not a repository from the one repository in it.
        project = self.root / "project"
        project.mkdir()
        # The fixture's seed clone is a repository too, so each one moves into the project alone.
        direct = self.repository(fork=False, name="only").rename(project / "only")
        (project / "notes").mkdir()
        # T3 counts none of these, so neither does the guard.
        for skipped in (".tooling", "node_modules"):
            (project / skipped / ".git").mkdir(parents=True)
        outside = self.root / "outside"
        (outside / ".git").mkdir(parents=True)
        (project / "linked").symlink_to(outside)
        self.assertEqual(self.reason(self.tool(project)), self.reason(self.gh(direct)))
        # With several, T3 refuses to pick one, so the call is left to it.
        self.repository(fork=False, name="second").rename(project / "second")
        self.assertIsNone(vcs_guard.guard(self.tool(project)))
        empty = self.root / "empty"
        empty.mkdir()
        self.assertIsNone(vcs_guard.guard(self.tool(empty)))
        self.assertIsNone(vcs_guard.guard(self.tool(self.root / "missing")))

    def test_other_tools_are_left_alone(self):
        direct = self.repository(fork=False, name="elsewhere")
        for name in ("mcp__t3-code__pull_request_read", "mcp__t3-code__pull_request_merge",
                     "mcp__other__pull_request_create", "Edit"):
            with self.subTest(name=name):
                self.assertIsNone(vcs_guard.guard(self.tool(direct, name=name)))
        post = {**self.tool(direct), "hook_event_name": "PostToolUse"}
        self.assertIsNone(vcs_guard.guard(post))
        self.assertIsNone(vcs_guard.guard({**self.tool(direct), "tool_input": "not a dict"}))

    def test_every_provider_dispatches_the_tool_to_the_guard(self):
        direct = self.repository(fork=False, name="providers")
        expected = self.reason(self.gh(direct))
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                decision = native.dispatch(provider, self.tool(direct))
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
        antigravity = {"conversationId": "c", "cwd": str(direct), "hookEventName": "PreToolUse",
                       "workspacePaths": [str(direct)],
                       "toolCall": {"id": "call_1", "name": "mcp_t3-code_pull_request_create",
                                    "args": {"title": "t", "body": "b"}}}
        self.assertEqual(native.dispatch("antigravity", antigravity), {"decision": "deny", "reason": expected})
        grok = {"hookEventName": "pre_tool_use", "hook_event_name": "PreToolUse", "sessionId": "s",
                "session_id": "s", "cwd": str(direct), "toolName": "t3-code__pull_request_create",
                "tool_name": "t3-code__pull_request_create", "toolInput": {"title": "t", "body": "b"},
                "tool_input": {"title": "t", "body": "b"}, "toolInputTruncated": False}
        decision = native.dispatch("grok", grok)
        self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
        # Grok nests a deferred tool's arguments one level down.
        nested = {"tool_name": "t3-code__pull_request_create", "tool_input": {"title": "t", "body": "b"}}
        decision = native.dispatch("grok", {**grok, "toolInput": nested, "tool_input": nested})
        self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)


class T3FolderTests(PullRequestFixture, unittest.TestCase):
    """The repository the guard judges for T3's PR tools is the one T3 opens the PR from.

    Pinned to ``t3_folders.T3_SOURCE``; the module lists the T3 code it mirrors."""

    def tool(self, cwd, name=T3_PR_CREATE):
        return {"hook_event_name": "PreToolUse", "tool_name": name, "cwd": str(cwd),
                "tool_input": {"title": "t", "body": "b"}}

    def project(self, name="project"):
        folder = self.root / name
        folder.mkdir()
        return folder

    def place(self, name, folder, *, route=None):
        """A direct repository (or one with ``route``) moved to ``folder``; its seed clone stays outside."""
        work = self.repository(fork=False, name=name)
        folder.parent.mkdir(parents=True, exist_ok=True)
        work = work.rename(folder)
        if route is not None:
            self.git("-C", str(work), "config", "agents.route", route)
        return work

    def test_a_repository_two_folders_deep_is_judged_and_a_third_level_is_not(self):
        project = self.project()
        direct = self.place("deep", project / "src" / "deep")
        self.assertEqual(self.reason(self.tool(project)), self.reason(self.gh(direct)))
        update = {**self.tool(project, T3_PR_UPDATE), "tool_input": REOPEN}
        self.assertEqual(self.reason(update), self.reason(self.gh(direct, "gh pr reopen 1")))
        # T3 looks into a plain folder once, so a third level is not its repository.
        other = self.project("deeper")
        self.place("third", other / "a" / "b" / "third")
        self.assertIsNone(vcs_guard.guard(self.tool(other)))
        # A repository that takes PRs, two deep and on a branch, keeps its PR.
        pr = self.project("pr-project")
        work = self.place("deep-pr", pr / "packages" / "deep-pr", route="pr")
        self.git("-C", str(work), "switch", "-c", "feature")
        self.assertIsNone(vcs_guard.guard(self.tool(pr)))

    def test_repositories_t3_json_ignores_are_set_aside(self):
        project = self.project()
        direct = self.place("kept", project / "kept")
        self.place("big", project / "vendor" / "big", route="pr")
        # Two repositories: T3 refuses to pick one.
        self.assertIsNone(vcs_guard.guard(self.tool(project)))
        # t3.json is lenient JSON, as T3 reads it.
        (project / "t3.json").write_text(
            '{\n  // vendored\n  "ignoreRepositories": ["vendor/big",],\n}\n', encoding="utf-8")
        self.assertEqual(self.reason(self.tool(project)), self.reason(self.gh(direct)))
        # Ignoring the folder itself, or a parent of it, leaves T3 nothing to find.
        for entry in (".", ".."):
            with self.subTest(entry=entry):
                (project / "t3.json").write_text(json.dumps({"ignoreRepositories": [entry]}), encoding="utf-8")
                self.assertIsNone(vcs_guard.guard(self.tool(project)))

    def test_a_worktree_beside_its_repository_is_set_aside(self):
        project = self.project()
        direct = self.place("main-checkout", project / "main-checkout")
        self.git("-C", str(direct), "worktree", "add", "-q", "-b", "side", str(project / "side"))
        self.assertEqual(self.reason(self.tool(project)), self.reason(self.gh(direct)))

    def test_a_task_folder_is_judged_by_its_only_checkout(self):
        # T3 makes a task folder at <worktrees>/<anchor>/<name> and records worktrees of the project's
        # checkouts in it, as deep as they sit below the anchor.
        direct = self.place("checkout", self.root / "projects" / "checkout")
        task = self.t3_home / "worktrees" / "projects" / "feature-0123456789abcdef"
        self.git("-C", str(direct), "worktree", "add", "-q", "-b", "task", str(task / "group" / "checkout"))
        self.assertEqual(self.reason(self.tool(task)), self.reason(self.gh(task / "group" / "checkout")))
        # The thread may sit in a folder below the root, with the PR's worktree beside it.
        (task / "app").mkdir()
        self.assertEqual(self.reason(self.tool(task / "app")), self.reason(self.gh(task / "group" / "checkout")))
        # With two, T3 refuses to pick one, wherever the second one sits.
        second = self.place("second", self.root / "projects" / "second")
        self.git("-C", str(second), "worktree", "add", "-q", "-b", "task", str(task / "app" / "second"))
        self.assertIsNone(vcs_guard.guard(self.tool(task)))
        self.assertIsNone(vcs_guard.guard(self.tool(task / "app")))

    def test_a_task_folder_under_the_configured_worktree_folder_is_one_too(self):
        configured = self.root / "my-worktrees"
        (self.t3_home / "userdata").mkdir(parents=True)
        (self.t3_home / "userdata" / "settings.json").write_text(
            json.dumps({"worktreesDirectory": str(configured)}), encoding="utf-8")
        direct = self.place("configured", self.root / "projects" / "configured")
        task = configured / "projects" / "feature-0123456789abcdef"
        self.git("-C", str(direct), "worktree", "add", "-q", "-b", "task", str(task / "configured"))
        self.assertEqual(self.reason(self.tool(task)), self.reason(self.gh(task / "configured")))

    def test_a_project_folder_does_not_count_a_worktree_of_another_repository(self):
        # Outside a task folder T3 takes only repositories with their own history.
        direct = self.place("elsewhere", self.root / "elsewhere")
        project = self.project()
        self.git("-C", str(direct), "worktree", "add", "-q", "-b", "linked", str(project / "linked"))
        self.assertIsNone(vcs_guard.guard(self.tool(project)))

    def test_a_code_workspace_lists_repositories_inside_the_folder_only(self):
        project = self.project()
        direct = self.place("listed", project / "a" / "b" / "listed")
        outside = self.place("outside", self.root / "elsewhere" / "outside")
        (project / "x.code-workspace").write_text(json.dumps({"folders": [
            {"path": "a/b/listed"}, {"path": str(outside)}]}), encoding="utf-8")
        self.assertEqual(self.reason(self.tool(project)), self.reason(self.gh(direct)))

    def test_claude_tools_are_judged_where_the_session_started_and_shell_commands_where_it_is(self):
        # T3 opens the PR in the thread's folder, where it started the agent, wherever the agent cd'd since.
        thread = self.place("thread-direct", self.root / "thread-direct")
        visited = self.place("visited-pr", self.root / "visited-pr", route="pr")
        self.git("-C", str(visited), "switch", "-c", "feature")
        expected = self.reason(self.gh(thread))
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(thread)}):
            decision = native.dispatch("claude", self.tool(visited))
            self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
            # A shell command runs where the agent is.
            self.assertIsNone(vcs_guard.guard(self.gh(visited)))
            self.assertEqual(native.dispatch("claude", self.gh(visited)), {})
        with patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": str(visited)}):
            self.assertEqual(native.dispatch("claude", self.tool(thread)), {})
            # Codex reports its session folder as cwd and never sets this variable.
            decision = native.dispatch("codex", self.tool(thread))
            self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
        for unusable in ("", "relative/dir"):
            with self.subTest(unusable=unusable), patch.dict(os.environ, {"CLAUDE_PROJECT_DIR": unusable}):
                decision = native.dispatch("claude", self.tool(thread))
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)


class ReopenTests(PullRequestFixture, unittest.TestCase):
    """Reopening a closed PR puts it in front of reviewers again, so it gets ``gh pr create``'s decision."""

    def update(self, cwd, arguments=None, name=T3_PR_UPDATE):
        return {"hook_event_name": "PreToolUse", "tool_name": name, "cwd": str(cwd),
                "tool_input": dict(arguments or {})}

    def test_direct_route_denies_a_reopen_with_the_gh_pr_create_message(self):
        direct = self.repository(fork=False, name="reopen-direct")
        reason = self.reason(self.gh(direct))
        self.assertIn("takes no PRs", reason)
        for command in ("gh pr reopen 7", "gh pr reopen", "gh pr reopen 7 --comment 'back again'",
                        "gh pr reopen -c 'back again' 7", "gh pr reopen feature",
                        "gh pr reopen https://github.com/solo-owner/widget/pull/7",
                        "gh pr reopen 7 -R solo-owner/widget", "gh -R solo-owner/widget pr reopen 7",
                        "cd . && gh pr reopen 7",
                        # A comment is not the selector, even when it is another repository's PR URL.
                        "gh pr reopen -c https://github.com/someone/else/pull/1 7",
                        "gh pr reopen --comment=https://github.com/someone/else/pull/1 7"):
            with self.subTest(command=command):
                self.assertEqual(self.reason(self.gh(direct, command)), reason)
        for name in (T3_PR_UPDATE, "mcp__t3_code__pull_request_update", "mcp__t3-code-direct__pull_request_update",
                     "mcp_t3-code_pull_request_update", "t3-code__pull_request_update"):
            with self.subTest(name=name):
                self.assertEqual(self.reason(self.update(direct, REOPEN, name=name)), reason)
        for arguments in ({**REOPEN, "number": 7}, {**REOPEN, "title": "again"}, {"state": " Open "},
                          {**REOPEN, "repository": "solo-owner/widget"}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.reason(self.update(direct, arguments)), reason)
        for wrapper_input in ({"name": "pull_request_update", "arguments": REOPEN},
                              {"tool_name": "t3-code__pull_request_update", "tool_input": json.dumps(REOPEN)},
                              {"tool_name": "mcp__t3-code__pull_request_update", "tool_input": REOPEN}):
            with self.subTest(dispatched=wrapper_input):
                payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__t3-code__tool_call",
                           "cwd": str(direct), "tool_input": wrapper_input}
                self.assertEqual(self.reason(payload), reason)

    def test_direct_route_allows_every_other_pull_request_change(self):
        direct = self.repository(fork=False, name="reopen-edit")
        for arguments in ({"title": "t"}, {"state": "closed"}, {"ready": True}, {"ready": False},
                          {"body": "b", "addLabels": ["x"]}, {"number": 7}, {}, {"state": None},
                          {"state": ["open"]}):
            with self.subTest(arguments=arguments):
                self.assertIsNone(vcs_guard.guard(self.update(direct, arguments)))
        dispatched = {"hook_event_name": "PreToolUse", "tool_name": "mcp__t3-code__tool_call", "cwd": str(direct),
                      "tool_input": {"name": "pull_request_update", "arguments": {"state": "closed"}}}
        self.assertIsNone(vcs_guard.guard(dispatched))
        for command in ("gh pr close 7", "gh pr edit 7 --title x", "gh pr ready 7", "gh pr view 7",
                        "gh pr list --state closed", "echo reopen", "gh pr comment 7 --body reopen"):
            with self.subTest(command=command):
                self.assertIsNone(vcs_guard.guard(self.gh(direct, command)))

    def test_pr_route_allows_every_reopen(self):
        work = self.repository(fork=False, name="reopen-pr")
        self.git("-C", str(work), "config", "agents.route", "pr")
        # A reopen pushes nothing, so the checked-out default branch is not its head.
        self.assertIsNotNone(vcs_guard.guard(self.gh(work)))
        # Several GitHub remotes leave gh pr create's base to gh; a reopen names its PR.
        self.git("-C", str(work), "remote", "add", "other", "https://github.com/someone/else.git")
        for command in ("gh pr reopen 7", "gh pr reopen https://github.com/solo-owner/widget/pull/7",
                        "gh pr reopen 7 --repo someone/else", "gh pr reopen https://github.com/someone/else/pull/7"):
            with self.subTest(command=command):
                self.assertIsNone(vcs_guard.guard(self.gh(work, command)))
        for repository in (None, "solo-owner/widget", "someone/else"):
            with self.subTest(repository=repository):
                arguments = {**REOPEN, "repository": repository} if repository else REOPEN
                self.assertIsNone(vcs_guard.guard(self.update(work, arguments)))
        # Without origin's default branch, gh pr create is denied, but a reopen has no head to check.
        self.git("-C", str(work), "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.assertIn("default branch of origin is unknown", self.reason(self.gh(work)))
        self.assertIsNone(vcs_guard.guard(self.gh(work, "gh pr reopen 7")))
        self.assertIsNone(vcs_guard.guard(self.update(work, REOPEN)))

    def test_direct_route_allows_a_reopen_on_another_repository(self):
        direct = self.repository(fork=False, name="reopen-other")
        for configured in (False, True):
            if configured:
                self.git("-C", str(direct), "config", "agents.route", "direct")
            with self.subTest(configured=configured):
                reason = self.reason(self.gh(direct))
                for command in ("gh pr reopen 7 --repo someone/else",
                                "gh pr reopen https://github.com/someone/else/pull/7",
                                # gh takes the repository from a URL over --repo.
                                "gh pr reopen https://github.com/someone/else/pull/7 -R solo-owner/widget"):
                    with self.subTest(command=command):
                        self.assertIsNone(vcs_guard.guard(self.gh(direct, command)))
                self.assertIsNone(vcs_guard.guard(self.update(direct, {**REOPEN, "repository": "someone/else"})))
                # Any spelling of origin is still this repository's PR, and gh ignores an empty --repo.
                for command in ("gh pr reopen 7 --repo ''", "gh pr reopen 7 --repo=", "gh pr reopen 7 -R ' '",
                                "gh pr reopen 7 -R someone/else --repo ''",
                                "gh pr reopen https://github.com/solo-owner/widget/pull/7 -R someone/else",
                                "gh pr reopen 7 --repo github.com/Solo-Owner/Widget",
                                "gh pr reopen HTTPS://GITHUB.COM/solo-owner/widget/pull/7/files"):
                    with self.subTest(command=command):
                        self.assertEqual(self.reason(self.gh(direct, command)), reason)
                self.assertEqual(self.reason(self.update(direct, {**REOPEN, "repository": "Solo-Owner/widget"})),
                                 reason)

    def test_fork_routes_reopen_only_on_upstream(self):
        for ahead in (False, True):
            work = self.repository(ahead=ahead, name=f"reopen-fork-{ahead}")
            with self.subTest(carry=ahead):
                reason = self.reason(self.gh(work))
                self.assertIn("gh pr create --repo upstream-owner/widget", reason)
                self.assertEqual(self.reason(self.gh(work, "gh pr reopen 7")), reason)
                self.assertEqual(self.reason(self.update(work, REOPEN)), reason)
                self.assertIsNone(vcs_guard.guard(self.gh(work, "gh pr reopen 7 --repo upstream-owner/widget")))
                self.assertIsNone(vcs_guard.guard(
                    self.gh(work, "gh pr reopen https://github.com/upstream-owner/widget/pull/7")))
                self.assertIsNone(vcs_guard.guard(
                    self.update(work, {**REOPEN, "repository": "upstream-owner/widget"})))
                # The fork's own PRs are the ones it does not take.
                self.assertEqual(self.reason(self.gh(work, "gh pr reopen 7 --repo origin-owner/widget")), reason)
                self.assertEqual(self.reason(self.update(work, {**REOPEN, "repository": "origin-owner/widget"})),
                                 reason)
                self.assertEqual(self.reason(self.gh(work, "gh pr reopen 7 --repo ''")), reason)
                self.assertEqual(self.reason(self.update(work, {**REOPEN, "repository": " "})), reason)

    def test_external_route_allows_a_reopen(self):
        external = self.repository(fork=False, name="reopen-theirs")
        self.write_hosts_user("other-person")
        self.assertIsNone(vcs_guard.guard(self.gh(external, "gh pr reopen 7")))
        self.assertIsNone(vcs_guard.guard(self.update(external, REOPEN)))

    def test_a_reopen_does_not_ask_to_carry_the_change(self):
        # The carry reminder belongs to the PR's opening, not to a reopen that echoes its URL.
        fork = self.repository(ahead=False, name="reopen-remind")
        output = {"stdout": "Reopened https://github.com/upstream-owner/widget/pull/7"}
        payload = {**self.gh(fork, "gh pr reopen 7 --repo upstream-owner/widget"),
                   "hook_event_name": "PostToolUse", "tool_response": output}
        self.assertIsNone(vcs_guard.remind(payload))
        created = {**payload, "tool_input": {"command": "gh pr create --repo upstream-owner/widget"}}
        self.assertIsNotNone(vcs_guard.remind(created))

    def test_reopen_parsing_edge_cases(self):
        self.assertEqual(vcs_guard.parse_gh(["gh", "pr", "close", "7", "-c", "will reopen"]), None)
        # As in pflag, a value-taking letter takes the rest of its bundle: -Rc is --repo c.
        self.assertEqual(vcs_guard.parse_gh(["gh", "pr", "reopen", "-Rc", "a/b", "7"]),
                         vcs_guard.GhCreate("c", reopen=True))
        self.assertEqual(vcs_guard.parse_gh(["gh", "-R", "a/b", "pr", "reopen", "#7"]),
                         vcs_guard.GhCreate("a/b", reopen=True))
        self.assertEqual(vcs_guard.parse_gh(["gh", "pr", "reopen", "-c", "https://github.com/x/y/pull/1", "7"]),
                         vcs_guard.GhCreate(None, reopen=True))
        self.assertEqual(vcs_guard.parse_gh(["gh", "pr", "reopen", "https://github.com/x/y/pull/1", "-R", "a/b"]),
                         vcs_guard.GhCreate("x/y", reopen=True))
        # A value-taking option without its value leaves the command to gh.
        self.assertIsNone(vcs_guard.guard(self.gh(self.root, "gh pr reopen 7 --comment")))
        self.assertEqual(vcs_guard.parse_gh(["gh", "pr", "reopen", "https://www.github.com/x/y/pull/1"]),
                         vcs_guard.GhCreate("x/y", reopen=True))

    def test_every_provider_dispatches_a_reopen_to_the_guard(self):
        direct = self.repository(fork=False, name="reopen-providers")
        expected = self.reason(self.gh(direct))
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                decision = native.dispatch(provider, self.update(direct, REOPEN))
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
                self.assertEqual(native.dispatch(provider, self.update(direct, {"title": "t"})), {})
        antigravity = {"conversationId": "c", "cwd": str(direct), "hookEventName": "PreToolUse",
                       "workspacePaths": [str(direct)],
                       "toolCall": {"id": "call_1", "name": "mcp_t3-code_pull_request_update", "args": REOPEN}}
        self.assertEqual(native.dispatch("antigravity", antigravity), {"decision": "deny", "reason": expected})
        grok = {"hookEventName": "pre_tool_use", "hook_event_name": "PreToolUse", "sessionId": "s",
                "session_id": "s", "cwd": str(direct), "toolName": "t3-code__pull_request_update",
                "tool_name": "t3-code__pull_request_update", "toolInput": REOPEN, "tool_input": REOPEN,
                "toolInputTruncated": False}
        decision = native.dispatch("grok", grok)
        self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
        for state in ("open", " OPEN "):
            with self.subTest(grok_nested=state):
                nested = {"tool_name": "t3-code__pull_request_update", "tool_input": {"state": state}}
                decision = native.dispatch("grok", {**grok, "toolInput": nested, "tool_input": nested})
                self.assertEqual(decision["hookSpecificOutput"]["permissionDecisionReason"], expected)
        edit = {"conversationId": "c", "cwd": str(direct), "hookEventName": "PreToolUse",
                  "workspacePaths": [str(direct)],
                  "toolCall": {"id": "call_2", "name": "mcp_t3-code_pull_request_update", "args": {"ready": True}}}
        self.assertNotIn("decision", native.dispatch("antigravity", edit) or {})


if __name__ == "__main__":
    unittest.main()
