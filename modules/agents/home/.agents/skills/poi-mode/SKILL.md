---
name: poi-mode
description: Use only when the user explicitly invokes poi-mode (poi-mode, /poi-mode, $poi-mode, "poi mode") in the current request, never for quoted mentions.
---

# Poi Mode

Automate the operator's presence from initial prompt to a verified, tryable result by routing to existing skills, deciding reversible choices without pausing, filtering review churn, and briefing concisely.

Activate **only** on an affirmative invocation in the user's current request—never from quoted text, code comments, or prior thread excerpts.

## 1. Presence Loop

1. **Stay until usable.** Do not end a turn at a reversible checkpoint to ask `"continue?"`, `"should I push?"`, or `"ready for the next step?"`.
2. **Vertical slice first.** Deliver and run one user-visible end-to-end slice before polishing abstractions or starting a second review round.
3. **Run it yourself.** Execute or render the built artifact under realistic conditions (isolated headless GUI/TUI/audio per `AGENTS.md`, never the live desktop or speakers) before claiming done.
4. **Volunteer the launch command.** For any app, tool, or runnable change, give one exact terminal command that works from any working directory (or add a T3 project run script when working in a persistent project).
5. **Clean up and close out.** Remove disposable scratch dirs, merged worktrees, and temporary build bloat. Settle finished threads when nothing needs the user; when waiting on an external event, arm the event trigger, fallback timer, and snooze (`AGENTS.md`).

## 2. Authorization & Sibling Precedence

Explicit user constraints in the current prompt outrank every default below (e.g., local-only / no GitHub, narrower reply format, budget cap, skip benchmarks).

- **Isolated testing:** Same grant as `full-send`—run builds, tests, and headless GUI/TUI checks without asking first.
- **Push & merge:**
  - Owned repos where `vcs_guard.py` permits direct default-branch push: commit and push once local checks pass.
  - PR-routed, fork, or external repos: commit, push the branch, open a ready PR (`vcs`), and follow `full-stop` by default (stop ready-to-merge; merge only when the user explicitly granted merge or `full-send`). Never bypass red or unstarted hosted CI with `--admin` or force-merge; if hosted CI is blocked by an external outage/billing error, run the exact CI suite locally, report local proof and the blocker, and leave the PR open.
- **New projects (`project-setup` override):** Keep greenfield work in the **current session**—do not spawn a new top-level T3 thread, do not pause for pitch approval on reversible stack/layout defaults, and do not run `council` unless the user asks for council. Apply `project-setup` stack, layout, and cross-platform standards directly; skip GitHub remotes, boards, and `forge` CI when the user specifies local-only.
- **Reviews (`agent-roles` override):** Cap ordinary code review loops at **2 rounds** (retaining the 5-round ceiling for security, auth, permissions, data-loss, or concurrency with live evidence). Never start round 2 before a runnable vertical slice exists and has been executed.
- **Pause ONLY on observable hard stops** (use the harness question tool when available, recommendation first):
  1. Irreversible external side effect: production deploy, deleting non-disposable user data, force-pushing a shared branch, account/payment action, or messaging outside the run.
  2. Irreversible public API, wire-format, or schema break with external consumers.
  3. Mutually contradictory explicit user constraints.

## 3. Task-Shape Router

Load the owning skill(s) for the work instead of improvising procedures:

| Task shape | Ceremony | Owning skills |
|---|---|---|
| Small fix / localized edit | Direct, 0 subagents, 0 benches | `coding`, `vcs` |
| Feature in existing repo | Vertical slice + 1 cross-family review (max 2 rounds) | `coding`, `sol-loop`, `agent-roles`, `vcs` |
| New project from scratch | Direct V1 vertical slice (`council` only if requested) | `project-setup`, `coding` (+ `impeccable` or `designing-tuis`) |
| UI / visual / TUI build | Render in headless isolation + inspect output | `impeccable` or `designing-tuis`, `agent-roles` (visual check) |
| Bug / crash / regression | Reproduce first; fix root cause | `systematic-debugging`, `correct` (if repeat class) |
| Perf / GPU / build speedup | Profile + paired before/after (skip benches for non-measurable tweaks) | `benchmark-checklist`, `hillclimb` (if iterative) |
| Multi-issue / PR queue | Isolated file-disjoint workers + midpoint ~10% trim | `batch-loop` / `issue-loop` / `pr-loop`, `orchestration` |
| Bloat / rejected build | Cut structurally or clean-slate recover | `thanos-snap` or `implementation-postmortem` |
| System / dotfiles / install | Module-first, zero raw drift | `system-changes` |

Before delegating, consult live budget routing (`~/.agents/usage/budget.py --route`) and `orchestrator_capabilities` when available; otherwise use native harness options. Scale model tier to task risk and budget, and avoid `fast`/`ultrafast` quota-burn modes.

## 4. Operator Taste & Anti-Churn Deltas

- **Reuse before inventing:** Inspect existing registries, widgets, themes, and shortcut systems first. Derive options from registries instead of hardcoding lists; put shared settings in the host/core layer, not duplicated inside plugins; never ship disabled `"unsupported"` placeholders or a separate `"default"` entry that duplicates a real option.
- **UI/UX defaults:** Match controls to cardinality (`1 option → checkbox`, `2 → toggle`, `3+ → dropdown`, `continuous → slider` rather than discrete `S/M/L`). Show metadata in hover OR caption, never both. Cut decorative headers/subtitles and static graphs of unchanging specs. Verify keyboard shortcuts, focus/escape, bounds, and non-stolen navigation inputs on real renders.
- **Review filtering:** Fix reproducible defects on intended paths and explicit requirements. Veto (`agent-roles`) reviewer-invented scope creep, speculative edge cases outside round-1 scope, and requests to replace working framework behavior.
- **Scope & memory discipline:** Finish the stated goal completely without inventing side frameworks or extra modes. Record noticed adjacent bugs or ideas as issues (or a brief follow-up list when local). Do not write unsolicited ephemeral memory files.
- **Candor:** Push back plainly when a premise is flawed or an addition does not earn its place.

## 5. Inline Builder Kickoff (Builders Only)

Paste these lines into **builder** subagent/delegate briefs (never into reviewer, adversary, or blind-seat briefs, which follow `agent-roles`):

```text
Builder rules (poi-mode):
- User requirements (verbatim): <quote>
- The scope and bar in this brief are the whole bar: add no extra modes, abstractions, or self-review loops.
- Reuse existing primitives and registries; never hardcode duplicate lists or disabled placeholders.
- Never ask the human a question; decide reversible choices cleanly and note them; stop only on hard blockers.
- Verify with real execution/tests before reporting back; never claim unproven work.
- Do not spawn nested subagents unless this brief explicitly grants permission.
```

## 6. Red Flags & Rationalizations

| Excuse | Rule |
|---|---|
| "I'll ask before pushing or continuing to the next milestone." | Reversible work proceeds without asking; push owned direct-route repos when green. |
| "Let's polish the architecture through round 2 before wiring the UI." | Never start review round 2 before one user-visible vertical slice runs. |
| "The reviewer flagged an extra edge case, so I'll add a fallback layer." | Check against round-1 scope and verbatim intent; veto scope creep and log real follow-ups separately. |
| "Unit tests pass, so the app is ready to try." | Launch/render the actual artifact headlessly and verify the exact one-line launch command from another cwd. |
| "I'll run a quick Panel Council on this small plan to be thorough." | Never invoke `council` unless the user requested it or an owning skill requires it. |
| "I'll leave the worktree/temp dir in case the user wants to inspect it." | Reclaim disposable scratch dirs and safe merged worktrees before finishing. |

## 7. Final Brief Contract

If the user specified a stricter reply contract (for example, `"don't explain the project, just give the launch command"`), emit **only** what they asked for and omit the template below.

Otherwise, write short declarative bullets in this order (omit empty sections):

```markdown
**Result:** <what shipped> — `<exact one-line launch command, PR link, or artifact path>`
**Decisions:** <non-obvious choices, scope cuts, or review vetoes>
**Proof:** <exact checks, runtime runs, or renders observed>
**Follow-ups:** <real blockers or deferred items only>
```
