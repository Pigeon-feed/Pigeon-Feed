# Board discovery

The feed doesn't hard-code which ATS boards to poll — it discovers them. Two **offline tools**
(run ~quarterly, from a laptop / Colab) fill the durable Mongo catalog (`ats_boards` /
`workday_boards`); the running server then picks up the changes automatically via the registry
reconcile (the tools stamp `registry_meta.<coll>_version`). See
[registry-and-scheduler](./registry-and-scheduler.md).

> **Goal: boards that yield India-relevant jobs — NOT 100% board coverage.** A board that never
> posts an India-eligible job costs nothing: the [dormant tier](./registry-and-scheduler.md#the-dormant-self-prune)
> retires it to a 7-day re-check and the `is_india` filter drops its jobs. Discovery aims for
> recall on the *useful* set; the registry prunes the rest.

---

## The two tools

| Tool | Covers | Environment | Status |
|---|---|---|---|
| [`tools/bigquery_import.py`](../tools/bigquery_import.py) | **6 global ATS** (Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Breezy) **+ Workday** | BigQuery (laptop/Colab) | queries validated; run quarterly |
| [`tools/cc_duckdb_import.py`](../tools/cc_duckdb_import.py) | **4 India-native ATS** (Zoho Recruit, Keka, greytHR, Zappyhire) | Common Crawl via DuckDB (Colab) | validated live |

Both default to **dry-run/preview**; `--execute` writes Mongo and stamps the version. Both use
`UpdateOne(..., upsert=True)` with `$setOnInsert` — **catalog upsert never deletes** (dead boards
are pruned by the registry, not the importers). Board `_id`: ATS = `"{code}:{slug}"`,
Workday = `"{tenant}/{site}"`.

### Why the split

- **BigQuery / HTTP Archive** crawls only the CrUX popular-sites list → excellent for
  high-traffic global companies + Workday (big enterprises) + the Lever unlock (~5,100 companies
  Common Crawl's bot is blocked from), but blind to low-traffic India-native SMBs.
- **Common Crawl** is a far broader web crawl → reaches the India-native tail HTTP Archive misses.

Neither is complete; together, plus quarterly re-runs, they converge on the useful set.

---

## BigQuery / HTTP Archive (`bigquery_import.py`)

Queries the public HTTP Archive BigQuery tables (`httparchive.crawl.requests`, `.pages` for the
CrUX `rank`), partition-pruned by `WHERE date = @crawl_date AND client = 'desktop'` (the biggest
cost lever). Per-platform `CASE ... url LIKE` classification + `COALESCE(REGEXP_EXTRACT(...))`
pulls the tenant slug; slugs are length-bounded (2–60) and filtered against an infra/path
stopword list (`embed`, `api`, `careers`, `assets`, …). Workday tenants come from a separate
`%.myworkdayjobs.com/%` scan extracting `host`/`tenant`/`site`.

**Sandbox mode (no billing).** It runs in a **BigQuery Sandbox** project with no billing account,
so it stores nothing in BigQuery (no GCS bucket — the one thing Sandbox blocks) and reads results
straight through the Python client. Every real query sets a hard `maximum_bytes_billed` ceiling
(`--max-gb`, default 500) so an over-budget query just *fails* instead of billing.

**Modes:** dry-run (default — prints estimated bytes scanned, writes nothing), `--sample N` (runs
for real, prints N rows, writes nothing), `--execute` (upserts Mongo; requires `--mongo-uri`),
`--list-dates` (lists recent crawl partitions, $0). One script does **both** ATS + Workday so a
quarterly run can't be half-forgotten.

The Mongo write (`_upsert`) `$set`s identity + `rank` + `source: "bigquery"` and `$setOnInsert`s
the discovered polling state (`has_india: false`, `is_active: true`, counts), then bumps
`registry_meta.{coll}_version` to `int(time.time())`.

---

## Common Crawl / DuckDB (`cc_duckdb_import.py`)

Discovers the 4 India-native ATS by querying Common Crawl's public columnar URL index **directly
with DuckDB** — reading only the Parquet byte-ranges that match, no AWS account, no 300 GB
download. It exploits the index's SURT sort so `url_host_registered_domain = 'keka.com'` prunes to
a handful of row-groups.

**Manifest, not an S3 glob.** The CC bucket forbids anonymous S3 LIST (403) but allows anonymous
GET, so the tool reads the published manifest (`cc-index-table.paths.gz`) and passes an **explicit
parquet file list** to `read_parquet([...])` over `https://data.commoncrawl.org` (DuckDB `httpfs`,
anonymous HTTPS). Runs in **Colab** (datacenter bandwidth — the work is network-bound).

`extract_slug` derives the tenant from the hostname, rejecting a large `_INFRA` subdomain
exclusion set (`www`, `app`, `api`, `careers`, mail/DNS/CDN/CI/staging infra, …) and validating
against `^[a-z0-9][a-z0-9-]{1,62}$`. Zappyhire is special-cased (its path-based board has a
`backend` segment to strip). `run(execute=False)` previews; `execute=True` requires `mongo_uri`
and upserts to `ats_boards` (`source: "commoncrawl"`), stamping `registry_meta.ats_boards_version`.

---

## Decisions embedded in the tools

- **No geo filter at discovery.** HTTP Archive / CC have no reliable per-company country signal.
  Grab every board; the job-level `is_india` filter decides relevance. This is how the feed keeps
  *both* foreign-remote-eligible roles and small Indian companies.
- **No rank/quality hard-filter.** Filtering by CrUX rank would drop the small Indian companies we
  want. `rank` is stored as a *signal only*; the India-yield + dormant tier do the real pruning.
- **Catalog upsert never deletes.** `$setOnInsert` preserves `has_india`/`is_active` on known
  boards; retirement is the registry's job (fetch-fail → deactivate; no-India → dormant).
- **BigQuery in Sandbox, quarterly.** ATS-platform churn is slow, so a quarterly refresh plus
  dormant re-checks keeps the catalog current without a billing account.

### Retired discovery approaches (do not revive)

| Approach | Why dropped |
|---|---|
| Certificate Transparency (crt.sh) wildcard subdomains | India-native ATS wildcard their subdomains (`*.keka.com`) → CT sees only platform infra, no tenants. |
| SecurityTrails passive DNS | No free tier anymore ($500/mo min). |
| Aggregator outbound-link harvesting | Fragile (anti-scraping, shifting HTML, only sees currently-posted boards). Kept only as a possible last-resort signal. |
| In-app Common-Crawl / OSS-repo enumeration | Moved **out** of the running server into these offline tools (`sources/ats.py` is now fetch-only). |

---

## Be honest about the HTTP-Archive ceiling

HTTP Archive crawls **homepages**, so it under-samples `/careers` subpages — which means the ATS
**board counts** it finds are far below the total-web vendor estimates. Two consequences worth
stating plainly:

- **Board count ≠ job volume.** A discovered board is a *candidate*, not a guaranteed stream of
  India jobs.
- **The India-native CC boards convert far better.** The India-native Common Crawl boards
  (Zoho/Keka/greytHR) yield India jobs at a much higher rate than the global, Breezy-heavy
  BigQuery boards. So a smaller India-native count can be worth more than a larger global count.

Real example (dev Mongo): a single CC run (`CC-MAIN-2026-25`) surfaced 161 net-new India-native
boards (Zoho 69, greytHR 59, Keka 33) — real companies HTTP Archive + CT both missed (disprz,
surveysparrow, adda247, zuddl, …). 161 is a floor, not a ceiling: unioning several monthly crawls
would grow the tenant count materially (a cheap backlog win).

---

## Feed-ingestion helpers (`utils/`)

Separate from ATS board discovery, [`utils/add_new_feed.py`](../utils/add_new_feed.py) and
[`utils/extract_alerts_from_html.py`](../utils/extract_alerts_from_html.py) populate the
`rss_feeds` collection (the [RSS path](./architecture.md#the-rss--enrichment-path)) — the former
adds feeds by URL, the latter parses a saved Google Alerts HTML page and auto-classifies each feed
by category + platform.
