# Python project setup

- **Choose uv by default.** Choose pixi when any dependency must come from
  conda: the CUDA toolkit, GDAL or PROJ, compilers, or native libraries
  without wheels for all three platforms. Use one manager per project, never
  two lockfiles for the same environment. pixi resolves PyPI dependencies
  through uv itself.
- **uv:** start with `uv init --package`, or `--lib` for a library. That
  gives a `src/` layout. Development tools go in `[dependency-groups] dev`.
  Commit `uv.lock` and `.python-version`. Use `uv sync --locked` in hooks and
  CI, and `uv run` for every command. When several packages share one lock,
  list them in `[tool.uv.workspace] members`. When a dependency ships only
  wheels, list the three platforms in `[tool.uv] required-environments`.
- **PyTorch on uv:** follow uv's PyTorch guide. Declare explicit
  `[[tool.uv.index]]` entries per variant, and select them per platform with
  markers in `[tool.uv.sources]`, or with conflicting extras declared in
  `[tool.uv] conflicts`.
- **pixi:** for a Python project, keep the manifest in `pyproject.toml`,
  where every pixi table is prefixed `tool.pixi.`. Otherwise use
  `pixi.toml`, where the same tables are unprefixed.
  - Set `channels = ["conda-forge"]` and
    `platforms = ["linux-64", "osx-arm64", "win-64"]` in the workspace table
    (`[tool.pixi.workspace]` or `[workspace]`). Add
    `osx-64` or `linux-aarch64` only when they are targets.
  - PyPI dependencies stay in `[project] dependencies`.
  - CPU and CUDA builds are separate features, combined in `[environments]`.
    Declare the CUDA requirement on the platform entry.
  - Commit `pixi.lock`. Run commands through `pixi run` and named
    `[tasks]`.
  - When pixi is missing from the machine, install it through the
    system-changes skill.
- Gates (ruff, mypy, pytest under coverage) are forge's. Configure them in
  `pyproject.toml`.
