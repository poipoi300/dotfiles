# GitHub runner

Run GitHub Actions jobs on this machine, for workflows that need its GPU or a
headless compositor (for example regenerating README screenshots after a merge).

The runner connects out to GitHub over HTTPS and long-polls for jobs. No port is
opened. While the machine is off, jobs wait in GitHub's queue for up to a day.

## Isolation

Every instance runs as the `ghrunner` system user, with its home in
`/var/lib/ghrunner`. It is a member of `video` and `render` only. The unit adds:

- `ProtectHome=yes`: `/home`, `/root` and `/run/user` (the desktop's sockets)
  are hidden.
- `ProtectSystem=strict`: the only writable path is `/var/lib/ghrunner`.
- `PrivateTmp`, `PrivateIPC`, `NoNewPrivileges` and no capabilities.
- Lower CPU and IO weights.

Abstract unix sockets are shared across the host's network namespace, so a job
could still reach the desktop's Xwayland at `@/tmp/.X11-unix/X0`. Capture
tooling that starts its own compositor should run it in a private network
namespace. forge's screenshot harness does this.

Only use the runner with trusted workflows: ones triggered by `push` to the
default branch or by `workflow_dispatch`, never by `pull_request` or
`pull_request_target`. On a public repository, also require approval for
workflows from outside contributors (Settings → Actions → General). Otherwise a
fork PR could add a workflow that targets this runner.

## Adding a repository

One instance per repository, because personal-account runners belong to one
repository. List the instance in a private module, for example
`units.system = ["github-runner@myapp.service"]`. Run `arcus apply`, then
register it. The token is valid for one hour and is read from standard input:

```sh
gh api -X POST repos/OWNER/REPO/actions/runners/registration-token --jq .token \
  | sudo github-runner-register myapp https://github.com/OWNER/REPO
```

The instance gets the labels `self-hosted`, `Linux`, `X64` and `gpu`.

To remove an instance, run `sudo -u ghrunner ./config.sh remove` in its
directory with a removal token (`.../actions/runners/remove-token`), drop it
from the module, and delete `/var/lib/ghrunner/<name>`.

## Updating

The runner's self-update is disabled (`--disableupdate`), because updates come
through the PKGBUILD. About 30 days after a newer release, GitHub stops sending
jobs to an older runner, and they wait in the queue instead. To update, set
`pkgver`, check the tarball's sha256 against the release notes' `SHA linux-x64`
line, refresh the LICENSE checksum (`makepkg -g`), and run `arcus apply`. The
package restarts instances, and each copies the new runner into its directory
on start (`sync-instance`).
