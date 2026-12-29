# dev

Python environments are per project: uv, or pixi when conda packages are needed (the
`project-setup` skill owns that choice).
`~/.config/uv/.python-version` pins 3.15 as the default; install it once per machine with
`uv python install 3.15`. No other system Python packages beyond what other packages pull in.

Rust comes from rustup (`rustup default stable`). The shared [rust-cache module](../rust-cache/) wires up
`sccache` (for Rust, `cc-rs`, and CMake native builds), `mold`, and Cargo's centralized
per-workspace `build-dir` (`{cargo-cache-home}/build/{workspace-path-hash}`). `sccache.service`
runs the cache server in a clean cgroup (`40 GiB` disk cap in its `home/.config/sccache/config`),
`rust-cache-gc.timer` prunes superseded build hashes/incremental sessions and enforces a
global LRU cap (`35/25 GiB`, `120/90 GiB` with 200 GiB free, tightening under low disk space) while also recovering wedged
`sccache` jobserver slots, and `home/.config/nextest/config.toml` enables bounded run
recording (`256 MiB`) for fast `-R latest` failure reruns.

The `cargo recast` launcher runs a local release of
[Cargo Recast](https://github.com/poipoi300/cargo-recast) for live edits.
Check out a trusted revision at `~/src/cargo-recast` and run
`cargo build --release --locked --bin cargo-recast` in that checkout.
The launcher forwards arguments and never starts a build itself.

Claude Code is the vendor's native install, not a package: `~/.local/bin/claude` links into
`~/.local/share/claude/versions/`. It gets releases before the AUR package does, and it updates
itself (`claude update`; background updates are off via `autoUpdates: false`). This
self-updating installer is a deliberate exception to the no-self-updaters rule.
