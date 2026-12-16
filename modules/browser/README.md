# browser

Zen browser with its extensions and the yt-dlp downloader helper.

- `system/etc/zen/policies/policies.json` is Zen's system policy file (it replaces the package's
  bundled `distribution/policies.json`, so it repeats `DisableAppUpdate`). Extensions listed under
  `ExtensionSettings` with `normal_installed` are installed from addons.mozilla.org on Zen's next
  start and can be disabled but not removed. Check `about:policies` after a change.
- The French language pack is pinned to a file for Firefox 160, Zen's current Gecko base. Language
  packs only load on an exact version match: when Zen moves to a new Gecko version
  (`/opt/zen-browser-bin/platform.ini`, `Milestone`), pick the matching file from
  `https://addons.mozilla.org/api/v5/addons/addon/langpack-fr@firefox.mozilla.org/versions/`.
- `pkg/yt-dlp-firefox-host` installs the native messaging host of the "yt-dlp downloader"
  extension in `/usr/lib/mozilla/native-messaging-hosts`, which all Gecko browsers read. It is
  pinned to an upstream commit; "show in folder" opens the folder with `xdg-open`.
- `layout.frame_rate` defaults to -1 (vsync). The profile itself (bookmarks, settings, sessions)
  is personal data and is not in this repository.
- `3rdparty` configures uBlock Origin (`uBlock0@raymondhill.net`) with `userFiltersTrusted` and
  `toOverwrite.filters` to stop niri's off-screen 1 Hz frame-callback throttling from inflating
  `droppedVideoFrames` and poisoning YouTube's `yt-player-performance-cap` to 360p, and to default
  YouTube playback quality to 1440p (`yt-player-quality`). Because `toOverwrite.filters` manages
  uBlock's "My filters" declaratively, add any future custom uBlock filters here rather than in the
  uBlock dashboard. Note that uBlock caches managed storage on startup, so changes to `3rdparty` on
  an existing profile take effect after two Zen restarts (or reloading uBlock once after restart).
