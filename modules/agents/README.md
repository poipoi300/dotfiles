# agents

Shared AI-agent tooling for Claude Code, Codex, Antigravity (`agy`) and Grok Build (`grok`),
deployed as `~/.agents` and ported from the Windows setup.

| Piece | Where |
|---|---|
| Shared instructions (`AGENTS.md`, `RTK.md`), linked as `~/.claude/CLAUDE.md`, `~/.claude/RTK.md`, `~/.codex/AGENTS.md`, `~/.gemini/config/AGENTS.md`, `~/.grok/rules/AGENTS.md` | `home/.agents/`, `links` in `module.toml` |
| Generic skills, one folder each | `home/.agents/skills/` |
| MCP registry sync, skill links (`sync.py`), provider wrappers (`launch.py`, `bin/agent-*`, `bin/agy`) | `home/.agents/` |
| Ten role briefs and the Claude, Codex, Antigravity and Grok adapter generators | `home/.agents/roles/` |
| Native hooks (route and model guards, RTK rewrite for Codex and Grok, Impeccable design feedback, registration) | `home/.agents/hooks/` |
| Tests | `home/.agents/tests/`, `home/.agents/hooks/tests/` |
| RTK (github.com/rtk-ai/rtk) and the Impeccable engine, pinned and checksummed | `pkg/rtk/`, `pkg/impeccable-engine/` |

Skills sync to Claude (`~/.claude/skills`) and Codex (`~/.codex/skills`) through
`skill_link_roots` in `sync.py`; Antigravity and Grok read `~/.agents/skills` themselves.
Antigravity 1.5.30 refuses to read skills through links in `~/.gemini/config/skills`, so
`sync.py` removes the links it used to make there (`retired_skill_link_roots`). Keep this list
updated when adding or removing providers.

Not in this module, on purpose: `settings.json` for Claude and `config.toml`/`hooks.json` for
Codex (they hold local state), the MCP registry `mcp.json` (see `mcp.example.json`), usage
budget scripts, and personal skills. The private `agents-private` module adds those.

## Packages

pacman: `python` (3.11+), `python-yaml` (tests), `python-tomlkit` (edits to Grok's
`config.toml`), `nodejs`, `npm` (`npx` MCP servers), `uv` (`uvx` MCP servers), `graphviz`
(the `statechart` skill's chart layout). AUR:
`tla-tools` (TLC for the `statechart` skill). Own builds: `rtk`, `impeccable-engine`. Claude Code and Codex themselves come from the `dev` module, `agy`
and `grok` from the `ai` module. `ripgrep` and `git` are expected from the base setup.

## Install order

1. `arcus on agents` (or `agents-private`, which requires it), then `arcus apply`. This builds
   the two local packages with makepkg, links `~/.agents` files into `$HOME`, and creates the
   five instruction links.
2. Merge the native settings by hand (they are not deployed): Claude's `settings.json` (hooks
   run `python3 -I -B "$HOME/.agents/hooks/native.py" claude`; Claude's Bash
   PreToolUse is RTK's `rtk hook claude` plus this adapter's route guard;
   statusLine needs the private `usage/budget.py`), Codex's `config.toml`
   and `hooks.json`. Do not run `rtk init -g`: it would rewrite those files.
3. `cp ~/.agents/mcp.example.json ~/.agents/mcp.json` and edit it (the private module ships
   a real one).
4. `python3 -I -B ~/.agents/launch.py sync`: writes the MCP entries into `~/.claude.json` and a
   marked block in `~/.codex/config.toml`, links every shared skill into `~/.claude/skills`,
   generates `~/.claude/agents/*.md` and `~/.codex/agents/*.toml` pointing at
   `~/.agents/roles/<role>.md`, and checks the hook registrations against what you merged.
   Once `~/.gemini` and `~/.grok` exist it also does the same for Antigravity and Grok (see
   below); their hook registrations are generated whole, with nothing to merge by hand.
5. `python3 -I -B ~/.agents/sync.py check` must print that everything is current (exit 0).
6. Run the tests (see `home/.agents/README.md`); trust the Codex hooks once in its TUI; start
   fresh Claude, Codex, Antigravity and Grok sessions.
7. Optional: set T3 Code's provider `binaryPath` to `~/.agents/bin/agent-claude`,
   `~/.agents/bin/agent-codex`, `~/.agents/bin/agy` and `~/.agents/bin/agent-grok` (absolute
   paths) so every start repeats step 4 silently. The Antigravity wrapper is named `agy`
   because T3 starts a binary path as the Antigravity CLI (`agy acp`) only when its file name is
   `agy` or `antigravity`.

## Antigravity, Grok, and OpenCode

Both Antigravity and Grok are managed once their home folder exists (`~/.gemini`, `~/.grok`); the
instruction links above create them. OpenCode gets `~/.config/opencode/AGENTS.md` (linked to the
shared `AGENTS.md`) and `~/.config/opencode/plugins/agents-usage.js` (injects the cached usage
snapshot into each OpenCode session via `experimental.chat.system.transform`).

T3 Code launches `agy acp --gemini-dir <profile>` with a private profile where T3 links only
`skills`; `bin/agy` (`launch.py`) links `~/.gemini/config/{AGENTS.md,hooks.json,mcp_config.json,agents}`
into `<profile>/config/` on every start (replacing only empty placeholders and never touching auth
state, `config.json`, `projects/`, or `skills`).

| | Antigravity CLI | Grok Build |
|---|---|---|
| Instructions | `~/.gemini/config/AGENTS.md` (global rule, linked into T3 `--gemini-dir` profiles) | `~/.grok/rules/AGENTS.md` (global rule) |
| Skills | scans `~/.agents/skills` itself; `~/.gemini/config/skills/` (also linked into T3 profiles) holds no shared-skill links, because reads through them are denied | scans `~/.agents/skills` itself |
| MCP servers | owned entries in `~/.gemini/config/mcp_config.json` (linked into T3 profiles) | owned `[mcp_servers.<name>]` tables in `~/.grok/config.toml` |
| Roles | `~/.gemini/config/agents/*.md`: subagents, Claude tool grants mapped to native tools | `~/.grok/agents/*.md`, which win over the same names in `~/.claude/agents` |
| Hooks | named entry `agents-common` in `~/.gemini/config/hooks.json` | whole file `~/.grok/hooks/agents.json` |

- Grok's Claude compatibility scan also reads home and project Claude files. Two home-level
  parts are switched off because the native files replace them: `compat.claude.mcps = false`
  (that cell covers only `~/.claude.json`) and `~/.claude/skills` in `[skills] ignore`, which
  hides the Claude-only account skills (browser, computer use, docs) by path, so a project's
  `.claude/skills` still loads. Both are owned like the MCP tables. `~/.claude/CLAUDE.md` stays
  on: Grok loads it once with `~/.grok/rules/AGENTS.md`, since both are the same file.
  `compat.claude.agents` controls those instruction files. See the [role discovery notes](home/.agents/roles/README.md)
  for how Grok picks a role adapter. Claude hooks stay on too, so a project's
  `.claude/settings.json` hooks still run in Grok; the home
  Claude registrations do nothing when Grok runs them (`hooks/native.py` recognizes Grok's
  payload), and the Grok registration does the work. Grok rewrites `config.toml` and drops
  comments, so a marked block like Codex's would not survive; `python-tomlkit` edits the owned
  keys in place and the result is checked against the original for any other change.
- A provider start refuses only on a conflict in its own files, including a hook registration
  that could not be written: drift in Grok's `config.toml` is reported on stderr when Claude
  starts and blocks only Grok's start. A stale role adapter only warns. `launch.py sync` and
  `sync.py sync` refuse (exit 2) on any conflict.
- Antigravity's `mcp_config.json` expands no environment references. A whole `${VAR}` in a
  stdio server's `env` is dropped (the server inherits it); any other reference is refused.
  Grok expands `${VAR}` in every field, so entries pass through as in Claude.
- `grokPluginOverrides` in `mcp.json` disables or enables explicitly named Grok plugins in
  `~/.grok/config.toml`'s `[plugins]` (`disabled`/`enabled`) lists without disabling plugins
  globally (for example `{"context7": false}` to stop the marketplace `context7` plugin from
  duplicating the shared registry server). Unmanaged plugins and `[plugins].paths` are untouched,
  and native edits to managed entries are refused as drift.
- Hooks: both get the route guard and the model guard (rate-derived ultra-tier opt-in, Antigravity
  `3p` inheritance block, and Claude `>150k` transcript fork block) on their shell and delegation
  calls, and Grok also gets the RTK rewrite and the route reminder after a PR opens. Grok cuts the
  long strings of a tool input over 128 KiB but runs the whole command, so a truncated shell call is
  denied with a reason asking for a shorter command. Antigravity gets the usage snapshot at
  `SessionStart`. Grok Build 1.0.92 discards `additionalContext` on both `SessionStart` and
  `UserPromptSubmit`, so Grok registers a `*` `PreToolUse` matcher that injects the usage snapshot
  once per main session (after deny guards pass; skipped for subagents and `WPO_SESSION`; see #9
  for moving this to a startup hook once Grok supports it). All hook commands end in `|| true` so a
  transiently missing `native.py` during an `arcus apply` relink passes through instead of blocking
  tool calls; `native.py` always denies via JSON with exit 0. Antigravity's `PreToolUse` `overwrite`
  requires an explicit `decision` (`allow`, `deny`, `ask`, or `force_ask`), with no rewrite-without-decision
  option: `allow` skips Antigravity's permission checks (what `rtk hook antigravity` emits), and
  `ask`/`force_ask` alters normal permission prompts, so RTK is not registered for Antigravity and
  its `PreToolUse` adapter prints nothing unless it denies. Both providers get Impeccable design feedback
  (`PostToolUse` on edits and `Stop`): Grok maps `search_replace`, `hashline_edit`, `write`, and
  `apply_patch` (returning `additionalContext` directly) and runs `Stop` only on `end_turn`
  (skipping session-end `shutdown` fires); Antigravity maps `edit_file` and `write_file`, leaves
  `PostToolUse` stdout empty (avoiding `overwriteResult`, which replaces tool output), queues
  per-edit feedback per conversation for the next `PreInvocation`, and delivers `Stop` deep-pass
  findings via `decision: "continue"` with `continuationActive` preventing loops.

## Notes

- arcus links files one by one, so `~/.agents` stays a real directory: sync state, backups,
  generated adapter state and hook markers are written there, never into this repository.
  The scripts use `os.path.abspath(__file__)` rather than `resolve()` for that reason.
- The Impeccable engine package must track `skills/impeccable/scripts/VERSION`; a test compares
  the PKGBUILD's version and sha256 with the skill's `engine-checksums.txt`.
- RTK is the default edition (Apache-2.0 CLI plus the BUSL-1.1 engine, production use free).
  `pkg/rtk/PKGBUILD` explains how to switch to the Apache-only `rtk-oss` edition.
- Bumping a pin: change `pkgver` and the sha256 from the upstream release's checksums, then
  `makepkg -f` in a scratch copy before `arcus rebuild`.
