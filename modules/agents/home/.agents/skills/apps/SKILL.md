---
name: apps
description: Use when a task needs a tool, site, account, or desktop app playbook that is not already in context.
---

# Personal Apps

The shared router hook (`~/.agents/hooks/app_router.py`) injects matching app, account, and skill playbooks on prompts (`UserPromptSubmit` / `PreInvocation`) and as a best-effort one-shot notice on exact shell/browser tool calls (`PreToolUse`). Weak matches point to candidate playbooks. Session deduplication resets after `compact` or `clear` on Claude Code and Codex. On Antigravity, reload the playbook manually if you still need it after compaction.

## Lookup Workflow

1. Look for the matching `APP.md` under `~/.agents/apps/<id>/` or `~/.agents/skills/<id>/`. The app directory takes precedence for a shared ID. For Blender work, read `~/.agents/skills/blender-modeling/APP.md` when its playbook is missing from context.
2. Read the matching `APP.md`, every playbook listed in `requires`, and the matching `accounts/<id>.toml` (when present) before acting.
3. If multiple accounts exist and the prompt does not uniquely pick one, ask or disambiguate from context before taking state-changing actions.
4. When the requested action appears in `## Scripts`, run that command. For unlisted or one-off actions, proceed normally without building a new script.

## Adding an App or Account

- Put metadata in `+++`-delimited TOML frontmatter at the top of `~/.agents/apps/<app-id>/APP.md` (no parallel metadata file).
- Put platform-shared triggers (including `repos`) in top-level `[triggers]`.
- Put structured defaults shared across same-site accounts (`preferences`, `procedures`, flat scalar `settings`) in `[account_defaults]` instead of repeating them in the markdown body or in every account file.
- Keep optional `accounts/<account-id>.toml` strictly to per-account deltas (`id`, `label`, optional HTTPS `url`, optional `vault_item` / `vault_folder`, account-specific `[triggers]`, and extra `preferences` / `procedures` / `settings`). A `url` hostname is derived automatically as a domain trigger.
- Never commit secrets, session cookies, personal emails, or student identifiers. Private accounts can live in `dotfiles-private/modules/agents-private/home/.agents/apps/<app-id>/accounts/`.
