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
  `delivery_run_complete`, `rss_discovery_complete`,
  `enrichment_cycle_complete`, `reconcile_failed`, `metrics_server_failed`, …
- **Per-item logs are DEBUG or a summary counter — never standalone INFO.** A run of 800 boards
  produces one `source_run_complete` with `per_platform`/`per_experience` maps,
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

**Counters:** `feed_jobs_fetched_total{source,platform}`, `feed_jobs_deduped_total{source}`,
`feed_jobs_dropped_total{source,reason}`, `feed_jobs_written_total{source,platform}`,
`feed_jobs_written_experience_total{source,experience_band}`, `feed_reposts_total{source}`,
`feed_source_runs_total{source,status}`, `feed_jobs_delivered_total{status}`,
`feed_errors_total{service,kind}`, `feed_raw_items_seen_total{source,platform}`,
`feed_gate_rejected_total{source,platform,gate}`,
`feed_jobs_deliverability_total{source,platform,verdict}`,
`feed_target_polls_total{source,platform,verdict}`,
`feed_listing_rows_{seen,new}_total{source,platform}`.

### `source` vs `platform` — one vendor, one name

`source` is the **adapter**: `ats`, `workday`, `niche`, `jobspy`, `naukri`, `wellfound`.
`platform` is the **vendor** behind it, always as a domain: `greenhouse.io`, `lever.co`,
`cutshort.io`, `internshala.com`, `indeed.com`, `linkedin.com`, … about twenty in all.

This matters because the codebase had grown **four** names for the same vendor — the adapter
said `niche`, `feed_source_runs_total` said `niche:cutshort`, `feed_listing_rows_seen_total`
said `cutshort`, and Mongo said `cutshort.io`. Nothing joined them, so no panel could put a
vendor's cost next to its yield. Everything user-facing now speaks the domain.

Two consequences worth knowing:

- **`feed_source_runs_total` is one tick of one adapter, and nothing else.** niche and jobspy
  used to write their per-TARGET outcomes into it under an invented `source`, with their own
  status words (`ok`/`empty`/`blocked`/`broken` against the orchestrator's `success`/`error`).
  `sum()` over it double-counted one parent tick plus N target polls, and the dashboard's
  `$source` picker filled up with things that are not sources.
- **`status` is `success`, `partial` or `error`.** A dispatcher unit whose adapter reports
  `degraded` (it finished but lost part of its work) counts as `partial`, matching source health,
  which does not count a degraded run as a failure. Every unit that is not `success` also logs one
  WARNING `dispatcher_unit_degraded` with lane, provider, target id, failure kind, HTTP status or
  exception class, and a short message. The target id is a log field only, never a label.
- **Per-target outcomes live in `feed_target_polls_total`.** That is also where jobspy's real
  failure surface finally becomes a metric: `blocked` (the IP or query pattern was refused),
  `broken` (config or library-shape problem) and `empty` (a healthy "nothing new") used to be
  indistinguishable from outside the process.

`platform` sits *alongside* `source` rather than replacing it, so every existing
`sum by (source)(…)` query keeps working unchanged.

**Histograms** (custom buckets, since the client default tops out at 10s):
`feed_source_run_duration_seconds{source}` (1s→600s), `feed_pipeline_stage_duration_seconds{stage}`
(.05s→30s), `feed_job_age_at_write_seconds{platform}` (1h→90d),
and the **two latencies that must never be conflated**:

| Metric | Measures | Typical | Alert on it? |
|---|---|---|---|
| `feed_delivery_latency_seconds` | `published_time` → delivered: how **old** the posting was when a user got it | source-policy capped: 12h for LinkedIn/Indeed/Naukri, 24h for other exact clocks, 48h for approved calendar-day clocks | **No.** Hours here are normal — it is dominated by board-polling lag, not by us. |
| `feed_pipeline_latency_seconds` | `first_seen` → delivered: the part **we control** | minutes | **Yes.** A p95 in hours means the delivery worker is starved or wedged. |

Only the first one existed before, under a name ("delivery latency") that implied it measured our
speed. Dashboards thresholded it in minutes and therefore sat permanently in the red while nothing
was wrong. `feed_pipeline_latency_seconds` needs the `delivered_at` timestamp the delivery worker
now writes.

**Gauges:** `feed_source_last_success_timestamp_seconds{source}`, `feed_embedding_backlog`
(should sit at **0** since embedding moved inline on 2026-08-09 — a sustained non-zero value now
means the inline path is failing, not that a sweep is catching up),
`feed_delivery_queue_depth`.

> `feed_delivery_queue_depth` counts the **whole** deliverable set. It used to be set to the size
> of the batch about to be pushed, which is capped at `DELIVERY_MAX_PER_RUN` — so the one gauge
> whose job was to reveal a backlog saturated at 200 and never could.

### Dispatcher capacity metrics

These tell whether the dispatcher, the writer or the box is the limit, without a load lab:

| Metric | Meaning | Read it as |
|---|---|---|
| `feed_dispatch_claims_total{lane,result}` | Lane claim attempts (`hit`/`empty`); each is one registry transaction | `rate()` = claim transactions/s. Idle should stay near lanes/`DISPATCH_IDLE_LANE_BACKOFF_S`. |
| `feed_dispatch_picks_total{lane,reason}` | Units chosen, by `floor` (service gap reached) or `order` | A lane picked mostly by `floor` is starved by the others. |
| `feed_dispatch_writer_seconds_total{state}` | Writer thread time: `busy`, `duty_sleep`, `idle` | High `duty_sleep` with a backlog = the CPU duty is the limit; high `busy` = the writer is. |
| `feed_dispatch_handoff_wait_seconds_total` | Broker time spent waiting to hand a result to the writer | Rising = the writer is behind and is blocking new starts. |
| `feed_dispatch_fetch_exceptions_total{provider,lane,result}` | Fetches that raised in our code | `dead` needs a code fix; the alert fires too. |
| `feed_phone_board_rate_per_hour{phone,board}` / `feed_phone_board_budget_per_hour{board}` / `feed_phone_latency_ewma_seconds{phone}` | The adaptive rate of each (phone, board), its budget ceiling, and the phone's latency average (see [continuous-source-dispatcher.md](./continuous-source-dispatcher.md#per-board-phone-budgets-2026-09-28)) | A rate well below its budget means that site has been refusing or the link erroring on that phone. |
| `feed_phone_starts_total{kind,phone}` | Admitted phone starts per work class (`linkedin_query`, `linkedin_detail`, `naukri`, `wellfound`) and phone label | Per-phone Naukri volume: keep each phone under ~100/h and ~1,000/day until production telemetry proves more (a throttled phone is lost for the day). |
| `feed_occupation_library_bytes` / `feed_occupation_library_last_backup_timestamp_seconds` | Permanent occupation-card library size and last integrity-checked backup (Section F) | Backup age = `time() - ...timestamp`. The backup is on the same volume (founder decision 2026-09-27): it covers corruption, not volume loss. |
| `feed_host_cpu_ratio{mode}` | Host `busy` and `steal` share over the last ~15 s (`/proc/stat`) | Steal above ~0.1 means the burstable host, not the feed, is short of CPU. |

### The supply funnel

The **India gate runs inside ATS and Workday**, before `pipeline.ingest()` sees a row. So
`feed_jobs_fetched_total` counts only its survivors. `feed_raw_items_seen_total` and
`feed_gate_rejected_total{gate="not_india"}` expose that boundary. The category gate and its
`not_tech` reason were deleted on 2026-09-04. The current funnel reads

```
raw_items_seen → gate_rejected{not_india} → jobs_fetched → jobs_deduped → jobs_written
              → jobs_deliverability{fresh|too_old|no_date} → jobs_delivered
```

`jobs_deliverability` is the one worth watching. Delivery is gated on `published_time` being
within `MAX_DELIVER_AGE_HOURS`, so a job written with a stale or missing posting date is stored
and then silently never delivered. Measured over 24h that is roughly **a quarter of everything
ingested**, concentrated in specific vendors — which is exactly the kind of thing a per-`source`
metric with two possible values could never show.

### The cardinality law

> **Label only BOUNDED enums** — `source`, `platform`, `experience_band`, `reason`, `status`,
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

### Events the JobSpy/LinkedIn tier emits

None of these are metrics — they are fields on the per-tick wide event, because they are
diagnostic rather than dashboard material.

| field / event | what it answers |
|---|---|
| `per_site.<site>.detail` | second-stage requests spent on job descriptions |
| `per_site.<site>.detail_skipped` | rows whose TITLE already placed the experience — the free half |
| **`per_site.<site>.detail_deferred`** | **rows delivered with an UNKNOWN experience.** A quality number, not a pacing one: the scorer reads unknown as match-all, so these reach freshers and seniors alike |
| `proxied_deferred` | work the per-tick BUDGET refused |
| `jobspy_tick_timeboxed` | work the WALL CLOCK refused — distinct on purpose, because raising a budget the clock is already capping changes nothing |
| `proxies[].latency_ms` | per-phone EWMA that `choose` reads; a big gap between phones explains a slow sweep faster than reading tick timings |
| `proxy_latency_switch` | selection moved off the preferred phone because it was much slower |
| **`proxy_site_benched`** | a board refused this phone. **The device is still healthy** -- only that one board is cooling. Naukri's is a cumulative per-IP volume limit, so this is the block most likely to fire |
| `proxies[].site_cooldown_s` | `{board: seconds}` -- which boards this phone is resting for. `healthy: true` alongside a non-empty value is normal and correct |
| `proxies[].site_rate_1h` | requests spent per board this rolling hour. Read next to `PROXY_SITE_HOURLY_CAP` to see how close a phone is to being rested voluntarily |
| `detail_enrich_complete` | the second-chance sweep: `scanned / enriched / unavailable / still_pending` |
| `detail_enrich_skipped` | no healthy phone, so the debt was kept rather than silently closed |
| `linkedin_detail_failed` | one detail request failed; two consecutive stop that target |

**Watch `detail_deferred` and `still_pending` together.** Both non-zero over a sustained period
means jobs are going out unplaced, which shows up to users as a noisier feed long before it
shows up in any error count.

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
   1 GB box).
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

Mandatory-detail telemetry is bounded by provider/outcome only. Exact state gauges expose
pending, leased, retry-wait, complete-with-experience, complete-checked-unstated, posting-gone,
and freshness-expired counts. Additional gauges expose oldest open age, completed-within-five-
minutes ratio, late-at-twenty-minutes ratio, rolling LinkedIn debts/page, and current phone-class
allocations. Histograms provide completion latency (including p50/p95 queries); counters record
schema/ingestion failures, freshness expiry, and actual LinkedIn-query/LinkedIn-detail/Naukri
starts. No job identity, URL, title, or company is a metric label.

The app fires on the trip; the Grafana rule is the cross-run backstop — the observability query
doc is kept as the single source of truth for who owns which alert.

### The bot's telemetry (Render) — both halves, and the two bugs that hid it

The bot is on Render, so this host's Alloy cannot see it from localhost. The two halves go in
opposite directions, and that asymmetry is deliberate:

- **Logs push out.** `bot/core/logging_setup.py` POSTs straight to Grafana Cloud Loki on a
  background thread (bounded queue, batched, retried, never blocking the event loop). A single
  Render service cannot easily run an Alloy sidecar, so app-side push is the clean option.
- **Metrics are pulled in.** Render gives the service a public HTTPS URL and Alloy has outbound
  internet, so `prometheus.scrape "pigeon_bot"` in [`config.alloy`](../config.alloy) scrapes it
  remotely with a bearer (`METRICS_TOKEN`, checked in `bot/api/main.py`). This avoids putting
  protobuf + snappy into the Render container just to do remote-write.

Two defects kept this invisible even though most of it was already built:

1. **The endpoint had no transport.** `bot/core/metrics.py` claimed "the host-native Grafana Alloy
   scrapes it". It never could. `/metrics` was served correctly and nothing on earth was reading
   it, so no `bot_*` series has ever existed and every bot panel read "No data".
2. **`level` was lower-cased.** Alloy ships the feed's raw JSON `level` field, which
   python-json-logger renders as `INFO`/`WARNING`/`ERROR`. The bot's shipper sent
   `record.levelname.lower()`. Bot errors were shipped correctly, stored correctly, and matched by
   no `{level="ERROR"}` panel. The label contract is **uppercase**; a unit test now pins it.

`service_name` also defaulted to the literal `"bot"` for every line, so a delivery problem and a
matching problem were indistinguishable in Loki. It is now derived from the logger name
(`Telegram`, `Matching`, `Discord`, `BotApi`, …), with `extra={"service": …}` still winning.

The shipper's two drop paths (full buffer, exhausted retries) now increment
`bot_log_lines_dropped_total{reason}` and print a throttled stdout line on a config-level failure.
A log shipper that drops in silence is worse than none: the dashboard just looks quiet.

---

## Design decisions & rationale

- **Canonical wide events, not narration.** One structured event per operation (with count maps)
  is queryable and cheap; a flood of per-item INFO lines is neither. Per-item detail is DEBUG.
- **Cardinality law is a hard rule.** Bounded-enum labels only. This keeps both Prometheus series
  and Loki streams finite — an agent adding `job_id`/`company` as a label would be a real
  incident. `experience_band` exists specifically to make experience label-safe.
- **The operational registry gauges also carry `ats` (bounded platform enum).**
  `feed_registry_{due_backlog,blocked,failing}` emit one series per platform
  (lever/greenhouse/...) **plus** an `ats="all"` kind-level rollup identical to the old kind-only
  series, so nothing that queried them before has to change. A big *failing* value is normal at
  this scale — a scrape misses, a board 404s — and is only worth acting on when it **clusters** on
  one vendor. "1,200 of the 1,651 are Workable" says Workable is throttling us; a single number
  per kind can never say that.

  **Never `sum by (kind)()` over these three** — that adds the rollup to its own parts and doubles
  the answer. Use `{ats="all"}` for the total and `{ats!="all"}` for the breakdown. The dashboards
  go one better and use `max by (kind) (…)`: because the rollup is the sum of its parts it is
  always the largest, so that expression returns the right number whether or not a given build
  emits the `ats` label. This matters because the label has already been reverted off main once,
  and a panel that breaks on a rollback is a panel you stop trusting.
- **Provider/work-lane state is now the primary health boundary.** One exact cached SQLite
  snapshot replaces vanished label children and measures lateness from durable due-times, including
  never-polled work. A parent adapter success cannot hide a broken sibling provider. See
  [durable maintenance and provider observability](durable-maintenance-and-provider-observability.md).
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
