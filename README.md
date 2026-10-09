# PigeonFeed — feed service

Finds tech jobs, filters them down to the ones worth sending, and pushes them to the bot for
delivery. This repo is the **feed**: ingestion, filtering and delivery. The Telegram bot lives in
a separate repo.

## Where to start

**[AGENTS.md](./AGENTS.md) is the hub.** It has the overview, the guardrails, and a map to every
topic page in [`docs/`](./docs). Read it first, whether you are a person or an agent.

| If you want to… | Read |
|---|---|
| understand how it fits together | [docs/architecture.md](./docs/architecture.md) |
| know where jobs come from | [docs/sources-and-adapters.md](./docs/sources-and-adapters.md) |
| know how ATS boards are found | [docs/board-discovery.md](./docs/board-discovery.md) |
| understand polling + tiering | [docs/registry-and-scheduler.md](./docs/registry-and-scheduler.md) |
| see why a job was dropped | [docs/pipeline-and-filtering.md](./docs/pipeline-and-filtering.md) |
| run it locally | [docs/dev-runbook.md](./docs/dev-runbook.md) |
| change an env var | [docs/configuration.md](./docs/configuration.md) |
| deploy | [docs/ci-cd-and-deploy.md](./docs/ci-cd-and-deploy.md) (pipeline + operator runbook) |
| know what is not finished, and the risks | [docs/pending-work-and-risks.md](./docs/pending-work-and-risks.md) |
| know the server and its limits | [docs/infrastructure-limits.md](./docs/infrastructure-limits.md) |

## Running it

Local development, including which env flags to set for an ATS-only run, is in
[docs/dev-runbook.md](./docs/dev-runbook.md).

With Docker:

```
docker compose up --build
```

Configuration comes from the environment (`.env` locally, OCI Vault in production) — see
[docs/configuration.md](./docs/configuration.md). Nothing useful runs without it.

## Layout

```
main.py        scheduler + entrypoint
src/           the service: adapters, pipeline, registry, delivery, database
tools/         operator scripts, run by hand, never by the server
tests/         unit tests (pytest)
docs/          the documentation above
```

`tools/` is worth calling out: it holds the **offline** scripts — board discovery, catalog
refresh, RSS feed helpers. They are run manually from a laptop and write to Mongo directly. The
running service never invokes them, which is why discovery can be slow, network-heavy and
interactive without affecting the feed.
