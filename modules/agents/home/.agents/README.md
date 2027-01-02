# Shared agent configuration

Edit shared skills through `~/.agents/skills/`, and MCP definitions in `~/.agents/mcp.json`.
The same physical skill files are visible through Claude's and Antigravity's native skills
directories (links), Grok's native `.agents/skills` discovery, and Codex's `.codex/skills`
directory links (Codex ignores per-file symlinked `SKILL.md` files under `~/.agents/skills`,
so `sync.py` links each such skill directory to its real source directory in `~/.codex/skills`).
There is no copied library to keep in sync. The module README covers how Antigravity and Grok are wired.

The deterministic router reads `APP.md` from `~/.agents/apps/<id>/` and from opted-in
`~/.agents/skills/<id>/` bundles, and names the ones that match a prompt or a tool call. Agents open
them with `playbook <id>`. The presence of a skill's `APP.md` is the opt-in.
Blender modeling uses this path without a native `SKILL.md` entry. Its scripts and
references stay in their existing directory. See `skills/skill-creator/SKILL.md` for
the authoring convention and the `apps` skill for manual lookup.

`~/.agents/AGENTS.md` is the common instruction source, linked into the providers' native
global instruction paths. Project `AGENTS.md` files remain project-owned. Changing shared
instructions or skills does not rewrite a currently running conversation's loaded context;
start a fresh provider session to verify discovery.

## Maintenance

```sh
python3 -I -B ~/.agents/sync.py check
python3 -I -B ~/.agents/sync.py sync --dry-run
python3 -I -B ~/.agents/sync.py sync
python3 -I -B ~/.agents/launch.py sync     # MCP sync + role adapters + hook registration, once
```

`check` returns 0 when current, 1 when a sync is needed, and 2 for a collision, drift, invalid
configuration, or I/O error. `sync` translates managed MCP definitions and creates missing
Claude links for new shared skills. It refuses to replace a different real folder or link.
Resolve collisions by comparing and archiving the alternate copy, never by blindly forcing a
sync. There is deliberately no force flag. It also refuses changes made directly to owned
native MCP entries; reconcile that edit with the registry and restore the last generated
native entry before running sync again.

`bin/agent-claude`, `bin/agent-codex`, `bin/agy` and `bin/agent-grok` are optional CLI wrappers.
Use the first three as T3 Code provider executable overrides. T3 recognizes the Antigravity
CLI by the file name `agy`. Use `bin/agent-grok` for standalone Grok CLI sessions. T3's built-in
Grok Build provider runs through the bundled Cursor SDK and reads user MCP servers from
`~/.cursor/mcp.json`, outside this module's sync.
[T3 Grok Build guide](https://t3.codes/docs/providers-grok)

`bin/agent-skydive` wraps Freefall (`$FREEFALL_BIN`, `providers.skydive` in `machine.json`, or
`freefall` on `PATH`) with `FREEFALL_MEMORY_DIR` pointed at `~/.agents/memory/skydive` (local
runtime state ignored by `/memory/` in `.gitignore`, mode `0700`/`0600`, keyed by a SHA-256
prefix of the ChatGPT account ID). `bin/skydive-memory` (`path`, `status`, `export`, `reset --yes`)
provides the versioned interface for inspecting, exporting, or clearing Skydive's local store
without scraping internal files; permanent memory file payloads (`preferences.md`/`memory.md`) are
sealed by OpenAI's Skydive service (`opaque_files_sealed_by: "openai-skydive"`), while tasks and
`user_text` history items remain plaintext with IDs, revisions, and timestamps.

Each of the four CLI wrappers above runs `launch.py`, which syncs silently, regenerates the role agents and hook
registrations, then `exec`s the real provider so arguments, protocol streams, signals and
the exit code are the provider's. The real executable is `providers.<name>` (`claude`,
`codex`, `agy`, `grok`) in an optional local `machine.json`, else the first one on PATH that is
not the wrapper. A flock on `state/sync.lock` serializes concurrent starts; the kernel drops it on a
crash, so the file itself can remain. If you launch a CLI directly, run `launch.py sync` after
editing the registry to refresh the native files listed below.

## MCP ownership

`mcp.json` uses the `mcpServers` object with `type`, `command`, `args`, `env`, `url`, and `headers`.
STDIO and HTTP transports are supported; unsupported fields fail instead of being discarded.
The registry updates only its server entries in `~/.claude.json`, a clearly marked block
in `~/.codex/config.toml`, its entries in Antigravity's `~/.gemini/config/mcp_config.json` and
its `[mcp_servers.<name>]` tables in the standalone Grok CLI's `~/.grok/config.toml`.
Unrelated settings and the unmanaged `node_repl` server are retained. Claude JSON metadata is
preserved and the Codex TOML is parsed for validation without being reserialized. Grok rewrites
its own `config.toml` without comments, so the owned tables (plus `compat.claude.mcps = false`
and the `~/.claude/skills` entry of
`[skills] ignore`, which keep Grok from also loading the home Claude MCP entries and Claude-only
skills) are edited in place with `python-tomlkit` and the result must differ from the original
in nothing else. Under a table written as dotted keys (`compat.cursor.skills = false`), owned
tables are added inline (`compat.claude = { mcps = false }`), since a `[header]` there would take
in the root keys that follow. A native edit to any owned entry is drift, as for Claude and
Codex. Provider
wrappers apply every provider whose files accept the change and refuse to start only when
their own provider's files refuse; `sync.py sync` and `launch.py sync` refuse on any conflict.

Whole `${NAME}` values in STDIO `env` become Codex `env_vars` forwarding (the key must also
be NAME). Whole `${NAME}` HTTP header values become `env_http_headers`. Constants remain
constants. Interpolated strings, renamed variables, variable URLs, and defaults are rejected
when they cannot be translated losslessly. For bearer authentication, put the full header
value in the referenced environment variable. Grok expands `${NAME}` (and defaults) in every
field, so its entries match Claude's; its server names must start with a letter or `_` and
contain no `__` and no trailing `_`, or Grok skips their tools. Antigravity expands none: whole `${NAME}` STDIO `env`
values are dropped because the server inherits them, and any other reference is rejected. Never
enter secret values into a committed registry. Auth/OAuth stores stay native to each client.

The registry is local (`mcp.json`, kept out of git); `mcp.example.json` shows the shape. The author's covers `context7`. `comfyui`, `rea` and `blender` are
registered in T3 Code (Settings > Tools) instead, which starts each on first use; from this registry every agent
session would start its own copies, and CLI sessions outside T3 Code go without them. ComfyUI runs with `--compact`,
which exposes only `list_tools`/`describe_tool`/`call_tool` to keep idle context small.
REA 6.9.0 (needs Node >= 26.12.1) runs with its full catalog, since one T3 Code entry serves every
provider and Codex ignores MCP `tools/list_changed`. Per-provider environment uses the optional
`providerEnv` field (keys `claude`, `codex`, `antigravity`, `grok`), merged over `env` for that
provider only. `npx` and `uvx` are
launched directly. Context7's redundant Claude plugin is disabled by the
explicit `claudePluginOverrides` field, whose native flag is tracked for drift too.
`grokPluginOverrides` does the same for Grok's `[plugins]` (`enabled`/`disabled`) lists in
`~/.grok/config.toml` (matching exact string entries, so use the same short name or full plugin
ID that Grok records, e.g. `{"context7": false}`), leaving unmanaged plugins and `[plugins].paths`
alone. Adding an entry to either field intentionally adopts its clean native flag on first sync
(refusing pre-existing conflicts or duplicates).

Every changed native file is backed up before a sync. `backups/<timestamp>/manifest.json`
maps originals to backups; missing-original entries are recorded as null. A failed write
restores already-written files. `state/sync-state.json` contains hashes and ownership, not
credential values. Backups can contain private native configuration: keep `backups`, `state`,
`mcp.json`, and `machine.json` out of public repositories. Use `mcp.example.json` for sharing.

## Skill sources and exclusions

Editable skills live in `~/.agents/skills/`; `sync.py` links each one into `~/.claude/skills/`,
and links per-file symlinked skills (such as arcus deployments) as directory symlinks into
`~/.codex/skills/` so Codex discovers them cleanly (Antigravity and Grok follow per-file symlinks
in `~/.agents/skills/` natively). It removes its old links from `~/.gemini/config/skills/`:
Antigravity 1.5.30 denies reads through them. WPO stays in its independently maintained
repository and is linked into the common root; its source is not part of this tree.

On 2026-11-12 these were removed: Graphify (not useful); `daily-brief` and `frontend-design`
(overlapping); and the Claude links to account-synced `deep-research` and `morning`. Account
skills still load as `anthropic-skills:*` until disabled in the claude.ai account.

Five document/card skills (`docx`, `pdf`, `pptx`, `xlsx`, `sillytavern-cards`) link to the existing
read-only Claude account-synced targets. They are external dependencies, not vendored source;
their contents and attributes were not changed. Their paths are excluded from publication.
Their tools may still require packages or workflow adaptation when used outside Claude.

Claude-hosted `chrome-browser`, `computer-use`, `docs`, and `import-memory` remain Claude-only
pending tool adaptation. Shared `skill-creator` unifies `skill-pressure-testing` (MIT, Obra
`writing-skills`) with curated eval/scaffolding/validation tooling from Anthropic's and Codex's
`skill-creator` skills (Apache-2.0; see `skills/skill-creator/NOTICE` and licenses beside it).
When `~/.agents/skills/skill-creator/SKILL.md` is present, `sync.py` disables both native copies
non-destructively (`skillOverrides["anthropic-skills:skill-creator"] = "off"` in
`~/.claude/settings.json` and a `# BEGIN/END AGENT-COMMON MANAGED SKILLS` block with
`[[skills.config]]` disabling `~/.codex/skills/.system/skill-creator/SKILL.md` in
`~/.codex/config.toml`, tracked for drift) and prunes owned dangling symlinks left behind by
renamed/removed shared skills.
On 2026-11-15 six PR-workflow skills were imported from tstack (MIT, upstream commit in each
skill's `metadata.source`, license copied beside it): `file-pr`, `babysit-pr` (with its
`pr-wait` script), `leaving-pr-comments`, `sol-loop`, `full-send`, and `full-stop`. On 2026-11-18
the first three were merged into `vcs`: `file-pr` and `leaving-pr-comments` became its "Pull
requests" and "Comments on GitHub" sections, `babysit-pr` became `vcs/babysit.md`, and
`pr-wait` moved to `vcs/scripts/`. Local changes:
`pr-wait` treats an empty CI gate as passed after a 10-minute quiet period on
that head and exits 1 when a Greptile or Macroscope check fails; babysit.md
treats a watcher exit as news, checks full-send's merge gate live (paginated
threads and the user's own comments), owns the untrusted-data rule, and does
not fix or push on a watch-only request, and caps bot-fix rounds at the
review-loop budget; `full-send` checks usage, keeps the
live desktop forbidden, defines that merge gate (confirmed absence of CI, only
`CLEAN` or `HAS_HOOKS`, every check run, no unresolved threads,
bots judged from recent PRs), keeps auto-merge off until that gate passes, and
adds `ml-reviewer` for ML changes; `full-stop` runs only on an explicit
request, stops if auto-merge or the queue cannot be cleared, and stops at that
gate without merging; `sol-loop` follows `agent-roles` review loops, restarts a
failed or silent reviewer once, can fall back to another model family or a
disclosed same-family `reviewer`, and names that reviewer above the PR's
model line; the comment rules point at babysit.md for untrusted data and
attribute comments to the user's GitHub login only; filing a PR pushes first
and its model line replaces harness attribution. Compare against
upstream before updating.
On 2026-11-21 four pieces came from pstack (Lauren Tan, `cursor/plugins/pstack`, MIT, upstream
commit `d42aff08aa58`); `poteto-mode`, its playbooks, the other principles and the model sheet
duplicate the skills above and were not adopted. `correct` and `bro` are skills, with
the source in each `metadata.source` and the license beside it. `roles/adversary.md` adapts
`interrogate`'s adversary brief (license in `roles/LICENSE-pstack`); `council` runs it in the
code council's attacking seats, which replaces `interrogate`'s use of `arena`. `principle-attack-the-premise`
became step 5 of Phase 4 (Phase 4.5) in `systematic-debugging`, with the license beside it. Local changes: no imported skill uses
`disable-model-invocation`, which Codex's skill validator rejects, so their descriptions limit
when they trigger; `correct` also reads the user's recorded corrections (feedback memories,
Claude and Codex transcripts, PR and T3 threads), sends classes that recur across repositories
to `~/.agents` hooks or the owning skill, adds gates through forge, and files deferred classes
as issues; `bro` (word for word the skill in backnotprop/bro, which has no license; pstack ships it under MIT) adds the plain-voice rules from pstack's `ketchup` and keeps questions waiting
on the user; the adversary reruns each finding, reports what held and what it could not run,
and uses `reviewer.md` severities so review loops can consume it. Later that day, from
the same commit, `benchmark-checklist` came as a skill (license beside it), with this machine's
profilers, GPU checks, and pointers to `hillclimb` and `ml-design` in place of pstack's
playbooks; its question 5 replaces upstream's "gap smaller than the run-to-run variation" rule,
which rejects most real improvements, with a preset run count, warmup discard, ABBA order, and
a rank-sum test. `principle-explain-the-number` was folded into `ml-design` (license beside it),
and `hillclimb` now judges benchmark candidates by the checklist's question 5. On 2026-11-22,
from the same commit, `statechart`, `create-verification-skill` and its companion
`maintain-verification-skill` came as skills (license beside each). Local changes: `statechart`
runs the module's `tla-tools` TLC (its launcher points `TLA2TOOLS` at that jar) and writes one
Graphviz chart per broken rule, with the path numbered and each break written on its state,
laid out with the module's `graphviz` and styled with the dataviz skill; the verification skills write `.agents/skills/verify-<app>/` with a
`.claude/skills` link, write AGENTS.md's GUI isolation into the generated Launch, Doctor and
Cleanup, and send product bugs to AGENTS.md "Fixing what you find broken". Compare against
upstream before updating.
`long-task-alignment` owns which tests, reviews and gates are worth running and the recurring check a
coordinator schedules for itself; `orchestration` and `project-setup` point to it.
`poi-mode` is an explicit front-door operating mode (`skills/poi-mode/SKILL.md`) that automates the operator's presence by composing the sibling skills above, enforcing vertical-slice delivery and launch-command handoff, and filtering review churn without duplicating domain procedures.

The proxy-specific `image-generation` skill is reserved for that requested backend; ordinary
image tasks use a runtime's built-in image skill when available.

Skill content being shared does not create missing browser tools, custom-agent registries,
MCP tools, or lifecycle hooks. Native agent adapters and hook registrations are generated
per provider from the shared sources above.

## Validation

```sh
python3 -I -B -m unittest discover -s ~/.agents/tests
python3 -I -B -m unittest discover -s ~/.agents/hooks/tests
python3 -I -B -m unittest discover -s ~/.agents/usage/tests   # private module only
python3 -I -B -m unittest discover -s ~/.agents/skills/app-scripts/tests
python3 -I -B -m unittest discover -s ~/.agents/skills/batch-loop/tests
python3 -I -B -m unittest discover -s ~/.agents/skills/orchestration/tests
python3 -I -B -m unittest discover -s ~/.agents/skills/skill-creator/tests
python3 -I -B -m unittest discover -s ~/.agents/skills/thread-triage/tests
python3 ~/.agents/skills/humanizer/tests/test_checker.py
uv run ~/.agents/skills/council/tests/test_garble.py
python3 -I -B ~/.agents/skills/council/tests/test_witness.py
node --disable-warning=ExperimentalWarning --test ~/.agents/skills/statechart/scripts/test/*.test.ts
```

Tests cover configuration preservation, translation, drift, collision refusal, backup and
rollback, links, concurrent launches, provider argument/exit forwarding, hook registration and
shell rewriting. `rtk` and the Impeccable engine are needed for the tests that call them
(they skip otherwise); `python-yaml` for the role-adapter tests. Run them from the installed
`~/.agents`, not from a repository checkout: the layout checks assume `~/.agents` is the root.
Native version probes are safe smoke tests; they do not prove hosted-provider authentication
or MCP health, and discovery does not establish execution compatibility for every skill.

Research uses native web tools. A personalized daily brief requires connected sources;
desktop control and account memory import still depend on host-only capabilities.

Ten role bodies live in `roles/`, with descriptions/native metadata in
`roles/catalog.json`. `roles/sync_claude.py --write`, `roles/sync_codex.py --write`,
`roles/sync_antigravity.py --write` and `roles/sync_grok.py --write` generate the thin native
Claude (`~/.claude/agents`), Codex (`~/.codex/agents`), Antigravity
(`~/.gemini/config/agents`) and Grok (`~/.grok/agents`) adapters; running them without that
flag checks them. On `--write`, unmodified previously generated adapters recorded in state that
are no longer targets (for example after a brief is renamed or a role is removed) are removed
automatically. Checks and writes still refuse (exit 2) while another agent file in that folder
declares a role's name in its front matter (`name =` for Codex) or, without one, by its file
name (including an edited or untracked leftover adapter): providers pick agents by name, so it
would shadow the adapter or be shadowed by it. Rename or remove that file. Nested folders and dot
entries (dot files and dot folders) are searched for all four (Claude, Codex and Antigravity read
them; Grok reads only top-level files, including dot files), and linked folders for those three
(see `roles/README.md`). Antigravity gets the Claude tool grants mapped to its own tool
names, since
an agent without a `tools` list gets only a small read-only set; Codex and Grok get no list. `agent-roles` supplies the same
briefs for cross-provider T3 delegation. Role edits belong in those common sources.

## Hooks and usage

Native hook behavior lives in `hooks/behavior.py`, with thin Claude, Codex, Grok and
Antigravity adapters (`hooks/native.py`) and generated registrations from `hooks/register.py`.
Run its `check`/`sync` commands when changing registrations; registrations use
`python3 -I -B "$HOME/.agents/hooks/native.py" <provider>` so one settings file works
for any home directory. The only matcher on the shell hook is `Bash` for Claude and Codex,
`^run_terminal_command$` for Grok (`~/.grok/hooks/agents.json`) and `run_command` for
Antigravity (the `agents-common` entry of `~/.gemini/config/hooks.json`); the adapters map
those payloads to the Claude shape the guards read, and the module README lists what each
provider gets. `hooks/fix_route.py` decides where a change goes: a direct push to the
user's own repository, an upstream pull request, that pull request plus a carry onto the fork's
default branch, or a branch and pull request on someone else's repository (`bin/fix-route`
prints it, for debugging). The user's own repository can opt into pull requests with
`git config agents.route pr`; only that repository's own config selects `pr`, never the global
config. `hooks/model_guard.py` guards subagent, delegate, and thread calls (`Agent`, `Task`,
`spawn_agent`, `invoke_subagent`, `delegate_task`, `t3_thread_launch`, `create_threads`,
`t3_thread_send`, `t3_thread_configure`): it denies `t3_thread_send` that asks a delegated thread
for a new review or re-check or recycles it onto a new task, enforces review-round caps (5 per
loop/lane) and delegated builder follow-up turn caps (6 completed runs, automatic
wake-ups excluded)
without `[extend-review: <reason>]` / `[extend-builder: <reason>]`, blocks Claude `effort="max"` /
`"ultrathink"` without `[max-effort: <reason>]`, launches a builder only when the memory it is
expected to need is free (`hooks/agent_memory.py`), with disk and `/dev/shm` headroom,
denies Claude parent-transcript forks (`Agent`/`Task` with `"fork"` `subagent_type`)
above 150k tokens, denies Antigravity `invoke_subagent` calls inheriting a non-Gemini `3p` model,
and requires `[ultra: <short reason>]` for rate-derived ultra-tier models (`>= 3x` provider
standard rate, unless no cheaper model on the same quota benchmarks as well). Agents aren't told about routes: `hooks/vcs_guard.py` denies a commit on the default
branch of a fork, someone else's repository, or a `pr` repository, and a push or pull request that
misses the route. In a `pr` repository it also denies a merge, cherry-pick, rebase, `am`, revert
or pull on the default branch (mid-operation too) unless it only fast-forwards from origin's
default branch (`git pull --ff-only`, optionally `origin <default>`; `git merge --ff-only
origin/<default>`), and a `gh pr create` that targets another repository, runs on the default
branch (or names it with `--head`), or leaves gh to pick the base among several GitHub remotes
without `--repo <origin>`. Reopening a closed PR puts it in front of reviewers again, so `gh pr
reopen` of this repository's PR gets `gh pr create`'s decision, deny reason included. A reopen
pushes nothing, so a `pr` repository allows every reopen, even before origin's default branch is
known, and the other routes allow one that names a repository other than origin (a non-empty
`--repo`, or the repository of a PR URL selector, which gh prefers); a fork's PR goes to upstream,
so reopening one on the fork is denied. A configured route that can't be applied still denies every
reopen. Closing, editing or marking a PR ready stays allowed. `gh api` (a `PATCH` to `state=open`,
GraphQL `reopenPullRequest`) is not recognized, as it is not for creating PRs, and a GitHub
Enterprise PR URL is not read as naming a repository, so the reopen is judged as this repository's.
T3 Code's `pull_request_create` is judged like `gh pr create` without `--repo`, and its
`pull_request_update` with `state: "open"` like `gh pr reopen` (its `repository` argument as
`--repo`), even when they name another `environmentId`, so they are no way around a denied `gh pr
create`; their deny reasons name `gh pr create`. An update that sets `state: "open"` is judged as a
reopen even when it also changes other fields or the PR is already open; one without it (title,
body, labels, reviewers, `ready`, `state: "closed"`) is allowed. Each provider registers the
tools, named once in `vcs_guard.PR_OPEN_TOOLS`: `vcs_guard.PR_TOOL_MATCHER` for Claude and Codex,
the exact names for Antigravity, and `*` for Grok.
A T3 tool call is judged in the repository T3 opens the PR from (`hooks/t3_folders.py`, which
mirrors T3's source at the commit it names; re-read the line ranges it lists when T3 is upgraded).
That is the thread's folder, where T3 started the agent: Claude's `CLAUDE_PROJECT_DIR` rather than a
`cwd` that follows the agent's `cd`, and the `cwd` the other CLIs report. When that folder is not a
repository (nor inside one whose remote is not a local path), T3 opens the PR from the only
repository it finds there. As T3 does, the guard looks two folders deep and in a `.code-workspace`
file's folders, and skips hidden folders, `node_modules`, Mix `deps`, submodules, worktrees, links
that leave the folder and what `t3.json` ignores. In a task folder (under T3's worktrees folder) it
counts every checkout under the task folder's root. It judges the call only when it finds exactly
one repository; it allows the call when it finds none or several, or when the search can't tell: it
ran past two seconds or 5000 folders, or met a link to a repository in a task folder. T3 also goes by
state a hook cannot read, so these are allowed unchecked: folders added to the project in T3's
settings, a T3 started with `--base-dir` instead of `T3CODE_HOME`, and a `claude -p` the agent
starts in another folder.
A call through T3's `tool_call` dispatcher reaches the guard through the browser router's
`tool_call` registration, so it goes unguarded while `app_router` fails to import. Two things about
T3's server are assumed, not checked: it opens the PR on origin, and it follows gh's recorded
default repository.
A configured route never guesses origin's default branch: when `origin/HEAD` is missing it
denies and says to run `git remote set-head origin -a`. An explicit route that cannot be applied
(an invalid `agents.route`, or `upstream` without its remote or refs) denies every mutation with
the router's error instead of allowing. Each reason is the whole instruction; after an
upstream PR opens, a Bash PostToolUse note says to carry it or to ask about carrying. It runs
offline, allows what it can't classify without a configured route, and runs before Codex rewrites
the command through RTK.

Threat model: the guard steers well-meaning agents away from the wrong integration route. It is
not a security boundary against a deliberately crafted command (an option value that looks like a
flag, shell variable state, an overridden `GH_HOST`), and it is not a Git or gh parser.

`hooks/discard_guard.py` protects uncommitted work in a main checkout (not a linked worktree). It
denies `git reset --hard`, `git checkout` of paths (`checkout -- <paths>`, `checkout .`) and
`checkout -f`, `git switch --discard-changes` (or `-f`), `git restore` of the working tree and
`git clean -f`, and only when the command would really lose something there: tracked changes,
judged per path and by what the command overwrites (a restore from the index keeps staged ones,
bringing back a file that is gone from disk loses nothing), or, for `clean`, the untracked files
its own dry run lists (an empty directory is not one). A clean tree and dry runs are always
allowed, ignored files never count (`clean -x` and `-X` delete them unhindered), and so are linked
worktrees and checkouts under `/tmp`, `~/.cache`, `~/.local/state`, `~/.t3` and `$TMPDIR`. A
`git stash` or `git commit` earlier in the same script excuses what it takes, and no more:
untracked files need `stash -u`/`-a` or a `git add`, a commit without `-a` or paths records only
the index, and a path-limited save covers only its paths. The reason names a few of the files and
says to stash or commit them. It reads commands with `vcs_guard`'s parser and follows `cd` and
`git -C` the same way, and like that guard it is not a security boundary: it allows what it cannot
parse or follow (subshells, `$(...)`, variables, `bash -c`, wrappers such as `timeout` or `sudo`,
git aliases, `GIT_DIR`) and any git call past its two-second budget. A save's unquoted glob is read
as git's pattern, which also matches subfolders the shell would not. It does not look at `rm`,
`git stash drop`, `reset --merge`/`--keep`, `checkout-index` or `read-tree`.
Claude's RTK rewrite stays its own `rtk hook claude` hook. Check lifecycle
delivery in a fresh session after changing it. Shared script
changes use the same path in both providers; do not maintain second provider copies.

Codex silently skips a hook until its hash is trusted (`[hooks.state]` of `~/.codex/config.toml`,
keyed by the absolute path of `hooks.json`). `register.py sync` and `launch.py sync` record that
trust for the hooks they generate, `register.py check` fails while Codex skips any, and a Claude
session start restores records lost to a moved home (`hooks/codex_trust.py`). Hooks from plugins or
repositories still need Codex's own approval.

The Impeccable design hook runs the engine from `$IMPECCABLE_BIN`, the binary beside the skill
(`skills/impeccable/scripts/bin/linux-<arch>/impeccable`), or `impeccable` on PATH, which the
`impeccable-engine` package provides. It never downloads anything.

`usage/budget.py` (private module) reports observed quota usage formatted as remaining-budget
pace (`remaining/time-left` vs even weekly pace: `>1x` under pace, `<1x` over pace) plus
available free OpenCode Zen and OpenRouter tool-calling models. Without it the hooks add no
usage context and the Claude `statusLine` is not registered. Probes read Claude's native
`get_usage` control request and Codex's `account/rateLimits/read` via temporary stdio processes
(hooks/MCP disabled, no model prompts), Grok's fixed HTTPS billing endpoint using its default
native login (no redirects or token refreshes), Antigravity's `retrieveUserQuotaSummary` using
the freshest native OAuth access token (refreshing via `agy models` or Google's token endpoint
when expired, no redirects), OpenCode's local `opencode models --verbose`, and OpenRouter's
public `/api/v1/models` (only when a local OpenRouter key is configured). Quota reads cache for
five minutes and free-model catalogs for six hours; `--snapshot` uses those caches (for hooks
and the OpenCode plugin), while `--refresh` forces fresh reads. WPO's separate routing usage
adapter (`~/.claude/hooks/usage_budget.py`) is a distinct integration: it reads the Claude Code
and CLIProxyAPI OAuth token files and queries only `api.anthropic.com` and `chatgpt.com`.

## Pruning prose

Run manually on major model-generation shifts or when `AGENTS.md` crosses ~200 lines. Use a fresh
cross-family reviewer over `AGENTS.md` and `skills/*/SKILL.md` with an explicit mandate to nominate
deletions.

- **Evidence rule (no exceptions):** Every deletion nomination MUST cite concrete evidence — either
  (a) the exact hook, type, lint, or test `file:line` that already enforces the rule mechanically
  (checking that its denial message carries the recovery instruction), or (b) an observed empirical
  test showing the current model generation no longer exhibits the failure. Never nominate an
  unenforced safety invariant (such as GUI/audio isolation, never-snooze-over-a-problem,
  fixing-what-you-find-broken, or never-report-usage) solely for brevity or to meet a
  percentage/line-count cut target.
- **Refuse arbitrary cut targets:** If fewer lines qualify under the evidence rule than requested,
  report only the evidenced deletions and stop.
- **Burn-down trigger:** If a pruning pass produces zero valid deletions while `AGENTS.md` exceeds
  ~250 lines of prose workarounds, evaluate a clean-slate rewrite for the current model generation
  rather than rubber-stamping bloat.
