# indigo_probe

A single-file, dependency-free command-line probe for [INDIGO](https://www.indigo-astronomy.org/) astronomy servers. It connects to an INDIGO server over its JSON protocol and lets you discover devices, connect hardware, unpark, slew, focus, capture frames and watch live properties, either as one-shot commands or from an interactive menu.

It was written to validate real hardware (mount, cameras, focuser) and the INDIGO agents' behavior before relying on them from other software, so it favors **safety and visibility**: every motion command is a dry run unless you explicitly ask for it, and every step prints the property states it observes.

- Python 3.9+, standard library only
- Works on Linux, macOS and Windows
- Tested against an INDIGO server on a Raspberry Pi and against simulated setups in Docker

## What it does

| Command | Purpose |
|---|---|
| `discover` | Lists devices, their detected role and their properties. `--device "<name>"` shows detailed values, `--all` shows everything, `--json file.json` dumps all properties. |
| `connect` | Connects mount, capture camera, guider camera and focuser, then selects them in the Imager, Guider and Mount agents. `--select-first` fills the agents before connecting the devices. |
| `disconnect` | Disconnects the devices. `--reset-agents` also resets the agents' device lists to `NONE`, to replay a test from a cold state. |
| `unpark` / `park` | Unparks the mount, or sends it back to its park position (confirmation required). |
| `slew` | Computes the target and prints exactly what would be sent. Nothing moves without `--execute`. |
| `stop` | Sends `MOUNT_ABORT_MOTION` and switches tracking off. |
| `focuser` | Reads position, limits and temperature. Moves by relative steps (`--move`) or to an absolute position (`--position`) with `--execute`; `--back` returns to the start position to measure backlash; `--beep on` makes an EAF beep while moving. |
| `capture` | Dry run by default. With `--execute`, runs a batch of exposures through the Imager Agent (the same path a SaaS backend would use) and follows the properties until it finishes. Before sending, it asks for the image directory on the INDIGO server (or use `--image-dir`) and prints an `ls -lt` command for it at the end so you can check the files. |
| `watch` | Prints live changes of the properties a listener typically cares about (connection, park state, coordinates, agent states, image stats). |
| *(none)* | Starts the **interactive mode**: one connection, a menu, and guided prompts for each command. |

## Quick start

```bash
# List everything the server exposes
python3 indigo_probe.py 192.168.1.19 9624 discover

# Connect the hardware (agents first, then devices)
python3 indigo_probe.py 192.168.1.19 9624 connect --select-first

# Interactive mode: no action given
python3 indigo_probe.py 192.168.1.19 9624

# Host and port omitted: the script asks for them
python3 indigo_probe.py
```

Accepted endpoint formats when prompted: `192.168.1.19`, `10.41.0.1:9624`, `indigo.local 9624`. Pressing Enter at the port prompt uses `9624`.

## Examples

```bash
# Slew dry run on M42 (default target), then for real through the Mount Agent
python3 indigo_probe.py 192.168.1.19 9624 slew
python3 indigo_probe.py 192.168.1.19 9624 slew --via agent --execute

# Daytime test: a point high in the sky, computed for the current instant
python3 indigo_probe.py 192.168.1.19 9624 slew --target UP --execute

# Large RA move (30 degrees) near the pole, then a refinement slew
python3 indigo_probe.py 192.168.1.19 9624 slew --ha -2 --dec 70 --refine --execute

# Custom J2000 coordinates (RA in decimal hours, Dec in decimal degrees)
python3 indigo_probe.py 192.168.1.19 9624 slew --ra 5.5881 --dec -5.3911 --execute

# Focuser: +200 steps, then back to the starting position
python3 indigo_probe.py 192.168.1.19 9624 focuser --move=200 --back --execute

# Capture: one 2 s dark, or three 1 s lights
python3 indigo_probe.py 192.168.1.19 9624 capture --exposure 2 --execute
python3 indigo_probe.py 192.168.1.19 9624 capture --exposure 1 --count 3 --frame light --execute

# Watch live properties for two minutes, with a log
python3 indigo_probe.py 192.168.1.19 9624 watch --seconds 120 2>&1 | tee probe-$(date +%H%M%S).log
```

Built-in targets: `M42`, `M31`, `POLARIS`, plus two computed test points, `NORD` (Dec +70°, little RA rotation) and `UP` (Dec +20°, large move). Use `--ha` to aim at an hour angle relative to the meridian.

## Interactive mode

Run it without an action to get a menu on a single connection. It shows the current state of each device, suggests the next logical step (connect, unpark, slew) and asks for parameters with sensible defaults. Type `annuler` (or `cancel`) at any prompt to go back to the menu. `slew`, `focuser` and `capture` first run a simulation, then offer to repeat it for real. Quitting while the mount is still moving offers to abort the motion first.

Coordinates can be typed in several formats:

- RA (hours): `5.5881`, `05h35m17.3s`, `05:35:17.3`, or in degrees with `83.82d`
- Dec (degrees): `-5.3911`, `-05d23m28s`, `-05:23:28`

## Terminal experience

- **Colors.** `OK` is green, `KO` and errors are red, `Busy` is yellow, `Ok` is green, `Alert` is red. Colors are off when the output is not a terminal, with `--no-color`, or when the `NO_COLOR` environment variable is set. On Windows 10+ the script asks the console to enable ANSI sequences (developed and tested on Linux; the Windows path has not been tested yet).
- **Live progress.** Waits (connecting, selecting in an agent, parking, slewing, focuser moves, exposures) refresh a single status line with a spinner, the elapsed time and, when available, the current position or gap to the target, instead of scrolling lines. When the output goes to a pipe or a file, you get an occasional plain line instead.
- **Dashboard for `watch`.** On a terminal, `watch` shows a full-screen dashboard (hardware connection, mount RA/Dec, park and tracking state, focuser position and temperature, imager process, latest events) refreshed twice a second. Press `q`, Space or Ctrl+C to leave. In a pipe or with `--quiet` it falls back to a log of property changes.
- **Tables and summaries.** `discover`, `connect`, `disconnect` and the agent selections print aligned tables, and each command ends with a single `OK` / `KO` verdict line.
- **Actionable errors.** A refusal says what to do next, for example *Mount parked: run `unpark` (menu 3), then try again* in interactive mode, or the exact command line to run otherwise.
- **Stop key.** During a slew, a park, a focuser move or an exposure, press **Space** (or `q`, or Ctrl+C) to send the matching abort immediately. It is inactive when stdin is not a terminal. Tested on Linux; the Windows implementation (`msvcrt`) has not been tested yet.
- **Comfortable input.** Line editing and history (in memory only, never saved to disk) where Python's `readline` is available, Tab completion of menu commands and device names, and the last choices of the session (target, send path, refine, exposure, frame type, image folder) proposed as defaults.
- **Language.** The interface is available in French and English. Use `--lang fr|en`, or `INDIGO_LANG`, otherwise it follows the system locale.
- **Output modes.** `--quiet` keeps only steps, errors and summaries. `--log FILE` also writes the output, timestamped, to a file. `--format json` prints the command result as JSON on stdout (the text goes to stderr) for scripts.
- **Exit codes.** `0` on success, `1` when a command failed or was refused, `130` when interrupted.

```bash
# Machine-readable result, text on stderr
python3 indigo_probe.py 192.168.1.19 9624 discover --format json > devices.json
python3 indigo_probe.py 192.168.1.19 9624 slew --lat=51.5 --lon=-0.12 --format json | jq .slew.altitude_deg
```

`--format json` cannot prompt, so give it everything on the command line (`--lat`, `--lon`, `--image-dir`, `--yes`).

## Safety features

- **Dry run by default.** `slew`, `focuser` and `capture` print the plan and the exact JSON messages and send nothing without `--execute`.
- **Typed confirmation** (`slew`, `focus`, `park`) before any physical movement, unless `--yes` is given.
- **Altitude limit:** real slews below 20° are refused unless `--force`.
- **Sun protection:** when the Sun is up, a real slew within 30° of it is refused unless `--allow-sun` (only use that when no optics are mounted).
- **Mechanical limits:** in `--ha` mode the declination must stay above 55° unless `--force`; the focuser refuses moves above `--max-steps` (default 1000) or outside its reported limits; captures longer than `--max-exposure` (default 10 s) are refused.
- **Park check:** a real slew is refused if the mount is parked or its park state is unknown.
- **Ctrl+C or Space aborts:** it sends `MOUNT_ABORT_MOTION`, `FOCUSER_ABORT_MOTION` or `AGENT_ABORT_PROCESS` depending on what is running.

## How it works

- **Protocol.** It speaks INDIGO's JSON protocol over TCP. Each message ends with a newline, incoming data is decoded incrementally (JSON objects and UTF-8 characters can be split across reads), and `def*Vector` / `set*Vector` messages feed a local property cache.
- **Keepalive.** INDIGO drops a silent client after about 5 seconds, so a keepalive is sent every 2 seconds, including while the script waits for keyboard input.
- **Role detection.** Devices are classified from their driver and their `DEVICE_INTERFACE` mask (mount, CCD, guide port, focuser, agent), with a name-based fallback. If detection picks the wrong device, override it with `--mount`, `--capture`, `--guider` or `--focuser "<exact name>"`.
- **Agents.** `connect` selects the devices in the Imager, Guider and Mount agents, and `slew --via agent` and `capture` go through them, so the script exercises the same code path as an application built on the agents. `slew --via mount` talks to the mount driver directly.
- **Astronomy.** Sidereal time, IAU 1976 precession (J2000 to the date), altitude/azimuth, a low-precision Sun position (about 0.01°), 24 h visibility windows, and the epoch actually sent (`MOUNT_EPOCH` decides for a direct mount slew). After arrival it prints the residual error in arcminutes, so you can check epoch handling and pointing; `--refine` re-sends the same target for a second, finer slew.
- **Accuracy note.** Nutation and aberration are not modeled. The results are good enough for pointing and sanity checks, but they are not ephemerides.

## Observing site

No coordinates are stored in the script. The latitude and longitude of your site are needed for altitude checks, visibility windows and the distance to the Sun, so the script asks for them **at launch** in interactive mode and for `slew` (other one-shot commands do not need them):

```text
Latitude  (degrees, + north / - south ; e.g. 51.5 or 51d30m) :
Longitude (degrees, + east / - west ; e.g. -0.12 or -0d7m) :
Altitude  (meters) [0] :
```

Nothing is saved: the values only live for the duration of the run. To skip the prompts, pass them on the command line:

```bash
python3 indigo_probe.py 192.168.1.19 9624 slew --lat=51.5 --lon=-0.12 --elev 60
```

Values may be decimal or sexagesimal (`51d30m`, `51:30:00`). Longitude is positive to the east. Elevation is optional and defaults to 0 m.

Times are displayed in your local time zone. Set the `INDIGO_TZ` environment variable (for example `Europe/Paris`) to use another one. On Windows, install `tzdata` (`pip install tzdata`) for named time zones.

## Options reference

Run `python3 indigo_probe.py --help` for the full list. Frequently used options:

| Option | Applies to | Meaning |
|---|---|---|
| `--execute` | slew, focuser, capture | Actually send the command |
| `--yes` | slew, focuser, park | Skip the typed confirmation |
| `--via {mount,agent}` | slew | Direct to the mount driver, or through the Mount Agent |
| `--epoch {auto,jnow,j2000}` | slew | Force the equinox of the coordinates sent |
| `--refine` | slew | Second slew with the same target after arrival |
| `--lat`, `--lon`, `--elev` | menu, slew | Observing site, instead of being prompted (use `--lon=-2.3` for negative values) |
| `--image-dir PATH` | capture | Image directory on the INDIGO server, used for the final check instead of being prompted |
| `--timeout N` | slew, park, focuser | Maximum wait in seconds (default 300) |
| `--select-wait N` | connect, slew | Maximum wait per agent selection (default 20 s) |
| `--frame {dark,light,bias,flat}` | capture | Frame type (default `dark`) |
| `--blob {url,never}` | capture | Ask the server for image URLs instead of pushing bytes |
| `-v` | all | Print every message sent |
| `--lang {fr,en}` | all | Interface language (default: `INDIGO_LANG`, then the system locale) |
| `--no-color` | all | Disable colors (`NO_COLOR` is honored too) |
| `-q`, `--quiet` | all | Reduced output |
| `--format {text,json}` | all | `json` prints the result as JSON on stdout, text on stderr |
| `--log FILE` | all | Also write the output, timestamped, to a file |

## Notes and limitations

- This is a diagnostic and validation tool, not an imaging sequencer.
- Real motion commands move physical hardware. Check cables, counterweights, clearance and your access to an emergency stop before using `--execute`.
- Property and item names follow the stock INDIGO drivers and agents. Other drivers may expose different names; the script prints what it finds so mismatches are easy to spot.
- The script was validated on one hardware setup. Expect to adjust role detection or agent selection for others.

## License

Add the license of your choice here.
