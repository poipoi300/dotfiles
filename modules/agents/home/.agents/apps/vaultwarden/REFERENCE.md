# Vaultwarden: background

What agents need to act is in [APP.md](APP.md).

## Setup

- `vw` is `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py`. Git helpers use the full command, so they also work where `~/.local/bin` isn't on `PATH`.
- Uses `rbw` (`rbw-poipoi` local build from upstream 1.15.0 with the Vaultwarden 1.37 `encryptedFor` fix and `rbw edit --totp`) connected to the user's configured Vaultwarden account.
- The user runs setup, login and unlock in their own terminal, so the master password and `pinentry` prompts never pass through an agent:
  - `rbw config set base_url <url>`
  - `rbw config set email <email>`
  - `rbw config set lock_timeout 2592000` (30 days: the vault stays unlocked until reboot or logout)
  - `rbw login`
  - `rbw unlock` (needed once after each boot; prompts through the configured `pinentry` binary; raw stdin redirection does not supply the passphrase)
- The user set `pinentry` to `pinentry-tty` so login and unlock work from a terminal alone, including T3's terminal on a phone.
- On hooked providers (Claude Code, Codex, Antigravity, Grok), `PreToolUse` runs a cooperative allowlist guardrail blocking direct `rbw` commands that print secrets, trigger login/unlock, or dump config, so reads go through `vw.py`. It is not a security sandbox against arbitrary subprocesses while `rbw-agent` is unlocked, and providers without shared hooks (OpenCode, Zed) do not run it.
- To see what that guardrail decides for a command, pass the command as text in a quoted heredoc. This runs nothing, and needs no exemption, because the guardrail reads such text as data. `--lines` judges each line separately:

  ```sh
  python3 -I -B ~/.agents/hooks/app_router.py --lines <<'EOF'
  rbw get example
  rbw unlocked
  EOF
  ```

## What `vw.py` checks

`list`, `get`, `git-credential`, `exec`, `add` and `edit` share the same checks. These:

- refuse while the vault is locked, because every `rbw` read or write would otherwise open a `pinentry` prompt on the user's screen;
- never hand on or store the master password: before reading or writing, `vw.py` derives the vault key the way `rbw unlock` does from every value in the item (fields, notes, custom fields and password history), and from each line, text either side of a `:` or `=`, and run of up to 8 words in them, also across line breaks. Each of these is also tried with up to 4, or all, of the quotes, brackets and other punctuation at its ends removed. Words over 40 characters, such as the lines of a key or certificate, are tried alone but not as part of a run. Lengths are counted in UTF-16 units, as Bitwarden counts them. It refuses the whole item if any of them unlocks the vault, and refuses items with too much text to check (`too_long_to_check`). This needs `python-argon2-cffi` for Argon2id accounts and fails closed without it;
- also skip or refuse items that look like Vaultwarden's own login, in every command: names like Vaultwarden or Bitwarden in any spelling, and any address on a Bitwarden host or a host of the server `rbw` logs in to, in any IDNA, IPv6 or numeric IPv4 spelling a browser accepts;
- read and edit items by their exact id, and check that `rbw` returned that item;
- refuse items with master password re-prompt, since reading or editing them opens `pinentry`. The user can turn re-prompt off on an item to share it.
- `add` and `edit` take secrets as `--password-file` or `--password-env`, `--notes-file` or `--notes-env`, `--totp-file` or `--totp-env`, or `--stdin-json`; `edit` also takes `--append-notes-file` and `--append-notes-env`, and `add` takes `--folder`. They never print a secret back.
- `add` also checks metadata (`name`, `username`, `folder`, `uris`) against the master password. `--totp-*` validates the TOTP spec before writing to the native Login authenticator key field (`rbw edit --totp`). `--*-env` variables are stripped from `rbw`'s child environment before writing.
- Notes containing `#`-prefixed lines are refused because `rbw`'s parser drops them, which would lose data silently. Only Login and Secure Note items can be edited. Deletion (`rbw remove`) stays intentionally unavailable to agents.
- `list` shows each saved address without its user, password, query or fragment, and leaves out addresses where those can't be told apart, such as a saved password with an unencoded `/`, `?` or `#`.
- `vw.py` passes its inherited environment and stdin to `rbw` unchanged: `rbw-agent` saves each request's environment for its SSH agent prompts, so scrubbing it would misdirect them.
- Two short windows can still open one `pinentry` prompt: the vault locking or `rbw-agent` restarting between `vw.py`'s lock check and its read, and master password re-prompt being turned on for an item while `rbw-agent` is syncing. The long `lock_timeout` makes the first rare.
- The master password check only finds it as a whole value, line, labelled value or run of words. Text glued to it, such as `pw:hunter2,next`, is not caught.
- Offline fixtures check saved-URI eligibility, effective form ownership and POST origin, and browser diagnostic settings with dummy data.
- Issue `poipoi300/dotfiles#14` tracks scripted form filling (`vw.py fill-login`) and the Omnivox login built on it.

## Handing secrets to programs

- Set the git helper for the one host, from the repository, and run git with `GIT_TERMINAL_PROMPT=0`. An item with no user name sends only the password: put the user name in the remote URL.
- `git-credential` answers only `get`, only for an HTTPS host the item's saved addresses allow, and only for the item's user name if git names one. For any other site or user it prints nothing, so git moves on to its next helper. `store` and `erase` do nothing, so the vault stays the only copy. Its own errors (`locked`, `excluded` and the like) go to stderr as JSON.
- `exec` replaces itself with the command. Use it where the program reads the variable itself, or let a shell inside the command expand it, as in `-- sh -c 'curl -u "$U:$P" https://...'`.
- `exec` names fields as `get` does. Its own errors go to stderr as JSON with exit status 125, or 126 if the command can't start and 127 if it isn't found. Otherwise the status is the command's.
- These keep secrets out of an agent's context when used as intended; they are not a boundary: a command that prints the variable shows the secret.
- `get --field totp` returns the current authenticator code and the seconds it stays valid.

## Troubleshooting

- `failed to load db` with `EOF while parsing` means `rbw-agent` is rewriting its cache file in place (upstream `doy/rbw#393`). Wait a few seconds and retry; it clears once the write finishes.
- `rbw sync` refreshes the account key but not its KDF settings. After changing the KDF in the web vault, run `rbw purge`, then `rbw login` and `rbw unlock` (`rbw login` alone keeps the cached settings), or the check can no longer recognise the master password.
