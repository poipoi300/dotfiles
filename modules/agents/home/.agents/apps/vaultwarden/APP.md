+++
id = "vaultwarden"
description = "Self-hosted Bitwarden/Vaultwarden vault: lock state, item lookup and reads via rbw"
requires = []

[triggers]
exact = ["vaultwarden", "bitwarden", "rbw"]
weak = ["password manager", "vault login", "totp code"]
binaries = ["rbw", "bitwarden", "bitwarden-desktop"]
+++

## Facts

- Uses `rbw` (installed from Arch `extra`) connected to the user's configured Vaultwarden account.
- **User-terminal-only commands:** the user runs setup, login and unlock in their own terminal, so the master password and `pinentry` prompts never pass through an agent:
  - `rbw config set base_url <url>`
  - `rbw config set email <email>`
  - `rbw config set lock_timeout 2592000` (30 days: the vault stays unlocked until reboot or logout)
  - `rbw login`
  - `rbw unlock` (prompts through the configured `pinentry` binary; raw stdin redirection does not supply the passphrase). Needed once after each boot.
- Agents read the vault only through `vw.py list` and `vw.py get`, which:
  - refuse while the vault is locked, because every `rbw` read would otherwise open a `pinentry` prompt on the user's screen;
  - never return the master password: before printing anything, `get` derives the vault key the way `rbw unlock` does from every value in the item (fields, notes, custom fields and password history), and from each line, text either side of a `:` or `=`, and run of up to 8 words in them, also across line breaks. Each of these is also tried with up to 4, or all, of the quotes, brackets and other punctuation at its ends removed. Words over 40 characters, such as the lines of a key or certificate, are tried alone but not as part of a run. Lengths are counted in UTF-16 units, as Bitwarden counts them. It refuses the whole item if any of them unlocks the vault, and refuses items with too much text to check (`too_long_to_check`). This needs `python-argon2-cffi` for Argon2id accounts and fails closed without it;
  - also skip items that look like Vaultwarden's own login, in `list` and `get`: names like Vaultwarden or Bitwarden in any spelling, and any address on a Bitwarden host or a host of the server `rbw` logs in to, in any IDNA, IPv6 or numeric IPv4 spelling a browser accepts;
  - read items by their exact id, and check that `rbw` returned that item;
  - refuse items with master password re-prompt, since reading them opens `pinentry`. The user can turn re-prompt off on an item to share it.
- `list` shows each saved address without its user, password, query or fragment, and leaves out addresses where those can't be told apart, such as a saved password with an unencoded `/`, `?` or `#`.
- `vw.py get --field totp` returns the current authenticator code and the seconds it stays valid, computed from the item's saved key.
- On hooked providers (Claude Code, Codex, Antigravity, Grok), `PreToolUse` runs a cooperative allowlist guardrail blocking direct `rbw` commands that print secrets, trigger login/unlock, or dump config, so reads go through `vw.py`. It is not a security sandbox against arbitrary subprocesses while `rbw-agent` is unlocked, and providers without shared hooks (OpenCode, Zed) do not run it.
- Agents may type passwords and one-time codes (email, SMS or TOTP) into web forms with browser tools when a task needs them. Don't repeat them anywhere else, such as replies, logs or files.
- `vw.py` passes its inherited environment and stdin to `rbw` unchanged: `rbw-agent` saves each request's environment for its SSH agent prompts, so scrubbing it would misdirect them.
- Two short windows can still open one `pinentry` prompt: the vault locking or `rbw-agent` restarting between `vw.py`'s lock check and its read, and master password re-prompt being turned on for an item while `rbw-agent` is syncing. The long `lock_timeout` makes the first rare.
- The master password check only finds it as a whole value, line, labelled value or run of words. Text glued to it, such as `pw:hunter2,next`, is not caught.
- `rbw sync` refreshes the account key but not its KDF settings. After changing the KDF in the web vault, run `rbw purge`, then `rbw login` and `rbw unlock` (`rbw login` alone keeps the cached settings), or the check can no longer recognise the master password.
- The user set `pinentry` to `pinentry-tty` so login and unlock work from a terminal alone, including T3's terminal on a phone.
- Offline fixtures check saved-URI eligibility, effective form ownership and POST origin, and browser diagnostic settings with dummy data.
- Issue `poipoi300/dotfiles#14` tracks scripted form filling (`vw.py fill-login`) and the Omnivox login built on it.

## Scripts

| Action | Command |
| --- | --- |
| Check whether `rbw` is installed and unlocked | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py status` |
| Find items, without secrets, by text or by site | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py list [--search TEXT] [--url URL]` |
| Read one field of one item | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py get <id> [--field password\|username\|totp\|notes\|<name>]` |
