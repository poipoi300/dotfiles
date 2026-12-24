# Rust project setup

Workspace layout, fast builds and tests, cross-project cache reuse, and live
editing for Rust repositories.

## Workspace layout

- Use a virtual workspace. The root `Cargo.toml` has `[workspace]` with
  `members = ["crates/*"]` and `resolver = "3"`, and no `[package]`. Shared
  `edition`, `rust-version`, `license` and `repository` go in
  `[workspace.package]`. Every dependency version goes in
  `[workspace.dependencies]`, and members write `dep.workspace = true`.
- Lint policy lives in `[workspace.lints.rust]` and
  `[workspace.lints.clippy]`, with `[lints] workspace = true` in every member.
  It never lives in crate attributes or CI flags. Enable a lint group at
  `priority = -1` so individual lints can override it.
- `rust-toolchain.toml` pins `channel`, `profile = "minimal"`, `components`
  and `targets`. Keep `channel` aligned with the current stable minor across
  active repos so `sccache` shares compiled third-party crates across projects
  instead of fragmenting the cache. `rust-version` states the MSRV.
- Commit `Cargo.lock` and pass `--locked` to every cargo command in docs,
  hooks and CI.
- Release binaries build on each platform's native runner. Release automation
  belongs to forge, like the rest of CI. If forge has no release workflow,
  raise that in forge. Never let a packaging tool generate a workflow into the
  project.

## Fast builds, tests, and cache reuse

- **Dev/test profiles (`Cargo.toml`, portable across Linux/macOS/Windows):**
  set `[profile.dev] debug = "line-tables-only"` and
  `[profile.dev.package."*"] debug = false` in the workspace root `Cargo.toml`.
  That keeps panic backtraces readable while eliminating giant DWARF/PDB blobs,
  shrinking `sccache` entries and cutting codegen and link time. When
  third-party crates need optimization in dev/test (physics, rendering, image
  codecs, crypto), standardize on `[profile.dev.package."*"] opt-level = 2`
  rather than ad-hoc `opt-level = 3` vs `2` vs `1` per repo: uniform
  `opt-level = 2` compiles faster than `3` and lets shared heavy crates
  (`wgpu`, `glam`, `image`, `serde`, `tokio`, `clap`) hit `sccache` across
  repositories. Override a single hot solver crate only when measured. Never
  put OS- or toolchain-specific flags (`split-debuginfo = "unpacked"`,
  `-fuse-ld=...`, `RUSTC_BOOTSTRAP`, `-Z`) in a repository's `Cargo.toml` or
  `.cargo/config.toml`: `unpacked` breaks Windows MSVC, and global linker flags
  break `wasm32` and cross-targets.
- **Consolidate integration test binaries:** every top-level `tests/*.rs` file
  compiles and links as its own executable (often 50–250 MiB each in Bevy,
  wgpu, or Tokio workspaces, and `sccache` cannot cache `bin`/test links).
  Put integration tests under a single binary per crate
  (`tests/integration/main.rs` with sibling submodules) instead of N separate
  `tests/*.rs` files so linking happens once and build space stays small.
- **Test tooling and `.config/nextest.toml`:** use `cargo-nextest` for tests.
  Nextest skips doctests, so also run `cargo test --doc` when crates have them.
  `cargo-llvm-cov` collects coverage through nextest
  (`cargo llvm-cov nextest --lcov`). `cargo-deny` checks advisories, licenses,
  bans and sources from `deny.toml`. The forge skill wires these up as gates.
  - When a workspace has slow, soak, or GPU-heavy tests, commit
    `.config/nextest.toml` with `default-filter` excluding slow suites from the
    inner loop (for example `not test(/^slow_/)`), explicit `slow-timeout` and
    `leak-timeout`, and `test-groups` / `threads-required` for heavy tests so
    concurrent agents do not saturate CPU or RAM.
  - On a failing run, use `cargo nextest run -R latest` to re-run only the
    failing tests (backed by bounded per-user recording in
    `~/.config/nextest/config.toml`).
- **Keep one Cargo target scope during edit loops:** alternating between
  `--workspace` and `-p <subset>` changes Cargo's unified feature set across
  shared dependencies (including dev-dependencies), invalidating compiled
  rlibs and forcing heavy upstream crates to recompile. Pick one `-p` scope
  for fast inner-loop tests and run `--workspace` once before committing.
- **Machine-wide caches are automatic and bounded — avoid manual overrides or routine cleans:**
  the user's dotfiles `dev` module owns global compiler caching (`sccache`),
  fast linking, Cargo's centralized per-workspace `build-dir`, bounded
  `nextest` run recording, and automatic LRU garbage collection
  (`rust-cache-gc`). Change machine-wide build settings there through the
  `system-changes` skill rather than inside individual repositories.
  - **Do not set `CARGO_TARGET_DIR` or `CARGO_BUILD_BUILD_DIR` in env vars,
    scripts, or shell commands:** `sccache` hashes `CARGO_*` environment
    variables, so distinct per-checkout or ad-hoc values break cross-worktree
    `sccache` reuse, churn the shared cache, and bypass centralized build-dir
    management. Machine-wide `build.build-dir` already isolates every checkout
    and worktree automatically without env overrides.
  - **Never set `rustc-wrapper`, `RUSTC_WRAPPER`, or
    `CARGO_BUILD_RUSTC_WRAPPER` in a repository's `.cargo/config.toml`,
    scripts, or docs** (Cargo merges repo config into every contributor's
    build, failing without `sccache`), and do not override `SCCACHE_DIR`
    per-repo without `SCCACHE_CACHE_SIZE`.
  - **Avoid routine `cargo clean` or per-project target trim scripts** to free
    disk space (`rust-cache-gc` and T3 Code's `storageCleanup` keep build
    caches and merged/settled worktrees bounded automatically); reserve
    `cargo clean` for recovering from a genuinely corrupted build artifact.
- **Combining `sccache`, `incremental`, and `-Z threads`:** `sccache` always
  caches third-party dependencies (Cargo disables incremental for them) and
  `cc-rs`/`cmake-rs` native builds, but skips any crate compiled with
  `-C incremental=...` and any binary/test link. Keep `incremental` on for
  single-checkout edit loops so Cargo reuses unchanged codegen units.
  `RUSTC_BOOTSTRAP=1` with `-Z threads=N` caches cleanly in `sccache`, but
  both hash into the cache key (keep flags uniform so builds share cache, keep
  `N` modest such as `4` when multiple `cargo` processes run concurrently, and
  treat `RUSTC_BOOTSTRAP=1` as opt-in for heavy single-crate bottlenecks rather
  than unconditional global config because it unlocks unstable
  `#![feature(...)]` probes for `autocfg`).
- **Live app development** follows [the Rust edit loop](#rust-edit-loop). When
  setting up a native binary, include its launch command in the project's run
  instructions and exercise an edit before handing it over.

## Rust edit loop

Use the project's live runner when it has one. For trusted native Cargo
binaries, run Recast commands inside the Git checkout or worktree. Check
`cargo recast status --json` before an edit. Read the JSON even on nonzero
exit. A rejection means the last good revision is still running. A missing
launcher, exit 127 or `unavailable` means there is no usable session here.
Use scoped Cargo checks for those cases, libraries and unsupported targets.

- **Setup.** Give recurring updates named functions or inherent methods.
  Keep durable state in the host. Use stable keys for changeable fields and
  menus. Define the default, fallback or migration when a key disappears
  or changes type. The owner runs `cargo recast init` once and commits the
  instructions it appends to the project's `AGENTS.md` before sharing.
- **Live edits.** Change ordinary function and method bodies. On a non-generic
  struct or enum in the same module, edit concrete trait implementations or
  add inherent methods with fresh names. Add free helpers that take state
  as a parameter. Prefer full paths or function-local `use`. Keep existing
  types, signatures, generic definitions and module boundaries stable.
  Document field keys and defaults on accessors.
- **Session owner.** Reuse the current session. When starting a live test,
  run `cargo recast --locked -p PACKAGE --bin NAME`, naming the package that
  owns the binary. To follow completed merges, add `--follow main` in a
  clean checkout of that branch. Substitute the actual default branch for
  `main`. Keep the session alive while the user tests.
  Follow GUI and audio isolation rules.
- **Workers.** Before handoff, run `cargo recast check --json` in your worktree.
  It checks the diff against the accepted version without starting a Cargo
  build or activating code. When safe and meaningful, exercise the behavior
  with `cargo recast preview --timeout-ms 5000 -- ARGS`. Add `--from-live`
  before `--` if the app exports a checkpoint via `recast_state::Session::offer`.
  Previews share external services and files. Use disposable saves, isolated
  outputs and stubs for external actions. Propagate errors when directing
  saves through `recast_state::Session::current().preview_dir()?`. Check the
  first field reset warning for an unintended fallback. Keep the project's gates.
- **On failure.** Read the attempted and running revisions, error and hint.
  Fix the source and recheck. For a rebuild boundary, keep the live app
  running and report which change needs migration or an explicit relaunch.
  Let the session owner decide when to restart.
- **After each merge.** Verify the accepted commit and relevant behavior in
  the same process. Record the action, observed state and any issue with
  its fixing revision. Keep the latest result or a bounded log. Clean up
  only sessions and temporary data you created.
