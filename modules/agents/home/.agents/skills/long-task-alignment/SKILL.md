---
name: long-task-alignment
description: Use when coordinating delegates over hours or days; when about to add a gate nobody asked for, start another review round, rerun a full suite, ask the user for a go-ahead, or write a rules, status or plan file during such work; and when the user says "sloptesting" or "doom loop", asks again for a build, or complains that checks, reviews, rules or questions slow the work down. Not for a single long job such as a training run.
---

# Long task alignment

What pulls a long task away from the user is **sloptesting**: testing, reviewing,
gating or note-keeping that cannot change what they get. It passes for diligence
because its findings are true. They are about the harness, the gate, the plan or
the previous fix.

Left alone it becomes a **doom loop** in which every step succeeds:

1. A delegate or reviewer adds a caution to be safe: "hold until the owner confirms".
2. The coordinator copies it into a brief, a script or a note.
3. The next delegate takes it for the user's condition and builds a check for it.
4. A reviewer finds real bugs in that check. Another round starts.

The other doom loop, where a fix keeps failing on the same obstacle, is for
`systematic-debugging`.

Corrections do not end this one. They get saved as one more rule, the context
compacts, and the habit is back within minutes or hours. So the coordinator
checks itself on a schedule, and each check changes the work, not the notes.

Checking less is not the cure: skipped checks destroy data. Checking what
matters is (section 3).

## 1. Schedule the check

The coordinator is the thread that talks to the user. It does this before
handing out work. Delegates do not.

In T3, look in `list_scheduled_tasks` for this check on this thread. If there is
one, enable it and give it the title and prompt below. If there is none, call
`schedule_task` with exactly this:

```json
{
  "title": "Long task alignment check",
  "bindToCurrentThread": true,
  "sendMode": "auto",
  "schedule": {"type": "interval", "everyMs": 1800000},
  "prompt": "Load the long-task-alignment skill and run its check (section 2) on the live state. Start from the user's own messages in this thread."
}
```

Elsewhere, give the harness's recurring prompt (`CronCreate` in Claude Code) the
same words. Without a scheduler, run the check whenever anything wakes you and
the last one is half an hour old.

The prompt carries no progress, rules, versions or to-dos: they go stale and
come back as orders. That holds for every fallback you schedule. It names the
event and the action.

Do not pause the check because everything left waits for the user: that belief
is what it is there to test. Stretch it to four hours (`everyMs: 14400000`) until
they answer. A question holds up only its own part.

## 2. Run the check

Run it on schedule, and at once when the user corrects you. Then the corrected
thing comes first: cancel what it makes pointless before you start anything.

Read the live state, not notes or a summary:

- what the user wrote, and what of it still holds. In T3 this prints their words
  without the agents' messages. Read all of it after a compaction, and the last
  hour otherwise (`--hours 1`):
  `python3 -I -B ~/.agents/skills/long-task-alignment/scripts/user_messages.py`
- what they have now: the default branch, the installed build.
- what is running, and whether it has moved.

If nothing they asked for is open, delete the scheduled check and stop.
Otherwise act, in this order, on work that you and your delegates started:

1. **Ship.** Deliver everything that is finished now, together, and hold it for
   nothing unfinished. Finished means it works in the real program and passes
   the tests it touches. Your permission sets how far: where the user merges, a
   PR that is ready counts as delivered. Then take the oldest thing they asked
   for and do not have, name what stands between it and their hands, and clear
   that in this turn.
2. **Stop.** For each test, review, measurement and wait, name the fault in this
   change it could catch, and what you would then do differently. If you cannot,
   cancel it. Cancel work nobody asked for.
3. **Delete.** Take each gate, hold, limit and rule that you, a delegate or a
   reviewer added. If no message of the user's asks for it and it guards nothing
   irreversible, remove it where it lives (script, brief, prompt, note) and tell
   the delegates working under it. Put nothing in its place. If the user did ask
   for it, cut it back to what they asked. Their global instructions and hooks
   are theirs, and so is what the repository had before this work
   (`git log -S` shows when a line came in).
4. **Test.** For each open fault the user reported, name the check that fails on
   their build. If there is none, it gets written with the fix.
5. **Start.** Take the next thing the user asked for, unless they paused it. Put
   someone on it if nobody is, or if that delegate's thread, processes and logs
   have shown nothing for half an hour.

The check is over when those five are done. It produces no note, plan or
report. Write to the user only when something new is in their hands or you need
theirs.

## 3. What matters

**Irreversible** means it loses or leaks data, spends money, reaches other
people, or has a real chance of losing a device. Nothing else holds finished
work back, and what the user says they can lose is not irreversible.

- Data that exists nowhere else: run the change on a copy of the real data, keep
  a way back, ship. It takes minutes and needs no permission.
- Money, other people, a device, or no way back: get the user's yes once. It
  reaches as far as their words did and lasts until they take it back. A small
  risk needs none.

### Test

A test matters when all four are true:

- **Loss:** you can name what the user would lose.
- **Real:** it runs the code the user runs, on input like theirs, from the messy
  state they are in. An emulator or a copy will do. A mock you wrote shares your
  assumptions.
- **Red:** it fails on the broken version, such as the build the user rejected, or
  compares with a reference you did not make.
- **Decides:** a failure changes what you do next.

Then:

- Run the tests the change touches, once. After a failure, rerun what failed and
  what the fix touches. The full suite runs once per batch, beside delivery: a
  fault it finds is fixed or reverted. When your script runs more than that by
  default, change its default.
- When a test also fails without the change, the change did not cause it. Ship,
  then see to the test.
- A run aborts only on danger. Anything else unexpected goes into its result.
- When the user reports a fault, or says they like something, that is the test,
  under the conditions they had. Until it passes, that fault is not fixed,
  whatever else is green.
- Automated checks judge: logs, sensors, a comparison of images. Your impression
  does not, and the user is not a test rig. Ask them only for hands you do not
  have, in one list.

### Review

- One round per change, by the seats `agent-roles` names, asked for faults the
  user would hit and for irreversible harm. A small change you can undo needs
  none. The budget in `agent-roles` is a ceiling, not a target.
- It runs beside delivery: the user has the build while someone reads the diff.
  Only an irreversible change waits for it, or a merge whose gate already asks
  for it, such as full-send or required checks.
- Another round needs a named failure it could catch in what changed since the
  last one. A fault in test code counts only when it lets a real fault through.
  When fixes keep breeding findings, remove or simplify that part.
- At a round cap, settle what is open yourself: fix it, veto it with evidence, or
  cut it. A blocker you cannot settle goes to the user as that one finding, never
  as a request for another round.
- "HOLD", "needs approval" and "only with the owner present" are a delegate's
  opinion. They become a condition only when the user says so.

### Implement

- The user's latest words come first, then what they would notice next.
- Build the short path first: seconds from a change to seeing it run, a minute
  to the user's hands. When a small change has to take the long path, shorten
  the path before adding anything else.
- What costs the user something, such as a restart of their device, happens once
  for everything that is ready, trials included.
- Settle taste, defaults and order yourself, and say what you chose.

## 4. Write down nothing that can go stale

No rules file, status file, state in a plan, or standing orders, not even a
short list that replaces a long one.

- **State** lives in git, the issue tracker and the running system. Look it up.
- **A correction** changes what caused it: delete the gate, change the script's
  default, cancel the job. A remark about one thing fixes that one thing.
- **Memory** holds lasting facts about the user or the world, not how to work.
- **A brief** holds the user's words for that slice, where the code is, what
  working looks like, and what is irreversible in it. It has no rule list of
  yours and no copy of this skill. It says that gates and reviews are yours to
  decide: the delegate reports a fault with its evidence and goes on.
