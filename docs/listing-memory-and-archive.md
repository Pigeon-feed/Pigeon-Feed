# Listing memory (SQLite) and the listing archive (Object Storage)

Status: implemented 2026-09-30, not deployed. `ARCHIVE_ENABLED` is OFF by default;
`LISTING_BACKUP_ENABLED` is ON by default (skipped in development mode).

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
4. **Every fetched listing goes to an archive** in OCI Object Storage, including foreign and stale
   ones, so the short Atlas retention loses no data.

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

**One-time migration.** On the first boot of this version, a background thread copies the Atlas
`source_listings` rows (and the 64-hex `seen_jobs` clocks) into SQLite with `INSERT OR IGNORE`, so
a live row always wins. It logs `listing_memory_import_complete` and writes a marker row, so it
never runs again. Until it finishes, a listing not yet copied looks new. Its job is still
protected by its `_id` in `jobs`, so the worst case is one extra detail request, not a duplicate
push. The rows lost to the bug above are imported as "not rejected", so they are stored at their
next sighting if they are still fresh.

## Listing archive (`src/archive.py`, `src/object_storage.py`)

Switch: `ARCHIVE_ENABLED` (default OFF). Bucket: `OCI_BUCKET_NAME` = `pigeon-feed-bucket`,
namespace `axbixnx1thd9` (constants in `src/config.py`; not secrets).

**What is archived.**
- Every listing that reaches ingest, with the decision made about it: `new`, `unchanged`,
  `material_revision`, `stale`, `non_india`, `location_unknown`, `no_date`, `scam`, and so on.
- Rows the ATS and Workday adapters drop before ingest: foreign rows (including Ashby and Lever
  rows discarded while streaming) and detail candidates that are stale or unknown.

A listing is written again only when its content changes, or after `ARCHIVE_DEDUP_DAYS` (14). So an
open listing is re-snapshotted about twice a month, not on every poll. Fields that describe how
the feed found a listing (the search query, the source tag, Workday's relative "Posted 2 Days
Ago") do not count as a change.

**Record (one JSON line):**

```json
{"v": 1, "observed_at": "2026-09-30T06:00:00+00:00", "stage": "ingest",
 "decision": "non_india", "source": "lever.co", "listing_key": "<sha256>",
 "job": {"title": "...", "company": "...", "location": "...", "url": "...", "...": "..."}}
```

Empty fields are dropped. Long text is cut at `ARCHIVE_MAX_TEXT_CHARS` (20,000). For foreign
and stale rows, `job` holds what the board's list endpoint returned. For some sources this has no
description, because the feed never makes the detail request for them.

**Flow.**
1. Records collect in a small memory buffer (1 MB).
2. `flush` removes listings that are already archived, appends one gzip member to
   `/app/data/archive/pending/<date>/<hour>/<source>.jsonl.gz`, and **only then** remembers them.
   So a failed write is retried, not skipped for 14 days. Appended gzip members form one valid
   gzip file. A crash can cut only the last member short.
3. The `archive_upload` maintenance task (every 5 minutes) uploads every file of a **finished**
   hour to `archive/v1/dt=<date>/hour=<hour>/<source>.jsonl.gz`, then deletes the local file.
   The current hour is decided under the same lock the writer uses, so an uploaded file never
   gains rows later. Object names are deterministic, so a repeated upload overwrites the same
   object with the same bytes.
4. If uploads keep failing, files stay on disk and are retried. Above `ARCHIVE_MAX_LOCAL_MB`
   (512), the oldest finished files are deleted, the task reports failure, and
   `archive_spool_dropped` is logged, so the archive can never fill the disk.
5. At shutdown the buffer is flushed to disk. The next boot uploads it.

Every step is fail-open. An archive error never costs the pipeline a job.

**Upload details (OCI SDK docs and SDK 2.174 source).**
- Instance Principals, the same as the Vault load. One client per process: the signer refreshes
  its own token. After a 401 or 403 the client is rebuilt on the next call.
- Files up to 64 MiB (every archive file) go up as bytes with `content_md5`. The service rejects
  a corrupted body. `PutObject` uses the SDK's `DEFAULT_RETRY_STRATEGY` (8 attempts, exponential
  backoff) when no strategy is given. A bytes body is safe to resend.
- Larger files (the listing-memory backup) use `UploadManager`, which switches to multipart above
  128 MiB, one part at a time (no parallel parts on one OCPU).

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
2. **Vault bundle:** set `ARCHIVE_ENABLED=1` when ready. The bucket and namespace are constants
   in `src/config.py`; the backup is on by default.
3. **Bucket lifecycle (recommended):** delete uncommitted multipart uploads after 7 days. The
   Always Free tier includes 20 GB in total (Standard + Infrequent Access + Archive).
4. **After deploy:** wait for `listing_memory_import_complete` in the logs, then drop the Atlas
   `source_listings` and `seen_jobs` collections. Together they are about 250 MB of the quota.

## Reading the archive later (no server needed)

Copy the bucket to the external SSD from a laptop, for example with rclone (OCI Object Storage
backend) or the OCI CLI (`oci os object bulk-download`). Then query the files directly:

```sql
-- DuckDB
SELECT source, decision, count(*)
FROM read_json('archive/v1/**/*.jsonl.gz', hive_partitioning = true)
GROUP BY ALL ORDER BY 3 DESC;
```

`hive_partitioning` turns `dt=` and `hour=` in the path into columns.

## Cost controls and measurement (2026-10-01)

After the first day in production, the host showed constant disk reads (400-800 IO/s), iowait
and higher CPU from about 08:00 UTC on 2026-09-30. The likely causes were two costs that grew with
every *fetched* row, not with every *new* row:

1. **Archive.** Every fetched listing -- including the thousands of foreign rows each Ashby or
   Lever board re-streams on every poll -- was serialized to JSON and hashed before the
   "already archived?" check, which then read SQLite. Now a cheap fingerprint of a few stable
   fields is checked first against a bounded in-process map (`ARCHIVE_RECENT_KEYS`). A repeat
   costs one hash and one lookup. Local benchmark, repeat poll of 5,000 rows with 5 KB
   descriptions: 0.219 s CPU before, 0.047 s after. `archive_seen` stays the authority after a
   restart. The fingerprint changed, so every open listing is archived once more after deploy.
2. **Listing memory writes.** Every observation rewrote its row (~150,000 upserts a day). An
   unchanged observation now rewrites at most every `LISTING_TOUCH_MIN_HOURS` (6); any change of
   decision, material fields, identity or rejection is still written at once. Local benchmark:
   5,000 unchanged stale listings polled again within 6 h write 0 rows. The WAL is capped
   (`journal_size_limit`, 64 MiB) and truncated after each hourly purge, and the page cache is
   16 MiB (`LISTING_DB_CACHE_KIB`).

**Measurements added for the 24-hour comparison:**

| Signal | Where | What it answers |
|---|---|---|
| `feed_work_unit_cpu_seconds_total{provider,lane,phase}` | Prometheus | Which lane/provider uses the CPU, split into fetch (network + parse) and ingest (pipeline + SQLite + archive). |
| `feed_archive_cpu_seconds_total{stage}` | Prometheus | CPU inside the archive (record / flush). |
| `feed_archive_rows_total{stage,outcome}` | Prometheus | `recent_hit` (cheap skip), `written`, `unchanged`, `error`. |
| `feed_sqlite_op_seconds_total{store,op}`, `feed_sqlite_ops_total` | Prometheus | Time in each listing-memory operation (classify, detail_filter, archive_check, purge ...). |
| `feed_listing_memory_writes_skipped_total{op}` | Prometheus | Rewrites saved by the touch window. |
| `feed_listing_memory_file_bytes{file}` | Prometheus | Database and WAL size. |
| `feed_host_cpu_ratio{mode}` (existing) | Prometheus | Host busy and steal. |
| `resource_snapshot` log, every 5 minutes | Loki | Process CPU (cores), host busy/steal/iowait %, disk read/write IO/s and MB/s, RSS and swap, listing rows, DB and WAL size, archive spool size, and the top 8 lanes by CPU. |

Useful queries:

```text
# Which lanes use the CPU (cores)
topk(10, sum by (provider, lane, phase) (rate(feed_work_unit_cpu_seconds_total[15m])))
# Archive CPU and how often it can skip cheaply
sum by (stage) (rate(feed_archive_cpu_seconds_total[15m]))
sum by (outcome) (rate(feed_archive_rows_total[15m]))
# Time spent in SQLite per operation (seconds per second)
sum by (op) (rate(feed_sqlite_op_seconds_total[15m]))
# Loki: the 5-minute snapshots
{container="pigeon_feed"} | json | event="resource_snapshot"
```
