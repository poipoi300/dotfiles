
## Build order

`kcc` depends on the own build `python-mozjpeg-lossless-optimization`. arcus builds all own
builds before installing any, so on a fresh machine apply once with only the library in `local`,
then add `kcc` and apply again.

## T3 Code

`[appimages.t3code]` installs the vendor AppImage (official `pingdotgg/t3code` GitHub release,
pinned sha256 from the release's published digest) at `~/Applications/T3-Code.AppImage`. It is
`self_update`: after the first install the app's own updater replaces the file in place and arcus
leaves its content alone, so the pin only matters on a fresh machine. Bump it to the latest
release now and then. `~/.local/bin/t3code` launches it, and `t3code.desktop` puts it in
fuzzel. The app writes its own hidden `com.t3tools.T3Code.desktop` on every launch as the
`t3code://` handler; that file is app state, not part of this module.

## OBS Studio

`obs-seed/` is a starting config for `~/.config/obs-studio`, **not deployed by arcus**. OBS
rewrites `user.ini`, `global.ini`, the profile and the scene collection every time it exits, so
linked copies always show as foreign modifications, and a later `arcus apply` then stops at this
module and leaves every module after it undeployed. On a fresh machine, with OBS closed:

```sh
mkdir -p ~/.config/obs-studio && cp -rn ~/dotfiles/modules/apps/obs-seed/. ~/.config/obs-studio/
```

It holds the "Desktop" profile (2560x1440 at 60 fps, one 16:9 half of the 5120x1440 monitor;
NVENC H.264 CBR 12 Mbps for streaming, NVENC HEVC CQP 20 to mkv for recording) and the
"Linux Desktop" scene collection: one PipeWire portal monitor source shared by "Left half",
"Right half" and "Full monitor", a portal window source for "Window", and Desktop Audio and
Mic/Aux on the PipeWire defaults. The portal asks for the monitor and the window once, then OBS
keeps restore tokens. Set the recording path in Settings > Output (OBS defaults to ~/Videos).

## Krita

`krita-seed/kritarc` is a starting `~/.config/kritarc`, **not deployed by arcus**. Krita writes
its window layout, docker state, recent files, colors, preset and filter history into that file
whenever it saves settings; through a link they landed in this checkout. The seed holds only
chosen settings: the AI Diffusion and Shortcut Composer plugins enabled, their pie menus, line
smoothing, text tool, grid, brush HUD, tool options and the dark theme. Shortcuts, input
profiles and workspaces stay linked from `home/`.

The commands below reach the checkout through `~/.config/arcus`, the link arcus reads it from.
On a fresh machine, with Krita closed (it never replaces an existing kritarc):

```sh
~/.config/arcus/modules/apps/krita-seed/install-kritarc
```

A machine where arcus still links `~/.config/kritarc` keeps its settings this way, with Krita
closed and before pulling this change. Each step runs only if the one before it worked, and the
whole block is safe to run again after a failure: the first complete copy is never replaced, and
Git changes are only discarded while the tracked copy still has them.

```sh
keep=~/.local/state/kritarc.keep tracked=modules/apps/home/.config/kritarc
mkdir -p ~/.local/state \
  && { [ -e "$keep" ] || { cp -L ~/.config/kritarc "$keep.part" && mv -- "$keep.part" "$keep"; }; } \
  && { git -C ~/.config/arcus diff --quiet -- "$tracked" \
       || git -C ~/.config/arcus checkout -- "$tracked"; } \
  && git -C ~/.config/arcus pull --ff-only && arcus apply \
  && ~/.config/arcus/modules/apps/krita-seed/install-kritarc "$keep"
```

`git checkout` drops Krita's writes to the tracked copy so the pull can remove it, and
`arcus apply` removes the link. `install-kritarc` refuses while the link is still there, so the
saved copy can't become a foreign file that blocks `arcus apply`. If it reports `kept`, arcus
restored a kritarc that predates the module (`~/.config/.arcus/kritarc/orig`); to use the saved
settings instead, `rm ~/.config/kritarc` and run `install-kritarc` with the saved file again.
Delete `kritarc.keep` once Krita opens with your settings.

To change the seed, change the option in Krita, compare `~/.config/kritarc` with the seed and
copy over only the keys for that option; if it is a deliberate choice, add it to `CURATED` in
the test. Never copy a live kritarc over the seed.

Test: `python3 -I -B -m unittest discover -s modules/apps/test`
