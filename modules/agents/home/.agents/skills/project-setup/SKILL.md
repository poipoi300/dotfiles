---
name: project-setup
description: Use when creating, scaffolding or bootstrapping a project or repository, choosing its stack, language toolchain or package manager, laying out or adding crates, packages, workspace members, modules or services, adding a dependency, or restructuring an existing project's architecture, build tooling, dependency management or cross-platform support. Routes to language and concern references (Rust, Python, TypeScript, UI gallery) so agents load only what the project needs. Gates, CI and forge.project.toml are the forge skill; issues and plans are project-management; code style is coding.
---

# Project setup

A project starts from its data model, its module and service boundaries, and
one home for every fact. Pitch the stack and the architecture before
scaffolding and get a yes: these are the material architectural choices the
global instructions say to discuss.

- **Challenge a blocking foundation early:** Before building on a prototype or
  legacy layer, check whether its ownership (rendering, timing, state, or
  platform) blocks any stated user requirement. If it does, stop and pitch
  replacing the foundation before spending commits patching it.
- **One engine, one project:** When a request describes multiple variants or
  parallel projects that share the same runtime engine and differ only by maps,
  presets, or feature flags, pitch one unified project with runtime switches
  (all improvements active by default) rather than N wrapper repos, launchers,
  and release loops.

## Load the forge skill too

Every project uses forge for its gates, CI, working rules and GitHub search
metadata. Load the `forge` skill whenever you create a project or change any of
those in an existing one; this skill does not repeat its contents.

## Load the long-task-alignment skill too

It decides which tests, reviews and gates a project gets, and schedules the check
that keeps a long-running coordinator on what the user wants. Load it before
choosing how changes are verified and delivered, and schedule the check before
the first delegate starts.

## Route to language & concern references

Load only the reference file(s) the current project needs (one or more):

| Need | Reference |
| --- | --- |
| Rust workspace, fast builds/tests, `sccache`, `nextest`, live edit loop (`cargo recast`) | [references/rust.md](references/rust.md) |
| Python (`uv`, `pixi`, PyTorch) | [references/python.md](references/python.md) |
| TypeScript (`Bun`, Vue, React, Biome, shadcn, Convex) | [references/typescript.md](references/typescript.md) |
| GUI or TUI exhaustive offline gallery | [references/ui-gallery.md](references/ui-gallery.md) |

## Workspace optimality check

When setting up or auditing a project, run
`python3 -I -B ~/.agents/skills/project-setup/scripts/audit_projects.py --summary`
(drop `--summary` for per-project codes, or run `--help` for the check list).
Quote the script's `Warning: N/M projects are not set up optimally (...)` line
whenever it reports non-optimal projects.

## One source of truth

Every config, CI step, instruction, plan and doc has exactly one home. Every
other place references that home or is generated from it. Never copy.

| What | Its one home |
| --- | --- |
| Tool settings | The file the tool reads (`Cargo.toml`, `pyproject.toml`, `tsconfig.json`, `biome.json`). Members inherit from the root through `[workspace.*]` tables or `extends`, never by repeating values. |
| Machine-wide settings (compiler caches, global tool config) | The user's dotfiles, per the system-changes skill. Never in a repository. |
| Gates and CI | forge, per the forge skill. |
| GitHub description, topics and target searches | `forge.seo.toml`, per the forge skill. |
| Personal working rules | The global `~/.agents/AGENTS.md`. A project's `AGENTS.md` holds that project's contracts, commands and boundaries, in forge's structure (forge skill). |
| Work items and plans | GitHub issues and a Project board, per the project-management skill. |
| Setup and run instructions | `README.md`. Other docs link to it instead of repeating it. |
| Derived artifacts (JSON Schema from models, API types, lockfiles) | Generated from their source, committed when consumers need them, and checked by a test that regenerating changes nothing. |

When you find two copies of a fact, keep the one its owner reads, delete the
other, and point to the survivor.

## Cross-platform

Everything targets Linux, macOS and Windows. A platform is out of scope only
when the README states the reason.

- Build paths with `pathlib`, `std::path` or `node:path`. Resolve per-user
  directories through `platformdirs`, the `directories` crate, or the
  platform's API. Never hardcode separators, `/tmp`, `~` or drive letters.
- Pass commands as argv arrays, not shell strings.
- Write project scripts in the project's language, or in Python run with
  `uv run`. A shell script that a gate runs must work under macOS's Bash 3.2
  and Git Bash on Windows.
- Commit `.gitattributes` with `* text=auto eol=lf`. Mark binary fixtures
  `binary`.
- Prefer native dependencies that ship builds for all three platforms. The
  README lists any system packages each platform needs.
- CI tests on all three platforms (forge skill).

## Architecture

### Modular

- Split modules by responsibility. Each module's root names what it owns, its
  public contract and the dependencies it may use. A test enforces that
  allow-list. In Rust, run it over `cargo metadata`. In Python and
  TypeScript, check imports.
- Dependencies point inward. A pure core holds the domain model and has no
  IO. Adapters wrap IO: files, network, codecs, databases and devices. The
  entry point and UI wire adapters to the core. This is the functional core
  inside an imperative shell, with ports and adapters at the boundary.
- A contract is a type, a schema or an interface definition: a Rust trait,
  a Convex `schema.ts`, a WIT world or a JSON Schema. Commit the contract
  before parallel work starts against it (vcs skill).

### Service-oriented

- Put each long-running process and each external system behind a service
  interface. The service owns its state, speaks typed messages or a typed
  API, and can be started, stopped and tested alone.
- Draw a service boundary as a module boundary first. Split it into its own
  process only for isolation (untrusted input, crash containment), a
  different runtime, or independent scaling. Start as a modular monolith.
- Declare every runnable service in `forge.project.toml` (forge skill), so
  launching it, finding its port and checking its health need no knowledge
  outside the manifest.

### Data-oriented

- Begin with the data: what exists, how much of it, who reads and writes
  it, and how often. Lay out code around those transformations, not around
  noun hierarchies.
- Keep data as plain types (Rust structs, dataclasses, types derived from a
  schema). Keep behaviour in functions that transform collections of them.
  Avoid objects that bundle per-item state with methods.
- Process in batches. Use columnar layouts for bulk data: Polars or Arrow
  tables, and struct-of-arrays in hot Rust paths.
- Relate records by stable identifiers, not by pointers or positions. Every
  record and field stays identifiable wherever it travels: across processes,
  in files and in logs.
- Represent state by membership in a collection rather than by flags on a
  record, where the access pattern allows it.
- Measure before optimizing a layout. A hot path gets a benchmark in the
  repository.

## Stack

The global instructions' "Preferred stack" lists the defaults. Choose by job:

- **Backend and realtime state:** Convex functions and live queries, not REST
  with hand-written websockets and client caches.
- **Web runtime, package manager, scripts and tests:** Bun.
- **Hot path inside a Python project:** a Rust crate exposed through PyO3 and
  maturin, not micro-optimized Python.
- **UI design:** the impeccable skill.

## New project

**In T3 Code** (the `t3_*` tools are available), the project gets its own
thread instead of being set up in the current one:

1. Create the project folder, register it with `t3_project_create`, and
   start a thread in it with `t3_thread_launch` (`projectId` of the new
   project, a short `title`). Its `message` quotes the user's request
   verbatim, with any attachments or context they gave, and says:
   - Load the project-setup skill. The user asked for the plan to be
     councilled.
   - If the request leaves the goal, users, scope, data or constraints
     unclear enough that the plan would rest on guesses, ask those
     questions first and stop until they are answered.
   - Otherwise write the step 1 pitch as a plan, run a council on it
     (council skill; a plan with no code yet gets the panel council), revise
     it from the verdict, then present the plan with the verdict and what
     changed, and wait for a yes before step 2.
2. Reply here with the thread's `link` and stop. The new thread owns the
   rest.

Outside T3 Code, follow the steps below in the current session.

1. **Pitch:** the data model, the modules and services with their contracts,
   the stack, and what is out of scope. Wait for a yes.
2. **Repository:** README with setup and run sections, LICENSE, `.gitignore`
   and `.gitattributes`. `AGENTS.md` and `CLAUDE.md` come with adopting
   forge in step 4.
3. **Toolchain:** the manifest, toolchain pin and lockfile for each language,
   from the matching reference file above.
4. **Gates and dashboard:** adopt forge (forge skill). With a GUI or TUI, add
   the gallery ([references/ui-gallery.md](references/ui-gallery.md)) with the
   first screen and run its check in the test gate.
5. **Search metadata:** for a public repository, write `forge.seo.toml` and
   apply it (forge skill).
6. **Plan:** file the approved breakdown as issues on a Project board
   (project-management skill).
7. **Commit:** commit the skeleton before building on it (vcs skill).

### Worked example: *"Build me a habit tracker with realtime sync."*

1. **Pitch:** Convex (schema, functions, live queries), Vue with TypeScript,
   and Bun. Data: habits and check-ins related by id. Streaks are derived in
   a query, never stored. Present this with the tradeoffs and get a yes.
2. **Scaffold:** `bun create vue@latest`, `bun add convex convex-vue`, and
   `bunx convex dev`, which creates `convex/` and links a deployment. Adopt
   forge, then file the breakdown as issues on the board.
3. **Contract first:** the lead writes and commits `convex/schema.ts`. Only
   then does work run in parallel against it, each task with a narrow
   contract. One task writes the Convex functions and their tests. One
   writes the habit-list and streak components, derived from live queries.
   One writes seed data and fixtures. Use runtime-native delegation and
   isolation. The lead owns integration and reviews every diff against the
   coding skill.
4. **Integrate and verify:** wire the components to live queries, run the
   gates, and check realtime sync with two sessions.
