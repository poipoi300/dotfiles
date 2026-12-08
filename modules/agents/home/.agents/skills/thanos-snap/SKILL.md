---
name: thanos-snap
description: Use when the user invokes thanos-snap (/thanos-snap, $thanos-snap), asks to "snap" something in half, or wants to cut roughly 50% (or another aggressive target) of a codebase, fork delta, script suite, document, prompt, config, dependency tree, bundle, test suite, dataset, or list while preserving behavior, features, performance, or meaning.
---

# Thanos Snap

Cut roughly half of a target (default **>=50%**; honor any explicit ratio or cap the user gives) while preserving its contract — features, behavior, performance, accuracy, or meaning — then prove parity and ship cleanly.

Interpret "half" in the unit that fits the request: lines of code, custom fork delta over an upstream merge-base, file or script count, words/tokens/pages, config keys, dependencies, bundle/binary/asset bytes, test count or runtime, memory footprint, or list items.

## 1. Lock the Contract and Baseline

Before editing anything, state and freeze:

1. **Scope and unit:** exact paths/artifacts included and excluded (e.g. exclude generated files, lockfiles, vendored code, binaries, benchmark data shards, or untouched primary quotes).
2. **Target and sub-buckets:** default `>=50%` reduction. Split heterogeneous targets so the headline number cannot be gamed:
   - **Code / repos:** track **production**, **tests**, and **total** separately. For forks, track both the true custom delta (excluding pure upstream cherry-picks) and the full diff from merge-base.
   - **Docs / prompts / specs:** track words/tokens/lines alongside a checklist of required claims, decisions, constraints, and examples.
   - **Size / runtime / deps:** record the exact reproducible measurement command and baseline number with units.
3. **Hard invariants:** default to preserving all features, public APIs, CLI flags, env vars, on-disk/wire formats, compiled outputs, test assertions, and runtime performance. Ask only when a material contract choice cannot be inferred (such as whether dropping optional features is allowed); otherwise state assumptions and proceed.
4. **Isolation:** if working inside a Git repository, fetch the target branch and work on a dedicated branch or worktree off the latest tip; leave shared root checkouts clean.

Save the exact baseline measurement command so the final check runs the identical command.

## 2. Audit Hidden Invariants Before Cutting

Run these checks *before* deleting or rewriting files:

- **Self-hashed sources and cache keys:** search for `include_str!`, `include_bytes!`, `__file__` hashing, build-script source digests, or format `IDENTITY` constants. Refactoring a small self-hashed file silently invalidates downstream user caches and causes cold-start stalls. Leave self-hashed files untouched when the line savings do not justify a full cache rebuild; when a large win *does* touch one (e.g., rewriting a multi-thousand-line codec), record the one-time cache rebuild impact explicitly.
- **Compiled or generated outputs:** snapshot baseline checksums of generated artifacts (compiled shaders, schemas, codegen, bundles, migrations) to verify byte-identical output later.
- **Specialized fast paths:** identify ISA/SIMD kernels, zero-copy paths, lock-free queues, or hand-tuned hot loops so consolidation preserves distinct fast paths rather than collapsing them into slower generic code.
- **External callers and entrypoints:** check wrappers, hooks, scripts, CI workflows, cron/systemd units, and symlinks before deleting whole files or scripts.

## 3. Cut by Leverage, Not Minification

Rank candidates by **net reduction per unit of risk** and take cuts in this order:

1. **Delete whole obsolete pieces** — dead scripts, superseded tools, unused dependencies, duplicate configs, abandoned flags, redundant sections.
2. **Merge and deduplicate** — collapse near-duplicate modules, unify parallel scripts into one driver behind a thin compatibility shim when callers expect the old path, replace copy-pasted branches with table-driven specs or shared helpers, and compact test/fixture scaffolding while keeping assertions intact.
3. **Simplify control flow and prose** — replace wrapper ceremony with direct data flow, tighter abstractions, or crisp plain language.

**Bright-line prohibitions:**
- Never hit the target by minifying formatting (joining unrelated statements onto unreadable one-liners, stripping line breaks, or shrinking identifiers).
- Never delete safety checks, required error context, or distinct behavioral test assertions solely to drop lines.
- Never claim victory on a repo cut by gutting tests or comments while production stays well below the target, unless the user explicitly scoped only tests or docs.

### Scaling Large Cuts (Multi-Pass)

If the target spans more than ~5,000 lines or many independent files/artifacts, load the `orchestration` skill and fan out parallel workers:

- **Assign narrow, disjoint slices (1–3 cohesive files per worker).** Oversized compaction briefs (6+ files in one worker) stall after the first file.
- **Commit per logical slice** as workers finish; reclaim per-worktree build directories between waves.
- **Run a Pass 2 with margin.** Aim slightly past 50% (e.g., 52–55%) so review fixes or cache-key reverts cannot knock the total back under target.

## 4. Verify Equivalence, Performance, and Review

1. **Re-measure with the frozen command.** Confirm both the headline total and every required sub-bucket (e.g., production-only) meet the target. If below target after fixes, run one targeted tightening pass on the largest remaining bucket or report the exact shortfall and irreducible floor.
2. **Prove behavioral parity:**
   - *Code:* run covering unit/integration tests, type checks, linters (zero new warnings), release build, script syntax/line-ending checks, and byte-parity checks on generated artifacts. Add randomized/differential checks when rewriting codecs, parsers, math, or emitters.
   - *Non-code (docs, configs, prompts, assets, lists):* validate syntax/schemas/links and check every item on the Step 1 invariants checklist (zero dropped requirements, caveats, or citations).
3. **Benchmark when performance can shift:** if runtime code, hot kernels, memory, shaders, build pipelines, or I/O changed, load `benchmark-checklist`.
   - Run release microbenchmarks on refactored hot kernels (confirm zero regressions).
   - Run an isolated interleaved ABBA end-to-end suite (`>=5` clean runs per side; use `n=6` when background host contention may flag a run, and detach jobs over ~15 min from the session with a completion trigger and fallback timer).
   - When a touched self-hashed file resets a shared cache on A↔B switches, report warm-only and switch-run timings separately alongside the full ABBA stats.
   - Record all runs (including rejected intermediate attempts) if the repo tracks benchmark traceability.
   - If a test, fixture, or benchmark fails or times out, load `systematic-debugging` and trace root cause. Never dismiss a failure as flaky without proof.
4. **Independent review:** for code and large multi-section docs/specs, load `agent-roles` (and `sol-loop` for code) for a fresh, ideally cross-family review before shipping; on large diffs, split reviews by subsystem. For small standalone snippets or lists, audit every item against the Step 1 invariants checklist. Fix accepted findings, decline unneeded ones with reasons, and re-run affected checks.

## 5. Deliver

Choose the branch that matches the workspace:

### A. Inside a Git Repository with a PR-Capable Remote

*(Skip PR creation only if the user explicitly asks not to open one, or if no PR-capable remote exists — in that case commit cleanly on the branch and state why no PR was opened.)*

1. Load `vcs`. Rebase cleanly onto the latest target branch (`git fetch <remote>` first). If a derived binary/database file conflicts, keep canonical source shards from both sides and rebuild it with the repo's generator rather than hand-merging the binary. Re-run covering checks after rebasing.
2. **Verify the exact target remote before pushing or filing.** In multi-remote forks, check with a read-only query where PR tools point; never push to or open a PR against an upstream remote unless explicitly requested. If built-in PR tools map to a different remote or host (e.g., upstream instead of a self-hosted Forgejo/Gitea/GitLab fork), file through that host's CLI or authenticated REST API without printing credentials. Push the branch first (`--force-with-lease` after a rebase).
3. **Verify the Thanos snap GIF URL** (`HEAD` request returning HTTP `200` and `image/gif`). Default verified GIF (Infinity War snap):
   `https://media.giphy.com/media/LOoaJ2lbqmduxOaZpS/giphy.gif`
   - If the user supplied a different GIF or asked to omit it, use their preference.
   - If the default URL stops serving `image/gif`, search for a replacement and visually inspect a middle frame before embedding (confirm it is the actual snap, not an unrelated meme or empty-gauntlet scene).
4. **Open a real PR (not a draft)** using this structure (keep the GIF slot at the very top; replace `<...>` with verified data; never include secrets or private local paths):

```markdown
![Thanos snap](https://media.giphy.com/media/LOoaJ2lbqmduxOaZpS/giphy.gif)

*<One-sentence plain problem & solution opening explaining what was cut and why.>*

## Reduction Summary

| Bucket | Base | After | Saved | % Cut |
| --- | ---: | ---: | ---: | ---: |
| **Total** | `<base>` | `<after>` | `−<saved>` | **`<pct>%`** |
| ↳ Production | `<base>` | `<after>` | `−<saved>` | `<pct>%` |
| ↳ Tests | `<base>` | `<after>` | `−<saved>` | `<pct>%` |
| Full diff incl. cherry-picks *(forks only)* | `<base>` | `<after>` | `−<saved>` | `<pct>%` |

<details>
<summary>Breakdown by subsystem / area</summary>
<compact table of major cuts and merged/deleted pieces>
</details>

## Performance & Cache Impact
- **Headline metric / verdict:** <one primary metric + unit, n, min..max, exact permutation p-value, MDE, limiter — or "N/A (no runtime change)">
- **Cache / format impact:** `NONE` | `PARTIAL` | `FULL` — <exact explanation>

## Verification
- <commands run and pass counts; attach generated report PNG if applicable>
- <independent review verdict & rounds>

Created with <model(s)> in <harness>.
```

5. Link the opened PR to the active thread if the harness provides a PR-linking tool (e.g. `link_pull_request`). Clean up scratch files and leave the PR open for the user to merge unless they explicitly authorized merging.

### B. Non-Repo Tasks (Docs, Prompts, Configs, Assets, Lists)

Write or output the trimmed artifact directly. Do not embed the GIF inside formal specs, configs, prompts, or documents meant to be pasted verbatim; include it outside the artifact only if the user asks for it.

## Example Adaptation

- **Fork codebase:** unit = net lines over upstream merge-base, excl. generated data, docs, locales, and binaries. Buckets = true custom total, production-only, tests-only, full diff incl. cherry-picks. Invariants = `cache.rs` `include_str!` key untouched, compiled outputs byte-identical, `>=5v5` ABBA `no_diff`, PR opened on fork with the Thanos snap GIF.
- **Architecture RFC / prompt:** unit = words and tokens (`wc -w` / tokenizer). Buckets = body prose, tables, examples. Invariants = checklist of all decisions, API contracts, non-goals, and failure modes preserved; cross-links valid. Delivered in place with before/after table and checklist audit.

## Red Flags & Rationalizations

| Excuse | Rule |
|---|---|
| "47% is close enough to half." | Run a targeted pass on the biggest remaining bucket; never label a miss as meeting the target. |
| "I'll cut tests and comments to reach 50% total." | Report production and tests separately; hit the target on production too unless scoped otherwise. |
| "I'll collapse blocks into dense one-liners." | Cut duplication and dead weight structurally; never trade readability for line count. |
| "I'll skip checking `include_str!` / source hashes." | Audit self-hashed files first; one tiny edit can invalidate gigabytes of user cache. |
| "I'll hand 8 files to one worker to save turns." | Split into 1–3 cohesive files per worker so compaction stays deep and finishes cleanly. |
| "That benchmark timeout/regression looks flaky." | Diagnose the root cause (`systematic-debugging`) before retrying or shipping. |
| "I'll just run the PR tool without checking the remote." | Verify the target repository first so fork branches never hit upstream. |

## Final Reply Contract

State in order:
1. **Verdict** — target met (or exact shortfall), headline reduction (`base → after`, `−saved`, `% cut`) across required buckets.
2. **Performance / equivalence** — primary metric, unit, `n`, range, exact `p`-value, MDE, and limiter (or checklist parity for non-code tasks).
3. **Cache / breaking impact** — `NONE` / `PARTIAL` / `FULL` (or `N/A` for non-runtime tasks), plus intentional deletions or assumptions.
4. **Verification & review** — checks run, pass counts, reviewer outcome.
5. **Deliverable** — clickable PR URL (noting open/unmerged), output file path(s), or inline trimmed artifact; render a chart when comparing multiple buckets or benchmark runs if the harness supports inline visuals.
