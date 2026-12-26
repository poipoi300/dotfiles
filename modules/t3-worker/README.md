# t3-worker

Headless T3 Code compute worker module for Ubuntu/Debian VMs hosted on TrueNAS SCALE blades.

## What `arcus` manages

- `environment.d/995-t3-worker.conf` + `t3code.service.d/20-t3-worker-path.conf`: exposes `~/.agents/bin`, `~/.local/bin`, `~/.local/node/bin`, `~/.local/go/bin`, `~/.cargo/bin`, and `~/.bun/bin` to systemd user services (sorted after Ubuntu's `99-environment.conf` and `990-snapd.conf`).
- `t3code.service.d/10-homelab-secrets.conf`: loads static profile secrets from `~/.config/homelab-secrets/secrets.env` (`EnvironmentFile=-...`) into `t3code.service` when present.
- The [rust-cache module](../rust-cache/) shares the desktop Cargo configuration, mold linker, 40 GiB sccache service and 15-minute build cache cleanup timer. Install it when builds are idle so a Cargo-started server can exit before the service takes over.
- `.config/uv/{uv.toml,.python-version}` + `.config/rtk/config.toml`: managed Python preference (3.15 default) and RTK settings.
- `agents-sync.service` + `agents-sync.timer` (`~/.local/bin/t3-agents-sync`): periodic user-space pull of `~/.config/arcus`, plan-hash-pinned user-only `arcus apply` (skipping any `root: true` steps without `sudo`), and `python3 -I -B ~/.agents/launch.py sync`. It repairs an interrupted arcus restack first, and runs from a copy in `~/.local/state/t3-agents-sync/` because such a restack can remove the deployed script.
- `provider-auth-keepwarm.service` + `provider-auth-keepwarm.timer`: twice-weekly zero-token OAuth keep-warm (`~/.local/bin/t3-provider-keepwarm`) so per-host CLI OAuth logins (`claude`, `codex`, `grok`, `agy`) stay inside their rolling refresh windows.
- `fleet-secrets-sync` (via `server-base`): syncs profile-declared static secrets from a self-hosted Vaultwarden DNS endpoint (`~/.config/homelab-secrets/manifest.json`) using either live Bitwarden CLI (`bw` API key) or a one-shot Web UI JSON export (`--from-export <file.json> --shred`).
- `~/.local/bin/t3-worker-bootstrap`: idempotent, checksum-verified installer for T3 Code CLI (`T3CODE_CHANNEL=nightly`), Bitwarden CLI (`bw`), all coding agent CLIs (`claude`, `codex`, `opencode`, `agy`, `grok`, `rtk`, `impeccable`), and dev toolchains (`uv` + Python 3.12/3.13/3.15 + `pyright`, Node.js + `pnpm`, `bun`, Go, `rustup` + `cargo-nextest`/`cargo-llvm-cov`/`cargo-deny`, `gitleaks`, `actionlint`). Self-updating vendor installers (`t3`, `claude`) are deliberate exceptions matching the desktop `apps`/`dev` modules.

## Bringing up a new blade VM

```sh
arcus on -y server-worker
t3-worker-bootstrap
fleet-secrets-sync --init   # or: fleet-secrets-sync --from-export export.json --shred
t3 up --lan --connect
t3 service protect
t3 pair
```

The bootstrap installs Codex and its matching code mode host side by side in `~/.local/bin`. Rerun it to add a missing host to the matching bootstrap-installed CLI. Existing host files and Codex installations managed elsewhere are preserved.

When rotating static environment secrets on an already-running worker, pass `--restart-t3` (or run `t3 service restart` when idle) so `t3code.service` reloads `~/.config/homelab-secrets/secrets.env`.
