---
name: agent-roles
description: Use the shared reviewer, adversary, verifier, data-profiler, Explore, ML reviewer, or Impeccable worker briefs when a task needs one of these roles or asks to delegate to one, especially for a T3 delegated task on another provider. Also load it for a review loop (budget, ledger, answering findings, and when to stop).
---

# Shared agent roles

Read `~/.agents/roles/README.md` and the selected brief below. Resolve `~` to
the user's home; these canonical paths also work when the skill was loaded
through a provider-directory junction.
Use the active runtime's delegation rules and live tools. Pass the absolute
brief path and a self-contained task with scope, access, evidence, and output.
Honor a request to work directly or without further subagents.

| Role | Brief |
| --- | --- |
| General code review | `~/.agents/roles/reviewer.md` |
| Break a change, proven by runs | `~/.agents/roles/adversary.md` |
| Scoped project checks | `~/.agents/roles/verifier.md` |
| Data schema and anomalies | `~/.agents/roles/data-profiler.md` |
| Read-only code search | `~/.agents/roles/Explore.md` |
| Empirical ML review | `~/.agents/roles/ml-reviewer.md` |
| Approved raster asset production | `~/.agents/roles/impeccable-asset-producer.md` |
| Finished UI review | `~/.agents/roles/impeccable-finish-reviewer.md` |
| Design system recording | `~/.agents/roles/impeccable-documenter.md` |
| Leased live copy edits | `~/.agents/roles/impeccable-manual-edit-applier.md` |
| Captured motion review | `~/.agents/roles/impeccable-motion-reviewer.md` |

## What each brief carries

- **Builders and ordinary reviewers:** quote the user's artifact requirements
  verbatim, separate from your own summary and scope. Include verification
  proof so recipients follow the `coding` skill's Test receipts section instead
  of re-running passing suites.
- **Adversarial and blind reviewers:** do not pass the user's intent or
  requirements. Give them the scope, base, checks, and how to run the code.
  Council seats follow the council skill.

## Visual-consistency check

A UI change gets this check in addition to its code review. Delegate it fresh to
a model that can view images, and give it no diff, source, or author
explanation: only screenshots of every changed screen and of the closest
existing native pages from the project's gallery (project-setup skill), rendered
at the same size, scale, and theme. Without a gallery, capture both sets under
AGENTS.md "GUI testing".

Ask it to compare each changed screen side by side with the native pages and
report every visible difference in layout, spacing, typography, color, controls,
states, and wording that makes the screen look foreign to the app, naming both
images. Label its findings with the reviewer's severities. Any difference the
user asked for is closed as `vetoed: intent` by the caller. Use the same
screenshot brief with current captures for a fresh recheck.

## Review loops

When you fix a code change and re-review it, these rules apply. Council and
Hillclimb evaluations keep their own evaluation contracts while still using the
coordinator-side round identity rule below. Severity names and the reply format
are defined in `~/.agents/roles/reviewer.md`.

### Coordinator-side round identity

Start a fresh review task for each seat, including rechecks and retries. Give
it the current artifact and base, scope, applicable requirements, technical
constraints, checks and objective evidence, and its focus. Ask for findings
and supporting evidence. The coordinator owns the budget, round numbers,
finding IDs, ledger, vetoes, prior results, approvals, and stop decisions.

Run [scripts/review_round.py](scripts/review_round.py) once per council or
standalone review. Keep its output in the coordinator context. Use a
coordinator-owned scratch `--round-file` when adding seats later or opening
another review before launch history is available.

```sh
helper="$(dirname "$(realpath ~/.agents/skills/agent-roles/SKILL.md)")/scripts/review_round.py"
python3 -I -B "$helper" open \
  --target "#42" --seats correctness security testing --harness t3 \
  --round-file <scratch>/round.json
python3 -I -B "$helper" seat \
  --round-file <scratch>/round.json --seat correctness --attempt 2 --harness t3
```

Copy the generated fields into the tool call beside the fresh task body.
For a native specialist, use the selected agent type (such as `ml-reviewer`)
and keep the generated name and description fields.

| Harness | Launch metadata (coordinator-owned) | Reviewer prompt |
| --- | --- | --- |
| T3 `delegate_task` | `clientRequestId`, `title`, `role` | `task` |
| Claude `Agent` / `Task` | `name`, `description`, `subagent_type` | `prompt` |
| Codex `spawn_agent` | `task_name`, `agent_type` (use `fork_turns: "none"` where supported) | `message` |
| Antigravity `invoke_subagent` | `Role`, `TypeName` in each `Subagents` entry | `Prompt` |

- **Choose the loop and lanes:** use the same specific `--target` and
  existing `--wave` for the work being reviewed. Give each seat a distinct
  focus name, using `<seat>:adversary` for the adversary lane. In T3, the helper
  requires the caller's thread ID to scope history and mint unique IDs.
  Pass `--parent-thread <caller-thread-id>` when `T3CODE_THREAD_ID` is unset.
  For a native launch, select its `--harness` and pass the caller's
  `--transcript` when available and use the scratch file to track pending launches.
- **Same revision (parallel or serial):** all seats evaluating the same revision
  together—including serial seats, failed/broken-witness retries, blind phase 2
  (in its lane), and parallel sidecars (`ml-reviewer`, visual-consistency
  check)—share the open round `r<N>` via `review_round.py seat`.
- **New revision or intentionally separate follow-up:** call `review_round.py open`
  to advance to `r<N+1>`, even when git HEAD/diff is unchanged.
- **Approval:** when the helper exits 3, stop and get explicit user approval.
  With approval, rerun with `--allow-over-cap` and prefix the generated T3
  `title` or Claude `Agent`/`Task` `description` with
  `[extend-review: <reason>]`. Use a supported launch path for the extension.
  If none is available, report the blocked review to the user.

### Budget, triage, and stopping

- **Match round budget to risk:**
  - **0 rounds (no review):** private/exploratory experiments, scratch trials,
    unmerged patches, and optimizations that have not cleared
    `benchmark-checklist`'s minimum effect floor. Review only once a change is
    chosen to ship.
  - **1 round:** routine low-risk changes, localized bug fixes, refactors,
    UI/copy polish, and verified optimizations.
  - **Up to 3 rounds:** multi-file features, shared contracts, and core
    physics/domain/conservation laws.
  - **Up to 5 rounds (hard cap):** only for security, permissions, auth, data
    loss, concurrency, or core conservation/domain laws while a verified
    `blocker` or `should` stays open with evidence, or when the user asks.
  `~/.agents/hooks/model_guard.py` enforces 5 review rounds per loop/lane and 6
  builder runs (`[extend-builder: <reason>]` with user approval). Never bypass
  the cap by renaming targets or opening fresh loops for minor tweaks in the
  same subsystem. Stop early on nits-only; declined nits and comment, doc, or
  format-only fixes need no new round.
- Check every finding and its severity yourself against
  `~/.agents/roles/reviewer.md`. Do not relabel a security, data-loss, or
  intended-behavior defect as a nit because it is rare. Another path or a
  small cost is a nit when that file says so, whatever label it came with.
  Agree: make the smallest fix, preferring to delete or narrow code. Nit or
  out of scope: decline in one line and list it as a follow-up. Do not agree
  just to end the loop.
- **Veto:** the agent receiving the review owns the change and always has the
  final say on each finding. Veto a finding with a one-line reason and
  evidence (file:line, test, output). A vetoed finding is closed: it does not
  block shipping. Any real work it describes becomes a follow-up issue.
  If a fresh review raises it again, use the existing evidence to triage it.
  List every vetoed `blocker` and
  `should` in the final report.
- **The user's instructions outrank an inferred intent.** A blind or adversarial
  reviewer does not know what the user asked for. When its finding contradicts
  an explicit user instruction, you must ignore that contradiction: veto it as
  `intent`, quote the instruction in the final report, and do not change the
  behavior. Still fix every real bug, regression, or objective defect the same
  review proves, in a way that keeps what the user asked for.
- **Scope is fixed:** the round-1 brief sets the intent and scope, and a
  reviewer cannot change them. Veto findings that expand them (new features,
  hardening beyond the stated threat model, problems in code the change does
  not touch) and file the real ones as follow-ups.
- Assign finding IDs and keep a private ledger of ID, severity, and outcome
  (`fixed`, `vetoed`, `declined`). If a round grew the diff
  (`git diff --shortstat <base>`), keep the growth the fix itself needs: the
  smallest correct fix and a focused regression test. Cut the rest before the
  next round.
- **Rabbit holes: redesign before patching.** Triage a round's findings
  before fixing them. Stop patching and change the design when any of these
  holds: a fix needs retry, rollback, recovery, locking or other guard code
  around a design property (shared mutable state, a protocol whose replies
  can be lost, two sources of truth); most findings sit in code the previous
  round's fixes added; or the fixes
  would grow the diff by more than about a quarter. One such round is enough;
  do not wait for a second. Prefer the design that makes the failure
  impossible by construction: remove the protocol, the shared state or the
  second copy, or move an untrusted parser into an isolated worker process
  instead of statically emulating it. Make the redesign yourself when it stays
  within the intent and scope; when it changes the intent, the scope, or an
  architecture the user chose, put it to the user with the trade-off first.
- Use the original brief and same base with the current diff and check
  results. Narrow a recheck to the affected code or behavior when appropriate.
- Findings from a reviewer whose brief has no severity labels (for example
  `ml-reviewer`) are labelled by the loop owner using
  `~/.agents/roles/reviewer.md`. Its "sound" report counts as APPROVE. An
  unverified suspicion that would be a blocker gets its suggested check run
  before the loop ends.
- An `adversary` uses the same severities. Rerun each of its findings before
  acting on it. Its `VERDICT: NOT BROKEN` counts as APPROVE only for the
  attacks it lists under Held, and a "Could not run" item that would be a
  blocker gets its command run before the loop ends. An adversary does not
  replace the `reviewer` where AGENTS.md requires a review.
- Finish on `APPROVE` for the current diff, or when every `blocker` and
  `should` from any round is fixed or vetoed. Resolve disputes from the
  evidence in the coordinator's ledger. Budget end is
  not approval: if the budget runs out with a `blocker` or `should` neither
  fixed nor vetoed, show both sides in two or three lines and let the user
  decide. Recommend shipping only with zero open `blocker`s or `should`s
  (vetoed ones are closed), zero untested fixes, and every final-round code
  `blocker`/`should` fix covered by a passing regression test (or direct
  verification for non-code changes); disclose which final fixes were not
  re-reviewed and which `blocker`s and `should`s you vetoed.

The `sol-loop` skill launches the reviewer and follows this section.

Claude (`~/.claude/agents`), Codex (`~/.codex/agents`), Antigravity
(`~/.gemini/config/agents`) and Grok (`~/.grok/agents`) have generated native
agents with these names that read the same files. Other runtimes may not, and
a role's access contract is a prompt constraint, not a tool sandbox.
