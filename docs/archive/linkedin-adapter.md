# LinkedIn — our own client

> **Archived on 2026-10-09. History only.** This page does not describe the feed as it runs today. Current behaviour: [sources-and-adapters](../sources-and-adapters.md) and [bounded-discovery-and-details](../bounded-discovery-and-details.md). Unfinished work is tracked in [pending-work-and-risks](../pending-work-and-risks.md).

**Status: built 2026-08-06, not yet enabled in production** (`JOBSPY_ENABLED=0`). LinkedIn no
longer goes through python-jobspy. Indeed still does, deliberately. This is the design and the
measurements it rests on — re-deriving them costs a day.

Where the pieces live:

| Piece | File |
|---|---|
| Search + detail client, verdicts | `src/sources/linkedin.py` |
| The seam that dispatches to it | `src/sources/jobspy.py::native_fetcher_for` |
| Queue draining, budgets, degradation | `src/adapters/jobspy.py` (unchanged) |
| Proxy priority + health | `src/sources/proxy_pool.py` (unchanged) |

---

## 1. Why jobspy had to go for this board

Measured 2026-08-06 against the live guest endpoint. jobspy's LinkedIn scraper is not a thin
wrapper over the board — it discards most of the useful payload.

| | LinkedIn sends | jobspy hands us |
|---|---|---|
| posting date | `datetime="2026-08-06"` **and** text `"4 hours ago"` | **nothing on 59 of 60 fresh jobs** |
| job id | `data-entity-urn="urn:li:jobPosting:4450283552"` | `href.split("-")[-1]`, guessed from URL text |
| url | canonical `/jobs/view/software-engineer-at-cisco-4450283552` | rebuilt `/jobs/view/{id}` |
| seniority, employment type, job function | in the detail fragment | all-or-nothing extra request |
| applicant count | `"Be among the first 25 applicants"` | never read |
| benefits | present on 66.7% | never read |

**The date row is the one that matters.** LinkedIn marks anything posted within roughly 24 hours
with the class `job-search-card__listdate--new`. jobspy matches only
`job-search-card__listdate`, so the **freshest** jobs — the only ones this product is trying to
be first on — arrive with no date at all.

And the text jobspy throws away is better than anything Indeed can offer. Of 60 fresh jobs: 55
said "N hours ago", 3 "an hour ago", 1 "N minutes ago". That is **hour-level precision on
essentially every fresh job**, against Indeed's 15.7% minute-precision — and Indeed cannot be
improved, because its own `datePublished` is normalised to 05:00 UTC.

Three more, same day:

- **Coverage.** jobspy pages with `start += len(job_list)` where `job_list` is the *running
  total*, so it requests offsets 0, 10, 30, 60, 100 and never fetches rows 20–29, 40–59, 70–99.
  Walking `start += PAGE_SIZE` returned **260 unique jobs over 26 pages, zero duplicates, zero
  refusals**.
- **Speed.** 0.5 s per page of ten, about **0.05 s/row against jobspy's 0.55 s/row**. That cost
  was never LinkedIn — it is jobspy's own `time.sleep(random.uniform(3, 7))` between pages.
- **Transparency.** A refusal is an HTTP **429**. None of the log-scraping the jobspy path needs
  — the per-site logger with `propagate=False`, the urllib3 fallback, attributing records by
  search term — applies here.

---

## 2. Empty, blocked and broken are all distinguishable

The failure-detection rule from the checklist, and here it is nearly free.

| Situation | Signal | Verdict |
|---|---|---|
| jobs returned | cards parsed | `ok` |
| genuinely nothing | **26-byte body**, `<!DOCTYPE html>\n\n<!---->` | `empty` |
| refused | HTTP 403 / 429 / 999 | `blocked` |
| LinkedIn 5xx | HTTP 5xx | `blocked` (see below) |
| markup moved | 200, full body, **zero cards** | `broken` |
| endpoint moved | HTTP 404 | `broken` |
| never reached the board | transport exception | `proxy_error` |

The empty body being 26 bytes is what makes "no new jobs" and "our selectors stopped matching"
separable **without a heuristic**. That distinction is the whole reason this tier exists, and on
LinkedIn it costs one integer comparison.

**5xx maps to `blocked` deliberately.** It is not a refusal and not our bug, so strictly it wants
a sixth verdict. `blocked` does the right things — back the target off, stop asking for a while,
no false "scraper broken" alert — while adding a verdict would touch the adapter, the bounded
metric label and their tests for a case never actually observed. Revisit if it fires.

### One trap worth knowing

**A nonsense search term does not come back empty.** `"zzqqxx nonsense role"` returned 10 real
cards — LinkedIn substitutes broader results. So an empty result never means "bad term", and a
term LinkedIn does not understand quietly returns generic jobs. Harmless for correctness, since
every row is re-classified from its real title, but marginal-yield numbers must be read with it
in mind.

---

## 3. There is no fall-back-to-jobspy switch, on purpose

One was written and removed the same day. It could not do the job it appeared to do:

- **It protects against nothing.** jobspy reads the *same* guest endpoint with the *same* card
  classes. The two likeliest failures — LinkedIn changing its markup, or refusing our IP — take
  out both paths identically.
- **It is harmful if it ever fires.** It would keep returning rows, keep reporting `verdict=ok`,
  and lose the posting date on ~98% of fresh jobs. That is the same
  healthy-verdict-hiding-a-quality-loss failure described in §6, promoted to a config option.

If the parser breaks it must break **loudly**: `broken`, alert, fix the selector.

---

## 4. Experience is bought, not rationed — and that is a product decision

`guess_experience` returns `None` for a title with no seniority word, and the bot's scorer treats
an unknown experience as **match-all**. So that job is delivered to a fresher and to a ten-year
engineer alike. The reader opens it, reads down to the requirements, finds it is out of their
league, and comes back. A few of those and the feed is not worth opening.

The goal it is sized against: **a subscriber given 10 jobs should be able to apply to 8 or 9.**

So the detail fragment is requested for **every row whose title left the experience unknown**,
and skipped entirely where the title already decides it.

Measured over the full harvest — 4,447 unique jobs, with 200 detail fetches sampled evenly
across it (**200/200 succeeded, zero refusals**):

| | | |
|---|---|---|
| title already decisive — free | 1,446 / 4,447 | **32.5%** |
| needed a detail request | 3,001 / 4,447 | 67.5% |
| of those requests, paid off | 178 / 200 | **89.0%** |
| **reaches the scorer with a real band** | 4,117 / 4,447 | **92.6%** |
| still match-all | 330 / 4,447 | **7.4%** |

**92.6% against Indeed's 82.4%.** Of the 178 hits, **160 came from the JD text** and only 18 from
the seniority label, so the description is doing the work, not the structured field. The JD
fragment was never empty — 0 of 200.

The 22 residual jobs all *have* a description that simply never states a requirement ("Software
Engineer" at Cisco, "Data Engineer 3"). That is the same genuinely-silent class Indeed has (88
jobs) and is not worth more parsing work.

> An earlier version of this section reported 12.2% decisive and an 85.6% end state, from a
> 90-row sample. The sample was not representative. The corpus figures above supersede it.

`LINKEDIN_DETAIL_PER_TARGET` is a **safety cap sized to cover a full page**, not a ration.
`detail_deferred` reports rows that went out unplaced because the cap was hit — a quality number,
not a pacing statistic, and it is logged per tick.

### What this costs

Two thirds of rows need a request, so a 15-row target costs about **2 search + 10 detail = 12
requests cold**.

Cold is the wrong number to plan on. `filter_new` runs **before** enrichment, so a re-poll pays
for the two page requests plus only the genuinely new rows — **2.7–3.0 requests per target at
steady state**, because a target yields about one new job per poll. See §4b for the measured
table; an earlier "~5" here was a p90, and using it for capacity planning understated throughput
by nearly half.

What that turns into as a sweep depends entirely on proxy latency, and **every latency figure in
this section is unproxied**. See §4b for the numbers that actually apply in production.

---

## 4a. The harvest — coverage, fields, dates (2026-08-07)

Method from the checklist: run the full matrix once, keep every raw field, score offline.
**546 targets, 14,274 rows, 4,255 unique matrix jobs, 45 minutes, exactly ONE 429 in the run.**

### Fields and dates

| field | populated | Indeed |
|---|---|---|
| title, url, company, location, date | **100%** | 100% (location was 0.9% city pre-fix) |
| **sub-day date precision** | **99.8%** | 15.7% |
| normalises to a city | **98.7%** | 92.4% |
| fails the India gate | **0%** | — |
| benefits | 84.0% | — |
| salary | 0% | 0% |

**4,169 of 4,176 jobs carried `job-search-card__listdate--new`** — the class jobspy does not
match. The 59-of-60 sample was not a fluke.

Age reads min 19 min, median 934 min — but the harvest used a 24-hour window, so **the median
reflects the window width, not our speed**. Only the minimum is meaningful here; the real latency
figure has to come from a production tick at a 6-hour window.

### Coverage — the matrix had holes

17 terms deliberately outside the matrix found **192 jobs the whole matrix had missed — 40%
marginal**, against Indeed's 32%. Five were added; see `CATEGORY_TERMS` for which and why.

**Rank probes on KEPT-new jobs, not on raw marginal.** Marginal lies on this board, because an
unknown term returns broader results rather than nothing (§2). `kotlin developer` looked busy and
returned 0 new. `release engineer` returned 11 new of which almost none were about releases.
`golang developer` scored badly on word-overlap yet 13 of 13 of its jobs survive the classifier.

Per-term exclusive yield also says the matrix has genuine redundancy at its weak end —
`linux administrator` found 262 jobs of which **4** were exclusive, `react developer` 269 for 5.
Those are candidates for a slower tier, not deletion: `listing_targets.total_new` measures the
same thing continuously in production, which is the right place to act on it.

### Category

Drop rate **22.3%** (Indeed 23.4%), and the split is what matters:

| what the title is | share of drops | verdict |
|---|---|---|
| generic / unplaceable | 74.0% | correct |
| names a non-tech role | 15.4% | correct |
| other engineering (mech / civil / VLSI) | 9.2% | correct **for this feed** |
| **our domain** | **1.4%** | our blind spot → now **0.0%** |

**The first audit of this was wrong and worth recording.** A regex matching a bare "engineer"
called 68 titles a blind spot, sweeping in *Die Design Engineer*, *Aerostructures Design
Engineer* and *Design engineer (BIW)* — mechanical roles this feed is right to drop. The lesson
is the checklist's own: a drop rate means nothing until you have read what is being dropped, and
the audit heuristic needs auditing too.

The 13 real misses were lost because the rules are built from role words while these titles name
a **rank, a tier or a platform**: `Chief Information Security Officer`, `SOC L2 Sentinel`,
`SIEM Secops`, `Workday HCM Consulting`, `Web Development Specialist`, `DBA Consultant`,
`Sr Scrum lead`, `AS400_COBOL`. All now kept, re-scored over the same corpus.

---

## 4b. Pacing, the block threshold, and the 2–3 hour target (2026-08-07)

### Does the rate limit have memory?

The question that decides whether this source depends on IP rotation — which we cannot do
often, because the proxy is a personal phone. A short-window bucket forgives; an accumulating
reputation score does not, and the two look identical in a single burst.

Run as a realistic duty cycle instead: a tick's worth of work, then idle, for an hour.

```
15 rounds x 25 requests, 4 min apart   375 requests, 0 refused
first half refusal rate   0.00%
second half refusal rate  0.00%        -> FLAT. No memory.
```

Together with the other two measurements the shape is clear:

| pattern | rate | refusals |
|---|---|---|
| 10 requests, **no pause at all** | ~20/s | **2 of 10** |
| 1,700 requests over 45 min (the harvest) | 38/min | 1 (0.06%) |
| 375 requests, duty-cycled over 1 h | 6/min | **0** |

**Only bursting triggers it.** A paced request stream does not accumulate penalty, so periodic
fetching on one IP is sustainable and rotation is not a dependency.

Two honest limits on that claim: one hour rules out short and medium-term accumulation, not a
slow multi-day reputation score; and the harvest at 38/min is the closer analogue to
production's ~24/min, so **0.06% is the refusal rate to plan for, not 0%**. A 429 is handled as
`blocked` with backoff, so that rate costs nothing.

### Pacing must count the request's own latency

The rate limit is about how often LinkedIn is *asked*, so what matters is the interval between
request **starts**. Sleeping a flat pace *after* each call gets that wrong the moment the link
is slow — and in production every request goes through a phone (last measured: 1.8–19.1 s,
median 3.9 s).

`_paced` wraps the transport and sleeps only the remainder. At the 3.9 s median that is 3.9 s
per request instead of 5.4 s. A test also caught a second waste: the wrapper is built per target
and started its clock at zero, so the first request of every target waited a full pace against a
clock it had never used — 15 s of every 90 s guard, idle.

### Can it sweep in 2–3 hours?

**The binding constraint is the tick's wall-clock guard, not the per-tick budget.** 588 targets,
2-minute tick, 90 s guard, concurrency 2, ~5 requests per target at steady state:

| latency/request | targets/tick | sweep | |
|---|---|---|---|
| 0.5 s (unproxied) | 16 (budget-bound) | 1.2 h | |
| 2.0 s (healthy phone) | 16 (budget-bound) | 1.2 h | |
| **3.9 s (last measured)** | **9.2 (clock-bound)** | **2.1 h** | inside the 3 h tolerance |
| 8.0 s (degraded phone) | 4.5 | 4.4 h | **misses** |

So at the last measured phone latency this lands at **2.1 h — just past the 2 h tier floor and
comfortably inside the 3 h the product tolerates**. Flat sleep-after would have made it 2.9 h:
still inside 3 h, but spending the entire margin on idle time.

**Cold start is different and will not meet the target.** With every row new a target costs 12
requests, not 5, so the first full sweep through a 3.9 s phone takes ~7 h. It is one-time and
self-resolving, but the first day is slower than steady state.

**Frequency:** each target polled every 2 h = 12×/day → ~7,000 target-polls and ~35,000
requests/day, an average of 0.41 req/s.

`tests/unit/sources/test_linkedin_source.py::TestTheSweepMeetsTheFreshnessTarget` pins this
arithmetic, so widening the matrix cannot quietly push the sweep past the target.

### How much of LinkedIn do we actually see? 62% -> 85%

Every earlier coverage number measured MARGINAL yield -- "does adding a term help?" -- which
tells you whether to keep widening but never what share you hold. This measures the share.

**Method: an independent sample.** LinkedIn's guest search accepts NO keyword, and then returns
its own feed for a location, ranked by date and untouched by our vocabulary. So the overlap with
our matrix is a direct coverage reading:

```
S        = keyword-less city feed, 24h     (independent of our terms)
tech_S   = the rows of S the classifier keeps
M        = what our matrix finds, SAME city, SAME window, same run
COVERAGE = |tech_S AND M| / |tech_S|      matched on job id, not title
```

| matrix | hit / sample | coverage | 95% CI |
|---|---|---|---|
| 76 terms | 142 / 229 | **62.0%** | 56–68% |
| **146 terms** | **61 / 72** | **84.7%** | **77–93%** |

Both are LOWER BOUNDS: the matrix side is one city, while production also runs the country-wide
query and eleven other cities, neither of which counted here.

**Two flaws in the first attempts, recorded because both produced confident wrong numbers:**

- **A country-level comparison read 13.3%.** LinkedIn's country feed is 89% non-tech global
  content, and a TITLE classifier happily keeps "Instagram Stories vs. Feed" and "Talent
  Intelligence — What is it?". Eleven of 45 "tech" jobs were articles. A city-scoped feed is 35–38%
  tech and far cleaner.
- **A depth-vs-vocabulary split matched jobs by TITLE TEXT.** "Python Developer found on page 1"
  was almost certainly a different job of the same name. Discarded rather than reported.

**The remaining ~15%** is a long tail with no single family left: `Oracle Fusion - HCM`,
`Oracle EPM - ARCS`, `MDM Developer`, `Media Engineer`, `Senior Staff Manager - SDE`. The Oracle
module terms scored *marginal* (4–7 kept-new) rather than ADD, so they are available headroom
rather than an oversight.

**Caveat on the second sample:** the keyword-less walk hit a 429 at page 21, so it is 72 tech
jobs against the first run's 229. The confidence interval is correspondingly wider, and the
honest reading of the improvement is "62% to somewhere in the low-to-high eighties", not a
precise 84.7%.

### Frequency is what buys the freshness, not sweep time

**The product target is posted -> delivered, and it is not the sweep.** They differ by the
delivery tail, and confusing them overstates the promise by half an hour:

```
posted -> detected    = uniform(0, poll_interval)     worst case = the interval
detected -> delivered = enrichment grace + delivery poll   (~35 min worst)
```

And the poll interval is not simply the tier:

```
effective interval = nominal tier + shared queue lag L
```

A tier the queue cannot serve does not become meaningless — every target waits the same extra
`L`, so `hot` stays proportionally faster than `fast`. See "Does the 1h tier ever actually
happen?" below for the solved numbers.

**Cost per poll, measured over 543 harvested targets.** A poll is 2 search pages plus one detail
request per new row that needs one (67.5% do), and a shorter interval is *cheaper* per poll
because it finds fewer new rows:

| window | new jobs/target | requests/poll |
|---|---|---|
| 1 h | 1.05 | **2.71** |
| 2 h | 1.43 | 2.97 |
| 6 h | 2.29 | 3.54 |

**What that buys, at 912 targets and 37.5 requests/min per phone:**

| phones | tier | capacity sweep | effective interval | **calls/query/day** | **worst posted→delivered** |
|---|---|---|---|---|---|
| 1 | hot (1h) | 1.46 h | 1.46 h | **16.4×** | **2.05 h** |
| 1 | fast (2h) | 1.60 h | 2.00 h | 12.0× | 2.58 h |
| 2 | hot (1h) | 0.89 h | 1.00 h | **24.0×** | **1.58 h** |
| 3 | hot (1h) | 0.89 h | 1.00 h | 24.0× | 1.58 h |

**Minimum phones to keep a tier honest:** `fast` (2h) needs **1**; `hot` (1h) needs **2**. A
third adds resilience, not throughput — at two phones the per-tick ceiling and the 1 h tier are
already binding, not the phones.

> **Correction.** An earlier version of this section reported a 2.70 h sweep and a 3.29 h
> worst case on one phone, and called it a miss. That used **5 requests per target**, which is
> the COLD-START cost with every row new. The measured steady-state figure is 2.7–3.0, because a
> target yields about one new job per poll, not four. One healthy phone does meet the 3 h target.

### Measured on TWO live phones (2026-08-08)

proxy_1 and proxy_2 both healthy; proxy_3 configured but not listening on its port.

| | |
|---|---|
| proxy_1 | 5/5, median **1.4 s** |
| proxy_2 | 5/5, median **3.2 s** in isolation, **1.7 s** under the run's own pacing |
| proxy_3 | TCP timeout on port 2165 — tried 3×, benched, no alert |

**Both phones carried equal load — 9 requests each over three ticks.** That is the
latency-weighted selection doing its job: proxy_2's measured latency converged to 1,675 ms
against proxy_1's 1,750 ms, so an even split is the correct answer, and it was reached without
a ratio or a flag. proxy_3 was tried optimistically (unknown latency scores well), failed three
times, and was benched — which is exactly the path a newly added device should take.

Field quality over 246 jobs written:

| | |
|---|---|
| experience present | **80.1%** (Indeed 82.4%) |
| posting date / real time of day | **100% / 100%** |
| city-level location | **98.4%** |
| still owed a description | **1 of 246** |
| wrong or junk experience bands | **1** |

### The lag, measured honestly

The run reported a 5.04 h median posted→delivered. **That number is cold start and must not be
quoted.** The harness fetches a 72 h window, so a first-ever look discovers jobs that were
already hours old — the checklist's own rule about labelling cold-start numbers.

The half that *is* ours is fast: **first_seen → delivered, median 2.9 minutes.** The pipeline is
not the delay; the poll interval is.

So the model was validated directly instead. Six targets were re-polled and every new job's age
compared against the gap since their last poll:

```
new jobs whose age <= time since last poll:  89 / 89  (100%)
```

**The interval is the worst-case detection lag.** That is what makes the table above a
prediction rather than a hope — and it means the freshness promise is bought with FREQUENCY,
not with anything else.

### Does the 1h tier ever actually happen? No — but the tiers still differentiate

An earlier version of this doc said `effective interval = max(tier interval, capacity sweep)`.
That is too crude, and it hides the thing worth understanding.

**The correct model.** Targets are served oldest-`next_poll_at` first. A `hot` target re-enters
the queue 1h after being served, a `fast` one 2h after. When the queue is oversubscribed every
target waits the SAME extra queue lag `L`, so:

```
hot polls every  (1 + L) hours        fast polls every  (2 + L) hours
solve:   H/(1+L) + F/(2+L) = capacity
```

The lag is shared, so **the ratio between the tiers survives** — `hot` stays roughly 1.7×
more frequent than `fast`. The tiers are not cancelled by oversubscription; they are shifted.

**Measured hot share: 58%** of targets produce at least one new job per poll (over 543
harvested targets), so 58% sit at `hot` and 42% decay to the `fast` floor.

| | capacity | queue lag L | **hot** | **fast** | worst posted→delivered (hot / fast) |
|---|---|---|---|---|---|
| 1 phone | 623 polls/h | 1.47 h | 2.47 h (9.7×/day) | 3.47 h | 3.05 h / 4.05 h |
| **2 phones** | 1,020 polls/h | **0.42 h** | **1.42 h (16.9×/day)** | 2.42 h (9.9×/day) | **2.00 h / 3.00 h** |

**So nothing ever polls at the nominal 1h.** The real floor with two phones is 1.42h, and that
is set by capacity, not by the tier. The `hot` label means "first in line", not "every hour".

**Why this is still the right answer for the product.** A target is `hot` *because* it keeps
producing, so the jobs are concentrated in exactly the queries polled most often. The 2.00h
figure covers where the jobs actually are; the 3.00h applies to queries that rarely have
anything to find. Widening the matrix therefore costs the QUIET tail its frequency first, which
is the correct thing to sacrifice.

### The queue allocates frequency by yield, so weak terms cost less than they look

`next_tier` moves a target one step faster when it produces and one step slower when it does
not, clamped at LinkedIn's `fast` floor. So `linux administrator` — 262 jobs found, **4
exclusive** — settles at 2 h while `software engineer` sits at 1 h, without anyone trimming a
list. That is the answer to "minimum queries for maximum coverage": the matrix stays wide for
reach, and frequency is spent where jobs actually appear.

### It does not compete with the other sources for the box

The OCI shape is burstable and answers sustained CPU with steal time, so this had to be measured
rather than assumed. Parsing is the only CPU LinkedIn adds:

| | |
|---|---|
| search page (30 KB, 10 cards) | 7.6 ms |
| detail fragment (64 KB) | 15.0 ms |
| **steady-state tick** | **0.60 s of CPU per 120 s = 0.5% of one core** |
| full-budget tick | 2.64 s = 2.2% of one core |

LinkedIn's cost is **waiting**, which overlaps, not work that competes. That is the opposite of
the original steal incident, which came from handing 800 boards to a 32-thread pool at once.

One real consequence to know: a jobspy tick can now occupy one of the scheduler's **three**
blocking workers for up to 90 s of its 120 s interval. The sources are staggered by offset (ats
0 s, niche 20 s, workday 40 s, jobspy 60 s) with ±5% jitter, so ticks do not land together — but
jobspy is no longer a short job.

---

## 4c. End to end through a real phone (2026-08-07)

`tests/manual_tests/dev_run_once.py jobspy`, restricted to LinkedIn, through `PROXY_URL_1` to
the live bot. **165 fetched, 154 written, 10 delivered, 0 failed.** Final field quality measured
live, source → RawJob → pipeline normalisation over 60 jobs:

| | LinkedIn | Indeed |
|---|---|---|
| **experience present** | **85.0%** | 82.4% |
| posting date | **100%** | 100% |
| real time of day | **100%** | 15.7% |
| city-level location | **98.3%** | 92.4% |
| passes the India gate | 60/60 | — |
| kept by the classifier | 59/60 | — |
| **wrong / junk experience bands** | **0** | — |

### Four defects the live run found that 1,657 unit tests did not

Every one needed a real mobile proxy to misbehave, which no fake transport reproduces.

**1. A dead phone read as a broken scraper.** curl_cffi says `Timeout: Failed to perform, curl:
(28) Failed to connect to ... Could not connect to server.` and **not one** `_TRANSPORT_MARKERS`
entry matched it — they were all written from `requests` wording. So the verdict fell to
`BROKEN`: a false scraper-broken admin alert fired, and because `pool.report` maps anything that
is not `PROXY_ERROR` to `ok`, the pool recorded the dead phone as **15 requests, 0 errors** and
never benched it. Same failure as §6.10 of the jobspy design, reached from a different direction.
Fixed with a **typed** `TransportError` raised where transport actually happens — the phrase list
stays only as a second net for injected clients.

**2. `detail_deferred` reported zero while 19 rows went out unplaced.** It was computed as
`len(need) - budget`, which only ever sees the budget cap — so it read zero whenever the loop
broke early, and breaking early is exactly what a dying phone causes. Now counted from what was
actually enriched.

**3. Giving up on the first failed detail request halved experience coverage.** A mobile link
drops single requests routinely and carries on. Abandoning a target after one miss left each
target ~6 of ~13 rows enriched, and experience fell to ~50%. Now it stops after **two
consecutive** misses, with the counter reset by any success. Measured after: `detail_deferred`
went from 35/20/47 per tick to 0/29/0, and on the final run 0/0/0/1.

**4. Company age read as a candidate requirement.** Live rows banded **25+ years** for an
"Android Developer", a "Business Analyst" and an "ISMS Executive", and four BairesDev postings
banded 15+ years off *"has been a market leader for 15+ years"*. A **wrong** experience is worse
than none: unknown makes a job match-all so everyone sees it, while 25+ years makes an
entry-level role match only veterans, so the people it was written for never do. The old guard
demanded a qualifier for a bare `N years`, and the `N+ years` form walked past it. Now the
match's **own sentence** is checked for company-context phrases — scoped to the sentence because
a flat character window threw away *"We are a market leader. Requirements: 4+ years of Java."*

Also fixed alongside it: LinkedIn publishes the same seven seniority labels SmartRecruiters
does, and `normalize_experience` matches none of "Associate", "Executive" or "Not Applicable" —
each fell through to `s[:40]` and reached a subscriber as its own band. Five jobs in dev Mongo
were banded "Associate". Now mapped through the existing `_SR_EXP_MAP`.

### What behaved correctly

- **Failover.** proxy_1 was benched and every request moved to proxy_2 with no run failure.
- **Full degradation.** When both phones were benched, the next tick claimed zero proxied work
  and completed cleanly rather than erroring.
- **No false alerts** after fix 1.

**A caveat on the blocks seen in these runs.** Four harness runs inside forty minutes is exactly
the burst pattern §4b shows is the only thing LinkedIn refuses. Those blocks are self-inflicted
by testing, not a steady-state signal.

---

## 5. Location needed no work, and that is the point

LinkedIn states the city itself: **91.7% "City, State, India"** over 60 fresh jobs, against
Indeed's 0.9% before the raw-payload recovery. It also emits its own geo labels — "Pune
Division", "Greater Hyderabad Area", "Bangalore Urban", "Pune/Pimpri-Chinchwad Area".

`normalize_location` already resolves every one of them to the right city, and `is_india` passes
on all of them. No LinkedIn-specific code was written for locations.

That is worth stating plainly, because it answers a question that comes up often: **everything
above the fetch is shared; only the fetch is per-board.** LinkedIn inherited the queue, the proxy
pool, the throttle, the verdict model, the tiering, `classify_category`, `extra_is_prose`,
`extract_experience_from_jd` and `normalize_location` from the Indeed work. Indeed-specific code
is only `indeed_raw.py`, 127 lines. The fetch layer can never be shared — Indeed is GraphQL with a
cursor, LinkedIn is HTML cards with an offset, Naukri is a browser passing a recaptcha.

---

## 6. Found by the live run, not by the tests

The session was closed in a `finally` at the end of the **page walk**, so every detail request
afterwards raised `SessionClosed`. Because a failed detail call correctly keeps its rows, the
tick still reported `verdict=ok` with 75/75 rows — while experience, description and job function
were silently **0%**.

A healthy verdict hiding a quality loss is exactly the failure class this tier exists to prevent,
and no unit test caught it because every test injected its own transport. The session's lifetime
is now pinned by a test that fails if enrichment runs after the close.

---

## 7. Tests run against real saved responses

`tests/unit/sources/fixtures/linkedin_*.html` are real captures. The whole reason this module
exists is selectors that quietly stopped matching what LinkedIn sends — a fixture we wrote
ourselves would have passed straight through that. When LinkedIn changes its markup these tests
must fail. That is the signal the jobspy path never had.

---

## 8. Still to do

1. **`PROXY_URL_2` is down** — TCP connect timeout on its port, every attempt. proxy_1
   measured **1.4-2.0 s** to LinkedIn, well under the 3.9 s the sweep model assumes, so the 2.1 h
   figure has margin on one healthy phone. A second working phone remains the single biggest
   lever, exactly as §6.11 of the jobspy design concluded.
2. **Run with `JOBSPY_DELIVER=0` for a few days** once merged, and read the steady-state numbers
   before turning delivery on.
3. ~~**Naukri still holds 588 targets in the same proxied queue** and answers `406` from every IP.~~ **RESOLVED 2026-08-08** -- the 406 was one stale header in jobspy. Naukri now has its own client and 147 targets (one location, not twelve). Original note follows.
   Naukri answered `406` from every IP.
   A block puts the whole site in a 1 h cooldown, so the waste is bounded at roughly one tick's
   proxied budget per hour (~3%), but it is waste. Deliberately left in place until the Naukri
   browser adapter is built, at which point the overlap is resolved properly.
4. **The URL shape changed** from `www.linkedin.com/jobs/view/{id}` to the canonical
   `in.linkedin.com/jobs/view/{slug}-{id}`. Dedup identity is `md5(url)`, so existing LinkedIn
   rows will not match new ones — a one-time re-ingest, harmless while delivery is off.

---

## Related

- `docs/source-hardening-checklist.md` — the method this follows
- `docs/archive/jobspy-adapter-design.md` — the tier this sits in, and the Indeed measurements
- `docs/archive/source-pacing-and-server-split.md` — tick sizing
