---
name: apps
description: Use when a task needs a tool, site, account, or desktop app playbook that is not already in context, including any lookup in the user's own accounts (orders, mail, bills, messages).
---

# Apps

Run `python3 -I -B ~/.agents/skills/apps/scripts/apps.py <app>[/<account>]...` for the apps the task touches, and follow what it prints: their playbooks, then the names of others they need, such as the password manager's for apps that sign in, and of any you asked for that didn't fit. Load each of those the same way before using what it covers. Without arguments it lists the available apps. The router hook already injects matching playbooks on prompts and tool calls, so skip any already in context. If an app has several accounts and the task doesn't pick one, ask before changing anything.

When a task needs the user's account on a site that has no playbook, load `zen-browser` before opening the site in any browser.

## Keeping apps current

- App playbooks and scripts are living tools. When one helps less than it could with the task at hand, or handles a secret less safely than it could, improve it in the same session, with tests for scripts. If the change is too large for the session, file an issue in the dotfiles repo instead.
- Prefer scripts that hand a secret straight to the program that consumes it, such as a git credential helper or an environment variable for a child process, over printing it for the agent to copy.
- When a site or app surprises you (its sign-in steps, two-factor prompts, popups, rate limits or broken flows), record the fact and the working route in that app's `APP.md`. If no app exists for it yet, create one as `## Adding an app` describes.

## Adding an app

- `~/.agents/apps/<id>/APP.md`: `+++` TOML frontmatter with `id`, `description`, optional `requires`, `[triggers]` (`exact` phrases, `domains`, `binaries` and `tools` inject the playbook; `weak` phrases only hint) and optional `[account_defaults]` (`preferences`, `procedures`, flat `settings`). Keep the body to short facts and a `## Scripts` table. Providers cut long text, so a test fails past 7,500 characters: move background to a `REFERENCE.md` beside the playbook and link it.
- `tools` takes T3's `preview_open` and `preview_navigate`, and matches when one opens a page beyond this machine.
- `requires` names other playbooks for the agent to load; only their descriptions are shown, so a description has to say when to load the playbook. A playbook whose steps run in `zen-browser` lists it before `password-manager`.
- Apps that sign in require `password-manager`, never a specific manager: `~/.agents/apps/config.toml` names it (`password_manager = "<app id>"`).
- `accounts/<account>.toml` holds per-account deltas only (`id`, `label`, HTTPS `url`, `vault_item`, `vault_folder`, `[triggers]`, extra `preferences`, `procedures`, `settings`). Private accounts go in `dotfiles-private/modules/agents-private/home/.agents/apps/<id>/accounts/`.
- Never commit secrets, session cookies, personal emails or student identifiers. Validate: `python3 -I -B -m unittest discover -s ~/.agents/tests -p test_app_manifests.py`.
