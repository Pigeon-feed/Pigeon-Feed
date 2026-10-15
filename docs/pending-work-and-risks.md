# Pending work and risks

One page for everything in the feed that is **not finished**: risks to production, work to do,
proposals that wait for a decision, and work that was deferred.

**How to use this page**

- Found something and did not fix it at once? Add it here.
- Finished an item? Delete it here and record the decision in [decisions-log](./decisions-log.md).
- Every item says when it was last checked. "Carried over" means it came from an older doc and
  was **not** checked again on 2026-10-09.
- The measured numbers behind the limits are in [infrastructure-limits](./infrastructure-limits.md).
- The bot has its own page:
  [pending-work-and-risks (bot)](https://github.com/Pigeon-feed/pigeon-bot-service/blob/main/docs/pending-work-and-risks.md).

**Contents**

1. [Risks](#part-1-risks): things that can break or slow production
2. [To do](#part-2-to-do): clear work that nobody decided against
3. [Proposed](#part-3-proposed-needs-measurement-and-a-founder-decision): needs measurement and a founder decision
4. [Deferred](#part-4-deferred-decided-not-now): decided, not now
5. [Stale lines in the docs](#part-5-stale-lines-in-the-docs)

---

## Part 1. Risks

Ordered by how soon they can hurt.

### 1. The maintenance lane can starve after a restart

**Status: fixed and merged to `main` by [PR #52](https://github.com/Pigeon-feed/Pigeon-Feed/pull/52)
(2026-10-10), not yet verified in production. Delete this item when the fix is deployed and
`max by (task) (feed_maintenance_overdue_age_seconds)` has stayed under 20 minutes for a day.**

Since the feed restart on 2026-10-08 18:08 UTC, the low-priority maintenance tasks almost
stopped. Measured 15 hours after the restart:

| Task | Should run | Ran in 15 hours | Late by |
|---|---|---|---|
| `registry_snapshot` | every 60 s | 889 times (57 per hour; 30 per hour before the restart) | on time |
| `archive_upload` | every 5 min | 2 times | 8.2 h |
| `occupation_card_sync` | every 5 min | 15 times | 2.7 h |
| `listing_memory_purge` | every hour | 0 times | 15 h |
| `listing_memory_backup` | every day | 0 times. Last backup: 2026-10-07 20:31 UTC. | 13 h |

**Why.** The lane runs one task per 30-second tick, picked by priority, and skips a tick while a
task runs (`main.py`, job `maintenance_lane`). `registry_snapshot` has priority 0, is due every
60 seconds, and takes 40 to 50 seconds on the production server. After it finishes, the next
free tick can find it due again, every time. Whether that happens depends only on the second at
which the process started.

Replayed with the real schedule code (`src/registry/maintenance.py`) and a fake clock: a start
5 seconds after the snapshot's boundary gives 1,440 snapshot runs per day and **0 runs of every
other task**. A start at 20 seconds is fine. With a 45-second snapshot, 30 of the 60 possible
start seconds starve the lane. So **every restart and every deploy has about an even chance of
causing this**. The restart of 2026-10-09 10:06 UTC (a docs-only deploy) did not cure it: in the
first 13 minutes the snapshot ran 10 times and all other tasks together 5 times, and the purge
and the backup still had not run.

**What is not lost.** No archive row: the files wait on the `/app/data` volume, and the local
limit is 2 GB. No job: readers already ignore expired listing-memory rows. What suffers: the
backup gets older, the listing memory is not purged, new occupation cards reach the feed about
once an hour instead of every 5 minutes, and the daily tasks (`job_janitor`, `capacity_check`,
`listing_seen_prune`) will be late too.

**Fix (PR #52).** A task that has been due for 10 minutes goes first, oldest first
(`_STARVED_AFTER_SECONDS` in `src/registry/maintenance.py`). In the same replay nothing starts
more than 16 minutes late. In a bad start phase the 5-minute tasks run every 15 minutes; that
remaining cost belongs to risk 2.

**How to see it.** `max by (task) (feed_maintenance_overdue_age_seconds)` in Grafana. There is
no alert on it yet (risk 9).

### 2. Unbounded dispatcher history made the registry snapshot use 40 to 50 of every 60 seconds

**Status: cleanup implemented and tested 2026-10-10; production drain and timing are not yet
verified. Keep this item until the old rows have drained and snapshot duration is measured.**

Before this change, `registry_snapshot` refreshed the registry gauges every 60 seconds and one
run took 40 to 50 seconds (`feed_registry_snapshot_duration_seconds`). The five work
tables created for the continuous dispatcher only grew: about 43,000 rows on 28 September became
about 429,000 on 8 October. Four tables are per-sweep history that is no longer needed after the
result is copied to its recurring search or board row. The fifth, `detail_work`, remains a small
deduplication ledger and is deliberately retained.

`registry_work_purge` now runs every six hours. It deletes in separately committed 500-row
batches, stopping at 20,000 rows or five seconds, only after two days and only when the parent
sweep is terminal. A disposable 400,000-row benchmark deleted 20,000 rows in 3.72 seconds.
Active-sweep rows are never touched; children go before parents. Terminal-age indexes keep both
draining and the steady-state no-op cheap. The exact snapshot now runs every five minutes and its
stale threshold is 12 minutes. It also classifies dead scan pages as terminal instead of
reporting them as waiting. Expected steady state is near the 28 September row count, when the
snapshot took 2.7 seconds; production must prove that estimate.

### 3. MongoDB is at 72% of its 512 MB

**Status: open (checked 2026-10-09: 368.8 MB).**

Atlas blocks every write at 512 MB. It did on 2026-09-29. More boards mean more stored jobs per
day. The daily `capacity_check` warns at a projected 75%, but it is a maintenance task (risk 1)
and its alert goes through the bot (risk 7). Numbers and options:
[infrastructure-limits](./infrastructure-limits.md#mongodb-atlas-shared-with-the-bot).

### 4. The server CPU is already throttled

**Status: open (checked 2026-10-09).**

The server is guaranteed one eighth of one OCPU. Over 7 days, 29.5% of the time was `steal`
(the host gave the core to somebody else) and 24.3% was waiting for the disk. Adding boards
adds work that mostly becomes longer queues. Read
[infrastructure-limits](./infrastructure-limits.md#cpu-what-steal-means-here) before adding a
platform. The free way out is [Proposed E](#e-move-the-feed-to-a-free-ampere-a1-instance).

### 5. The server disk is 84% full

**Status: open (checked 2026-10-09: 7.3 GiB free, 0.4 GiB less per week).**

What grows was not measured. When the disk is full, SQLite writes fail: the registry, the
listing memory and the archive files all live on it.

### 6. Backups in the bucket are never deleted

**Status: open (checked 2026-10-09).**

One listing-memory backup of about 51 MB is written every day and none is deleted. With the
archive that is about 110 MB per day into a 20 GB bucket. The bucket's real size was not
measured. A lifecycle rule for `backups/` is recommended in
[listing-memory-and-archive](./listing-memory-and-archive.md); whether it was created was not
checked.

### 7. When the bot is down, the feed cannot tell anyone

**Status: open. It happened from 2026-10-06 to 2026-10-08.**

The feed sends its admin alerts through the bot (`src/notifier/admin_alerts.py` posts to
`BOT_SERVICE_URL`). When the bot is down, no alert arrives, and the bot being down is the one
thing nobody is told about. In October the bot's Render workspace was suspended for two days
(5 GB outbound limit). The feed kept fetching, its pushes got `503`, and jobs passed their
`deliverable_until` time without being delivered. The bot's limits are in the
[bot repo](https://github.com/Pigeon-feed/pigeon-bot-service/blob/main/docs/infrastructure-limits.md).

### 8. A Vault change does nothing until the container restarts

**Status: known behaviour (found 2026-10-08).**

The feed reads the Vault bundle only at start. Re-running the deploy workflow on the same commit
does not restart it. See
[ci-cd-and-deploy](./ci-cd-and-deploy.md#operator-runbook). Also not checked: how many of the
40 allowed versions the Vault secret has used.

### 9. Nothing alerts on the limits

**Status: open (checked 2026-10-09).**

No alert exists for: a maintenance task that is overdue, a backup that is old, a full disk, the
bucket size. The four alert rules recommended in
[durable-maintenance-and-provider-observability](./durable-maintenance-and-provider-observability.md)
are not provisioned as far as the repo shows. Risk 1 ran for 15 hours and was found only because
the limits were re-measured by hand.

### 10. LinkedIn and Naukri did no work because all phone recovery probes were stuck

**Status: cause reproduced; retry, visibility and alert fixes implemented and tested 2026-10-10.
Not yet verified against the real phones in production.**

`JOBSPY_ENABLED` is on in production. In 7 days the dispatcher ran 5,837 work units for Indeed
and none for LinkedIn or Naukri (`feed_work_unit_duration_seconds_count` by `lane`). In 24 hours
6,269 jobs were stored from indeed.com and none from LinkedIn or Naukri.
`feed_phone_board_rate_per_hour` has no series. All three configured phones were benched between
28 and 29 September. After their cooldown, selection changed each durable circuit to
`half_open` while inspecting candidates, but used only one phone; the two-minute lease expiry was
ignored for a row already in `half_open`.
The state is in SQLite, so six process restarts did not clear it. The dispatcher then logged
`no_healthy_phone` for both boards without making another request.

Selection is now read-only until it chooses one phone, then atomically reserves only that request's
device and board-route probes. An abandoned probe can be reclaimed after its existing two-minute
lease. Every result closes or reopens every probe it owns. A transport failure rests the phone for
5, then 10, then at most 15 minutes; one success resets the streak. A board refusal proves the
device is reachable, closes its device probe, and rests only that phone/board route. A bounded
per-phone state metric is published, and the admin gets one alert after 30 minutes with no
confirmed phone plus one recovery alert. The phones themselves have not been tested by this code
yet; they may still fail when production retries them.

### 11. Phone-routed sources: known weak points

**Status: carried over from the old known-issues page.**

- **A rotated Naukri `nkparam` key would look like throttling.** `406` means both "this IP asked
  too much" and "the token is wrong". The client maps it to BLOCKED. A key rotation would show
  as a permanently blocked source, not as an alert. The sign of a rotation: it fails on every
  proxy at once and never recovers. Nothing watches for that.
- **Naukri's limit is cumulative per IP and recovery is slow.** Measured 2026-08-08: an IP that
  made about 1,200 requests in an hour was still unstable 3 hours later. A phone IP cannot be
  replaced on demand. `PROXY_SITE_HOURLY_CAP` (300 per hour) keeps a phone far below that.
- **LinkedIn's per-phone limit was never measured** ([Proposed B](#b-measure-linkedins-real-per-phone-limit)).
- **One phone is not enough for the freshness target.** The LinkedIn matrix needs two healthy
  phones. On one phone the worst posted-to-delivered time is about 3 hours.
- **Two refusal paths never fired against the live sites:** LinkedIn's `broken` verdict (markup
  changed) and Indeed's `blocked` path. Both are tested only with synthetic input.

### 12. Wellfound has no production transport soak

**Status: carried over** ([wellfound-and-zappyhire](./wellfound-and-zappyhire.md),
[continuous-source-dispatcher](./continuous-source-dispatcher.md)). The 30-second gap between
Wellfound starts is a cautious value. Shortening it "still needs production evidence".

### 13. One test depends on the order of the test files

**Status: open (found 2026-10-08).** `tests/unit/test_config_split.py` reloads `src.config`.
When it runs before `tests/unit/delivery/test_pusher.py`, 10 tests fail. CI runs them in the
other order, so CI is green. A new test file can change the order.

---

## Part 2. To do

Clear work. Nobody decided against it.

| # | Item | Detail | Last checked |
|---|---|---|---|
| 1 | Deploy and confirm the maintenance fixes | PR #52 is merged; the bounded registry-history purge is implemented with the phone fix. After deploy: overdue age stays under 20 minutes, a new listing-memory backup appears, the four history tables drain, and snapshot duration falls. Then delete risks 1 and 2. | 2026-10-10 |
| 2 | Create alert rules | At least: a maintenance task overdue by more than 30 minutes; the last backup older than 36 hours; disk free under 10%; MongoDB over 80%. | 2026-10-09 |
| 3 | Check the "not checked" list | Vault versions, GitHub minutes and storage, bucket size, what grows on the disk. See [infrastructure-limits](./infrastructure-limits.md#not-checked-yet). | 2026-10-09 |
| 4 | Lifecycle rule for `backups/` in the bucket | Delete backups older than N days. Never touch `archive/`. | 2026-10-09 |
| 5 | Confirm the old Atlas collections were dropped | Operator step 4 in [listing-memory-and-archive](./listing-memory-and-archive.md). Atlas fell from 524 MB to 369 MB, so it was probably done. Confirm in the Atlas console. | not checked |
| 6 | Deploy and verify phone recovery | Risk 10. Confirm each configured phone leaves the old stuck state, LinkedIn and Naukri make requests, retry rests grow 5/10/15 minutes only on failures, and the new metric/30-minute alert are visible. | 2026-10-10 |
| 7 | Fix the Grafana memory panel | It says "2 GB ARM box" and turns amber at 1.4 GB and red at 1.7 GB. The server has 0.93 GiB of RAM and is x86_64 (`grafana/build_dashboards.py`). | 2026-10-09 |
| 8 | Add the switch table to the Grafana overview | Described in [configuration](./configuration.md#checking-what-is-actually-on) ("Add this to `build_overview()`"). `feed_config_flag` is on no dashboard. | 2026-10-09 |
| 9 | Phone capacity check assumes two phones | `src/registry/catalogs.py` (`phone_cap = 2.0 * ...`). Make it count the configured phones. It is a start-up safety check, not a runtime limit. | 2026-10-09 |
| 10 | `tools/bigquery_import.py` seeds the wrong field | It writes `total: 0`; the catalog reads `total_count`. About 1,682 boards have the unused field. Low impact: polling overwrites the value. | 2026-10-09 |
| 11 | Remove the old `low_signal` clause | `src/delivery/worker.py`. The pipeline no longer produces `quality_tier=low_signal`. Harmless, only confusing. | 2026-10-09 |
| 12 | Put `ic`, `tk`, `hb` in the monthly board refresh | iCIMS, Trakstar Hire and HireBridge are not in the default sweep ([sources-and-adapters](./sources-and-adapters.md)). | carried over |
| 13 | `RSS_ENABLED` defaults to on in the code | `src/config.py`. Guardrail 1 in [AGENTS.md](../AGENTS.md) says every source defaults off. Production sets it off in Vault. Change the default or the guardrail text. | 2026-10-09 |
| 14 | Fix the test that depends on file order | Risk 13. | 2026-10-08 |
| 15 | Repair broken references | The anchor in [decisions-log](./decisions-log.md) to "retired discovery approaches"; [observability](./observability.md) cites an "observability query doc" that is not in the repo; 5 source comments cite files under `.plan/`, which is not tracked; [pipeline-and-filtering](./pipeline-and-filtering.md) links the removed `src/pipeline/embed.py`. | 2026-10-09 |
| 16 | Correct the stale lines in the docs | [Part 5](#part-5-stale-lines-in-the-docs). | 2026-10-09 |

---

## Part 3. Proposed: needs measurement and a founder decision

No code or constant changes before the decision.

### A. Spend the dispatcher headroom on productive sources

**Status:** proposed 2026-09-27, not implemented. **Read risks 2 and 4 first:** the CPU numbers
of 2026-10-09 may leave less headroom than this section assumes.

The 2026-09-27 dispatcher redesign (fetch-error backoff, idle-lane backoff, thread-clock writer,
multi-start, WFQ selector) raised how much work the feed can do **when sources compete**:

| Load-lab result (1 CPU / 1 GiB, real code) | Before | After |
|---|---|---|
| Full production mix, 30 ms Mongo | 10,490 units/h | 19,865 units/h |
| Full production mix, 80 ms Mongo (OCI to Atlas) | 6,742 units/h | 15,863 units/h |
| Normal steady load (2 h) | 3,310 units/h | 3,299 units/h |

At normal load nothing changed, and that is expected. In steady state a job's freshness is set
by **how often each source is checked**, not by dispatcher capacity. The redesign fixed the bad
moments (restart backlogs, bursts, starved lanes) and created about 2x spare capacity. A user
sees fresher jobs only if that capacity is spent on checking productive sources more often.

Planning ceiling after the redesign (load-lab numbers scaled x0.58 to the slower production
server, with a 25% safety margin): about **7,100 units/h at 30 ms** and **5,500 units/h at
80 ms** Mongo round trip. Steady demand was about 3,300 to 3,600 units/h. Usable headroom:
about 2,000 to 3,800 units/h, before cold-start catch-up is reserved.

Current cadences (`src/config.py`):

| Source kind | Tier | Interval |
|---|---|---|
| Listing roots (LinkedIn, Indeed, Naukri, niche, Wellfound) | hot / fast / medium / slow / floor | 1 h / 2 h / 4 h / 8 h / 24 h |
| ATS / Workday boards | fast / medium / slow / floor | 3 h / 6 h / 12 h / 24 h |
| ATS / Workday boards | new (probation) | 3 h, for 3 empty-India checks |
| ATS / Workday boards | dormant (no India job seen) | **20 h** (about 97% of ATS boards) |

A new India job on a dormant board can wait up to 20 hours before the feed sees it.

Candidate changes (to measure, not decided):

1. **Productive listing roots to a shorter tier** (for example fast 2 h to 1 h). Only for lanes
   that are not capped by a site envelope: Internshala, Unstop, Cutshort, Indeed, ATS, Workday.
   LinkedIn, Naukri and Wellfound are limited by their phone or route envelopes.
2. **Shorter dormant ATS cadence.** 20 h to 8-12 h costs about +1,000 to 1,500 visits/h at
   20,000 boards (capacity audit, 2026-09-26). The biggest single freshness gain for company
   career boards.
3. **Promote a board on its first India hit.** Check that the HPS scoring already does this fast
   enough.

How to decide and verify:

- Set a freshness target first: **p95 time from source posting to delivery**, per source.
- Re-run the load lab (`tests/load/`) with the proposed cadences at 30 and 80 ms, including a
  cold start. Require: zero route-envelope violations, no lane picked mostly by its service-gap
  floor (`feed_dispatch_picks_total{reason="floor"}`), writer duty sleep and handoff wait near
  zero, and cold-start catch-up inside the agreed window.
- Measure the production Mongo round trip and CPU steal (`feed_host_cpu_ratio{mode="steal"}`)
  before choosing between the 30 ms and 80 ms numbers.
- Change one cadence family at a time. Watch per-source freshness and the capacity metrics
  ([observability](./observability.md), "Dispatcher capacity metrics") for a full day before the
  next change.

### B. Measure LinkedIn's real per-phone limit

**Status:** proposed 2026-09-28, not started. Blocked by risk 10 while LinkedIn does no work.

Each (phone, board) has its own hourly budget (`PHONE_BOARD_HOURLY_BUDGET`, see
[continuous-source-dispatcher](./continuous-source-dispatcher.md#per-board-phone-budgets-2026-09-28)):

| Board | Budget per phone per hour | Evidence |
|---|---|---|
| Naukri | 71 | Measured: production needs about 41; trouble started above about 1,200/h on one IP. Hard cap 300. |
| Wellfound | 120 | The server IP's pace (one start per 30 s). |
| LinkedIn | 404 | **None.** Inherited from the old shared rule (475 minus Naukri's 15%). |

LinkedIn refuses bursts, and the 1.6 s start gap (`JOBSPY_PROXY_PACE_SECONDS`) controls bursts.
The gap alone would allow about 2,250 starts per phone per hour. So 404 may be far below what a
phone can safely do, and LinkedIn detail pages may wait longer than they need to.

The adaptive rate makes this safe to try: a LinkedIn block halves LinkedIn's rate on that phone
only, and it grows back slowly (10% of the budget per 10 quiet minutes).

1. Watch a normal week at 404: `feed_phone_board_rate_per_hour{board="linkedin"}`, LinkedIn
   blocks per phone, and the detail backlog
   (`feed_queue_oldest_due_age_seconds{lane="detail",provider="linkedin"}`).
2. If the rate stays at the budget and the backlog grows, raise the budget in steps (for example
   404, 600, 800), one step per few days, through a reviewed code change.
3. At each step record: blocks per phone per day, the lowest adaptive rate, detail backlog age,
   LinkedIn jobs delivered per day.
4. Stop at the first step where blocks rise clearly or the adaptive rate keeps falling. Set the
   budget to the last clean step minus a margin.

Naukri's budget is not part of this. Its limit is cumulative volume per IP and is measured.

### C. Make the registry snapshot cheaper or less frequent

**Status:** decided and implemented 2026-10-10. Production verification remains in risk 2.

The cause was not the intended live registry size but unbounded terminal history in four sweep
tables. Keep the one-minute snapshot and retain finished sweep rows for two days, then delete them
in bounded batches as described in risk 2. Do not purge `detail_work`: its terminal rows prevent a
job detail from being fetched again.

### D. Lower the dispatcher pace to reduce CPU steal?

**Status:** open question from [decisions-log](./decisions-log.md) ("Not decided here: whether to
lower the dispatcher's pace to reduce total CPU (and so steal)"). Related: the cause of the rise
in disk reads and CPU after the archive release is "not yet identified"
([listing-memory-and-archive](./listing-memory-and-archive.md)). Measure option C first: the
snapshot may explain part of both.

### E. Move the feed to a free Ampere A1 instance

**Status:** idea, 2026-10-08. Oracle's Always Free allowance for Ampere A1 is 2 OCPUs and 12 GB
running all month. That would remove risks 4 and 5 without cost. What it needs is listed in
[infrastructure-limits](./infrastructure-limits.md#ways-out-when-a-limit-is-near).

### F. Smaller open questions

| Question | Where it is described | Last checked |
|---|---|---|
| Workday tenants with more than 1,000 India results are cut off at the pagination rail (`workday_pagination_rail` makes it visible) | [archive/known-issues](./archive/known-issues.md) | carried over |
| Workday description enrichment is serial per host; one large tenant can hold a batch for many minutes | [archive/known-issues](./archive/known-issues.md) | carried over |
| Taleo: the full index has not been walked | [sources-and-adapters](./sources-and-adapters.md#oracle-taleo-enterprise-tl) | carried over |
| HireBridge: 12 of 188 boards exceed the 4 MiB work unit | [sources-and-adapters](./sources-and-adapters.md#hirebridge-hb) | carried over |
| Oracle Recruiting Cloud: experience is missing on many rows | [sources-and-adapters](./sources-and-adapters.md#oracle-recruiting-cloud-oc) | carried over |
| `DISPATCH_URGENT_EXPIRY_S` is off and was never exercised in the load lab | [configuration](./configuration.md) | carried over |
| A listing with an unknown location that later becomes eligible: "a separate decision" | [listing-memory-and-archive](./listing-memory-and-archive.md) | carried over |
| Board discovery finds about 63% of live Greenhouse boards | [board-discovery](./board-discovery.md) | carried over |

---

## Part 4. Deferred (decided: not now)

| Item | Decision | Where |
|---|---|---|
| SAP SuccessFactors | Measured, not built. Deferred 2026-10-03. Open: how to read very large boards. | [platform-candidates](./platform-candidates.md) |
| Platforms without an adapter | Darwinbox, PeopleStrong, Skillate, Recruitee, Personio, Teamtailor, BambooHR; not investigated: Freshteam, HROne, Jobvite, Cornerstone, Avature, Phenom, Eightfold, JazzHR. | [board-discovery](./board-discovery.md) |
| More discovery inputs | Full Tranco 1M, full Wikidata, Common Crawl web-graph ranks. | [board-discovery](./board-discovery.md) |
| A second server for browser sources | Planned in September. The reason is gone: Wellfound no longer needs a browser. | [archive/source-pacing-and-server-split](./archive/source-pacing-and-server-split.md) |
| Automatic rotation of phone IPs | Not built. A phone IP changes only with airplane mode on the phone. | [archive/jobspy-adapter-design](./archive/jobspy-adapter-design.md) |
| Changing a switch without a restart | Deliberately not built. | [configuration](./configuration.md) |
| A capacity check per lane | Considered and not built. | [continuous-source-dispatcher](./continuous-source-dispatcher.md) |
| Workday catalog expansion | Deferred by the founder (item A05 of the September audit). | bot repo, `docs/archive/pipeline-audit-implementation-progress-2026-09-20.md` |

---

## Part 5. Stale lines in the docs

Found by a review of every doc on 2026-10-09. The server facts, the deploy doc and the map in
`AGENTS.md` were corrected the same day. The lines below were **not** corrected. Check each one
against the code before changing it.

| Doc | What is stale |
|---|---|
| [AGENTS.md](../AGENTS.md) | The manual one-shot test "embeds" and avoids a "30-min scheduler wait" (embeddings and the 30-minute tick are gone). Dev freshness "720h" (the dev runbook says 6h). "Two offline tools" (board-discovery lists nine). |
| [README.md](../README.md) | "Finds tech jobs" (multi-domain since 2026-09-04). `docker compose up --build` fails until the external volume exists. |
| [architecture](./architecture.md) | "Coverage backbones are implemented but not deployed." |
| [bounded-discovery-and-details](./bounded-discovery-and-details.md) | The novelty check is described as a Mongo `source_listings` read; it is SQLite since 2026-09-30. |
| [board-discovery](./board-discovery.md) | "10 or 11 supported platforms"; the code has 15 fetcher codes. |
| [configuration](./configuration.md) | `ARCHIVE_ENABLED` default `0` (it is `1`). "The only names read from the environment" misses `DELIVERY_POST_BATCH_SIZE`, `OCCUPATION_CARD_LIBRARY_*`, `PROXY_URL_1..8`. "7-day job retention" (it is 2 days). `*_DEV` variants that do not exist. |
| [continuous-source-dispatcher](./continuous-source-dispatcher.md) | "Not deployed" at the top. Three paged platforms (there are six). Four table rows left under the wrong heading. |
| [decisions-log](./decisions-log.md) | Old entries still marked Active: local embedding, the `seen_jobs` ledger with a 21-day gap, the classifier veto, the 20-minute delivery hold. Many "not deployed" notes; `production` equals `main`. "No board in the catalog yet" for the five platforms seeded on 2026-10-03. |
| [delivery](./delivery.md) | The banner says "not implemented". "Ten-day job row" (2 days). Per-job posts (posting is batched). |
| [dev-runbook](./dev-runbook.md) | 2-minute and 10-minute ticks, embedding, `feed/.venv`. |
| [job-centric-matcher-feed-contract-2026-09-09](./job-centric-matcher-feed-contract-2026-09-09.md) | "Deployment remains a separate founder decision" (it is deployed). "Up to 5,000 jobs per request" (the batch size is 100). |
| [job-truth-contracts](./job-truth-contracts.md) | Observations "kept in `source_listings`" (now SQLite). |
| [listing-memory-and-archive](./listing-memory-and-archive.md) | "Archive v2 is not deployed yet." |
| [niche-adapter](./niche-adapter.md) | A section about the deleted classifier, with no marker. A `niche:<platform>` label that no longer exists. "Three workers and an embed sweep." |
| [observability](./observability.md) | `naukri` listed as a source label. The embedding backlog gauge. Tick-era JobSpy fields. |
| [pipeline-and-filtering](./pipeline-and-filtering.md) | `expireAt` "now + 10 days" (2 days). The `seen_jobs` ledger. "`RSS_ENABLED=0` today." |
| [registry-and-scheduler](./registry-and-scheduler.md) | Wellfound weighted 5:1 (it is 5:5). |
| [source-hardening-checklist](./source-hardening-checklist.md) | Section 7 is about the deleted classifier; section 8 uses tick-budget terms. |
| [sources-and-adapters](./sources-and-adapters.md) | The banner "accepted, not implemented". 32 ATS workers (8) and 24 Workday workers (4). "Indeed uses the library." Wellfound "direct-or-disabled" (a phone route exists). |
| [wellfound-and-zappyhire](./wellfound-and-zappyhire.md) | Role lane weight 1 (it is 5:5). `WELLFOUND_ROUTE=phone` is not mentioned. |
| Workflow comments | `.github/workflows/ci.yml` and `deploy.yml` still say "ARM image" and "ARM emulation" in comments. The build itself is `linux/amd64`. |
