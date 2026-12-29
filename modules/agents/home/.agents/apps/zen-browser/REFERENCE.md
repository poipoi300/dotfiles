# Zen browser: background

What agents need to act is in [APP.md](APP.md).

- **Isolation:** Zen runs with `--headless`, a private `HOME` and `XDG_RUNTIME_DIR`, and no display, D-Bus, crash reports, core dumps or sound (ALSA's default device is a null sink and PulseAudio points nowhere). Its profile is a fresh 0700 directory under `$TMPDIR/zen-agent-<uid>/`.
- **Cleanup:** `stop` (which waits until the profile is deleted), 30 idle minutes, 4 hours in all, a signal or a crash of the supervisor all kill Zen and delete the profile. If the supervisor is killed with SIGKILL, Zen dies with it and the next `start` deletes the leftover profile.
- **Extensions:** Zen's system policy (`browser` module) installs the user's extensions from addons.mozilla.org into every new profile, about 150 MB, over the first seconds. They start signed out.
- **Size caps:** `--cap-mb` (default 512) caps the run directory and 1 GiB caps the browser state; both are checked five times a second. No single file Zen writes can pass the cap or 64 MiB, whichever is larger. Past a cap the session stops (`size_cap`).
- **Cookies:**
  - A running Zen keeps its cookie database locked, so `start` copies it with its journal into the new profile, checks it, keeps the named domains' rows, and deletes the copy. A supervisor killed with SIGKILL during that copy leaves it for the next `start` to delete.
  - Copying all cookies isn't offered (`poipoi300/dotfiles#54`).
- `fill` sets the values from a sandbox the page's scripts can't reach, checks the form again after the page's input handlers ran, and only then submits.
- **Not a boundary:** while a session runs, any process of the user can drive it or read its profile. Other users can't drive the control socket (it checks the peer), and once started the supervisor holds Zen's only WebDriver BiDi session, until Zen is dead. In the moment between Zen opening its loopback port and the supervisor taking that session, another local user could connect first (`poipoi300/dotfiles#54`).
