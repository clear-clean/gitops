#!/usr/bin/env python3
"""Legt in Forgejo an, was sich nicht per Helm-Chart beschreiben laesst.

Laeuft als Kubernetes-Job nach jedem Ausrollen dieses Skripts und ist
idempotent: Vorhandenes bleibt, Fehlendes wird angelegt. Angeglichen werden nur
Deploy-Key, Branch-Schutz und Webhook des Wikis; geloescht wird nur ein
veralteter Deploy-Key des Wikis.

  - Organisation clearclean und privates Repository tickets
  - Labels fuer Bereich und Status
  - Benutzer agentsmith, ueber das Team "agents": Issues schreiben, Code nur
    lesen. Er kann damit weder pushen noch mergen.
  - Organisation wiki und leeres, privates Repository otterwiki, mit Deploy-Key,
    Schutz von main und Webhook fuer den Abgleich mit dem Otter Wiki. Agenten
    haben darauf keinen Zugriff.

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

WIKI_ORG = "wiki"
WIKI_REPO = "otterwiki"
WIKI_BRANCH = "main"
WIKI_KEY_TITLE = "otterwiki"
WIKI_KEY = open("/bootstrap/wiki-deploy-key.pub").read().strip()
WEBHOOK_URL = os.environ["WEBHOOK_URL"]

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


def ensure_wiki_key():
    path = f"/repos/{WIKI_ORG}/{WIKI_REPO}/keys"
    wanted = WIKI_KEY.split()[:2]
    for key in must(api("GET", path), "Deploy-Keys lesen"):
        if key["title"] != WIKI_KEY_TITLE:
            continue
        if key["key"].split()[:2] == wanted and not key["read_only"]:
            print("ok        Deploy-Key des Wikis")
            return
        must(api("DELETE", f"{path}/{key['id']}"), "veralteten Deploy-Key entfernen")
    must(api("POST", path, {"title": WIKI_KEY_TITLE, "key": WIKI_KEY, "read_only": False}),
         "Deploy-Key anlegen")
    print("angelegt  Deploy-Key des Wikis (Schreibrecht)")


def ensure_wiki_protection():
    """Direkt auf main pushen darf nur der Deploy-Key, mergen nur der Admin."""
    path = f"/repos/{WIKI_ORG}/{WIKI_REPO}/branch_protections"
    rule = {
        "enable_push": True,
        "enable_push_whitelist": True,
        "push_whitelist_deploy_keys": True,
        "push_whitelist_usernames": [],
        "push_whitelist_teams": [],
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": [ADMIN_USER],
        "merge_whitelist_teams": [],
        "apply_to_admins": True,
    }
    status, payload = api("GET", f"{path}/{WIKI_BRANCH}")
    if status == 404:
        must(api("POST", path, {"rule_name": WIKI_BRANCH, **rule}), "Branch-Schutz anlegen")
        print("angelegt  Branch-Schutz main (Wiki)")
        return
    must((status, payload), "Branch-Schutz lesen")
    must(api("PATCH", f"{path}/{WIKI_BRANCH}", rule), "Branch-Schutz angleichen")
    print("ok        Branch-Schutz main (Wiki)")


def ensure_wiki_webhook():
    path = f"/repos/{WIKI_ORG}/{WIKI_REPO}/hooks"
    body = {
        "active": True,
        "events": ["push"],
        "branch_filter": WIKI_BRANCH,
        "config": {"url": WEBHOOK_URL, "content_type": "json", "http_method": "post"},
    }
    # Erkannt am Host; die Adresse selbst ist geheim und wird nie ausgegeben.
    host = WEBHOOK_URL.split("/")[2]
    for hook in must(api("GET", path), "Webhooks lesen"):
        if host in hook.get("config", {}).get("url", ""):
            must(api("PATCH", f"{path}/{hook['id']}", body), "Webhook angleichen")
            print("ok        Webhook zum Wiki")
            return
    must(api("POST", path, {"type": "forgejo", **body}), "Webhook anlegen")
    print("angelegt  Webhook zum Wiki")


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
    ensure(f"Organisation {WIKI_ORG}", f"/orgs/{WIKI_ORG}", "/orgs",
           {"username": WIKI_ORG, "full_name": "Wiki", "visibility": "private"})
    # Leer (kein auto_init): den ersten Stand liefert das Wiki per Push.
    ensure(f"Repository {WIKI_ORG}/{WIKI_REPO}", f"/repos/{WIKI_ORG}/{WIKI_REPO}",
           f"/orgs/{WIKI_ORG}/repos",
           {"name": WIKI_REPO, "description": "Seiten des Otter Wikis. Wird vom Wiki abgeglichen.",
            "private": True, "auto_init": False, "default_branch": WIKI_BRANCH})
    ensure_wiki_key()
    ensure_wiki_protection()
    ensure_wiki_webhook()
    print("fertig")


if __name__ == "__main__":
    main()
