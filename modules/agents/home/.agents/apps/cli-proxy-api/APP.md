+++
id = "cli-proxy-api"
description = "CLIProxyAPI provider logins (OpenAI Codex, Claude, xAI) and client keys"
requires = ["password-manager"]

[triggers]
exact = ["cliproxyapi login", "cliproxyapi logins", "cli-proxy-api login", "cli-proxy-api logins"]
weak = ["cliproxyapi", "cli-proxy-api"]
binaries = ["cli-proxy-api"]
+++

- Logins: `cli-proxy-api -config ~/.config/cli-proxy-api/config.yaml -codex-login` (or `-codex-device-login`, `-claude-login`, `-xai-login`; `-no-browser` prints the URL). The user finishes each in the browser.
- Tokens: one plaintext JSON file per account in `auth-dir` (default `~/.cli-proxy-api`). The `api-keys` list in the config holds the proxy's own client keys: secrets too.
- Rotate a provider login: revoke it on the provider side (`openai`, `anthropic`, `xai`), delete that account's file, log in again, restart the service.
- The `/v0/management` API is retired on 2027-01-01 in favour of `/v8/management`.
