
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
