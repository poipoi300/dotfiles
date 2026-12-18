+++
id = "key-rotation"
description = "Find leaked API keys, check which still work, and rotate them"
requires = []

[triggers]
exact = [
    "key rotation", "credential rotation", "rotate keys", "rotate my keys", "rotate the keys", "rotate api key",
    "rotate api keys", "rotate tokens", "rotate my tokens", "rotate credentials", "rotate my credentials",
    "leaked key", "leaked keys", "leaked api key", "leaked api keys", "leaked secret", "leaked secrets",
    "leaked token", "leaked tokens", "revoke api key", "revoke api keys", "keyprobe",
]
weak = ["revoke", "rotate key", "rotate token"]
+++

## Procedure

1. Find: `keyprobe.py scan <repos or folders>... --probe`. Give repository roots or folders holding them (a subfolder of a repository gets no history scan). For every repository found up to 4 folders deep it scans the history (all refs and the reflog) and `.git/config` (tokens in remote URLs), then each path's current files, printing one JSON line per scope as it finishes. Each leak shows its service, a fingerprint (a local HMAC, the same in every line and run on this machine) and where it appears. `--probe` checks keys whose format the service alone issues: `live`, `dead`, `disabled` (xAI: can be re-enabled) or `unknown`. Admin, OAuth and context-guessed keys are never sent anywhere. Exit status 1 means a scope has an `error` and its results may be incomplete; `warnings` name a `.gitleaksignore` that hides findings. Never print, echo or paste a key value.
2. Read each `live` or `unknown` service's playbook: `python3 -I -B ~/.agents/skills/apps/scripts/apps.py <service>`.
3. Create the replacement before revoking: least privilege, an expiry when offered. Dashboards need the user's signed-in browser; API routes need the management credential the playbook names.
4. Collect the new secret privately: T3 `request_secret` with `delivery: "file"`; elsewhere the user writes it into the target file from their own terminal. A command or API call that returns a key writes it straight to a 0600 file. Never in chat, output or a command argument.
5. Put it where its consumers read it (an untracked 0600 env file or the tool's credential store), switch the consumers, and ask the user to save it in the password manager.
6. Revoke the old key, then scan again until its fingerprint shows `dead` (npm can take an hour). `dead` only means the service rejects it: delete keys that were merely disabled, `disabled` ones included. Confirm `unknown` ones on the service's key page.
7. Check the service's usage or billing page for activity the user didn't make. A dead key left in git history needs no history rewrite; remove live copies from working trees.

Services with playbooks: `alpaca`, `alpha-vantage`, `anthropic`, `artificial-analysis`, `cli-proxy-api`, `docker-hub`, `google-account`, `google-cloud`, `hugging-face`, `npm`, `ollama`, `openai`, `openrouter`, `xai`.

## Scripts

| Action | Command |
| --- | --- |
| Find leaked keys (no network) | `python3 -I -B ~/.agents/apps/key-rotation/scripts/keyprobe.py scan <path>...` |
| Find them and check each with its service | `python3 -I -B ~/.agents/apps/key-rotation/scripts/keyprobe.py scan <path>... --probe` |
| Also list findings of unknown services | add `--all` |
