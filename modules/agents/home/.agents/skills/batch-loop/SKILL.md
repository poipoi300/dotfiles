---
name: batch-loop
description: Use when asked to run a "batch loop", chain "issue loop then PR loop" (or another multi-stage queue), or run a named custom batch loop (such as triage, audit, backport, or dependency updates) over a set of repository items. Not for single-PR merges, single-issue delivery (use full-stop), recurring timed intervals, metric hillclimbing (use hillclimb), or ad-hoc parallel delegation (use orchestration).
---

# Batch Loop

Coordinate a queue of repository items (PRs, issues, or a custom batch) using live git and forge state, each worker's own thread transcript, and agent judgment at every step. Do not invent a central progress ledger or transition table—git, the forge, and the transcript are the source of truth.

## 1. Scope the batch

- Resolve the item list from the forge (defaults: all open PRs for `pr-loop`, matching open issues for `issue-loop`), applying any inclusions, exclusions, or priority notes.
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

- **PR (`pr-loop`):** Inspect the PR diff and existing comments, merge or rebase against the latest target branch (handling or flagging real conflicts through git), run required checks and applicable benchmarks (`benchmark-checklist` when measuring perf), run `council` (Panel mode by default unless the user requests Code council or skips council) with raw evidence attached, post a concise comment summarizing findings (`vcs` skill), and judge usefulness, diff size, risk, and overlap with sibling PRs to **merge**, **leave open (needs changes)**, or **close**. File follow-up issues (`project-management` skill) when appropriate. If landing rejects a non-fast-forward push, pull the new tip and judge whether overlapping changes require rerunning checks or benchmarks. Never force-push the target branch.
- **Issue (`issue-loop`):** Deliver the issue using `full-stop` and watch it to a ready PR without merging.
- **Chained (`issue loop then PR loop`):** Carry forward still-valid check and benchmark results from the produced PR; rerun only what new commits or overlapping base changes actually invalidate.
- **Custom batches:** Apply Sections 1–4 using the user's requested per-item task (triage, audit, backport, dependency updates, etc.).

## 6. Midpoint code trim

For code-landing batches with multiple items (such as `pr-loop` or chained `issue-loop` → `pr-loop`), pause once roughly half the planned items have landed on the target branch and run a dedicated trim pass before continuing the second half:

- Target a ~10% structural reduction across the batch's accumulated code (or touched subsystems / custom fork delta), using `thanos-snap` discipline: collapse duplication, dead paths, and accumulated glue structurally rather than minifying formatting, dropping safety checks, or weakening tests, and audit self-hashed or cache-key files before touching them.
- Preserve behavior and measurements—no behavioral regressions and no metric regressions (performance or memory improvements are welcome).
- Prove parity with the repository's required checks, tests, and applicable benchmarks (`benchmark-checklist`), run the batch's review/council gate on the trim PR, and land it cleanly on the target branch before resuming the remaining queue.
- Skip this pass for tiny batches (fewer than ~4 code-landing items) or non-code batches (pure triage, docs, or audits).

## 7. Clean up safely

Reclaim worktrees, branches, and disposable artifacts both **after each finished item** and **at wrap-up**, using live process, thread, and git checks rather than blind deletion:

- **Pre-removal safety gates (apply to every checkout):** confirm no live process, detached job, or active/waiting/snoozed thread references the path (cwd, open files, command line, or bound workspace); confirm `git status --porcelain` is clean in every nested repository; and confirm commits are safe (`git merge-base --is-ancestor` against the target branch, or merge-free with zero `+` lines in `git cherry` against it—or an explicitly closed/discarded PR with no unexported work).
- **After each item:**
  - When an item is merged or closed and passes the safety gates, remove its registered git worktree(s) without `--force`, drop any multi-repo wrapper directory by unlinking symlinks and removing empty directories (never recursing across symlinks into shared workspace data), safe-delete ancestry-merged local branches (`git branch -d`; leave rebased/cherry-picked local refs rather than forcing `-D` when unsure), and prune worktree metadata.
  - When an item stays open (needs changes, awaiting review, or pending follow-up), keep its checkout and branch; if disk headroom is tight, remove only reproducible build caches or temp artifacts inside it.
  - Remove per-item scratch files outside the repo (staging dirs, temporary binaries, disposable logs) once required evidence is committed or posted.
  - Never delete or truncate a shared cache, fixture, or database mid-run or while held open. When a step grows a shared cache unexpectedly or leaves disk headroom low, stop launching further heavy steps until space is checked—defer clearing locked caches behind the relevant lock until active jobs exit.
- **At wrap-up (end of loop):** sweep all remaining batch-created state across workspace repos—retired staging worktrees once promoted or dropped, any worker worktrees that became safe after later merges, stray scratch directories, and leftover one-shot timers or waiter processes. Check free disk space and `git worktree list`, handle any deferred cache cleanup whose lock is now free (or report/schedule it if still locked), and settle finished disposable worker threads that hold no unresolved failure or open user question. Leave dirty, unmerged, or active worktrees intact.

## 8. Wrap up

Once `check` exits `0` and no item needs follow-up, run the end-of-loop sweep from Section 7, delete the scratch check-in directory, and report each item's outcome with PR, issue, and thread links—noting any skipped items, conflicts, follow-ups, cleanup performed (with space reclaimed when material), and anything intentionally kept or deferred.
