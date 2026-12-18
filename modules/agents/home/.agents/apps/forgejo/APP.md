+++
id = "forgejo"
description = "Self-hosted Forgejo and Gitea servers: git over HTTPS, API and repository access"
requires = ["password-manager"]

[triggers]
exact = ["forgejo", "gitea"]
weak = ["self-hosted git"]
+++

- Clone and push over HTTPS with the vault credential helper, set for the one host in the repository: `git config credential.https://<host>.helper '!python3 -I -B ~/.agents/apps/vaultwarden/scripts/vw.py git-credential --item <id>'`. Run git with `GIT_TERMINAL_PROMPT=0`.
- A server behind Cloudflare can refuse Python's default `User-Agent` (`Python-urllib/...`) with `error code: 1010`. git and curl get through, so set a curl-style `User-Agent` header in Python scripts.
- The SSH clone URL the server advertises can be wrong (`ssh://git@localhost/...` when its SSH domain isn't set). Use HTTPS.
- API: a private server answers anonymous calls with "Only signed in user is allowed to call APIs." `https://<host>/api/v1/...` takes Basic auth with the account's user name and password; run it through `vw.py exec` so neither shows up in the agent's context. `GET /api/v1/user/repos` lists the repositories the account can reach, including ones it collaborates on.
