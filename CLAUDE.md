# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository Purpose

This is a GitOps repository managing Kubernetes cluster configuration using **Flux CD**. Flux runs inside each cluster and continuously reconciles the desired state declared here against the actual cluster state.

## Architecture

The repo follows the Flux multi-cluster convention, one directory per cluster:

```
clusters/
  prod/                 # existing cluster (192.168.1.89), Flux v2.7.5
    flux-system/        # Flux bootstrap manifests + one <app>-sync.yaml per app
    <app>/              # manifests / HelmRelease of one app
  dev/                  # dev cluster (192.168.1.92), Flux v2.10.1
    flux-system/
    <app>/
.sops.yaml              # SOPS encryption rules (age)
```

Per cluster, `flux-system/` contains:

- **`gotk-components.yaml`** — Auto-generated Flux component manifests (source-controller, kustomize-controller, helm-controller, notification-controller). Written by `flux bootstrap`.
- **`gotk-sync.yaml`** — Defines the `GitRepository` (SSH, 1m interval) and root `Kustomization` (10m interval) that tell Flux to watch this repo at path `./clusters/<cluster>`.
- **`<app>-sync.yaml`** — A Flux `Kustomization` pointing at `./clusters/<cluster>/<app>`.
- **`kustomization.yaml`** — Kustomize resource list tying the above together. New `*-sync.yaml` files must be listed here.

## Key Conventions

- Application manifests and Helm releases go under `clusters/<cluster>/<app>/`, wired in through a `<app>-sync.yaml` in that cluster's `flux-system/`.
- Both clusters were set up with `flux bootstrap github --personal --path=clusters/<cluster>`. The repo is synced via SSH (`ssh://git@github.com/clear-clean/gitops`); each cluster holds its own read-only deploy key in the secret `flux-system/flux-system`.
- Do **not** hand-edit `gotk-components.yaml` — it is auto-generated. To upgrade Flux on a cluster, re-run `flux bootstrap github` with the same `--path` using the target CLI version.
- Both kubeconfigs use the context name `kubernetes-admin@cluster.local`. Always pass `--kubeconfig` explicitly and check the server address before running `flux` or `kubectl`.
- Traefik uses host ports 80/443 on a single node on both clusters; its `updateStrategy` must keep `maxSurge: 0`, otherwise upgrades deadlock.

## Secrets (SOPS with age)

The repo is public: never commit a secret in plain text.

- Secrets are stored as `*.sops.yaml` and encrypted with age. `.sops.yaml` in the repo root holds the rules (currently only `clusters/dev/`) and encrypts just `data`/`stringData`.
- Flux decrypts them with the Secret `flux-system/sops-age` (created by hand, holds the private key). A Flux `Kustomization` that contains encrypted files needs `spec.decryption` with `provider: sops` and `secretRef.name: sops-age` — see `clusters/dev/flux-system/forgejo-sync.yaml`.
- The private key lives on the admin's machine at `~/Library/Application Support/sops/age/keys.txt`. Never print it or a decrypted value into the conversation; check key names and lengths only.
- Create: write the Secret manifest, then `sops --encrypt --in-place <file>.sops.yaml`. Edit: `sops <file>.sops.yaml`.

## Apps on dev

Routing on dev uses the Gateway API: the Gateway `traefik-gateway` (namespace `traefik`) has the listeners `web` (HTTP) and `websecure` (HTTPS, wildcard certificate for `*.dev.cloud.clearclean.local`). An app attaches an `HTTPRoute` to `websecure` plus a redirect route on `web`; see `clusters/dev/dokuwiki/httproute.yaml`.

- **Gateway API CRDs** come from upstream via `gateway-api-sync.yaml` (Traefik 3.8 needs >= v1.7.0); they are disabled in the Kubespray inventory.
- **PostgreSQL** is provided by the CloudNativePG operator (`clusters/dev/cnpg-operator`). Each app declares its own `Cluster` next to its manifests; the operator generates the Secret `<cluster>-app` (`dbname`, `username`, `password`, `host`, `port`) and the Service `<cluster>-rw`. Do not use Bitnami charts or subcharts.
- **DokuWiki** (`clusters/dev/dokuwiki`): plain manifests with Kustomize and the official image. Config comes from `config/` (hashed ConfigMap, read-only in the wiki), plugins from `init/plugins.txt` (pinned URL + sha256), first-time setup from `init/init-storage.sh`. The admin password hash is in the hand-made Secret `dokuwiki-admin`.
- **Forgejo** (`clusters/dev/forgejo`): Helm chart from `code.forgejo.org/forgejo-helm` via `OCIRepository` (the chart uses `bitnami-common` as a template library only, no Bitnami images or subcharts are deployed), rootless image, database `forgejo-db` via CloudNativePG, admin credentials in `admin-secret.sops.yaml`. Hosts git repositories; tasks live in Vikunja. From outside HTTPS only; SSH is reachable only in-cluster via the ClusterIP service `forgejo-ssh` (used by Otter Wiki). Self-registration, anonymous access and Actions are off.
  - The chart still names its values section `gitea`, env overrides use `FORGEJO__`, metrics are named `gitea_*` and repositories live under `/data/git/gitea-repositories`. That is not a leftover.
  - Forgejo keeps `app.ini` on its volume and the chart only writes the keys present in `gitea.config`; it never removes one. To revert a setting, set the opposite value explicitly.
  - The namespace, database and volume have no prune protection: removing `forgejo-sync.yaml` deletes the data.
- **Forgejo objects** (organisations, repositories, labels, deploy key, branch protection, webhook, agent user and team) are created by the Job `forgejo-bootstrap` running `clusters/dev/forgejo/bootstrap/bootstrap.py`. It is idempotent and Flux recreates the Job when the script or the deploy key changes. It deletes nothing except an outdated deploy key of the wiki. API tokens are deliberately not created by it.
- **Forgejo MCP** (`clusters/dev/forgejo-mcp`): HTTP MCP server for Forgejo at `/mcp`, no token of its own. Each client sends its Forgejo token in `Authorization`; the server offers all tools, including destructive ones, so token scopes and team rights are the only limit. The image is built in `github.com/clear-clean/forgejo-mcp-image` and pinned by digest.
- **Vikunja** (`clusters/dev/vikunja`): plain manifests, official image pinned by digest, database `vikunja-db` via CloudNativePG. Task board (project ClearClean: To-Do, Doing, Done); the column is the status. The MCP server is built in (`/api/v2/mcp`), limited by the permissions of the bot's API token. Registration is off: accounts are created with `vikunja user create` in the pod.
  - Keep `enableServiceLinks: false`: otherwise Kubernetes injects `VIKUNJA_SERVICE_*` variables that Vikunja could read as configuration.
  - Namespace, database and volume carry `kustomize.toolkit.fluxcd.io/prune: disabled`.
- **Otter Wiki** (`clusters/dev/otterwiki`): plain manifests with Kustomize, official image in the unprivileged `-slim` variant (UID 33, port 8080). Settings come from `config.env`, the admin is created by `init/init.sh` via `flask user`, e-mail address and password are in `users-secret.sops.yaml`. Pages live in a git repository on the volume, users in SQLite.
- **Wiki <-> Forgejo sync**: the wiki pushes every change to `wiki/otterwiki` in Forgejo and pulls when Forgejo calls its webhook after a push to `main`. Transport is in-cluster SSH (`forgejo-ssh.forgejo.svc.cluster.local`, port 22) with the deploy key `id_ed25519_forgejo` from `otterwiki/sync-secret.sops.yaml`; the public half is `forgejo/bootstrap/wiki-deploy-key.pub`. The webhook URL is an HMAC of the wiki's `SECRET_KEY` and `GIT_REMOTE_PULL_URL`: changing either means regenerating `WEBHOOK_URL` in `forgejo/bootstrap-secret.sops.yaml`. `main` is protected: only the deploy key may push, only the admin may merge. Direct git access to the wiki is off; agents have no access to this repository yet.
- **Monitoring** (namespace `monitoring`, see `clusters/dev/monitoring`, `logging`, `tracing`): kube-prometheus-stack (Prometheus, Alertmanager, Grafana at `grafana.dev.cloud.clearclean.local`), Loki for logs, Tempo for traces, an OpenTelemetry Collector as collector. `monitoring-config` holds the PodMonitors and dashboards of all apps; they live there and not with the apps because the monitoring CRDs only exist after `monitoring` (otherwise a dependency cycle). New apps add their PodMonitor there.
- There are no backups on dev.

## Useful Flux CLI Commands

```bash
# Check Flux prerequisites on a cluster
flux check --pre

# Force reconciliation
flux reconcile source git flux-system
flux reconcile kustomization flux-system

# View sync status
flux get all -A
```
