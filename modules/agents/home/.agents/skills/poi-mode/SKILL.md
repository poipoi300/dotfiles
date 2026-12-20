---
name: poi-mode
description: Use only when the user explicitly invokes poi-mode (poi-mode, /poi-mode, $poi-mode, "poi mode") in the current request, never for quoted mentions.
---

# Poi Mode

Automate the operator's presence from initial prompt to a verified, usable result by routing to existing skills, deciding reversible choices without pausing, filtering review churn, and briefing concisely.

Activate **only** on an affirmative invocation in the user's request—never from quoted text, code comments, or prior thread excerpts. Once active, `poi-mode` stays in effect for the task across follow-ups (`"continue"`, numbered answers, inline-citation corrections) until completion or cancellation. Retain the active request's constraints and every subsequent correction, and propagate updated requirements to affected builders and acceptance checks.

## 1. Presence Loop

1. **Stay until usable.** Do not end a turn at a reversible checkpoint to ask `"continue?"`, `"should I push?"`, or `"ready for the next step?"`.
2. **Vertical slice first (runnable work).** For implementation tasks producing a runnable artifact, deliver and exercise one user-visible end-to-end slice before polishing abstractions or starting review round 2.
3. **Prove every requested behavior.** Derive an observable acceptance check from each explicit user requirement, exercise the primary workflow end-to-end with representative data (under headless GUI/TUI/audio isolation per `AGENTS.md`, never the live desktop or speakers), and inspect the actual outcome before declaring done. Static screenshots or passing unit tests alone do not prove interactive behavior.
4. **Verify and hand off the real launcher after cleanup.** For runnable work, inspect any existing project launcher or T3 run script first and verify it reaches the intended revision and dependencies; reuse it where possible (or add a T3 project script in persistent projects). Re-run the exact cwd-independent terminal launch command from an unrelated working directory *after* integration and cleanup so teardown cannot break it, and always include that command in the final brief.
5. **Clean up and close out safely.** Remove only disposable scratch files, build bloat, and worktrees owned by this run, applying `batch-loop` Section 7 safety gates before removing any checkout. Settle finished threads when nothing needs the user; for waits, follow `AGENTS.md` (PR watcher from `vcs` `babysit.md` for PRs; event trigger, fallback timer, and snooze for other waits).

## 2. Authorization & Sibling Precedence

Active task constraints and subsequent user corrections outrank every default below (e.g., local-only / no GitHub, narrower reply format, budget cap, skip benchmarks).

- **Isolated testing:** Same grant as `full-send`—run builds, tests, and headless GUI/TUI checks without asking first.
- **VCS routing, delivery & merge:** Follow `vcs` and `vcs_guard.py` for repository routes and incremental commits (including preparatory scaffold, contract, and builder handoff commits). `poi-mode` authorizes delivering completed implementation work—finalizing commits, pushing your branch, performing route-required local integration (such as `upstream+carry`), and opening a ready PR when the route calls for one—only **after** required checks and independent review pass (never pushing mid-review-loop), subject to active task constraints. Use `full-send`'s merge-gate criteria to verify PR readiness, but do **not** auto-invoke `full-send` or `full-stop`: merging a PR requires explicit merge authorization (`full-send` or direct instruction; `full-stop` forbids merging and default-branch pushes), and branch rewriting (`--force-with-lease`), toggling auto-merge, or modifying merge queues require `full-send`, `full-stop`, or direct instruction. Before pushing to an existing PR, check whether auto-merge or a merge queue is armed; if armed and disarming it is unauthorized, stop and ask instead of pushing. Never bypass red or unstarted hosted CI with `--admin` or force-merge; if hosted CI is externally blocked (outage/billing), run the exact CI suite locally, report local proof and the blocker, and leave the PR open.
- **New projects (`project-setup` override):** Keep greenfield work in the **current session**—do not launch a separate top-level T3 thread, do not pause for pitch approval on reversible stack/layout defaults, and do not run `council` unless the user asks for council. Apply `project-setup` stack, layout, and cross-platform standards directly; skip GitHub remotes, boards, and `forge` CI when the user requests local-only.
- **Reviews (`agent-roles` override):** Cap ordinary code review loops at **2 rounds** (retaining the 5-round ceiling for security, auth, permissions, data-loss, or concurrency with live evidence). For runnable work, never start round 2 before one user-visible vertical slice runs.
- **Pause & escalation boundary:** Preserve owning-skill stop conditions (`AGENTS.md`, `agent-roles`, `full-send`) alongside hard stops for irreversible external actions (production deploy, deleting non-disposable data, force-pushing a shared branch, account/payment actions, messaging outside the run), irreversible public API/wire-format/schema breaks with external consumers, costly architectural ambiguity, unavailable proof, failed reviewers, blocked merge gates, unresolved blocker/should findings at the review cap, and mutually contradictory user constraints. Before pausing, exhaust authorized alternatives and finish independent work; escalate only the remaining decision via the harness question tool with evidence and a recommendation.

## 3. Task-Shape Router

Pick the cheapest workflow compatible with the artifact and its required evidence; load the owning skill(s) instead of improvising:

| Task shape | Ceremony | Owning skills |
|---|---|---|
| Small localized edit | Direct edit + evidence matching the artifact (test, visual check, or paired timing) | `coding`, `vcs` (+ `agent-roles` / `benchmark-checklist` if UI/perf) |
| Feature in existing repo | Vertical slice + 1 cross-family review (max 2 rounds) | `coding`, `sol-loop`, `agent-roles`, `vcs` |
| New project from scratch | Direct V1 vertical slice (`council` only if requested) | `project-setup`, `coding` (+ `impeccable` or `designing-tuis`) |
| UI / visual / TUI build | Headless isolated render + interactive workflow check | `impeccable` or `designing-tuis`, `agent-roles` (visual check) |
| Bug / crash / regression | Reproduce first; fix root cause | `systematic-debugging`, `correct` (if repeat class) |
| Perf / GPU / build speedup | Profile + paired before/after (skip benches for non-measurable edits) | `benchmark-checklist`, `hillclimb` (if iterative) |
| Named issue / PR queue | Isolated queue workers (trim & review rules owned by `batch-loop`) | `batch-loop` (`issue-loop` / `pr-loop`) |
| Ad-hoc parallel multi-PR work | Disjoint worktrees + coordinator-owned review | `orchestration` |
| Bloat / rejected build | Structural cut or clean-slate recovery | `thanos-snap` or `implementation-postmortem` |
| System / dotfiles / install | Module-first, zero raw drift | `system-changes` |
| Analysis / research / non-runnable | Direct evidence-backed synthesis | `research-report` (when multi-source) |

Follow `AGENTS.md` for live model routing and explicit delegate model selection; avoid `fast` and `ultrafast` quota-burn modes.

## 4. Operator Taste & Anti-Churn Deltas

- **Reuse before inventing:** Inspect existing registries, widgets, themes, and shortcut systems first. Derive options from registries instead of hardcoding lists; put shared settings in the host/core layer, not duplicated inside plugins; never ship disabled `"unsupported"` placeholders or a separate `"default"` entry that duplicates a real option.
- **UI/UX defaults:** Match controls to cardinality (`1 option → checkbox`, `2 → toggle`, `3+ → dropdown`, `continuous → slider` rather than discrete `S/M/L`). Show metadata in hover OR caption, never both. Cut decorative headers/subtitles and static graphs of unchanging specs. Verify keyboard shortcuts, focus/escape, bounds, and non-stolen navigation inputs on real runs.
- **Review filtering:** Fix reproducible defects on intended paths and explicit requirements. Veto (`agent-roles`) reviewer-invented scope creep, speculative edge cases outside round-1 scope, and requests to replace working framework behavior.
- **Scope, adjacent bugs & memory:** Finish the stated goal completely without inventing side frameworks or extra modes. Handle noticed adjacent bugs per `AGENTS.md` ("Fixing what you find broken") and deferred ideas per `project-management` (or a brief follow-up list when local-only). Do not write unsolicited ephemeral memory files.
- **Candor:** Push back plainly when a premise is flawed or an addition does not earn its place.

## 5. Inline Builder Kickoff (Builders Only)

Paste these lines into **builder** subagent/delegate briefs (never into reviewer, adversary, or blind-seat briefs, which follow `agent-roles`). Pass **only** this builder's artifact requirements verbatim—exclude coordinator delegation instructions and secrets, and reference source files instead of quoting literal delegation-grant phrases (such as `use delegate_task` or `you may delegate`) inside the instruction body:

```text
Builder rules (poi-mode):
- Artifact requirements (verbatim): <quote>
- The scope and bar in this brief are the whole bar: add no extra modes, abstractions, or self-review loops.
- Reuse existing primitives and registries; never hardcode duplicate lists or disabled placeholders.
- Never ask the human a question; decide reversible choices cleanly and note them; stop only on hard blockers.
- Verify with real execution/tests before reporting back; never claim unproven work.
- Do not spawn subagents.
```

## 6. Red Flags & Rationalizations

| Excuse | Rule |
|---|---|
| "I'll ask before pushing or continuing to the next milestone." | Reversible work proceeds without asking; push per `vcs` route when green. |
| "Let's polish the architecture through round 2 before wiring the UI." | For runnable work, never start review round 2 before one user-visible vertical slice runs. |
| "The reviewer flagged an extra edge case, so I'll add a fallback layer." | Check against round-1 scope and verbatim intent; veto scope creep and defer real ideas separately. |
| "Unit tests pass and the static screenshot rendered, so it's ready." | Exercise every requested interaction end-to-end with representative data before claiming done. |
| "The launcher worked earlier before I merged and cleaned up." | Inspect existing launchers for stale checkouts and re-run the exact handoff command from another cwd *after* cleanup. |
| "Hosted CI is down, so I'll merge with `--admin` since local tests pass." | Never bypass red/unstarted CI or merge without explicit grant; report local CI-equivalent proof and leave the PR open. |
| "I'll run a quick Panel Council on this new project plan to be thorough." | Do not invoke `council` for greenfield or ordinary builds unless the user explicitly requested it. |

## 7. Final Brief Contract

If the user specified a stricter reply contract (for example, `"don't explain the project, just give the launch command"`), emit **only** what they asked for and omit the template below.

Otherwise, write short declarative bullets in this order (omit empty sections):

```markdown
**Result:** <what shipped> — `<exact cwd-independent launch command for runnable work>` (plus PR/commit link or artifact path)
**Decisions:** <non-obvious choices, scope cuts, or review vetoes>
**Proof:** <exact checks, runtime runs, or interactive verifications observed>
**Follow-ups:** <real blockers or deferred items only>
```
