# agents

Shared AI-agent tooling for Claude Code, Codex, Antigravity (`agy`) and Grok Build (`grok`),
deployed as `~/.agents` and ported from the Windows setup.

| Piece | Where |
|---|---|
| Shared instructions (`AGENTS.md`, `RTK.md`), linked as `~/.claude/CLAUDE.md`, `~/.claude/RTK.md`, `~/.codex/AGENTS.md`, `~/.gemini/config/AGENTS.md`, `~/.grok/rules/AGENTS.md` | `home/.agents/`, `links` in `module.toml` |
| Generic skills, one folder each | `home/.agents/skills/` |
| MCP registry sync, skill links (`sync.py`), provider wrappers (`launch.py`, `bin/agent-*`, `bin/agy`), Skydive memory lifecycle (`skydive_memory.py`, `bin/agent-skydive`, `bin/skydive-memory`) | `home/.agents/` |
| Ten role briefs and the Claude, Codex, Antigravity and Grok adapter generators | `home/.agents/roles/` |
| Native hooks (route, uncommitted-work, model, and test-receipt guards, RTK rewrite for Codex and Grok, Impeccable design feedback, registration) | `home/.agents/hooks/` |
| Memory for agent jobs: `agent-job` (a hard cap, and a wait while memory is short, `hooks/agent_memory.py`) and the slice its jobs run in, which holds them to 75% of memory, with systemd-oomd (enabled by `hardware`) ending a job past that | `home/.local/bin/`, `home/.config/systemd/user/` |
| Tests | `home/.agents/tests/`, `home/.agents/hooks/tests/` |
| RTK (github.com/rtk-ai/rtk) and the Impeccable engine, pinned and checksummed | `pkg/rtk/`, `pkg/impeccable-engine/` |

Skills sync to Claude (`~/.claude/skills`), Codex (`~/.codex/skills`), and Antigravity's
T3 picker root (`~/.gemini/antigravity-cli/skills`) through `skill_link_roots` in `sync.py`;
Grok reads `~/.agents/skills` itself, and Antigravity loads `~/.agents/skills` via
`~/.gemini/config/skills.json` (linked into T3 `--gemini-dir` profiles by `launch.py`).
Antigravity 1.5.30 refuses to read skills through links in `~/.gemini/config/skills`, so
`sync.py` removes links there (`retired_skill_link_roots`). Keep this list updated when adding
or removing providers.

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
   `PreToolUse` runs RTK's `rtk hook claude` plus this adapter's git and test-receipt guards,
   and `PostToolUse`/`PostToolUseFailure` on `Bash` maintain test receipts; statusLine needs
   the private `usage/budget.py`), Codex's `config.toml` and `hooks.json`. Do not run
   `rtk init -g`: it would rewrite those files.
3. `cp ~/.agents/mcp.example.json ~/.agents/mcp.json` and edit it (the private module ships
   a real one).
4. `python3 -I -B ~/.agents/launch.py sync`: writes the MCP entries into `~/.claude.json` and a
   marked block in `~/.codex/config.toml`, links every shared skill into `~/.claude/skills`,
   generates `~/.claude/agents/*.md` and `~/.codex/agents/*.toml` pointing at
   `~/.agents/roles/<role>.md`, and checks the hook registrations against what you merged.
   Once `~/.gemini` and `~/.grok` exist it also does the same for Antigravity and Grok (see
   below); their hook registrations are generated whole, with nothing to merge by hand.
5. `python3 -I -B ~/.agents/sync.py check` must print that everything is current (exit 0).
6. Run the tests (see `home/.agents/README.md`) and `register.py check`, then start
   fresh Claude, Codex, Antigravity and Grok sessions.
7. Optional: set T3 Code's provider `binaryPath` to `~/.agents/bin/agent-claude`,
   `~/.agents/bin/agent-codex`, or `~/.agents/bin/agy` (absolute paths) so every start repeats
   step 4 silently. The Antigravity wrapper is named `agy` because T3 starts a binary path as
   the Antigravity CLI (`agy acp`) only when its file name is `agy` or `antigravity`.

## Antigravity, Grok, and OpenCode

Both Antigravity and Grok are managed once their home folder exists (`~/.gemini`, `~/.grok`); the
instruction links above create them. Launch standalone Grok with `~/.agents/bin/agent-grok` to
refresh the native CLI configuration at startup. In T3 Code `v0.1.17-nightly.20261214.6235`,
the built-in Grok Build provider (`cursor`) runs directly through the bundled Cursor SDK. The
SDK reads user MCP servers from `~/.cursor/mcp.json`. The registry's `~/.grok/config.toml`
output belongs to the Grok CLI that older T3 releases could launch over ACP.
[T3 Grok Build guide](https://t3.codes/docs/providers-grok)

OpenCode gets `~/.config/opencode/AGENTS.md` (linked to the shared `AGENTS.md`) and
`~/.config/opencode/plugins/agents-usage.js` (injects the cached usage snapshot into each
OpenCode session via `experimental.chat.system.transform`).

T3 Code launches `agy acp --gemini-dir <profile>` with a private profile where T3 links only
`skills`; `bin/agy` (`launch.py`) links `~/.gemini/config/{AGENTS.md,hooks.json,mcp_config.json,skills.json,agents}`
into `<profile>/config/` on every start (replacing only empty placeholders and never touching auth
state, `config.json`, `projects/`, or `skills`).

| | Antigravity CLI | Standalone Grok CLI |
|---|---|---|
| Instructions | `~/.gemini/config/AGENTS.md` (global rule, linked into T3 `--gemini-dir` profiles) | `~/.grok/rules/AGENTS.md` (global rule) |
| Skills | `~/.gemini/config/skills.json` points Antigravity at `~/.agents/skills` (linked into T3 profiles); `~/.gemini/antigravity-cli/skills/` holds links for T3's `/skill` picker; `~/.gemini/config/skills/` stays clear because reads through it are denied | scans `~/.agents/skills` itself |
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
- Hooks: Claude, Codex, Antigravity, and Grok get the route guard, the uncommitted-work guard
  (no `git reset --hard`, working-tree `checkout`/`restore` or `clean -f` that would lose changes
  in a main checkout), the model guard (rate-derived
  ultra-tier opt-in, Antigravity `3p` inheritance block, and Claude `>150k` transcript fork
  block), and the test-receipt guard (see `coding/SKILL.md`, Test receipts). The route guard also
  runs on T3 `pull_request_create` and `pull_request_update`, and Grok also gets the RTK rewrite and the route reminder after a PR
  opens. Grok cuts the long strings of a tool input over 128 KiB but runs the whole command, so a
  truncated shell call is denied with a reason asking for a shorter command. Antigravity gets the
  usage snapshot at `SessionStart`. Grok Build 1.0.92 discards `additionalContext` on both
  `SessionStart` and `UserPromptSubmit`, so Grok registers a `*` `PreToolUse` matcher that injects
  the usage snapshot once per main session (after deny guards pass; skipped for subagents and
  `WPO_SESSION`; see #9 for moving this to a startup hook once Grok supports it). All hook commands
  end in `|| true` so a transiently missing `native.py` during an `arcus apply` relink passes
  through instead of blocking tool calls; `native.py` always denies via JSON with exit 0.
  Antigravity's `PreToolUse` `overwrite` requires an explicit `decision` (`allow`, `deny`, `ask`,
  or `force_ask`), with no rewrite-without-decision option: `allow` skips Antigravity's permission
  checks (what `rtk hook antigravity` emits), and `ask`/`force_ask` alters normal permission
  prompts, so RTK is not registered for Antigravity and its `PreToolUse` adapter prints nothing
  unless it denies. Antigravity and Grok both get Impeccable design feedback (`PostToolUse` on
  edits and `Stop`): Grok maps `search_replace`, `hashline_edit`, `write`, and `apply_patch`
  (returning `additionalContext` directly) and runs `Stop` only on `end_turn` (skipping session-end
  `shutdown` fires); Antigravity maps `edit_file` and `write_file`, leaves `PostToolUse` stdout
  empty (avoiding `overwriteResult`, which replaces tool output), queues per-edit feedback per
  conversation for the next `PreInvocation`, and delivers `Stop` deep-pass findings via
  `decision: "continue"` with `continuationActive` preventing loops.

## Code Mode in T3

Codex can run multiple MCP calls in its native Code Mode and return filtered results. The
standard T3 Claude Agent SDK launch and the Grok Build Cursor SDK integration described here
use ordinary MCP tool calls.

- **Claude Code.** Anthropic documents Code Mode for the native interactive CLI, starting
  with 2.1.323 and subject to its model, account, and provider requirements. Set
  `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1` before starting a fresh terminal session. To turn it
  off, remove the opt-in or set it to `0` and start a fresh session. Resuming a Code Mode
  session requires the opt-in. The standard T3 Claude Agent SDK launch uses its own entrypoint
  and currently has no supported Code Mode toggle.
  [Anthropic requirements](https://code.claude.com/docs/en/code-mode#requirements) ·
  [T3 Claude launch identity](https://github.com/pingdotgg/t3code/blob/71b792f1ae767ed5f8530877761c60fb8f9478f3/apps/server/src/provider/Drivers/ClaudeHome.ts#L64-L84)
- **Grok Build.** The Code Mode announcement covers the Grok Build TUI. The `@cursor/sdk`
  1.5.5 bundled by T3 in that release exposes MCP server registration and custom-tool callbacks.
  Those callbacks run in the host process without interactive approval.
  The public SDK surface has no way for a script to dispatch individual MCP calls through the
  active session's native permissions and hooks.
  [Grok Build TUI announcement](https://grok.com/news/cursor-is-now-grok-build) ·
  [SDK tool documentation](https://docs.grok.com/build/agents-window/sdk/typescript#custom-tools)

T3 injects `t3-code` with session-scoped authorization. `~/.agents/mcp.json` remains the source
for this module's managed servers and reserves that name for T3. In Claude and Grok Build, call
`t3_thread_wait` directly through the injected `t3-code` server when available. The Codex
adapter in the same T3 release exposes that wait through `t3-code-direct`.
[Codex direct-call routing](https://github.com/pingdotgg/t3code/blob/71b792f1ae767ed5f8530877761c60fb8f9478f3/apps/server/src/orchestration-v2/Adapters/CodexAdapter.ts#L1894-L1925)

A provider integration needs a T3 transcript from each provider using synthetic MCP tools.
The trace should show discovery of a tool and its input schema before dispatch, dependent
calls, concurrent independent calls, filtered results, and per-call approvals and hooks.
Check that a denied call never reaches the tool server. Capture protocol traffic and
diagnostics separately during success, a tool error, and cancellation of in-flight and queued
work, and verify that protocol framing stays valid. Exercise two sessions to check injected
tool scope and direct waits. Repeat sync and launch to check idempotence, unrelated settings,
and clean disablement.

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
