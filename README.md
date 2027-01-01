# Lunos

Ambient-light brightness daemon for Linux. Reads lux values from a
[Lunar](https://lunar.fyi)-compatible ESP32 ambient-light sensor's SSE stream and automatically
adjusts an external monitor's brightness — through KDE Plasma's PowerDevil when available, or
directly via DDC/CI (`ddcutil`) otherwise.

Not affiliated with or endorsed by Lunar / Alin Panaitiu. Lunos is an independent client that
talks to the sensor over its openly-documented [ESPHome](https://esphome.io) SSE API (see
[lunar.fyi/sensor](https://lunar.fyi/sensor)) — the sensor is commodity ESP32 hardware you flash
and own yourself.

## How it works

1. Connects to the sensor's SSE endpoint (`http://lunarsensor.local/events` by default).
2. Filters the stream for the ambient-light channel and ignores everything else, including the
   firmware's own log lines (e.g. sensor-saturation warnings), which are printed readably instead
   of being treated as errors.
3. Smooths raw readings with a moving median filter to suppress single-sample spikes.
4. Maps the smoothed lux value to a brightness percentage using an overlapping bucket table (see
   [Design notes](#design-notes)), which provides built-in hysteresis so minor light fluctuations
   don't cause flicker.
5. Applies brightness changes through whichever backend is available (see
   [Design notes](#design-notes)): a single instant call for a normal single-bucket change on
   PowerDevil, or that plus a short ramp of a few steps for a large jump on ddcutil (e.g. someone
   pointing a flashlight at the sensor).
6. If the sensor stream stays connected but stops producing valid readings for too long (e.g. it's
   saturated by direct light), the daemon logs why and forces a reconnect instead of sitting idle.
7. If it notices the monitor's actual brightness no longer matches what it last applied (e.g. you
   used the keyboard brightness keys), it treats that as a manual override: it stops auto-adjusting
   for a cooldown period and resumes from that new value afterwards, instead of immediately
   overriding you.
8. Runs as a systemd user service and auto-restarts on failure.
9. Optionally exposes all of this through a [system tray app](#system-tray-app) — settings and a
   live brightness offset without editing Python.

## Requirements

- Linux with `systemd --user` support
- Python 3.10+
- A monitor that supports DDC/CI (check with `ddcutil detect`), and one of:
  - KDE Plasma 6.0.4+ (uses PowerDevil's own DDC/CI brightness control automatically, no extra
    setup — needs `busctl`, which ships with `systemd` and is virtually always present), or
  - [`ddcutil`](https://www.ddcutil.com/) installed, for every other desktop (or no desktop)
- A Lunar-compatible ambient-light sensor (ESP32/ESP8266 + TSL2591) on the same network,
  reachable at `lunarsensor.local` — see [lunar.fyi/sensor](https://lunar.fyi/sensor) for
  flashing/pairing instructions
- `notify-send` (optional) for desktop notifications on brightness changes

## Installation

```sh
./install.sh                # daemon only
./install.sh --with-tray    # daemon + system tray app (needs python3-pyside6)
./install.sh --headless     # daemon on a machine without a desktop, e.g. a Raspberry Pi
```

This creates a Python venv in `venv/`, installs the dependencies from `requirements.txt`, and
registers + starts a systemd user service (`lunos.service`) that restarts automatically.

Re-running it is safe and idempotent: it reuses the existing venv, rewrites the unit file, and
restarts the service — so a re-run also applies any changes you've made to `main.py`.

After a distro upgrade that bumps the system Python (e.g. Fedora 45: 3.14 → 3.15), the old venv
no longer works (`ModuleNotFoundError: No module named 'requests'` in the journal). `install.sh`
detects this — venv built for a different Python version, or its dependencies not importable — and
recreates the venv automatically, so a plain re-run is all that's needed.

`--with-tray` additionally installs `lunos-tray.service` and a `.desktop` entry (see
[System tray app](#system-tray-app)). It checks for PySide6 on the *system* interpreter and tells
you to `sudo dnf install python3-pyside6` rather than pulling a ~150 MB wheel into the venv.

### On a Raspberry Pi or another machine without a desktop

Many monitors accept DDC/CI commands on an input that is not currently shown. A small computer on
a spare input can then control the brightness for whatever is connected to the others, such as a
laptop you can't install anything on. Tested with a Raspberry Pi Zero 2 W and a Philips Evnia
32M2N8900.

```sh
sudo apt install git ddcutil i2c-tools python3-venv
git clone https://github.com/michael-jahn-dev/lunos.git
cd lunos
./install.sh --headless
```

`--headless` uses `sudo` to load the `i2c-dev` kernel module at boot, add your user to the `i2c`
group (takes effect after a restart) and let the service run without anyone logged in.

To follow the log, use `sudo journalctl _SYSTEMD_USER_UNIT=lunos.service -f`; on Raspberry Pi OS,
`journalctl --user` may only answer "No journal files were found".

Check with `ddcutil detect` that the monitor is found. Connect the HDMI cable before switching the
Pi on. Let only one computer at a time run Lunos for the same monitor: two of them mistake each
other's changes for manual ones.

### Changing the brightness from the computers on that monitor

If Lunos runs on a Raspberry Pi, avoid the brightness keys of a connected KDE computer: Plasma
steps from the value it last knew, not from the one Lunos has set since, so the brightness jumps.
Use the web control instead. It works from any computer on the same network, with nothing to
install.

Switch it on once. From a computer that can reach the Pi over SSH:

```sh
ssh lunos-pi 'python3 -' << 'EOF'
import json, os, socket

s = socket.socket(socket.AF_UNIX)
s.connect(f"/run/user/{os.getuid()}/lunos/control.sock")
stream = s.makefile("rw")
stream.readline()
for request in ({"cmd": "set_config", "fields": {"web_enabled": True}}, {"cmd": "restart"}):
    stream.write(json.dumps(request) + "\n")
    stream.flush()
    print(stream.readline().strip())
EOF
```

Then open `http://lunos-pi.local:8090/` (with your Pi's host name). **Brighter** and **Darker** move
the brightness by 5% from its real value, and Lunos keeps the difference as the offset.
**Automatic** removes the offset.

For keyboard shortcuts, let a key run one of these commands (`curl` ships with Windows 10 and 11):

```sh
curl -X POST http://lunos-pi.local:8090/brighter
curl -X POST http://lunos-pi.local:8090/darker
curl -X POST http://lunos-pi.local:8090/auto
```

- **KDE Plasma:** in System Settings, search for "Shortcuts", add a command and give it a key.
  You can take the normal brightness keys away from Plasma and use them here.
- **Windows:** create a shortcut on the desktop with the target
  `curl.exe -X POST http://lunos-pi.local:8090/brighter`, then set *Shortcut key* and
  *Run: Minimized* in its properties.

A change lands with the next lux reading, usually within a few seconds. There is no login, so
everyone on your network can use the page, but it cannot change any settings. If a work laptop does
not reach the page, its VPN or firewall may block the local network; try the Pi's IP address first.

## Usage

```sh
systemctl --user status lunos.service      # check it's running
journalctl --user -u lunos.service -f      # watch live logs
systemctl --user stop lunos.service        # stop it
systemctl --user disable lunos.service     # stop it from starting on login

systemctl --user status lunos-tray.service # same for the tray app, if installed
```

## Tests

The core logic (bucket curve, median filter, manual-override guard, ramping, the config overlay,
the apply matrix) and the control socket are covered by a `unittest` suite in `tests/`. It uses
fakes for the monitor and sensor, so no hardware, `busctl`, or `ddcutil` is needed. Run it from the
repo root with the project venv (the tests import `main`, which pulls in `requests`/`sseclient`):

```sh
venv/bin/python3 -m unittest discover -s tests -t .      # everything
venv/bin/python3 -m unittest discover -s tests -t . -v   # verbose
venv/bin/python3 -m unittest tests.test_main             # just the daemon logic
```

GitHub Actions runs the suite, including the tray tests, for every pull request.

`tests/test_tray.py` is skipped unless PySide6 is installed. The rest of the tray — SNI
registration, DBusMenu rendering, the login race — has no automated coverage at all and is left
to ordinary use on the desktop it runs on.

## System tray app

`tray.py` is an optional GUI client (PySide6/Qt 6) that puts every setting behind a window and
exposes the manual brightness offset as a live slider. It is a **separate process** and a pure
client: quitting or crashing it does not stop auto-brightness, and the daemon runs perfectly well
without it ever being installed.

```sh
sudo dnf install python3-pyside6   # Fedora; other distros: pip install PySide6 into a separate venv
./install.sh --with-tray
```

- **Tray menu** — live state (lux, brightness, bucket), active backend, a brightness-offset radio
  submenu, a pause toggle, `Settings…`, `Restart daemon`, and `Quit tray app` (which stops only the
  GUI — the label says so).
- **Settings window** — one tab per section, generated from the daemon's own schema: sensor, the
  bucket curve (table + live preview), behaviour, backend, notifications. Left-clicking the tray
  icon opens it.
- **Latency** — commands are applied on the daemon's loop thread, so a change lands within about
  one lux reading (~1 s), or after the current connection attempt while the sensor is down.
- **GNOME** has no tray of its own: install and enable `gnome-shell-extension-appindicator`,
  otherwise the app says so instead of starting invisibly. Fedora KDE works out of the box.

The two halves talk over a per-user Unix socket at `$XDG_RUNTIME_DIR/lunos/control.sock`
(`~/.cache/lunos/control.sock` without a runtime dir), speaking one JSON object per line. Access
control is the socket's file permissions and nothing else — the same trust boundary as the session
bus. It is drivable by hand:

```sh
socat - UNIX-CONNECT:$XDG_RUNTIME_DIR/lunos/control.sock
{"cmd": "get_state"}
```

| Command | Payload | Does |
|---|---|---|
| `get_state` | — | live snapshot: lux, bucket, brightness, offset, backend, sensor/override state |
| `get_schema` | — | every setting with its type, range, default and current value |
| `set_config` | `{"fields": {...}}` | validates, applies, and persists to `config.json` |
| `set_offset` | `{"offset_pct": int}` | sets the standing offset and ends any override cooldown |
| `adjust_brightness` | `{"step_pct": int}` | moves the brightness by a step from its current value and keeps the difference as the offset |
| `pause` / `resume` | optional `seconds` | pause auto-adjustment (indefinitely, or for a while) |
| `reload_config` | — | re-read `config.json` after hand-editing it |
| `restart` | — | daemon exits cleanly; `Restart=always` brings it back |
| `subscribe` | — | connection switches to push mode: one state object per loop iteration |

Every reply carries `"ok"` and `"protocol"`, so mismatched halves fail loudly instead of
misparsing.

## Configuration

The `Config` dataclass at the top of `main.py` is the **schema, the defaults and the
documentation**. `~/.config/lunos/config.json` holds **only the settings you have changed** — an
absent file means the defaults, exactly as before.

The daemon is the only writer of that file. Change settings through the tray app (or by sending
`set_config` over the control socket) and it validates, applies and saves them; edit the file by
hand and the change takes effect on the next `reload_config` or service restart. Editing the
dataclass defaults still works too, and still needs a restart.

Most settings apply live. Three groups differ:

- **Sensor settings** (`sensor_url`, `sensor_event_id`, the two timeouts) drop and re-open the SSE
  stream, because a running stream captured the old values.
- **`default_bucket_index`**, **`web_enabled`** and **`web_port`** only matter at startup, so they
  are saved but take effect at the next start. The settings window labels them as such.
- Everything else is hot from the next lux reading onward.

Notable fields:

| Field | Purpose |
|---|---|
| `sensor_url` | SSE endpoint of the ambient-light sensor |
| `sensor_event_id` | SSE channel id to read lux values from — must match your sensor's actual firmware id (check with `curl -N lunarsensor.local/events`), which can differ from lunar.fyi's generic docs example |
| `monitor_display` | `ddcutil` display number, if you have more than one monitor (see `ddcutil detect`); only used by the ddcutil backend |
| `prefer_powerdevil` | Use KDE PowerDevil when available instead of ddcutil directly (see [Design notes](#design-notes)) |
| `powerdevil_display_label_contains` | Optional substring to pick a specific external display under PowerDevil; defaults to the first non-internal one |
| `powerdevil_show_osd` | Show Plasma's own brightness OSD for Lunos's automatic changes too (also what makes the brightness applet's slider stay in sync); only used by the PowerDevil backend. When enabled, the desktop notification on brightness change is skipped too, since the OSD already shows it |
| `powerdevil_redetect_interval_seconds` | While on the ddcutil fallback (with `prefer_powerdevil` on), how often to re-check for PowerDevil — at login it may register on D-Bus only after Lunos has already started; Lunos switches over (and syncs its tracked brightness into PowerDevil) as soon as it appears |
| `buckets` | The lux-to-brightness bucket table (see [Design notes](#design-notes)); tune to your own room/monitor |
| `default_bucket_index` | Bucket to assume at cold boot if the monitor's current brightness can't be read |
| `median_window` | Raw samples used for outlier suppression |
| `max_transition_steps` / `transition_step_granularity_pct` | Ramp tuning for large brightness jumps |
| `transition_step_delay_seconds` | Pacing delay between individual ramp steps |
| `min_seconds_between_updates` | Rate limit between brightness changes |
| `stale_reading_timeout_seconds` | How long to tolerate a connected-but-silent sensor before reconnecting |
| `reconnect_delay_seconds` | Wait time before retrying a dropped/failed SSE connection |
| `connection_timeout_seconds` | Connect + read timeout for the SSE HTTP request |
| `override_poll_interval_seconds` / `manual_override_tolerance_pct` | How often, and how sensitively, to check for a manual brightness change |
| `manual_override_cooldown_seconds` | How long to pause auto-adjustment after a manual change is detected |
| `offset_state_file` | Where the manual-brightness offset is persisted across restarts (see [Design notes](#design-notes)); `None` disables persistence |
| `notifications_enabled` | Toggle desktop notifications |
| `notification_timeout_ms` | How long a desktop notification stays visible |
| `web_enabled` / `web_port` | Serve the [web control](#changing-the-brightness-from-the-computers-on-that-monitor) (off by default) and the port it uses (8090) |

## Design notes

### Brightness backend: PowerDevil vs. ddcutil

On KDE Plasma 6, PowerDevil already manages external-monitor brightness over DDC/CI itself, and
exposes it over D-Bus as `org.kde.ScreenBrightness` (root object at `/org/kde/ScreenBrightness`,
listing per-display child objects at `/org/kde/ScreenBrightness/[name]` implementing
`org.kde.ScreenBrightness.Display`, with `Brightness`/`MaxBrightness`/`IsInternal`/`Label`
properties and a `SetBrightness(brightness, flags)` method — confirmed against KDE's own source in
the `powerdevil` repo, `daemon/dbus/org.kde.ScreenBrightness*.xml`). If Lunos called `ddcutil`
directly on such a system, two problems would show up: Plasma's own brightness slider/OSD would go
stale (it only reflects brightness changes it made itself), and two independent programs would be
writing to the same monitor over DDC/CI, exactly the kind of conflict Plasma 6.0.4 specifically
restructured its own DDC handling to avoid.

`MonitorController` picks a backend at startup: `PowerDevilBackend.detect()` looks for the
`org.kde.ScreenBrightness` service and the first non-internal display under it (or one matching
`powerdevil_display_label_contains`, if set); if found, brightness changes go through PowerDevil,
so Plasma's own UI/OSD is always accurate — it's the one making the change. Otherwise
(`prefer_powerdevil = False`, no Plasma, `busctl` missing, or no matching display), it falls back
to `DdcutilBackend`, calling `ddcutil` directly as before. The fallback isn't final: at login,
systemd can start Lunos before PowerDevil has registered on D-Bus (or before it has enumerated its
DDC/CI displays), so while on the ddcutil fallback Lunos re-runs the detection every
`powerdevil_redetect_interval_seconds` and switches over once PowerDevil appears — writing its
tracked brightness through PowerDevil once on switch, since PowerDevil caches the brightness it
read at its own display enumeration and any earlier direct ddcutil writes would leave that cache
(and Plasma's brightness keys, which step from it) stale. D-Bus calls go through `busctl` (ships
with `systemd`, no extra dependency) rather than a Python D-Bus binding, to avoid adding a
dependency that's only needed on one of the two paths.

The two backends also apply brightness differently: `DdcutilBackend.supports_ramping` is `True`
(see ramped transitions below — raw ddcutil doesn't protect the monitor from rapid writes on its
own), while `PowerDevilBackend.supports_ramping` is `False`, since PowerDevil 6.0.4+ already
debounces and rate-limits its own DDC/CI writes to protect monitor lifespan — layering Lunos's ramp
on top would just be redundant latency. `MonitorController.ramp_to()` checks this flag and applies
the target in one call on PowerDevil, or steps it on ddcutil.

### The lux-to-brightness curve

The lux-to-brightness mapping is modeled on how real laptop ambient-light sensors behave
(specifically Windows 11's documented "bucketed ALR curve", and the general shape of macOS's
auto-brightness), rather than a hand-rolled smoothing curve.

### Overlapping bucket table instead of a continuous curve + threshold

Windows 11's default auto-brightness curve maps lux ranges to a small number of overlapping
buckets, each with a fixed target brightness percentage. The overlap is what prevents flicker: a
reading that's already inside the *current* bucket's range never changes the brightness, even if
it would fall into a different bucket when read cold. Lunos uses the same idea, scaled to this
project's sensor range (0–1000 lx) and monitor range (5–100%):

| Bucket | Min lux | Max lux | Target % |
|---|---|---|---|
| 1 | 0   | 10   | 5   |
| 2 | 5   | 50   | 20  |
| 3 | 15  | 100  | 35  |
| 4 | 60  | 300  | 50  |
| 5 | 150 | 400  | 65  |
| 6 | 250 | 650  | 80  |
| 7 | 350 | 1000 | 100 |

Selection rule: stay in the current bucket if it still contains the (median-filtered) reading;
otherwise move to whichever containing bucket is closest to the current one. Like Windows, Lunos
starts on bucket 2 at cold boot (the most common indoor lighting condition) until a real reading
arrives — though in practice it re-anchors to the monitor's actual current brightness first (see
below).

A moving median filter (window of 3 raw samples) still runs on the raw lux stream before bucket
selection, to swallow single-sample sensor spikes. That's a distinct concern from bucket
hysteresis — real ALS drivers do both: smooth the raw signal, then bucket the smoothed result.

### Ramped brightness transitions instead of a single jump

Real displays dim/brighten in visible steps, not a single instant jump (this is explicitly part of
Microsoft's own ALS conformance tests: "the screen brightness should smoothly transition up and
down"). `MonitorController.ramp_to()` steps from the last-applied percentage to the target via
repeated `ddcutil setvcp` calls.

Unlike a laptop's internal panel, where the backlight is PWM-driven and steps are essentially free,
each step here is a real DDC/CI round-trip over I2C — often a few hundred ms on real hardware. An
early version scaled step count to keep individual steps small (~3%), which meant large brightness
swings (e.g. a flashlight pointed straight at the sensor) could take 10+ seconds to finish ramping,
reading as the daemon being "slow" or stuck. Step count is now capped at `max_transition_steps`
(default 4) regardless of delta size: a normal single-bucket change (~15%, the bucket table's own
granularity) collapses to one instant call, and only genuinely large multi-bucket jumps get a
short, bounded staircase instead of either one jarring jump or a multi-second slideshow.

### Startup re-anchoring

On startup, Lunos reads the monitor's current brightness via `ddcutil getvcp 10` and anchors to
whichever bucket's target is closest to it — not a hardcoded default — then ramps from there.
Anchoring to a fixed bucket regardless of the real starting brightness was an earlier bug: if the
first few readings happened to fall in that assumed bucket's range, the mismatch between the real
brightness and the bucket's target would never get corrected, since nothing looked like a bucket
*change*. If the startup read fails entirely, it falls back to bucket 2's default target (20%).

### Manual override detection (macOS-style)

Windows immediately overrides manual brightness changes with the next auto-adjustment; macOS
instead detects a manual change and respects it for a while before resuming automatic control.
Lunos follows the macOS model: `ManualOverrideGuard` periodically (`override_poll_interval_seconds`)
polls the monitor's actual brightness and compares it to what the daemon last applied. A mismatch
beyond `manual_override_tolerance_pct` (e.g. you pressed a brightness key) is treated as a manual
override — automatic adjustment pauses for `manual_override_cooldown_seconds`, and the manually-set
value becomes the new tracked baseline rather than being discarded, so once the cooldown ends,
future adjustments are relative to where you left it, not a snap back to the old bucket target.

The mismatch also sets a standing `offset_pct` (the difference between your manually-set value and
the current bucket's raw table target), which every future automatic adjustment adds on top of its
own target, clamped to 0–100%. If you consistently nudge the brightness a bit brighter or dimmer
than what Lunos picks, later bucket changes track that preference instead of reverting to the bare
table values each time. The offset is replaced (not accumulated) by the next manual change, and is
persisted to `offset_state_file` (default `~/.local/state/lunos/offset.json`) on every change, so
it survives restarts and reboots. Only the offset is persisted — the override *cooldown* isn't,
since pausing auto-adjustment is a reaction to a moment, not a standing preference. Set
`offset_state_file = None` to disable persistence (the offset then resets on restart, as before);
delete the file to reset a saved offset.

## License

MIT — see [LICENSE](LICENSE).
