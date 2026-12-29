+++
id = "vaultwarden"
description = "The user's password vault, only through `vw`, never `rbw`: find, read, add and edit logins, and hand secrets to programs unseen"
requires = []

[triggers]
exact = ["vaultwarden", "bitwarden", "rbw"]
weak = ["password manager", "vault login", "totp code"]
binaries = ["rbw", "bitwarden", "bitwarden-desktop"]
+++

Details and troubleshooting: `~/.agents/apps/vaultwarden/REFERENCE.md`.

```sh
vw status                                # locked? the user runs `rbw unlock` in their own terminal
vw list --url URL                        # or --search TEXT: ids and names, no secrets or usernames
vw exec ID --env NAME=password -- CMD    # run a program with the secret in its environment
# in the repository; then run git with GIT_TERMINAL_PROMPT=0
git config credential.https://HOST.helper '!python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py git-credential --item ID'
vw get ID --field totp                   # prints it to you; also username, password, notes or a field's name
vw add NAME --username U --uri URL --password-file FILE
vw edit ID --password-file FILE          # or --notes-file, --append-notes-file, --totp-file, --stdin-json
```

- What you read goes to your model provider. Prefer `zen fill` for sign-ins, and `vw exec` or the git helper for programs; follow the `app-scripts` skill whenever a command needs a secret or personal detail.
- Never read a password, payment card, or code just to type it into a web form — if no blind command covers that field yet, hand that step to the user.
- Never run `rbw` yourself, and never ask for the master password.
- Don't work around a refusal: some items are off limits on purpose.
- Secrets go in by file, environment variable (`--password-env`, ...) or stdin, never on the command line. Don't run a command that prints one, such as `git credential fill`.
