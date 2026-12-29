+++
id = "openrouter"
description = "OpenRouter API keys"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["openrouter management key", "openrouter management keys", "openrouter.ai/settings/keys"]
weak = ["openrouter api key", "openrouter api keys", "openrouter key", "openrouter_api_key"]
+++

- Keys: https://openrouter.ai/settings/keys. A key is shown once. Env var by convention: `OPENROUTER_API_KEY`.
- Check a key: `GET https://openrouter.ai/api/v1/key` with `Authorization: Bearer` (200 live, 401 dead); keyprobe does this.
- API rotation needs a management key (https://openrouter.ai/settings/management-keys; the first one is made in the web UI; give it an expiry): `POST /api/v1/keys` creates a key and returns it, `GET /api/v1/keys` lists hashes, `DELETE /api/v1/keys/{hash}` deletes. The create response holds the new key: write it straight to a 0600 file (`(umask 077; curl -sS -o <file> ...)`), never print it.
- Rotate: create the new key, switch consumers, delete the old one, then check usage at https://openrouter.ai/activity.
