---
name: batch-loop
description: Use when asked to run a "batch loop", chain "issue loop then merge loop" (or another multi-stage queue), or run a named custom batch loop (such as triage, audit, backport, or dependency updates) over a set of repository items. Not for single-PR merges, single-issue delivery (use full-stop), recurring timed intervals, metric hillclimbing (use hillclimb), or ad-hoc parallel delegation (use orchestration).
---

# Batch Loop

Coordinate a queue of repository items (PRs, issues, or a custom batch) using live git and forge state, each worker's own thread transcript, and agent judgment at every step. Do not invent a central progress ledger or transition table—git, the forge, and the transcript are the source of truth.

## 1. Scope the batch

- Resolve the item list from the forge (defaults: all open PRs for `merge-loop`, matching open issues for `issue-loop`), applying any inclusions, exclusions, or priority notes.
- Pin the target branch (respect explicit staging branches; never modify a branch the user asked to leave untouched).
- Read repository instructions for checks, benchmarks, and shared-resource locks.
- Access the forge through whatever the harness offers first (native PR tools, else `gh` / `glab` / `tea`, else REST with `git credential fill`).

## 2. Choose order and concurrency

- Run independent, deterministic work in parallel across isolated worker threads/worktrees (and linked peer machines when available and compatible with the repo).
- Serialize steps that contend on an exclusive host resource (such as live GPU or timing benchmarks that concurrent builds or runs would contaminate), honoring the repository's lock. Keep paired A/B comparisons on the same machine.
- Start with small, low-conflict, or already-vetted items, and adjust ordering as earlier items land.

## 3. Launch isolated workers

Give each item its own isolated thread/worktree based on the latest target branch—top-level worktree threads when the harness supports them, else isolated subagent worktrees, else sequential local git worktrees. Pass each worker:

- the item identifier/URL, target branch, and any relevant prior context or review comments;
- the per-item profile goal from Section 5, repo rules, and any shared-resource lock path;
- whether to run `council` (and to keep reviewers blind to desired verdicts or targets);
- the scratch check-in directory and exact item key for Section 4.

Workers report concise plain-English results back in their own thread or completion message.

## 4. Keep workers from vanishing silently

Use [scripts/checkin.py](scripts/checkin.py) with one per-item file inside a scratch directory outside the repository (e.g. under `$TMPDIR` or `$XDG_STATE_HOME`):

```sh
python3 -I -B <skill-dir>/scripts/checkin.py start <dir> <item> [--ref <thread-or-url>] [--pid <pid>]
python3 -I -B <skill-dir>/scripts/checkin.py ping <dir> <item>
python3 -I -B <skill-dir>/scripts/checkin.py done <dir> <item> "<concise outcome>"
python3 -I -B <skill-dir>/scripts/checkin.py check <dir> [--stale-min 30]
```

- Coordinator calls `start` when launching each worker (calling `start` again cleanly resets a relaunched item).
- Worker calls `ping` before long blocking steps (optional) and `done` as its final action before exiting.
- Pair waits with the harness's wake/fallback timer when available (never busy-poll). `check` derives each item's status purely from its check-in timestamps and optional PID, returning `0` when all reported, `1` when some are still running, and `2` when any PID exited or went silent past `--stale-min`.
- Inspect the thread or log for every `stale` or `dead` item before deciding to resume, nudge, or relaunch—never assume an unreported worker succeeded or silently drop it.

## 5. Per-item profiles

Reuse existing sibling skills instead of duplicating their rules:

- **Merge (`merge-loop`):** Inspect the PR diff and existing comments, merge or rebase against the latest target branch (handling or flagging real conflicts through git), run required checks and applicable benchmarks (`benchmark-checklist` when measuring perf), run `council` (Panel mode by default unless the user requests Code council or skips council) with raw evidence attached, post a concise comment summarizing findings (`vcs` skill), and judge usefulness, diff size, risk, and overlap with sibling PRs to **merge**, **leave open (needs changes)**, or **close**. File follow-up issues (`project-management` skill) when appropriate. If landing rejects a non-fast-forward push, pull the new tip and judge whether overlapping changes require rerunning checks or benchmarks. Never force-push the target branch.
- **Issue (`issue-loop`):** Deliver the issue using `full-stop` and watch it to a ready PR without merging.
- **Chained (`issue loop then merge loop`):** Carry forward still-valid check and benchmark results from the produced PR; rerun only what new commits or overlapping base changes actually invalidate.
- **Custom batches:** Apply Sections 1–4 using the user's requested per-item task (triage, audit, backport, dependency updates, etc.).

## 6. Wrap up

Once `check` exits `0` and no item needs follow-up, report each item's outcome with PR, issue, and thread links, note any skipped items, conflicts, or follow-ups, and delete the scratch check-in directory.
