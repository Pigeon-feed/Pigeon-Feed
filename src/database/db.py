from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from datetime import datetime, timezone, timedelta
import time
from typing import Optional, List, Dict, Set
from src.config import logger, Config
from src.database.schemas import (
    ContentItemSchema,
    ChannelSchema,
    TelegramUserSchema,
    KeywordSchema,
    RssFeedSchema,
    JobSchema,
)

class Database:
    """
    Handles all interactions with MongoDB for the content pipeline.
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(Database, cls).__new__(cls)
            cls._instance.client = MongoClient(Config.MONGO_URI)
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
            cls._instance.channels = cls._instance.db["channels"]
            cls._instance.content_items = cls._instance.db["content_items"]
            cls._instance.keywords = cls._instance.db["keywords"]
            cls._instance.telegram_users = cls._instance.db["telegram_users"]
            cls._instance.digests = cls._instance.db["digests"]
            cls._instance.context_store = cls._instance.db["context_store"]
            cls._instance.rss_feeds = cls._instance.db["rss_feeds"]
            cls._instance.jobs = cls._instance.db["jobs"]
            cls._instance._create_indexes()
            logger.info("Database initialized with indexes", extra={
                "service": "Database",
                "database_name": "content_pipeline",
                "event_category": "initialization",
                "status": "success"
            })
        return cls._instance

    def _create_indexes(self):
        self.channels.create_index([("is_active", ASCENDING)])
        self.content_items.create_index(
            [
                ("status", ASCENDING),
                ("priority", DESCENDING),
                ("added_at", ASCENDING),
            ]
        )
        self.content_items.create_index([("channel_username", ASCENDING)])
        self.keywords.create_index(
            [("is_active", DESCENDING), ("last_checked_at", DESCENDING)]
        )
        self.rss_feeds.create_index(
            [("is_active", DESCENDING), ("last_checked_at", ASCENDING)]
        )
        self.jobs.create_index([("job_url", ASCENDING)], unique=True)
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
        logger.debug("Database indexes created", extra={
            "service": "Database",
            "operation": "index_creation",
            "event_category": "initialization"
        })

    def get_undigested_items_for_digest(self, 
                                    max_items: int = 25, 
                                    hours_back: int = 48,
                                    min_per_platform: int = 5) -> List[Dict]:
        """
        Selects a balanced set of completed, undigested content items for the next digest.

        Strategy:
        - Fetches items completed within the last `hours_back` hours.
        - Balances between Twitter and Instagram.
        - Prioritizes newer and higher-priority items.
        - Capped to `max_items` total.
        """

        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours_back)
        
        query_base = {
            "status": "completed",
            "processed_at": {"$gte": cutoff_time},
            "is_digested": False,
        }

        # Fetch a mix of recent items by platform
        platforms = ["twitter", "instagram"]
        selected_items = []

        start_time = time.time()
        for platform in platforms:
            platform_query = {**query_base, "platform": platform}
            platform_items = list(
                self.content_items.find(platform_query)
                .sort([("priority", DESCENDING), ("processed_at", DESCENDING)])
                .limit(min_per_platform)
            )
            selected_items.extend(platform_items)
            duration_ms = int((time.time() - start_time) * 1000)
            logger.info(
                "Selected platform sample for digest",
                extra={
                    "service": "Database",
                    "event_category": "digest_selection",
                    "platform": platform,
                    "selected_count": len(platform_items),
                    "duration_ms": duration_ms,
                    "status": "sample_collected",
                },
            )

        # Fill remaining slots with highest priority overall
        if len(selected_items) < max_items:
            remaining_slots = max_items - len(selected_items)
            fill_query = {**query_base, "platform": {"$nin": [i["platform"] for i in selected_items]}}
            filler_items = list(
                self.content_items.find(fill_query)
                .sort([("priority", DESCENDING), ("processed_at", DESCENDING)])
                .limit(remaining_slots)
            )
            selected_items.extend(filler_items)
            duration_ms = int((time.time() - start_time) * 1000)
            logger.info(
                "Added filler items for digest",
                extra={
                    "service": "Database",
                    "event_category": "digest_selection",
                    "added_count": len(filler_items),
                    "duration_ms": duration_ms,
                    "status": "fill_added",
                },
            )

        # Deduplicate and clip to max_items
        seen = set()
        final_items = []
        for item in selected_items:
            if item["_id"] not in seen:
                final_items.append(item)
                seen.add(item["_id"])
            if len(final_items) >= max_items:
                break

        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Finalized items for digest",
            extra={
                "service": "Database",
                "event_category": "digest_selection",
                "final_count": len(final_items),
                "duration_ms": duration_ms,
                "status": "finalized",
            },
        )
        return final_items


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

    # Telegram User Methods
    def add_telegram_user(self, user: TelegramUserSchema):
        """Adds a new Telegram user or updates their details if they already exist."""
        user_dict = self._dump_model(user)

        if "subscribed_at" in user_dict:
            del user_dict["subscribed_at"]

        self.telegram_users.update_one(
            {"_id": user.chat_id},
            {
                "$set": user_dict,
                "$setOnInsert": {"subscribed_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )
        logger.info(
            "Telegram user saved/updated",
            extra={
                "service": "Database",
                "event_category": "telegram_user",
                "chat_id": user.chat_id,
                "status": "saved",
            },
        )

    def set_telegram_user_active_status(self, chat_id: int, is_active: bool):
        """Sets a user's active status (e.g., to False if they block the bot)."""
        self.telegram_users.update_one(
            {"_id": chat_id}, {"$set": {"is_active": is_active}}
        )
        status = "activated" if is_active else "deactivated"
        logger.info(
            "Telegram user active status changed",
            extra={
                "service": "Database",
                "event_category": "telegram_user",
                "chat_id": chat_id,
                "status": status,
            },
        )

    def get_all_active_chat_ids(self) -> Set[int]:
        """Returns a set of all chat_ids for active users."""
        cursor = self.telegram_users.find({"is_active": True}, {"_id": 1})
        return {user["_id"] for user in cursor}

    def add_channel(self, channel: ChannelSchema):
        """Adds a new channel or updates an existing one."""
        channel_dict = self._dump_model(channel)
        channel_id = channel_dict.get("_id")
        if channel_id is None:
            raise ValueError("Channel object must provide an '_id' field.")

        self.channels.update_one(
            {"_id": channel_id}, {"$set": channel_dict}, upsert=True
        )
        logger.info(
            "Channel saved/updated",
            extra={
                "service": "Database",
                "event_category": "channel",
                "channel_id": channel_id,
                "status": "saved",
            },
        )

    def add_keyword(self, keyword: KeywordSchema):
        """Adds a new keyword or updates an existing one."""
        keyword_dict = self._dump_model(keyword)
        keyword_id = keyword_dict.get("_id")
        if keyword_id is None:
            raise ValueError("Keyword object must provide an '_id' field.")

        self.keywords.update_one(
            {"_id": keyword_id}, {"$set": keyword_dict}, upsert=True
        )
        logger.info(
            "Keyword saved/updated",
            extra={
                "service": "Database",
                "event_category": "keyword",
                "keyword_id": keyword_id,
                "status": "saved",
            },
        )

    def get_due_channels(self, platform: str = "instagram") -> List[ChannelSchema]:
        """Gets all active channels due for a check."""
        start_time = time.time()
        now = datetime.now(timezone.utc)
        query = {
            "platform": platform,
            "is_active": True,
            "$or": [
                {"last_checked_at": None},
                {
                    "$expr": {
                        "$lte": [
                            {
                                "$dateAdd": {
                                    "startDate": "$last_checked_at",
                                    "unit": "hour",
                                    "amount": {
                                        "$ifNull": ["$fetch_frequency_hours", 6]
                                    },
                                }
                            },
                            now,
                        ]
                    }
                },
            ],
        }
        channels = list(self.channels.find(query).sort("priority", DESCENDING))
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Found due channels",
            extra={
                "service": "Database",
                "event_category": "discovery",
                "platform": platform,
                "count": len(channels),
                "duration_ms": duration_ms,
                "status": "found",
            },
        )
        return [ChannelSchema(**c) for c in channels]

    def filter_existing_ids(self, item_ids: List[str]) -> Set[str]:
        """
        Checks a list of item IDs against the database.
        Returns a set of the IDs that ALREADY EXIST.
        Args:
            item_ids: A list of post item IDs (e.g., ['Cq...','Cr...'])
        Returns:
            A set containing only the item IDs from the input list that
            are already present in the 'content_items' collection.
        """
        if not item_ids:
            return set()

        start_time = time.time()
        try:
            # The query finds all documents where the _id is in our list of item IDs.
            # The projection {'_id': 1} makes this very fast as it only returns the ID field.
            cursor = self.db.content_items.find({"_id": {"$in": item_ids}}, {"_id": 1})
            existing_codes = {item["_id"] for item in cursor}
            duration_ms = int((time.time() - start_time) * 1000)
            logger.info(
                "Filtered existing IDs",
                extra={
                    "service": "Database",
                    "event_category": "dedupe",
                    "checked_count": len(item_ids),
                    "existing_count": len(existing_codes),
                    "duration_ms": duration_ms,
                    "status": "completed",
                },
            )
            return existing_codes
        except Exception as e:
            duration_ms = int((time.time() - start_time) * 1000)
            logger.exception(
                "Failed to filter existing item IDs",
                extra={
                    "service": "Database",
                    "event_category": "dedupe",
                    "checked_count": len(item_ids),
                    "duration_ms": duration_ms,
                    "error_type": type(e).__name__,
                    "error_details": str(e),
                    "status": "failed",
                },
                exc_info=True,
            )
            return set()

    def update_channel_after_fetch(self, channel_id: str, last_item_id: Optional[str]):
        """Update channel with last fetch info."""
        if last_item_id is None:
            self.mark_channel_checked(channel_id)
            return

        self.channels.update_one(
            {"_id": channel_id},
            {
                "$set": {
                    "last_checked_at": datetime.now(timezone.utc),
                    "last_fetched_id": last_item_id,
                }
            },
        )

    def mark_channel_checked(self, channel_id: str):
        self.channels.update_one(
            {"_id": channel_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )

    def add_content_items(self, items: List[ContentItemSchema]) -> int:
        """Bulk insert content items if not already existing."""
        if not items:
            return 0

        operations = []
        for item in items:
            item_dict = self._dump_model(item)
            item_id = item_dict.get("_id")
            if item_id is None:
                logger.debug("Skipping content item without _id.")
                continue
            operations.append(
                UpdateOne({"_id": item_id}, {"$setOnInsert": item_dict}, upsert=True)
            )

        if not operations:
            return 0

        start_time = time.time()
        result = self.content_items.bulk_write(operations, ordered=False)
        inserted = getattr(result, "upserted_count", 0)
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Bulk content items upsert completed",
            extra={
                "service": "Database",
                "event_category": "content_items",
                "inserted_count": inserted,
                "duration_ms": duration_ms,
                "status": "completed",
            },
        )
        return inserted

    def update_channel_info(self, channel_id: str, info_dict: dict):
        """Updates a channel with rich data (followers, etc.)."""
        self.channels.update_one({"_id": channel_id}, {"$set": info_dict})
        logger.info(
            "Channel info updated",
            extra={
                "service": "Database",
                "event_category": "channel",
                "channel_id": channel_id,
                "status": "updated",
            },
        )

    def mark_channel_bootstrapped(
        self, channel_id: str, latest_shortcode: Optional[str]
    ):
        """Marks a channel as bootstrapped and sets its initial state."""
        update_data = {
            "is_bootstrapped": True,
            "last_checked_at": datetime.now(timezone.utc),
        }
        if latest_shortcode:
            update_data["last_fetched_id"] = latest_shortcode  # Use standardized field

        self.channels.update_one({"_id": channel_id}, {"$set": update_data})

    def claim_pending_item(self) -> Optional[Dict]:
        return self.content_items.find_one_and_update(
            {
                "status": "pending",
            },
            {
                "$set": {
                    "status": "processing",
                    "processed_at": datetime.now(timezone.utc),
                }
            },
            sort=[("priority", DESCENDING), ("added_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    def update_item_with_metadata(self, post_id: str, metadata: Dict):
        """
        Updates a content item with metadata fields after it has been downloaded.
        This is typically called by a worker process.
        """
        self.content_items.update_one({"_id": post_id}, {"$set": metadata})
        logger.info(
            "Content item metadata updated",
            extra={
                "service": "Database",
                "event_category": "content_items",
                "post_id": post_id,
                "status": "metadata_updated",
            },
        )

    def complete_item(
        self,
        post_id: str,
        final_report: str,
        structured_data: Dict,
        metadata: Dict,
        hashtags: list = None,
    ):
        update_fields = {
            "status": "completed",
            "final_summary_report": final_report,
            "structured_summary": structured_data,
            "processing_metadata": metadata,
            "processed_at": datetime.now(timezone.utc),
        }
        if hashtags is not None:
            update_fields["hashtags"] = hashtags

        self.content_items.update_one(
            {"_id": post_id},
            {"$set": update_fields},
        )

    def fail_item(self, post_id: str, error_message: str):
        self.content_items.update_one(
            {"_id": post_id},
            {"$set": {"status": "failed", "error_message": error_message}},
        )

    def get_all_channels(self) -> List[ChannelSchema]:
        """
        Returns all channels in the database as ChannelSchema objects.
        """
        return [ChannelSchema(**c) for c in self.channels.find({})]

    def cleanup_stuck_items(self, timeout_hours: int):
        one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=timeout_hours)
        result = self.content_items.update_many(
            {"status": "processing", "processed_at": {"$lt": one_hour_ago}},
            {
                "$set": {
                    "status": "failed",
                    "error_message": "Job stuck in processing (timeout).",
                }
            },
        )
        if result.modified_count > 0:
            logger.warning(
                "Janitor failed stuck items",
                extra={
                    "service": "Database",
                    "event_category": "janitor",
                    "failed_count": result.modified_count,
                    "status": "stuck_items_failed",
                },
            )

    def get_due_keywords(self) -> List[KeywordSchema]:
        """Gets all active keywords that are due for a search."""
        now = datetime.now(timezone.utc)
        query = {
            "is_active": True,
            "$or": [
                {"last_checked_at": None},
                {
                    "$expr": {
                        "$lte": [
                            {
                                "$dateAdd": {
                                    "startDate": "$last_checked_at",
                                    "unit": "hour",
                                    "amount": "$fetch_frequency_hours",
                                }
                            },
                            now,
                        ]
                    }
                },
            ],
        }
        start_time = time.time()
        keywords = list(self.keywords.find(query).sort("priority", DESCENDING))
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Found due keywords",
            extra={
                "service": "Database",
                "event_category": "discovery",
                "count": len(keywords),
                "duration_ms": duration_ms,
                "status": "found",
            },
        )
        return [KeywordSchema(**k) for k in keywords]

    def mark_keyword_checked(self, keyword_id: str):
        """Updates the last_checked_at timestamp for a keyword."""
        self.keywords.update_one(
            {"_id": keyword_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )

    def replace_channel_id(self, old_id: str, new_id: str) -> bool:
        """
        Safely change a channel's _id by copying the document to the new _id and deleting the old one.
        Returns True if replaced, False if not found.
        """
        old_doc = self.channels.find_one({"_id": old_id})
        if not old_doc:
            logger.warning(
                "Channel to replace not found",
                extra={
                    "service": "Database",
                    "event_category": "channel",
                    "old_id": old_id,
                    "status": "not_found",
                },
            )
            return False
        old_doc["_id"] = new_id
        self.channels.insert_one(old_doc)
        self.channels.delete_one({"_id": old_id})
        logger.info(
            "Channel _id replaced",
            extra={
                "service": "Database",
                "event_category": "channel",
                "old_id": old_id,
                "new_id": new_id,
                "status": "replaced",
            },
        )
        return True
    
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

    def add_jobs(self, jobs: List[JobSchema]) -> int:
        """Bulk insert new jobs if they don't already exist (based on job_url)."""
        if not jobs:
            return 0

        operations = []
        for job in jobs:
            job_dict = self._dump_model(job)
            job_id = job_dict.get("_id") # Use the ID we generated
            
            # Use job_url for uniqueness check
            job_url = job_dict.get("job_url")
            if not job_id or not job_url:
                logger.debug("Skipping job without _id or job_url.")
                continue

            operations.append(
                UpdateOne(
                    {"job_url": job_url}, # Uniqueness constraint
                    {"$setOnInsert": job_dict}, # Only insert if new
                    upsert=True
                )
            )

        if not operations:
            return 0

        start_time = time.time()
        result = self.jobs.bulk_write(operations, ordered=False)
        inserted = getattr(result, "upserted_count", 0)
        duration_ms = int((time.time() - start_time) * 1000)
        logger.info(
            "Bulk jobs upsert completed",
            extra={
                "service": "Database",
                "event_category": "jobs",
                "inserted_count": inserted,
                "duration_ms": duration_ms,
                "status": "completed",
            },
        )
        return inserted
    
    def get_digestbot_chat_history(self):
        """Fetches the stored Gemini chat history for DigestBot."""
        doc = self.context_store.find_one({"_id": "digestbot_chat"})
        if doc and "history" in doc:
            return doc["history"]
        return None

    def save_digestbot_chat_history(self, history):
        """Stores or updates the Gemini chat history for DigestBot."""
        self.context_store.update_one(
            {"_id": "digestbot_chat"},
            {"$set": {"history": history, "updated_at": datetime.now(timezone.utc)}},
            upsert=True
        )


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
            logger.info(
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
            logger.info(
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
    
    def unlock_job(self, job_id: str):
        """
        Resets a 'processing' job back to 'pending'.
        Used by the worker in an exception handler to release the job
        if the worker script itself crashes.
        """
        result = self.jobs.update_one(
            {"_id": job_id, "status": "processing"},
            {
                "$set": {"status": "pending"},
                "$unset": {"processing_started_at": "", "error_message": ""}
            }
        )
        if result.matched_count:
            logger.info(
                "Unlocked job",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": job_id,
                    "status": "unlocked",
                },
            )

    def get_and_lock_pending_job(self) -> Optional[JobSchema]:
        """
        Atomically finds and locks the "best" pending job using a 
        WEIGHTED URGENCY MATRIX with ANTI-CLUSTERING.
        
        Formula: Final Score = Time_Tier + Platform_Mod + Penalty + Entropy
        """
        max_retries = 5 
        
        # --- CONFIGURATION ---
        FRESH_THRESHOLD_HOURS = 2.0
        DYING_THRESHOLD_HOURS = 12.0
        MAX_AGE_THRESHOLD_HOURS = 24.0
        
        # Platform Groups
        HIGH_TRAFFIC_PLATFORMS = [
            "linkedin", "naukri", "unstop", 
        ]
        LOW_TRAFFIC_ATS = [
            "greenhouse", "lever", "workable", "ashby", "workday", "breezy", "wellfound",
            "freshteam", "oracle", "smartrecruiters", "zohorecruit", "keka", "avature",
        ]
        # [NEW] Bot Strict Platforms (Needs Jumbling)
        SENSITIVE_PLATFORMS = ["indeed", "icims"]
        
        HIGH_COMPETITION_CATEGORIES = [
            "Software Engineering & Development",
            "Data Science & AI",
            "Product & Project Management"
        ]
        
        for _ in range(max_retries):
            now = datetime.now(timezone.utc)
            max_age_cutoff_time = now - timedelta(hours=MAX_AGE_THRESHOLD_HOURS)

            # Step 0: Find out what we processed last to avoid repetition
            # We look for the most recently started job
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
                        "published_time": { "$gte": max_age_cutoff_time }
                    }
                },
                
                # 2. Calculate Metrics
                {
                    "$addFields": {
                        "age_hours": {
                            "$divide": [
                                {"$subtract": [now, "$published_time"]}, 
                                1000 * 60 * 60
                            ]
                        },
                    }
                },
                
                # 3. Assign Scores
                {
                    "$addFields": {
                        # Category Modifier
                        # If it's a high competition role, we bump priority slightly to offset
                        "category_score": {
                            "$cond": {
                                "if": { "$in": ["$category", HIGH_COMPETITION_CATEGORIES] },
                                "then": 10, # Enough to neutralize the platform penalty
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
                                    { 
                                        "case": { "$in": ["$source", HIGH_TRAFFIC_PLATFORMS] }, 
                                        "then": -5 
                                    },
                                    { 
                                        "case": { "$in": ["$source", LOW_TRAFFIC_ATS] }, 
                                        "then": 10 
                                    }
                                ],
                                "default": 0
                            }
                        },

                        # C. Consecutive Penalty (The Jumbler)
                        # If this job is from a Sensitive Platform AND matches the Last Processed Platform,
                        # add a huge penalty to push it down the list.
                        "consecutive_penalty": {
                            "$cond": {
                                "if": { 
                                    "$and": [
                                        { "$in": ["$source", SENSITIVE_PLATFORMS] },
                                        { "$eq": ["$source", last_source] } # Checks if we just ran this
                                    ]
                                },
                                "then": 40, # High enough to drop it below "Fresh" and "Dying" tiers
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
                            # Add the new penalty to the sum
                            "$add": ["$time_score", "$platform_modifier", "$consecutive_penalty", "$entropy", "$category_score"]
                        }
                    }
                },
                
                # 5. Sort by Final Score
                {
                    "$sort": { "final_priority_score": 1 }
                },
                
                { "$limit": 1 },
                { "$project": {"_id": 1} }
            ]

            best_job_list = list(self.jobs.aggregate(pipeline))

            if not best_job_list:
                logger.info(
                    "No pending jobs found",
                    extra={
                        "service": "Database",
                        "event_category": "jobs",
                        "max_age_hours": MAX_AGE_THRESHOLD_HOURS,
                        "status": "none_found",
                    },
                )
                return None

            best_job_id = best_job_list[0]["_id"]

            # Atomic Lock
            locked_job_doc = self.jobs.find_one_and_update(
                { "_id": best_job_id, "status": "pending" },
                { 
                    "$set": { 
                        "status": "processing", 
                        "processing_started_at": datetime.now(timezone.utc) 
                    } 
                },
                return_document=ReturnDocument.AFTER,
            )

            if locked_job_doc:
                logger.info(
                    "Locked job for processing",
                    extra={
                        "service": "Database",
                        "event_category": "jobs",
                        "job_id": locked_job_doc["_id"],
                        "strategy": "smooth_urgency",
                        "status": "locked",
                    },
                )
                return JobSchema(**locked_job_doc)

            logger.warning(
                "Job lock race condition",
                extra={
                    "service": "Database",
                    "event_category": "jobs",
                    "job_id": best_job_id,
                    "status": "race_condition",
                },
            )

        logger.error(
            "Failed to lock a job after retries",
            extra={
                "service": "Database",
                "event_category": "jobs",
                "max_retries": max_retries,
                "status": "failed_to_lock",
            },
        )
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
    
    def get_recent_failed_jobs(self, max_count: int = 10, within_hours: list = [1, 2]):
        """
        Returns up to `max_count` jobs that failed within the last `within_hours` hours.
        """
        now = datetime.now()
        end_time = now - timedelta(hours=within_hours[0]) 
        start_time = now - timedelta(hours=within_hours[1]) 

        cursor = self.jobs.find(
            {
                "status": "failed",
                "updated_at": {
                    "$gte": start_time,
                    "$lte": end_time
                }
            }
        ).sort("updated_at", DESCENDING).limit(max_count)
        
        return [JobSchema(**doc) for doc in cursor]