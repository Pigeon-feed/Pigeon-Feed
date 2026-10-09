# Source hardening checklist

How to take a job source from "it returns rows" to "it can be trusted in production".

This is the method used on **Indeed** (2026-08-05), written down so LinkedIn, Naukri and every
later source do not have to rediscover it. Every rule here cost a live bug to learn. The
measurements behind each one are in `docs/archive/jobspy-adapter-design.md` §3, §6.10–6.12.

A source is **not** done when it returns jobs. It is done when you can answer, with numbers:
*are we getting everything, is each field right, and can we tell a failure from an empty day?*

---

## The method, before the checklist

**Harvest once, keep everything, analyse offline.**

```
1. run the FULL matrix against the source, saving every raw field to JSONL
2. add probe queries deliberately OUTSIDE the matrix
3. score coverage / fields / parsing from the file, not from live calls
```

Three reasons this matters:

- **One harvest, many questions.** Coverage, field completeness, date semantics, location shape,
  experience, categorisation — all answered from the same file. Re-running live for each is slow
  and gets you rate-limited.
- **Percentages, not impressions.** "Looks fine" hid a 96.9% failure on Indeed's location field.
- **It is re-runnable.** Change a parser, re-score the same 2,879 jobs, see the exact delta.

**Read the raw payload, not the library's model.** This is the single highest-value habit. On
Indeed, python-jobspy requested `datePublished` (epoch millis), `dateOnIndeed` and
`location.formatted.long`, then discarded all three — destroying the clock and replacing
"Bengaluru, Karnataka" with "KA, IN". Two of the worst defects were the *same* bug: trusting the
wrapper's output instead of what the board actually sent. Patch the library's parse function,
capture one raw record, print its keys.

---

## 1. Failure detection — do this first

Everything else assumes you can tell a failure from a quiet day. Until then, all other numbers
are unverified.

- [ ] **Enumerate what "zero rows" can mean.** On Indeed there were four: real empty, refused
      (`blocked`), unreachable (`proxy_error`), shape changed (`broken`). They need opposite
      responses — wait / change IP / fix the phone / fix the code.
- [ ] **Verify each verdict against the live board**, not a mock. Naukri's 406 was confirmed 6/6.
- [ ] **Do not rely on the library raising.** jobspy returns an empty DataFrame and raises nothing
      for a block *and* for a dead proxy.
- [ ] **Do not rely on the library logging either.** Measured: for one transport failure jobspy
      logged nothing at all on its own logger. Watch the layer underneath — `urllib3.connectionpool`
      logs every retry with the real cause.
- [ ] **Attribute log records to the right query.** `scrape_jobs` runs each site in its own
      `ThreadPoolExecutor`, so records never carry the calling thread's id. Filtering by thread
      dropped *every* record and turned a dead proxy into a healthy `empty`. Attribute by
      something in the payload — the search term in the request URL.
- [ ] **Make detection immune to log configuration.** Raising a logger's level, or a stray
      `logging.disable()`, must not turn a block into an `empty`. Force the level inside the
      capture and restore it after.
- [ ] **Confirm the failure path end to end**, not just the verdict: does a dead proxy actually
      get benched, fail over, and degrade? The verdict being right is not enough — one wrong
      verdict inverted the entire chain and had the pool recording a dead phone as 12 successes.

**Test to write:** a fake that returns rows *and* logs a refusal, asserting the rows are
discarded. A partial page during a refusal is not trustworthy.

**Decide what an OVERLOADED status code means, and write down why.** Naukri returns `406` both for
"this IP has been asked too much" (the common case) and for "your token is structurally wrong"
(what a rotated key would do). Those want opposite verdicts and a single response cannot tell them
apart. This client very nearly shipped mapping 406 to BROKEN, reasoning that with per-request
minting a rejected token must mean our code is wrong -- which would have raised a false
scraper-broken alert on the first busy day and trained us to ignore that alert. The measurement
settled it: the throttled IP still returned 200 twice in ~45 attempts, and a structurally invalid
token cannot succeed intermittently. So 406 is BLOCKED, the reason string names the alternative,
and the case it gives up on (a rotation fails on EVERY proxy at once and never recovers) is
recorded in known-issues rather than re-guessed on every request.

**Do not believe the error message. Find the smallest request that works.**
Naukri answered `{"message":"recaptcha required","statusCode":406}` to every HTTP client from
every IP, 6/6 -- which was written down as "needs a browser to pass a captcha" and cost a headed
Chromium, an xvfb display and a plan for a second server. There was no captcha. The endpoint
gated on ONE header.

The probe that found it took ten minutes, and its shape generalises:

- [ ] **Change ONE thing per request** and record the status. The first variant that flips the
      answer names the cause. Headers, then TLS impersonation, then cookies, then each header
      removed individually.
- [ ] **Break the request on purpose.** Dropping `appid` entirely returned `400 "Please provide
      the valid App Id"`, and that 400 is what proved the request reached the application layer
      intact -- so the 406 was a policy decision on one field, not a fingerprint block. A
      different error code is information; keep trying to change WHICH error you get.
- [ ] **Capture what the working client sends.** If a browser works, intercept its request and
      replay it from plain HTTP, then strip it down. Naukri's browser request kept working with no
      cookies, no TLS impersonation, no `clientid`, no `gid` and no referer.
- [ ] **Read the page's own JS before assuming a token is opaque.** The generator was four lines
      in a webpack chunk: `base64(RSA_PKCS1v15("v0|" + Date.now() + "|121_srp"))` against a
      512-bit public key shipped in the bundle. Search the chunks for the header name, follow the
      module ids, read the constants. A token you can compute beats a browser you cannot afford.
- [ ] **A hardcoded credential inside a library is a BUG, not a fact about the board.** jobspy
      ships a captured token from 2024. Every "this board is unreachable" conclusion drawn from
      that library was really a conclusion about a stale constant.

**Raise a TYPE, do not match a phrase.** LinkedIn's client first decided "was this transport?"
by matching substrings, and it failed on the very first run through a real phone: curl_cffi says
`Timeout: Failed to perform, curl: (28) Failed to connect to ...`, and not one marker — all
written from `requests` wording — appeared in it. A dead phone was reported BROKEN, which raised
a false scraper-broken alert and made the pool record it as `ok`, so it was never benched. Wrap
the transport call and raise your own exception type; keep the phrase list only as a second net
for injected clients.

---

## 2. Coverage — measure saturation, not volume

No board tells you its true total, so absolute coverage is unknowable. **Marginal yield is
knowable**, and it answers the only question that matters: *is there more still to find?*

- [ ] **Probe outside the matrix.** Run tech terms you deliberately do *not* search for. On Indeed
      18 such queries found 240 jobs the entire 348-query matrix had missed — **32% marginal**.
- [ ] **Test the near-synonyms you expect to be redundant.** They usually are not:
      `software engineer` → `backend developer` was 58% new on Indeed and **88% new on LinkedIn**.
      Nothing was redundant, so nothing could be trimmed to "save" requests.
- [ ] **Check per-term exclusive yield** — how many jobs *only* that term found. Weak terms are
      per-board: `sde` returned 4 jobs and 0 new on Indeed.
- [ ] **Check per-city marginal.** Bengaluru contributed 344 jobs the country-wide query never
      returned.
- [ ] **Stop when the marginal rate collapses**, not at a target count. That is what showed the
      niche tier *was* saturated (13 slugs → zero new listings) and JobSpy is not (58–98%).
- [ ] **First check what the board does with a term it does not understand.** This decides whether
      marginal yield means anything at all. LinkedIn answers an unknown term with *broader
      results*, not with nothing: `"zzqqxx nonsense role"` returned 10 real cards. So on that
      board a high marginal rate can simply be the board changing the subject.
- [ ] **Rank candidate terms on KEPT-new jobs, not on raw marginal.** Measured on LinkedIn:
      `kotlin developer` looked busy and returned 0 new; `release engineer` returned 11 new of
      which almost none were about releases; `golang developer` scored badly on word-overlap yet
      13 of its 13 new jobs survived the classifier. Only the last one is worth adding.

**Watch for a probe term that is already in the matrix.** One duplicate (`erp consultant`) made
its own results from other cities look like 79 newly-discovered jobs, and inflated the headline
marginal rate until it was caught.

**Watch for vocabulary blind spots.** Indeed's biggest hole was enterprise/consulting —
`erp consultant` 80% new, `sap consultant` 60%. Large Indian employers hire heavily there and no
role-word query reached them.

**In production**, `listing_targets.total_new` per target is the same measurement, continuously.

---

## 2a. Coverage, part two — measure the SHARE you hold, not just the marginal

Marginal yield answers *"does adding a term help?"*. It never answers *"what fraction do we
have?"*, and only the second one can be told to a user. LinkedIn 2026-08-08 sat at **62%** while
every marginal number still looked healthy.

**Use an independent sample.** Find a way to list the board's jobs that does not use your query
vocabulary at all, then measure the overlap:

```
S        = independent sample of the board          (your terms not involved)
tech_S   = the rows of S your classifier would keep
M        = what your matrix finds, SAME slice, SAME window, SAME run
COVERAGE = |tech_S AND M| / |tech_S|
```

- [ ] **Find the vocabulary-free listing.** LinkedIn's guest search accepts NO keyword and then
      returns its own date-ranked feed. Most boards have an equivalent — an empty search, a
      browse-by-date page, a sitemap.
- [ ] **Match on the board's own ID, never on the title.** A first attempt matched by title text
      and "found on page 1" turned out to be a *different* job with the same name, which made a
      depth-versus-vocabulary diagnosis meaningless.
- [ ] **Compare like with like.** Production runs every term at every city, so measure ONE city
      on both sides. A country-level matrix against a country-level feed read 13.3%; the same
      board measured per-city read 62%.
- [ ] **Expect the free feed to be dirty.** LinkedIn's carries articles, ads and courses, and a
      TITLE classifier happily keeps "Instagram Stories vs. Feed" as tech. 11 of 45 "tech" rows
      were not jobs. A city-scoped feed was 35–38% tech; the country one was 11%.
- [ ] **Report a confidence interval.** 61/72 is 84.7% with a 95% CI of 76–93%. Quote the range.
- [ ] **A coverage miss is often a CLASSIFIER bug, not a fetch bug.** Naukri measured 182/190 =
      95.8%, and all 8 "misses" turned out to be jobs our own classifier had wrongly called tech
      -- "Assistant Highway Engineer", "Graduate Engineer" at a construction firm, "Inside B2B
      Sales Executive". Of the real tech jobs we had found 182 of 182. Always read the misses
      before spending a single request on widening the matrix: the fix may be in the rules.
- [ ] **When you tighten a SHARED rule, diff it over real stored rows first.** The classifier is
      used by every source, and Indeed's behaviour is not to be disturbed. Snapshot how every
      stored job classifies, make the change, re-classify, and print every row that MOVED --
      then read them. 11 of 4,601 moved, all correct drops, none newly kept, none re-bucketed.
      Pair it with a must-survive list of real tech titles containing the risky words, because a
      drop rule that removes a real job is worse than the leak it fixes.
- [ ] **Check WHERE in the function your rule lands.** A veto added to the general non-tech list
      still lost to a category-bucket match that runs earlier, so "HVAC Application Engineer"
      stayed. A rule that must always win needs its own check ahead of the bucket step -- and
      then it may only hold words with no dual meaning at all.
- [ ] **Read the MISSES, not the percentage.** They name the vocabulary you lack, and they
      cluster. LinkedIn's were two families: enterprise product ECOSYSTEMS (SAP/Oracle/Workday/
      Shopify are module markets, not one job each) and MANAGER-level titles.

**Check whether the board will answer the coverage question for you.** Before building a
vocabulary, look for a filter on the board's OWN taxonomy -- a department, a function, an
industry. Naukri exposes `functionAreaIdGid`, set by the employer at posting time, so asking for
"all fresh jobs in the four tech departments" is coverage by CONSTRUCTION rather than by guessing
titles. Measured against the keyword path over one 3h window: 178 tech jobs in **3 requests**
against 249 in **146**.

It will not be sufficient, and that has to be measured too rather than hoped. Reading the true
`functionalArea` of 180 keyword-found tech jobs, only **75%** carried one of the four tech
departments; the rest sat in `Other` (the employer never classified it -- "Java Full Stack
Developer", "AWS Data Engineer") or under `Consulting -> IT Consulting` (every SAP role). The
`Other` bucket is unreachable by any filter, which is what the keyword matrix is for. Run both
and measure the UNION.

**Two samples are enough to estimate what you are missing.** With no third independent feed,
capture-recapture on the two paths gives a floor: `N ~ (n1 * n2) / overlap`. Naukri's union came
to ~99% of that estimate. Quote it as a floor, not a point estimate -- the paths are not fully
independent, since both under-sample a job that is badly titled AND badly classified.

**Prove a city split is needed before paying for it.** The location list buys DEPTH on a board
that returns few rows per query: LinkedIn hands back 15, so the country query cannot reach the
city jobs below the cut. That reasoning does not transfer. Naukri returns 100 rows and pages
cleanly by freshness, and its India-wide feed already contained **217 of 217** of every city's
fresh jobs across 3 terms x 6 cities. Dropping 11 of 12 locations cost nothing and took the
proxied matrix from 3,516 targets to 1,899 -- the difference between a 3h sweep that fits and one
that does not. Test it with set overlap on the board's own ids; do not assume either way.

**A board's "everything" feed may not be sorted.** Naukri's keyword-less, filter-less feed looks
like the perfect independent sample and is not: its pages jump 2.4h to 0.24h to 21.7h to 0.7h and
repeat 102 rows in 1,200. The SAME sort parameter is strictly monotonic once a keyword or a filter
is applied. Read the timestamps per page and check monotonicity before trusting any feed as an
ingestion path or as a baseline -- a coverage figure built on that feed had to be thrown away.

**Mine your own classifier for candidates.** `CATEGORY_RULES` is a map of how jobs are really
titled, built by reading real titles — and the search matrix is usually far narrower. On
LinkedIn, **132 multi-word rule vocabularies had no query of their own**, including `software
developer`, one of India's most common titles, when only `software engineer` was ever searched.
That asymmetry is a coverage hole with a ready-made candidate list.

**THE STALENESS TRAP — this one produced a confidently wrong answer.** Score candidates against
a baseline fetched **in the same run**. A first probe scored against a 20-hour-old harvest, so
everything posted since counted as "new" by construction and **134 of 135 terms "passed"**. A
measurement that cannot fail anything is not a measurement. Redone with a same-run baseline:
70 add / 41 marginal / 21 skip — and the skips (`node developer`, `back end`, `mean stack`,
`deep learning`, `red team`) are what make the adds credible.

---

## 3. Fields — what the source actually gives

- [ ] **Tabulate completeness for every field** over the harvest, not a sample.
- [ ] **Record which fields are always empty.** Indeed returns `experience_range`, `job_level`,
      `skills` and salary as empty on **2,879/2,879** jobs. Knowing a field is never populated
      stops you building on it.
- [ ] **Check the raw payload for fields the library drops** (see the method above).
- [ ] **Note the fallbacks.** Indeed's description is 100% populated, which is what makes the
      missing experience recoverable.

---

## 4. Dates — precision *and* meaning

The most subtle area, and the one where a plausible-looking number does the most damage.

- [ ] **Is there a time, or only a date?** Check the raw value, not the library's rendering.
- [ ] **How precise is the time really?** Indeed's `datePublished` looks precise but **81.7% sit
      at exactly 05:00 UTC** — midnight US Eastern. Only **15.7%** are genuinely minute-level.
      Counting any non-midnight-UTC value as "precise" overstated this as 99.1%.
- [ ] **Find out if there are two dates, and what each means.** Indeed has `datePublished` (the
      employer's original posting) and `dateOnIndeed` (when it appeared or was **refreshed**).
      They differed on 286/328 jobs, median 0.4 days, max 532 days.
- [ ] **Store the ORIGINAL posting date.** A refresh timestamp lets any recycled listing
      masquerade as new, and dedup cannot catch it — each refresh is a genuinely new value.
      Coarse-but-correct beats precise-but-wrong.
- [ ] **Never stamp `now()` for an undated job.** It would jump the freshness gate and deliver as
      new.
- [ ] **Do not infer a time from the recency filter.** Tried and rejected on Indeed: an
      `hours_old=24` query returned rows dated up to nine days back, so `now - hours_old` is not a
      sound lower bound.

**Free consequence of storing the original date:** recycled listings keep their old date, so the
delivery age gate drops them with no extra rule — 11.5% of an Indeed tick.

---

## 5. Location — check the granularity, not just the presence

- [ ] **Measure what fraction resolves to a CITY.** Subscribers pick cities, not states. Indeed
      looked 100% populated while **96.9% carried no city at all** ("KA, IN").
- [ ] **Verify the raw payload before writing a workaround.** A query-city heuristic got Indeed to
      44.9%; the city was in `location.formatted.long` all along, worth 92.4%.
- [ ] **Check the India gate against the source's real shape.** `is_india("KA, IN")` was False —
      any source emitting that shape through the ATS/Workday gate would have lost every job.
- [ ] **Keep multi-city postings whole**, in the order the source named them.

---

## 6. Experience — check the encoding before blaming the regex

- [ ] **Measure title-only coverage first**, then title + description.
- [ ] **Extract from the FULL description before truncating.** Only 7.7% of Indeed's gap sat in
      the first 400 characters — the requirement is almost always in a Qualifications section far
      down the page.
- [ ] **Check how the text is encoded.** The biggest single win on Indeed was one `re.sub`:
      jobspy renders JDs as markdown, which escapes a hyphen as `\-`, landing exactly between the
      two numbers of a range, so `3\-5 years` matched nothing. **450 jobs**, +21 points.
- [ ] **Look for the source's own structured block.** Indeed writes
      `Experience: * WordPress: 3 years (Required)` — qualifier *after* the number, which every
      existing pattern missed.
- [ ] **Split the residual gap** into "the JD never says" versus "we failed to parse". Only the
      second is worth more work. Indeed: 88 jobs genuinely silent.
- [ ] **Do not read company boilerplate as a requirement.** "serving clients for 20 years" must
      stay unmatched — that is why a bare `N years` needs a qualifier. The qualifier rule is not
      enough on its own: `N+ years` walks straight past it, and live LinkedIn rows banded **25+
      years** for an "Android Developer" off *"With over 25 years as an engineering services
      provider"*. Check the match's OWN SENTENCE for company-context phrases, and name the
      company noun — "25 years as an engineering services **provider**" is the company, "5+ years
      as a Java **developer**" is the candidate.
- [ ] **A WRONG experience is worse than none.** Unknown makes a job match-all so everyone sees
      it; "25+ years" makes an entry-level role match only veterans, so the people it was written
      for never see it at all.
- [ ] **Decouple enrichment from the fetch tick.** If the experience needs a second request, a
      slow or benched proxy silently writes rows with no experience and nothing revisits them —
      the structured sources set `needs_enrichment=False`. Measured on identical code minutes
      apart: **85.0% banded on a healthy proxy, 65.3% when it was benched.** Mark the debt on the
      row and settle it with a later sweep, so freshness stays a property of the fetch and
      quality stops being a property of whether a phone was awake.
- [ ] **Map a board's seniority TIERS, never pass them through.** LinkedIn and SmartRecruiters
      publish the same seven labels, and `normalize_experience` matches none of "Associate",
      "Executive" or "Not Applicable" — each falls through to the raw string and reaches a
      subscriber as its own band.

---

## 7. Category — audit the drops, do not assume

A drop rate is only meaningful once you know *what* is being dropped.

- [ ] **Split every drop into: named non-tech role / generic business title / names a technology.**
      The third group is your blind spot. Indeed: 48.9% / 50.2% / **0.9%**. LinkedIn needed a
      **fourth** bucket — *other* engineering (mechanical, civil, VLSI) at 9.2%, which is a
      correct drop for a software feed and must not be counted against you.
- [ ] **Audit the audit heuristic before believing it.** The first LinkedIn pass used a regex
      matching a bare `engineer` and reported a 7.2% blind spot. It had swept in *Die Design
      Engineer*, *Aerostructures Design Engineer* and *Design engineer (BIW)* — mechanical roles
      the feed is right to drop. Read properly, the real figure was **1.4%**. A wrong audit sends
      you off to "fix" a classifier that was already correct.
- [ ] **Look for titles that name a RANK, a TIER or a PLATFORM rather than a role.** Category
      rules get built from role words (`engineer`, `developer`, `analyst`), so this whole shape
      falls through: `Chief Information Security Officer`, `SOC L2 Sentinel`, `SIEM Secops`,
      `Workday HCM Consulting`, `DBA Consultant`, `Sr Scrum lead`, `AS400_COBOL`.
- [ ] **A high drop rate is not automatically waste.** Keyword search on a general board is loose —
      "software engineer" returns account managers, and they arrive in the *same* API response, so
      filtering costs no extra request. A drop rate near zero would mean you were keeping them.
- [ ] **Check whether the drop came from the title or the description.** On Indeed, 80 real tech
      jobs were dropped by a single word in their JD — `Jr. Software Dev Engineer` on *compliance*,
      `PHP Developer` on *sales*.
- [ ] **Declare whether `extra` is structured or prose.** A short work-function or skills list is
      authoritative and may veto; 400 characters of free prose is not. Set `extra_is_prose` on the
      adapter — getting it wrong silently drops jobs.
- [ ] **Prose must not refile an informative title.** `Engineer III, Software` became QA because
      the JD mentioned testing. Wrong-but-kept in the biggest bucket beats confidently wrong.
- [ ] **Bucket keywords must NAME their domain.** They are matched *before* the non-tech veto, so a
      bare `support` captured "Customer Support Executive" and a bare `software` would capture
      "Software Sales Executive".
- [ ] **Keep technology names as a keep-signal**, read *after* the veto, so a sales role mentioning
      Oracle is already gone.

---

## 8. Sizing — make the pace tier mean what it says

- [ ] **Measure latency per call at the depth you will actually use.** Indeed is flat (~1.6s at
      any depth); LinkedIn is linear at ~0.55s per row. A single `results_per_query` was wrong for
      both at once.
- [ ] **Size the per-tick budget for the FASTEST tier a target can earn**, not the average. A
      producing target is promoted to `hot` (1h); at 12 Indeed targets/tick the queue was 47%
      oversubscribed against that, so `hot` was a lie and really meant 1.5h.
- [ ] **Check the tick's wall clock separately from the count.** One call to a dead phone took
      ~65s. Leave room, and fetch cheap/reliable work first so a sick dependency cannot starve it.
- [ ] **The recency filter is a safety margin, not the pace.** `hours_old` only has to comfortably
      exceed the sweep interval. Steady-state lag is set by how often you revisit a query.
- [ ] **Report the backlog** (`proxied_deferred`, `queue_active`) so "we are behind" is visible
      rather than inferred. Report the CLOCK and the BUDGET separately: `proxied_deferred` counts
      what the budget refused, `tick_timeboxed` what the wall clock refused, and raising a budget
      the clock is already capping changes nothing.
- [ ] **The pacer belongs with whatever the limit applies to.** This broke twice on the same
      source. LinkedIn rate-limits an IP, so the interval must be between requests leaving the
      PHONE — not between requests inside one target (two concurrent targets then emitted ~80
      req/min against a demonstrated-safe ~38) and not per sweep (the second-chance enrichment
      ran its own 37.5 req/min stream alongside the fetch tick's, through the same device).
- [ ] **Scope a BLOCK to the board, not the device.** A phone that cannot be reached cannot be
      reached by anyone, so a TRANSPORT error benches it everywhere. But "naukri.com refused this
      IP" says nothing about linkedin.com -- different hosts, different counters. Benching the
      device on a Naukri block took a phone away from LinkedIn for an hour over a problem
      LinkedIn did not have, and on two phones that is half of LinkedIn's capacity. Watch for the
      back door too: a per-board block must not accumulate toward the device-wide failure count.
- [ ] **Measure RECOVERY, not just the threshold.** Knowing where the wall is only helps if you
      can also come back from it, and a mobile IP cannot be rotated on demand -- it needs
      airplane mode on a phone somebody is using. Measured on Naukri over a 3-hour watch: a
      lightly used IP stayed clean, one that spent 400 requests in 20 minutes never stabilised
      (still alternating 200/406 at 3 hours), and one that spent ~2,000 was refused for the whole
      3 hours with no recovery. The block long outlives its cause -- so plan on losing that
      device for the day, not for a cooldown.
- [ ] **Prefer a voluntary ceiling to a recovery strategy.** When recovery is slow and the IP
      cannot be swapped, the useful engineering is never reaching the limit. Cap requests per
      phone per board per hour, sized from measured production volume with real headroom
      (Naukri: production ~41/h/phone, cap 300/h, trouble above ~1,200/h) -- so even a runaway
      matrix or a mis-set budget cannot burn a device.
- [ ] **Separate a BURST limit from a VOLUME limit -- pacing only fixes one.** LinkedIn refuses a
      burst: 10 back-to-back calls gave 2x 429, and 1.2s spacing was clean. Naukri does the
      opposite. 40 back-to-back requests with no pacing at all were clean, and 400 consecutive
      requests at 1.0s through one phone were clean -- but an IP that had made roughly 800
      requests over 40 minutes was then refused for at least 20 minutes, while two other IPs
      minting tokens from the same code in the same seconds kept returning 200. No pace value
      prevents that; only volume per IP does, which makes the proxy pool and the SIZE OF THE
      MATRIX the real controls. Measure both shapes before choosing a pace.
- [ ] **Count the request's OWN latency toward the gap.** Sleeping a flat pace *after* each call
      is wrong the moment the link is slow: at a 3.9s median it made every request cost 5.4s to
      satisfy a limit the link had already satisfied.
- [ ] **A tier the queue cannot serve is not meaningless — it is delayed.** Targets are served
      oldest-due first, so under oversubscription every one waits the same extra queue lag `L`:
      `hot` polls at `(1+L)` and `fast` at `(2+L)`, and the RATIO survives. Solve
      `H/(1+L) + F/(2+L) = capacity` rather than assuming `max(tier, sweep)`.

---

## 9. Metrics — measure against the right clock

- [ ] **Every reported number must be one you would defend to a user.** The first Indeed latency
      was `now - dateOnIndeed`: median 208 min. Measured honestly against the posting date over
      never-refreshed listings it was **358 min** — roughly twice.
- [ ] **Sample only cases where the metric is meaningful.** Lag is computed over listings never
      refreshed, where the two dates agree, so a repost cannot flatter it.
- [ ] **Label cold-start numbers as such.** With an empty cache every job in the window counts, so
      the median reflects the window width, not your speed.
- [ ] **A field that is set but never read is not instrumentation.** Delete it or use it. And a
      counter derived by SUBTRACTION will lie: `detail_deferred` was `len(need) - budget`, which
      only ever saw the budget cap and reported ZERO whenever the loop broke early — exactly when
      a phone dies, which is when it matters. Count what actually happened.
- [ ] **Separate the board's clock from yours.** `posted -> delivered` is the product number, and
      it is `poll interval` (worst-case detection) + `your pipeline`. Measure both: LinkedIn's own
      half was **2.9 minutes** while the run reported a 5.04h median, all of it cold start.
- [ ] **Validate the lag model instead of trusting a single run.** Re-poll a target and check
      every new job's age against the gap since its last poll. 89 of 89 came back younger, which
      is what makes "the interval IS the worst-case detection lag" a fact rather than a hope.

---

## 10. End to end, then production

- [ ] **Run the real path** (`tests/manual_tests/dev_run_once.py <source>`) through to the live bot.
      Confirm delivered/failed counts, category spread and experience spread.
- [ ] **Restrict the harness to one board** while working on it — three at once is unreadable.
- [ ] **Seed and interleave the queue** so a short run samples every board, and start from
      high-yield queries. Alphabetical order started Indeed at "android developer in Ahmedabad",
      which is genuinely near-empty and looks like a broken run.
- [ ] **Ship behind the switch.** Merge with `<SOURCE>_ENABLED=0`, then enable with
      `<SOURCE>_DELIVER=0` for a few days to get steady-state numbers before delivery.
- [ ] **State what remains unproven.** For Indeed: it has never blocked us, so its own `blocked`
      path has never fired; and nothing has run from the OCI box, where the IP is a datacenter
      address rather than residential.

---

## The recurring traps

Every one of these cost a live bug. They are not specific to Indeed.

| trap | how it shows up |
|---|---|
| **The library discards what the API sent** | date truncated to a day, city replaced by a state code |
| **Empty means four different things** | a block, a dead proxy and a quiet day look identical |
| **Detection built on logs is fragile** | wrong thread, raised level, or the library simply not logging |
| **A metric that flatters** | measuring against a refresh clock instead of the posting clock |
| **Evidence treated as interchangeable** | a structured skills field and free prose are not the same thing |
| **Config that reads as load-bearing but is dead** | `JOBSPY_REQUEST_TIMEOUT`, never read; `scrape_jobs` takes no timeout |
| **A tier the budget cannot serve** | `hot` means 1h only if the queue can poll everything hourly |
| **Adding terms silently resizes every OTHER board** | the matrix is shared, so five LinkedIn terms were 60 more Indeed targets and broke its hot tier |
| **A measurement that flatters because of its own window** | a 24h harvest reports a ~15h median age; only the MINIMUM means anything there |
| **A baseline captured at a different time** | scoring against a 20h-old harvest passed 134 of 135 candidate terms |
| **Matching records by title instead of by the board's id** | "found on page 1" was a different job with the same name |
| **A rate limit paced in the wrong place** | per-target and per-sweep pacers each ran their own stream through one phone |
| **Quality that depends on whether a proxy was awake** | 85% of jobs banded on a healthy phone, 65% on a benched one, same code |
| **Believing the error message** | `406 recaptcha required` was one stale header, and cost a browser, xvfb and a plan for a second server |
| **A library's hardcoded credential** | jobspy ships a token captured in 2024; "the board is unreachable" was a conclusion about that constant |
| **One status code meaning two opposite things** | 406 is throttling AND a bad token; BROKEN would have alerted falsely on every busy day |
| **Copying another board's location matrix** | 12 cities buys depth on a 15-row board and re-fetches known jobs on a 100-row one |
| **Trusting an unfiltered "everything" feed** | Naukri's keyword-less feed is not freshness sorted; the same sort is monotonic once filtered |
| **Benching a device for one board's opinion of it** | a Naukri 406 took the phone away from LinkedIn for an hour, halving its capacity for nothing |
| **Measuring a limit without measuring recovery** | the block outlived its burst by more than an hour, and a mobile IP cannot be rotated on demand |
| **A baseline feed too big for the board to sort** | a 13k city feed is monotonic; the same query country-wide (669k) is not |
| **`git add -A` in a shared worktree** | swept a parallel agent's observability work into a jobspy commit |

---

## Related

- `docs/archive/jobspy-adapter-design.md` — every measurement behind these rules
- `docs/niche-adapter.md` — the queue architecture this reuses
- `docs/archive/source-pacing-and-server-split.md` — tick sizing and the server-2 split
