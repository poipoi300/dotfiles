# DMS bar plugins

Arcus installs Playback and the audio module’s Audio EQ widget. DMS keeps
plugin activation separate from the bar layout. On first setup, run the
following once in the running DMS session after deploying the modules.

```sh
dms ipc call plugin-scan scan
dms ipc call plugins list
```

Once both plugins appear in the list, enable them with DMS. This preserves
the settings of other plugins.

```sh
dms ipc call plugins enable playback
dms ipc call plugins enable audioEq
```

The horizontal bar uses widget IDs `playback` and `audioEq`. Playback hides
when no media player is available. Its ring shows track progress and
animates while playing unless reduced motion is on.
