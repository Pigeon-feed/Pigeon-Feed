# LinkedIn — our own client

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
and skipped entirely where the title already decides it. Measured live over 90 rows:

| | | |
|---|---|---|
| title already decisive — free | 11 / 90 | **12.2%** |
| needed a detail request | 79 / 90 | 87.8% |
| of those requests, paid off | 66 / 79 | **83.5%** |
| **reaches the scorer with a real band** | 77 / 90 | **85.6%** |
| still match-all | 13 / 90 | 14.4% |

**LinkedIn titles are far barer than expected.** The estimate before measuring was ~40% decisive;
it is 12%. The board is full of plain "Software Engineer", "Data Analyst", "Software Engineer 2".
So the skip rule saves about one request in eight, not one in three — the requests are what earn
the 85.6%, which is above Indeed's 82.4%.

`LINKEDIN_DETAIL_PER_TARGET` is a **safety cap sized to cover a full page**, not a ration.
`detail_deferred` reports rows that went out unplaced because the cap was hit — a quality number,
not a pacing statistic, and it is logged per tick.

### What this costs

**About 1.01 requests per row: ~15 per target cold, ~23 s at a 1.5 s pace.**

Cold is the wrong number to plan on. `filter_new` runs **before** enrichment, so a re-poll pays
for the two page requests plus only the genuinely new rows.

| | targets/tick | full sweep (528 targets) |
|---|---|---|
| cold start (every row new) | ~8 | 2.2 h |
| steady state (3 new rows/target) | ~24 | **0.7 h** |

Steady state clears the 2 h freshness floor comfortably. The cold start is expensive and happens
once. During it the tick's 90 s wall-clock guard binds before the per-tick budget does, so
`proxied_deferred` will be non-zero — the queue behaving correctly, oldest first.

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

1. **Coverage measurement** — the full-matrix harvest and marginal-yield scoring (checklist §2).
2. **The real sustainable rate** (checklist §8). Known: 10 back-to-back calls gave 2× 429; 26
   calls at 1.2 s apart were clean. The tick sizing still carries values chosen for jobspy's cost
   profile and must be re-derived from §4's numbers.
3. **Does LinkedIn need the proxy at all?** Every measurement here was taken **unproxied** from a
   residential line and never refused. If that holds, LinkedIn moves to the free budget and stops
   competing with Naukri for phone capacity. It must be re-tested from the OCI box first — a
   datacenter IP is treated far more harshly.
4. **Depth.** `RESULTS_PER_QUERY["linkedin"] = 15` was chosen when a row cost 0.55 s of jobspy's
   sleep. At 0.05 s/row that rationale is void, and the paging probe reached 260 rows on one
   query without a refusal.
5. **The URL shape changed** from `www.linkedin.com/jobs/view/{id}` to the canonical
   `in.linkedin.com/jobs/view/{slug}-{id}`. Dedup identity is `md5(url)`, so existing LinkedIn
   rows will not match new ones — a one-time re-ingest, harmless while delivery is off.

---

## Related

- `docs/source-hardening-checklist.md` — the method this follows
- `docs/jobspy-adapter-design.md` — the tier this sits in, and the Indeed measurements
- `docs/source-pacing-and-server-split.md` — tick sizing
