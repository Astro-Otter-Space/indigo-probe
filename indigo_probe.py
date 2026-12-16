#!/usr/bin/env python3
"""Sonde INDIGO : découverte, connexion, déparcage, slew (simulé par défaut).

Python 3.9+, aucune dépendance (sous Windows : `pip install tzdata` pour le fuseau Europe/Paris).
Règles du protocole prises en compte :
  - chaque message JSON se termine par "\\n" ;
  - INDIGO coupe un client silencieux au bout de 5 s : un keepalive part toutes les 2 s.

Usage (depuis le poste client) :
  python3 indigo_probe.py 192.168.1.19 9624 discover                # liste devices + propriétés
  python3 indigo_probe.py 192.168.1.19 9624 discover --device "Mount SynScan"   # valeurs détaillées
  python3 indigo_probe.py 192.168.1.19 9624 connect                 # connexion + choix des devices dans les agents
  python3 indigo_probe.py 192.168.1.19 9624 connect --select-first  # agents renseignés avant la connexion des devices
  python3 indigo_probe.py 192.168.1.19 9624 disconnect --reset-agents   # retour à froid pour rejouer un test
  python3 indigo_probe.py 192.168.1.19 9624 stop                    # abort mouvement + suivi coupé
  python3 indigo_probe.py 192.168.1.19 9624 unpark
  python3 indigo_probe.py 192.168.1.19 9624 park                    # retour à la position de parking (confirmation demandée)
  python3 indigo_probe.py 192.168.1.19 9624 slew                    # SIMULATION : calcule et affiche, n'envoie rien
  python3 indigo_probe.py 192.168.1.19 9624 slew --execute          # slew réel direct sur la monture (confirmation demandée)
  python3 indigo_probe.py 192.168.1.19 9624 slew --via agent --execute   # slew via le Mount Agent (chemin du SaaS)
  python3 indigo_probe.py 192.168.1.19 9624 slew --target UP --execute   # test de jour : cible haute dans le ciel à cet instant
  python3 indigo_probe.py 192.168.1.19 9624 slew --ha -2 --dec 70 --refine --execute   # grand déplacement RA (30°), puis raffinement
  python3 indigo_probe.py 192.168.1.19 9624 watch --seconds 60      # suit en direct les propriétés utiles au listener

  python3 indigo_probe.py 192.168.1.19 9624 focuser                 # lit position/limites/température du focuser
  python3 indigo_probe.py 192.168.1.19 9624 focuser --move=200 --back --execute   # +200 pas puis retour
  python3 indigo_probe.py 192.168.1.19 9624 focuser --beep on --move=200 --back --execute   # idem, l'EAF bipe quand il tourne

  python3 indigo_probe.py 192.168.1.19 9624 capture                 # SIMULATION : propriétés de capture + plan, n'envoie rien
  python3 indigo_probe.py 192.168.1.19 9624 capture --exposure 2 --execute   # 1 dark de 2 s (bouchon sur la caméra), par l'Imager Agent
  python3 indigo_probe.py 192.168.1.19 9624 capture --exposure 1 --count 3 --frame light --execute

ADRESSE ABSENTE : `python3 indigo_probe.py` (ou avec l'adresse seule) demande l'adresse et le port en premier
  (formats : 192.168.1.19  |  10.41.0.1:9624  |  indigo.local 9624 ; Entrée sur le port = 9624) et les redemande si la connexion échoue.

MODE INTERACTIF (plusieurs commandes à la suite, une seule connexion, sans relancer le script) :
  python3 indigo_probe.py 192.168.1.19 9624           # sans action : affiche le menu (connect, unpark, slew, focuser, capture...)
  Chaque commande pose ses questions (Entrée = valeur par défaut, 'annuler' = retour au menu). slew, focuser et capture
  commencent par une SIMULATION puis proposent le réel. 'exit' (ou 0, Ctrl+C deux fois) quitte ; si la monture bouge encore,
  le script propose de l'arrêter avant de quitter. Coordonnées du slew : RA en heures (05h35m17.3s, 5.5881, 83.82d), Dec en degrés (-05d23m28s, -5.3911).
  Toutes les commandes ci-dessus restent utilisables directement en ligne de commande, comme avant.

Conseil : python3 indigo_probe.py ... 2>&1 | tee probe-$(date +%H%M%S).log
Si la détection automatique des rôles se trompe : --mount, --capture, --guider, --focuser "<nom exact>".

Avec log et watch en // (le suivi est une action, pas une option) :
python3 indigo_probe.py 192.168.1.19 9624 watch --seconds 120
python3 indigo_probe.py 192.168.1.19 9624 watch 2>&1 | tee probe-$(date +%H%M%S).log
"""
import argparse
import codecs
import copy
import json
import math
import os
import queue
import re
import select
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

GRABELS = {"lat": 43.64716170538145, "lon": 3.8038787026978143, "elev": 63.0, "tz": "Europe/Paris"}
TARGETS = {
    "M42": {"ra": 5 + 35 / 60 + 17.3 / 3600, "dec": -(5 + 23 / 60 + 28 / 3600), "label": "Grande nébuleuse d'Orion"},
    "POLARIS": {"ra": 2 + 31 / 60 + 49.09 / 3600, "dec": 89 + 15 / 60 + 50.8 / 3600, "label": "Polaire (quasi au pôle : rotation minimale)"},
    "M31": {"ra": 0 + 42 / 60 + 44.3 / 3600, "dec": 41 + 16 / 60 + 9 / 3600, "label": "Galaxie d'Andromède"},
}
MIN_ALTITUDE = 20.0  # degrés : en dessous, le slew réel est refusé sauf --force
SUN_MIN_SEPARATION = 30.0  # degrés : de jour, slew réel refusé plus près du Soleil sauf --allow-sun
HA_MIN_DEC = 55.0  # degrés : en mode --ha, Dec minimale (reste près du pôle : butées tube / vis de latitude)
KEEPALIVE_EVERY = 2.0

_TZ_WARNED = False


def get_tz():
    """Fuseau du site. Sous Windows, zoneinfo a besoin du paquet tzdata : sinon repli sur le fuseau local."""
    global _TZ_WARNED
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(GRABELS["tz"])
    except Exception:
        if not _TZ_WARNED:
            print(f"   (fuseau {GRABELS['tz']} indisponible : `pip install tzdata` ; fuseau local utilisé à la place)")
            _TZ_WARNED = True
        return datetime.now().astimezone().tzinfo


# ----------------------------------------------------------------------------------------------
# Client INDIGO
# ----------------------------------------------------------------------------------------------
_stdin_queue = None


def _stdin_reader():
    while True:
        line = sys.stdin.readline()
        _stdin_queue.put(None if line == "" else line)
        if line == "":
            return


def ask(client, prompt):
    """Lit une ligne sur stdin en continuant à envoyer le keepalive
    (INDIGO coupe un client silencieux après 5 s)."""
    global _stdin_queue
    sys.stdout.write(prompt)
    sys.stdout.flush()
    if os.name == "nt":
        # Windows : select() ne sait pas surveiller stdin, un thread lit les lignes à la place
        if _stdin_queue is None:
            _stdin_queue = queue.Queue()
            threading.Thread(target=_stdin_reader, daemon=True).start()
        while True:
            client.pump(0.4)
            try:
                line = _stdin_queue.get_nowait()
            except queue.Empty:
                continue
            if line is None:
                raise EOFError("stdin fermé")
            return line
    while True:
        client.pump(0.4)
        ready, _, _ = select.select([sys.stdin], [], [], 0)
        if ready:
            line = sys.stdin.readline()
            if line == "":
                raise EOFError("stdin fermé")
            return line


# ----------------------------------------------------------------------------------------------
# Client INDIGO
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
        self.events = []  # (time, device, name, state, items) pour chaque def/set reçu
        self.count = 0
        self.last_sent = time.monotonic()
        self.keepalive_target = None
        self.messages = []

    # -- envoi / réception
    def send(self, obj):
        data = (json.dumps(obj) + "\n").encode()
        self.sock.setblocking(True)
        self.sock.sendall(data)
        self.sock.setblocking(False)
        self.last_sent = time.monotonic()
        if self.verbose:
            print("   >>", json.dumps(obj))

    def pump(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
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
                raise ConnectionError("le serveur INDIGO a fermé la connexion")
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
                    raise RuntimeError("flux INDIGO illisible")
                return  # objet incomplet : on attend la suite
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
                print("  ", line)

    # -- attentes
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

    def wait_until(self, predicate, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            self.pump(0.2)
        return predicate()

    # -- accès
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
        return "ON=" + (", ".join(on) if on else "(aucun)") + f"  [{', '.join(items)}]"
    parts = []
    for k, v in list(items.items())[:limit]:
        text = str(v)
        parts.append(f"{k}={text[:40] + '…' if len(text) > 40 else text}")
    return ", ".join(parts) + (" …" if len(items) > limit else "")


def find_item(prop, *needles):
    """Premier item dont le nom contient l'un des motifs (insensible à la casse)."""
    if not prop:
        return None
    for item in prop["items"]:
        if any(n.lower() in item.lower() for n in needles):
            return item
    return None


# ----------------------------------------------------------------------------------------------
# Rôles
# ----------------------------------------------------------------------------------------------
def info_value(client, device, key):
    prop = client.prop(device, "INFO")
    return None if prop is None else prop["items"].get(key)


def classify(client, device):
    """Rôle d'un device d'après son driver puis son masque d'interface INDIGO (1 mount, 2 ccd, 4 guideur, 8 focuser)."""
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
            return "guide-port"  # ex. "Mount SynScan (guider)" : sortie de guidage, pas une caméra
        if interface & 8:
            return "focuser"
        return "aux"  # ex. "Mount SynScan (aux)"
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
        print("\nRôles retenus :")
        for role, device in roles.items():
            print(f"  {role:8} -> {device or '(NON TROUVÉ : utilise --' + role + ')'}")
        if by_kind.get("ccd"):
            print(f"  (caméras vues : {', '.join(by_kind['ccd'])})")
    return roles


def find_agent(client, keyword):
    return next((d for d in client.devices() if d.lower().endswith("agent") and keyword in d.lower()), None)


# ----------------------------------------------------------------------------------------------
# Étapes
# ----------------------------------------------------------------------------------------------
def snapshot(client):
    return {k: dict(v["items"]) for k, v in client.props.items()}


def do_discover(client, args):
    client.send({"getProperties": {"version": 512}})
    client.wait_quiet()
    print(f"\n=== Découverte : {len(client.devices())} device(s), {len(client.props)} propriété(s) ===\n")
    for device in client.devices():
        conn = client.prop(device, "CONNECTION")
        connected = "?" if conn is None else ("CONNECTÉ" if conn["items"].get("CONNECTED") else "déconnecté")
        print(f"- {device}  [{classify(client, device)}]  {connected}  "
              f"interface={info_value(client, device, 'DEVICE_INTERFACE')}  "
              f"driver={info_value(client, device, 'DRIVER_NAME') or info_value(client, device, 'DEVICE_DRIVER')}  "
              f"{len(client.names(device))} prop.")
        if args.device and device != args.device and not args.all:
            continue
        if args.device == device or args.all:
            for name in client.names(device):
                prop = client.prop(device, name)
                print(f"    {name:38} {prop['type']:6} {prop['state']:5} {fmt_items(prop, limit=12)}")
        else:
            names = client.names(device)
            print("    " + (", ".join(names) if names else "(aucune)"))
    if args.json:
        dump = {f"{d}/{n}": v for (d, n), v in client.props.items()}
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(dump, handle, ensure_ascii=False, indent=1)
        print(f"\nJSON complet écrit dans {args.json}")


def do_connect(client, args):
    do_discover_quiet(client)
    roles = resolve_roles(client, args)
    if args.select_first and not args.no_agents:
        print("\n(--select-first : les agents sont renseignés AVANT la connexion des devices)")
        select_agents(client, roles, args)
    connect_devices(client, roles)
    if not args.select_first and not args.no_agents:
        select_agents(client, roles, args)
    report_agents(client)
    return roles


def connect_devices(client, roles):
    before = snapshot(client)

    print("\n=== Connexion des devices ===")
    for role in ("mount", "capture", "guider", "focuser"):
        device = roles[role]
        if not device:
            print(f"  KO  {role}: introuvable")
            continue
        client.set_switch(device, "CONNECTION", "CONNECTED")
        def settled(d=device):
            c = client.prop(d, "CONNECTION")
            return bool(c) and (c["state"] == "Alert" or (c["state"] == "Ok" and c["items"].get("CONNECTED") is True))
        ok = client.wait_until(settled, 25)
        conn = client.prop(device, "CONNECTION")
        good = ok and conn and conn["items"].get("CONNECTED") is True and conn["state"] == "Ok"
        print(f"  {'OK' if good else 'KO'}  {role:8} {device}: état={conn['state'] if conn else '?'} {fmt_items(conn) if conn else ''}")

    client.wait_quiet(quiet=2.5, maxwait=15)
    print("\n=== Propriétés apparues après la connexion ===")
    for device in client.devices():
        fresh = [n for n in client.names(device) if (device, n) not in before]
        if fresh:
            print(f"- {device}: {', '.join(fresh)}")


def select_agents(client, roles, args):
    print("\n=== Sélection des devices dans les agents (comme le fait le handler) ===")
    plan = [
        ("imager", "FILTER_CCD_LIST", roles["capture"], False),
        ("imager", "FILTER_FOCUSER_LIST", roles["focuser"], False),
        ("guider", "FILTER_CCD_LIST", roles["guider"], False),
        ("guider", "FILTER_GUIDER_LIST", roles["mount"], True),
        ("mount", "FILTER_MOUNT_LIST", roles["mount"], False),
    ]
    for keyword, name, wanted, partial in plan:
        agent = find_agent(client, keyword)
        prop = client.prop(agent, name) if agent else None
        if not agent or not prop or not wanted:
            print(f"  --  {keyword} agent / {name}: {'agent introuvable' if not agent else 'propriété absente' if not prop else 'pas de device à sélectionner'}")
            continue
        item = wanted if wanted in prop["items"] else None
        if item is None and partial:
            item = next((i for i in prop["items"] if wanted.lower() in i.lower() and i != "NONE"), None)
        if item is None:
            print(f"  KO  {agent} / {name}: '{wanted}' absent des choix {list(prop['items'])}")
            continue
        now, history = select_in_agent(client, agent, name, item, args.select_wait)
        good = now is not None and now["items"].get(item) is True and now["state"] == "Ok"
        print(f"  {'OK' if good else 'KO'}  {agent} / {name} = {item}   état final={now['state'] if now else '?'}   transitions: {' -> '.join(history) or '(aucune)'}")
        if not good and now:
            print(f"        valeurs actuelles : {fmt_items(now)}")


def report_agents(client):
    astrometry = find_agent(client, "astrometry")
    print("\n=== Agent d'astrométrie ===")
    print(f"{astrometry}: {len(client.names(astrometry))} propriétés" if astrometry else "aucun device 'Astrometry Agent' vu")

    mount_agent = find_agent(client, "mount")
    if mount_agent:
        print("\n=== Mount Agent après sélection ===")
        for name in ("AGENT_MOUNT_STATE", "AGENT_START_PROCESS", "GEOGRAPHIC_COORDINATES", "AGENT_SITE_DATA_SOURCE", "AGENT_MOUNT_EQUATORIAL_COORDINATES"):
            prop = client.prop(mount_agent, name)
            if prop is None:
                text = "absente"
            else:
                text = f"{prop['state']:5} {fmt_items(prop, 8)}"
            print(f"  {name:36} {text}")


AGENT_LISTS = ("FILTER_CCD_LIST", "FILTER_FOCUSER_LIST", "FILTER_GUIDER_LIST", "FILTER_MOUNT_LIST", "FILTER_WHEEL_LIST")


def do_disconnect(client, args):
    """Déconnecte les devices (et, avec --reset-agents, remet les listes des agents sur NONE) pour rejouer un test à froid."""
    do_discover_quiet(client)
    roles = resolve_roles(client, args)
    print("\n=== Déconnexion ===")
    for role, device in roles.items():
        conn = client.prop(device, "CONNECTION") if device else None
        if not conn:
            continue
        client.set_switch(device, "CONNECTION", "DISCONNECTED")
        client.wait_until(lambda d=device: client.prop(d, "CONNECTION")["items"].get("DISCONNECTED") is True
                          and client.prop(d, "CONNECTION")["state"] in ("Ok", "Alert"), 20)
        now = client.prop(device, "CONNECTION")
        print(f"  {'OK' if now['items'].get('DISCONNECTED') is True else 'KO'}  {role:8} {device}: {fmt_items(now)}")
    if args.reset_agents:
        print("\n=== Listes des agents remises sur NONE ===")
        for agent in [d for d in client.devices() if classify(client, d) == "agent"]:
            for name in AGENT_LISTS:
                prop = client.prop(agent, name)
                if prop and prop["items"].get("NONE") is False:
                    now, history = select_in_agent(client, agent, name, "NONE", args.select_wait)
                    print(f"  {agent} / {name} -> NONE   état={now['state'] if now else '?'}   transitions: {' -> '.join(history) or '(aucune)'}")


def do_stop(client, args):
    """Arrête le mouvement de la monture et coupe le suivi."""
    do_discover_quiet(client)
    mount = mount_device(client, args)
    abort = client.prop(mount, "MOUNT_ABORT_MOTION")
    item = find_item(abort, "ABORT")
    if item:
        client.set_switch(mount, "MOUNT_ABORT_MOTION", item)
        client.pump(1)
        print(f"MOUNT_ABORT_MOTION envoyé à {mount}")
    else:
        print("MOUNT_ABORT_MOTION absente")
    tracking = client.prop(mount, "MOUNT_TRACKING")
    off = find_item(tracking, "OFF")
    if off:
        client.set_switch(mount, "MOUNT_TRACKING", off)
        client.wait_until(lambda: client.prop(mount, "MOUNT_TRACKING")["items"].get(off) is True, 8)
        print(f"MOUNT_TRACKING après : {fmt_items(client.prop(mount, 'MOUNT_TRACKING'))}")
    else:
        print("MOUNT_TRACKING absente ou sans item OFF")


def select_in_agent(client, agent, name, item, timeout):
    """Sélectionne `item` dans une liste d'agent et attend que la propriété se stabilise (Ok / Alert)."""
    start = len(client.events)
    client.set_switch(agent, name, item)

    def settled():
        prop = client.prop(agent, name)
        return bool(prop) and prop["items"].get(item) is True and prop["state"] in ("Ok", "Alert")

    client.wait_until(settled, timeout)
    history = []
    for _, device, pname, state, _ in client.events[start:]:
        if (device, pname) == (agent, name) and (not history or history[-1] != state):
            history.append(state)
    return client.prop(agent, name), history


def do_discover_quiet(client):
    client.send({"getProperties": {"version": 512}})
    client.wait_quiet()


def mount_device(client, args):
    if args.mount:
        return args.mount
    for device in client.devices():
        if classify(client, device) == "mount":
            return device
    sys.exit("Mount introuvable : utilise --mount \"<nom exact>\"")


def park_state(client, mount):
    prop = client.prop(mount, "MOUNT_PARK")
    if not prop:
        return None, None
    parked = next((v for k, v in prop["items"].items() if k.upper() == "PARKED"), None)
    return parked, prop


def do_unpark(client, args):
    do_discover_quiet(client)
    mount = mount_device(client, args)
    conn = client.prop(mount, "CONNECTION")
    if not conn or conn["items"].get("CONNECTED") is not True:
        sys.exit(f"{mount} n'est pas connecté : lance d'abord `connect`.")
    parked, prop = park_state(client, mount)
    if prop is None:
        sys.exit(f"{mount}: pas de propriété MOUNT_PARK. Propriétés vues : {', '.join(client.names(mount))}")
    print(f"MOUNT_PARK avant : {fmt_items(prop)} (état {prop['state']})")
    if parked is False:
        print("Déjà déparquée, rien à faire.")
        return
    item = find_item(prop, "UNPARK")
    if item is None:
        sys.exit(f"Aucun item UNPARK dans MOUNT_PARK : {list(prop['items'])}")
    client.set_switch(mount, "MOUNT_PARK", item)
    client.wait_until(lambda: client.prop(mount, "MOUNT_PARK")["state"] in ("Ok", "Alert")
                      and client.prop(mount, "MOUNT_PARK")["items"].get(item) is True, 30)
    now = client.prop(mount, "MOUNT_PARK")
    ok = now["state"] == "Ok" and now["items"].get(item) is True
    print(f"MOUNT_PARK après : {fmt_items(now)} (état {now['state']})  -> {'OK' if ok else 'KO'}")


def do_park(client, args):
    """Parque la monture (retour à la position de parking du driver) et suit la fin du mouvement."""
    do_discover_quiet(client)
    mount = mount_device(client, args)
    conn = client.prop(mount, "CONNECTION")
    if not conn or conn["items"].get("CONNECTED") is not True:
        sys.exit(f"{mount} n'est pas connecté : lance d'abord `connect`.")
    parked, prop = park_state(client, mount)
    if prop is None:
        sys.exit(f"{mount}: pas de propriété MOUNT_PARK. Propriétés vues : {', '.join(client.names(mount))}")
    print(f"MOUNT_PARK avant : {fmt_items(prop)} (état {prop['state']})")
    for name in client.names(mount):
        if name.startswith("MOUNT_PARK") and name != "MOUNT_PARK" or name in ("MOUNT_HOME", "MOUNT_EQUATORIAL_COORDINATES"):
            print(f"  {name:30} {client.prop(mount, name)['state']:5} {fmt_items(client.prop(mount, name))}")
    item = find_item(prop, "PARKED")
    if item is None or item.upper().startswith("UN"):
        item = next((k for k in prop["items"] if k.upper() == "PARKED"), None)
    if item is None:
        sys.exit(f"Aucun item PARKED dans MOUNT_PARK : {list(prop['items'])}")
    if not args.yes:
        print("\n/!\\ La monture va se déplacer vers sa position de parking : dégage la zone, tiens la caméra si elle n'est pas fixée.")
        if ask(client, "Tape 'park' pour continuer : ").strip() != "park":
            sys.exit("Annulé.")
    start = len(client.events)
    client.set_switch(mount, "MOUNT_PARK", item)
    watch = {(mount, "MOUNT_PARK"), (mount, "MOUNT_EQUATORIAL_COORDINATES")}
    agent = find_agent(client, "mount")
    if agent:
        watch |= {(agent, "AGENT_MOUNT_STATE"), (agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES")}
    index, last = start, 0.0
    end = time.monotonic() + args.timeout
    try:
        while time.monotonic() < end:
            client.pump(0.25)
            while index < len(client.events):
                at, device, name, state, items = client.events[index]
                index += 1
                if (device, name) in watch and (at - last >= 1.0 or state != "Busy"):
                    last = at
                    print(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  état={state}  {items}")
            now = client.prop(mount, "MOUNT_PARK")
            if now["state"] in ("Ok", "Alert") and now["items"].get(item) is True and time.monotonic() > end - args.timeout + 2:
                break
    except KeyboardInterrupt:
        abort = find_item(client.prop(mount, "MOUNT_ABORT_MOTION"), "ABORT")
        if abort:
            client.set_switch(mount, "MOUNT_ABORT_MOTION", abort)
            client.pump(1)
        print("\nCtrl+C : MOUNT_ABORT_MOTION envoyé.")
    now = client.prop(mount, "MOUNT_PARK")
    ok = now["state"] == "Ok" and now["items"].get(item) is True
    print(f"\nMOUNT_PARK après : {fmt_items(now)} (état {now['state']})  -> {'OK' if ok else 'KO'}")


# -- astronomie
def julian_date(moment):
    return moment.timestamp() / 86400.0 + 2440587.5


def sidereal_deg(jd, lon_deg):
    t = (jd - 2451545.0) / 36525.0
    gmst = 280.46061837 + 360.98564736629 * (jd - 2451545.0) + 0.000387933 * t * t - t ** 3 / 38710000.0
    return (gmst + lon_deg) % 360.0


def precess_to_date(ra_h, dec_d, jd):
    """J2000 -> équinoxe de la date (précession IAU 1976)."""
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
    """Soleil (précision ~0,01°), équinoxe de la date : (RA en heures, Dec en degrés)."""
    n = jd - 2451545.0
    mean = math.radians((280.460 + 0.9856474 * n) % 360)
    anomaly = math.radians((357.528 + 0.9856003 * n) % 360)
    lam = mean + math.radians(1.915) * math.sin(anomaly) + math.radians(0.020) * math.sin(2 * anomaly)
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.degrees(math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))) % 360 / 15
    dec = math.degrees(math.asin(math.sin(eps) * math.sin(lam)))
    return ra, dec


def hms(hours):
    """Heures décimales -> 05h35m17.3s (arrondi au dixième de seconde, sans jamais afficher 60.0s)."""
    tenths = round((hours % 24) * 36000) % 864000
    h, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{h:02d}h{m:02d}m{s / 10:04.1f}s"


def separation_arcmin(ra1, dec1, ra2, dec2):
    a1, a2, d1, d2 = math.radians(ra1 * 15), math.radians(ra2 * 15), math.radians(dec1), math.radians(dec2)
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(a1 - a2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c)))) * 60


def visibility_windows(ra_h, dec_d, start, tz):
    windows, current, best = [], None, (-90, None)
    for minute in range(0, 24 * 60, 10):
        moment = start + timedelta(minutes=minute)
        alt, _ = alt_az(ra_h, dec_d, moment, GRABELS["lat"], GRABELS["lon"])
        if alt > best[0]:
            best = (alt, moment)
        if alt >= MIN_ALTITUDE and current is None:
            current = moment
        if alt < MIN_ALTITUDE and current is not None:
            windows.append((current, moment))
            current = None
    if current is not None:
        windows.append((current, start + timedelta(hours=24)))
    fmt = lambda m: m.astimezone(tz).strftime("%d/%m %H:%M")
    return [f"{fmt(a)} -> {fmt(b)}" for a, b in windows], best[0], best[1].astimezone(tz).strftime("%d/%m %H:%M")


def find_prop(client, device, *names):
    for name in names:
        prop = client.prop(device, name)
        if prop is not None:
            return name, prop
    return None, None


def pick_epoch(args, via, epoch_prop):
    """Équinoxe des coordonnées à envoyer. Sur la monture, MOUNT_EPOCH décide (0 = JNow, 2000 = J2000)."""
    if args.epoch != "auto":
        return args.epoch, "imposée par --epoch"
    if via == "agent":
        return "j2000", "agent : J2000 supposé (à vérifier avec l'écart final)"
    if epoch_prop:
        try:
            value = float(next(iter(epoch_prop["items"].values())))
        except (StopIteration, TypeError, ValueError):
            value = None
        if value == 0:
            return "jnow", "MOUNT_EPOCH = 0"
        if value is not None and value >= 1900:
            return "j2000", f"MOUNT_EPOCH = {value:g}"
    return "j2000", "MOUNT_EPOCH illisible : J2000 par défaut"


def do_slew(client, args):
    do_discover_quiet(client)
    mount = mount_device(client, args)
    agent = find_agent(client, "mount")
    tz = get_tz()
    now = datetime.now(timezone.utc)
    jd = julian_date(now)
    if args.target == "NORD":
        # Cible circumpolaire toujours haute (jour comme nuit), proche du pôle : angle horaire +0,5 h, Dec +70°
        target = {"ra": (sidereal_deg(jd, GRABELS["lon"]) / 15 - 0.5) % 24, "dec": 70.0,
                  "label": "point circumpolaire calculé maintenant (HA +0,5 h, Dec +70°) : 20° de Dec depuis le pôle"}
    elif args.target == "UP":
        # Point de test toujours haut dans le ciel (jour comme nuit) : angle horaire +0,5 h, Dec +20°
        target = {"ra": (sidereal_deg(jd, GRABELS["lon"]) / 15 - 0.5) % 24, "dec": 20.0,
                  "label": "point de test haut dans le ciel, calculé maintenant (HA +0,5 h, Dec +20°)"}
    else:
        target = TARGETS[args.target]
    target_name = args.target
    if args.ha is not None:
        dec_ha = args.dec if args.dec is not None else 70.0
        target = {"ra": (sidereal_deg(jd, GRABELS["lon"]) / 15 - args.ha) % 24, "dec": dec_ha,
                  "label": f"angle horaire {args.ha:+g} h ({args.ha * 15:+.0f}° de rotation RA depuis le méridien), Dec {dec_ha:+g}°, calculé maintenant"}
        target_name = "HA"
    elif args.ra is not None and args.dec is not None:
        target = {"ra": args.ra, "dec": args.dec, "label": "coordonnées fournies"}
        target_name = "COORD"
    ra_now, dec_now = precess_to_date(target["ra"], target["dec"], jd)
    alt, az = alt_az(ra_now, dec_now, now, GRABELS["lat"], GRABELS["lon"])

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
    send_ra, send_dec = (ra_now, dec_now) if epoch == "jnow" else (target["ra"], target["dec"])
    mount_epoch, _ = pick_epoch(argparse.Namespace(epoch="auto"), "mount", epoch_prop)
    mount_ra, mount_dec = (ra_now, dec_now) if mount_epoch == "jnow" else (target["ra"], target["dec"])

    print(f"\n=== Slew vers {target_name} ({target['label']}) depuis Grabels, via {args.via} ===")
    print(f"Site      : lat {GRABELS['lat']:.5f}  lon {GRABELS['lon']:.5f}  alt {GRABELS['elev']:.0f} m")
    print(f"Maintenant: {now.astimezone(tz):%d/%m/%Y %H:%M:%S} ({GRABELS['tz']})")
    print(f"Cible J2000: RA {hms(target['ra'])} ({target['ra']:.5f} h)  Dec {target['dec']:+.4f}°")
    print(f"Cible JNow : RA {hms(ra_now)} ({ra_now:.5f} h)  Dec {dec_now:+.4f}°   (précession ≈ {separation_arcmin(target['ra'], target['dec'], ra_now, dec_now):.0f}')")
    print(f"Position   : altitude {alt:+.1f}°  azimut {az:.1f}°  -> {'AU-DESSUS' if alt >= MIN_ALTITUDE else 'trop bas / sous'} l'horizon (seuil {MIN_ALTITUDE:.0f}°)")
    sun_ra, sun_dec = sun_position(jd)
    sun_alt, _ = alt_az(sun_ra, sun_dec, now, GRABELS["lat"], GRABELS["lon"])
    sun_sep = separation_arcmin(ra_now, dec_now, sun_ra, sun_dec) / 60
    sun_warning = "   /!\\ SOLEIL SUR L'HORIZON : ne jamais pointer un tube près du Soleil" if sun_alt > -6 else ""
    print(f"Soleil     : altitude {sun_alt:+.1f}°  ->  distance à la cible {sun_sep:.0f}°{sun_warning}")
    windows, best_alt, best_time = visibility_windows(ra_now, dec_now, now, tz)
    print(f"Visible (alt ≥ {MIN_ALTITUDE:.0f}°) dans les 24 h : {'; '.join(windows) if windows else 'jamais'}  (culmination ≈ {best_alt:.0f}° à {best_time})")
    print(f"Époque envoyée : {epoch.upper()} ({why})")

    print(f"\nMonture {mount} : {'connectée' if connected else 'NON connectée'}, parquée={parked if parked is not None else 'MOUNT_PARK absente'}")
    for label, prop in ((geo_name or "GEOGRAPHIC_COORDINATES", geo), ("MOUNT_ON_COORDINATES_SET", onset),
                        ("MOUNT_EQUATORIAL_COORDINATES", eq), ("MOUNT_EPOCH", epoch_prop)):
        print(f"  {label:34} {'absente' if prop is None else fmt_items(prop)}")
    if agent:
        print(f"Agent {agent} :")
        for label, prop in (("FILTER_MOUNT_LIST", a_list), ("GEOGRAPHIC_COORDINATES", a_geo),
                            ("AGENT_MOUNT_EQUATORIAL_COORDINATES", a_eq), ("AGENT_START_PROCESS", a_start)):
            print(f"  {label:34} {'absente' if prop is None else fmt_items(prop, 12)}")

    site = {k: v for k, v in (("LAT", GRABELS["lat"]), ("LONG", GRABELS["lon"]), ("ELEV", GRABELS["elev"]))}

    def number_values(prop):
        return {find_item(prop, key): value for key, value in site.items() if find_item(prop, key)}

    messages = []
    if args.via == "mount":
        if geo:
            messages.append(("newNumberVector", mount, geo_name, number_values(geo)))
        track = find_item(onset, "TRACK")
        if track:
            messages.append(("newSwitchVector", mount, "MOUNT_ON_COORDINATES_SET", {track: True}))
        if eq:
            messages.append(("newNumberVector", mount, "MOUNT_EQUATORIAL_COORDINATES",
                             {find_item(eq, "RA"): round(send_ra, 6), find_item(eq, "DEC"): round(send_dec, 6)}))
    else:
        if a_geo:
            messages.append(("newNumberVector", agent, "GEOGRAPHIC_COORDINATES", number_values(a_geo)))
        if a_eq:
            messages.append(("newNumberVector", agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES",
                             {find_item(a_eq, "RA"): round(send_ra, 6), find_item(a_eq, "DEC"): round(send_dec, 6)}))
        slew_item = find_item(a_start, "SLEW")
        if slew_item:
            messages.append(("newSwitchVector", agent, "AGENT_START_PROCESS", {slew_item: True}))

    print("\nMessages qui seraient envoyés :")
    for kind, device, name, values in messages:
        print("  ", json.dumps({kind: {"device": device, "name": name, "items": [{"name": k, "value": v} for k, v in values.items()]}}, ensure_ascii=False))
    if not messages:
        print("  (aucun : propriétés introuvables, la monture est-elle connectée ? l'agent a-t-il sa monture ?)")

    if not args.execute:
        print("\nSIMULATION : rien n'a été envoyé. Ajoute --execute pour le slew réel.")
        return

    # -- exécution réelle, avec toutes les garanties
    if not connected or not eq or not messages:
        sys.exit("Monture non connectée ou propriétés manquantes : lance `connect` d'abord.")
    if parked is not False:
        sys.exit("Monture parquée ou état de parking inconnu : lance `unpark` d'abord.")
    if sun_alt > -6 and sun_sep < SUN_MIN_SEPARATION and not args.allow_sun:
        sys.exit(f"Cible à {sun_sep:.0f}° du Soleil (< {SUN_MIN_SEPARATION:.0f}°) : refusé. --allow-sun uniquement si aucun instrument optique n'est monté.")
    if args.ha is not None and target["dec"] < HA_MIN_DEC and not args.force:
        sys.exit(f"Dec {target['dec']:+g}° < {HA_MIN_DEC:g}° : refusé en mode --ha (butées mécaniques possibles). --force pour passer outre.")
    if alt < MIN_ALTITUDE and not args.force:
        sys.exit(f"Cible à {alt:.1f}° (< {MIN_ALTITUDE:.0f}°) : refusé. --force pour passer outre.")
    if args.via == "agent":
        if not a_list or a_list["items"].get(mount) is not True:
            print(f"Le Mount Agent n'a pas sélectionné {mount} : tentative de sélection...")
            now_list, history = select_in_agent(client, agent, "FILTER_MOUNT_LIST", mount, args.select_wait)
            if not now_list or now_list["items"].get(mount) is not True:
                sys.exit(f"Sélection impossible (transitions : {' -> '.join(history) or 'aucune'}) : slew via l'agent annulé.")
    if not args.yes:
        print("\n/!\\ SLEW RÉEL. Vérifie : câbles, contrepoids, dégagement autour de la monture, accès à l'arrêt d'urgence.")
        if ask(client, "Tape 'slew' pour continuer : ").strip() != "slew":
            sys.exit("Annulé.")

    watch = {(mount, "MOUNT_EQUATORIAL_COORDINATES"), (mount, "MOUNT_PARK")}
    if agent:
        watch |= {(agent, "AGENT_MOUNT_STATE"), (agent, "AGENT_START_PROCESS"), (agent, "AGENT_MOUNT_EQUATORIAL_COORDINATES")}

    def run_once():
        start = len(client.events)
        for kind, device, name, values in messages:
            if kind == "newNumberVector":
                client.set_numbers(device, name, values)
            else:
                for item in values:
                    client.set_switch(device, name, item)
            client.pump(0.5)

        seen_busy = False
        last_print = 0.0
        begin = time.monotonic()
        index = start
        while time.monotonic() - begin < args.timeout:
            client.pump(0.25)
            while index < len(client.events):
                at, device, name, state, items = client.events[index]
                index += 1
                if (device, name) in watch and (name != "MOUNT_EQUATORIAL_COORDINATES" or time.monotonic() - last_print >= 1.0 or state != "Busy"):
                    last_print = time.monotonic()
                    print(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  état={state}  {items}")
                if (device, name) == (agent, "AGENT_MOUNT_STATE") and items.get("SLEW") == "Busy":
                    seen_busy = True
                if (device, name) == (mount, "MOUNT_EQUATORIAL_COORDINATES"):
                    seen_busy = seen_busy or state == "Busy"
                    if state == "Alert":
                        print("  -> ALERT : le slew a échoué")
                        return False
                    if state == "Ok" and (seen_busy or time.monotonic() - begin > 5):
                        final = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES")["items"]
                        ra_f, dec_f = final.get(find_item(eq, "RA")), final.get(find_item(eq, "DEC"))
                        if ra_f is not None and dec_f is not None:
                            print(f"\nArrivé en {time.monotonic() - begin:.1f} s : RA {hms(float(ra_f))}  Dec {float(dec_f):+.4f}°  -> écart à la cible "
                                  f"{separation_arcmin(mount_ra, mount_dec, float(ra_f), float(dec_f)):.1f}' (époque de la monture : {mount_epoch.upper()})")
                        return True
        print("Délai dépassé sans fin de slew (état toujours Busy ?).")
        return False

    try:
        if run_once() and args.refine:
            print("\n--- Slew de raffinement : mêmes coordonnées J2000 renvoyées ---")
            run_once()
    except KeyboardInterrupt:
        abort = client.prop(mount, "MOUNT_ABORT_MOTION")
        item = find_item(abort, "ABORT")
        if item:
            client.set_switch(mount, "MOUNT_ABORT_MOTION", item)
            client.pump(1)
            print("\nInterrompu : MOUNT_ABORT_MOTION envoyé.")
        else:
            print("\nInterrompu, mais pas de MOUNT_ABORT_MOTION : utilise l'arrêt d'urgence matériel.")


WATCH_NAMES = {
    "CONNECTION", "FILTER_MOUNT_LIST", "FILTER_CCD_LIST", "FILTER_GUIDER_LIST", "FILTER_FOCUSER_LIST",
    "AGENT_MOUNT_STATE", "AGENT_START_PROCESS", "AGENT_MOUNT_EQUATORIAL_COORDINATES",
    "AGENT_MOUNT_DISPLAY_COORDINATES_PROPERTY", "AGENT_IMAGER_STATS", "AGENT_GUIDER_STATS",
    "MOUNT_PARK", "MOUNT_STATE", "MOUNT_TRACKING", "MOUNT_EQUATORIAL_COORDINATES", "MOUNT_ON_COORDINATES_SET",
    "MOUNT_SIDE_OF_PIER", "GEOGRAPHIC_COORDINATES", "MOUNT_EPOCH",
}


def do_watch(client, args):
    """Suit en direct les propriétés que lit le listener : à lancer pendant qu'on parque, déparque, slewe à la main..."""
    do_discover_quiet(client)
    print("=== Valeurs actuelles ===")
    for (device, name), prop in sorted(client.props.items()):
        if name in WATCH_NAMES and device != "Server" and classify(client, device) in ("agent", "mount", "ccd"):
            print(f"  {device}.{name:36} {prop['state']:5} {fmt_items(prop, 8)}")
    print(f"\n=== Changements pendant {args.seconds:g} s (Ctrl+C pour arrêter) ===")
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
                print(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {device}.{name}  état={state}  {items}")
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
    sys.exit("Focuser introuvable (branché avant le démarrage du serveur ?) : utilise --focuser \"<nom exact>\"")


def focuser_position(client, focuser):
    prop = client.prop(focuser, "FOCUSER_POSITION")
    return None if not prop else prop["items"].get("POSITION")


def focuser_move(client, focuser, send, timeout):
    """Envoie un ordre de mouvement, suit FOCUSER_POSITION et attend la fin. Retourne (position, état, trajectoire)."""
    start = len(client.events)
    sent_at = time.monotonic()
    send()
    names = ("FOCUSER_POSITION", "FOCUSER_STEPS")

    def finished():
        states = [client.prop(focuser, n)["state"] for n in names if client.prop(focuser, n)]
        if "Alert" in states:
            return True
        return time.monotonic() - sent_at > 1.5 and bool(states) and all(st == "Ok" for st in states)

    try:
        client.wait_until(finished, timeout)
    except KeyboardInterrupt:
        abort = client.prop(focuser, "FOCUSER_ABORT_MOTION")
        item = find_item(abort, "ABORT")
        if item:
            client.set_switch(focuser, "FOCUSER_ABORT_MOTION", item)
            client.pump(1)
        print("\nCtrl+C : FOCUSER_ABORT_MOTION envoyé.")
    path = []
    last = 0.0
    for at, device, name, state, items in client.events[start:]:
        if device == focuser and name in names and (name != "FOCUSER_POSITION" or "POSITION" in items):
            if at - last >= 0.4 or state != "Busy":
                path.append((at, name, state, items))
                last = at
    final = client.prop(focuser, "FOCUSER_POSITION")
    return (final["items"].get("POSITION") if final else None), (final["state"] if final else "?"), path


def do_focuser(client, args):
    """Lecture seule par défaut ; avec --move N (pas relatifs, > 0 vers l'extérieur) ou --position N et --execute : mouvement réel."""
    do_discover_quiet(client)
    focuser = focuser_device(client, args)
    conn = client.prop(focuser, "CONNECTION")
    if not conn or conn["items"].get("CONNECTED") is not True:
        sys.exit(f"{focuser} n'est pas connecté : lance d'abord `connect`.")

    print(f"\n=== Focuser : {focuser} ===")
    for name in client.names(focuser):
        if name.startswith(("FOCUSER_", "X_")) or name in ("CONNECTION", "INFO"):
            prop = client.prop(focuser, name)
            print(f"  {name:28} {prop['state']:5} {fmt_items(prop, 8)}")
    agent = find_agent(client, "imager")
    if agent:
        print(f"\nPropriétés de focus de {agent} :")
        for name in client.names(agent):
            if "FOCUS" in name:
                prop = client.prop(agent, name)
                print(f"  {name:36} {prop['state']:5} {fmt_items(prop, 6)}")

    if args.beep:
        # Le driver nomme la propriété X_BEEP_ON_MOVE ; l'Imager Agent la republie sous FOCUSER_X_BEEP_ON_MOVE.
        beep_name = next((n for n in client.names(focuser) if n.endswith("BEEP_ON_MOVE")), None)
        beep = client.prop(focuser, beep_name) if beep_name else None
        item = next((k for k in beep["items"] if k.upper() == args.beep.upper()), None) if beep else None
        if item:
            client.set_switch(focuser, beep_name, item)
            client.wait_until(lambda: client.prop(focuser, beep_name)["items"].get(item) is True, 5)
            print(f"\n{beep_name} -> {fmt_items(client.prop(focuser, beep_name))}")
        else:
            print(f"\nPropriété de bip absente sur {focuser} (propriétés : {', '.join(client.names(focuser))}).")

    position = focuser_position(client, focuser)
    if position is None:
        sys.exit("Pas de FOCUSER_POSITION : mouvement impossible.")
    if args.move is None and args.position is None:
        print(f"\nPosition actuelle : {position}.  Lecture seule : ajoute --move N (N>0 : vers l'extérieur, N<0 : vers l'intérieur) "
              f"ou --position N, puis --execute.")
        return

    limits = client.prop(focuser, "FOCUSER_LIMITS")
    low = limits["items"].get("MIN_POSITION") if limits else None
    high = limits["items"].get("MAX_POSITION") if limits else None
    if args.position is not None:
        wanted = args.position
        expected = wanted - position
        label = f"vers la position {wanted:g}"
    else:
        wanted = None
        expected = args.move
        label = f"de {args.move:+g} pas ({'extérieur' if args.move > 0 else 'intérieur'})"
    if abs(expected) > args.max_steps:
        sys.exit(f"Déplacement de {abs(expected):g} pas (> {args.max_steps:g}) : refusé. Relève --max-steps pour l'autoriser.")
    target_position = wanted if wanted is not None else position + expected
    if low is not None and target_position < low or high is not None and target_position > high:
        sys.exit(f"Position visée {target_position:g} hors limites [{low}, {high}] : refusé.")
    print(f"\nMouvement {label} depuis {position:g} (position attendue ≈ {target_position:g}, selon le sens des pas).")

    if not args.execute:
        print("SIMULATION : rien n'est envoyé. Ajoute --execute pour bouger réellement le focuser.")
        return
    if not args.yes:
        print("/!\\ MOUVEMENT RÉEL du focuser : rien ne doit gêner (caméra, câbles, roue à filtres).")
        if ask(client, "Tape 'focus' pour continuer : ").strip() != "focus":
            sys.exit("Annulé.")

    def send_relative():
        direction = client.prop(focuser, "FOCUSER_DIRECTION")
        item = find_item(direction, "OUTWARD" if args.move > 0 else "INWARD")
        if not item:
            sys.exit("FOCUSER_DIRECTION absente ou sans item MOVE_INWARD / MOVE_OUTWARD.")
        client.set_switch(focuser, "FOCUSER_DIRECTION", item)
        client.pump(0.3)
        client.set_numbers(focuser, "FOCUSER_STEPS", {"STEPS": abs(args.move)})

    def send_absolute():
        client.set_numbers(focuser, "FOCUSER_POSITION", {"POSITION": wanted})

    t0 = time.monotonic()
    final, state, path = focuser_move(client, focuser, send_absolute if wanted is not None else send_relative, args.timeout)
    for at, name, st, items in path:
        print(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {name:17} état={st:5} {items}")
    print(f"\nPosition : {position:g} -> {final} (état {state}, {time.monotonic() - t0:.1f} s)  -> "
          f"{'OK' if state == 'Ok' else 'KO'}")
    if final is not None and wanted is None:
        moved = final - position
        gap = "" if abs(moved) == abs(args.move) else "  /!\\ différent de la consigne"
        sens = "sens +" if moved > 0 else "sens −" if moved < 0 else "aucun mouvement"
        print(f"Déplacement réel {moved:+g} pas pour {args.move:+g} demandés{gap}"
              f"  ({sens} pour {'MOVE_OUTWARD' if args.move > 0 else 'MOVE_INWARD'})")
    if args.back and final is not None and state == "Ok":
        wanted = position
        print(f"\nRetour à la position initiale {position:g}...")
        final2, state2, path2 = focuser_move(client, focuser, send_absolute, args.timeout)
        for at, name, st, items in path2:
            print(f"  {datetime.fromtimestamp(at):%H:%M:%S}  {name:17} état={st:5} {items}")
        print(f"Position après retour : {final2} (initiale {position:g}, écart {None if final2 is None else final2 - position:+g}) "
              f"-> jeu mécanique / backlash éventuel")


# ----------------------------------------------------------------------------------------------
# Capture (Imager Agent) : même chemin que le SaaS (AGENT_IMAGER_BATCH puis AGENT_START_PROCESS EXPOSURE)
# ----------------------------------------------------------------------------------------------
FRAME_ITEMS = {"dark": "DARK", "light": "LIGHT", "bias": "BIAS", "flat": "FLAT"}


def capture_names(agent, camera, device, name):
    if device not in (agent, camera):
        return False
    return (name in ("AGENT_START_PROCESS", "AGENT_PAUSE_PROCESS", "AGENT_ABORT_PROCESS", "CCD_FRAME_TYPE")
            or name.startswith("AGENT_IMAGER") or "IMAGE" in name or "EXPOSURE" in name or "PREVIEW" in name)


def do_capture(client, args):
    """Simulation par défaut. Avec --execute : un lot de poses par l'Imager Agent, suivi des propriétés jusqu'à la fin."""
    do_discover_quiet(client)
    roles = resolve_roles(client, args)
    camera = roles["capture"]
    agent = find_agent(client, "imager")
    if not camera or not agent:
        sys.exit("Caméra de capture ou Imager Agent introuvable : utilise --capture \"<nom exact>\".")
    conn = client.prop(camera, "CONNECTION")
    if not conn or conn["items"].get("CONNECTED") is not True:
        sys.exit(f"{camera} n'est pas connectée : lance d'abord `connect --select-first`.")

    chosen = client.prop(agent, "FILTER_CCD_LIST")
    if not chosen or chosen["items"].get(camera) is not True:
        print(f"/!\\ {camera} n'est pas sélectionnée dans {agent}/FILTER_CCD_LIST : lance `connect --select-first` (sinon l'agent ne pose pas).")

    print(f"\n=== Capture : agent {agent}, caméra {camera} ===")
    for device in (agent, camera):
        print(f"\nPropriétés de {device} liées à la capture :")
        for name in client.names(device):
            if capture_names(agent, camera, device, name) or name.startswith("CCD_") or name.startswith("AGENT_WHEEL"):
                prop = client.prop(device, name)
                print(f"  {name:34} {prop['type']:6} {prop['state']:5} {fmt_items(prop, 8)}")

    wheel = client.prop(agent, "AGENT_WHEEL_FILTER")
    print(f"\nAGENT_WHEEL_FILTER : {'absent' if not wheel else str(len(wheel['items'])) + ' filtre(s) ' + str(list(wheel['items']))}"
          f"  (vide => le backend n'envoie pas de filtre)")

    frame_prop = None
    frame_device = None
    for device in (agent, camera):
        if client.prop(device, "CCD_FRAME_TYPE"):
            frame_prop, frame_device = client.prop(device, "CCD_FRAME_TYPE"), device
            break
    frame_item = find_item(frame_prop, FRAME_ITEMS[args.frame]) if frame_prop else None

    if args.exposure > args.max_exposure:
        sys.exit(f"Pose de {args.exposure:g} s (> {args.max_exposure:g}) : refusée. Relève --max-exposure pour l'autoriser.")
    print(f"\nPlan : {args.count} pose(s) de {args.exposure:g} s, type {args.frame} "
          f"({'via ' + frame_device + '/CCD_FRAME_TYPE ' + frame_item if frame_item else 'CCD_FRAME_TYPE introuvable : type laissé tel quel'}), "
          f"BLOB {'URL' if args.blob == 'url' else 'non demandé'}.")
    if args.frame == "dark":
        print("Dark : bouchon sur le tube / la caméra (sinon l'image sera simplement un light).")
    if not args.execute:
        print("SIMULATION : rien n'est envoyé. Ajoute --execute pour poser réellement.")
        return

    if args.blob == "url":
        # Mode URL : le serveur donne le chemin de l'image au lieu de pousser les octets dans la connexion JSON.
        client.send({"enableBLOB": {"device": agent, "name": "CCD_IMAGE", "value": "URL"}})
    if frame_item:
        client.set_switch(frame_device, "CCD_FRAME_TYPE", frame_item)
        client.pump(0.5)
    client.set_numbers(agent, "AGENT_IMAGER_BATCH", {"COUNT": args.count, "EXPOSURE": args.exposure, "DELAY": 0})
    client.pump(0.5)
    batch = client.prop(agent, "AGENT_IMAGER_BATCH")
    print(f"\nAGENT_IMAGER_BATCH après envoi : {batch['state'] if batch else '?'} {fmt_items(batch) if batch else ''}")

    start = len(client.events)
    started = time.monotonic()
    client.set_switch(agent, "AGENT_START_PROCESS", "EXPOSURE")
    print(f"\n=== Suivi (max {args.count * (args.exposure + 15) + 60:g} s, Ctrl+C = AGENT_ABORT_PROCESS) ===")

    index = start
    seen_busy = False
    done = False
    last_print = {}
    history = {}
    end = started + args.count * (args.exposure + 15) + 60
    try:
        while time.monotonic() < end and not done:
            client.pump(0.25)
            while index < len(client.events):
                at, device, name, state, items = client.events[index]
                index += 1
                if not capture_names(agent, camera, device, name):
                    continue
                key = (device, name)
                hist = history.setdefault(key, [])
                if not hist or hist[-1] != state:
                    hist.append(state)
                text = json.dumps(items, default=str)
                if len(text) > 160:
                    text = text[:160] + "…"
                if last_print.get(key) != (state, text) and (state != "Busy" or time.monotonic() - last_print.get((key, "t"), 0) > 1.5
                                                           or last_print.get(key, (None,))[0] != state):
                    last_print[key] = (state, text)
                    last_print[(key, "t")] = time.monotonic()
                    print(f"  +{time.monotonic() - started:5.1f}s  {device}.{name:26} état={state:5} {text}")
                if (device, name) == (agent, "AGENT_START_PROCESS"):
                    if state == "Busy":
                        seen_busy = True
                    elif seen_busy and state in ("Ok", "Alert", "Idle"):
                        done = True
    except KeyboardInterrupt:
        print("\nCtrl+C : AGENT_ABORT_PROCESS envoyé.")
        client.set_switch(agent, "AGENT_ABORT_PROCESS", "ABORT")
        client.pump(1)
    client.pump(2)  # laisse arriver les dernières propriétés (image, stats)

    print(f"\n=== Bilan ({time.monotonic() - started:.1f} s) ===")
    print(f"  fin détectée par AGENT_START_PROCESS : {'oui' if done else 'NON (timeout ou jamais Busy)'}")
    for (device, name), states in sorted(history.items()):
        print(f"  {device}.{name:30} {' -> '.join(states)}")
    for name in ("CCD_IMAGE", "CCD_IMAGE_FILE", "AGENT_IMAGER_STATS"):
        for device in (agent, camera):
            prop = client.prop(device, name)
            if prop:
                print(f"  dernière valeur {device}.{name}: {prop['state']} {fmt_items(prop, 10)}")
    print("  Vérifie aussi sur le Pi : ls -lt /home/astroloutre/indigo_image_cache/ | head")


# ----------------------------------------------------------------------------------------------
# Mode interactif : plusieurs commandes à la suite, sur UNE connexion INDIGO (sans relancer le script)
# ----------------------------------------------------------------------------------------------
ACTIONS = {"discover": do_discover, "connect": do_connect, "disconnect": do_disconnect, "unpark": do_unpark,
           "slew": do_slew, "watch": do_watch, "stop": do_stop, "focuser": do_focuser, "park": do_park,
           "capture": do_capture}

# Ordre de la liste = ordre d'une session normale : trouver, connecter, déparquer, pointer, régler, poser, puis ranger
MENU = [
    ("discover", "Lister les devices et leurs propriétés"),
    ("connect", "Connecter le matériel (agents renseignés AVANT, ordre validé sur le matériel)"),
    ("unpark", "Déparquer la monture"),
    ("slew", "Pointer la monture : coordonnées à saisir, ou cible connue"),
    ("focuser", "Lire ou déplacer le focuser"),
    ("capture", "Prendre des poses avec la caméra de capture"),
    ("watch", "Suivre les propriétés en direct"),
    ("stop", "Arrêter la monture (abort du mouvement + suivi coupé)"),
    ("park", "Parquer la monture (retour à la position de parking)"),
    ("disconnect", "Déconnecter le matériel"),
]
QUIT_WORDS = {"0", "exit", "quit", "q"}
HELP_WORDS = {"?", "h", "help", "aide", "menu", "m"}


class Cancelled(Exception):
    """L'utilisateur a tapé 'annuler' pendant une saisie : retour au menu."""


# -- saisie des coordonnées ---------------------------------------------------------------------
def _sexagesimal(text):
    """'-05d23m28s', '-05:23:28', '-5.39', '05h35m17.3s' -> valeur décimale de la première unité (signe conservé)."""
    clean = text.strip().replace("−", "-").replace(",", ".")
    sign = -1.0 if clean.startswith("-") else 1.0
    numbers = re.findall(r"\d+(?:\.\d+)?", clean)
    if not numbers or len(numbers) > 3:
        raise ValueError("format non reconnu")
    parts = [float(n) for n in numbers] + [0.0] * (3 - len(numbers))
    if len(numbers) > 1 and (parts[1] >= 60 or parts[2] >= 60):
        raise ValueError("minutes et secondes doivent être inférieures à 60")
    return sign * (parts[0] + parts[1] / 60 + parts[2] / 3600)


def parse_ra(text):
    """RA J2000 en heures décimales. 'h' ou ':' = heures ; 'd', '°' ou 'deg' = degrés ; sinon heures décimales."""
    lower = text.strip().lower()
    if not lower:
        raise ValueError("saisie vide")
    in_degrees = bool(re.search(r"[°d]|deg", lower)) and "h" not in lower and ":" not in lower
    value = _sexagesimal(lower)
    hours = value / 15 if in_degrees else value
    if not 0 <= hours < 24:
        raise ValueError(f"RA = {hours:g} h : doit être entre 0 et 24 h" + ("" if in_degrees else "  (en degrés, ajoute 'd' : 83.82d)"))
    return hours


def parse_dec(text):
    """Dec J2000 en degrés décimaux, de -90 à +90."""
    if not text.strip():
        raise ValueError("saisie vide")
    value = _sexagesimal(text.lower())
    if not -90 <= value <= 90:
        raise ValueError(f"Dec = {value:g}° : doit être entre -90 et +90")
    return value


def parse_hour_angle(text):
    """Angle horaire signé en heures décimales (ou h:m:s) : +0.5, -2, +1:30."""
    if not text.strip():
        raise ValueError("saisie vide")
    value = _sexagesimal(text.lower())
    if not -12 <= value <= 12:
        raise ValueError(f"{value:g} h : doit être entre -12 et +12")
    return value


def dms(degrees):
    """Degrés décimaux -> +05°23′28.0″ (arrondi au dixième de seconde, sans jamais afficher 60.0″)."""
    sign = "-" if degrees < 0 else "+"
    tenths = round(abs(degrees) * 36000)
    d, rest = divmod(tenths, 36000)
    m, s = divmod(rest, 600)
    return f"{sign}{d:02d}°{m:02d}′{s / 10:04.1f}″"


# -- briques de saisie ---------------------------------------------------------------------------
def prompt(client, text, default=None):
    """Une ligne de saisie. Entrée = valeur par défaut ; 'annuler' = retour au menu."""
    suffix = f" [{default}]" if default is not None else ""
    line = ask(client, f"{text}{suffix} : ").strip()
    if line.lower() in ("annuler", "cancel"):
        raise Cancelled()
    return line if line else (default if default is not None else "")


def prompt_parsed(client, text, parser, default=None, help_text=""):
    while True:
        raw = prompt(client, text, default)
        try:
            return parser(str(raw))
        except ValueError as error:
            print(f"   ✗ {error}" + (f"\n{help_text}" if help_text else ""))


def prompt_choice(client, text, options, default):
    """options : liste de (clé, libellé). Accepte la clé ou le début du libellé."""
    for key, label in options:
        print(f"  {key:>2}  {label}")
    keys = {key: key for key, _ in options}
    while True:
        raw = prompt(client, text, default).lower()
        if raw in keys:
            return keys[raw]
        matches = [key for key, label in options if label.lower().startswith(raw)] if raw else []
        if len(matches) == 1:
            return matches[0]
        print(f"   ✗ choix invalide : {', '.join(keys)}")


def prompt_yes(client, text, default=False):
    hint = "O/n" if default else "o/N"
    while True:
        raw = ask(client, f"{text} [{hint}] : ").strip().lower()
        if raw in ("annuler", "cancel"):
            raise Cancelled()
        if raw == "":
            return default
        if raw in ("o", "oui", "y", "yes"):
            return True
        if raw in ("n", "non", "no"):
            return False
        print("   ✗ réponds par o ou n")


RA_HELP = """   RA (J2000, en HEURES) - formats acceptés :
        5.5881         heures décimales
        05h35m17.3s    heures, minutes, secondes
        05:35:17.3     idem avec « : »
        83.82d         en DEGRÉS (aussi 83.82° ), converti en heures
      entre 0 et 24 h. Exemple M42 : 05h35m17.3s"""
DEC_HELP = """   Dec (J2000, en DEGRÉS) - formats acceptés :
        -5.3911        degrés décimaux (signe - pour le sud)
        -05d23m28s     degrés, minutes, secondes (aussi -05°23'28")
        -05:23:28      idem avec « : »
      entre -90 et +90. Exemple M42 : -05d23m28s"""
RA_SHORT = "      exemples : 05h35m17.3s   5.5881   83.82d"
DEC_SHORT = "      exemples : -05d23m28s   -5.3911   +41:16:09"
HA_SHORT = "      exemples : +0.5   -2   +1:30"
HA_HELP = """   Angle horaire en HEURES, signé (1 h = 15° de rotation RA) :
        +0.5   -2   +1:30
      positif = à l'ouest du méridien, négatif = à l'est."""


# -- assistants de saisie (un par commande) ------------------------------------------------------
def wizard_discover(client, args):
    name = prompt(client, "Détail des propriétés : nom exact d'un device, 'all', ou Entrée pour la liste seule", "")
    args.device = None if name in ("", "all") else name
    args.all = name == "all"
    args.json = None


def wizard_connect(client, args):
    args.select_first = True   # ordre validé : agents d'abord, devices ensuite
    args.no_agents = False
    print("Ordre : sélection des agents, puis connexion des devices (mesuré sur le matériel : l'inverse donne Alert).")


def wizard_disconnect(client, args):
    args.reset_agents = prompt_yes(client, "Remettre aussi les listes des agents sur NONE (retour à froid)", False)


def wizard_watch(client, args):
    args.seconds = prompt_parsed(client, "Durée du suivi en secondes", float, "30")


def wizard_slew(client, args):
    args.ra = args.dec = args.ha = None
    args.epoch = "auto"
    print("Cible du pointage :")
    choice = prompt_choice(client, "Choix", [
        ("1", "Coordonnées J2000 à saisir (RA / Dec)"),
        ("2", "Objet connu (" + ", ".join(sorted(TARGETS)) + ")"),
        ("3", "NORD : point circumpolaire calculé maintenant (angle horaire +0,5 h, Dec +70°) : peu de rotation"),
        ("4", "UP : point haut dans le ciel calculé maintenant (angle horaire +0,5 h, Dec +20°)"),
        ("5", "Angle horaire + Dec (rotation RA relative au méridien, calculé maintenant)"),
    ], "1")

    if choice == "1":
        print(RA_HELP)
        args.ra = prompt_parsed(client, "   RA ", parse_ra, help_text=RA_SHORT)
        print(DEC_HELP)
        args.dec = prompt_parsed(client, "   Dec", parse_dec, help_text=DEC_SHORT)
        print(f"   -> RA {hms(args.ra)} ({args.ra:.5f} h)   Dec {dms(args.dec)} ({args.dec:+.5f}°)   [J2000]")
    elif choice == "2":
        names = sorted(TARGETS)
        args.target = prompt_choice(client, "Objet", [(str(i + 1), n) for i, n in enumerate(names)], "1")
        args.target = names[int(args.target) - 1]
    elif choice == "3":
        args.target = "NORD"
    elif choice == "4":
        args.target = "UP"
    else:
        print(HA_HELP)
        args.ha = prompt_parsed(client, "   Angle horaire", parse_hour_angle, help_text=HA_SHORT)
        print(f"   Dec J2000 (défaut 70° : reste près du pôle ; minimum {HA_MIN_DEC:g}° sans --force)")
        args.dec = prompt_parsed(client, "   Dec", parse_dec, "70", help_text=DEC_SHORT)

    print("Chemin d'envoi :")
    args.via = {"1": "agent", "2": "mount"}[prompt_choice(client, "Choix", [
        ("1", "Mount Agent (le chemin du SaaS)"), ("2", "Monture directement (driver)")], "1")]
    args.refine = prompt_yes(client, "Slew de raffinement ensuite (mêmes coordonnées renvoyées : 2-7' -> moins de 0,2')", True)
    args.allow_sun = prompt_yes(client, "Aucun instrument optique monté (autorise un pointage près du Soleil)", False)
    args.execute = False
    args.yes = False
    args.force = False
    args._plan = True


def wizard_focuser(client, args):
    args.move = args.position = None
    args.back = False
    choice = prompt_choice(client, "Action", [
        ("1", "Lecture seule (position, limites)"),
        ("2", "Déplacement relatif en pas (>0 vers l'extérieur, <0 vers l'intérieur)"),
        ("3", "Position absolue (en pas)"),
    ], "1")
    if choice == "2":
        args.move = prompt_parsed(client, "Nombre de pas (signé, ex. 500 ou -200)", float)
    elif choice == "3":
        args.position = prompt_parsed(client, "Position visée (pas)", float)
    if choice != "1":
        args.max_steps = prompt_parsed(client, "Déplacement maximal accepté (pas)", float, f"{args.max_steps:g}")
        args.back = prompt_yes(client, "Revenir ensuite à la position de départ (mesure le jeu mécanique)", False)
    args.execute = False
    args.yes = False
    args._plan = choice != "1"


def wizard_capture(client, args):
    args.exposure = prompt_parsed(client, "Durée d'une pose (secondes)", float, f"{args.exposure:g}")
    if args.exposure > args.max_exposure and prompt_yes(client, f"Pose de plus de {args.max_exposure:g} s : l'autoriser", False):
        args.max_exposure = args.exposure
    args.count = int(prompt_parsed(client, "Nombre de poses", float, f"{args.count}"))
    args.frame = prompt_choice(client, "Type d'image", [(k[0], k) for k in FRAME_ITEMS], args.frame[0])
    args.frame = next(k for k in FRAME_ITEMS if k.startswith(args.frame))
    if args.frame == "dark":
        print("   Dark : bouchon sur la caméra / le tube.")
    args.execute = False
    args._plan = True


WIZARDS = {"discover": wizard_discover, "connect": wizard_connect, "disconnect": wizard_disconnect,
           "watch": wizard_watch, "slew": wizard_slew, "focuser": wizard_focuser, "capture": wizard_capture}


# -- état affiché et étape suggérée --------------------------------------------------------------
def _connected(client, device):
    conn = client.prop(device, "CONNECTION") if device else None
    return bool(conn and conn["items"].get("CONNECTED") is True)


def status_line(client, args):
    roles = resolve_roles(client, args, verbose=False)
    parts = []
    for role in ("mount", "capture", "guider", "focuser"):
        device = roles[role]
        if not device:
            parts.append(f"{role}: introuvable")
            continue
        text = "connecté" if _connected(client, device) else "déconnecté"
        if role == "mount" and _connected(client, device):
            parked, _ = park_state(client, device)
            eq = client.prop(device, "MOUNT_EQUATORIAL_COORDINATES")
            text += ", parquée" if parked else (", déparquée" if parked is False else "")
            if eq and eq["state"] == "Busy":
                text += ", EN MOUVEMENT"
        parts.append(f"{role}: {text}")
    return "  |  ".join(parts), roles


def suggested(client, roles):
    if not any(_connected(client, d) for d in roles.values()):
        return "connect"
    mount = roles["mount"]
    if mount and _connected(client, mount) and park_state(client, mount)[0] is True:
        return "unpark"
    return "slew"


def print_menu(client, args):
    status, roles = status_line(client, args)
    next_step = suggested(client, roles)
    print("\n" + "=" * 78)
    print(f"État : {status}")
    print("-" * 78)
    for number, (name, label) in enumerate(MENU, 1):
        print(f"  {number:>2}  {name:11} {label}{'   <-- étape suggérée' if name == next_step else ''}")
    print(f"   0  {'exit':11} Quitter le script   (Ctrl+C pendant une commande : retour au menu)")
    print("=" * 78)


def mount_is_moving(client, args):
    roles = resolve_roles(client, args, verbose=False)
    mount = roles["mount"]
    eq = client.prop(mount, "MOUNT_EQUATORIAL_COORDINATES") if mount else None
    return mount, bool(eq and eq["state"] == "Busy")


def run_command(client, base_args, name):
    args = copy.copy(base_args)
    args._plan = False
    try:
        if name in WIZARDS:
            WIZARDS[name](client, args)
        ACTIONS[name](client, args)
        # slew / focuser / capture : la première passe est une SIMULATION, l'envoi réel se décide ensuite
        if getattr(args, "_plan", False) and not args.execute:
            if prompt_yes(client, "\nRelancer en RÉEL avec ces mêmes paramètres", False):
                args.execute = True
                ACTIONS[name](client, args)
    except Cancelled:
        print("Annulé.")
    except SystemExit as stop:
        if isinstance(stop.code, str):
            print(f"\n✗ {stop.code}")
    except KeyboardInterrupt:
        print("\nInterrompu : retour au menu.")


def resolve_menu_choice(text):
    word = text.strip().lower()
    if word in QUIT_WORDS:
        return "exit"
    if word in HELP_WORDS or word == "":
        return "help"
    names = [name for name, _ in MENU]
    if word.isdigit() and 1 <= int(word) <= len(names):
        return names[int(word) - 1]
    if word in names:
        return word
    matches = [n for n in names if n.startswith(word)]
    return matches[0] if len(matches) == 1 else None


def interactive(client, base_args):
    print("\nMode interactif : tape le numéro ou le nom d'une commande. Dans une saisie : Entrée = valeur par défaut, "
          "'annuler' = retour au menu.")
    do_discover_quiet(client)
    last_interrupt = 0.0
    while True:
        print_menu(client, base_args)
        try:
            line = ask(client, "\ncommande> ")
        except KeyboardInterrupt:
            if time.monotonic() - last_interrupt < 2.0:
                line = "exit"
            else:
                last_interrupt = time.monotonic()
                print("\n(Ctrl+C : tape 'exit' ou 0 pour quitter, ou Ctrl+C encore une fois)")
                continue
        except EOFError:
            line = "exit"
        name = resolve_menu_choice(line)
        if name == "help":
            continue
        if name is None:
            word = line.strip().lower()
            close = [n for n, _ in MENU if n.startswith(word)] if word else []
            print(f"Commande {'ambiguë' if len(close) > 1 else 'inconnue'} : '{line.strip()}'"
                  f"{' (' + ', '.join(close) + ')' if len(close) > 1 else ''}. Numéro, nom complet, ou 'exit'.")
            continue
        if name == "exit":
            mount, moving = mount_is_moving(client, base_args)
            if moving:
                print(f"/!\\ {mount} est encore en mouvement.")
                try:
                    if prompt_yes(client, "L'arrêter avant de quitter (MOUNT_ABORT_MOTION)", True):
                        abort = find_item(client.prop(mount, "MOUNT_ABORT_MOTION"), "ABORT")
                        if abort:
                            client.set_switch(mount, "MOUNT_ABORT_MOTION", abort)
                            client.pump(1)
                            print("MOUNT_ABORT_MOTION envoyé.")
                except (Cancelled, EOFError, KeyboardInterrupt):
                    pass
            print("Au revoir.")
            return
        print(f"\n>>> {name}")
        run_command(client, base_args, name)
        print(f"\n--- {name} terminé ---")



DEFAULT_PORT = 9624


def read_line(text):
    """Saisie avant connexion (pas encore de client INDIGO, donc pas de keepalive à envoyer)."""
    sys.stdout.write(text)
    sys.stdout.flush()
    line = sys.stdin.readline()
    if line == "":
        raise EOFError("stdin fermé")
    return line.strip()


def parse_endpoint(text, default_port):
    """'10.41.0.1', '10.41.0.1:9624' ou 'host port' -> (host, port). Lève ValueError si invalide."""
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
        raise ValueError("adresse invalide (exemples : 192.168.1.19, 10.41.0.1:9624, indigo.local)")
    if port is None or not str(port).strip():
        return host, default_port
    try:
        number = int(str(port).strip())
    except ValueError:
        raise ValueError(f"port '{port}' invalide : un nombre entre 1 et 65535") from None
    if not 1 <= number <= 65535:
        raise ValueError(f"port {number} invalide : entre 1 et 65535")
    return host, number


def ask_endpoint(host=None, port=None, previous_port=None):
    """Demande l'adresse et le port du serveur INDIGO s'ils manquent. Entrée sur le port = le précédent, sinon 9624."""
    default_port = previous_port or port or DEFAULT_PORT
    while True:
        if host is None:
            text = read_line("Adresse du serveur INDIGO (IP ou nom, ex. 192.168.1.19 ; 'exit' pour quitter) : ")
            if text.lower() in ("exit", "quit", "q", "0"):
                raise EOFError("abandon")
            try:
                host, parsed_port = parse_endpoint(text, None)
            except ValueError as error:
                print(f"   ✗ {error}")
                host = None
                continue
            if parsed_port is not None:   # "host:port" saisi d'un coup
                port = parsed_port
        if port is None:
            text = read_line(f"Port du serveur INDIGO [{default_port}] : ")
            try:
                _, port = parse_endpoint(f"{host}:{text}" if text else host, default_port)
            except ValueError as error:
                print(f"   ✗ {error}")
                continue
        return host, port


def main():
    parser = argparse.ArgumentParser(description="Sonde INDIGO (découverte, connexion, déparcage, slew, suivi)")
    parser.add_argument("host", nargs="?", help="adresse du serveur INDIGO ; absente : le script la demande")
    parser.add_argument("port", nargs="?", type=int, help="port du serveur INDIGO (défaut proposé : 9624) ; absent : le script le demande")
    parser.add_argument("action", nargs="?", default="menu",
                        choices=["menu", "discover", "connect", "disconnect", "unpark", "slew", "watch", "stop", "focuser", "park", "capture"],
                        help="sans action (ou 'menu') : mode interactif, plusieurs commandes à la suite")
    parser.add_argument("-v", "--verbose", action="store_true", help="affiche chaque message envoyé")
    parser.add_argument("--mount")
    parser.add_argument("--capture")
    parser.add_argument("--guider")
    parser.add_argument("--focuser")
    parser.add_argument("--device", help="discover : détaille toutes les propriétés de ce device")
    parser.add_argument("--all", action="store_true", help="discover : détaille tous les devices (long)")
    parser.add_argument("--json", help="discover : écrit toutes les propriétés dans ce fichier JSON")
    parser.add_argument("--no-agents", action="store_true", help="connect : ne touche pas aux listes des agents")
    parser.add_argument("--select-first", action="store_true", help="connect : renseigne les agents AVANT de connecter les devices")
    parser.add_argument("--reset-agents", action="store_true", help="disconnect : remet aussi les listes des agents sur NONE")
    parser.add_argument("--select-wait", type=float, default=20, help="connect/slew : attente max (s) de chaque sélection dans un agent")
    parser.add_argument("--target", choices=sorted(TARGETS) + ["UP", "NORD"], default="M42",
                        help="slew : M42, M31, POLARIS (rotation minimale), NORD (Dec +70°, test de jour, rotation modérée) "
                             "ou UP (Dec +20°, grand déplacement)")
    parser.add_argument("--ra", type=float, help="slew : RA J2000 en heures décimales (avec --dec)")
    parser.add_argument("--dec", type=float, help="slew : Dec J2000 en degrés (avec --ra)")
    parser.add_argument("--ha", type=float, help="slew : angle horaire visé en heures (+ = ouest du méridien, 1 h = 15° de rotation RA), "
                                                  "avec --dec (70 par défaut, minimum 55)")
    parser.add_argument("--refine", action="store_true", help="slew : renvoie une seconde fois les mêmes coordonnées après l'arrivée")
    parser.add_argument("--max-steps", type=float, default=1000, help="focuser : déplacement maximal accepté en pas (défaut 1000)")
    parser.add_argument("--epoch", choices=["auto", "jnow", "j2000"], default="auto",
                        help="slew : équinoxe envoyé (auto = MOUNT_EPOCH de la monture)")
    parser.add_argument("--via", choices=["mount", "agent"], default="mount",
                        help="slew : directement sur la monture, ou via le Mount Agent (chemin du SaaS)")
    parser.add_argument("--execute", action="store_true", help="slew / focuser : envoie réellement l'ordre")
    parser.add_argument("--move", type=float, help="focuser : déplacement relatif en pas (>0 extérieur, <0 intérieur) ; utiliser --move=-200")
    parser.add_argument("--position", type=float, help="focuser : position absolue visée")
    parser.add_argument("--beep", choices=["on", "off"], help="focuser : active/désactive le bip de l'EAF pendant les mouvements (preuve sonore que le moteur tourne)")
    parser.add_argument("--back", action="store_true", help="focuser : revient ensuite à la position initiale (mesure le jeu mécanique)")
    parser.add_argument("--exposure", type=float, default=2.0, help="capture : durée d'une pose en secondes (défaut 2)")
    parser.add_argument("--count", type=int, default=1, help="capture : nombre de poses (défaut 1)")
    parser.add_argument("--frame", choices=sorted(FRAME_ITEMS), default="dark", help="capture : type d'image (défaut dark : bouchon sur la caméra)")
    parser.add_argument("--max-exposure", type=float, default=10.0, help="capture : pose maximale acceptée en secondes (défaut 10)")
    parser.add_argument("--blob", choices=["url", "never"], default="url", help="capture : url = demande le chemin de l'image (défaut), never = ne demande rien")
    parser.add_argument("--allow-sun", action="store_true", help="slew : autorise une cible proche du Soleil (aucune optique montée)")
    parser.add_argument("--force", action="store_true", help="slew : ignore le seuil d'altitude")
    parser.add_argument("--yes", action="store_true", help="slew : pas de confirmation interactive")
    parser.add_argument("--timeout", type=float, default=300, help="slew : durée max d'attente (s)")
    parser.add_argument("--seconds", type=float, default=30, help="watch : durée du suivi (s)")
    args = parser.parse_args()

    # Adresse / port absents de la ligne de commande : demandés ici, et redemandés si la connexion échoue
    host, port = args.host, args.port
    previous_port = None
    asked = host is None or port is None
    if asked:
        print("Sonde INDIGO : adresse du serveur non fournie en argument.")
    while True:
        try:
            if host is None or port is None:
                host, port = ask_endpoint(host, port, previous_port)
            client = Client(host, port, args.verbose)
            break
        except (EOFError, KeyboardInterrupt):
            sys.exit("\nAbandon." if asked else None)
        except OSError as error:
            if not asked:
                sys.exit(f"Connexion impossible à {host}:{port} : {error}")
            print(f"   ✗ Connexion impossible à {host}:{port} : {error}")
            host, port, previous_port = None, None, port   # on redemande tout ; le port précédent devient le défaut
    if asked:
        print(f"Connecté à {host}:{port}.")
    args.host, args.port = host, port

    try:
        if args.action == "menu":
            interactive(client, args)
        else:
            ACTIONS[args.action](client, args)
    except ConnectionError as error:
        sys.exit(f"Erreur : {error}")
    finally:
        client.sock.close()


if __name__ == "__main__":
    main()
