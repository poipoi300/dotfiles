+++
id = "xai"
description = "xAI (Grok) API keys"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["xai management key", "xai management keys"]
weak = ["xai api key", "xai api keys", "xai key", "grok api key", "xai console", "xai_api_key"]
domains = ["console.x.ai"]
+++

- Keys: https://console.x.ai → the team's API Keys page. Env var: `XAI_API_KEY`.
- Check a key: `GET https://api.x.ai/v1/api-key` with `Authorization: Bearer` returns `api_key_disabled` and `api_key_blocked` (400 or 401: invalid); keyprobe does this and reports disabled or blocked keys as `disabled`: they can be re-enabled, so delete them.
- API rotation needs a management key (console → Settings → Management Keys) on `https://management-api.x.ai`: `GET` or `POST /auth/teams/{teamId}/api-keys`, `DELETE /auth/api-keys/{apiKeyId}`. A `POST` response holds the new key: write it straight to a 0600 file, never print it.
- The OAuth grant behind `cli-proxy-api -xai-login` has no documented revocation page: delete the local token and sign in again.
