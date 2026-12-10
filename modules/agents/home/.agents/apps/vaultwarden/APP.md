+++
id = "vaultwarden"
description = "Self-hosted Bitwarden/Vaultwarden vault status and non-secret lookup via rbw"
requires = []

[triggers]
exact = ["vaultwarden", "bitwarden", "rbw"]
weak = ["password manager", "vault login", "totp code"]
binaries = ["rbw", "bitwarden", "bitwarden-desktop"]
+++

## Facts

- Uses `rbw` (installed from Arch `extra`) connected to the user's configured Vaultwarden account.
- **User-terminal-only commands:** run initial configuration, login, unlock, and sync directly in your own interactive terminal — never from an agent shell, so the configured server URL, account email, and `pinentry` prompts stay out of agent calls and live-screen automation:
  - `rbw config set base_url <url>`
  - `rbw config set email <email>`
  - `rbw config set lock_timeout 900`
  - `rbw login`
  - `rbw unlock` (prompts through the configured `pinentry` binary; raw stdin redirection does not supply the passphrase)
  - `rbw sync`
- Because `rbw` targets the full vault, keep `lock_timeout` short and run `rbw lock` when finished.
- On hooked providers (Claude Code, Codex, Antigravity, Grok), `PreToolUse` runs a cooperative allowlist guardrail blocking accidental direct `rbw` commands that print secrets, trigger login/unlock, or dump config. It is not a security sandbox against arbitrary subprocesses while `rbw-agent` is unlocked, and providers without shared hooks (OpenCode, Zed) do not run it.
- Never type passwords or TOTP codes via literal browser-action tool arguments or print raw vault entries to stdout or stderr.
- Scripted headless login using Vaultwarden credentials is deferred to `poipoi300/dotfiles#14`.

## Scripts

| Action | Command |
| --- | --- |
| Check whether `rbw` is installed and unlocked | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py status` |
| Search non-secret vault item metadata (`id`, `type`, `folder`, `name`) | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py find <query> [--folder <folder>]` |
| Include item usernames explicitly when needed | `python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py find <query> --include-user` |
