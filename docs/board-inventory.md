# Local board inventory

The board inventory is the stable boundary between changing discovery methods and the production
catalog. It is an **offline laptop tool**, not a feed service, scheduler, or runtime dependency.

```text
BuiltWith / datasets / DNS / crawls / job links / future methods
                              |
                              v
                    local candidate inventory
                              |
                 canonicalize + retain provenance
                              |
                     live validation evidence
                              |
                 platform supply/cost comparison
                              |
               explicit dry-run -> Mongo promotion
```

## Storage and Git

The working database is `data/board_inventory.duckdb`. It is ignored because DuckDB is a binary
database: Git cannot show row-level changes, merges are unsafe, and every update retains another
full blob in repository history.

The durable inventory in Git is `tools/board_inventory_data/`. `snapshot` writes deterministic
CSV shards split by platform and discovery method; `restore` reconstructs an identical working
DuckDB after a clone. This preserves the data on GitHub without Git LFS, a database server, or an
opaque binary history.

```text
python tools/board_inventory.py restore
python tools/board_inventory.py summary
```

If the local DuckDB does not exist, normal commands automatically restore the tracked snapshot.

### Current snapshot (2026-10-05)

The tracked inventory contains 118,742 canonical candidate boards from 259,277 provenance
observations across 16 discovery methods. These are not all production-ready boards: the counts
deliberately include unsupported platforms, stale evidence, and candidates awaiting validation.

The exhaustive Wikidata company-page pass checked 6,932 unique domains and 34,660 bounded pages.
Its 485 positive findings collapsed to 398 distinct board URLs and added 127 boards that no
earlier method had found. The SuccessFactors slice contains 1,284 candidates: 464 live, 35 valid
but empty, 277 no-verdict, 28 blocked, and 480 rejected. Sixty-nine boards expose a trustworthy
exact India count, totalling 1,428 jobs.

## A discovery method is just an input

A method may run once (a static public dataset), periodically (BuiltWith export), or whenever it
is useful (a new DNS or search technique). Every import names the method and a source revision.
For a remote input, an already completed method + URL + revision is skipped **before any network
request**; `--force` is the explicit override. Local inputs are checksummed, so re-importing the
same method, revision, and bytes is a no-op. A changed export or new revision is accepted and adds
evidence without duplicating the canonical board.

Accepted inputs are CSV, JSONL/NDJSON, JSON, and text. CSV/JSON rows auto-detect common column
names (`canonical_url`, `board_url`, `url`; `ats_platform`, `platform`, `ats`), or the columns can
be supplied explicitly. Slug-only datasets use `--slug-column`; the URL is built from that row's
platform.

```text
# A downloaded BuiltWith export
python tools/board_inventory.py ingest C:\Downloads\successfactors.csv \
  --method builtwith --source-version 2026-10-05 \
  --url-column Website --default-platform SuccessFactors

# A public static dataset (network access requires the explicit latch)
python tools/board_inventory.py ingest-url \
  https://huggingface.co/datasets/latmay/ats-career-page-urls/resolve/main/ats_career_page_urls.csv \
  --method latmay_huggingface --source-version v1.1 \
  --license CC-BY-4.0 --execute

# Existing tools' {platform_code: [slug, ...]} JSON is also accepted
python tools/board_inventory.py ingest data/cand_wayback.json \
  --method wayback --source-version 2026-10-05
```

Do not put API keys, paid-export contact fields, cookies, or raw production dumps into the
inventory. Import only board URL, platform, optional company, and non-sensitive evidence.

## States and proof

An observation is evidence that a URL was seen. It is not proof that a board exists. Canonical
boards therefore begin as `unvalidated`; unsupported platforms remain in the inventory rather
than being discarded.

Validation states are `live`, `empty`, `rejected`, `invalid`, `no_verdict`, `blocked`, `test`,
`staging`, and `historical`. Transport failures must be `no_verdict`, never `invalid`. A live
validator should also record total jobs, India jobs, fresh India jobs, requests, bytes, product
variant, and confidence when those measurements are available.

For the existing slug-shaped adapters:

```text
python tools/board_inventory.py export-prober data/inventory_candidates.json
python tools/ats_prober.py --candidates data/inventory_candidates.json --platform all \
  --checkpoint data/inventory_prober.db --target prod
python tools/board_inventory.py import-prober data/inventory_prober.db
```

`export-prober` excludes already validated boards by default. Importing the same prober
checkpoint is idempotent. Oracle, Taleo and exact Workday identities continue to use their
platform-specific validators; their results can be added to the generic validation contract in a
later source-specific tool without changing the inventory schema.

Any source-specific validator can emit CSV and merge it without gaining a Mongo write path:

```text
python tools/board_inventory.py import-validations data/platform_validations.csv \
  --validator platform_validator_name
```

`successfactors_validate.py` is the first user of this seam. It recognizes both classic HTML and
new-generation (`unify`) SuccessFactors boards, separates valid-but-empty boards from rejections,
and keeps timeouts as `no_verdict`. It records an India count only when the vendor publishes an
exact total; a first-page row count is not silently presented as the total.

```text
python tools/successfactors_validate.py --execute
python tools/board_inventory.py import-validations data/successfactors_validations.csv \
  --validator successfactors_validator
```

## Ranking platforms

`summary` deliberately shows candidate coverage separately from measured supply:

```text
python tools/board_inventory.py summary
python tools/board_inventory.py sources
python tools/board_inventory.py statuses --platform successfactors
python tools/board_inventory.py overlap --platform greenhouse --min-intersection 50
```

The decision inputs are:

1. unique candidate boards;
2. positively validated live boards;
3. boards with current jobs;
4. India jobs and fresh India jobs;
5. requests and bytes per visit;
6. product variants and validator confidence;
7. whether a production adapter exists.

Raw URL count is not market share. Aliases, redirects, stale sites, empty boards, source bias, and
different polling costs make a platform with many URLs less valuable than a smaller platform with
high fresh India supply.

`overlap` reports observed pairwise intersections and how much of the smaller source is covered.
It intentionally does not print a capture-recapture population estimate: that estimate is valid
only when the samples are comparable and sufficiently independent. A production catalog and the
prober checkpoint that created it are not independent samples.

## Reusable discovery methods

The inventory does not know how a candidate was found. Discovery tools write CSV and the normal
`ingest` command attaches method/version provenance.

### Arbitrary text, HTML, JSON, HAR, and job links

`board_url_extract.py` recognizes board and API URL shapes in saved pages, JavaScript, HAR files,
JSON, or URL lists. It recognizes supported providers plus several not-yet-built platforms. For
custom-domain SuccessFactors it accepts only a strong Career Site Builder page marker or endpoint;
a generic `/search/` URL is not evidence.

```text
python tools/board_url_extract.py page.html browser.har \
  --out data/browser_network_boards.csv
python tools/board_inventory.py ingest data/browser_network_boards.csv \
  --method browser_network --source-version 2026-10-05
```

### URLScan browser-network observations

`urlscan_discover.py` searches recent scans which contacted known ATS domains. It is bounded and
resumable, honors 429 backoff, and checkpoints each scan. Anonymous search results expose direct
page URLs; an API key in `URLSCAN_API_KEY` also permits result-trace extraction, which is the part
that recovers an ATS API embedded behind a company's own page.

```text
python tools/urlscan_discover.py --out data/urlscan_boards.csv \
  --checkpoint data/urlscan_discovery.db --days 365 \
  --max-scans-per-query 100 --execute
python tools/board_inventory.py ingest data/urlscan_boards.csv \
  --method urlscan --source-version 2026-10-05-365d
```

URLScan's public API is not a bulk database export. Keep a date bound and finite result cap, retain
the checkpoint, and use a key for more than a small anonymous run.

### Company domain to career page to ATS

`career_page_discover.py` consumes any independent company universe: Wikidata, Tranco, a VC
portfolio, a vendor customer list, a startup directory, or an aggregator's company domains. It
checks a bounded set of career paths and same-site career links, honors robots rules, caps bytes
and pages, and checkpoints every completed domain.

```text
python tools/career_page_discover.py data/cand_wikidata.txt \
  --out data/career_page_boards.csv --source-version wikidata-2026-07-31 \
  --limit 1000 --execute
python tools/board_inventory.py ingest data/career_page_boards.csv \
  --method company_career_pages --source-version wikidata-2026-07-31-first-1000
```

This method follows HTML/JavaScript references; it does not launch a browser. Browser-only network
requests belong in the URLScan method or a deliberately small browser run whose HAR is passed to
`board_url_extract.py`.

### Sources that need operator access

The generic CSV input already supports BuiltWith and Wappalyzer exports. Do not automate around
their login or plan boundaries: export the licensed URL/technology columns, remove contact data,
then ingest the CSV with a dated source version. GitHub code search likewise needs a working `gh`
login, and full URLScan result traces need `URLSCAN_API_KEY`. These access requirements do not
change the inventory schema or any later stage.

`builtwith_public_discover.py` may parse the domains on the free public first page, including a
browser-saved HTML copy. It treats a verification page or zero-row response as an error. It does
not attempt to reproduce the full BuiltWith export.

## Promotion to Mongo

Only `live` boards on production-supported, exact catalog identities are eligible. Promotion is a
dry-run unless `--execute` is supplied and refuses to exceed the registry's 43,200 active ATS
capacity.

```text
python tools/board_inventory.py promote --target prod
python tools/board_inventory.py promote --target prod --execute
```

The existing contract remains unchanged: the tool upserts Mongo and stamps the catalog version;
the server's normal reconcile copies Mongo into local SQLite. Unsupported and unvalidated boards
never enter Mongo.
