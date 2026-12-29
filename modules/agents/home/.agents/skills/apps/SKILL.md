---
name: apps
description: Use when a task needs a tool, site, account, or desktop app playbook that is not already in context, including any lookup in the user's own accounts (orders, mail, bills, messages).
---

# Apps

```sh
playbook                    # list every playbook
playbook amazon             # read one, or several: playbook amazon zen-browser; one account: playbook <app>/<account>
```

(`playbook` runs `python3 -I -B ~/.agents/skills/apps/scripts/apps.py`.) A playbook ends with the names of others it needs, such as the password manager's; open those before using what they cover. A hook also names playbooks that match a prompt or a tool call: open the ones the task needs. If an app has several accounts and the task doesn't pick one, ask before changing anything.

When a task needs the user's account on a site that has no playbook, open `zen-browser` before opening the site in any browser.

## Keeping apps current

- App playbooks and scripts are living tools. When one helps less than it could with the task at hand, or handles a secret less safely than it could, improve it in the same session, with tests for scripts. If the change is too large for the session, file an issue in the dotfiles repo instead.
- **Load the `app-scripts` skill** ([SKILL.md](../app-scripts/SKILL.md)) before writing or changing a script, or a playbook line, that signs in or handles a secret or personal detail. It defines how a value goes from its store to the program that uses it without the agent seeing it, for web, command-line and desktop apps.
- When a site or app surprises you (its sign-in steps, two-factor prompts, popups, rate limits or broken flows), record the fact and the working route in that app's `APP.md`. If no app exists for it yet, create one as `## Adding an app` describes.

## Adding an app

- `~/.agents/apps/<id>/APP.md`: `+++` TOML frontmatter with `id`, `description`, optional `requires`, `[triggers]` (`exact` phrases, `domains`, `binaries` and `repos` are strong matches; `weak` phrases are only tried when nothing matches strongly) and optional `[account_defaults]` (`preferences`, `procedures`, flat `settings`).
- Agents see only the `id` and `description` until they open the playbook, so the description says what it is for, in the words of a task.
- The body is a list of commands that can be chained, each with a short comment, then the few warnings that prevent a real mistake. Give a script a short command in `~/.local/bin`, as `zen` and `vw` have. Background goes in a `REFERENCE.md` beside it. A test fails past 2,500 characters.
- `tools` takes T3's `preview_open` and `preview_navigate`, and matches when one opens a page beyond this machine. It needs a `stop` text, which refuses that call once per session and says what to do instead. Nothing else blocks a call.
- `requires` names other playbooks the agent will need. A playbook whose steps run in `zen-browser` lists it before `password-manager`.
- Apps that sign in require `password-manager`, never a specific manager: `~/.agents/apps/config.toml` names it (`password_manager = "<app id>"`).
- `accounts/<account>.toml` holds per-account deltas only (`id`, `label`, HTTPS `url`, `vault_item`, `vault_folder`, `[triggers]`, extra `preferences`, `procedures`, `settings`). Private accounts go in `dotfiles-private/modules/agents-private/home/.agents/apps/<id>/accounts/`.
- A command that needs a secret or personal detail takes a reference, never the value (`app-scripts`).
- Never commit secrets, session cookies, personal emails or student identifiers. Validate: `python3 -I -B -m unittest discover -s ~/.agents/tests -p test_app_manifests.py`.
