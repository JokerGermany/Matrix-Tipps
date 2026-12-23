#!/usr/bin/env python3
"""Kickt alle Mitglieder aus einem Matrix-Raum (ohne --execute nur Probelauf).

Benötigt Python 3.8+, keine Zusatzpakete.

Beispiele:
  ./matrix_kick_all.py -s https://matrix.example.org -r '#raum:example.org'
  ./matrix_kick_all.py -s https://matrix.example.org \\
      -r 'https://matrix.to/#/!abc:example.org?via=example.org'
  ./matrix_kick_all.py -s https://matrix.example.org -r '!abc:example.org' \\
      --keep @bot:example.org --lock --execute

Das Access-Token kommt aus der Umgebungsvariable MATRIX_TOKEN oder wird
verdeckt abgefragt.
"""
import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_RETRIES = 8


class MatrixError(Exception):
    def __init__(self, status, errcode, message):
        super().__init__(f"HTTP {status} {errcode}: {message}")
        self.status = status
        self.errcode = errcode


class Client:
    def __init__(self, server, token):
        self.base = server.rstrip("/") + "/_matrix/client/v3"
        self.token = token

    def call(self, method, *path, body=None):
        url = self.base + "".join(
            "/" + urllib.parse.quote(part, safe="") for part in path)
        data = None if body is None else json.dumps(body).encode()
        for attempt in range(MAX_RETRIES):
            req = urllib.request.Request(url, data=data, method=method, headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
                "User-Agent": "matrix-kick-all/1.0",
            })
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as err:
                try:
                    info = json.loads(err.read())
                except ValueError:
                    info = {}
                if not isinstance(info, dict):
                    info = {}
                if err.code == 429 and attempt < MAX_RETRIES - 1:
                    wait = self._retry_delay(err, info, attempt)
                    print(f"  Rate-Limit, warte {wait:.1f} s ...")
                    time.sleep(wait)
                    continue
                raise MatrixError(err.code, info.get("errcode", "?"),
                                  info.get("error", err.reason)) from None

    @staticmethod
    def _retry_delay(err, info, attempt):
        try:
            return float(err.headers["Retry-After"]) + 0.1
        except (TypeError, ValueError):
            pass
        if "retry_after_ms" in info:
            return info["retry_after_ms"] / 1000 + 0.1
        return min(2 ** attempt, 60)

    def state(self, room, event_type, default=None):
        try:
            return self.call("GET", "rooms", room, "state", event_type)
        except MatrixError as err:
            if err.status == 404 and default is not None:
                return default
            raise


def parse_room(value):
    """Macht aus Raum-ID, Alias oder matrix.to-Link eine Raum-ID bzw. einen Alias."""
    room = value.strip()
    if room.lower().startswith(("https://matrix.to/", "http://matrix.to/")):
        # Aufbau: https://matrix.to/#/<Raum>[/<Event>][?via=...]
        fragment = room.partition("#")[2].lstrip("/")
        room = urllib.parse.unquote(fragment.split("?")[0].split("/")[0])
    if len(room) < 2 or room[0] not in "!#":
        raise argparse.ArgumentTypeError(
            f"'{value}' ist keine Raum-ID (!...), kein Alias (#...) "
            "und kein matrix.to-Link auf einen Raum")
    return room


def get_creators(client, room):
    """Ab Raumversion 12 haben Ersteller unbegrenzte Rechte."""
    for event in client.call("GET", "rooms", room, "state"):
        if event["type"] == "m.room.create" and event.get("state_key") == "":
            content = event["content"]
            version = content.get("room_version", "1")
            if version.isdigit() and int(version) >= 12:
                return {event["sender"], *content.get("additional_creators", [])}
    return set()


def canonical_aliases(content):
    return {a for a in [content.get("alias"), *content.get("alt_aliases", [])] if a}


def remove_aliases(client, room, aliases):
    """Löscht Aliase und trägt sie aus den Raumadressen aus. Gibt Fehlerzahl zurück."""
    failed = 0
    deleted = set()
    for alias in aliases:
        try:
            client.call("DELETE", "directory", "room", alias)
            deleted.add(alias)
            print(f"Alias freigegeben: {alias}")
        except (MatrixError, OSError) as err:
            failed += 1
            print(f"FEHLER bei Alias {alias}: {err}", file=sys.stderr)
    # Neu lesen: Manche Server tragen gelöschte Aliase schon selbst aus.
    try:
        content = client.state(room, "m.room.canonical_alias", default={})
        if canonical_aliases(content) & deleted:
            new = dict(content)
            if new.get("alias") in deleted:
                del new["alias"]
            if "alt_aliases" in new:
                new["alt_aliases"] = [a for a in new["alt_aliases"] if a not in deleted]
            client.call("PUT", "rooms", room, "state", "m.room.canonical_alias", body=new)
            print("Gelöschte Aliase aus den Raumadressen ausgetragen.")
    except (MatrixError, OSError) as err:
        failed += 1
        print(f"FEHLER beim Austragen der Raumadressen: {err}", file=sys.stderr)
    return failed


def main():
    p = argparse.ArgumentParser(
        description="Kickt alle Mitglieder aus einem Matrix-Raum.")
    p.add_argument("-s", "--server", required=True,
                   help="Homeserver-URL, z. B. https://matrix.example.org")
    p.add_argument("-r", "--room", required=True, type=parse_room,
                   help="Raum-ID (!...), Alias (#...) oder matrix.to-Link, "
                        "immer in einfachen Anführungszeichen")
    p.add_argument("--keep", nargs="+", action="extend", default=[],
                   metavar="@USER:SERVER", help="Diese Nutzer nicht kicken")
    p.add_argument("--reason", default="", help="Begründung für den Kick")
    p.add_argument("--lock", action="store_true",
                   help="Raum vorher auf 'nur mit Einladung' stellen")
    p.add_argument("--remove-aliases", action="store_true",
                   help="Aliase auf dem eigenen Homeserver löschen, übrige nur auflisten")
    p.add_argument("--execute", action="store_true",
                   help="Wirklich kicken (sonst nur Probelauf)")
    args = p.parse_args()

    if not args.server.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        p.error("--server muss mit https:// beginnen")

    token = os.environ.get("MATRIX_TOKEN") or getpass.getpass("Access-Token: ")
    client = Client(args.server, token.strip())

    me = client.call("GET", "account", "whoami")["user_id"]
    room = args.room
    if room.startswith("#"):
        room = client.call("GET", "directory", "room", room)["room_id"]

    creators = get_creators(client, room)
    levels = client.state(room, "m.room.power_levels", default={})

    def power(user):
        if user in creators:
            return float("inf")
        return int(levels.get("users", {}).get(user, levels.get("users_default", 0)))

    my_power = power(me)
    needed = int(levels.get("kick", 50))
    name = client.state(room, "m.room.name", default={"name": "(ohne Namen)"})
    print(f"Raum:   {name.get('name')} [{room}]")
    print(f"Konto:  {me} (Level {my_power}, zum Kicken nötig: {needed})")
    if my_power < needed:
        sys.exit("Abbruch: Deine Rechte in diesem Raum reichen nicht zum Kicken.")

    members = [e["state_key"] for e in client.call("GET", "rooms", room, "members")["chunk"]
               if e["content"].get("membership") in ("join", "invite")]
    keep = set(args.keep)
    for user in sorted(keep - set(members)):
        print(f"Hinweis: --keep {user} ist nicht im Raum (Tippfehler?)")

    targets, protected = [], []
    for user in sorted(members):
        if user == me or user in keep:
            continue
        (targets if power(user) < my_power else protected).append(user)

    print(f"\nZu kicken ({len(targets)}, inkl. offener Einladungen):")
    for user in targets:
        print("  " + user)
    if protected:
        print(f"\nNicht kickbar, gleiches oder höheres Level ({len(protected)}):")
        for user in protected:
            print("  " + user)

    join_rule = client.state(room, "m.room.join_rules", default={"join_rule": "invite"})
    if join_rule.get("join_rule") != "invite" and not args.lock:
        print(f"\nAchtung: Beitrittsregel ist '{join_rule.get('join_rule')}'. Gekickte "
              "können evtl. sofort zurückkommen (siehe --lock).")

    aliases = []
    if args.remove_aliases:
        aliases = sorted(client.call("GET", "rooms", room, "aliases")["aliases"])
        canonical = client.state(room, "m.room.canonical_alias", default={})
        foreign = sorted(canonical_aliases(canonical) - set(aliases))
        print(f"\nFreizugebende Aliase ({len(aliases)}):")
        for alias in aliases:
            print("  " + alias)
        if foreign:
            print(f"\nNicht über deinen Homeserver löschbar ({len(foreign)}):")
            for alias in foreign:
                print("  " + alias)

    if not args.execute:
        print("\nProbelauf, nichts geändert. Zum Ausführen --execute anhängen.")
        return
    if not targets and not aliases:
        print("\nNiemand zu kicken, keine Aliase freizugeben.")
        return
    question = f"{len(targets)} Nutzer wirklich kicken"
    if aliases:
        question += f" und {len(aliases)} Aliase löschen"
    if input(f"\n{question}? 'ja' eingeben: ").strip().lower() != "ja":
        sys.exit("Abgebrochen.")

    if args.lock:
        client.call("PUT", "rooms", room, "state", "m.room.join_rules",
                    body={"join_rule": "invite"})
        print("Raum ist jetzt nur noch mit Einladung zugänglich.")

    failed = 0
    for i, user in enumerate(targets, 1):
        body = {"user_id": user}
        if args.reason:
            body["reason"] = args.reason
        try:
            client.call("POST", "rooms", room, "kick", body=body)
            print(f"[{i}/{len(targets)}] gekickt: {user}")
        except (MatrixError, OSError) as err:
            failed += 1
            print(f"[{i}/{len(targets)}] FEHLER bei {user}: {err}", file=sys.stderr)
    print(f"\nFertig: {len(targets) - failed} gekickt, {failed} Fehler.")
    alias_failed = remove_aliases(client, room, aliases) if aliases else 0
    if failed or alias_failed:
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except (MatrixError, OSError) as err:
        sys.exit(f"Fehler: {err}")
    except KeyboardInterrupt:
        sys.exit("\nAbgebrochen.")
