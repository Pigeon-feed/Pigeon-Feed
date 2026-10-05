# Platform candidates: measured, not built yet

A record of job platforms that were measured against live sites and are **not** in the feed.
The point of this page is to keep the measurements, so the same probing is not repeated and a
later build starts from facts.

Read [sources and adapters](./sources-and-adapters.md#adding-an-ats-platform) for what a new
platform must provide, and the [source hardening checklist](./source-hardening-checklist.md)
before hardening one.

A platform that is built is documented in
[sources and adapters](./sources-and-adapters.md), not here.

---

## SAP SuccessFactors — deferred (measured 2026-10-03)

**Status:** production adapter not built. PR #36 had a fetcher (`sf`); it was not ported.
SuccessFactors gets its own branch. The offline inventory and validator are built: on 2026-10-05
they held 1,284 candidate hosts and positively identified 464 live boards plus 35 valid empty
boards. Another 277 were transport/no-verdict results, 28 were blocked, and 480 failed the
body-level SuccessFactors predicate. Of the live boards, 69 exposed a trustworthy exact India
count, totalling 1,428 jobs; absence of an exact count is not recorded as zero.

**Decided (founder, 2026-10-03):** when the adapter is built, an India row may buy one job-page
request to learn its date, the rule Workday already uses. **Open:** how to read very large boards
(full walk, or newest-first with a stop).

**Why it is worth building.** India supply measured on single sites: Wipro 4,339 jobs,
EY 2,227, TE Connectivity 187, ZF 46, Volvo Group 33, Atos 33. HCLTech has 14,272 jobs in total.

**The main finding: it is two products.** A career site is on the customer's own domain
(`careers.wipro.com`, `jobs.bayer.com`), and it is one of two generations. They share nothing
that a fetcher can use.

| | Classic sites | New-generation ("unify") sites |
|---|---|---|
| Seen on | Bayer, EY, Atos, ZF, Swiss Re, Volvo Group, Vestas, Schaeffler, Boehringer, RWE | Wipro, HCLTech, TE Connectivity, Colgate, SAP, Standard Chartered, Danfoss |
| How to tell | `/search/` returns rows (`tr.data-row`) or tiles (`li.job-tile`) in the HTML | `/search/` returns a page with `unify` markers and **no rows**; data comes from the API |
| Listing | `GET /search/?q=&locationsearch=India&sortColumn=referencedate&sortDirection=desc&startrow=N` | `POST /services/recruiting/v1/jobs` with a JSON body (`locale`, `pageNumber`, `sortBy`, `keywords`, `location`, ...) |
| Total | `Results 1 – 25 of 2227` in `span.paginationLabel` | `totalJobs` |
| Page size | Fixed per site: 10, 15, 25 or 33. No parameter raises it. | Fixed at 10. No parameter raises it. |
| Sort | `sortColumn=referencedate` (newest first) | `sortBy: "date"` works; the default order is not by date |
| Location | A `colLocation` cell on all 7 table sites (`Chennai, TN, IN, 600116`); tile sites show a city or `City, India, State` | `jobLocationShort` list with ISO-3 codes (`Bengaluru, IND-29, IND, 560035`), sometimes `jobLocationCountry` |
| Date in the list | `colDate` on 3 of 9 sites only, in the site's locale (`Oct 2, 2026`, `2 Oct 2026`, `30 Sept 2026`) | `unifiedStandardStart` on every row (`9/29/26`: month/day/year, no time) |
| Date on the job page | `itemprop="datePosted"` on 8 of 9 (`Fri Oct 02 02:01:00 UTC 2026`); Bayer has none | Not found: no microdata and no JSON-LD on a Wipro job page |
| Description | In the job page (`itemprop="description"`), 3–13k characters | In the job page HTML; no JSON detail endpoint was found |
| India scope | `locationsearch=India`. A full walk of 6 sites returned only India rows. `locationsearch=Indiana` returns Indiana rows, so it is a location search and not a substring of "India". | `location: "India"` works on Wipro, TE and Colgate. On **HCLTech it returns 0**: the location is in custom fields (`custCountryRegion`, `custprimecity`), and only `keywords` reaches it. |
| Conditional requests | No `ETag`, no `Last-Modified`; `If-None-Match` / `If-Modified-Since` get a full 200 (9 sites) | No `ETag` |

**Other surfaces on classic sites, and why they are not enough.**

- `GET /services/rss/job/?locale=en_US&keywords=(India)`: title with the location in brackets,
  an exact `pubDate` and the full description, on all 9 sites. But it returns the 20 newest
  items only, `startrow` is ignored, and `keywords` is a full-text search (a French and a
  Polish job were in the "India" feed). It cannot list a board.
- `GET /googlefeed.xml` (on Bayer also `/sitemap.xml`): every job with its description, location
  and employer. No posting date (`g:expiration_date` is the same value on every item), and it is
  one unpaged file: 10.8 MB and about 40 s for Bayer's 653 jobs.

**Traps measured.**

- The PR's fetcher reads `/tile-search-results/`. On a new-generation site that answers 200
  with no tiles, so the site looks like a healthy empty board. On `jobs.sap.com` it now
  answers 404.
- The tile shows what the customer's theme shows. On Bayer the tile has only the title, while
  the table view of the same search has the location and the date.
- Multi-location jobs show the first location and `+1 more…`. On Vestas 3 of 13 India rows
  show a Polish, Danish or Philippine first location. A text check on the cell would drop them.
- Job-page address microdata is not reliable: Boehringer has `addressRegion="Indi"` and
  `addressCountry="We"`. On Vestas the `title` microdata is a JavaScript template string.
- One Bayer row reads `Manila, National Capital, IN`: the employer's own country code is wrong.
- `jobs.sap.com` redirects the API to a locale path (`/en/services/recruiting/v1/jobs/`).

**Discovery.** There is no vendor host to enumerate. The original 16 sites came from probing 56
guessed hosts (`jobs.{company}.com`, `careers.{company}.com`). The local board inventory now
combines independent public host evidence and uses `tools/successfactors_validate.py` to accept
either generation without mistaking a generic page, a blocked response, or a failed request for
an empty board. This discovery/validation work remains offline and does not enable production.

**Size of a full read.** EY: 2,227 India rows at 25 per page is 90 pages of about 210 KB.
Wipro: 4,339 India rows at 10 per page is 434 pages of about 12 KB.
