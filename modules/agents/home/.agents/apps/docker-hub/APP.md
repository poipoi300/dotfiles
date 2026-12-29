+++
id = "docker-hub"
description = "Docker Hub personal access tokens"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["docker hub access token", "docker hub access tokens", "docker hub token", "docker hub pat"]
weak = ["docker access token", "docker pat", "dckr_pat", "docker hub", "dockerhub", "docker login"]
domains = ["app.docker.com"]
+++

- Tokens: https://app.docker.com → Account settings → Personal access tokens. Shown once; the expiry is fixed at creation; Deactivate or Delete.
- Check a token (needs the account name): `POST https://hub.docker.com/v2/auth/token` with `{"identifier": "<user>", "secret": "<token>"}` from a file (200 valid, 401 invalid). keyprobe doesn't check these.
- With the JWT that returns: `GET` or `POST /v2/access-tokens`, `PATCH` or `DELETE /v2/access-tokens/{uuid}`.
- Local: `docker login -u <user> --password-stdin < <file>` (never `-p`), stored in `~/.docker/config.json` or a credential helper.
