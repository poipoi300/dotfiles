+++
id = "vaultwarden"
description = "Self-hosted Bitwarden/Vaultwarden vault status check via rbw"
requires = []

[triggers]
exact = ["vaultwarden", "bitwarden", "rbw"]
weak = ["password manager", "vault login", "totp code"]
binaries = ["rbw", "bitwarden", "bitwarden-desktop"]
+++

## Facts

- Uses `rbw` (installed from Arch `extra`) connected to the user's configured Vaultwarden account.
- **User-terminal-only commands:** run initial configuration, login, unlock, sync, and item listing directly in your own interactive terminal — never from an agent shell, so the configured server URL, account email, and `pinentry` prompts stay out of agent calls and live-screen automation:
  - `rbw config set base_url <url>`
  - `rbw config set email <email>`
  - `rbw config set lock_timeout 900`
  - `rbw login`
  - `rbw unlock` (prompts through the configured `pinentry` binary; raw stdin redirection does not supply the passphrase)
  - `rbw sync`
  - `rbw list --fields id,type,folder,name`
- Because `rbw` targets the full vault, keep `lock_timeout` short and run `rbw lock` when finished.
- On hooked providers (Claude Code, Codex, Antigravity, Grok), `PreToolUse` runs a cooperative allowlist guardrail blocking accidental direct `rbw` commands that print secrets, trigger login/unlock, or dump config. It is not a security sandbox against arbitrary subprocesses while `rbw-agent` is unlocked, and providers without shared hooks (OpenCode, Zed) do not run it.
- Agents may type passwords and one-time codes (email, SMS or TOTP) into web forms with browser tools when a task needs them. Don't repeat them anywhere else, such as replies, logs or files.
- Offline fixtures check saved-URI eligibility, effective form ownership and POST origin, and browser diagnostic settings with dummy data.
- Issue `poipoi300/dotfiles#14` tracks the remaining proof for automation: exact vault item identity and a read path that cannot prompt after a lock or a reprompt, and that preserves the SSH agent environment. In `rbw` 1.15.0 CLI reads call `unlock()` and `rbw-agent` records each request's forwarded environment for SSH prompts.

## Scripts

| Action | Command |
| --- | --- |
| Check whether `rbw` is installed and unlocked | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py status` |
