# Infrastructure limits and measured usage

Every free-tier limit the feed depends on, how much of it is used, and how to measure it again.

- **Measured:** 2026-10-08 and 2026-10-09. Sources: the Grafana node metrics of the server, the
  feed's own metrics and logs, and one read-only `dbStats` on the production database.
- **Limits:** from each provider's public page, read on 2026-10-08. Providers change these
  pages. Read them again before a plan depends on a number.
- **Re-measure before adding boards or platforms.** These numbers change every week. The queries
  are in [How to measure again](#how-to-measure-again).

Problems and risks that follow from this page are tracked in
[pending-work-and-risks](./pending-work-and-risks.md). The bot's own limits (Render, Groq,
Voyage) are in the bot repo:
[infrastructure-limits](https://github.com/Pigeon-feed/pigeon-bot-service/blob/main/docs/infrastructure-limits.md).

---

## Summary: the nearest limit first

| # | Limit | Free amount | Measured use | What happens at the limit |
|---|---|---|---|---|
| 1 | MongoDB Atlas free cluster (shared with the bot) | 512 MB of uncompressed data + indexes | 368.8 MB = 72% on 2026-10-09 (379.5 MB the day before) | Atlas blocks every write. This happened once, on 2026-09-29, at 524 MB. |
| 2 | Server CPU | 1/8 OCPU guaranteed. More only when the host has spare time. | 7-day average: 29.5% steal, 24.3% waiting for disk, 15.6% real work, 34.3% idle | No crash. Work units take longer and queues grow. |
| 3 | Server disk | 45.0 GiB boot volume (200 GB of block storage is free in total) | 84% used, 7.3 GiB free, 0.4 GiB less every week | SQLite and Docker writes fail. About 18 weeks at this rate. |
| 4 | Object Storage bucket | 20 GB and 50,000 API requests per month | About 60 MB of archive and one backup of about 51 MB per day. About 2,000 uploads per month. The bucket's total size was not measured. | Uploads fail. The archive waits on the local disk (up to 2 GB), then drops its oldest files. |
| 5 | Server memory | 1 GB RAM + 2 GB swap | Free memory over 7 days: lowest 0.27 GiB, average 0.34 GiB. Swap used: at most 0.56 GiB. | The server gets slower. It is usually not killed. |
| 6 | Outbound data transfer | 10 TB per month | 3.6 GiB in 7 days, about 15.5 GiB per month | Far away. |
| 7 | Grafana Cloud free | 10,000 active metric series and 50 GB of logs per month | 2,668 series (feed 2,108 + server 556), about 0.8 GB of logs per month | New series are rejected. |
| 8 | OCI Vault | 150 secrets, 40 versions per secret (20 active) | **Not checked** | A changed secret bundle cannot be saved. |
| 9 | GitHub (free organisation, private repositories) | Actions minutes and package storage per month | **Not checked** | The deploy workflow cannot run, or the image cannot be pushed. |

When boards or platforms are added, the first limits to reach are **MongoDB size, then CPU,
then disk**.

---

## The server

Measured from the node metrics on 2026-10-09:

| Fact | Value |
|---|---|
| CPU architecture | **x86_64** (not ARM) |
| Kernel | Linux 6.8.0-1041-oracle |
| vCPUs | 2 |
| RAM | 0.93 GiB |
| Swap | 2.0 GiB |
| Root disk | 45.0 GiB |
| Network (from the shape) | 50 Mbps |

This is Oracle's Always Free AMD micro shape, `VM.Standard.E2.1.Micro` (the shape name is
recorded in the `Dockerfile` comment, confirmed on the host). The deploy workflow builds a
`linux/amd64` image, which matches. Older versions of these docs said "1 GB ARM"; that was
wrong.

### CPU: what "steal" means here

The micro shape guarantees **one eighth of one OCPU**. The two vCPUs are the two threads of one
core that is shared with other customers. The server may use more than one eighth when the host
has spare time, but Oracle does not promise it.

`steal` is the time when the feed wanted to run and the host gave the core to somebody else.
A 7-day average of 29.5% steal means the server is already slowed down by the host for almost a
third of the time. Another 24.3% is `iowait`: the CPU waits for the disk (SQLite and swap).
Only 15.6% is the feed's own work (user 9.4% + system 6.2%).

So "34% idle" does **not** mean one third of the server is free. Adding boards adds work that
mostly turns into more steal and longer queues.

One known large consumer: the `registry_snapshot` maintenance task. It takes 40 to 50 seconds
per run and is scheduled every 60 seconds (measured 2026-10-09). See
[pending-work-and-risks](./pending-work-and-risks.md#1-the-maintenance-lane-can-starve-after-a-restart).

### Memory

1 GB is workable only because of the 2 GB swap. With swap the server slows down instead of
being killed. Read work-unit duration and queue age, not only a kill counter. See
[architecture](./architecture.md#where-the-feed-sits-two-service-system).

### Disk

The boot volume holds the Docker images, the container logs (5 files of 50 MB), and the named
volume at `/app/data`: the SQLite registry, the listing memory (`listings.db`), the occupation
card library, and archive files that wait for upload (`data/archive`, at most
`ARCHIVE_MAX_LOCAL_MB` = 2,048 MB).

Free space went from 7.7 GiB to 7.3 GiB in 7 days. What grows was not measured (that needs a
shell on the server). The deploy already runs `docker image prune -f`.

---

## MongoDB Atlas (shared with the bot)

- The free cluster counts **uncompressed data + indexes** against 512 MB. It does not count the
  compressed size on disk.
- 2026-10-09: data 330.2 MB + indexes 38.6 MB = **368.8 MB**. Compressed size on disk: 194.2 MB.
  24 collections, 174,064 documents. Both services write into this database.
- 2026-09-29: 524 MB. Atlas blocked every write. The listing memory was moved to SQLite after
  that ([listing-memory-and-archive](./listing-memory-and-archive.md)).
- The feed checks this once a day (`capacity_check` in `src/maintenance.py`). It sends an admin
  alert when the projected size reaches `CAPACITY_ALERT_PROJECTED_PCT` (75%) of
  `CAPACITY_LIMIT_MB` (512). The alert goes through the bot, so it does not arrive when the bot
  is down.
- Size per collection was not measured in this audit. Read it in the Atlas console.
- `jobs` grows with (jobs stored per day) x (`_RETENTION_DAYS`, now 2 days). More boards mean
  more stored jobs per day.

The free cluster also refuses network compression (zlib and zstd were both tested read-only on
2026-10-08). This matters for the bot's outbound bandwidth, not for the feed.

---

## Object Storage bucket

Two things are written to the bucket:

| What | Object names | Rate (measured) | Deleted? |
|---|---|---|---|
| Listing archive | `archive/v2/...`, one file per source per 8-hour window | About 66 files and 450,000 rows per day; about 60 MB per day (2026-10-08) | Never. It is the product. |
| Listing-memory backup | `backups/listing-memory/listings-YYYY-MM-DD.db.gz` | One per day: 42.5 MB (5 Oct), 46.8 MB (6 Oct), 50.8 MB (7 Oct) | **Never** |
| Occupation card library backup | (daily maintenance task `occupation_card_backup`) | One per day; size not measured | Not checked |

Together this is about 110 MB per day and rising. 20 GB is about 180 days of that. Only the
newest backups are useful for a restore, so old backups are the part that can be deleted.

The request limit (50,000 per month) is far away: about 2,000 uploads per month.

The bucket's real size is not exported as a metric. Read it in the OCI console.

---

## Network and Grafana

- **Outbound:** 3.6 GiB in 7 days. The free amount is 10 TB per month. Inbound (11.4 GiB in 7
  days) is free.
- **Grafana Cloud:** 2,668 active series of 10,000. The feed must keep its metric labels
  bounded (guardrail 5 in [AGENTS.md](../AGENTS.md)); one unbounded label can use the whole
  allowance in a day. Logs: about 0.8 GB per month of 50 GB.

---

## Not checked yet

| Item | Why it matters | How to check |
|---|---|---|
| OCI Vault secret versions | The limit is 40 versions per secret. Every edit of the bundle creates a version. | OCI console, the secret's "Versions" tab. Delete old versions. |
| GitHub Actions minutes and GHCR storage | Both repos are private in a free organisation. Each deploy builds and pushes an image. | GitHub: organisation settings, "Billing and plans". |
| Bucket size | See above. | OCI console, the bucket's "Approximate size". |
| What grows on the server disk | Free space falls 0.4 GiB per week. | On the server: `docker system df`, `du -sh /var/lib/docker/volumes/*`. |

---

## Ways out when a limit is near

| Limit | Options, cheapest first |
|---|---|
| MongoDB size | Shorter retention on the biggest collections. Move more feed-only data to SQLite (as was done for the listing memory). A paid Atlas tier. |
| CPU and RAM | Make the heavy maintenance work cheaper first (see the risks page). Then: Oracle's Always Free **Ampere A1** allowance is 1,500 OCPU-hours and 9,000 GB-hours per month, which is 2 OCPUs and 12 GB running all month. Moving needs an `arm64` image (`platforms:` in `.github/workflows/deploy.yml`), a free A1 instance in the region (they are often "out of capacity"), and a copy of the `/app/data` volume. Oracle may reclaim an Always Free instance whose CPU stays under 20% (95th percentile) for 7 days; a busy feed is above that. |
| Disk | Enlarge the boot volume (200 GB of block storage is free in total). Delete unused Docker data. |
| Bucket | A lifecycle rule that deletes `backups/` objects older than N days. Do not touch `archive/`. |
| Grafana series | Remove a label or a histogram that is not on a dashboard. |

---

## How to measure again

Prometheus queries (Grafana Cloud, the feed's data source). The node metrics have
`job="integrations/unix"`, `instance="pigeon-feed"`.

```promql
# architecture and CPU count
node_uname_info
count(node_cpu_seconds_total{mode="idle"})

# CPU time by mode over 7 days (steal, iowait, user, system, idle)
avg by (mode) (rate(node_cpu_seconds_total[7d]))

# memory and swap
node_memory_MemTotal_bytes
min_over_time(node_memory_MemAvailable_bytes[7d])
max_over_time((node_memory_SwapTotal_bytes - node_memory_SwapFree_bytes)[7d:5m])

# disk: size, free now, free 7 days ago
node_filesystem_size_bytes{mountpoint="/"}
node_filesystem_avail_bytes{mountpoint="/"}
node_filesystem_avail_bytes{mountpoint="/"} offset 7d

# network: bytes sent in 7 days
sum(increase(node_network_transmit_bytes_total{device="ens3"}[7d]))

# Grafana: active series
count({__name__=~".+"})

# archive: files uploaded and rows recorded in 7 days
sum(increase(feed_archive_files_total[7d]))
sum(increase(feed_archive_rows_total[7d]))

# maintenance: how late each task is (seconds), and its last success
max by (task) (feed_maintenance_overdue_age_seconds)
max by (task) (feed_maintenance_last_success_timestamp_seconds)
sum by (task) (increase(feed_maintenance_runs_total[1h]))
```

Backup sizes are in the logs: `event="listing_memory_backup_complete"` carries `object_name`
and `bytes`.

MongoDB: one read-only command on the production database.

```python
stats = db.command("dbStats")
used_mb = (stats["dataSize"] + stats["indexSize"]) / 1e6   # this is what Atlas counts
```
