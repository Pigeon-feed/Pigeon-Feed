# Board discovery

The feed doesn't hard-code which ATS boards to poll — it discovers them. A set of **offline
tools** in [`tools/`](../tools) fill the durable Mongo catalog (`ats_boards` / `workday_boards`);
the running server picks the changes up automatically via the registry reconcile (every tool
stamps `registry_meta.<coll>_version`). See [registry-and-scheduler](./registry-and-scheduler.md).

None of this runs on the server. `src/sources/ats.py` is fetch-only — it reads the catalog and
polls boards, nothing more.

Discovery evidence across supported and unsupported platforms is now retained first in the
[local board inventory](./board-inventory.md). Its discovery inputs are replaceable and
idempotent; only positively validated, supported boards are explicitly promoted to Mongo. The
older tools below remain valid discovery/validation inputs to that inventory.

> **Goal: every ATS board on every known platform, worldwide.** Discovery is deliberately
> **geo-blind**. India is a *downstream job-level filter*, not a discovery filter — foreign
> companies post India roles, and foreign users may be served later. (An earlier version of this
> page said the goal was "boards that yield India-relevant jobs, NOT 100% coverage"; that was a
> constraint adopted when discovery looked expensive, and it was never the product goal.)

Production polling remains limited to platforms with a built adapter. Unsupported-platform
candidates stay local until their value is measured and an adapter is deliberately added.

---

## The one rule that governs everything here

> **An HTTP 200 is not proof a board exists, and a non-200 is not proof it doesn't.**
> Only a positively-identified response *body* counts. Anything that never reached the origin
> (429, connection refused, timeout) gets **no verdict at all**.

This is not theoretical. It cost us five times:

| platform | the trap | what it would have cost |
|---|---|---|
| SmartRecruiters | returns `200 {"totalFound":0}` for a company that does not exist | 70,488 phantom boards in one run |
| Keka | serves a `200` careers shell for **any** subdomain | one phantom per candidate probed |
| Workable | abandoned trial accounts answer `200` with a well-formed body and a placeholder name (`/accounts/0101` → `{"name":"porcupine colors","jobs":[]}`) | 649 phantoms per 1,000 probes |

And twice in the opposite direction, where a non-answer was recorded as "not a board" — worse,
because the prober skips already-probed slugs, so the loss is permanent and silent:

| platform | false negatives | how it looked at the time |
|---|---|---|
| Workable | 905 | throttled (429) |
| Greenhouse | 152,219 | connections refused. A refused connection returns instantly, so the run *accelerated* to 500 req/s and reported "0 hits" — which reads exactly like a clean zero-yield result |

**A phantom board burns a poll slot forever and never returns a job.** Every predicate in
[`tools/ats_prober.py`](../tools/ats_prober.py) therefore fails **closed**, and each was pinned
against a known-real *and* a known-fake slug before shipping.

---

## The tools

| Tool | What it does |
|---|---|
| [`board_inventory.py`](../tools/board_inventory.py) | Stable local pipeline: ingest any discovery result, canonicalize and retain provenance, merge validation/measurements, compare platforms, snapshot to Git, and explicitly promote validated supported boards. |
| [`board_url_extract.py`](../tools/board_url_extract.py) | Shared ATS URL/fingerprint extractor for saved HTML, JavaScript, JSON, HAR, and job-link files, including strong custom-domain SuccessFactors evidence. |
| [`urlscan_discover.py`](../tools/urlscan_discover.py) | Bounded, checkpointed URLScan search/network discovery for embedded boards. Anonymous search recovers direct URLs; result traces require `URLSCAN_API_KEY`. |
| [`career_page_discover.py`](../tools/career_page_discover.py) | Bounded, robots-aware company-domain → career-page → ATS discovery. Accepts any ranked domain universe and checkpoints each domain. |
| [`successfactors_validate.py`](../tools/successfactors_validate.py) | Offline validator for both classic and `unify` SuccessFactors candidate hosts; emits validation CSV only and never writes Mongo. |
| [`builtwith_public_discover.py`](../tools/builtwith_public_discover.py) | Parses BuiltWith's free visible report sample or a browser-saved copy. It deliberately does not automate verification, login, pagination, or paid exports. |
| [`refresh_boards.py`](../tools/refresh_boards.py) | **The monthly entry point.** Runs every stage below in order. |
| [`cc_duckdb_import.py`](../tools/cc_duckdb_import.py) | Common Crawl columnar index → boards (writes directly) |
| [`wayback_import.py`](../tools/wayback_import.py) | Internet Archive CDX → candidate slugs |
| [`mention_harvest.py`](../tools/mention_harvest.py) | Hacker News "Who is hiring?" → candidate slugs |
| [`company_candidates.py`](../tools/company_candidates.py) | Wikidata / Tranco / SEC / CC web-graph → candidate names |
| [`ats_prober.py`](../tools/ats_prober.py) | Validates candidates against the live ATS API, upserts survivors, and retires dead boards. iCIMS (`ic`), Trakstar Hire (`tk`) and HireBridge (`hb`) are supported but not in the default sweep: pass `--platform ic`, `tk` or `hb`. |
| [`bigquery_import.py`](../tools/bigquery_import.py) | HTTP Archive → **Workday** (see the caveat below) |
| [`taleo_discover.py`](../tools/taleo_discover.py) | Internet Archive CDX → **Oracle Taleo Enterprise** `zone/section` pairs, each validated against its own section page and jobs API; one board per zone. Run by hand; not a `refresh_boards.py` stage, because neither half of the slug can be guessed. See [sources and adapters](./sources-and-adapters.md#oracle-taleo-enterprise-tl). |
| [`oracle_discover.py`](../tools/oracle_discover.py) | Internet Archive CDX → **Oracle Recruiting Cloud** hosts, each validated against its own API. Run by hand; not a `refresh_boards.py` stage, because an Oracle board is a host and not a slug. See [sources and adapters](./sources-and-adapters.md#oracle-recruiting-cloud-oc). |

Monthly refresh:

```
python tools/refresh_boards.py --target prod --execute --retire
```

Stages, ordered so each feeds the next: `cc → wayback → hn → probe → recheck`. Discovery stages
only ever produce **candidates**; `probe` is the only stage that writes new boards. Every stage is
resumable — completed crawls, CDX pages and probed slugs are all checkpointed.

All tools default to dry-run; `--execute` writes. `--target dev|prod` is **required** with
`--execute` (an early import silently used the prod URI by default and landed 161 boards in the
wrong database). Upserts use `$setOnInsert`, so a re-import never clobbers live polling state.
Board `_id`: ATS = `"{code}:{slug}"` (Oracle: `"oc:{host}"`), Workday = `"{tenant}/{site}"`.

---

## What each source is good at, measured

| source | yield | live rate | notes |
|---|---|---|---|
| **Wayback CDX** | gh 6,420 · bz 5,299 · sr 4,574 · zr 4,168 · as 3,524 · lv 2,433 | **50–63%** | best source found |
| **Common Crawl** | 9,033 from one crawl; +8,914 over three | — | broad, but see the two blind spots below |
| **Prober + company names** | gh 1,032 · as 1,111 · sr 812 · lv 695 | 1.5% | the only way to reach embedded boards |
| **HN mentions** | 2,474 candidates → 806 live | 33% | 99% overlap with what we already had |
| **Cross-platform transfer** | lv 87 · bz 54 | 0.8% | free, but companies use one ATS so overlap is small |

### Common Crawl's two blind spots

**Lever.** `jobs.lever.co/robots.txt` contains `User-agent: CCBot / Disallow: /`. Common Crawl
holds **zero** Lever URLs and always will — confirmed by three separate crawls returning 0. Lever
comes from Wayback and the prober only.

**Embedded boards.** A company that iframes its board into its own careers page produces no
crawlable `boards.greenhouse.io/acme` URL, so no crawler can see it. But the API serves it fine:
`boards-api.greenhouse.io/v1/boards/stripe` returns Stripe's jobs even though Stripe's board is
embedded on stripe.com. **The embed token and the standalone slug are the same string.**

Two things reach embedded boards. The prober, by asking the API directly. And Wayback's archived
**embed URLs** — `boards.greenhouse.io/embed/job_board?for=acme` — where the slug sits in the
*query string*, not the path. Those 33 CDX pages yielded **1,240 boards nothing else had found**.

---

## Why BigQuery is a Workday tool now

HTTP Archive crawls exactly **two pages per site** (root + one secondary) from CrUX's list of
popular **origins**. That single fact splits our platforms:

- **Path-based** (`boards.greenhouse.io/acme`) — every tenant shares one origin, so only that
  origin's root gets crawled. A board is seen only when a company's own site fires the embed
  request on one of its two crawled pages, and `/careers` is usually neither.
  **Measured: 92 Greenhouse boards. Wayback, same platform: 6,420.**
- **Subdomain-based** (`acme.wd1.myworkdayjobs.com`) — every tenant is its *own* origin, so CrUX
  lists it and HTTP Archive crawls it directly. **Measured: 1,237 Breezy, 176 Workday.**

Workday is also the platform where probing is worst: it throttles to ~2.5 req/s and cuts us off
within ~8k probes, and the **site** segment (`External`, `Careers`, `External_Careers`, …) has to
be guessed from a list, whereas HTTP Archive records the real one.

The whole flow runs in a browser plus one command — no gcloud, no ADC, no Python client:

```
python tools/bigquery_import.py --print-sql workday        # paste into the BigQuery console
python tools/bigquery_import.py --load-workday results.json --target prod --execute
```

---

## Catalog hygiene: a crawl proves a board *existed*

Only a probe proves it *exists*. A spot-audit of 15 random boards per platform:

```
prober-validated platforms   87–100% still live
wk  (100% Common Crawl)       53%
gt  (100% Common Crawl)       67%
```

The correlation is exact — the two platforms that audit badly are the only two whose boards were
never probe-validated. They aren't phantoms; `betfair`, `ryanair` and `neural-magic` are real
companies that closed their boards after the crawl saw them.

```
python tools/ats_prober.py --recheck --retire --platform gt --target prod --execute
```

A greytHR recheck found **52 dead of 115**, including `admin-help` and `api-docs` — infrastructure
subdomains that slipped through the infra filter and were never companies. Retiring sets
`is_active=0` with `retired_at`/`retired_reason`; it never deletes.

**Run a recheck when the platform is responsive, never during a throttle.** Slugs that get no
answer are not recorded, so a throttled recheck *under*-reports deaths rather than inventing them.

---

## How to measure what you're still missing

Capture-recapture — the method used to count fish without draining the lake. Take a sample the
catalog has **never seen**, probe it without writing, and see what share you already hold.

The sample must be genuinely independent. An early attempt compared the catalog against samples
that had already been upserted into it and reported 100% coverage, which was circular and
meaningless. A valid run used Greenhouse embed URLs — never harvested, and drawn on a different
axis (embedded boards) from how the catalog was built:

```
1,837 embed slugs sampled from 8 random CDX pages
  585 already in catalog
1,252 unseen  →  probed  →  339 live
live in sample: 924   of which held: 585  =  63.3% coverage
```

**That is the honest number: ~63% of live Greenhouse boards, not 97%.** A separate check of 60
recognisable companies showed 97% coverage — but recognisable brands are exactly what every
discovery method finds first. Both numbers are real; they measure different things. The boards we
miss look like `championnashhvac` and `cfdresearchcorporation`, not like Stripe.

---

## Retired approaches — do not revive

| Approach | Why |
|---|---|
| Certificate Transparency (crt.sh) | Platforms wildcard tenant subdomains (`*.keka.com`) → CT sees platform infra, never tenants |
| SecurityTrails passive DNS | No free tier ($500/mo minimum) |
| Google dorking | ~300 unique results per query regardless of the claimed count, and the `&num=100` parameter was removed in mid-2025, so reaching that cap now costs 30 page requests instead of 3. CAPTCHAs arrive long before useful volume |
| Crawling an ATS host's root | No tenant index exists — `job-boards.greenhouse.io/` links only to Greenhouse's own marketing pages. No platform publishes a `Sitemap:` directive either |
| Job aggregator APIs (Adzuna, Arbeitnow, RemoteOK) | They rewrite apply URLs through their own domain. Arbeitnow returned 1 "match" in 175, and it was *Leverkusen* matching "lever" |
| In-app enumeration | Moved out of the running server into these offline tools |

**Deferred, not dead** (tools exist in [`company_candidates.py`](../tools/company_candidates.py)):
full Tranco 1M, full Wikidata (871k companies), CC web-graph domain ranks. All measured at poor
yield per hour once supported-platform coverage passed ~60%. Two gotchas recorded for whoever
picks them up: Wikidata's `wdt:P31/wdt:P279*` is 5.6× slower than naming concrete types and deep
`OFFSET` times out entirely (partition by country × type instead); and the CC web-graph
`domain-vertices` file is sorted by reversed hostname — its head is `10.aaa` — so use
`domain-ranks` if you intend to truncate.

---

## Platforms not yet supported

Seen in the wild but **not** discoverable today, because there is no adapter in
`src/sources/ats.py` to read them. Do not add any of these to the prober before the adapter
exists — a board we can discover but not fetch is worse than one we never found, since it
consumes a poll slot and yields nothing.

| Platform | Seen at | Shape (verify when building) |
|---|---|---|
| **Darwinbox** | Delhivery, Wakefit, HealthifyMe | `{slug}.darwinbox.in` / `.com` — India enterprise; the most-repeated hit |
| **PeopleStrong** | Livspace | India enterprise |
| **Skillate** | Livspace | India |
| **Recruitee** | Livspace | `{slug}.recruitee.com` — verified clean 200/404 on `/api/offers/` |
| **SAP SuccessFactors** | Wipro, EY, HCLTech | Measured 2026-10-03, deferred: two different products on customer domains. See [platform candidates](./platform-candidates.md). |
| Personio | (global) | `{slug}.jobs.personio.de` — verified 307 for a fake tenant; large in DE/EU |
| Teamtailor | — | `{slug}.teamtailor.com` — fake *and* real both return an HTML shell; **needs a real predicate** |
| BambooHR | — | `{slug}.bamboohr.com/careers/list` 302s to `www` for real *and* fake — **endpoint wrong, needs research** |
| Freshteam, HROne, Jobvite, Cornerstone, Avature, Phenom, Eightfold, JazzHR | — | not investigated |

**India coverage is a platform gap, not a discovery gap.** Of 30 Indian startups checked, only 4
were reachable (3 on Keka, 1 on SmartRecruiters); 25 were on no platform we support. By contrast
we hold 31 of 32 recognisable global companies that use one of our 11. Adding one India-native
adapter would move India coverage further than any additional discovery work.

---

## Feed-ingestion helpers

Separate from ATS discovery, [`tools/add_new_feed.py`](../tools/add_new_feed.py) and
[`tools/extract_alerts_from_html.py`](../tools/extract_alerts_from_html.py) populate the
`rss_feeds` collection (the [RSS path](./architecture.md#the-rss--enrichment-path)) — the former
adds feeds by URL, the latter parses a saved Google Alerts HTML page and auto-classifies each feed
by category and platform. These lived in `utils/` until 2026-08-02; they are operator scripts like
everything else in `tools/`, so they now live there.
