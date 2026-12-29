+++
id = "npm"
description = "npm registry access tokens"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["npm access token", "npm access tokens", "npmjs.com/settings"]
weak = ["npm token", "npm tokens", "npm login", "npm whoami", "npmrc", "npm_token"]
+++

- Tokens: npmjs.com → avatar → Access Tokens. Only granular tokens exist; shown once; scope them to packages, read-only where possible, optional CIDR, never bypass 2FA.
- CLI: `npm token list`, `npm token revoke <id>` (check `npm token --help`: docs also say `delete`); `npm token create` prompts for the password and OTP, so the user runs it.
- Local: `~/.npmrc` line `//registry.npmjs.org/:_authToken=`, conventionally `${NPM_TOKEN}`.
- Check a token: `GET https://registry.npmjs.org/-/whoami` with `Authorization: Bearer` (200 live, 401 dead); keyprobe does this. Revocation can take up to an hour.
