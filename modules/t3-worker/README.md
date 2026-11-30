# t3-worker

Headless T3 Code compute worker module for Ubuntu/Debian VMs hosted on TrueNAS SCALE blades.

## What `arcus` manages

- `environment.d/20-t3-worker.conf`: exposes `~/.agents/bin`, `~/.local/bin`, `~/.local/node/bin`, `~/.local/go/bin`, `~/.cargo/bin`, and `~/.bun/bin` to systemd user services (including `t3code.service`).
- `.cargo/config.toml` + `.config/sccache/config`: `sccache` + `mold` linker + unpacked split-debuginfo matching the workstation.
- `.config/uv/{uv.toml,.python-version}` + `.config/rtk/config.toml`: managed Python preference (3.15 default) and RTK settings.
- `agents-sync.service` + `agents-sync.timer`: periodic user-space pull of `~/.config/arcus` and `python3 -I -B ~/.agents/launch.py sync` without `sudo`.
- `~/.local/bin/t3-worker-bootstrap`: idempotent, checksum-verified installer for T3 Code CLI (`T3CODE_CHANNEL=nightly`), all coding agent CLIs (`claude`, `codex`, `opencode`, `agy`, `grok`, `rtk`, `impeccable`), and dev toolchains (`uv` + Python 3.12/3.13/3.15 + `pyright`, Node.js + `pnpm`, `bun`, Go, `rustup` + `cargo-nextest`/`cargo-llvm-cov`/`cargo-deny`, `gitleaks`, `actionlint`). Self-updating vendor installers (`t3`, `claude`) are deliberate exceptions matching the desktop `apps`/`dev` modules.

## Bringing up a new blade VM

```sh
arcus on -y server-worker
t3-worker-bootstrap
t3 up --lan --connect
t3 service protect
t3 pair
```
