from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timezone, timedelta
import time
from types import SimpleNamespace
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
                "socketTimeoutMS": Config.MONGO_SOCKET_TIMEOUT_MS,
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
            cls._instance.source_health = cls._instance.db["source_health"]
            # Per-listing memory (novelty, revisions, episodes, repost clock) lives in SQLite on
            # the OCI volume, not in Atlas. See src/database/listing_memory.py.
            from src.database.listing_memory import ListingMemory
            cls._instance.listings = ListingMemory()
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
        self.jobs.create_index([("dedup_key", ASCENDING)], sparse=True)
        self.jobs.create_index([("source_listing_key", ASCENDING)], unique=True, sparse=True,
                               name="source_listing_key_unique")
        self.jobs.create_index([("deliverable_until", ASCENDING), ("delivered", ASCENDING)],
                               sparse=True, name="delivery_boundary")
        # Phase 1 delivery poll: {status: processed, delivered: false}. The `delivered`
        # field and the `expireAt` TTL index land in Stage G / Stage I; this index is
        # prepared here so the delivery worker's poll is covered from day one.
        self.jobs.create_index([("status", ASCENDING), ("delivered", ASCENDING)])
        # Dead since 2026-09-04: `category` no longer exists on a job, so this compound index
        # can never be used and costs a write on every insert plus its share of the M0 index
        # budget. Dropped best-effort, same as the one below -- a failure to drop costs a little
        # disk and nothing else.
        try:
            self.jobs.drop_index("status_1_category_1")
        except Exception:
            pass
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
        # Legacy indexes no current query uses (2026-09-30, M0 space): the ascending twin of
        # status_1_processing_started_at_-1, and a plain `location` index that the bot's only
        # location query -- an unanchored case-insensitive regex -- cannot use.
        for legacy in ("status_1_processing_started_at_1", "location_1"):
            try:
                self.jobs.drop_index(legacy)
            except Exception:
                pass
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
    def filter_detail_candidates(self, candidates, *, now=None):
        """Return native listing keys that still require a mandatory detail request.

        Discovery adapters call this once per fetched batch after identity/location/freshness
        checks and before writing SQLite detail debt.  The durable listing memory is the
        authority, so losing the local detail queue does not refetch descriptions for every open
        job. A changed title or location is a material listing revision and is allowed through.
        The same write advances cheap observation state only. It never marks the detail
        processed or advances delivery/campaign clocks, so a failed detail or ingest remains
        retryable.
        """
        return self.listings.filter_detail_candidates(candidates, now=now)

    def classify_listing_stubs(self, stubs, *, now=None):
        """One bulk novelty read and one bulk observation write for an ingest batch.

        This is A07's durable source-listing state and A25's cheap gate. It intentionally
        precedes JobSchema construction and never uses the expiring jobs collection as novelty
        memory. The returned mapping is keyed by source_listing_key; unresolved observations use
        their caller-provided observation key.
        """
        return self.listings.classify_listing_stubs(stubs, now=now)

    def mark_source_listings_processed(self, schemas, *, now=None):
        self.listings.mark_processed(schemas, now=now)

    def start_listing_memory_import(self):
        """Copy the old Atlas `source_listings` + `seen_jobs` into SQLite, once, in the background.

        A no-op after it has finished (a marker row in the SQLite file). Fail-open: if it fails,
        the feed runs on an empty memory, which costs extra detail requests, and the next boot
        retries. The Atlas collections are dropped by the operator only after this reports
        `listing_memory_import_complete`.
        """
        import threading
        if self.listings.get_meta("mongo_import_done"):
            return None

        def _run():
            try:
                self.listings.import_from_mongo(self.db["source_listings"], self.db["seen_jobs"])
            except Exception:
                logger.exception("Listing memory import failed; will retry on next boot", extra={
                    "event": "listing_memory_import_failed", "service": "ListingMemory"})

        thread = threading.Thread(target=_run, name="listing-memory-import", daemon=True)
        thread.start()
        return thread

    def add_jobs(self, jobs: List[JobSchema], per_platform: Optional[dict] = None,
                 inserted_ids: Optional[set] = None,
                 accepted_ids: Optional[set] = None,
                 revised_ids: Optional[set] = None,
                 new_episode_ids: Optional[set] = None,
                 now: Optional[datetime] = None) -> int:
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
        now = now or datetime.now(timezone.utc)

        total_inserted = 0
        BATCH_SIZE = 100

        for i in range(0, len(jobs), BATCH_SIZE):
            batch = jobs[i:i+BATCH_SIZE]
            operations = []
            op_source = []          # parallel to `operations`: which source each op came from
            op_job_ids = []
            revisions = []
            episodes = []
            for job in batch:
                job_dict = self._dump_model(job)
                if job_dict.get("_id"):
                    if job_dict.get("listing_decision") == "material_revision":
                        revisions.append((job, job_dict))
                    elif job_dict.get("listing_decision") == "new_episode":
                        episodes.append((job, job_dict))
                    else:
                        operations.append(UpdateOne(
                            {"_id": job_dict["_id"]},
                            {"$setOnInsert": job_dict},
                            upsert=True
                        ))
                        op_source.append(str(job_dict.get("source") or "?"))
                        op_job_ids.append(str(job_dict["_id"]))

            if operations:
                try:
                    result = self.jobs.bulk_write(operations, ordered=False)
                except TypeError:
                    # mongomock may lag pymongo's UpdateOne signature. Keep production on one
                    # unordered bulk command while preserving real write semantics in tests.
                    upserted_ids = {}
                    for index, op in enumerate(operations):
                        one = self.jobs.update_one(op._filter, op._doc, upsert=op._upsert)
                        if getattr(one, "upserted_id", None) is not None:
                            upserted_ids[index] = one.upserted_id
                    result = SimpleNamespace(
                        upserted_count=len(upserted_ids), upserted_ids=upserted_ids)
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
                if inserted_ids is not None:
                    for idx in (result.upserted_ids or {}):
                        inserted_ids.add(op_job_ids[int(idx)])
                if accepted_ids is not None:
                    for idx in (result.upserted_ids or {}):
                        accepted_ids.add(op_job_ids[int(idx)])

            # A material revision is storage-only. Preserve delivery state and never use a
            # successful/missing update as immediate-push permission.
            for _job, job_dict in revisions:
                mutable = dict(job_dict)
                for field in ("_id", "first_seen", "added_at", "delivered",
                              "delivery_episode_id"):
                    mutable.pop(field, None)
                result = self.jobs.update_one({"_id": job_dict["_id"]}, {"$set": mutable})
                if getattr(result, "matched_count", 0) and revised_ids is not None:
                    revised_ids.add(str(job_dict["_id"]))

            # A genuine return after the gap is a new delivery episode. The episode ID was
            # durably elected by source-listing classification; conditional update/upsert makes
            # concurrent observations elect one accepted writer.
            for job, job_dict in episodes:
                listing_key = job_dict.get("source_listing_key")
                episode_id = str(self.listings.pending_episode(listing_key, now=now) or "")
                if not episode_id:
                    logger.error("New delivery episode missing durable identity", extra={
                        "event": "delivery_episode_identity_missing", "service": "Database"})
                    continue
                delivery_suppressed = bool(job_dict.get("delivered"))
                job_dict["delivery_episode_id"] = episode_id
                # Keep the row invisible to the ordinary delivery sweep until the source
                # transition is durably elected. This closes the cross-collection crash gap.
                job_dict["delivery_episode_state"] = "pending"
                job_dict["delivered"] = True
                setattr(job, "delivery_episode_id", episode_id)
                setattr(job, "delivery_episode_state", "pending")
                mutable = dict(job_dict)
                mutable.pop("_id", None)
                try:
                    updated = self.jobs.update_one(
                        {"_id": job_dict["_id"], "delivery_episode_id": {"$ne": episode_id}},
                        {"$set": mutable}, upsert=False,
                    )
                    if not getattr(updated, "matched_count", 0):
                        try:
                            self.jobs.update_one(
                                {"_id": job_dict["_id"]},
                                {"$setOnInsert": job_dict}, upsert=True,
                            )
                        except DuplicateKeyError:
                            # Another observer installed the same stable-ID episode.
                            pass
                except Exception:
                    from src import metrics
                    metrics.listing_storage_dispositions.labels(
                        "episode_transition_failed").inc()
                    raise

                durable = self.jobs.find_one(
                    {"_id": job_dict["_id"], "delivery_episode_id": episode_id},
                    {"_id": 1, "delivery_episode_state": 1},
                )
                if not durable:
                    from src import metrics
                    metrics.listing_storage_dispositions.labels(
                        "episode_transition_failed").inc()
                    logger.error("New delivery episode was not durably recreated", extra={
                        "event": "delivery_episode_write_missing", "service": "Database"})
                    continue

                claim_won = self.listings.claim_episode(listing_key, episode_id, now=now)
                listing_state = self.listings.episode_state(listing_key, now=now)
                if (listing_state.get("pending_episode_id") != episode_id
                        or listing_state.get("episode_transition_claim_id") != episode_id):
                    continue

                # Any retry may finish an elected transition, but only the atomic claimant is
                # returned as immediate-delivery permission. The pending-state predicate makes
                # completion idempotent and prevents a late retry from resetting a sent row.
                self.jobs.update_one(
                    {"_id": job_dict["_id"], "delivery_episode_id": episode_id,
                     "delivery_episode_state": "pending"},
                    {"$set": {"delivery_episode_state": "ready",
                              "delivered": delivery_suppressed}},
                )
                ready = self.jobs.find_one(
                    {"_id": job_dict["_id"], "delivery_episode_id": episode_id,
                     "delivery_episode_state": "ready"}, {"_id": 1})
                if not ready:
                    from src import metrics
                    metrics.listing_storage_dispositions.labels(
                        "episode_transition_failed").inc()
                    continue

                finalized = self.listings.finalize_episode(
                    listing_key, episode_id, job_dict.get("summary_fingerprint"), now=now)
                if not finalized:
                    continue
                if not claim_won:
                    # A recovery completed another process's durable claim. The normal delivery
                    # worker owns it; do not mint a second immediate handoff.
                    continue
                total_inserted += 1
                if per_platform is not None:
                    source = str(job_dict.get("source") or "?")
                    per_platform[source] = per_platform.get(source, 0) + 1
                if accepted_ids is not None:
                    accepted_ids.add(str(job_dict["_id"]))
                if new_episode_ids is not None:
                    new_episode_ids.add(str(job_dict["_id"]))

        return total_inserted

    def dedup_and_ledger(self, schemas, now=None, gap_days: Optional[int] = None, *,
                         record: bool = True):
        """Gap-aware ledger dedup (replaces the old jobs-collection dedup + record_reposts).

        For each schema (needs .dedup_key + .source):
          - collapse WITHIN-batch by key, preferring an ATS-sourced member on a collision;
          - a key with a delivery-eligible sighting within `gap_days` -> DROP (a recent /
            continuous repost that entered the delivery pipeline);
          - a key with no such sighting, or one older than `gap_days` -> SURVIVOR.

        Observation and delivery suppression are deliberately separate. An ATS can expose a job
        for months and may first be discovered after its 24-hour delivery window. That stale
        sighting updates ``last_seen`` for diagnostics, but MUST NOT suppress a later fresh
        LinkedIn/Indeed copy of the same opening. The old implementation used ``last_seen`` for
        both facts, so every stale ATS poll renewed the suppression clock forever.

        Records first/last observation for every key. ``last_delivery_eligible_at`` advances only
        for a row whose real publish time is still inside the delivery window.
        Returns (survivors, reposts_dropped). Ledger write is best-effort.
        """
        now = now or datetime.now(timezone.utc)
        gap_days = gap_days if gap_days is not None else getattr(Config, "LEDGER_GAP_DAYS", 21)
        from src.pipeline.quality import is_ats_source

        max_age = timedelta(hours=float(getattr(Config, "MAX_DELIVER_AGE_HOURS", 24)))

        def _delivery_eligible(schema):
            # ``delivered=True`` is also how ingest-only sources are represented before write.
            if bool(getattr(schema, "delivered", False)):
                return False
            published = getattr(schema, "published_time", None)
            deliverable_until = getattr(schema, "deliverable_until", None)
            if published is None:
                return False
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            # Rolling migration: old rows/test fixtures predate the central freshness
            # contract. Their historical exact-time rule remains the fallback only when the
            # persisted per-source boundary is absent.
            if deliverable_until is None:
                deliverable_until = published + max_age
            if deliverable_until.tzinfo is None:
                deliverable_until = deliverable_until.replace(tzinfo=timezone.utc)
            return published - timedelta(minutes=5) <= now <= deliverable_until

        # Within-batch collapse. A fresh delivery-eligible copy beats a stale one; ATS source
        # quality is only the tie-breaker. Otherwise a stale ATS row can hide a fresh aggregator
        # row in the very batch where the latter should be rescued.
        within, keyless = {}, []
        for s in schemas:
            k = getattr(s, "source_listing_key", None) or getattr(s, "dedup_key", None)
            if not k:
                keyless.append(s)
                continue
            cur = within.get(k)
            if cur is None:
                within[k] = s
            else:
                candidate_fresh = _delivery_eligible(s)
                current_fresh = _delivery_eligible(cur)
                if candidate_fresh and not current_fresh:
                    within[k] = s
                elif (candidate_fresh == current_fresh
                      and is_ats_source(getattr(s, "source", ""))
                      and not is_ats_source(getattr(cur, "source", ""))):
                    within[k] = s
        keys = list(within.keys())

        # Only prior delivery-eligible sightings suppress cross-source copies. Do not fall back to
        # legacy ``last_seen``: that field is contaminated by stale polls, which is the defect
        # this migration fixes. The trade-off is one possible duplicate immediately after deploy,
        # which is safer than up to 21 days of silent recall loss.
        # The clock lives on the listing row (the former `seen_jobs` collection, merged
        # 2026-09-30).
        last_delivery_eligible = self.listings.delivery_eligible_at(keys, now=now)

        cutoff = now - timedelta(days=gap_days)
        survivors, reposts = list(keyless), 0
        for k in keys:
            ls = last_delivery_eligible.get(k)
            if ls is not None and ls.tzinfo is None:
                ls = ls.replace(tzinfo=timezone.utc)
            if ls is not None and ls >= cutoff:
                reposts += 1                 # recent / continuous repost -> drop
            else:
                survivors.append(within[k])  # new, or a new-cycle repost after a gap -> fresh

        if record:
            self.record_seen_jobs(list(within.values()), now=now)
        return survivors, reposts

    def record_seen_jobs(self, schemas, *, now=None) -> None:
        """Record observations only after the corresponding job write succeeded.

        Dedup must inspect the ledger before writing jobs, but advancing the ledger before the
        jobs write creates a loss window: a failed insert is treated as a repost on retry. The
        pipeline therefore calls ``dedup_and_ledger(record=False)``, commits jobs, then invokes
        this method. Direct/test callers keep the historical atomic-looking API via
        ``record=True``.
        """
        now = now or datetime.now(timezone.utc)
        max_age = timedelta(hours=float(getattr(Config, "MAX_DELIVER_AGE_HOURS", 24)))
        by_key = {}
        for schema in schemas:
            key = getattr(schema, "source_listing_key", None) or getattr(schema, "dedup_key", None)
            if key:
                by_key[str(key)] = schema
        if not by_key:
            return

        def _delivery_eligible(schema):
            if bool(getattr(schema, "delivered", False)):
                return False
            published = getattr(schema, "published_time", None)
            deliverable_until = getattr(schema, "deliverable_until", None)
            if published is None:
                return False
            if published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            if deliverable_until is None:
                deliverable_until = published + max_age
            if deliverable_until.tzinfo is None:
                deliverable_until = deliverable_until.replace(tzinfo=timezone.utc)
            return published - timedelta(minutes=5) <= now <= deliverable_until

        # Only the delivery clock is ever read back. The old `seen_jobs` row also counted
        # sightings (`repost_count`, `first_seen`, `last_seen`); nothing read them.
        eligible = [key for key, schema in by_key.items() if _delivery_eligible(schema)]
        try:
            self.listings.record_delivery_eligible(eligible, now=now)
        except Exception:
            # Best-effort, as before: a missed clock can cost one duplicate, never a lost job.
            logger.exception("Listing delivery clock write failed", extra={
                "service": "Database"})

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
                        "$add": ["$time_score", "$platform_modifier", "$consecutive_penalty", "$entropy"]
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
                             cooldown_minutes: int = 60,
                             outcome: Optional[str] = None) -> Dict:
        """Upsert per-source health AND drive the circuit breaker (Phase 3).

        On success: reset the failure streak + clear any cooldown.
        On failure: increment the streak; when it reaches fail_threshold, OPEN the breaker
        (disabled_until = now + cooldown) so the orchestrator skips the source until it
        expires — no wasted fetches on a wedged source.
        Returns {consecutive_failures, disabled_until, tripped} (tripped=True on the run
        that opens the breaker, so the caller fires exactly one alert)."""
        now = datetime.now(timezone.utc)
        outcome = outcome or ("success" if ok else "failure")
        if outcome in {"degraded", "deferred"}:
            # Provider-local degradation and capacity deferral are useful run state, but
            # neither is evidence that the entire adapter is dead.  Preserve the existing
            # streak/cooldown instead of falsely resetting or incrementing it.
            existing = self.source_health.find_one({"_id": source}) or {}
            self.source_health.update_one({"_id": source}, {"$set": {
                "last_run": now, "ok": True, "outcome": outcome,
                "counts": counts or {}, "error": error,
            }}, upsert=True)
            return {"consecutive_failures": existing.get("consecutive_failures", 0),
                    "disabled_until": existing.get("disabled_until"), "tripped": False}
        if ok:
            self.source_health.update_one({"_id": source}, {"$set": {
                "last_run": now, "ok": True, "outcome": outcome,
                "counts": counts or {}, "error": None,
                "consecutive_failures": 0, "disabled_until": None,
            }}, upsert=True)
            return {"consecutive_failures": 0, "disabled_until": None, "tripped": False}

        doc = self.source_health.find_one_and_update(
            {"_id": source},
            {"$set": {"last_run": now, "ok": False, "outcome": outcome,
                      "error": error},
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
