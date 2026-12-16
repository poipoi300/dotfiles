# Audio

PipeWire / WirePlumber with EasyEffects 8.3.2. The SMSL DAC is one stereo sink;
headphones versus the speaker amplifier is selected physically with the IR remote.
Headphones and Speakers are separate presets. The Revelator microphone always
uses Mic, independently of output selection.

## Installation and controls

Apply this module through the normal arcus workflow. It declares packages and
enables `easyeffects.service` for `graphical-session.target`. The package did not
ship a user unit when inspected. The unit starts EasyEffects hidden with
`--gapplication-service`, runs `audio-eq-prepare` first, then `audio-eq restore`.
Do not also enable EasyEffects desktop autostart.

Add this to the main niri configuration yourself:

```kdl
include "audio-binds.kdl"
```

Mod+Alt+H toggles Headphones/Off; Mod+Alt+S toggles Speakers/Off. These keys do
not conflict with the inspected DMS binds. The former Mod+Alt+M mic toggle is
removed. The module does not modify the main niri configuration or DMS binds.

```sh
audio-eq headphones
audio-eq speakers
audio-eq off
audio-eq toggle-headphones
audio-eq toggle-speakers
audio-eq status
audio-eq mic  # Debug reload of Mic; cannot turn it off.
```

State lives at `$XDG_STATE_HOME/audio-eq/state` (default
`~/.local/state/audio-eq/state`), is written atomically, and commands use flock.
Status prints JSON such as `{"output":"headphones","mic":"on"}`. Old saved
mic-Off states migrate to the always-on policy. Startup restores only the output
choice; input is always loaded with Mic. There is no supported mic-Off command.
Every output change ensures Mic is loaded and global bypass is disabled.

Off loads the empty **Output Off** preset, bypassing the output chain only.
EasyEffects global bypass affects input too, so output-Off never enables it.
Use this controller instead of changing the chains or global bypass in the GUI;
status describes controller state rather than arbitrary external GUI edits.

Enable **Audio EQ Rocker** in DMS Settings → Plugins and add it to the bar. The
plugin lives under `~/.config/DankMaterialShell/plugins/AudioEq/`. It shows only
H and S inside the same native `BasePill` used by the stock clock/media/weather
widgets. An active option has the theme's primary text colour; neither is
highlighted when output is Off. Clicking the active option turns output effects
off; clicking the other switches presets. There is no middle or mic segment.
`StyledText`, `StateLayer`, bar text sizing, Theme colours, spacing and corner
radius provide native hover/pressed/ripple behaviour without separate segment
background boxes. Horizontal and vertical bars are supported.

FileView watches the state file; the plugin reads `audio-eq status` at startup
and after changes, with no polling timer. Physical routing still requires the
IR remote. Reload DMS after updating the plugin; the implementation does not
restart the live DMS service. The startup/autoload changes take effect on the
next EasyEffects service start; `audio-eq mic` can explicitly reload Mic.

## Revelator IO 24 hardware restore and knob sync

On Linux, PreSonus Universal Control is unavailable to initialize the Revelator
IO 24 (`194f:0422`) over its vendor USB control interface (Interface 5, Alt 1,
`EP 0x01`/`0x81`). After power cycles the device can boot with preamp gains at
`0 dB`, `+48V` off, or on-board Fat Channel gating active.

`revelator-io24.service` runs `revelator-io24 daemon` using the udev `uaccess`
rule in `system/etc/udev/rules.d/60-presonus-revelator-io24.rules`. After
deploying the udev rule for the first time, trigger it once (or replug the
interface) so the active seat receives device access without rebooting:

```sh
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=usb --attr-match=idVendor=194f --attr-match=idProduct=0422
```

On startup and USB reconnect, the daemon restores the saved preamp state from
`$XDG_STATE_HOME/revelator-io24/state.json` (default
`~/.local/state/revelator-io24/state.json`), enables `+48V` on Channel 1,
bypasses on-board Fat Channel processing (letting EasyEffects own mic
processing), and keeps Channel 2 at minimum gain (`0 dB`, `+48V` off).

Because speakers and headphones run through the SMSL DAC, the daemon mirrors
Channel 1 preamp gain (`0–60 dB`) bidirectionally with the Revelator's
Home-screen volume knob (`Main` and `Headphones` registers, `0–100%`) as well
as native Channel 1 gain turns (`1` → knob), debouncing state saves to disk.
Channel 1 front-panel `+48V` and Fat Channel toggles are also persisted;
Channel 2 is managed from saved state (`revelator-io24 set --ch2-*`) and
re-applied on `apply` or USB reconnect. Note that mirroring also adjusts the
Revelator's Main and Headphones output volume rings, so anything plugged into
the Revelator's own outputs scales with mic gain.

```sh
revelator-io24 status
revelator-io24 set --gain-db 36
revelator-io24 set --phantom on --fat-bypass on
revelator-io24 apply
```

## Paths, routing, and autoload

EasyEffects **8.3.2** uses `$XDG_DATA_HOME/easyeffects/output/` and `input/`
(normally `~/.local/share/easyeffects/`), not the older config paths. This was
verified against its matching source tag and a running instance. Use `-l` to
load a preset; `-p` lists presets in this version.

`audio-eq-prepare` pins output to
`alsa_output.usb-SMSL_SMSL_USB_AUDIO-00.analog-stereo` and discovers exactly one
Revelator input by its model prefix. Its actual serial-bearing node name is
written only into the local `~/.config/easyeffects/db/easyeffectsrc` and locally
generated `$XDG_DATA_HOME/easyeffects/autoload/input/` JSON files. Public module
files contain no serials, usernames, endpoint GUIDs or absolute home paths.
Connect the Revelator before service startup; discovery fails clearly otherwise.
The helper pins EasyEffects' input directly to the Revelator (`useDefaultInputDevice=false`)
and never changes WirePlumber's default sink; `audio-eq restore` and `audio-eq mic`
set `easyeffects_source` as the default PipeWire source so apps using the default
mic always receive the processed, mono-centered signal without feedback loops.

Mic autoload entries map the Revelator's route **descriptions** (as expected by
EasyEffects, not PulseAudio port names) to Mic, including the empty route.
An input fallback to Mic also handles a newly exposed route. Input automatic
processing is explicitly enabled, global bypass is disabled, and ExecStartPost
loads Mic regardless of the saved rocker state. Output device autoload remains
unused: one DAC cannot identify the IR remote's physical selection, and output
autoload would override the user's Off choice.

## APO → EasyEffects conversion

Sources: Equalizer APO `config.txt`, `Headphones.txt`, `Speakers.txt`,
`Microphone.txt`, and `Limiter.txt`, inspected as untrusted text. The active
Windows config included headphones and microphone; speakers were commented out.
Both output curves targeted the same SMSL endpoint. All 14 bands are enabled in
both channels, with IIR processing, decramping Off, **APO (DR)** filter design,
and slope **x1** (one biquad). PK maps to Bell with frequency, gain, and Q intact.
Preamp maps to equalizer input gain. No LP/HP bands occur in these curves; their
APO-mode equivalents would be Lo-pass/Hi-pass, Q=1/√2 unless explicitly supplied.

| Band | APO / EasyEffects | Hz | Headphones gain dB | Speakers gain dB | Q (H / S) |
|---|---|---:|---:|---:|---|
| Preamp | input-gain | — | -9.3 | -6.3 | — |
| 1 | LSC → Lo-shelf | 100 | +7.5 | +3 | 0.667641145 / 0.670294400 |
| 2 | PK → Bell | 750 | -2 | -1.5 | 2.3 |
| 3 | PK → Bell | 1600 | +3.5 | +3.5 | 1.41 |
| 4 | PK → Bell | 3000 | +3.5 | +3.5 | 1.41 |
| 5 | PK → Bell | 5600 | -4 | -4 | 4 |
| 6 | PK → Bell | 35 | +2 | +2 | 1.41 |
| 7 | PK → Bell | 528 | +1.5 | +1.5 | 2.3 |
| 8 | PK → Bell | 890 | -1.5 | -1.5 | 3.5 |
| 9 | PK → Bell | 1224 | -1.5 | -1.5 | 2 |
| 10 | PK → Bell | 2200 | +2.5 | +2.5 | 3 |
| 11 | PK → Bell | 4200 | +3 | +3 | 3 |
| 12 | PK → Bell | 8130 | -2.5 | -2.5 | 4 |
| 13 | HS → Hi-shelf | 6000 | +4 | +4 | 0.669929082 |
| 14 | PK → Bell | 7400 | +2 | +2 | 3 |

Shelf conversion uses the RBJ identity:

```
A = 10^(gain_dB / 40)
S = slope_dB / 12
Q = 1 / sqrt((A + 1/A) * (1/S - 1) + 2)
```

For `LSC 10.7992 dB`, S=0.8999333333333333; LSC uses the supplied center
frequency without corner-frequency correction. Separate gains require separate
Q values. EasyEffects' slope x1 means filter order, not APO's shelf S.
The plain `HS Fc 6000 Hz Gain 4 dB` supplies neither Q nor explicit slope:
APO's factory defaults to S=0.9 and leaves its corner-frequency flag false in
this branch. Thus its center stays 6000 Hz. This detail was checked in the APO
factory source, rather than relying on EasyEffects' generic APO text importer,
which defaults plain shelves to Q=2/3 and does not parse this explicit slope.
LSP APO (DR) uses alpha=sin(omega)/(2Q), matching the converted shelf exactly
apart from floating-point implementation precision.

References: [APO factory](https://github.com/mirror/equalizerapo/blob/master/filters/BiQuadFilterFactory.cpp),
[APO frequency handling](https://github.com/mirror/equalizerapo/blob/master/filters/BiQuadFilter.cpp),
[LSP DSP](https://github.com/lsp-plugins/lsp-dsp-units/blob/master/src/main/filters/Filter.cpp),
[EasyEffects 8.3.2](https://github.com/wwmm/easyeffects/tree/v8.3.2).

### Microphone: calibrated SM7B + Revelator IO 24 chain

`Mic.json` replaces the unvalidated Windows Equalizer APO approximation with a
measured chain calibrated on real recordings of an SM7B (+48V inline booster)
through Revelator IO 24 Channel 1 at `22.8 dB` preamp gain (Fat Channel
bypassed). It targets typical Discord/Twitch/YouTube voice loudness (`~-19` to
`-20 LUFS` integrated speech, `~-3` to `-4.5 dBFS` peaks on ~40 cm off-axis
talking), preserves close-up whispers, rejects open-back headphone bleed and
mechanical keyboard clicks, and caps yells at `-1.0 dBTP` with zero clipping.

| Stage | Plugin | Key settings | Purpose |
|---|---|---|---|
| 1 | `stereo_tools#0` (`calf`) | `LR > LL (Mono Left Channel)`, `0 ms` | Duplicates Mic 1 (`FL`) to `L+R` so monitoring is centered and mono-downmixing apps do not lose `-6 dB` |
| 2 | `filter#0` | `90 Hz` Butterworth `x2` (`24 dB/oct`) HPF | Cuts desk/keyboard rumble (`-14 dB`) before downstream detectors |
| 3 | `rnnoise#0` | Standard model, `enable-vad=false`, `wet=0 dB` | Suppresses open-back bleed and clicks during speech without chopping whispers |
| 4 | `expander#0` | `-49.5 dB`, `3.0:1`, RMS, `100 Hz` SC HPF, `hold 60 ms`, `rel 170 ms` | Drops residual noise floor between phrases (`<-70 dBFS` keys, `<-90 dBFS` bleed) while leaving whispers open |
| 5 | `equalizer#0` | `125 Hz +2.0 dB`, `330 Hz -2.5 dB`, `3.2 kHz +3.0 dB`, `8.5 kHz +1.2 dB` | SM7B warmth, room de-mud, and vocal clarity |
| 6 | `compressor#0` | `-42 dB`, `2.5:1`, `-10 dB` knee, RMS, `att 18 ms`, `rel 190 ms`, `+25.2 dB` makeup | Gentle conversational voice leveler (`~-19` to `-20 LUFS` speech, natural dynamic range) |
| 7 | `compressor#1` | `-6.0 dB`, `5.0:1`, Peak, `att 2 ms`, `rel 55 ms`, `+1.4 dB` makeup | Fast transient/yell tamer ahead of the limiter |
| 8 | `limiter#0` | `-1.0 dBTP`, Herm Thin, True Peak/24-bit, ALR on, `lookahead 2.5 ms`, `rel 20 ms` | Brickwall clip protection on shouts with zero clips |

Measured total latency is `~19 ms` (`9.25 ms` reported LSP lookahead/limiter +
`10 ms` fixed RNNoise frame) and `<2%` of one CPU core at 48 kHz.

## Verification

Follow-up tests used a separate EasyEffects instance, isolated XDG directories,
a temporary null sink and a remapped virtual source. Test configuration disabled
automatic movement of desktop streams and replaced the SMSL destination with the
virtual sink before starting the test instance. The production routing helper
was exercised against that virtual Revelator fixture; no real audio device was
used or reconfigured.

- Exact device/empty-route autoload selected Mic with the fallback disabled.
- Restore migrated an old saved mic-Off state and linked the Mic chain on the
  virtual source.
- Actual global bypass removed the input effects from the virtual signal path.
  Output Off instead left the mic chain linked and global bypass disabled.
- H → Off and S → Off CLI transitions preserved Mic and its input graph.
  `audio-eq mic` reloaded Mic; `audio-eq mic off` was rejected.
- Headless sway and QtTest exercised the actual DMS plugin: Off → H → Off → S
  → H, with file-watch updates, no visible Off segment, and no mic control.
  A separate clean screenshot placed the plugin beside the stock DMS Clock.
- Calibrated `Mic.json` verified in isolated EasyEffects 8.3.3 sandboxes across
  room idle (`<-100 dBFS`), open-back bleed (`-91.5 dBFS`), keyboard/mouse
  (`-71.3 dBFS`), 40 cm speech (`~-19.7 LUFS` integrated, `-2.3` to `-4.3 dBFS`
  peaks), close whisper (`~-8 dBFS` pk90), and yells (`-1.0 dBTP`, 0 clips),
  plus bit-balanced `FL == FR == mono` centering via `stereo_tools#0`.
- Live `easyeffects.service` verified with all 8 input nodes active (`mode=3`,
  zero journal warnings, `Headphones` output preserved, `easyeffects_source`
  set as default PipeWire source).
- Shell syntax, niri snippet, JSON, privacy checks, and diff whitespace checked.
