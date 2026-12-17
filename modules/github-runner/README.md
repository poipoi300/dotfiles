# GitHub runner

Runs GitHub Actions jobs on this machine, for workflows that need its GPU or a
headless compositor, such as regenerating README screenshots after a merge.

The runner connects out to GitHub over HTTPS and long-polls for jobs. It opens
no port. While the machine is off, jobs wait in GitHub's queue for up to a day.

## What a job can reach

Jobs run code from a repository's default branch, so they are kept away from
the owner's account.

- **A user per repository.** Each instance (`github-runner@NAME`) runs as its
  own dynamic user (`DynamicUser`). One repository's jobs cannot read another's
  checkout or registration, and cannot change the runner (`bin/` and
  `externals/` are mounted read-only from the package).
- **No access to the owner's files, devices or processes.** `/home`, `/root`
  and `/run/user` are hidden. The whole filesystem is read-only except the
  instance's state and cache directories. `/tmp` and `/dev/shm` are private,
  `/dev` holds only the GPUs, and other users' processes are invisible.
  There are no capabilities and no setuid.
- **Internet only.** The listener runs under Landlock (`landlock-exec`):
  - TCP connections are allowed to ports 22, 53, 80 and 443 only, plus
    47100–47199, where a screenshot's own services listen. The desktop's
    loopback services cannot be reached.
  - Abstract unix sockets created outside the job cannot be reached, so the
    desktop's Xwayland at `@/tmp/.X11-unix/X0` is off limits.
  - Processes outside the job cannot be signalled.
  - `IPAddressDeny` blocks the LAN, link-local and multicast addresses.
- **Push and manual runs only.** A job-started hook (`job-guard`) fails every
  job that was not started by a push to the default branch or by
  `workflow_dispatch`. That covers a fork PR whose workflow file targets this
  runner. On a public repository, also set *Settings → Actions → General →
  Approval for running fork pull request workflows* to **Require approval for
  all external contributors**. That costs nothing when no workflow runs on
  PRs.
- **The owner's work comes first.** Jobs get lower CPU and IO weight, at most
  60% of memory before throttling, and the OOM killer picks them first.

## Adding a repository

1. List the instance in a private module, for example
   `units.system = ["github-runner@myapp.service"]`, then run `arcus apply`.
   It stays idle until registered.
2. Register it. The one-hour token is read from standard input:

   ```sh
   gh api -X POST repos/OWNER/REPO/actions/runners/registration-token --jq .token \
     | sudo github-runner-register myapp https://github.com/OWNER/REPO
   ```

   The helper hands the token to the instance as a systemd credential and
   restarts it. Registration runs inside the instance's sandbox, and the
   helper deletes the credential afterwards. Root never touches the job-writable
   state directory.

The instance gets the labels `self-hosted`, `Linux`, `X64` and `gpu`.

To remove an instance:

1. Delete the runner under the repository's *Settings → Actions → Runners*.
2. Drop it from the module and run `arcus apply`.
3. Remove `/var/lib/private/github-runner/NAME` and
   `/var/cache/private/github-runner/NAME`.

## Updating

Self-update is disabled (`--disableupdate`): updates come through the
PKGBUILD. About 30 days after a newer release, GitHub stops sending jobs to an
older runner, and they wait in the queue.

To update:

1. Set `pkgver`.
2. Check the tarball's sha256 against the release notes' `SHA linux-x64` line.
3. Refresh the checksums with `makepkg -g`.
4. Run `arcus apply`.

Idle instances restart on the new version. An instance that is running a job
keeps the old version until its next restart.
