# JobSpy adapter — design

**Status: built 2026-08-04, not yet enabled in production** (`JOBSPY_ENABLED=0`). This is the
design and every measurement it rests on. Read it before touching `src/adapters/jobspy.py` —
most of the non-obvious decisions came from probing the live boards, and re-deriving them costs
an afternoon.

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
| **Naukri can never run** | The default site list is `["indeed"] + (["linkedin"] if proxies else [])`. Naukri is in `SITE_SOURCE` and in the module docstring, but never in the list — even with proxies configured. |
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
| **Naukri** | `406 recaptcha required` without a proxy | Needs a proxy |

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

This creates the one real tension in the design: **coverage wants a wider matrix; the proxy wants
fewer requests.**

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

So the full matrix runs on every site: **22 terms x 12 locations x 3 sites = 792 targets**
(264 Indeed, 528 proxied), all on a 2h floor. What adapts is the per-tick proxied budget, via
the throttle in `proxy_pool.py`. Measured call latency: Indeed ~1.6 s, LinkedIn ~7.9 s
unproxied and slower through a phone — which is why a tick also carries a wall-clock guard and
stops claiming work at 75% of the interval.

Sweep time for the 528 proxied targets as the throttle ramps, at a 2-minute tick:

| Throttle | Calls/tick | Rate | Full sweep | Phone duty @10s/call |
|---|---|---|---|---|
| 0.15 (floor) | 1 | 0.5/min | 17.6 h | 8% |
| 0.50 (start) | 4 | 2.0/min | 4.4 h | 33% |
| 0.75 | 6 | 3.0/min | 2.9 h | 50% |
| 1.00 (ceiling) | 8 | 4.0/min | 2.2 h | 67% |

It starts at 0.5 and climbs while nothing blocks. Starting low is deliberate: overshooting
flags a personal phone's IP for an hour, undershooting only means a slower sweep. **Where it
settles is the answer to "how much can the phones take?"** — read `proxy_throttle_up` /
`proxy_throttle_down` and `best_seen` in the logs. If it sits at 1.0 with `proxied_deferred`
still high, the ceiling itself is the limit and `JOBSPY_PROXIED_PER_TICK` should be raised.

Seeding is `terms × locations × sites`. Depth discovery does not apply: `results_wanted` controls
depth inside one call, so a target is a single unit of work.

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

## 8. Known overlap: Naukri twice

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
- [niche-adapter](./niche-adapter.md) — the queue and seen-cache this design reuses, and the
  "empty is not unreachable" lesson that §3.2 is a second instance of.
- [configuration](./configuration.md) — the environment/constant split; the pacing values here
  belong in constants, the proxy URLs in the environment.
