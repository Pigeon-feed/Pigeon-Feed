# Listing memory (SQLite) and the listing archive (Object Storage)

Status: listing memory and archive version 1 are live since 2026-09-30. Archive version 2 (every
fetched row, one hash rule; see below) was implemented on 2026-10-02 and is not deployed yet.
`ARCHIVE_ENABLED` and `LISTING_BACKUP_ENABLED` are ON by default (the backup is skipped in
development mode).

## Why

Atlas M0 counts **uncompressed data plus indexes** against 512 MB. On 2026-09-29 it blocked
writes at 524 MB (`dataSize` 434 + index 90), while the compressed disk size read only 348 MB.
Measured volume on that day:

- about 16,000–18,000 new jobs per day (mostly Indeed and Naukri), at ~4.7 KB each;
- about 100,000 new listings per day in `source_listings`, at ~1.2 KB each.

At that rate, 7 days of jobs (~525 MB) and 60 days of listing memory (well over 1 GB) cannot fit
in M0. So:

1. **Jobs expire after 2 days** (`_RETENTION_DAYS`), about 150 MB. Delivery only uses a 24–48 hour
   window. The bot's reads of `jobs` are all inside 24 hours.
2. **Listing memory moved to SQLite** on the OCI volume (`/app/data/listings.db`). Only the feed
   reads it.
3. **`seen_jobs` was merged into the listing memory.** Since the Phase-2 identity work
   (2026-09-20) it was keyed by `source_listing_key`, the same key as `source_listings`, and only
   `last_delivery_eligible_at` was ever read. It is now one column. (Cross-site matching on
   company + title was removed on purpose on 2026-09-20: "Company + title never deletes a job".)
4. **Every fetched row goes to an archive** in OCI Object Storage, including foreign and stale
   ones, so the short Atlas retention loses no data. Since 2026-10-02 the archive is also a
   product of its own: the complete corpus of job data.

## Listing memory (`src/database/listing_memory.py`)

One SQLite row per source listing. The rules are the same as before the move. What each part
answers:

| Column | Question |
|---|---|
| `processed_fp`, `processed_at` | Was this exact content already stored as a job? |
| `material` | Did title, location, job type, work mode, posted value or URL change? (6 short hashes) |
| `last_observed` | Did the listing come back after `LEDGER_GAP_DAYS` (45)? Then it is a new episode. |
| `rejected` | Was it first seen stale, foreign, undated or with an unknown location? |
| `delivery_identity` | Is the same employer opening already active under another listing? |
| `pending_episode`, `episode_claim`, `active_episode` | The crash-safe return-after-gap transition. |
| `delivery_eligible_at` | The old `seen_jobs` clock: a recent delivery-eligible sighting drops a repost. |

**Expiry.**
- A listing stored as a job is kept `SOURCE_LISTING_TTL_DAYS` (60) after it was last seen.
- A listing never stored (about 85% of all rows) keeps only a slim row, and it is forgotten
  `LISTING_UNPROCESSED_TTL_DAYS` (7) after it was last seen.
- Every read treats an expired row as absent. Every write deletes an expired row first, so an old
  row can never come back with its old state.
- The `listing_memory_purge` maintenance task deletes expired rows every hour, in batches.

**Behaviour change 1 (a bug fix).** A row that was never stored and never rejected is a listing
whose first attempt did not finish. For example, the detail path wrote the row before the
description arrived, or the job write failed. It is now treated as **new**. Before, every later
sighting became a `material_revision` of a job that did not exist, so it was never stored.
Production had **849** such listings on 2026-09-29 (LinkedIn 460, SmartRecruiters 194,
Greenhouse 104, Workable 27, Ashby 23, Breezy 19, Workday 18). All 400 that were checked had no
job document.

**Behaviour change 2.** A never-stored listing is forgotten after 7 days unseen, not 60. The
age-laundering rule ("seen stale, later shows a fresh date, so it is not new") now covers returns
within 7 days of the last sighting. A listing that stays on its board keeps its row, because every
poll refreshes it.

**Kept on purpose.** A listing first seen with an unknown location that later becomes eligible is
still treated as a revision, exactly as before. Changing that is a separate decision.

**Concurrency.** One connection, one reentrant lock, WAL. Each read-decide-write batch runs inside
one `BEGIN IMMEDIATE` transaction, which is stricter than the Mongo version was. The episode claim
is a conditional `UPDATE` (only one caller gets `rowcount == 1`).

**The WAL file.** SQLite does not write a change straight into `listings.db`. It first adds
the change to a helper file next to it, `listings.db-wal`, and copies it into the database later
(a checkpoint). SQLite does this by itself about every 4 MB. This gives crash safety (the
database is never half-written), faster writes, and reads that do not block the writer. MongoDB
works the same way (its journal); on Atlas those files are just not visible. The WAL is not a
second store.

- In normal work the WAL file stays near 4.5 MB (measured 2026-10-03, same settings, 100,000
  rows).
- It grows only while another connection holds a read open. The only one is the daily backup.
  The file then keeps the largest size it reached.
- `PRAGMA journal_size_limit` (`WAL_SIZE_LIMIT_BYTES`, 64 MiB) makes SQLite cut the file back
  to that size after a checkpoint. It has no cost and takes no lock.
- There is **no forced checkpoint** (decided 2026-10-03). A forced `wal_checkpoint(TRUNCATE)`
  after the hourly purge saved about 4.5 MB of disk, held the ingest lock, and could wait up to
  30 s for the backup's read.
- Watch `feed_listing_memory_file_bytes{file="wal"}`. Measured on a 41 MB test database: with
  one write batch every 0.5 s the backup finished in 0.3 s; with one every 0.02 s it did not
  finish in 90 s and the WAL reached 734 MB, because SQLite restarts a backup whenever another
  connection writes. If production ever writes that often, run the backup through the write
  connection (SQLite does not restart a backup for writes on the same connection).

**One-time migration.** On the first boot of this version, a background thread copies the Atlas
`source_listings` rows (and the 64-hex `seen_jobs` clocks) into SQLite with `INSERT OR IGNORE`, so
a live row always wins. It logs `listing_memory_import_complete` and writes a marker row, so it
never runs again. Until it finishes, a listing not yet copied looks new. Its job is still
protected by its `_id` in `jobs`, so the worst case is one extra detail request, not a duplicate
push. The rows lost to the bug above are imported as "not rejected", so they are stored at their
next sighting if they are still fresh.

## Listing archive (`src/archive.py`, `src/object_storage.py`)

Switch: `ARCHIVE_ENABLED` (default ON). Bucket: `OCI_BUCKET_NAME` = `pigeon-feed-bucket`,
namespace `axbixnx1thd9` (constants in `src/config.py`; not secrets).

### Purpose

The archive is a product of its own (founder, 2026-10-02): a complete corpus of job data for
analytics and resale. It is not a debugging aid for the pipeline. So its rule is the opposite of
the pipeline's rule:

- **Nothing is filtered.** India or foreign, fresh or stale, with or without a date, blank fields
  or not: every row a source hands to our code is archived.
- **Nothing is cleaned.** The item is stored as the source sent it. Cleaning, merging and
  analytics happen later, when the data is used. That is not the feed's job.
- **The pipeline's verdict is not stored.** `new`, `stale`, `non_india` and so on are the feed's
  opinion, not data.

### The one rule (the same for every platform)

```text
hash = source + company + title + location + experience + description   (the fields present)

hash stored in the last ARCHIVE_DEDUP_DAYS (14)?   -> skip
otherwise                                           -> store the original item
```

That is the whole logic. Details:

- Whitespace is collapsed before hashing, so a formatting difference is not a new job.
- **Job ids and URLs are not in the hash.** LinkedIn, Indeed and Naukri re-list the same job
  under new ids. Our coverage of any platform is partial. So the archive does not track a
  listing's identity, whether it "changed", when it was "last seen" or whether it is "gone". We
  could not keep such state accurate, so we do not keep it.
- The **source name is in the hash**. The same text found on two platforms is stored twice.
  Merging across platforms is cleaning.
- A list row or a card has no description. It hashes on company + title + location. When its
  detail page is fetched, the description makes a new hash, so the fuller record is stored too
  (`kind: "detail"`).
- After 14 days the hash is forgotten. If the same content is fetched again after that, it is
  stored again. So a job that stays open appears about twice a month. This is the only
  "still open" signal the archive has, and it costs nothing extra.

Two special cases:

| Case | What happens | Why |
|---|---|---|
| No description, and not both a company and a title (an RSS entry is only a title and a link) | The row is hashed on the fallback text its source gives (the link), or else on the whole item. | "Software Engineer" from a hundred companies would otherwise be stored once. No row is discarded. |
| HTML source where reading the fields is the costly part (Internshala: 115 ms for a 50-card page, 3 ms for the links) | The card is hashed on its link, and it is parsed only if the archive has not stored it yet. | A page of known cards must keep costing 3 ms. |

**Known effect of "content only" (measured 2026-10-02 on 1,708 real listings from 90
Greenhouse, Lever and Ashby boards):** two different openings of one company with the same
title and the same location are one row when there is no description. That merged 1.05% of the
list rows. With a description it merged 0.59%.

### Where rows are taken (before every filter)

Each source calls `archive.record(...)` (or `archive.batch(...)` for a stream) at the point
where it parses a response. This is before the India gate, the age cutoff, the depth budget, the
seen-cache and the detail queue.

| Source | Hook (function) | Item stored | Hashed fields |
|---|---|---|---|
| Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Breezy, Keka, Zoho, greytHR, Zappyhire | `src/sources/ats.py`, each `fetch_<vendor>` | The vendor's JSON object | title, location, plus experience and description where the list has them |
| ATS detail pages (Greenhouse, SmartRecruiters, Workable, Breezy) | `fetch_ats_detail` | The vendor's detail object (Breezy: the page HTML) | title, location, experience, description |
| Workday | `fetch_workday_page`, `fetch_workday_jd_detail` | The posting object; the detail object | title, location; detail adds the description |
| Indeed | `indeed.fetch_target`, every result of every page | The GraphQL `job` object | title, employer, location, description |
| Naukri | `naukri._fetch`, every row of every page | The `jobDetails` row | title, company, location, experience, description |
| LinkedIn | `linkedin._fetch` (every card of every page fetched), `linkedin.fetch_detail` | The parsed card (LinkedIn sends HTML); the parsed detail page | company, title, location; detail adds the description |
| Unstop, Cutshort | `niche.fetch_target` | The vendor's JSON item | title, company, location, experience, description |
| Internshala | `niche.fetch_target` | The parsed card (HTML source) | the card's link (see the special case above) |
| Wellfound | `wellfound.fetch_target` | The job node, before the id and duplicate filters | title, company, location, experience, description |
| RSS (Google Alerts) | `JobDiscovererService._fetch_with_staggering` | title, link, feed link, platform, published | the link (see the special case above) |
| Other `python-jobspy` sites | `jobspy.fetch_target` | The library's row | title, company, location, description |

The company of an ATS or Workday row is the board's company, given once for the batch.

What is **not** in the archive: a response that could not be read at all (a failed request, a
block page, invalid JSON). There is no row in it to store. A `304 Not Modified` answer also
brings no rows; those rows were archived when the board last changed.

### Record (version 2, one JSON line)

```json
{"v": 2, "fetched_at": "2026-10-02T06:00:00+00:00", "source": "lever.co",
 "board": "lv:acme", "kind": "list", "hash": "<32 hex characters>",
 "item": { "...": "the item exactly as the source sent it" }}
```

`board` is the board id (`gh:acme`, `host:tenant:site` for Workday) or the search
(`software engineer|India`). `kind` is `list` or `detail`. Nothing in `item` is cut or renamed.

### Flow

1. `Batch.add` hashes the fields. Every 50 rows, and when the batch closes, the hashes are
   checked against the SQLite table `archive_hashes` in one query. Rows that are already stored
   stop here: nothing is serialized and nothing is written for them.
2. New rows are serialized once and appended, as one gzip member, to
   `/app/data/archive/pending-v2/<date>/<hour>/<source>.jsonl.gz`, where `<hour>` is the first
   hour of the current file window (see "File windows" below). **Only then** are their hashes
   remembered. So a failed write is retried, not skipped for 14 days. Appended gzip members
   form one valid gzip file. A crash can cut only the last member short.
3. Nothing waits in memory between calls, so a process crash loses no archived row. The one
   exception: rows whose disk write failed wait in a retry buffer of at most
   `ARCHIVE_RETRY_MAX_MB` (8), and the next archive call or the next upload run writes them.
4. The `archive_upload` maintenance task checks every 5 minutes and uploads every file of a
   **finished** window to `archive/v2/dt=<date>/hour=<hour>/<source>.jsonl.gz`, then deletes
   the local file. The current window is decided under the same lock the writer uses, so an
   uploaded file never gains rows later. Object names are deterministic, so a repeated upload
   overwrites the same object with the same bytes.
5. If uploads keep failing, files stay on disk and are retried. After
   `ARCHIVE_UPLOAD_ALERT_HOURS` (6) of failures the admins get an alert, and again every 6
   hours. Only above `ARCHIVE_MAX_LOCAL_MB` (2048) are the oldest finished files deleted
   (`archive_spool_dropped` is logged), so the archive can never fill the disk.

### File windows: three files per source per day

Decided by the founder on 2026-10-03. A UTC day is cut into windows of `ARCHIVE_FILE_HOURS`
(8): 00:00-08:00, 08:00-16:00 and 16:00-24:00 UTC (05:30, 13:30 and 21:30 IST). Each source
has **one file per window**. The file is uploaded within 5 minutes after its window ends.

| | Hourly files (before) | 8-hour files (now) |
|---|---|---|
| Files per source per day | 24 | 3 |
| Uploads per month (about 15 sources) | about 10,000 | about 1,400 |
| Longest time a row waits on the server's disk | 1 hour | 8 hours |

- Fewer, larger files compress better and are easier to read later. The OCI Always Free tier
  allows 50,000 API requests per month.
- The cost: if the server's disk were lost, up to 8 hours of archive rows would be lost with
  it (before: up to 1 hour). A restart or a crash loses nothing, because the rows are on disk.
- In the object name, `hour=` is the **first hour of the window** (`00`, `08` or `16`).
- `ARCHIVE_FILE_HOURS` may be 1, 2, 3, 4, 6, 8, 12 or 24. Another value is treated as 8. `12`
  gives two files per day.
- A file larger than 8 MiB is uploaded from disk, not read into memory (the server has 1 GB).
- At the version 2 deploy, the old hourly spool (`pending/`) still holds version 1 files. They
  are uploaded once under `archive/v1/` and the folder is removed.

**Failure handling (guardrail 2, fail-open).** An archive error never costs the pipeline a job
and never raises into a fetcher.

| Failure | Result |
|---|---|
| The hash table cannot be read | The rows are written anyway. A duplicate is better than a lost row. |
| The disk write fails | The rows wait in the retry buffer. If the buffer is full, the oldest rows are dropped and counted (`outcome="lost"`). |
| Remembering the hashes fails | The rows are already stored. They may be stored once more. |
| The fetch raises after some rows were read (a broken Ashby stream) | The rows read before the error are stored. |
| Uploads fail | Files wait on disk; alert after 6 hours; oldest files deleted only above 2 GB. |

Metrics: `feed_archive_rows_total{stage,outcome}` (`written`, `duplicate`, `error`,
`retry_kept`, `lost`), `feed_archive_files_total{outcome}`, `feed_archive_local_bytes`,
`feed_archive_cpu_seconds_total{stage}`, `feed_listing_memory_rows{table="archive_hashes"}`.

### Cost (measured 2026-10-02)

- Hashing: 61 microseconds per row with a 3,200-character description. One million rows per
  day is about 61 seconds of CPU per day.
- A row that is already stored costs that hash plus its share of one SQLite query per 50 rows.
  No JSON is built and nothing is written.
- `archive_hashes` holds 16-byte hashes with an expiry time: about 40 bytes per row.
- Memory: at most 50 rows of one response at a time, plus the retry buffer when the disk fails.

**Upload details (OCI SDK docs and SDK 2.174 source).**
- Instance Principals, the same as the Vault load. One client per process: the signer refreshes
  its own token. After a 401 or 403 the client is rebuilt on the next call.
- Files up to 8 MiB go up as bytes with `content_md5`. The service rejects a corrupted body.
  `PutObject` uses the SDK's `DEFAULT_RETRY_STRATEGY` (8 attempts, exponential backoff) when no
  strategy is given. A bytes body is safe to resend.
- Larger files (a busy source's 8-hour file, the listing-memory backup) use `UploadManager`,
  which reads the file from disk instead of holding it in memory; the SDK rewinds the file for
  a retry. Above 128 MiB it switches to multipart, one part at a time (no parallel parts on one
  OCPU).

**Listing-memory backup.** Switch `LISTING_BACKUP_ENABLED` (default ON; skipped in development
mode). Once a day it copies
the SQLite file with the online backup API, using a separate read connection so ingest is not
blocked. It then gzips the copy and uploads it to
`backups/listing-memory/listings-<date>.db.gz`.

## Operator steps

1. **IAM policy** for the feed box's dynamic group:

   ```
   Allow dynamic-group <feed-dg> to manage objects in compartment <compartment>
     where target.bucket.name = 'pigeon-feed-bucket'
   ```

   `manage objects` covers `OBJECT_CREATE` and `OBJECT_OVERWRITE`. Multipart and repeated uploads
   need both.
2. **Vault bundle:** nothing to set. The archive and the backup are on by default; the bucket and
   namespace are constants in `src/config.py`. `ARCHIVE_ENABLED=0` switches the archive off.
3. **Bucket lifecycle (recommended):** delete uncommitted multipart uploads after 7 days. The
   Always Free tier includes 20 GB in total (Standard + Infrequent Access + Archive).
4. **After deploy:** wait for `listing_memory_import_complete` in the logs, then drop the Atlas
   `source_listings` and `seen_jobs` collections. Together they are about 250 MB of the quota.

## Reading the archive later (no server needed)

Copy the bucket to the external SSD from a laptop, for example with rclone (OCI Object Storage
backend) or the OCI CLI (`oci os object bulk-download`). Then query the files directly:

```sql
-- DuckDB: rows per source and kind
SELECT source, kind, count(*)
FROM read_json('archive/v2/**/*.jsonl.gz', hive_partitioning = true)
GROUP BY ALL ORDER BY 3 DESC;

-- One source at a time keeps the `item` columns simple (each source has its own shape)
SELECT fetched_at, board, item->>'title' AS title
FROM read_json('archive/v2/**/lever.co.jsonl.gz', hive_partitioning = true);
```

`hive_partitioning` turns `dt=` and `hour=` in the path into columns (`hour` is the first hour
of an 8-hour window; the exact fetch time is in each record's `fetched_at`). Files under `archive/v1/`
(2026-09-30 to the version 2 deploy) have the old record: `decision`, `listing_key` and a
normalized `job` instead of `item`.

## Measurement (2026-10-01)

From about 08:00 UTC on 2026-09-30 the host showed constant disk reads (400-800 IO/s), iowait
and higher CPU; steal has been high since the 2026-09-28 release. Host graphs show that the box
is busy but not which work is responsible, so the feed now measures its own cost. This section
adds measurement only; it changes no behaviour.

A two-day simulation of the archive at twice the estimated production volume (2026-10-02, exact
production code) measured about 1% of one core, +16 MB of memory and no lost or duplicated row,
so the archive is not expected to be the cause. The numbers below are what will show the cause.

| Signal | Where | What it answers |
|---|---|---|
| `feed_work_unit_cpu_seconds_total{provider,lane,phase}` | Prometheus | Which lane/provider uses the CPU, split into fetch (network + parse) and ingest (pipeline + SQLite + archive). |
| `feed_archive_cpu_seconds_total{stage}` | Prometheus | CPU inside the archive (hash, check, serialize, write). |
| `feed_sqlite_op_seconds_total{store,op}`, `feed_sqlite_ops_total` | Prometheus | Time in each listing-memory operation (classify, detail_filter, archive_check, purge ...). |
| `feed_listing_memory_file_bytes{file}` | Prometheus | Database and WAL size. |
| `feed_host_cpu_ratio{mode}` (existing) | Prometheus | Host busy and steal. |
| `resource_snapshot` log, every 5 minutes | Loki | Process CPU (cores), host busy/steal/iowait %, disk read/write IO/s and MB/s, swap-in/out and major page faults per second, the feed process's own disk reads and writes, RSS and swap, listing rows, DB and WAL size, archive spool size, and the top 8 lanes by CPU. |

How to read the snapshot for the disk-read question:
- `swap_in_pages_s` and `major_faults_s` high: memory thrashing (the kernel is re-reading
  evicted pages); the fix is memory, not code speed.
- `process_read_mb_s` close to `disk_read_mb_s`: the feed itself is reading the disk.
- `process_read_mb_s` near zero while `disk_read_mb_s` is high: another process or swap.

Useful queries:

```text
# Which lanes use the CPU (cores)
topk(10, sum by (provider, lane, phase) (rate(feed_work_unit_cpu_seconds_total[15m])))
# CPU inside the archive
sum by (stage) (rate(feed_archive_cpu_seconds_total[15m]))
# Time spent in SQLite per operation (seconds per second)
sum by (op) (rate(feed_sqlite_op_seconds_total[15m]))
# Loki: the 5-minute snapshots
{container="pigeon_feed"} | json | event="resource_snapshot"
```
