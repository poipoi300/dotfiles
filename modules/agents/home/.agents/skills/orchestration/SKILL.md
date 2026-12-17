---
name: orchestration
description: Use when delegating multiple implementation tasks, working through a list or milestone of issues in parallel, or running a multi-PR wave across worktrees. Also use when asked to orchestrate worker agents, manage parallel builders and merge order, or supervise a long batch. Not for pr-loop, issue-loop, or batch-loop runs (use pr-loop, issue-loop, or batch-loop).
---

# Orchestration

Run multi-issue and multi-PR batches with high throughput, small diffs, low
rework, and bounded host load. The orchestrator owns decomposition, concurrency,
merge order, review loops, slow gates, and cleanup. Builders own one scoped
change and do not spawn subagents.

This skill composes with:

- `AGENTS.md` for live model routing (`budget.py --route`), quota pace, and GUI/audio isolation.
- [sol-loop](../sol-loop/SKILL.md) and [agent-roles](../agent-roles/SKILL.md) for the single coordinator-owned cross-family review loop (budget, ledger, severities).
- [vcs](../vcs/SKILL.md) for commits, PRs, and PR babysitting.
- [full-send](../full-send/SKILL.md) for the merge gate when the user authorized autonomous merging.

Helper scripts live in `S = ~/.agents/skills/orchestration/scripts`.

## 1. Decompose, size, and sequence before spawning

- For live Rust apps, follow the [Rust edit loop](../project-setup/SKILL.md#rust-edit-loop).
  One thread owns the default-branch session and takes the user's bug reports.
  Give each builder a worktree on that machine, a feature and a verification
  target. Route each issue to its builder with the active revision, steps,
  expected result and observation. The builder integrates the latest default
  branch and rechecks before handoff. After the merge, the owner repeats the
  steps, checks the PID and state, and records the fixing revision. Once all
  features land, test their interactions in that same session.
- **Target small PRs (~1–3k LOC).** Split larger epics into cohesive slices
  before delegating. Monolith PRs inflate rebase churn and force multi-round
  rework.
- **Partition by file ownership.** Group parallel waves so active worktrees do
  not edit the same hot files (`Cargo.lock`, workspace `Cargo.toml`, shared
  registries, or top-level UI wiring) at the same time.
- **Give UI its own brief.** Never bundle a screen into a backend, protocol or
  multi-subsystem brief, where it gets the leftover attention. Land the contract
  the UI consumes first, then brief the UI separately, routed for design taste,
  with the existing native pages it must match.
- **Parallelize disjoint work off `origin/<default>`.** Do not stack unrelated
  work on another PR's branch.
- **Speculative stacking rule:** Stack dependent PR B on PR A **only after A's
  shared types/contracts have passed review** (or land a tiny contract PR first).
  Never stack on an unreviewed multi-thousand-LOC draft whose API is still moving.
- **Merge continuously.** Land each approved, gate-passing PR (or small coherent
  chunk) promptly instead of letting a backlog pile up. After each merge, remove
  its worktree (`git worktree remove`) and reclaim its **per-worktree** build
  artifacts (`<worktree>/target/`, per-worktree `/dev/shm` build dirs; never a
  shared `CARGO_TARGET_DIR` mid-wave) before launching the next wave.

## 2. Pre-flight concurrency, effort, and host headroom

`~/.agents/hooks/model_guard.py` mechanically enforces these invariants on tool
calls across Claude, Codex, Grok, and Antigravity:

- **Builder cap:** max **4** active delegated builders in compiled workspaces
  (`Cargo.toml`, `CMakeLists.txt`, `meson.build`, `go.mod`, `build.zig`), **6**
  otherwise (`AGENTS_MAX_BUILDERS` overrides). Non-worktree `review`/`research`
  delegates do not consume builder slots.
- **Host headroom:** blocks builders below `8 GiB` `MemAvailable`, `6 GiB` free
  on `/` or the target workspace mount, or `4 GiB` free on `/dev/shm` (and
  blocks all launches below `3 GiB` `MemAvailable`). Both host headroom and the
  builder cap apply to the local host only—launches targeting a different linked
  `environmentId` are not blocked by local saturation.
- **Claude effort:** blocks `effort="max"` and `"ultrathink"` unless explicitly
  requested with `[max-effort: <reason>]`. Use `xhigh` for hard architecture or
  tricky bugs, and `high` for routine implementation.
- **No nested subagents:** delegated children are default-denied from spawning
  subagents unless the parent brief explicitly grants permission
  (`"you may delegate ..."`).
- **No `t3_thread_send` recycling:** blocks sending reviews/re-reviews,
  `freshContext: true` recycling, or assigning a different `#issue` to an
  existing delegated child thread.
- **Review-round & builder-turn caps:** blocks review/adversary delegates and
  native reviewer continuations past **5 rounds** per loop/lane
  (`AGENTS_MAX_REVIEW_ROUNDS` overrides) and blocks builder follow-ups past
  **6 completed runs/turns** (`AGENTS_MAX_BUILDER_RUNS` overrides). For approved
  review extensions use the caller metadata in `agent-roles`. For approved
  builder extensions use `[extend-builder: <reason>]` in the builder message.

Before launching the first wave:

1. Refresh routing once (`python3 -I -B ~/.agents/usage/budget.py --refresh`)
   and call `orchestrator_capabilities` once per thread.
2. Check host headroom, active/stalled children, and reachable linked workers
   (`t3_environment_links` + `t3_environment_read` on each peer):
   ```sh
   python3 -I -B ~/.agents/skills/orchestration/scripts/resource_watch.py snapshot --path <repo>
   ```
   When a linked worker is idle and the repo has a Git remote (no local GPU,
   hardware, GUI, or uncommitted-edit dependency), prefer spilling builders or
   heavy compiled builds onto it rather than saturating the local host.
3. In compiled repositories, keep heavy parallel builds off `/dev/shm` unless
   you clean finished target dirs between waves, and avoid launching concurrent
   full-workspace `llvm-cov` runs on the same wave.

## 3. Builder briefs and slow-gate handoff (>5 min cache TTL)

Give each builder its own isolated worktree (`isolation: "worktree"` locally; on
a linked worker, remote `delegate_task` rejects `isolation: "worktree"` and is
for read-only reviews or single-checkout tasks—only use `t3_thread_launch` with
`environmentId`, remote `projectId`, and
`workspaceStrategy: { type: "worktree", baseRef: "origin/<default>", startFromOrigin: true }`
when top-level worker threads are explicitly requested or authorized, otherwise
keep isolated `delegate_task` worktrees local), an explicit provider/model/effort,
exact scope and out-of-scope boundaries, expected tests, and a clear reminder to
work directly without spawning subagents or running its own review loop. If the
repo is not yet registered on the target worker (`t3_project_list` with
`environmentId`), clone and register it once with `t3_project_clone` +
`t3_project_create` using that `environmentId`. Uncommitted local edits do not
cross environments—push a branch first or move the thread with
`t3_thread_handoff`.

Quote the user's requirements for that slice verbatim in the brief, marked as the
user's words and separate from your own plan: a paraphrase drops the constraints
that decide whether the result is accepted. Reviewer briefs follow
[agent-roles](../agent-roles/SKILL.md) "What each brief carries", which withholds
them from blind and adversarial reviewers.

Split fast inner loops from slow full-repo gates around the ~5-minute prompt
cache TTL:

- **Fast checks (<2 min):** Keep the builder alive to run targeted unit tests,
  type checks, and `cargo check` / `clippy` while its prompt cache is hot.
- **Slow gates (>5 min — full workspace suites, `llvm-cov`, `pre-push` hooks):**
  Do not park a 100k+ token builder idle across a 10-minute test run only to
  cold-cache re-prefill its transcript afterward. Instead:
  1. Instruct the builder to verify fast targeted tests, commit cleanly on its
     worktree branch, write a short handoff file outside the repo using a flat
     slug with no `/` (for example `/tmp/orch-handoff-<slug>.md` with:
     **Intent**, **Key invariants**, **Non-obvious choices / rejected paths**,
     **Exact gate command**), and exit.
  2. Run the slow gate yourself with **zero LLM tokens** via `gate_runner.py`:
     ```sh
     python3 -I -B ~/.agents/skills/orchestration/scripts/gate_runner.py \
       --workdir <worktree> \
       --cmd "<slow gate command>" \
       --handoff /tmp/orch-handoff-<slug>.md
     ```
  3. **If `gate_runner.py` exits `0`:** spend zero post-test LLM tokens and move
     straight to cross-family review.
  4. **If `gate_runner.py` fails:** spawn a **fresh fix delegate** in the same
     worktree (or send a short follow-up only if the builder is still warm and
     small) with the handoff file, `git diff <base>`, and the failure `tail`
     from `gate_runner.py`'s JSON output.

### Top-level thread follow-ups

For a user-requested top-level T3 thread, the launch notification may cover
only its first run. After `t3_thread_send`, pass the returned run ID to
`t3_thread_wait` and read the result with `t3_thread_read`. For a delegated
child, follow its `next` without polling.

## 4. Coordinator-owned cross-family review loop

Run **one** cross-family review loop per PR, owned by the coordinator — never
double-review by letting builders run same-family review subagents first. (Per-item autonomous workers under `batch-loop` run their own single review or Panel `council` pass when instructed; the coordinator does not run a second loop on top.)

1. Pick a reviewer from a **different model family** than the builder (e.g.,
   GPT or Gemini reviewing Claude builds; Claude or Gemini reviewing GPT builds)
   following [sol-loop](../sol-loop/SKILL.md) and
   [agent-roles](../agent-roles/SKILL.md) "Review loops".
2. Add an `adversary` seat (`~/.agents/roles/adversary.md`) alongside `reviewer`
   **only** when the PR touches security boundaries, auth, sandboxing, untrusted
   input/parsers, or data-loss paths (or when the user asks for `council`).
   When the PR changes UI, also run the code-free visual-consistency check from
   `agent-roles` on the changed screens.
3. Every code-review round is a **fresh `delegate_task`** (`role: "review"`,
   `mode: "async"`), with launch metadata (`clientRequestId` and `title`)
   generated per [agent-roles](../agent-roles/SKILL.md#coordinator-side-round-identity)
   (`scripts/review_round.py`) so parallel seats, retries, and sidecars share
   one round per lane while reviewer prompts stay free of round bookkeeping.
   Use the original artifact brief, same base, current diff, and objective
   check results. Keep the findings ledger with the caller. For adversarial
   or blind briefs follow `agent-roles`.
4. Fix tiny findings (a few obvious lines) directly yourself. For larger fixes,
   dispatch the agreed `R1..RN` findings to the builder (via `t3_thread_send`
   if still warm/small on the same issue, or a fresh worktree fix delegate with
   the handoff brief if cold/large), re-run slow gates through `gate_runner.py`,
   then launch the next fresh review round.
5. Stop at `APPROVE` (or nits-only) within the 3-round budget (5 only for
   security/auth/data-loss/concurrency with live evidence), then file/update and
   merge according to [vcs](../vcs/SKILL.md) and user merge authorization.
   **Quarantine stuck PRs:** if any PR hits the 5-round cap without `APPROVE`,
   or shows a rabbit-hole signal (`agent-roles` "Review loops") that a redesign
   within its scope cannot clear, park that PR and escalate both sides to the
   user while continuing the rest of the independent waves — never keep
   churning one stuck PR in the background.

## 5. Monitoring long batches (zero-token watchdog + 30-min audit)

Never schedule an LLM turn every few minutes to poll RAM or disk. Split
monitoring into two tiers:

### A. Zero-token resource watchdog (3-min cadence)

Start `resource_watch.py watch` in a background shell when launching a batch
that compiles or runs heavy tests:

```sh
python3 -I -B ~/.agents/skills/orchestration/scripts/resource_watch.py watch \
  --path <repo> --interval 180 --max-minutes 240 --once-on-breach \
  --stop-file /tmp/orch-stop-<batch-id>
```

- **Default (`--once-on-breach`):** consumes zero tokens while healthy and exits
  with code `2` + JSON diagnostics on breach, waking the coordinator reactively
  via background-task completion (works in every runtime, no T3 Connect needed).
- **Optional T3 webhook mode:** if a T3 `schedule_task` `{type: "webhook"}` is
  configured, export its URL into an env var (or `0600` file) and pass
  `--webhook-env ORCH_WEBHOOK_URL` (or `--webhook-file <path>`) without
  `--once-on-breach` so breaches post with cooldown (`--cooldown 600`). Never
  pass webhook URLs on command-line arguments.
- **On breach:** pause new launches, remove merged worktrees and stale
  `/dev/shm` or `target/` dirs, verify `snapshot` is green, then restart the
  watchdog if the batch continues.

### B. Periodic efficiency audit (30-min T3 automation)

For multi-hour autonomous batches in T3, register **one** interval automation
via `schedule_task` (`schedule: {type: "interval", everyMs: 1800000}`,
`bindToCurrentThread: false`, `freshSession: true`) on a cheap or free model,
or bound to the orchestrator thread when you want direct wakeups. Keep its
prompt self-contained:

1. Run `python3 -I -B ~/.agents/skills/orchestration/scripts/resource_watch.py snapshot --path <repo> --stale-minutes 20 [--parent-thread <orchestrator-thread-id>]`.
2. Check open PR backlog (`gh pr list --state open`) and overlapping changed
   files across active worktrees (`git worktree list`).
3. Report **only concrete anomalies**: builders stalled >20 min with no recent
   update/commit, runaway review loops (`>= 4` rounds), high-turn builders
   (`>= 5` completed runs), oversized worktree diffs (`> 5k` changed lines),
   approved PRs sitting unmerged, overlapping hot-file edits, orphaned
   worktrees, or tightening RAM/disk headroom (all surfaced in
   `resource_watch.py snapshot` under `anomalies` / `breaches`). Reply in one
   line if everything is healthy.

## 6. Batch teardown

Before closing out an orchestration run:

1. Touch the watchdog `--stop-file` (or kill the background watchdog task) and
   call `delete_scheduled_task` on every batch automation you created.
2. Remove finished worktrees (`git worktree remove`) and temporary handoff files
   or `/dev/shm` build directories.
3. Unwatch any PRs you are handing back (`unwatch_pull_request`).
4. Report landed PRs/commits, review verdicts and models used, any blocked or
   deferred issues, and leftover follow-ups.
