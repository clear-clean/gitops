#!/usr/bin/env python3
"""Legt in Forgejo an, was sich nicht per Helm-Chart beschreiben laesst.

Laeuft als Kubernetes-Job nach jedem Ausrollen dieses Skripts und ist
idempotent: Vorhandenes bleibt, Fehlendes wird angelegt. Geloescht wird nichts.

  - Organisation clearclean und privates Repository tickets
  - Labels fuer Bereich und Status
  - Benutzer agentsmith, ueber das Team "agents": Issues schreiben, Code nur
    lesen. Er kann damit weder pushen noch mergen.

Tokens werden bewusst NICHT erzeugt. Nur Standardbibliothek.
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("FORGEJO_URL", "http://forgejo-http.forgejo.svc.cluster.local:3000")
ADMIN_USER = os.environ["ADMIN_USERNAME"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
AGENT_USER = "agentsmith"
AGENT_EMAIL = os.environ["AGENT_EMAIL"]
AGENT_PASSWORD = os.environ["AGENT_PASSWORD"]

ORG = "clearclean"
REPO = "tickets"
TEAM = "agents"
# Rechte des Teams je Bereich; was fehlt, ist gesperrt.
TEAM_UNITS = {"repo.code": "read", "repo.issues": "write"}

# Name, Farbe, Beschreibung. Labels mit "/" sind exklusiv: je Gruppe nur eines.
LABELS = [
    ("bereich/monitoring", "#1d76db", "Metriken, Logs, Traces"),
    ("bereich/agenten", "#5319e7", "Agenten und MCP"),
    ("bereich/betrieb", "#0e8a16", "Betrieb und Sicherheit"),
    ("bereich/doku", "#c5def5", "Dokumentation"),
    ("status/entscheidung-offen", "#fbca04", "Wartet auf eine Entscheidung"),
    ("status/in-arbeit", "#0075ca", "Wird gerade bearbeitet"),
    ("status/blockiert", "#b60205", "Kann gerade nicht weitergehen"),
]

_AUTH = "Basic " + base64.b64encode(f"{ADMIN_USER}:{ADMIN_PASSWORD}".encode()).decode()


def api(method, path, body=None):
    """Ruft die Forgejo-API auf. Gibt (Status, JSON oder None) zurueck."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{BASE}/api/v1{path}", data=data, method=method)
    req.add_header("Authorization", _AUTH)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, None


def must(result, what):
    status, payload = result
    if status not in (200, 201, 204):
        message = payload.get("message") if isinstance(payload, dict) else payload
        sys.exit(f"FEHLER: {what}: HTTP {status}: {message}")
    return payload


def ensure(what, get_path, post_path, body):
    """Legt ein Objekt an, falls es fehlt. Nur 404 gilt als fehlend."""
    status, payload = api("GET", get_path)
    if status == 404:
        must(api("POST", post_path, body), f"{what} anlegen")
        print(f"angelegt  {what}")
    else:
        must((status, payload), f"{what} lesen")
        print(f"ok        {what}")


def wait_for_forgejo(timeout=600):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/api/healthz", timeout=5) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    sys.exit("FEHLER: Forgejo ist nicht erreichbar")


def ensure_labels():
    path = f"/repos/{ORG}/{REPO}/labels"
    existing = {label["name"] for label in must(api("GET", f"{path}?limit=50"), "Labels lesen")}
    for name, color, description in LABELS:
        if name not in existing:
            must(api("POST", path, {"name": name, "color": color,
                                    "description": description, "exclusive": True}),
                 f"Label {name} anlegen")
            print(f"angelegt  Label {name}")


def ensure_team():
    path = f"/orgs/{ORG}/teams"
    teams = must(api("GET", f"{path}?limit=50"), "Teams lesen")
    team = next((t for t in teams if t["name"] == TEAM), None)
    if team is None:
        team = must(api("POST", path, {
            "name": TEAM,
            "description": "Agenten: Issues schreiben, Code lesen",
            "permission": "read",
            "units_map": TEAM_UNITS,
            "includes_all_repositories": False,
            "can_create_org_repo": False,
        }), "Team anlegen")
        print(f"angelegt  Team {TEAM}")
    must(api("PUT", f"/teams/{team['id']}/repos/{ORG}/{REPO}"), "Repository dem Team zuordnen")
    must(api("PUT", f"/teams/{team['id']}/members/{AGENT_USER}"), "Agent ins Team aufnehmen")
    print(f"ok        {AGENT_USER} im Team {TEAM}")


def main():
    wait_for_forgejo()
    ensure(f"Organisation {ORG}", f"/orgs/{ORG}", "/orgs",
           {"username": ORG, "full_name": "Clear & Clean", "visibility": "private"})
    ensure(f"Repository {ORG}/{REPO}", f"/repos/{ORG}/{REPO}", f"/orgs/{ORG}/repos",
           {"name": REPO, "description": "Aufgaben und Entscheidungen",
            "private": True, "auto_init": True, "default_branch": "main"})
    ensure_labels()
    ensure(f"Benutzer {AGENT_USER}", f"/users/{AGENT_USER}", "/admin/users",
           {"username": AGENT_USER, "full_name": "Agent Smith", "email": AGENT_EMAIL,
            "password": AGENT_PASSWORD, "must_change_password": False,
            "visibility": "private"})
    ensure_team()
    print("fertig")


if __name__ == "__main__":
    main()
