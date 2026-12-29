+++
id = "google-cloud"
description = "Google Cloud API keys (Gemini API, Maps)"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["aistudio.google.com/apikey", "gcloud services api-keys", "console.cloud.google.com/apis/credentials"]
weak = [
    "google cloud api key", "gcp api key", "gemini api key", "maps api key", "google maps key", "ai studio key",
    "gemini_api_key", "google_api_key",
]
+++

- Keys: https://console.cloud.google.com/apis/credentials (it has Rotate key); Gemini keys also at https://aistudio.google.com/apikey. Env vars: `GEMINI_API_KEY` or `GOOGLE_API_KEY` (the latter wins when both are set).
- Check a key: `GET https://generativelanguage.googleapis.com/v1beta/models` with header `x-goog-api-key` (never in the URL). keyprobe: 200 live; 403 the key exists but Gemini is disabled or restricted for it (Maps-only keys land here); 400 `API_KEY_INVALID` dead.
- gcloud (role `roles/serviceusage.apiKeysAdmin`): `gcloud services api-keys list|create|delete|undelete|get-key-string`. Restrict new keys with `--api-target=service=<api>.googleapis.com` and one of `--allowed-ips|--allowed-referrers|--allowed-application|--allowed-bundle-ids`. Updates replace all restrictions, so pass every one. `create` and `get-key-string` print the key: send it straight to a 0600 file (`(umask 077; gcloud services api-keys get-key-string <key> --format='value(keyString)' > <file>)`), never to the transcript.
- Rotate: one restricted key per use (Maps apart from Gemini), switch consumers, delete the old key (undeletable for 30 days).
