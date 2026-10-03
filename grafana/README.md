# Pigeon Grafana (Grafana Cloud)

Three dashboards and the generator that builds them.

| File | What |
|---|---|
| `pigeon-overview.json` | **Pigeon Overview** — one screen. Is the pipeline healthy, and is it producing? Health tiles, freshness, backlogs, flow, mix, and the bot row. Leave this one open. |
| `pigeon-supply.json` | **Pigeon Supply** — where jobs come from and whether each source earns its poll budget. The funnel, the per-platform scorecard, churn. |
| `pigeon-engine.json` | **Pigeon Engine** — the machinery. Registry/poller, run performance, the two latencies, embedding, and the log panes. |
| `build_dashboards.py` + `_dashboard_lib.py` | The generator. **Edit these, not the JSON.** |

There are no alert rules here. The old `pigeon-alerts.json` was never wired up and several of
its rules encoded semantics that turned out to be wrong (thresholding job *age* as if it were
delivery latency, which would have paged constantly), so it was deleted rather than left lying
around looking authoritative. `pigeon-pipeline.json`, the single dashboard these three replaced,
is gone for the same reason.

Queries live in the generator; the metric contract lives in `feed/src/metrics.py` and
`bot/core/metrics.py`. `.plan/observability-queries.md` records the original Phase 3d design.

---

## 1. Why three dashboards

One dashboard was being asked three different questions at once, and a panel that answers
"is it broken right now" is laid out differently from one that answers "is Zoho worth
polling". Splitting them also means the Overview can fit on one screen without scrolling,
which is the only way a health dashboard actually gets used.

The split is by **question**, not by subsystem:

- **Overview** — "should I be worried?" Nothing here needs interpretation.
- **Supply** — "where do jobs come from and which sources are earning their keep?"
- **Engine** — "which part of the machinery is misbehaving?"

## 2. Regenerating

```bash
python grafana/build_dashboards.py      # writes the three JSON files
```

The generator exists because the three dashboards share a datasource contract, a variable
set, a threshold vocabulary and about forty near-identical panel skeletons. Hand-editing
that across 250 KB of JSON is how the previous dashboard drifted away from the metrics it
was querying.

## 3. Importing (UI, ~2 min each)

1. Grafana Cloud → **Dashboards → New → Import** → upload the JSON.
2. Map the two datasource inputs (Prometheus, Loki). All template variables are defined
   inside the JSON — no manual variable setup.
3. Overview and Supply default to a 24h window; Engine defaults to 6h.

## 4. Panels marked `[after deploy]`

These read metrics added alongside these dashboards. They are correct but **empty until the
feed and bot ship**. That is deliberate, and each one says so in its description and in its
"no data" text, so an empty panel is never ambiguous.

| Needs | Unlocks |
|---|---|
| feed deploy | the whole Supply funnel, the per-platform scorecard, deliverability, per-stage timing, first-seen→delivered latency |
| Alloy `prometheus.scrape "pigeon_bot"` block + `BOT_METRICS_HOST` + `METRICS_TOKEN` | every `bot_*` panel |
| bot deploy | correct-case `level` labels, per-component `service_name`, match-score histogram, shipper drop counter |

## 5. Reading conventions

The things the previous dashboard got bitten by, now applied consistently:

- **Rates are per hour, never per second.** A source run happens a few times an hour; a
  rate in runs/second is 0.008 and every y-axis gridline renders as `0.0`.
- **One magnitude per axis.** 450,000 total jobs next to 6,000 India jobs pins the second
  series to zero. Ratios get a percent panel; absolutes get their own.
- **No `clamp_min` on a rate ratio.** `clamp_min(x, 1)` is a divide-by-zero guard for
  *counts*. Applied to a per-second rate it replaces the real denominator with 1 and
  silently understates the answer. Ratios here divide counts over a window.
- **"No data" must not mean zero.** A counter that never fired has no series at all, so a
  healthy zero and a broken panel looked identical. Panels that should read zero use
  `or vector(0)`; panels that are legitimately empty say why in their `noValue` text.
- **Two different latencies, never conflated.** *Job age at delivery* (`published_time` →
  delivered) is dominated by board-polling lag, runs to hours, and is normal. *Our delivery
  latency* (`first_seen` → delivered) is the part we control and should be minutes. Only the
  second one is worth alerting on.

## 6. Does this cover the adapters that are not on yet?

There are six adapters: `ats`, `workday`, `niche`, `jobspy`, `naukri`, `wellfound`. Most of the
dashboard covers all six with no further work, and the parts that do not are marked as such.

**Covers every adapter automatically.** Everything on Supply, and the flow/mix rows on Overview,
hangs off `pipeline.ingest`, which is adapter-agnostic. The `platform` label comes from
`RawJob.source`, so a newly enabled adapter shows up on its own — `unstop.com`, `indeed.com`,
`wellfound.com` and the rest appear the moment jobs flow.

**Board-only, and correct to be.** India yield per platform and Blocked boards read a board-level
job census and an `is_blocked` column that a listing target does not have. Those panels sit in a
row titled *Board catalogue yield (ats / workday only)* so an absent series reads as "not
applicable" rather than "broken". Leaving a gauge unset is honest; setting it to 0 would assert
something that was never measured.

**Shared, via one vocabulary.** A **polling unit** is whatever a source schedules: a company
careers *board* for ats/workday, a listing page or search *query* for niche/jobspy. Different
nouns, identical polling contract — poll tier, next-poll time, last status, failure streak — so
the registry gauges are emitted for both and every registry panel splits on `kind`. The
`feed_registry_*` metric names still say "boards" for continuity with the history already in
Prometheus; the panels say "units".

**Queue-only.** *Target poll verdicts* and *Listing rows: seen vs new* apply only to the
queue-backed sources and read "niche/jobspy off" when they are not running.

**Provider-first durable queues.** Naukri and Wellfound now use scan generations and page
continuations, and mandatory details have their own debt lane. The first Engine row reads the
exact durable `feed_queue_*` snapshot, including Wellfound broad/residual state and explicit
disabled providers. The older `feed_registry_*` panels remain compatibility views.

## 7. Registry vocabulary

One label, two alphabets. The **board** registry labels vendors with short codes; the **listing**
registry and every ingest metric use domains:

`gh`=greenhouse · `lv`=lever · `as`=ashby · `sr`=smartrecruiters · `wk`=workable ·
`bz`=breezy · `ke`=keka · `zr`=zoho · `gt`=greythr · `zp`=zappyhire · `oc`=oracle ·
`ic`=icims · `tl`=taleo · `tk`=trakstar · `hb`=hirebridge

Panels that can show the short codes repeat this key in their description. Everything outside
the board registry speaks domains only — `source` names the **adapter** (ats/workday/niche/…)
and `platform` names the **vendor** (`greenhouse.io`, `cutshort.io`, `indeed.com`). Before
that rule the codebase had four names for one vendor (`niche`, `niche:cutshort`, `cutshort`,
`cutshort.io`), none of which joined, so nothing could put a vendor's cost next to its yield.

Registry panels use `max by (kind) (...)` rather than `{ats="all"}`. The rollup is the sum of
its parts, so `max` returns the kind-level total whether or not a build emits the per-vendor
`ats` label — and that label has already been reverted off main once. A panel that breaks on a
rollback is a panel you stop trusting. Never `sum by (kind)` over those three gauges: that adds
the rollup to its own parts and doubles the answer.

## 8. Alerting contract

The old rule file was deleted rather than revised. It had never been applied, and enough of it
was wrong that keeping it would have been worse than having nothing — most importantly it
thresholded `feed_delivery_latency_seconds` in minutes, which is *job age at delivery*, runs to
hours by design, and would therefore have paged continuously.

The honest starting set is small. Phase 6 adds the first four provider/maintenance conditions;
the existing process and delivery conditions remain:

| Condition | Metric | Why this one |
|---|---|---|
| Feed is not being scraped | `up{job="feed"} == 0` for 5m | everything else goes flat for this reason |
| Exact snapshot is stale | `time() - feed_registry_snapshot_completed_timestamp_seconds > 120` | failed refresh keeps the last complete values and ages visibly |
| A provider cannot serve due work | runnable queue plus provider-specific oldest-due SLA breach | count alone is not an outage; age plus inability to serve is |
| Maintenance is starved | `feed_maintenance_overdue_age_seconds > 3600` | deploys no longer reset these clocks |
| Phone work has no route | increase in `feed_work_units_total{outcome="no_attempt"}` | parent adapter liveness cannot hide it |
| A source has stalled silently | `time() - max by (source) (feed_source_last_success_timestamp_seconds) > 3*3600` | the cross-run backstop the app's circuit breaker cannot see |
| The pusher is wedged | p95 of `feed_pipeline_latency_seconds` > 30m | the latency we actually control — **not** the age one |
| Delivery backlog is growing | `feed_delivery_queue_depth` > 500 for 30m | meaningful now the gauge is uncapped |
| Memory heading for the OOM killer | `process_resident_memory_bytes{job="feed"} > 1.6e9` | 2 GB box |

Keep the ownership split: the app fires instant, context-rich alerts (breaker trip, Groq key
exhaustion) through the bot; Grafana owns the slow cross-run backstop. Putting the same
condition in both double-pages.

## 9. Keeping it in sync

- **Metric contract:** `feed/src/metrics.py` + `bot/core/metrics.py` are the single source of
  truth. Change a metric there, then change the generator here.
- **Cardinality law:** bounded-enum labels only (`source`, `platform`, `category`,
  `experience_band`, `reason`, `verdict`, `gate`, `status`, `stage`, `service`, `kind`,
  `ats`, `poll_tier`). Never `job_id`/`user_id`/`company`/`url` — those go in the log body or
  Loki structured metadata.
- **Alert ownership split:** the app fires instant, context-rich alerts (breaker trip, Groq
  key exhaustion) through the bot; Grafana owns the slow cross-run backstop. Don't put the
  same condition in both or you double-page.
