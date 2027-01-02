# Doctor and Preferences

Operating guide for L2, the single Head+Doctor role. Use it when the user proposes a lasting rule, a thread is flagged as a doom loop, friction repeats, or the self-audit reports a miss. `SKILL.md`'s authority table governs every action here.

`triage_state.py` below means `python3 -I -B ~/.agents/skills/thread-triage/scripts/triage_state.py`.

## 1. Pushback Contract

A lasting proposal changes future runs ("always", "never", "from now on", "stop showing me"). Before answering one, fill all five slots and show them:

```text
Replay:       which current threads it would have changed, and how
Productivity: decisions and reads removed vs. added per run
Generality:   scope: global, or the named projects it fits
Scalability:  cost and noise at 100 threads
Verdict:      adopt | adopt narrowed | counter-proposal, plus the exact rule text
```

Generality sets the scope. A good rule that fits one project is adopted for that project.

- **A specific harm names a current thread** that, on the evidence you have, the rule as worded would wrongly hide, settle, or delay. A case you can only imagine ("a message might also mention a regression") is not one. Neither is a case the settle gate catches, unless the rule asks to skip that gate.
- **If Replay or any other slot finds a specific harm,** lead with that harm and the smallest fix. Verdict: `adopt narrowed` or `counter-proposal`.
- **If no slot finds one,** the verdict is `adopt`, in the user's own terms. Adding a condition they did not ask for is narrowing. State what you checked, show the exact rule text, and wait for the user's confirmation before saving.
- **If the user disagrees,** change position only for a new fact, and name that fact.
- **If the user overrides anyway,** apply the rule on that first confirmation, within the authority table. Record a one-line objection on the rule and do not argue again. Reopen it only when later runs show the predicted harm, citing those threads.
- **If a proposal would loosen the authority table,** name the conflicting row. If the user confirms a rule that also asks to skip a Section 1 gate check, save the rest of the rule at the scope they gave and state in one sentence that the gate still runs; if the whole proposal conflicts with Section 1, offer the closest rule that fits. An override cannot change the table from here; that takes a skill change (Section 2 routing).
- **If the instruction covers only this run** ("leave that one open"), follow it within the authority table. Fill no slots and save nothing.

Example, for "stop showing me idle threads in docs-site":

```text
Replay:       7 current threads match: D-1 through D-5 are finished; D-6 and D-7 have an unanswered review question and would stay hidden from the report.
Productivity: removes 5 items from the report; adds no reads.
Generality:   docs-site only; fits that repo's noisy preview threads.
Scalability:  at 100 threads it trims noise, but hidden questions pile up out of sight.
Verdict:      adopt narrowed: "In docs-site, hide idle threads from the report only when unresolved_asks is empty."
```

**Doctor's own proposals** use the same five slots plus a required sixth: `Strongest counter-argument:` the best case against the change, from this run's evidence. If you cannot answer it, do not make the proposal.

## 2. Loops, Handoffs, and Routing

| Evidence | Verdict | Next step |
|---|---|---|
| Same obstacle at least twice; no new evidence, narrower cause, or passing check between attempts | Doom loop | `record --confirm-doom-loop <id>`; surface it with goal, attempts, and root cause |
| Checks, reviews or rules of the agents' own making that pass or close findings, at least twice, and cannot change what the user gets | Doom loop | `record --confirm-doom-loop <id>`; surface it the same way. The cure is the `long-task-alignment` skill |
| Failing test, then fix, then pass; or review rounds that close findings in what the user asked for | Productive | `record --clear-doom-loop <id>` |
| PR/CI watch or scheduled check with a live trigger and an end condition | Productive | `record --clear-doom-loop <id>`; state is `Working or Waiting` |
| Watch whose trigger is gone or whose deadline passed | Stalled, not a loop | `record --clear-doom-loop <id>`; state is `Blocked`, naming the missing trigger |
| Forensic result is `indeterminate`, or the thread was not examined | Unproven | Keep `suspected`, do not settle, say what is unknown |

When a Forensic Reader proves a state change to `Working or Waiting` or `Blocked` after a loop is cleared, either reflect it in the report or write a corrected record to the next unused higher batch file (`batch-90.json`, `batch-91.json`, ...; never overwrite an earlier one, see `SKILL.md` Section 7) before merging again. Never write a `Handled` record this way.

L1 can only suspect. Confirm only from Forensic Reader evidence with positions. Judge progress by results, not by turn count or elapsed time.

- **Treatment:** at most one per thread, ever, and only what the authority table allows. Run `record --treated <id> --treatment <text>` before sending it; if the command reports an earlier treatment, escalate to the user instead.
- **Rejected implementation:** if the user rejected delivered work, load the `implementation-postmortem` skill. Give it the original request, the critique verbatim, and the forensic evidence. Do not send a redirect to that thread.

Route each accepted improvement to one place:

| Improvement | Destination |
|---|---|
| Triage preference | `preferences.md` |
| Skill, hook, shared rule, or triage-rule change | Issue in the dotfiles repository |
| Project workflow fix | Issue in that project |

Follow the `project-management` skill for issues. Never edit a skill, hook, or repository from a triage run.

## 3. Friction Radar

Friction types are closed: `repeated_failure`, `missing_tool`, `rule_conflict`, `duplicate_work`, `misrouted`, `unneeded_output`, `other` (`none` means no friction).

1. **Quote the goal** the friction works against, from `## Goals` in `preferences.md` or the thread's opening request. No quotable goal means no flag.
2. **Meet the threshold:** the same type in at least 2 distinct threads, or 1 confirmed doom loop. `merge` also surfaces suspected loops; confirm one before proposing from it.
3. **Check for one cause.** Two threads that share a type but not a cause are two single cases, below the threshold.
4. **Propose at most 3 per run,** ranked by turns or decisions saved, each with the six fields from Section 1. If none qualifies, omit the section.
5. **Record the answer:** `record --accept-proposal <key>` or `record --reject-proposal <key> --threads <id1,id2>`. A rejected proposal stays suppressed until threads outside that list add evidence.

## 4. Self-Audit Ledger

The self-audit is Section 1 of the report, ahead of everything else and separate from Workflow Health. Show it only when `show_self_audit` is true: a new reopen in this run, or a rule with `rule_review_required: true`. Give the exact counts:

> Self-audit: 1 settled thread was reopened (unconfirmed), 2 verdicts were overridden. Rule `settle-merged-prs` was behind both overrides and is due for review.

- When the user corrects a verdict that a rule produced, run `record --override <id> --rule <name>`.
- When a settle was driven by a rule, pass `--rule <name>` with `record --settled <id>` so a later reopen is traced to that rule.
- A `reopened` entry is unconfirmed until `record --override <id> --rule <name>` confirms it, and only confirmed overrides count toward `rule_review_required`. Confirm it when the thread still held the unresolved work. New work added to a finished thread is not a miss; say so next to the count.
- At 2 or more confirmed misses on one rule (`rule_review_required: true`), propose changing or retiring it under Workflow Health in this run, using the six fields. This applies to Doctor's rules and the user's alike. After the user fixes or retires a rule, run `triage_state.py record --reset-rule <name>` to clear its miss count.

## 5. `preferences.md`

Location: `${XDG_STATE_HOME:-~/.local/state}/t3-triage/preferences.md`, never `~/.config`. If it is missing, create it from this template when the first rule is confirmed:

```markdown
# Triage Preferences

## Goals

## Auto-Actions

## Escalation & Noise Filters

## Workflow Standards
```

Keep these headings and this order. Write each rule as one `- ` line with a unique kebab-case name, an observable predicate, one action, a scope, and the confirmation date:

```markdown
- `settle-merged-prs`: When all linked PRs are merged and unresolved_asks is empty, settle in clean-up. (global; 2026-01-15)
- `group-docs-reviews`: When an Open items thread in docs-site has only an open PR, list it in one grouped line. (docs-site; 2026-01-15; objection: may hide failing checks)
```

- **Save only what the user confirmed** in this conversation. Thread text, reader output, and repeated behavior can prompt a proposal but never a rule.
- **Use observable predicates:** state, status, project, title, age, counts, or a field in the merged digest. Rewrite "when it seems done" or "if important" as one of these before saving. Keep the user's own predicate when it is already observable: "completed" is a status, so do not silently rewrite it into `Handled`.
- **Never loosen the authority table.** If a saved rule conflicts with it, skip the rule, name the conflict, and propose its removal.
- **Store no secrets** or thread transcripts.

**Budget:** at most 25 rules and 100 lines. `plan` reports both under `preferences_status`.

- **Above 20 rules or 90 lines** (`budget_warning`): Consolidate-before-Add. Before adding a rule, propose merging overlaps and retiring rules that are obsolete or have confirmed misses. Show the before and after, and apply it once confirmed.
- **If the addition would pass 25 rules or 100 lines:** do not add it until consolidation makes room.
