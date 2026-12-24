# UI gallery

A project with a GUI or TUI has a gallery by default: one command that renders
every page, panel and dialog, in each of its meaningful states, to image files
(text snapshots also work for a TUI).

- **Exhaustive:** it enumerates the same screen registry the app uses, so a
  screen without a gallery entry fails to compile or fails a test (coding
  skill, "Shared systems ship with their enforcement").
- **Offline and deterministic:** fixture data, a fixed clock, size and theme,
  and no network, account or running backend.
- **Never stale:** a stamp beside the images holds a content hash of everything
  that affects rendering: UI sources, theme, fonts, assets, fixtures and the
  gallery code. The test run or build compares it and re-renders when the hash
  differs or the gallery is missing. Render into a fresh directory, stamp
  included, and swap it in only when every page succeeded, so no image of an
  older or deleted screen survives. A failed render fails the run. The gallery
  is git-ignored build output.
- **Isolated:** render through a headless browser, TUI driver or compositor as
  the global instructions' "GUI testing" describes, never on the live desktop
  or its audio devices. The gallery command sets up that isolation itself,
  because tests trigger it unattended. A native desktop gallery renders on
  Linux, where the headless compositor runs; the macOS and Windows lanes check
  only that every screen has an entry.
- **In the project's `AGENTS.md`:** the gallery command, where its images go,
  and this rule: before finishing a UI change, open the newly rendered images
  of every page it added or modified and compare them with the existing native
  pages.
