# Sources & adapters

Every job enters the feed through an **adapter**. Adapters are **fetch-only**: they pull jobs
from a platform and return `[RawJob]`. They never touch the DB, never classify/dedup, and never
push to the bot — all of that is the [pipeline](./pipeline-and-filtering.md)'s job. This is what
makes sources swappable: turning one off can't affect the others.

Two layers:

- [`src/adapters/*`](../src/adapters/) — the contract-facing layer. Each defines a class
  implementing the `SourceAdapter` Protocol, maps raw source data into `RawJob`s, applies the
  India + tech filter for global sources, and (for ATS/Workday) owns the fetch-pool concurrency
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
(job domain), `source_tag` (provenance, e.g. `ats:greenhouse`), `extra` (description/dept text
to strengthen classification).

`SourceAdapter` (a `@runtime_checkable` Protocol): attributes `name`, `needs_enrichment`
(False = structured → lands `processed`; True = RSS → lands `pending`), `source_scoped` (True
when the source already scoped to tech), and the single method `fetch() -> List[RawJob]`.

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
[`categorize.py`](../src/pipeline/categorize.py)) **at job level inside `_fetch_board`**, along
with `classify_category(title)`:

```python
if not url or not title or url in seen or not is_india(loc) or classify_category(title) is None:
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
| JobSpy (Indeed/LinkedIn) | `jobspy` | `jobspy` library (DataFrame) | True | no (India-native) |
| Naukri | `naukri` | headed stealth browser | True | no |
| Niche (Unstop/Cutshort/Internshala) | `niche` | curl_cffi JSON/HTML | True | no |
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

- **Dates:** `_epoch_or_iso` (epoch-ms or ISO) → real datetime or `None`; Zoho has its own
  DD/MM-vs-MM/DD handling; Zappyhire reads an epoch-ms sort key. Fetchers **never fake `now()`**.
- **Greenhouse enabled-JD experience parse:** Greenhouse is fetched with `?content=true` and the
  JD HTML is run through `extract_experience_from_jd` (Lever/Ashby/Workable/Breezy do the same
  with their description fields).
- **ETag / 304 conditional GET** where supported (Greenhouse, Lever, Ashby, SmartRecruiters,
  Breezy): sends `If-None-Match`, and on 304 returns empty with the same etag so the registry
  just advances `next_poll_at` without re-classifying. Workable/Keka/Zoho/greytHR/Zappyhire have
  no ETag support (always full fetch).
- **SmartRecruiters N+1 avoidance:** a per-posting detail GET is spent **only** when the
  structured `experienceLevel` didn't resolve **and** the posting passes India **and** tech —
  paced serially with jitter (`0.2–0.6s`). This avoids a detail GET for every posting (incl.
  non-India/non-tech) and the IP-throttle that would follow.

### Workday ([`adapters/workday.py`](../src/adapters/workday.py) + [`sources/workday.py`](../src/sources/workday.py))

MNC/GCC careers via Workday's public `wday/cxs` JSON API (POST, `searchText: "India"`, paged).
Transport is `curl_cffi` with Chrome impersonation. Boards from the registry; outer
`ThreadPoolExecutor(WORKDAY_FETCH_WORKERS=24)`, one board per thread.

- **Thread-local curl_cffi sessions:** curl_cffi sessions are **not thread-safe**, so each pool
  thread gets its own via `threading.local()` (sharing one across threads was the original bug
  here).
- **Serial JD fetch with jitter:** after India+tech filtering, the short surviving list gets JD
  detail GETs run **serially on the caller's own thread and session** (`0.3–1.0s` jitter) —
  deliberately *not* a nested pool. All detail GETs hit the same throttling host, so serial +
  jitter is gentler; cross-board concurrency is the outer pool's job. Dates come from the
  listing's "Posted N Days Ago" via `parse_relative_date`.

### JobSpy ([`adapters/jobspy.py`](../src/adapters/jobspy.py))

The T1 volume tier. Indeed India works without proxies; LinkedIn/Naukri are added only when
`JOBSPY_PROXIES` is set (residential proxies unlock LinkedIn's rate-limit and Naukri's
recaptcha). Uses the `jobspy` library (lazy-imported; returns a pandas DataFrame), iterating the
8 tech category seed terms × India locations. `_pub` is pandas-aware (handles NaN,
`Timestamp`, ISO, `date`) → real datetime or `None`.

### Naukri & Wellfound (headed browsers)

Both need a **headed** stealth browser (`patchright`, a stealth Playwright), because plain HTTP
is blocked (Naukri: Akamai "Access Denied"; Wellfound: DataDome). Run under **xvfb** on the
server; `NAUKRI_HEADLESS` must stay `0`. Naukri intercepts the `jobapi/v3/search` XHR JSON (no
DOM scraping, no captcha solver) and dates via the "Posted N Days Ago" footer; Wellfound reads
`/role/l/{role}/india` SEO pages, walks the `__NEXT_DATA__` Apollo state, and dates from the
`liveStartAt` epoch. Both are OFF by default.

### Niche ([`adapters/niche.py`](../src/adapters/niche.py))

Unstop (public JSON), Cutshort (Next.js `__NEXT_DATA__` blob), Internshala (server-rendered
HTML, iterated per tech-category slug). India-native, HTTP-only (one shared curl_cffi session,
no browser/proxy). `_pub` tries ISO then relative-date, else `None`.

---

## Design decisions & rationale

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
  spent only on postings that already passed India+tech, and paced serially with jitter against
  the same host — precisely to avoid the N+1 blowup and IP throttling.
- **Word-bounded regex, never substring.** `is_india`, `classify_category`, and the intern/
  fresher patterns are all boundary-anchored (the airport-code removal above is the canonical
  example). An agent must not relax these to substring matches.
