# JobSpy adapter — design

> **Archived on 2026-10-09. History only.** This page does not describe the feed as it runs today. Current behaviour: [sources-and-adapters](../sources-and-adapters.md), [continuous-source-dispatcher](../continuous-source-dispatcher.md) and [coverage-backbones](../coverage-backbones.md). Unfinished work is tracked in [pending-work-and-risks](../pending-work-and-risks.md).

> **Runtime update (2026-09-20):** the historical tick budgets, private executor, adaptive
> throttle, and inline failover described later in this document are retired in production.
> Indeed, LinkedIn, Naukri, and mandatory LinkedIn details now use the durable
> [continuous source dispatcher](../continuous-source-dispatcher.md). This file remains useful for
> source measurements and parser rationale; the linked dispatcher document is authoritative for
> scheduling and capacity.

> **Coverage update (2026-09-20):** the old shared query-matrix discussion is superseded for
> membership. Indeed now has a blank-query India backbone, LinkedIn has blank-keyword state/UT
> shards, and Naukri traverses all native department roots. Narrow technology queries remain
> delivery-disabled residual controls. See [coverage backbones](../coverage-backbones.md).

> **Discovery update (2026-09-05, implemented locally; not promoted):** warm reconciliation and
> source-specific probes now exist, along with a delivery-disabled broad-vs-residual comparator.
> Broad targets remain outside production seeding. Established technology queries are the first
> residual set; non-tech residuals must earn their cost from measured broad misses. Do not add one
> shared all-role × all-city matrix. Full contract and rollout gates:
> [multi-domain-source-expansion-plan](multi-domain-source-expansion-plan.md).

**Status: built 2026-08-04, not yet enabled in production** (`JOBSPY_ENABLED=0`). This is the
design and every measurement it rests on. Read it before touching `src/adapters/jobspy.py` —
most of the non-obvious decisions came from probing the live boards, and re-deriving them costs
an afternoon.

> **Update 2026-08-06 — LinkedIn no longer uses python-jobspy.** The seam §5 anticipated was
> taken: `sources/jobspy.py::native_fetcher_for` now dispatches LinkedIn to our own guest-API
> client. The reason was measured, not stylistic — jobspy loses the posting date on ~98% of
> fresh LinkedIn jobs, skips whole ranges of results while paging, and costs 10× per row. See
> **[linkedin-adapter](./linkedin-adapter.md)**. Everything in *this* document about the queue,
> the proxy pool, the throttle, the verdicts, the budgets and the alerting is unchanged and
> still applies to all three sites. **Indeed now also owns its GraphQL fetch path** so discovery
> can use DATE rather than the library's hardcoded RELEVANCE ordering -- LinkedIn took
> the seam 2026-08-06 and Naukri 2026-08-08.

Where the pieces live:

| Piece | File |
|---|---|
| Proxy priority + health | `src/sources/proxy_pool.py` |
| Per-site fetch, verdicts, block detector | `src/sources/jobspy.py` |
| Queue draining, budgets, degradation | `src/adapters/jobspy.py` |
| Alerts | `src/notifier/admin_alerts.py` |

**Still to do before enabling:** confirm `PROXY_URL_1/2` reach the boards from the OCI box (they
were only tested from the dev laptop), then run with `JOBSPY_DELIVER=0` for a few days and read
the numbers in §6.7 before flipping delivery on.

---

## 1. Why this tier matters most

LinkedIn and Naukri are the **#1 job platforms in India**. Roughly 70–80% of companies post
there. Only older, larger companies run their own ATS board, and even those cross-post to
LinkedIn and Naukri for visibility and resume collection.

So this tier is not "more volume on top of ATS". It is where most of the market actually is.
The product's moat is being first: a job posted on LinkedIn collects tens of applications within
the hour, so **detection has to happen within 1–3 hours, and faster is better.**

That has a direct design consequence, and it reverses the obvious cost-based instinct: do **not**
economise on LinkedIn and Naukri because they are expensive to reach. Economise elsewhere. The
proxy constraint is a problem to solve, not a reason to shrink the target.

---

## 2. What was wrong before this was built

Kept as the record of why each piece exists. At the time, `src/adapters/jobspy.py` was 63 lines
and **had never run in production** — `source_health` had no `jobspy` record and the `jobs`
collection held zero documents from `indeed.com`, `linkedin.com`, `naukri.com` or
`glassdoor.com`. All of the following are now fixed.

| Problem | Detail |
|---|---|
| **No tests** | `find tests -name "*jobspy*"` returns nothing. Every other adapter has them. |
| **Naukri can never run** | The default site list was `["indeed"] + (["linkedin"] if proxies else [])`. Naukri was in `SITE_SOURCE` and in the module docstring, but never in the list — even with proxies configured. *Fixed; and since 2026-08-08 it runs on its own client with 147 targets.* |
| **`source_scoped = True`** | Tells the classifier "keep anything you cannot place". This is the same blanket-trust flag that was measured wrong for the niche tier (30% of Unstop intake was telecalling and telesales). Unverified here. |
| **No India filter** | ATS and Workday both call `is_india()` per row. JobSpy relies only on `country_indeed="india"` and the location term. |
| **No health verdict** | A failed query just `continue`s. If every query failed the run still records `ok=True`, the breaker never counts it, and the only signal is the much later zero-fetch alert. |
| **Whole JD in `extra`** | Un-truncated descriptions go through `classify_category` and `hard_reject` regexes for every row. |
| **Not queue-backed** | 64 queries in one run on a 60-minute tick, `batch=None`. |

---

## 3. Measurements (2026-08-04, `python-jobspy==1.1.82`)

Everything below was run against the live boards. Do not assume these still hold in six months —
re-run them.

### 3.1 What each board does

| Board | Result | Notes |
|---|---|---|
| **Indeed** | works, no proxy | ~0.8–1.1 s per query, **100% of rows dated** |
| **LinkedIn** | works, **no proxy**, at `results_wanted=10` | The known rate-limit is about paging *deep*, not about querying at all |
| **Naukri** | ~~`406 recaptcha required` without a proxy~~ **Superseded 2026-08-08:** the 406 is one stale header in jobspy, not a proxy problem. See sources-and-adapters.md. | Own client |

### 3.2 The failure surface — this is the important table

| Failure | What jobspy does |
|---|---|
| Dead proxy | **raises `ProxyError`** |
| **Naukri blocked (406)** | **returns 0 rows and raises nothing** |
| Bad site name | raises `KeyError` |
| Gibberish search term | returns 0 rows, raises nothing |

**The second row is the biggest risk in this whole design.** When Naukri blocks us, the caller
cannot tell it apart from "no new jobs today". This is the same silent-failure class that was
fixed in the niche tier ("empty is not unreachable"), except here the library hides it.

### 3.3 The mechanism that fixes it

jobspy logs the real reason to a **per-site logger** named `JobSpy:<Site>`, created in
`jobspy/util.py:create_logger` with **`propagate = False`** — which is why a handler on the root
logger or on `JobSpy` sees nothing (`JobSpy:Naukri` is a top-level name; Python's hierarchy uses
dots, not colons).

Attaching a handler to the exact per-site names **works**, verified:

```
naukri   rows=0  captured=1
    JobSpy:Naukri [ERROR] Naukri API response status code 406 - recaptcha required
indeed   rows=10 captured=0
```

So we can turn a silent empty into a real, reportable verdict.

### 3.4 jobspy round-robins proxies

`RotatingProxySession` builds `cycle([...])` over the proxy list, so passing `[p1, p2]`
**alternates them on every request**. That directly contradicts the "proxy 1 first" requirement —
the friend's phone would carry half the traffic. **We must pass a single proxy per call and choose
it ourselves.**

`RequestsRotating` also has an optional `Retry` with `status_forcelist=[500, 502, 503, 504, 429]`
and a backoff factor, so jobspy may retry a 429 internally before we ever see it.

### 3.5 Coverage — the matrix is nowhere near saturated

Measured on Indeed, `results_wanted=30`, `hours_old=24`:

```
software engineer @ India          30 urls  (baseline)
  + Bengaluru, India   30 urls, 24 NOT in the India query   (80% marginal)
  + Hyderabad, India   30 urls, 28 new                      (93% marginal)
  + Pune, India        30 urls, 27 new                      (90% marginal)
  + Mumbai, India      30 urls, 24 new                      (80% marginal)

  "backend developer"     17/30 new
  "full stack developer"  24/30 new
  "devops engineer"       27/30 new
  "data scientist"        29/30 new
  "qa engineer"           21/30 new
  "ui ux designer"        26/30 new
  "it support"            30/30 new
  union of 8 terms @ India = 204 unique of 240 fetched
```

**This is the opposite of the niche result.** There, slug lists overlapped so heavily that 13
slugs produced zero new listings and coverage was saturated. Here almost nothing overlaps: every
city and every term returns mostly-different jobs. The current 8 × 8 matrix is sampling a small
corner, and widening it should keep paying.

Re-measured 2026-08-05 at 50 rows, deliberately picking the pairs most likely to be redundant:

| pair (@ India) | indeed marginal | linkedin marginal |
|---|---|---|
| `software engineer` → `backend developer` | 58% new | 88% new |
| `frontend developer` → `react developer` | 68% new | 80% new |
| `software engineer` → `security engineer` | 84% new | **98% new** |
| `India` → `Bengaluru, India` | 74% new | 94% new |
| `India` → `Hyderabad, India` | 86% new | 90% new |

Two things follow. First, **there is no redundancy to trim** — even deliberate near-synonyms
return mostly-different jobs, so no term in the list is wasted. Second, **LinkedIn overlaps far
less than Indeed**, because its search is more literal: `security engineer` and `software
engineer` share one job in fifty. That makes breadth worth more on LinkedIn than on Indeed, which
is the opposite of what the per-request cost would suggest, and it is why LinkedIn spends its
fixed ~0.55s/row budget on more queries rather than deeper ones.

This creates the one real tension in the design: **coverage wants a wider matrix; the proxy wants
fewer requests.**

### 3.5a Pagination depth costs nothing on Indeed and a lot on LinkedIn

Measured 2026-08-05 from a Jio mobile IP, `"software engineer" @ India`, `hours_old=72`:

| site | 20 rows | 50 rows | 100 rows | shape |
|---|---|---|---|---|
| indeed | 1.5s | 1.4s | 1.6s | **flat** |
| linkedin | 6.5s | 28.0s | 55.5s | **linear, ~0.55s/row** |
| naukri | 0 rows, 0.4s | 0 rows, 0.4s | 0 rows, 0.4s | refused |

Indeed's scraper reads a GraphQL endpoint that returns a whole page at once, so the row count is
free. LinkedIn pages 10 at a time over separate requests, so each extra row is another slice of
wall-clock and another chance to be flagged.

`JOBSPY_RESULTS_PER_QUERY = 20` was therefore wrong in both directions at once. On Indeed it threw
away 80% of the available answer and saved nothing. On LinkedIn the same number, raised, would
overrun the whole tick. Depth is now per site (`js.RESULTS_PER_QUERY`): Indeed 100, LinkedIn 25,
Naukri 50 (a placeholder — see below).

**Indeed never saturated.** It returned the full 100 at `hours_old=3` as easily as at 72, so the
true depth of one query is somewhere past 100 and this measurement did not find the ceiling.

**How much is actually there.** LinkedIn is the only board that gave an honest depth reading,
because it stopped before the ceiling:

```
linkedin "software engineer" @ India:  3h -> 66 rows   6h -> 96   24h -> 96   72h -> 100
```

So one LinkedIn query has roughly 66 fresh jobs in 3 hours. At a 2h pace tier the 6h recency
window (`JOBSPY_HOURS_OLD`) is a 3x safety factor, which is right — a missed tick still catches up.

**Naukri answers nothing, from any IP.** Zero rows in 0.4s, every window, every depth. *(Corrected 2026-08-08: this is true of JOBSPY, not of Naukri. The library sends an `Nkparam` captured in 2024; minting it makes the same endpoint return 100 rows per request. The conclusion below about waiting upstream was drawn from a library bug.)* Running it
through the production path confirms the hardening works on a live board:

```
naukri   verdict=blocked  rows_seen=0  reason: Naukri API response status code 406 -
                                              {"message":"recaptcha required",...}
indeed   verdict=ok       rows_seen=100
```

This is exactly the silent failure the module was built for. Before the verdict logic, that 0.4s
zero was indistinguishable from "no new jobs" and Naukri would have sat in the queue looking
healthy forever. Its 50-row setting is untested and stays a placeholder until a request succeeds.

---

## 4. The proxy setup

Two Proxidize mobile proxies, in `.env`:

| Var | Device | Use |
|---|---|---|
| `PROXY_URL_1` | the founder's own phone | **primary — use this by default** |
| `PROXY_URL_2` | a friend's phone | **fallback only** — when 1 is absent, unhealthy, or blocked |

Both are `http://user:pass@host:port`. Both are 5G with generous data plans.

Constraints that follow from this being a *phone*:

- **Data is not the scarce resource. Stability and latency are.** These links are less reliable
  than a datacenter route, so the client must use long timeouts, low concurrency and retries.
- **A mobile proxy is a single IP.** Firing parallel requests through it looks like a burst from
  one phone and invites exactly the blocks we want to avoid. Requests through a proxy should be
  **serial**.
- **The phone must be awake and in signal.** If it is off, travelling, or out of coverage, the
  proxied boards stop. So LinkedIn and Naukri can never be something the product *depends* on in
  the way Indeed can.
- **IP rotation is manual.** Proxidize's rotation API is behind a paywall. Today the only way is
  toggling airplane mode by hand.
- **Rotation is disruptive.** The founder's laptop uses the phone's hotspot, so a rotation during
  a call or a meeting drops his connection. **Rotation is acceptable at night (roughly 02:00–04:00
  IST) and awkward during the day.**

### Decision on rotation (revisit with data)

Do **not** build auto-rotation yet. Design to stay under the block threshold, keep the manual
toggle as a rare fallback, and **measure the real block rate for a week**.

This decision is explicitly conditional. It holds if pacing keeps blocks rare. If measurement
shows we are block-limited on LinkedIn or Naukri — the two boards that matter most — then two
phones become the ceiling and rotation stops being optional. The levers at that point are: more
devices, the paid Proxidize rotation API, or the headed-browser path for Naukri. **The first
version must record the numbers needed to make that call.**

---

## 5. Approach: C — jobspy now, behind a seam

Three options were considered.

**A — jobspy everywhere.** Fastest to running, one fetch path, community maintains the scrapers.
But we inherit jobspy's ceiling: its pagination, headers and silent empties. If LinkedIn or
Naukri needs something jobspy will not do, we wait upstream.

**B — our own clients for LinkedIn and Naukri, jobspy only for Indeed.** jobspy already calls
Naukri's `jobapi/v3/search` and LinkedIn's guest endpoint, so this is feasible. Full control of
headers, pagination depth, rhythm and errors; no silent empties by construction. But we own the
breakage on the two most defended sites, forever.

**C (chosen) — A now, behind a seam that allows B later.** Per-site fetching sits behind a small
interface:

```python
fetch(term, location, since, proxy) -> (rows, verdict)
```

jobspy implements it for all three today. If measurement shows jobspy is the limit on Naukri or
LinkedIn, we write a direct client for **just that site** and drop it in. The queue, proxy pool,
health model and alerting do not change.

**Why C:** it gets jobs flowing quickly, matches "build, measure, tweak", and means "jobspy is not
good enough for Naukri" becomes a contained swap rather than a redesign. Given that LinkedIn and
Naukri are both the moat *and* the two most likely to fight us, the architecture should not bet on
a third-party scraper being sufficient forever.

**The seam was used on 2026-08-06, and it worked as designed.** LinkedIn moved to its own client
in one module plus a three-line dispatch. The queue, the proxy pool, the throttle, the health
model, the tiering, the metrics and the alerting were not touched. The bet in this section paid
off — and it paid off on the board the section guessed would need it *second*, not first.

---

## 6. Design

### 6.1 The queue target

Reuse `listing_targets` and `seen_listings` from `src/registry/listings.py` — they were built
source-agnostic for exactly this. A JobSpy target is **one (term × location × site)**:

```
source = "jobspy"
kind   = "indeed" | "linkedin" | "naukri"     -- the site
slug   = "<term>|<location>"
page   = 1                                     -- jobspy handles its own paging
```

**Per-site targets, not per-query.** One `scrape_jobs` call can take a site list, but splitting
per site is what allows per-site pacing, per-site health and per-site backoff. A blocked LinkedIn
must not slow Indeed down.

### 6.1a Coverage is fixed; the RATE adapts

An earlier version of this design gave the proxied boards a shorter location list, sized to a
guess about what one phone could take. That was wrong twice over. LinkedIn and Naukri are where
70-80% of Indian companies post, so they are the last place to cut coverage — and pre-shrinking
the matrix guarantees the real capacity can never be learned, because the system never tries.

So the full matrix runs on every site: **29 terms x 12 locations x 3 sites = 1,044 targets**
(348 Indeed, 696 proxied), all on a 2h floor. What adapts is the per-tick proxied budget, via
the throttle in `proxy_pool.py`. Measured call latency: Indeed ~1.6 s at any depth, LinkedIn
~0.55 s per row and slower through a phone — which is why a tick also carries a wall-clock guard
and stops claiming work at 75% of the interval.

Sweep time for the 696 proxied targets as the throttle ramps, at a 2-minute tick:

| Throttle | Calls/tick | Rate | Full sweep | Phone duty @8s/call |
|---|---|---|---|---|
| 0.15 (floor) | 1 | 0.5/min | 23.2 h | 7% |
| 0.50 (start) | 4 | 2.0/min | 5.8 h | 27% |
| 0.75 | 6 | 3.0/min | 3.9 h | 40% |
| 1.00 (ceiling) | 8 | 4.0/min | 2.9 h | 53% |

**Be honest about the gap: 2.9 h at full throttle does not meet the 2 h floor.** The proxied half
of the queue is about 45% oversubscribed, so `proxied_deferred` will be non-zero even when
nothing is blocked. That is a deliberate choice, not an oversight — the alternative was cutting
terms out of the two boards where 70-80% of Indian companies post, and the measurements above say
every term is pulling its weight. The queue simply serves the oldest targets first and the tail
runs slightly late. If the phones prove they tolerate the full rate, raising
`JOBSPY_PROXIED_PER_TICK` to 12 brings the sweep to 1.9 h and closes it.

Indeed has no such problem: 348 targets at 8 calls/tick sweeps in **1.5 h**, comfortably inside
the floor, because depth there is free.

It starts at 0.5 and climbs while nothing blocks. Starting low is deliberate: overshooting
flags a personal phone's IP for an hour, undershooting only means a slower sweep. **Where it
settles is the answer to "how much can the phones take?"** — read `proxy_throttle_up` /
`proxy_throttle_down` and `best_seen` in the logs. If it sits at 1.0 with `proxied_deferred`
still high, the ceiling itself is the limit and `JOBSPY_PROXIED_PER_TICK` should be raised.

Seeding is `terms × locations × sites`. Depth discovery does not apply: `results_wanted` controls
depth inside one call, so a target is a single unit of work.

### 6.1b Which terms — and how to measure coverage with no ground truth

**The goal is every job on these boards, as fast as possible, with every category reachable.**

Two things this goal explicitly is *not*:

- **Not shaped by subscriber demand.** An earlier version of this section weighted terms by what
  the current subscribers asked for. That was wrong: with a small user base it freezes the feed
  around the people already here and stops it growing past them. The boards' supply is the target,
  not today's audience.
- **Not equal counts per category.** There genuinely are more software engineering jobs than
  product management jobs. Forcing an even split would invent a target that does not exist in the
  market and would mean throttling the biggest category to flatter a chart. What each category
  needs is enough *query surface* that we are never the reason its jobs are missing — at least one
  term per distinct role vocabulary a board indexes separately.

**So how do you measure coverage when LinkedIn never tells you the true total?** You do not need
the total. Use **saturation**: add a query, then count how many of its results were never seen
from any other query. That marginal-new rate is measurable without ground truth, and it answers
the only question that matters — *is there more still to find?*

- marginal rate high → the matrix is still missing jobs, keep widening
- marginal rate collapsing toward zero → the board is covered, widening is now wasted requests

This is the same method that told us the **niche** tier was saturated (13 slugs produced zero new
listings) and that this tier is not. Current marginals are **58–98%** (§3.5), so JobSpy is nowhere
near saturation and every term added so far is still paying for itself. When a newly added term
starts returning mostly-seen URLs, that is the signal to stop — and `listing_targets.total_new`
per target is exactly the counter that shows it, per query, in production.

Seven terms were added on that basis, one per role vocabulary that had no query of its own:
`security analyst`, `soc analyst`, `penetration tester`, `technical support engineer`,
`system administrator`, `network engineer`, `product designer`. Nothing was removed, because §3.5
shows nothing is redundant.

A search term is only a query seed: every result is re-classified from its real title, so a term
never decides the bucket its jobs land in.

### 6.2 Pace tiers, learned not guessed

Reuse `listing_tiers.py`. A target that produces new rows is promoted; a quiet one is demoted;
each carries a floor. On top of that, **a block demotes the whole site**, not just the target.

The rate is not a constant we pick. Clean runs promote, blocks demote, so the system converges on
the real threshold instead of us guessing it. That is the point: **make the block threshold
discoverable.**

Per-site floors differ because the boards differ:

- **Indeed** — no proxy, ~1 s per query. Cheap and fast; give it a fast floor and a wide matrix.
- **LinkedIn / Naukri** — proxy-bound. Wide matrix too (this is where the jobs are), but the tier
  policy concentrates the limited proxy capacity on the queries that actually produce, rather than
  sweeping every target uniformly.

`hours_old` should be sized to the tier interval with a safety factor (e.g. a 2 h tier asks for
`hours_old=4`). Small windows return few rows, which means fewer pages, which is both faster to
detect **and** less likely to trip a block.

### 6.3 The proxy pool

A small module owning proxy selection and health. Not jobspy's `cycle()`.

```
choose() -> the healthiest proxy in PRIORITY order (1 before 2), or None
report(proxy, outcome)  -> ok | blocked | transport_error
```

Rules:

- **Priority, never round-robin.** Proxy 1 unless it is unhealthy. The friend's phone is a
  fallback, not a co-worker.
- **Health = consecutive failures + a cooldown**, the same shape as the source circuit breaker.
- **Serial through a proxy.** One in-flight request per proxy.
- **Generous timeouts.** Mobile links are slow; a short timeout manufactures failures.
- **Indeed never takes a proxy.** It does not need one, and spending phone capacity on it starves
  the boards that do.

### 6.4 Verdicts — the core of the hardening

Every fetch returns rows **and** a verdict, so an empty result is never ambiguous:

| Verdict | Trigger | Response |
|---|---|---|
| `ok` | rows returned | promote target |
| `empty` | 0 rows, no error captured | demote target; normal |
| `blocked` | per-site logger captured a 4xx/recaptcha, **or** an HTTP 429 | demote **site**, mark proxy blocked, retry once on the other proxy |
| `proxy_error` | `ProxyError` | mark proxy unhealthy, retry on the other proxy |
| `broken` | `KeyError` / schema error, or a site at 0 while others produce | alert; this is a library or site-shape problem |

Implementation of `blocked` detection: attach a `logging.Handler` to `JobSpy:<Site>` for the
duration of the call (see §3.3), collect any WARNING/ERROR records, and read the status out of
them. Restore the handler afterwards.

### 6.5 Retries and what happens to a failed query

**A query is never skipped.** It is a queue target, so failure just moves `next_poll_at`.

1. Fail on proxy 1 → **immediate single retry on proxy 2**.
2. Both fail → the target backs off (exponential) and **stays queued**; the site is demoted.
3. `attempts` is counted per target, exactly like the Cutshort dead-row fix, so a permanently
   failing query can never sit at the head of the queue consuming the budget.

**Both proxies failing the same query means it is not an IP problem.** Switching IPs will not
help, so we back off the site rather than burning both phones.

### 6.6 Health and alerting

Blocks are a **normal operating condition**, not an exception — LinkedIn and Naukri fingerprint
TLS, headers and rhythm, not only IP. So a block must never fail the run or stop the other sites.

Three distinct admin alerts, each with a cooldown so they cannot spam:

- **Proxy dead** — which proxy, the error, how long, what we fell back to.
- **Site blocked** — the site, the real status and message (`406 recaptcha required`), consecutive
  runs, which proxies were tried. **This is the one that asks for a manual airplane-mode toggle.**
- **Library broken** — a site returning zero while the others produce, or a schema error.

Degradation order, so a bad day never means silence: proxy 1 → proxy 2 → **Indeed-only**. Indeed
needs no proxy, so a total proxy outage still produces jobs.

### 6.7 Instrumentation — required, not optional

"Is coverage good enough?" has no answer without this. Per site, per run, record:

- rows returned, rows new (from the seen-cache), rows written
- block events with their real status code and message
- which proxy was used, and its latency
- per-target yield over time (this is what the tier policy consumes)

This is also the data that decides whether auto-rotation is needed (§4).

### 6.8 Fixes to fold in

- Add **Naukri to the site list** — it is currently unreachable by construction.
- Reconsider **`source_scoped = True`**. Measure what fraction of an Indeed "software engineer"
  search is non-tech before trusting it, exactly as was done for the niche tier.
- Decide on **`is_india()`**. ATS and Workday filter; JobSpy does not. LinkedIn "India" searches
  can return global-remote roles.
- **Truncate `extra`.** Whole JDs run through `classify_category` and `hard_reject` per row. The
  niche tier caps it at 400 characters.
- **Add tests.** There are none today.

---

## 6.9 Found while building: Indeed returns state codes

The first live run through the real path surfaced a parsing bug that had nothing to do with
jobspy. Indeed writes a location as `"TN, IN"` when it has no city for the job, and
`normalize_location` title-cased that into `"Tn, In"` — unreadable, and matching nobody: a
Chennai user scored 0.4 on a Tamil Nadu job.

Fixed in `normalize.py` by expanding the code to the state NAME (`"Tamil Nadu"`), which is both
truthful and useful, because the bot's own location map already turns `tamil nadu` into chennai
and `karnataka` into bangalore. Verified end to end: that Chennai user now scores 1.00.

The expansion only fires when the string carried an India marker, since a bare `"TN"` is as
likely to be Tennessee.

---

## 6.10 Found by the first end-to-end run: a dead phone read as a broken scraper

Run 2026-08-05 via `tests/manual_tests/dev_run_once.py jobspy`, with both Proxidize phones
offline. The chain worked, but the run surfaced the same failure class this module exists to
prevent, one level further down.

**`jobspy` swallows transport failures into its logs, exactly like it swallows a block.** A dead
proxy came back as an empty DataFrame with no exception, carrying only a log line:

```
Max retries exceeded ... (Caused by ProxyError('Unable to connect to proxy',
                          ConnectTimeoutError(... 'Connection to asc1.proxi.es timed out')))
```

That matched no block marker, so `_verdict_from` fell through to `BROKEN` — the one verdict that
means *our code is wrong*. Everything downstream then did the wrong thing:

| what happened | what should happen |
|---|---|
| pool recorded the dead phone as `ok` (`requests=3, errors=0`) | recorded as an error |
| never benched, so every target paid the timeout again | benched after 3 failures |
| never failed over to the second phone | retry on the other phone |
| never degraded to Indeed-only | degrade and keep producing |
| raised a "scraper broken" admin alert | no alert; a phone is not a code bug |
| throttle counted a clean tick and held full rate | no evidence either way |

Fixed with `_TRANSPORT_MARKERS`, checked after the block markers so a real 429 wrapped in retry
noise is still read as a refusal.

**That fix was not enough, and the reason matters.** Re-tested against the same dead proxy, the
verdict was still `empty`. jobspy had logged *nothing at all* — its per-site logger only reports
on one of several internal paths, and this failure took a different one. The only component that
reliably recorded the truth was `urllib3.connectionpool`, underneath everything, which logs every
retry with the real cause. So the capture now watches that logger too, which makes detection
independent of whichever path jobspy happens to take.

**And attribution cannot use the thread id.** The first version filtered records by
`threading.get_ident()` so that concurrent fetches would not steal each other's messages. It
dropped every record instead: `scrape_jobs` dispatches each site to *its own* `ThreadPoolExecutor`,
so its records never carry the calling thread's id. Measured directly — caller on thread 24480,
every record on 16144. Records are attributed by the search term in the request URL instead
(`keywords=` on LinkedIn, `keyword=` on Naukri), which is thread-independent. A line carrying no
query at all — Naukri's bare `406 recaptcha required` — is accepted, since it is site-wide anyway.

One ordering consequence: **rows now outrank transport noise.** urllib3 warns on every retry, and
on a mobile link a retry that then succeeds is routine. Only a call that came back empty *and*
complained about the connection is a real transport failure.

After all three fixes the same run benched both phones (`errors: 4` each), backed the throttle off
`1.0 → 0.5`, and degraded to Indeed-only, whose ticks dropped from 265s to 11s.

**Second finding: queue order let a dead phone starve the healthy board.** One unreachable-phone
call takes ~65 s (jobspy retries internally on a 10 s connect timeout, then we try the second
phone). Because `_claim` returned targets in queue order, one such target sat in front of the
Indeed work and pushed it past the tick's wall-clock guard. So a dead phone silently cost us the
one board that never needed a phone. `_claim` now sorts non-proxied work first.

Measured effect of the two fixes on the same 3-tick harness run:

```
before   fetched 199    written 169    6 of 8 categories
after    fetched 950    written 490    8 of 8 categories
```

**Third finding: `JOBSPY_REQUEST_TIMEOUT` was dead config.** It was declared with a comment
explaining its purpose and never read by anything, and `scrape_jobs` accepts no timeout argument
to plumb it into. Removed rather than left looking load-bearing.

---

## 6.11 What the phones can actually take — measured 2026-08-05

The throttle existed to answer this. Here is the answer, and it is not what the design assumed.

### The proxies themselves

| | proxy_1 | proxy_2 |
|---|---|---|
| DNS `asc1.proxi.es` | resolves (148.113.44.118) | resolves |
| TCP to its port | **times out** (:2197) | connects, 3.4 s (:2022) |
| exit IP | — | 27.59.60.193, stable |
| trivial request success | — | **12 / 15** |
| latency | — | 1.8 s – 19.1 s, median 3.9 s |

proxy_1 fails at the TCP layer while the Proxidize gateway answers fine on proxy_2's port, so the
device behind it is offline — nothing to do with any board. proxy_2 works but is **intermittent**:
one in five trivial requests fails outright, and latency spans an order of magnitude.

### LinkedIn issues no blocks at all

~60 LinkedIn calls through one mobile IP, at concurrency 1 to 6:

| session | conc | calls/min | errors | **blocks** |
|---|---|---|---|---|
| 1 | 1 | 2.1 | 1/8 | **0** |
| 1 | 2 | 4.5 | 0/8 | **0** |
| 1 | 4 | 15.3 | 0/8 | **0** |
| 1 | 6 | 5.1 | 0/8 | **0** |
| 2 | 1 | 1.9 | 5/12 | **0** |
| 2 | 3 | 3.9 | 12/12 | **0** |
| 2 | 5 | 5.1 | 12/12 | **0** |

**Not one block, at any rate or concurrency.** The design's central assumption — that the phone's
IP is a scarce resource to be protected from rate-limiting — is not what the data shows. What
actually limits throughput is the mobile link: half an hour apart, the same phone went from 1
failure in 20 to 12 in 12, and the serial case failed 5 in 12 in that same window, so it was the
link degrading rather than the load.

Two design changes follow:

1. **The throttle backs off on transport error RATE, not only on blocks.** A block-only controller
   would have held full rate through a total outage — and did exactly that in the first live run,
   sitting at 1.0 while every proxied call failed.
2. **Proxied fetches may run concurrently**, scaled by the same throttle factor. Their cost is
   latency we can overlap, not work we do. On a healthy link concurrency 2 roughly doubled
   throughput with zero errors; on a degraded one concurrency 3 took a 42% failure rate to 100%,
   which is precisely when the throttle drops it back to serial.

### Honest statement of throughput

Sweep time for the 696 proxied targets is **not a fixed number**, because the resource is not
stable. At the sustained serial rate measured on a healthy link (2.1 calls/min) it is ~5.5 h; at
concurrency 2 on the same link, ~2.6 h. On a degraded link it is unbounded. The system now reports
where it actually is — `proxy_throttle_up` / `proxy_throttle_down` carry the reason and the error
rate, and `best_seen` records the highest sustained factor.

**The single biggest lever is a second working phone**, not tuning. proxy_1 being down is not a
rate problem, and no amount of throttling recovers the capacity it would add.

---

## 6.12 Indeed, finished — the full checklist (2026-08-05)

Indeed needs no proxy, so it was hardened first and on its own. Method: harvest the entire
matrix once (44 terms × 12 locations, plus 18 probe terms), keep every raw field, then score
coverage, fields and parsing offline. **10,536 rows, 2,879 unique jobs.**

### Coverage — the matrix had real holes

18 tech terms that were NOT in the matrix were run at country level. Those 18 queries found
**240 jobs the entire 348-query matrix had missed — 32% marginal.** The gaps were concentrated in
one place: enterprise and consulting vocabulary.

| probe | found | new | marginal |
|---|---|---|---|
| erp consultant | 79 | 63 | **80%** |
| sap consultant | 73 | 44 | 60% |
| technical lead | 100 | 29 | 29% |
| salesforce developer | 59 | 17 | 29% |
| scrum master | 57 | 16 | 28% |
| database administrator | 54 | 14 | 26% |
| embedded engineer | 96 | 23 | 24% |
| technical architect | 100 | 20 | 20% |

These are large Indian employers (Infosys, TCS, Accenture, Deloitte hire heavily here), so this
was a meaningful blind spot. All added. Two probes were dropped as worthless on Indeed: `sde`
(4 jobs, 0 new) and `programmer analyst` (11 jobs, 1 new). Terms now 44, targets 1,584.

City queries remain strongly non-redundant — Bengaluru contributed 344 jobs the country-wide
query never returned, Noida 192, Gurgaon 191.

### Fields — what Indeed actually gives

| field | populated |
|---|---|
| title, location, date_posted, description, job_url_direct | **100%** |
| company | 94.0% |
| job_type | 71.7% |
| **job_level, experience_range, skills, job_function, salary** | **0%** |

Indeed publishes no structured experience, seniority or skills at all. The title and the JD are
the only sources for those.

### Three parsing defects, all fixed

**1. 96.9% of Indeed jobs carry no city.** The location field is just `"KA, IN"`. Only 0.9%
resolved to a city — close to useless, because subscribers pick cities, not states. But we know
which city we *asked* about, and Indeed's default radius is 50 miles, so the queried city is
restored when the row's state matches it. Country-wide queries add no city, and any row Indeed
did label is left alone. **City-level went 0.9% → 44.9%.**

**2. Experience was being thrown away.** Title alone yields 35.8%. The full JD carries it for
784 more — but only 7.7% of those sit inside the 400-character truncation, because the
requirement is almost always in a Qualifications section far down the page. Running
`extract_experience_from_jd` on the *whole* description before truncating took coverage
**35.8% → 60.5%**.

**3. Free JD prose was dropping real tech jobs.** This was the worst one. `classify_category`
lets `extra` veto a job as non-tech — correct for the niche tier, where `extra` is a short
structured work-function, and wrong for Indeed, where it is 400 characters of prose:

```
Jr. Software Dev Engineer           dropped because the JD said "compliance"
PHP Developer                       dropped because the JD said "sales"
Software Development Manager        dropped because the JD said "retail"
Engineer III, Software              filed under QA because the JD mentioned testing
Senior Applications developer       filed under UI/UX because the JD mentioned UI
```

80 real tech jobs dropped, 113 mis-filed. Fixed with an explicit `extra_is_prose` flag on the
adapter contract: prose may only veto a title that carries no technical signal of its own, and
may only assign a bucket when the title is uninformative. The niche tier is unaffected — it
still declares its `extra` structured, so its work-function veto keeps working.

Also added the title keywords those jobs fell through on (`software dev`, `software development`,
`dev engineer`, `tech lead`, `php developer`, …), each naming its domain so none can capture
"Software Sales Executive". **Drop rate 26.3% → 23.4%.**

### 6.12a The limitation was not real — jobspy was discarding the data

The section above originally concluded that Indeed publishes date-only timestamps and that being
honestly coarse beat being confidently wrong. **That conclusion was wrong, and it was wrong
because it stopped at jobspy's output instead of looking at Indeed's.**

Indeed's GraphQL response carries three fields that jobspy asks for and then throws away. Measured
over 100 live jobs — every one present on 100/100:

| field | what Indeed sends | what jobspy does |
|---|---|---|
| `datePublished` | epoch **milliseconds** | `strftime("%Y-%m-%d")` — time destroyed |
| `dateOnIndeed` | epoch milliseconds | never read at all |
| `location.formatted.long` | `"Bengaluru, Karnataka"` | ignored; builds from `location.city`, which Indeed returns **null on 100/100**, so we got `"KA, IN"` |

So the missing city and the missing clock were the same bug: reading the library's model rather
than the payload.

**The two dates are different things, and the difference is exactly the reposting problem.**
Measured over 328 jobs:

```
datePublished  the employer's ORIGINAL posting date. Coarse -- 84% normalised to 05:00 UTC.
               Can be very old: up to 532 days back in the sample.
dateOnIndeed   when the listing appeared or was REFRESHED on Indeed. Precise to the minute.

datePublished == dateOnIndeed exactly     33 / 328
datePublished OLDER than dateOnIndeed    286 / 328   (median gap 0.4 days)
```

A job posted Monday and refreshed Wednesday reports Monday in one field and Wednesday in the
other. Taking `dateOnIndeed` as "posted" would let every refresh masquerade as a new job — which
is precisely the failure that dedup does *not* protect against, because a refreshed listing is a
genuinely different `dateOnIndeed` each time. So **`published` is `datePublished`**, the true
original posting, and `dateOnIndeed` is carried separately as `seen_on_source`.

**Correction — the first version of this section then measured latency the wrong way.** It
reported `now - dateOnIndeed` as "the real ingest latency", which is exactly the trap the
paragraph above describes: a listing refreshed an hour ago looks an hour old on that field while
the job has been open for days. Measured over 432 live jobs:

```
now - dateOnIndeed                              median 208 min   <- flattering, what was reported
now - datePublished, never-refreshed jobs only  median 358 min   <- honest
```

So the honest figure is roughly **twice** the one first published. The lag is now computed only
over listings where the two dates are equal — jobs that were never refreshed, where the number
cannot be flattered by a repost. Live reading from a real tick: **min 36 min, median 362 min,
over 56 honest samples of 366 rows**, with **11.5% recycled** (refreshed more than a week after
posting). `_freshness` in the adapter emits all of this per tick.

**And a caveat on precision.** The claim "99.1% carry a real time" in the table below counted any
non-midnight-UTC value as precise. It is not that good: **only 15.7% of `datePublished` values
carry a genuine time of day.** 81.7% sit at exactly 05:00 UTC — midnight US Eastern, Indeed being
a US company — and 2.5% at 00:00 UTC. The recovery is still a real gain, because the date itself
is now correct in UTC rather than shifted by jobspy's local-time conversion, and the 15.7% are
exact. But `datePublished` is a date for most jobs, and only `dateOnIndeed` is minute-precise.
That is the trade being made deliberately: correct semantics over false precision.

One useful consequence of choosing `datePublished`: a listing posted long ago and refreshed today
carries its original date, so the delivery gate drops it on age automatically. Recycled postings
are excluded without needing a separate rule.

`src/sources/indeed_raw.py` does the recovery by wrapping `Indeed._process_job` once at import.
If a jobspy upgrade moves that method the patch simply does not install and everything falls back
to the coarse values — degraded, never wrong — and a test asserts the install so the fallback
cannot go unnoticed.

### 6.12b Pushing the numbers to their real ceilings

The first pass reported 44.9% city, 60.5% experience and a 23.4% drop rate. None of those were
ceilings; they were artefacts.

**Location 44.9% → 92.4%.** The query-city heuristic was a workaround for data we already had.
With `formatted.long` the city comes from Indeed itself. The remaining 7.6% is genuine — 2.5%
Remote, 2.5% nationwide postings, 2.5% state-only — so essentially every job that *has* a city
now gets one.

**Experience 60.5% → 82.4%.** Two causes, both ours:

- **Markdown escaping.** jobspy renders descriptions as markdown, which escapes a hyphen as
  `\-` — landing exactly between the two numbers of a range, so `3\-5 years` matched nothing.
  450 of the 1,136 jobs with "no experience" were stating it in escaped form. **+21 points from
  one `re.sub`.**
- **Indeed's own structured block** reads `Experience: * WordPress: 3 years (Required)`, with the
  qualifier *after* the number; every existing pattern expected it first.

Of the 17.6% still missing, 88 jobs state no experience anywhere. The rest are diminishing
returns, mostly figures we deliberately refuse to read (a company's age is not a requirement).

**Drop rate 23.4% — and what it actually is.** Audited every dropped title:

| what the title is | share of drops | verdict |
|---|---|---|
| names an explicit non-tech role (Account Manager, HR, Accountant) | 48.9% | correct |
| generic finance/ops analyst (Treasury, FP&A, Supply Chain, Risk) | 50.2% | correct |
| **names a technology** | **0.9%** | our blind spot |

So the drop rate is not waste and not a bug — it is **Indeed's keyword search being loose**. A
search for "software engineer" returns account managers and financial analysts, and they arrive in
the *same* API response as the good rows, so filtering them costs no extra request; the drop is the
filter working. A drop rate near zero would mean we were keeping them.

The 0.9% that *was* our fault: `BROAD_TECH_RE` held only role words ("engineer", "developer",
"technical") and no technology names, so titles like `Java Lead`, `Consultant - ServiceNow`,
`Oracle App DBA` and `GeoSpatial Lead DotNet` matched nothing and fell through. Technology names
added (read at step 4, after the non-tech veto, so a sales role mentioning Oracle is already gone),
plus `account manager` to `NON_TECH_RE` so "Account Manager — AWS India" is not rescued by the
word AWS. **Blind spot 2.7% → 0.9%** (18 jobs → 6).

### Where Indeed now stands

| check | first pass | now |
|---|---|---|
| posted timestamp | truncated to a local-time date | correct UTC date; **15.7% minute-precise** |
| city-level location | 0.9% | **92.4%** |
| experience present | 35.8% | **82.4%** |
| wrongly dropped tech jobs | 2.7% of drops | **0.9%** |
| ingest latency | unmeasurable | **median 362 min** (honest), min 36 min |
| recycled listings | invisible | **11.5%**, and excluded from delivery by age |

The latency figure is the one to watch as the tier is tuned. It is measured against the original
posting date over never-refreshed jobs only, so it cannot be improved by accident — and at
`hours_old=24` it mostly reflects how far back the query reaches, not how slow the pipeline is.
Lowering `JOBSPY_HOURS_OLD` toward the 6h production value is what should move it.

---

## 7. Open questions, to answer with data

1. **What is the real block threshold** for LinkedIn and Naukri through one mobile IP? Everything
   about pacing is currently a guess.
2. **Is `source_scoped = True` safe here?** Measure the non-tech fraction.
3. **How wide should the matrix go?** §3.5 says wider keeps paying; the ceiling is unknown.
4. **Are two phones enough** to hit 1–3 h freshness on LinkedIn and Naukri? If not, §4's rotation
   decision reopens.
5. **Does jobspy's internal `Retry` on 429 fight our backoff?** It may retry before we see the
   error, which would multiply requests through the phone exactly when it is already being
   rate-limited.

---

## 8. Known overlap: Naukri twice -- RESOLVED 2026-08-08

Resolved by deleting the browser path. `src/adapters/naukri.py` and the `naukri` SourceSpec are
gone; Naukri runs only inside this tier, through `src/sources/naukri.py`. The section below is
kept because the reasoning is still the right reasoning -- it just no longer applies to Naukri.

### (historical)

Naukri is reachable two ways — through JobSpy here, and through the headed-browser adapter
(`src/adapters/naukri.py`, currently a 38-line stub) destined for the second server. Running both
means fetching Naukri twice. `dedup_and_ledger` collapses duplicates by `dedup_key`, so users
would not see doubles, but the requests and the proxy capacity are wasted.

The decision was to keep Naukri in JobSpy for now. Revisit when the browser adapter is built:
they have different block profiles, so one may simply prove better than the other.

---

## Related

- [source-pacing-and-server-split](./source-pacing-and-server-split.md) — the tick + batch model
  every source uses, and the second-server plan the browser sources are destined for.
- [niche-adapter](../niche-adapter.md) — the queue and seen-cache this design reuses, and the
  "empty is not unreachable" lesson that §3.2 is a second instance of.
- [configuration](../configuration.md) — the environment/constant split; the pacing values here
  belong in constants, the proxy URLs in the environment.
