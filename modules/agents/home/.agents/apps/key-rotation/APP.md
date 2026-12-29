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

Details of each step: `~/.agents/apps/key-rotation/REFERENCE.md`.

```sh
keyprobe scan REPO...            # find leaked keys in files and git history, without the network
keyprobe scan REPO... --probe    # also ask each service whether its keys are live
playbook openai npm              # how each service creates, checks and revokes keys
```

1. Scan the repository roots, then read the playbook of each `live` or `unknown` service.
2. Create the replacement first. Get it into a 0600 file that git doesn't track, without reading it: T3's `request_secret` with `delivery: "file"`, a command that writes there, or the user from their own terminal.
3. Switch what uses the key, and ask the user to save the new one in the password manager.
4. Revoke the old key, then scan again until it shows `dead`. Delete `disabled` keys too.
5. Check the service's usage page for activity the user didn't make.

- Never print, echo or paste a key, or pass one as a command argument.
- Exit status 1 means a scan was incomplete.
