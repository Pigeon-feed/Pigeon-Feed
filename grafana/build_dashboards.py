"""Build the three Pigeon dashboards. Run: python grafana/build_dashboards.py

Panel conventions and the reasoning behind them live in _dashboard_lib.py. The short version:
rates are per HOUR, one magnitude per axis, no clamp_min on a rate ratio, and a healthy zero
renders as 0 rather than "No data". Panels marked [after deploy] read metrics added on this
branch and are correct but empty until the feed ships.
"""
from _dashboard_lib import (  # noqa: E402
    ATS_CODE_KEY, BASE_VARS, GREEN, RED, AMBER, BLUE, POLLING_UNIT_NOTE, PURPLE,
    SOURCE_VAR, UP_MAP,
    bargauge, collect, dashboard, ds_var, hours_since_success, legend, logs, panel,
    q, query_var, row, stat, table, text_var, thresholds, timeseries, ts_custom,
    ts_options, write)


# =========================================================================== A. OVERVIEW
def build_overview():
    P = []
    A = P.append

    A(stat(1, "Feed", [q('up{job="feed"}', "feed")],
           desc="Prometheus scrape target. DOWN means the process is gone or /metrics is "
                "unreachable - every other panel goes flat for the same reason, so check "
                "this one first.",
           unit="none", mappings=UP_MAP, no_value="NO SCRAPE",
           thr=thresholds((None, RED), (1, GREEN)), text_size=36))

    A(stat(2, "Bot", [q('up{job="bot"}', "bot")],
           desc="[after deploy] Needs the prometheus.scrape \"pigeon_bot\" block in Alloy plus "
                "BOT_METRICS_HOST/METRICS_TOKEN. Until then there is no transport from Render "
                "and this stays blank - that is why every bot_* panel was empty. The bot has "
                "always exposed /metrics; nothing was ever able to reach it.",
           unit="none", mappings=UP_MAP, no_value="not scraped",
           thr=thresholds((None, RED), (1, GREEN)), text_size=36))

    A(stat(3, "Host RAM used", [q(
        '1 - node_memory_MemAvailable_bytes{job="integrations/unix"}'
        ' / node_memory_MemTotal_bytes{job="integrations/unix"}', "{{instance}}")],
        desc="Physical RAM pressure per host. The current feed host is a 0.93 GiB x86_64 "
             "machine with 2 GiB swap. RAM and swap are not additive capacity; when this rises, "
             "inspect queue lag and tick duration for the slowdown caused by memory pressure.",
        unit="percentunit", decimals=1, mn=0, mx=1, graph="area",
        thr=thresholds((None, GREEN), (0.75, AMBER), (0.90, RED))))

    A(stat(4, "Errors (1h)", [q("sum(increase(feed_errors_total[1h])) or vector(0)", "errors")],
           desc="`or vector(0)` on purpose: a counter that has never fired has NO series, so "
                "without it a healthy zero rendered as 'No data' and looked identical to a "
                "broken panel.",
           unit="short", decimals=0, thr=thresholds((None, GREEN), (1, RED))))

    A(stat(5, "Written (24h)",
           [q("sum(increase(feed_jobs_written_total[24h])) or vector(0)", "jobs")],
           desc="New jobs added to the corpus in a trailing 24h window.",
           unit="short", decimals=0, graph="area", thr=thresholds((None, BLUE))))

    A(stat(6, "Delivered (24h)",
           [q('sum(increase(feed_jobs_delivered_total{status="delivered"}[24h])) or vector(0)',
              "delivered")],
           desc="Jobs pushed to the bot. Compare with Written: the gap is jobs that were "
                "already too old to deliver by the time we found them.",
           unit="short", decimals=0, graph="area", thr=thresholds((None, BLUE))))

    A(stat(7, "Delivery success (24h)", [q(
        'sum(increase(feed_jobs_delivered_total{status="delivered"}[24h]))'
        ' / sum(increase(feed_jobs_delivered_total[24h]))', "success")],
        desc="Of the pushes we ATTEMPTED, how many the bot accepted. Deliberately has no "
             "clamp_min on the denominator: during an idle window this reads 'idle' instead "
             "of the red 0% the clamped version produced.",
        unit="percentunit", decimals=1, mn=0, mx=1, no_value="idle",
        thr=thresholds((None, RED), (0.95, GREEN))))

    A(stat(8, "Deliverable share (24h)", [q(
        'sum(increase(feed_jobs_deliverability_total{verdict="fresh"}[24h]))'
        ' / sum(increase(feed_jobs_deliverability_total[24h]))', "fresh")],
        desc="[after deploy] Of everything WRITTEN, the share whose posting date was recent "
             "enough to pass the 24h freshness gate. Measured at roughly 75% - the missing "
             "quarter is fetched, filtered, stored, and can never reach a user. This is the "
             "single number that was invisible before.",
        unit="percentunit", decimals=1, mn=0, mx=1, no_value="after deploy",
        thr=thresholds((None, RED), (0.6, AMBER), (0.8, GREEN))))

    A(bargauge(9, "Time since each source last succeeded",
               [q(hours_since_success(False), "{{source}}")],
               desc="Bar length is meaningful now: max is pinned to 6h, so a full bar is a "
                    "real problem. Without a max, two sources both reading 0.0h still drew "
                    "different-length bars.",
               unit="h", decimals=2, mn=0, mx=6,
               thr=thresholds((None, GREEN), (1, AMBER), (3, RED))))

    A(timeseries(10, "Backlogs", [
        q("feed_delivery_queue_depth", "delivery queue"),
        q("feed_embedding_backlog", "embedding backlog", ref="B")],
        desc="Delivery queue is a TRUE count of the deliverable set. It used to be the size "
             "of the batch about to be pushed, so it saturated at DELIVERY_MAX_PER_RUN (200) "
             "and could never report a real backlog. Both should sit near zero; a sustained "
             "climb in either means a worker is not keeping up.",
        unit="short", decimals=0, mn=0, axis_label="items waiting",
        custom=ts_custom(fillOpacity=20),
        thr=thresholds((None, GREEN), (200, AMBER), (2000, RED))))

    A(stat(11, "Longest-unpolled board",
           [q("feed_registry_oldest_check_age_seconds", "{{kind}}")],
           desc="Age of the least-recently-checked ACTIVE board. Every board in production "
                "carries a real poll status, so this is a genuine poller-staleness signal: "
                "if it climbs past a few days the scheduler is not getting all the way round "
                "the catalogue.",
           unit="s", decimals=1,
           thr=thresholds((None, GREEN), (172800, AMBER), (604800, RED))))

    A(timeseries(12, "New jobs written per hour, by platform", [
        q('sum by (platform) (rate(feed_jobs_written_total{source=~"$source"}[30m])) * 3600',
          "{{platform}}")],
        desc="Per HOUR, not per second. A rate in jobs/second reads 0.003 and every y-axis "
             "label rounds to 0.0 - that is why the old throughput panels looked empty. "
             "[after deploy] the per-platform split appears; before that, one combined series.",
        unit="short", decimals=1, mn=0, axis_label="jobs/hour",
        custom=ts_custom(bars=True, stack="normal")))

    A(timeseries(13, "Written vs delivered per hour", [
        q("sum(rate(feed_jobs_written_total[30m])) * 3600", "written"),
        q('sum(rate(feed_jobs_delivered_total{status="delivered"}[30m])) * 3600',
          "delivered", ref="B")],
        desc="The two lines should track each other. A persistent gap is jobs being written "
             "that the freshness gate then refuses to deliver.",
        unit="short", decimals=1, mn=0, axis_label="jobs/hour",
        custom=ts_custom(fillOpacity=10)))

    A(bargauge(14, "Written by platform (24h)", [q(
        'sum by (platform) (increase(feed_jobs_written_total[24h]))', "{{platform}}")],
        desc="[after deploy] `source` names the ADAPTER (ats, workday, niche, jobspy, naukri, "
             "wellfound); `platform` names the vendor behind it - greenhouse.io, lever.co, "
             "cutshort.io, indeed.com and so on, about twenty in all. Without it, one adapter "
             "was one bar covering eleven very different vendors. The split was already being "
             "computed for the orchestrator's log line and thrown away before Prometheus saw "
             "it. Every new adapter appears here by itself, with no dashboard change.",
        unit="short", decimals=0, no_value="after deploy", thr=thresholds((None, BLUE))))

    A(bargauge(15, "Deliverability of what we wrote (24h)", [q(
        'sum by (verdict) (increase(feed_jobs_deliverability_total[24h]))', "{{verdict}}")],
        desc="[after deploy] fresh = will be delivered. too_old = the posting was already past "
             "the 24h gate when we first saw it. no_date = the source exposes no posting date, "
             "and a job with no date is never delivered.",
        unit="short", decimals=0, no_value="after deploy", thr=thresholds((None, BLUE))))

    A(bargauge(16, "Category mix (24h)", [q(
        'sum by (category) (increase(feed_jobs_written_category_total{category=~"$category"}[24h]))',
        "{{category}}")],
        desc="What kind of work the corpus is actually made of.",
        unit="short", decimals=0, thr=thresholds((None, PURPLE))))

    # --- Bot row. Every panel here is [after deploy]: the bot has always exposed /metrics but
    # nothing could reach it, so no bot_* series has ever existed. Kept as a row on Overview
    # rather than a fourth dashboard - six panels do not need their own page yet.
    A(timeseries(17, "Alerts received from feed, per hour", [
        q("rate(bot_job_alerts_received_total[30m]) * 3600", "received"),
        q('sum(rate(bot_alerts_sent_total{status="delivered"}[30m])) * 3600',
          "sent to users", ref="B")],
        desc="[after deploy] One received alert fans out to many sent messages, so `sent` "
             "sitting far above `received` is normal and healthy. `received` flat at zero "
             "while the feed reports deliveries means the feed->bot hop is broken.",
        unit="short", decimals=1, mn=0, axis_label="per hour", no_value="after deploy",
        custom=ts_custom(fillOpacity=10)))

    A(stat(18, "Users matched per alert", [q(
        "sum(increase(bot_users_matched_total[24h]))"
        " / sum(increase(bot_job_alerts_received_total[24h]))", "users/alert")],
        desc="[after deploy] Average number of users a job clears the relevance floor for. "
             "Near zero means the matching is too strict or the corpus does not fit anyone; "
             "very high means the floor is too loose and users will get spammed.",
        unit="short", decimals=2, no_value="after deploy", thr=thresholds((None, BLUE))))

    A(timeseries(19, "Alerts sent vs suppressed, per hour", [
        q("sum by (surface, status) (rate(bot_alerts_sent_total[30m])) * 3600",
          "{{surface}} {{status}}"),
        q("sum by (reason) (rate(bot_alerts_suppressed_total[30m])) * 3600",
          "suppressed: {{reason}}", ref="B")],
        desc="[after deploy] Suppressed = matched above the floor but held back by the "
             "per-user hourly/daily caps or the fingerprint dedup. Without it, the gap "
             "between users matched and alerts sent is unexplained, and cap-throttling looks "
             "exactly like poor matching.",
        unit="short", decimals=1, mn=0, axis_label="per hour", no_value="after deploy",
        custom=ts_custom(fillOpacity=10)))

    A(panel(20, "Match score of delivered alerts", "heatmap",
            [q("sum by (le) (rate(bot_match_score_bucket[1h]))", "{{le}}", fmt="heatmap")],
            desc="[after deploy] Score distribution of what actually SHIPPED. The histogram "
                 "was declared in the bot from the start and never observed anywhere, so this "
                 "panel had no data source even once the transport existed. A distribution "
                 "hugging the floor means users are getting filler.",
            unit="short",
            options={"legend": {"show": True, "placement": "bottom"},
                     "calculate": False,
                     "color": {"mode": "scheme", "scheme": "Turbo", "steps": 64,
                               "reverse": False, "exponent": 0.5, "fill": "dark-orange"},
                     "yAxis": {"unit": "short", "decimals": 2},
                     "cellGap": 1, "cellValues": {},
                     "tooltip": {"mode": "single", "showColorScale": False, "yHistogram": True},
                     "exemplars": {"color": "rgba(255,0,255,0.7)"},
                     "filterValues": {"le": 1e-9},
                     "rowsFrame": {"layout": "auto"},
                     "showValue": "never"}))

    A(timeseries(21, "Bot log lines dropped", [
        q("sum by (reason) (rate(bot_log_lines_dropped_total[30m])) * 3600", "{{reason}}")],
        desc="[after deploy] The log shipper drops on a full buffer or after exhausted "
             "retries. It used to do both in total silence, so a broken Loki push just made "
             "the dashboard look quiet. Anything non-zero here means you are not seeing all "
             "the bot's logs.",
        unit="short", decimals=0, mn=0, axis_label="lines/hour", no_value="after deploy",
        custom=ts_custom(fillOpacity=20),
        thr=thresholds((None, GREEN), (1, RED))))

    rows = [
        row("Is it healthy?", [("panel-1", 3, 4), ("panel-2", 3, 4), ("panel-3", 4, 4),
                               ("panel-4", 3, 4), ("panel-5", 4, 4), ("panel-6", 4, 4),
                               ("panel-7", 3, 4)]),
        row("Is it producing?", [("panel-8", 4, 6), ("panel-9", 8, 6), ("panel-10", 8, 6),
                                 ("panel-11", 4, 6)]),
        row("Flow", [("panel-12", 12, 8), ("panel-13", 12, 8)]),
        row("Mix", [("panel-14", 8, 7), ("panel-15", 8, 7), ("panel-16", 8, 7)]),
        row("Bot (needs the Alloy scrape block + METRICS_TOKEN)",
            [("panel-17", 12, 7), ("panel-19", 12, 7),
             ("panel-18", 4, 7), ("panel-20", 12, 7), ("panel-21", 8, 7)]),
    ]
    return dashboard(
        "Pigeon Overview",
        "One screen: is the pipeline healthy, and is it producing? Start here; drop into "
        "Pigeon Supply for per-source questions and Pigeon Engine for machinery questions.",
        ["pigeon", "overview"], collect(*P), rows,
        BASE_VARS + [SOURCE_VAR,
                     query_var("category", "Category",
                               "label_values(feed_jobs_written_category_total, category)")])


# ============================================================================= B. SUPPLY
def build_supply():
    P = []
    A = P.append

    funnel = [
        (1, "Postings read",
         'sum(increase(feed_raw_items_seen_total{source=~"$source"}[24h])) or vector(0)',
         "[after deploy] Every posting we actually looked at, BEFORE any filter, across ALL "
         "sources. The old funnel started after the India and tech gates, so the two biggest "
         "filters in the system were counted nowhere and this number did not exist. Note the "
         "two halves: ats/workday poll GLOBAL boards and gate them down to India tech, so for "
         "them 'read' is far larger than 'reached the pipeline'. niche/jobspy/naukri/wellfound "
         "are India-native and gate nothing, so for them the two numbers are equal."),
        (2, "Rejected: not India",
         'sum(increase(feed_gate_rejected_total{gate="not_india", source=~"$source"}[24h]))'
         ' or vector(0)',
         "[after deploy] ats/workday only - they poll global boards and most of what comes "
         "back is not an India role. The India-native sources never reject on location, so "
         "they contribute nothing here by design."),
        (3, "Rejected: not tech",
         'sum(increase(feed_gate_rejected_total{gate="not_tech", source=~"$source"}[24h]))'
         ' or vector(0)',
         "[after deploy] India roles that are not tech, ats/workday only. India is tested "
         "first, so this is a subset of India-eligible postings, not of everything. For the "
         "India-native sources the equivalent rejection happens inside the pipeline and shows "
         "up on 'Drops inside the pipeline' as `nontech`."),
        (4, "Reached the pipeline",
         'sum(increase(feed_jobs_fetched_total{source=~"$source"}[24h])) or vector(0)',
         "Gate survivors handed to the ingest gauntlet."),
        (5, "Already in the ledger",
         'sum(increase(feed_jobs_deduped_total{source=~"$source"}[24h])) or vector(0)',
         "Seen within the ledger gap window, so dropped. This is the bulk of every run and it "
         "is NORMAL: we re-poll the same board every few minutes and see the same postings."),
        (6, "Written",
         'sum(increase(feed_jobs_written_total{source=~"$source"}[24h])) or vector(0)',
         "Genuinely new jobs added to the corpus."),
    ]
    for pid, title, expr, desc in funnel:
        A(stat(pid, title, [q(expr, title.lower())], desc=desc, unit="short", decimals=0,
               no_value="after deploy" if "after deploy" in desc else None,
               thr=thresholds((None, BLUE))))

    A(stat(7, "New-job yield", [q(
        'sum(increase(feed_jobs_written_total{source=~"$source"}[24h]))'
        ' / sum(increase(feed_raw_items_seen_total{source=~"$source"}[24h]))', "yield")],
        desc="[after deploy] Written divided by postings read, across every source. For ATS "
             "expect a fraction of one percent - roughly one new job per two hundred postings "
             "examined. The India-native sources should score far higher, because they gate "
             "nothing and their listings are already India tech. This is the headline "
             "efficiency number for the supply side, and its denominator did not exist "
             "before. Use the Source picker to read it one adapter at a time - the blended "
             "number across a gating and a non-gating source is not very meaningful.",
        unit="percentunit", decimals=3, no_value="after deploy",
        thr=thresholds((None, BLUE))))

    A(table(8, "Per-platform scorecard (24h)", [
        q('sum by (platform) (increase(feed_raw_items_seen_total[24h]))',
          ref="A", instant=True, fmt="table"),
        q('sum by (platform) (increase(feed_jobs_fetched_total[24h]))',
          ref="B", instant=True, fmt="table"),
        q('sum by (platform) (increase(feed_jobs_written_total[24h]))',
          ref="C", instant=True, fmt="table"),
        q('sum by (platform) (increase(feed_jobs_deliverability_total{verdict="fresh"}[24h]))',
          ref="D", instant=True, fmt="table"),
        q('sum by (platform) (increase(feed_jobs_deliverability_total{verdict="fresh"}[24h]))'
          ' / sum by (platform) (increase(feed_jobs_deliverability_total[24h]))',
          ref="E", instant=True, fmt="table")],
        desc="[after deploy] THE panel this whole exercise was for. One row per board vendor, "
             "answering 'is this source worth polling?'. Watch the Deliverable % column: a "
             "vendor can produce plenty of jobs and still be near-useless if its postings are "
             "already stale when we find them. The three queries are joined on platform and "
             "the Prometheus bookkeeping columns are dropped, so it reads as one table rather "
             "than three unjoined frames behind a picker.",
        unit="short", decimals=0,
        transforms=[
            {"id": "joinByField", "options": {"byField": "platform", "mode": "outer"}},
            {"id": "filterFieldsByName",
             "options": {"include": {"pattern": "^(platform|Value #[A-Z])$"}}},
            {"id": "organize", "options": {"excludeByName": {}, "indexByName": {},
                                           "renameByName": {
                                               "platform": "Platform",
                                               "Value #A": "Postings read",
                                               "Value #B": "Reached pipeline",
                                               "Value #C": "Written",
                                               "Value #D": "Deliverable",
                                               "Value #E": "Deliverable %"}}},
            {"id": "sortBy", "options": {"fields": {},
                                         "sort": [{"field": "Written", "desc": True}]}}],
        overrides=[
            {"matcher": {"id": "byName", "options": "Deliverable %"},
             "properties": [{"id": "unit", "value": "percentunit"},
                            {"id": "decimals", "value": 1},
                            {"id": "custom.cellOptions",
                             "value": {"type": "color-text"}},
                            {"id": "thresholds", "value": thresholds(
                                (None, RED), (0.6, AMBER), (0.85, GREEN))}]},
            {"matcher": {"id": "byName", "options": "Written"},
             "properties": [{"id": "custom.cellOptions",
                             "value": {"type": "gauge", "mode": "gradient"}}]}]))

    A(timeseries(9, "Deliverable share by platform", [q(
        'sum by (platform) (increase(feed_jobs_deliverability_total{verdict="fresh"}[1h]))'
        ' / sum by (platform) (increase(feed_jobs_deliverability_total[1h]))',
        "{{platform}}")],
        desc="[after deploy] A vendor whose line sits near the bottom is publishing postings "
             "we only discover after they have gone stale. That is a polling-cadence problem "
             "or a dead source, and it is invisible in a raw job count.",
        unit="percentunit", decimals=1, mn=0, mx=1, no_value="after deploy",
        custom=ts_custom(fillOpacity=0)))

    A(timeseries(10, "How stale a posting was when we first saw it", [
        q('histogram_quantile(0.50, sum by (le, platform) '
          '(rate(feed_job_age_at_write_seconds_bucket[6h])))', "p50 {{platform}}"),
        q('histogram_quantile(0.90, sum by (le, platform) '
          '(rate(feed_job_age_at_write_seconds_bucket[6h])))', "p90 {{platform}}", ref="B")],
        desc="[after deploy] published_time -> first_seen, PER VENDOR. This is board-polling lag "
             "and it is the real reason a quarter of the corpus is undeliverable: measured "
             "mean is around 12 days, and ashby averaged 736h against zappyhire's 1h. A "
             "vendor high on this panel is one we discover too late to deliver, which is a "
             "polling-cadence problem rather than a bad source.",
        unit="s", no_value="after deploy", custom=ts_custom(fillOpacity=0)))

    A(timeseries(11, "Repeat sightings per hour", [
        q('sum by (source) (rate(feed_reposts_total[30m])) * 3600', "{{source}}")],
        desc="Postings already in the seen_jobs ledger, so not written again. This runs at "
             "roughly 85% of everything fetched and that is the NORMAL steady state of a "
             "poller, not an alarm - the old title called it 'age-laundering', which implied "
             "something suspicious. What matters is the SHAPE: a sudden drop to zero means "
             "the ledger stopped matching, which would flood the corpus with duplicates.",
        unit="short", decimals=0, mn=0, axis_label="repeats/hour",
        custom=ts_custom(fillOpacity=10)))

    A(timeseries(12, "Duplicate share of everything fetched", [q(
        "sum(increase(feed_jobs_deduped_total[1h]))"
        " / sum(increase(feed_jobs_fetched_total[1h]))", "duplicate share")],
        desc="Runs at about 99.4%: of roughly 62,000 postings fetched a day, around 300 are "
             "new. The previous version divided two per-SECOND rates with clamp_min(x, 1) on "
             "the denominator; since the fetch rate is under 1/s much of the time, the clamp "
             "replaced the real denominator with 1 and understated the ratio badly. Counts "
             "over a window need no clamp.",
        unit="percentunit", decimals=2, mn=0, mx=1, custom=ts_custom(fillOpacity=10)))

    A(bargauge(13, "Experience mix (24h)", [q(
        'sum by (experience_band) '
        '(increase(feed_jobs_written_experience_total{experience_band=~"$experience"}[24h]))',
        "{{experience_band}}")],
        desc="`unknown` runs at about a third of everything written - those jobs can still be "
             "delivered, but the bot has less to match on.",
        unit="short", decimals=0, thr=thresholds((None, PURPLE))))

    A(timeseries(14, "Fetched per hour by platform", [q(
        'sum by (platform) (rate(feed_jobs_fetched_total{source=~"$source"}[30m])) * 3600',
        "{{platform}}")],
        desc="Volume reaching the pipeline. Compare the shape against Written per hour on the "
             "Overview: a vendor with high fetch and near-zero write is spending poll budget "
             "to re-read jobs we already have.",
        unit="short", decimals=0, mn=0, axis_label="postings/hour",
        custom=ts_custom(bars=True, stack="normal")))

    A(timeseries(15, "Gate rejections per hour", [q(
        'sum by (gate) (rate(feed_gate_rejected_total[30m])) * 3600', "{{gate}}")],
        desc="[after deploy] A sudden collapse in not_india rejections usually means a gate "
             "regression, not a supply change - the India and category filters are word-bounded "
             "regexes and a relaxed pattern would show up here first, as a flood of writes.",
        unit="short", decimals=0, mn=0, axis_label="rejected/hour", no_value="after deploy",
        custom=ts_custom(stack="normal", fillOpacity=25)))

    A(timeseries(16, "Drops inside the pipeline, per hour", [q(
        'sum by (reason) (rate(feed_jobs_dropped_total[30m])) * 3600', "{{reason}}")],
        desc="Scam rejects and malformed records. Normally flat at zero - the India and tech "
             "filters run earlier, in the adapter, and are on the Gate rejections panel. Zero "
             "here is the healthy state, which is why it reads 'none' rather than 'No data'.",
        unit="short", decimals=0, mn=0, axis_label="dropped/hour", no_value="none",
        custom=ts_custom(stack="normal", fillOpacity=25)))

    rows = [
        row("The funnel (24h)", [("panel-1", 4, 4), ("panel-2", 4, 4), ("panel-3", 4, 4),
                                 ("panel-4", 4, 4), ("panel-5", 4, 4), ("panel-6", 4, 4),
                                 ("panel-7", 4, 4)]),
        row("Per-platform scorecard", [("panel-8", 24, 11)]),
        row("Is each source worth polling?", [("panel-9", 12, 8), ("panel-10", 12, 8)]),
        row("Volume and churn", [("panel-14", 12, 8), ("panel-11", 12, 8),
                                 ("panel-12", 12, 8), ("panel-15", 12, 8)]),
        row("What gets filtered, and what survives", [("panel-16", 12, 7),
                                                      ("panel-13", 12, 7)]),
    ]
    return dashboard(
        "Pigeon Supply",
        "Where jobs come from and whether each source earns its poll budget. The funnel runs "
        "postings read -> gates -> pipeline -> dedup -> written -> deliverable.",
        ["pigeon", "supply"], collect(*P), rows,
        BASE_VARS + [SOURCE_VAR,
                     query_var("experience", "Experience band",
                               "label_values(feed_jobs_written_experience_total, "
                               "experience_band)")])


# ============================================================================= C. ENGINE
def build_engine():
    P = []
    A = P.append

    A(bargauge(26, "Provider lanes enabled", [q(
        "feed_provider_enabled", "{{provider}} {{lane}}")],
        desc="Every fixed provider/lane is explicit: 1 enabled, 0 disabled. A missing row is a "
             "metrics defect, never interpreted as an intentional off switch.",
        unit="short", decimals=0, mn=0, thr=thresholds((None, RED), (1, GREEN))))

    A(table(32, "Effective deploy switches", [q(
        "feed_config_flag", ref="A", instant=True, fmt="table")],
        desc="The switches resolved by each live process at startup. OFF is often intentional; "
             "origin shows whether Vault, the container environment, or the code default set "
             "the value.",
        unit="none", decimals=0,
        transforms=[
            {"id": "filterFieldsByName",
             "options": {"include": {"pattern": "^(instance|flag|origin|Value)$"}}},
            {"id": "organize", "options": {"excludeByName": {}, "indexByName": {
                "instance": 0, "flag": 1, "origin": 2, "Value": 3},
                "renameByName": {"instance": "Instance", "flag": "Flag",
                                 "origin": "Origin", "Value": "State"}}},
        ],
        overrides=[
            {"matcher": {"id": "byName", "options": "State"},
             "properties": [
                 {"id": "mappings", "value": [{"type": "value", "options": {
                     "0": {"text": "OFF", "color": RED, "index": 0},
                     "1": {"text": "ON", "color": GREEN, "index": 1}}}]},
                 {"id": "custom.cellOptions", "value": {"type": "color-text"}},
             ]},
        ]))

    A(timeseries(27, "Exact durable queue state", [q(
        'sum by (provider, lane, state) (feed_queue_units)',
        "{{provider}} {{lane}} {{state}}")],
        desc="One exact cached SQLite snapshot each minute. Runnable, leased, retry-wait, "
             "not-due and terminal work are separate; adapter-level success cannot hide a "
             "provider that received no service.",
        unit="short", decimals=0, mn=0, axis_label="units",
        custom=ts_custom(stack="normal", fillOpacity=30)))

    A(bargauge(28, "Oldest due by provider/lane", [q(
        "feed_queue_oldest_due_age_seconds", "{{provider}} {{lane}}")],
        desc="True lateness from next_poll_at, including work never attempted. This replaces "
             "the misleading last-checked clock that reported zero for never-polled debt.",
        unit="s", decimals=0, mn=0,
        thr=thresholds((None, GREEN), (3600, AMBER), (21600, RED))))

    A(timeseries(29, "Work-unit outcomes per hour", [q(
        'sum by (provider, lane, outcome) (rate(feed_work_units_total[30m])) * 3600',
        "{{provider}} {{lane}} {{outcome}}")],
        desc="Provider/work-unit boundary, not parent adapter ticks. `empty_success` is useful "
             "service; `no_attempt` means due work had no usable route; typed failures remain "
             "visible even when a sibling provider succeeds.",
        unit="short", decimals=1, mn=0, axis_label="units/hour",
        custom=ts_custom(fillOpacity=10)))

    A(bargauge(30, "Maintenance overdue", [q(
        "feed_maintenance_overdue_age_seconds", "{{task}}")],
        desc="Durable anchored schedules survive deploys. A failed task stays overdue and waits "
             "only for bounded retry; successful runs advance from the scheduled boundary.",
        unit="s", decimals=0, mn=0,
        thr=thresholds((None, GREEN), (300, AMBER), (3600, RED))))

    A(stat(31, "Exact snapshot age", [q(
        "time() - feed_registry_snapshot_completed_timestamp_seconds", "age")],
        desc="Five-minute exact snapshot; alert after 12 minutes without a success. A failed "
             "refresh retains the previous complete values and lets this age become stale.",
        unit="s", decimals=0,
        thr=thresholds((None, GREEN), (360, AMBER), (720, RED))))

    A(timeseries(1, "Polling units by tier", [q(
        'sum by (kind, poll_tier) (feed_registry_boards{kind=~"$kind"})',
        "{{kind}} {{poll_tier}}")],
        desc=POLLING_UNIT_NOTE + " How the scheduler is spending its budget, and the most "
             "useful registry signal there is - it was collected all along and shown on no "
             "panel. Board tiers: `new` is probation for an unproven board, `dormant` yields "
             "no India jobs and is re-checked rarely. Listing tiers run hot > fast > medium > "
             "slow > floor, demoted a step each time a target returns nothing new.",
        unit="short", decimals=0, mn=0, axis_label="units",
        custom=ts_custom(stack="normal", fillOpacity=35)))

    A(bargauge(2, "Polling units by last result", [q(
        'sum by (kind, last_status) (feed_registry_boards_status{kind=~"$kind"})',
        "{{kind}} {{last_status}}")],
        desc="The real sweep-progress signal, and another metric that existed but was never "
             "plotted. For boards, `not_modified` is an ETag 304 - it answered and had nothing "
             "new, the cheap healthy case. For listing targets, `no_new` is the same idea, "
             "`exhausted` means the pages ran out and `unlisted` means the target no longer "
             "appears and has been retired. `never_polled` is the honest name for a unit the "
             "sweep has not reached yet.",
        unit="short", decimals=0, thr=thresholds((None, BLUE))))

    A(timeseries(3, "Due backlog", [q(
        'max by (kind) (feed_registry_due_backlog{kind=~"$kind"})', "{{kind}}")],
        desc="Polling units already past their next-poll time. Rising means the poller is "
             "falling behind and units are going stale. Uses max by (kind) deliberately: the "
             "ats=\"all\" rollup is the sum of its parts, so max returns the kind-level total "
             "whether or not a build emits the per-vendor split. That label has been reverted "
             "off main once already, and a panel that breaks on a rollback is one you stop "
             "trusting.",
        unit="short", decimals=0, mn=0, axis_label="units due",
        custom=ts_custom(fillOpacity=15),
        thr=thresholds((None, GREEN), (500, AMBER), (2000, RED))))

    A(timeseries(4, "Units with consecutive failures", [q(
        'max by (kind) (feed_registry_failing{kind=~"$kind"})', "{{kind}}")],
        desc="A unit that failed its last poll. At board scale a large number is normal "
             "background churn (a scrape misses, a board 404s) and it is only interesting "
             "when it JUMPS or clusters on one vendor - see the panel to the right. For "
             "niche/jobspy the counts are small enough that any non-zero value is worth a "
             "look. Deliberately NOT stacked with blocked: different states, different "
             "responses, and stacking them produced a total that meant nothing.",
        unit="short", decimals=0, mn=0, axis_label="units",
        custom=ts_custom(fillOpacity=15)))

    A(timeseries(5, "Failing units by vendor", [q(
        'feed_registry_failing{ats!="all", kind=~"$kind"}', "{{kind}} {{ats}}")],
        desc="Per-vendor breakdown of the panel to the left, and the whole reason the vendor "
             "label exists. A spike confined to one vendor is that vendor rate-limiting or "
             "changing its API; a spike across all of them is usually the host's network. "
             "Boards use short codes, listing targets use domains: " + ATS_CODE_KEY,
        unit="short", decimals=0, mn=0, axis_label="units",
        custom=ts_custom(fillOpacity=10)))

    A(timeseries(6, "Blocked boards", [q(
        'max by (kind) (feed_registry_blocked)', "{{kind}}")],
        desc="Boards explicitly marked blocked. Currently zero in production. Unlike failing, "
             "any sustained non-zero value here is worth looking at. Board kinds only - a "
             "listing target has no blocked state, so niche/jobspy never appear here. An "
             "absent series is honest; a zero would assert something we did not measure.",
        unit="short", decimals=0, mn=0, axis_label="boards",
        custom=ts_custom(fillOpacity=15),
        thr=thresholds((None, GREEN), (1, AMBER))))

    A(stat(7, "Longest-unpolled unit", [q(
        'feed_registry_oldest_check_age_seconds{kind=~"$kind"}', "{{kind}}")],
        desc="Compatibility view of true oldest due age, derived from next_poll_at. Never-polled "
             "work is included instead of incorrectly reading as zero.",
        unit="s", decimals=1,
        thr=thresholds((None, GREEN), (172800, AMBER), (604800, RED))))

    A(bargauge(8, "Active units by vendor", [q(
        'sum by (kind, ats) (feed_registry_boards_active{kind=~"$kind"})', "{{kind}} {{ats}}")],
        desc="Queue size per vendor. Note this counts is_active, which is NOT the same as "
             "being polled often - a board can be active and still sit on the dormant tier. "
             "Read it together with Polling units by tier. " + ATS_CODE_KEY,
        unit="short", decimals=0, thr=thresholds((None, BLUE))))

    A(timeseries(24, "Target poll verdicts per hour", [q(
        'sum by (source, platform, verdict) (rate(feed_target_polls_total[30m])) * 3600',
        "{{platform}} {{verdict}}")],
        desc="One poll of one listing page or search query, for the queue-backed sources. This "
             "is where jobspy's real failure surface finally becomes a graph: `blocked` is the "
             "IP or the query pattern being refused (406/429/recaptcha), `broken` is a config "
             "or library-shape problem, `empty` is a genuinely healthy 'nothing new'. Those "
             "three used to be indistinguishable from outside, and all three were being "
             "written into the source-runs counter under a made-up source name.",
        unit="short", decimals=0, mn=0, axis_label="polls/hour", no_value="niche/jobspy off",
        custom=ts_custom(stack="normal", fillOpacity=30)))

    A(timeseries(25, "Listing rows: seen vs new", [
        q('sum by (platform) (rate(feed_listing_rows_seen_total[30m])) * 3600', "seen {{platform}}"),
        q('sum by (platform) (rate(feed_listing_rows_new_total[30m])) * 3600',
          "new {{platform}}", ref="B")],
        desc="The seen-cache health check, and the one failure mode that hides from every "
             "other panel: a cache that WRONGLY reports 'already seen' produces a perfectly "
             "healthy-looking run - fetches succeed, no errors, no failures - and zero jobs. "
             "`seen` staying high while `new` sits flat at zero across every vendor is that "
             "signature. `new` is also what the tier policy reacts to, so it drives the whole "
             "queue cadence.",
        unit="short", decimals=0, mn=0, axis_label="rows/hour", no_value="niche/jobspy off",
        custom=ts_custom(fillOpacity=10)))

    A(bargauge(9, "India yield per platform", [q(
        'sum by (ats) (feed_registry_india_jobs) / sum by (ats) (feed_registry_total_jobs)',
        "{{ats}}")],
        desc="BOARD kinds only - a listing target has no job census, so niche/jobspy never "
             "appear here and that is correct, not missing data. India jobs as a SHARE of all "
             "jobs each vendor's boards advertise. The old panel plotted the two raw counts on "
             "one axis - 450,000 total against a few thousand India - which pinned the India "
             "line to zero and made the panel unreadable. A ratio has one magnitude. "
             + ATS_CODE_KEY,
        unit="percentunit", decimals=2, mn=0,
        thr=thresholds((None, AMBER), (0.02, GREEN))))

    A(bargauge(10, "India jobs seen per platform", [q(
        'sum by (ats) (feed_registry_india_jobs)', "{{ats}}")],
        desc="The absolute counterpart to the ratio panel, on its own axis where it is legible.",
        unit="short", decimals=0, thr=thresholds((None, BLUE))))

    A(timeseries(11, "Source run duration", [
        q('histogram_quantile(0.50, sum by (le, source) '
          '(rate(feed_source_run_duration_seconds_bucket[30m])))', "p50 {{source}}"),
        q('histogram_quantile(0.95, sum by (le, source) '
          '(rate(feed_source_run_duration_seconds_bucket[30m])))', "p95 {{source}}", ref="B"),
        q('sum by (source) (rate(feed_source_run_duration_seconds_sum[30m]))'
          ' / sum by (source) (rate(feed_source_run_duration_seconds_count[30m]))',
          "avg {{source}}", ref="C")],
        desc="The histogram buckets are coarse at the top (1, 5, 10, 30, 60, 120, 300, 600s), "
             "so the p95 line snaps to interpolated bucket edges and looks stepped. That is "
             "the bucket resolution, not jitter - the avg series is included because it moves "
             "smoothly and is easier to read a trend from.",
        unit="s", decimals=1, mn=0, custom=ts_custom(fillOpacity=0)))

    A(timeseries(12, "Source runs per hour", [q(
        'sum by (source, status) (rate(feed_source_runs_total[30m])) * 3600',
        "{{source}} {{status}}")],
        desc="One TICK of one adapter: ats/workday/niche/jobspy/naukri/wellfound, success, "
             "partial or error, nothing else. partial = a dispatcher unit that finished but "
             "lost part of its work (source health does not count it as a failure; the cause "
             "is in the dispatcher_unit_degraded log line). The queue-backed sources used to "
             "write their per-TARGET "
             "outcomes into this same counter under invented source names, so a sum here "
             "double-counted one parent tick plus N target polls. Per-target outcomes now have "
             "their own panel. Per HOUR: the old panel plotted runs per SECOND, which for a "
             "job running every couple of minutes is 0.008 - every gridline rendered 0.0.",
        unit="short", decimals=1, mn=0, axis_label="runs/hour",
        custom=ts_custom(fillOpacity=10)))

    A(timeseries(13, "Pipeline stage duration p95", [q(
        'histogram_quantile(0.95, sum by (le, stage) '
        '(rate(feed_pipeline_stage_duration_seconds_bucket[30m])))', "{{stage}}")],
        desc="[after deploy] classify / dedup / write. The histogram was declared in the "
             "metrics module from the start and never observed anywhere, so per-stage timing "
             "did not exist. It does now: this is where you find out whether a slow run is "
             "the regex work, the ledger lookup, or Mongo.",
        unit="s", decimals=2, mn=0, no_value="after deploy",
        custom=ts_custom(fillOpacity=0)))

    A(timeseries(14, "Our delivery latency (first seen -> delivered)", [
        q('histogram_quantile(0.50, sum by (le) '
          '(rate(feed_pipeline_latency_seconds_bucket[30m])))', "p50"),
        q('histogram_quantile(0.95, sum by (le) '
          '(rate(feed_pipeline_latency_seconds_bucket[30m])))', "p95", ref="B")],
        desc="[after deploy] The part we actually control: the row is in Mongo, how long until "
             "the bot has it? Expect minutes. THIS is the one worth alerting on - a p95 in "
             "hours means the delivery worker is starved, wedged, or its batch cap is too "
             "small. Needs the delivered_at timestamp added on this branch.",
        unit="s", decimals=0, mn=0, no_value="after deploy",
        custom=ts_custom(fillOpacity=0),
        thr=thresholds((None, GREEN), (1800, AMBER), (7200, RED))))

    A(timeseries(15, "Job age at delivery (board-polling lag, not our speed)", [
        q('histogram_quantile(0.50, sum by (le) '
          '(rate(feed_delivery_latency_seconds_bucket[1h])))', "p50"),
        q('histogram_quantile(0.95, sum by (le) '
          '(rate(feed_delivery_latency_seconds_bucket[1h])))', "p95", ref="B")],
        desc="How OLD a posting was when it reached a user. Measured p50 is about 5 hours and "
             "p95 about 21 hours, and that is NORMAL, not an incident: it is dominated by how "
             "long the poller took to find the job, and it is hard-capped at 24h because the "
             "freshness gate refuses anything older. The old panel called this 'Delivery "
             "latency' and put a red threshold at 30 minutes, so it sat permanently in the "
             "red while nothing was wrong. For our actual speed, use the panel to the left.",
        unit="s", decimals=0, mn=0, custom=ts_custom(fillOpacity=0)))

    A(timeseries(16, "Embedding backlog + 4h forecast", [
        q("feed_embedding_backlog", "backlog"),
        q("predict_linear(feed_embedding_backlog[1h], 4*3600)", "forecast", ref="B")],
        desc="Normally flat at zero - only two jobs pending out of ~19,000 embedded. The "
             "forecast is only meaningful once a real backlog builds.",
        unit="short", decimals=0, mn=0, custom=ts_custom(fillOpacity=10),
        thr=thresholds((None, GREEN), (2000, RED)),
        overrides=[{"matcher": {"id": "byName", "options": "forecast"},
                    "properties": [{"id": "custom.lineStyle",
                                    "value": {"dash": [10, 10], "fill": "dash"}},
                                   {"id": "custom.fillOpacity", "value": 0}]}]))

    A(timeseries(17, "Jobs embedded per sweep", [q(
        'sum(sum_over_time({service_name="Embedder", event="embedding_sweep_complete"}'
        ' | json | __error__="" | unwrap embedded [15m]))', "embedded", ds="loki")],
        desc="Log-derived. Gaps here are not failures: the sweep only logs when it embedded "
             "something, errored, or still has work pending, so a fully caught-up embedder "
             "writes no line at all and the series simply stops.",
        unit="short", decimals=0, mn=0, custom=ts_custom(bars=True)))

    A(timeseries(18, "Enrichment attempted per cycle", [q(
        'sum(sum_over_time({service_name="EnrichmentWorker", event="enrichment_cycle_complete"}'
        ' | json | __error__="" | unwrap attempted [15m]))', "attempted", ds="loki")],
        desc="Log-derived, and empty whenever the RSS/enrichment path is disabled - that is a "
             "configuration state, not a broken panel. EnrichmentWorker does not currently "
             "appear among the shipped service names.",
        unit="short", decimals=0, mn=0, no_value="enrichment disabled",
        custom=ts_custom(bars=True)))

    A(table(19, "Source triage", [
        q("time() - feed_source_last_success_timestamp_seconds",
          ref="A", instant=True, fmt="table"),
        q("sum by (source) (increase(feed_jobs_written_total[24h]))",
          ref="B", instant=True, fmt="table"),
        # `or (... * 0)` keeps the column PRESENT and reading 0 when no source has errored.
        # A bare sum returns no series at all in that case, and an outer join drops the whole
        # column, so a perfectly healthy system lost the column it most wanted to see as zero.
        q('sum by (source) (increase(feed_source_runs_total{status="error"}[6h]))'
          ' or (sum by (source) (feed_source_runs_total) * 0)',
          ref="C", instant=True, fmt="table")],
        desc="Rebuilt so it reads as one table. The three queries are joined on source and "
             "the Time / instance / job columns are dropped; previously they arrived as three "
             "separate frames behind a picker dropdown, with a horizontal scrollbar hiding "
             "the values.",
        unit="short", decimals=0,
        transforms=[
            {"id": "joinByField", "options": {"byField": "source", "mode": "outer"}},
            {"id": "filterFieldsByName",
             "options": {"include": {"pattern": "^(source|Value #[A-Z])$"}}},
            {"id": "organize", "options": {"excludeByName": {}, "indexByName": {},
                                           "renameByName": {
                                               "source": "Source",
                                               "Value #A": "Since last success",
                                               "Value #B": "Written 24h",
                                               "Value #C": "Failed runs 6h"}}}],
        overrides=[
            {"matcher": {"id": "byName", "options": "Since last success"},
             "properties": [{"id": "unit", "value": "s"},
                            {"id": "custom.cellOptions", "value": {"type": "color-text"}},
                            {"id": "thresholds", "value": thresholds(
                                (None, GREEN), (3600, AMBER), (10800, RED))}]},
            {"matcher": {"id": "byName", "options": "Failed runs 6h"},
             "properties": [{"id": "custom.cellOptions", "value": {"type": "color-text"}},
                            {"id": "thresholds", "value": thresholds(
                                (None, GREEN), (1, RED))}]}]))

    A(logs(20, "Live pipeline log", [q(
        '{service_name=~"$service", event=~"$event"} | json', ds="loki")],
        desc="Canonical wide events: one line per operation with its counts, not narration. "
             "Filter with the Service and Event pickers above."))

    A(logs(21, "Recent errors and warnings", [q(
        '{level=~"ERROR|WARNING|error|warning"} | json', ds="loki")],
        desc="Matches BOTH cases on purpose. The feed ships uppercase levels; the bot shipped "
             "lowercase until the fix on this branch, so a case-sensitive filter silently hid "
             "every bot error. This keeps working across the deploy in either direction."))

    A(timeseries(22, "Error-log volume by service", [q(
        'sum by (service_name) (count_over_time({level=~"ERROR|error"} [5m]))',
        "{{service_name}}", ds="loki")],
        desc="Which component is generating errors. Empty is the healthy state - production "
             "currently ships only INFO and WARNING - so it reads 'no errors' rather than the "
             "'No data' that is indistinguishable from a broken panel. Once the bot ships, its "
             "components appear here alongside the feed's instead of collapsing into one row.",
        unit="short", decimals=0, mn=0, axis_label="error lines", no_value="no errors",
        custom=ts_custom(stack="normal", fillOpacity=35)))

    A(logs(23, "One run's logs", [q(
        '{service_name=~"$service"} | json | run_id="$run_id"', ds="loki")],
        desc="Paste a run_id into the Run ID box above. run_id is Loki structured metadata, "
             "not an indexed label, so it is searchable without exploding the stream count."))

    rows = [
        row("Provider-first operational state",
            [("panel-26", 8, 7), ("panel-32", 16, 7),
             ("panel-28", 16, 7), ("panel-31", 8, 7),
             ("panel-27", 12, 9), ("panel-29", 12, 9),
             ("panel-30", 24, 7)]),
        row("Registry: is the poller keeping up?",
            [("panel-1", 12, 8), ("panel-2", 12, 8),
             ("panel-3", 8, 7), ("panel-7", 4, 7), ("panel-4", 6, 7), ("panel-6", 6, 7)]),
        row("Health by vendor",
            [("panel-5", 12, 8), ("panel-8", 12, 8)]),
        row("Queue-backed sources (niche / jobspy)",
            [("panel-24", 12, 8), ("panel-25", 12, 8)]),
        row("Board catalogue yield (ats / workday only)",
            [("panel-9", 12, 7), ("panel-10", 12, 7)]),
        row("Run performance",
            [("panel-11", 12, 8), ("panel-12", 12, 8),
             ("panel-13", 8, 8), ("panel-14", 8, 8), ("panel-15", 8, 8)]),
        row("Embedding and enrichment",
            [("panel-16", 8, 7), ("panel-17", 8, 7), ("panel-18", 8, 7)]),
        row("Triage and logs",
            [("panel-19", 24, 7), ("panel-20", 12, 10), ("panel-21", 12, 10),
             ("panel-22", 12, 8), ("panel-23", 12, 8)]),
    ]
    return dashboard(
        "Pigeon Engine",
        "The machinery: board-polling registry, run performance, the two latencies, embedding "
        "and the log panes. Open this when Overview says something is wrong.",
        ["pigeon", "engine"], collect(*P), rows,
        BASE_VARS + [
            query_var("kind", "Registry kind", "label_values(feed_registry_boards, kind)"),
            query_var("service", "Service", "label_values(service_name)", ds="loki",
                      all_value=".+"),
            query_var("event", "Event", "label_values(event)", ds="loki", all_value=".+"),
            text_var("run_id", "Run ID",
                     "Paste a run_id to isolate one run's logs in the Logs row.")],
        frm="now-6h")


if __name__ == "__main__":
    print("Building Pigeon dashboards:")
    write("pigeon-overview.json", build_overview())
    write("pigeon-supply.json", build_supply())
    write("pigeon-engine.json", build_engine())
