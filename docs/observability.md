# Observability

The feed emits **canonical wide events** (structured JSON logs) and **Prometheus metrics**, both
scraped/shipped by a host-native Grafana Alloy into Grafana Cloud (Loki + Prometheus).

Files: [`src/metrics.py`](../src/metrics.py), logging setup in
[`src/config.py`](../src/config.py), [`config.alloy`](../config.alloy).

---

## Canonical wide-event logging

Logs are JSON to stdout (`python-json-logger`). The design is **one wide event per operation**,
not a stream of narration:

- Every significant operation emits a single log with a stable **snake_case `event`** field (the
  canonical discriminator) plus its counts: `source_run_complete`, `source_run_failed`,
  `source_skipped_cooldown`, `source_zero_fetch`, `pipeline_ingest_complete`,
  `delivery_run_complete`, `embedding_sweep_complete`, `rss_discovery_complete`,
  `enrichment_cycle_complete`, `reconcile_failed`, `metrics_server_failed`, …
- **Per-item logs are DEBUG or a summary counter — never standalone INFO.** A run of 800 boards
  produces one `source_run_complete` with `per_platform`/`per_category`/`per_experience` maps,
  not 800 info lines. (Set `LOG_LEVEL=DEBUG` to see per-item detail.)
- **`run_id` is auto-injected.** `run_id` + `job_kind` are contextvars set by `run_context`, and
  a logging `Filter` stamps them on every record — so one run's logs (across await + thread
  boundaries) filter by a single id. See [architecture](./architecture.md#run-correlation-run_context).

---

## Metrics ([`src/metrics.py`](../src/metrics.py))

The metrics module is the single source of truth for app metrics. It **degrades gracefully** — if
`prometheus_client` isn't importable, the metric objects become no-op shims and the app still
runs. Metrics hang off the **same stats dict the pipeline already logs** (`record_ingest`,
`record_source_run`) — no recomputation, one dict, two sinks.

**Counters:** `feed_jobs_fetched_total{source}`, `feed_jobs_deduped_total{source}`,
`feed_jobs_dropped_total{source,reason}`, `feed_jobs_written_total{source}`,
`feed_jobs_written_category_total{source,category}`,
`feed_jobs_written_experience_total{source,experience_band}`, `feed_reposts_total{source}`,
`feed_source_runs_total{source,status}`, `feed_jobs_delivered_total{status}`,
`feed_errors_total{service,kind}`.

**Histograms** (custom buckets, since the client default tops out at 10s):
`feed_source_run_duration_seconds{source}` (1s→600s), `feed_pipeline_stage_duration_seconds{stage}`
(.05s→30s), `feed_delivery_latency_seconds` (30s→**86400s/24h**, deliberately — delivery is gated
to 24h freshness, so a half-day-late job shouldn't flatten p95/p99 into +Inf during an incident).

**Gauges:** `feed_source_last_success_timestamp_seconds{source}`, `feed_embedding_backlog`,
`feed_delivery_queue_depth`.

### The cardinality law

> **Label only BOUNDED enums** — `source`, `category`, `experience_band`, `reason`, `status`,
> `stage`, `service`, `kind`. **Never** label `job_id`, `url`, `company`, `title`, or `user_id`.

An unbounded label explodes the time-series count (and, in Loki, the stream count). This law is
stated identically in the metrics docstring, the Alloy config, and the observability query
appendix. `experience_band` is bounded by design (`normalize.experience_band` →
entry/junior/mid/senior/unknown) precisely so it's label-safe. (Note: the `reason` enum still
lists `ghost` as a legacy value even though the pipeline no longer emits it — only `nontech`/
`scam` are produced now.)

### The `/metrics` server (Pushgateway rejected)

`start_metrics_server(port=9109)` runs an **in-process pull endpoint** (a daemon-thread HTTP
server on the default registry) exposing `/metrics`. Best-effort: a bind failure logs
`metrics_server_failed` but never stops the app.

**Pushgateway was rejected.** The feed is a long-lived process (scheduler + an infinite
enrichment loop), so it should be *scraped*. Pushgateway is for jobs too short-lived to scrape —
and it would lose the `up` signal and metric TTL that a scrape target gives you for free.

---

## Grafana Alloy (host-native, replaced promtail)

Logs and metrics reach Grafana Cloud through **Grafana Alloy running as a native systemd service
on the host** (not containerized) — it replaced promtail. It does two things
([`config.alloy`](../config.alloy)):

1. **Scrapes `127.0.0.1:9109/metrics`** every 30s (`prometheus.scrape "pigeon_feed"`) and
   forwards to the existing `prometheus.remote_write.grafana_cloud` receiver. Feed-only — the bot
   is on Render and can't be scraped from this host.
2. **Reads container logs via the Docker API** (`discovery.docker` over
   `unix:///var/run/docker.sock`, works for `json-file` or `journald` drivers), relabels the
   container name, then `loki.process "pigeon"` parses the JSON: it **indexes** low-cardinality
   labels (`level`, `service_name`, `event`, `source`, `container`) and puts high-cardinality
   `run_id`/`job_id` into **Loki structured metadata** (never indexed — that would explode the
   stream count). `loki.write` ships to Loki using `LOKI_URL` / `LOKI_USER` / `LOKI_PASSWORD`.

### This is NOT automatic — host setup steps

`config.alloy` in this repo is a set of blocks to **merge** into `/etc/alloy/config.alloy`; the
host wiring is manual:

1. Merge the `config.alloy` blocks into `/etc/alloy/config.alloy`, keeping the existing
   system-metrics scrape + `remote_write.grafana_cloud` block (reused as the receiver).
2. Provide `LOKI_URL`, `LOKI_USER`, `LOKI_PASSWORD` to the Alloy **systemd service** (e.g.
   `EnvironmentFile=/etc/alloy/alloy.env`).
3. Add the `alloy` user to the **`docker` group** so it can read `/var/run/docker.sock` (or use
   the commented-out `loki.source.journal` journald variant instead).
4. Pin the Alloy version (avoid v1.14.0's empty-lines regression; cap `GOMEMLIMIT=300MiB` on the
   2 GB box).
5. Retire promtail (already removed from `compose.yaml`), then `systemctl restart alloy`.

---

## Admin alerts & the alerting split

Alerts are delivered **via the bot's HTTP API**, not directly to Telegram
([`src/notifier/admin_alerts.py`](../src/notifier/admin_alerts.py)):
`POST {BOT_SERVICE_URL}/api/v1/admin-alert`, bearer `WORKER_API_KEY`. `try_admin_alert(fn)`
wraps every send so an alert failure can't break the run that triggered it (fail-open).

Alerting ownership is **deliberately split** so a single failure doesn't double-page:

- **App-emitted instant alerts** (context-rich, immediate):
  - `send_source_down_alert` — fired **exactly once** when a source's circuit breaker trips
    (3 consecutive failures → 60-min cooldown).
  - `send_api_critical_alert` — fired when the Groq key pool is exhausted during extraction
    (`ALL GROQ KEYS EXHAUSTED`).
- **Grafana backstop** (slower, cross-run): a **"no success in 3h"** rule
  (`time() - max by (source)(feed_source_last_success_timestamp_seconds) > 3*3600`) catches a
  source that's silently stalled without tripping the breaker.

The app fires on the trip; the Grafana rule is the cross-run backstop — the observability query
doc is kept as the single source of truth for who owns which alert.

> The **bot** runs on Render and ships its own telemetry separately — it is not scraped by this
> host's Alloy. Unifying it into the same Grafana Cloud (app-side Loki push + metric
> remote_write) is a flagged, not-yet-built follow-up.

---

## Design decisions & rationale

- **Canonical wide events, not narration.** One structured event per operation (with count maps)
  is queryable and cheap; a flood of per-item INFO lines is neither. Per-item detail is DEBUG.
- **Cardinality law is a hard rule.** Bounded-enum labels only. This keeps both Prometheus series
  and Loki streams finite — an agent adding `job_id`/`company` as a label would be a real
  incident. `experience_band` exists specifically to make experience label-safe.
- **Registry gauges also carry `ats` (bounded platform enum).** `feed_registry_{due_backlog,blocked,failing}`
  emit one series per ATS platform (lever/greenhouse/...) **plus** a `ats="all"` kind-level rollup
  (identical to the old kind-only series). Dashboards plot the per-platform series with
  `{ats!="all"}` and the rollup with `{ats="all"}` — never `sum by (kind)()` over the raw metric,
  which double-counts. A big *failing* value is normal at this scale (a scrape misses → a board
  fails) and is only interesting when it clusters on one `ats`; that is why the dashboard breaks it
  down per platform instead of showing one number.
- **Pull endpoint, not Pushgateway.** The feed is long-lived, so scraping gives `up`/TTL for
  free; Pushgateway would throw those away and is meant for short jobs.
- **Alloy over promtail, host-native.** Alloy reads container logs via the Docker API (driver-
  agnostic) and does the label/structured-metadata split in one place; running it on the host
  (not in a container) avoids a chicken-and-egg log-shipper dependency.
- **Metrics reuse the logged stats dict.** Same numbers, two sinks — no drift between what's
  logged and what's measured, no recomputation.
- **Split alerting, one source of truth.** The app owns instant/context alerts (breaker trip, key
  exhaustion); Grafana owns the slow backstop. The ownership table lives in one doc so the two
  don't double-fire.
