+++
id = "vaultwarden"
description = "The user's password vault, only through its vw.py, never rbw: find, read, add and edit logins, and hand secrets to programs unseen"
requires = []

[triggers]
exact = ["vaultwarden", "bitwarden", "rbw"]
weak = ["password manager", "vault login", "totp code"]
binaries = ["rbw", "bitwarden", "bitwarden-desktop"]
+++

Background, exact checks and troubleshooting: [REFERENCE.md](REFERENCE.md) (`~/.agents/apps/vaultwarden/REFERENCE.md`).

## Rules

- Read and write the vault only through `vw.py`. Never run `rbw` commands that print secrets, sign in, unlock or dump config: hooks block them on most providers, but not on all.
- When `status` says the vault is locked, ask the user to run `rbw unlock` in their own terminal (needed once after each boot). Setup, login and unlock are theirs alone: the master password never passes through an agent.
- Whatever an agent reads goes to its model provider. Hand a secret straight to the program that needs it, and use `get` only when no program can take it directly.
- `vw.py` refuses some items on purpose: Vaultwarden's own login, any item it finds the master password in, items too long to check, and items with master password re-prompt (the user can turn that off on an item to share it). Don't work around a refusal.
- `add` and `edit` take secret values only from files, environment variables or `--stdin-json`, never on the command line, and never print them back. Notes with lines starting with `#` are refused. Agents can't delete items.
- `get --field totp` returns the current authenticator code and the seconds it stays valid.
- Agents may type passwords and one-time codes (email, SMS or TOTP) into web forms with browser tools when a task needs them. Don't repeat them anywhere else, such as replies, logs or files. What an agent types passes through its own tool call, so prefer the `zen-browser` app's `fill`, which hands an item's user name and password to a login form on a page the item is saved for and prints neither.

## Using secrets without reading them

- **Git over HTTPS:** set the helper for the one host, from the repository, with the command in the table, and run git with `GIT_TERMINAL_PROMPT=0`. It answers only for an HTTPS host the item's saved addresses allow. An item with no user name sends only the password: put the user name in the remote URL.
- **Other programs:** `vw.py exec` replaces itself with the command, with the named fields in its environment. Use it where the program reads the variable itself, or let a shell inside the command expand it, as in `-- sh -c 'curl -u "$U:$P" https://...'`.
- Both keep secrets out of an agent's context when used as intended; they are not a boundary. A command that prints the variable, or `git credential fill`, shows the secret, so don't run one.

## Scripts

| Action | Command |
| --- | --- |
| Check whether `rbw` is installed and unlocked | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py status` |
| Find items, without secrets, by text or by site | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py list [--search TEXT] [--url URL]` |
| Read one field of one item | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py get <id> [--field password\|username\|totp\|notes\|<name>]` |
| Add a new login item (secrets via file, env, or `--stdin-json`) | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py add <name> [--username U] [--folder F] [--uri URL ...] [--password-file P \| --password-env V] [--notes-file P \| --notes-env V] [--totp-file P \| --totp-env V] [--stdin-json]` |
| Edit a login or secure note's password/notes/TOTP by exact id | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py edit <id> [--password-file P \| --password-env V] [--notes-file P \| --notes-env V \| --append-notes-file P \| --append-notes-env V] [--totp-file P \| --totp-env V] [--stdin-json]` |
| Let git sign in to one host with one item | `git config credential.https://<host>.helper '!python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py git-credential --item <id>'` |
| Run a command with fields of one item in its environment | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py exec <id> --env NAME=FIELD [--env ...] -- <command> [args]` |
