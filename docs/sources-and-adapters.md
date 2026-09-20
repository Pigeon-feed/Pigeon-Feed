# Sources & adapters

> **Multi-domain plan (accepted, not implemented):** all four live adapter families must
> contribute to the bot's calibration corpus. “No role filter” is not the same as complete
> coverage, and naive role × location multiplication exceeds current proxy capacity. See
> [multi-domain-source-expansion-plan](multi-domain-source-expansion-plan.md) for source-specific
> widening, reconciliation, provenance, metrics, and exit gates.

Every job enters the feed through an **adapter**. Adapters are **fetch-only**: they pull jobs
from a platform and return `[RawJob]`. They never touch the DB, never deduplicate, and never
push to the bot — all of that is the [pipeline](./pipeline-and-filtering.md)'s job. This is what
makes sources swappable: turning one off can't affect the others.

Two layers:

- [`src/adapters/*`](../src/adapters/) — the contract-facing layer. Each defines a class
  implementing the `SourceAdapter` Protocol, maps raw source data into `RawJob`s, applies the
  India location filter for global sources, and (for ATS/Workday) owns the fetch-pool concurrency
  and registry bookkeeping.
- [`src/sources/*`](../src/sources/) — the per-source transport layer: the actual HTTP/browser
  code, per-platform JSON/HTML parsing, date helpers, and session builders. Returns plain dicts
  (a DataFrame for JobSpy). This is where the substantive network logic lives; `adapters/` is the
  normalization/orchestration shell on top.

---

## The contract (`SourceAdapter` / `RawJob`)

[`src/adapters/base.py`](../src/adapters/base.py) defines both.

`RawJob` (a dataclass): required `title`, `url`; optional `company`, `location` (default
`"India"`), `job_type`, `published` (real `datetime` **or `None`**), `experience`, `source`
(job domain), `source_tag` (provenance, e.g. `ats:greenhouse`), and `extra`
(description/department evidence used by normalization and scam checks).

`SourceAdapter` (a `@runtime_checkable` Protocol): attributes `name`, `needs_enrichment`
(False = structured → lands `processed`; True = RSS → lands `pending`), the legacy
`source_scoped` marker, and the single method `fetch() -> List[RawJob]`. `source_scoped` must not
be interpreted as role truth in the multi-domain system.

**Dates are the adapter's responsibility.** Each source has its own date format, so each adapter
normalizes to a real `datetime` or `None` — **never a `now()` guess**. A fake `now()` would
poison the freshness gate (a months-old job would look brand-new and get pushed). This is a hard
guardrail.

The orchestrator ([`src/orchestrator.py`](../src/orchestrator.py)) holds the `SOURCES` registry
(name, factory, cadence, enable-flag, deliver-flag) and runs each enabled adapter through
`pipeline.ingest` in isolation. See [architecture](./architecture.md).

---

## The India gate (global adapters only)

The two **global** adapters — ATS and Workday — apply `is_india(loc)` (from
[`categorize.py`](../src/pipeline/categorize.py)) **at job level inside `_fetch_board`**. The old
technology category gate was removed:

```python
if not url or not title or url in seen or not is_india(loc):
    continue
```

The four **India-native** adapters (JobSpy-India, Naukri, Niche, Wellfound) do **not** apply it —
their "Remote" means India-remote, and re-filtering would drop real India jobs. `is_india` uses
word-boundary matching over India/Bharat keywords, 150+ cities, all 28 states + 8 UTs, IT
neighborhoods/tech-parks, and global-remote patterns.

> **Airport-code bug family.** Bare 2–3 letter airport codes (`blr`, `hyd`, `del`, `amd`, …)
> were **removed** from the city regex: as `\b`-bounded tokens they false-matched foreign
> strings ("Del Mar, CA", "Del Rio, TX", "AMD", "Boulogne-sur-Mer"). ATS location fields use
> full city names, so the recall cost is ~nil and the gate stays precise. Do not re-add them.

---

## Per-platform handling

| Adapter | `name` | Transport | `source_scoped` | India gate |
|---|---|---|---|---|
| ATS (6 global + 4 India-native ATS) | `ats` | urllib JSON APIs | False | yes (job-level) |
| Workday | `workday` | curl_cffi JSON (`wday/cxs`) | False | yes (job-level) |
| JobSpy (Indeed/Naukri) | `jobspy` | `jobspy` library (DataFrame) | False | no (India-native) |
| LinkedIn | `jobspy` (same queue) | **our own guest-API client** | False | no (India-native) |
| Naukri | `naukri` | headed stealth browser | True | no |
| Niche (Unstop/Cutshort/Internshala) | `niche` | curl_cffi JSON/HTML | False (per-job `extra`) | no |
| Wellfound | `wellfound` | headed stealth browser | True | no |

All six declare `needs_enrichment = False` — they run the **structured full gauntlet**. (The
RSS path, which uses `needs_enrichment=True` and lands `pending` for the enrichment worker, is a
separate discoverer — see [architecture](./architecture.md#the-rss--enrichment-path).)

### ATS ([`adapters/ats.py`](../src/adapters/ats.py) + [`sources/ats.py`](../src/sources/ats.py))

Covers Greenhouse (`gh`), Lever (`lv`), Ashby (`as`), SmartRecruiters (`sr`), Workable (`wk`),
Breezy (`bz`) — the 6 global — plus the 4 India-native ATS Keka (`ke`), Zoho Recruit (`zr`),
greytHR (`gt`), Zappyhire (`zp`). Boards come from the SQLite registry
(`get_due_boards("ats", limit=ATS_MAX_BOARDS_PER_RUN)`); the `code:slug` board id selects the
fetcher. Fetch is a `ThreadPoolExecutor(ATS_FETCH_WORKERS=32)`, one board per thread, wrapped in
`in_current_context` so raw pool threads keep the `run_id`; results are written back to the
registry in **one batched transaction**.

- **Dates:** `_epoch_or_iso` (epoch-ms or ISO) → real datetime or `None`; Zappyhire reads an
  epoch-ms sort key. Fetchers **never fake `now()`**. Zoho's `Date_Opened` is a bare `d/m/Y`
  with no locale marker and the tenant locale genuinely varies, so `_zoho_date_order` scans the
  whole board for one *unambiguous* date (a part >12 can only be the day) and lets it pin the
  format for every row — falling back to DD/MM only if the board is entirely ambiguous. Guessing
  per-row mis-dates by up to ~11 months whenever both parts are ≤12, and a fresh job read as
  stale is dropped by the freshness gate — the same failure mode as the Ashby `publishedAt` bug.
- **Greenhouse enabled-JD experience parse:** Greenhouse is fetched with `?content=true` and the
  JD HTML is run through `extract_experience_from_jd` (Lever/Ashby/Workable/Breezy do the same
  with their description fields).
- **ETag / 304 conditional GET** where supported (Greenhouse, Lever, Ashby, SmartRecruiters,
  Breezy): sends `If-None-Match`. A 304 is accepted only when the registry already has a complete
  snapshot produced by the same validator scope and classification version; it preserves that
  snapshot and advances cadence. Otherwise the stale validator is cleared and a full response is
  required. Workable/Keka/Zoho/greytHR/Zappyhire have no ETag support (always full fetch).
- **SmartRecruiters N+1 avoidance:** a per-posting detail GET is spent **only** when the
  structured `experienceLevel` didn't resolve **and** the posting passes the India gate —
  paced serially with jitter (`0.2–0.6s`), and bounded by `ATS_SR_MAX_DETAIL_FETCHES=40` per
  board. This avoids a detail GET for every posting (incl. non-India/non-tech) and the
  IP-throttle that would follow.
- **Per-board pagination (`ATS_MAX_PAGES_PER_BOARD=30`).** A fetcher must never return only the
  API's first page. SmartRecruiters caps at 100/response and Zappyhire at 50; both now loop on
  `offset`/`page` until a short page, no new ids, the declared total, or the cap — and log
  `status=truncated` if the cap is what stopped them. This was a live 85% supply loss: 62 of 97
  India SmartRecruiters boards were truncated, and paginating with the server-side
  `&country=in` scope (`ATS_SR_COUNTRY`) took India+tech postings from **577 → 3,623 (6.3×)**.
  Some boards were contributing *nothing* — `aecom2` went 0 → 102, because its first 100 global
  postings happened to contain no India rows at all.
- **URL uniqueness is load-bearing (`_uniq_url`).** Job `_id` is `md5(url)`, so a fallback URL
  that is merely *board*-unique (a bare careers page, or a template with a missing id rendered
  as the literal `"None"`) makes every posting on the board hash to the same `_id` — dedup keeps
  one, `$setOnInsert` no-ops the rest, and the whole company collapses to a single job. Fetchers
  return `""` when no per-job id exists; the adapter skips falsy URLs, so the cost is one
  posting instead of one board.

### Workday ([`adapters/workday.py`](../src/adapters/workday.py) + [`sources/workday.py`](../src/sources/workday.py))

MNC/GCC careers via Workday's public `wday/cxs` JSON API (POST, `searchText: "India"`, paged).
Transport is `curl_cffi` with Chrome impersonation. Boards from the registry; outer
`ThreadPoolExecutor(WORKDAY_FETCH_WORKERS=24)`, one board per thread.

- **Thread-local curl_cffi sessions:** curl_cffi sessions are **not thread-safe**, so each pool
  thread gets its own via `threading.local()` (sharing one across threads was the original bug
  here).
- **Serial JD fetch with jitter:** after India filtering, the short surviving list gets JD
  detail GETs run **serially on the caller's own thread and session** (`0.3–1.0s` jitter) —
  deliberately *not* a nested pool. All detail GETs hit the same throttling host, so serial +
  jitter is gentler; cross-board concurrency is the outer pool's job. Dates come from the
  listing's "Posted N Days Ago" via `parse_relative_date`.

### JobSpy ([`adapters/jobspy.py`](../src/adapters/jobspy.py))

The T1 volume tier, queue-backed: a target is one **(term × location × site)** drawn from
`listing_targets`, 44 terms × 12 locations × 3 sites. Indeed answers a plain IP; LinkedIn and
Naukri are proxied. Separate per-tick budgets for proxied and non-proxied work, so a dead phone
cannot starve the board that never needed one.

JobSpy and Niche record typed per-target outcomes and expose an overall
`success|degraded|deferred` run verdict. A provider-local schema/policy failure stays on that
provider's targets and health scope instead of raising through the adapter-wide breaker. Their
code-defined query manifests are validated and atomically reconciled at process startup; fetch
ticks never mutate catalog membership.

### Dormant revival probes

Dormant boards are still observed within 20 hours. Conditional ATS vendors normally answer with
a cheap 304. Non-conditional ATS vendors compare a compact stable-listing fingerprint after the
list request and skip normalization when unchanged. Workday fingerprints the India listing set
before its per-posting JD requests, so an unchanged dormant tenant avoids the expensive detail
fan-out. A fingerprint/scope/classification-version mismatch forces one full observation; no
listing bodies are retained.

**Not one transport any more.** `sources/jobspy.py::native_fetcher_for` is a seam: a site with
its own client is dispatched to it, and everything above — queue, proxy pool, throttle, verdicts,
tiering, metrics, alerting — is unchanged.

| Site | Transport | Why |
|---|---|---|
| Indeed | `jobspy` library + `indeed_raw.py` | jobspy's cursor paging is correct; the raw capture recovers the date and city it discards |
| **LinkedIn** | **`sources/linkedin.py`, ours** | jobspy loses the posting date on ~98% of fresh jobs and skips whole ranges of results — see [linkedin-adapter](./linkedin-adapter.md) |
| **Naukri** | **`sources/naukri.py`, ours** | jobspy sends an `Nkparam` captured in 2024, so every request is refused `406`; minting that one header returns 100 complete rows per request — see the Naukri section below |

`_pub` is pandas-aware (handles NaN, `Timestamp`, ISO, `date`) → real datetime or `None`.

### Naukri ([`sources/naukri.py`](../src/sources/naukri.py))

**Inside the JobSpy tier, not a source of its own.** Naukri used to be a headed-browser adapter
here, needing patchright, xvfb and a second server -- and it had never returned a single row.
Since 2026-08-08 it is a plain HTTP client on the same seam LinkedIn uses, gated by
`JOBSPY_ENABLED` with the other two boards.

**What the 406 was.** `jobapi/v3/search` answers `406 recaptcha required` to python-jobspy from
every IP, which read like an unbeatable captcha wall. It is neither a captcha nor a wall: the
endpoint gates on ONE header, `nkparam`, and jobspy sends a hardcoded value from 2024. The header
is computable --

    nkparam = base64( RSA_PKCS1v15( "v0|<epoch_millis>|121_srp" ) )

against a 512-bit public key shipped in the page bundle. Minted per request (~50µs), because a
token is tracked by ciphertext and dies ~4 minutes after minting.

**It needs no second request.** The search row carries `createdDate` (exact epoch millis),
`experienceText`, the full `jobDescription`, salary and skills, and returns **100 rows** per
request. So none of LinkedIn's second-stage machinery applies -- no `detail_status`, no
enrichment sweep, no delivery grace period. Measured on a live run: 692 jobs written, 100% with
a banded experience and 100% with a posting time.

**Coverage: 95.8%, measured properly (95% CI 92-98%).** The baseline is a **keyword-less,
department-less feed scoped to one city** -- city is independent of what the job IS, so it cannot
correlate with our vocabulary or with the employer's department tag. It has to be a CITY feed
because Naukri only sorts a result set it can hold: a city feed (~13k) is strictly monotonic by
freshness, the country feed (669k) is not. An earlier attempt used the unfiltered country feed and
produced a figure that had to be thrown away.

This 95.8% figure was a historical **technology-query coverage** measurement, not a claim about
multi-domain coverage. The eight apparent misses were old-classifier false positives. It is
retained as transport evidence only and must not be reused to calibrate the new matcher.

**Coverage comes from two paths.** Naukri publishes its own department taxonomy
(`functionAreaIdGid`), so a `dept:tech` target asks for "all fresh jobs in the four tech
departments" -- coverage by construction rather than by vocabulary, and ~50x cheaper per job. It
is not sufficient alone (only 75% of tech jobs carry one of those departments; the rest sit in
`Other` or under `Consulting`), so the 146-term keyword matrix runs too. Union ≈99% of the
population the two sample from.

**One location, not twelve.** The city split exists to buy depth on a board that returns few rows
per query. Naukri returns 100 and pages by freshness, and its India-wide feed was measured to
already contain **217 of 217** of every city's fresh jobs across 3 terms x 6 cities. So
`locations_for("naukri")` is `["India"]` -- 147 targets instead of 1,752, with nothing lost.

### Wellfound (headed browser)

Needs a **headed** stealth browser (`patchright`, a stealth Playwright) because DataDome blocks
plain HTTP. Run under **xvfb** on the server. It reads `/role/l/{role}/india` SEO pages, walks
the `__NEXT_DATA__` Apollo state, and dates from the `liveStartAt` epoch. OFF by default.

### Niche ([`adapters/niche.py`](../src/adapters/niche.py) + [`sources/niche.py`](../src/sources/niche.py))

Unstop (public JSON), Cutshort (Next.js `__NEXT_DATA__` blob), Internshala (server-rendered
HTML, currently iterated over technology-oriented slugs). India-native, HTTP-only (one shared curl_cffi session,
no browser/proxy). `_pub` handles Unstop's `GMT+0530` stamp, ISO (naive = UTC), then
relative-date, else `None`.

- **Depth, not cadence.** None of the three listings is recency-ordered and none accepts a sort
  parameter, so a shallow read cannot see a new posting *at all*. The fetchers walk each listing
  to exhaustion (bounded by `NICHE_*_MAX_PAGES` rails) and let the ledger absorb the repeats;
  `FRESH_MODE` does **not** shorten these walks.
- **Empty vs unreachable.** `SourceUnreachable` (page 1 dead everywhere) is distinguished from an
  empty listing; a later-page failure keeps what was collected. One dead platform can't cost the
  other two, but a total outage raises so the circuit breaker counts it.
- **Cutshort dates cost a detail GET.** The listing carries no date field; the date lives on each
  job's page as JSON-LD `datePosted`. Bounded by `NICHE_CUTSHORT_DETAIL_BUDGET` and rotated per
  run so successive runs sweep the corpus.
- **`source_scoped = False`.** This legacy field remains false. Each job carries the platform's
  skills in `RawJob.extra`; the query or slug that found a job is provenance, not a role label.

> **Full detail: [niche-adapter.md](./niche-adapter.md).**

---

## Design decisions & rationale

- **All adapters feed one matcher.** Adapters normalize and preserve provenance; they do not own
  role-specific matching logic. The bot evaluates every source through the same calibrated role
  contract.
- **A query is a discovery hint, never a role label.** A job found by an HR query may still be
  unrelated, and a job found by a generic board feed may be a perfect HR match. Store the target ID
  for measurement without turning it into a gate.
- **Unknown stays unknown.** Planned normalization preserves unknown job type and field confidence;
  it must not invent full-time where source evidence is absent.
- **Vectorless is not rules-only.** A failed embedding may be retained for retry/audit, but the
  bot's personalized path will fail closed until valid current semantics or a validated fallback
  exists.

- **Tiered structured ingestion, not a browser/VLM agent.** The differentiation is fetching from
  **structured public JSON APIs** (Greenhouse/Lever/Ashby/SmartRecruiters/Workable/Breezy/
  Workday, plus India-native ATS). Structured feeds give **stable source IDs → free dedup** and
  real posting dates, at a fraction of the cost/fragility of driving a headless browser + VLM
  over rendered pages. Browsers are used only where there's no API (Naukri, Wellfound) and are
  OFF by default.
- **Fetch-only adapters ("strong seams, dumb fillings").** An adapter's entire job is
  `fetch() -> [RawJob]`. No DB, no classify, no push. The design budget is spent on the data
  model (`RawJob`) and the module boundary, not on clever per-source logic. This is what lets a
  source be toggled off in isolation.
- **Real-date-or-`None`, never `now()`.** The freshness gate is only trustworthy if dates are.
  Each adapter normalizes its own source's format; an unknown date stays `None` (stored, never
  delivered).
- **India gate at the global adapters only.** Global boards (ATS/Workday) must be filtered to
  India; India-native sources must not be (their "Remote" is India-remote). Applying the gate at
  the fetch boundary — not in the pipeline — is what keeps both foreign-remote-eligible and
  small-Indian-company jobs.
- **N+1 avoidance and gentle pacing.** Detail GETs (SmartRecruiters experience, Workday JDs) are
  spent only on postings that already passed the India gate, and paced serially with jitter against
  the same host — precisely to avoid the N+1 blowup and IP throttling.
- **Word-bounded regex, never substring.** `is_india` and the intern/fresher patterns are
  boundary-anchored (the airport-code removal above is the canonical example). An agent must not
  relax these to substring matches.
