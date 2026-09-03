# Platform candidates: what was investigated, and what came of it

A record of ATS/board platforms that were evaluated for ingestion, **including the ones that
were not built and why**. The rejections are the point of this page: without them the same
week of probing gets repeated, and "we should add Taleo" comes back every few months with no
memory of what happened last time.

Read [sources-and-adapters](./sources-and-adapters.md#adding-a-platform-which-shape-does-it-need)
first for the rule that decides what a platform costs to add, and
[source-hardening-checklist](./source-hardening-checklist.md) before hardening any of these.

All findings below are dated **2026-08-29** and were measured against live tenants from a
residential IP in India. A block is a property of a network as much as of a platform — re-check
before treating one as permanent.

---

## Built

| Platform | Code / kind | Date on listing? | Notes |
|---|---|---|---|
| **Oracle Recruiting Cloud** | `oracle` (own kind) | **yes**, 180/180 | Cleanest of the batch. 200 rows/req, offset paging, per-tenant India facet. Discovery: `tools/oracle_discover.py`. |
| **SuccessFactors** | `sf` (ATS fetcher) | no → detail | 49 jobs live, 100% dated, 84% with an experience band. |
| **iCIMS** | `ic` (ATS fetcher) | no → detail | Needs curl_cffi `chrome124`. Detail JSON-LD gives date + JD + location. |
| **Trakstar Hire** (RecruiterBox) | `tk` (ATS fetcher) | **never** | Best India density; corpus-only, never delivered. See below. |
| **HireBridge** | `hb` (ATS fetcher) | **never** | Numeric `cid` slug. Corpus-only. Needs a curl_cffi profile that is NOT `chrome124`. |

Details for each in [sources-and-adapters](./sources-and-adapters.md#per-platform-handling).

### The one that ships undeliverable: Trakstar Hire

Trakstar publishes no posting date on any public surface, so every row lands `published=None`
and the freshness gate never releases it. It was built anyway, deliberately: the tenants are
India tech companies we otherwise miss entirely (chargebee, browserstack, capillary, zeta,
darwinbox, exotel, icertis and toppr, across 9 live tenants audited), the postings are real live reqs, and the corpus and the dedup ledger both
benefit. It is declared in `ATS_DATELESS` so the 100% `no_date` deliverability reading has an
explanation on the dashboard instead of looking like a defect.

**If a date is ever found, this becomes a first-class source with no other work.** Places already
checked and ruled out: the openings list, the job page, JSON-LD (absent), a relative "N days ago"
string (absent), `sitemap.xml` (`<lastmod>` is a fixed `2017-03-07` on every job — not a posting
date, and using it would be a fake-date bug), and the legacy public API
(`api.recruiterbox.com` → 401, `app.recruiterbox.com/widget/{client_id}/openings/` → 400
"client id should be an integer", and no client id is exposed in the careers page).

### The one that was wrongly written off: HireBridge

**This page said HireBridge was IP-blocked. That was wrong**, and the way it was wrong is the
lesson worth keeping.

On 2026-08-29 every request to the candidate path returned a "Blocked — Sorry for the
inconvenience" page: from plain curl, from curl with full browser headers, forced to HTTP/1.1,
and from curl_cffi. The conclusion recorded here was "IP reputation or geo, not a TLS
fingerprint", on the reasoning that Chrome impersonation had not helped.

Only ONE impersonation profile had been tried: `chrome124` — because that is the profile iCIMS
*requires*, so it was the obvious thing to reach for. It is also the single profile HireBridge
refuses. Re-tested 2026-09-04 from the same machine and the same IP: `chrome124` gets the 12KB
block page, while `chrome120`, `firefox133`, `safari17_0` and `edge101` all get the real 48KB
careers page, in the same second.

**Check several fingerprints before calling a host blocked.** One profile failing says nothing
about the others, and here it cost a platform being written off for a week.

The platform itself is now built (`hb`): a numeric `cid` addresses one board, so it is
slug-shaped and joins the shared ATS adapter. Like Trakstar it publishes **no posting date on
any surface** — the listing and the job page were both checked for ISO, US-style, month-name and
relative dates, for date `<meta>` tags and for JSON-LD — so its rows are corpus-only and it is
declared in `ATS_DATELESS`. India presence is real but modest: one live tenant carried 14 India
postings (Mumbai, "Remote - India", Vadodara) out of 60.

---

## Not built

### Taleo — two products, neither reachable without session work

**Status: deprioritised on evidence.** Oracle is migrating this fleet to Oracle Recruiting
Cloud, which is now built — so the highest-value response to "we should add Taleo" is to run
ORC discovery and pick the tenants up on the other side of their migration.

Taleo is two incompatible products behind one name:

- **Taleo Enterprise** — `{zone}.taleo.net/careersection/...`. The zone is an assigned code, not
  a company name: every company-name host tried (`ibmglobal`, `chevron`, `wipro`, `tcs`, `dxc`,
  `infosys`, `cargill`, `cbre`, `cummins`, `mtb`, `kbr`, `pnc`, `ryder`, `exl`) was **NXDOMAIN**.
  A real zone was eventually found (`cu.taleo.net`). Its job list is rendered client-side: the
  server-rendered `jobsearch.ftl` contains no job rows at all. The list comes from
  `POST /careersection/rest/jobboard/searchjobs?lang=en&portal={code}`. The portal code IS
  extractable from the career-section HTML (`101430233` on that zone), but the documented request
  body returned `400 An Error Occurred in TEE` — the payload schema varies by Taleo version and
  the endpoint appears to want session state from the career section.
- **Taleo Business Edition** — `{pod}.tbe.taleo.net/{pod}NN/ats/careers/v2/searchResults?org=X&cws=N`.
  Hosts resolve and answer 200, but the page is a ~10 KB shell with no job rows.

So the cost is not one fetcher: it is reverse-engineering a session-bound POST API (a
Naukri-class project), and *then* a discovery problem where the identity is an unguessable
3-part coordinate — zone, career-section number, portal code — that no crawl enumerates.

**To pick this up:** start from `cu.taleo.net`, capture the browser's own `searchjobs` POST
(body + headers + cookies) from devtools, and work backwards from a request that actually
returns rows. Do not start from the published body schemas; the one in circulation 400s.

### micro1 — not a job board, nothing public to fetch

**Status: rejected. No adapter shape fits it.**

micro1 is a vetted AI-talent marketplace, not an ATS and not a public board. Three surfaces were
checked and all three are closed:

1. `micro1.ai/jobs` redirects to `/experts/opportunities`, a Webflow marketing page with **zero
   job listings** — no CMS collection items, no listing markup, nothing to parse. Opportunities
   are behind the candidate login at `talent.micro1.ai`.
2. The API (`prod-api.micro1.ai/api/v1`) is live and answers JSON — `/health` returns
   `{"status":"ok",...}` — but every public jobs path tried 404s (`/jobs`, `/job`, `/job/list`,
   `/jobs/public`, `/public/jobs`, `/opportunities`, `/opportunity`, `/job/search`, `/roles`,
   `/openings`, `/talent/jobs`, `/expert/opportunities`). Nothing in the site bundle names a
   jobs endpoint.
3. `micro1.ai/careers` is micro1 hiring for **itself**, and its roles are injected client-side
   from no ATS this repo can see — the page links to no Greenhouse/Lever/Ashby/Workable/
   SmartRecruiters/Breezy/Keka/Zoho/RecruiterBox/iCIMS board. The sitemap's 461 URLs contain no
   per-job page.

Every adapter in this repo is **fetch-only against a public surface**. micro1 has none, so
integrating it is not an engineering task — it needs an account with API access or a partner
agreement. If one is ever obtained, the shape it would take is a listing-queue source
(`listing_targets`), not an ATS board.

---

## A note on the shared User-Agent

Adding iCIMS surfaced that `src/sources/ats.py::UA` is malformed: it ends `Chrome/124`, and
Chrome never emits a bare major version. iCIMS parses the UA and answers `405` to it while
answering `200` to `Chrome/124.0.0.0` — same IP, same second, nothing else changed.

New fetchers use `UA_FULL`. The ten legacy fetchers were **left alone on purpose**: they work,
and swapping the UA under all of them at once is a change that should be made deliberately and
watched, not slipped in as a side effect of adding a platform. It is worth doing — a malformed
UA is itself a fingerprint — as its own change with its own rollback.
