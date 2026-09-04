from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from datetime import datetime, timezone, timedelta
import time
from typing import Optional, List, Dict
from src.config import logger, Config
from src.database.schemas import RssFeedSchema, JobSchema


class Database:
    """
    Handles all interactions with MongoDB for the jobs pipeline.

    feed is jobs-only since the news split: the former content_items / channels /
    keywords / digests / context_store / telegram_users collections and their methods
    now live in ../pigeon-news-wip. This class owns `jobs`, `rss_feeds`, and the new
    `source_health` collection.
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(Database, cls).__new__(cls)
            mongo_options = {
                "serverSelectionTimeoutMS": 5000,
            }
            cls._instance.client = MongoClient(Config.MONGO_URI, **mongo_options)
            try:
                cls._instance.client.admin.command("ping")
                logger.info("Database ping successful", extra={
                    "service": "Database",
                    "operation": "ping",
                    "event_category": "initialization",
                    "status": "success"
                })
            except Exception as e:
                logger.warning("Database ping failed, will retry on lazy connection", extra={
                    "service": "Database",
                    "operation": "ping",
                    "event_category": "initialization",
                    "status": "warning"
                })
            cls._instance.db = cls._instance.client["content_pipeline"]
            cls._instance.rss_feeds = cls._instance.db["rss_feeds"]
            cls._instance.jobs = cls._instance.db["jobs"]
            cls._instance.seen_jobs = cls._instance.db["seen_jobs"]   # gap-aware repost ledger
            cls._instance.source_health = cls._instance.db["source_health"]
            cls._instance._create_indexes()
            logger.info("Database initialized with indexes", extra={
                "service": "Database",
                "database_name": "content_pipeline",
                "event_category": "initialization",
                "status": "success"
            })
        return cls._instance

    @staticmethod
    def _ensure_ttl(collection, field, name, seconds):
        """Create or RECONCILE a TTL index, so changing the retention cannot crash startup.

        `create_index` on an existing NAME with a different `expireAfterSeconds` raises
        IndexOptionsConflict (85). This runs inside `Database.__new__`, so that would take the
        whole service down rather than degrade one feature. Reconcile instead:

          * no index yet            -> create it
          * same expiry             -> no-op (create_index is already idempotent)
          * different expiry        -> drop, then recreate at the new value

        Also drops the legacy auto-named index (`<field>_1`) so a cluster that predates the
        explicit names does not end up maintaining two TTLs on the same field.
        """
        seconds = int(seconds)
        legacy = f"{field}_1"
        try:
            existing = collection.index_information()
        except Exception:
            existing = {}
        if legacy in existing and legacy != name:
            try:
                collection.drop_index(legacy)
            except Exception:
                pass          # already gone, or no permission -- costs disk, breaks nothing
        current = existing.get(name)
        if current is not None and current.get("expireAfterSeconds") != seconds:
            try:
                collection.drop_index(name)
            except Exception:
                pass
        try:
            collection.create_index([(field, ASCENDING)], name=name,
                                    expireAfterSeconds=seconds)
        except Exception:
            # A TTL we could not reconcile must never stop the service booting. The old index
            # keeps running with the old retention, which is a documented, visible state --
            # unlike a container that will not start.
            logger.exception("Could not reconcile a TTL index", extra={
                "service": "Database", "operation": "index_creation",
                "index": name, "expire_after_seconds": seconds})

    def _create_indexes(self):
        self.rss_feeds.create_index(
            [("is_active", DESCENDING), ("last_checked_at", ASCENDING)]
        )
        self.jobs.create_index(
            [("status", ASCENDING), ("published_time", DESCENDING)]
        )
        self.jobs.create_index(
            [("status", ASCENDING), ("processing_started_at", DESCENDING)]
        )
        self.jobs.create_index(
            [("status", ASCENDING), ("location", ASCENDING), ("job_type", ASCENDING)],
            sparse=True
        )
        self.jobs.create_index([("status", ASCENDING), ("category", ASCENDING)])
        self.jobs.create_index([("dedup_key", ASCENDING)], sparse=True)
        # Phase 1 delivery poll: {status: processed, delivered: false}. The `delivered`
        # field and the `expireAt` TTL index land in Stage G / Stage I; this index is
        # prepared here so the delivery worker's poll is covered from day one.
        self.jobs.create_index([("status", ASCENDING), ("delivered", ASCENDING)])
        # Rows with NO vector. There is no embedding sweep any more (removed 2026-08-10 --
        # embedding is inline in pipeline.ingest), so this is no longer a queue that drains:
        # it is the "which rows are broken" lookup, and it should always return nothing.
        # Covers `failed` as well as `pending`, because a failed row is now the common case of
        # the two and an index that missed it would send that count to a collection scan.
        # PARTIAL, so it stays tiny as the jobs collection grows.
        #
        # EXPLICITLY NAMED, and this matters. The old index was auto-named `embedding_status_1`
        # with `partialFilterExpression: {embedding_status: "pending"}`. Mongo refuses to
        # recreate an existing index NAME with a different filter (IndexKeySpecsConflict, code
        # 86) -- and because `_create_indexes` runs unguarded inside `Database.__new__`, that
        # error does not degrade anything, it makes the whole service fail to construct a
        # Database. Caught for real when this change first ran against the dev cluster.
        # A new name sidesteps the conflict; the legacy index is then dropped separately so a
        # failure to drop it costs a little disk and nothing else.
        self.jobs.create_index(
            [("embedding_status", ASCENDING)], name="embedding_status_novector",
            partialFilterExpression={"embedding_status": {"$in": ["pending", "failed"]}})
        try:
            self.jobs.drop_index("embedding_status_1")
        except Exception:
            pass        # already gone, or a fresh cluster that never had it
        # The `detail_status: pending` sweep runs every DETAIL_ENRICH_MINUTES (4) -- 360 times a
        # day -- and had no index at all, so each run was a full collection scan. Partial, so it
        # indexes only the rows the sweep is looking for.
        self.jobs.create_index(
            [("detail_status", ASCENDING)], name="detail_status_pending",
            partialFilterExpression={"detail_status": "pending"})
        # The capacity check and the enrichment batch both filter on `added_at`, which was also
        # a collection scan. Cheap to maintain, and it is the natural ingest-time ordering.
        self.jobs.create_index([("added_at", DESCENDING)], name="added_at_-1")

        # --- TTL indexes -----------------------------------------------------------------
        # BOTH are explicitly named, for the same reason the partial index above is.
        #
        # Mongo refuses to recreate an existing index NAME with different options
        # (IndexOptionsConflict, code 85), and `_create_indexes` runs unguarded inside
        # `Database.__new__` -- so the error does not degrade a feature, it stops the service
        # constructing a Database at all. These two were still on auto-generated names with the
        # retention baked into the options, which meant changing `SEEN_TTL_DAYS` from 60 to
        # anything else would have crashed the next boot. That is a config value someone is
        # expected to tune; tuning it must not be a deploy incident.
        #
        # `_ensure_ttl` reconciles instead of asserting: same value -> no-op, different value ->
        # drop and recreate.
        self._ensure_ttl(self.jobs, "expireAt", "expireAt_ttl", 0)
        # seen_jobs ledger: gap-aware repost memory that OUTLIVES the shorter jobs TTL. TTL on
        # last_seen (refreshed each ingest) -> a key not seen for SEEN_TTL_DAYS is forgotten, so
        # its next appearance counts as new.
        self._ensure_ttl(self.seen_jobs, "last_seen", "last_seen_ttl",
                         getattr(Config, "SEEN_TTL_DAYS", 60) * 86400)
        logger.debug("Database indexes created", extra={
            "service": "Database",
            "operation": "index_creation",
            "event_category": "initialization"
        })

    def _dump_model(self, model):
        # Support both Pydantic v2 (model_dump) and v1 (dict)
        if hasattr(model, "model_dump"):
            return model.model_dump(by_alias=True)
        if hasattr(model, "dict"):
            return model.dict(by_alias=True)
        # Fallback: if it's already a dict
        if isinstance(model, dict):
            return model
        raise TypeError("Unsupported model type for dumping to dict.")

    # ------------------------------------------------------------------ RSS feeds
    def upsert_rss_feed(self, feed: RssFeedSchema) -> Optional[Dict]:
        """
        Inserts or updates an RSS feed record in the rss_feeds collection.
        Ensures unique feed IDs and keeps the record up to date.
        """
        data = feed.model_dump(by_alias=True)
        data["updated_at"] = datetime.now(timezone.utc)

        result = self.rss_feeds.find_one_and_update(
            {"_id": data["_id"]},
            {"$set": data},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

        logger.info(
            "RSS feed upserted",
            extra={
                "service": "Database",
                "event_category": "rss",
                "feed_id": feed.id,
                "platform": feed.platform,
                "category": feed.category,
                "status": "upserted",
            },
        )
        return result

    def get_all_active_rss_feeds(self, batch_run_id: Optional[str]) -> List[RssFeedSchema]:
        """Gets all active RSS feeds from the database."""
        query = {"is_active": True}
        start_time = time.time()
        feeds = list(self.rss_feeds.find(query))
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Found active RSS feeds",
            extra={
                "service": "Database",
                "event_category": "rss",
                "count": len(feeds),
                "duration_ms": duration_ms,
                "status": "found",
                "batch_run_id": batch_run_id,
            },
        )
        return [RssFeedSchema(**f) for f in feeds]

    def mark_rss_feed_checked(self, feed_id: str):
        """Updates the last_checked_at timestamp for an RSS feed."""
        self.rss_feeds.update_one(
            {"_id": feed_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )
        logger.info(
            "RSS feed marked checked",
            extra={
                "service": "Database",
                "event_category": "rss",
                "feed_id": feed_id,
                "status": "checked",
            },
        )

    # ------------------------------------------------------------------ Jobs
    def add_jobs(self, jobs: List[JobSchema], per_platform: Optional[dict] = None) -> int:
        """Bulk insert new jobs if they don't already exist (based on job_url).

        `per_platform`, when given, is filled in with the count of rows ACTUALLY INSERTED per
        source. The caller used to derive that breakdown from the survivor list instead, which
        over-counts: `$setOnInsert` is a no-op for an `_id` already present, so a survivor is
        not necessarily a write. Measured on one real ATS run: 278 survivors, 216 inserts --
        the "jobs written" panel read 29% high. `upserted_ids` is keyed by the operation's
        index within its batch, which is what lets us attribute the difference.
        """
        if not jobs:
            return 0

        total_inserted = 0
        BATCH_SIZE = 100

        for i in range(0, len(jobs), BATCH_SIZE):
            batch = jobs[i:i+BATCH_SIZE]
            operations = []
            op_source = []          # parallel to `operations`: which source each op came from
            for job in batch:
                job_dict = self._dump_model(job)
                if job_dict.get("_id"):
                    operations.append(
                        UpdateOne(
                            {"_id": job_dict["_id"]},
                            {"$setOnInsert": job_dict},
                            upsert=True
                        )
                    )
                    op_source.append(str(job_dict.get("source") or "?"))

            if operations:
                result = self.jobs.bulk_write(operations, ordered=False)
                total_inserted += result.upserted_count
                if per_platform is not None:
                    try:
                        for idx in (result.upserted_ids or {}):
                            src = op_source[int(idx)]
                            per_platform[src] = per_platform.get(src, 0) + 1
                    except Exception:
                        # Attribution is observability. Never let it fail a write that
                        # already succeeded.
                        logger.warning("Could not attribute inserts per platform", extra={
                            "service": "Database", "operation": "add_jobs"})

        return total_inserted

    def dedup_and_ledger(self, schemas, now=None, gap_days: Optional[int] = None):
        """Gap-aware ledger dedup (replaces the old jobs-collection dedup + record_reposts).

        For each schema (needs .dedup_key + .source):
          - collapse WITHIN-batch by key, preferring an ATS-sourced member on a collision;
          - a key last seen in the `seen_jobs` ledger within `gap_days` -> DROP (a recent /
            continuous repost we already delivered);
          - a key unseen, or last seen >= gap_days ago -> SURVIVOR (new, or a new-cycle repost
            after a real gap -> treated as fresh, NOT demoted).
        Records the ledger (first_seen/last_seen/repost_count) for EVERY key seen this run.
        Returns (survivors, reposts_dropped). Ledger write is best-effort.
        """
        now = now or datetime.now(timezone.utc)
        gap_days = gap_days if gap_days is not None else getattr(Config, "LEDGER_GAP_DAYS", 21)
        from src.pipeline.quality import is_ats_source

        # within-batch collapse, ATS preferred on collision; keyless kept as-is
        within, keyless = {}, []
        for s in schemas:
            k = getattr(s, "dedup_key", None)
            if not k:
                keyless.append(s)
                continue
            cur = within.get(k)
            if cur is None:
                within[k] = s
            elif is_ats_source(getattr(s, "source", "")) and not is_ats_source(getattr(cur, "source", "")):
                within[k] = s
        keys = list(within.keys())

        # ledger lookup: last_seen + whether the row that claimed the key could ever be delivered
        last_seen, was_dateless = {}, {}
        for i in range(0, len(keys), 500):
            for d in self.seen_jobs.find({"_id": {"$in": keys[i:i + 500]}},
                                         {"last_seen": 1, "dateless": 1}):
                last_seen[d["_id"]] = d.get("last_seen")
                was_dateless[d["_id"]] = bool(d.get("dateless"))

        cutoff = now - timedelta(days=gap_days)
        survivors, reposts = list(keyless), 0
        for k in keys:
            ls = last_seen.get(k)
            if ls is not None and ls.tzinfo is None:
                ls = ls.replace(tzinfo=timezone.utc)
            recent = ls is not None and ls >= cutoff
            # A DATELESS ROW MUST NOT BLOCK A DELIVERABLE ONE.
            #
            # `dedup_key` is company + title, deliberately cross-board, so the same posting from
            # Trakstar and from LinkedIn share a key. Two platforms (tk, hb) publish no posting
            # date at ALL, so their rows are written with published_time=None and the delivery
            # freshness gate can never release them. Measured 2026-09-04: with a plain
            # last_seen check, a dateless row ingested on day 1 claimed the key and the SAME job
            # arriving from LinkedIn on day 2 WITH a date was dropped as a repost -- so a
            # corpus-only platform was silently COSTING deliveries rather than merely not
            # making them.
            #
            # The rescue is deliberately narrow: only a row that carries a date may override,
            # and only a key whose holder was dateless may be overridden. Two dateless rows
            # still dedup against each other, and a dated row still suppresses a later dateless
            # one (that one is undeliverable anyway, so nothing is lost by dropping it).
            if recent and was_dateless.get(k) and self._has_date(within[k]):
                recent = False
            if recent:
                reposts += 1                 # recent / continuous repost -> drop
            else:
                survivors.append(within[k])  # new, or a new-cycle repost after a gap -> fresh

        # Record the ledger for every key seen this run (survivors + reposts). `dateless` is
        # written EVERY time, not $setOnInsert, so a dated row taking over a key clears the flag
        # and the next dated copy is correctly treated as a repost -- the override happens once,
        # not on every run.
        #
        # NOTE the entry is still recorded for a dateless row rather than skipped. Skipping
        # looks tempting (it would remove the suppression outright) but ingest embeds SURVIVORS,
        # not inserts -- so a dateless board with no ledger entry would re-survive and re-embed
        # its whole board on every single poll.
        if keys:
            def _uop(k):
                return ({"_id": k},
                        {"$set": {"last_seen": now,
                                  "dateless": not self._has_date(within[k])},
                         "$inc": {"repost_count": 1},
                         "$setOnInsert": {"first_seen": now}})
            try:
                self.seen_jobs.bulk_write(
                    [UpdateOne(f, u, upsert=True) for f, u in map(_uop, keys)], ordered=False)
            except Exception:
                # mongomock's older bulk builder rejects pymongo's UpdateOne(sort=...) kwarg;
                # fall back to per-doc upserts (still best-effort — never break ingest).
                try:
                    for f, u in map(_uop, keys):
                        self.seen_jobs.update_one(f, u, upsert=True)
                except Exception:
                    logger.exception("seen_jobs ledger write failed", extra={"service": "Database"})
        return survivors, reposts

    @staticmethod
    def _has_date(schema) -> bool:
        """Could this row ever pass the delivery freshness gate?

        That gate is `published_time >= cutoff`, and a null never satisfies `$gte` -- so a row
        with no posting date is stored and then never delivered, however fresh it actually is.
        """
        return getattr(schema, "published_time", None) is not None

    def update_job_status(self, job_id: str, new_status: str, error_message: Optional[str] = None):
        """
        Updates the status of a specific job (e.g., to 'failed' or 'processed').
        Optionally attaches an error message.
        """
        update_doc = {
            "status": new_status,
            "updated_at": datetime.now(timezone.utc)
        }
        if error_message:
            update_doc["error_message"] = error_message

        result = self.jobs.update_one(
            {"_id": job_id},
            {"$set": update_doc}
        )

        if result.matched_count:
            logger.debug(
                "Job status updated",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": job_id,
                    "new_status": new_status,
                    "status": "updated",
                },
            )
        else:
            logger.warning(
                "Job status update failed - not found",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": job_id,
                    "new_status": new_status,
                    "status": "not_found",
                },
            )

    def update_job_details(self, job_id: str, data_dict: Dict):
        """
        Updates a job with the extracted metadata from the AI worker.
        The data_dict should include the new status (e.g., 'processed')
        and the extracted fields (location, job_type, etc.).
        """

        if "updated_at" not in data_dict:
            data_dict["updated_at"] = datetime.now(timezone.utc)

        result = self.jobs.update_one(
            {"_id": job_id},
            {"$set": data_dict}
        )

        if result.matched_count:
            status_val = data_dict.get('status', 'unknown')
            logger.debug(
                "Updated job details",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": job_id,
                    "status": status_val,
                    "status_code": "details_updated",
                },
            )
        else:
            logger.warning(
                "Job details update failed - not found",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": job_id,
                    "status": "not_found",
                },
            )

    def get_pending_job_ids_batch(self, limit: int = 20) -> list[str]:
        """
        Runs the WEIGHTED URGENCY MATRIX to find the best candidate IDs.
        Returns a list of Job IDs (strings).
        Does NOT lock them; locking happens individually later.
        """
        # --- CONFIGURATION ---
        FRESH_THRESHOLD_HOURS = 2.0
        DYING_THRESHOLD_HOURS = 12.0
        MAX_AGE_THRESHOLD_HOURS = 24.0

        HIGH_TRAFFIC_PLATFORMS = ["linkedin", "naukri", "unstop"]
        LOW_TRAFFIC_ATS = [
            "greenhouse", "lever", "workable", "ashby", "workday", "breezy", "wellfound",
            "freshteam", "oracle", "smartrecruiters", "zohorecruit", "keka", "avature",
        ]
        SENSITIVE_PLATFORMS = ["indeed", "icims"]

        HIGH_COMPETITION_CATEGORIES = [
            "Software Engineering & Development",
            "Data Science & AI",
            "Product & Project Management"
        ]

        now = datetime.now(timezone.utc)
        max_age_cutoff_time = now - timedelta(hours=MAX_AGE_THRESHOLD_HOURS)

        # Step 0: Find what we processed last to avoid clustering
        last_job_doc = self.jobs.find_one(
            {"processing_started_at": {"$exists": True}},
            sort=[("processing_started_at", -1)],
            projection={"source": 1}
        )
        last_source = last_job_doc["source"] if last_job_doc and "source" in last_job_doc else None

        pipeline = [
            # 1. Filter viable jobs
            {
                "$match": {
                    "status": "pending",
                    "added_at": { "$gte": max_age_cutoff_time }
                }
            },

            # 2. Calculate Metrics
            {
                "$addFields": {
                    "age_hours": {
                        "$divide": [
                            {"$subtract": [now, "$added_at"]},
                            1000 * 60 * 60
                        ]
                    },
                }
            },

            # 3. Assign Scores
            {
                "$addFields": {
                    # Category Modifier
                    "category_score": {
                        "$cond": {
                            "if": { "$in": ["$category", HIGH_COMPETITION_CATEGORIES] },
                            "then": 10,
                            "else": 0
                        }
                    },
                    # A. Time Score (Base Priority)
                    "time_score": {
                        "$switch": {
                            "branches": [
                                { "case": {"$lte": ["$age_hours", FRESH_THRESHOLD_HOURS]}, "then": 10 },
                                { "case": {"$gte": ["$age_hours", DYING_THRESHOLD_HOURS]}, "then": 20 }
                            ],
                            "default": 50
                        }
                    },

                    # B. Platform Modifier
                    "platform_modifier": {
                        "$switch": {
                            "branches": [
                                { "case": { "$in": ["$source", HIGH_TRAFFIC_PLATFORMS] }, "then": -5 },
                                { "case": { "$in": ["$source", LOW_TRAFFIC_ATS] }, "then": 10 }
                            ],
                            "default": 0
                        }
                    },

                    # C. Consecutive Penalty
                    "consecutive_penalty": {
                        "$cond": {
                            "if": {
                                "$and": [
                                    { "$in": ["$source", SENSITIVE_PLATFORMS] },
                                    { "$eq": ["$source", last_source] }
                                ]
                            },
                            "then": 40,
                            "else": 0
                        }
                    },

                    # D. Entropy
                    "entropy": { "$rand": {} }
                }
            },

            # 4. Calculate Final Weighted Score
            {
                "$addFields": {
                    "final_priority_score": {
                        "$add": ["$time_score", "$platform_modifier", "$consecutive_penalty", "$entropy", "$category_score"]
                    }
                }
            },

            # 5. Sort by Final Score
            { "$sort": { "final_priority_score": 1 } },

            # 6. Limit & Project
            { "$limit": limit },
            { "$project": {"_id": 1} }
        ]

        results = list(self.jobs.aggregate(pipeline))
        return [str(doc["_id"]) for doc in results]

    def lock_specific_job(self, job_id: str) -> Optional[JobSchema]:
        """
        Atomically attempts to lock a specific job ID.
        Returns the Job object if successful, None if already taken/processed.
        """
        try:
            locked_job_doc = self.jobs.find_one_and_update(
                {
                    "_id": job_id,
                    "status": "pending"
                },
                {
                    "$set": {
                        "status": "processing",
                        "processing_started_at": datetime.now(timezone.utc)
                    }
                },
                return_document=ReturnDocument.AFTER,
            )

            if locked_job_doc:
                return JobSchema(**locked_job_doc)

            return None

        except Exception as e:
            logger.error(f"Error locking specific job {job_id}: {e}")
            return None

    def cleanup_stuck_jobs(self, timeout_hours: int = 1):
        """
        Finds jobs stuck in 'processing' for too long and resets them to 'failed'.
        This is a safety measure for worker crashes.
        """
        stuck_time = datetime.now(timezone.utc) - timedelta(hours=timeout_hours)

        result = self.jobs.update_many(
            {
                "status": "processing",
                "processing_started_at": {"$lt": stuck_time}
            },
            {
                "$set": {
                    "status": "failed",
                    "error_message": "Job stuck in processing (timeout).",
                }
            },
        )
        if result.modified_count > 0:
            logger.warning(
                "Janitor failed stuck jobs",
                extra={
                    "service": "Database",
                    "event_category": "janitor",
                    "failed_count": result.modified_count,
                    "status": "stuck_jobs_failed",
                },
            )

    def clear_expired_jobs(self, days_old: int = 15):
        """
        Finds and permanently deletes jobs older than a specified number of days.
        (Superseded by the Mongo TTL index on expireAt in Phase 1 Stage I.)
        """
        try:
            # 1. Calculate the cutoff date
            cutoff_date = datetime.now(timezone.utc) - timedelta(days=days_old)

            # 2. Define the filter for jobs older than the cutoff
            filter_query = {
                "published_time": {"$lt": cutoff_date}
            }

            # 3. Delete the matching documents
            start_time = time.time()
            logger.info(
                "Janitor clearing expired jobs",
                extra={
                    "service": "Database",
                    "event_category": "janitor",
                    "days_old": days_old,
                    "status": "starting",
                },
            )
            result = self.jobs.delete_many(filter_query)

            duration_ms = int((time.time() - start_time) * 1000)
            if result.deleted_count > 0:
                logger.info(
                    "Janitor cleared expired jobs",
                    extra={
                        "service": "Database",
                        "event_category": "janitor",
                        "deleted_count": result.deleted_count,
                        "duration_ms": duration_ms,
                        "status": "cleared",
                    },
                )
            else:
                logger.info(
                    "Janitor found no expired jobs",
                    extra={
                        "service": "Database",
                        "event_category": "janitor",
                        "deleted_count": 0,
                        "duration_ms": duration_ms,
                        "status": "none_found",
                    },
                )

            return result.deleted_count

        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000) if 'start_time' in locals() else None
            logger.exception(
                "Janitor expired job cleanup error",
                extra={
                    "service": "Database",
                    "event_category": "janitor",
                    "days_old": days_old,
                    "duration_ms": duration_ms,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                    "status": "error",
                },
                exc_info=True,
            )
            return 0

    def get_recent_failed_jobs(self, max_count: int = 20, within_hours: list[int] = [1, 2]) -> list[JobSchema]:
        """
        Fetches jobs that failed recently within a specific time window.
        Default: Failed between 1 and 2 hours ago.
        """
        now = datetime.now(timezone.utc)

        # "start" is the older time (e.g., 2 hours ago), "end" is the newer time (e.g., 1 hour ago)
        end_time = now - timedelta(hours=within_hours[0])
        start_time = now - timedelta(hours=within_hours[1])

        query = {
            "status": "failed",
            # We look at processing_started_at to determine when it failed recently
            "processing_started_at": {
                "$gte": start_time,
                "$lte": end_time
            }
        }

        # Sort by published_time ASC (retry the ones that failed longest ago first within the window)
        cursor = self.jobs.find(query).sort("published_time", 1).limit(max_count)

        return [JobSchema(**doc) for doc in cursor]

    # ------------------------------------------------------------------ Source health + circuit breaker
    def record_source_health(self, source: str, ok: bool, counts: Optional[Dict] = None,
                             error: Optional[str] = None, fail_threshold: int = 3,
                             cooldown_minutes: int = 60) -> Dict:
        """Upsert per-source health AND drive the circuit breaker (Phase 3).

        On success: reset the failure streak + clear any cooldown.
        On failure: increment the streak; when it reaches fail_threshold, OPEN the breaker
        (disabled_until = now + cooldown) so the orchestrator skips the source until it
        expires — no wasted fetches on a wedged source.
        Returns {consecutive_failures, disabled_until, tripped} (tripped=True on the run
        that opens the breaker, so the caller fires exactly one alert)."""
        now = datetime.now(timezone.utc)
        if ok:
            self.source_health.update_one({"_id": source}, {"$set": {
                "last_run": now, "ok": True, "counts": counts or {}, "error": None,
                "consecutive_failures": 0, "disabled_until": None,
            }}, upsert=True)
            return {"consecutive_failures": 0, "disabled_until": None, "tripped": False}

        doc = self.source_health.find_one_and_update(
            {"_id": source},
            {"$set": {"last_run": now, "ok": False, "error": error},
             "$inc": {"consecutive_failures": 1}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        fails = (doc or {}).get("consecutive_failures", 1)
        existing = (doc or {}).get("disabled_until")
        if existing and existing.tzinfo is None:
            existing = existing.replace(tzinfo=timezone.utc)
        already_open = bool(existing and existing > now)
        tripped = False
        disabled_until = existing
        if fails >= fail_threshold and not already_open:
            disabled_until = now + timedelta(minutes=cooldown_minutes)
            self.source_health.update_one({"_id": source},
                                          {"$set": {"disabled_until": disabled_until}})
            tripped = True
        return {"consecutive_failures": fails, "disabled_until": disabled_until, "tripped": tripped}

    def is_source_in_cooldown(self, source: str) -> bool:
        """True if the circuit breaker is currently OPEN for this source (skip the run)."""
        doc = self.source_health.find_one({"_id": source}, {"disabled_until": 1})
        du = (doc or {}).get("disabled_until")
        if du and du.tzinfo is None:
            du = du.replace(tzinfo=timezone.utc)
        return bool(du and du > datetime.now(timezone.utc))
