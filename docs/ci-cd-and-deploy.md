# CI/CD & deploy

Files: [`.github/workflows/ci.yml`](../.github/workflows/ci.yml),
[`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml),
[`Dockerfile`](../Dockerfile), [`compose.yaml`](../compose.yaml).

---

## The production-branch model

- **CI runs on `main` and on every pull request.** `ci.yml` triggers on `push: branches: [main]`
  + `pull_request` + `workflow_dispatch`. A branch without a pull request is not tested until one
  is opened, or the workflow is started by hand. `production` is not in CI on purpose: the deploy
  workflow runs the same suite as its own `test` job.
- **Deploy runs only on `production`.** `deploy.yml` triggers on `push: branches: ["production"]`
  (plus manual `workflow_dispatch` for a deliberate deploy/rollback of any ref).
- **`main` never deploys.** You ship by **fast-forwarding `main` into `production`** — the deploy
  trigger is scoped to `production` only, so a push to `main` runs CI but never deploys. This
  makes "what's deployed" an explicit, auditable pointer.

---

## CI (`ci.yml`)

One `test` job on `ubuntu-latest` with `DEVELOPMENT_MODE=1` (skips OCI Vault; tests use
`mongomock`, no real creds). Uses `astral-sh/setup-uv` + Python 3.12, then:

```
uv sync --frozen
uv run pytest -q -p no:cacheprovider
```

### The requirements.txt drift-guard

Before installing, CI asserts that **every top-level `pyproject.toml` dependency appears in
`requirements.txt`** (the pinned set the Docker image `pip install`s). It normalizes names
(strips version specifiers, lowercases, `_`→`-`) and fails with a regenerate hint if any is
missing. This guards against the class of bug where a dep (historically `fastembed` /
`prometheus-client`) is in `pyproject` but absent from `requirements.txt`, so tests pass but the
**image** is broken. Regenerate with
`uv export --no-hashes --no-dev --no-emit-project --format requirements-txt -o requirements.txt`.

---

## CD (`deploy.yml`) — test → build → deploy

1. **test** — identical to CI. Gates everything: a red tree never ships to OCI.
2. **build-push** (`needs: test`) — Buildx builds a **`linux/amd64`** image (the OCI server is
   x86_64, see [infrastructure-limits](./infrastructure-limits.md#the-server)) and pushes
   `:latest` + `:<sha>` to **GHCR** (`ghcr.io/pigeon-feed/pigeon-feed`), with GitHub Actions
   layer cache. The QEMU step is kept only so a multi-arch build stays possible.
3. **deploy** (`needs: build-push`) — SSH to the OCI box (`appleboy/ssh-action`), discover the
   exact named volume mounted at `/app/data` on the live `pigeon_feed` container, run SQLite
   `quick_check` plus required-table checks inside that container, export the resolved physical
   volume name, then `docker compose pull` and `docker compose up -d --remove-orphans`. A missing,
   anonymous, or corrupt registry blocks replacement. After recreation it runs the
   **health gate**: it polls `http://127.0.0.1:9109/metrics` (the endpoint Alloy scrapes) up to
   30 times, 10 seconds apart, until the `feed_config_flag` gauges appear. Those are published
   only after startup has finished; a bare 200 can come from a process that then crashes. Then
   the container must stay up for another 60 seconds with the same restart count. Failure dumps
   the last log lines and exits 1. (`docker inspect`'s `.State.Health.Status` reads empty on this
   host, so it is not used.)
4. **config report** — on success the same step reads the `feed_config_flag` gauges back off
   that live endpoint and prints every switch with its value and its origin (`vault` / `env` /
   `default`). Passing the gate proves only that the process *answers*; this is what proves a
   switch you edited in Vault actually reached it. See
   [configuration → checking what is actually on](./configuration.md#checking-what-is-actually-on).

**The server PULLS the prebuilt image** — it never builds on the 1 GB box. `compose.yaml` keeps a
`build:` block for *local* dev only; in prod `image: ghcr.io/pigeon-feed/pigeon-feed:${IMAGE_TAG}`
(the deploy sets `IMAGE_TAG` to the sha).

### Secrets: box self-hydrates from OCI Vault

The box loads its runtime config (Mongo/Groq/Telegram/…) from **OCI Vault** at boot via
`load_oci_secrets()`, authenticating with an **Instance Principal** (no keys on disk) using the
OCID in `OCI_SECRET_ID`. The `.env` on the box holds only what runs on the **host**, outside the
container: `LOKI_*` / `PROM_*` for Alloy, and the compose interpolation values.

> **The switches must live in the Vault bundle, not in that `.env`.** `compose.yaml` passes
> exactly four variables into the container — `OCI_SECRET_ID`, `DEVELOPMENT_MODE`,
> `METRICS_PORT`, `REGISTRY_DB_PATH`. Anything else written into the box's `.env` is read by
> `docker compose` for interpolation and then goes nowhere. A switch set there is silently
> ignored, and the deploy's config report will show it as `default`.

**The first-deploy fix.** `OCI_SECRET_ID` and `DEVELOPMENT_MODE=0` are injected **from GitHub
Secrets, through the SSH deploy**, and **explicitly re-`export`ed inside the remote script** so
`docker compose` passthrough feeds them to `load_oci_secrets()`:

```yaml
env:
  OCI_SECRET_ID: ${{ secrets.OCI_SECRET_ID }}   # OCID pointer; box reads Vault via instance principal
  DEVELOPMENT_MODE: "0"                          # force prod config (not the *_DEV vars)
with:
  envs: IMAGE_TAG,GHCR_USER,GHCR_TOKEN,DEPLOY_DIR,OCI_SECRET_ID,DEVELOPMENT_MODE
  script: |
    ...
    export OCI_SECRET_ID="$OCI_SECRET_ID"
    export DEVELOPMENT_MODE="$DEVELOPMENT_MODE"
    docker compose pull && docker compose up -d --remove-orphans
```

The explicit exports are required because a **non-interactive CI/SSH shell doesn't inherit the
interactive login-shell exports** the box normally uses — that missing inheritance was the
first-deploy failure. `DEVELOPMENT_MODE=0` forces the prod config path.

---

## Dockerfile

`python:3.12.3-slim` base, non-root `appuser` (UID 10001). Installs pinned deps from
`requirements.txt` (a cached layer; `pip install`, not uv), then `COPY . .`. Creates
`/app/temp_files` and `/app/data` and chowns them (so a fresh named volume at `/app/data` inherits
`appuser` ownership). `METRICS_PORT=9109`. `MALLOC_ARENA_MAX=2` limits glibc's memory arenas:
without it the process reserved about 1 GB of address space on a 957 MB server and the machine
paged all day (the measurements are in the `Dockerfile` comment). **Liveness = `/metrics`:**

```dockerfile
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:'+os.getenv('METRICS_PORT','9109')+'/metrics', timeout=3)" || exit 1
```

`start-period=90s` covers OCI secret load + DB connect before the metrics server binds. `CMD
["python", "main.py"]`.

---

## compose.yaml

One service (`server`, `container_name: pigeon_feed`, `restart: always`), image from GHCR
(`IMAGE_TAG` defaults to `latest`). Env passthrough: `OCI_SECRET_ID`, `DEVELOPMENT_MODE`,
`METRICS_PORT`, `REGISTRY_DB_PATH` (default `/app/data/registry.db`). Ports:
`127.0.0.1:9109:9109` — `/metrics` is exposed to the **host only** so host-native Alloy can
scrape it (not public). Logging: `json-file`, `max-size 50m`, `max-file 5` (about two days of
logs on the server; older lines exist only in Loki).

### The SQLite registry volume is mandatory

```yaml
volumes:
  - ./temp_files:/app/temp_files
  - registry_data:/app/data     # persist the SQLite board registry across redeploys
volumes:
  registry_data:
    external: true
    name: ${REGISTRY_VOLUME_NAME:-pigeon_feed_registry_data}
```

The external named volume mounts at `/app/data`, where `registry.db` lives. Routine deploys derive
`REGISTRY_VOLUME_NAME` from the running container, so changing the compose project name cannot
silently create an empty replacement. A true cold recovery is deliberately manual: create the
volume, bootstrap from the durable catalogs, validate counts/integrity, then deploy. Local compose
users must create the default once with `docker volume create pigeon_feed_registry_data`.

---

## Rollback

Re-run the deploy workflow (`workflow_dispatch`) pointing at an earlier tag/ref, or on the box:

```bash
REGISTRY_VOLUME_NAME=$(docker inspect pigeon_feed --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}')   IMAGE_TAG=<old-sha> docker compose up -d
```

Without `REGISTRY_VOLUME_NAME`, compose fails with "external volume not found" (safe, but the
rollback does not happen). An older image ignores registry columns it does not know.

**Deploy secrets** (GitHub): `OCI_SSH_HOST`, `OCI_SSH_USER`, `OCI_SSH_KEY`, `OCI_DEPLOY_DIR`,
`GHCR_USER`, `GHCR_PULL_TOKEN` (PAT, `read:packages`), `OCI_SECRET_ID`. `GITHUB_TOKEN` (image
push) is automatic.

---

## Operator runbook

These steps used to live in the root `DEPLOY.md` (removed 2026-09-30; its "manual deploy" notes
were out of date).

**One-time server setup.**
- Docker + `docker compose` v2 installed; the SSH user is in the `docker` group.
- The repo is cloned at `OCI_DEPLOY_DIR` (the deploy does a best-effort `git pull` to keep
  `compose.yaml` current).
- The container does **not** read `.env`: `compose.yaml` passes only `OCI_SECRET_ID`,
  `DEVELOPMENT_MODE`, `METRICS_PORT` and `REGISTRY_DB_PATH`, and `.dockerignore` excludes `.env`.
  Every secret, every enable switch and every `PROXY_URL_*` must be in the OCI Vault bundle. The
  Vault parser reads one `KEY=VALUE` per line, so a list (for example Groq keys) must be one
  comma-separated line.
- The GHCR package must be readable by `GHCR_USER` (or public).

**Switches.** The source and delivery switches default OFF, so a deploy fetches and delivers
nothing until the Vault bundle sets them (`DELIVERY_ENABLED`, `*_ENABLED`, `*_DELIVER`). A few
switches default ON in `src/config.py`: `ARCHIVE_ENABLED`, `LISTING_BACKUP_ENABLED`,
`CAPACITY_ALERT_ENABLED`, `FRESH_MODE` and `RSS_ENABLED` (production sets `RSS_ENABLED` off in
Vault). The deploy log prints the switches the live process resolved.

**A Vault change needs a restart, and a re-run is not a restart.** The feed reads the Vault bundle
only when the container starts (`load_oci_secrets()`). Re-running the deploy workflow on the same
commit does **not** restart it: the image tag is the commit sha, so `docker compose up -d` sees the
same image and leaves the container running. Two ways to restart:

- Push a new commit to `production` (an empty commit is enough). The new sha is a new image tag,
  so the container is recreated. No shell on the server is needed.
- On the server: `docker compose restart server`.

Found on 2026-10-08: the bot's address was changed in Vault, the workflow was re-run, and the feed
kept pushing to the old address. `BOT_SERVICE_URL` may be stored with or without a trailing slash
(`src/config.py` strips it).

**Grafana Alloy (one-time on the host).** Merge `config.alloy` into `/etc/alloy/config.alloy`,
make sure the `alloy` user can read `/var/run/docker.sock` and has the `LOKI_*` environment, then
`systemctl restart alloy`.

**First deploy of a release that adds registry columns.** Startup adds the columns and gives
every active board one recovery visit, released at 1,800 boards/hour with vendors interleaved.
With ~20k active ATS boards that takes ~11 hours, so ATS freshness is below normal for that
window and `feed_registry_oldest_check_age_seconds` can look red. Deploy at a quiet time.

**Cold registry (volume lost).** The feed refuses to start (`cold_registry_detected`), so an
empty registry is never adopted by accident. To recover deliberately: set
`REGISTRY_ALLOW_COLD_RECOVERY=1` in Vault, deploy or restart once, wait for
`Cold registry recovery authorized` in the logs, then remove the flag. The listing memory
(`/app/data/listings.db`) is on the same volume; restore it from the newest
`backups/listing-memory/` object in the bucket, or let it rebuild (the cost is extra detail
requests, not duplicate pushes). See [listing memory and archive](listing-memory-and-archive.md).

---

## Design decisions & rationale

- **Production-branch pointer, not "deploy from main".** Fast-forwarding `main → production`
  makes the deployed commit an explicit, revertible pointer, and lets CI run everywhere while
  deploys stay gated to one branch.
- **Build once, in CI; pull on the box.** Building in Actions (with cache) keeps the 1 GB box from
  ever spending its RAM/CPU on a build. The box only pulls + recreates.
- **Health-gated deploy on `/metrics`.** The deploy only reports success when the container is
  `healthy` (the metrics endpoint responds), so a boot that fails secret-load or DB-connect fails
  the deploy loudly instead of silently running broken.
- **Vault self-hydration, Instance Principal.** No secrets on disk or in the image; the box
  fetches them at boot with its instance identity. The image and compose file are secret-free
  (`.dockerignore` excludes `.env` and compose).
- **Drift-guard in CI.** The image installs `requirements.txt`, so CI proves it covers every
  `pyproject` dep — closing the "tests green, image broken" gap.
