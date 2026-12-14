---
name: implementation-postmortem
description: Use when the user is unhappy with an implementation, rejects delivered work as poor quality, or asks why an agent produced a bad result.
---

# Implementation Postmortem

Turn an unsatisfactory implementation into measured structural fixes and, when requested, a clean-slate recovery. Default to fixing the **codebase, static analysis, and tests first**—not piling on prose rules.

## 1. Diagnose Before Fixing

Do not edit code, rationalize, or start rewriting before answering what went wrong.

1. Inspect the shipped code directly (`file:line` receipts) against both the user's original prompt and their critique.
2. Attribute failures across every role honestly: author model, reviewer model(s), and coordinator (e.g., skipped live/visual verification, wrong model routing for UI taste, unchallenged shortcuts, or spec drift).
3. Separate what is functional and worth keeping (backend contracts, math, tests, security boundaries) from what failed and must be stripped or reworked.

## 2. Preserve the State and Launch a Dedicated RCA Thread

Before stripping or reverting the bad implementation, launch a **separate top-level thread** on a clean checkout/worktree pointing at the shipped bad commit so the analysis inspects the exact failure state without blocking recovery.

Pass these inputs into the RCA thread verbatim:
- The user's original prompt request.
- The user's follow-up critique.
- Your verified `file:line` findings and role attribution.

Assign cross-family models (e.g., a strong taste/architecture model alongside a strong systems/verification model) to trace every failure class to two sources:
1. **Codebase patterns or missing guardrails** (missing canonical widgets/theme tokens, duplicated enums/lists, absent lints, geometry-only tests that pass on broken UX).
2. **Agent instruction files and skills** (repository `AGENTS.md`, shared agent rules, and relevant skills).

## 3. Codebase-First Fix Hierarchy

Rank every proposed fix at the highest level that prevents recurrence (see `correct`):

| Priority | Level | What good looks like |
|---|---|---|
| 1 | **Architecture** | One canonical widget, theme source, enum, or API; delete or hide competing paths so copying the nearest file produces the right code. |
| 2 | **Types & static analysis / lints** | Make the bad pattern fail compilation or lint with a message naming the exact type, widget, or helper to use instead. |
| 3 | **Behavioral & visual tests** | Replace superficial tests with checks that fail on the real user-visible failure (e.g., real rendered screenshots for GUI work, end-to-end throughput/behavior checks). |
| 4 | **Agent instructions / skills** | Last resort, only for judgment calls that code, types, lints, and tests cannot enforce. |

## 4. Test and Measure Every Suggestion

Every candidate suggestion must be tested before it is recommended. Choose the measurement method that fits the change, as long as it produces **interpretable data**:

- **Static checks, types, and lints:** prove the check **fails** on the real bad commit and **passes** on clean code, with false-positive count across the repo.
- **Performance or concurrency fixes:** measure before/after latency, throughput, or resource usage on a realistic workload (`benchmark-checklist`).
- **Instruction, routing, or workflow changes:** run blind controlled trials (baseline vs. candidate) with explicit pass/fail rubrics.

Drop any suggestion that does not produce measurable improvement. Brief the user with:
1. A compact table of what was tested and the measured outcomes.
2. The **retained suggestion list grouped by concept**, ordered by leverage (codebase/tooling first, instructions last).

## 5. Clean-Slate Recovery (When Rebuilding)

When the user wants the failed layer replaced while preserving functional subsystems:

1. **Strip first.** Remove the rejected UI/layer cleanly down to a minimal shell while keeping working backend, math, and infrastructure intact. Verify the stripped state compiles cleanly.
2. **Enforce an information barrier.** Do not leave discarded code in place or describe the previous failed attempt to the fresh design/build team—avoid anchoring them on the old design. As coordinator, silently block any recurrence of the old failure modes during review.
3. **Design before coding.** Route UI/UX direction to a strong design model (`impeccable`), challenge the design with a `council` until it passes, review a concrete mock for issues that would transfer into the product, then implement from the reviewed mock.
4. **Verify as a real user.** Inspect real rendered visuals/screenshots or run the live flow end to end (`create-verification-skill`, `maintain-verification-skill`) before handing work back.

## Related Skills

- `correct` — convert recurring repository mistake classes into architectural, type, lint, and test barriers.
- `systematic-debugging` — isolate behavioral or runtime root causes before proposing fixes.
- `impeccable` — establish visual direction, critique mocks, and audit finished UI craft.
- `council` — stress-test designs and high-stakes decisions across independent perspectives.
- `create-verification-skill` / `maintain-verification-skill` — build and keep honest end-to-end user verification.
- `benchmark-checklist` — vet before/after performance measurements.
- `system-changes` — persist durable cross-project skills, rules, or hooks through dotfiles/arcus.
