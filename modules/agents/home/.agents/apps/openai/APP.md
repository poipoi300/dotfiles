+++
id = "openai"
description = "OpenAI API keys and ChatGPT sessions"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["openai admin key", "openai admin keys", "platform.openai.com/api-keys", "chatgpt sessions"]
weak = ["openai api key", "openai api keys", "openai key", "openai_api_key"]
+++

- Keys: https://platform.openai.com/api-keys (shown once; the trash icon deletes). Env var: `OPENAI_API_KEY`. Usage: https://platform.openai.com/usage.
- Check a key: `GET https://api.openai.com/v1/models` with `Authorization: Bearer` (200 or 429 live, 401 dead); keyprobe does this.
- ChatGPT sign-ins: Settings → Security → log out of all devices (others end within 30 minutes). Whether that ends Codex or CLIProxyAPI OAuth tokens is undocumented: also delete the local token and sign in again (`cli-proxy-api`).
