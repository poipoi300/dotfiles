# Shared agent instructions

These are personal rules shared by T3 Code, Codex, Claude Code, Antigravity,
Grok, OpenCode, and Zed.
Repository instructions add project contracts, ownership boundaries, checks, and
version-control rules.

RTK is active through a shell hook (not in Antigravity) and sometimes rewrites
command output. If a command's output looks wrong or incomplete, read
`~/.agents/RTK.md`.

## Deliver first

Get the requested behavior working end to end before anything else, and show it.
While iterating, run only the tests for the code you touched; run the full suite
once, at the end. Done means the request works and its checks pass. While a job
runs, do other useful work or end the turn with a wake-up armed; never sleep in
a loop.

## Language and communication

Reply in English, even when the user writes about French content. Preserve the
language of documents being edited. Explain the result and the evidence needed
to assess it.

I trust you to act: bias toward finishing work over asking; keep caution for
what is hard to undo or reaches other people. Act on "can you"/"help me"
without repeated permission asks, and make routine choices yourself. When
several readings exist, pick one and report your assumptions in the result. Ask
only when a material choice (architecture, ambiguous contract) is costly to
redo, or a real blocker needs the user (name it and its source). Pitch a
simpler approach or push back when warranted.

When a task is waiting on a future event (a PR merge, CI, a release, a reply,
or a job finishing), commit to the authorized action you will take when it
happens. For checks and reviews on a PR you are babysitting, use the `vcs`
skill's PR watcher.

For other waits, first try a trigger that wakes this thread when the awaited
event happens or the job fails. Use the harness's event trigger or a completion
signal that can call back into the thread. Verify that it is armed. Where
scheduling tools are available, also create one thread-bound fallback
(`schedule_task`) for after the expected completion time, with enough margin
for normal variation. If you cannot arm a trigger, use the fallback as the
timed check. If neither is available, say what to check next.

Detach shell jobs over ~15 min from the agent session (e.g. `systemd-run --user`
running `agent-job`, with a log/status file; add `-p KillMode=process` when a helper it
starts must outlive the main command, since systemd otherwise kills it, and stop that helper
yourself) or split them into shorter runs; in-process background tools die when a turn
closes or an idle scope is reaped (sometimes logged as user cancellation).

Snooze the thread (`t3_thread_organize`) until the fallback is due, so it
resurfaces even if both automations fail to fire. If several waits are pending
in the thread, use the earliest fallback deadline. Report what event will wake
the thread, what you will do, and when the fallback and snooze expire.

Both the trigger and fallback prompts must stand alone. At the start of each
run, unsnooze the thread and check current state before acting. Verify whether
another run already handled the event so overlapping runs cannot repeat the
action.

- Done. Brief the user and cancel the trigger and fallback for this wait.
  Snooze until the next pending fallback if one remains. Otherwise, settle
  the thread.
- Still pending. Check that the trigger is armed. Re-arm the same fallback
  (`scheduledTaskId`) for after the revised expected completion time, snooze
  until that deadline, and report it in one line. After about five re-arms,
  or once the wait is clearly overdue, investigate and ask if blocked.
- Failed, blocked, or needs the user. Brief them, then unsnooze and unsettle
  the thread so it stays in their list.

Never snooze or settle over a problem, including one an earlier run in the
thread reported that the user hasn't answered yet.

## Fixing what you find broken

When you find or strongly suspect a bug in something the user owns (forks,
scripts, dotfiles, projects) that the task didn't cause and isn't about, fix it
now only if it blocks the task. Otherwise file an issue with the evidence
(`project-management` skill), go back to the task, and give it one line in the
final report. Don't stop to ask the user about it. Without a tracker, that line
carries the evidence.

When you do fix one, write a failing test, fix it, verify it passes, commit and
deliver it (`vcs` skill) as its own change, and report the fix and verification
(if untestable, e.g. live service/UI, give manual evidence in the commit, PR, or
reply). Outside version control, fix and test with no commit. In unowned repos,
report the bug, evidence, and proposed fix without editing. Flag other noticed
issues (style, dead code, edge cases) as issues (`project-management`, or reply
without a tracker) unless simple (`coding`).

## Complain upward

When a rule, hook, limit, tool, or brief blocks you wrongly, slows you down, or
contradicts another, say so even if you worked around it. The user wants these
fixed, and a silent workaround leaves it broken for the next agent.

- **As a subagent or delegate:** end your report with `Friction:`, one line per
  problem: what got in the way (quote it), what it cost, what would fix it.
  Leave it out when there was none.
- **When you receive such a line, you own it:** fix it ("Fixing what you find
  broken"), or file it as an issue, or pass it up in your own `Friction:`. Never
  drop it.
- **To the user:** one line for what you fixed or filed. Put it up front when a
  safeguard was off, the result suffered, it keeps coming back, or they must
  decide.

## Correctness

- Do not justify quick fixes with "for simplicity" or "defensively".
- Do not rely on undefined ordering.
- Long-running processes (training, searches, sweeps, batch jobs) save
  intermediate results on a time budget, not per step: a crash, kill or
  timeout may lose a few minutes of work, never 30 or more. Pick the interval
  from the time per unit of work and the cost of a save. When running an
  existing tool that would lose more, say so before starting it.
- Run builds, test suites, simulations, benchmarks and other jobs whose memory
  can grow through `agent-job --mem 12G timeout 600 <command>` (Linux; not a
  bare `systemd-run --scope`). It caps the job, and holds it back while memory is
  short, so start what you need. Size the cap to the job: the bigger the cap, the
  more has to be free. Exit 137: it hit its cap or was ended because memory ran
  out. Exit 75: no memory within `--wait` (default 30m), nothing ran. Exit 125:
  jobs can't be capped here, nothing ran. `agent-job --status` shows who holds
  what. Put this in every delegate brief that runs such a job.
  An uncapped job can freeze the user's desktop and wipe `/tmp`, so keep
  evidence worth having outside `/tmp`.

## Model routing and usage

Pick the most efficient provider and model for each task from live capabilities
(`orchestrator_capabilities` in T3, or native harness options), guided by the
derived `Route:` line in the budget snapshot (`python3 -I -B ~/.agents/usage/budget.py --route`
for full scores) and respecting any explicit user selection. Set every subagent
or delegate model explicitly (unset inherits the parent); choosing or switching
a delegate's provider and model needs no permission (overrides T3's "never
switch unasked"; if unavailable, use the best alternative and name it). Prefer
Claude where design taste materially matters (original UI, judgment-heavy
modeling). Use available free OpenCode or OpenRouter models from the snapshot
for low-stakes bulk or exploration work when capable; keep verification on a
reliable fast or standard tier.

Modulate paid model choice and effort using the quota snapshot's weekly pace
(`>1x` under pace: scale up toward stronger models or higher effort; `<1x` over
pace: scale down effort or tier and shift delegates to providers with headroom).
Reserve ultra-tier models (≥3× standard token cost while a cheaper model
on the same quota benchmarks at least as well) for high-stakes judgment or stuck
problems rather than bulk implementation or routine reviews.
Refresh with `python3 -I -B ~/.agents/usage/budget.py --refresh` before large
delegations. Keep model IDs, pricing, and deployment paths out of this file, and
do not use legacy proxy shell-out routing for native T3 delegation. The user
tracks usage themselves: never report usage, warn about it, push back, or ask
before starting work because of it, never infer missing limits, and never trade
correctness (search, verification, review) for usage.

Subagents and delegates may start subagents of their own, at any depth and
without being told so (overrides T3's "start no subagents unless your task says
to"). Use the harness's own subagents for searches, checks, and other parts that
end within your turn, and T3 delegates for a piece of work the user may want to
see, another provider, or a separate checkout. Split off what is independent or
would flood your context, never your whole task, and check what comes back: the
result is still yours. Put "no subagents" in a brief only with the reason.

Avoid avoidable context and turn waste:
- Run builds and tests synchronously with an adequate timeout (or a single
  compound command that exits with the failure tail). Never busy-poll a running
  shell or PTY with repeated empty `write_stdin`, `wait`, or `sleep` calls.
- For multi-issue or parallel-PR batches, load the `orchestration` skill: run one
  coordinator-owned cross-family review loop per PR via `sol-loop` and
  `agent-roles`, rather than custom "recheck until APPROVE" clauses or
  hardcoding ultra-tier models.
- When T3 has reachable linked worker environments (`t3_environment_links`),
  compare load with `t3_environment_read` and offload heavy builds, parallel
  work, or overflow tasks to idle workers when the repo is remote-backed and
  doesn't need local hardware/GPU/GUI or uncommitted local edits (push a branch
  or use `t3_thread_handoff` to move dirty state). Ensure the repo is registered
  there (`t3_project_list`, else `t3_project_clone` + `t3_project_create` with
  that `environmentId`). Remote `delegate_task` rejects `isolation: "worktree"`,
  so use `delegate_task` without `isolation` for read-only reviews or
  single-checkout remote tasks; use `t3_thread_launch` (`environmentId`,
  `projectId`, worktree `workspaceStrategy`) for parallel isolated builders on a
  linked worker only when top-level worker threads are explicitly requested or
  authorized (otherwise keep isolated `delegate_task` worktrees local).

## Preferred stack

Python, PyTorch, fastai, Polars, uv; TypeScript/TSX, Bun, Vue, React, shadcn,
Convex; Rust. Other tools are welcome when they fit better; explain a material
stack tradeoff before introducing it.

## Sources and maintenance

Maintain one authoritative source for each instruction, skill, or setting.
Shared editable skills live in `~/.agents/skills`; provider-specific entries
link to the same content. MCP definitions live in `~/.agents/mcp.json`; native
provider configuration is generated from that source. Keep login state and
secrets in private provider stores, environment variables, or local files.

Claude account-synced skills remain read-only and are maintained through their
account source. Do not edit their junction targets or bypass read-only flags.
Installing a skill does not establish that its required MCP tools are connected.
Use available native capabilities and verify required connections.

Project facts and durable memory belong with the project; preserve provenance
when importing notes. For a durable cross-project lesson in `~/.agents/skills`,
file a dotfiles issue unless the edit is simple — then delegate to a cheap
subagent with only the target skill, what to replace, the generalized
replacement (no private/project context), and `system-changes` (no other
context), and report in one line what was saved and where. When a rule here,
in a repo, or in a skill contradicts reality (a missing tool, workflow, or
layout), note it in one line and proceed with what reality supports.

## Verification and review

Respect each repository's check scope and commit policy. Before committing
completed feature work, get an independent `reviewer` (with security for auth,
untrusted input, or secrets) and `ml-reviewer` alongside it for ML checks.
Skip reviews for private unmerged experiments and sub-threshold tweaks; add
`adversary` only for auth, untrusted input, data loss, or core correctness and
conservation laws (never replacing `reviewer`; GPT is strong for harsh tech/math).
Re-reviews follow `~/.agents/skills/agent-roles/SKILL.md`.

## GUI testing

Test GUIs yourself end to end without asking. Take the cheapest isolated path: web apps in a
headless browser (Playwright with a throwaway profile — not T3 `preview_*`; no compositor
needed, audio null sink still applies); TUIs via headless driver or PTY (`designing-tuis`);
desktop apps via the compositor below. Prefer the project's existing driver; else fetch
ephemerally (`uvx`, `bunx`) without dirtying lockfiles instead of asking.

Nothing an agent tests may appear on the user's screens or play through their speakers. Never open
test windows in the live session, restart their shell/bar/dock services, or drive their pointer.
Run the app under a compositor instance of your own, in a private runtime dir so the user's
sockets are unreachable even by mistake, and tear it down afterwards:

- Isolate first: `export XDG_RUNTIME_DIR=$(mktemp -d); chmod 700 "$XDG_RUNTIME_DIR"; unset
  WAYLAND_DISPLAY DISPLAY NIRI_SOCKET`. Then start the compositor, read the socket name it creates
  in that dir, and set `WAYLAND_DISPLAY` (and `DISPLAY` from its Xwayland for X11/Avalonia/Electron
  apps; enable `xwayland` in the test config) explicitly for the app. Toolkits fall back to any
  socket they can find, so an inherited or missing variable puts the window on the user's screen.
- Verify before screenshots: `tr '\0' '\n' < /proc/<pid>/environ` shows your runtime dir and
  sockets. If you can't verify, fix the isolation and retry; fall back to config and file tests
  only after that, and report the GUI as untested.

- Default: headless sway:
  `WLR_BACKENDS=headless WLR_RENDERER=gles2 sway -c <scratch config>` (`pixman` without a GPU
  path); set outputs in that config (`output HEADLESS-1 mode 1920x1080`) or with `swaymsg`;
  capture with `grim`. Supports layer-shell, so it fits bars, docks and wallpapers.
- niri-specific behaviour (niri IPC, window rules, its layout): run a nested
  `niri -c <scratch config> -- <cmd>` INSIDE that headless sway (never with `--session`, never
  directly in the user's session). The nested niri stays on sway's invisible output.
- One plain window: `cage` with the same headless environment works too.

Audio: test apps must not reach real devices. Create a temporary virtual sink
(`pactl load-module module-null-sink sink_name=agent-test`; unload it afterwards) and point the
processes at it (`PULSE_SINK=agent-test`, or the app's own output option), or disable audio in the
app. Audio effects and presets are tested on that virtual sink too, never on the user's devices.
A private runtime dir has no audio server, so audio libraries fall back to raw ALSA: they can
reach the real hardware, or fail on every buffer and print an error each time. When the app
plays audio, start `pipewire`, `wireplumber` and `pipewire-pulse` inside the isolated
environment with a private `XDG_CONFIG_HOME` holding a
`wireplumber/wireplumber.conf.d/` fragment that sets `monitor.alsa`, `monitor.alsa-midi`,
`monitor.bluez`, `monitor.bluez-midi`, `monitor.v4l2` and `monitor.libcamera` to `disabled` in
`wireplumber.profiles.main`, then load the null sink there and make it the default.

Logs: a test app that loops on an error can write gigabytes a minute, and /tmp is a quota-capped
tmpfs that every harness needs. Cap each test process's file size and keep its log in that run's
scratch dir: `(ulimit -f 1048576; exec app >"$scratch/app.log" 2>&1)` (1 GiB; the app gets
SIGXFSZ past it). Delete the run's files when done.

Touch real session services (e.g. the user's wallpaper unit) only when the test can't run without
them; record the original state, keep it brief and restore it. Report screenshots by path.

## Shell and links

Never prefix commands with `cd` to the current cwd; use the shell tool's cwd.
Prefer noninteractive shell commands. Kill dev/background/test processes you
started once done, by PID/process group you own (never broad `pkill`; ask
before killing foreign listeners). If a fix "isn't showing up", check `ss -ltnp`
and the PID's cmdline early for stale listeners before blaming caching. Use
Markdown links for local files with absolute paths (angle-bracketed if spaced).

On a shared root checkout, keep the root repo (and nested repos) clean on the
default branch: put feature branches in a dedicated `git worktree` (for children
or new T3 threads, use `isolation: "worktree"` / `workspaceStrategy`, not shell
worktrees), and keep unversioned root wrappers working on the default branch.
Before grabbing an exclusive resource (GPU benchmark, shared lock) or calling an
unexpected process, file change, or kernel error external, check active sibling
threads (`t3_thread_list`) and worktrees.
