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
  `externals/` are mounted read-only from the package) or the `.env` it loads
  into every job.
- **No access to the owner's files, devices or processes.** `/home`, `/root`,
  `/run/user`, `/mnt`, `/srv`, `/media`, `/run/media` and `/opt` are hidden.
  The whole filesystem is read-only except the instance's state and cache
  directories, where builds may also run what they compile. `/tmp` and
  `/dev/shm` are private, `/dev` holds only the GPUs, and other users'
  processes are invisible. There are no capabilities and no setuid. A job may
  create user, network and mount namespaces (forge screenshots does), and is
  root only inside them.
- **Internet only.** The listener runs under Landlock and a seccomp filter
  (`landlock-exec`):
  - TCP connections are allowed to ports 53, 80 and 443 only, plus
    47100–47199, where a screenshot's own services listen. UDP may only go to
    port 53. The desktop's other loopback services cannot be reached.
  - A job may bind only ports 47100–47199 and ephemeral ports, so it cannot
    take over a port a desktop service listens on. forge gives each run its
    own network namespace, so its services never touch the host's loopback.
    Anything else on the host that listens in 47100–47199 would be reachable
    by a job, so keep that range free.
  - Internet sockets are limited to TCP, UDP and ICMP. MPTCP, SMC and the
    rest would slip past the port rules, and fail with
    `EPROTONOSUPPORT`. io_uring is unavailable.
  - Unix sockets on disk are reachable only under `/run/systemd/resolve` and
    `/run/systemd/userdb`, so D-Bus, the journal, the SSH agent and libvirt
    are not. .NET's diagnostic socket is turned off. Abstract unix sockets created outside the job
    cannot be reached either, so the desktop's Xwayland at
    `@/tmp/.X11-unix/X0` is off limits. Sockets a job creates itself work.
  - Processes outside the job cannot be signalled.
  - `IPAddressDeny` blocks the LAN, link-local and multicast addresses.
  - Netlink is limited to routing and device events.
  - A Landlock domain refuses every mount, even inside a job's own mount
    namespace. forge screenshots needs none when `/tmp` is private, as it is
    here.
- **Push and manual runs only.** A job-started hook (`job-guard.sh`) fails every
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
   helper deletes the credential afterwards, then restarts the instance once
   more so the files registration wrote become read-only. Root never touches
   the job-writable state directory.

The instance gets the labels `self-hosted`, `Linux`, `X64` and `gpu`.

If a job may have been compromised, treat the instance as tainted: its
registration lives in the state directory a job can write. Remove the
instance as below and register a new one.

To remove an instance:

1. Delete the runner under the repository's *Settings → Actions → Runners*.
2. Drop it from the module and run `arcus apply`.
3. Remove `/var/lib/private/github-runner/NAME` and
   `/var/cache/private/github-runner/NAME`, and the
   `/var/lib/github-runner/NAME` and `/var/cache/github-runner/NAME` symlinks
   systemd made to them.

## Updating

Self-update is disabled (`--disableupdate`): updates come through the
PKGBUILD. About 30 days after a newer release, GitHub stops sending jobs to an
older runner, and they wait in the queue.

To update:

1. Set `pkgver`.
2. Check the tarball's sha256 against the release notes' `SHA linux-x64` line.
3. Refresh the checksums with `makepkg -g`.
4. Run `arcus apply`.

The upgrade stops every running instance before the files change and starts
them again on the new version. A job running at that moment is cancelled;
the next merge, or a manual run, captures again.
