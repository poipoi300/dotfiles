# Shared role briefs

The ten Markdown briefs in this directory are the maintained task bodies.
`adversary.md` adapts the adversary brief from pstack's `interrogate` skill
(MIT, © 2026 Lauren Tan, see `LICENSE-pstack`).
`catalog.json` owns descriptions and Claude's supported native metadata.
Claude's files under `~/.claude/agents` are generated adapters that explicitly
read these briefs. Every adapter inherits the session's chosen model; the old
model pins survive only in the private historical archive.

Use a role when the task calls for it. Read the selected brief, then give the
worker the absolute brief path, objective, repository/checkout, allowed files,
inputs, relevant skills, checks, and required output. A role name is a label,
not evidence that a custom agent is registered in the active harness.

In T3, follow the live orchestration instructions and tool schemas. A T3 task
receives no parent history, so its brief must carry the whole contract. Select
models/options from live capabilities only when selection is needed. Honor
explicit user settings and unavailable-provider errors. Use T3-managed
worktree isolation when required; never make a checkout in the task prompt.
Fresh reviews receive the raw scope and evidence without the author's framing.
Every T3 `delegate_task` re-review is a fresh task; native reviewers follow
agent-roles "Review loops". A worker may use subagents for parts of its task and
stays responsible for what they return.

In Codex, the generated custom agents in `~/.codex/agents` read the same briefs;
spawn them by name when authorized by the current task. If delegation is unavailable or prohibited, perform permitted work
directly and disclose that a review was not independent. A read-only role's
access contract still applies; prompt constraints are not an OS sandbox.

Antigravity's subagents in `~/.gemini/config/agents` and Grok's agents in
`~/.grok/agents` are generated the same way; Antigravity's carry the Claude tool
grants mapped to its native tool names.

Regenerate/check the adapters (`launch.py sync` runs all of them; the Antigravity
and Grok ones only once `~/.gemini` and `~/.grok` exist):

```sh
python3 -I -B ~/.agents/roles/sync_codex.py --write
python3 -I -B ~/.agents/roles/sync_codex.py
python3 -I -B ~/.agents/roles/sync_claude.py --write
python3 -I -B ~/.agents/roles/sync_claude.py
python3 -I -B ~/.agents/roles/sync_antigravity.py --write
python3 -I -B ~/.agents/roles/sync_grok.py --write
```

The check is read-only (0 current, 1 regeneration needed, 2 invalid input).
Writes refuse files changed outside the renderer; reconcile those edits first.
When a brief is renamed or a role is removed from `catalog.json`, `--write` removes any stale
adapter inside that agents folder recorded in `*-adapter-state.json` whose digest still matches
(never following symlinks or deleting paths outside the folder); check mode reports 1 without
deleting it. Checks and writes still refuse (2) while another agent in the same folder declares
a role's name, such as a hand-written `my-reviewer.md` with `name: reviewer` or an edited or
untracked adapter left behind by a renamed brief: the provider would load one of them by name.
Rename or remove it.
The search covers nested folders and dot entries (dot files and dot folders) for every provider,
matching extensions case-insensitively, and linked folders for those whose loader enters them,
with each real folder read once and unreadable folders or unstatable, broken, or looping links
skipped so link cycles end. No VCS folder such as `.git` is excluded because none of the providers
that walk subfolders are known to filter it out (Codex's `discovery.rs` filters no names, and
Claude Code and Antigravity load dot folders), and standard `.git` metadata and editor swap,
backup, temp, or dangling lock files do not match a regular agent file. Observed with throwaway,
network-less fixture homes (2026-12, issue #23):

| Provider (version) | Nested folders | Linked folder | Linked file | Dot entries |
| --- | --- | --- | --- | --- |
| Claude Code 2.1.348 | nested (depth 1 tested) | followed (cycle did not hang) | loaded | loaded |
| Codex 0.177.3 | any depth | followed, no cycle guard (stops at the kernel's link limit) | loaded | loaded |
| Grok Build 1.0.92 | top level only | never entered | loaded | dot files loaded |
| Antigravity 1.5.30 | `*.md` at the top, plus `<subfolder>/agent.md` (case-insensitive) | followed for `agent.md` | loaded | loaded |

The check walks linked folders (including linked dot folders) for Claude, Codex and Antigravity,
and not for Grok. Codex's behaviour is also read from its source at `rust-v0.177.3`
(`agent-roles/src/discovery.rs` walks recursively without a cycle guard via
`exec-server/src/local_file_system.rs`, whose `read_directory` stats each symlink).

Static inspection of Grok Build 1.0.92 (`discovery.rs` and `definition_candidates.rs`) shows that
Grok searches project folders first (`.grok/agents`, then `.claude/agents`), then user folders
(`$GROK_HOME/agents`, `~/.grok/agents` if distinct, then `~/.claude/agents`), then bundled folders.
Subagent discovery keeps the first definition with an exact, case-sensitive declared `name`.
Named primary sessions search for `<name>.md` in the same folder order. The current catalog uses
that filename for every role. Of the two generated user adapters, Grok therefore loads its own
from `~/.grok/agents`. If the Grok copy is absent and no earlier definition loads, Grok can use
the Claude copy. Unique Claude-only user agents are still available.
Built-in names such as `explore` are reserved at user scope. The catalog's `Explore` is distinct.

Grok Build 1.0.92 has no config switch or path ignore list for `~/.claude/agents`.
`[compat.claude] agents` (also `GROK_CLAUDE_AGENTS_ENABLED`) controls `CLAUDE*.md` instruction files.

The provider launchers (`launch.py`, via `bin/agent-claude` and `bin/agent-codex`) regenerate
both adapter sets and the hook registrations on every start, after the MCP sync; a failure is
reported on stderr and does not block the provider. `launch.py sync` does the same once.
The generated adapters and the `*-adapter-state.json` files they leave here are local deployment
state, not sources. An optional `migration-baseline.json` (digests of hand-written agents that
the first write may replace) is never needed on a fresh machine. Account-synced skill content
is not copied here.
