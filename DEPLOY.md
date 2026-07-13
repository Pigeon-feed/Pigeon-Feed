# Feed — CI/CD & Deploy

CI runs on every push/PR (`.github/workflows/ci.yml`): requirements-drift check + full test
suite. Deploy is **manual** (`.github/workflows/deploy.yml`, `workflow_dispatch`): build a
linux/arm64 image → push to GHCR → SSH to the OCI box → `docker compose pull && up` gated on
the `/metrics` healthcheck.

## One-time setup

### GitHub → repo Settings → Secrets and variables → Actions
| Secret | What |
|---|---|
| `OCI_SSH_HOST` | OCI server IP / hostname |
| `OCI_SSH_USER` | SSH user (e.g. `ubuntu`) |
| `OCI_SSH_KEY` | that user's **private** SSH key (PEM) |
| `OCI_DEPLOY_DIR` | dir on the server holding `compose.yaml` + `.env` (e.g. `/home/ubuntu/pigeon-feed`) |
| `GHCR_USER` | GitHub username/org that can read the GHCR package (e.g. `Pigeon-feed`) |
| `GHCR_PULL_TOKEN` | a PAT with **`read:packages`** (so the server can `docker login ghcr.io` to pull the private image) |

`GITHUB_TOKEN` (image push) is automatic — no secret needed.

### On the OCI server (once)
- Docker + `docker compose` v2 installed; the SSH user is in the `docker` group.
- The repo cloned at `OCI_DEPLOY_DIR` (the deploy does a best-effort `git pull` to keep
  `compose.yaml` current) with a `.env` alongside it.
- `.env` holds runtime config NOT in OCI Vault: `LOKI_URL/LOKI_USER/LOKI_PASSWORD` (if any
  still used), `METRICS_PORT` (default 9109), and the enable flags (below). Feed self-hydrates
  its secrets (Mongo/Groq/etc.) from OCI Vault at runtime via Instance Principal.
- Make the GHCR package readable by `GHCR_USER`, or make it public.

## Deploy
GitHub → Actions → **Deploy feed → OCI** → Run workflow → pick the branch/tag. It builds,
pushes `:latest` + `:<sha>`, deploys `:<sha>`, and fails if the container isn't `healthy`.

## Post-deploy (manual, per-release as needed)

**1. Enable flags** (in `.env` / OCI Vault, then re-run the deploy or `docker compose up -d`).
All default OFF so a deploy is inert until set:
- `DELIVERY_ENABLED=1` + per-source `*_ENABLED` / `*_DELIVER` (ATS_INGESTER_ENABLED, JOBSPY_ENABLED, …).
- Phase 2: nothing to flip (quality gate + embedding are always-on best-effort).

**2. One-off backfills** (existing pre-Phase-2 jobs lack the new fields). Run once against
the live DB (dev first):
- **Embeddings:** mark live jobs pending so the L0 sweep embeds them —
  `db.jobs.updateMany({embedding: {$exists: false}}, {$set: {embedding_status: "pending"}})`.
- **quality_tier / first_seen:** either let them ride as `null` (delivery is fail-open on a
  missing `quality_tier`), or backfill with a short script over `run_source`-style logic.

**3. Grafana Alloy (Phase 3c)** — one-time on the host: merge `config.alloy` into
`/etc/alloy/config.alloy`, ensure the `alloy` user can read `/var/run/docker.sock` + has the
`LOKI_*` env, then `systemctl restart alloy`. Promtail is already retired from `compose.yaml`.

**4. Board registry (ATS/Workday SQLite polling engine)** — lives on the `registry_data`
Docker volume at `/app/data/registry.db` (auto-created by `docker compose`), so a redeploy does
NOT wipe it. On first run with `ATS_INGESTER_ENABLED` / `WORKDAY_ENABLED` set, it
**auto-bootstraps** from the existing Mongo `ats_boards` / `workday_boards` catalog — no manual
migration. BigQuery is the (future) quarterly seed refresh: run the BigQuery SQL, export it, then
`python -m src.registry.import <kind> <file>` into the registry (the import CLI is finalized once
the export format is decided — `upsert_seed` already implements the semantics). If the volume is
ever lost, the registry simply re-bootstraps from Mongo on next start (the board catalog is safe
in Mongo; only the live polling schedule re-warms over a few days).

## Notes
- The image is built **arm64** (QEMU on the x86 runner) — the first build is slow but cached
  (`type=gha`). Deleting torch/sentence-transformers (done) keeps it lean.
- The server **pulls** the image; it never builds on the 2 GB box.
- Rollback: re-run the deploy workflow pointing at an earlier tag, or on the box
  `IMAGE_TAG=<old-sha> docker compose up -d`.
