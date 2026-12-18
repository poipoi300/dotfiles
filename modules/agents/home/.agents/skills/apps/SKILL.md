---
name: apps
description: Use when a task needs a tool, site, account, or desktop app playbook that is not already in context.
---

# Apps

Run `python3 -I -B ~/.agents/skills/apps/scripts/apps.py <app>[/<account>]...` for the apps the task touches, and follow what it prints: their playbooks plus every playbook they require, including the configured password manager's for apps that sign in. Without arguments it lists the available apps. The router hook already injects matching playbooks on prompts and tool calls, so skip any already in context. If an app has several accounts and the task doesn't pick one, ask before changing anything.

## Adding an app

- `~/.agents/apps/<id>/APP.md`: `+++` TOML frontmatter with `id`, `description`, optional `requires`, `[triggers]` (`exact` phrases, `domains` and `binaries` inject the playbook; `weak` phrases only hint) and optional `[account_defaults]` (`preferences`, `procedures`, flat `settings`). Keep the body to short facts and a `## Scripts` table.
- Apps that sign in require `password-manager`, never a specific manager: `~/.agents/apps/config.toml` names it (`password_manager = "<app id>"`).
- `accounts/<account>.toml` holds per-account deltas only (`id`, `label`, HTTPS `url`, `vault_item`, `vault_folder`, `[triggers]`, extra `preferences`, `procedures`, `settings`). Private accounts go in `dotfiles-private/modules/agents-private/home/.agents/apps/<id>/accounts/`.
- Never commit secrets, session cookies, personal emails or student identifiers. Validate: `python3 -I -B -m unittest discover -s ~/.agents/tests -p test_app_manifests.py`.
