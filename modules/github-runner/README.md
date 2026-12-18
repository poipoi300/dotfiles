# GitHub runner

Runs GitHub Actions jobs on this machine, for workflows that need its GPU or a
headless compositor, such as regenerating README screenshots after a merge.

The runner connects out to GitHub over HTTPS and long-polls for jobs. It opens
no port. While the machine is off, jobs wait in GitHub's queue for up to a day.

## What a job can reach

Jobs run code from a repository's default branch, so they are kept away from
the owner's account.

- **A user per repository.** Each instance (`github-runner@NAME`) runs as its
  own dynamic user, `github-runner-NAME`, so running instances share nothing
  the kernel keeps per user, such as the user keyring. One repository's
  jobs cannot see another's processes, or read its checkout or registration.
  They cannot change the runner (`bin/` and `externals/` are mounted read-only
  from the package) or the `.env` it loads into every job.
- **No access to the owner's files, devices or processes.** `/home`, `/root`,
  `/run/user`, `/mnt`, `/srv`, `/media`, `/run/media` and `/opt` are hidden.
  The whole filesystem is read-only except the instance's state and cache
  directories, where builds may also run what they compile. `/tmp` and
  `/dev/shm` are private, `/dev` holds only the GPUs, and other users'
  processes are invisible. There are no capabilities and no setuid. A job may
  create user, network and mount namespaces (forge screenshots does), and is
  root only inside them.
- **A network of its own.** Each instance runs in its own network namespace,
  `github-runner-NAME`, made by `github-runner-netns@NAME`:
  - Its loopback holds only what that instance's jobs start. The desktop's
    loopback services, its abstract unix sockets (Xwayland's
    `@/tmp/.X11-unix/X0`) and the host's interfaces do not exist in it.
  - `github-runner-pasta@NAME` connects it to the internet with
    [pasta](https://passt.top), which opens ordinary sockets on the host for
    each connection. It forwards no port in either direction, and no address
    in the namespace leads to the host's loopback. It carries IPv4 only:
    through IPv6 a job could reach the host's own global addresses, and
    GitHub has no IPv6.
  - DNS: glibc asks resolved over its unix socket. Other resolvers (Go,
    c-ares, `dig`) read `/etc/resolv.conf`, which names `169.254.1.1`; pasta
    forwards that address to resolved's stub on the host.
  - `IPAddressDeny` blocks the LAN, link-local and multicast addresses, both
    for the jobs and for pasta, which sends their traffic on. If one of the
    host's own interfaces has a public address, jobs can reach it.
  - If pasta stops, it restarts without stopping the runner, which keeps its
    namespace and reconnects.
- **Internet only.** The listener runs under Landlock and a seccomp filter
  (`landlock-exec`):
  - TCP connections are allowed to ports 53, 80 and 443 only, plus
    47100–47199, where a screenshot's own services listen on the instance's
    loopback. UDP may only go to port 53.
  - A job may bind only ports 47100–47199, where forge's services listen,
    and ephemeral ports.
  - Internet sockets are limited to TCP, UDP and ICMP. MPTCP, SMC and the
    rest would slip past the port rules, and fail with
    `EPROTONOSUPPORT`. io_uring is unavailable.
  - Unix sockets on disk are reachable only under `/run/systemd/resolve` and
    `/run/systemd/userdb`, so D-Bus, the journal, the SSH agent and libvirt
    are not. .NET's diagnostic socket is turned off. Abstract unix sockets
    created outside the job cannot be reached either. Sockets a job creates
    itself work.
  - Processes outside the job cannot be signalled.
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
   It stays idle until registered. Its pasta and network namespace units
   start and stop with it.
   The name (`myapp` here) is 1 to 17 characters of `a-z`, `0-9` and `-`,
   starting with a letter or digit: the instance runs as the user
   `github-runner-myapp`, and systemd refuses user names over 31 characters.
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
2. Drop it from the module and run `arcus apply`. Stopping the instance
   stops its pasta and deletes its network namespace.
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
the next merge, or a manual run, captures again. To check an instance after
an upgrade, `ip netns list` shows `github-runner-NAME` and
`systemctl status github-runner-pasta@NAME` shows pasta running.

## Tests

- `test/net-unit-flags.sh` checks the network units and the PKGBUILD without
  root.
- `test/instance-user.sh` checks, without root, that each instance gets a user
  of its own and that `github-runner-register` keeps NAME short enough for one.
- `test/nspawn-test` boots a throwaway Arch container as root and runs an
  instance with a fake listener that probes what a job can reach, and a
  second instance to compare their users. See the script's header for how to
  run it.
