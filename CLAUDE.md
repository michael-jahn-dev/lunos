# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Lunos reads lux values from a Lunar-compatible ESP32 ambient-light sensor over its SSE stream and drives an external monitor's brightness to match. Top-level modules, no package structure:

- `main.py` — the daemon: config schema + overlay, backends, filtering, the `Daemon` loop. This is where the behavior lives.
- `control.py` — the control socket (stdlib-only IPC surface the tray talks to). Imported by `main.py`; imports nothing from it.
- `tray.py` — the optional PySide6 tray app. A pure client: it imports nothing from `main.py`/`control.py` and learns everything over the wire.
- `windows_monitor.py` — the Windows DDC/CI backend (ctypes on `dxva2.dll`). Imported by `main.py` only on Windows; imports nothing from it.
- `lunos_windows.py` — the Windows entry point: daemon thread + tray in one process. `LocalClient` replaces `DaemonClient` and calls `Daemon.dispatch()` directly.
- `windows/` — `build.sh` (portable zip), `Lunos.cmd` (launcher, fetches Python on first start), end-user `README.txt`.

Tests live in `tests/` (stdlib `unittest`): `test_main.py` (daemon logic), `test_control.py` (socket protocol), `test_tray.py` (skipped unless PySide6 is installed), `test_windows.py` (runs on any OS with a fake monitor API). `fake_sensor.py` is a stand-in for the ESP32, also usable by hand. CI (`.github/workflows/tests.yml`) runs the suite on Linux and Windows for every PR, and starts the built Windows package against the fake sensor.

## Commands

```sh
./install.sh                                     # create venv/, pip install requirements, register + (re)start the systemd user service
./install.sh --with-tray                         # ...plus lunos-tray.service and the .desktop file (needs system python3-pyside6)
venv/bin/python3 main.py                         # run the daemon in the foreground (useful for iterating; watch stdout logs)
windows/build.sh                                 # build dist/Lunos-Windows.zip (runs on Linux)
python3 tray.py                                  # run the tray app in the foreground (system interpreter, not the venv)
systemctl --user status lunos.service            # service status
journalctl --user -u lunos.service -f            # follow live logs
systemctl --user restart lunos.service           # apply changes after editing main.py
venv/bin/python3 -m unittest discover -s tests -t .   # run all unit tests (from the repo root)
socat - UNIX-CONNECT:$XDG_RUNTIME_DIR/lunos/control.sock   # drive the control socket by hand
```

There is no lint tooling, and nothing to build except the Windows package. `install.sh` is idempotent: it reuses an existing `venv/` (recreating it if it was built for a different Python minor version or its deps don't import — e.g. after a Fedora upgrade), rewrites the unit files, and restarts the services each run — so re-running it also applies changes to `main.py`.

**Run the tests after every change** (`venv/bin/python3 -m unittest discover -s tests -t .`, from the repo root — `-t .` is what keeps `import main` working) and confirm they pass before considering the change done. The tests use fakes for the monitor and sensor, so they need no hardware, `busctl`, or `ddcutil` — but they do import `main`, so run them through the venv (which has `requests`/`sseclient`). When you change or add behavior, add or update the corresponding test in the same edit.

## Configuration model

The frozen `Config` dataclass at the top of `main.py` is the **schema, the defaults and the documentation**. `~/.config/lunos/config.json` is an **overrides-only overlay** on top of it (`load_config()` / `save_config()`; `LUNOS_CONFIG_FILE` overrides the path). An absent file means pure defaults — that is the backwards-compatibility guarantee, so never make the daemon depend on the file existing.

- Adding a `Config` field **requires** a matching entry in `FIELD_SPECS` (type, range, unit, section, and `apply` class). A test asserts the two stay in sync. That one table drives validation, the apply matrix, and the settings window the tray generates from `get_schema`.
- **The daemon is the only writer of `config.json`.** The tray never writes it; it sends `set_config` and the daemon validates → applies → persists atomically (write-then-`os.replace`, same as `_save_offset()`). Don't add a second writer.
- All validation is server-side, in `coerce_config_value()`: whitelist against `FIELD_SPECS`, type- and range-check, never `setattr` an arbitrary key. The tray's own checks are a convenience only.
- `apply` classes: `hot` (visible next loop iteration), `reconnect` (sensor fields — the running `read_ambient_lux_values()` generator captured the old `Config`, so the stream must be re-opened), `restart` (`default_bucket_index`, read only at startup).

## Architecture

`Daemon` (in `main.py`) owns the reconnect loop around the SSE generator, feeding a filter → bucket-selection → backend pipeline. Key seams:

- **Backends (`MonitorController`)** — brightness is applied through one of two interchangeable backends chosen by `MonitorController._select_backend()` (on Windows always the third, `WindowsDdcBackend`):
  - `PowerDevilBackend` (preferred when `prefer_powerdevil` and detected): talks to KDE Plasma 6's `org.kde.ScreenBrightness` D-Bus service **via the `busctl` CLI** (not a Python D-Bus binding — deliberate, to avoid a dependency needed on only one path). Going through PowerDevil keeps Plasma's own slider/OSD in sync and avoids two programs racing over DDC/CI. `supports_ramping = False` because PowerDevil already debounces its own writes.
  - `DdcutilBackend`: shells out to `ddcutil setvcp/getvcp 10` (VCP code 10 = brightness). `supports_ramping = True`; Lunos does its own capped ramp (`ramp_to`) since raw ddcutil doesn't debounce.
  - `ramp_to()` branches on `backend.supports_ramping`: one instant call on PowerDevil, a bounded staircase (≤ `max_transition_steps`) on ddcutil.
- **Lux → brightness mapping** — `select_bucket_index()` over the overlapping `Config.buckets` table. The overlap *is* the hysteresis: a reading still inside the current bucket never changes brightness. `LuxMedianFilter` smooths raw samples first (separate concern from bucket hysteresis).
- **Manual-override handling (`ManualOverrideGuard`)** — macOS-style. Polls actual vs. last-applied brightness; a mismatch beyond tolerance pauses auto-adjust for a cooldown, adopts the manual value as the new baseline, and records a standing `offset_pct` added to all future targets. The offset (only — not the cooldown) is persisted to `Config.offset_state_file` (default `~/.local/state/lunos/offset.json`) and restored at startup; `None` disables. Note the poll clock is seeded to `time.monotonic()` (not 0) to avoid a false override at boot. `set_offset()` is the tray's path: explicit intent, so it clears the cooldown and never round-trips the value through the monitor the way `record_override()` does.
- **Sensor stream (`read_ambient_lux_values`)** — generator over `sseclient`. Filters to `Config.sensor_event_id`; non-JSON lines are firmware log output (surfaced via `log()`, not errors); raises `StaleSensorData` if connected but silent past `stale_reading_timeout_seconds` so the outer loop reconnects.
- **Threading** — the loop thread owns *all* mutable state. `control.py` runs a `ThreadingUnixStreamServer` in a daemon thread and never touches it: `Daemon.dispatch()` answers read-only commands inline and queues mutating ones, which the loop drains at the top of each iteration; `_publish_snapshot()` publishes a plain dict under a lock. Consequence: commands take effect within ~1 lux reading. Don't "fix" that with locks around the loop's state.

## Gotchas

- `sensor_event_id` (default `sensor-ambient_light`) must match the *device's actual firmware id*, which differs from lunar.fyi's generic docs example. Verify against a real device with `curl -N lunarsensor.local/events`.
- Backend selection, ramping, and OSD/notification suppression all key off the backend type — when touching one, check `MonitorController.shows_native_osd` and the `supports_ramping` flags stay consistent. `set_config()` must forward to **the backend instance** too: `monitor_display` and `powerdevil_show_osd` are read there, so a swap that stops at the controller makes those two settings silently do nothing.
- The startup path re-anchors `current_bucket_index` to the monitor's *actual* current brightness (`nearest_bucket_index_for_pct`), not a fixed default — don't reintroduce a hardcoded starting bucket. Same re-anchoring is required after a bucket-table change or a backend switch.
- `run()` only acts on *bucket transitions*, so anything else that changes the target (an offset change, a new curve) must set `Daemon._target_dirty` or it silently does nothing until the light changes.
- **DBusMenu carries menu items, not widgets.** `QWidgetAction` (a slider in the tray menu) renders in a local Qt popup and is silently dropped by the real Plasma tray. The offset radio submenu is the workaround; real sliders belong in the settings window.
- **Overlapping buckets are correct.** The tray's curve editor warns when adjacent buckets *don't* overlap. Inverting that warning would push users into a visibly flickering curve — it is the single most damaging possible bug in that dialog.
- `control.py` deliberately imports nothing from `main.py`: `main.py` runs as a script, so importing it back by name would create a second module object with its own `Config` class. Everything the server needs is duck-typed off the daemon object it is handed.
- **Windows:** a laptop's monitor disappears and comes back (docking, sleep) and may have been changed by another computer meanwhile. `take_display_returned()` makes the loop re-anchor then; without it, docking is recorded as a manual override with a bogus persistent offset.
- **Windows:** new `Config` fields that only make sense on Linux belong in `LINUX_ONLY_FIELDS`. A new module or dependency also has to be added to `windows/build.sh`; `lib/` may only hold abi3 or pure-Python wheels.
- The settings window must not re-read the schema right after `set_config`: the daemon applies it only on the next loop iteration, so the editors would snap back to the old values.
- Bump `PROTOCOL_VERSION` (in `main.py`, mirrored in `tray.py`) whenever the command set or the snapshot shape changes; both halves check it so mismatched versions fail loudly.

## Working rules

### 1. Git: always via pull request

- **Never push to `main` directly.** Every change goes on its own branch and into a PR.
- Branch: `<type>/<short-topic>` with `type` one of `fix`, `feat`, `docs`, `refactor`, `test` (e.g. `fix/stale-venv`, `docs/working-rules`).
- Commit messages and PR titles: English, imperative, matching the existing history ("Add …", "Fix …", "Remove …").
- Before branching, `git fetch origin main` and branch off the current `main`.
- One topic per PR. The user reviews and merges.
- Run the test suite before opening the PR and state the result in the PR description.

### 2. Every behavior change is documented in the same PR

When behavior, a setting, the protocol, a dependency or the installer changes, update every affected place in the same PR — not on request later:

| Change | Places |
|---|---|
| New or changed `Config` field | `FIELD_SPECS`, "Notable fields" table in `README.md`, test in `tests/test_main.py` |
| Changed bucket defaults | bucket table in `README.md` ("Overlapping bucket table") |
| Control command or snapshot shape | `PROTOCOL_VERSION` in `main.py` **and** `tray.py`, command table in `README.md`, `tests/test_control.py` |
| Tray UI behavior | "System tray app" in `README.md`, `tests/test_tray.py` where testable |
| New Python dependency | `requirements.txt`, "Requirements" in `README.md` — ask first, the stdlib/CLI approach (`busctl`) is deliberate |
| New system dependency | "Requirements" in `README.md`, check in `install.sh` if it is needed to run |
| `install.sh` or systemd unit change | "Installation"/"Usage" in `README.md`, "Commands" here |
| Backend behavior | "Brightness backend" in `README.md` design notes, "Gotchas" here |
| Solved problem or pitfall | "Gotchas" here; a user-visible symptom with its fix also in `README.md` |
| Issue from `PLAN.md` fixed | remove or mark it in `PLAN.md` |
| Feature from `docs/features/` implemented | remove the feature doc (as done for the tray) and reference the tracking issue in the PR |

### 3. Style

- Everything in the repo is English (public repo): code, docs, commits, PRs. Keep replies to the user short.
- Python and shell: 4-space indentation, as in the existing code.
- Commands given to the user must work in **zsh** (quote glob patterns passed to tools, e.g. `find . -name "*.pyc"`).
- Prefer the stdlib and existing CLIs over new dependencies.
- No secrets in the repo; `.env` is git-ignored.
- Mark anything not verified on real hardware (monitor, sensor, PowerDevil) as "not tested on hardware". The unit tests use fakes and do not prove that.
- Only document what is actually implemented. Plans go to `docs/features/` or `PLAN.md`.

### 4. Reference setup

The setup Lunos is developed and run on:

| What | Value |
|---|---|
| OS | Fedora 45, KDE Plasma 6, system Python 3.15 |
| Shell | zsh |
| Monitor | Philips Evnia 32M2N8900 (31.5" 4K OLED, DDC/CI) |
| Active backend | KDE PowerDevil (`org.kde.ScreenBrightness`) |
| Sensor | ESP32 at `http://lunarsensor.local/events` |
| Service | `lunos.service` (systemd user unit, venv in `venv/`) |

### 5. Caution with recommendations

- A Fedora upgrade that bumps the system Python breaks `venv/` (`ModuleNotFoundError: No module named 'requests'`). `install.sh` detects this and recreates the venv, so the fix is a plain `./install.sh` re-run. Check this first when the daemon dies after an upgrade.
- Don't write brightness with `ddcutil setvcp` while PowerDevil manages the display — two DDC/CI writers race and Plasma's slider goes stale. Debug through the control socket or `busctl` instead.
- Keep DDC/CI writes rate-limited (`min_seconds_between_updates`, `max_transition_steps`): each write is a real I2C round-trip, and the monitor is an OLED.
- Never delete `~/.config/lunos/config.json` or `~/.local/state/lunos/offset.json` without asking — they hold the user's settings and learned offset.
- No `git push --force` to `main`, no history rewrites on shared branches.
- Look up versions, Fedora package names, and KDE D-Bus APIs before naming them.
