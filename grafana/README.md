# Pigeon Grafana (Grafana Cloud)

Three dashboards, one alert-rule file, and a generator that builds the dashboards.

| File | What |
|---|---|
| `pigeon-overview.json` | **Pigeon Overview** — one screen. Is the pipeline healthy, and is it producing? Health tiles, freshness, backlogs, flow, mix, and the bot row. Leave this one open. |
| `pigeon-supply.json` | **Pigeon Supply** — where jobs come from and whether each source earns its poll budget. The funnel, the per-platform scorecard, churn. |
| `pigeon-engine.json` | **Pigeon Engine** — the machinery. Registry/poller, run performance, the two latencies, embedding, and the log panes. |
| `build_dashboards.py` + `_dashboard_lib.py` | The generator. **Edit these, not the JSON.** |
| `pigeon-alerts.json` | Grafana-managed alert rules (critical + warning groups). |
| `pigeon-pipeline.json` | The previous single dashboard. Superseded by the three above — kept so you can compare, delete once you are happy. |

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

## 6. Registry vocabulary

The registry gauges label platforms with short codes; the ingest metrics use domains:

`gh`=greenhouse · `lv`=lever · `as`=ashby · `sr`=smartrecruiters · `wk`=workable ·
`bz`=breezy · `ke`=keka · `zr`=zoho · `gt`=greythr · `zp`=zappyhire

Panels that use the short codes repeat this key in their description.

Registry panels use `max by (kind) (...)` rather than `{ats="all"}`. The per-platform `ats`
label on `feed_registry_{due_backlog,blocked,failing}` was added after the currently-deployed
build, so `{ats="all"}` matches nothing there — that is why the old "Due backlog" panel read
No data. `max by (kind)` returns the kind-level total under both metric shapes, so the panel
survives the deploy in either direction.

## 7. Apply the alert rules

**Replace `${prom}` and `${loki}` with your real datasource UIDs first** (Connections → Data
sources → your Prometheus/Loki → "Datasource UID"). Provisioning files do not resolve
template variables.

**UI import (Grafana 11+):** Alerting → Alert rules → **Import** → upload `pigeon-alerts.json`.

**Routing (set once in the UI):** Alerting → Contact points → **Telegram** (BotFather token +
admin chat id; Parse Mode = None). Notification policy: route by `severity` — `critical`
instant (group wait 0s), `warning` grouped (group wait 5m). See
`.plan/observability-queries.md` §4.

> The alert rules have **not** been revised alongside these dashboards. Several of them
> reference the old panel semantics (notably anything thresholding
> `feed_delivery_latency_seconds` in minutes, which is job age and not our speed). Worth a
> pass before relying on them.

## 8. Keeping it in sync

- **Metric contract:** `feed/src/metrics.py` + `bot/core/metrics.py` are the single source of
  truth. Change a metric there, then change the generator here.
- **Cardinality law:** bounded-enum labels only (`source`, `platform`, `category`,
  `experience_band`, `reason`, `verdict`, `gate`, `status`, `stage`, `service`, `kind`,
  `ats`, `poll_tier`). Never `job_id`/`user_id`/`company`/`url` — those go in the log body or
  Loki structured metadata.
- **Alert ownership split:** the app fires instant, context-rich alerts (breaker trip, Groq
  key exhaustion) through the bot; Grafana owns the slow cross-run backstop. Don't put the
  same condition in both or you double-page.
