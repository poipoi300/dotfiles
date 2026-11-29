# t3-worker

Headless T3 Code compute worker module for Ubuntu/Debian VMs hosted on TrueNAS SCALE blades.

## What `arcus` manages

- `environment.d/20-t3-worker.conf`: exposes `~/.agents/bin`, `~/.local/bin`, `~/.bun/bin`, and `~/.cargo/bin` to systemd user services (including `t3`).
- `agents-sync.service` + `agents-sync.timer`: periodic user-space pull of `~/.config/arcus` and `python3 -I -B ~/.agents/launch.py sync` without `sudo`.
- `~/.local/bin/t3-worker-bootstrap`: idempotent helper that installs the official T3 Code CLI (`pingdotgg/t3code` SHA-256 verified release archive, defaulting to `T3CODE_CHANNEL=nightly`) — a deliberate self-updating vendor binary exception, matching the desktop `apps` module.

## Bringing up a new blade VM

```sh
arcus on -y server-worker
t3-worker-bootstrap
t3 up --lan --connect
t3 service protect
t3 pair
```
