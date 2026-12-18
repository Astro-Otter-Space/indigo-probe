#!/usr/bin/env python3
"""indigo_probe - command-line probe for INDIGO astronomy servers.

Discover devices, connect hardware, unpark, slew, focus, capture and watch live properties,
either as one-shot commands or from an interactive menu. Python 3.9+, standard library only.
Motion commands are dry runs unless --execute is given. See README.md for the full documentation.

Examples (replace host and port with your server's):
  python3 indigo_probe.py 192.168.1.19 9624 discover
  python3 indigo_probe.py 192.168.1.19 9624 connect --select-first
  python3 indigo_probe.py 192.168.1.19 9624 slew --via agent --execute
  python3 indigo_probe.py 192.168.1.19 9624                  # interactive menu
  python3 indigo_probe.py 192.168.1.19 9624 watch            # live dashboard
  python3 indigo_probe.py 192.168.1.19 9624 discover --format json > devices.json

Protocol notes: every JSON message ends with "\\n"; INDIGO drops a silent client after about 5 s,
so a keepalive is sent every 2 s, including while waiting for keyboard input.

Observing site: no coordinates are stored in the script. Latitude and longitude (+ optional elevation)
are asked at launch in interactive mode and for `slew`, or given with --lat, --lon, --elev.
Time zone for displayed times: INDIGO_TZ (e.g. Europe/Paris), otherwise the local time zone.
Interface language: --lang fr|en, or INDIGO_LANG, otherwise guessed from the system locale.
"""
import argparse
import atexit
import codecs
import collections
import copy
import json
import locale
import math
import os
import queue
import re
import select
import shlex
import shutil
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

TARGETS = {
    "M42": {"ra": 5 + 35 / 60 + 17.3 / 3600, "dec": -(5 + 23 / 60 + 28 / 3600),
            "label_fr": "Grande nébuleuse d'Orion", "label_en": "Great Orion Nebula"},
    "POLARIS": {"ra": 2 + 31 / 60 + 49.09 / 3600, "dec": 89 + 15 / 60 + 50.8 / 3600,
                "label_fr": "Polaire (quasi au pôle : rotation minimale)",
                "label_en": "Polaris (almost at the pole: minimal rotation)"},
    "M31": {"ra": 0 + 42 / 60 + 44.3 / 3600, "dec": 41 + 16 / 60 + 9 / 3600,
            "label_fr": "Galaxie d'Andromède", "label_en": "Andromeda Galaxy"},
}
MIN_ALTITUDE = 20.0  # degrees: below it, a real slew is refused unless --force
SUN_MIN_SEPARATION = 30.0  # degrees: with the Sun up, a real slew closer than this is refused unless --allow-sun
HA_MIN_DEC = 55.0  # degrees: in --ha mode, minimum Dec (stay near the pole: tube / latitude screw limits)
KEEPALIVE_EVERY = 2.0
SLEW_START_GRACE = 8.0  # s: without any Busy state seen, a slew is judged finished (or ignored) after this delay
DEFAULT_PORT = 9624
SPINNER = "|/-\\"

# Observing site: NO default values. Asked at launch (interactive mode and slew) or given with --lat / --lon / --elev.
SITE = {"lat": None, "lon": None, "elev": 0.0, "tz": os.environ.get("INDIGO_TZ") or None}
# Values remembered from one command to the next during an interactive session
SESSION = {"image_dir": None}
# Run context, used to word hints ("run `unpark` (menu 3)" vs. a command line)
CTX = {"interactive": False, "host": None, "port": None}
# Machine-readable result of the command (printed with --format json)
RESULTS = {}


# ----------------------------------------------------------------------------------------------
# Language
# ----------------------------------------------------------------------------------------------
def detect_language(argv):
    """--lang on the command line, then INDIGO_LANG, then the system locale. Returns 'fr' or 'en'."""
    chosen = None
    for index, arg in enumerate(argv):
        if arg == "--lang" and index + 1 < len(argv):
            chosen = argv[index + 1]
        elif arg.startswith("--lang="):
            chosen = arg.split("=", 1)[1]
    if not chosen:
        chosen = os.environ.get("INDIGO_LANG")
    if not chosen:
        candidates = [os.environ.get(key) for key in ("LC_ALL", "LC_MESSAGES", "LANG")]
        try:
            locale.setlocale(locale.LC_ALL, "")
            candidates.append(locale.getlocale()[0])
        except Exception:
            pass
        chosen = next((value for value in candidates if value), "en")
    return "fr" if chosen.lower().startswith("fr") else "en"


UI_LANG = detect_language(sys.argv)


def T(fr, en):
    """Text in the interface language: both versions are written at the point of use."""
    return en if UI_LANG == "en" else fr


# ----------------------------------------------------------------------------------------------
# Output: colors, log, live status line, tables
# ----------------------------------------------------------------------------------------------
CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "blue": "34", "magenta": "35", "cyan": "36"}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STATE_COLORS = {"Ok": "green", "Busy": "yellow", "Alert": "red", "Idle": "dim"}


class Style:
    enabled = False  # colors


class Output:
    stream = sys.stdout
    ansi = False       # terminal understands cursor control (in-place lines, dashboard)
    quiet = False
    json_mode = False
    log = None         # log file handle
    live = False       # an in-place status line is currently displayed
    last_plain = 0.0
    last_log = 0.0


def c(text, *names):
    """Color `text` (no-op when colors are disabled)."""
    text = str(text)
    if not Style.enabled or not names:
        return text
    return "\x1b[" + ";".join(CODES[name] for name in names) + "m" + text + "\x1b[0m"


def strip_ansi(text):
    return ANSI_RE.sub("", str(text))


def visible_len(text):
    return len(strip_ansi(text))


def pad(text, width):
    return str(text) + " " * max(0, width - visible_len(text))


def cs(state):
    """Colored INDIGO property state."""
    color = STATE_COLORS.get(state)
    return c(state, color) if color else str(state)


def tag(ok):
    return c("OK", "green", "bold") if ok else c("KO", "red", "bold")


def _enable_windows_vt():
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))
    except Exception:
        return False


def setup_console(no_color=False, json_mode=False, quiet=False):
    Output.json_mode = json_mode
    Output.quiet = quiet
    Output.stream = sys.stderr if json_mode else sys.stdout
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # never crash on a console that cannot show a character
        except Exception:
            pass
    tty = bool(getattr(Output.stream, "isatty", lambda: False)())
    vt_ok = _enable_windows_vt() if (os.name == "nt" and tty) else True
    Output.ansi = tty and vt_ok and os.environ.get("TERM") != "dumb"
    Style.enabled = Output.ansi and not no_color and not os.environ.get("NO_COLOR")


def open_log(path):
    Output.log = open(path, "a", encoding="utf-8")
    atexit.register(Output.log.close)
    log_line(f"--- indigo_probe {' '.join(sys.argv[1:])}")


def log_line(text):
    if Output.log is None:
        return
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for line in strip_ansi(text).splitlines() or [""]:
        Output.log.write(f"{stamp}  {line}\n")
    Output.log.flush()


def clear_live():
    if Output.live:
        try:
            Output.stream.write("\r\x1b[K")
            Output.stream.flush()
        except Exception:
            pass
        Output.live = False


def say(message="", level="info", end="\n"):
    """Print a line. level: info | detail (hidden by --quiet) | warn | error. Always logged."""
    text = str(message)
    log_line(text)
    if level == "detail" and Output.quiet:
        return
    clear_live()
    if level == "warn":
        text = c(text, "yellow")
    elif level == "error":
        text = c(text, "red")
    Output.stream.write(text + end)
    Output.stream.flush()


def live_update(text, every=5.0):
    """In-place status line on a terminal; an occasional plain line otherwise (pipes, log files)."""
    now = time.monotonic()
    if Output.ansi and not Output.quiet:
        width = max(20, shutil.get_terminal_size((100, 24)).columns - 1)
        shown = text if visible_len(text) <= width else strip_ansi(text)[:width - 1] + "…"
        Output.stream.write("\r" + shown + "\x1b[K")
        Output.stream.flush()
        Output.live = True
    elif not Output.quiet and now - Output.last_plain >= every:
        Output.last_plain = now
        say(text)
        return
    if (Output.ansi or Output.quiet) and now - Output.last_log >= 2.0:
        Output.last_log = now
        log_line(text)


def section(title):
    say("\n" + c(f"=== {title} ===", "bold"))


def kv(label, value, width=11):
    say(c(f"{label:<{width}}", "bold") + f" {value}")


def render_table(headers, rows, indent=2):
    widths = [visible_len(h) for h in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], visible_len(cell))
    margin = " " * indent

    def line(cells):
        return margin + "  ".join(pad(cell, widths[index]) for index, cell in enumerate(cells)).rstrip()

    out = [c(line(headers), "bold"), margin + c("  ".join("-" * width for width in widths), "dim")]
    out += [line(row) for row in rows]
    return "\n".join(out)


def say_table(headers, rows):
    say(render_table(headers, rows))


def verdict(ok, text):
    """Final OK / KO line of a command; a KO also makes the one-shot exit code non-zero."""
    RESULTS["ok"] = RESULTS.get("ok", True) and bool(ok)
    say(f"{tag(ok)}  {text}")


def record(key, value):
    RESULTS[key] = value


def short(value):
    if isinstance(value, float):
        return f"{value:.6g}"
    text = str(value)
    return text if len(text) <= 40 else text[:39] + "…"


def kv_text(items, limit=8):
    parts = [f"{key}={short(value)}" for key, value in list(items.items())[:limit]]
    return ", ".join(parts) + (" …" if len(items) > limit else "")


# ----------------------------------------------------------------------------------------------
# Errors with an actionable hint
# ----------------------------------------------------------------------------------------------
class Fatal(Exception):
    """Blocking error of a command. `fix` = command to run first, `hint` = free-text advice.
    Interactive mode: back to the menu. Command line: message, then exit code 1."""

    def __init__(self, message, fix=None, hint=None):
        super().__init__(message)
        self.fix = fix
        self.hint = hint


class Cancelled(Exception):
    """The user refused a confirmation or typed 'annuler' / 'cancel' during a prompt."""


def fix_hint(command):
    if CTX["interactive"]:
        names = [name for name, _, _ in MENU]
        number = names.index(command) + 1 if command in names else "?"
        return T(f"→ Lance `{command}` (menu {number}), puis réessaie.", f"→ Run `{command}` (menu {number}), then try again.")
    extra = " --select-first" if command == "connect" else ""
    return T(f"→ Lance d'abord : python3 indigo_probe.py {CTX['host']} {CTX['port']} {command}{extra}",
             f"→ Run this first: python3 indigo_probe.py {CTX['host']} {CTX['port']} {command}{extra}")


def report_fatal(error):
    say(f"✗ {error}", "error")
    if error.fix:
        say(fix_hint(error.fix), "warn")
    elif error.hint:
        say(f"→ {error.hint}", "warn")
    RESULTS["ok"] = False
    RESULTS["error"] = str(error)


# ----------------------------------------------------------------------------------------------
# Keyboard: line input (history / completion), and the stop key during motions
# ----------------------------------------------------------------------------------------------
_READER = None
COMPLETIONS = []  # words proposed by Tab for the prompt being displayed


def _complete(text, state):
    matches = [word for word in COMPLETIONS if word.lower().startswith(text.lower())]
    return matches[state] if state < len(matches) else None


def setup_readline():
    """Line editing, history (in memory only, never written to disk) and Tab completion where available."""
    try:
        import readline
    except ImportError:
        return
    try:
        readline.set_completer(_complete)
        readline.set_completer_delims(" \t\n")
        if "libedit" in (readline.__doc__ or ""):
            readline.parse_and_bind("bind ^I rl_complete")
        else:
            readline.parse_and_bind("tab: complete")
    except Exception:
        pass


class _Reader(threading.Thread):
    """Reads one line at a time with input(), in a thread, so the main thread can keep the INDIGO keepalive going."""

    def __init__(self):
        super().__init__(daemon=True)
        self.requests = queue.Queue()
        self.lines = queue.Queue()
        self.pending = False
        self.eof = False

    def run(self):
        while True:
            prompt = self.requests.get()
            try:
                self.lines.put(input(prompt) + "\n")
            except EOFError:
                self.eof = True
                self.lines.put(None)
                return
            except Exception:
                self.lines.put("\n")


def ask(client, prompt, completions=None):
    """Read a line. With a client, the INDIGO keepalive keeps going while waiting (a silent client is dropped after 5 s)."""
    global _READER
    if Output.json_mode:
        raise Fatal(T("Saisie impossible avec --format json : donne --lat, --lon, --yes et les autres options en ligne de commande.",
                      "No prompts with --format json: pass --lat, --lon, --yes and the other options on the command line."))
    if _READER is None:
        _READER = _Reader()
        _READER.start()
    if _READER.eof:
        raise EOFError("stdin closed")
    COMPLETIONS[:] = completions or []
    clear_live()
    log_line(prompt.strip())
    if _READER.pending:  # an earlier input() is still waiting (after Ctrl+C): reuse it
        Output.stream.write(prompt)
        Output.stream.flush()
    else:
        _READER.pending = True
        _READER.requests.put(prompt)
    while True:
        if client is not None:
            client.pump(0.4)
        try:
            line = _READER.lines.get(timeout=0.01 if client is not None else 0.4)
        except queue.Empty:
            continue
        _READER.pending = False
        if line is None:
            raise EOFError("stdin closed")
        log_line(f"> {line.strip()}")
        return line


class KeyWatcher:
    """Non-blocking stop key (Space or q) while a motion is followed. Ctrl+C keeps working."""

    def __init__(self):
        self.armed = False
        self.fd = None
        self.saved = None

    def arm(self):
        if self.armed:
            return True
        try:
            if not sys.stdin.isatty() or (_READER is not None and _READER.pending):
                return False
            if os.name != "nt":
                import termios
                import tty
                self.fd = sys.stdin.fileno()
                self.saved = termios.tcgetattr(self.fd)
                tty.setcbreak(self.fd)  # no echo, no line buffering, signals still enabled
            self.armed = True
        except Exception:
            self.armed = False
        return self.armed

    def disarm(self):
        if not self.armed:
            return
        self.armed = False
        try:
            if os.name == "nt":
                import msvcrt
                while msvcrt.kbhit():
                    msvcrt.getwch()
            elif self.saved is not None:
                import termios
                termios.tcsetattr(self.fd, termios.TCSADRAIN, self.saved)
                termios.tcflush(self.fd, termios.TCIFLUSH)  # drop keys typed meanwhile
        except Exception:
            pass
        self.saved = None

    def check(self):
        """Raise KeyboardInterrupt when the stop key was pressed (the callers already handle Ctrl+C)."""
        if not self.armed:
            return
        try:
            if os.name == "nt":
                import msvcrt
                while msvcrt.kbhit():
                    if msvcrt.getwch() in (" ", "q", "Q"):
                        raise KeyboardInterrupt
            else:
                while select.select([self.fd], [], [], 0)[0]:
                    data = os.read(self.fd, 64)
                    if not data:
                        break
                    if any(key in data for key in (b" ", b"q", b"Q")):
                        raise KeyboardInterrupt
        except OSError:
            pass


KEYS = KeyWatcher()
atexit.register(KEYS.disarm)


class abort_keys:
    """`with abort_keys():` arms the stop key around a motion loop."""

    def __init__(self, hint=True):
        self.hint = hint

    def __enter__(self):
        if KEYS.arm() and self.hint:
            say(c(T("Espace ou Ctrl+C = arrêt immédiat.", "Press Space or Ctrl+C to stop immediately."), "dim"))
        return KEYS

    def __exit__(self, *exc):
        KEYS.disarm()
        return False


def stop_hint():
    return c(T("[espace = stop]", "[space = stop]"), "dim") if KEYS.armed else ""


# ----------------------------------------------------------------------------------------------
# INDIGO client
# ----------------------------------------------------------------------------------------------
class Client:
    def __init__(self, host, port, verbose=False):
        self.verbose = verbose
        self.sock = socket.create_connection((host, port), timeout=5)
        self.sock.setblocking(False)
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.json = json.JSONDecoder()
        self.buf = ""
        self.props = {}   # (device, name) -> {type, state, perm, rule, items}
        self.events = []  # (time, device, name, state, items) for every def/set received
        self.count = 0
        self.last_sent = time.monotonic()
        self.keepalive_target = None
        self.messages = []

    # -- sending / receiving
    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        self.sock.setblocking(True)
        self.sock.sendall(data)
        self.sock.setblocking(False)
        self.last_sent = time.monotonic()
        if self.verbose:
            say(c("   >> " + json.dumps(obj), "dim"))

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            KEYS.check()
            if time.monotonic() - self.last_sent >= KEEPALIVE_EVERY:
                self.send(self._keepalive())
            ready, _, _ = select.select([self.sock], [], [], 0.2)
            if not ready:
                continue
            try:
                chunk = self.sock.recv(65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise ConnectionError(T("le serveur INDIGO a fermé la connexion", "the INDIGO server closed the connection"))
            self._feed(self.decoder.decode(chunk))

    def _keepalive(self):
        if self.keepalive_target is None:
            for (device, name) in self.props:
                if name == "CONNECTION":
                    self.keepalive_target = device
                    break
        if self.keepalive_target is None:
            return {"getProperties": {"version": 512}}
        return {"getProperties": {"version": 512, "device": self.keepalive_target, "name": "CONNECTION"}}

    def _feed(self, text):
        self.buf += text
        while True:
            self.buf = self.buf.lstrip()
            if not self.buf:
                return
            try:
                message, end = self.json.raw_decode(self.buf)
            except json.JSONDecodeError:
                if len(self.buf) > 16_000_000:
                    raise RuntimeError(T("flux INDIGO illisible", "unreadable INDIGO stream"))
                return  # incomplete object: wait for the rest
            self.buf = self.buf[end:]
            self.count += 1
            self._apply(message)

    def _apply(self, message):
        for key, body in message.items():
            if not isinstance(body, dict):
                continue
            match = re.fullmatch(r"(def|set)(\w+)Vector", key)
            if match:
                kind, vtype = match.groups()
                pkey = (body.get("device"), body.get("name"))
                items = {}
                for item in body.get("items", []):
                    items[item["name"]] = item.get("value")
                current = self.props.get(pkey, {"items": {}, "state": "Idle"})
                merged = items if kind == "def" else {**current["items"], **items}
                self.props[pkey] = {
                    "type": vtype,
                    "state": body.get("state", current["state"]),
                    "perm": body.get("perm", current.get("perm")),
                    "rule": body.get("rule", current.get("rule")),
                    "items": merged,
                }
                self.events.append((time.time(), pkey[0], pkey[1], self.props[pkey]["state"], dict(items)))
            elif key == "delProperty":
                if body.get("name"):
                    self.props.pop((body.get("device"), body["name"]), None)
                else:
                    for pkey in [k for k in self.props if k[0] == body.get("device")]:
                        del self.props[pkey]
            elif key == "message":
                line = f"[message INDIGO] {body.get('device', '')}: {body.get('message', '')}"
                self.messages.append(line)
                say(c("  " + line, "cyan"))

    # -- waiting
    def wait_quiet(self, quiet=1.5, maxwait=20):
        end = time.monotonic() + maxwait
        last = self.count
        last_change = time.monotonic()
        while time.monotonic() < end:
            self.pump(0.25)
            if self.count != last:
                last, last_change = self.count, time.monotonic()
            elif time.monotonic() - last_change >= quiet:
                return

    def wait_until(self, predicate, timeout, label=None, status=None):
        """Wait until predicate() is true. With `label` (or a `status()` callable returning the text),
        a spinner line is refreshed in place (or an occasional plain line when not on a terminal)."""
        start = time.monotonic()
        end = start + timeout
        shown = False
        try:
            while time.monotonic() < end:
                if predicate():
                    return True
                self.pump(0.2)
                if label or status:
                    elapsed = time.monotonic() - start
                    spin = SPINNER[int(elapsed * 6) % len(SPINNER)]
                    text = status() if status else label
                    live_update(f"{spin} {text}  ({elapsed:.0f} s / {timeout:g} s max)")
                    shown = True
            return predicate()
        finally:
            if shown:
                clear_live()

    # -- access
    def devices(self):
        return sorted({d for (d, _) in self.props if d})

    def prop(self, device, name):
        return self.props.get((device, name))

    def names(self, device):
        return sorted(n for (d, n) in self.props if d == device)

    def set_switch(self, device, name, item):
        self.send({"newSwitchVector": {"device": device, "name": name, "items": [{"name": item, "value": True}]}})

    def set_numbers(self, device, name, values):
        self.send({"newNumberVector": {"device": device, "name": name,
                                       "items": [{"name": k, "value": v} for k, v in values.items()]}})


def fmt_items(prop, limit=6):
    items = prop["items"]
    if prop["type"] == "Switch":
        on = [k for k, v in items.items() if v is True]
        return "ON=" + (", ".join(on) if on else T("(aucun)", "(none)")) + f"  [{', '.join(items)}]"
    return kv_text(items, limit)


def find_item(prop, *needles):
    """First item whose name contains one of the patterns (case-insensitive)."""
    if not prop:
        return None
    for item in prop["items"]:
        if any(n.lower() in item.lower() for n in needles):
            return item
    return None


def item_on(prop):
    """Name of the first ON item of a switch property."""
    if not prop:
        return None
    return next((key for key, value in prop["items"].items() if value is True), None)


# ----------------------------------------------------------------------------------------------
# Roles
# ----------------------------------------------------------------------------------------------
def info_value(client, device, key):
    prop = client.prop(device, "INFO")
    return None if prop is None else prop["items"].get(key)


def classify(client, device):
    """Role of a device from its driver, then from its INDIGO interface mask (1 mount, 2 ccd, 4 guider, 8 focuser)."""
    if device == "Server":
        return "server"
    driver = info_value(client, device, "DEVICE_DRIVER") or ""
    if device.lower().endswith("agent") or str(driver).startswith("indigo_agent"):
        return "agent"
    try:
        interface = int(info_value(client, device, "DEVICE_INTERFACE") or 0)
    except (TypeError, ValueError):
        interface = 0
    if interface:
        if interface & 1:
            return "mount"
        if interface & 2:
            return "ccd"
        if interface & 4:
            return "guide-port"  # e.g. "Mount SynScan (guider)": guiding output, not a camera
        if interface & 8:
            return "focuser"
        return "aux"  # e.g. "Mount SynScan (aux)"
    lower = device.lower()
    if "mount" in lower or "synscan" in lower:
        return "mount"
    if any(k in lower for k in ("ccd", "camera", "asi", "rpi")):
        return "ccd"
    if "focus" in lower or "eaf" in lower:
        return "focuser"
    return "other"


def resolve_roles(client, args, verbose=True):
    by_kind = {}
    for device in client.devices():
        by_kind.setdefault(classify(client, device), []).append(device)

    ccds = by_kind.get("ccd", [])
    capture = args.capture
    guider = args.guider
    if not capture:
        capture = next((d for d in ccds if re.search(r"rpi|hq|imx|pi\b", d, re.I)), None)
    if not guider:
        guider = next((d for d in ccds if d != capture and re.search(r"120|guid", d, re.I)), None)
    if not capture and not guider and len(ccds) == 1:
        capture = ccds[0]

    roles = {
        "mount": args.mount or next(iter(by_kind.get("mount", [])), None),
        "capture": capture,
        "guider": guider,
        "focuser": args.focuser or next(iter(by_kind.get("focuser", [])), None),
    }
    if verbose:
        section(T("Rôles retenus", "Selected roles"))
        for role, device in roles.items():
            shown = device or c(T(f"(NON TROUVÉ : utilise --{role})", f"(NOT FOUND: use --{role})"), "yellow")
            say(f"  {role:8} -> {shown}")
        if by_kind.get("ccd"):
            say(c(T(f"  (caméras vues : {', '.join(by_kind['ccd'])})", f"  (cameras seen: {', '.join(by_kind['ccd'])})"), "dim"), "detail")
    return roles


def find_agent(client, keyword):
    return next((d for d in client.devices() if d.lower().endswith("agent") and keyword in d.lower()), None)


def snapshot(client):
    return {k: dict(v["items"]) for k, v in client.props.items()}


def get_tz():
    """Display time zone: INDIGO_TZ, else the local one. On Windows, named zones need the tzdata package."""
    global _TZ_WARNED
    if not SITE["tz"]:
        return datetime.now().astimezone().tzinfo
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(SITE["tz"])
    except Exception:
        if not _TZ_WARNED:
            say(T(f"   (fuseau {SITE['tz']} indisponible : `pip install tzdata` ; fuseau local utilisé à la place)",
                  f"   (time zone {SITE['tz']} unavailable: `pip install tzdata`; using the local time zone instead)"), "warn")
            _TZ_WARNED = True
        return datetime.now().astimezone().tzinfo


_TZ_WARNED = False


# ----------------------------------------------------------------------------------------------
# Commands: discover, connect, disconnect, stop
# ----------------------------------------------------------------------------------------------
def do_discover_quiet(client):
    client.send({"getProperties": {"version": 512}})
    client.wait_quiet()


def _connected(client, device):
    conn = client.prop(device, "CONNECTION") if device else None
    return bool(conn and conn["items"].get("CONNECTED") is True)


def do_discover(client, args):
    client.send({"getProperties": {"version": 512}})
    client.wait_quiet()
    devices = client.devices()
    section(T(f"Découverte : {len(devices)} device(s), {len(client.props)} propriété(s)",
              f"Discovery: {len(devices)} device(s), {len(client.props)} property(ies)"))
    rows, summary = [], []
    for device in devices:
        conn = client.prop(device, "CONNECTION")
        if conn is None:
            status, connected = c("?", "dim"), None
        elif conn["items"].get("CONNECTED"):
            status, connected = c(T("connecté", "connected"), "green"), True
        else:
            status, connected = c(T("déconnecté", "disconnected"), "dim"), False
        driver = info_value(client, device, "DRIVER_NAME") or info_value(client, device, "DEVICE_DRIVER")
        interface = info_value(client, device, "DEVICE_INTERFACE")
        role = classify(client, device)
        count = len(client.names(device))
        rows.append((device, role, status, "-" if interface is None else interface, driver or "-", count))
        summary.append({"name": device, "role": role, "connected": connected, "interface": interface,
                        "driver": driver, "properties": count})
    say_table((T("Device", "Device"), T("Rôle", "Role"), T("État", "Status"), "Interface", "Driver", "Props"), rows)
    record("devices", summary)

    if args.device and args.device not in devices:
        say(T(f"\nDevice « {args.device} » introuvable. Devices vus : {', '.join(devices)}",
              f"\nDevice \"{args.device}\" not found. Devices seen: {', '.join(devices)}"), "warn")
    for device in devices:
        names = client.names(device)
        if args.device == device or args.all:
            say("\n" + c(device, "bold"))
            for name in names:
                prop = client.prop(device, name)
                say(f"    {pad(name, 38)} {pad(prop['type'], 6)} {pad(cs(prop['state']), 5)} {fmt_items(prop, limit=12)}")
        else:
            say(c(f"  {device}: ", "bold") + (", ".join(names) if names else T("(aucune)", "(none)")), "detail")
    if args.json:
        dump = {f"{d}/{n}": v for (d, n), v in client.props.items()}
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(dump, handle, ensure_ascii=False, indent=1)
        say(T(f"\nJSON complet écrit dans {args.json}", f"\nFull JSON written to {args.json}"))


def do_connect(client, args):
    do_discover_quiet(client)
    roles = resolve_roles(client, args)
    agent_results = []
    if args.select_first and not args.no_agents:
        say(c(T("\n(--select-first : les agents sont renseignés AVANT la connexion des devices)",
                "\n(--select-first: the agents are filled in BEFORE the devices are connected)"), "dim"))
        agent_results += select_agents(client, roles, args)
    device_results = connect_devices(client, roles)
    if not args.select_first and not args.no_agents:
        agent_results += select_agents(client, roles, args)
    report_agents(client)
    failures = [r for r in device_results if r["ok"] is False] + [r for r in agent_results if not r["ok"]]
    record("connect", {"devices": device_results, "agents": agent_results})
    if failures:
        verdict(False, T(f"{len(failures)} étape(s) en échec", f"{len(failures)} step(s) failed"))
    else:
        verdict(True, T("Connexion terminée sans erreur", "Connection finished without errors"))
    return roles


def connect_devices(client, roles):
    before = snapshot(client)
    section(T("Connexion des devices", "Connecting devices"))
    rows, results = [], []
    for role in ("mount", "capture", "guider", "focuser"):
        device = roles[role]
        if not device:
            rows.append((role, "-", c(T("introuvable", "not found"), "yellow"), "-"))
            results.append({"role": role, "device": None, "ok": None})
            continue
        client.set_switch(device, "CONNECTION", "CONNECTED")

        def settled(d=device):
            conn_prop = client.prop(d, "CONNECTION")
            return bool(conn_prop) and (conn_prop["state"] == "Alert" or (conn_prop["state"] == "Ok" and conn_prop["items"].get("CONNECTED") is True))

        reached = client.wait_until(settled, 25, label=T(f"connexion de {role} ({device})", f"connecting {role} ({device})"))
        conn = client.prop(device, "CONNECTION")
        good = bool(reached and conn and conn["items"].get("CONNECTED") is True and conn["state"] == "Ok")
        rows.append((role, device, tag(good), cs(conn["state"]) if conn else "?"))
        results.append({"role": role, "device": device, "ok": good})
    say_table((T("Rôle", "Role"), "Device", T("Résultat", "Result"), T("État", "State")), rows)

    client.wait_quiet(quiet=2.5, maxwait=15)
    fresh_lines = []
    for device in client.devices():
        fresh = [n for n in client.names(device) if (device, n) not in before]
        if fresh:
            fresh_lines.append(f"- {device}: {', '.join(fresh)}")
    if fresh_lines:
        say(c(T("\nPropriétés apparues après la connexion :", "\nProperties that appeared after connecting:"), "dim"), "detail")
        for line in fresh_lines:
            say(c(line, "dim"), "detail")
    return results


def select_agents(client, roles, args):
    section(T("Sélection des devices dans les agents (comme le fait le handler)", "Selecting devices in the agents (as the handler does)"))
    plan = [
        ("imager", "FILTER_CCD_LIST", roles["capture"], False),
        ("imager", "FILTER_FOCUSER_LIST", roles["focuser"], False),
        ("guider", "FILTER_CCD_LIST", roles["guider"], False),
        ("guider", "FILTER_GUIDER_LIST", roles["mount"], True),
        ("mount", "FILTER_MOUNT_LIST", roles["mount"], False),
    ]
    rows, results, details = [], [], []
    for keyword, name, wanted, partial in plan:
        agent = find_agent(client, keyword)
        prop = client.prop(agent, name) if agent else None
        if not agent or not prop or not wanted:
            reason = (T("agent introuvable", "agent not found") if not agent else T("propriété absente", "property absent")
                      if not prop else T("pas de device à sélectionner", "no device to select"))
            rows.append((agent or f"{keyword} agent", name, wanted or "-", c("--", "dim"), "-", reason))
            continue
        item = wanted if wanted in prop["items"] else None
        if item is None and partial:
            item = next((i for i in prop["items"] if wanted.lower() in i.lower() and i != "NONE"), None)
        if item is None:
            rows.append((agent, name, wanted, tag(False), "-", T(f"absent des choix {list(prop['items'])}", f"not among the choices {list(prop['items'])}")))
            results.append({"agent": agent, "list": name, "device": wanted, "ok": False})
            continue
        now, history = select_in_agent(client, agent, name, item, args.select_wait)
        good = now is not None and now["items"].get(item) is True and now["state"] == "Ok"
        rows.append((agent, name, item, tag(good), cs(now["state"]) if now else "?",
                     " -> ".join(cs(h) for h in history) or T("(aucune transition)", "(no transition)")))
        results.append({"agent": agent, "list": name, "device": item, "ok": good})
        if not good and now:
            details.append(T(f"  {agent}/{name} : valeurs actuelles {fmt_items(now)}", f"  {agent}/{name}: current values {fmt_items(now)}"))
    say_table(("Agent", T("Liste", "List"), "Device", T("Résultat", "Result"), T("État", "State"), "Transitions"), rows)
    for line in details:
        say(line, "warn")
    return results


def report_agents(client):
    astrometry = find_agent(client, "astrometry")
    say(c(T("\nAgent d'astrométrie : ", "\nAstrometry agent: "), "bold") +
        (T(f"{astrometry} ({len(client.names(astrometry))} propriétés)", f"{astrometry} ({len(client.names(astrometry))} properties)")
         if astrometry else T("aucun device 'Astrometry Agent' vu", "no 'Astrometry Agent' device seen")), "detail")
    mount_agent = find_agent(client, "mount")
    if mount_agent:
        say(c(T("\nMount Agent après sélection :", "\nMount Agent after selection:"), "bold"), "detail")
        for name in ("AGENT_MOUNT_STATE", "AGENT_START_PROCESS", "GEOGRAPHIC_COORDINATES", "AGENT_SITE_DATA_SOURCE", "AGENT_MOUNT_EQUATORIAL_COORDINATES"):
            prop = client.prop(mount_agent, name)
            text = c(T("absente", "absent"), "yellow") if prop is None else f"{pad(cs(prop['state']), 5)} {fmt_items(prop, 8)}"
            say(f"  {pad(name, 36)} {text}", "detail")


AGENT_LISTS = ("FILTER_CCD_LIST", "FILTER_FOCUSER_LIST", "FILTER_GUIDER_LIST", "FILTER_MOUNT_LIST", "FILTER_WHEEL_LIST")


def do_disconnect(client, args):
    """Disconnect the devices (and, with --reset-agents, put the agents' lists back on NONE) to replay a test from cold."""
    do_discover_quiet(client)
    roles = resolve_roles(client, args)
    section(T("Déconnexion", "Disconnecting"))
    rows, failures = [], 0
    for role, device in roles.items():
        conn = client.prop(device, "CONNECTION") if device else None
        if not conn:
            continue
        client.set_switch(device, "CONNECTION", "DISCONNECTED")
        client.wait_until(lambda d=device: client.prop(d, "CONNECTION")["items"].get("DISCONNECTED") is True
                          and client.prop(d, "CONNECTION")["state"] in ("Ok", "Alert"), 20,
                          label=T(f"déconnexion de {role} ({device})", f"disconnecting {role} ({device})"))
        now = client.prop(device, "CONNECTION")
        good = now["items"].get("DISCONNECTED") is True
        failures += 0 if good else 1
        rows.append((role, device, tag(good), cs(now["state"])))
    if rows:
        say_table((T("Rôle", "Role"), "Device", T("Résultat", "Result"), T("État", "State")), rows)
    if args.reset_agents:
        section(T("Listes des agents remises sur NONE", "Agent lists reset to NONE"))
        reset_rows = []
        for agent in [d for d in client.devices() if classify(client, d) == "agent"]:
            for name in AGENT_LISTS:
                prop = client.prop(agent, name)
                if prop and prop["items"].get("NONE") is False:
                    now, history = select_in_agent(client, agent, name, "NONE", args.select_wait)
                    good = bool(now and now["items"].get("NONE") is True)
                    failures += 0 if good else 1
                    reset_rows.append((agent, name, tag(good), cs(now["state"]) if now else "?",
                                       " -> ".join(cs(h) for h in history) or T("(aucune transition)", "(no transition)")))
        if reset_rows:
            say_table(("Agent", T("Liste", "List"), T("Résultat", "Result"), T("État", "State"), "Transitions"), reset_rows)
        else:
            say(T("Rien à remettre : toutes les listes sont déjà sur NONE.", "Nothing to reset: every list is already on NONE."))
    verdict(failures == 0, T("Déconnexion terminée", "Disconnect finished") if failures == 0
            else T(f"{failures} étape(s) en échec", f"{failures} step(s) failed"))


def do_stop(client, args):
    """Abort the mount motion and switch tracking off."""
    do_discover_quiet(client)
    mount = mount_device(client, args)
    section(T(f"Arrêt de {mount}", f"Stopping {mount}"))
    abort = client.prop(mount, "MOUNT_ABORT_MOTION")
    item = find_item(abort, "ABORT")
    if item:
        client.set_switch(mount, "MOUNT_ABORT_MOTION", item)
        client.pump(1)
        say(T(f"MOUNT_ABORT_MOTION envoyé à {mount}", f"MOUNT_ABORT_MOTION sent to {mount}"))
    else:
        say(c(T("MOUNT_ABORT_MOTION absente", "MOUNT_ABORT_MOTION absent"), "yellow"))
    tracking_off = None
    tracking = client.prop(mount, "MOUNT_TRACKING")
    off = find_item(tracking, "OFF")
    if off:
        client.set_switch(mount, "MOUNT_TRACKING", off)
        client.wait_until(lambda: client.prop(mount, "MOUNT_TRACKING")["items"].get(off) is True, 8)
        tracking_off = client.prop(mount, "MOUNT_TRACKING")["items"].get(off) is True
        say(T(f"MOUNT_TRACKING après : {fmt_items(client.prop(mount, 'MOUNT_TRACKING'))}",
              f"MOUNT_TRACKING after: {fmt_items(client.prop(mount, 'MOUNT_TRACKING'))}"))
    else:
        say(c(T("MOUNT_TRACKING absente ou sans item OFF", "MOUNT_TRACKING absent or without an OFF item"), "yellow"))
    ok = bool(item) and tracking_off is not False
    record("stop", {"abort_sent": bool(item), "tracking_off": tracking_off})
    verdict(ok, T("Arrêt envoyé", "Stop sent") if ok else T("Arrêt incomplet", "Stop incomplete"))


def select_in_agent(client, agent, name, item, timeout):
    """Select `item` in an agent list and wait for the property to settle (Ok / Alert)."""
    start = len(client.events)
    client.set_switch(agent, name, item)

    def settled():
        prop = client.prop(agent, name)
        return bool(prop) and prop["items"].get(item) is True and prop["state"] in ("Ok", "Alert")

    client.wait_until(settled, timeout, label=T(f"sélection de {item} dans {agent}/{name}", f"selecting {item} in {agent}/{name}"))
    history = []
    for _, device, pname, state, _ in client.events[start:]:
        if (device, pname) == (agent, name) and (not history or history[-1] != state):
            history.append(state)
    return client.prop(agent, name), history


def mount_device(client, args):
    if args.mount:
        return args.mount
    for device in client.devices():
        if classify(client, device) == "mount":
            return device
    raise Fatal(T("Mount introuvable.", "Mount not found."), hint=T('utilise --mount "<nom exact>"', 'use --mount "<exact name>"'))


# ----------------------------------------------------------------------------------------------
# Park / unpark
# ----------------------------------------------------------------------------------------------
def park_items(prop):
    """(PARKED item, UNPARKED item) by exact name; falls back on the UNPARK prefix for unusual drivers.
    Never a substring search: "PARKED" is contained in "UNPARKED"."""
    parked = unparked = None
    for name in prop["items"]:
        upper = name.upper()
        if upper == "PARKED":
            parked = name
        elif upper == "UNPARKED":
            unparked = name
    if unparked is None:
        unparked = next((n for n in prop["items"] if n.upper().startswith("UNPARK")), None)
    if parked is None:
        parked = next((n for n in prop["items"] if "PARK" in n.upper() and not n.upper().startswith("UN")), None)
    return parked, unparked


def park_state(client, mount):
    prop = client.prop(mount, "MOUNT_PARK")
    if not prop:
        return None, None
    parked_item, _ = park_items(prop)
    parked = prop["items"].get(parked_item) if parked_item else None
    return parked, prop


def need_connected_mount(client, mount):
    if not _connected(client, mount):
        raise Fatal(T(f"{mount} n'est pas connecté.", f"{mount} is not connected."), fix="connect")


def do_unpark(client, args):
    do_discover_quiet(client)
    mount = mount_device(client, args)
    need_connected_mount(client, mount)
    parked, prop = park_state(client, mount)
    if prop is None:
        raise Fatal(T(f"{mount} : pas de propriété MOUNT_PARK.", f"{mount}: no MOUNT_PARK property."),
                    hint=T(f"propriétés vues : {', '.join(client.names(mount))}", f"properties seen: {', '.join(client.names(mount))}"))
    section(T("Déparcage", "Unparking"))
    say(T(f"MOUNT_PARK avant : {fmt_items(prop)} (état {cs(prop['state'])})", f"MOUNT_PARK before: {fmt_items(prop)} (state {cs(prop['state'])})"))
    if parked is False:
        verdict(True, T("Déjà déparquée, rien à faire.", "Already unparked, nothing to do."))
        record("park", {"parked": False})
        return
    _, item = park_items(prop)
    if item is None:
        raise Fatal(T(f"Aucun item UNPARKED dans MOUNT_PARK : {list(prop['items'])}", f"No UNPARKED item in MOUNT_PARK: {list(prop['items'])}"))
    client.set_switch(mount, "MOUNT_PARK", item)
    client.wait_until(lambda: client.prop(mount, "MOUNT_PARK")["state"] in ("Ok", "Alert")
                      and client.prop(mount, "MOUNT_PARK")["items"].get(item) is True, 30,
                      label=T("déparcage de la monture", "unparking the mount"))
    now = client.prop(mount, "MOUNT_PARK")
    ok = now["state"] == "Ok" and now["items"].get(item) is True
    say(T(f"MOUNT_PARK après : {fmt_items(now)} (état {cs(now['state'])})", f"MOUNT_PARK after: {fmt_items(now)} (state {cs(now['state'])})"))
    record("park", {"parked": False if ok else None})
    verdict(ok, T("Monture déparquée", "Mount unparked") if ok else T("Déparcage en échec", "Unparking failed"))


def do_park(client, args):
    """Park the mount (back to the driver's park position) and follow the end of the motion."""
    do_discover_quiet(client)
    mount = mount_device(client, args)
    need_connected_mount(client, mount)
    parked, prop = park_state(client, mount)
    if prop is None:
        raise Fatal(T(f"{mount} : pas de propriété MOUNT_PARK.", f"{mount}: no MOUNT_PARK property."),
                    hint=T(f"propriétés vues : {', '.join(client.names(mount))}", f"properties seen: {', '.join(client.names(mount))}"))
    section(T("Parcage", "Parking"))
    say(T(f"MOUNT_PARK avant : {fmt_items(prop)} (état {cs(prop['state'])})", f"MOUNT_PARK before: {fmt_items(prop)} (state {cs(prop['state'])})"))
    extra = [n for n in client.names(mount)
             if (n.startswith("MOUNT_PARK") and n != "MOUNT_PARK") or n in ("MOUNT_HOME", "MOUNT_EQUATORIAL_COORDINATES")]
    for name in extra:
        say(f"  {pad(name, 30)} {pad(cs(client.prop(mount, name)['state']), 5)} {fmt_items(client.prop(mount, name))}", "detail")
    item, _ = park_items(prop)
    if item is None:
        raise Fatal(T(f"Aucun item PARKED dans MOUNT_PARK : {list(prop['items'])}", f"No PARKED item in MOUNT_PARK: {list(prop['items'])}"))
    if not args.yes:
        say(c(T("\n/!\\ La monture va se déplacer vers sa position de parking : dégage la zone, tiens la caméra si elle n'est pas fixée.",
                "\n/!\\ The mount will move to its park position: clear the area, hold the camera if it is not fixed."), "yellow", "bold"))
        if ask(client, T("Tape 'park' pour continuer : ", "Type 'park' to continue: ")).strip() != "park":
            raise Cancelled()
    start = len(client.events)
    client.set_switch(mount, "MOUNT_PARK", item)
    watch = {(mount, "MOUNT_PARK"), (mount, "MOUNT_EQUATORIAL_COORDINATES")}
    agent = find_agent(client, "mount")
    if agent:
        watch |= {(agent, "AGENT_MOUNT_STATE"), (agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES")}
    index = start
    begin = time.monotonic()
    last_state = {}
    try:
        with abort_keys():
            while time.monotonic() - begin < args.timeout:
                client.pump(0.25)
                while index < len(client.events):
                    at, device, name, state, items = client.events[index]
                    index += 1
                    key = (device, name)
                    if key in watch and last_state.get(key) != state:
                        last_state[key] = state
                        say(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  {T('état', 'state')}={cs(state)}  {kv_text(items)}")
                elapsed = time.monotonic() - begin
                now = client.prop(mount, "MOUNT_PARK")
                eq = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES")
                where = ""
                if eq:
                    try:
                        where = f"RA {hms(float(eq['items'][find_item(eq, 'RA')]))}  Dec {float(eq['items'][find_item(eq, 'DEC')]):+.3f}°"
                    except (KeyError, TypeError, ValueError):
                        where = ""
                live_update(f"{T('Parcage', 'Parking')}  {cs(now['state'])}  {where}  t={elapsed:.0f}s  {stop_hint()}")
                if now["state"] in ("Ok", "Alert") and now["items"].get(item) is True and elapsed > 2:
                    break
    except KeyboardInterrupt:
        abort = find_item(client.prop(mount, "MOUNT_ABORT_MOTION"), "ABORT")
        if abort:
            client.set_switch(mount, "MOUNT_ABORT_MOTION", abort)
            client.pump(1)
        say(c(T("\nArrêt demandé : MOUNT_ABORT_MOTION envoyé.", "\nStop requested: MOUNT_ABORT_MOTION sent."), "yellow"))
    now = client.prop(mount, "MOUNT_PARK")
    ok = now["state"] == "Ok" and now["items"].get(item) is True
    say(T(f"MOUNT_PARK après : {fmt_items(now)} (état {cs(now['state'])})", f"MOUNT_PARK after: {fmt_items(now)} (state {cs(now['state'])})"))
    record("park", {"parked": True if ok else None})
    verdict(ok, T("Monture parquée", "Mount parked") if ok else T("Parcage non terminé", "Parking not finished"))


# ----------------------------------------------------------------------------------------------
# Astronomy
# ----------------------------------------------------------------------------------------------
def julian_date(moment):
    return moment.timestamp() / 86400.0 + 2440587.5


def sidereal_deg(jd, lon_deg):
    t = (jd - 2451545.0) / 36525.0
    gmst = 280.46061837 + 360.98564736629 * (jd - 2451545.0) + 0.000387933 * t * t - t ** 3 / 38710000.0
    return (gmst + lon_deg) % 360.0


def precess_to_date(ra_h, dec_d, jd):
    """J2000 -> equinox of the date (IAU 1976 precession)."""
    t = (jd - 2451545.0) / 36525.0
    zeta = math.radians((2306.2181 * t + 0.30188 * t * t + 0.017998 * t ** 3) / 3600)
    z = math.radians((2306.2181 * t + 1.09468 * t * t + 0.018203 * t ** 3) / 3600)
    theta = math.radians((2004.3109 * t - 0.42665 * t * t - 0.041833 * t ** 3) / 3600)
    a, d = math.radians(ra_h * 15), math.radians(dec_d)
    big_a = math.cos(d) * math.sin(a + zeta)
    big_b = math.cos(theta) * math.cos(d) * math.cos(a + zeta) - math.sin(theta) * math.sin(d)
    big_c = math.sin(theta) * math.cos(d) * math.cos(a + zeta) + math.cos(theta) * math.sin(d)
    return (math.degrees(math.atan2(big_a, big_b) + z) % 360) / 15, math.degrees(math.asin(big_c))


def alt_az(ra_h, dec_d, moment, lat, lon):
    lst = sidereal_deg(julian_date(moment), lon)
    h = math.radians(lst - ra_h * 15)
    phi, d = math.radians(lat), math.radians(dec_d)
    alt = math.asin(math.sin(phi) * math.sin(d) + math.cos(phi) * math.cos(d) * math.cos(h))
    az = math.atan2(math.sin(h), math.cos(h) * math.sin(phi) - math.tan(d) * math.cos(phi))
    return math.degrees(alt), (math.degrees(az) + 180) % 360


def sun_position(jd):
    """Sun (accuracy ~0.01 deg), equinox of the date: (RA in hours, Dec in degrees)."""
    n = jd - 2451545.0
    mean = math.radians((280.460 + 0.9856474 * n) % 360)
    anomaly = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = mean + math.radians(1.915) * math.sin(anomaly) + math.radians(0.020) * math.sin(2 * anomaly)
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.degrees(math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))) % 360 / 15
    dec = math.degrees(math.asin(math.sin(eps) * math.sin(lam)))
    return ra, dec


def hms(hours):
    """Decimal hours -> 05h35m17.3s (rounded to a tenth of a second, never showing 60.0s)."""
    tenths = round((hours % 24) * 36000) % 864000
    h, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{h:02d}h{m:02d}m{s / 10:04.1f}s"


def dms(degrees):
    """Decimal degrees -> +05°23′28.0″ (rounded to a tenth of an arcsecond, never showing 60.0″)."""
    sign = "-" if degrees < 0 else "+"
    tenths = round(abs(degrees) * 36000)
    d, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}°{m:02d}′{s / 10:04.1f}″"


def separation_arcmin(ra1, dec1, ra2, dec2):
    a1, a2, d1, d2 = math.radians(ra1 * 15), math.radians(ra2 * 15), math.radians(dec1), math.radians(dec2)
    c_ = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c_)))) * 60


def visibility_windows(ra_h, dec_d, start, tz):
    windows, current, best = [], None, (-90, None)
    for minute in range(0, 24 * 60, 10):
        moment = start + timedelta(minutes=minute)
        alt, _ = alt_az(ra_h, dec_d, moment, SITE["lat"], SITE["lon"])
        if alt > best[0]:
            best = (alt, moment)
        if alt >= MIN_ALTITUDE and current is None:
            current = moment
        if alt < MIN_ALTITUDE and current is not None:
            windows.append((current, moment))
            current = None
    if current is not None:
        windows.append((current, start + timedelta(hours=24)))

    def fmt(moment):
        return moment.astimezone(tz).strftime("%d/%m %H:%M")

    return [f"{fmt(a)} -> {fmt(b)}" for a, b in windows], best[0], best[1].astimezone(tz).strftime("%d/%m %H:%M")


def find_prop(client, device, *names):
    for name in names:
        prop = client.prop(device, name)
        if prop is not None:
            return name, prop
    return None, None


def pick_epoch(args, via, epoch_prop):
    """Equinox of the coordinates to send. On the mount, MOUNT_EPOCH decides (0 = JNow, 2000 = J2000)."""
    if args.epoch != "auto":
        return args.epoch, T("imposée par --epoch", "forced by --epoch")
    if via == "agent":
        return "j2000", T("agent : J2000 supposé (à vérifier avec l'écart final)", "agent: J2000 assumed (check with the final gap)")
    if epoch_prop:
        try:
            value = float(next(iter(epoch_prop["items"].values())))
        except (StopIteration, TypeError, ValueError):
            value = None
        if value == 0:
            return "jnow", "MOUNT_EPOCH = 0"
        if value is not None and value >= 1900:
            return "j2000", f"MOUNT_EPOCH = {value:g}"
    return "j2000", T("MOUNT_EPOCH illisible : J2000 par défaut", "MOUNT_EPOCH unreadable: J2000 by default")


def require_site():
    if SITE["lat"] is None or SITE["lon"] is None:
        raise Fatal(T("Latitude / longitude du site non définies.", "Site latitude / longitude not set."),
                    hint=T("relance avec --lat et --lon, ou sans action pour être interrogé.",
                           "run again with --lat and --lon, or without an action to be prompted."))


# ----------------------------------------------------------------------------------------------
# Slew
# ----------------------------------------------------------------------------------------------
def do_slew(client, args):
    require_site()
    do_discover_quiet(client)
    mount = mount_device(client, args)
    agent = find_agent(client, "mount")
    tz = get_tz()
    now = datetime.now(timezone.utc)
    jd = julian_date(now)
    if args.target == "NORD":
        # Circumpolar target, always high (day or night), near the pole: hour angle +0.5 h, Dec +70 deg
        target = {"ra": (sidereal_deg(jd, SITE["lon"]) / 15 - 0.5) % 24, "dec": 70.0,
                  "label": T("point circumpolaire calculé maintenant (HA +0,5 h, Dec +70°) : 20° de Dec depuis le pôle",
                             "circumpolar point computed now (HA +0.5 h, Dec +70°): 20° of Dec from the pole")}
    elif args.target == "UP":
        # Test point always high in the sky (day or night): hour angle +0.5 h, Dec +20 deg
        target = {"ra": (sidereal_deg(jd, SITE["lon"]) / 15 - 0.5) % 24, "dec": 20.0,
                  "label": T("point de test haut dans le ciel, calculé maintenant (HA +0,5 h, Dec +20°)",
                             "test point high in the sky, computed now (HA +0.5 h, Dec +20°)")}
    else:
        base = TARGETS[args.target]
        target = {"ra": base["ra"], "dec": base["dec"], "label": T(base["label_fr"], base["label_en"])}
    target_name = args.target
    if args.ha is not None:
        dec_ha = args.dec if args.dec is not None else 70.0
        target = {"ra": (sidereal_deg(jd, SITE["lon"]) / 15 - args.ha) % 24, "dec": dec_ha,
                  "label": T(f"angle horaire {args.ha:+g} h ({args.ha * 15:+.0f}° de rotation RA depuis le méridien), Dec {dec_ha:+g}°, calculé maintenant",
                             f"hour angle {args.ha:+g} h ({args.ha * 15:+.0f}° of RA rotation from the meridian), Dec {dec_ha:+g}°, computed now")}
        target_name = "HA"
    elif args.ra is not None and args.dec is not None:
        target = {"ra": args.ra, "dec": args.dec, "label": T("coordonnées fournies", "given coordinates")}
        target_name = "COORD"
    ra_now, dec_now = precess_to_date(target["ra"], target["dec"], jd)
    alt, az = alt_az(ra_now, dec_now, now, SITE["lat"], SITE["lon"])

    conn = client.prop(mount, "CONNECTION")
    connected = bool(conn and conn["items"].get("CONNECTED") is True)
    parked, _ = park_state(client, mount)
    geo_name, geo = find_prop(client, mount, "GEOGRAPHIC_COORDINATES", "MOUNT_GEOGRAPHIC_COORDINATES")
    onset = client.prop(mount, "MOUNT_ON_COORDINATES_SET")
    eq = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES")
    epoch_prop = client.prop(mount, "MOUNT_EPOCH")
    a_geo = client.prop(agent, "GEOGRAPHIC_COORDINATES") if agent else None
    a_eq = client.prop(agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES") if agent else None
    a_start = client.prop(agent, "AGENT_START_PROCESS") if agent else None
    a_list = client.prop(agent, "FILTER_MOUNT_LIST") if agent else None

    epoch, why = pick_epoch(args, args.via, epoch_prop)
    mount_epoch, _ = pick_epoch(argparse.Namespace(epoch="auto"), "mount", epoch_prop)

    def coords_for(epoch_name):
        """Target coordinates in the requested equinox, precession recomputed at the time of the call."""
        if epoch_name == "jnow":
            return precess_to_date(target["ra"], target["dec"], julian_date(datetime.now(timezone.utc)))
        return target["ra"], target["dec"]

    section(T(f"Slew vers {target_name} ({target['label']}), via {args.via}", f"Slew to {target_name} ({target['label']}), via {args.via}"))
    kv("Site", f"lat {SITE['lat']:.5f}  lon {SITE['lon']:.5f}  alt {SITE['elev']:.0f} m")
    kv(T("Maintenant", "Now"), f"{now.astimezone(tz):%d/%m/%Y %H:%M:%S} ({SITE['tz'] or T('heure locale', 'local time')})")
    kv("J2000", f"RA {hms(target['ra'])} ({target['ra']:.5f} h)  Dec {target['dec']:+.4f}°")
    kv("JNow", T(f"RA {hms(ra_now)} ({ra_now:.5f} h)  Dec {dec_now:+.4f}°   (précession ≈ {separation_arcmin(target['ra'], target['dec'], ra_now, dec_now):.0f}')",
                 f"RA {hms(ra_now)} ({ra_now:.5f} h)  Dec {dec_now:+.4f}°   (precession ≈ {separation_arcmin(target['ra'], target['dec'], ra_now, dec_now):.0f}')"))
    above = alt >= MIN_ALTITUDE
    verdict_alt = c(T("AU-DESSUS", "ABOVE") if above else T("trop bas / sous", "too low / below"), "green" if above else "red")
    kv("Position", T(f"altitude {alt:+.1f}°  azimut {az:.1f}°  -> {verdict_alt} l'horizon (seuil {MIN_ALTITUDE:.0f}°)",
                     f"altitude {alt:+.1f}°  azimuth {az:.1f}°  -> {verdict_alt} the horizon (limit {MIN_ALTITUDE:.0f}°)"))
    sun_ra, sun_dec = sun_position(jd)
    sun_alt, _ = alt_az(sun_ra, sun_dec, now, SITE["lat"], SITE["lon"])
    sun_sep = separation_arcmin(ra_now, dec_now, sun_ra, sun_dec) / 60
    sun_warning = c(T("   /!\\ SOLEIL SUR L'HORIZON : ne jamais pointer un tube près du Soleil",
                      "   /!\\ SUN ABOVE THE HORIZON: never point a tube near the Sun"), "red", "bold") if sun_alt > -6 else ""
    kv(T("Soleil", "Sun"), T(f"altitude {sun_alt:+.1f}°  ->  distance à la cible {sun_sep:.0f}°{sun_warning}",
                             f"altitude {sun_alt:+.1f}°  ->  distance to target {sun_sep:.0f}°{sun_warning}"))
    windows, best_alt, best_time = visibility_windows(ra_now, dec_now, now, tz)
    kv("Visible", T(f"(alt ≥ {MIN_ALTITUDE:.0f}°) dans les 24 h : {'; '.join(windows) if windows else 'jamais'}  (culmination ≈ {best_alt:.0f}° à {best_time})",
                    f"(alt ≥ {MIN_ALTITUDE:.0f}°) in the next 24 h: {'; '.join(windows) if windows else 'never'}  (culmination ≈ {best_alt:.0f}° at {best_time})"))
    kv(T("Époque", "Epoch"), T(f"envoyée : {epoch.upper()} ({why})", f"sent: {epoch.upper()} ({why})"))

    mount_line = (c(T("connectée", "connected"), "green") if connected else c(T("NON connectée", "NOT connected"), "red"))
    parked_text = parked if parked is not None else c(T("MOUNT_PARK absente", "MOUNT_PARK absent"), "yellow")
    say(c(T(f"\nMonture {mount} : ", f"\nMount {mount}: "), "bold") + mount_line + T(f", parquée={parked_text}", f", parked={parked_text}"))
    for label, prop in ((geo_name or "GEOGRAPHIC_COORDINATES", geo), ("MOUNT_ON_COORDINATES_SET", onset),
                        ("MOUNT_EQUATORIAL_COORDINATES", eq), ("MOUNT_EPOCH", epoch_prop)):
        text = c(T("absente", "absent"), "yellow") if prop is None else f"{cs(prop['state'])} {fmt_items(prop)}"
        say(f"  {label:34} {text}", "detail")
    if agent:
        say(c(f"Agent {agent} :", "bold"), "detail")
        for label, prop in (("FILTER_MOUNT_LIST", a_list), ("GEOGRAPHIC_COORDINATES", a_geo),
                            ("AGENT_MOUNT_EQUATORIAL_COORDINATES", a_eq), ("AGENT_START_PROCESS", a_start)):
            text = c(T("absente", "absent"), "yellow") if prop is None else f"{cs(prop['state'])} {fmt_items(prop, 12)}"
            say(f"  {label:34} {text}", "detail")

    site = {"LAT": SITE["lat"], "LONG": SITE["lon"], "ELEV": SITE["elev"]}

    def number_values(prop):
        return {find_item(prop, key): value for key, value in site.items() if find_item(prop, key)}

    def build_messages():
        """Messages to send; the JNow precession is recomputed at each call (useful for --refine)."""
        send_ra, send_dec = coords_for(epoch)
        built = []
        if args.via == "mount":
            if geo:
                built.append(("newNumberVector", mount, geo_name, number_values(geo)))
            track = find_item(onset, "TRACK")
            if track:
                built.append(("newSwitchVector", mount, "MOUNT_ON_COORDINATES_SET", {track: True}))
            if eq:
                built.append(("newNumberVector", mount, "MOUNT_EQUATORIAL_COORDINATES",
                              {find_item(eq, "RA"): round(send_ra, 6), find_item(eq, "DEC"): round(send_dec, 6)}))
        else:
            if a_geo:
                built.append(("newNumberVector", agent, "GEOGRAPHIC_COORDINATES", number_values(a_geo)))
            if a_eq:
                built.append(("newNumberVector", agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES",
                              {find_item(a_eq, "RA"): round(send_ra, 6), find_item(a_eq, "DEC"): round(send_dec, 6)}))
            slew_item = find_item(a_start, "SLEW")
            if slew_item:
                built.append(("newSwitchVector", agent, "AGENT_START_PROCESS", {slew_item: True}))
        return built

    def as_payload(message):
        kind, device, name, values = message
        return {kind: {"device": device, "name": name, "items": [{"name": k, "value": v} for k, v in values.items()]}}

    messages = build_messages()
    say(c(T("\nMessages qui seraient envoyés :", "\nMessages that would be sent:"), "bold"))
    for message in messages:
        say("  " + json.dumps(as_payload(message), ensure_ascii=False))
    if not messages:
        say(c(T("  (aucun : propriétés introuvables, la monture est-elle connectée ? l'agent a-t-il sa monture ?)",
                "  (none: properties not found, is the mount connected? does the agent have its mount?)"), "yellow"))
    plan = {"target": target_name, "ra_j2000_h": target["ra"], "dec_j2000_deg": target["dec"], "altitude_deg": round(alt, 2),
            "azimuth_deg": round(az, 2), "via": args.via, "epoch": epoch, "messages": [as_payload(m) for m in messages]}

    if not args.execute:
        record("slew", dict(plan, mode="dry-run"))
        say(c(T("\nSIMULATION : rien n'a été envoyé. Ajoute --execute pour le slew réel.",
                "\nDRY RUN: nothing was sent. Add --execute for the real slew."), "yellow", "bold"))
        return

    # -- real execution, with every safeguard
    if not connected:
        raise Fatal(T("Monture non connectée.", "Mount not connected."), fix="connect")
    if not eq or not messages:
        raise Fatal(T("Propriétés de la monture manquantes.", "Mount properties missing."), fix="connect")
    if parked is not False:
        raise Fatal(T("Monture parquée ou état de parking inconnu.", "Mount parked or park state unknown."), fix="unpark")
    if sun_alt > -6 and sun_sep < SUN_MIN_SEPARATION and not args.allow_sun:
        raise Fatal(T(f"Cible à {sun_sep:.0f}° du Soleil (< {SUN_MIN_SEPARATION:.0f}°) : refusé.", f"Target {sun_sep:.0f}° from the Sun (< {SUN_MIN_SEPARATION:.0f}°): refused."),
                    hint=T("--allow-sun uniquement si aucun instrument optique n'est monté.", "--allow-sun only if no optical instrument is mounted."))
    if args.ha is not None and target["dec"] < HA_MIN_DEC and not args.force:
        raise Fatal(T(f"Dec {target['dec']:+g}° < {HA_MIN_DEC:g}° : refusé en mode --ha (butées mécaniques possibles).",
                      f"Dec {target['dec']:+g}° < {HA_MIN_DEC:g}°: refused in --ha mode (possible mechanical limits)."),
                    hint=T("--force pour passer outre.", "--force to override."))
    if alt < MIN_ALTITUDE and not args.force:
        raise Fatal(T(f"Cible à {alt:.1f}° (< {MIN_ALTITUDE:.0f}°) : refusé.", f"Target at {alt:.1f}° (< {MIN_ALTITUDE:.0f}°): refused."),
                    hint=T("--force pour passer outre.", "--force to override."))
    if args.via == "agent":
        if not a_list or a_list["items"].get(mount) is not True:
            say(T(f"Le Mount Agent n'a pas sélectionné {mount} : tentative de sélection...", f"The Mount Agent has not selected {mount}: trying to select it..."), "warn")
            now_list, history = select_in_agent(client, agent, "FILTER_MOUNT_LIST", mount, args.select_wait)
            if not now_list or now_list["items"].get(mount) is not True:
                raise Fatal(T(f"Sélection impossible (transitions : {' -> '.join(history) or 'aucune'}) : slew via l'agent annulé.",
                              f"Selection impossible (transitions: {' -> '.join(history) or 'none'}): slew via the agent cancelled."), fix="connect")
    if not args.yes:
        say("\n" + c(T("/!\\ SLEW RÉEL", "/!\\ REAL SLEW"), "red", "bold") +
            f"  {target_name}  RA {hms(target['ra'])}  Dec {dms(target['dec'])}  alt {alt:+.0f}°  via {args.via}")
        say(c(T("Vérifie : câbles, contrepoids, dégagement autour de la monture, accès à l'arrêt d'urgence.",
                "Check: cables, counterweights, clearance around the mount, access to the emergency stop."), "yellow"))
        if ask(client, T("Tape 'slew' pour continuer : ", "Type 'slew' to continue: ")).strip() != "slew":
            raise Cancelled()

    watch = {(mount, "MOUNT_EQUATORIAL_COORDINATES"), (mount, "MOUNT_PARK")}
    if agent:
        watch |= {(agent, "AGENT_MOUNT_STATE"), (agent, "AGENT_START_PROCESS"), (agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES")}

    def agent_idle():
        """True if the Mount Agent does not report a slew in progress (or if there is no agent)."""
        state = client.prop(agent, "AGENT_MOUNT_STATE") if agent else None
        return not state or state["items"].get("SLEW") != "Busy"

    def run_once(msgs):
        """Send the messages, then wait for the mount's Busy -> Ok edge (and the end of the agent's SLEW).
        Without any Busy seen, the end is only accepted after SLEW_START_GRACE seconds."""
        start = len(client.events)
        for kind, device, name, values in msgs:
            if kind == "newNumberVector":
                client.set_numbers(device, name, values)
            else:
                for item in values:
                    client.set_switch(device, name, item)
            client.pump(0.5)

        seen_busy = False
        begin = time.monotonic()
        index = start
        exp_ra, exp_dec = coords_for(mount_epoch)
        last_state = {}
        while time.monotonic() - begin < args.timeout:
            client.pump(0.25)
            while index < len(client.events):
                at, device, name, state, items = client.events[index]
                index += 1
                key = (device, name)
                if key in watch and last_state.get(key) != state:
                    last_state[key] = state
                    say(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  {T('état', 'state')}={cs(state)}  {kv_text(items)}")
                if key == (agent, "AGENT_MOUNT_STATE") and items.get("SLEW") == "Busy":
                    seen_busy = True
                if key == (mount, "MOUNT_EQUATORIAL_COORDINATES"):
                    if state == "Busy":
                        seen_busy = True
                    elif state == "Alert":
                        say(c(T("  -> ALERT : le slew a échoué", "  -> ALERT: the slew failed"), "red", "bold"))
                        return False
            current = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES")
            elapsed = time.monotonic() - begin
            where = ""
            if current:
                try:
                    ra_c = float(current["items"][find_item(current, "RA")])
                    dec_c = float(current["items"][find_item(current, "DEC")])
                    where = f"RA {hms(ra_c)}  Dec {dec_c:+.3f}°  {T('écart', 'gap')} {separation_arcmin(exp_ra, exp_dec, ra_c, dec_c):.1f}'"
                except (KeyError, TypeError, ValueError):
                    where = ""
            live_update(f"Slew  {cs(current['state']) if current else '?'}  {where}  t={elapsed:.0f}s  {stop_hint()}")
            if current and current["state"] == "Ok" and agent_idle() and (seen_busy or elapsed > SLEW_START_GRACE):
                final = current["items"]
                ra_f, dec_f = final.get(find_item(eq, "RA")), final.get(find_item(eq, "DEC"))
                if not seen_busy:
                    say(c(T(f"  (aucun état Busy observé en {SLEW_START_GRACE:g} s : monture déjà sur la cible, ou ordre ignoré)",
                            f"  (no Busy state seen in {SLEW_START_GRACE:g} s: mount already on target, or order ignored)"), "yellow"))
                if ra_f is not None and dec_f is not None:
                    exp_ra2, exp_dec2 = coords_for(mount_epoch)
                    gap = separation_arcmin(exp_ra2, exp_dec2, float(ra_f), float(dec_f))
                    record("slew_gap_arcmin", round(gap, 2))
                    say(T(f"\nArrivé en {elapsed:.1f} s : RA {hms(float(ra_f))}  Dec {float(dec_f):+.4f}°  -> écart à la cible {gap:.1f}' (époque de la monture : {mount_epoch.upper()})",
                          f"\nArrived in {elapsed:.1f} s: RA {hms(float(ra_f))}  Dec {float(dec_f):+.4f}°  -> gap to target {gap:.1f}' (mount epoch: {mount_epoch.upper()})"))
                return True
        say(c(T("Délai dépassé sans fin de slew (état toujours Busy ?).", "Timeout without the end of the slew (state still Busy?)."), "red"))
        return False

    ok = False
    try:
        with abort_keys():
            ok = run_once(messages)
            if ok and args.refine:
                say(c(T("\n--- Slew de raffinement : mêmes coordonnées J2000 renvoyées (précession recalculée) ---",
                        "\n--- Refinement slew: same J2000 coordinates sent again (precession recomputed) ---"), "bold"))
                ok = run_once(build_messages())
    except KeyboardInterrupt:
        ok = False
        item = find_item(client.prop(mount, "MOUNT_ABORT_MOTION"), "ABORT")
        if item:
            client.set_switch(mount, "MOUNT_ABORT_MOTION", item)
            client.pump(1)
            say(c(T("\nInterrompu : MOUNT_ABORT_MOTION envoyé.", "\nInterrupted: MOUNT_ABORT_MOTION sent."), "yellow", "bold"))
        else:
            say(c(T("\nInterrompu, mais pas de MOUNT_ABORT_MOTION : utilise l'arrêt d'urgence matériel.",
                    "\nInterrupted, but no MOUNT_ABORT_MOTION: use the hardware emergency stop."), "red", "bold"))
    record("slew", dict(plan, mode="executed", ok=ok))
    verdict(ok, T("Slew terminé", "Slew finished") if ok else T("Slew interrompu ou en échec", "Slew interrupted or failed"))


# ----------------------------------------------------------------------------------------------
# Watch: live dashboard on a terminal, change log otherwise
# ----------------------------------------------------------------------------------------------
WATCH_NAMES = {
    "CONNECTION", "FILTER_MOUNT_LIST", "FILTER_CCD_LIST", "FILTER_GUIDER_LIST", "FILTER_FOCUSER_LIST",
    "AGENT_MOUNT_STATE", "AGENT_START_PROCESS", "AGENT_MOUNT_EQUATORIAL_COORDINATES",
    "AGENT_MOUNT_DISPLAY_COORDINATES_PROPERTY", "AGENT_IMAGER_STATS", "AGENT_GUIDER_STATS",
    "MOUNT_PARK", "MOUNT_STATE", "MOUNT_TRACKING", "MOUNT_EQUATORIAL_COORDINATES", "MOUNT_ON_COORDINATES_SET",
    "MOUNT_SIDE_OF_PIER", "GEOGRAPHIC_COORDINATES", "MOUNT_EPOCH",
}


def imager_progress(items):
    """Progress text from AGENT_IMAGER_STATS items (frame n/N, time left), when the agent provides them."""
    parts = []
    try:
        frame, frames = items.get("FRAME"), items.get("FRAMES")
        if frame is not None and frames is not None:
            parts.append(T(f"pose {float(frame):g}/{float(frames):g}", f"frame {float(frame):g}/{float(frames):g}"))
        exposure = items.get("EXPOSURE")
        if exposure is not None:
            parts.append(T(f"reste {float(exposure):.1f} s", f"{float(exposure):.1f} s left"))
    except (TypeError, ValueError):
        pass
    return "  ".join(parts)


def fit(text, width):
    return text if visible_len(text) <= width else strip_ansi(text)[:width - 1] + "…"


def dashboard_lines(client, args, recent, remaining):
    roles = resolve_roles(client, args, verbose=False)
    head = c(T(" Tableau de bord INDIGO", " INDIGO dashboard"), "bold") + c(f"   {CTX['host']}:{CTX['port']}   {datetime.now():%H:%M:%S}", "dim")
    lines = [head, ""]
    lines.append(c(T(" Matériel", " Hardware"), "bold", "cyan"))
    for role in ("mount", "capture", "guider", "focuser"):
        device = roles[role]
        if not device:
            lines.append(f"   {pad(role, 8)} {c('-', 'dim')}")
            continue
        status = c(T("connecté", "connected"), "green") if _connected(client, device) else c(T("déconnecté", "disconnected"), "dim")
        lines.append(f"   {pad(role, 8)} {pad(device, 30)} {status}")

    mount = roles["mount"]
    lines += ["", c(T(" Monture", " Mount"), "bold", "cyan")]
    if mount and _connected(client, mount):
        eq = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES")
        if eq:
            try:
                ra = float(eq["items"][find_item(eq, "RA")])
                dec = float(eq["items"][find_item(eq, "DEC")])
                lines.append(f"   RA {hms(ra)}   Dec {dms(dec)}   {cs(eq['state'])}")
            except (KeyError, TypeError, ValueError):
                lines.append(f"   {fmt_items(eq)}")
        parked, _ = park_state(client, mount)
        parked_text = c(T("parquée", "parked"), "yellow") if parked else (c(T("déparquée", "unparked"), "green") if parked is False else "?")
        tracking = item_on(client.prop(mount, "MOUNT_TRACKING"))
        pier = item_on(client.prop(mount, "MOUNT_SIDE_OF_PIER"))
        lines.append(f"   {parked_text}   {T('suivi', 'tracking')}: {tracking or '-'}   {T('côté pilier', 'pier side')}: {pier or '-'}")
        agent = find_agent(client, "mount")
        state = client.prop(agent, "AGENT_MOUNT_STATE") if agent else None
        if state:
            active = {k: v for k, v in state["items"].items() if v not in ("Idle", None)}
            lines.append(f"   {T('Mount Agent', 'Mount Agent')}: {kv_text(active) if active else 'Idle'}")
    else:
        lines.append(c(f"   {T('monture non connectée', 'mount not connected')}", "dim"))

    focuser = roles["focuser"]
    lines += ["", c(" Focuser", "bold", "cyan")]
    if focuser and _connected(client, focuser):
        position = client.prop(focuser, "FOCUSER_POSITION")
        temperature = client.prop(focuser, "FOCUSER_TEMPERATURE")
        text = f"   {T('position', 'position')} {short(position['items'].get('POSITION', '-'))}   {cs(position['state'])}" if position else "   -"
        item = find_item(temperature, "TEMP")
        if item:
            text += f"   {short(temperature['items'][item])} °C"
        lines.append(text)
    else:
        lines.append(c(f"   {T('focuser non connecté', 'focuser not connected')}", "dim"))

    camera = roles["capture"]
    lines += ["", c(T(" Imageur", " Imager"), "bold", "cyan")]
    imager = find_agent(client, "imager")
    process = client.prop(imager, "AGENT_START_PROCESS") if imager else None
    if camera and _connected(client, camera) and process:
        stats = client.prop(imager, "AGENT_IMAGER_STATS")
        progress = imager_progress(stats["items"]) if stats else ""
        lines.append(f"   {camera}   {T('traitement', 'process')} {cs(process['state'])}   {progress}")
    else:
        lines.append(c(f"   {T('caméra non connectée', 'camera not connected')}", "dim"))

    lines += ["", c(T(" Derniers événements", " Latest events"), "bold", "cyan")]
    lines += [f"   {line}" for line in recent] or [c("   -", "dim")]
    lines += ["", c(T(f" q / espace / Ctrl+C : quitter   (fin automatique dans {max(0, remaining):.0f} s)",
                       f" q / space / Ctrl+C: quit   (stops automatically in {max(0, remaining):.0f} s)"), "dim")]
    return lines


def do_watch(client, args):
    """Follow the properties a listener reads: run it while parking, unparking, slewing by hand..."""
    do_discover_quiet(client)
    if Output.ansi and not Output.json_mode and not Output.quiet:
        return watch_dashboard(client, args)
    return watch_log(client, args)


def watch_dashboard(client, args):
    recent = collections.deque(maxlen=8)
    out = Output.stream
    index = len(client.events)
    end = time.monotonic() + args.seconds
    last_draw = 0.0
    last_sig = {}
    out.write("\x1b[?1049h\x1b[2J\x1b[H\x1b[?25l")  # alternate screen, hidden cursor
    out.flush()
    try:
        with abort_keys(hint=False):
            while time.monotonic() < end:
                client.pump(0.2)
                changed = False
                while index < len(client.events):
                    at, device, name, state, items = client.events[index]
                    index += 1
                    if name not in WATCH_NAMES or device == "Server":
                        continue
                    sig = (state, json.dumps(items, sort_keys=True, default=str))
                    if last_sig.get((device, name)) == sig:
                        continue
                    last_sig[(device, name)] = sig
                    line = f"{datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  {cs(state)}  {kv_text(items, 4)}"
                    recent.append(line)
                    log_line(line)
                    changed = True
                now = time.monotonic()
                if changed or now - last_draw >= 0.5:
                    last_draw = now
                    size = shutil.get_terminal_size((100, 30))
                    lines = [fit(line, size.columns - 1) for line in dashboard_lines(client, args, recent, end - now)]
                    out.write("\x1b[H" + "".join(line + "\x1b[K\n" for line in lines) + "\x1b[J")
                    out.flush()
    except KeyboardInterrupt:
        pass
    finally:
        out.write("\x1b[?25h\x1b[?1049l")  # back to the normal screen
        out.flush()
        Output.live = False
    say(T("Suivi terminé.", "Watch finished."))


def watch_log(client, args):
    section(T("Valeurs actuelles", "Current values"))
    for (device, name), prop in sorted(client.props.items()):
        if name in WATCH_NAMES and device != "Server" and classify(client, device) in ("agent", "mount", "ccd"):
            say(f"  {pad(device + '.' + name, 50)} {pad(cs(prop['state']), 5)} {fmt_items(prop, 8)}")
    section(T(f"Changements pendant {args.seconds:g} s (Ctrl+C pour arrêter)", f"Changes during {args.seconds:g} s (Ctrl+C to stop)"))
    index = len(client.events)
    last = {}
    last_time = {}
    end = time.monotonic() + args.seconds
    try:
        while time.monotonic() < end:
            client.pump(0.25)
            while index < len(client.events):
                at, device, name, state, items = client.events[index]
                index += 1
                if name not in WATCH_NAMES or device == "Server":
                    continue
                key = (device, name)
                prop = client.props.get(key)
                signature = (state, json.dumps(items, sort_keys=True, default=str))
                if last.get(key) == signature:
                    continue
                if prop and prop["type"] == "Number" and time.monotonic() - last_time.get(key, 0) < 2.0:
                    continue
                last[key], last_time[key] = signature, time.monotonic()
                say(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  {T('état', 'state')}={cs(state)}  {kv_text(items)}")
    except KeyboardInterrupt:
        pass


# ----------------------------------------------------------------------------------------------
# Focuser
# ----------------------------------------------------------------------------------------------
def focuser_device(client, args):
    if args.focuser:
        return args.focuser
    for device in client.devices():
        if classify(client, device) == "focuser":
            return device
    raise Fatal(T("Focuser introuvable (branché avant le démarrage du serveur ?).", "Focuser not found (plugged in before the server started?)."),
                hint=T('utilise --focuser "<nom exact>"', 'use --focuser "<exact name>"'))


def focuser_position(client, focuser):
    prop = client.prop(focuser, "FOCUSER_POSITION")
    return None if not prop else prop["items"].get("POSITION")


def focuser_move(client, focuser, send, timeout):
    """Send a motion order, follow FOCUSER_POSITION and wait for the end. Returns (position, state, path)."""
    start = len(client.events)
    sent_at = time.monotonic()
    send()
    names = ("FOCUSER_POSITION", "FOCUSER_STEPS")

    def finished():
        states = [client.prop(focuser, n)["state"] for n in names if client.prop(focuser, n)]
        if "Alert" in states:
            return True
        return time.monotonic() - sent_at > 1.5 and bool(states) and all(st == "Ok" for st in states)

    def progress():
        position = client.prop(focuser, "FOCUSER_POSITION")
        where = short(position["items"].get("POSITION", "?")) if position else "?"
        return T(f"focuser : position {where} {stop_hint()}", f"focuser: position {where} {stop_hint()}")

    try:
        with abort_keys():
            client.wait_until(finished, timeout, status=progress)
    except KeyboardInterrupt:
        abort = client.prop(focuser, "FOCUSER_ABORT_MOTION")
        item = find_item(abort, "ABORT")
        if item:
            client.set_switch(focuser, "FOCUSER_ABORT_MOTION", item)
            client.pump(1)
        say(c(T("\nArrêt demandé : FOCUSER_ABORT_MOTION envoyé.", "\nStop requested: FOCUSER_ABORT_MOTION sent."), "yellow", "bold"))
    path = []
    last = 0.0
    for at, device, name, state, items in client.events[start:]:
        if device == focuser and name in names and (name != "FOCUSER_POSITION" or "POSITION" in items):
            if at - last >= 0.4 or state != "Busy":
                path.append((at, name, state, items))
                last = at
    final = client.prop(focuser, "FOCUSER_POSITION")
    return (final["items"].get("POSITION") if final else None), (final["state"] if final else "?"), path


def show_path(path):
    for at, name, st, items in path:
        say(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {pad(name, 17)} {T('état', 'state')}={cs(st)} {kv_text(items)}", "detail")


def do_focuser(client, args):
    """Read-only by default; with --move N (relative steps, > 0 outward) or --position N and --execute: real motion."""
    do_discover_quiet(client)
    focuser = focuser_device(client, args)
    if not _connected(client, focuser):
        raise Fatal(T(f"{focuser} n'est pas connecté.", f"{focuser} is not connected."), fix="connect")

    section(f"Focuser : {focuser}" if UI_LANG == "fr" else f"Focuser: {focuser}")
    rows = []
    for name in client.names(focuser):
        if name.startswith(("FOCUSER_", "X_")) or name in ("CONNECTION", "INFO"):
            prop = client.prop(focuser, name)
            rows.append((name, cs(prop["state"]), fmt_items(prop, 8)))
    say_table((T("Propriété", "Property"), T("État", "State"), T("Valeurs", "Values")), rows)
    agent = find_agent(client, "imager")
    if agent:
        agent_rows = []
        for name in client.names(agent):
            if "FOCUS" in name:
                prop = client.prop(agent, name)
                agent_rows.append((name, cs(prop["state"]), fmt_items(prop, 6)))
        if agent_rows:
            say(c(T(f"\nPropriétés de focus de {agent} :", f"\nFocus properties of {agent}:"), "bold"), "detail")
            if not Output.quiet:
                say_table((T("Propriété", "Property"), T("État", "State"), T("Valeurs", "Values")), agent_rows)

    if args.beep:
        # The driver names the property X_BEEP_ON_MOVE; the Imager Agent republishes it as FOCUSER_X_BEEP_ON_MOVE.
        beep_name = next((n for n in client.names(focuser) if n.endswith("BEEP_ON_MOVE")), None)
        beep = client.prop(focuser, beep_name) if beep_name else None
        item = next((k for k in beep["items"] if k.upper() == args.beep.upper()), None) if beep else None
        if item:
            client.set_switch(focuser, beep_name, item)
            client.wait_until(lambda: client.prop(focuser, beep_name)["items"].get(item) is True, 5)
            say(f"\n{beep_name} -> {fmt_items(client.prop(focuser, beep_name))}")
        else:
            say(T(f"\nPropriété de bip absente sur {focuser} (propriétés : {', '.join(client.names(focuser))}).",
                  f"\nBeep property absent on {focuser} (properties: {', '.join(client.names(focuser))})."), "warn")

    position = focuser_position(client, focuser)
    record("focuser", {"device": focuser, "position": position})
    if position is None:
        raise Fatal(T("Pas de FOCUSER_POSITION : mouvement impossible.", "No FOCUSER_POSITION: motion impossible."))
    if args.move is None and args.position is None:
        say(T(f"\nPosition actuelle : {position}.  Lecture seule : ajoute --move N (N>0 : vers l'extérieur, N<0 : vers l'intérieur) ou --position N, puis --execute.",
              f"\nCurrent position: {position}.  Read-only: add --move N (N>0: outward, N<0: inward) or --position N, then --execute."))
        return

    limits = client.prop(focuser, "FOCUSER_LIMITS")
    low = limits["items"].get("MIN_POSITION") if limits else None
    high = limits["items"].get("MAX_POSITION") if limits else None
    if args.position is not None:
        wanted = args.position
        expected = wanted - position
        label = T(f"vers la position {wanted:g}", f"to position {wanted:g}")
    else:
        wanted = None
        expected = args.move
        label = T(f"de {args.move:+g} pas ({'extérieur' if args.move > 0 else 'intérieur'})",
                  f"by {args.move:+g} steps ({'outward' if args.move > 0 else 'inward'})")
    if abs(expected) > args.max_steps:
        raise Fatal(T(f"Déplacement de {abs(expected):g} pas (> {args.max_steps:g}) : refusé.", f"Move of {abs(expected):g} steps (> {args.max_steps:g}): refused."),
                    hint=T("relève --max-steps pour l'autoriser.", "raise --max-steps to allow it."))
    target_position = wanted if wanted is not None else position + expected
    if (low is not None and target_position < low) or (high is not None and target_position > high):
        raise Fatal(T(f"Position visée {target_position:g} hors limites [{low}, {high}] : refusé.", f"Target position {target_position:g} outside limits [{low}, {high}]: refused."))
    say(T(f"\nMouvement {label} depuis {position:g} (position attendue ≈ {target_position:g}, selon le sens des pas).",
          f"\nMove {label} from {position:g} (expected position ≈ {target_position:g}, depending on the step direction)."))

    if not args.execute:
        record("focuser", {"device": focuser, "position": position, "mode": "dry-run", "target": target_position})
        say(c(T("SIMULATION : rien n'est envoyé. Ajoute --execute pour bouger réellement le focuser.",
                "DRY RUN: nothing is sent. Add --execute to really move the focuser."), "yellow", "bold"))
        return
    if not args.yes:
        say(c(T("/!\\ MOUVEMENT RÉEL du focuser : rien ne doit gêner (caméra, câbles, roue à filtres).",
                "/!\\ REAL focuser motion: nothing must be in the way (camera, cables, filter wheel)."), "red", "bold"))
        if ask(client, T("Tape 'focus' pour continuer : ", "Type 'focus' to continue: ")).strip() != "focus":
            raise Cancelled()

    def send_relative():
        direction = client.prop(focuser, "FOCUSER_DIRECTION")
        item = find_item(direction, "OUTWARD" if args.move > 0 else "INWARD")
        if not item:
            raise Fatal(T("FOCUSER_DIRECTION absente ou sans item MOVE_INWARD / MOVE_OUTWARD.", "FOCUSER_DIRECTION absent or without a MOVE_INWARD / MOVE_OUTWARD item."))
        client.set_switch(focuser, "FOCUSER_DIRECTION", item)
        client.pump(0.3)
        client.set_numbers(focuser, "FOCUSER_STEPS", {"STEPS": abs(args.move)})

    def send_absolute(destination):
        return lambda: client.set_numbers(focuser, "FOCUSER_POSITION", {"POSITION": destination})

    t0 = time.monotonic()
    final, state, path = focuser_move(client, focuser, send_absolute(wanted) if wanted is not None else send_relative, args.timeout)
    show_path(path)
    ok = state == "Ok"
    say(T(f"\nPosition : {position:g} -> {final} (état {cs(state)}, {time.monotonic() - t0:.1f} s)",
          f"\nPosition: {position:g} -> {final} (state {cs(state)}, {time.monotonic() - t0:.1f} s)"))
    moved = None
    if final is not None and wanted is None:
        moved = final - position
        gap = "" if abs(moved) == abs(args.move) else c(T("  /!\\ différent de la consigne", "  /!\\ differs from the request"), "yellow")
        sens = T("sens +", "direction +") if moved > 0 else T("sens −", "direction −") if moved < 0 else T("aucun mouvement", "no movement")
        say(T(f"Déplacement réel {moved:+g} pas pour {args.move:+g} demandés{gap}  ({sens} pour {'MOVE_OUTWARD' if args.move > 0 else 'MOVE_INWARD'})",
              f"Actual move {moved:+g} steps for {args.move:+g} requested{gap}  ({sens} for {'MOVE_OUTWARD' if args.move > 0 else 'MOVE_INWARD'})"))
    back_gap = None
    if args.back and final is not None and ok:
        say(T(f"\nRetour à la position initiale {position:g}...", f"\nBack to the starting position {position:g}..."))
        final2, state2, path2 = focuser_move(client, focuser, send_absolute(position), args.timeout)
        show_path(path2)
        back_gap = None if final2 is None else final2 - position
        say(T(f"Position après retour : {final2} (initiale {position:g}, écart {back_gap if back_gap is None else format(back_gap, '+g')}) -> jeu mécanique / backlash éventuel",
              f"Position after return: {final2} (initial {position:g}, gap {back_gap if back_gap is None else format(back_gap, '+g')}) -> possible mechanical play / backlash"))
        ok = ok and state2 == "Ok"
    record("focuser", {"device": focuser, "mode": "executed", "start": position, "end": final, "moved": moved, "backlash_steps": back_gap})
    verdict(ok, T("Focuser en position", "Focuser in position") if ok else T("Mouvement du focuser en échec", "Focuser motion failed"))


# ----------------------------------------------------------------------------------------------
# Capture (Imager Agent): same path as the SaaS (AGENT_IMAGER_BATCH, then AGENT_START_PROCESS EXPOSURE)
# ----------------------------------------------------------------------------------------------
FRAME_ITEMS = {"dark": "DARK", "light": "LIGHT", "bias": "BIAS", "flat": "FLAT"}


def capture_names(agent, camera, device, name):
    if device not in (agent, camera):
        return False
    return (name in ("AGENT_START_PROCESS", "AGENT_PAUSE_PROCESS", "AGENT_ABORT_PROCESS", "CCD_FRAME_TYPE")
            or name.startswith("AGENT_IMAGER") or "IMAGE" in name or "EXPOSURE" in name or "PREVIEW" in name)


def do_capture(client, args):
    """Dry run by default. With --execute: one batch of exposures through the Imager Agent, followed until the end."""
    do_discover_quiet(client)
    roles = resolve_roles(client, args, verbose=False)
    camera = roles["capture"]
    agent = find_agent(client, "imager")
    if not camera or not agent:
        raise Fatal(T("Caméra de capture ou Imager Agent introuvable.", "Capture camera or Imager Agent not found."),
                    hint=T('utilise --capture "<nom exact>".', 'use --capture "<exact name>".'))
    if not _connected(client, camera):
        raise Fatal(T(f"{camera} n'est pas connectée.", f"{camera} is not connected."), fix="connect")

    chosen = client.prop(agent, "FILTER_CCD_LIST")
    if not chosen or chosen["items"].get(camera) is not True:
        say(T(f"/!\\ {camera} n'est pas sélectionnée dans {agent}/FILTER_CCD_LIST : lance `connect --select-first` (sinon l'agent ne pose pas).",
              f"/!\\ {camera} is not selected in {agent}/FILTER_CCD_LIST: run `connect --select-first` (otherwise the agent will not expose)."), "warn")

    section(T(f"Capture : agent {agent}, caméra {camera}", f"Capture: agent {agent}, camera {camera}"))
    for device in (agent, camera):
        rows = []
        for name in client.names(device):
            if capture_names(agent, camera, device, name) or name.startswith("CCD_") or name.startswith("AGENT_WHEEL"):
                prop = client.prop(device, name)
                rows.append((name, prop["type"], cs(prop["state"]), fmt_items(prop, 8)))
        if rows and not Output.quiet:
            say(c(T(f"\nPropriétés de {device} liées à la capture :", f"\nCapture-related properties of {device}:"), "bold"))
            say_table((T("Propriété", "Property"), "Type", T("État", "State"), T("Valeurs", "Values")), rows)

    wheel = client.prop(agent, "AGENT_WHEEL_FILTER")
    say(T(f"\nAGENT_WHEEL_FILTER : {'absent' if not wheel else str(len(wheel['items'])) + ' filtre(s) ' + str(list(wheel['items']))}  (vide => le backend n'envoie pas de filtre)",
          f"\nAGENT_WHEEL_FILTER: {'absent' if not wheel else str(len(wheel['items'])) + ' filter(s) ' + str(list(wheel['items']))}  (empty => the backend sends no filter)"), "detail")

    frame_prop = None
    frame_device = None
    for device in (agent, camera):
        if client.prop(device, "CCD_FRAME_TYPE"):
            frame_prop, frame_device = client.prop(device, "CCD_FRAME_TYPE"), device
            break
    frame_item = find_item(frame_prop, FRAME_ITEMS[args.frame]) if frame_prop else None

    if args.exposure > args.max_exposure:
        raise Fatal(T(f"Pose de {args.exposure:g} s (> {args.max_exposure:g}) : refusée.", f"Exposure of {args.exposure:g} s (> {args.max_exposure:g}): refused."),
                    hint=T("relève --max-exposure pour l'autoriser.", "raise --max-exposure to allow it."))
    frame_text = (T(f"via {frame_device}/CCD_FRAME_TYPE {frame_item}", f"via {frame_device}/CCD_FRAME_TYPE {frame_item}") if frame_item
                  else T("CCD_FRAME_TYPE introuvable : type laissé tel quel", "CCD_FRAME_TYPE not found: frame type left as is"))
    say(c(T("\nPlan : ", "\nPlan: "), "bold") + T(
        f"{args.count} pose(s) de {args.exposure:g} s, type {args.frame} ({frame_text}), BLOB {'URL' if args.blob == 'url' else 'non demandé'}.",
        f"{args.count} exposure(s) of {args.exposure:g} s, type {args.frame} ({frame_text}), BLOB {'URL' if args.blob == 'url' else 'not requested'}."))
    if args.frame == "dark":
        say(T("Dark : bouchon sur le tube / la caméra (sinon l'image sera simplement un light).",
              "Dark: put the cap on the tube / camera (otherwise the image will simply be a light)."), "warn")
    plan = {"camera": camera, "agent": agent, "count": args.count, "exposure_s": args.exposure, "frame": args.frame}
    if not args.execute:
        record("capture", dict(plan, mode="dry-run"))
        say(c(T("SIMULATION : rien n'est envoyé. Ajoute --execute pour poser réellement.", "DRY RUN: nothing is sent. Add --execute to really expose."), "yellow", "bold"))
        return

    # Image folder on the INDIGO server: asked here, only used for the final check
    image_dir = args.image_dir
    if image_dir is None:
        if Output.json_mode:
            image_dir = ""
        else:
            image_dir = prompt(client, T("Dossier des images sur le serveur INDIGO (vérification finale ; vide ou '-' = aucune)",
                                         "Image folder on the INDIGO server (final check; empty or '-' = none)"),
                               SESSION["image_dir"]).strip().strip("\"'")
            if image_dir == "-":
                image_dir = ""
    SESSION["image_dir"] = image_dir or SESSION["image_dir"]

    if args.blob == "url":
        # URL mode: the server gives the image path instead of pushing the bytes through the JSON connection.
        client.send({"enableBLOB": {"device": agent, "name": "CCD_IMAGE", "value": "URL"}})
    if frame_item:
        client.set_switch(frame_device, "CCD_FRAME_TYPE", frame_item)
        client.pump(0.5)
    client.set_numbers(agent, "AGENT_IMAGER_BATCH", {"COUNT": args.count, "EXPOSURE": args.exposure, "DELAY": 0})
    client.pump(0.5)
    batch = client.prop(agent, "AGENT_IMAGER_BATCH")
    say(T(f"\nAGENT_IMAGER_BATCH après envoi : {cs(batch['state']) if batch else '?'} {fmt_items(batch) if batch else ''}",
          f"\nAGENT_IMAGER_BATCH after sending: {cs(batch['state']) if batch else '?'} {fmt_items(batch) if batch else ''}"), "detail")

    start = len(client.events)
    started = time.monotonic()
    client.set_switch(agent, "AGENT_START_PROCESS", "EXPOSURE")
    limit = args.count * (args.exposure + 15) + 60
    section(T(f"Suivi (max {limit:g} s)", f"Following (max {limit:g} s)"))

    index = start
    seen_busy = False
    done = False
    history = {}
    last_text = {}
    end = started + limit
    try:
        with abort_keys():
            while time.monotonic() < end and not done:
                client.pump(0.25)
                while index < len(client.events):
                    at, device, name, state, items = client.events[index]
                    index += 1
                    if not capture_names(agent, camera, device, name):
                        continue
                    key = (device, name)
                    hist = history.setdefault(key, [])
                    changed = not hist or hist[-1] != state
                    if changed:
                        hist.append(state)
                    text = kv_text(items, 6)
                    if len(text) > 160:
                        text = text[:160] + "…"
                    if changed or (state != "Busy" and last_text.get(key) != text):
                        last_text[key] = text
                        say(f"  +{time.monotonic() - started:5.1f}s  {pad(device + '.' + name, 40)} {T('état', 'state')}={cs(state)} {text}")
                    if key == (agent, "AGENT_START_PROCESS"):
                        if state == "Busy":
                            seen_busy = True
                        elif seen_busy and state in ("Ok", "Alert", "Idle"):
                            done = True
                stats = client.prop(agent, "AGENT_IMAGER_STATS")
                process = client.prop(agent, "AGENT_START_PROCESS")
                live_update(f"{T('Capture', 'Capture')}  {cs(process['state']) if process else '?'}  "
                            f"{imager_progress(stats['items']) if stats else ''}  t={time.monotonic() - started:.0f}s/{limit:g}s  {stop_hint()}")
    except KeyboardInterrupt:
        say(c(T("\nArrêt demandé : AGENT_ABORT_PROCESS envoyé.", "\nStop requested: AGENT_ABORT_PROCESS sent."), "yellow", "bold"))
        client.set_switch(agent, "AGENT_ABORT_PROCESS", "ABORT")
        client.pump(1)
    client.pump(2)  # let the last properties arrive (image, stats)

    section(T(f"Bilan ({time.monotonic() - started:.1f} s)", f"Summary ({time.monotonic() - started:.1f} s)"))
    rows = [(f"{device}.{name}", " -> ".join(cs(s) for s in states)) for (device, name), states in sorted(history.items())]
    if rows:
        say_table((T("Propriété", "Property"), T("Transitions d'état", "State transitions")), rows)
    for name in ("CCD_IMAGE", "CCD_IMAGE_FILE", "AGENT_IMAGER_STATS"):
        for device in (agent, camera):
            prop = client.prop(device, name)
            if prop:
                say(T(f"  dernière valeur {device}.{name} : {cs(prop['state'])} {fmt_items(prop, 10)}",
                      f"  last value {device}.{name}: {cs(prop['state'])} {fmt_items(prop, 10)}"), "detail")
    if image_dir:
        say(T(f"  Vérifie aussi sur le serveur INDIGO : ls -lt {shlex.quote(image_dir)} | head", f"  Also check on the INDIGO server: ls -lt {shlex.quote(image_dir)} | head"))
    alert = "Alert" in history.get((agent, "AGENT_START_PROCESS"), [])
    ok = done and not alert
    record("capture", dict(plan, mode="executed", finished=done, alert=alert, image_dir=image_dir or None))
    verdict(ok, T("Capture terminée", "Capture finished") if ok
            else T("Capture non terminée (timeout, arrêt ou Alert)", "Capture not finished (timeout, stop or Alert)"))


# ----------------------------------------------------------------------------------------------
# Input parsing and prompts
# ----------------------------------------------------------------------------------------------
def _sexagesimal(text):
    """'-05d23m28s', '-05:23:28', '-5.39', '05h35m17.3s' -> decimal value of the first unit (sign kept)."""
    clean = text.strip().replace("−", "-").replace(",", ".")
    sign = -1.0 if clean.startswith("-") else 1.0
    numbers = re.findall(r"\d+(?:\.\d+)?", clean)
    if not numbers or len(numbers) > 3:
        raise ValueError(T("format non reconnu", "unrecognized format"))
    parts = [float(n) for n in numbers] + [0.0] * (3 - len(numbers))
    if len(numbers) > 1 and (parts[1] >= 60 or parts[2] >= 60):
        raise ValueError(T("minutes et secondes doivent être inférieures à 60", "minutes and seconds must be below 60"))
    return sign * (parts[0] + parts[1] / 60 + parts[2] / 3600)


def parse_ra(text):
    """J2000 RA in decimal hours. 'h' or ':' = hours; 'd', '°' or 'deg' = degrees; otherwise decimal hours."""
    lower = text.strip().lower()
    if not lower:
        raise ValueError(T("saisie vide", "empty input"))
    in_degrees = bool(re.search(r"[°d]|deg", lower)) and "h" not in lower and ":" not in lower
    value = _sexagesimal(lower)
    hours = value / 15 if in_degrees else value
    if not 0 <= hours < 24:
        raise ValueError(T(f"RA = {hours:g} h : doit être entre 0 et 24 h", f"RA = {hours:g} h: must be between 0 and 24 h")
                         + ("" if in_degrees else T("  (en degrés, ajoute 'd' : 83.82d)", "  (for degrees, add 'd': 83.82d)")))
    return hours


def parse_dec(text):
    """J2000 Dec in decimal degrees, from -90 to +90."""
    if not text.strip():
        raise ValueError(T("saisie vide", "empty input"))
    value = _sexagesimal(text.lower())
    if not -90 <= value <= 90:
        raise ValueError(T(f"Dec = {value:g}° : doit être entre -90 et +90", f"Dec = {value:g}°: must be between -90 and +90"))
    return value


def parse_hour_angle(text):
    """Signed hour angle in decimal hours (or h:m:s): +0.5, -2, +1:30."""
    if not text.strip():
        raise ValueError(T("saisie vide", "empty input"))
    value = _sexagesimal(text.lower())
    if not -12 <= value <= 12:
        raise ValueError(T(f"{value:g} h : doit être entre -12 et +12", f"{value:g} h: must be between -12 and +12"))
    return value


def parse_latitude(text):
    """Site latitude in decimal degrees, from -90 (south) to +90 (north). Formats: 51.5, -33.5, 51d30m, 51:30:00."""
    if not text.strip():
        raise ValueError(T("saisie vide", "empty input"))
    value = _sexagesimal(text)
    if not -90 <= value <= 90:
        raise ValueError(T(f"latitude {value:g}° : doit être entre -90 et +90", f"latitude {value:g}°: must be between -90 and +90"))
    return value


def parse_longitude(text):
    """Site longitude in decimal degrees, + east, - west (0 to 360 accepted and brought back to -180..180)."""
    if not text.strip():
        raise ValueError(T("saisie vide", "empty input"))
    value = _sexagesimal(text)
    if 180 < value <= 360:
        value -= 360
    if not -180 <= value <= 180:
        raise ValueError(T(f"longitude {value:g}° : doit être entre -180 et +180 (+ à l'est, - à l'ouest)",
                           f"longitude {value:g}°: must be between -180 and +180 (+ east, - west)"))
    return value


def parse_elevation(text):
    """Site elevation in meters."""
    try:
        value = float(text.strip().replace(",", "."))
    except ValueError:
        raise ValueError(T("nombre attendu (mètres)", "number expected (meters)")) from None
    if not -500 <= value <= 9000:
        raise ValueError(T("altitude hors de -500..9000 m", "elevation outside -500..9000 m"))
    return value


def prompt(client, text, default=None, completions=None):
    """One input line. Enter = default value; 'annuler' / 'cancel' = back to the menu."""
    suffix = f" [{default}]" if default is not None else ""
    line = ask(client, c(f"{text}{suffix}", "bold") + " : ", completions).strip()
    if line.lower() in ("annuler", "cancel"):
        raise Cancelled()
    return line if line else (default if default is not None else "")


def prompt_parsed(client, text, parser, default=None, help_text=""):
    while True:
        raw = prompt(client, text, default)
        try:
            return parser(str(raw))
        except ValueError as error:
            say(f"   ✗ {error}" + (f"\n{help_text}" if help_text else ""), "error")


def prompt_choice(client, text, options, default):
    """options: list of (key, label). Accepts the key or the start of the label."""
    for key, label in options:
        say(f"  {c(f'{key:>2}', 'cyan', 'bold')}  {label}")
    keys = {key: key for key, _ in options}
    while True:
        raw = prompt(client, text, default).lower()
        if raw in keys:
            return keys[raw]
        matches = [key for key, label in options if label.lower().startswith(raw)] if raw else []
        if len(matches) == 1:
            return matches[0]
        say(T(f"   ✗ choix invalide : {', '.join(keys)}", f"   ✗ invalid choice: {', '.join(keys)}"), "error")


def prompt_yes(client, text, default=False):
    hint = T("O/n", "Y/n") if default else T("o/N", "y/N")
    while True:
        raw = ask(client, c(f"{text} [{hint}]", "bold") + " : ").strip().lower()
        if raw in ("annuler", "cancel"):
            raise Cancelled()
        if raw == "":
            return default
        if raw in ("o", "oui", "y", "yes"):
            return True
        if raw in ("n", "non", "no"):
            return False
        say(T("   ✗ réponds par o ou n", "   ✗ answer y or n"), "error")


def ask_site(client, args):
    """Fill in SITE: values of --lat / --lon / --elev when given, otherwise asked at launch."""
    if args.lat is not None:
        SITE["lat"] = parse_latitude(str(args.lat))
    if args.lon is not None:
        SITE["lon"] = parse_longitude(str(args.lon))
    if args.elev is not None:
        SITE["elev"] = parse_elevation(str(args.elev))
    asked = SITE["lat"] is None or SITE["lon"] is None
    if asked:
        say(T("\nSite d'observation (nécessaire aux calculs de hauteur, de visibilité et de distance au Soleil ; aucune valeur n'est mémorisée).",
              "\nObserving site (needed for altitude, visibility and Sun-distance computations; nothing is saved)."))
    if SITE["lat"] is None:
        SITE["lat"] = prompt_parsed(client, T("   Latitude  (degrés, + nord / - sud ; ex. 51.5 ou 51d30m)", "   Latitude  (degrees, + north / - south; e.g. 51.5 or 51d30m)"), parse_latitude)
    if SITE["lon"] is None:
        SITE["lon"] = prompt_parsed(client, T("   Longitude (degrés, + est / - ouest ; ex. -0.12 ou -0d7m)", "   Longitude (degrees, + east / - west; e.g. -0.12 or -0d7m)"), parse_longitude)
    if args.elev is None and asked:
        SITE["elev"] = prompt_parsed(client, T("   Altitude  (mètres)", "   Elevation (meters)"), parse_elevation, "0")
    say(T(f"Site retenu : latitude {SITE['lat']:+.5f}°  longitude {SITE['lon']:+.5f}°  altitude {SITE['elev']:g} m",
          f"Selected site: latitude {SITE['lat']:+.5f}°  longitude {SITE['lon']:+.5f}°  elevation {SITE['elev']:g} m"))


def ra_help():
    return T("""   RA (J2000, en HEURES) - formats acceptés :
        5.5881         heures décimales
        05h35m17.3s    heures, minutes, secondes
        05:35:17.3     idem avec « : »
        83.82d         en DEGRÉS (aussi 83.82° ), converti en heures
      entre 0 et 24 h. Exemple M42 : 05h35m17.3s""", """   RA (J2000, in HOURS) - accepted formats:
        5.5881         decimal hours
        05h35m17.3s    hours, minutes, seconds
        05:35:17.3     same with ":"
        83.82d         in DEGREES (also 83.82°), converted to hours
      between 0 and 24 h. M42 example: 05h35m17.3s""")


def dec_help():
    return T("""   Dec (J2000, en DEGRÉS) - formats acceptés :
        -5.3911        degrés décimaux (signe - pour le sud)
        -05d23m28s     degrés, minutes, secondes (aussi -05°23'28")
        -05:23:28      idem avec « : »
      entre -90 et +90. Exemple M42 : -05d23m28s""", """   Dec (J2000, in DEGREES) - accepted formats:
        -5.3911        decimal degrees (minus sign for south)
        -05d23m28s     degrees, minutes, seconds (also -05°23'28")
        -05:23:28      same with ":"
      between -90 and +90. M42 example: -05d23m28s""")


RA_SHORT = T("      exemples : 05h35m17.3s   5.5881   83.82d", "      examples: 05h35m17.3s   5.5881   83.82d")
DEC_SHORT = T("      exemples : -05d23m28s   -5.3911   +41:16:09", "      examples: -05d23m28s   -5.3911   +41:16:09")
HA_SHORT = T("      exemples : +0.5   -2   +1:30", "      examples: +0.5   -2   +1:30")


def ha_help():
    return T("""   Angle horaire en HEURES, signé (1 h = 15° de rotation RA) :
        +0.5   -2   +1:30
      positif = à l'ouest du méridien, négatif = à l'est.""", """   Hour angle in HOURS, signed (1 h = 15° of RA rotation):
        +0.5   -2   +1:30
      positive = west of the meridian, negative = east.""")


# ----------------------------------------------------------------------------------------------
# Interactive mode: several commands in a row, on ONE INDIGO connection
# ----------------------------------------------------------------------------------------------
ACTIONS = {"discover": do_discover, "connect": do_connect, "disconnect": do_disconnect, "unpark": do_unpark,
           "slew": do_slew, "watch": do_watch, "stop": do_stop, "focuser": do_focuser, "park": do_park,
           "capture": do_capture}

# List order = order of a normal session: find, connect, unpark, point, adjust, expose, then put away
MENU = [
    ("discover", "Lister les devices et leurs propriétés", "List the devices and their properties"),
    ("connect", "Connecter le matériel (agents renseignés AVANT, ordre validé sur le matériel)", "Connect the hardware (agents filled in BEFORE, order validated on hardware)"),
    ("unpark", "Déparquer la monture", "Unpark the mount"),
    ("slew", "Pointer la monture : coordonnées à saisir, ou cible connue", "Point the mount: type coordinates, or a known target"),
    ("focuser", "Lire ou déplacer le focuser", "Read or move the focuser"),
    ("capture", "Prendre des poses avec la caméra de capture", "Take exposures with the capture camera"),
    ("watch", "Suivre les propriétés en direct (tableau de bord)", "Follow properties live (dashboard)"),
    ("stop", "Arrêter la monture (abort du mouvement + suivi coupé)", "Stop the mount (abort motion + tracking off)"),
    ("park", "Parquer la monture (retour à la position de parking)", "Park the mount (back to the park position)"),
    ("disconnect", "Déconnecter le matériel", "Disconnect the hardware"),
]
QUIT_WORDS = {"0", "exit", "quit", "q"}
HELP_WORDS = {"?", "h", "help", "aide", "menu", "m"}


def wizard_discover(client, args):
    name = prompt(client, T("Détail des propriétés : nom exact d'un device, 'all', ou Entrée pour la liste seule",
                            "Property details: exact device name, 'all', or Enter for the list only"), "", completions=client.devices() + ["all"])
    args.device = None if name in ("", "all") else name
    args.all = name == "all"
    args.json = None


def wizard_connect(client, args):
    args.select_first = True   # validated order: agents first, devices afterwards
    args.no_agents = False
    say(c(T("Ordre : sélection des agents, puis connexion des devices (mesuré sur le matériel : l'inverse donne Alert).",
            "Order: agents selected first, then devices connected (measured on hardware: the opposite gives Alert)."), "dim"))


def wizard_disconnect(client, args):
    args.reset_agents = prompt_yes(client, T("Remettre aussi les listes des agents sur NONE (retour à froid)", "Also reset the agents' lists to NONE (cold state)"), False)


def wizard_watch(client, args):
    args.seconds = prompt_parsed(client, T("Durée du suivi en secondes", "Watch duration in seconds"), float, "60")


def wizard_slew(client, args):
    args.ra = args.dec = args.ha = None
    args.epoch = "auto"
    say(c(T("Cible du pointage :", "Pointing target:"), "bold"))
    choice = prompt_choice(client, T("Choix", "Choice"), [
        ("1", T("Coordonnées J2000 à saisir (RA / Dec)", "J2000 coordinates to type (RA / Dec)")),
        ("2", T("Objet connu (", "Known object (") + ", ".join(sorted(TARGETS)) + ")"),
        ("3", T("NORD : point circumpolaire calculé maintenant (angle horaire +0,5 h, Dec +70°) : peu de rotation",
                "NORD: circumpolar point computed now (hour angle +0.5 h, Dec +70°): little rotation")),
        ("4", T("UP : point haut dans le ciel calculé maintenant (angle horaire +0,5 h, Dec +20°)",
                "UP: point high in the sky computed now (hour angle +0.5 h, Dec +20°)")),
        ("5", T("Angle horaire + Dec (rotation RA relative au méridien, calculé maintenant)",
                "Hour angle + Dec (RA rotation relative to the meridian, computed now)")),
    ], SESSION.get("slew_choice", "1"))
    SESSION["slew_choice"] = choice

    if choice == "1":
        say(ra_help())
        args.ra = prompt_parsed(client, "   RA ", parse_ra, help_text=RA_SHORT)
        say(dec_help())
        args.dec = prompt_parsed(client, "   Dec", parse_dec, help_text=DEC_SHORT)
        say(f"   -> RA {hms(args.ra)} ({args.ra:.5f} h)   Dec {dms(args.dec)} ({args.dec:+.5f}°)   [J2000]")
    elif choice == "2":
        names = sorted(TARGETS)
        default = str(names.index(SESSION["target"]) + 1) if SESSION.get("target") in names else "1"
        picked = prompt_choice(client, T("Objet", "Object"), [(str(i + 1), n) for i, n in enumerate(names)], default)
        args.target = names[int(picked) - 1]
        SESSION["target"] = args.target
    elif choice == "3":
        args.target = "NORD"
    elif choice == "4":
        args.target = "UP"
    else:
        say(ha_help())
        args.ha = prompt_parsed(client, T("   Angle horaire", "   Hour angle"), parse_hour_angle, help_text=HA_SHORT)
        say(T(f"   Dec J2000 (défaut 70° : reste près du pôle ; minimum {HA_MIN_DEC:g}° sans --force)",
              f"   J2000 Dec (default 70°: stays near the pole; minimum {HA_MIN_DEC:g}° without --force)"))
        args.dec = prompt_parsed(client, "   Dec", parse_dec, "70", help_text=DEC_SHORT)

    say(c(T("Chemin d'envoi :", "Sending path:"), "bold"))
    default_via = "2" if SESSION.get("via") == "mount" else "1"
    picked_via = prompt_choice(client, T("Choix", "Choice"), [
        ("1", T("Mount Agent (le chemin du SaaS)", "Mount Agent (the SaaS path)")),
        ("2", T("Monture directement (driver)", "Mount directly (driver)"))], default_via)
    args.via = {"1": "agent", "2": "mount"}[picked_via]
    SESSION["via"] = args.via
    args.refine = prompt_yes(client, T("Slew de raffinement ensuite (mêmes coordonnées renvoyées : 2-7' -> moins de 0,2')",
                                       "Refinement slew afterwards (same coordinates sent again: 2-7' -> under 0.2')"), SESSION.get("refine", True))
    SESSION["refine"] = args.refine
    args.allow_sun = prompt_yes(client, T("Aucun instrument optique monté (autorise un pointage près du Soleil)", "No optical instrument mounted (allows pointing near the Sun)"), False)
    args.execute = False
    args.yes = False
    args.force = False
    args._plan = True


def wizard_focuser(client, args):
    args.move = args.position = None
    args.back = False
    choice = prompt_choice(client, T("Action", "Action"), [
        ("1", T("Lecture seule (position, limites)", "Read-only (position, limits)")),
        ("2", T("Déplacement relatif en pas (>0 vers l'extérieur, <0 vers l'intérieur)", "Relative move in steps (>0 outward, <0 inward)")),
        ("3", T("Position absolue (en pas)", "Absolute position (in steps)")),
    ], "1")
    if choice == "2":
        args.move = prompt_parsed(client, T("Nombre de pas (signé, ex. 500 ou -200)", "Number of steps (signed, e.g. 500 or -200)"), float)
    elif choice == "3":
        args.position = prompt_parsed(client, T("Position visée (pas)", "Target position (steps)"), float)
    if choice != "1":
        args.max_steps = prompt_parsed(client, T("Déplacement maximal accepté (pas)", "Maximum accepted move (steps)"), float, f"{args.max_steps:g}")
        args.back = prompt_yes(client, T("Revenir ensuite à la position de départ (mesure le jeu mécanique)", "Come back to the starting position afterwards (measures backlash)"), False)
    args.execute = False
    args.yes = False
    args._plan = choice != "1"


def wizard_capture(client, args):
    args.exposure = prompt_parsed(client, T("Durée d'une pose (secondes)", "Exposure time (seconds)"), float, f"{SESSION.get('exposure', args.exposure):g}")
    if args.exposure > args.max_exposure and prompt_yes(client, T(f"Pose de plus de {args.max_exposure:g} s : l'autoriser", f"Exposure longer than {args.max_exposure:g} s: allow it"), False):
        args.max_exposure = args.exposure
    SESSION["exposure"] = args.exposure
    args.count = int(prompt_parsed(client, T("Nombre de poses", "Number of exposures"), float, f"{SESSION.get('count', args.count)}"))
    SESSION["count"] = args.count
    frame_default = SESSION.get("frame", args.frame)[0]
    picked = prompt_choice(client, T("Type d'image", "Frame type"), [(k[0], k) for k in FRAME_ITEMS], frame_default)
    args.frame = next(k for k in FRAME_ITEMS if k.startswith(picked))
    SESSION["frame"] = args.frame
    if args.frame == "dark":
        say(c(T("   Dark : bouchon sur la caméra / le tube.", "   Dark: cap on the camera / tube."), "yellow"))
    args.execute = False
    args._plan = True


WIZARDS = {"discover": wizard_discover, "connect": wizard_connect, "disconnect": wizard_disconnect,
           "watch": wizard_watch, "slew": wizard_slew, "focuser": wizard_focuser, "capture": wizard_capture}


def status_line(client, args):
    roles = resolve_roles(client, args, verbose=False)
    parts = []
    for role in ("mount", "capture", "guider", "focuser"):
        device = roles[role]
        if not device:
            parts.append(f"{role}: " + c(T("introuvable", "not found"), "dim"))
            continue
        if _connected(client, device):
            text = c(T("connecté", "connected"), "green")
            if role == "mount":
                parked, _ = park_state(client, device)
                eq = client.prop(device, "MOUNT_EQUATORIAL_COORDINATES")
                text += ", " + c(T("parquée", "parked"), "yellow") if parked else (", " + T("déparquée", "unparked") if parked is False else "")
                if eq and eq["state"] == "Busy":
                    text += ", " + c(T("EN MOUVEMENT", "MOVING"), "red", "bold")
        else:
            text = c(T("déconnecté", "disconnected"), "dim")
        parts.append(f"{role}: {text}")
    return "  |  ".join(parts), roles


def suggested(client, roles):
    if not any(_connected(client, d) for d in roles.values() if d):
        return "connect"
    mount = roles["mount"]
    if mount and _connected(client, mount) and park_state(client, mount)[0] is True:
        return "unpark"
    return "slew"


def print_menu(client, args):
    status, roles = status_line(client, args)
    next_step = suggested(client, roles)
    width = min(shutil.get_terminal_size((100, 24)).columns, 110)
    say("\n" + c("=" * width, "dim"))
    say(c(T("État : ", "Status: "), "bold") + status)
    say(c("-" * width, "dim"))
    for number, (name, fr, en) in enumerate(MENU, 1):
        mark = c(T("   <-- étape suggérée", "   <-- suggested step"), "green", "bold") if name == next_step else ""
        say(f"  {c(f'{number:>2}', 'cyan', 'bold')}  {pad(c(name, 'bold'), 11)} {T(fr, en)}{mark}")
    say(f"  {c(' 0', 'cyan', 'bold')}  {pad(c('exit', 'bold'), 11)} " + T("Quitter le script   (Ctrl+C pendant une commande : retour au menu)", "Quit the script   (Ctrl+C during a command: back to the menu)"))
    say(c("=" * width, "dim"))


def mount_is_moving(client, args):
    roles = resolve_roles(client, args, verbose=False)
    mount = roles["mount"]
    eq = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES") if mount else None
    return mount, bool(eq and eq["state"] == "Busy")


def run_command(client, base_args, name):
    args = copy.copy(base_args)
    args._plan = False
    RESULTS.clear()
    try:
        if name in WIZARDS:
            WIZARDS[name](client, args)
        ACTIONS[name](client, args)
        # slew / focuser / capture: the first pass is a DRY RUN; sending for real is decided afterwards
        if getattr(args, "_plan", False) and not args.execute and RESULTS.get("ok", True):
            if prompt_yes(client, T("\nRelancer en RÉEL avec ces mêmes paramètres", "\nRun again FOR REAL with the same parameters"), False):
                args.execute = True
                ACTIONS[name](client, args)
    except Cancelled:
        say(T("Annulé.", "Cancelled."), "warn")
    except Fatal as stop:
        report_fatal(stop)
    except KeyboardInterrupt:
        say(T("\nInterrompu : retour au menu.", "\nInterrupted: back to the menu."), "warn")


def resolve_menu_choice(text):
    word = text.strip().lower()
    if word in QUIT_WORDS:
        return "exit"
    if word in HELP_WORDS or word == "":
        return "help"
    names = [name for name, _, _ in MENU]
    if word.isdigit() and 1 <= int(word) <= len(names):
        return names[int(word) - 1]
    if word in names:
        return word
    matches = [n for n in names if n.startswith(word)]
    return matches[0] if len(matches) == 1 else None


def interactive(client, base_args):
    CTX["interactive"] = True
    say(c(T("\nMode interactif : tape le numéro ou le nom d'une commande (Tab complète, ↑ rappelle l'historique). "
            "Dans une saisie : Entrée = valeur par défaut, 'annuler' = retour au menu.",
            "\nInteractive mode: type the number or the name of a command (Tab completes, ↑ recalls history). "
            "In a prompt: Enter = default value, 'cancel' = back to the menu."), "dim"))
    do_discover_quiet(client)
    last_interrupt = 0.0
    commands = [name for name, _, _ in MENU] + ["exit"]
    while True:
        print_menu(client, base_args)
        try:
            line = ask(client, c(T("\ncommande", "\ncommand"), "bold") + "> ", commands)
        except KeyboardInterrupt:
            if time.monotonic() - last_interrupt < 2.0:
                line = "exit"
            else:
                last_interrupt = time.monotonic()
                say(T("\n(Ctrl+C : tape 'exit' ou 0 pour quitter, ou Ctrl+C encore une fois)", "\n(Ctrl+C: type 'exit' or 0 to quit, or press Ctrl+C again)"), "warn")
                continue
        except EOFError:
            line = "exit"
        name = resolve_menu_choice(line)
        if name == "help":
            continue
        if name is None:
            word = line.strip().lower()
            close = [n for n, _, _ in MENU if n.startswith(word)] if word else []
            say(T(f"Commande {'ambiguë' if len(close) > 1 else 'inconnue'} : '{line.strip()}'{' (' + ', '.join(close) + ')' if len(close) > 1 else ''}. Numéro, nom complet, ou 'exit'.",
                  f"{'Ambiguous' if len(close) > 1 else 'Unknown'} command: '{line.strip()}'{' (' + ', '.join(close) + ')' if len(close) > 1 else ''}. Number, full name, or 'exit'."), "error")
            continue
        if name == "exit":
            mount, moving = mount_is_moving(client, base_args)
            if moving:
                say(c(T(f"/!\\ {mount} est encore en mouvement.", f"/!\\ {mount} is still moving."), "red", "bold"))
                try:
                    if prompt_yes(client, T("L'arrêter avant de quitter (MOUNT_ABORT_MOTION)", "Stop it before quitting (MOUNT_ABORT_MOTION)"), True):
                        abort = find_item(client.prop(mount, "MOUNT_ABORT_MOTION"), "ABORT")
                        if abort:
                            client.set_switch(mount, "MOUNT_ABORT_MOTION", abort)
                            client.pump(1)
                            say(T("MOUNT_ABORT_MOTION envoyé.", "MOUNT_ABORT_MOTION sent."))
                except (Cancelled, EOFError, KeyboardInterrupt):
                    pass
            say(T("Au revoir.", "Goodbye."))
            return
        say("\n" + c(f">>> {name}", "cyan", "bold"))
        run_command(client, base_args, name)
        say(c(T(f"\n--- {name} terminé ---", f"\n--- {name} done ---"), "dim"))


# ----------------------------------------------------------------------------------------------
# Server address
# ----------------------------------------------------------------------------------------------
def read_line(text):
    """Input before the connection exists (no INDIGO client yet, so no keepalive to send)."""
    return ask(None, text).strip()


def parse_endpoint(text, default_port):
    """'10.41.0.1', '10.41.0.1:9624' or 'host port' -> (host, port). Raises ValueError if invalid."""
    cleaned = text.strip()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    host, port = cleaned, None
    if ":" in cleaned and cleaned.count(":") == 1:
        host, port = cleaned.split(":")
    elif " " in cleaned:
        host, port = cleaned.split(None, 1)
    host = host.strip()
    if not host or re.search(r"[\s/]", host):
        raise ValueError(T("adresse invalide (exemples : 192.168.1.19, 10.41.0.1:9624, indigo.local)", "invalid address (examples: 192.168.1.19, 10.41.0.1:9624, indigo.local)"))
    if port is None or not str(port).strip():
        return host, default_port
    try:
        number = int(str(port).strip())
    except ValueError:
        raise ValueError(T(f"port '{port}' invalide : un nombre entre 1 et 65535", f"invalid port '{port}': a number between 1 and 65535")) from None
    if not 1 <= number <= 65535:
        raise ValueError(T(f"port {number} invalide : entre 1 et 65535", f"invalid port {number}: between 1 and 65535"))
    return host, number


def ask_endpoint(host=None, port=None, previous_port=None):
    """Ask for the INDIGO server address and port when missing. Enter on the port = the previous one, else 9624."""
    default_port = previous_port or port or DEFAULT_PORT
    while True:
        if host is None:
            text = read_line(c(T("Adresse du serveur INDIGO (IP ou nom, ex. 192.168.1.19 ; 'exit' pour quitter) : ",
                                 "INDIGO server address (IP or name, e.g. 192.168.1.19; 'exit' to quit): "), "bold"))
            if text.lower() in ("exit", "quit", "q", "0"):
                raise EOFError("abort")
            try:
                host, parsed_port = parse_endpoint(text, None)
            except ValueError as error:
                say(f"   ✗ {error}", "error")
                host = None
                continue
            if parsed_port is not None:   # "host:port" typed in one go
                port = parsed_port
        if port is None:
            text = read_line(c(T(f"Port du serveur INDIGO [{default_port}] : ", f"INDIGO server port [{default_port}]: "), "bold"))
            try:
                _, port = parse_endpoint(f"{host}:{text}" if text else host, default_port)
            except ValueError as error:
                say(f"   ✗ {error}", "error")
                continue
        return host, port


# ----------------------------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------------------------
def build_parser():
    parser = argparse.ArgumentParser(
        description=T("Sonde INDIGO (découverte, connexion, déparcage, slew, focuser, capture, suivi). Sans action : mode interactif.",
                      "INDIGO probe (discovery, connection, unpark, slew, focuser, capture, watch). Without an action: interactive mode."))
    parser.add_argument("host", nargs="?", help=T("adresse du serveur INDIGO ; absente : le script la demande", "INDIGO server address; if missing the script asks for it"))
    parser.add_argument("port", nargs="?", type=int, help=T("port du serveur INDIGO (défaut proposé : 9624) ; absent : le script le demande",
                                                            "INDIGO server port (suggested default: 9624); if missing the script asks for it"))
    parser.add_argument("action", nargs="?", default="menu",
                        choices=["menu", "discover", "connect", "disconnect", "unpark", "slew", "watch", "stop", "focuser", "park", "capture"],
                        help=T("sans action (ou 'menu') : mode interactif, plusieurs commandes à la suite", "no action (or 'menu'): interactive mode, several commands in a row"))
    out = parser.add_argument_group(T("affichage", "output"))
    out.add_argument("--lang", choices=["fr", "en"], help=T("langue de l'interface (défaut : INDIGO_LANG, sinon la langue du système)", "interface language (default: INDIGO_LANG, else the system language)"))
    out.add_argument("--no-color", action="store_true", help=T("désactive les couleurs (NO_COLOR est aussi respecté)", "disable colors (NO_COLOR is honored too)"))
    out.add_argument("-q", "--quiet", action="store_true", help=T("sortie réduite : étapes, erreurs et bilans seulement", "reduced output: steps, errors and summaries only"))
    out.add_argument("--format", choices=["text", "json"], default="text",
                     help=T("json : le résultat de la commande en JSON sur stdout, le texte passe sur stderr (pas de saisie interactive)",
                            "json: the command result as JSON on stdout, the text goes to stderr (no interactive prompts)"))
    out.add_argument("--log", metavar="FILE", help=T("écrit aussi la sortie, horodatée, dans ce fichier", "also write the output, timestamped, to this file"))
    out.add_argument("-v", "--verbose", action="store_true", help=T("affiche chaque message envoyé", "print every message sent"))
    parser.add_argument("--mount")
    parser.add_argument("--capture")
    parser.add_argument("--guider")
    parser.add_argument("--focuser")
    parser.add_argument("--device", help=T("discover : détaille toutes les propriétés de ce device", "discover: detail every property of this device"))
    parser.add_argument("--all", action="store_true", help=T("discover : détaille tous les devices (long)", "discover: detail every device (long)"))
    parser.add_argument("--json", metavar="FILE", help=T("discover : écrit toutes les propriétés dans ce fichier JSON", "discover: write every property to this JSON file"))
    parser.add_argument("--no-agents", action="store_true", help=T("connect : ne touche pas aux listes des agents", "connect: leave the agents' lists alone"))
    parser.add_argument("--select-first", action="store_true", help=T("connect : renseigne les agents AVANT de connecter les devices", "connect: fill in the agents BEFORE connecting the devices"))
    parser.add_argument("--reset-agents", action="store_true", help=T("disconnect : remet aussi les listes des agents sur NONE", "disconnect: also reset the agents' lists to NONE"))
    parser.add_argument("--select-wait", type=float, default=20, help=T("connect/slew : attente max (s) de chaque sélection dans un agent", "connect/slew: max wait (s) for each selection in an agent"))
    parser.add_argument("--target", choices=sorted(TARGETS) + ["UP", "NORD"], default="M42",
                        help=T("slew : M42, M31, POLARIS (rotation minimale), NORD (Dec +70°, test de jour, rotation modérée) ou UP (Dec +20°, grand déplacement)",
                               "slew: M42, M31, POLARIS (minimal rotation), NORD (Dec +70°, daytime test, moderate rotation) or UP (Dec +20°, large move)"))
    parser.add_argument("--ra", type=float, help=T("slew : RA J2000 en heures décimales (avec --dec)", "slew: J2000 RA in decimal hours (with --dec)"))
    parser.add_argument("--dec", type=float, help=T("slew : Dec J2000 en degrés (avec --ra)", "slew: J2000 Dec in degrees (with --ra)"))
    parser.add_argument("--ha", type=float, help=T("slew : angle horaire visé en heures (+ = ouest du méridien, 1 h = 15° de rotation RA), avec --dec (70 par défaut, minimum 55)",
                                                   "slew: target hour angle in hours (+ = west of the meridian, 1 h = 15° of RA rotation), with --dec (70 by default, minimum 55)"))
    parser.add_argument("--refine", action="store_true", help=T("slew : renvoie une seconde fois les mêmes coordonnées après l'arrivée", "slew: send the same coordinates a second time after arrival"))
    parser.add_argument("--max-steps", type=float, default=1000, help=T("focuser : déplacement maximal accepté en pas (défaut 1000)", "focuser: maximum accepted move in steps (default 1000)"))
    parser.add_argument("--epoch", choices=["auto", "jnow", "j2000"], default="auto", help=T("slew : équinoxe envoyé (auto = MOUNT_EPOCH de la monture)", "slew: equinox sent (auto = the mount's MOUNT_EPOCH)"))
    parser.add_argument("--via", choices=["mount", "agent"], default="mount", help=T("slew : directement sur la monture, ou via le Mount Agent (chemin du SaaS)", "slew: directly on the mount, or via the Mount Agent (the SaaS path)"))
    parser.add_argument("--execute", action="store_true", help=T("slew / focuser / capture : envoie réellement l'ordre", "slew / focuser / capture: really send the order"))
    parser.add_argument("--move", type=float, help=T("focuser : déplacement relatif en pas (>0 extérieur, <0 intérieur) ; utiliser --move=-200", "focuser: relative move in steps (>0 outward, <0 inward); use --move=-200"))
    parser.add_argument("--position", type=float, help=T("focuser : position absolue visée", "focuser: target absolute position"))
    parser.add_argument("--beep", choices=["on", "off"], help=T("focuser : active/désactive le bip de l'EAF pendant les mouvements", "focuser: turn the EAF beep on/off during moves"))
    parser.add_argument("--back", action="store_true", help=T("focuser : revient ensuite à la position initiale (mesure le jeu mécanique)", "focuser: come back to the starting position afterwards (measures backlash)"))
    parser.add_argument("--exposure", type=float, default=2.0, help=T("capture : durée d'une pose en secondes (défaut 2)", "capture: exposure time in seconds (default 2)"))
    parser.add_argument("--count", type=int, default=1, help=T("capture : nombre de poses (défaut 1)", "capture: number of exposures (default 1)"))
    parser.add_argument("--frame", choices=sorted(FRAME_ITEMS), default="dark", help=T("capture : type d'image (défaut dark : bouchon sur la caméra)", "capture: frame type (default dark: cap on the camera)"))
    parser.add_argument("--max-exposure", type=float, default=10.0, help=T("capture : pose maximale acceptée en secondes (défaut 10)", "capture: maximum accepted exposure in seconds (default 10)"))
    parser.add_argument("--blob", choices=["url", "never"], default="url", help=T("capture : url = demande le chemin de l'image (défaut), never = ne demande rien", "capture: url = ask for the image path (default), never = ask for nothing"))
    parser.add_argument("--allow-sun", action="store_true", help=T("slew : autorise une cible proche du Soleil (aucune optique montée)", "slew: allow a target near the Sun (no optics mounted)"))
    parser.add_argument("--force", action="store_true", help=T("slew : ignore le seuil d'altitude", "slew: ignore the altitude limit"))
    parser.add_argument("--yes", action="store_true", help=T("slew / focuser / park : pas de confirmation interactive", "slew / focuser / park: no interactive confirmation"))
    parser.add_argument("--timeout", type=float, default=300, help=T("slew / park / focuser : durée max d'attente (s)", "slew / park / focuser: max wait (s)"))
    parser.add_argument("--seconds", type=float, default=30, help=T("watch : durée du suivi (s)", "watch: duration (s)"))
    parser.add_argument("--lat", type=float, help=T("latitude du site en degrés (+ nord) ; sinon demandée (mode interactif, slew)", "site latitude in degrees (+ north); otherwise asked (interactive mode, slew)"))
    parser.add_argument("--lon", type=float, help=T("longitude du site en degrés (+ est) ; sinon demandée (mode interactif, slew)", "site longitude in degrees (+ east); otherwise asked (interactive mode, slew)"))
    parser.add_argument("--elev", type=float, help=T("altitude du site en mètres (défaut 0)", "site elevation in meters (default 0)"))
    parser.add_argument("--image-dir", help=T("capture : dossier des images côté serveur INDIGO (pour la vérification finale) ; sinon demandé", "capture: image folder on the INDIGO server (for the final check); otherwise asked"))
    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    json_mode = args.format == "json"
    setup_console(no_color=args.no_color, json_mode=json_mode, quiet=args.quiet)
    setup_readline()
    if args.log:
        try:
            open_log(args.log)
        except OSError as error:
            parser.error(f"--log: {error}")
    if json_mode and args.action == "menu":
        parser.error(T("--format json exige une action (discover, connect, slew...) : le mode interactif pose des questions.",
                       "--format json needs an action (discover, connect, slew...): interactive mode asks questions."))
    if json_mode and (args.host is None or args.port is None):
        parser.error(T("--format json exige l'adresse et le port du serveur en arguments.", "--format json needs the server address and port as arguments."))

    # Address / port missing from the command line: asked here, and asked again if the connection fails
    host, port = args.host, args.port
    previous_port = None
    asked = host is None or port is None
    if asked:
        say(T("Sonde INDIGO : adresse du serveur non fournie en argument.", "INDIGO probe: server address not given as an argument."))
    while True:
        try:
            if host is None or port is None:
                host, port = ask_endpoint(host, port, previous_port)
            client = Client(host, port, args.verbose)
            break
        except (EOFError, KeyboardInterrupt):
            sys.exit(T("\nAbandon.", "\nAborted.") if asked else None)
        except OSError as error:
            if not asked:
                message = T(f"Connexion impossible à {host}:{port} : {error}", f"Cannot connect to {host}:{port}: {error}")
                if json_mode:
                    say(message, "error")
                    sys.stdout.write(json.dumps({"ok": False, "error": message}, ensure_ascii=False, indent=2) + "\n")
                    sys.exit(1)
                sys.exit(message)
            say(T(f"   ✗ Connexion impossible à {host}:{port} : {error}", f"   ✗ Cannot connect to {host}:{port}: {error}"), "error")
            host, port, previous_port = None, None, port   # ask everything again; the previous port becomes the default
    if asked:
        say(c(T(f"Connecté à {host}:{port}.", f"Connected to {host}:{port}."), "green"))
    args.host, args.port = host, port
    CTX.update(host=host, port=port)

    exit_code = 0
    try:
        if args.action in ("menu", "slew"):
            try:
                ask_site(client, args)
            except ValueError as error:  # --lat / --lon / --elev out of range
                sys.exit(T(f"Valeur invalide : {error}", f"Invalid value: {error}"))
        if args.action == "menu":
            interactive(client, args)
        else:
            ACTIONS[args.action](client, args)
    except Fatal as error:
        report_fatal(error)
        exit_code = 1
    except Cancelled:
        say(T("Annulé.", "Cancelled."), "warn")
        exit_code = 1
    except EOFError:
        say(T("Entrée fermée : saisie impossible (donne --lat / --lon / --image-dir / --yes en ligne de commande).",
              "Input closed: cannot prompt (pass --lat / --lon / --image-dir / --yes on the command line)."), "error")
        exit_code = 1
    except ConnectionError as error:
        say(T(f"Erreur : {error}", f"Error: {error}"), "error")
        RESULTS["ok"] = False
        RESULTS["error"] = str(error)
        exit_code = 1
    except KeyboardInterrupt:
        say(T("\nInterrompu.", "\nInterrupted."), "warn")
        exit_code = 130
    finally:
        KEYS.disarm()
        clear_live()
        client.sock.close()
    if RESULTS.get("ok") is False and exit_code == 0:
        exit_code = 1
    if json_mode:
        RESULTS.setdefault("ok", exit_code == 0)
        sys.stdout.write(json.dumps(RESULTS, ensure_ascii=False, indent=2, default=str) + "\n")
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
