+++
id = "anthropic"
description = "Anthropic API keys and claude.ai sessions"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["anthropic admin key", "anthropic admin keys", "claude.ai sessions"]
weak = ["anthropic api key", "anthropic api keys", "anthropic key", "claude api key", "anthropic console", "claude console", "anthropic_api_key"]
domains = ["console.anthropic.com"]
+++

- Keys: https://platform.claude.com/keys/api-keys. Shown once; the expiry is fixed at creation; Disable is reversible, Delete is permanent. Env var: `ANTHROPIC_API_KEY`.
- Check a key: `GET https://api.anthropic.com/v1/models` with `x-api-key` and `anthropic-version: 2023-06-01` (200 live, 401 dead); keyprobe does this.
- claude.ai sessions: https://claude.ai/settings/account → active sessions → log out. Sources disagree on whether that signs out Claude Code: delete the local token and sign in again (`claude` `/login`, or `cli-proxy-api`).
